from unittest.mock import patch

import pytest

from rotkehlchen.chain.substrate.rpc import SubstrateRpcClient, SubstrateRpcError
from rotkehlchen.errors.cause import FailureCause


@pytest.mark.parametrize('response', [{'id': 2}, {'id': True}, {}])
def test_unmatched_response(response: dict) -> None:
    client = SubstrateRpcClient('https://node.example', timeout=1)
    with (
        patch.object(client.transport, 'send', return_value={**response, 'result': 'Kusama'}),
        pytest.raises(SubstrateRpcError, match='response id') as error,
    ):
        client.system_chain()

    assert error.value.cause == FailureCause.BAD_DATA


@pytest.mark.parametrize('changes', [
    [['a', '0x1234'], ['a', None]],
    [['a', None], ['unexpected', None]],
])
def test_invalid_storage_keys(changes: list) -> None:
    client = SubstrateRpcClient('https://node.example', timeout=1)
    with (
        patch.object(client, 'request', return_value=[{'block': 'b', 'changes': changes}]),
        pytest.raises(SubstrateRpcError, match='unexpected result') as error,
    ):
        client.query_storage_at(['a'], 'b')

    assert error.value.cause == FailureCause.BAD_DATA


def test_invalid_websocket_encoding() -> None:
    client = SubstrateRpcClient('wss://node.example', timeout=1)
    with patch('rotkehlchen.chain.substrate.rpc.connect') as connect:
        connect.return_value.recv.return_value = bytes([255])
        with pytest.raises(SubstrateRpcError, match='not JSON') as error:
            client.system_chain()

        assert error.value.cause == FailureCause.BAD_DATA
        connect.return_value.close.assert_called_once()


def test_unrelated_messages_do_not_restart_timeout() -> None:
    client = SubstrateRpcClient('wss://node.example', timeout=1)
    with (
        patch('rotkehlchen.chain.substrate.rpc.connect') as connect,
        patch('rotkehlchen.chain.substrate.rpc.monotonic', side_effect=[0, 0.25, 1]),
    ):
        connect.return_value.recv.side_effect = ['{"id": 2}', '{"id": 1, "result": "late"}']
        with pytest.raises(SubstrateRpcError, match='timed out') as error:
            client.system_chain()

        assert error.value.cause == FailureCause.NETWORK
        connect.return_value.recv.assert_called_once_with(timeout=0.75)
        connect.return_value.close.assert_called_once()
