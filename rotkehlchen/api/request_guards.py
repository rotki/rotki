"""Checks on where a browser request comes from.

Shared by the Flask request hook and the ASGI websocket handshake, which Flask never
sees, so both apply the same rules. The loopback rule is the one starling's proxy
(`host_is_loopback` in starling-proxy) and colibri (`request_guard.rs`) apply; keep
the three in step.
"""
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import re
    from collections.abc import Sequence

LOOPBACK_HOSTNAMES: Final = frozenset({'localhost', '127.0.0.1', '::1'})


def host_is_loopback(host: str | None) -> bool:
    """Return whether a `Host` header names a loopback address.

    The port is not compared. A DNS-rebinding page can only send its own hostname,
    so the name alone is what tells it apart from the app, while a forwarding hop on
    this machine keeps the `Host` it was addressed by, which carries its own port.
    A missing or unparsable `Host` is not loopback.
    """
    if not host or '@' in host:
        return False
    try:
        hostname = urlsplit(f'//{host}').hostname
    except ValueError:
        return False
    return hostname in LOOPBACK_HOSTNAMES


def origin_is_allowed(
        origin: str,
        host: str | None,
        cors_origins: Sequence[re.Pattern[str]],
) -> bool:
    """Return whether a request's origin can access this API.

    An origin passes when it matches the same `--api-cors` patterns flask-cors uses,
    or when it names the API's own host and port.
    """
    if any(pattern.match(origin) for pattern in cors_origins):
        return True

    try:
        parsed_origin = urlsplit(origin)
        parsed_host = urlsplit(f'//{host or ""}')
        default_port = 443 if (scheme := parsed_origin.scheme.casefold()) == 'https' else 80
        origin_port = parsed_origin.port or default_port
        host_port = parsed_host.port or default_port
    except ValueError:
        return False

    if (
            scheme not in ('http', 'https') or
            parsed_origin.path or
            parsed_origin.query or
            parsed_origin.fragment
    ):
        return False

    origin_host = (parsed_origin.hostname or '').casefold()
    request_host = (parsed_host.hostname or '').casefold()
    return (
        origin_host != '' and
        origin_host == request_host and
        origin_port == host_port
    )
