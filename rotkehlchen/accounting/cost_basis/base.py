import heapq
import logging
from abc import ABC, abstractmethod
from collections import defaultdict
from copy import copy, deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, getcontext, localcontext
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, overload

from rotkehlchen.accounting.types import MissingAcquisition, MissingPrice
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.balances.dust import is_dust_shortfall
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_WETH
from rotkehlchen.errors.misc import AccountingError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_fval
from rotkehlchen.types import CostBasisMethod, Price, Timestamp
from rotkehlchen.utils.mixins.customizable_date import CustomizableDateMixin

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from rotkehlchen.accounting.structures.processed_event import ProcessedAccountingEvent
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.user_messages import MessagesAggregator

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

    @classmethod
    def from_processed_event(cls: type[AssetAcquisitionEvent], event: ProcessedAccountingEvent) -> AssetAcquisitionEvent:  # noqa: E501
        return cls(
            amount=event.taxable_amount + event.free_amount,
            timestamp=event.timestamp,
            rate=event.price,
            index=event.index,
        )

    @classmethod
    def deserialize(cls: type[AssetAcquisitionEvent], data: dict[str, Any]) -> AssetAcquisitionEvent:  # noqa: E501
        """May raise DeserializationError"""
        try:
            return cls(
                amount=data['full_amount'],
                timestamp=data['timestamp'],
                rate=data['rate'],
                index=data['index'],
            )
        except KeyError as e:
            raise DeserializationError(f'Missing key {e!s}') from e

    def serialize(self) -> dict[str, Any]:
        return {
            'timestamp': self.timestamp,
            'full_amount': str(self.amount),
            'rate': str(self.rate),
            'index': self.index,
        }

    def __gt__(self, other: Any) -> bool:
        if not isinstance(other, AssetAcquisitionEvent):
            raise NotImplementedError

        return self.timestamp > other.timestamp

    def __lt__(self, other: Any) -> bool:
        if not isinstance(other, AssetAcquisitionEvent):
            raise NotImplementedError

        return self.timestamp < other.timestamp


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class AssetSpendEvent:
    timestamp: Timestamp
    location: LocationIdentifier
    amount: FVal  # Amount of the asset we sell
    rate: FVal  # Rate in 'profit_currency' for which we sell 1 unit of the sold asset

    def __str__(self) -> str:
        return (
            f'AssetSpendEvent in {self.location!s} @ {self.timestamp}.'
            f'amount: {self.amount} rate: {self.rate}'
        )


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
                else:
                    yield lot
        finally:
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
        # this is a temporary assertion to test that new accounting tools work properly.
        # Written on 06.06.2022 and can be removed after a couple of months if everything goes well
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
            missing_acquisitions: list[MissingAcquisition],
            used_acquisitions: list[AssetAcquisitionEvent],
            settings: DBSettings,
            timestamp_to_date: Callable[[Timestamp], str],
            average_cost_basis: FVal | None = None,
            originating_event_id: int | None = None,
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

                if log.isEnabledFor(logging.DEBUG):  # avoid eager timestamp_to_date when disabled
                    log.debug(
                        'Spend uses up part of historical acquisition',
                        tax_status='TAX-FREE' if at_taxfree_period else 'TAXABLE',
                        used_amount=remaining_sold_amount,
                        from_amount=acquisition_event.amount,
                        asset=spending_asset,
                        acquisition_rate=acquisition_event.rate,
                        profit_currency=settings.main_currency,
                        time=timestamp_to_date(acquisition_event.timestamp),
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

            if log.isEnabledFor(logging.DEBUG):  # avoid eager timestamp_to_date when disabled
                log.debug(
                    'Spend uses up entire historical acquisition',
                    tax_status='TAX-FREE' if at_taxfree_period else 'TAXABLE',
                    bought_amount=acquisition_event.remaining_amount,
                    asset=spending_asset,
                    acquisition_rate=acquisition_event.rate,
                    profit_currency=settings.main_currency,
                    time=timestamp_to_date(acquisition_event.timestamp),
                )
            matched_acquisitions.append(MatchedAcquisition(
                amount=acquisition_event.remaining_amount,
                event=acquisition_event,
                taxable=taxable,
            ))
            used_acquisitions.append(acquisition_event)
            self.consume_result(
                used_amount=acquisition_event.remaining_amount,
                asset=spending_asset,
                event=event,
            )
            if remaining_sold_amount == ZERO:
                break

        is_complete = True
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
                # if we still have sold amount but no acquisitions to satisfy it then we only
                # found acquisitions to partially satisfy the sell
                adjusted_amount = spending_amount - taxfree_amount
                missing_acquisitions.append(
                    MissingAcquisition(
                        originating_event_id=originating_event_id,
                        asset=spending_asset,
                        time=timestamp,
                        found_amount=taxable_amount + taxfree_amount,
                        missing_amount=remaining_sold_amount,
                    ),
                )
                taxable_amount = adjusted_amount
                is_complete = False

        return CostBasisInfo(
            taxable_amount=taxable_amount,
            taxable_bought_cost=taxable_bought_cost,
            taxfree_bought_cost=taxfree_bought_cost,
            matched_acquisitions=matched_acquisitions,
            is_complete=is_complete,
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
        if len(self._acquisitions_heap) == 0:
            self.current_amount = self.current_total_acb = ZERO
            self._amount_terms = ()
            return

        prev_amount = self.current_amount
        if len(self._acquisitions_heap) == 1:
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
            missing_acquisitions: list[MissingAcquisition],
            used_acquisitions: list[AssetAcquisitionEvent],
            settings: DBSettings,
            timestamp_to_date: Callable[[Timestamp], str],
            average_cost_basis: FVal | None = None,  # pylint: disable=unused-argument
            originating_event_id: int | None = None,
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
                    is_complete=True,
                )
            missing_acquisitions.append(
                MissingAcquisition(
                    originating_event_id=originating_event_id,
                    asset=spending_asset,
                    time=timestamp,
                    found_amount=self.current_amount,
                    missing_amount=spending_amount,
                ),
            )

            return CostBasisInfo(
                taxable_amount=spending_amount,
                taxable_bought_cost=ZERO,
                taxfree_bought_cost=ZERO,
                matched_acquisitions=[],
                is_complete=False,
            )

        return super().calculate_spend_cost_basis(
            spending_amount=spending_amount,
            spending_asset=spending_asset,
            timestamp=timestamp,
            missing_acquisitions=missing_acquisitions,
            used_acquisitions=used_acquisitions,
            settings=settings,
            timestamp_to_date=timestamp_to_date,
            # Important note: calculation of the average cost basis of the current event has to
            # happen before calling `consume_result`. For correct results `current_total_acb` and
            # `current_amount` have to be used before applying the effect of the event that is
            # being processed.
            average_cost_basis=self.current_total_acb / self.current_amount,
            originating_event_id=originating_event_id,
            event=event,
        )


class CostBasisEvents:
    def __init__(self, cost_basis_method: CostBasisMethod) -> None:
        """This class contains data about acquisitions and spends."""
        if cost_basis_method == CostBasisMethod.FIFO:
            self.acquisitions_manager: BaseCostBasisMethod = FIFOCostBasisMethod()
        elif cost_basis_method == CostBasisMethod.LIFO:
            self.acquisitions_manager = LIFOCostBasisMethod()
        elif cost_basis_method == CostBasisMethod.HIFO:
            self.acquisitions_manager = HIFOCostBasisMethod()
        elif cost_basis_method == CostBasisMethod.ACB:
            self.acquisitions_manager = AverageCostBasisMethod()
        self.spends: list[AssetSpendEvent] = []
        self.used_acquisitions: list[AssetAcquisitionEvent] = []


class MatchedAcquisition(NamedTuple):
    amount: FVal  # the amount used from the acquisition event
    event: AssetAcquisitionEvent  # the acquisition event
    taxable: bool  # whether it counts for taxable or non-taxable cost basis

    def serialize(self) -> dict[str, Any]:
        """Turn to a dict to be serialized into the DB"""
        return {
            'amount': str(self.amount),
            'event': self.event.serialize(),
            'taxable': self.taxable,
        }

    @classmethod
    def deserialize(cls: type[MatchedAcquisition], data: dict[str, Any]) -> MatchedAcquisition:
        """May raise DeserializationError"""
        try:
            event = AssetAcquisitionEvent.deserialize(data['event'])
            amount = deserialize_fval(
                value=data['amount'],
                name='amount',
                location='cost_basis',
            )
            taxable = data['taxable']
        except KeyError as e:
            raise DeserializationError(f'Missing key {e!s}') from e

        return MatchedAcquisition(amount=amount, event=event, taxable=taxable)

    def to_string(self, converter: Callable[[Timestamp], str]) -> str:
        """User readable string version of the acquisition"""
        return (
            f'{self.amount} / {self.event.amount}  acquired '
            f'at {converter(self.event.timestamp)} for price: {self.event.rate}'
        )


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
        - `is_complete: Boolean denoting whether enough information was recovered for the spend
    """
    taxable_amount: FVal
    taxable_bought_cost: FVal
    taxfree_bought_cost: FVal
    matched_acquisitions: list[MatchedAcquisition]
    is_complete: bool

    def serialize(self) -> dict[str, Any]:
        """Turn to a dict to be exported into the DB"""
        return {
            'is_complete': self.is_complete,
            'matched_acquisitions': [x.serialize() for x in self.matched_acquisitions],
        }

    @classmethod
    def deserialize(cls: type[CostBasisInfo], data: dict[str, Any]) -> CostBasisInfo | None:
        """Creates a CostBasisInfo object from a json dict made from serialize()

        May raise:
        - DeserializationError
        """
        try:
            is_complete = data['is_complete']
            matched_acquisitions = [MatchedAcquisition.deserialize(x) for x in data['matched_acquisitions']]  # noqa: E501
        except KeyError as e:
            raise DeserializationError(f'Could not decode CostBasisInfo json from the DB due to missing key {e!s}') from e  # noqa: E501

        return CostBasisInfo(  # the 0 are not serialized and not used at recall so is okay to skip
            taxable_amount=ZERO,
            taxable_bought_cost=ZERO,
            taxfree_bought_cost=ZERO,
            is_complete=is_complete,
            matched_acquisitions=matched_acquisitions,
        )

    def to_string(self, converter: Callable[[Timestamp], str]) -> tuple[str, str]:
        """
        Turn to 2 strings to be shown in exported files such as CSV for taxable and free cost basis
        """
        taxable = ''
        free = ''
        if not self.is_complete:
            taxable += 'Incomplete cost basis information for spend.'
            free += 'Incomplete cost basis information for spend.'

        if len(self.matched_acquisitions) == 0:
            return taxable, free

        for entry in self.matched_acquisitions:
            stringified = entry.to_string(converter)
            if entry.taxable:
                if taxable != '':
                    taxable += ' '
                taxable += stringified
            else:
                if free != '':
                    free += ' '
                free += stringified

        return taxable, free


class CostBasisCalculator(CustomizableDateMixin):

    def __init__(
            self,
            database: DBHandler,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(database=database)
        self.msg_aggregator = msg_aggregator
        self.reset(self.settings)

    def reset(self, settings: DBSettings) -> None:
        self.settings = settings
        self.profit_currency = settings.main_currency
        self._events: defaultdict[Asset, CostBasisEvents] = defaultdict(lambda: CostBasisEvents(settings.cost_basis_method))  # noqa: E501
        self.missing_acquisitions: list[MissingAcquisition] = []
        self.missing_prices: set[MissingPrice] = set()

    def _resolve_bucket_asset(self, asset: Asset) -> Asset:
        """Resolve an asset to its canonical cost basis bucket asset.

        - WETH is mapped to ETH (preserved existing behavior).
        - If use_asset_collections_in_cost_basis is enabled, assets in a collection
          are mapped to that collection's main_asset so that acquisitions and spends
          of different assets in the same collection share a common cost basis bucket,
          preventing false MissingAcquisitions.
        - Assets not belonging to any collection remain unchanged.
        - Results are cached in AssetResolver.collection_main_asset_cache (LRU, shared globally).
        """
        if asset == A_WETH:
            return A_ETH

        if not self.settings.use_asset_collections_in_cost_basis:
            return asset

        asset_id = asset.identifier
        main_asset_id = AssetResolver.get_collection_main_asset(asset_id)
        if main_asset_id is not None and main_asset_id != asset_id:
            log.debug(
                'Resolved asset to collection bucket for cost basis',
                asset=asset_id,
                bucket_asset=main_asset_id,
            )
            return Asset(main_asset_id)

        return asset

    def get_events(self, asset: Asset) -> CostBasisEvents:
        """Custom getter for events so that we have common cost basis for some assets.

        Assets belonging to the same global asset collection share a single cost basis
        bucket keyed by the collection's main_asset, preventing MissingAcquisition errors
        when acquisitions and spends use different but economically equivalent identifiers.
        """
        return self._events[self._resolve_bucket_asset(asset)]

    def transfer_basis(
            self,
            out_asset: Asset,
            in_asset: Asset,
            out_amount: FVal,
            in_amount: FVal,
            timestamp: Timestamp,
            event: HistoryBaseEntry | None = None,
    ) -> FVal:
        """Transfer cost basis lots from out_asset to in_asset preserving original prices.

        Used for deposit/withdraw-wrapped events where no taxable event should occur
        and cost basis should carry over from the source to the destination asset.

        Returns the amount of `in_asset` that was actually created from transferred
        source lots. Callers use this to add a fallback acquisition for any remainder.
        This is needed because BASIS_TRANSFER consumes the paired in-event at the
        iterator level, so if source lots are missing, the in-event would otherwise
        never create an acquisition.

        For same-bucket assets (e.g. ETH/WETH), we return the full `in_amount` so
        callers know nothing else needs to be added.
        """
        if ZERO in (out_amount, in_amount):
            log.error(
                'Basis transfer called with zero amount',
                out_asset=out_asset,
                in_asset=in_asset,
                out_amount=out_amount,
                in_amount=in_amount,
            )
            return ZERO

        source_events = self.get_events(out_asset)
        dest_events = self.get_events(in_asset)

        if source_events is dest_events:
            # Same cost-basis bucket (e.g. ETH/WETH): no lot movement needed.
            # Returning full in_amount tells caller there is no remainder/fallback.
            return in_amount

        # Scaling factors to preserve total cost when amounts differ (e.g. 100 DAI → 95 aDAI)
        # new_amount = old_amount * amount_ratio, new_rate = old_rate * rate_ratio
        # so new_amount * new_rate = old_amount * old_rate (total cost preserved)
        amount_ratio = in_amount / out_amount
        rate_ratio = out_amount / in_amount

        remaining = out_amount
        lots_to_transfer: list[tuple[FVal, Price, Timestamp, int]] = []

        for acquisition in source_events.acquisitions_manager.processing_iterator():
            if remaining <= ZERO:
                break

            if remaining < acquisition.remaining_amount:
                lots_to_transfer.append((
                    remaining, acquisition.rate, acquisition.timestamp, acquisition.index,
                ))
                source_events.acquisitions_manager.consume_result(
                    used_amount=remaining,
                    asset=out_asset,
                    event=event,
                )
                remaining = ZERO
                break

            used = acquisition.remaining_amount
            remaining -= used
            lots_to_transfer.append((
                used, acquisition.rate, acquisition.timestamp, acquisition.index,
            ))
            source_events.acquisitions_manager.consume_result(
                used_amount=used,
                asset=out_asset,
                event=event,
            )
            acquisition.remaining_amount = ZERO

        if remaining != ZERO and not out_asset.is_fiat():
            if is_dust_shortfall(
                amount=remaining,
                threshold=self.settings.negative_balance_dust_threshold,
            ):
                log.debug(
                    'Ignoring dust cost-basis shortfall during basis transfer',
                    out_asset=out_asset,
                    in_asset=in_asset,
                    timestamp=timestamp,
                    out_amount=out_amount,
                    shortfall=remaining,
                    threshold=self.settings.negative_balance_dust_threshold,
                )
            else:
                self.missing_acquisitions.append(
                    MissingAcquisition(
                        originating_event_id=None,
                        asset=out_asset,
                        time=timestamp,
                        found_amount=out_amount - remaining,
                        missing_amount=remaining,
                    ),
                )

        transferred_in_amount = ZERO
        for lot_amount, lot_rate, lot_timestamp, lot_index in lots_to_transfer:
            new_amount = lot_amount * amount_ratio
            dest_events.acquisitions_manager.add_in_event(AssetAcquisitionEvent(
                amount=new_amount,
                timestamp=lot_timestamp,
                rate=Price(lot_rate * rate_ratio),
                index=lot_index,
            ))
            transferred_in_amount += new_amount

        return transferred_in_amount

    def reduce_asset_amount(
            self,
            originating_event_id: int | None,
            asset: Asset,
            amount: FVal,
            timestamp: Timestamp,
            event: HistoryBaseEntry | None = None,
    ) -> bool:
        """Searches all acquisition events for asset and reduces them by amount.

        Returns True if enough acquisition events to reduce the asset by amount were
        found and False otherwise. Adds missing acquisition only if asset is not fiat.

        This function does the same as calculate_spend_cost_basis as far as consuming
        acquisitions is concerned but does not calculate bought cost.
        """
        asset_events = self.get_events(asset)
        if len(asset_events.acquisitions_manager) == 0:
            if is_dust_shortfall(
                amount=amount,
                threshold=self.settings.negative_balance_dust_threshold,
            ):
                log.debug(
                    'Ignoring dust cost-basis shortfall during asset reduction',
                    asset=asset,
                    timestamp=timestamp,
                    shortfall=amount,
                    threshold=self.settings.negative_balance_dust_threshold,
                )
                return True
            return False

        remaining_amount = amount
        for acquisition_event in asset_events.acquisitions_manager.processing_iterator():
            if remaining_amount < acquisition_event.remaining_amount:
                asset_events.acquisitions_manager.consume_result(
                    used_amount=remaining_amount,
                    asset=asset,
                    event=event,
                )
                remaining_amount = ZERO
                # stop iterating since we found all acquisitions to satisfy reduction
                break

            remaining_amount = remaining_after_consumption(
                remaining_amount, acquisition_event.remaining_amount,
            )
            asset_events.acquisitions_manager.consume_result(
                used_amount=acquisition_event.remaining_amount,
                asset=asset,
                event=event,
            )

        if remaining_amount != ZERO:
            if is_dust_shortfall(
                amount=remaining_amount,
                threshold=self.settings.negative_balance_dust_threshold,
            ):
                log.debug(
                    'Ignoring dust cost-basis shortfall during asset reduction',
                    asset=asset,
                    timestamp=timestamp,
                    amount=amount,
                    shortfall=remaining_amount,
                    threshold=self.settings.negative_balance_dust_threshold,
                )
                return True
            if not asset.is_fiat():
                self.missing_acquisitions.append(
                    MissingAcquisition(
                        originating_event_id=originating_event_id,
                        asset=asset,
                        time=timestamp,
                        found_amount=amount - remaining_amount,
                        missing_amount=remaining_amount,
                    ),
                )
            return False

        return True

    def obtain_asset(
            self,
            event: ProcessedAccountingEvent,
    ) -> None:
        """Adds an acquisition event for an asset"""
        asset_event = AssetAcquisitionEvent.from_processed_event(event=event)
        asset_events = self.get_events(event.asset)
        asset_events.acquisitions_manager.add_in_event(asset_event)

    @overload
    def spend_asset(
            self,
            originating_event_id: int | None,
            location: LocationIdentifier,
            timestamp: Timestamp,
            asset: Asset,
            amount: FVal,
            rate: FVal,
            taxable_spend: Literal[True],
            event: HistoryBaseEntry | None = None,
    ) -> CostBasisInfo:
        ...

    @overload
    def spend_asset(
            self,
            originating_event_id: int | None,
            location: LocationIdentifier,
            timestamp: Timestamp,
            asset: Asset,
            amount: FVal,
            rate: FVal,
            taxable_spend: Literal[False],
            event: HistoryBaseEntry | None = None,
    ) -> None:
        ...

    @overload  # not sure why we need this overload too -> https://github.com/python/mypy/issues/6113
    def spend_asset(
            self,
            originating_event_id: int | None,
            location: LocationIdentifier,
            timestamp: Timestamp,
            asset: Asset,
            amount: FVal,
            rate: FVal,
            taxable_spend: bool,
            event: HistoryBaseEntry | None = None,
    ) -> CostBasisInfo | None:
        ...

    def spend_asset(
            self,
            originating_event_id: int | None,
            location: LocationIdentifier,
            timestamp: Timestamp,
            asset: Asset,
            amount: FVal,
            rate: FVal,
            taxable_spend: bool,
            event: HistoryBaseEntry | None = None,
    ) -> CostBasisInfo | None:
        """
        Register an asset spending event. For example from a trade, a fee, a swap.

        The `taxable_spend` argument defines if this spend is to be considered taxable or not.
        This is important for customization of accounting for some events such as swapping
        ETH for aETH, locking GNO for LockedGNO. In many jurisdictions in this case
        it can be considered as locking/depositing instead of swapping.
        """
        spend_event = AssetSpendEvent(
            location=location,
            timestamp=timestamp,
            amount=amount,
            rate=rate,
        )
        asset_events = self.get_events(asset)
        asset_events.spends.append(spend_event)
        if not asset.is_fiat() and taxable_spend:
            return asset_events.acquisitions_manager.calculate_spend_cost_basis(
                spending_amount=amount,
                spending_asset=asset,
                timestamp=timestamp,
                missing_acquisitions=self.missing_acquisitions,
                used_acquisitions=asset_events.used_acquisitions,
                settings=self.settings,
                timestamp_to_date=self.timestamp_to_date,
                originating_event_id=originating_event_id,
                event=event,
            )
        # just reduce the amount's acquisition without counting anything
        self.reduce_asset_amount(
            originating_event_id=originating_event_id,
            asset=asset,
            amount=amount,
            timestamp=timestamp,
            event=event,
        )
        return None
