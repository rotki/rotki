"""Reconcile shared BTC/BCH history and distinct pre-fork wallet activity."""
from collections import defaultdict
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.accounting.cost_basis.pools import wallet_pool
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC
from rotkehlchen.constants.prices import BITCOIN_GENESIS_BLOCK_TS
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.types import EventDirection, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BITCOIN, LOCATION_BITCOIN_CASH
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.accounting.cost_basis.lots import BucketLots, ConsumedLot
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


type _BitcoinEffect = tuple[TimestampMS, str | None, EventDirection, FVal, str | None]


class SharedBitcoinTransfer(NamedTuple):
    outgoing: HistoryBaseEntry
    source: Bucket
    incoming: HistoryBaseEntry
    destination: Bucket


def exclude_shared_bitcoin_history(
        events: list[HistoryBaseEntry],
        transfers: dict[int, SharedBitcoinTransfer],
) -> list[HistoryBaseEntry]:
    """Combine the owned address effects decoded on either side of the BTC/BCH fork.

    When only BCH knows both addresses, move the lot between the BCH-only address and
    the shared BTC address. The latter's surviving holdings pass to BCH at the fork.
    """
    cutoff = BTC_BCH_FORK_TS * 1000
    if not events or events[0].timestamp >= cutoff:
        return events

    def effects(event: HistoryBaseEntry) -> list[tuple[_BitcoinEffect, Bucket]]:
        tx_ref = event.tx_ref.lower() if isinstance(event, BitcoinEvent) and event.tx_ref else None
        return [
            (
                (event.timestamp, wallet_pool(bucket).location_label, direction, event.amount, tx_ref),  # noqa: E501
                bucket,
            )
            for bucket, direction in Bucket.from_event(event)
        ]

    bitcoin: defaultdict[_BitcoinEffect, list[tuple[HistoryBaseEntry, Bucket]]] = defaultdict(list)
    for event in events:
        if event.timestamp >= cutoff:
            break
        if event.location == LOCATION_BITCOIN and event.asset == A_BTC and event.location_label:
            for key, bucket in effects(event):
                bitcoin[key].append((event, bucket))

    if len(bitcoin) == 0:
        return events

    excluded: set[int] = set()
    for event in events:
        if event.timestamp >= cutoff:
            break
        if (
            event.location != LOCATION_BITCOIN_CASH or event.asset != A_BCH or
            event.location_label is None or len(legs := effects(event)) == 0
        ):
            continue

        assert event.identifier is not None
        if all(bitcoin.get(key) for key, _ in legs):
            for key, _ in legs:
                bitcoin[key].pop()
            excluded.add(event.identifier)
        elif (
            len(legs) == 2 and isinstance(event, BitcoinEvent) and event.tx_ref and
            event.event_type == HistoryEventType.TRANSFER
        ):
            (out_key, source), (in_key, destination) = legs
            if bitcoin.get(in_key):
                incoming, destination = bitcoin[in_key][-1]
                if incoming.event_type != HistoryEventType.RECEIVE:
                    continue
                bitcoin[in_key].pop()
                assert incoming.identifier is not None
                excluded.add(incoming.identifier)
                transfers[event.identifier] = SharedBitcoinTransfer(
                    event, source, incoming, destination,
                )
            elif bitcoin.get(out_key):
                outgoing, source = bitcoin[out_key][-1]
                if outgoing.event_type != HistoryEventType.SPEND:
                    continue
                bitcoin[out_key].pop()
                assert outgoing.identifier is not None
                excluded.add(outgoing.identifier)
                transfers[event.identifier] = SharedBitcoinTransfer(
                    outgoing, source, event, destination,
                )

    return [event for event in events if event.identifier not in excluded]


def sync_bitcoin_lots(
        lots: BucketLots[Bucket],
        source: Bucket,
        destination: Bucket,
        previous: dict[str, FVal],
) -> bool:
    """Apply changes since the last BTC snapshot without undoing BCH-only spends.

    Only the opening snapshot carries the BTC average. New lots enter at their own
    rate because the surviving lots already contribute to the BCH average.
    """
    current: dict[str, FVal] = {}
    additions: list[ConsumedLot] = []
    for entry in lots.snapshot(source, use_average=not previous):
        if entry.lot.timestamp < BITCOIN_GENESIS_BLOCK_TS:
            continue

        key = entry.lot.lot_id
        old = previous.get(key, ZERO)
        total = current.get(key, ZERO) + entry.amount
        current[key] = total
        if total > old:
            additions.append(entry._replace(amount=min(entry.amount, total - old)))

    removed = {
        key: amount - current.get(key, ZERO) for key, amount in previous.items()
        if amount > current.get(key, ZERO)
    }
    previous.clear()
    previous.update(current)
    if removed and lots.has_bucket(destination):
        _apply_bitcoin_debits(lots, destination, removed)
    if additions:
        lots.deposit_lots(destination, additions)
    return bool(additions)


def _apply_bitcoin_debits(
        lots: BucketLots[Bucket],
        destination: Bucket,
        removed: dict[str, FVal],
) -> None:
    """Debit matching lots first, then use cost basis order for units BCH already spent."""
    retained = []
    for entry in lots.snapshot(destination):
        key = entry.lot.lot_id
        debit = min(entry.amount, removed.get(key, ZERO))
        if debit > ZERO:
            removed[key] -= debit
        if entry.amount > debit:
            retained.append(entry._replace(amount=entry.amount - debit))

    lots.drop_bucket(destination)
    lots.deposit_lots(destination, retained)
    if (outstanding := sum(removed.values(), start=ZERO)) > ZERO:
        lots.extract(destination, A_BCH, outstanding)
