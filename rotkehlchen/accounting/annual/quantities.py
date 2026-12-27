"""Preserve units and cash totals through cancellation across different decimal scales."""
from decimal import localcontext
from functools import reduce
from typing import TYPE_CHECKING

from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.fval import FVal

if TYPE_CHECKING:
    from collections.abc import Iterable


def adjust_units(held: FVal, amount: FVal, *, remove: bool = False) -> FVal:
    """Keep the original units even when the intermediate balance exceeds FVal precision."""
    prior = held.num
    change = amount.num.copy_negate() if remove else amount.num
    combined = prior + change
    if combined - prior == change and combined - change == prior:
        return FVal(combined)
    with localcontext(prec=max(prior.adjusted(), change.adjusted()) - min(
            int(prior.as_tuple().exponent), int(change.as_tuple().exponent),
    ) + 2):
        return FVal(prior + change)


def sum_units(values: Iterable[FVal]) -> FVal:
    return reduce(adjust_units, values, ZERO)


def net_pnl(event_pnl: FVal, loss: FVal, reversal: FVal) -> FVal:
    return adjust_units(adjust_units(event_pnl, loss, remove=True), reversal)


def value_at(amount: FVal, rate: FVal) -> FVal:
    """A unit price of one must preserve the full face value, even beyond FVal precision."""
    if rate == ONE:
        return amount
    return rate if amount == ONE else amount * rate
