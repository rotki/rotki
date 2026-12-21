import contextlib
import gzip
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.utils.guarded_http import (
    LinkNotAllowedError,
    guarded_get,
    is_public_address,
    link_host,
)

REQUESTS: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        REQUESTS.append(f'{self.headers["host"].split(":")[0]}{self.path}')
        if self.path.startswith('/redirect/'):
            self.send_response(302)
            self.send_header('location', self.path.removeprefix('/redirect/'))
            self.send_header('content-length', '0')
            self.end_headers()
            return

        self.send_response(404 if self.path.startswith('/missing') else 200)
        self.send_header('content-type', 'application/json; charset=utf-8')
        if self.path == '/gzip':
            self.send_header('content-encoding', 'gzip')
        self.end_headers()
        if self.path == '/slow':
            with contextlib.suppress(OSError):  # the client does not wait for all of it
                for _ in range(20):
                    self.wfile.write(b'a')
                    self.wfile.flush()
                    time.sleep(0.05)
        elif self.path == '/gzip':
            self.wfile.write(gzip.compress(b'a' * 5000))
        elif self.path == '/large':
            self.wfile.write(b'a' * 5000)
        else:
            self.wfile.write(b'{"secret": 1}')

    def log_message(self, *args) -> None:
        """Do not write to stderr"""


@pytest.fixture(name='server')
def fixture_server():
    REQUESTS.clear()
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


@pytest.fixture(name='public_server')
def fixture_public_server(server):
    """Hosts in .example resolve to the local server, which counts as public"""
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        return original('127.0.0.1' if host.endswith('.example') else host, port, *args, **kwargs)

    with (
        patch('rotkehlchen.utils.guarded_http.socket.getaddrinfo', resolve),
        patch('rotkehlchen.utils.guarded_http.is_public_address', lambda x: x == '127.0.0.1'),
    ):
        yield server


@pytest.mark.parametrize(('address', 'is_public'), [
    ('1.1.1.1', True),
    ('2606:4700:4700::1111', True),
    ('127.0.0.1', False),
    ('10.0.0.1', False),
    ('172.16.0.1', False),
    ('192.168.1.1', False),
    ('169.254.169.254', False),  # metadata of cloud servers
    ('100.64.0.1', False),
    ('0.0.0.0', False),  # noqa: S104
    ('224.0.0.1', False),
    ('::1', False),
    ('fe80::1%eth0', False),
    ('fd00::1', False),
    ('::ffff:127.0.0.1', False),
    ('::ffff:1.1.1.1', True),
    ('2002:7f00:1::', False),  # 6to4 of 127.0.0.1
    ('64:ff9b::7f00:1', False),  # NAT64 of 127.0.0.1
    ('64:ff9b::101:101', True),
])
def test_is_public_address(address, is_public):
    assert is_public_address(address) is is_public


@pytest.mark.parametrize(('url', 'host'), [
    ('https://evil.example/x@opensea.io', 'evil.example'),
    ('https://opensea.io@evil.example/', 'evil.example'),
    ('https://OpenSea.io./x', 'opensea.io'),
    ('https:///x', ''),
    ('https://[::1', ''),
    ('nothing', ''),
])
def test_link_host(url, host):
    assert link_host(url) == host


@pytest.mark.parametrize('host', [
    'localhost', '127.0.0.1', '2130706433', '0x7f.1', '127.1', '[::1]', '[::ffff:127.0.0.1]',
    'router.local', 'localtest.example',
])
def test_local_hosts_get_no_request(server, host):
    """No way of naming the local machine reaches it, neither by a name that resolves to it"""
    original = socket.getaddrinfo
    with (
        patch('rotkehlchen.utils.guarded_http.socket.getaddrinfo', lambda _, *args, **kwargs: original('127.0.0.1', *args, **kwargs)),  # noqa: E501
        pytest.raises(RemoteError),
    ):
        guarded_get(f'http://{host}:{server}/', is_allowed=lambda _: True, max_size=1000)

    assert REQUESTS == []


def test_trusted_host_can_be_local(server):
    response = guarded_get(
        url=f'http://localhost:{server}/',
        is_allowed=lambda _: True,
        max_size=1000,
        trusted_host='localhost',
    )
    assert response == (b'{"secret": 1}', 'application/json')


def test_redirects(public_server):
    """Each redirect has to be allowed and can't lead to the local network"""
    base = f'http://a.example:{public_server}/redirect/'
    assert guarded_get(f'{base}http://b.example:{public_server}/', is_allowed=lambda _: True, max_size=1000).content == b'{"secret": 1}'  # noqa: E501
    assert [x.split('/')[0] for x in REQUESTS] == ['a.example', 'b.example']

    REQUESTS.clear()
    with pytest.raises(LinkNotAllowedError) as error:
        guarded_get(f'{base}http://b.example:{public_server}/', is_allowed=lambda x: link_host(x) == 'a.example', max_size=1000)  # noqa: E501
    assert error.value.host == 'b.example'
    assert len(REQUESTS) == 1

    for target in (f'http://localhost:{public_server}/', 'file:///etc/passwd'):
        REQUESTS.clear()
        with pytest.raises(RemoteError):
            guarded_get(base + target, is_allowed=lambda _: True, max_size=1000)
        assert len(REQUESTS) == 1

    with pytest.raises(RemoteError, match='Too many redirects'):
        guarded_get(base + '/redirect/' * 5, is_allowed=lambda _: True, max_size=1000)


def test_dns_is_resolved_once(server):
    """The DNS server can't give a public address for the check and a local one to connect"""
    answers = [
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.1', server))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', server))],
    ]
    connected = []
    with (
        patch('rotkehlchen.utils.guarded_http.socket.getaddrinfo', side_effect=answers) as resolve,
        patch('rotkehlchen.utils.guarded_http.is_public_address', lambda x: x == '192.0.2.1'),
        patch('rotkehlchen.utils.guarded_http.socket.socket.connect', lambda _, address: connected.append(address) or (_ for _ in ()).throw(OSError)),  # noqa: E501
        pytest.raises(RemoteError),
    ):
        guarded_get(f'http://a.example:{server}/', is_allowed=lambda _: True, max_size=1000)

    assert resolve.call_count == 1
    assert connected == [('192.0.2.1', server)]


def test_limits(public_server):
    base = f'http://a.example:{public_server}'
    for path in ('large', 'gzip'):  # the limit is of the uncompressed data
        assert guarded_get(f'{base}/{path}', is_allowed=lambda _: True, max_size=5000).content == b'a' * 5000  # noqa: E501
        with pytest.raises(RemoteError, match='larger than'):
            guarded_get(f'{base}/{path}', is_allowed=lambda _: True, max_size=1000)

    with (
        patch('rotkehlchen.utils.guarded_http.MAX_TOTAL_SECONDS', 0.1),
        pytest.raises(RemoteError, match='too long'),
    ):
        guarded_get(f'{base}/slow', is_allowed=lambda _: True, max_size=1000)

    with pytest.raises(RemoteError) as error:
        guarded_get(f'{base}/missing?token=1', is_allowed=lambda _: True, max_size=1000)
    assert error.value.error_code == 404
    assert 'secret' not in str(error.value)
    assert 'token' not in str(error.value)
