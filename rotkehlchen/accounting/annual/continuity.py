"""Reconcile source evidence across frozen annual journals."""
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.db.utils import get_query_chunks

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler


_SOURCE_FIELDS: Final = (
    'timestamp', 'source', 'destination', 'native_asset', 'amount', 'notes',
    'original_category', 'original_treatment', 'wrapped_asset', 'wrapped_amount', 'matched_ref',
)


def recognized_sources(report: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Include both sides of collapsed pairs. Each in-transit posting owns only its own side."""
    for row in report['journal']:
        if row['treatment'] in ('opening', 'exclude') or not row.get('group'):
            continue
        ref = row['ref']
        if ref.startswith('kusama:') and row['group'].startswith('ksm'):
            yield ref, ref
            continue

        if 'source_ids' in row:
            for identifier in row['source_ids']:
                yield str(identifier), ref
            continue

        # Older frozen revisions store their native identifiers only in the references.
        refs = [ref]
        if row.get('matched_ref') and all(
            not bucket or bucket['location'] != ASSET_MOVEMENT_TRANSIT_LOCATION
            for bucket in (row['source'], row['destination'])
        ):
            refs.append(row['matched_ref'])

        for reference in refs:
            # Native references end in sequence:database ID, optionally followed by
            # a derived fee or reward suffix. Group identifiers may contain colons.
            source = reference if reference[-1:].isdigit() else reference.rsplit(':', 1)[0]
            if len(parts := source.rsplit(':', 2)) == 3 and parts[-1].isdigit():
                yield parts[-1], ref


def check_decisions(before: dict[str, Any], after: dict[str, Any]) -> None:
    """A copied decision needs a new justification if its underlying event changed."""
    decisions = {row['ref']: row for row in before['journal'] if row.get('reason')}
    for row in after['journal']:
        if (
            not row.get('reason') or (old := decisions.get(row['ref'])) is None or
            old['reason'] != row['reason'] or old['treatment'] != row['treatment']
        ):
            continue
        if old.get('stale_decision') or any(
            old.get(field) != row.get(field) for field in _SOURCE_FIELDS
        ):
            row['stale_decision'] = True
            after['issues'].append({
                'ref': row['ref'],
                'blocking': True,
                'message': 'Source event changed. Remove the previous decision or review the '
                'event and provide a new reason before approval.',
            })


def check_earlier_postings(
        database: DBHandler,
        before: dict[str, Any],
        after: dict[str, Any],
        recognized: set[str],
        start: int,
) -> None:
    """A posting moved into an already closed year can otherwise disappear from both."""
    missing = {
        int(key) for key, _ in recognized_sources(before)
        if key.isdigit() and key not in recognized
    }
    missing.update(
        key for key in before.get('unreconciled_ids', ()) if str(key) not in recognized
    )
    if not missing:
        return
    missing.difference_update(
        identifier for row in after['journal'] for identifier in row.get('source_ids', ())
    )
    if not missing:
        return

    with database.conn.read_ctx() as cursor:
        for ids, placeholders in get_query_chunks(sorted(missing)):
            for identifier, in cursor.execute(
                f'SELECT identifier FROM history_events WHERE identifier IN ({placeholders}) '
                'AND timestamp < ?',
                (*ids, start * 1000),
            ):
                after.setdefault('unreconciled_ids', []).append(identifier)
                after['issues'].append({
                    'ref': 'opening', 'blocking': True,
                    'message': f'Event {identifier} moved before this year. Recalculate the '
                    'earlier close or reconcile the opening balances.',
                })
