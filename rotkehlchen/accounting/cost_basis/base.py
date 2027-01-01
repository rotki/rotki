import heapq
import logging
from abc import ABC, abstractmethod
from copy import copy, deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, getcontext, localcontext
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.balances.dust import is_dust_shortfall
from rotkehlchen.constants import ZERO
from rotkehlchen.errors.misc import AccountingError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CostBasisMethod, Price, Timestamp

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

_DECIMAL_ZERO: Final = Decimal(0)
_ACB_CHECKPOINT_REL_TOL: Final = FVal('1e-70')


def remaining_after_consumption(amount: FVal, used: FVal) -> FVal:
    """Subtract quantities exactly when consecutive lots use different decimal scales."""
    if amount == used:
        return ZERO

    remainder = amount.num - used.num
    if amount.num - remainder == used.num and remainder + used.num == amount.num:
        return FVal._from_decimal(remainder)

    # A rounded remainder can end the spend before the final lot is reached.
    exponent = min(int(amount.num.as_tuple().exponent), int(used.num.as_tuple().exponent))
    with localcontext(prec=amount.num.adjusted() - exponent + 1):
        return amount - used


def _split_decimal_to_precision(value: Decimal) -> tuple[Decimal, ...]:
    """Split a Decimal wider than the active precision into exact context-sized chunks."""
    if value == _DECIMAL_ZERO:
        return ()

    prec = getcontext().prec
    value_tuple = value.as_tuple()
    digits = value_tuple.digits
    if len(digits) <= prec or not isinstance(value_tuple.exponent, int):
        return (value,)

    sign = value_tuple.sign
    exp = value_tuple.exponent
    total_len = len(digits)
    chunks: list[Decimal] = []
    for start in range(0, total_len, prec):
        chunk_digits = digits[start:start + prec]
        chunk = Decimal((sign, chunk_digits, exp + total_len - start - len(chunk_digits)))
        if chunk != _DECIMAL_ZERO:
            chunks.append(chunk)
    return tuple(chunks)


def _grow_decimal_expansion(
        parts: tuple[Decimal, ...],
        delta: Decimal,
) -> tuple[Decimal, ...]:
    """Add `delta` to an exact non-overlapping Decimal expansion and compress it.

    The exact mathematical sum of the returned tuple equals `sum(parts) + delta`, with the
    last element holding the rounded context-precision total.
    """
    current = parts
    for chunk in _split_decimal_to_precision(delta):
        q = chunk
        grown: list[Decimal] = []
        for part in current:
            s = q + part
            v = s - q
            err = (q - (s - v)) + (part - v)
            if err != _DECIMAL_ZERO:
                grown.append(err)
            q = s
        if q != _DECIMAL_ZERO:
            grown.append(q)

        if len(grown) <= 1:
            current = tuple(grown)
            continue

        # Compress (top-down then bottom-up) so terms stay non-overlapping and O(1) in length.
        q = grown[-1]
        top_down: list[Decimal] = []
        for idx in range(len(grown) - 2, -1, -1):
            part = grown[idx]
            s = q + part
            v = s - q
            err = (q - (s - v)) + (part - v)
            if err != _DECIMAL_ZERO:
                top_down.append(s)
                q = err
            else:
                q = s
        top_down.append(q)
        top_down.reverse()

        q = top_down[0]
        bottom_up: list[Decimal] = []
        for idx in range(1, len(top_down)):
            part = top_down[idx]
            s = q + part
            v = s - q
            err = (q - (s - v)) + (part - v)
            if err != _DECIMAL_ZERO:
                bottom_up.append(err)
            q = s
        if q != _DECIMAL_ZERO:
            bottom_up.append(q)
        current = tuple(bottom_up)
    return current


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class AssetAcquisitionEvent:
    amount: FVal
    remaining_amount: FVal = field(init=False)  # Same as amount but reduced during processing
    timestamp: Timestamp
    rate: Price
    index: int

    def __post_init__(self) -> None:
        self.remaining_amount = self.amount

    def __str__(self) -> str:
        return (
            f'AssetAcquisitionEvent @{self.timestamp}. amount: {self.amount} rate: {self.rate}'
        )

    def __gt__(self, other: Any) -> bool:
        if not isinstance(other, AssetAcquisitionEvent):
            raise NotImplementedError

        return self.timestamp > other.timestamp

    def __lt__(self, other: Any) -> bool:
        if not isinstance(other, AssetAcquisitionEvent):
            raise NotImplementedError

        return self.timestamp < other.timestamp


class AssetAcquisitionHeapElement(NamedTuple):
    """
    https://docs.python.org/3/library/heapq.html#basic-examples

    This represents a heap element for the asset acquisition heap.
    It is a tuple to also carry a priority which is used by the heap algorithm to
    preserve the heap invariant.

    Note:`heapq` uses a min heap implementation i.e. the smallest item comes out first.

    For FIFO, a counter is used as the priority so the first acquisition comes out first.
    For LIFO, a counter is used but negated, so the acquisition added last comes first.
    For HIFO, the amount of the acquisition is used although negated so the
    acquisition with the highest amount comes first.
    """
    priority: FVal | int  # This is only used by heapq algorithm and not accessed from our code
    acquisition_event: AssetAcquisitionEvent

    def __str__(self) -> str:
        return str(self.acquisition_event)


class LotTotals:
    """Keep exact sums of the individual rounded lot values until a bucket total is read."""

    def __init__(self) -> None:
        self.amount = self.basis = _DECIMAL_ZERO
        self._context = getcontext().copy()
        self._context.prec *= 2
        self._context.traps[Inexact] = True

    def _add(self, total: Decimal, delta: Decimal) -> Decimal:
        try:
            return self._context.add(total, delta)
        except Inexact:
            # Leave room for every decimal place in either operand and a possible carry.
            self._context.prec = max(total.adjusted(), delta.adjusted()) - min(
                int(total.as_tuple().exponent), int(delta.as_tuple().exponent),
            ) + 2
            return self._context.add(total, delta)

    def adjust(self, amount: FVal, rate: FVal, *, remove: bool = False) -> None:
        basis = amount.num * rate.num
        self.amount = self._add(self.amount, amount.num.copy_negate() if remove else amount.num)
        self.basis = self._add(self.basis, basis.copy_negate() if remove else basis)


class BaseCostBasisMethod(ABC):
    """The base class in which every other cost basis method inherits from."""
    def __init__(self) -> None:
        self._acquisitions_heap: list[AssetAcquisitionHeapElement] = []
        self._excluded_count = 0
        self.lot_totals: LotTotals | None = None

    def clone(self) -> BaseCostBasisMethod:
        """Keep exact heap order and ACB totals, but isolate each mutable remaining amount."""
        result = copy(self)
        if self.lot_totals is not None:
            result.lot_totals = deepcopy(self.lot_totals)
        result._acquisitions_heap = [
            entry._replace(acquisition_event=copy(entry.acquisition_event))
            for entry in self._acquisitions_heap
        ]
        return result

    @abstractmethod
    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        """
        The core method. Should be implemented by subclasses.
        This method takes a new acquisition and decides where to insert it
        and thus determines the PnL order.

        `order` is the position of the acquisition among all acquisitions, for an acquisition
        that is added later than it was made, e.g. when it moves between pools. Methods that
        consume by arrival use it instead of the arrival counter. A pool must be fed either
        always or never with it, since the two orders are not comparable.
        """

    def processing_iterator(self) -> Iterator[AssetAcquisitionEvent]:
        """
        Iteration method over acquisition events.
        We can't return here Tuple of AssetAcquisitionEvents as we need to return
        the first event each time but _acquisitions may be not modified between iterations.
        """
        while len(self._acquisitions_heap) > 0:
            yield self._acquisitions_heap[0].acquisition_event

    def excluding_acquisitions(
            self,
            exclude: Callable[[AssetAcquisitionEvent], bool],
    ) -> Generator[AssetAcquisitionEvent]:
        """Temporarily skip reserved heap entries without changing the pool average.
        Close before reading the remaining heap size, including after a partial extraction.
        """
        skipped = []
        try:
            for lot in self.processing_iterator():
                if exclude(lot):
                    skipped.append(heapq.heappop(self._acquisitions_heap))
                    self._excluded_count += 1
                else:
                    yield lot
        finally:
            self._excluded_count -= len(skipped)
            for entry in skipped:
                heapq.heappush(self._acquisitions_heap, entry)

    def peek_acquisitions(self) -> Iterator[AssetAcquisitionEvent]:
        """Visit lots in priority order without splitting them or copying the entire pool."""
        if not (heap := self._acquisitions_heap):
            return

        pending = [(heap[0], 0)]
        while pending:
            entry, index = heapq.heappop(pending)
            yield entry.acquisition_event
            for child in (2 * index + 1, 2 * index + 2):
                if child < len(heap):
                    heapq.heappush(pending, (heap[child], child))

    def get_acquisitions(self) -> tuple[AssetAcquisitionEvent, ...]:
        """Returns read-only _acquisitions"""
        return tuple(entry.acquisition_event for entry in self._acquisitions_heap)

    def consume_result(
            self,
            used_amount: FVal,
            asset: Asset,
            event: HistoryBaseEntry | None = None,
    ) -> None:
        """
        This function should be used to consume results of the
        currently processed event (received from __next__)
        The current event's remaining_amount will be decreased by used_amount
        If event's remaining_amount will become ZERO, the event will be deleted
        May raise:
        - IndexError if the method was called when acquisitions were empty
        """
        assert ZERO <= used_amount <= self._acquisitions_heap[0].acquisition_event.remaining_amount, (  # noqa: E501
            f'Used amount must be in the interval '
            f'[0, {self._acquisitions_heap[0].acquisition_event.remaining_amount}] '
            f'but it was {used_amount} for {asset if event is None else event}'
        )

        lot = self._acquisitions_heap[0].acquisition_event
        before = lot.remaining_amount
        lot.remaining_amount = remaining_after_consumption(before, used_amount)
        if lot.remaining_amount == ZERO:
            heapq.heappop(self._acquisitions_heap)

        if self.lot_totals is not None:
            # Replace the actual lot contribution. Subtracting the spend value alone can
            # leave a residual when a partial lot and its spent part round independently.
            self.lot_totals.adjust(before, lot.rate, remove=True)
            if lot.remaining_amount != ZERO:
                self.lot_totals.adjust(lot.remaining_amount, lot.rate)

    def calculate_spend_cost_basis(
            self,
            spending_amount: FVal,
            spending_asset: Asset,
            timestamp: Timestamp,
            settings: DBSettings,
            average_cost_basis: FVal | None = None,
            event: HistoryBaseEntry | None = None,
    ) -> CostBasisInfo:
        """
        When spending `spending_amount` of `spending_asset` at `timestamp` this function
        calculates using the method defined by class the corresponding buy(s) from which to do profit calculation.
        It also applies the "free after given time period" rule
        which applies for some jurisdictions such as 1 year for Germany.

        If `average_cost_basis` is provided, it is used as the acquisition cost.

        Returns the information in a CostBasisInfo object if enough acquisitions have
        been found.
        """  # noqa: E501
        remaining_sold_amount = spending_amount
        taxfree_bought_cost = taxable_bought_cost = taxable_amount = taxfree_amount = ZERO
        matched_acquisitions = []

        for acquisition_event in self.processing_iterator():
            if settings.taxfree_after_period is None:
                at_taxfree_period = False
            else:
                at_taxfree_period = acquisition_event.timestamp + settings.taxfree_after_period < timestamp  # noqa: E501

            if remaining_sold_amount < acquisition_event.remaining_amount:
                acquisition_rate = acquisition_event.rate if average_cost_basis is None else average_cost_basis  # noqa: E501
                acquisition_cost = acquisition_rate * remaining_sold_amount

                taxable = True
                if at_taxfree_period:
                    taxfree_amount += remaining_sold_amount
                    taxfree_bought_cost += acquisition_cost
                    taxable = False
                else:
                    taxable_amount += remaining_sold_amount
                    taxable_bought_cost += acquisition_cost

                if log.isEnabledFor(logging.DEBUG):
                    log.debug(
                        'Spend uses up part of historical acquisition',
                        tax_status='TAX-FREE' if at_taxfree_period else 'TAXABLE',
                        used_amount=remaining_sold_amount,
                        from_amount=acquisition_event.amount,
                        asset=spending_asset,
                        acquisition_rate=acquisition_event.rate,
                        profit_currency=settings.main_currency,
                        time=acquisition_event.timestamp,
                    )
                matched_acquisitions.append(MatchedAcquisition(
                    amount=remaining_sold_amount,
                    event=acquisition_event,
                    taxable=taxable,
                ))
                self.consume_result(
                    used_amount=remaining_sold_amount,
                    asset=spending_asset,
                    event=event,
                )
                remaining_sold_amount = ZERO
                # stop iterating since we found all acquisitions to satisfy this spend
                break

            remaining_sold_amount = remaining_after_consumption(
                remaining_sold_amount, acquisition_event.remaining_amount,
            )
            acquisition_rate = acquisition_event.rate if average_cost_basis is None else average_cost_basis  # noqa: E501
            acquisition_cost = acquisition_rate * acquisition_event.remaining_amount
            taxable = True
            if at_taxfree_period:
                taxfree_amount += acquisition_event.remaining_amount
                taxfree_bought_cost += acquisition_cost
                taxable = False
            else:
                taxable_amount += acquisition_event.remaining_amount
                taxable_bought_cost += acquisition_cost

            if log.isEnabledFor(logging.DEBUG):
                log.debug(
                    'Spend uses up entire historical acquisition',
                    tax_status='TAX-FREE' if at_taxfree_period else 'TAXABLE',
                    bought_amount=acquisition_event.remaining_amount,
                    asset=spending_asset,
                    acquisition_rate=acquisition_event.rate,
                    profit_currency=settings.main_currency,
                    time=acquisition_event.timestamp,
                )
            matched_acquisitions.append(MatchedAcquisition(
                amount=acquisition_event.remaining_amount,
                event=acquisition_event,
                taxable=taxable,
            ))
            self.consume_result(
                used_amount=acquisition_event.remaining_amount,
                asset=spending_asset,
                event=event,
            )
            if remaining_sold_amount == ZERO:
                break

        if remaining_sold_amount != ZERO:
            if is_dust_shortfall(
                amount=remaining_sold_amount,
                threshold=settings.negative_balance_dust_threshold,
            ):
                log.debug(
                    'Ignoring dust cost-basis shortfall during spend calculation',
                    asset=spending_asset,
                    timestamp=timestamp,
                    spending_amount=spending_amount,
                    shortfall=remaining_sold_amount,
                    threshold=settings.negative_balance_dust_threshold,
                )
                if not (taxable_amount == ZERO and taxfree_amount > ZERO):
                    taxable_amount = spending_amount - taxfree_amount
                remaining_sold_amount = ZERO
            else:
                taxable_amount = spending_amount - taxfree_amount

        return CostBasisInfo(
            taxable_amount=taxable_amount,
            taxable_bought_cost=taxable_bought_cost,
            taxfree_bought_cost=taxfree_bought_cost,
            matched_acquisitions=matched_acquisitions,
            missing_amount=remaining_sold_amount,
        )

    def __len__(self) -> int:
        return len(self._acquisitions_heap)


class FIFOCostBasisMethod(BaseCostBasisMethod):
    """
    Accounting in FIFO (first-in-first-out) method.
    https://www.investopedia.com/terms/f/fifo.asp
    """
    def __init__(self) -> None:
        super().__init__()
        self._count = 0

    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        """Adds an acquisition to the `_acquisitions_heap` using a counter to achieve the FIFO order."""  # noqa: E501
        heapq.heappush(self._acquisitions_heap, AssetAcquisitionHeapElement(self._count if order is None else order, acquisition))  # noqa: E501
        self._count += 1


class LIFOCostBasisMethod(BaseCostBasisMethod):
    """
    Accounting in LIFO (last-in-first-out) method.
    https://www.investopedia.com/terms/l/lifo.asp
    """
    def __init__(self) -> None:
        super().__init__()
        self._count = 0

    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        """Adds an acquisition to the `_acquisitions_heap` using a negated counter to achieve the LIFO order."""  # noqa: E501
        heapq.heappush(self._acquisitions_heap, AssetAcquisitionHeapElement(-(self._count if order is None else order), acquisition))  # noqa: E501
        self._count += 1


class HIFOCostBasisMethod(BaseCostBasisMethod):
    """
    Accounting in HIFO (highest-in-first-out) method.
    https://www.investopedia.com/terms/h/hifo.asp
    """
    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        """
        Adds an acquisition to the `_acquisitions_heap` using the negated rate
        of the acquisition to achieve the HIFO order.
        """
        heapq.heappush(self._acquisitions_heap, AssetAcquisitionHeapElement(-acquisition.rate, acquisition))  # noqa: E501


class AverageCostBasisMethod(BaseCostBasisMethod):
    """
    Accounting in Average Cost Basis(ACB) method.

    This accounting method is used for several jurisdictions. The examples are:
        1. For Canada: https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4037/t4037-22e.pdf, page 23
        2. For UK: https://assets.publishing.service.gov.uk/government/uploads/system/uploads/attachment_data/file/877369/HS284_Example_3_2020.pdf

    Also an overall explanation of the method can be found here:
        https://www.investopedia.com/terms/a/averagecostbasismethod.asp

    For more details and explanations go here:
        https://github.com/rotki/rotki/issues/5561#issuecomment-1423338938
    """  # noqa: E501
    def __init__(self) -> None:
        super().__init__()
        self._count = 0
        # keeps track of the amount of the asset remaining after every acquisition or spend
        self.current_amount = ZERO
        # the current total cost basis of the asset
        self.current_total_acb = ZERO
        # Exact non-overlapping expansion for `current_amount` when additions/subtractions round;
        # empty on the ordinary exact path so `add_in_event` and `consume_result` stay O(1).
        self._amount_terms: tuple[Decimal, ...] = ()

    def _adjust_current_amount(self, delta: Decimal) -> FVal:
        """Update `self.current_amount` by `delta`, preserving exact remainders across rounding."""
        if not self._amount_terms:
            prev = self.current_amount.num
            total = prev + delta
            if total - prev == delta and total - delta == prev:
                result = FVal._from_decimal(total)
                self.current_amount = result
                return result
            terms = _grow_decimal_expansion(_split_decimal_to_precision(prev), delta)
        else:
            terms = _grow_decimal_expansion(self._amount_terms, delta)

        if not terms:
            self._amount_terms = ()
            self.current_amount = ZERO
            return ZERO

        self._amount_terms = terms if len(terms) > 1 else ()
        result = FVal._from_decimal(terms[-1])
        self.current_amount = result
        return result

    def restore_totals(self, current_amount: FVal, current_total_acb: FVal) -> None:
        """Restore serialized ACB totals after validating them against the restored lots.

        Rebuilds the exact amount expansion from the lots so later spends stay accurate, and
        raises DeserializationError if the serialized totals contradict the surviving lots.
        """
        if len(self._acquisitions_heap) == 0:
            if current_amount != ZERO or current_total_acb != ZERO:
                raise DeserializationError(
                    f'Inconsistent ACB checkpoint: empty bucket has totals '
                    f'amount={current_amount}, acb={current_total_acb}',
                )
            self.current_amount = self.current_total_acb = ZERO
            self._amount_terms = ()
            return

        terms: tuple[Decimal, ...] = ()
        for entry in self._acquisitions_heap:
            lot_remaining = entry.acquisition_event.remaining_amount
            if lot_remaining <= ZERO:
                raise DeserializationError(
                    f'Inconsistent ACB checkpoint: non-positive lot remaining amount '
                    f'{lot_remaining}',
                )
            terms = _grow_decimal_expansion(terms, lot_remaining.num)

        if not terms or terms[-1] <= _DECIMAL_ZERO:
            raise DeserializationError(
                'Inconsistent ACB checkpoint: surviving lots do not sum to a positive amount',
            )

        # A partial debit keeps the exact singleton, which can be wider than the
        # context. Replacing it with the leading expansion term would reprice it.
        if len(self._acquisitions_heap) == 1:
            expected_amount = self._acquisitions_heap[0].acquisition_event.remaining_amount
            terms = ()
        else:
            expected_amount = FVal._from_decimal(terms[-1])
        if current_amount <= ZERO or current_total_acb < ZERO:
            raise DeserializationError(
                f'Inconsistent ACB checkpoint: surviving lots total {expected_amount} '
                f'but serialized totals are amount={current_amount}, acb={current_total_acb}',
            )

        if abs(current_amount - expected_amount) > expected_amount * _ACB_CHECKPOINT_REL_TOL:
            raise DeserializationError(
                f'Inconsistent ACB checkpoint: surviving lots total {expected_amount} '
                f'but serialized amount is {current_amount}',
            )

        self._amount_terms = terms if len(terms) > 1 else ()
        self.current_amount = expected_amount
        if current_amount != expected_amount:
            self.current_total_acb = current_total_acb * (expected_amount / current_amount)
        else:
            self.current_total_acb = current_total_acb

    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        """
        Adds an acquisition to the `_acquisitions_heap` in order of time seen.

        It also calculates the average cost basis of that acquisition with respect to the
        previous average cost basis.

        The formula used to calculate the average cost basis of an acquisition is:
        [Previous Total ACB] + [Cost of New Shares] + [Transaction Costs]
        """
        heapq.heappush(
            self._acquisitions_heap,
            AssetAcquisitionHeapElement(self._count if order is None else order, acquisition),
        )
        self.current_total_acb += acquisition.amount * acquisition.rate
        if self.current_amount == ZERO:
            self.current_amount = acquisition.amount
        else:
            self._adjust_current_amount(acquisition.amount.num)
        self._count += 1

    def consume_result(
            self,
            used_amount: FVal,
            asset: Asset,
            event: HistoryBaseEntry | None = None,
    ) -> None:
        """
        Same as its parent function but also deducts `used_amount` from `current_amount`.
        `current_amount` is guaranteed to be greater than zero since `consume_result` is
        supposed to be called under `processing_iterator`.
        """
        if self.current_amount == ZERO:
            # this shouldn't happen but a user reported it in
            # https://github.com/rotki/rotki/issues/7273. We couldn't find the reason for it so we
            # decided to protect against it by raising an error shown in the frontend
            log.error(f'Division by zero error when processing report using ACB. {self._acquisitions_heap}')  # noqa: E501
            raise AccountingError(
                f'Remaining amount error during ACB calculation for '
                f'{asset if event is None else event}. Contact support and '
                'provide the log file for more information',
            )

        head_event = self._acquisitions_heap[0].acquisition_event
        before_remaining = head_event.remaining_amount.num
        super().consume_result(used_amount=used_amount, asset=asset, event=event)
        # Reserved transfer receipts are temporarily off the heap but still own pool basis.
        if len(self._acquisitions_heap) == 0 and self._excluded_count == 0:
            self.current_amount = self.current_total_acb = ZERO
            self._amount_terms = ()
            return

        prev_amount = self.current_amount
        if len(self._acquisitions_heap) == 1 and self._excluded_count == 0:
            remaining = self._acquisitions_heap[0].acquisition_event.remaining_amount
            self._amount_terms = ()
            self.current_amount = remaining
        else:
            after_remaining = head_event.remaining_amount.num
            used_num = used_amount.num
            if after_remaining == _DECIMAL_ZERO:
                remaining = self._adjust_current_amount(before_remaining.copy_negate())
            elif (
                before_remaining - after_remaining == used_num and
                after_remaining + used_num == before_remaining
            ):
                remaining = self._adjust_current_amount(used_num.copy_negate())
            elif after_remaining == before_remaining:
                remaining = prev_amount
            else:
                # Partial consumption rounded on the head lot itself; reflect its exact change.
                self._adjust_current_amount(before_remaining.copy_negate())
                remaining = self._adjust_current_amount(after_remaining)

        self.current_total_acb *= remaining / prev_amount

    def calculate_spend_cost_basis(
            self,
            spending_amount: FVal,
            spending_asset: Asset,
            timestamp: Timestamp,
            settings: DBSettings,
            average_cost_basis: FVal | None = None,
            event: HistoryBaseEntry | None = None,
    ) -> CostBasisInfo:
        """Calculates the cost basis of the spend using the average cost basis method."""
        if self.current_amount == ZERO:
            if is_dust_shortfall(
                amount=spending_amount,
                threshold=settings.negative_balance_dust_threshold,
            ):
                log.debug(
                    'Ignoring dust cost-basis shortfall during ACB spend calculation',
                    asset=spending_asset,
                    timestamp=timestamp,
                    shortfall=spending_amount,
                    threshold=settings.negative_balance_dust_threshold,
                )
                return CostBasisInfo(
                    taxable_amount=spending_amount,
                    taxable_bought_cost=ZERO,
                    taxfree_bought_cost=ZERO,
                    matched_acquisitions=[],
                    missing_amount=ZERO,
                )
            return CostBasisInfo(
                taxable_amount=spending_amount,
                taxable_bought_cost=ZERO,
                taxfree_bought_cost=ZERO,
                matched_acquisitions=[],
                missing_amount=spending_amount,
            )

        return super().calculate_spend_cost_basis(
            spending_amount=spending_amount,
            spending_asset=spending_asset,
            timestamp=timestamp,
            settings=settings,
            # A shared pool supplies its pre-spend average across custodians.
            average_cost_basis=(
                self.current_total_acb / self.current_amount
                if average_cost_basis is None else average_cost_basis
            ),
            event=event,
        )


def create_cost_basis_method(method: CostBasisMethod) -> BaseCostBasisMethod:
    """Choose the order of inventory lots. France prices disposals in FrancePortfolio."""
    match method:
        case CostBasisMethod.FIFO | CostBasisMethod.FRANCE:
            return FIFOCostBasisMethod()
        case CostBasisMethod.LIFO:
            return LIFOCostBasisMethod()
        case CostBasisMethod.HIFO:
            return HIFOCostBasisMethod()
        case CostBasisMethod.ACB | CostBasisMethod.CANADA | CostBasisMethod.UK:
            return AverageCostBasisMethod()


class MatchedAcquisition(NamedTuple):
    amount: FVal  # the amount used from the acquisition event
    event: AssetAcquisitionEvent  # the acquisition event
    taxable: bool  # whether it counts for taxable or non-taxable cost basis


class CostBasisInfo(NamedTuple):
    """Information on the cost basis of a spend event

        - `taxable_amount`: The amount out of `spending_amount` that is taxable,
                            calculated from the free after given time period rule.
        - `taxable_bought_cost`: How much it cost in `profit_currency` to buy
                                 the `taxable_amount`
        - `taxfree_bought_cost`: How much it cost in `profit_currency` to buy
                                 the taxfree_amount (selling_amount - taxable_amount)
        - `matched_acquisitions`: The list of acquisitions and amount per acquisition
                                   used for this spend
        - `missing_amount`: Uncovered amount after applying the dust threshold.
    """
    taxable_amount: FVal
    taxable_bought_cost: FVal
    taxfree_bought_cost: FVal
    matched_acquisitions: list[MatchedAcquisition]
    missing_amount: FVal
