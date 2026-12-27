"""Reconcile source evidence across frozen annual journals."""
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.accounting.annual import engine
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION

from .kusama import kusama_group_key

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler


_SOURCE_FIELDS: Final = (
    'timestamp', 'source', 'destination', 'native_asset', 'amount', 'notes',
    'original_category', 'original_treatment', 'wrapped_asset', 'wrapped_amount', 'matched_ref',
    'source_keys',
)


@dataclass(frozen=True)
class HistoryCheck:
    """Keep only the evidence needed to verify each year after releasing its journal."""

    year: int
    digest: str
    protocols: frozenset[str]
    payments: bool
    legacy: bool
    opening_assets: frozenset[str]

    @classmethod
    def from_revision(cls, detail: dict[str, Any]) -> HistoryCheck:
        inputs, report = detail['inputs'], detail['report']
        return cls(
            detail['year'], report['history_digest'],
            frozenset(inputs.get('principal_protocols', ())), bool(inputs.get('payments')),
            report.get('history_version', 1) == 1, frozenset(report.get('opening_assets', ())),
        )

    def matches(self, database: DBHandler) -> bool:
        return self.digest == engine.history_digest(
            database=database, year=self.year, principal_protocols=self.protocols,
            include_payments=self.payments, legacy=self.legacy,
        )


def recognized_sources(report: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Include both sides of collapsed pairs. Each in-transit posting owns only its own side."""
    for row in report['journal']:
        if row['treatment'] in ('opening', 'exclude') or not row.get('group'):
            continue
        ref = row['ref']
        if row.get('native_asset') == 'KSM' and row['group'].lower().startswith('ksm'):
            key = kusama_group_key(row['group'], ref)
            if key.startswith('ksm0x'):
                # The network fee and the transfer can share an extrinsic.
                if row.get('original_category') == 'fee':
                    key += ':fee'
                else:
                    key += ':out' if row['source'] else ':in'
            yield key, ref
            if ref.startswith('kusama:') and 'source_ids' not in row:
                continue  # Imported entries have no native database ID.

        for key in row.get('source_keys', ()):
            yield key, ref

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


def check_decisions(
        before: dict[str, Any],
        after: dict[str, Any],
        confirmed: set[str],
) -> None:
    """A copied decision needs a new justification if its underlying event changed."""
    decisions = {row['ref']: row for row in before['journal'] if row.get('reason')}
    for row in after['journal']:
        if (
            row.get('stale_decision') or row['ref'] in confirmed or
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
