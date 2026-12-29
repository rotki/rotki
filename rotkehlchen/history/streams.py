"""Continuous wallet inventory. Claimable allocations enter history on withdrawal instead."""
from typing import TYPE_CHECKING, Final, NamedTuple

if TYPE_CHECKING:
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier

STREAM_PREFIX: Final = '!stream:'


class WalletStream(NamedTuple):
    """One verified constant rate over [start, end) in milliseconds."""
    location: LocationIdentifier
    asset: str
    sender: str
    receiver: str
    rate: FVal  # normalized units per second
    start: int
    end: int
    sender_tracked: bool
    receiver_tracked: bool
    open_end: bool  # verification limit, not a settlement
    underlying: str | None


def is_stream(event: HistoryBaseEntry) -> bool:
    return event.sequence_index < 0 and event.group_identifier.startswith(STREAM_PREFIX)
