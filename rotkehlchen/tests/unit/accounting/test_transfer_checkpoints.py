"""Check the transfer replay contract for arbitrary nonnegative millisecond timestamps.

The bounds apply to the number of matches. The production methods only compare
timestamps and select existing endpoints, so each comparison trace represents all
integer assignments taking that path. Z3 searches each trace for a counterexample.
"""
from dataclasses import dataclass, field
from itertools import product
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast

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
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.accounting.cost_basis.matched_transfers import AssetMovementMatch
    from rotkehlchen.types import TimestampMS

_TRANSIT_STATES: Final = (None, 'active', 'blocked', 'both')


@dataclass
class _Path:
    sample: z3.ModelRef
    decisions: list[z3.BoolRef] = field(default_factory=list)
    contract: z3.BoolRef | None = None

    def decide(self, comparison: z3.BoolRef) -> bool:
        # A non-decreasing pullback can otherwise repeat the same comparisons forever.
        assert len(self.decisions) < 200, self.sample
        taken = z3.is_true(self.sample.eval(comparison, model_completion=True))
        self.decisions.append(comparison if taken else z3.Not(comparison))
        return taken

    def time(self, expression: z3.ArithRef) -> TimestampMS:
        return cast('TimestampMS', _Time(expression, self))


@dataclass
class _Time:
    __hash__ = None  # type: ignore[assignment]
    expression: z3.ArithRef
    path: _Path

    def __lt__(self, other: _Time) -> bool:
        return self.path.decide(self.expression < other.expression)

    def __le__(self, other: _Time) -> bool:
        return self.path.decide(self.expression <= other.expression)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Time):
            return self.path.decide(self.expression == other.expression)
        if isinstance(other, int):
            return self.path.decide(self.expression == other)
        return NotImplemented

    def __bool__(self) -> bool:
        return self.path.decide(self.expression != 0)


def _expression(value: object) -> z3.ArithRef:
    """A selected endpoint must still carry its symbolic expression."""
    assert isinstance(value, _Time)
    return value.expression


def _paths(*constraints: z3.BoolRef) -> Iterator[_Path]:
    """Block a path only after proving the contract for every assignment on it."""
    solver = z3.Solver()
    solver.set(timeout=10000)
    solver.add(*constraints)
    status = solver.check()
    assert status == z3.sat, 'The timestamp domain must be satisfiable'
    while status == z3.sat:
        path = _Path(solver.model())
        yield path
        assert path.contract is not None
        violation = solver.check(*path.decisions, z3.Not(path.contract))
        if violation == z3.sat:
            pytest.fail(f'Counterexample: {solver.model()}')
        assert violation == z3.unsat, solver.reason_unknown()
        solver.add(z3.Not(z3.And(*path.decisions)))
        status = solver.check()
    assert status == z3.unsat, solver.reason_unknown()


type _Spans = list[tuple[z3.ArithRef, z3.ArithRef]]


def _matches(path: _Path, spans: _Spans) -> AssetMovementMatches:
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
    for path in _paths(
            start >= 0, requested >= start,
            *(z3.And(first >= 0, first <= last) for first, last in spans),
    ):
        result = _matches(path, spans).pullback_from_ts(path.time(start), path.time(requested))
        cut = _expression(result)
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
    for path in _paths(
            checkpoint >= 0, *(z3.And(first >= 0, first <= last) for first, last in spans),
    ):
        split, has_orphan = _matches(path, spans).check_checkpoint(
            path.time(checkpoint), lots, blocked,
        )
        if split is None:
            valid_split = z3.Not(z3.Or(*(absent for _, absent in missing)))
        else:
            earliest = _expression(split)
            valid_split = z3.And(
                z3.Or(*(z3.And(absent, earliest == first) for first, absent in missing)),
                *(z3.Implies(absent, earliest <= first) for first, absent in missing),
            )
        path.contract = z3.And(valid_split, orphan == has_orphan)
