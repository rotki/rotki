import asyncio
import selectors
from http import HTTPStatus
from typing import Any

import requests

from rotkehlchen.mcp.backend import configure_backend
from rotkehlchen.mcp.tools import info as info_tool


class MockResponse:
    def __init__(
            self,
            payload: dict[str, Any],
            status_code: HTTPStatus = HTTPStatus.OK,
            text: str = '',
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.text = text

    def json(self) -> dict[str, Any]:
        return self.payload


def test_info_should_return_backend_info(monkeypatch) -> None:
    def mock_get_info() -> dict[str, Any]:
        return {
            'mcp': {
                'version': '1.2.3',
            },
            'backend': {
                'connected': True,
                'unlocked': True,
                'url': 'http://127.0.0.1:4242/api/1',
                'message': None,
            },
        }

    monkeypatch.setattr(info_tool, 'get_info', mock_get_info)

    # The gevent test wrapper can patch out kqueue on macOS while asyncio's default
    # selector still tries to use it, so force SelectSelector instead of asyncio.run().
    loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
    try:
        assert loop.run_until_complete(info_tool.info()) == {
            'mcp': {
                'version': '1.2.3',
            },
            'backend': {
                'connected': True,
                'unlocked': True,
                'url': 'http://127.0.0.1:4242/api/1',
                'message': None,
            },
        }
    finally:
        loop.close()


def test_get_info_should_report_unlocked_backend(monkeypatch) -> None:
    def mock_get(url: str, **kwargs: Any) -> MockResponse:
        if url.endswith('/ping'):
            return MockResponse({'result': True, 'message': ''})
        if url.endswith('/users'):
            return MockResponse({'result': {'alice': 'loggedin'}, 'message': ''})
        if url.endswith('/settings'):
            return MockResponse({'result': {'mcp_privacy_mode': 'strict'}})
        return MockResponse({
            'result': {'version': {'our_version': '1.2.3'}},
            'message': '',
        })

    monkeypatch.setattr(requests, 'get', mock_get)

    configure_backend(base_url='http://backend/api/1', timeout=5)
    result = info_tool.get_info()

    assert result['backend'] == {
        'url': 'http://backend/api/1',
        'connected': True,
        'unlocked': True,
        'message': None,
        'version': '1.2.3',
    }
    assert isinstance(result['mcp']['version'], str)
    assert result['privacy_mode'] == 'strict'


def test_get_info_should_report_locked_backend(monkeypatch) -> None:
    def mock_get(url: str, **kwargs: Any) -> MockResponse:
        if url.endswith('/users'):
            return MockResponse({'result': {'alice': 'loggedout'}, 'message': ''})
        return MockResponse({'result': True, 'message': ''})

    monkeypatch.setattr(requests, 'get', mock_get)

    configure_backend(base_url='http://backend/api/1', timeout=5)
    result = info_tool.get_info()

    assert result['backend']['connected'] is True
    assert result['privacy_mode'] is None
    assert result['backend']['unlocked'] is False
    assert result['backend']['message'] == (
        'rotki backend is reachable but no user database is unlocked'
    )


def test_get_info_should_report_connection_failure(monkeypatch) -> None:
    def mock_get(url: str, **kwargs: Any) -> MockResponse:
        raise requests.exceptions.ConnectionError('connection refused')

    monkeypatch.setattr(requests, 'get', mock_get)

    configure_backend(base_url='http://backend/api/1', timeout=5)
    result = info_tool.get_info()

    assert result['backend']['connected'] is False
    assert result['backend']['unlocked'] is False
    assert 'Could not connect to rotki backend' in str(result['backend']['message'])


def test_info_never_falls_back_to_configured_mode(monkeypatch) -> None:
    monkeypatch.setattr(info_tool, '_get_backend_status', lambda: {'unlocked': True})

    def unavailable() -> None:
        raise info_tool.BackendQueryError('settings unavailable')

    monkeypatch.setattr(info_tool, 'sync_privacy_mode', unavailable)
    result = info_tool.get_info()
    assert result['privacy_mode'] is None
    assert result['backend']['message'] == (
        'Cannot verify the active privacy mode. Check rotki and retry.'
    )
