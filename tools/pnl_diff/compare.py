"""Compare realized amounts independently of the completeness of either calculation."""
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from rotkehlchen.constants import ZERO
from tools.pnl_diff.result import Entry, Pnl, Result

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rotkehlchen.fval import FVal

type GroupKey = tuple[str, str, str]


def _groups(entries: list[Entry]) -> dict[GroupKey, list[Entry]]:
    groups: defaultdict[GroupKey, list[Entry]] = defaultdict(list)
    for entry in entries:
        groups[entry.asset, entry.location, entry.group].append(entry)
    return groups


def _sum(entries: Iterable[Entry]) -> Pnl:
    return sum((e.pnl for e in entries if e.pnl is not None), start=Pnl())


def _amounts(before: Pnl, after: Pnl, tolerance: FVal) -> dict[str, Any]:
    diff = after - before
    return {
        'before': before.serialize(),
        'after': after.serialize(),
        'delta': diff.serialize(),
        'exceeds_tolerance': diff.magnitude() > tolerance,
    }


def _by_event(entries: list[Entry]) -> dict[int, Pnl]:
    totals: defaultdict[int, Pnl] = defaultdict(Pnl)
    for entry in entries:
        if entry.event_id is not None and entry.pnl is not None:
            totals[entry.event_id] += entry.pnl
    return totals


def _group_diff(
        before: list[Entry],
        after: list[Entry],
        tolerance: FVal,
        adjusted: bool,
        previous: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    before_pnl, after_pnl = _sum(before), _sum(after)
    # Multiple spends of the same asset can offset within a transaction. Compare
    # shared source IDs, or all identifiable events if the entire group vanished.
    events = {}
    if len(before) > 1 or len(after) > 1:
        left, right = _by_event(before), _by_event(after)
        if not before or not after:
            identifiers = left.keys() | right.keys()
        elif adjusted and left.keys() != right.keys():
            # A callback can attribute income to the withdrawal, while a balance pass
            # splits it into a new reward. Only the group is comparable in that case.
            identifiers = set()
        else:
            identifiers = left.keys() & right.keys()
        for event_id in sorted(identifiers):
            delta = _amounts(left.get(event_id, Pnl()), right.get(event_id, Pnl()), tolerance)
            if delta['exceeds_tolerance']:
                events[event_id] = delta

    unpriced = [sum(e.pnl is None for e in rows) for rows in (before, after)]
    if (
        previous is None and len(events) == 0 and unpriced[0] == unpriced[1] and
        (after_pnl - before_pnl).magnitude() <= tolerance
    ):
        return None

    presence = ('both' if before else 'after_only') if after else (
        'before_only' if before else 'neither'
    )
    return _amounts(before_pnl, after_pnl, tolerance) | {
        'events': events,
        'unpriced': unpriced,
        'presence': presence,
        'timestamp_ms': min(
            (e.timestamp_ms for e in (*before, *after)),
            default=previous['timestamp_ms'] if previous else None,
        ),
        'before_entries': [e.serialize() for e in before],
        'after_entries': [e.serialize() for e in after],
    }


def _change(
        previous: dict[str, Any] | None,
        current: dict[str, Any],
) -> str:
    if previous is None:
        return 'new'
    if (
        not current['exceeds_tolerance'] and not current['events'] and
        current['unpriced'][0] == current['unpriced'][1]
    ):
        return 'now_matches'
    if all(previous[k] == current[k] for k in ('delta', 'events', 'unpriced', 'presence')):
        return 'unchanged'
    return 'changed'


def _coverage(before: Result, after: Result) -> dict[str, Any]:
    """Keep different units separate. An unpriced event can involve multiple lookups."""
    coverage: dict[str, Any] = {}
    for side, result in (('before', before), ('after', after)):
        coverage[side] = result.gaps.copy()
        if (unpriced := sum(entry.pnl is None for entry in result.entries)) > 0:
            coverage[side].setdefault('unpriced_events', unpriced)
    for name in (
        'price_misses', 'issues', 'lp_gaps', 'provisional_disposals',
        'ambiguous_provisional_disposals',
    ):
        if name in ('provisional_disposals', 'ambiguous_provisional_disposals') and (
            'provisional_disposals' not in before.details or
            'provisional_disposals' not in after.details
        ):
            continue  # Older captures and legacy results lack per-lot coverage.
        if name == 'lp_gaps' and (name in before.details) != (name in after.details):
            coverage['lp_skipped'] = 'after' if name in before.details else 'before'
            continue  # Only an executed LP pass can confirm a gap appeared or disappeared.
        left, right = (
            {tuple(item) for item in result.details.get(name, [])}
            for result in (before, after)
        )
        if left != right:
            coverage[name] = {
                'before_only': sorted(left - right, key=str),
                'after_only': sorted(right - left, key=str),
            }
    return coverage


def _first_differences(groups: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Index the ranked rows by the earliest divergence, including small upstream changes."""
    first: dict[str, dict[str, int]] = {'asset': {}, 'kind': {}, 'counterparty': {}}
    for index, row in sorted(enumerate(groups), key=lambda item: item[1]['timestamp_ms']):
        if row.get('change') == 'now_matches':
            continue
        first['asset'].setdefault(row['asset'], index)
        for entry in (*row['before_entries'], *row['after_entries']):
            first['kind'].setdefault(entry['kind'], index)
            if entry['counterparty'] is not None:
                first['counterparty'].setdefault(entry['counterparty'], index)
    return first


def compare(
        before: Result,
        after: Result,
        tolerance: FVal = ZERO,
        baseline: Result | None = None,
) -> dict[str, Any]:
    """Compare every group even if totals agree, optionally tracking a previous discrepancy."""
    failures = [*before.failures, *after.failures]
    failures.extend(
        f'Incompatible accounting input: {key}'
        for key in before.incompatible_inputs(after)
    )
    if baseline is not None and (baseline.failures or baseline.incompatible_inputs(before)):
        failures.append('The previous history run is incomplete or used different inputs.')

    total = _amounts(before.total, after.total, tolerance)
    assets = {
        asset: _amounts(before.assets.get(asset, Pnl()), after.assets.get(asset, Pnl()), tolerance)
        for asset in sorted(before.assets.keys() | after.assets.keys())
    }
    different = total['exceeds_tolerance'] or any(a['exceeds_tolerance'] for a in assets.values())
    left, right = _groups(before.entries), _groups(after.entries)
    prior = {} if baseline is None else _groups(baseline.entries)
    original = set(before.details.get('changed_profit_groups', ()))
    adjusted = original.union(after.details.get('changed_profit_groups', ()))
    prior_adjusted = original if baseline is None else original.union(
        baseline.details.get('changed_profit_groups', ()),
    )
    groups = []
    one_sided: dict[str, list[GroupKey]] = {'before_only': [], 'after_only': []}
    for key in sorted(left.keys() | right.keys() | prior.keys()):
        old = left.get(key, [])
        if (key in left) != (key in right):
            one_sided['before_only' if old else 'after_only'].append(key)
        asset, location, group = key
        previous = None if baseline is None else _group_diff(
            old, prior.get(key, []), tolerance, group in prior_adjusted,
        )
        current = _group_diff(old, right.get(key, []), tolerance, group in adjusted, previous)
        if current is None:
            continue
        if current['exceeds_tolerance'] or current['events']:
            different = True
        row = {'asset': asset, 'location': location, 'group': group, **current}
        if baseline is not None:
            row['change'] = _change(previous, current)
            if previous is not None:
                row['previous_delta'] = previous['delta']
        groups.append(row)

    groups.sort(key=lambda g: (
        -max(Pnl.read(part['delta']).magnitude() for part in (g, *g['events'].values())),
        g['timestamp_ms'],
    ))
    coverage = _coverage(before, after)
    gaps = bool(coverage['before'] or coverage['after'])
    return {
        'tolerance': str(tolerance),
        'different': different,
        'coverage': coverage,
        'failures': failures,
        'exit_code': 2 if failures else 1 if different else 2 if gaps else 0,
        'total': total,
        'assets': assets,
        'groups': groups,
        'first_difference_index': _first_differences(groups),
        'one_sided_groups': one_sided,
    }
