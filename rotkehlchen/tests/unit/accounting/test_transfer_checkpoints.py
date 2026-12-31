"""Check the transfer replay contract for arbitrary nonnegative millisecond timestamps.

The bounds apply to the number of matches. The production methods only compare
timestamps and select existing endpoints, so each comparison trace represents all
integer assignments taking that path. Z3 searches each trace for a counterexample.
"""
from itertools import product
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast
from unittest.mock import patch

import pytest
import z3

from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.matched_transfers import (
    AssetMovementMatches,
    asset_movement_transit_bucket,
)
from rotkehlchen.constants import ONE
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks import cost_basis
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.symbolic import comparison_paths, symbolic_expression
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.accounting.cost_basis.matched_transfers import AssetMovementMatch
    from rotkehlchen.tests.utils.symbolic import ComparisonPath

_TRANSIT_STATES: Final = (None, 'active', 'blocked', 'both')


type _Spans = list[tuple[z3.ArithRef, z3.ArithRef]]


def _matches(path: ComparisonPath, spans: _Spans) -> AssetMovementMatches:
    """Only the endpoints and transit identity of each validated match affect replay."""
    return AssetMovementMatches(by_event_id={}, unique=tuple(
        cast('AssetMovementMatch', SimpleNamespace(
            min_ts=path.time(first),
            max_ts=path.time(last),
            transit_bucket=asset_movement_transit_bucket(str(i)),
        )) for i, (first, last) in enumerate(spans)
    ))


def _safe_boundary(time: z3.ArithRef, start: z3.ArithRef, spans: _Spans) -> z3.BoolRef:
    """The checkpoint already holds in-flight lots. Later cuts cannot split a match."""
    return z3.Or(time == start, z3.And(*(
        z3.Or(time <= first, time > last) for first, last in spans
    )))


@pytest.mark.parametrize('count', range(4))
def test_pullback_finds_latest_safe_boundary(count: int) -> None:
    start, requested, later = z3.Ints('start requested later')
    spans = [(z3.Int(f'first_{i}'), z3.Int(f'last_{i}')) for i in range(count)]
    for path in comparison_paths(
            start >= 0, requested >= start,
            *(z3.And(first >= 0, first <= last) for first, last in spans),
    ):
        result = _matches(path, spans).pullback_from_ts(path.time(start), path.time(requested))
        cut = symbolic_expression(result)
        # A free "later" lets the solver exhibit a safe cut skipped by an excessive rewind.
        path.contract = z3.And(
            start <= cut, cut <= requested, _safe_boundary(cut, start, spans),
            z3.Not(z3.And(cut < later, later <= requested, _safe_boundary(later, start, spans))),
        )


@pytest.mark.parametrize(('first_state', 'second_state'), list(product(_TRANSIT_STATES, repeat=2)))
@pytest.mark.parametrize('extra', [*_TRANSIT_STATES, 'wallet'])
def test_checkpoint_transit_coverage(
        first_state: str | None,
        second_state: str | None,
        extra: str | None,
) -> None:
    """Check the earliest missing transit and any orphan, including an unrelated bucket."""
    states = (first_state, second_state)
    lots = BucketLots[Bucket](DBSettings())
    blocked = set()
    for i, state in enumerate((*states, extra)):
        bucket = asset_movement_transit_bucket(str(i))
        if state == 'wallet':
            # Ordinary holdings outside the matches never constitute orphaned transit.
            wallet = Bucket(LOCATION_ETHEREUM, 'wallet', None, 'ETH')
            lots.obtain(wallet, 'eth', ONE, ONE, Timestamp(0))
        if state in ('active', 'both'):
            lots.obtain(bucket, 'lot', ONE, ONE, Timestamp(0))
        if state in ('blocked', 'both'):
            blocked.add(bucket)

    checkpoint = z3.Int('checkpoint')
    spans = [(z3.Int(f'first_{i}'), z3.Int(f'last_{i}')) for i in range(2)]
    crosses = [z3.And(first < checkpoint, checkpoint <= last) for first, last in spans]
    orphan = z3.Or(extra not in (None, 'wallet'), *(
        z3.Not(crosses[i]) for i, state in enumerate(states) if state is not None
    ))
    missing = [(first, crosses[i]) for i, (first, _) in enumerate(spans) if states[i] is None]
    for path in comparison_paths(
            checkpoint >= 0, *(z3.And(first >= 0, first <= last) for first, last in spans),
    ):
        split, has_orphan = _matches(path, spans).check_checkpoint(
            path.time(checkpoint), lots, blocked,
        )
        if split is None:
            valid_split = z3.Not(z3.Or(*(absent for _, absent in missing)))
        else:
            earliest = symbolic_expression(split)
            valid_split = z3.And(
                z3.Or(*(z3.And(absent, earliest == first) for first, absent in missing)),
                *(z3.Implies(absent, earliest <= first) for first, absent in missing),
            )
        path.contract = z3.And(valid_split, orphan == has_orphan)


@pytest.mark.parametrize('pending', [False, True])
@pytest.mark.parametrize('terminal', [False, True])
@pytest.mark.parametrize('same_uk_day', [None, False, True])
def test_checkpoint_eligibility(pending: bool, terminal: bool, same_uk_day: bool | None) -> None:
    """Only checkpoint at a strict cut with no pending pair or unfinished UK day.

    None selects non-UK accounting. Calendar conversion is covered by UK date tests.
    """
    seen, following, count, interval = z3.Ints('seen following count interval')
    state = cast('cost_basis._CostBasisPass', SimpleNamespace(
        has_pending_pair=pending, uk=None if same_uk_day is None else object(),
    ))
    for path in comparison_paths(seen >= 0, following >= 0, count >= 0, interval > 0):
        latest = path.time(seen)
        with (
            patch.object(cost_basis, 'COST_BASIS_CHECKPOINT_INTERVAL', path.integer(interval)),
            patch.object(cost_basis, 'uk_day', side_effect=lambda ts, previous=latest: (
                0 if ts is previous or same_uk_day else 1
            )),
        ):
            result = cost_basis._checkpoint_ts(
                cost_basis_pass=state,
                max_seen_ts=latest,
                next_min_ts=None if terminal else path.time(following),
                events_since_checkpoint=path.integer(count),
            )
        eligible = z3.And(
            count >= interval, following > seen, not pending, not terminal, not same_uk_day,
        )
        path.contract = z3.Not(eligible) if result is None else z3.And(
            eligible, symbolic_expression(result) == following,
        )
