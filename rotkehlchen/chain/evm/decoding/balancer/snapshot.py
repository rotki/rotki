import logging
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.api.websockets.typedefs import UserMessageRecord
from rotkehlchen.assets.asset import UnderlyingToken, normalize_underlying_token_weights
from rotkehlchen.assets.utils import TokenEncounterInfo, get_or_create_evm_token
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    CPT_BALANCER_V1,
    CPT_BALANCER_V2,
    CPT_BALANCER_V3,
)
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, UnableToDecryptRemoteData
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.globaldb.cache import (
    globaldb_get_unique_cache_value,
    globaldb_set_general_cache_values,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.locations.chains import location_from_chain_id
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    GeneralCacheType,
    TokenKind,
)
from rotkehlchen.user_messages import NetworkFailure
from rotkehlchen.utils.misc import is_production, ts_now
from rotkehlchen.utils.network import request_get

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))

_LOCK: Final = Lock()
_BALANCER_SNAPSHOT_VERSIONS: Final[tuple[tuple[str, GeneralCacheType, GeneralCacheType], ...]] = (
    (CPT_BALANCER_V1, CacheType.BALANCER_V1_POOLS, CacheType.BALANCER_V1_GAUGES),
    (CPT_BALANCER_V2, CacheType.BALANCER_V2_POOLS, CacheType.BALANCER_V2_GAUGES),
    (CPT_BALANCER_V3, CacheType.BALANCER_V3_POOLS, CacheType.BALANCER_V3_GAUGES),
)
_SNAPSHOT_FORMAT: Final = 'v1'
_FAILED_IMPORT_RETRY_SECONDS: Final = 300
_failed_imports: dict[tuple[ChainID, int], int] = {}


@dataclass(frozen=True)
class SnapshotPool:
    address: ChecksumEvmAddress
    name: str
    symbol: str
    decimals: int
    tokens: tuple[ChecksumEvmAddress, ...]
    gauges: tuple[ChecksumEvmAddress, ...]


@cache
def balancer_snapshot_addresses(chain_id: ChainID) -> dict[ChecksumEvmAddress, Literal[1, 2, 3]]:
    """Read the bundled address-only index. Each version is a sequence of 20-byte addresses."""
    path = Path(__file__).resolve().parents[4] / 'data'
    addresses: dict[ChecksumEvmAddress, Literal[1, 2, 3]] = {}
    for version in (1, 2, 3):
        try:
            contents = (path / f'balancer-{chain_id.value}-{version}.bin').read_bytes()
        except FileNotFoundError:
            continue

        if len(contents) % 20 != 0:
            log.error('Invalid Balancer address index for chain %s version %s', chain_id, version)
            continue

        addresses.update(
            (deserialize_evm_address('0x' + contents[offset:offset + 20].hex()), version)
            for offset in range(0, len(contents), 20)
        )

    return addresses


def _parse_snapshot(
        data: object,
        chain_id: ChainID,
        version: Literal[1, 2, 3],
) -> list[SnapshotPool]:
    if (
        not isinstance(data, dict) or
        data.get('chain_id') != chain_id.value or
        data.get('version') != version or
        type(data.get('block')) is not int or data['block'] <= 0 or
        not isinstance(data.get('pools'), list)
    ):
        raise DeserializationError('Unexpected Balancer snapshot header')

    pools = []
    seen = set()
    for entry in data['pools']:
        if (
            not isinstance(entry, dict) or
            not isinstance(entry.get('name'), str) or
            not isinstance(entry.get('symbol'), str) or
            type(entry.get('decimals')) is not int or not 0 <= entry['decimals'] <= 255 or
            not isinstance(entry.get('tokens'), list) or not entry['tokens'] or
            not isinstance(entry.get('gauges'), list)
        ):
            raise DeserializationError('Invalid Balancer pool metadata')

        address = deserialize_evm_address(entry['address'])
        tokens = tuple(dict.fromkeys(deserialize_evm_address(x) for x in entry['tokens']))
        gauges = tuple(dict.fromkeys(deserialize_evm_address(x) for x in entry['gauges']))
        if address in seen or address == ZERO_ADDRESS or address in tokens or ZERO_ADDRESS in gauges:  # noqa: E501
            raise DeserializationError(f'Invalid pool address, tokens, or gauges for {address}')

        seen.add(address)
        pools.append(SnapshotPool(
            address=address,
            name=entry['name'],
            symbol=entry['symbol'],
            decimals=entry['decimals'],
            tokens=tokens,
            gauges=gauges,
        ))

    return pools


def ensure_balancer_snapshot(
        inquirer: EvmNodeInquirer,
        version: Literal[1, 2, 3],
) -> bool:
    """Import the frozen chain/version snapshot once. Return whether it was just imported."""
    chain_id = inquirer.chain_id
    key: tuple[Literal[CacheType.BALANCER_SNAPSHOT], str, str] = (
        CacheType.BALANCER_SNAPSHOT, str(chain_id.value), str(version),
    )
    with _LOCK:
        db = GlobalDBHandler()
        with db.conn.read_ctx() as cursor:
            if globaldb_get_unique_cache_value(cursor, key) == _SNAPSHOT_FORMAT:
                return False

        branch = 'main' if is_production() else 'develop'
        url = f'https://raw.githubusercontent.com/rotki/data/{branch}/protocols/balancer/{_SNAPSHOT_FORMAT}/{chain_id.value}-{version}.json'
        try:
            pools = _parse_snapshot(
                data=request_get(url=url, timeout=CachedSettings().get_timeout_tuple()),
                chain_id=chain_id,
                version=version,
            )
        except (KeyError, DeserializationError, UnableToDecryptRemoteData) as e:
            raise RemoteError(
                f'Invalid Balancer v{version} snapshot on {inquirer.chain_name}: {e!s}',
                cause=FailureCause.BAD_DATA,
            ) from e

        protocol, pool_cache, gauge_cache = _BALANCER_SNAPSHOT_VERSIONS[version - 1]
        encounter = TokenEncounterInfo(description=f'Importing {protocol} snapshot', should_notify=False)  # noqa: E501
        for pool in pools:
            if (
                (existing := GlobalDBHandler.get_evm_token(pool.address, chain_id)) is not None and
                (existing.protocol == SPAM_PROTOCOL or
                 (existing.protocol == protocol and existing.underlying_tokens))
            ):
                continue
            get_or_create_evm_token(
                userdb=inquirer.database,
                evm_address=pool.address,
                chain_id=chain_id,
                protocol=protocol,
                name=pool.name,
                symbol=pool.symbol,
                decimals=pool.decimals,
                underlying_tokens=normalize_underlying_token_weights([
                    UnderlyingToken(address=token, token_kind=TokenKind.ERC20, weight=ONE / len(pool.tokens))  # noqa: E501
                    for token in pool.tokens
                ]),
                encounter=encounter,
            )

        with db.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(pool_cache, str(chain_id.value)),
                values=(pool.address for pool in pools),
            )
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(gauge_cache, str(chain_id.value)),
                values=(gauge for pool in pools for gauge in pool.gauges),
            )
            globaldb_set_unique_cache_value(write_cursor, key, _SNAPSHOT_FORMAT)
    return True


def import_balancer_snapshot_for_activity(
        inquirer: EvmNodeInquirer,
        version: Literal[1, 2, 3],
) -> bool:
    """Load the snapshot on demand, with a cooldown when network data is unavailable."""
    key = (inquirer.chain_id, version)
    if _failed_imports.get(key, 0) > ts_now():
        return False

    try:
        ensure_balancer_snapshot(inquirer, version)
    except RemoteError as e:
        _failed_imports[key] = ts_now() + _FAILED_IMPORT_RETRY_SECONDS
        inquirer.database.msg_aggregator.add_error(
            f'Could not load Balancer v{version} pool data on {inquirer.chain_name}. '
            'Retry the cache refresh after reconnecting, then redecode affected transactions.',
            classification=NetworkFailure(record=UserMessageRecord.PROTOCOL_CACHE, error=str(e)),
            subject=location_from_chain_id(inquirer.chain_id),
        )
        return False

    return True
