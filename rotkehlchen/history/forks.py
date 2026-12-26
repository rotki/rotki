"""One-to-one chain splits shared by historical balances and acquisition lots."""
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.chain.bitcoin.bch.utils import force_address_to_legacy_address
from rotkehlchen.chain.ethereum.constants import ETHEREUM_GENESIS
from rotkehlchen.constants.prices import BITCOIN_GENESIS_BLOCK_TS
from rotkehlchen.constants.timing import BCH_BSV_FORK_TS, BTC_BCH_FORK_TS, ETH_DAO_FORK_TS
from rotkehlchen.locations.constants import LOCATION_BITCOIN, LOCATION_BITCOIN_CASH
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rotkehlchen.tasks.historical_balances import Bucket


# Opening metrics sort before events at the fork instant and reference a parent event.
FORK_SEQUENCE_INDEX: Final = -1


def is_prefork_bch(location: str, asset: str, timestamp: TimestampMS) -> bool:
    """BCH nodes return Bitcoin chain history before the split, priced in BTC."""
    return (
        location == LOCATION_BITCOIN_CASH and asset == 'BCH' and
        timestamp < BTC_BCH_FORK_TS * 1000
    )


class AssetFork(NamedTuple):
    timestamp: TimestampMS
    genesis: Timestamp
    parent: str
    child: str

    def destinations(self, buckets: Iterable[Bucket]) -> Iterable[tuple[Bucket, Bucket]]:
        """BCH chain history already includes the address's pre-split BTC transactions."""
        buckets = tuple(buckets)
        native = {
            force_address_to_legacy_address(bucket.location_label)
            for bucket in buckets if bucket.asset == 'BCH' and
            bucket.location == LOCATION_BITCOIN_CASH and bucket.location_label
        } if self.child == 'BCH' else set()
        for source in buckets:
            if source.asset != self.parent or (
                source.location == LOCATION_BITCOIN and source.location_label in native
            ):
                continue

            yield source, self.destination(source)

    def destination(self, source: Bucket) -> Bucket:
        """BCH has its own chain location. Exchange holdings stay in the same account."""
        if source.location == LOCATION_BITCOIN and self.child == 'BCH':
            return source._replace(location=LOCATION_BITCOIN_CASH, asset=self.child)
        return source._replace(asset=self.child)


ASSET_FORKS: Final = (
    AssetFork(TimestampMS(ETH_DAO_FORK_TS * 1000), ETHEREUM_GENESIS, 'ETH', 'ETC'),
    AssetFork(TimestampMS(BTC_BCH_FORK_TS * 1000), BITCOIN_GENESIS_BLOCK_TS, 'BTC', 'BCH'),
    AssetFork(TimestampMS(BCH_BSV_FORK_TS * 1000), BITCOIN_GENESIS_BLOCK_TS, 'BCH', 'BSV'),
)


def fork_replay_start(start: TimestampMS, ignored: set[str]) -> TimestampMS:
    """An ignored BCH has no opening metric and may be absent from older checkpoints."""
    if (
        'BCH' in ignored and 'BSV' not in ignored and 'BTC' not in ignored and
        BTC_BCH_FORK_TS * 1000 < start <= BCH_BSV_FORK_TS * 1000
    ):
        return TimestampMS(BTC_BCH_FORK_TS * 1000)
    return start


def pending_forks(start: int, ignored: set[str]) -> list[AssetFork]:
    """A checkpoint at start covers only events strictly before start."""
    # Keep the intermediate snapshot private when BCH is ignored. BTC trades after
    # the first fork must not change the BSV opening at the second fork.
    if 'BCH' in ignored and 'BTC' not in ignored and 'BSV' not in ignored:
        ignored = ignored.difference({'BCH'})

    return [
        fork for fork in ASSET_FORKS
        if fork.timestamp >= start and fork.parent not in ignored and fork.child not in ignored
    ]
