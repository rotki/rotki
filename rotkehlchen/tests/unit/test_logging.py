import logging
from typing import TYPE_CHECKING

from rotkehlchen.logging import RotkehlchenLogsAdapter, redact_sensitive

if TYPE_CHECKING:
    import pytest


def test_sensitive_key_redaction(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger(__name__)
    log = RotkehlchenLogsAdapter(logger)

    with caplog.at_level(logging.DEBUG):
        log.debug(
            'Test message',
            json_data={
                'username': 'testuser',
                'password': 'secret',
                'new_password': 'newsecret',
                'old_password': 'oldsecret',
                'other_field': 'safe',
            },
            other_arg='value',
        )
        assert "'password': '[REDACTED]'" in (log_record := caplog.records[0]).message
        assert "'new_password': '[REDACTED]'" in log_record.message
        assert "'old_password': '[REDACTED]'" in log_record.message


def test_nested_and_result_redaction(caplog: pytest.LogCaptureFixture) -> None:
    """Secrets nested in dicts and lists are redacted, in request bodies and in results"""
    log = RotkehlchenLogsAdapter(logging.getLogger(__name__))
    with caplog.at_level(logging.DEBUG):
        log.debug(
            'Test message',
            json_data={'services': [{'name': 'etherscan', 'api_key': 'exchange-key'}]},
            result={'result': {'etherscan': {'api_key': 'echoed-key'}}, 'message': ''},
            other_arg={'api_key': 'not-a-request-body'},
        )

    message = caplog.records[0].message
    assert "'services': [{'name': 'etherscan', 'api_key': '[REDACTED]'}]" in message
    assert "'etherscan': {'api_key': '[REDACTED]'}" in message
    assert 'exchange-key' not in message
    assert 'echoed-key' not in message
    assert 'not-a-request-body' in message  # only request bodies and results are redacted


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

    # containers without secrets come back as the same objects, so nothing is copied
    clean = {'entries': [{'asset': 'ETH', 'amount': '1'}], 'total': None}
    assert redact_sensitive(clean) == clean
    assert redact_sensitive(None) is None
    assert redact_sensitive(b'raw body') == b'raw body'
