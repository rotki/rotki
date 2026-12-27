"""Preserve original consideration in the annual moving-average ledger."""
from rotkehlchen.accounting.cost_basis.base import AverageCostBasisMethod, LotTotals
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.types import CostBasisMethod, Timestamp

from .quantities import adjust_units, value_at


class AnnualLots(BucketLots[str]):
    """Use the shared acquisition queue while keeping exact annual cost totals."""

    def __init__(self) -> None:
        super().__init__(DBSettings(cost_basis_method=CostBasisMethod.ACB))

    def _for_write(self, bucket: str) -> AverageCostBasisMethod:
        manager = super()._for_write(bucket)
        assert isinstance(manager, AverageCostBasisMethod)
        # ACB exposes the rounded leading term. Reconcile custody against all surviving units.
        if manager.lot_totals is None:
            manager.lot_totals = LotTotals()
        return manager

    def amount_remaining(self, bucket: str) -> FVal:
        if (manager := self._buckets.get(bucket)) is None:
            return ZERO
        assert manager.lot_totals is not None
        return FVal(manager.lot_totals.amount)

    def restore_acb_totals(self, bucket: str, amount: FVal, basis: FVal) -> None:
        """Restore a pool's exact carrying value after seeding its lots at a rounded unit rate."""
        manager = self._for_write(bucket)
        manager.restore_totals(current_amount=amount, current_total_acb=basis)
        if amount == self.amount_remaining(bucket):
            manager.current_total_acb = basis

    def acquire(
            self,
            bucket: str,
            lot_id: str,
            amount: FVal,
            rate: FVal,
            timestamp: Timestamp,
            consideration: FVal | None,
    ) -> None:
        """Preserve EUR consideration even if the implied unit rate is non-terminating."""
        manager = self._for_write(bucket)
        prior = manager.current_total_acb
        self.obtain(
            bucket=bucket,
            lot_id=lot_id,
            amount=amount,
            basis_per_unit=rate,
            timestamp=timestamp,
        )
        if consideration is not None:
            manager.current_total_acb = adjust_units(prior, consideration)
        elif ONE in (rate, amount):
            manager.current_total_acb = adjust_units(prior, value_at(amount, rate))

    def remove(self, bucket: str, amount: FVal, timestamp: Timestamp) -> FVal:
        """Multiply before dividing so a partial sale at an exact unit rate stays exact."""
        manager = self._for_write(bucket)
        held, cost = self.amount_remaining(bucket), manager.current_total_acb
        self.spend(bucket=bucket, asset=Asset(bucket), amount=amount, timestamp=timestamp)
        if amount == held:
            return cost
        if cost == held:
            manager.current_total_acb = self.amount_remaining(bucket)
            return amount

        manager.current_total_acb = cost * self.amount_remaining(bucket) / held
        return cost * amount / held
