"""Independent, local expectations for specific realized amounts on one capture."""
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.fval import FVal
from tools.pnl_diff.result import Pnl

if TYPE_CHECKING:
    from pathlib import Path

    from tools.pnl_diff.compare import GroupKey
    from tools.pnl_diff.result import Entry, Result

LEDGER: Final = 'expectations.jsonl'


@dataclass(frozen=True)
class Expectation:
    amount: Pnl | None
    reason: str


def _identity(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(manifest['files'], sort_keys=True).encode()).hexdigest()


def expected_amount(taxable: str, taxfree: str) -> Pnl:
    amount = Pnl(FVal(taxable), FVal(taxfree))
    if not amount.taxable.num.is_finite() or not amount.taxfree.num.is_finite():
        raise ValueError('Expected finite taxable and tax-free amounts.')
    return amount


def record(
        root: Path,
        manifest: dict[str, Any],
        key: GroupKey,
        expectation: Expectation,
) -> None:
    if not expectation.reason.strip():
        raise ValueError('Record the reasoning or the evidence that is missing.')
    with (root / LEDGER).open('a', encoding='utf8') as ledger:
        ledger.write(json.dumps({
            'capture': _identity(manifest),
            'key': key,
            'expected': None if expectation.amount is None else expectation.amount.serialize(),
            'reason': expectation.reason,
        }) + '\n')


def load_expectations(root: Path, manifest: dict[str, Any]) -> dict[GroupKey, Expectation]:
    """The latest decision for each exact asset, location and group supersedes earlier ones."""
    result: dict[GroupKey, Expectation] = {}
    if not (path := root / LEDGER).exists():
        return result

    capture = _identity(manifest)
    with path.open(encoding='utf8') as ledger:
        for index, line in enumerate(ledger, 1):
            row = json.loads(line)
            if not isinstance(row, dict) or row.get('capture') != capture:
                raise ValueError(f'{LEDGER} line {index} belongs to a different capture.')
            if (
                not isinstance(key := row.get('key'), list) or len(key) != 3 or
                not all(isinstance(part, str) for part in key) or
                not isinstance(reason := row.get('reason'), str) or not reason.strip() or
                'expected' not in row
            ):
                raise ValueError(f'Invalid review on line {index} of {LEDGER}.')
            amount = None
            if (data := row['expected']) is not None:
                if (
                    not isinstance(data, dict) or
                    not isinstance(data.get('taxable'), str) or
                    not isinstance(data.get('taxfree'), str)
                ):
                    raise ValueError(f'Invalid expected PnL on line {index} of {LEDGER}.')
                amount = expected_amount(data['taxable'], data['taxfree'])
            result[key[0], key[1], key[2]] = Expectation(amount, reason)
    return result


def _assess(
        result: Result,
        reviews: dict[GroupKey, Expectation],
        tolerance: FVal,
) -> dict[GroupKey, dict[str, Any]]:
    groups: defaultdict[GroupKey, list[Entry]] = defaultdict(list)
    for entry in result.entries:
        if (key := (entry.asset, entry.location, entry.group)) in reviews:
            groups[key].append(entry)

    assessed: dict[GroupKey, dict[str, Any]] = {}
    for key, review in reviews.items():
        rows = groups[key]
        reported = sum((row.pnl for row in rows if row.pnl is not None), start=Pnl())
        if result.failures:
            status = 'inconclusive'
        elif review.amount is None:
            status = 'undecided'
        elif any(row.pnl is None for row in rows):
            status = 'unpriced'
        elif len(rows) == 0:
            status = 'missing' if review.amount.magnitude() > tolerance else 'no_entry'
        elif (reported - review.amount).magnitude() > tolerance:
            status = 'differs'
        else:
            status = 'matches'
        assessed[key] = {
            'status': status,
            'reported': reported.serialize() if rows else None,
        }
    return assessed


def check_expectations(
        legacy: Result,
        history: Result,
        reviews: dict[GroupKey, Expectation],
        tolerance: FVal,
) -> dict[str, Any]:
    """Check both results even if they agree or the group disappeared from both reports."""
    old = _assess(legacy, reviews, tolerance)
    current = _assess(history, reviews, tolerance)
    counts = Counter(row['status'] for row in current.values())
    if history.failures or legacy.incompatible_inputs(history) or len(reviews) == 0:
        code = 2
    elif counts['differs'] or counts['missing']:
        code = 1
    else:
        code = 0 if counts['matches'] == len(reviews) else 2
    return {
        'exit_code': code,
        'tolerance': str(tolerance),
        'history_counts': dict(counts),
        'groups': [{
            'key': key,
            'expected': None if review.amount is None else review.amount.serialize(),
            'legacy': old[key],
            'history': current[key],
        } for key, review in reviews.items()],
    }
