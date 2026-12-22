"""Names and images of NFTs, from the metadata that their contract links to"""
import hashlib
import logging
import re
import time
import unicodedata
from collections import Counter
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from urllib.parse import quote

from eth_utils import to_checksum_address

from rotkehlchen.assets.utils import check_if_spam_token
from rotkehlchen.chain.ethereum.modules.ens.constants import ENS_BASE_REGISTRAR_IMPLEMENTATION
from rotkehlchen.chain.evm.constants import (
    CRYPTOPUNKS_ADDRESS,
    CRYPTOPUNKS_DATA_ABI,
    CRYPTOPUNKS_DATA_ADDRESS,
    NFT_METADATA_ABI,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.nft_links import (
    DATA_PREFIX,
    decode_data_link,
    fetch_image,
    fetch_nft_metadata,
    is_domain_allowed,
    is_missing_metadata_error,
    normalize_nft_link,
)
from rotkehlchen.chain.evm.tokens import query_nft_calls
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import BlockchainQueryError, ContractReverted, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ChainID, ChecksumEvmAddress, TokenKind
from rotkehlchen.utils.guarded_http import LinkNotAllowedError, link_host
from rotkehlchen.utils.misc import get_chunks, ts_now

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

ENS_METADATA_URL: Final = 'https://metadata.ens.domains/mainnet'
# Images that are part of the metadata are saved as files, and this is the prefix of their link.
NFT_REFERENCE_RE: Final = re.compile(r'eip155:1/(erc721|erc1155):(0x[0-9a-f]{40})/(\d{1,78})', re.IGNORECASE)  # noqa: E501
STORED_IMAGE_PREFIX: Final = 'stored:'
STORED_IMAGE_RE: Final = re.compile(r'[0-9a-f]{64}\.(svg|png|jpeg|gif|webp|avif)')
IMAGE_EXTENSIONS: Final = {
    'image/svg+xml': 'svg',
    'image/png': 'png',
    'image/jpeg': 'jpeg',
    'image/jpg': 'jpeg',
    'image/gif': 'gif',
    'image/webp': 'webp',
    'image/avif': 'avif',
}
IMAGE_KEYS: Final = ('image', 'image_url', 'image_data')
MAX_NAME_LENGTH: Final = 200
# some contracts return more than a MB for each NFT, so only a few of them fit in a call
METADATA_CALLS_CHUNK_SIZE: Final = 10
METADATA_REFRESH: Final = DAY_IN_SECONDS * 30
FAILED_RETRY: Final = HOUR_IN_SECONDS  # doubles with each failure up to METADATA_REFRESH
MAX_RUN_SECONDS: Final = 120  # the ones that are left are fetched in the next run
MAX_FAILURES_OF_HOST: Final = 3  # in one run. Then its other NFTs are left for the next one


class NftMetadataStatus(StrEnum):
    FETCHED = 'F'
    MISSING = 'M'
    FAILED = 'E'
    BLOCKED = 'B'


class NftMetadata(NamedTuple):
    status: NftMetadataStatus
    name: str | None = None
    image_url: str | None = None
    blocked_host: str | None = None
    failures: int = 0
    last_try: int = 0


def get_nft_metadata(token_ids: Collection[str]) -> dict[str, NftMetadata]:
    """Returns the saved metadata of the given ERC721 and ERC1155 tokens"""
    result = {}
    with GlobalDBHandler().conn.read_ctx() as cursor:
        for chunk in get_chunks(list(token_ids), n=500):
            for identifier, status, *entry in cursor.execute(
                'SELECT identifier, status, name, image_url, blocked_host, failures, last_try '
                f'FROM nft_metadata WHERE identifier IN ({",".join("?" * len(chunk))})',
                chunk,
            ):
                result[identifier] = NftMetadata(NftMetadataStatus(status), *entry)

    return result


def _save_nft_metadata(token: EvmToken, metadata: NftMetadata) -> None:
    """Saves the metadata of a token. What was fetched before is kept if it can't be fetched now"""
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO nft_metadata('
            'identifier, status, name, image_url, blocked_host, failures, last_try'
            ') SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM assets WHERE identifier=?) '
            'ON CONFLICT(identifier) DO UPDATE SET status=excluded.status, '
            "name=CASE WHEN excluded.status IN ('E', 'B') THEN name ELSE excluded.name END, "
            "image_url=CASE WHEN excluded.status IN ('E', 'B') THEN image_url "
            'ELSE excluded.image_url END, '
            'blocked_host=excluded.blocked_host, failures=excluded.failures, '
            'last_try=excluded.last_try',
            (
                token.identifier,
                metadata.status.value,
                metadata.name,
                metadata.image_url,
                metadata.blocked_host,
                metadata.failures,
                metadata.last_try,
                token.identifier,
            ),
        )


def _is_due(metadata: NftMetadata | None, now: int, retry_now: bool) -> bool:
    if metadata is None:
        return True

    if metadata.status == NftMetadataStatus.BLOCKED:
        return metadata.blocked_host is None or is_domain_allowed(metadata.blocked_host)

    if metadata.status == NftMetadataStatus.FAILED:
        # capped before the shift, since the number of failures has no limit
        wait = min(FAILED_RETRY << min(metadata.failures - 1, 10), METADATA_REFRESH)
        return retry_now or now - metadata.last_try >= wait

    return (
        now - metadata.last_try >= METADATA_REFRESH or
        (retry_now and metadata.status == NftMetadataStatus.MISSING)
    )


def _query_link(
        evm_inquirer: EvmNodeInquirer,
        address: ChecksumEvmAddress,
        token_kind: TokenKind,
        token_id: int,
) -> str | None:
    """Get the link to the metadata of a token from its contract, or None if it has none

    May raise RemoteError if the chain could not be reached
    """
    try:
        return evm_inquirer.call_contract(
            contract_address=address,
            abi=NFT_METADATA_ABI,
            method_name=_link_method(token_kind),
            arguments=[token_id],
        )
    except (BlockchainQueryError, ContractReverted, DeserializationError) as e:
        log.debug('%s of %s has no link to its metadata: %s', token_id, address, e)
        return None


def _link_method(token_kind: TokenKind) -> str:
    return 'uri' if token_kind == TokenKind.ERC1155 else 'tokenURI'


def _query_links(
        evm_inquirer: EvmNodeInquirer,
        tokens: Sequence[EvmToken],
) -> dict[EvmToken, str | None]:
    """Get the links to the metadata of the tokens from their contracts. None is for tokens that
    have no link. Those for which the chain could not be reached are not in the result."""
    contract = EvmContract(address=ZERO_ADDRESS, abi=NFT_METADATA_ABI)
    calls = {
        token: (_link_method(token.token_kind), [int(raw_id)]) for token in tokens
        if (raw_id := tokenid_to_collectible_id(token.identifier)) is not None
    }
    links: dict[EvmToken, str | None] = {}
    for (token, (method, arguments)), output in zip(calls.items(), query_nft_calls(
        evm_inquirer=evm_inquirer,
        calls=[
            (token.evm_address, contract.encode(method, arguments=arguments))
            for token, (method, arguments) in calls.items()
        ],
        call_order=None,
        chunk_size=METADATA_CALLS_CHUNK_SIZE,
    ), strict=True):
        if output is None:
            continue

        if output[0] is True:
            try:
                links[token] = contract.decode(
                    result=output[1],
                    method_name=method,
                    arguments=arguments,
                )[0]
            except DeserializationError as e:
                log.debug('%s has no link to its metadata: %s', token.identifier, e)
                links[token] = None
            continue

        try:  # The call can fail only because the ones before it in the batch used up the gas
            links[token] = _query_link(
                evm_inquirer=evm_inquirer,
                address=token.evm_address,
                token_kind=token.token_kind,
                token_id=arguments[0],
            )
        except RemoteError as e:
            log.error('Failed to query the metadata link of %s due to %s', token.identifier, e)

    return links


def _clean_name(value: Any) -> str | None:
    """The name for an NFT, without the characters that can change how the text around it shows"""
    if not isinstance(value, str | int):
        return None

    name = ' '.join(''.join(
        ' ' if x.isspace() else x for x in str(value)[:MAX_NAME_LENGTH * 4]
        if x.isspace() or not unicodedata.category(x).startswith('C')
    ).split())[:MAX_NAME_LENGTH]
    return name if name != '' and not check_if_spam_token(symbol=None, name=name) else None


def _save_image(images_dir: Path, token: EvmToken, link: str) -> str | None:
    """Saves the image that is in a data: link and returns the link to the saved one"""
    try:
        mime_type, content = decode_data_link(link)
    except ValueError as e:
        log.debug('Ignoring the image of %s due to %s', token.identifier, e)
        return None

    if (extension := IMAGE_EXTENSIONS.get(mime_type)) is None or len(content) == 0:
        return None

    file_name = f'{hashlib.sha256(token.identifier.encode()).hexdigest()}.{extension}'
    try:
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / file_name).write_bytes(content)
    except OSError as e:
        log.error('Failed to save the image of %s due to %s', token.identifier, e)
        return None

    return f'{STORED_IMAGE_PREFIX}{file_name}'


def _normalize_image_link(value: str) -> str | None:
    if value.startswith(('<svg', '<?xml')):
        value = f'data:image/svg+xml,{quote(value)}'

    return normalize_nft_link(value)


def _read_image(images_dir: Path, token: EvmToken, metadata: dict[str, Any]) -> str | None:
    for key in IMAGE_KEYS:
        if not isinstance(value := metadata.get(key), str):
            continue

        if (link := _normalize_image_link(_fill_token_id(
            link=value.strip(),
            token_id=int(tokenid_to_collectible_id(token.identifier) or 0),
        ))) is None:
            continue

        if link[:len(DATA_PREFIX)].lower() != DATA_PREFIX:
            return link

        if (link := _save_image(images_dir, token, link)) is not None:
            return link

    return None


def _fill_token_id(link: str, token_id: int) -> str:
    """ERC1155 contracts can give the same link for all tokens, with a placeholder for the id"""
    return link.replace('{id}', f'{token_id:064x}')


def _is_cryptopunk(token: EvmToken) -> bool:
    return token.evm_address == CRYPTOPUNKS_ADDRESS and token.chain_id == ChainID.ETHEREUM


def _is_ens_name(token: EvmToken) -> bool:
    return (
        token.evm_address == ENS_BASE_REGISTRAR_IMPLEMENTATION and
        token.chain_id == ChainID.ETHEREUM
    )


def _query_cryptopunk(
        evm_inquirer: EvmNodeInquirer,
        token: EvmToken,
        images_dir: Path,
) -> NftMetadata | None:
    """Returns None if the chain could not be reached"""
    raw_id = tokenid_to_collectible_id(token.identifier)
    try:
        svg = evm_inquirer.call_contract(
            contract_address=CRYPTOPUNKS_DATA_ADDRESS,
            abi=CRYPTOPUNKS_DATA_ABI,
            method_name='punkImageSvg',
            arguments=[int(raw_id or 0)],
        )
    except (BlockchainQueryError, ContractReverted):
        return NftMetadata(status=NftMetadataStatus.MISSING)
    except RemoteError as e:
        log.error('Failed to query the image of %s due to %s', token.identifier, e)
        return None

    return NftMetadata(
        status=NftMetadataStatus.FETCHED,
        name=f'CryptoPunk #{raw_id}',
        image_url=_save_image(images_dir, token, svg),
    )


def _fetch(token: EvmToken, link: str | None, images_dir: Path, failures: int) -> NftMetadata:
    if link is None:
        return NftMetadata(status=NftMetadataStatus.MISSING)

    try:
        metadata = fetch_nft_metadata(link)
    except LinkNotAllowedError as e:
        return NftMetadata(
            status=NftMetadataStatus.BLOCKED,
            blocked_host=e.host,
        ) if e.host != '' else NftMetadata(status=NftMetadataStatus.MISSING)
    except RemoteError as e:
        log.debug('Failed to fetch the metadata of %s due to %s', token.identifier, e)
        if is_missing_metadata_error(e):
            return NftMetadata(status=NftMetadataStatus.MISSING)
        return NftMetadata(status=NftMetadataStatus.FAILED, failures=failures + 1)

    return NftMetadata(
        status=NftMetadataStatus.FETCHED,
        name=_clean_name(metadata.get('name')),
        image_url=_read_image(images_dir, token, metadata),
    )


def _count_failures(saved: dict[str, NftMetadata], token: EvmToken) -> int:
    return entry.failures if (entry := saved.get(token.identifier)) is not None else 0


def update_nft_metadata(
        evm_inquirer: EvmNodeInquirer,
        tokens: Collection[EvmToken],
        images_dir: Path,
        limit: int,
        retry_now: bool = False,
) -> int:
    """Fetch the metadata of up to `limit` of the given tokens, of those that have none or whose
    metadata is old. The caller has to leave out the ones of spam and ignored NFTs.

    With `retry_now` the ones that failed are tried again without waiting.
    Returns the number of tokens whose saved metadata was updated.
    """
    now = ts_now()
    saved = get_nft_metadata([x.identifier for x in tokens])
    due = sorted(
        (x for x in tokens if _is_due(saved.get(x.identifier), now=now, retry_now=retry_now)),
        key=lambda x: (saved[x.identifier].last_try if x.identifier in saved else 0, x.identifier),
    )[:limit]
    if len(due) == 0:
        return 0

    updated = 0
    unreachable = []
    for token in (x for x in due if _is_cryptopunk(x)):
        if (metadata := _query_cryptopunk(evm_inquirer, token, images_dir)) is None:
            unreachable.append(token)
            continue

        _save_nft_metadata(token, metadata._replace(last_try=now))
        updated += 1

    links = _query_links(
        evm_inquirer=evm_inquirer,
        tokens=[x for x in due if not _is_cryptopunk(x) and not _is_ens_name(x)],
    )
    links.update({  # their contract is older than the standard for metadata
        x: f'{ENS_METADATA_URL}/{x.evm_address}/{tokenid_to_collectible_id(x.identifier)}'
        for x in due if _is_ens_name(x)
    })
    unreachable.extend(x for x in due if not _is_cryptopunk(x) and x not in links)
    for token in unreachable:  # they have to wait too, else the others never get their turn
        _save_nft_metadata(token, NftMetadata(
            status=NftMetadataStatus.FAILED,
            failures=_count_failures(saved, token) + 1,
            last_try=now,
        ))
        updated += 1

    failures_of_host: Counter[str] = Counter()
    deadline = time.monotonic() + MAX_RUN_SECONDS
    for token, raw_link in links.items():
        if time.monotonic() > deadline:
            break

        link = normalize_nft_link(_fill_token_id(
            link=raw_link,
            token_id=int(tokenid_to_collectible_id(token.identifier) or 0),
        )) if raw_link is not None else None
        host = link_host(link) if link is not None and link.startswith('http') else (link or '').partition(':')[0]  # noqa: E501
        if failures_of_host[host] >= MAX_FAILURES_OF_HOST:
            continue

        metadata = _fetch(
            token=token,
            link=link,
            images_dir=images_dir,
            failures=_count_failures(saved, token),
        )
        if metadata.status == NftMetadataStatus.FAILED:
            failures_of_host[host] += 1

        _save_nft_metadata(token, metadata._replace(last_try=now))
        updated += 1

    return updated


def fetch_image_of_nft(evm_inquirer: EthereumInquirer, reference: str) -> bytes:
    """Get the image of an NFT that a user has set as the avatar of a name, which is written as
    `eip155:1/erc721:<address>/<id>`. The user asked for it, so it can be on any server.

    May raise RemoteError if there is no image or it can't be fetched
    """
    if (match := NFT_REFERENCE_RE.fullmatch(reference.strip())) is None:
        raise RemoteError(f'Unsupported NFT {reference}', cause=FailureCause.UNSUPPORTED)

    token_id = int(match.group(3))
    if (raw_link := _query_link(
        evm_inquirer=evm_inquirer,
        address=to_checksum_address(match.group(2)),
        token_kind=TokenKind.ERC721 if match.group(1).lower() == 'erc721' else TokenKind.ERC1155,
        token_id=token_id,
    )) is not None and (link := normalize_nft_link(_fill_token_id(raw_link, token_id))) is not None:  # noqa: E501
        metadata = fetch_nft_metadata(link, is_allowed=lambda _: True)
        for key in IMAGE_KEYS:
            if (
                isinstance(value := metadata.get(key), str) and
                (link := _normalize_image_link(_fill_token_id(value.strip(), token_id))) is not None  # noqa: E501
            ):
                return fetch_image(link)

    raise RemoteError(f'NFT {reference} has no image', cause=FailureCause.NOT_FOUND)
