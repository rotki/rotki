"""Physical UK inventory keeps converted direct matches separate from ordinary units."""
import heapq
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.base import AverageCostBasisMethod, FIFOCostBasisMethod

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from rotkehlchen.accounting.cost_basis.base import AssetAcquisitionEvent, BaseCostBasisMethod
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


CONVERTED_ORDER: Final = -1  # Ordinary lot indices start at zero.


class UKCustody(AverageCostBasisMethod):
    """Two independent queues share one ACB total.

    A sale prefers ordinary units. A return unwraps converted same-day matches first.
    Switching between the two must not walk the protected prefix on every sale.
    """

    def __init__(self) -> None:
        super().__init__()
        self._converted: BaseCostBasisMethod = FIFOCostBasisMethod()
        self._ordinary_first = False

    @contextmanager
    def ordinary_first(self) -> Generator[None]:
        """Reserve converted matches for a subsequent unwrap, up to the available units."""
        self._ordinary_first = True
        try:
            yield
        finally:
            self._ordinary_first = False

    def clone(self) -> UKCustody:
        result = super().clone()
        assert isinstance(result, UKCustody)
        result._converted = self._converted.clone()
        return result

    def __len__(self) -> int:
        return super().__len__() + len(self._converted)

    def get_acquisitions(self) -> tuple[AssetAcquisitionEvent, ...]:
        return self._converted.get_acquisitions() + super().get_acquisitions()

    def peek_acquisitions(self) -> Iterator[AssetAcquisitionEvent]:
        yield from self._converted.peek_acquisitions()
        yield from super().peek_acquisitions()

    def restore_totals(self, current_amount: FVal, current_total_acb: FVal) -> None:
        # Validate both queues against the single serialized aggregate.
        ordinary = self._acquisitions_heap
        self._acquisitions_heap = self._converted._acquisitions_heap + ordinary
        try:
            super().restore_totals(current_amount, current_total_acb)
        finally:
            self._acquisitions_heap = ordinary

    @contextmanager
    def _select(self, converted: bool) -> Generator[None]:
        """Keep the other queue in the ACB total during a partial or final debit."""
        ordinary = self._acquisitions_heap
        if converted:
            self._acquisitions_heap = self._converted._acquisitions_heap
        other = len(ordinary) if converted else len(self._converted)
        self._excluded_count += other
        try:
            yield
        finally:
            self._excluded_count -= other
            self._acquisitions_heap = ordinary

    def add_in_event(self, acquisition: AssetAcquisitionEvent, order: int | None = None) -> None:
        if order == CONVERTED_ORDER:
            with self._select(converted=True):
                super().add_in_event(acquisition, order)
        else:
            super().add_in_event(acquisition, order)

    def _use_converted(self) -> bool:
        return len(self._converted) > 0 and (not self._ordinary_first or super().__len__() == 0)

    def processing_iterator(self) -> Iterator[AssetAcquisitionEvent]:
        if not self._ordinary_first:
            yield from self._converted.processing_iterator()
        yield from super().processing_iterator()
        if self._ordinary_first:
            yield from self._converted.processing_iterator()

    def consume_result(
            self,
            used_amount: FVal,
            asset: Asset,
            event: HistoryBaseEntry | None = None,
    ) -> None:
        if len(self._converted) == 0:
            super().consume_result(used_amount, asset, event)
        else:
            with self._select(self._use_converted()):
                super().consume_result(used_amount, asset, event)

    def excluding_acquisitions(
            self,
            exclude: Callable[[AssetAcquisitionEvent], bool],
    ) -> Generator[AssetAcquisitionEvent]:
        """Fee exclusions can cross queues. Restore each lot to its original heap."""
        skipped = []
        try:
            for lot in self.processing_iterator():
                if exclude(lot):
                    heap = (
                        self._converted._acquisitions_heap if self._use_converted() else
                        self._acquisitions_heap
                    )
                    skipped.append((heap, heapq.heappop(heap)))
                    self._excluded_count += 1
                else:
                    yield lot
        finally:
            self._excluded_count -= len(skipped)
            for heap, entry in skipped:
                heapq.heappush(heap, entry)
