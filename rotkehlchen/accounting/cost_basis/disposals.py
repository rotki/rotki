"""Per-lot disposal amounts shared by the report and its CSV exports."""
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple

from rotkehlchen.accounting.cost_basis.lots import BasisSource
from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.settings import DBSettings


class HoldingTerm(StrEnum):
    SHORT = 'short_term'
    LONG = 'long_term'
    UNKNOWN = 'unclassified'


class HoldingPeriod(NamedTuple):
    length: int
    unit: str

    @classmethod
    def from_settings(cls, settings: DBSettings) -> HoldingPeriod | None:
        if not settings.holding_period_enabled:
            return None
        return cls(settings.holding_period_length, settings.holding_period_unit)

    def classify(self, lot: dict[str, Any] | None, timestamp_ms: int) -> HoldingTerm:
        """Compare UTC calendar dates, including the anniversary in the short term.

        A transfer's arrival can be priced without establishing the acquisition date.
        Older rows only marked uncovered transfers through their zero-cost source.
        """
        if lot is None or not lot.get(
            'acquisition_date_known', lot.get('basis_source') != BasisSource.ZERO_COST,
        ):
            return HoldingTerm.UNKNOWN
        try:
            acquired = datetime.fromtimestamp(lot['acquired_at'], UTC).date()
            disposed = datetime.fromtimestamp(timestamp_ms // 1000, UTC).date()
        except (OverflowError, OSError, ValueError):
            return HoldingTerm.UNKNOWN
        if disposed < acquired:
            return HoldingTerm.UNKNOWN
        if self.unit == 'days':
            long_term = (disposed - acquired).days > self.length
        else:
            months = self.length * 12 if self.unit == 'years' else self.length
            elapsed = (disposed.year - acquired.year) * 12 + disposed.month - acquired.month
            long_term = (elapsed, disposed.day) > (months, acquired.day)
        return HoldingTerm.LONG if long_term else HoldingTerm.SHORT


class DisposalLotEntry(NamedTuple):
    """Pre-parsed disposal lot entry to avoid repeated `FVal` conversions."""
    lot: dict[str, Any] | None
    amount: FVal
    basis_per_unit: FVal
    taxable: bool


def disposal_entries(
        disposal_lots: Sequence[dict[str, Any]],
        missing_amount: FVal,
        uncovered_taxable: bool = True,
        *,
        missing_basis_per_unit: FVal = ZERO,
) -> list[DisposalLotEntry]:
    entries: list[DisposalLotEntry] = [
        DisposalLotEntry(
            lot=lot,
            amount=FVal(lot['amount_consumed']),
            basis_per_unit=FVal(lot['basis_per_unit']),
            taxable=bool(lot.get('taxable', True)),
        )
        for lot in disposal_lots
    ]
    if missing_amount > ZERO:
        entries.append(DisposalLotEntry(
            lot=None,
            amount=missing_amount,
            basis_per_unit=missing_basis_per_unit,
            taxable=uncovered_taxable,
        ))
    return entries


def allocate_lot_amounts(
        entries: Sequence[DisposalLotEntry],
        *,
        event_proceeds: FVal,
        event_basis: FVal,
        event_taxfree_pnl: FVal,
        disposal_amount: FVal,
        exact_coverage: bool,
        portfolio: bool = False,
) -> list[tuple[FVal, FVal]]:
    """Allocate `(lot_proceeds, lot_cost_basis)` per disposal entry so sums reconcile exactly."""
    unit_price = event_proceeds / disposal_amount if disposal_amount > ZERO else ZERO

    # The French portfolio allocation also covers units with missing acquisition history.
    cost_bases: list[FVal] = []
    last_lot_idx = len(entries) - 1 if portfolio else max(
        (i for i, e in enumerate(entries) if e.lot is not None), default=-1,
    )
    allocated_basis = ZERO
    for idx, entry in enumerate(entries):
        if entry.lot is None and not portfolio:
            basis = ZERO
        elif idx == last_lot_idx and exact_coverage:
            basis = event_basis - allocated_basis
        else:
            basis = entry.amount * entry.basis_per_unit
            allocated_basis += basis
        cost_bases.append(basis)

    # Partition proceeds across tax-free vs taxable classes so both PnL sums reconcile exactly.
    taxfree_indices = [i for i, e in enumerate(entries) if not e.taxable]
    taxable_indices = [i for i, e in enumerate(entries) if e.taxable]
    proceeds_list: list[FVal] = [ZERO] * len(entries)
    if not exact_coverage:
        for idx, entry in enumerate(entries):
            proceeds_list[idx] = entry.amount * unit_price
        return list(zip(proceeds_list, cost_bases, strict=True))

    if taxfree_indices and taxable_indices:
        taxfree_basis_sum = sum((cost_bases[i] for i in taxfree_indices), start=ZERO)
        target_taxfree_proceeds = event_taxfree_pnl + taxfree_basis_sum
        target_taxable_proceeds = event_proceeds - target_taxfree_proceeds
    elif taxfree_indices:
        target_taxfree_proceeds = event_proceeds
        target_taxable_proceeds = ZERO
    else:
        target_taxfree_proceeds = ZERO
        target_taxable_proceeds = event_proceeds

    for group_indices, target_proceeds in (
        (taxfree_indices, target_taxfree_proceeds),
        (taxable_indices, target_taxable_proceeds),
    ):
        if not group_indices:
            continue
        # Keep a genuine shortfall at its own value. Rounded scaled slices must
        # place their residual on a real lot, even when a missing row follows it.
        if len(group_indices) > 1 and entries[group_indices[-1]].lot is None:
            group_indices[-2], group_indices[-1] = group_indices[-1], group_indices[-2]
        allocated_group = ZERO
        for idx in group_indices[:-1]:
            lot_proceeds = entries[idx].amount * unit_price
            proceeds_list[idx] = lot_proceeds
            allocated_group += lot_proceeds
        proceeds_list[group_indices[-1]] = target_proceeds - allocated_group

    return list(zip(proceeds_list, cost_bases, strict=True))


def holding_period_amounts(
        period: HoldingPeriod,
        timestamp_ms: int,
        lots: Sequence[dict[str, Any]],
        missing_amount: FVal,
        disposal_amount: FVal,
        proceeds: FVal,
        basis: FVal,
        *,
        exact_coverage: bool,
) -> dict[HoldingTerm, tuple[FVal, FVal]]:
    """Group capital proceeds and basis before any separate expense deduction."""
    entries = disposal_entries(lots, missing_amount)
    allocated = allocate_lot_amounts(
        entries,
        event_proceeds=proceeds,
        event_basis=basis,
        event_taxfree_pnl=ZERO,
        disposal_amount=disposal_amount,
        exact_coverage=exact_coverage,
    )
    amounts: dict[HoldingTerm, tuple[FVal, FVal]] = {}
    for entry, (value, cost) in zip(entries, allocated, strict=True):
        term = period.classify(entry.lot, timestamp_ms)
        previous_value, previous_cost = amounts.get(term, (ZERO, ZERO))
        amounts[term] = previous_value + value, previous_cost + cost
    return amounts
