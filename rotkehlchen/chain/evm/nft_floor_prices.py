"""Floor prices of NFT collections from CoinGecko, for the NFTs that have no other price.

They are saved per contract in the global DB, so the users of this computer share them.
"""
import json
import logging
from enum import StrEnum
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS, WEEK_IN_SECONDS
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import (
    compute_cache_key,
    globaldb_set_unique_cache_value_at_ts,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, ChecksumEvmAddress, Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Collection

    from rotkehlchen.externalapis.coingecko import Coingecko

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

LISTED_REFRESH: Final = DAY_IN_SECONDS
UNLISTED_REFRESH: Final = WEEK_IN_SECONDS
FAILED_RETRY: Final = HOUR_IN_SECONDS  # doubled after each failure, up to UNLISTED_REFRESH


class FloorStatus(StrEnum):
    LISTED = 'listed'
    UNLISTED = 'unlisted'  # CoinGecko does not list the collection, or knows no floor for it
    FAILED = 'failed'


class SavedFloorPrice(NamedTuple):
    status: FloorStatus
    price: FVal = ZERO
    asset: Asset | None = None
    failures: int = 0
    last_try: int = 0

    def serialize_for_db(self) -> str:
        return json.dumps({
            'status': self.status.value,
            'price': str(self.price),
            'asset': self.asset.identifier if self.asset is not None else None,
            'failures': self.failures,
        })


def _deserialize_from_db(value: str, last_try: int) -> SavedFloorPrice | None:
    try:
        data = json.loads(value)
        return SavedFloorPrice(
            status=FloorStatus(data['status']),
            price=FVal(data['price']),
            asset=Asset(data['asset']).check_existence() if data['asset'] is not None else None,
            failures=int(data['failures']),
            last_try=last_try,
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, DeserializationError, UnknownAsset) as e:  # noqa: E501
        log.error('Ignoring the saved NFT floor price %s due to %s', value, e)
        return None


def get_floor_prices(
        contracts: Collection[ChecksumEvmAddress],
) -> dict[ChecksumEvmAddress, SavedFloorPrice]:
    """Returns what is saved of the floor prices of the given contracts"""
    keys = {compute_cache_key((CacheType.NFT_FLOOR_PRICE, x)): x for x in contracts}
    result = {}
    with GlobalDBHandler().conn.read_ctx() as cursor:
        for key, value, last_try in cursor.execute(
            f'SELECT key, value, last_queried_ts FROM unique_cache WHERE key IN ({",".join("?" * len(keys))})',  # noqa: E501
            list(keys),
        ):
            if (saved := _deserialize_from_db(value, last_try)) is not None:
                result[keys[key]] = saved

    return result


def _is_due(saved: SavedFloorPrice | None, now: int) -> bool:
    if saved is None:
        return True

    if saved.status == FloorStatus.FAILED:
        # capped before the shift, since the number of failures has no limit
        wait = min(FAILED_RETRY << min(saved.failures - 1, 10), UNLISTED_REFRESH)
    elif saved.status == FloorStatus.UNLISTED:
        wait = UNLISTED_REFRESH
    else:
        wait = LISTED_REFRESH

    return now - saved.last_try >= wait


def _save(contract: ChecksumEvmAddress, floor_price: SavedFloorPrice, now: Timestamp) -> None:
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value_at_ts(
            write_cursor=write_cursor,
            key_parts=(CacheType.NFT_FLOOR_PRICE, contract),
            value=floor_price.serialize_for_db(),
            timestamp=now,
        )


def update_floor_prices(
        coingecko: Coingecko,
        contracts: Collection[ChecksumEvmAddress],
        limit: int,
) -> int:
    """Ask CoinGecko for the floor prices of up to `limit` of the given Ethereum contracts, of
    those that it was not asked about recently. The caller has to leave out the contracts that
    only have NFTs that are spam or ignored, and those of ERC1155 tokens.

    A failed query is tried again later, after a longer wait each time, and a rate limit ends
    the run. Returns the number of contracts whose saved floor price was updated.
    """
    now = ts_now()
    saved = get_floor_prices(contracts)
    due = sorted(
        (x for x in contracts if _is_due(saved.get(x), now=now)),
        key=lambda x: (saved[x].last_try if x in saved else 0, x),
    )[:limit]
    updated = 0
    for contract in due:
        try:
            floor_price = coingecko.nft_floor_price(contract)
        except RemoteError as e:
            log.warning('Failed to query the NFT floor price of %s due to %s', contract, e)
            previous = saved.get(contract)
            _save(contract, SavedFloorPrice(
                status=FloorStatus.FAILED,
                # what was known is kept, so a failure does not remove a price
                price=previous.price if previous is not None else ZERO,
                asset=previous.asset if previous is not None else None,
                failures=(previous.failures if previous is not None else 0) + 1,
            ), now=now)
            updated += 1
            if e.cause == FailureCause.RATE_LIMITED:
                break
            continue

        _save(contract, SavedFloorPrice(
            status=FloorStatus.UNLISTED,
        ) if floor_price is None else SavedFloorPrice(
            status=FloorStatus.LISTED,
            price=floor_price.price,
            asset=floor_price.asset,
        ), now=now)
        updated += 1

    return updated
