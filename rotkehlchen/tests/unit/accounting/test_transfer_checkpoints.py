"""Enumerate transfer endpoint orders and use Z3 for checkpoint eligibility.

Replay only compares timestamps and returns existing endpoints. Replacing timestamps
with their ranks preserves every decision, including ties. Revisit this reduction if
replay starts using durations or absolute cutoffs.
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
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from rotkehlchen.accounting.cost_basis.matched_transfers import AssetMovementMatch

_TRANSIT_STATES: Final = (None, 'active', 'blocked', 'both')


def _orders(size: int) -> Iterator[tuple[int, ...]]:
    """Generate each order once, with the first endpoint of each pair <= the second.

    An odd final endpoint is unconstrained, e.g. the checkpoint after two spans.
    """
    if size == 0:
        yield ()
        return

    for prefix in _orders(size - 1):
        ranks = max(prefix, default=-1) + 1
        closes_pair = size % 2 == 0
        lower = prefix[-1] if closes_pair else 0
        # Tie an existing rank, or insert a distinct rank and shift higher endpoints.
        for rank in range(lower, ranks):
            yield (*prefix, rank)
        for rank in range(lower + int(closes_pair), ranks + 1):
            yield (*(x + (x >= rank) for x in prefix), rank)


def _matches(spans: Sequence[tuple[int, int]]) -> AssetMovementMatches:
    return AssetMovementMatches(by_event_id={}, unique=tuple(
        cast('AssetMovementMatch', SimpleNamespace(
            min_ts=first, max_ts=last, transit_bucket=asset_movement_transit_bucket(str(i)),
        )) for i, (first, last) in enumerate(spans)
    ))


def test_pullback_finds_latest_safe_boundary() -> None:
    """Search backwards for the latest cut that splits no transfer, stopping at start."""
    for count, expected_orders in enumerate((2, 26, 818, 47834)):
        checked = 0
        for start, requested, *ends in _orders(2 * count + 2):
            spans = list(zip(ends[::2], ends[1::2], strict=True))
            expected = next((
                cut for cut in range(requested, start, -1)
                if all(cut <= first or last < cut for first, last in spans)
            ), start)
            assert _matches(spans).pullback_from_ts(
                TimestampMS(start), TimestampMS(requested),
            ) == expected, (start, requested, spans)
            checked += 1
        assert checked == expected_orders


def test_checkpoint_transit_coverage() -> None:
    """Check all 176 endpoint orders for every pair of transit states and extra bucket."""
    orders = [
        (_matches(((a, b), (c, d))), TimestampMS(cut)) for a, b, c, d, cut in _orders(5)
    ]
    assert len(orders) == 176
    for states in product(_TRANSIT_STATES, _TRANSIT_STATES, (*_TRANSIT_STATES, 'wallet')):
        lots = BucketLots[Bucket](DBSettings())
        blocked, stored = set(), set()
        for i, state in enumerate(states):
            if state == 'wallet':
                wallet = Bucket(LOCATION_ETHEREUM, 'wallet', None, 'ETH')
                lots.obtain(wallet, 'eth', ONE, ONE, Timestamp(0))
                continue
            if state is not None:
                stored.add(bucket := asset_movement_transit_bucket(str(i)))
                if state in ('active', 'both'):
                    lots.obtain(bucket, 'lot', ONE, ONE, Timestamp(0))
                if state in ('blocked', 'both'):
                    blocked.add(bucket)

        for matches, cut in orders:
            active = {
                m.transit_bucket: m.min_ts for m in matches.unique if m.min_ts < cut <= m.max_ts
            }
            earliest = min((active[b] for b in active.keys() - stored), default=None)
            assert matches.check_checkpoint(cut, lots, blocked) == (
                earliest, bool(stored - active.keys()),
            ), (matches.unique, cut, states)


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
