import csv
import gzip
import json
import logging
import re
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http import HTTPStatus
from json.decoder import JSONDecodeError
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple

import requests
from requests import Response
from web3 import Web3
from web3.exceptions import Web3Exception

from rotkehlchen.assets.asset import Asset, CryptoAsset, SolanaToken
from rotkehlchen.assets.types import AssetType
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_or_create_evm_token,
    token_normalized_value_decimals,
)
from rotkehlchen.chain.ethereum.utils import MULTICALL_CHUNKS
from rotkehlchen.chain.evm.constants import DEFAULT_TOKEN_DECIMALS
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.misc import AIRDROPSDIR_NAME, AIRDROPSPOAPDIR_NAME, APPDIR_NAME
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_status
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import (
    globaldb_get_unique_cache_value,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address, deserialize_int
from rotkehlchen.types import (
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    FValWithTolerance,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import get_chunks, is_production
from rotkehlchen.utils.serialization import jsonloads_dict, rlk_jsondumps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from eth_typing import ABI

    from rotkehlchen.db.dbhandler import DBHandler

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

AIRDROPS_REPO_BASE: Final = f'https://raw.githubusercontent.com/rotki/data/{"main" if is_production() else "develop"}'  # noqa: E501
AIRDROPS_INDEX: Final = f'{AIRDROPS_REPO_BASE}/airdrops/index_v4.json'
ETAG_CACHE_KEY: Final = 'ETag'
JSON_PATH_SEPARATOR_API_AIRDROPS: Final = '/'
AIRDROP_IDENTIFIER_KEY: Final = 'airdrop_identifier'
AIRDROP_CSV_CHUNK_SIZE: Final = 1 << 20  # 1 MiB decompressed buffer
AIRDROP_MEMMEM_PREFILTER_LIMIT: Final = 64
AIRDROP_SCAN_MAX_WORKERS: Final = 4

LINEA_RPC_URL: Final = 'https://linea-rpc.publicnode.com'
LINEA_AIRDROP_CUTOFF: Final = Timestamp(1765324740)  # Dec 9 2025 23:59
LINEA_AIRDROP_CONTRACT: Final = string_to_evm_address('0x87bAa1694381aE3eCaE2660d97fe60404080Eb64')
LINEA_AIRDROP_CONTRACT_ABI: Final[ABI] = [{'inputs': [{'name': '_account', 'type': 'address'}], 'name': 'calculateAllocation', 'outputs': [{'name': 'tokenAllocation', 'type': 'uint256'}], 'stateMutability': 'view', 'type': 'function'}, {'inputs': [{'name': 'user', 'type': 'address'}], 'name': 'hasClaimed', 'outputs': [{'name': 'claimed', 'type': 'bool'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501
LINEA_MULTICALL_CONTRACT: Final = string_to_evm_address('0xcA11bde05977b3631167028862bE2a173976CA11')  # noqa: E501
LINEA_MULTICALL_CONTRACT_ABI: Final[ABI] = [{'inputs': [{'components': [{'name': 'target', 'type': 'address'}, {'name': 'callData', 'type': 'bytes'}], 'name': 'calls', 'type': 'tuple[]'}], 'name': 'aggregate', 'outputs': [{'name': 'blockNumber', 'type': 'uint256'}, {'name': 'returnData', 'type': 'bytes[]'}], 'stateMutability': 'payable', 'type': 'function'}]  # noqa: E501
LINEA_TOKEN_ADDRESS: Final = string_to_evm_address('0x1789e0043623282D5DCc7F213d703C6D8BAfBB04')


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False, kw_only=True)  # noqa: E501
class Airdrop:
    """Airdrop class for representing airdrop data.

    This contains the definition of the Airdrop class, which is used to represent
    individual airdrops along with their associated data, such as URL, token address,
    website URL, name, cutoff_time and icon filename.
    """
    asset: CryptoAsset
    url: str
    name: str
    icon: str
    icon_url: str | None = None
    cutoff_time: Timestamp | None = None
    has_decoder: bool = True


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False, kw_only=True)  # noqa: E501
class AirdropFileMetadata(Airdrop):
    """Airdrops that provide files and we can use to query claimable amounts"""
    file_path: str
    file_hash: str


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False, kw_only=True)  # noqa: E501
class AirdropAPIData(Airdrop):
    """Airdrops that use a remote url to determine the amount claimable.
    Used when CSVs aren't available
    """
    api_url: str
    amount_path: str  # json keys separated by `/` that point to the amount that needs to be extracted  # noqa: E501


class AirdropClaimEventQueryParams(NamedTuple):
    """Params used in the SQL query to detect as claimed an airdrop"""
    protocol: str
    event_type: HistoryEventType
    event_subtype: HistoryEventSubType
    location_label: ChecksumEvmAddress
    asset: CryptoAsset
    tolerance: FValWithTolerance


def _enrich_user_airdrop_data(
        user_data: dict[str, Any],
        protocol_name: str,
        airdrop_data: Airdrop,
) -> None:
    """Modify user_data to add information about icons"""
    if airdrop_data.icon_url is not None:
        user_data[protocol_name]['icon_url'] = airdrop_data.icon_url

    user_data[protocol_name]['icon'] = airdrop_data.icon


def _parse_airdrops(database: DBHandler, airdrops_data: dict[str, Any]) -> dict[str, Airdrop]:
    """Parses the airdrops' data from airdrops metadata index. Also, creates the new token if
    it's not present in the DB.

    May raise - RemoteError if the metadata is invalid.
    """
    airdrops: dict[str, Airdrop] = {}
    asset_identifiers: list[str] = []
    for protocol_name, airdrop_data in airdrops_data.items():
        try:
            if (new_asset_data := airdrop_data.get('new_asset_data')) is not None:
                try:
                    new_asset_type = AssetType.deserialize(new_asset_data['asset_type'])
                except DeserializationError as e:
                    log.error(f'Airdrops Index contains an invalid AssetType of a token for {protocol_name}. {e!s}')  # noqa: E501
                    continue

                if new_asset_type == AssetType.EVM_TOKEN:
                    try:
                        if (chain_id_raw := new_asset_data.get('chain_id')) is not None:
                            chain_id = ChainID.deserialize(chain_id_raw)
                        else:
                            log.warning(f'Airdrops Index contains no ChainID of a token for {protocol_name}. Assuming mainnet')  # noqa: E501
                            chain_id = ChainID.ETHEREUM
                    except DeserializationError as e:
                        log.error(f'Airdrops Index contains an invalid ChainID of a token for {protocol_name}. {e!s}')  # noqa: E501
                        continue

                    try:  # the index is not guaranteed to hold a checksummed address, and an
                        # identifier built from one that is not never matches the canonical one
                        token_address = deserialize_evm_address(new_asset_data['address'])
                    except DeserializationError as e:
                        log.error('Airdrops Index contains an invalid token address for %s. %s', protocol_name, e)  # noqa: E501
                        continue

                    crypto_asset: CryptoAsset = get_or_create_evm_token(
                        userdb=database,
                        evm_address=token_address,
                        chain_id=chain_id,
                        decimals=new_asset_data['decimals'],
                        name=new_asset_data['name'],
                        symbol=new_asset_data['symbol'],
                        coingecko=new_asset_data.get('coingecko'),
                        cryptocompare=new_asset_data.get('cryptocompare'),
                    )
                elif new_asset_type == AssetType.SOLANA_TOKEN:
                    crypto_asset = SolanaToken.initialize(
                        address=new_asset_data['address'],
                        token_kind=TokenKind.SPL_TOKEN,
                        name=new_asset_data['name'],
                        symbol=new_asset_data['symbol'],
                        decimals=new_asset_data['decimals'],
                        coingecko=new_asset_data.get('coingecko'),
                        cryptocompare=new_asset_data.get('cryptocompare'),
                    )
                elif (asset := Asset(airdrop_data['asset_identifier'])).exists() is True:
                    crypto_asset = asset.resolve_to_crypto_asset()  # use the local values of user, if it pre-existed  # noqa: E501
                else:
                    crypto_asset = CryptoAsset.initialize(
                        identifier=airdrop_data['asset_identifier'],
                        asset_type=new_asset_type,
                        name=new_asset_data['name'],
                        symbol=new_asset_data['symbol'],
                        coingecko=new_asset_data.get('coingecko'),
                        cryptocompare=new_asset_data.get('cryptocompare'),
                    )
                    GlobalDBHandler.add_asset(crypto_asset)
            else:
                try:
                    crypto_asset = Asset(airdrop_data['asset_identifier']).resolve_to_crypto_asset()  # noqa: E501
                except UnknownAsset as e:
                    log.error(f"Airdrops Index did not provide any data for {airdrop_data['asset_identifier']}. {e!s}")  # noqa: E501
                    continue

            # combining the base data repo url for main/develop with the path to the icon in that repo  # noqa: E501
            icon_url = f"{AIRDROPS_REPO_BASE}/{airdrop_data['icon_path']}" if 'icon_path' in airdrop_data else None  # noqa: E501
            if 'file_path' in airdrop_data:
                new_airdrop: Airdrop = AirdropFileMetadata(
                    asset=crypto_asset,
                    # combining the base data repo url for main/develop with the path to the file in that repo  # noqa: E501
                    file_path=f"{AIRDROPS_REPO_BASE}/{airdrop_data['file_path']}",
                    file_hash=airdrop_data['file_hash'],
                    url=airdrop_data['url'],
                    name=airdrop_data['name'],
                    icon=airdrop_data['icon'],
                    icon_url=icon_url,
                    cutoff_time=airdrop_data.get('cutoff_time'),
                    has_decoder=airdrop_data.get('has_decoder', True),
                )
            elif 'api_url' in airdrop_data:
                new_airdrop = AirdropAPIData(
                    asset=crypto_asset,
                    api_url=airdrop_data['api_url'],
                    amount_path=airdrop_data['amount_path'],
                    url=airdrop_data['url'],
                    name=airdrop_data['name'],
                    icon=airdrop_data['icon'],
                    icon_url=icon_url,
                    cutoff_time=airdrop_data.get('cutoff_time'),
                    has_decoder=airdrop_data.get('has_decoder', True),
                )
            else:
                log.error(f'Invalid airdrop format found {airdrop_data}. Skipping')
                continue

            airdrops[protocol_name] = new_airdrop
            asset_identifiers.append(crypto_asset.identifier)
        except KeyError as e:
            log.error(f'Airdrops Index does not contain a valid key for {protocol_name}. {e!s}')

    if len(asset_identifiers) != 0:  # one transaction instead of one per airdrop
        with database.user_write() as write_cursor:
            database.add_asset_identifiers(write_cursor, asset_identifiers)

    return airdrops


def fetch_airdrops_metadata(database: DBHandler) -> tuple[dict[str, Airdrop], dict[str, list[str]]]:  # noqa: E501
    """Fetches airdrop metadata from the rotki/data repository. If it's not cached, parses them,
    and returns them in two parts: a dict of Airdrop instances and a dict of POAP airdrops data.

    May raise - RemoteError if the request fails or metadata is invalid.
    """
    airdrops_data = None
    with GlobalDBHandler().conn.read_ctx() as cursor:
        headers = {}
        if (cached_etag := globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.AIRDROPS_HASH, ETAG_CACHE_KEY),
        )) is not None:
            headers['If-None-Match'] = cached_etag.encode('utf-8')

        try:
            remote_metadata_res = requests.get(
                url=AIRDROPS_INDEX,
                timeout=CachedSettings().get_timeout_tuple(),
                headers=headers,
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Airdrops Index request failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        if remote_metadata_res.status_code not in (HTTPStatus.OK, HTTPStatus.NOT_MODIFIED):
            raise RemoteError(
                f'Airdrops Index request failed with HTTP status '
                f'{remote_metadata_res.status_code}: {remote_metadata_res.text}',
                cause=cause_for_status(remote_metadata_res.status_code),
            )

        if remote_metadata_res.status_code == HTTPStatus.NOT_MODIFIED:  # index is not modified, use cached index  # noqa: E501
            airdrops_metadata_cache = globaldb_get_unique_cache_value(
                cursor=cursor,
                key_parts=(CacheType.AIRDROPS_METADATA,),
            )
            if airdrops_metadata_cache is not None:
                airdrops_data = jsonloads_dict(airdrops_metadata_cache)  # get cached response

    if airdrops_data is None:  # index has been modified, save new index
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            if (remote_etag := remote_metadata_res.headers.get(ETAG_CACHE_KEY)) is not None:
                globaldb_set_unique_cache_value(
                    write_cursor=write_cursor,
                    key_parts=(CacheType.AIRDROPS_HASH, ETAG_CACHE_KEY),
                    value=remote_etag,
                )
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.AIRDROPS_METADATA,),
                value=remote_metadata_res.text,
            )
            try:
                airdrops_data = remote_metadata_res.json()
            except JSONDecodeError as e:
                raise RemoteError(
                    f'Airdrops Index is not valid JSON {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e

    return (
        _parse_airdrops(database=database, airdrops_data=airdrops_data['airdrops']),
        airdrops_data['poap_airdrops'],
    )


def _maybe_get_updated_file(
        data_dir: Path,
        name: str,
        file_hash: str,
        remote_url: str,
        process_response: Callable[[Response, Path], None],
) -> Path:
    """Downloads the file if cached hash is different and returns its path."""
    data_dir.mkdir(parents=True, exist_ok=True)
    filename = data_dir / f'{name}'

    with GlobalDBHandler().conn.read_ctx() as cursor:
        if (existing_airdrop_hash := globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.AIRDROPS_HASH, name),
        )) != file_hash:
            log.info(
                f'Found a new {name} airdrop file hash: {file_hash}. '
                f'Removing the old file with hash: {existing_airdrop_hash}, '
                'and downloading new one.',
            )
            filename.unlink(missing_ok=True)

    if not filename.is_file():
        # if not cached, get it from the remote data repo
        try:
            response = requests.get(url=remote_url, timeout=(30, 100))  # a large read timeout is necessary because the queried data is quite large  # noqa: E501
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Airdrops file request failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e
        process_response(response, filename)

        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.AIRDROPS_HASH, name),
                value=file_hash,
            )

    return filename


def _invalid_airdrop_csv(filename: Path, error: BaseException) -> RemoteError:
    filename.unlink(missing_ok=True)
    log.error('Deleted invalid CSV file %s due to %s', filename, error)
    return RemoteError(f'Invalid CSV file {filename}. Removing it.', cause=FailureCause.BAD_DATA)


def _process_airdrop_csv(response: Response, filename: Path) -> None:
    """Write and validate a downloaded compressed airdrop CSV."""
    filename.write_bytes(response.content)
    try:
        with gzip.open(filename, 'rt', encoding='utf-8', newline='') as fh:
            header = next(csv.reader(fh), None)
        if header is None or len(header) < 2:
            raise csv.Error('Expected an address and an amount column')
    except (gzip.BadGzipFile, EOFError, zlib.error, UnicodeDecodeError, csv.Error) as e:
        raise _invalid_airdrop_csv(filename, e) from e


def _compile_address_matcher(
        addresses: Sequence[ChecksumEvmAddress],
) -> tuple[frozenset[ChecksumEvmAddress], re.Pattern[bytes], tuple[bytes, ...] | None]:
    """Compile a prefilter and regex to match rows for ``addresses`` in compressed CSV bytes."""
    addr_set = frozenset(addresses)
    pattern = re.compile(
        rb'^"?(?:' + b'|'.join(re.escape(a.encode('utf-8')) for a in addr_set) + rb')"?,[^\r\n]*',
        re.MULTILINE,
    )
    addr_bytes = (
        tuple(a.encode('utf-8') for a in addr_set)
        if len(addr_set) <= AIRDROP_MEMMEM_PREFILTER_LIMIT
        else None
    )
    return addr_set, pattern, addr_bytes


def _scan_airdrop_csv(
        filename: Path,
        addresses: frozenset[ChecksumEvmAddress],
        pattern: re.Pattern[bytes],
        addr_bytes: tuple[bytes, ...] | None,
) -> list[tuple[str, str]]:
    """Stream a gzip-compressed airdrop CSV and extract ``(address, amount)`` matches."""
    matches: list[tuple[str, str]] = []

    def _collect_matches(block: bytes) -> None:
        if addr_bytes is not None and not any(ab in block for ab in addr_bytes):
            return
        for match in pattern.finditer(block):
            row = next(csv.reader([match.group(0).decode('utf-8')]), None)
            if row is not None and len(row) >= 2 and row[0] in addresses:
                matches.append((row[0], row[1]))

    try:
        with gzip.open(filename, 'rb') as fh:
            if not fh.readline():  # skip header
                return matches
            tail = b''
            while chunk := fh.read(AIRDROP_CSV_CHUNK_SIZE):
                buf = tail + chunk
                last_nl = buf.rfind(b'\n')
                if last_nl == -1:
                    tail = buf
                    continue
                _collect_matches(buf[:last_nl + 1])
                tail = buf[last_nl + 1:]
            if tail:
                _collect_matches(tail)
    except (gzip.BadGzipFile, EOFError, zlib.error, UnicodeDecodeError, csv.Error) as e:
        # A valid header can still be followed by a truncated stream or a bad checksum.
        raise _invalid_airdrop_csv(filename, e) from e

    return matches


def get_airdrop_data(
        airdrop_data: AirdropFileMetadata,
        name: str,
        data_dir: Path,
        addresses: Sequence[ChecksumEvmAddress],
) -> list[tuple[str, str]]:
    """Returns matching ``(address, amount)`` rows from the airdrop's file after ensuring the
    local copy is downloaded and up to date."""
    airdrops_dir = data_dir / APPDIR_NAME / AIRDROPSDIR_NAME

    filename = _maybe_get_updated_file(
        data_dir=airdrops_dir,
        file_hash=airdrop_data.file_hash,
        name=f'{name}.csv.gz',
        remote_url=airdrop_data.file_path,
        process_response=_process_airdrop_csv,
    )

    if len(addresses) == 0:
        return []

    addr_set, pattern, addr_bytes = _compile_address_matcher(addresses)
    return _scan_airdrop_csv(
        filename=filename,
        addresses=addr_set,
        pattern=pattern,
        addr_bytes=addr_bytes,
    )


def get_poap_airdrop_data(airdrop_data: list[str], name: str, data_dir: Path) -> dict[str, Any]:
    """Returns a dictionary of POAP airdrop data after downloading it locally for the first time.
    If a new JSON is found in the index, it will be downloaded again to update the local JSON file
    and return its data."""
    airdrops_dir = data_dir / APPDIR_NAME / AIRDROPSPOAPDIR_NAME

    def _process_json(response: Response, filename: Path) -> None:
        try:
            json_data = jsonloads_dict(response.content.decode('utf-8'))
        except JSONDecodeError as e:
            log.error(f"POAP airdrop {name}'s JSON is invalid {e!s}")
            json_data = {}

        filename.write_text(rlk_jsondumps(json_data), encoding='utf8')

    filename = _maybe_get_updated_file(
        data_dir=airdrops_dir,
        file_hash=airdrop_data[3],
        name=f'{name}.json',
        remote_url=f'{AIRDROPS_REPO_BASE}/{airdrop_data[0]}',
        process_response=_process_json,
    )

    return jsonloads_dict(Path(filename).read_text(encoding='utf8'))


def calculate_claimed_airdrops(
        airdrop_data: Sequence[AirdropClaimEventQueryParams],
        database: DBHandler,
) -> Sequence[tuple[ChecksumEvmAddress, str]]:
    """Calculates which of the given airdrops have been claimed.
    It does so by checking if there is a claim history event in the database
    that matches the airdrop data (address, asset and amount). It returns a list
    of tuples with the airdrop data for which a claim event was found."""
    if len(airdrop_data) == 0:
        return []

    claimed_events = []
    with database.conn.read_ctx() as cursor:
        for airdrop_info in airdrop_data:
            amount = airdrop_info.tolerance.value
            half_range = airdrop_info.tolerance.tolerance / 2

            for address, db_extra_data, in cursor.execute(
                'SELECT location_label, extra_data FROM history_events '
                'WHERE(type=? AND subtype=? AND location_label=? '
                'AND asset=? AND CAST(amount AS REAL) BETWEEN ? AND ?);',
                (
                    airdrop_info.event_type.serialize(),
                    airdrop_info.event_subtype.serialize(),
                    airdrop_info.location_label,
                    airdrop_info.asset.serialize(),
                    str(amount - half_range),
                    str(amount + half_range),
                ),
            ):
                if db_extra_data is None:
                    log.warning(
                        f'Found no extra_data for an airdrop claim event of {airdrop_info.asset!s}'
                        f' for address {address!s} in the DB. Skipping airdrop claim check.',
                    )
                    continue

                try:
                    extra_data = json.loads(db_extra_data)
                except json.JSONDecodeError as e:
                    log.error(
                        f'Failed to read extra_data when reading EvmEvent entry '
                        f'{db_extra_data} from the DB due to {e!s}. Skipping airdrop claim check.',
                    )
                    continue

                if AIRDROP_IDENTIFIER_KEY not in extra_data:
                    log.warning(
                        f'"{AIRDROP_IDENTIFIER_KEY}" not found in the extra_data for an airdrop '
                        f'claim event of {airdrop_info.asset!s} for address {address!s} in the DB.'
                        'Skipping airdrop claim check.',
                    )
                    continue

                if airdrop_info.protocol == extra_data[AIRDROP_IDENTIFIER_KEY]:
                    claimed_events.append((address, airdrop_info.protocol))

    return claimed_events


def process_airdrop_with_api_data(
        addresses: Sequence[ChecksumEvmAddress],
        airdrop_data: AirdropAPIData,
        protocol_name: str,
        tolerance_for_amount_check: FVal,
) -> tuple[list[AirdropClaimEventQueryParams], dict[ChecksumEvmAddress, dict]]:
    """Query the airdrops that have information available only by consuming APIs
    with the user addresses.

    It returns a list of `AirdropClaimEventQueryParams` used to filter the history
    events with the expected amount received and the combination of types and a mapping
    with information about the asset for the airdrop, the amount, deadlines and other
    relevant details.
    """
    timeout_tuple = CachedSettings().get_timeout_tuple()
    found_data: dict[ChecksumEvmAddress, dict] = defaultdict(lambda: defaultdict(dict))
    temp_airdrop_tuples = []
    for address in addresses:
        try:
            response = requests.get(
                url=airdrop_data.api_url.format(address=address),
                timeout=timeout_tuple,
                headers={  # headers added by yabir. Without them eigen flags as bot the requests
                    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:127.0) Gecko/20100101 Firefox/127.0',  # noqa: E501
                    'Accept-Encoding': 'gzip, deflate, br, zstd',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',  # noqa: E501
                },
            )
            data: dict[str, Any] = response.json()
        except requests.exceptions.RequestException as e:
            log.error(
                f'Failed to query {protocol_name} airdrop API for address {address} due to {e}. ',
            )
            continue

        if response.status_code >= 400:
            log.error(
                f'Error response from {protocol_name} API for {address}: {data}. '
                'Skipping airdrop',
            )
            continue

        try:
            token_num = data
            for key in airdrop_data.amount_path.split(JSON_PATH_SEPARATOR_API_AIRDROPS):
                token_num = token_num[key]
        except KeyError as e:
            log.error(
                f'Could not find {airdrop_data.amount_path} in {data} for {protocol_name}. '
                f'Missing key {e}. Skipping',
            )
            continue

        try:
            amount = deserialize_int(value=token_num, location='airdrop data processing')
        except DeserializationError as e:
            log.error(f'Failed to read amount from {protocol_name} API: {e}. Skipping')
            continue

        if amount == 0:
            continue

        found_data[address][protocol_name] = {
            'amount': str(amount),
            'asset': airdrop_data.asset,
            'link': airdrop_data.url,
            'claimed': False,
            'has_decoder': airdrop_data.has_decoder,
        }
        if airdrop_data.cutoff_time is not None:
            found_data[address][protocol_name]['cutoff_time'] = airdrop_data.cutoff_time

        _enrich_user_airdrop_data(
            user_data=found_data[address],
            protocol_name=protocol_name,
            airdrop_data=airdrop_data,
        )

        temp_airdrop_tuples.append(
            AirdropClaimEventQueryParams(
                protocol=protocol_name,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.AIRDROP,
                location_label=address,
                asset=airdrop_data.asset,
                tolerance=FValWithTolerance(
                    value=FVal(amount),
                    tolerance=tolerance_for_amount_check,
                ),
            ),
        )

    return temp_airdrop_tuples, found_data


def _build_airdrop_file_results(
        protocol_name: str,
        airdrop_data: AirdropFileMetadata,
        matched_rows: Sequence[tuple[str, str]],
        tolerance_for_amount_check: FVal,
) -> tuple[list[AirdropClaimEventQueryParams], dict[ChecksumEvmAddress, dict]]:
    """Build claim query params and user payload from matched ``(address, amount)`` rows."""
    # In the shutter airdrop the claim of the vested SHU is decoded as informational/none
    if protocol_name == 'shutter':
        claim_event_type = HistoryEventType.INFORMATIONAL
        claim_event_subtype = HistoryEventSubType.NONE
    else:
        claim_event_type = HistoryEventType.RECEIVE
        claim_event_subtype = HistoryEventSubType.AIRDROP

    temp_found_data: dict[ChecksumEvmAddress, dict] = defaultdict(lambda: defaultdict(dict))
    temp_airdrop_tuples = []
    for address, amount_raw in matched_rows:
        if protocol_name in {
            'cornichon',
            'tornado',
            'grain',
            'lido',
            'sdl',
            'cow_mainnet',
            'cow_gnosis',
        }:
            amount: str | FVal = token_normalized_value_decimals(int(amount_raw), 18)
        else:
            amount = amount_raw

        addr = string_to_evm_address(address)
        temp_found_data[addr][protocol_name] = {
            'amount': str(amount),
            'asset': airdrop_data.asset,
            'link': airdrop_data.url,
            'claimed': False,
            'has_decoder': airdrop_data.has_decoder,
        }
        if airdrop_data.cutoff_time is not None:
            temp_found_data[addr][protocol_name]['cutoff_time'] = airdrop_data.cutoff_time

        _enrich_user_airdrop_data(
            user_data=temp_found_data[addr],
            protocol_name=protocol_name,
            airdrop_data=airdrop_data,
        )
        temp_airdrop_tuples.append(
            AirdropClaimEventQueryParams(
                protocol=protocol_name,
                event_type=claim_event_type,
                event_subtype=claim_event_subtype,
                location_label=addr,
                asset=airdrop_data.asset,
                tolerance=FValWithTolerance(
                    value=FVal(amount),
                    tolerance=tolerance_for_amount_check,
                ),
            ),
        )
    return temp_airdrop_tuples, temp_found_data


def _process_airdrop_file(
        addresses: Sequence[ChecksumEvmAddress],
        data_dir: Path,
        airdrop_data: AirdropFileMetadata,
        protocol_name: str,
        tolerance_for_amount_check: FVal,
) -> tuple[list[AirdropClaimEventQueryParams], dict[ChecksumEvmAddress, dict]]:
    """Process airdrop file to find the addresses that have a claimable amount.

    It returns a list of `AirdropClaimEventQueryParams` used to filter the history
    events with the expected amount received and the combination of types and a mapping
    with information about the asset for the airdrop, the amount, deadlines and other
    relevant details.
    """
    matched_rows = get_airdrop_data(
        airdrop_data=airdrop_data,
        name=protocol_name,
        data_dir=data_dir,
        addresses=addresses,
    )
    return _build_airdrop_file_results(
        protocol_name=protocol_name,
        airdrop_data=airdrop_data,
        matched_rows=matched_rows,
        tolerance_for_amount_check=tolerance_for_amount_check,
    )


def check_airdrops(
        addresses: Sequence[ChecksumEvmAddress],
        database: DBHandler,
        tolerance_for_amount_check: FVal = ZERO,
) -> dict[ChecksumEvmAddress, dict]:
    """Checks airdrop data for the given list of ethereum addresses

    May raise:
        - RemoteError if the remote request fails
    """
    found_data: defaultdict[ChecksumEvmAddress, dict] = defaultdict(lambda: defaultdict(dict))
    airdrop_tuples = []
    airdrops, poap_airdrops = fetch_airdrops_metadata(database=database)
    data_dir = database.user_data_dir.parent.parent
    airdrops_dir = data_dir / APPDIR_NAME / AIRDROPSDIR_NAME

    file_airdrops: list[tuple[str, AirdropFileMetadata]] = []
    for protocol_name, airdrop_data in airdrops.items():
        if isinstance(airdrop_data, AirdropFileMetadata):
            file_airdrops.append((protocol_name, airdrop_data))
        else:  # airdrop with api metadata AirdropAPIData
            temp_airdrop_tuples, temp_found_data = process_airdrop_with_api_data(
                addresses=addresses,
                airdrop_data=airdrop_data,  # type: ignore
                protocol_name=protocol_name,
                tolerance_for_amount_check=tolerance_for_amount_check,
            )
            airdrop_tuples.extend(temp_airdrop_tuples)
            for temp_addr, data in temp_found_data.items():
                found_data[temp_addr].update(data)

    # Resolve/download files sequentially (GlobalDB writes), then scan local .csv.gz in parallel.
    resolved_files = [
        (
            protocol_name,
            airdrop_data,
            _maybe_get_updated_file(
                data_dir=airdrops_dir,
                file_hash=airdrop_data.file_hash,
                name=f'{protocol_name}.csv.gz',
                remote_url=airdrop_data.file_path,
                process_response=_process_airdrop_csv,
            ),
        )
        for protocol_name, airdrop_data in file_airdrops
    ]
    if len(addresses) != 0 and resolved_files:
        addr_set, pattern, addr_bytes = _compile_address_matcher(addresses)
        if len(resolved_files) == 1:
            matched_per_file = [
                _scan_airdrop_csv(resolved_files[0][2], addr_set, pattern, addr_bytes),
            ]
        else:
            with ThreadPoolExecutor(
                max_workers=min(AIRDROP_SCAN_MAX_WORKERS, len(resolved_files)),
            ) as executor:
                matched_per_file = list(executor.map(
                    lambda item: _scan_airdrop_csv(item[2], addr_set, pattern, addr_bytes),
                    resolved_files,
                ))

        for (protocol_name, airdrop_data, _), matched_rows in zip(
            resolved_files,
            matched_per_file,
            strict=True,
        ):
            temp_airdrop_tuples, temp_found_data = _build_airdrop_file_results(
                protocol_name=protocol_name,
                airdrop_data=airdrop_data,
                matched_rows=matched_rows,
                tolerance_for_amount_check=tolerance_for_amount_check,
            )
            airdrop_tuples.extend(temp_airdrop_tuples)
            for temp_addr, data in temp_found_data.items():
                found_data[temp_addr].update(data)

    claim_events_tuple = calculate_claimed_airdrops(
        airdrop_data=airdrop_tuples,
        database=database,
    )
    for event_tuple in claim_events_tuple:
        found_data[event_tuple[0]][event_tuple[1]]['claimed'] = True

    for protocol_name, poap_airdrop_data in poap_airdrops.items():
        data_dict = get_poap_airdrop_data(poap_airdrop_data, protocol_name, data_dir)
        for addr, assets in data_dict.items():
            # not doing to_checksum_address() here since the file addresses are checksummed
            # and doing to_checksum_address() so many times hits performance
            if addr in addresses:
                if 'poap' not in found_data[addr]:  # type: ignore[index]
                    found_data[addr]['poap'] = []  # type: ignore[index]

                found_data[addr]['poap'].append({  # type: ignore[index]
                    'event': protocol_name,
                    'assets': assets,
                    'link': poap_airdrop_data[1],
                    'name': poap_airdrop_data[2],
                })

    found_data = check_linea_airdrop(addresses=addresses, database=database, found_data=found_data)
    return dict(found_data)


def check_linea_airdrop(
        addresses: Sequence[ChecksumEvmAddress],
        database: DBHandler,
        found_data: defaultdict[ChecksumEvmAddress, dict],
) -> defaultdict[ChecksumEvmAddress, dict]:
    """Check if the given addresses are eligible for the Linea Airdrop by querying onchain data.
    Returns the updated found_data dictionary.
    """
    addresses_allocations = {}
    addresses_to_query = []
    with database.conn.read_ctx() as cursor:
        for address in addresses:
            if (allocation_str := database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.LINEA_AIRDROP_ALLOCATION,
                address=address,
            )) is None:
                addresses_to_query.append(address)
            elif (allocation := FVal(allocation_str)) != ZERO:
                addresses_allocations[address] = allocation

    if len(addresses_to_query) != 0:
        if (response := _query_linea_airdrop_contract(
            addresses=addresses_to_query,
            method='calculateAllocation',
        )) is None:
            log.error(f'Failed to query linea airdrop allocations for addresses {addresses_to_query}')  # noqa: E501
            return found_data

        with database.conn.write_ctx() as write_cursor:
            for address, raw_allocation_bytes in response:
                try:
                    raw_allocation_int = int.from_bytes(raw_allocation_bytes)
                except ValueError:
                    log.error(f'Failed to decode linea airdrop allocation data for address {address!s}')  # noqa: E501
                    continue

                database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.LINEA_AIRDROP_ALLOCATION,
                    value=str(allocation := token_normalized_value_decimals(
                        token_amount=raw_allocation_int,
                        token_decimals=DEFAULT_TOKEN_DECIMALS,
                    )),
                    address=address,
                )
                if allocation != ZERO:
                    addresses_allocations[address] = allocation

    if len(addresses_allocations) == 0:
        return found_data  # no addresses qualify for the linea airdrop

    addresses_claims = defaultdict(lambda: False)
    addresses_has_decoder = defaultdict(lambda: False)
    if (response := _query_linea_airdrop_contract(addresses=addresses, method='hasClaimed')) is None:  # noqa: E501
        log.warning(f'Failed to query linea airdrop claims for addresses {addresses}')
        # Don't return - the airdrop status will simply show as `Unknown`
    else:
        for address, raw_claimed_bytes in response:
            try:
                addresses_claims[address] = bool.from_bytes(raw_claimed_bytes)
                addresses_has_decoder[address] = True  # Make the status show as Claimed/Unclaimed.
            except TypeError:
                log.error(f'Failed to decode linea airdrop claim data for address {address}')

    a_linea = get_or_create_evm_token(
        userdb=database,
        evm_address=LINEA_TOKEN_ADDRESS,
        chain_id=ChainID.LINEA,
        symbol='LINEA',
        name='Linea',
        decimals=DEFAULT_TOKEN_DECIMALS,
        started=Timestamp(1753894536),
        coingecko='linea',
        cryptocompare='LINEA',
        encounter=TokenEncounterInfo(should_notify=False),
    )
    for address, allocation in addresses_allocations.items():
        found_data[address]['linea'] = {
            'amount': str(allocation),
            'asset': a_linea,
            'link': 'https://linea.build/hub/airdrop',
            'icon': 'linea.svg',
            'claimed': addresses_claims[address],
            'has_decoder': addresses_has_decoder[address],
            'cutoff_time': LINEA_AIRDROP_CUTOFF,
        }

    return found_data


def _query_linea_airdrop_contract(
        addresses: Sequence[ChecksumEvmAddress],
        method: str,
) -> Iterator[tuple[ChecksumEvmAddress, Any]] | None:
    """Queries the specified method on the linea airdrop contract for the given addresses
    using a multicall.
    Returns a list of tuples with the address and the raw bytes of the method's result or
    None if there was an error.
    """
    log.debug(f'Querying {method} on linea contract {LINEA_AIRDROP_CONTRACT} with addresses {addresses}')  # noqa: E501
    web3 = Web3(Web3.HTTPProvider(LINEA_RPC_URL))
    airdrop_contract = web3.eth.contract(address=LINEA_AIRDROP_CONTRACT, abi=LINEA_AIRDROP_CONTRACT_ABI)  # noqa: E501
    multicall_contract = web3.eth.contract(address=LINEA_MULTICALL_CONTRACT, abi=LINEA_MULTICALL_CONTRACT_ABI)  # noqa: E501
    output = []
    try:
        for call_chunk in get_chunks([
            (airdrop_contract.address, airdrop_contract.encode_abi(method, [address]))
            for address in addresses
        ], n=MULTICALL_CHUNKS):
            _, chunk_output = multicall_contract.functions.aggregate(call_chunk).call()
            output += chunk_output

        return zip(addresses, output, strict=True)
    except (ValueError, Web3Exception, requests.exceptions.RequestException) as e:
        log.error(f'Failed to perform multicall on linea due to {e!s}')
        return None
