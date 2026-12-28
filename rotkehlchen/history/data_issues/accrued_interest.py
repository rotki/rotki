"""Project interest independently of observed amounts. Never change historical metrics."""
from typing import TYPE_CHECKING

from rotkehlchen.assets.types import AccruingAsset, AssetFlag
from rotkehlchen.chain.ethereum.constants import RAY
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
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
        position: AccruingAsset,
        last_index: int,
        observation_index: int,
) -> FVal:
    """Recover the integer scaled balance, then apply the observed index in token units.

    Aave v3.5 rounds supply down and debt up. Inverting the last balance requires the
    opposite rounding direction. Spark uses half-up ray math for both operations.

    Incomplete history may give an amount no scaled balance can represent. Only the
    change between the two rounded balances is interest, never that initial discrepancy.
    """
    if observation_index == last_index or derived_balance == ZERO:
        return ZERO

    assert position.decimals is not None
    scale = 10 ** position.decimals
    units = (derived_balance * scale).to_int(exact=False)
    if position.protocol == CPT_AAVE_V3:
        if position.flag == AssetFlag.ACCRUING_INTEREST_SUPPLY:
            scaled = (units * RAY + last_index - 1) // last_index
            rounding = 0
        else:
            scaled = units * RAY // last_index
            rounding = RAY - 1
    else:
        scaled = (units * RAY + last_index // 2) // last_index
        rounding = RAY // 2

    previous = (scaled * last_index + rounding) // RAY
    current = (scaled * observation_index + rounding) // RAY
    return FVal(current - previous) / scale


def resolve_accrued_interest(
        cursor: DBCursor,
        location: str,
        user_address: str,
        asset: str,
        position: AccruingAsset,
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
      ``(derived.balance, position, I_last, I_obs)``.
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

    if (
        derived.latest_event_identifier is None or
        position.decimals is None or
        not 0 <= position.decimals <= 255
    ):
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
        protocol=position.protocol,
        latest_event_identifier=derived.latest_event_identifier,
    )
    if last_index is None or last_index <= 0:
        return _unavailable(BucketReason.INTEREST_ANCHOR_UNAVAILABLE)

    if observation_index < last_index:
        return BucketReason.OBSERVATION_STALE

    return BalanceAdjustment(
        amount=_compute_accrued_interest(derived.balance, position, last_index, observation_index),
        reason=AdjustmentReason.ACCRUED_INTEREST,
    )
