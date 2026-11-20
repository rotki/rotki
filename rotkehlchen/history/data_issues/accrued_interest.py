"""Project interest independently of observed amounts. Never change historical metrics."""
from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.decoding.aave.v3.interest import legacy_position_index
from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_checks import (
    AdjustmentReason,
    BalanceAdjustment,
    BucketReason,
    DerivedSnapshot,
    balances_match,
)

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor


def _compute_accrued_interest(
        derived_balance: FVal,
        last_index: int,
        observation_index: int,
) -> FVal:
    """Compute ``B_derived * (I_obs - I_last) / I_last`` using exact integer difference.

    Mathematically identical to ``B_derived * (I_obs / I_last) - B_derived`` while avoiding
    cancellation when ``I_obs`` and ``I_last`` are close 28-digit rays.
    """
    if observation_index == last_index or derived_balance == ZERO:
        return ZERO

    return derived_balance * FVal(observation_index - last_index) / FVal(last_index)


def resolve_accrued_interest(
        cursor: DBCursor,
        location: str,
        user_address: str,
        asset: str,
        protocol: str | None,
        derived: DerivedSnapshot,
        observed_amount: FVal | None,
        observation_index: int | None,
        tolerance: FVal,
) -> BalanceAdjustment | BucketReason | None:
    """Resolve unrecorded accrued interest for an index-accruing wallet bucket.

    Invariants:
    - Zero-balance shortcut: when ``derived.balance == 0``, accrued interest is ``0`` without
      requiring ``observation_index`` or ``I_last``.
    - Zeroed on-chain shortcut: when ``derived.balance > 0``, ``observed_amount == 0``, and
      either ``observation_index`` or ``I_last`` (or the protocol / tx anchor) is
      unavailable, if ``derived`` does not match ``0`` within ``tolerance``, return no pending
      reason and ``accrued_interest=None`` so the bucket reports ``MISMATCH`` immediately (since
      ``I_obs >= I_last > 0`` implies ``B_expected >= derived > 0`` and a zeroed token is dropped
      from subsequent token queries).
    - Independent of ``observed_amount``: positive accrued interest is computed strictly from
      ``(derived.balance, I_last, I_obs)``.
    """
    if derived.balance == ZERO:
        return BalanceAdjustment(ZERO, AdjustmentReason.ACCRUED_INTEREST)

    if observed_amount is None:
        return None

    is_zeroed_onchain_mismatch = (
        derived.balance > ZERO and
        observed_amount == ZERO and
        not balances_match(derived.balance, ZERO, tolerance)
    )

    def _unavailable(reason: BucketReason) -> BucketReason | None:
        return None if is_zeroed_onchain_mismatch else reason

    if observation_index is None or observation_index <= 0:
        return _unavailable(BucketReason.INTEREST_INDEX_MISSING)

    if derived.latest_event_identifier is None:
        return _unavailable(BucketReason.INTEREST_ANCHOR_UNAVAILABLE)

    row = cursor.execute(
        'SELECT interest_index FROM event_interest_indices WHERE event_identifier=?',
        (derived.latest_event_identifier,),
    ).fetchone()
    last_index = int(row[0]) if row is not None else legacy_position_index(
        cursor=cursor,
        location=location,
        user_address=user_address,
        asset=asset,
        protocol=protocol,
        latest_event_identifier=derived.latest_event_identifier,
    )
    if last_index is None or last_index <= 0:
        return _unavailable(BucketReason.INTEREST_ANCHOR_UNAVAILABLE)

    if observation_index < last_index:
        return BucketReason.OBSERVATION_STALE

    return BalanceAdjustment(
        amount=_compute_accrued_interest(derived.balance, last_index, observation_index),
        reason=AdjustmentReason.ACCRUED_INTEREST,
    )
