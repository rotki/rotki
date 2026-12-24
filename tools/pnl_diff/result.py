"""Version-independent accounting output. Replay must work without the legacy imports."""
import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal
from tools.pnl_diff.snapshot import write_json

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class Pnl:
    taxable: FVal = ZERO
    taxfree: FVal = ZERO

    @property
    def total(self) -> FVal:
        return self.taxable + self.taxfree

    def __add__(self, other: Pnl) -> Pnl:
        return Pnl(self.taxable + other.taxable, self.taxfree + other.taxfree)

    def __sub__(self, other: Pnl) -> Pnl:
        return Pnl(self.taxable - other.taxable, self.taxfree - other.taxfree)

    def magnitude(self) -> FVal:
        return max(abs(self.taxable), abs(self.taxfree), abs(self.total))

    def serialize(self) -> dict[str, str]:
        return {
            'taxable': str(self.taxable),
            'taxfree': str(self.taxfree),
            'total': str(self.total),
        }

    @classmethod
    def read(cls, data: dict[str, str]) -> Self:
        return cls(FVal(data['taxable']), FVal(data['taxfree']))


@dataclass(slots=True)
class Entry:
    """One realized contribution. A missing price is distinct from a realized zero."""
    asset: str
    location: str
    group: str
    timestamp_ms: int
    event_id: int | None
    kind: str
    counterparty: str | None
    pnl: Pnl | None
    amount: str | None = None
    unit_price: str | None = None

    def serialize(self) -> dict[str, Any]:
        return {
            'asset': self.asset,
            'location': self.location,
            'group': self.group,
            'timestamp_ms': self.timestamp_ms,
            'event_id': self.event_id,
            'kind': self.kind,
            'counterparty': self.counterparty,
            'pnl': None if self.pnl is None else self.pnl.serialize(),
            'amount': self.amount,
            'unit_price': self.unit_price,
        }


@dataclass
class Result:
    inputs: dict[str, Any] = field(default_factory=dict)
    total: Pnl = field(default_factory=Pnl)
    assets: dict[str, Pnl] = field(default_factory=dict)
    entries: list[Entry] = field(default_factory=list)
    gaps: dict[str, int] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def gap(self, name: str, count: int) -> None:
        if count:
            self.gaps[name] = count

    def incompatible_inputs(self, other: Self) -> list[str]:
        """A schema upgrade alone need not change the accounting inputs."""
        keys = (self.inputs.keys() | other.inputs.keys()) - {'user_version', 'global_version'}
        return sorted(
            key for key in keys
            if key not in self.inputs or key not in other.inputs or
            self.inputs[key] != other.inputs[key]
        )

    def by_asset(self) -> dict[str, Pnl]:
        by_asset: defaultdict[str, Pnl] = defaultdict(Pnl)
        for entry in self.entries:
            if entry.pnl is not None:
                by_asset[entry.asset] += entry.pnl
        return dict(by_asset)

    def reconciliation_errors(self) -> list[str]:
        """Check the attribution against the asset breakdown and portfolio total."""
        errors = []
        by_asset = self.by_asset()
        if any(
            by_asset.get(asset, Pnl()) != self.assets.get(asset, Pnl())
            for asset in by_asset.keys() | self.assets.keys()
        ):
            errors.append('Event contributions do not reconcile with asset PnL.')
        if sum(self.assets.values(), start=Pnl()) != self.total:
            errors.append('Asset PnL does not reconcile with the engine total.')
        return errors

    def save(self, path: Path) -> None:
        write_json(path, {
            'inputs': self.inputs,
            'total': self.total.serialize(),
            'assets': {asset: pnl.serialize() for asset, pnl in sorted(self.assets.items())},
            'entries': [entry.serialize() for entry in self.entries],
            'gaps': self.gaps,
            'failures': self.failures,
            'details': self.details,
        })

    @classmethod
    def load(cls, path: Path) -> Self:
        with path.open(encoding='utf8') as source:
            data = json.load(source)
        data['total'] = Pnl.read(data['total'])
        data['assets'] = {key: Pnl.read(value) for key, value in data['assets'].items()}
        entries = data.pop('entries')
        result = cls(**data)
        for row in entries:
            if row['pnl'] is not None:
                row['pnl'] = Pnl.read(row['pnl'])
            result.entries.append(Entry(**row))
        return result
