import logging
from http import HTTPStatus
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.alchemy import Alchemy
from rotkehlchen.externalapis.defillama import Defillama
from rotkehlchen.types import ApiKey

API_KEY = ApiKey('price-api-key-not-for-logs')


@pytest.mark.parametrize(('oracle', 'query'), [
    (Alchemy, {'verb': 'GET', 'endpoint': 'by-symbol'}),
    (Defillama, {'module': 'prices'}),
])
@pytest.mark.parametrize('status_code', [
    None,  # the connection fails
    HTTPStatus.TOO_MANY_REQUESTS,
    HTTPStatus.UNAUTHORIZED,
])
def test_key_in_url_is_not_logged(
        oracle: type[Alchemy | Defillama],
        query: dict[str, Any],
        status_code: HTTPStatus | None,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """These apis take the key in the url path. It has to stay out of the logs and out of the
    errors, which get logged by the callers."""
    def mock_request(url: str, **kwargs: object) -> MagicMock:
        assert API_KEY in url
        if status_code is None:
            raise requests.ConnectionError(f'Max retries exceeded with url: {url}')
        return MagicMock(status_code=status_code, url=url, text='error')

    caplog.set_level(logging.DEBUG)
    with (
        patch.object(oracle, '_get_api_key', return_value=API_KEY),
        patch('requests.Session.get', side_effect=mock_request),
        patch('requests.Session.request', side_effect=mock_request),
        pytest.raises(RemoteError) as error,
    ):
        oracle(database=MagicMock())._query(**query)

    assert 'Querying' in caplog.text
    assert API_KEY not in caplog.text
    assert API_KEY not in str(error.value)
