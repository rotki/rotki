from typing import TYPE_CHECKING

from rotkehlchen.constants.misc import ZERO

if TYPE_CHECKING:
    from rotkehlchen.fval import FVal


def is_dust_shortfall(amount: FVal, threshold: FVal) -> bool:
    """Return True when a positive shortfall is within the configured dust threshold.

    When ``threshold <= ZERO`` dust clamping is disabled and this always returns False.
    """
    return ZERO < amount <= threshold


def clamp_dust_negative_balance(balance: FVal, threshold: FVal) -> tuple[FVal, bool]:
    """Clamp a negative balance whose shortfall is within ``threshold`` to ``ZERO``.

    Returns ``(clamped_balance, was_clamped)``. When ``threshold <= ZERO`` clamping is disabled.
    """
    if balance < ZERO and is_dust_shortfall(-balance, threshold):
        return ZERO, True
    return balance, False
