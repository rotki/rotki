"""Closing position amounts, independent of price history and the selected currency."""
import json
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import DAY_IN_SECONDS
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import compute_cache_key, globaldb_set_unique_cache_value_at_ts
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, Timestamp
from rotkehlchen.utils.misc import get_chunks, timestamp_to_daystart_timestamp, ts_now

if TYPE_CHECKING:
    from collections.abc import Iterable

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))

# Recursive historical queries for a position's underlying assets share the same cutoff.
DAILY_POSITION_END: Final[ContextVar[Timestamp | None]] = ContextVar(
    'daily_position_end', default=None,
)
CURRENT_POSITION_TTL: Final = 300


def _position_key(
        asset: Asset,
        day: Timestamp,
        as_of: Timestamp,
) -> tuple[Literal[CacheType.DAILY_POSITION], str]:
    suffix = str(day) if as_of >= day + DAY_IN_SECONDS - 1 else 'latest'
    return CacheType.DAILY_POSITION, f':{asset.identifier}:{suffix}'


def save_position_amounts(
        asset: Asset,
        block_ts: Timestamp,
        amounts: list[tuple[Asset, FVal]],
) -> None:
    """An empty list is a confirmed empty position, distinct from a missing snapshot."""
    day = timestamp_to_daystart_timestamp(block_ts)
    if block_ts != day + DAY_IN_SECONDS - 1 and block_ts < ts_now() - CURRENT_POSITION_TTL:
        return  # never promote a partial historical day to a closing valuation

    with GlobalDBHandler().conn.write_ctx() as cursor:
        globaldb_set_unique_cache_value_at_ts(
            write_cursor=cursor,
            key_parts=_position_key(asset, day, block_ts),
            timestamp=block_ts,
            value=json.dumps([(token.identifier, str(amount)) for token, amount in amounts]),
        )


def get_position_amounts(
        pairs: Iterable[tuple[Asset, Timestamp]],
        to_timestamp: Timestamp | None,
) -> dict[tuple[Asset, Timestamp], list[tuple[Asset, FVal]]]:
    """A partial final day must not use a later block, or survive as the day's close."""
    now = ts_now()
    today = timestamp_to_daystart_timestamp(now)
    keys = {
        compute_cache_key(_position_key(asset, ts, now)): (asset, ts)
        for asset, ts in pairs if ts <= today and ts % DAY_IN_SECONDS == 0
    }
    result: dict[tuple[Asset, Timestamp], list[tuple[Asset, FVal]]] = {}
    if not keys:
        return result

    with GlobalDBHandler().conn.read_ctx() as cursor:
        for chunk in get_chunks(list(keys), n=900):
            for key, raw, block_ts in cursor.execute(
                'SELECT key, value, last_queried_ts FROM unique_cache '
                f'WHERE key IN ({",".join("?" * len(chunk))})',
                chunk,
            ):
                if (
                    (to_timestamp is not None and block_ts > to_timestamp) or
                    (keys[key][1] == today and block_ts < max(today, now - CURRENT_POSITION_TTL))
                ):
                    continue
                try:
                    amounts = [
                        (Asset(identifier).check_existence(query_packaged_db=False), FVal(amount))
                        for identifier, amount in json.loads(raw)
                    ]
                except (UnknownAsset, ValueError, TypeError) as e:
                    log.warning('Could not load daily position amounts', key=key, error=str(e))
                    continue

                result[keys[key]] = amounts
    return result
