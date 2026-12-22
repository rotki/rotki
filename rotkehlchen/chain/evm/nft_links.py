"""The links in NFTs to their metadata and images, and which of them rotki may follow"""
import base64
import binascii
import json
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote, unquote, unquote_to_bytes, urlsplit

from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.ipfs import IPFSGateway
from rotkehlchen.utils.guarded_http import guarded_get, link_host

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_METADATA_SIZE: Final = 4 * 1024 * 1024  # some collections keep 1.6 MB for each NFT on chain
MAX_IMAGE_SIZE: Final = 10 * 1024 * 1024
MAX_LINK_LENGTH: Final = 2048
IPFS_PREFIX: Final = 'ipfs://'
DATA_PREFIX: Final = 'data:'
ARWEAVE_HOST: Final = 'arweave.net'
CID_RE: Final = re.compile(r'(Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{58,120})((?:/.*)?)', re.DOTALL)


def _normalize_ipfs_path(path: str) -> str | None:
    """Returns the percent-encoded path of a file in IPFS, or None if it isn't one.

    The path is put in the url of a gateway, so it must not be able to lead anywhere else there.
    """
    if (match := CID_RE.fullmatch(path.split('?', maxsplit=1)[0])) is None:
        return None

    segments = [x for x in unquote(match.group(2)).split('/') if x != '']
    if '..' in segments or '.' in segments:
        return None

    return '/'.join((match.group(1), *(quote(x, safe='') for x in segments)))


def normalize_nft_link(link: Any) -> str | None:
    """Returns the link in one of the forms data:, ipfs://<cid>/<path>, https:// or http://, or
    None if it is of another kind.

    Links to an IPFS gateway are turned to ipfs:// ones. Their file is the same in all gateways,
    so there is no need to contact the one that the creator of the NFT chose.
    """
    if not isinstance(link, str):
        return None

    link = link.strip()
    if (lower_link := link[:16].lower()).startswith(DATA_PREFIX):
        return link

    if len(link) > MAX_LINK_LENGTH:
        return None

    ipfs_path = None
    if lower_link.startswith(IPFS_PREFIX):
        ipfs_path = link[len(IPFS_PREFIX):].removeprefix('ipfs/')
    elif CID_RE.fullmatch(link) is not None:
        ipfs_path = link

    if ipfs_path is not None:
        path = _normalize_ipfs_path(ipfs_path)
        return f'{IPFS_PREFIX}{path}' if path is not None else None

    if lower_link.startswith('ar://'):
        return f'https://{ARWEAVE_HOST}/{link[len("ar://"):]}'

    if not lower_link.startswith(('https://', 'http://')) or link_host(link) == '':
        return None

    try:
        url_path = urlsplit(link).path
    except ValueError:
        return None

    if url_path.startswith('/ipfs/') and (path := _normalize_ipfs_path(url_path[len('/ipfs/'):])) is not None:  # noqa: E501
        return f'{IPFS_PREFIX}{path}'

    return link


def is_domain_allowed(host: str) -> bool:
    """Whether the user allows to load metadata and images of NFTs from the given host.

    An entry of the whitelist covers its subdomains. Keep in step with isServerAllowed in the
    frontend, which applies the same setting to images.
    """
    settings = CachedSettings().get_settings()
    return settings.nft_media_policy == 'all' or any(
        host == domain or host.endswith(f'.{domain}')
        for domain in settings.nft_media_whitelist
    )


def _is_https_link(url: str) -> bool:
    """Returns True, or raises RemoteError if it is not a https link. Those are never followed, so
    unlike for a domain that is not allowed there is nothing that the user could allow.
    """
    if not url.lower().startswith('https://'):
        raise RemoteError('Only https links are supported', cause=FailureCause.BAD_DATA)

    return True


def is_https_link_allowed(url: str) -> bool:
    """Whether the server of the link can be contacted. Everybody can store files in Arweave, and
    its gateway is not of the creator of the NFT, so it always can.

    May raise RemoteError if it is not a https link.
    """
    _is_https_link(url)
    host = link_host(url)
    return host == ARWEAVE_HOST or host.endswith(f'.{ARWEAVE_HOST}') or is_domain_allowed(host)


def decode_data_link(link: str) -> tuple[str, bytes]:
    """Returns the mime type and the content of a data: link.

    May raise ValueError if it is malformed.
    """
    header, separator, data = link[len(DATA_PREFIX):].partition(',')
    if separator == '':
        raise ValueError('data link without content')

    mime_type, *parameters = (x.strip().lower() for x in header.split(';'))
    if 'base64' not in parameters:
        return mime_type, unquote_to_bytes(data)

    data = re.sub(r'\s', '', unquote(data)).replace('-', '+').replace('_', '/').rstrip('=')
    try:
        return mime_type, base64.b64decode(data + '=' * (-len(data) % 4), validate=True)
    except binascii.Error as e:
        raise ValueError(f'data link with invalid base64: {e!s}') from e


def _parse_metadata(content: str | bytes) -> dict[str, Any]:
    """May raise ValueError"""
    try:
        metadata = json.loads(content, strict=False)  # there are raw newlines in some of them
    except RecursionError as e:
        raise ValueError('NFT metadata is nested too deeply') from e

    if not isinstance(metadata, dict):
        raise ValueError('NFT metadata is not a json object')

    return metadata


def fetch_nft_metadata(
        link: str,
        is_allowed: Callable[[str], bool] = is_https_link_allowed,
) -> dict[str, Any]:
    """Get the metadata of an NFT from its normalized link.

    May raise:
    - LinkNotAllowedError if the user doesn't allow the server of the link, or one to which it
    redirects. Nothing is sent to it.
    - RemoteError if there is a problem with the request. For metadata that is missing, not
    valid or in a link that is not supported its cause is NOT_FOUND or BAD_DATA.
    """
    try:
        if link[:len(DATA_PREFIX)].lower() == DATA_PREFIX:
            if len(link) > MAX_METADATA_SIZE:
                raise ValueError('NFT metadata is too large')

            try:  # not all contracts escape what they return, so a % may only be a %
                return _parse_metadata(link.partition(',')[2])
            except ValueError:
                return _parse_metadata(decode_data_link(link)[1])

        if link.startswith(IPFS_PREFIX):
            return _parse_metadata(IPFSGateway(
                custom_gateway=CachedSettings().get_settings().ipfs_gateway,
            ).query_untrusted_file(path=link[len(IPFS_PREFIX):], max_size=MAX_METADATA_SIZE))

        return _parse_metadata(guarded_get(
            url=link,
            is_allowed=is_allowed,
            max_size=MAX_METADATA_SIZE,
        ).content)
    except ValueError as e:  # json and unicode errors are too
        raise RemoteError(f'Invalid NFT metadata: {type(e).__name__}', cause=FailureCause.BAD_DATA) from e  # noqa: E501


def fetch_image(link: str) -> bytes:
    """Get the image of a normalized link, from any https server. Not for the NFTs that the user
    holds, since everybody can send one, but for what the user asked to see.

    May raise RemoteError
    """
    if link[:len(DATA_PREFIX)].lower() == DATA_PREFIX:
        try:
            mime_type, content = decode_data_link(link)
        except ValueError as e:
            raise RemoteError(f'Invalid image: {e!s}', cause=FailureCause.BAD_DATA) from e
    elif link.startswith(IPFS_PREFIX):
        return IPFSGateway(
            custom_gateway=CachedSettings().get_settings().ipfs_gateway,
        ).query_untrusted_file(path=link[len(IPFS_PREFIX):], max_size=MAX_IMAGE_SIZE)
    else:
        content, mime_type = guarded_get(
            url=link,
            is_allowed=_is_https_link,  # also asked for each redirect
            max_size=MAX_IMAGE_SIZE,
        )

    # cloudflare removes the content type and sets it to null
    if mime_type != 'null' and not mime_type.startswith('image/'):
        raise RemoteError(f'Got content of type {mime_type} instead of an image', cause=FailureCause.BAD_DATA)  # noqa: E501

    return content


def is_missing_metadata_error(error: RemoteError) -> bool:
    """Whether asking again soon would not help"""
    return (
        error.cause in {FailureCause.BAD_DATA, FailureCause.NOT_FOUND} or
        error.error_code in {HTTPStatus.NOT_FOUND, HTTPStatus.GONE}
    )
