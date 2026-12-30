from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
import requests
from eth_abi import decode, encode
from web3.exceptions import ContractLogicError, InvalidAddress

from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.rpc_provider import RETRY_READ_TIMEOUT
from rotkehlchen.chain.evm.token_scanner import decode_tokens_balance, encode_tokens_balance
from rotkehlchen.chain.evm.tokens import EvmTokens
from rotkehlchen.chain.evm.types import EvmIndexer, NodeName, WeightedNode
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.chain.structures import EvmTokenDetectionData
from rotkehlchen.concurrency import CancellationToken, TaskCancelledError, run_cancellable
from rotkehlchen.constants import ONE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NoContractCode, RemoteError, RequestTooLargeError
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import SupportedBlockchain

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer


@pytest.mark.parametrize('size', [0, 1, 460, 920])
def test_scanner_calldata(ethereum_inquirer: EthereumInquirer, size: int) -> None:
    owner = make_evm_address()
    tokens = [make_evm_address() for _ in range(size)]
    expected = ethereum_inquirer.contract_scan.encode('tokens_balance', [owner, tokens])
    assert '0x' + encode_tokens_balance(owner, tokens).hex() == expected


def test_scanner_checksum() -> None:
    address = make_evm_address()
    encode_tokens_balance(address, [address])
    invalid = '0x' + 'ab' * 20
    with pytest.raises(InvalidAddress):
        encode_tokens_balance(invalid, [address])  # type: ignore[arg-type]
    with pytest.raises(InvalidAddress):
        encode_tokens_balance(address, [invalid])  # type: ignore[list-item]


@pytest.mark.parametrize('data', [
    b'', b'bad', bytes(96), b'\xff' * 96, '0x' + 'zz' * 96, 'bad',
    '0x ' + encode(['uint256[]'], [[1]]).hex(),
    encode(['uint256[]'], [[]]),
    encode(['uint256[]'], [[0, 1]]),
    encode(['uint256[]'], [[]]) + bytes(32),
    encode(['uint256[]'], [[1]]) + bytes(32),
])
def test_scanner_rejects_malformed_balances(data: bytes | str) -> None:
    with pytest.raises(RemoteError, match='Invalid tokens_balance response') as exc:
        decode_tokens_balance(data, count=1)
    assert exc.value.cause == FailureCause.BAD_DATA


def test_scanner_block_and_indexer(ethereum_inquirer: EthereumInquirer) -> None:
    scanner = ethereum_inquirer.contract_scan
    arguments = [make_evm_address(), [make_evm_address(), ZERO_ADDRESS]]
    expected = scanner.encode('tokens_balance', arguments)
    balances = (0, 2**256 - 1)
    output = encode(['uint256[]'], [balances])
    web3 = MagicMock()
    web3.eth.call.return_value = output
    indexer = MagicMock()
    indexer.eth_call.return_value = '0x' + output.hex()

    def query(rpc: MagicMock | None) -> tuple[int, ...] | list[int]:
        return ethereum_inquirer._call_contract(
            web3=rpc,
            contract_address=scanner.address,
            abi=scanner.abi,
            method_name='tokens_balance',
            arguments=arguments,
            block_identifier=123,
        )

    assert query(web3) == list(balances)
    web3.eth.call.assert_called_once_with(
        {'to': scanner.address, 'data': bytes.fromhex(expected[2:])},
        block_identifier=123,
    )
    with patch.object(ethereum_inquirer, '_try_indexers', side_effect=lambda func: func(indexer)):
        assert query(None) == balances
    indexer.eth_call.assert_called_once_with(
        chain_id=ethereum_inquirer.chain_id,
        to_address=scanner.address,
        input_data=expected,
        block_identifier=123,
    )
    web3.eth.call.return_value = web3.eth.get_code.return_value = b''
    with pytest.raises(NoContractCode):
        query(web3)


def _rpc(inquirer: EthereumInquirer, name: str) -> tuple[WeightedNode, MagicMock]:
    node = NodeName(name, f'https://{name}.invalid', False, SupportedBlockchain.ETHEREUM)
    web3 = MagicMock()
    inquirer.rpc_mapping[node] = RPCNode(web3, is_pruned=False, is_archive=True)
    return WeightedNode(node, True, ONE), web3.eth.call


def _candidates(size: int) -> list[EvmTokenDetectionData]:
    return [EvmTokenDetectionData(str(i), ZERO_ADDRESS, 18) for i in range(size)]


def _zeros(size: int) -> bytes:
    return encode(['uint256[]'], [[0] * size])


def test_detection_learns_across_wallets_and_runs(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'scanner')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    sizes = [445, 667, *([778] * 6), *([826] * 5), 825, 825, 478, 478]
    rpc.side_effect = [_zeros(n) for n in sizes]
    with patch.object(ethereum_inquirer, 'default_call_order', return_value=[node]):
        addresses = [make_evm_address(), make_evm_address()]
        assert tokens._detect_tokens(addresses, _candidates(5780))[1] == set()
        assert tokens._detect_tokens(addresses[:1], _candidates(956))[1] == set()

    assert [len(decode(['address', 'address[]'], call.args[0]['data'][4:])[1])
            for call in rpc.call_args_list] == sizes
    assert ethereum_inquirer.token_scan_size([node]) == 920


@pytest.mark.parametrize(('error', 'rejections'), [
    (ContractLogicError('out of gas'), 2),
    (ValueError('gas required exceeds allowance (4294967295)'), 2),
    (RequestTooLargeError('request too large'), 1),
    (requests.HTTPError(response=MagicMock(status_code=413)), 1),
    (requests.HTTPError(response=MagicMock(status_code=414)), 1),
])
def test_scanner_learns_only_on_executing_node(
        ethereum_inquirer: EthereumInquirer,
        error: Exception,
        rejections: int,
) -> None:
    first, primary = _rpc(ethereum_inquirer, 'first')
    second, fallback = _rpc(ethereum_inquirer, 'second')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    primary.side_effect = [error] * rejections + [_zeros(230), _zeros(230)]
    fallback.return_value = _zeros(460)
    for count in (460 * rejections, 460):
        assert not tokens._query_chunks(
            make_evm_address(), _candidates(count), 920, [first, second],
        ).had_failures

    assert primary.call_count == rejections + 2
    assert fallback.call_count == rejections
    assert ethereum_inquirer.token_scan_size([first]) == 230
    assert ethereum_inquirer.token_scan_size([second]) == 460 + 230 * rejections
    alias = first.node_info._replace(name='alias', endpoint='https://FIRST.invalid:443/')
    assert ethereum_inquirer.token_scan_size([WeightedNode(alias, True, ONE)]) == 230
    with patch('rotkehlchen.chain.evm.node_inquirer.monotonic', return_value=float('inf')):
        assert ethereum_inquirer.token_scan_size([first]) == 460
    ethereum_inquirer.refresh_nodes(added={second.node_info}, removed={second.node_info})
    assert ethereum_inquirer.token_scan_size([second]) == 460


@pytest.mark.parametrize('failure', [
    ContractLogicError('execution reverted'), requests.ReadTimeout(),
    requests.ConnectionError('unreachable'),
    requests.HTTPError(response=MagicMock(status_code=429)),
    ValueError('rate limit exceeded'), b'bad', pytest.param(_zeros(459), id='short-response'),
])
def test_scanner_other_errors_do_not_reduce_limits(
        ethereum_inquirer: EthereumInquirer,
        failure: Exception | bytes,
) -> None:
    first, primary = _rpc(ethereum_inquirer, 'first')
    second, fallback = _rpc(ethereum_inquirer, 'second')
    primary.side_effect = [failure]
    fallback.return_value = _zeros(460)
    assert EvmTokens(ethereum_inquirer.database, ethereum_inquirer).get_token_balances(
        make_evm_address(), _candidates(460), [first, second],
    ) == {}
    primary.assert_called_once()
    fallback.assert_called_once()
    assert ethereum_inquirer.token_scan_size([second]) == 690
    with patch.object(ethereum_inquirer, 'is_node_in_cooldown', return_value=False):
        assert ethereum_inquirer.token_scan_size([first]) == 460


def test_scanner_split_remembers_success_and_skips_oversized_fallback(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    first, primary = _rpc(ethereum_inquirer, 'first')
    second, fallback = _rpc(ethereum_inquirer, 'second')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    primary.side_effect = [_zeros(460), ValueError('out of gas'), _zeros(345), _zeros(345)]
    assert tokens.get_token_balances(make_evm_address(), _candidates(460), [first]) == {}
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(690), 920, [first, second],
    ).had_failures
    assert primary.call_count == 4
    fallback.assert_not_called()
    assert ethereum_inquirer.token_scan_size([first]) == 460
    assert ethereum_inquirer.token_scan_size([second]) == 460


def test_scanner_refresh_during_request(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'first')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    started, release = Event(), Event()

    def delayed_reply(*args: object, **kwargs: object) -> bytes:
        started.set()
        assert release.wait(5)
        return _zeros(460)

    rpc.side_effect = delayed_reply
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            tokens.get_token_balances, make_evm_address(), _candidates(460), [node],
        )
        assert started.wait(5)
        ethereum_inquirer.refresh_nodes(added={node.node_info}, removed={node.node_info})
        release.set()
        assert future.result() == {}

    assert ethereum_inquirer.token_scan_size([node]) == 460


def test_scanner_failed_address_does_not_stop_next(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'first')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    first, second = make_evm_address(), make_evm_address()
    rpc.side_effect = [_zeros(460), b'bad', _zeros(460), _zeros(460)]
    with patch.object(ethereum_inquirer, 'default_call_order', return_value=[node]):
        detected, failed, balances = tokens._detect_tokens([first, second], _candidates(920))

    assert failed == {first}
    assert detected == {second: []}
    assert balances == {second: {}}
    assert rpc.call_count == 4


def test_scanner_indexer_limit_and_bounded_failure(ethereum_inquirer: EthereumInquirer) -> None:
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    with (
        patch.object(ethereum_inquirer, 'INDEXER_CHUNK_SIZE', 25),
        patch.object(
            ethereum_inquirer, '_try_indexers', side_effect=RequestTooLargeError('414'),
        ) as indexer,
    ):
        result = tokens._query_chunks(
            make_evm_address(), _candidates(725), 25, [ethereum_inquirer.indexers_node],
        )

    assert result.had_failures is True
    assert result.balances == {}
    indexer.assert_called_once()


@pytest.mark.parametrize(('limit', 'sizes'), [(25, [25] * 5), (110, [63, 62])])
def test_scanner_rebalances_after_lazy_connection_failure(
        ethereum_inquirer: EthereumInquirer,
        limit: int,
        sizes: list[int],
) -> None:
    node, _ = _rpc(ethereum_inquirer, 'offline')
    del ethereum_inquirer.rpc_mapping[node.node_info]
    indexer = MagicMock()
    indexer.eth_call.side_effect = ['0x' + _zeros(n).hex() for n in sizes]
    with (
        patch.object(ethereum_inquirer, 'INDEXER_CHUNK_SIZE', limit),
        patch.object(ethereum_inquirer, 'attempt_connect', return_value=(False, 'offline')) as connect,  # noqa: E501
        patch.object(ethereum_inquirer, '_try_indexers', side_effect=lambda func: func(indexer)),
    ):
        result = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)._query_chunks(
            make_evm_address(), _candidates(125), 920, [node, ethereum_inquirer.indexers_node],
        )

    assert not result.had_failures
    connect.assert_called_once_with(node=node.node_info)
    assert [
        len(decode(['address', 'address[]'], bytes.fromhex(call.kwargs['input_data'][10:]))[1])
        for call in indexer.eth_call.call_args_list
    ] == sizes


def test_scanner_cancellation(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'first')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.return_value = _zeros(460)
    with (
        patch('rotkehlchen.chain.evm.tokens.checkpoint', side_effect=[None, TaskCancelledError()]),
        pytest.raises(TaskCancelledError),
    ):
        tokens._query_chunks(make_evm_address(), _candidates(920), 920, [node])

    rpc.assert_called_once()


def test_scanner_learns_below_indexer_size(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'limited')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [RequestTooLargeError('gas cap'), *[_zeros(50)] * 4]
    with patch.object(ethereum_inquirer, '_try_indexers', return_value=(0,) * 100) as indexer:
        for _ in range(2):
            assert not tokens._query_chunks(
                make_evm_address(), _candidates(100), 920, [node],
            ).had_failures

    indexer.assert_not_called()
    assert rpc.call_count == 5
    assert ethereum_inquirer.token_scan_size([node]) == 50


def test_scanner_ignores_undersized_lazy_node_on_timeout(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    primary, rpc = _rpc(ethereum_inquirer, 'primary')
    cold, _ = _rpc(ethereum_inquirer, 'cold')
    del ethereum_inquirer.rpc_mapping[cold.node_info]
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.return_value = _zeros(460)
    tokens.get_token_balances(make_evm_address(), _candidates(460), [primary])

    def timeout(*args: object, **kwargs: object) -> None:
        retry = RETRY_READ_TIMEOUT.get()
        assert retry is not None and retry()
        raise requests.ReadTimeout

    rpc.side_effect = timeout
    with (
        patch.object(ethereum_inquirer, 'attempt_connect') as connect,
        pytest.raises(RequestTooLargeError),
    ):
        tokens.get_token_balances(make_evm_address(), _candidates(690), [primary, cold])

    connect.assert_not_called()


def test_malformed_scanner_response_is_not_a_rate_limit(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'malformed')
    rpc.return_value = b'bad'
    with pytest.raises(RemoteError) as error:
        EvmTokens(ethereum_inquirer.database, ethereum_inquirer).get_token_balances(
            make_evm_address(), _candidates(429), [node],
        )

    assert error.value.cause == FailureCause.BAD_DATA
    assert not ethereum_inquirer.is_node_in_cooldown(node.node_info)


def test_scanner_endpoint_identity(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'gateway')
    rpc.return_value = _zeros(460)
    EvmTokens(ethereum_inquirer.database, ethereum_inquirer).get_token_balances(
        make_evm_address(), _candidates(460), [node],
    )
    ethereum_inquirer.failed_to_connect_nodes.add(node.node_info.name)
    assert ethereum_inquirer.token_scan_size([node]) == 690
    for url in ('https://gateway.invalid?route=other', 'https://other@gateway.invalid'):
        other = node.node_info._replace(name='other', endpoint=url)
        assert ethereum_inquirer.token_scan_size([WeightedNode(other, True, ONE)]) == 460


def test_expensive_contract_only_splits_its_own_range(ethereum_inquirer: EthereumInquirer) -> None:
    """A gas-heavy group can fail below the indexer limit on an otherwise capable RPC."""
    node, rpc = _rpc(ethereum_inquirer, 'gas')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [
        _zeros(460), ValueError('out of gas'), _zeros(230), ValueError('out of gas'),
        _zeros(115), ValueError('out of gas'), _zeros(57), ValueError('out of gas'),
        _zeros(29), _zeros(29), _zeros(460),
    ]
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(1380), 460, [node],
    ).had_failures
    assert rpc.call_count == 11
    assert ethereum_inquirer.token_scan_size([node]) >= 460


def test_small_query_does_not_set_retry_budget(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'small')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [_zeros(1), ValueError('out of gas'), _zeros(230), _zeros(230)]
    assert tokens.get_token_balances(make_evm_address(), _candidates(1), [node]) == {}
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(460), 920, [node],
    ).had_failures
    assert rpc.call_count == 4
    assert ethereum_inquirer.token_scan_size([node]) == 460


@pytest.mark.parametrize('cap', [1, 50])
def test_repeated_gas_failures_are_bounded(ethereum_inquirer: EthereumInquirer, cap: int) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'changed')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    sizes: list[int] = []

    def limited(tx: dict[str, bytes], **kwargs: object) -> bytes:
        size = len(decode(['address', 'address[]'], tx['data'][4:])[1])
        sizes.append(size)
        assert len(sizes) <= 45
        if len(sizes) > 1 and size > cap:
            raise ValueError('out of gas')
        return _zeros(size)

    rpc.side_effect = limited
    with patch.object(ethereum_inquirer, '_try_indexers', side_effect=RemoteError(
        'unavailable', cause=FailureCause.NETWORK,
    )) as indexer:
        result = tokens._query_chunks(make_evm_address(), _candidates(1380), 460, [node])

    assert sizes[:5] == [460, 460, 230, 115, 57]
    if cap == 1:
        assert ethereum_inquirer.token_scan_size([node]) >= 460
        assert result.had_failures and result.balances == {}
        assert len(sizes) <= 8
        indexer.assert_called_once()
    else:
        assert not result.had_failures
        assert 25 <= ethereum_inquirer.token_scan_size([node]) <= cap
        assert sum(size for size in sizes[1:] if size <= cap) == 920
        indexer.assert_not_called()


def test_tiny_rejection_does_not_throttle_next_wallet(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'tiny')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [ValueError('out of gas'), *[_zeros(460)] * 3]
    with patch.object(ethereum_inquirer, '_try_indexers', return_value=(0, 0)):
        assert not tokens._query_chunks(
            make_evm_address(), _candidates(2), 460, [node],
        ).had_failures

    assert ethereum_inquirer.token_scan_size([node]) == 460
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(1380), 460, [node],
    ).had_failures
    assert rpc.call_count == 4


def test_reduced_rpc_retry_after_unavailable_indexer(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'limited')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [ValueError('out of gas'), _zeros(50), _zeros(50)]
    with patch.object(ethereum_inquirer, '_try_indexers', side_effect=RemoteError(
        'unavailable', cause=FailureCause.NETWORK,
    )) as indexer:
        result = tokens._query_chunks(
            make_evm_address(), _candidates(100), 920, [node, ethereum_inquirer.indexers_node],
        )

    assert not result.had_failures
    assert rpc.call_count == 3
    indexer.assert_called_once()


def test_undersized_fallback_sets_retry_size(ethereum_inquirer: EthereumInquirer) -> None:
    first, primary = _rpc(ethereum_inquirer, 'first')
    second, fallback = _rpc(ethereum_inquirer, 'second')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    fallback.side_effect = RequestTooLargeError('request too large')
    with pytest.raises(RequestTooLargeError):
        tokens.get_token_balances(make_evm_address(), _candidates(220), [second])

    primary.side_effect = [_zeros(460), *[b'bad'] * 10]
    fallback.side_effect = [_zeros(103)] * 2 + [_zeros(102)] * 7
    result = tokens._query_chunks(make_evm_address(), _candidates(1380), 460, [first, second])
    assert not result.had_failures
    assert primary.call_count == 11
    assert fallback.call_count == 10
    assert ethereum_inquirer.token_scan_size([first]) == 690


@pytest.mark.parametrize('output', [b'bad', _zeros(100)], ids=['malformed', 'success'])
def test_cancel_during_final_scanner_call(
        ethereum_inquirer: EthereumInquirer,
        output: bytes,
) -> None:
    first, primary = _rpc(ethereum_inquirer, 'first')
    second, fallback = _rpc(ethereum_inquirer, 'second')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    token = CancellationToken()

    def cancel(*args: object, **kwargs: object) -> bytes:
        token.cancel('stop detection')
        return output

    primary.side_effect = cancel
    fallback.return_value = _zeros(100)
    with pytest.raises(TaskCancelledError, match='stop detection'):
        Context().run(
            run_cancellable, token, tokens._query_chunks,
            make_evm_address(), _candidates(100), 920, [first, second],
        )
    primary.assert_called_once()
    fallback.assert_not_called()


@pytest.mark.parametrize('outcome', [
    requests.ReadTimeout(), ValueError('rate limit exceeded'), ValueError('bad data'), None,
])
def test_replaced_rpc_ignores_stale_health(
        ethereum_inquirer: EthereumInquirer,
        outcome: Exception | None,
) -> None:
    node, _ = _rpc(ethereum_inquirer, 'replaced')

    def replace(web3: object) -> int:
        ethereum_inquirer.refresh_nodes(added={node.node_info}, removed={node.node_info})
        _rpc(ethereum_inquirer, 'replaced')
        if outcome is not None:
            raise outcome
        ethereum_inquirer.mark_node_timeout(node.node_info, 'new timeout')
        return 42

    if outcome is None:
        assert ethereum_inquirer._query(method=replace, call_order=[node]) == 42
        assert ethereum_inquirer.is_node_in_cooldown(node.node_info)
    else:
        with pytest.raises(RemoteError):
            ethereum_inquirer._query(method=replace, call_order=[node])
        assert ethereum_inquirer.get_runtime_state(node.node_info) is None


def test_indexer_takes_over_at_rpc_floor(ethereum_inquirer: EthereumInquirer) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'changed')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = ValueError('out of gas')
    with patch.object(ethereum_inquirer, '_try_indexers', return_value=(0,) * 110) as indexer:
        result = tokens._query_chunks(make_evm_address(), _candidates(1100), 920, [node])

    assert not result.had_failures
    assert rpc.call_count <= 6
    assert indexer.call_count == 10


def test_cancel_before_scanner_indexer_fallback(ethereum_inquirer: EthereumInquirer) -> None:
    first, second = MagicMock(), MagicMock()
    token = CancellationToken()

    def cancel(**kwargs: object) -> str:
        token.cancel('stop detection')
        return '0x'

    first.eth_call.side_effect = cancel
    second.eth_call.return_value = '0x' + _zeros(1).hex()
    with (
        patch.object(ethereum_inquirer, '_get_indexers_in_order', return_value=[
            (EvmIndexer.ETHERSCAN, first), (EvmIndexer.BLOCKSCOUT, second),
        ]),
        pytest.raises(TaskCancelledError, match='stop detection'),
    ):
        Context().run(
            run_cancellable, token,
            EvmTokens(ethereum_inquirer.database, ethereum_inquirer)._query_chunks,
            make_evm_address(), _candidates(1), 920, [ethereum_inquirer.indexers_node],
        )

    first.eth_call.assert_called_once()
    second.eth_call.assert_not_called()


def test_repeated_local_splits_switch_to_smaller_chunks(
        ethereum_inquirer: EthereumInquirer,
) -> None:
    """Successful halves between rejections must not allow unlimited local splits."""
    node, rpc = _rpc(ethereum_inquirer, 'intermittent')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    rpc.side_effect = [
        _zeros(460),
        ValueError('out of gas'), _zeros(230), _zeros(230),
        ValueError('out of gas'), *[_zeros(230)] * 18,
    ]
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(11 * 460), 460, [node],
    ).had_failures
    assert rpc.call_count == 23
    assert ethereum_inquirer.token_scan_size([node]) == 230


@pytest.mark.parametrize('use_indexer', [True, False])
def test_exhausted_rpc_stops_limiting_successful_fallback(
        ethereum_inquirer: EthereumInquirer,
        use_indexer: bool,
) -> None:
    first, primary = _rpc(ethereum_inquirer, 'limited')
    primary.side_effect = ValueError('out of gas')
    connection = ethereum_inquirer.rpc_mapping.pop(first.node_info)
    second, fallback = _rpc(ethereum_inquirer, 'healthy')
    if use_indexer:
        del ethereum_inquirer.rpc_mapping[second.node_info]

    def connect(node: NodeName) -> tuple[bool, str]:
        ethereum_inquirer.rpc_mapping[node] = connection
        return True, ''

    def reply(tx: dict[str, bytes], **kwargs: object) -> bytes:
        return _zeros(len(decode(['address', 'address[]'], tx['data'][4:])[1]))

    def indexer_reply(input_data: str, **kwargs: object) -> str:
        return '0x' + reply({'data': bytes.fromhex(input_data[2:])}).hex()

    indexer = MagicMock()
    indexer.eth_call.side_effect = indexer_reply
    fallback.side_effect = reply
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    addresses = [make_evm_address(), make_evm_address()]
    with (
        patch.object(ethereum_inquirer, 'attempt_connect', side_effect=connect),
        patch.object(ethereum_inquirer, '_try_indexers', side_effect=lambda func: func(indexer)),
        patch.object(ethereum_inquirer, 'default_call_order', return_value=(
            [first] if use_indexer else [first, second]
        )),
    ):
        detected, failed, _ = tokens._detect_tokens(addresses, _candidates(5780))

    assert failed == set()
    assert detected == {address: [] for address in addresses}
    # Seven attempts to discover the floor, then one attempt on the next wallet.
    assert primary.call_count == 8
    if use_indexer:
        assert indexer.eth_call.call_count == 110
        fallback.assert_not_called()
    else:
        assert fallback.call_count == 20
        indexer.eth_call.assert_not_called()


@pytest.mark.parametrize('position', [0, 460, 919])
def test_gas_heavy_token_does_not_limit_next_wallet(
        ethereum_inquirer: EthereumInquirer,
        position: int,
) -> None:
    node, rpc = _rpc(ethereum_inquirer, 'gas')
    tokens = EvmTokens(ethereum_inquirer.database, ethereum_inquirer)
    candidates = _candidates(1380)
    expensive = make_evm_address()
    candidates[position] = EvmTokenDetectionData('expensive', expensive, 18)
    covered: list[str] = []

    def reply(tx: dict[str, bytes], **kwargs: object) -> bytes:
        addresses = decode(['address', 'address[]'], tx['data'][4:])[1]
        if str(expensive).lower() in addresses and len(addresses) > 35:
            raise ValueError('out of gas')
        covered.extend(addresses)
        return _zeros(len(addresses))

    rpc.side_effect = reply
    assert not tokens._query_chunks(make_evm_address(), candidates, 460, [node]).had_failures
    assert covered == [item.address.lower() for item in candidates]
    assert rpc.call_count == 11
    assert ethereum_inquirer.token_scan_size([node]) >= 460
    rpc.reset_mock()
    assert not tokens._query_chunks(
        make_evm_address(), _candidates(5780), 920, [node],
    ).had_failures
    assert rpc.call_count <= 13


@pytest.mark.parametrize('with_indexer', [True, False])
def test_cancel_during_lazy_connection(
        ethereum_inquirer: EthereumInquirer,
        with_indexer: bool,
) -> None:
    order = [_rpc(ethereum_inquirer, name)[0] for name in ('one', 'two')]
    for entry in order:
        del ethereum_inquirer.rpc_mapping[entry.node_info]
    if with_indexer:
        order.append(ethereum_inquirer.indexers_node)
    token = CancellationToken()

    def cancel(node: NodeName) -> tuple[bool, str]:
        token.cancel('stop connecting')
        return False, 'offline'

    with (
        patch.object(ethereum_inquirer, 'attempt_connect', side_effect=cancel) as connect,
        pytest.raises(TaskCancelledError, match='stop connecting'),
    ):
        Context().run(
            run_cancellable, token,
            EvmTokens(ethereum_inquirer.database, ethereum_inquirer)._query_chunks,
            make_evm_address(), _candidates(100), 920, order,
        )
    connect.assert_called_once_with(node=order[0].node_info)
    assert order[0].node_info.name not in ethereum_inquirer.failed_to_connect_nodes


@pytest.mark.parametrize('outcome', [
    requests.ReadTimeout(), requests.HTTPError(response=MagicMock(status_code=429)),
    requests.ConnectionError(), None,
])
@pytest.mark.parametrize('already_connected', [True, False])
def test_stale_connection_cannot_modify_replacement(
        ethereum_inquirer: EthereumInquirer,
        outcome: Exception | None,
        already_connected: bool,
) -> None:
    node, replacement_call = _rpc(ethereum_inquirer, 'replaced')
    replacement = ethereum_inquirer.rpc_mapping.pop(node.node_info)
    stale = MagicMock()
    stale.net.version = '1'
    stale.eth.block_number = 1

    def refresh(**kwargs: object) -> bool:
        ethereum_inquirer.refresh_nodes(added={node.node_info}, removed={node.node_info})
        if already_connected:
            ethereum_inquirer.rpc_mapping[node.node_info] = replacement
        if outcome is not None:
            raise outcome
        return True

    stale.is_connected.side_effect = refresh
    stale.eth.call.return_value = replacement_call.return_value = _zeros(1)
    with (
        patch.object(
            ethereum_inquirer, '_init_web3', return_value=(stale, node.node_info.endpoint),
        ),
        patch.object(ethereum_inquirer.database, 'get_rpc_node_capabilities', return_value=(None, None)),  # noqa: E501
        patch.object(ethereum_inquirer, 'determine_capabilities', return_value=(True, False)),
        patch.object(ethereum_inquirer.database, 'set_rpc_node_capabilities') as save,
    ):
        EvmTokens(ethereum_inquirer.database, ethereum_inquirer)._query_chunks(
            make_evm_address(), _candidates(1), 920, [node],
        )

    save.assert_not_called()
    if already_connected:
        assert ethereum_inquirer.rpc_mapping[node.node_info] is replacement
    else:
        assert node.node_info not in ethereum_inquirer.rpc_mapping
    assert not ethereum_inquirer.is_node_in_cooldown(node.node_info)
    assert node.node_info.name not in ethereum_inquirer.failed_to_connect_nodes
