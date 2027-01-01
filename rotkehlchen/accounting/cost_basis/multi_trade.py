"""Resolve a decoder's ordered multi-trade legs for both history and cost basis."""
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


@dataclass(frozen=True, slots=True)
class MultiTrade:
    """All receipts participate in valuation. Only unruled legs inherit swap treatment."""
    spends: tuple[HistoryBaseEntry, ...]
    receipts: tuple[HistoryBaseEntry, ...]
    fees: tuple[HistoryBaseEntry, ...]
    has_conflicting_spends: bool
    overrides: frozenset[int]

    @property
    def legs(self) -> tuple[HistoryBaseEntry, ...]:
        return self.spends + self.receipts + self.fees

    @property
    def paired_receipts(self) -> tuple[HistoryBaseEntry, ...]:
        return tuple(leg for leg in self.receipts if leg.identifier not in self.overrides)

    @property
    def paired_fees(self) -> tuple[HistoryBaseEntry, ...]:
        return tuple(leg for leg in self.fees if leg.identifier not in self.overrides)


def multi_trades(
        events: Sequence[HistoryBaseEntry],
        resolve: Callable[[HistoryBaseEntry], tuple[bool, TxAccountingTreatment | None]],
) -> Iterator[MultiTrade]:
    """Mirror the decoder's spend/receive/fee runs within each transaction.

    Wallets belong to individual legs. A spend override can break the exchange, but
    even then ordinary lookahead must never pair a subset of the reserved legs.
    """
    idx = 0
    while idx < len(events):
        first = events[idx]
        if (
            first.event_subtype != HistoryEventSubType.SPEND or
            first.event_type not in (HistoryEventType.MULTI_TRADE, HistoryEventType.TRADE)
        ):
            idx += 1
            continue

        start = idx
        ends = []
        for subtype in (
            HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE,
        ):
            while (
                idx < len(events) and
                (leg := events[idx]).event_type == first.event_type and
                leg.event_subtype == subtype and leg.timestamp == first.timestamp and
                leg.group_identifier == first.group_identifier and leg.location == first.location
            ):
                idx += 1
            ends.append(idx)

        spent, received, end = ends
        if spent == received:
            continue

        # Exchange trades retain TRADE even when they have several fee legs.
        if first.event_type == HistoryEventType.TRADE and end - received < 2:
            continue
        if any(leg.amount <= ZERO for leg in events[start:received]):
            continue

        spends = tuple(events[start:spent])
        treatments = [resolve(leg)[1] for leg in spends]
        if TxAccountingTreatment.SWAP not in treatments:
            continue

        yield MultiTrade(
            spends=spends,
            receipts=tuple(events[spent:received]),
            fees=tuple(events[received:end]),
            has_conflicting_spends=any(
                treatment != TxAccountingTreatment.SWAP for treatment in treatments
            ),
            overrides=frozenset(
                leg.identifier for leg in events[spent:end]
                if leg.identifier is not None and resolve(leg)[0]
            ),
        )
