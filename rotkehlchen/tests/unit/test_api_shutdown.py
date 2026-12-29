import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import requests
import uvicorn
from websocket import create_connection

from rotkehlchen.tests.utils.api import _FixtureServer, create_api_server


def test_idle_server_shutdown(uninitialized_rotkehlchen, rest_api_port) -> None:
    """An idle server wakes immediately and shuts down its lifespan without a grace sleep."""
    api = create_api_server(uninitialized_rotkehlchen, rest_api_port)
    server, task = api.uvicorn_server, api.uvicorn_task
    assert isinstance(server, _FixtureServer) and task is not None
    with (
        patch.object(uvicorn.Server, 'shutdown') as graceful,
        patch.object(server.lifespan, 'shutdown', wraps=server.lifespan.shutdown) as lifespan,
    ):
        api.stop()

    graceful.assert_not_awaited()
    lifespan.assert_awaited_once()
    assert task.dead and task.exception is None
    assert all(not listener.is_serving() for listener in server.servers)


def test_shutdown_with_request(uninitialized_rotkehlchen, rest_api_port) -> None:
    """A handler already running when shutdown begins must return its response."""
    api = create_api_server(uninitialized_rotkehlchen, rest_api_port)
    server, task = api.uvicorn_server, api.uvicorn_task
    assert isinstance(server, _FixtureServer) and task is not None
    entered, release, draining = Event(), Event(), Event()
    shutdown = uvicorn.Server.shutdown

    async def drain(self, sockets=None):
        draining.set()
        await shutdown(self, sockets)

    @api.flask_app.get('/slow')
    def slow() -> str:
        entered.set()
        assert release.wait(timeout=5)
        return 'done'

    with ThreadPoolExecutor(2) as pool, patch.object(uvicorn.Server, 'shutdown', drain):
        response = pool.submit(requests.get, f'http://127.0.0.1:{rest_api_port}/slow', timeout=6)
        try:
            assert entered.wait(timeout=4)
        finally:
            stopping = pool.submit(api.stop)

        try:
            assert draining.wait(timeout=3)
            assert not stopping.done()
        finally:
            release.set()

        assert response.result().content == b'done'
        stopping.result()

    assert server.wake.is_set()
    assert task.dead and task.exception is None
    assert len(server.server_state.connections) == len(server.server_state.tasks) == 0


def test_shutdown_with_websocket(uninitialized_rotkehlchen, rest_api_port) -> None:
    """Uvicorn still sends a close frame to connected websocket clients."""
    api = create_api_server(uninitialized_rotkehlchen, rest_api_port)
    server, task = api.uvicorn_server, api.uvicorn_task
    assert server is not None and task is not None
    try:
        ws = create_connection(
            f'ws://127.0.0.1:{rest_api_port}/ws/',
            suppress_origin=True,
            timeout=4,
        )
    finally:
        api.stop()

    try:
        assert ws.recv() == ''
    finally:
        ws.close()

    assert task.dead and task.exception is None
    assert len(server.server_state.connections) == len(server.server_state.tasks) == 0


def test_shutdown_with_pending_transport(uninitialized_rotkehlchen, rest_api_port) -> None:
    """An accepted transport can still be closing while Uvicorn's connection set is empty."""
    api = create_api_server(uninitialized_rotkehlchen, rest_api_port)
    server, task = api.uvicorn_server, api.uvicorn_task
    assert server is not None and task is not None
    listener = server.servers[0]
    accepted, registered = Event(), Event()
    protocol = server.config.http_protocol_class
    connection_made = protocol.connection_made

    def delay_registration(self, transport):
        loop = asyncio.get_running_loop()

        def register_after_close() -> None:
            if listener.is_serving():
                loop.call_later(0.01, register_after_close)
                return

            connection_made(self, transport)
            registered.set()

        loop.call_later(0.01, register_after_close)
        accepted.set()

    with (
        patch.object(protocol, 'connection_made', delay_registration),
        socket.create_connection(('127.0.0.1', rest_api_port), timeout=3) as client,
    ):
        try:
            assert accepted.wait(timeout=3)
            assert len(server.server_state.connections) == 0
        finally:
            api.stop(timeout=2)

        assert registered.is_set()
        assert task.dead and task.exception is None
        assert client.recv(1) == b''
        assert len(server.server_state.connections) == len(server.server_state.tasks) == 0
