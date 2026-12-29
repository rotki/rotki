"""Reconcile source evidence across frozen annual journals."""
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.accounting.annual import engine
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal

from .kusama import kusama_group_key
from .quantities import adjust_units

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler


_SOURCE_FIELDS: Final = (
    'timestamp', 'source', 'destination', 'native_asset', 'amount', 'notes',
    'original_category', 'original_treatment', 'wrapped_asset', 'wrapped_amount', 'matched_ref',
    'source_keys', 'source_details',
)


@dataclass(frozen=True)
class InvoiceAllocation:
    ref: str
    invoice: str
    date: str
    currency: str
    amount: FVal
    booked: FVal
    allocated: FVal | None


def _allocations(report: dict[str, Any]) -> Iterator[InvoiceAllocation]:
    """Only incoming settlements consume receivables. An outgoing fee is a separate posting."""
    if not report['settlements']:
        return
    receipts = {row['ref'] for row in report['journal'] if row['source'] is None}
    for entry in report['settlements']:
        yield InvoiceAllocation(
            entry['ref'], entry['invoice'], entry['date'], entry['currency'].upper(),
            FVal(entry['amount']), FVal(entry['booked_eur']),
            FVal(entry.get('allocated_eur', entry['booked_eur']))
            if entry['ref'] in receipts else None,
        )


def invoice_conflicts(report: dict[str, Any], checks: list[HistoryCheck]) -> Iterator[str]:
    """Require one consistent invoice total and cap allocations across the entire series."""
    if not report['settlements']:
        return
    invoices: dict[str, InvoiceAllocation] = {}
    totals: dict[str, FVal] = {}
    for year in checks:
        for prior in year.allocations:
            invoices[prior.invoice] = prior
            if prior.allocated is not None:
                totals[prior.invoice] = adjust_units(
                    totals.get(prior.invoice, ZERO), prior.allocated,
                )
    for entry in _allocations(report):
        key = entry.invoice
        original = invoices.setdefault(key, entry)
        if entry.allocated is not None:
            totals[key] = adjust_units(totals.get(key, ZERO), entry.allocated)
        if (
            (entry.date, entry.currency, entry.amount, entry.booked) !=
            (original.date, original.currency, original.amount, original.booked) or
            (entry.allocated is not None and (
                entry.allocated <= ZERO or totals[key] > entry.booked
            ))
        ):
            yield entry.ref


@dataclass(frozen=True)
class HistoryCheck:
    """Keep only the evidence needed to verify each year after releasing its journal."""

    year: int
    digest: str
    protocols: frozenset[str]
    payments: bool
    version: int
    opening_assets: frozenset[str]
    allocations: tuple[InvoiceAllocation, ...]

    @classmethod
    def from_revision(cls, detail: dict[str, Any]) -> HistoryCheck:
        inputs, report = detail['inputs'], detail['report']
        return cls(
            detail['year'], report['history_digest'],
            frozenset(inputs.get('principal_protocols', ())), bool(inputs.get('payments')),
            report.get('history_version', 1), frozenset(report.get('opening_assets', ())),
            tuple(_allocations(report)),
        )

    def current_digest(self, database: DBHandler, *, reconcile: bool = False) -> str:
        return engine.history_digest(
            database=database, year=self.year, principal_protocols=self.protocols,
            include_payments=self.payments,
            version=engine.HISTORY_VERSION if reconcile else self.version,
        )

    def reconciled(self, digest: str) -> HistoryCheck:
        """A replacement opening supersedes prior opening inventory, retaining source checks."""
        return replace(
            self, digest=digest, version=engine.HISTORY_VERSION, opening_assets=frozenset(),
        )


def recognized_sources(
        report: dict[str, Any],
        inputs: dict[str, Any],
) -> Iterator[tuple[str, str]]:
    """Include both sides of collapsed pairs. Each in-transit posting owns only its own side."""
    # A block has a single timestamp. Even older revisions retain the confirmed index
    # in the import, including for grants whose journal records only the extrinsic hash.
    blocks = {
        f"kusama:{item['network']}:{item['kind']}:{item['reference']}": (
            f"ksm:block:{item['network']}:"
            f"{(item.get('extrinsic_index') or item['reference']).partition('-')[0]}"
        )
        for item in inputs.get('kusama', ())
    }
    for row in report['journal']:
        if row['treatment'] in ('opening', 'exclude') or not row.get('group'):
            continue
        ref = row['ref']
        if row.get('native_asset') == 'KSM' and row['group'].lower().startswith('ksm'):
            if (block := blocks.get(ref)) is not None:
                yield block, ref
            key = kusama_group_key(row['group'], ref)
            # Different effects of one extrinsic can coexist only within one UTC year.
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
    prior_invoices = {row['ref']: row for row in before['settlements']}
    invoices = {row['ref']: row for row in after['settlements']}
    decisions = {
        row['ref']: row for row in before['journal']
        if row.get('reason') or row['ref'] in prior_invoices
    }
    for row in after['journal']:
        ref = row['ref']
        if (
            row.get('stale_decision') or ref in confirmed or
            (old := decisions.get(ref)) is None
        ):
            continue
        if not old.get('stale_decision') and all(
            old.get(field) == row.get(field) for field in _SOURCE_FIELDS
        ):
            continue

        invoice, prior = invoices.get(ref), prior_invoices.get(ref)
        if invoice and prior and invoice['invoice'] == prior['invoice']:
            if (reason := invoice.get('review_reason')) and reason != prior.get('review_reason'):
                continue
            message = 'Remove the invoice or provide a new invoice review reason.'
        elif (
            row.get('reason') and old.get('reason') == row['reason'] and
            old['treatment'] == row['treatment']
        ):
            message = 'Remove the previous decision or review the event and provide a new reason.'
        else:
            continue
        row['stale_decision'] = True
        after['issues'].append({
            'ref': ref, 'blocking': True, 'message': f'Source event changed. {message}',
        })
