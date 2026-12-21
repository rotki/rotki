import json
import socket
from contextlib import contextmanager, suppress
from threading import Event, Thread, enumerate as enumerate_threads
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State
from websockets.server import ServerProtocol
from websockets.sync.server import serve

from rotkehlchen.chain.substrate.rpc import (
    STORAGE_QUERY_BATCH_SIZE,
    SubstrateRpcClient,
    SubstrateRpcError,
)
from rotkehlchen.errors.cause import FailureCause

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from websockets.http11 import Request
    from websockets.sync.server import ServerConnection


@contextmanager
def ws_node(handler: Callable[[ServerConnection], None]) -> Generator[str]:
    """Run a local WebSocket node and yield its url"""
    with serve(handler, '127.0.0.1', 0) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f'ws://127.0.0.1:{server.socket.getsockname()[1]}'
        finally:
            server.shutdown()
            thread.join()


def reply(connection: ServerConnection) -> None:
    request = json.loads(connection.recv())
    connection.send(json.dumps({'id': request['id'], 'result': 'Kusama'}))


def reply_until_closed(connection: ServerConnection) -> None:
    with suppress(ConnectionClosed):
        while True:
            reply(connection)


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = monotonic() + 5
    while not condition():
        assert monotonic() < deadline, 'condition not met in time'
        sleep(0.01)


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


def test_websocket_reopens_after_idle_close() -> None:
    """A connection the node closed while idle is reopened, not reported as a failure"""
    connections = []

    def reply_once(connection: ServerConnection) -> None:
        connections.append(connection)
        reply(connection)

    with ws_node(reply_once) as url:
        client = SubstrateRpcClient(url, timeout=5)
        assert client.system_chain() == 'Kusama'
        wait_until(lambda: client.transport.connection.state is State.CLOSED)  # type: ignore[attr-defined]  # ws transport
        assert client.system_chain() == 'Kusama'
        assert len(connections) == 2
        client.close()


def test_websocket_resends_if_reused_connection_drops() -> None:
    """A reused connection that closes under a request gets that request sent again on a
    new connection. A new connection that closes the same way is a failure."""
    connections = []

    def drop_second_request(connection: ServerConnection) -> None:
        connections.append(connection)
        if len(connections) == 1:
            reply(connection)
        if len(connections) != 2:
            connection.recv()  # take a request and close without an answer
        else:
            reply(connection)

    with ws_node(drop_second_request) as url:
        client = SubstrateRpcClient(url, timeout=5)
        assert client.system_chain() == 'Kusama'
        assert client.system_chain() == 'Kusama'
        assert len(connections) == 2

        fresh_client = SubstrateRpcClient(url, timeout=5)
        with pytest.raises(SubstrateRpcError) as error:
            fresh_client.system_chain()
        assert error.value.cause == FailureCause.NETWORK
        assert len(connections) == 3
        client.close()


def test_unresponsive_websocket_fails_within_timeout() -> None:
    """A node that goes silent after the handshake also ignores the closing handshake,
    which must not add another whole timeout before the next node is tried."""
    done = Event()
    with socket.create_server(('127.0.0.1', 0)) as server:
        def accept_then_go_silent() -> None:
            connection, _ = server.accept()
            with connection:
                protocol = ServerProtocol()
                protocol.receive_data(connection.recv(65536))
                request: Request = protocol.events_received()[0]  # type: ignore[assignment]  # the handshake is first
                protocol.send_response(protocol.accept(request))
                connection.sendall(b''.join(protocol.data_to_send()))
                done.wait(10)

        thread = Thread(target=accept_then_go_silent)
        thread.start()
        client = SubstrateRpcClient(f'ws://127.0.0.1:{server.getsockname()[1]}', timeout=1)
        try:
            with patch('rotkehlchen.chain.substrate.rpc.WS_CLOSE_TIMEOUT', 0.1):
                start = monotonic()
                with pytest.raises(SubstrateRpcError) as error:
                    client.system_chain()
                duration = monotonic() - start
        finally:
            done.set()
            thread.join()

    assert error.value.cause == FailureCause.NETWORK
    assert 1 <= duration < 1.8  # twice the timeout if closing waited for as long


@pytest.mark.parametrize('url', [
    'ws://localhost:99999',
    'wss://node.example:abc',
    'ws://[::1',
    'ws://',
    'ws://localhost:9944#fragment',
])
def test_malformed_websocket_url(url: str) -> None:
    with pytest.raises(ValueError):  # the message depends on what is malformed
        SubstrateRpcClient(url, timeout=1)


def test_close_ends_websocket_threads() -> None:
    """Closing ends the threads of the connection, and the client does not reopen it"""
    with ws_node(reply_until_closed) as url:
        client = SubstrateRpcClient(url, timeout=5)
        assert client.system_chain() == 'Kusama'
        connection = client.transport.connection  # type: ignore[attr-defined]  # ws transport
        threads = {connection.recv_events_thread, connection.keepalive_thread}
        assert threads <= set(enumerate_threads())
        client.close()
        wait_until(lambda: threads.isdisjoint(enumerate_threads()))
        with pytest.raises(SubstrateRpcError, match='client is closed'):
            client.system_chain()


def test_close_interrupts_request_in_progress() -> None:
    """Closing does not wait for a request the node has not answered, so logging out
    is not held up by it, and that request does not open another connection."""
    received, errors, connections = Event(), [], []

    def answer_only_first(connection: ServerConnection) -> None:
        connections.append(connection)
        reply(connection)
        connection.recv()
        received.set()
        with suppress(ConnectionClosed):
            connection.recv()

    with ws_node(answer_only_first) as url:
        client = SubstrateRpcClient(url, timeout=30)
        assert client.system_chain() == 'Kusama'

        def request() -> None:
            try:
                client.system_chain()
            except SubstrateRpcError as e:
                errors.append(e)

        thread = Thread(target=request)
        thread.start()
        assert received.wait(5)
        start = monotonic()
        client.close()
        thread.join(5)
        assert not thread.is_alive()
        assert monotonic() - start < 5

    assert [x.cause for x in errors] == [FailureCause.NETWORK]
    assert len(connections) == 1


def test_storage_query_batches() -> None:
    """More keys than fit in a request are split, and all values come back in key order"""
    keys = [f'0x{idx:04x}' for idx in range(2 * STORAGE_QUERY_BATCH_SIZE + 1)]
    client = SubstrateRpcClient('https://node.example', timeout=1)

    def respond(method: str, params: list[Any]) -> list[dict[str, Any]]:
        batch, block = params
        assert method == 'state_queryStorageAt'
        return [{'block': block, 'changes': [[key, f'{key}ff'] for key in reversed(batch)]}]

    with patch.object(client, 'request', side_effect=respond) as request:
        values = client.query_storage_at(keys, 'b')

    assert list(values.items()) == [(key, f'{key}ff') for key in keys]
    assert [x.args[1][0] for x in request.call_args_list] == [
        keys[:STORAGE_QUERY_BATCH_SIZE],
        keys[STORAGE_QUERY_BATCH_SIZE:2 * STORAGE_QUERY_BATCH_SIZE],
        keys[2 * STORAGE_QUERY_BATCH_SIZE:],
    ]


@pytest.mark.parametrize(('block', 'omitted', 'message'), [
    ('other', 0, 'unexpected result'),
    ('b', 2, f'left out 2 of {STORAGE_QUERY_BATCH_SIZE} keys'),
])
def test_storage_query_stops_at_bad_batch(block: str, omitted: int, message: str) -> None:
    """Values of another block or missing keys fail at once, without asking the node for
    the remaining batches"""
    keys = [f'0x{idx:04x}' for idx in range(STORAGE_QUERY_BATCH_SIZE + 1)]
    changes = [[key, None] for key in keys[omitted:STORAGE_QUERY_BATCH_SIZE]]
    client = SubstrateRpcClient('https://node.example', timeout=1)
    with (
        patch.object(client, 'request', return_value=[{'block': block, 'changes': changes}]) as request,  # noqa: E501
        pytest.raises(SubstrateRpcError, match=message) as error,
    ):
        client.query_storage_at(keys, 'b')

    assert error.value.cause == FailureCause.BAD_DATA
    request.assert_called_once()
