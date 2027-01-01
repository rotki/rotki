"""Explore paths in Python code that only compares numbers and selects existing inputs.

The wrappers record each comparison made on a concrete Z3 model. The caller supplies
a symbolic postcondition for that path. Arithmetic and conversion to native numbers
are deliberately unsupported so that they cannot silently lose constraints.
"""
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import pytest
import z3

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.fval import FVal
    from rotkehlchen.types import TimestampMS


@dataclass
class ComparisonPath:
    sample: z3.ModelRef
    decisions: list[z3.BoolRef] = field(default_factory=list)
    contract: z3.BoolRef | None = None

    def decide(self, comparison: z3.BoolRef) -> bool:
        # Fail on runaway comparison loops.
        assert len(self.decisions) < 200, self.sample
        taken = z3.is_true(self.sample.eval(comparison, model_completion=True))
        self.decisions.append(comparison if taken else z3.Not(comparison))
        return taken

    def time(self, expression: z3.ArithRef) -> TimestampMS:
        return cast('TimestampMS', _Number(expression, self))

    def integer(self, expression: z3.ArithRef) -> int:
        return cast('int', _Number(expression, self))

    def amount(self, expression: z3.ArithRef) -> FVal:
        return cast('FVal', _Number(expression, self))


@dataclass
class _Number:
    __hash__ = None  # type: ignore[assignment]
    expression: z3.ArithRef
    path: ComparisonPath

    def __lt__(self, other: _Number | int) -> bool:
        return self.path.decide(self.expression < _operand(other))

    def __le__(self, other: _Number | int) -> bool:
        return self.path.decide(self.expression <= _operand(other))

    def __gt__(self, other: _Number | int) -> bool:
        return self.path.decide(self.expression > _operand(other))

    def __ge__(self, other: _Number | int) -> bool:
        return self.path.decide(self.expression >= _operand(other))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Number | int):
            return self.path.decide(self.expression == _operand(other))
        return NotImplemented

    def __bool__(self) -> bool:
        return self.path.decide(self.expression != 0)


def _operand(value: _Number | int) -> z3.ArithRef | int:
    return value if isinstance(value, int) else value.expression


def symbolic_expression(value: object) -> z3.ArithRef:
    """A selected input must still carry its symbolic expression."""
    assert isinstance(value, _Number)
    return value.expression


def comparison_paths(*constraints: z3.BoolRef) -> Iterator[ComparisonPath]:
    """Block a path only after proving the contract for every assignment on it."""
    solver = z3.Solver()
    solver.set(timeout=10000)
    solver.add(*constraints)
    status = solver.check()
    assert status == z3.sat, 'The input domain must be satisfiable'
    while status == z3.sat:
        path = ComparisonPath(solver.model())
        yield path
        assert path.contract is not None
        violation = solver.check(*path.decisions, z3.Not(path.contract))
        if violation == z3.sat:
            pytest.fail(f'Counterexample: {solver.model()}')
        assert violation == z3.unsat, solver.reason_unknown()
        solver.add(z3.Not(z3.And(*path.decisions)))
        status = solver.check()
    assert status == z3.unsat, solver.reason_unknown()
