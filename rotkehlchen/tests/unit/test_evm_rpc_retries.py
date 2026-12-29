import json
from io import BytesIO
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests
from urllib3.exceptions import ProtocolError

from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.constants import ONE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.types import SupportedBlockchain

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer


def _node(inquirer: EthereumInquirer, name: str, archive: bool = True) -> WeightedNode:
    node = NodeName(name, f'https://{name}.invalid', False, SupportedBlockchain.ETHEREUM)
    web3, _ = inquirer._init_web3(node)
    inquirer.rpc_mapping[node] = RPCNode(web3, is_pruned=False, is_archive=archive)
    return WeightedNode(node, True, ONE)


def _response(status: int = 200, result: str = '"0x2a"') -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = BytesIO(f'{{"jsonrpc":"2.0","id":1,"result":{result}}}'.encode())
    return response


@pytest.mark.parametrize(('status', 'attempts'), [
    (400, 1), (401, 1), (403, 1), (404, 1), (429, 1), (502, 2), (503, 2), (504, 2),
])
def test_rpc_http_failover(
        ethereum_inquirer: EthereumInquirer,
        status: int,
        attempts: int,
) -> None:
    first, second = (_node(ethereum_inquirer, name) for name in ('first', 'second'))
    with (
        patch('requests.Session.post', side_effect=[
            *[_response(status) for _ in range(attempts)], _response(),
        ]) as post,
        patch('rotkehlchen.chain.evm.rpc_provider.cancellable_sleep') as sleep,
    ):
        assert ethereum_inquirer.get_latest_block_number(call_order=[first, second]) == 42

    assert [call.args[0] for call in post.call_args_list] == [
        *([first.node_info.endpoint] * attempts), second.node_info.endpoint,
    ]
    assert sleep.call_count == attempts - 1
    assert ethereum_inquirer.is_node_in_cooldown(first.node_info) is (status in (403, 429))


@pytest.mark.parametrize('error', [
    requests.ConnectionError(ProtocolError('aborted', ConnectionResetError())),
    requests.ReadTimeout(),
])
def test_rpc_retries_only_failed_log_range(
        ethereum_inquirer: EthereumInquirer,
        error: requests.RequestException,
) -> None:
    node = _node(ethereum_inquirer, 'logs')
    with (
        patch('requests.Session.post', side_effect=[
            _response(result='[]'), error, _response(result='[]'),
        ]) as post,
        patch('rotkehlchen.chain.evm.rpc_provider.cancellable_sleep') as sleep,
    ):
        assert ethereum_inquirer.get_logs(
            contract_address=ZERO_ADDRESS,
            abi=[{'type': 'event', 'name': 'Test', 'inputs': [], 'anonymous': False}],
            event_name='Test',
            argument_filters={},
            from_block=0,
            to_block=199,
            initial_block_range=99,
            call_order=[node],
        ) == []

    assert [
        json.loads(call.kwargs['data'])['params'][0]['fromBlock'] for call in post.call_args_list
    ] == ['0x0', '0x64', '0x64']
    sleep.assert_called_once()
    assert 0.1 <= sleep.call_args.args[0] <= 0.3


@pytest.mark.parametrize('other_archive', [True, False])
def test_rpc_timeout_only_retries_sole_archive(
        ethereum_inquirer: EthereumInquirer,
        other_archive: bool,
) -> None:
    first = _node(ethereum_inquirer, 'first')
    other = _node(ethereum_inquirer, 'other', archive=other_archive)
    with (
        patch('requests.Session.post', side_effect=[requests.ReadTimeout(), _response()]) as post,
        patch('rotkehlchen.chain.evm.rpc_provider.cancellable_sleep') as sleep,
    ):
        assert ethereum_inquirer._query(
            method=ethereum_inquirer._get_balance,
            call_order=[first, other],
            address=ZERO_ADDRESS,
            block_identifier=123,
        ) == 42

    assert [call.args[0] for call in post.call_args_list] == [
        first.node_info.endpoint, (other if other_archive else first).node_info.endpoint,
    ]
    assert sleep.call_count == int(not other_archive)
    assert ethereum_inquirer.is_node_in_cooldown(first.node_info) is other_archive


def test_rpc_timeout_cooldown_recovery(ethereum_inquirer: EthereumInquirer) -> None:
    """A saved call order respects backoff and can reuse the connection after expiry."""
    node = _node(ethereum_inquirer, 'slow')
    now = 1000
    with (
        patch('rotkehlchen.chain.mixins.rpc_nodes.ts_now') as clock,
        patch('requests.Session.post', side_effect=requests.ReadTimeout()) as post,
        patch('rotkehlchen.chain.evm.rpc_provider.cancellable_sleep'),
    ):
        for cooldown in (30, 60, 120, 240, 300, 300):
            clock.return_value = now
            post.reset_mock()
            with pytest.raises(RemoteError) as error:
                ethereum_inquirer.get_latest_block_number(call_order=[node])
            assert error.value.cause == FailureCause.NETWORK
            assert post.call_count == 2
            state = ethereum_inquirer.get_runtime_state(node.node_info)
            assert state is not None and state.last_error_kind == 'timeout'
            assert state.cooldown_until == now + cooldown
            now += cooldown
            clock.return_value = now - 1
            with pytest.raises(RemoteError) as error:
                ethereum_inquirer.get_latest_block_number(call_order=[node])
            assert error.value.cause == FailureCause.NETWORK
            assert post.call_count == 2

        clock.return_value = now
        post.side_effect = [_response(), requests.ConnectTimeout()]
        assert ethereum_inquirer.get_latest_block_number(call_order=[node]) == 42
        with pytest.raises(RemoteError):
            ethereum_inquirer.get_latest_block_number(call_order=[node])
        state = ethereum_inquirer.get_runtime_state(node.node_info)
        assert state is not None and state.cooldown_until == now + 30


@pytest.mark.parametrize('local', [True, False])
def test_rpc_connection_timeout(ethereum_inquirer: EthereumInquirer, local: bool) -> None:
    node = NodeName('slow', 'https://slow.invalid', False, SupportedBlockchain.ETHEREUM)
    failures: dict[str, FailureCause] = {}
    with (
        patch('requests.Session.post', side_effect=requests.ConnectTimeout()) as post,
        pytest.raises(RemoteError) as error,
    ):
        ethereum_inquirer._query(
            method=ethereum_inquirer._get_latest_block_number,
            call_order=[WeightedNode(node, True, ONE)],
            local_failures=failures if local else None,
        )
    assert error.value.cause == FailureCause.NETWORK
    post.assert_called_once()
    assert node.name not in ethereum_inquirer.failed_to_connect_nodes
    assert ethereum_inquirer.is_node_in_cooldown(node) is not local
    assert failures == ({node.endpoint: FailureCause.NETWORK} if local else {})


def test_rpc_timeout_across_multiple_nodes(ethereum_inquirer: EthereumInquirer) -> None:
    """The last node in a failing pool is still part of a multi-node query."""
    nodes = [_node(ethereum_inquirer, name) for name in ('first', 'second')]
    with (
        patch('requests.Session.post', side_effect=requests.ReadTimeout()) as post,
        patch('rotkehlchen.chain.evm.rpc_provider.cancellable_sleep') as sleep,
        pytest.raises(RemoteError) as error,
    ):
        ethereum_inquirer.get_latest_block_number(call_order=nodes)

    assert error.value.cause == FailureCause.NETWORK
    assert [call.args[0] for call in post.call_args_list] == [n.node_info.endpoint for n in nodes]
    sleep.assert_not_called()
