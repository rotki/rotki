import base64
import json
from unittest.mock import patch

import pytest

from rotkehlchen.chain.evm.nft_links import (
    fetch_image,
    fetch_nft_metadata,
    is_https_link_allowed,
    is_missing_metadata_error,
    normalize_nft_link,
)
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.utils.guarded_http import GuardedResponse, LinkNotAllowedError

CID = 'QmPbxeGcXhYQQNgsC6a36dDyYUcHgMLnGKnF8pVFmGsvqi'
CID_V1 = 'bafkreiadpakefxttuc5ry74hoswmlcp7ju5tq25lyghw2epa64u4nag3k4'


@pytest.fixture(name='whitelist')
def fixture_whitelist():
    CachedSettings().update_entry('nft_media_policy', 'whitelisted')
    CachedSettings().update_entry('nft_media_whitelist', ['opensea.io'])
    yield
    CachedSettings().reset()


@pytest.mark.parametrize(('link', 'expected'), [
    (f'ipfs://{CID}/1', f'ipfs://{CID}/1'),
    (f'ipfs://ipfs/{CID_V1}', f'ipfs://{CID_V1}'),
    (CID, f'ipfs://{CID}'),
    (f'https://gateway.example/ipfs/{CID}/a b.png?x=1', f'ipfs://{CID}/a%20b.png'),
    (f'ipfs://{CID}/Name #1.png', f'ipfs://{CID}/Name%20%231.png'),
    (f'ipfs://{CID}/a%20b.png', f'ipfs://{CID}/a%20b.png'),
    (f'ipfs://{CID}/../../api', None),
    (f'ipfs://{CID}/%2e%2e/api', None),
    ('ipfs://notacid/1', None),
    ('https://gateway.example/ipfs/notacid', 'https://gateway.example/ipfs/notacid'),
    ('ar://abc/1.png', 'https://arweave.net/abc/1.png'),
    ('data:application/json,{}', 'data:application/json,{}'),
    ('javascript:alert(1)', None),
    ('file:///etc/passwd', None),
    ('ftp://example.com/1', None),
    pytest.param('https://example.com/' + 'a' * 3000, None, id='oversized-url'),
    ('', None),
    (None, None),
    ({'a': 1}, None),
])
def test_normalize_nft_link(link, expected):
    assert normalize_nft_link(link) == expected


@pytest.mark.parametrize(('url', 'whitelisted', 'any_domain'), [
    ('https://opensea.io/1', True, True),
    ('https://api.opensea.io/1', True, True),
    ('https://arweave.net/1', True, True),
    ('https://x.arweave.net/1', True, True),
    ('https://notopensea.io/1', False, True),
    ('https://opensea.io.evil.example/1', False, True),
    ('https://evil.example/x@opensea.io', False, True),
    ('https://opensea.io@evil.example/', False, True),
])
@pytest.mark.usefixtures('whitelist')
def test_is_https_link_allowed(url, whitelisted, any_domain):
    assert is_https_link_allowed(url) is whitelisted
    CachedSettings().update_entry('nft_media_policy', 'all')
    assert is_https_link_allowed(url) is any_domain


@pytest.mark.parametrize('url', ['http://opensea.io/1', 'ftp://opensea.io/1'])
def test_unsupported_link_is_not_one_to_allow(url):
    """Test that it is an error that the user can't fix, other than a domain to allow. It is also
    checked for each redirect."""
    with pytest.raises(RemoteError) as e:
        is_https_link_allowed(url)
    assert is_missing_metadata_error(e.value)


def test_fetch_image_only_from_https():
    """Test that an image is read from any https server, but never from a http one, which is
    also checked for each redirect"""
    checks = []

    def mock_get(url, is_allowed, max_size):
        assert is_allowed(url)
        checks.append(is_allowed)
        return GuardedResponse(b'image', 'image/png')

    with patch('rotkehlchen.chain.evm.nft_links.guarded_get', mock_get):
        assert fetch_image('https://evil.example/1.png') == b'image'
        with pytest.raises(RemoteError):
            fetch_image('http://evil.example/1.png')

    with pytest.raises(RemoteError):  # a redirect to http
        checks[0]('http://evil.example/1.png')


@pytest.mark.parametrize('link', [
    'data:application/json;base64,' + base64.b64encode(b'{"name": "100% \xc3\xa9"}').decode(),
    'data:application/json;base64,' + base64.b64encode(b'{"name": "100% \xc3\xa9"}').decode().rstrip('='),  # noqa: E501
    'data:application/json;utf8,{"name": "100% é"}',
    'data:application/json,%7B%22name%22%3A%20%22100%25%20%C3%A9%22%7D',
])
def test_metadata_on_chain(link):
    assert fetch_nft_metadata(link) == {'name': '100% é'}


@pytest.mark.parametrize('link', [
    'data:application/json;base64,!!',
    'data:application/json',
    'data:,[1]',
    pytest.param('data:,' + '[' * 100000, id='deeply-nested-json'),
])
def test_invalid_metadata(link):
    with pytest.raises(RemoteError):
        fetch_nft_metadata(link)


@pytest.mark.usefixtures('whitelist')
def test_fetch_nft_metadata():
    """Only IPFS and allowed servers get a request"""
    requested = []

    def mock_get(url, is_allowed, max_size, trusted_host=None):
        if not is_allowed(url):
            raise LinkNotAllowedError(url)
        requested.append((url, trusted_host))
        return GuardedResponse(json.dumps({'name': url}).encode(), 'application/json')

    CachedSettings().update_entry('ipfs_gateway', 'http://localhost:8080')
    with (
        patch('rotkehlchen.chain.evm.nft_links.guarded_get', mock_get),
        patch('rotkehlchen.externalapis.ipfs.guarded_get', mock_get),
    ):
        fetch_nft_metadata(f'ipfs://{CID}/1')
        fetch_nft_metadata('https://api.opensea.io/1')
        with pytest.raises(LinkNotAllowedError) as error:
            fetch_nft_metadata('https://evil.example/1')

    assert error.value.host == 'evil.example'
    assert requested == [
        (f'http://localhost:8080/ipfs/{CID}/1', 'localhost'),
        ('https://api.opensea.io/1', None),
    ]
