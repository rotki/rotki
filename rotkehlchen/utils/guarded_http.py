"""HTTP requests to links that a stranger wrote, such as the ones in the metadata of NFTs.

rotki runs on the machine of the user, so such a link could make it send requests to other
programs there or in the local network. It could also never stop sending data.
"""
import logging
import re
import socket
import time
from http import HTTPStatus
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError

from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_status
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

    from urllib3.poolmanager import PoolManager

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

MAX_REDIRECTS: Final = 3
MAX_TOTAL_SECONDS: Final = 60
READ_CHUNK_SIZE: Final = 65536
NUMERIC_LABEL_RE: Final = re.compile(r'0x[0-9a-f]*|\d+')
NAT64_NETWORK: Final = IPv6Network('64:ff9b::/96')


class UnsafeAddressError(OSError):
    """The host is, or resolves to, an address that is not on the public internet"""


class LinkNotAllowedError(RemoteError):
    """The caller does not allow requests to this link. Nothing was sent to its host."""

    def __init__(self, url: str) -> None:
        super().__init__('The link is not allowed', cause=FailureCause.INVALID_INPUT)
        self.host = link_host(url)


class GuardedResponse(NamedTuple):
    content: bytes
    content_type: str


def link_host(url: str) -> str:
    """The lower case host that requests to the url go to, or an empty string if it has none"""
    try:
        host = urlsplit(requests.Request('GET', url).prepare().url or '').hostname
    except (requests.RequestException, ValueError):
        return ''

    return host.rstrip('.').lower() if isinstance(host, str) else ''


def is_public_address(address: str) -> bool:
    try:
        ip: IPv4Address | IPv6Address = ip_address(address.split('%', maxsplit=1)[0])
    except ValueError:
        return False

    if isinstance(ip, IPv6Address):  # these addresses carry an IPv4 one, to which they lead
        if (embedded := ip.ipv4_mapped or ip.sixtofour) is not None:
            ip = embedded
        elif ip in NAT64_NETWORK:
            ip = IPv4Address(int(ip) & 0xffffffff)

    return ip.is_global and not ip.is_multicast


def _connect_to_public_address(host: str, port: int, timeout: Any) -> socket.socket:
    """Resolve the host once and connect to an address that was checked. Resolving it again to
    connect would let the DNS server give a public address for the check and another one after it.

    May raise:
    - UnsafeAddressError if none of the addresses is public
    - OSError if connecting failed
    """
    error: OSError = UnsafeAddressError(f'{host} has no public address')
    for family, kind, protocol, _, address in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):  # noqa: E501
        if not is_public_address(str(address[0])):
            continue

        connection = socket.socket(family, kind, protocol)
        try:
            if isinstance(timeout, int | float):
                connection.settimeout(timeout)
            connection.connect(address)
        except OSError as e:
            connection.close()
            error = e
        else:
            return connection

    raise error


class _GuardedHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_to_public_address(self.host, self.port, self.timeout)


class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_to_public_address(self.host, self.port, self.timeout)


class _GuardedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


class _GuardedAdapter(HTTPAdapter):
    """Only connects to public addresses, unless the user has set a proxy. Then the proxy resolves
    the host, and going around it would show the address that it may be there to hide."""

    poolmanager: PoolManager

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {  # type: ignore[attr-defined]  # old stubs
            'http': _GuardedHTTPConnectionPool,
            'https': _GuardedHTTPSConnectionPool,
        }


def _is_local_name(host: str) -> bool:
    """Whether the host names a local address without resolving it, which a proxy would do"""
    try:
        ip_address(host)
    except ValueError:
        # no public name is without a dot or ends in a number. The latter is a way to write an IP
        return (
            '.' not in host or
            host.endswith(('.localhost', '.local', '.internal')) or
            NUMERIC_LABEL_RE.fullmatch(host.rsplit('.', maxsplit=1)[-1]) is not None
        )

    return not is_public_address(host)


def _read_body(response: requests.Response, max_size: int, deadline: float) -> bytes:
    """May raise RemoteError if there is too much data or it takes too long to arrive"""
    body = bytearray()
    response.raw.decode_content = True  # some servers compress it also when not asked to
    # read1 returns what has arrived. Waiting for a full chunk would let a slow server hold it
    while len(chunk := response.raw.read1(READ_CHUNK_SIZE)) != 0:  # type: ignore[union-attr]  # old stubs
        body += chunk
        if len(body) > max_size:
            raise RemoteError(f'Response is larger than {max_size} bytes', cause=FailureCause.BAD_DATA)  # noqa: E501
        if time.monotonic() > deadline:
            raise RemoteError('Response took too long', cause=FailureCause.NETWORK)

    return bytes(body)


def guarded_get(
        url: str,
        is_allowed: Callable[[str], bool],
        max_size: int,
        trusted_host: str | None = None,
) -> GuardedResponse:
    """Get the content of a link that rotki got from a stranger.

    `is_allowed` is asked for the link and for each redirect, before anything is sent to the host.
    `trusted_host` is a host that the user has set, and can have a local address.

    The errors never have the url, since it may hold an access token of the user, nor the
    response, since a stranger wrote it.

    May raise:
    - LinkNotAllowedError if the link or a redirect is not allowed
    - RemoteError if there is a problem with the request or its response
    """
    deadline = time.monotonic() + MAX_TOTAL_SECONDS
    with requests.Session() as session:
        session.auth = lambda request: request  # else a .netrc entry of the user is sent
        guarded = _GuardedAdapter()
        for _ in range(MAX_REDIRECTS + 1):
            if not is_allowed(url):
                raise LinkNotAllowedError(url)

            if (host := link_host(url)) == '' or urlsplit(url).scheme.lower() not in {'http', 'https'}:  # noqa: E501
                raise RemoteError('Invalid link', cause=FailureCause.BAD_DATA)

            if is_trusted := host == trusted_host:
                session.mount('http://', HTTPAdapter())
                session.mount('https://', HTTPAdapter())
            else:
                session.mount('http://', guarded)
                session.mount('https://', guarded)
                if _is_local_name(host):
                    raise RemoteError(f'{host} is not a public host', cause=FailureCause.BAD_DATA)

            session.cookies.clear()
            try:
                with session.get(
                    url,
                    timeout=CachedSettings().get_timeout_tuple(),
                    allow_redirects=False,
                    stream=True,
                    # compressed data can be a lot larger than what arrives
                    headers={'Accept-Encoding': 'identity'},
                ) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers['location'])
                        continue

                    if response.status_code != HTTPStatus.OK:
                        raise RemoteError(
                            f'{host} answered with status code {response.status_code}',
                            cause=cause_for_status(response.status_code),
                            error_code=response.status_code,
                        )

                    return GuardedResponse(
                        content=_read_body(response, max_size=max_size, deadline=deadline),
                        content_type=response.headers.get('content-type', '').split(';')[0].strip().lower(),  # noqa: E501
                    )
            except (requests.RequestException, HTTPError, OSError, ValueError) as e:
                # the message can have the url. The type of the error is enough to tell the reason
                log.debug('Request to %s host %s failed with %s', 'trusted' if is_trusted else 'untrusted', host, type(e).__name__)  # noqa: E501
                raise RemoteError(
                    f'Request to {host} failed with {type(e).__name__}',
                    cause=FailureCause.NETWORK,
                ) from e

    raise RemoteError('Too many redirects', cause=FailureCause.BAD_DATA)
