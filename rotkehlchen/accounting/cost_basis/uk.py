"""UK share identification for fungible tokens held by one UK-resident individual.

HMRC CRYPTO22200 treats each day's acquisitions and disposals as single transactions.
The plan is made from the accounting pass's priced acquisitions and taxable disposals,
after resolving swaps, fees, ignored events and transfers. Only unmatched units enter
or leave the ordinary average-cost inventory (the Section 104 holding).
"""
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from rotkehlchen.accounting.cost_basis.base import (
    AverageCostBasisMethod,
    remaining_after_consumption,
)
from rotkehlchen.accounting.cost_basis.lots import (
    BasisSource,
    BucketLots,
    ConsumedLot,
    Lot,
    SpendResult,
    allocate_transfer_amounts,
    sum_lot_amounts,
    sum_lot_quantities,
)
from rotkehlchen.accounting.cost_basis.pools import owner_pool, pool_key_for
from rotkehlchen.accounting.cost_basis.uk_custody import CONVERTED_ORDER, UKCustody
from rotkehlchen.accounting.cost_basis.uk_prices import UKPriceGaps
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.types import Price, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.accounting.cost_basis.base import AssetAcquisitionEvent
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

_TIMEZONE: Final = 'Europe/London'
_EPOCH: Final = date(1970, 1, 1).toordinal()
_MATCH_DAYS: Final = 30
UK_ACQUIRED: Final = 'uk_acquired'
UK_MATCH: Final = 'uk_match'
UK_POOLED_AMOUNT: Final = 'uk_pooled_amount'
UK_DAY_SOURCES: Final = 'uk_day_sources'
UK_TRANSFER_FEES: Final = 'uk_transfer_fees'


def uk_day(timestamp: int) -> int:
    """An ordinal date, including during the 23- and 25-hour clock-change days."""
    try:
        return datetime.fromtimestamp(timestamp // 1000, ZoneInfo(_TIMEZONE)).date().toordinal()
    except (ValueError, OverflowError, OSError):
        # History accepts timestamps outside datetime's range. Use UTC days there.
        return _EPOCH + timestamp // DAY_IN_MILLISECONDS


def uk_replay_start(timestamp: int) -> TimestampMS:
    """An acquisition or a competing same-day sale can change 30 preceding UK dates."""
    return _day_start(uk_day(timestamp) - _MATCH_DAYS)


def _day_start(day: int) -> TimestampMS:
    if day <= _EPOCH:
        return TimestampMS(0)
    if day > date.max.toordinal():
        return TimestampMS((day - _EPOCH) * DAY_IN_MILLISECONDS)
    start = datetime.combine(date.fromordinal(day), time.min, tzinfo=ZoneInfo(_TIMEZONE))
    return TimestampMS(int(start.timestamp()) * 1000)


@dataclass(slots=True)
class _Day:
    purchases: deque[Lot] = field(default_factory=deque)
    sales: list[tuple[int, FVal]] = field(default_factory=list)
    bought: FVal = ZERO
    paid: FVal = ZERO
    sold: FVal = ZERO
    available: FVal = ZERO
    needed: FVal = ZERO
    unpriced: FVal = ZERO
    anchor: int | None = None
    price_refs: set[int] = field(default_factory=set)
    projected_needed: FVal = ZERO
    pending: set[int] = field(default_factory=set)
    can_scale: bool = True
    scaled: set[str] = field(default_factory=set)
    matches: list[tuple[_Day, FVal]] = field(default_factory=list)

    def match(self, purchases: _Day) -> None:
        amount = min(self.needed, purchases.available)
        self.needed = remaining_after_consumption(self.needed, amount)
        purchases.available = remaining_after_consumption(purchases.available, amount)
        self.matches.append((purchases, amount))

    def take(self, amount: FVal) -> list[ConsumedLot]:
        """Attribute quantities to real receipts at their common daily acquisition rate."""
        result = []
        while amount > ZERO:
            lot = self.purchases[0]
            used = min(lot.remaining_amount, amount)
            result.append(ConsumedLot(lot, used, lot.rate, True))
            amount = remaining_after_consumption(amount, used)
            lot.remaining_amount = remaining_after_consumption(lot.remaining_amount, used)
            if lot.remaining_amount == ZERO:
                self.purchases.popleft()
        return result


@dataclass(slots=True)
class _HeldMatch:
    """Direct units on hand between their purchase and a later same-day sale."""
    amount: FVal  # Original quantity reserved for sales still to come.
    net: FVal  # Units left after fees that exceeded Section 104.
    fee_rate: FVal = ZERO
    fee_receipts: tuple[int, ...] = ()


class UKMatching:
    """Plan a linear walk of each asset's daily totals, then replay into Section 104.

    A sale before a checkpoint can already own part of a later purchase. Only those
    reservations cross the checkpoint. All other matches are recomputed from complete
    UK days, so edits, removals and purchases added after a report can change past PnL.
    """

    def __init__(self) -> None:
        self.days: defaultdict[Bucket, defaultdict[int, _Day]] = defaultdict(
            lambda: defaultdict(_Day),
        )
        self.reserved: dict[int, FVal] = {}
        self.retained_sales: set[int] = set()
        self.acquired: dict[int, str] = {}
        self.receipts: dict[int, Lot] = {}
        self.disposals: dict[int, list[ConsumedLot]] = {}
        self.sources: dict[int, list[int]] = {}
        self.gaps = UKPriceGaps()
        self.held_matches: defaultdict[Bucket, dict[int, _HeldMatch]] = defaultdict(dict)
        self.transfer_fees: defaultdict[int, set[int]] = defaultdict(set)
        self.scaled_receipts: set[int] = set()
        self.scaled_sales: dict[int, list[int]] = {}

    def acquire(
            self,
            pool: Bucket,
            event: HistoryBaseEntry,
            amount: FVal,
            basis: FVal,
            basis_source: BasisSource | None,
    ) -> None:
        assert event.identifier is not None
        self.acquired[event.identifier] = str(amount)
        day = self.days[pool][uk_day(event.timestamp)]
        day.bought = sum_lot_quantities((day.bought.num, amount.num))
        day.paid += amount * basis
        lot = Lot(
            lot_id=str(event.identifier), timestamp=ts_ms_to_sec(event.timestamp),
            amount=amount, rate=Price(basis), index=event.identifier, basis_source=basis_source,
        )
        if reserved := self.reserved.get(event.identifier):
            # A changed reward may be smaller than a reservation in the old checkpoint.
            # The replay check will rewind past the sale before writing any rows.
            lot.remaining_amount = remaining_after_consumption(amount, min(amount, reserved))
        day.available = sum_lot_quantities((day.available.num, lot.remaining_amount.num))
        day.purchases.append(lot)

    def unpriced_receipt(
            self,
            pool: Bucket,
            event: HistoryBaseEntry,
            anchor: int | None,
            price_inputs: list[int],
            carry: bool,
    ) -> None:
        """A missing pool leg suppresses the receipt, but its quantity is known."""
        assert event.identifier is not None
        if carry:
            # Carried units affect only the pool after the payout.
            if anchor is not None:
                self.gaps.inputs[anchor][pool.asset] = price_inputs
            self.gaps.additions[event.identifier].append((
                pool, event.amount, {anchor} if anchor is not None else set(price_inputs),
            ))
            return

        day = self.days[pool][uk_day(event.timestamp)]
        day.unpriced = sum_lot_quantities((day.unpriced.num, event.amount.num))
        if anchor is None:
            # Position collections have no outgoing payment to store the allocation on.
            day.price_refs.update(price_inputs)
            return
        if day.anchor is None:
            day.anchor = anchor
            day.price_refs.add(anchor)
        self.gaps.inputs[day.anchor].setdefault(pool.asset, []).extend(price_inputs)

    def dispose(
            self,
            pool: Bucket,
            event: HistoryBaseEntry,
            amount: FVal,
            custody: SpendResult,
    ) -> None:
        """Plan only the units being debited, excluding any unobserved aToken shortfall."""
        if amount == ZERO:
            return

        assert event.identifier is not None
        day = self.days[pool][uk_day(event.timestamp)]
        day.sales.append((event.identifier, amount))
        day.sold = sum_lot_quantities((day.sold.num, amount.num))
        if day.sold > day.bought or custody.uncovered_amount > ZERO:
            day.can_scale = False
        for part in custody.consumed:
            if (receipt := part.lot.receipt_id) is not None:
                if receipt not in self.scaled_receipts:
                    # A different asset's holding can contain unrelated purchases.
                    # Its average must never replace a planned same-day match.
                    day.can_scale = False
                    break
                day.scaled.add(part.lot.lot_id)
        day.needed = day.projected_needed = day.sold

    def _project_purchases(
            self,
            pool: Bucket,
            day: _Day,
            pending: deque[tuple[int, _Day]],
    ) -> None:
        """Trace the same matching order with the missing quantities included.

        A restored purchase may displace a later purchase onto the next sale, or
        into Section 104. Keep these quantities separate from the actual lots.
        """
        available = day.available
        possible = sum_lot_quantities((available.num, day.unpriced.num))
        independent = day.unpriced
        released: set[int] = set()
        for _, sale in ((0, day), *pending):
            if possible == ZERO:
                break
            used = min(available, sale.needed)
            projected = min(possible, sale.projected_needed)
            # A second missing purchase could be the first quote repaired. It can
            # still match a sale that the all-prices projection has already covered.
            candidate = min(independent, remaining_after_consumption(sale.needed, used))
            independent = remaining_after_consumption(independent, candidate)
            if used > ZERO or projected > ZERO or candidate > ZERO:
                sale.pending.update(day.price_refs)
            # A different missing purchase may satisfy this sale in the projection.
            # Repairing just an earlier gap can still release priced units to it.
            if sale.needed > used:
                sale.pending.update(released)
            if projected < used:
                released.update(sale.pending)
            sale.projected_needed = remaining_after_consumption(sale.projected_needed, projected)
            available = remaining_after_consumption(available, used)
            possible = remaining_after_consumption(possible, projected)

        if possible > ZERO and (day.price_refs or possible > available):
            released.update(day.price_refs)
            event_id = min(day.price_refs) if day.price_refs else day.purchases[0].index
            self.gaps.additions[event_id].append((
                pool, remaining_after_consumption(possible, available), released,
            ))

    def plan(self) -> None:
        """Reserve same-day units before offering the excess to the oldest open sale."""
        for pool, days in self.days.items():
            project = any(d.unpriced > ZERO for d in days.values())
            pending: deque[tuple[int, _Day]] = deque()
            for ordinal, day in sorted(days.items()):
                while pending and ordinal - pending[0][0] > _MATCH_DAYS:
                    pending.popleft()
                if project and (day.available > ZERO or day.unpriced > ZERO):
                    self._project_purchases(pool, day, pending)
                if day.available > ZERO and day.needed > ZERO:
                    day.match(day)
                while pending and day.available > ZERO:
                    sale = pending[0][1]
                    sale.match(day)
                    if sale.needed == ZERO:
                        pending.popleft()
                if day.needed > ZERO:
                    pending.append((ordinal, day))

            for day in days.values():
                if day.bought == day.available:
                    continue

                rate = Price(day.paid / day.bought)
                sources = [lot.index for lot in day.purchases]
                unpriced = any(lot.basis_source == BasisSource.UNPRICED for lot in day.purchases)
                for lot in day.purchases:
                    if unpriced:
                        lot.basis_source = BasisSource.UNPRICED
                    lot.rate = rate
                    self.receipts[lot.index] = lot
                    if len(sources) > 1:
                        # Link all contributors once, avoiding a purchase x disposal expansion.
                        self.sources[lot.index] = (
                            sources if lot.index == sources[0] else [sources[0]]
                        )
                if (
                    day.can_scale and day.scaled and
                    day.scaled.issubset(lot.lot_id for lot in day.purchases) and
                    day.sold == remaining_after_consumption(
                        day.bought, day.available,
                    ) and
                    len(day.matches) == 1 and day.matches[0][0] is day
                ):
                    self.scaled_sales[sources[0]] = [event_id for event_id, _ in day.sales]
                day.purchases = deque(lot for lot in day.purchases if lot.remaining_amount > ZERO)

            for day in days.values():
                if day.pending:
                    for sale_id, _ in day.sales:
                        self.gaps.direct[sale_id].update(day.pending)
                    if day.needed > day.projected_needed:
                        # Repricing avoids this draw on Section 104, keeping the
                        # old units in the average even if the purchase is fully matched.
                        self.gaps.additions[day.sales[0][0]].append((
                            pool, remaining_after_consumption(day.needed, day.projected_needed),
                            day.pending,
                        ))
                if day.matches:
                    self._allocate(day)
                    day.matches.clear()
        self.days.clear()

    def changed_sale(self, cursor: DBCursor, from_ts: TimestampMS) -> TimestampMS | None:
        """Validate both the eligible quantities and the prices across a replay boundary.

        A missing quote can suppress a whole liquidity receipt. The previous sale may
        have no matching lot to check, or may need to release another reservation.
        Only purchases up to 30 London dates after the last retained sale can matter.
        """
        first, last = cursor.execute(
            "SELECT MIN(timestamp), MAX(timestamp) FROM event_cost_basis "
            "WHERE direction='spend' AND is_taxable=1 AND timestamp>=? AND timestamp<?",
            (uk_replay_start(from_ts), from_ts),
        ).fetchone()
        if first is None:
            return None

        # A straddling group or matched transfer can pull replay into the middle of
        # a London day. An earlier receipt still shares the repriced daily average.
        first_purchase = _day_start(uk_day(from_ts))
        for event_id, previous in cursor.execute(
            f"SELECT h.identifier, c.lots_consumed_json ->> '$.{UK_ACQUIRED}' "
            'FROM history_events h LEFT JOIN event_cost_basis c ON '
            "c.event_identifier=h.identifier AND c.direction='receive' "
            'WHERE h.timestamp>=? AND h.timestamp<?',
            (first_purchase, _day_start(uk_day(last) + _MATCH_DAYS + 1)),
        ):
            if self.acquired.get(event_id) != previous:
                return TimestampMS(first)

        for sold, lot_id, unit_cost in cursor.execute(
            "SELECT c.timestamp, lot.value ->> '$.lot_id', lot.value ->> '$.basis_per_unit' "
            'FROM event_cost_basis c, json_each(c.lots_consumed_json) lot '
            "WHERE c.direction='spend' AND c.is_taxable=1 AND c.timestamp>=? AND c.timestamp<? "
            f"AND lot.value ->> '$.{UK_MATCH}'=1 AND lot.value ->> '$.acquired_at'>=? "
            'ORDER BY c.timestamp',
            (first, from_ts, ts_ms_to_sec(first_purchase)),
        ):
            receipt = self.receipts.get(int(lot_id))
            if receipt is None or str(receipt.rate) != unit_cost:
                return TimestampMS(sold)
        return None

    def _allocate(self, day: _Day) -> None:
        """Split the day's matches proportionally, preserving both sale and purchase totals.

        For repeating fractions, keep enough in this share that all outstanding units
        can still fit in the later matches and the Section 104 portion.
        """
        remaining = [amount for _, amount in day.matches]
        unsold = day.sold
        for sale_id, sold in day.sales:
            lots = self.disposals[sale_id] = []
            outstanding = sold
            later = unsold
            for i, (purchases, amount) in enumerate(day.matches):
                later = remaining_after_consumption(later, remaining[i])
                minimum = (
                    remaining_after_consumption(outstanding, later)
                    if outstanding > later else ZERO
                )
                maximum = min(outstanding, remaining[i])
                share = maximum if maximum == minimum else max(
                    minimum, min(maximum, sold * amount / day.sold),
                )
                lots.extend(purchases.take(share))
                remaining[i] = remaining_after_consumption(remaining[i], share)
                outstanding = remaining_after_consumption(outstanding, share)
            unsold = remaining_after_consumption(unsold, sold)

    def receipt(self, pool: Bucket, event_id: int) -> Lot | None:
        """Only the residual quantity and its share of acquisition cost enter Section 104."""
        sold = self.reserved.pop(event_id, ZERO)
        if (lot := self.receipts.get(event_id)) is None:
            return None

        direct = remaining_after_consumption(lot.amount, lot.remaining_amount)
        if direct > sold:
            held = remaining_after_consumption(direct, sold)
            self.held_matches[pool][event_id] = _HeldMatch(amount=held, net=held)
        return lot

    def carry_transfer_fee(
            self,
            pool: Bucket,
            receipt_id: int,
            cost: FVal,
            shortfall: FVal,
    ) -> None:
        """If the fee used the last pooled units, carry their cost on the direct units
        still held. Earlier sales and purchases yet to arrive cannot absorb this cost.
        A zero cost may reflect a missing price, so keep the pool link in that case too.
        """
        if not (held := self.held_matches.get(pool)):
            return

        # A purchase can be fully matched even though part of the transfer lacks
        # history. Only its net units can then fund the sale. Keep its full cost.
        if shortfall > ZERO:
            amounts = [match.net for match in held.values()]
            total = sum_lot_quantities([amount.num for amount in amounts])
            if shortfall < total:
                for match, net in zip(held.values(), allocate_transfer_amounts(
                    amounts, total, remaining_after_consumption(total, shortfall),
                ), strict=True):
                    match.net = net

        rate = cost / sum_lot_quantities([match.amount.num for match in held.values()])
        for match in held.values():
            match.fee_rate += rate
            match.fee_receipts += (receipt_id,)

    def consume_matches(
            self,
            pool: Bucket,
            event_id: int,
            matched: list[ConsumedLot],
    ) -> None:
        """Apply held fees before computing the sale's Section 104 portion."""
        held = self.held_matches[pool]
        for i, part in enumerate(matched):
            key = part.lot.index
            if (match := held.get(key)) is None:
                self.reserved[key] = sum_lot_quantities((
                    self.reserved.get(key, ZERO).num, part.amount.num,
                ))
                continue

            if match.fee_receipts:
                self.transfer_fees[event_id].update(match.fee_receipts)
                rate = part.basis_per_unit + match.fee_rate
                if match.net != match.amount:
                    net = match.net
                    if part.amount < match.amount:
                        net, _ = allocate_transfer_amounts(
                            [part.amount, remaining_after_consumption(match.amount, part.amount)],
                            match.amount, match.net,
                        )
                    rate = rate * part.amount / net
                    matched[i] = part._replace(amount=net, basis_per_unit=rate)
                else:
                    matched[i] = part._replace(basis_per_unit=rate)
            if match.amount == part.amount:
                del held[key]
            else:
                match.amount = remaining_after_consumption(match.amount, part.amount)
                match.net = remaining_after_consumption(match.net, matched[i].amount)


class _Section104(BucketLots[Bucket]):
    def debit_fee(
            self,
            bucket: Bucket,
            event: HistoryBaseEntry,
            fee: FVal,
            exclude_receipts: frozenset[int],
    ) -> tuple[FVal, FVal | None]:
        """Return the fee paid from Section 104 and the cost of any exhausted pool.

        A prior sibling's uncovered receipt is still protected. Surviving pooled
        units keep their original identity and the whole pre-fee pool cost.
        """
        if not self.has_bucket(bucket):
            return ZERO, None

        manager = self._for_write(self.pool_key(bucket))
        assert isinstance(manager, AverageCostBasisMethod)
        cost = manager.current_total_acb
        consumed = self.extract(
            bucket, event.asset, fee, event,
            exclude=lambda lot: isinstance(lot, Lot) and lot.receipt_id in exclude_receipts,
        )
        if consumed and manager.current_amount == ZERO:
            return sum_lot_amounts(consumed), cost

        manager.current_total_acb = cost
        return sum_lot_amounts(consumed), None


class _MatchedTransfer(ConsumedLot):
    """Custody in transit for units already assigned to a sale outside Section 104.

    Lot scaling preserves the type via _replace. A deposit preserves the lot order.
    """
    __slots__ = ()


class UKInventory(BucketLots[Bucket]):
    """Track physical lots by custody and the owner's Section 104 holding independently.

    A sale can match next month's purchase. Its units leave custody now but remain
    in the tax pool. Conversely, units bought for a later same-day sale can move
    between wallets or into a validator without ever joining the tax pool.
    """

    def __init__(self, settings: DBSettings, matching: UKMatching) -> None:
        super().__init__(settings, pool_key=pool_key_for(False), manager_factory=UKCustody)
        self.matching = matching
        self.section104 = _Section104(settings, pool_key=owner_pool)
        self._charging_fee = False

    def obtain(
            self,
            bucket: Bucket,
            lot_id: str,
            amount: FVal,
            basis_per_unit: FVal,
            timestamp: Timestamp,
            order: int | None = None,
            basis_source: BasisSource | None = None,
            receipt_id: int | None = None,
            acquisition_date_known: bool = True,
            *,
            acquisition_id: int | None = None,
    ) -> None:
        pooled = amount
        if acquisition_id is not None:
            if (
                (sales := self.matching.scaled_sales.get(acquisition_id)) and
                self.section104.amount_remaining(bucket) == ZERO
            ):
                # Only this day's purchases fund these sales. The lot book adjusts
                # their common rate for a change in units within the same holding.
                for sale_id in sales:
                    for part in self.matching.disposals.pop(sale_id):
                        part.lot.remaining_amount = part.lot.amount
            if (purchase := self.matching.receipt(owner_pool(bucket), acquisition_id)) is not None:
                pooled, basis_per_unit = purchase.remaining_amount, purchase.rate
                basis_source = purchase.basis_source
        super().obtain(
            bucket, lot_id, amount, basis_per_unit, timestamp, order, basis_source, receipt_id,
            acquisition_date_known,
        )
        if pooled > ZERO:
            self.section104.obtain(
                bucket, lot_id, pooled, basis_per_unit, timestamp, order, basis_source, receipt_id,
                acquisition_date_known,
            )

    def spend(
            self,
            bucket: Bucket,
            asset: Asset,
            amount: FVal,
            timestamp: Timestamp,
            event: HistoryBaseEntry | None = None,
    ) -> SpendResult:
        manager = self._for_write(self.pool_key(bucket))
        assert isinstance(manager, UKCustody)
        with manager.ordinary_first():
            super().spend(bucket, asset, amount, timestamp, event)

        event_id = event.identifier if event is not None else None
        matched = self.matching.disposals.get(event_id) if event_id is not None else None
        pool = owner_pool(bucket)
        remaining = amount
        if matched and event_id is not None:
            self.matching.consume_matches(pool, event_id, matched)
            remaining = remaining_after_consumption(amount, sum_lot_amounts(matched))
        if remaining > ZERO:
            pooled = self.section104.spend(bucket, asset, remaining, timestamp, event)
            if pool in self.matching.gaps.pools:
                self.matching.gaps.draw(
                    pool, event_id, pooled.uncovered_amount,
                    depleted=self.section104.amount_remaining(bucket) == ZERO,
                )
        else:
            pooled = SpendResult([], ZERO, ZERO, ZERO)
        if not matched or event is None:
            return pooled
        return SpendResult(
            consumed=matched + pooled.consumed,
            taxable_amount=amount,
            taxable_basis=sum(
                (part.basis_per_unit * part.amount for part in matched),
                start=pooled.taxable_basis,
            ),
            taxfree_basis=ZERO,
            uncovered_amount=pooled.uncovered_amount,
        )

    def uncovered_prices(self, bucket: Bucket, amount: FVal) -> frozenset[tuple[str, int]]:
        """Transfer the missing quantity once, even when it funds multiple payouts."""
        pool = owner_pool(bucket)
        if (pending := self.matching.gaps.pools.get(pool)) is None or pending.extra == ZERO:
            return frozenset()
        return self.matching.gaps.draw(
            pool, None, amount, depleted=self.section104.amount_remaining(bucket) == ZERO,
        )

    def extract(
            self,
            source: Bucket,
            asset: Asset,
            amount: FVal | None,
            event: HistoryBaseEntry | None = None,
            exclude: Callable[[AssetAcquisitionEvent], bool] | None = None,
            *,
            within_pool: bool = False,
    ) -> list[ConsumedLot]:
        moved = super().extract(source, asset, amount, event, exclude, within_pool=within_pool)
        if self._charging_fee or not moved:
            return moved

        # A pending 30-day match can offset converted units in the net difference
        # between custody and Section 104. Identify the actual converted slices.
        returned: list[ConsumedLot] = []
        for part in moved:
            if part.lot.index != CONVERTED_ORDER:
                break
            returned.append(_MatchedTransfer(part.lot, part.amount, part.lot.rate, False))
        if returned:
            moved = moved[len(returned):]
        if not moved:
            return returned

        # A basis transfer can include both pooled units and a direct match. Only
        # the former transfer Section 104 cost. Keep the latter in physical custody.
        covered = sum_lot_amounts(moved)
        carried = self.section104.extract(source, asset, covered, event)
        direct = remaining_after_consumption(covered, sum_lot_amounts(carried))
        if carried and (pool := owner_pool(source)) in self.matching.gaps.pools:
            days = self.matching.gaps.draw(
                pool, None, ZERO, depleted=self.section104.amount_remaining(source) == ZERO,
            )
            carried = [
                part._replace(lot=replace(part.lot, pending_prices=days)) for part in carried
            ]
        matched = []
        for part in reversed(moved):
            if direct == ZERO:
                break
            quantity = min(direct, part.amount)
            matched.append(_MatchedTransfer(
                replace(part.lot, index=CONVERTED_ORDER), quantity, part.lot.rate, False,
            ))
            direct = remaining_after_consumption(direct, quantity)
        carried.extend(reversed(matched))
        carried.extend(returned)
        return carried

    def deposit_lots(
            self,
            destination: Bucket,
            moved: list[ConsumedLot],
            ratio: FVal = ONE,
            receipt_id: int | None = None,
            *,
            within_pool: bool = False,
    ) -> None:
        super().deposit_lots(destination, moved, ratio, receipt_id, within_pool=within_pool)
        if not self._charging_fee:
            pooled = [part for part in moved if not isinstance(part, _MatchedTransfer)]
            if pooled:
                self.section104.deposit_lots(destination, pooled, ratio, receipt_id)
                for part in pooled:
                    if days := part.lot.pending_prices:
                        self.matching.gaps.add_to_pool(owner_pool(destination), ZERO, days)

    def apply_transfer_fee(
            self,
            bucket: Bucket,
            event: HistoryBaseEntry,
            moved: list[ConsumedLot],
            covered: FVal,
            fee: FVal,
            exclude_receipts: frozenset[int],
    ) -> bool:
        """Reduce each holding by the fee, preserving its own cost and outstanding units.

        Replaying the physical withdrawal and net deposit into Section 104 would
        reintroduce the direct matches that never belonged to the pool.
        """
        if fee <= ZERO:
            return False

        self._charging_fee = True
        try:
            super().apply_transfer_fee(bucket, event, moved, covered, fee, exclude_receipts)
        finally:
            self._charging_fee = False

        used, cost = self.section104.debit_fee(bucket, event, fee, exclude_receipts)
        if cost is not None or used < fee:
            assert event.identifier is not None
            self.matching.carry_transfer_fee(
                owner_pool(bucket), event.identifier, cost if cost is not None else ZERO,
                remaining_after_consumption(fee, used),
            )
        return cost is not None

    def move_principal(
            self,
            source: Bucket,
            destination: Bucket,
            event: HistoryBaseEntry,
            amount: FVal,
            receipt_id: int | None,
    ) -> list[ConsumedLot]:
        """A same-asset transfer moves custody only. Do not dilute the owner's pool."""
        moved = super().extract(source, event.asset, amount, event)
        super().deposit_lots(destination, moved, receipt_id=receipt_id)
        return moved

    def inherit_lots(self, source: Bucket, destination: Bucket, genesis: Timestamp) -> bool:
        """Seed the new asset from units held at the fork, including same-day purchases."""
        inherited = [part for part in self.snapshot(source) if part.lot.timestamp >= genesis]
        if not inherited:
            return False

        self.deposit_lots(destination, inherited)
        self.add_acb_sources(destination, self.acb_sources(source))
        return True

    def drop_bucket(self, bucket: Bucket) -> None:
        super().drop_bucket(bucket)
        if self.pool_key(bucket) == owner_pool(bucket):
            self.section104.drop_bucket(bucket)
            self.matching.gaps.pools.pop(owner_pool(bucket), None)
