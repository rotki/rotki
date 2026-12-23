import logging
import re
import subprocess  # noqa: S404  # isolate logging configuration from the test runner
import sys
from http import HTTPStatus
from typing import Any
from unittest.mock import MagicMock

import pytest

from rotkehlchen.api.server import APIServer
from rotkehlchen.chain.evm.types import NodeName
from rotkehlchen.logging import (
    REDACTED_JSON_KEY_RE,
    RotkehlchenLogsAdapter,
    SensitiveProtocolFilter,
    redact_sensitive,
)
from rotkehlchen.types import ExchangePurgeType, SupportedBlockchain
from rotkehlchen.utils.redaction import redact_url


@pytest.mark.parametrize('level', [logging.DEBUG, logging.INFO])
def test_api_json_validation_independent_of_logging(
        caplog: pytest.LogCaptureFixture,
        level: int,
) -> None:
    """Invalid JSON must not turn a scoped deletion into a request to delete everything."""
    caplog.set_level(level, logger='rotkehlchen.api.server')
    rest_api = MagicMock(session_key=None)
    rest_api.session_is_for_another_user.return_value = False
    rest_api.session_usage.return_value.__enter__.return_value = True
    rest_api.clear_icons_cache.return_value = rest_api.purge_exchange_data.return_value = {
        'result': True, 'message': '',
    }
    client = APIServer(rest_api=rest_api, ws_notifier=MagicMock()).flask_app.test_client()
    invalid_json = {'result': None, 'message': 'Invalid JSON body', 'cause': 'invalid_input'}

    response = client.post(
        '/api/1/cache/icons/clear', data='{"entries":["ETH"', content_type='application/json',
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json == invalid_json
    rest_api.clear_icons_cache.assert_not_called()

    response = client.post(
        '/api/1/cache/icons/clear', data='{"entries":["ETH"', content_type='text/plain',
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json == invalid_json
    rest_api.clear_icons_cache.assert_not_called()

    assert client.post('/api/1/cache/icons/clear').status_code == HTTPStatus.OK
    rest_api.clear_icons_cache.assert_called_once_with(None)

    response = client.delete('/api/1/exchanges/data', content_type='application/json')
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json == invalid_json
    rest_api.purge_exchange_data.assert_not_called()

    # A bodyless request without a JSON content type is a valid explicit purge.
    assert client.delete('/api/1/exchanges/data').status_code == HTTPStatus.OK
    rest_api.purge_exchange_data.assert_called_once_with(
        location=None, data_type=ExchangePurgeType.ALL,
    )


def test_sensitive_key_redaction(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger(__name__)
    log = RotkehlchenLogsAdapter(logger)

    with caplog.at_level(logging.DEBUG):
        test_data: dict[str, Any] = {
            'json_data': {
                'password': 'secret',
                'new_password': 'newsecret',
                'old_password': 'oldsecret',
                'credentials': {
                    'endpoint': 'https://bank.example/fints',
                    'username': 'testuser',
                    'pin': 'secret-pin',
                },
                'other_field': 'safe',
            },
            'other_arg': 'value',
            'username': 'top-level-user',
        }
        log.debug('Test message', **test_data)
        assert "'password': '[REDACTED]'" in (log_record := caplog.records[0]).message
        assert "'new_password': '[REDACTED]'" in log_record.message
        assert "'old_password': '[REDACTED]'" in log_record.message
        assert "'credentials': '[REDACTED]'" in log_record.message
        assert 'testuser' not in log_record.message
        assert 'secret-pin' not in log_record.message
        assert 'top-level-user' not in log_record.message
        assert "'other_field': 'safe'" in log_record.message


def test_stdout_logtarget() -> None:
    result = subprocess.run(
        [sys.executable, '-c', """
import logging
from argparse import Namespace
from rotkehlchen.logging import configure_logging

configure_logging(Namespace(
    loglevel='INFO', logtarget='stdout', max_logfiles_num=5, logfromothermodules=True,
))
logging.getLogger('rotkehlchen').info('stdout logging regression')
logging.getLogger('uvicorn.error').info('third-party logging regression')
"""],
        capture_output=True,
        text=True,
        check=True,
    )
    assert 'stdout logging regression' in result.stdout
    assert 'stdout logging regression' not in result.stderr
    assert len(lines := result.stdout.splitlines()) == 2
    for line in lines:
        assert re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z \[core\] INFO ', line)
        assert '\x1b' not in line
    assert 'uvicorn.error third-party logging regression' in lines[1]


def test_fints_wire_logs_are_filtered() -> None:
    log_filter = SensitiveProtocolFilter()

    assert log_filter.filter(logging.LogRecord(
        name='fints.connection',
        level=logging.DEBUG,
        pathname='',
        lineno=0,
        msg='wire message containing user credentials',
        args=(),
        exc_info=None,
    )) is False
    assert log_filter.filter(logging.LogRecord(
        name='rotkehlchen.banks.fints',
        level=logging.DEBUG,
        pathname='',
        lineno=0,
        msg='safe connector message',
        args=(),
        exc_info=None,
    )) is True


def test_nested_and_result_redaction(caplog: pytest.LogCaptureFixture) -> None:
    """Secrets nested in dicts and lists are redacted in everything that is logged"""
    log = RotkehlchenLogsAdapter(logging.getLogger(__name__))
    with caplog.at_level(logging.DEBUG):
        log.debug(
            'Test message',
            json_data={'services': [{'name': 'etherscan', 'api_key': 'exchange-key'}]},
            result={'result': {'etherscan': {'api_key': 'echoed-key'}}, 'message': ''},
            other_arg={'API_KEY': 'other-key'},
        )

    message = caplog.records[0].message
    assert "'services': [{'name': 'etherscan', 'api_key': '[REDACTED]'}]" in message
    assert "'etherscan': {'api_key': '[REDACTED]'}" in message
    assert 'exchange-key' not in message
    assert 'echoed-key' not in message
    assert 'other-key' not in message  # every logged value is redacted, whatever the key's case


def test_redact_sensitive() -> None:
    data = {
        'name': 'kraken',
        'api_key': 'key',
        'api_secret': 'secret',
        'passphrase': 'phrase',
        'kraken_futures_api_key': 'futures key',
        'kraken_futures_api_secret': 'futures secret',
        'premium_api_key': 'premium key',
        'premium_api_secret': 'premium secret',
        'current_password': 'current',
        'access_token': 'access',
        'refresh_token': 'refresh',
        'nested': ({'password': 'pass', 'keep': 1},),
    }
    assert redact_sensitive(data) == {
        'name': 'kraken',
        'api_key': '[REDACTED]',
        'api_secret': '[REDACTED]',
        'passphrase': '[REDACTED]',
        'kraken_futures_api_key': '[REDACTED]',
        'kraken_futures_api_secret': '[REDACTED]',
        'premium_api_key': '[REDACTED]',
        'premium_api_secret': '[REDACTED]',
        'current_password': '[REDACTED]',
        'access_token': '[REDACTED]',
        'refresh_token': '[REDACTED]',
        'nested': ({'password': '[REDACTED]', 'keep': 1},),
    }
    assert data['api_key'] == 'key'  # the input is not modified

    # values that are not sensitive are preserved without unnecessary copying
    clean = {'entries': [{'asset': 'ETH', 'amount': '1'}], 'total': None}
    assert redact_sensitive(clean) is clean
    assert redact_sensitive(None) is None
    assert redact_sensitive(b'raw body') == b'raw body'

    # URL keys are redacted at any depth without modifying the input
    url_data = {'nodes': [{'endpoint': 'https://mainnet.infura.io/v3/SECRET', 'name': 'n1'}]}
    assert redact_sensitive(url_data) == {
        'nodes': [{'endpoint': 'https://mainnet.infura.io/[REDACTED]', 'name': 'n1'}],
    }
    assert url_data['nodes'][0]['endpoint'] == 'https://mainnet.infura.io/v3/SECRET'

    # raw JSON pre-check matches sensitive and URL keys while skipping clean payloads
    assert REDACTED_JSON_KEY_RE.search(b'{"result": {"entries": [{"asset": "ETH"}]}}') is None
    assert REDACTED_JSON_KEY_RE.search(b'{"result": {"cryptocompare": {"api_key": "k"}}}') is not None  # noqa: E501
    assert REDACTED_JSON_KEY_RE.search(b'{"result": {"Token": "k"}}') is not None
    assert REDACTED_JSON_KEY_RE.search(b'{"result": [{"endpoint" : "https://x/k"}]}') is not None


@pytest.mark.parametrize(('url', 'expected'), [
    ('https://mainnet.helius-rpc.com/?api-key=SECRET', 'https://mainnet.helius-rpc.com/?[REDACTED]'),
    ('https://mainnet.infura.io/v3/SECRET', 'https://mainnet.infura.io/[REDACTED]'),
    ('https://node.example/v2?key=/v2SECRET', 'https://node.example/[REDACTED]?[REDACTED]'),
    ('https://user:SECRET@node.example:8545', 'https://[REDACTED]@node.example:8545'),
    ('node.example/SECRET', 'node.example/[REDACTED]'),
    ('http://[SECRET', '[REDACTED]'),
    ('http://localhost:8545', 'http://localhost:8545'),
    ('localhost:8545', 'localhost:8545'),
    ('', ''),
])
def test_redact_url(url: str, expected: str) -> None:
    """Only the host of a url is kept, in the url itself, in errors and in a logged node"""
    assert redact_url(url) == expected
    assert 'SECRET' not in redact_url(url, f'401 Client Error: Unauthorized for url: {url}')
    node = NodeName(name='node', endpoint=url, owned=True, blockchain=SupportedBlockchain.ETHEREUM)
    assert 'SECRET' not in f'{node} {node!r} {[node]}'
    assert node.endpoint == url


def test_redact_url_in_connection_error() -> None:
    """Connection errors repeat only the path and the query of the url"""
    assert redact_url(
        'https://mainnet.infura.io/v3/SECRET',
        "HTTPSConnectionPool(host='mainnet.infura.io', port=443): Max retries exceeded with url: /v3/SECRET",  # noqa: E501
    ) == "HTTPSConnectionPool(host='mainnet.infura.io', port=443): Max retries exceeded with url: /[REDACTED]"  # noqa: E501
