"""Local, detailed comparisons and a separate summary for developer PR descriptions."""
import json
from collections import Counter
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from tools.pnl_diff.snapshot import write_json

if TYPE_CHECKING:
    from pathlib import Path


def _display(value: str) -> str:
    return value if len(value) <= 16 else format(Decimal(value), '.10g')


def _line(label: str, amounts: dict[str, Any]) -> str:
    mark = '*' if amounts['exceeds_tolerance'] or amounts.get('events') else ' '
    details = '  '.join(
        f"{field} {_display(amounts['before'][field])} -> {_display(amounts['after'][field])} "
        f"(delta {_display(amounts['delta'][field])})"
        for field in ('total', 'taxable', 'taxfree')
    )
    return f'{mark} {label}\n    {details}'


def _group_label(group: dict[str, Any]) -> str:
    entries = group['after_entries'] or group['before_entries']
    label = f"{group['asset']} {group['location']} {group['group']}"
    if entries:
        label += f" {entries[0]['kind']}"
        if entries[0]['counterparty']:
            label += f" {entries[0]['counterparty']}"
    if 'change' in group:
        label += f" ({group['change'].replace('_', ' ')})"
    if 'previous_delta' in group and group['change'] in ('now_matches', 'changed'):
        label += f" [previous delta {_display(group['previous_delta']['total'])}]"
    if group['presence'] != 'both':
        label += f" [{group['presence']}]"
    if any(group['unpriced']):
        label += f" [unpriced {group['unpriced'][0]} -> {group['unpriced'][1]}]"
    if group['events']:
        label += f" [{len(group['events'])} event differences]"
    return json.dumps(label, ensure_ascii=False)


def _counts(counts: dict[str, int]) -> str:
    parts = [f"{key.replace('_', ' ')}={n}" for key, n in counts.items()]
    return ', '.join(parts) or 'none detected'


def publish(
        output: Path,
        name: str,
        diff: dict[str, Any],
        limit: int,
) -> str:
    write_json(output / f'{name}.json', diff)
    before, after = name.split('_vs_')
    groups = diff['groups']
    print(f"\n{before} -> {after} (absolute tolerance {diff['tolerance']})")
    print(_line('Portfolio', diff['total']))
    for asset, amounts in diff['assets'].items():
        if amounts['exceeds_tolerance']:
            print(_line(json.dumps(asset), amounts))
    print(f'Groups for review: {len(groups)}')
    for number, group in enumerate(groups[:limit], 1):
        print(_line(f'#{number} {_group_label(group)}', group))

    coverage = diff['coverage']
    for side, label in (('before', before), ('after', after)):
        print(f'Coverage gaps ({label}): {_counts(coverage[side])}')
    if before != 'legacy':
        for key in (
            'issues', 'price_misses', 'lp_gaps', 'provisional_disposals',
            'ambiguous_provisional_disposals',
        ):
            if changeset := coverage.get(key):
                print(
                    f"{key.replace('_', ' ')} changed. "
                    f"{len(changeset['after_only'])} new, "
                    f"{len(changeset['before_only'])} removed.",
                )
    for failure in diff['failures']:
        print(f'Inconclusive: {failure}')

    status = 'inconclusive' if diff['failures'] else (
        'different' if diff['different'] else 'within tolerance'
    )
    changes = Counter(row['change'] for row in groups if 'change' in row)
    noun = 'group' if len(groups) == 1 else 'groups'
    summary = f'- {before} -> {after} was {status} with {len(groups)} {noun} for review.'
    if changes:
        summary += ' ' + ', '.join(
            f"{n} {k.replace('_', ' ')}" for k, n in sorted(changes.items())
        ) + '.'
    for side, label in (('before', before), ('after', after)):
        if coverage[side]:
            summary += f' The {label} run flagged {_counts(coverage[side])}.'
    if not coverage['before'] and not coverage['after']:
        summary += ' No coverage gaps detected.'
    if before != 'legacy' and (skipped := coverage.get('lp_skipped')):
        label = before if skipped == 'before' else after
        note = f'The {label} run skipped LP profit processing. LP gaps cannot be compared.'
        print(note)
        summary += f' {note}'
    return summary
