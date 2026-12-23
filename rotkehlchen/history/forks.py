"""One-to-one chain splits shared by historical balances and acquisition lots."""
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.chain.ethereum.constants import ETHEREUM_GENESIS
from rotkehlchen.constants.prices import BITCOIN_GENESIS_BLOCK_TS
from rotkehlchen.constants.timing import BCH_BSV_FORK_TS, BTC_BCH_FORK_TS, ETH_DAO_FORK_TS
from rotkehlchen.locations.constants import LOCATION_BITCOIN, LOCATION_BITCOIN_CASH
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.tasks.historical_balances import Bucket


# Opening metrics sort before events at the fork instant and reference a parent event.
FORK_SEQUENCE_INDEX: Final = -1


class AssetFork(NamedTuple):
    timestamp: TimestampMS
    genesis: Timestamp
    parent: str
    child: str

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


def pending_forks(start: int, ignored: set[str]) -> list[AssetFork]:
    """A checkpoint at start covers only events strictly before start."""
    return [
        fork for fork in ASSET_FORKS
        if fork.timestamp >= start and fork.parent not in ignored and fork.child not in ignored
    ]
