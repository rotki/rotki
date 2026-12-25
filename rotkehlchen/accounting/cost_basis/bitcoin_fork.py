"""Reconcile shared BTC/BCH history and distinct pre-fork wallet activity."""
from collections import defaultdict
from copy import copy
from typing import TYPE_CHECKING, Final, NamedTuple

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


# Proportional splits of the same payment can differ in their last decimal places.
_SPLIT_TOLERANCE: Final = '1e-70'


class _Leg(NamedTuple):
    event: HistoryBaseEntry
    bucket: Bucket
    other_address: str | None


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
    """Match the same transaction at one address, keeping the union of its transfers."""
    if tx_ref and (len(bitcoin) > 1 or len(cash) > 1) and sum(
        (leg.event.amount for leg in bitcoin), start=ZERO,
    ).is_close(sum((leg.event.amount for leg in cash), start=ZERO), max_diff=_SPLIT_TOLERANCE):
        # The decoder emits one transfer per address pair. A same-sized transfer
        # involving a different wallet belongs to a different part of the payment.
        transfers = {
            (leg.other_address, leg.event.amount): leg
            for leg in bitcoin if leg.other_address is not None
        }
        cash_transfers, cash_payments = [], []
        for leg in cash:
            if leg.other_address is None:
                cash_payments.append(leg)
            elif (parent := transfers.pop((leg.other_address, leg.event.amount), None)) is None:
                cash_transfers.append(leg)
            else:
                assert leg.event.identifier is not None
                yield leg.event.identifier, parent

        if len(cash_transfers) == len(cash_payments) == 0:
            return

        # BTC-only transfers stay in place. The remaining BCH transfers are part
        # of the BTC external payment, even if BCH also has an external payment.
        payments = [leg for leg in bitcoin if leg.other_address is None]
        cash = cash_transfers + cash_payments
        parent = None
        if len(payments) == 0 or (len(cash_transfers) == 0 and len(cash_payments) == 1):
            parent = bitcoin[0]
        elif len(payments) == 1 and payments[0].event.event_type in (
            HistoryEventType.SPEND, HistoryEventType.RECEIVE,
        ):
            # Incomplete transaction views can agree on the total but disagree on
            # the split. Never deduct more than the available external amount.
            amount = payments[0].event.amount
            transferred = sum((leg.event.amount for leg in cash_transfers), start=ZERO)
            if transferred <= amount or transferred.is_close(amount, max_diff=_SPLIT_TOLERANCE):
                parent = payments[0]

        if parent is not None:
            for leg in cash:
                assert leg.event.identifier is not None
                yield leg.event.identifier, parent
            return

        # A single-input or single-output transaction can have several individual
        # payments. Pop those first when matching BCH transfers of the same size.
        bitcoin = [*transfers.values(), *payments]

    by_amount: defaultdict[FVal, list[_Leg]] = defaultdict(list)
    for leg in bitcoin:
        by_amount[leg.event.amount].append(leg)
    for leg in cash:
        if candidates := by_amount.get(leg.event.amount):
            assert leg.event.identifier is not None
            yield leg.event.identifier, candidates.pop()


def exclude_shared_bitcoin_history(
        events: list[HistoryBaseEntry],
        transfers: dict[int, SharedBitcoinTransfer],
        payment_amounts: dict[int, FVal],
) -> list[HistoryBaseEntry]:
    """Combine the owned address effects decoded on either side of the BTC/BCH fork.

    When only BCH knows both addresses, move the lot between the BCH-only address and
    the shared BTC address. The latter's surviving holdings pass to BCH at the fork.
    Record the net external amounts for reports, which otherwise read the original
    amounts from history.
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
        addresses = [wallet_pool(bucket).location_label for bucket, _ in legs]
        is_transfer = event.event_type == HistoryEventType.TRANSFER and len(legs) == 2
        for index, (bucket, direction) in enumerate(legs):
            key = _BitcoinEffect(
                event.timestamp, addresses[index], direction, tx_ref,
                event.event_subtype == HistoryEventSubType.FEE,
            )
            effects[key].append(_Leg(
                event, bucket, addresses[1 - index] if is_transfer else None,
            ))

    excluded: set[int] = set()
    matched: defaultdict[int, dict[EventDirection, _Leg]] = defaultdict(dict)
    for key in bitcoin.keys() & cash.keys():
        for identifier, leg in _match_address_effects(bitcoin[key], cash[key], key.tx_ref):
            matched[identifier][key.direction] = leg

    for identifier, sides in matched.items():
        event, buckets = cash_events[identifier]
        if len(sides) == len(buckets):
            excluded.add(identifier)
        elif (
            len(buckets) == 2 and isinstance(event, BitcoinEvent) and event.tx_ref and
            event.event_type == HistoryEventType.TRANSFER
        ):
            # Exactly one side was matched. Deduct it from the BTC payment without
            # changing the original history row or its spend-before-receipt ordering.
            matched_direction, leg = next(iter(sides.items()))
            outgoing = matched_direction == EventDirection.OUT
            expected = HistoryEventType.SPEND if outgoing else HistoryEventType.RECEIVE
            if (parent := leg.event).event_type != expected:
                continue

            assert parent.identifier is not None
            if parent.amount == event.amount:
                excluded.add(parent.identifier)
                shared = parent
            else:
                payment_amounts[parent.identifier] = payment_amounts.get(
                    parent.identifier, parent.amount,
                ) - event.amount
                shared = event  # A split transfer keeps its own amount and ID on both sides.

            transfers[identifier] = (
                SharedBitcoinTransfer(shared, leg.bucket, event, buckets[1]) if outgoing else
                SharedBitcoinTransfer(event, buckets[0], shared, leg.bucket)
            )

    result = []
    for event in events:
        if event.identifier in excluded:
            continue
        if event.identifier is None or (net := payment_amounts.get(event.identifier)) is None:
            result.append(event)
        elif not net.is_close(ZERO, max_diff=_SPLIT_TOLERANCE):
            residual = copy(event)
            residual.amount = net
            result.append(residual)
    return result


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
