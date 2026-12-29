"""Moving-average inventory for annual close. The journal retains individual acquisitions."""

from typing import TYPE_CHECKING

from rotkehlchen.constants import ZERO

from .quantities import adjust_units, value_at

if TYPE_CHECKING:
    from collections.abc import KeysView

    from rotkehlchen.fval import FVal


class AnnualLots:
    """Track only pooled units and EUR cost. Tax lots would retain and log private inputs."""

    def __init__(self) -> None:
        self._balances: dict[str, tuple[FVal, FVal]] = {}

    def buckets(self) -> KeysView[str]:
        return self._balances.keys()

    def amount_remaining(self, bucket: str) -> FVal:
        return self._balances.get(bucket, (ZERO, ZERO))[0]

    def basis_remaining(self, bucket: str) -> FVal:
        return self._balances.get(bucket, (ZERO, ZERO))[1]

    def restore_acb_totals(self, bucket: str, amount: FVal, basis: FVal) -> None:
        """Restore exact carry after seeding the inventory at a rounded unit rate."""
        if amount == self.amount_remaining(bucket):
            self._balances[bucket] = amount, basis

    def acquire(
            self,
            bucket: str,
            amount: FVal,
            rate: FVal,
            consideration: FVal | None,
    ) -> None:
        """Preserve EUR consideration even if the implied unit rate is non-terminating."""
        held, cost = self._balances.get(bucket, (ZERO, ZERO))
        self._balances[bucket] = (
            adjust_units(held, amount),
            adjust_units(
                cost, consideration if consideration is not None else value_at(amount, rate),
            ),
        )

    def remove(self, bucket: str, amount: FVal) -> FVal:
        """Multiply before dividing and release the entire remaining cost on final disposal."""
        held, cost = self._balances[bucket]
        remaining = adjust_units(held, amount, remove=True)
        if remaining == ZERO:
            self._balances[bucket] = ZERO, ZERO
            return cost
        if cost == held:
            self._balances[bucket] = remaining, remaining
            return amount

        self._balances[bucket] = remaining, cost * remaining / held
        return cost * amount / held
