"""Reconcile shared BTC/BCH history and distinct pre-fork wallet activity."""
from collections import defaultdict
from copy import copy
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.accounting.cost_basis.pools import wallet_pool
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC
from rotkehlchen.constants.prices import BITCOIN_GENESIS_BLOCK_TS
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import LOCATION_BITCOIN, LOCATION_BITCOIN_CASH
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.accounting.cost_basis.lots import BucketLots, ConsumedLot
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import TimestampMS


type _Leg = tuple[HistoryBaseEntry, Bucket]


class _BitcoinEffect(NamedTuple):
    timestamp: TimestampMS
    address: str | None
    direction: EventDirection
    tx_ref: str | None
    fee: bool


class SharedBitcoinTransfer(NamedTuple):
    outgoing: HistoryBaseEntry
    source: Bucket
    incoming: HistoryBaseEntry
    destination: Bucket


def _match_address_effects(
        bitcoin: list[_Leg],
        cash: list[_Leg],
        tx_ref: str | None,
) -> Iterator[tuple[int, _Leg]]:
    """Match the total at one address before comparing individual decoded amounts.

    A single payment can cover both internal transfers and an external remainder
    on the other chain. Prefer the split legs, keeping BTC when both sides already
    describe the full amount as transfers.
    """
    if tx_ref and (len(bitcoin) > 1 or len(cash) > 1) and sum(
        (event.amount for event, _ in bitcoin), start=ZERO,
    ).is_close(sum((event.amount for event, _ in cash), start=ZERO), max_diff='1e-70'):
        if len(cash) == 1 or all(
            event.event_type == HistoryEventType.TRANSFER for event, _ in bitcoin
        ):
            for event, _ in cash:
                assert event.identifier is not None
                yield event.identifier, bitcoin[0]
            return

        if len(bitcoin) == 1 or all(
            event.event_type == HistoryEventType.TRANSFER for event, _ in cash
        ):
            standalone = [
                leg for leg in bitcoin
                if leg[0].event_type in (HistoryEventType.SPEND, HistoryEventType.RECEIVE)
            ]
            if len(standalone) == 1:
                for event, _ in cash:
                    assert event.identifier is not None
                    yield event.identifier, standalone[0]
                return

    by_amount: defaultdict[FVal, list[_Leg]] = defaultdict(list)
    for leg in bitcoin:
        by_amount[leg[0].amount].append(leg)
    for event, _ in cash:
        if candidates := by_amount.get(event.amount):
            assert event.identifier is not None
            yield event.identifier, candidates.pop()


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

    bitcoin: defaultdict[_BitcoinEffect, list[_Leg]] = defaultdict(list)
    cash: defaultdict[_BitcoinEffect, list[_Leg]] = defaultdict(list)
    cash_events: dict[int, tuple[HistoryBaseEntry, list[Bucket]]] = {}
    for event in events:
        if event.timestamp >= cutoff:
            break
        if not event.location_label:
            continue
        if event.location == LOCATION_BITCOIN and event.asset == A_BTC:
            effects = bitcoin
        elif event.location == LOCATION_BITCOIN_CASH and event.asset == A_BCH:
            effects = cash
        else:
            continue

        tx_ref = event.tx_ref.lower() if isinstance(event, BitcoinEvent) and event.tx_ref else None
        legs = Bucket.from_event(event)
        if effects is cash and legs:
            assert event.identifier is not None
            cash_events[event.identifier] = event, [bucket for bucket, _ in legs]
        for bucket, direction in legs:
            key = _BitcoinEffect(
                event.timestamp, wallet_pool(bucket).location_label, direction, tx_ref,
                event.event_subtype == HistoryEventSubType.FEE,
            )
            effects[key].append((event, bucket))

    excluded: set[int] = set()
    residuals: dict[int | None, HistoryBaseEntry] = {}
    matched: defaultdict[int, dict[EventDirection, _Leg]] = defaultdict(dict)
    for key in bitcoin.keys() & cash.keys():
        for identifier, leg in _match_address_effects(bitcoin[key], cash[key], key.tx_ref):
            matched[identifier][key.direction] = leg

    for identifier, sides in matched.items():
        event, buckets = cash_events[identifier]
        if len(sides) == len(buckets):
            if len(buckets) == 1:
                parent, _ = next(iter(sides.values()))
                if parent.event_type == event.event_type and parent.amount > event.amount:
                    # Use the shared BTC pool, but keep the BCH leg's ID and amount.
                    # Reports read the disposed quantity from the original history row.
                    assert parent.identifier is not None
                    excluded.add(parent.identifier)
                    residuals[identifier] = residual = copy(event)
                    residual.location = parent.location
                    residual.location_label = parent.location_label
                    residual.asset = parent.asset
                    continue

            excluded.add(identifier)
        elif (
            len(buckets) == 2 and isinstance(event, BitcoinEvent) and event.tx_ref and
            event.event_type == HistoryEventType.TRANSFER
        ):
            outgoing, source = sides.get(EventDirection.OUT, (event, buckets[0]))
            incoming, destination = sides.get(EventDirection.IN, (event, buckets[1]))
            if outgoing is not event and outgoing.event_type != HistoryEventType.SPEND:
                continue
            if incoming is not event and incoming.event_type != HistoryEventType.RECEIVE:
                continue
            for leg_event in (outgoing, incoming):
                if leg_event is not event:
                    assert leg_event.identifier is not None
                    excluded.add(leg_event.identifier)
            # A split leg must keep its own amount and event ID on both sides.
            transfers[identifier] = SharedBitcoinTransfer(
                outgoing if outgoing.amount == event.amount else event, source,
                incoming if incoming.amount == event.amount else event, destination,
            )

    return [residuals.get(e.identifier, e) for e in events if e.identifier not in excluded]


class BitcoinLotChanges(NamedTuple):
    added: bool
    debited: list[ConsumedLot]
    depleted: bool


def sync_bitcoin_lots(
        lots: BucketLots[Bucket],
        source: Bucket,
        destination: Bucket,
        previous: dict[str, FVal],
) -> BitcoinLotChanges:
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
    debited = _apply_bitcoin_debits(lots, destination, removed) if (
        removed and lots.has_bucket(destination)
    ) else []
    depleted = bool(debited) and lots.amount_remaining(destination) == ZERO
    if additions:
        lots.deposit_lots(destination, additions)
    return BitcoinLotChanges(bool(additions), debited, depleted)


def _apply_bitcoin_debits(
        lots: BucketLots[Bucket],
        destination: Bucket,
        removed: dict[str, FVal],
) -> list[ConsumedLot]:
    """Debit matching lots first, then use cost basis order for units BCH already spent."""
    retained = []
    moved = []
    for entry in lots.snapshot(destination):
        key = entry.lot.lot_id
        debit = min(entry.amount, removed.get(key, ZERO))
        if debit > ZERO:
            removed[key] -= debit
            moved.append(entry._replace(amount=debit))
        if entry.amount > debit:
            retained.append(entry._replace(amount=entry.amount - debit))

    lots.drop_bucket(destination)
    lots.deposit_lots(destination, retained)
    if (outstanding := sum(removed.values(), start=ZERO)) > ZERO:
        moved.extend(lots.extract(destination, A_BCH, outstanding))
    return moved
