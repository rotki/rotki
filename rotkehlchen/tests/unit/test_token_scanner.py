from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
import requests
from eth_abi import encode
from web3.exceptions import InvalidAddress

from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.token_scanner import decode_tokens_balance, encode_tokens_balance
from rotkehlchen.chain.evm.tokens import EvmTokens
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.chain.structures import EvmTokenDetectionData
from rotkehlchen.constants import ONE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NoContractCode, RemoteError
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
