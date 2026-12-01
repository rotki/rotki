from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import requests
from websocket import WebSocketBadStatusException, create_connection

from rotkehlchen.api.request_guards import host_is_loopback, origin_is_allowed
from rotkehlchen.api.server import cors_origin_patterns
from rotkehlchen.tests.utils.api import api_url_for

if TYPE_CHECKING:
    import re
    from collections.abc import Iterator

    from rotkehlchen.api.server import APIServer

REBOUND = 'rebind.attacker.example'


@pytest.mark.parametrize(('host', 'expected'), [
    ('127.0.0.1', True),
    ('127.0.0.1:4242', True),
    ('localhost', True),
    ('LOCALHOST:4141', True),
    ('[::1]', True),
    ('[::1]:4242', True),
    (f'{REBOUND}:4242', False),
    (REBOUND, False),
    ('localhost.attacker.example', False),
    ('127.0.0.1.attacker.example', False),
    ('attacker@localhost', False),
    ('127.0.0.2', False),
    ('0.0.0.0', False),  # noqa: S104  # a Host value under test, nothing binds it
    ('192.168.1.10:8080', False),
    ('[::1', False),
    ('', False),
    (None, False),
])
def test_host_is_loopback(host: str | None, expected: bool) -> None:
    assert host_is_loopback(host) is expected


@pytest.mark.parametrize(('origin', 'host', 'expected'), [
    ('app://localhost', '127.0.0.1:4141', True),  # a configured pattern
    ('http://localhost:5173', '127.0.0.1:4141', True),
    ('http://127.0.0.1:4242', '127.0.0.1:4242', True),  # same origin
    ('https://rotki.example', 'rotki.example', True),  # same origin behind TLS
    ('http://rotki.example', 'rotki.example:80', True),
    (f'http://{REBOUND}:4242', f'{REBOUND}:4242', True),  # only the Host check stops this
    ('https://attacker.example', '127.0.0.1:4242', False),
    ('http://127.0.0.1:4243', '127.0.0.1:4242', False),
    ('http://localhost.attacker.example', '127.0.0.1:4242', False),
    ('null', '127.0.0.1:4242', False),
    ('http://127.0.0.1:4242/path', '127.0.0.1:4242', False),
    ('http://127.0.0.1:notaport', '127.0.0.1:4242', False),
    ('http://', '', False),
    ('http://127.0.0.1:4242', None, False),
])
def test_origin_is_allowed(origin: str, host: str | None, expected: bool) -> None:
    cors = cors_origin_patterns(['app://localhost', 'http://localhost:*'])
    assert origin_is_allowed(origin=origin, host=host, cors_origins=cors) is expected


def test_origin_is_allowed_without_patterns() -> None:
    no_cors: list[re.Pattern[str]] = []
    assert origin_is_allowed('app://localhost', '127.0.0.1:4141', no_cors) is False


@contextmanager
def _loopback_hosts_only(api_server: APIServer) -> Iterator[None]:
    api_server.loopback_hosts_only = True
    try:
        yield
    finally:
        api_server.loopback_hosts_only = False


def test_loopback_hosts_only_refuses_a_rebound_host(rotkehlchen_api_server: APIServer) -> None:
    """With the desktop flag on, a request naming a foreign Host is refused before it
    reaches any view, even when its Origin equals that Host, as after DNS rebinding."""
    ping = api_url_for(rotkehlchen_api_server, 'pingresource')
    settings = api_url_for(rotkehlchen_api_server, 'settingsresource')
    rebound = {'Host': f'{REBOUND}:4242'}
    rebound_write = {**rebound, 'Origin': f'http://{REBOUND}:4242'}

    # control: without the flag the rebound request is served
    assert requests.get(ping, headers=rebound).status_code == HTTPStatus.OK

    with _loopback_hosts_only(rotkehlchen_api_server):
        for host in ('127.0.0.1', 'localhost:4242', '[::1]:4242'):
            assert requests.get(ping, headers={'Host': host}).status_code == HTTPStatus.OK
        assert requests.get(ping).status_code == HTTPStatus.OK

        response = requests.get(ping, headers=rebound)
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.json()['message'] == 'Requests to this host are not allowed'
        assert requests.head(ping, headers=rebound).status_code == HTTPStatus.FORBIDDEN
        assert requests.get(settings, headers=rebound).status_code == HTTPStatus.FORBIDDEN
        response = requests.put(
            settings,
            headers=rebound_write,
            json={'settings': {'ui_floating_precision': 4}},
        )
        assert response.status_code == HTTPStatus.FORBIDDEN

    settings_now = requests.get(settings).json()['result']
    assert settings_now['ui_floating_precision'] != 4


def _websocket_status(port: int, **kwargs: str | bool) -> int:
    """Open /ws with the given handshake headers; return 101 or the refusal status.

    websocket-client sends `Origin: http://<url host>` unless told otherwise, so a
    non-browser client is modelled with `suppress_origin=True`.
    """
    try:
        websocket = create_connection(f'ws://127.0.0.1:{port}/ws/', timeout=10, **kwargs)
    except WebSocketBadStatusException as e:
        return e.status_code
    websocket.close()
    return HTTPStatus.SWITCHING_PROTOCOLS


def test_websocket_handshake_checks_origin(
        rotkehlchen_api_server: APIServer,
        rest_api_port: int,
) -> None:
    """A browser page on another site can't subscribe to /ws, while the app and
    non-browser clients still can."""
    assert _websocket_status(
        rest_api_port,
        suppress_origin=True,
    ) == HTTPStatus.SWITCHING_PROTOCOLS
    assert _websocket_status(
        rest_api_port,
        origin=f'http://127.0.0.1:{rest_api_port}',
    ) == HTTPStatus.SWITCHING_PROTOCOLS
    assert _websocket_status(
        rest_api_port,
        origin='https://attacker.example',
    ) == HTTPStatus.FORBIDDEN
    assert _websocket_status(rest_api_port, origin='null') == HTTPStatus.FORBIDDEN

    rotkehlchen_api_server.cors_origins = cors_origin_patterns(['app://localhost'])
    try:
        assert _websocket_status(
            rest_api_port,
            origin='app://localhost',
        ) == HTTPStatus.SWITCHING_PROTOCOLS
    finally:
        rotkehlchen_api_server.cors_origins = []


def test_websocket_handshake_checks_host(
        rotkehlchen_api_server: APIServer,
        rest_api_port: int,
) -> None:
    """With the desktop flag on, a rebound page can't open /ws even same-origin."""
    rebound = {'host': f'{REBOUND}:{rest_api_port}', 'origin': f'http://{REBOUND}:{rest_api_port}'}
    assert _websocket_status(rest_api_port, **rebound) == HTTPStatus.SWITCHING_PROTOCOLS

    with _loopback_hosts_only(rotkehlchen_api_server):
        assert _websocket_status(rest_api_port, **rebound) == HTTPStatus.FORBIDDEN
        assert _websocket_status(
            rest_api_port,
            host=f'localhost:{rest_api_port}',
            origin=f'http://localhost:{rest_api_port}',
        ) == HTTPStatus.SWITCHING_PROTOCOLS
        assert _websocket_status(
            rest_api_port,
            host=f'{REBOUND}:{rest_api_port}',
            suppress_origin=True,
        ) == HTTPStatus.FORBIDDEN
