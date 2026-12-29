"""Book selected lending positions in underlying units while retaining receipt-token evidence."""
from dataclasses import replace
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.annual.quantities import adjust_units, sum_units
from rotkehlchen.accounting.annual.types import UNPAIRED_CONVERSION
from rotkehlchen.constants import ZERO
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal

if TYPE_CHECKING:
    from rotkehlchen.tasks.historical_balances import Bucket

    from .opening import Opening
    from .types import Movement


_UNIT_GAP: Final = FVal('0.0001')
_RELATIVE_GAP: Final = FVal('0.000001')
_HALF_CENT: Final = FVal('0.005')


class Receipts:
    """Track non-unit vault shares only when their opening quantity is known."""

    def __init__(self, opening: Opening, pool_custody: bool) -> None:
        self.pool_custody = pool_custody
        self.units: dict[Bucket, str] = {}
        self._shares: dict[Bucket, dict[str, FVal]] = {}
        # Only needed while several share classes coexist in one custody position.
        self._principal: dict[Bucket, dict[str, FVal]] = {}
        self._corrections: dict[str, tuple[Bucket, str]] = {}
        self._wrappers: dict[Bucket, Bucket] = {}
        self._owners: dict[Bucket, Bucket] = {}
        self.rounding: dict[Bucket, FVal] = {}
        unknown = set()
        for bucket in opening.positions:
            account = (
                bucket._replace(asset=opening.pool(bucket.asset)) if pool_custody else bucket
            )
            if (receipt := opening.receipts.get(bucket)) is None:
                unknown.add(account)
                continue
            asset, amount = receipt
            if (prior := self.balance(account)) is not None:
                if prior[0] != asset or (prior[1] is None) != (amount is None):
                    raise InputError('Conflicting receipt tokens in the same custody pool')
                if amount is not None and prior[1] is not None:
                    amount = adjust_units(amount, prior[1])
            if amount is None:
                self._bind(account, asset)
            else:
                self._bind_shares(account, asset)
                self._shares[account] = {asset: amount}

        if unknown.intersection(self.units) or unknown.intersection(self._shares):
            raise InputError('Incomplete opening receipt evidence in the same custody pool')

    def outstanding(self, account: Bucket) -> dict[str, FVal] | None:
        """None denotes no independent share record, while an empty dict means all spent."""
        if (shares := self._shares.get(account)) is None:
            return None
        return {asset: value for asset, value in shares.items() if value != ZERO}

    def close_empty(self, account: Bucket) -> None:
        """Once principal and units are exhausted, a new deposit can use another token."""
        if (unit := self.units.pop(account, None)) is not None:
            del self._wrappers[account._replace(protocol=None, asset=unit)]
        if self.outstanding(account) == {}:
            self._principal.pop(account, None)
            for asset in self._shares.pop(account):
                del self._owners[account._replace(protocol=None, asset=asset)]

    def balance(self, account: Bucket) -> tuple[str, FVal | None] | None:
        """Only one open receipt can be represented by a closing position."""
        if (unit := self.units.get(account)) is not None:
            return unit, None
        if (shares := self.outstanding(account)) is not None and len(shares) == 1:
            return next(iter(shares.items()))
        return None

    def redemption(self, account: Bucket, leg: Movement, principal: FVal) -> FVal:
        """Return the principal represented by the actual token and fraction surrendered."""
        asset = leg.wrapped_asset
        if (
            leg.wrapped_amount is None or
            (shares := self._shares.get(account, {}).get(asset, ZERO)) == ZERO
        ):
            return principal

        if (amounts := self._principal.get(account)) is not None:
            principal = amounts.get(asset, ZERO)
        if leg.wrapped_amount >= shares:
            return principal
        return principal * leg.wrapped_amount / shares

    def reconciled(self, account: Bucket) -> bool:
        """A last manual debit cannot leave one token's principal behind another token."""
        if (amounts := self._principal.get(account)) is None:
            return True
        return all(
            (amount == ZERO) == (self._shares[account].get(asset, ZERO) == ZERO)
            for asset, amount in amounts.items()
        )

    def _bind(self, account: Bucket, asset: str) -> None:
        key = account._replace(protocol=None, asset=asset)
        if key in self._owners or self._wrappers.setdefault(key, account) != account:
            raise InputError(f'Conflicting underlying positions for {asset}')
        self.units[account] = asset

    def _bind_shares(self, account: Bucket, asset: str) -> None:
        key = account._replace(protocol=None, asset=asset)
        if key in self._wrappers or self._owners.setdefault(key, account) != account:
            raise InputError(f'Conflicting underlying positions for {asset}')

    def adjust_shares(self, leg: Movement) -> tuple[Bucket, FVal]:
        """Apply an explicit, one-sided history movement to shares alone.

        Non-unit conversions require a separate decision on the other side. Keep the
        owner binding until both principal and shares reach zero so a refund can restore units.
        """
        if (
                (leg.source is None) == (leg.destination is None) or leg.wrapped_asset or
                leg.ref.startswith(('adjustment:', 'kusama:')) or
                leg.problem not in ('', UNPAIRED_CONVERSION)
        ):
            raise InputError(f'Expected a one-sided receipt token movement for {leg.ref}')
        if (account := self._owners.get(leg.bucket)) is None:
            raise InputError(f'No known receipt position for {leg.ref} in this wallet')
        asset = leg.bucket.asset
        shares = self._shares[account]
        delta = leg.amount if leg.source is None else FVal(leg.amount.num.copy_negate())
        remaining = adjust_units(shares[asset], delta)
        if remaining < ZERO:
            raise InputError(f'Movement {leg.ref} exceeds the recorded receipt units')
        shares[asset] = remaining
        self._corrections[leg.ref] = account, asset
        return account, delta

    def correct_principal(self, account: Bucket, leg: Movement, outgoing: bool) -> bool:
        """A transfer changing shared principal must name the affected receipt adjustment."""
        if (amounts := self._principal.get(account)) is None:
            return True
        if (
            (owner := self._corrections.get(leg.matched_ref)) is None or
            owner[0] != account or owner[1] not in amounts
        ):
            return False
        amounts[owner[1]] = adjust_units(amounts[owner[1]], leg.amount, remove=outgoing)
        return amounts[owner[1]] >= ZERO

    def attribute(self, leg: Movement) -> Movement:
        """Only effective earlier pairs in this wallet may redirect receipt-token payments."""
        if (
            leg.category not in ('payment', 'payment received', 'interest') or
            (leg.source is not None and leg.destination is not None) or
            (account := self._wrappers.get(leg.bucket)) is None
        ):
            return leg
        return replace(
            leg,
            source=account if leg.source is not None else None,
            destination=account if leg.destination is not None else None,
            wrapped_asset=leg.bucket.asset,
            wrapped_amount=leg.amount,
        )

    def check_units(self, account: Bucket, leg: Movement, price: FVal | None) -> bool:
        """Bound rounding on rebasing tokens cumulatively per custody position."""
        assert leg.wrapped_amount is not None
        if (gap := abs(leg.wrapped_amount - leg.amount)) == ZERO:
            return True
        if price is None or gap > min(_UNIT_GAP, leg.amount * _RELATIVE_GAP):
            return False
        difference = self.rounding.get(account, ZERO) + gap * price
        if difference >= _HALF_CENT:
            return False
        self.rounding[account] = difference
        return True

    def apply(
            self,
            account: Bucket,
            leg: Movement,
            principal: FVal,
            unit: bool,
    ) -> str | None:
        asset = leg.wrapped_asset
        shares = self._shares.get(account)
        if (
                (account in self.units and (not unit or self.units[account] != asset)) or
                (shares is not None and (unit or not asset))
        ):
            return 'Reconcile the receipt token against the recorded protocol position.'
        if not asset:
            return None
        if unit:
            self._bind(account, asset)
            return None
        if shares is None and principal > ZERO:
            return (
                f'Missing opening receipt quantity for {account.asset} at {account.protocol}. '
                'Supply receipt_asset and receipt_amount before booking vault activity.'
            )

        assert leg.wrapped_amount is not None
        if leg.treatment == 'principal_in':
            if shares and asset not in shares and not self.pool_custody:
                return 'A second receipt token requires pooled custody.'
            self._bind_shares(account, asset)
            if (
                account not in self._principal and
                (other := self.balance(account)) is not None and other[0] != asset
            ):
                self._principal[account] = {other[0]: principal}
            if (amounts := self._principal.get(account)) is not None:
                amounts[asset] = adjust_units(amounts.get(asset, ZERO), leg.amount)
            shares = self._shares.setdefault(account, {})
            shares[asset] = adjust_units(shares.get(asset, ZERO), leg.wrapped_amount)
            return None

        if shares is None or asset not in shares:
            return 'No recorded units for this receipt token.'
        if leg.wrapped_amount > shares[asset]:
            return 'Redemption exceeds the recorded receipt-token quantity.'
        if (
            leg.wrapped_amount < shares[asset] and
            leg.amount < self.redemption(account, leg, principal)
        ):
            return 'Reconcile the unrecovered share of principal.'
        if (amounts := self._principal.get(account)) is not None:
            if sum_units(amounts.values()) != principal or asset not in amounts:
                return 'Reconcile principal adjustments across multiple receipt tokens.'
            amounts[asset] = adjust_units(amounts[asset], leg.amount, remove=True)
            if shares[asset] == leg.wrapped_amount:
                if amounts.pop(asset) != ZERO:
                    return 'All shares were redeemed. Reconcile the unrecovered principal.'
                if len(amounts) == 1:
                    del self._principal[account]
        shares[asset] = adjust_units(shares[asset], leg.wrapped_amount, remove=True)
        outstanding = any(v != ZERO for v in shares.values())
        if not outstanding and leg.amount < principal:
            return 'All shares were redeemed. Reconcile the unrecovered principal.'
        if outstanding and leg.amount >= principal:
            return 'Receipt tokens remain after the recorded principal was fully returned.'
        return None
