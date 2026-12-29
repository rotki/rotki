"""Persist annual closes independently of live history and its derived accounting data."""
import json
import re
import zlib
from base64 import b64decode, b64encode
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from decimal import DecimalException
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from weakref import WeakKeyDictionary

from rotkehlchen.accounting.annual import engine
from rotkehlchen.accounting.annual.continuity import (
    HistoryCheck,
    check_decisions,
    invoice_conflicts,
    recognized_sources,
)
from rotkehlchen.accounting.annual.quantities import adjust_units, net_pnl, sum_units
from rotkehlchen.accounting.annual.reconciliation import compare_revisions
from rotkehlchen.accounting.annual.types import ANNUAL_CLOSE_DISABLED
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.errors.misc import InputError, NotFoundError
from rotkehlchen.fval import FVal
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBConnection, DBCursor

_SUMMARY_FIELDS: Final = (
    'identifier', 'year', 'parent_id', 'approved', 'created_at', 'policy', 'issue_count',
    'total_pnl',
)
_SUMMARY_COLUMNS: Final = ', '.join(_SUMMARY_FIELDS)
_DETAIL_COLUMNS: Final = f'{_SUMMARY_COLUMNS}, inputs_json, report_json'
_CHECKSUM_KEY: Final = '_snapshot_checksum'
_CHECKSUM_FIELD: Final = f',"{_CHECKSUM_KEY}":'
# FVal stores 78 significant digits. Allow the last few to round when multiplying
# a recurring unit cost back by its quantity, without an absolute allowance for dust.
_RELATIVE_TOLERANCE: Final = FVal('1e-70')
# Opening.reconcile accepts CSV unit rates within this EUR gap of the exact carry.
_OPENING_COST_TOLERANCE: Final = FVal('1e-18')
type _PositionKey = tuple[str, str, str, str, str]  # pool, location, address, protocol, asset
type _Balances = dict[str, tuple[FVal, FVal]]  # pool -> (quantity, cost before valuation)
type _ReceiptKey = tuple[str, str, str, str]  # location, address, protocol, underlying


class AnnualCloseConflict(Exception):
    """A revision cannot be approved or used as an opening in its current state."""


def _summary(row: tuple[Any, ...]) -> dict[str, Any]:
    result = dict(zip(_SUMMARY_FIELDS, row, strict=True))
    result['approved'] = bool(result['approved'])
    return result


def list_revisions(database: DBHandler) -> list[dict[str, Any]]:
    """List revisions newest first without loading the opening CSVs and event journals."""
    with database.conn.read_ctx() as cursor:
        return [_summary(row) for row in cursor.execute(
            f'SELECT {_SUMMARY_COLUMNS} FROM annual_close_revisions ORDER BY identifier DESC',
        )]


def _report_amount(row: dict[str, Any], key: str) -> FVal:
    if (
            not isinstance(row, dict) or
            not isinstance(value := row.get(key), str) or
            not (amount := FVal(value)).num.is_finite()
    ):
        raise AnnualCloseConflict(f'Annual close report has an invalid {key} amount')
    return amount


def _check_report(report: dict[str, Any]) -> None:
    """Reconcile the frozen totals without consulting live history or prices."""
    if (
            not isinstance(report, dict) or
            report.get('error') or report.get('errors') or
            not isinstance(report.get('history_digest'), str) or not report['history_digest'] or
            not all(isinstance(report.get(key), list) for key in (
                'pools', 'positions', 'journal', 'issues', 'categories', 'settlements',
            )) or
            any(
                not isinstance(issue, dict) or
                not isinstance(issue.get('ref'), str) or
                not isinstance(issue.get('message'), str) or
                not isinstance(issue.get('blocking'), bool)
                for issue in report['issues']
            )
    ):
        raise AnnualCloseConflict('Annual close calculation failed or the report is incomplete')

    try:
        event_pnl = _report_amount(report, 'event_pnl')
        loss = _report_amount(report, 'loss')
        reversal = _report_amount(report, 'reversal')
        if (
                loss < ZERO or reversal < ZERO or
                net_pnl(event_pnl, loss, reversal) != _report_amount(report, 'total_pnl') or
                event_pnl != sum_units(_report_amount(r, 'pnl') for r in report['categories']) or
                loss != sum_units(_report_amount(r, 'loss') for r in report['pools']) or
                reversal != sum_units(_report_amount(r, 'reversal') for r in report['pools'])
        ):
            raise AnnualCloseConflict('Annual close report totals do not reconcile')
    except (ValueError, DecimalException) as e:
        raise AnnualCloseConflict('Annual close report contains invalid amounts') from e


def _validate_unicode(value: Any) -> None:
    """Escaped lone surrogates survive JSON decoding but cannot be written to UTF-8 exports."""
    if isinstance(value, str):
        if not value.isascii():
            try:
                value.encode()
            except UnicodeEncodeError:
                raise InputError('Annual close inputs must contain valid Unicode text') from None
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_unicode(key)
            _validate_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _validate_unicode(item)


def _checksum_suffix(
        summary: dict[str, Any],
        inputs_json: str,
        report_prefix: str,
) -> str:
    """Append a private final member to a nonempty report object.

    Hash the exact inputs and report, including the original closing brace. Keeping the
    checksum last lets reads verify the stored bytes without re-encoding a large journal.
    """
    digest = sha256(f'{summary["identifier"]}:{summary["created_at"]}:'.encode())
    digest.update(inputs_json.encode())
    digest.update(b'\0')
    digest.update(report_prefix.encode())
    digest.update(b'}')
    return f'{_CHECKSUM_FIELD}"{digest.hexdigest()}"}}'


def _nonnegative(row: dict[str, Any], key: str) -> FVal:
    if (amount := _report_amount(row, key)) < ZERO:
        raise AnnualCloseConflict(f'Annual close report contains a negative {key}')
    return amount


def _matches(actual: FVal, expected: FVal) -> bool:
    return actual == expected or abs(actual - expected) <= expected * _RELATIVE_TOLERANCE


class _ReceiptChecks:
    """Rebuild share balances from the journal, independently of the live protocol settings."""

    def __init__(self, pool_custody: bool) -> None:
        self.balances: dict[_ReceiptKey, dict[str, FVal]] = {}
        self.adjusted: set[_ReceiptKey] = set()
        self.awaiting_debit: set[_ReceiptKey] = set()
        self.pool_custody = pool_custody

    def update_principal(self, key: _ReceiptKey, principal: FVal) -> None:
        """A separate correction may release principal before the final receipt debit."""
        if key not in self.balances:
            return
        if principal != ZERO:
            self.awaiting_debit.discard(key)
        elif any(v != ZERO for v in self.balances[key].values()):
            self.awaiting_debit.add(key)
        else:
            del self.balances[key]
            self.adjusted.discard(key)
            self.awaiting_debit.discard(key)

    def record(
            self,
            key: _ReceiptKey,
            asset: str,
            shares: FVal,
            outgoing: bool,
            first_deposit: bool,
    ) -> None:
        if key not in self.balances and not first_deposit:
            return  # Principal from an older opening with no recorded share count.
        amounts = self.balances.setdefault(key, {})
        if not self.pool_custody and asset not in amounts and amounts:
            raise AnnualCloseConflict('Annual close report has inconsistent receipt assets')
        amounts[asset] = adjust_units(amounts.get(asset, ZERO), shares, remove=outgoing)

    def adjust(self, entry: dict[str, Any], amount: FVal) -> None:
        source, destination = entry['source'], entry['destination']
        bucket = source or destination
        if (
                (source is None) == (destination is None) or
                bucket['protocol'] or entry.get('wrapped_asset') or
                not (asset := bucket['asset']) or
                asset != entry['native_asset'] or asset != entry['asset'] or
                not (protocol := entry.get('receipt_protocol')) or
                not (underlying := entry.get('receipt_underlying')) or
                (delta := _report_amount(entry, 'receipt_delta')) != (
                    amount if source is None else FVal(amount.num.copy_negate())
                )
        ):
            raise AnnualCloseConflict('Annual close report has an invalid receipt movement')
        key = (bucket['location'], bucket['location_label'] or '', protocol, underlying)
        if (
                asset not in (amounts := self.balances.get(key, {})) or
                (not self.pool_custody and len(amounts) > 1) or
                (remaining := adjust_units(amounts[asset], delta)) < ZERO
        ):
            raise AnnualCloseConflict('Annual close report has no matching receipt balance')
        amounts[asset] = remaining
        self.adjusted.add(key)
        if key in self.awaiting_debit:
            self.update_principal(key, ZERO)

    def check_position(self, key: _ReceiptKey, row: dict[str, Any]) -> None:
        # Mapped rebasing receipts have no independent share count to reconcile.
        if row.get('receipt_amount', '') == '' and key not in self.adjusted:
            return
        amounts = self.balances.pop(key, {})
        if (
                not row.get('receipt_amount') or
                (shares := _nonnegative(row, 'receipt_amount')) == ZERO or
                {k: v for k, v in amounts.items() if v != ZERO} != {row['receipt_asset']: shares}
        ):
            raise AnnualCloseConflict('Annual close report receipt quantities do not reconcile')
        self.adjusted.discard(key)


def _check_movement(
        entry: dict[str, Any],
        pool_custody: bool,
        positions: defaultdict[_PositionKey, FVal],
        balances: _Balances,
        receipts: _ReceiptChecks,
) -> None:
    """Check the journal's running inventory using only the recorded movements and prices."""
    pool, source, destination = entry['asset'], entry['source'], entry['destination']
    if (
            not isinstance(pool, str) or not pool or
            (source is None and destination is None) or
            ((amount := _nonnegative(entry, 'amount')) == ZERO and not (
                entry['treatment'] == 'exclude' and
                entry.get('original_category') == 'validator consolidation' and
                entry.get('original_treatment') == 'transfer' and entry.get('reason') and
                source is not None and destination is not None
            ))
    ):
        raise AnnualCloseConflict('Annual close report has an invalid journal movement')

    price = _nonnegative(entry, 'price') if entry['price'] is not None else None
    shares = (
        _nonnegative(entry, 'wrapped_amount') if entry.get('wrapped_amount') is not None else None
    )
    basis = _nonnegative(entry, 'basis')
    proceeds = _nonnegative(entry, 'proceeds')
    balance, cost = _nonnegative(entry, 'balance'), _nonnegative(entry, 'cost')
    held, previous_cost = balances.get(pool, (ZERO, ZERO))
    if (treatment := entry['treatment']) in ('exclude', 'receipt_units'):
        if (
                (balance, cost) != (held, previous_cost) or
                basis != ZERO or proceeds != ZERO or _report_amount(entry, 'pnl') != ZERO
        ):
            raise AnnualCloseConflict(
                'An excluded or receipt-only entry changed annual close balances or PnL',
            )
        if treatment == 'receipt_units':
            receipts.adjust(entry, amount)
        return

    for bucket, outgoing in ((source, True), (destination, False)):
        if bucket is None:
            continue
        key = (
            pool, bucket['location'], bucket['location_label'] or '', bucket['protocol'] or '',
            pool if pool_custody else bucket['asset'],
        )
        positions[key] = adjust_units(positions[key], amount, remove=outgoing)
        if positions[key] < ZERO:
            raise AnnualCloseConflict('Annual close report has a negative journal position')
        if shares is not None and not entry.get('mapped_receipt') and (
                (not outgoing and treatment in ('opening', 'principal_in')) or
                (outgoing and treatment == 'principal_out')
        ):
            receipts.record(
                key=key[1:],
                asset=entry['wrapped_asset'],
                shares=shares,
                outgoing=outgoing,
                first_deposit=not outgoing and positions[key] == amount,
            )
        if bucket['protocol']:
            receipts.update_principal(key[1:], positions[key])
        if positions[key] == ZERO:
            del positions[key]

    if source is None:
        valid = (
            price is not None and _matches(balance, held + amount) and (
                _matches(cost, estimated := previous_cost + amount * price) or (
                    treatment == 'opening' and
                    abs(cost - estimated) <= _OPENING_COST_TOLERANCE
                )
            )
        )
    elif destination is None:
        # Add back the removed basis to avoid cancellation when the last unit is sold.
        valid = (
            _matches(balance + amount, held) and _matches(cost + basis, previous_cost) and
            _matches(basis * held, previous_cost * amount)
        )
    else:  # Transfers change custody only.
        valid = (balance, cost) == (held, previous_cost)

    if not valid or (balance == ZERO and cost != ZERO):
        raise AnnualCloseConflict('Annual close report journal balances do not reconcile')
    balances[pool] = balance, cost


def _check_inventory(
        report: dict[str, Any],
        policy: str,
        positions: dict[_PositionKey, FVal],
        balances: _Balances,
        receipts: _ReceiptChecks,
) -> None:
    """Tie closing custody and carrying values back to the final entry of each pool."""
    quantities: defaultdict[str, FVal] = defaultdict(FVal)
    for row in report['positions']:
        key = (pool := row['pool'], row['location'], row['address'], row['protocol'], row['asset'])
        receipts.check_position(key[1:], row)
        if (
                not all(isinstance(value, str) for value in key) or
                positions.pop(key, None) != (amount := _nonnegative(row, 'amount'))
        ):
            raise AnnualCloseConflict('Annual close report positions do not match the journal')
        quantities[pool] = adjust_units(quantities[pool], amount)

    if any(v != ZERO for key in receipts.adjusted for v in receipts.balances[key].values()):
        raise AnnualCloseConflict('Annual close report has unassigned receipt units')

    opening_losses = {
        row['asset']: _nonnegative(row, 'amount') * (
            _nonnegative(row, 'original_avg_cost') - _nonnegative(row, 'avg_cost')
        ) for row in report.get('opening_costs', ()) if row['depreciated'] is True
    }
    for row in report['pools']:
        pool = row['asset']
        amount, cost = _nonnegative(row, 'amount'), _nonnegative(row, 'cost')
        carry, outstanding = _nonnegative(row, 'carry'), _nonnegative(row, 'outstanding')
        average = _nonnegative(row, 'avg_cost')
        original = _nonnegative(row, 'original_avg_cost')
        loss, reversal = _nonnegative(row, 'loss'), _nonnegative(row, 'reversal')
        price = _nonnegative(row, 'price') if row['price'] is not None else None
        # Disposals can release a prior loss. Neither new purchases nor a change in average
        # can increase it. Each of the two opening unit rates can round independently.
        if (prior_loss := outstanding - loss + reversal) > ZERO and (
                pool not in opening_losses or (
                    prior_loss - opening_losses[pool] > 2 * _OPENING_COST_TOLERANCE and
                    not _matches(prior_loss, opening_losses[pool])
                )
        ):
            raise AnnualCloseConflict('Annual close report exceeds the opening loss')
        if (
                balances.pop(pool, None) != (amount, cost) or
                quantities.pop(pool, ZERO) != amount or
                row.get('recovery_issue') or
                (policy == 'cost' and (loss != ZERO or reversal != ZERO)) or
                (policy != 'cost' and amount > ZERO and price is None) or
                (policy == 'annual_reset' and outstanding != loss) or
                (loss > ZERO and (price is None or not _matches(loss, cost - amount * price))) or
                (loss > ZERO and reversal > ZERO) or outstanding < loss or
                carry != (cost if loss == reversal == ZERO else cost - loss + reversal) or
                row['depreciated'] is not (outstanding > ZERO) or
                (amount == ZERO and (average != ZERO or original != ZERO)) or
                not _matches(average * amount, carry) or
                not _matches(original * amount, carry + outstanding)
        ):
            raise AnnualCloseConflict('Annual close report pool totals do not reconcile')
    if positions or balances or quantities:
        raise AnnualCloseConflict('Annual close report has missing positions or pools')


def _check_journal(report: dict[str, Any], policy: str, year: int) -> None:
    """Only approval and parent selection need to reconcile the whole frozen journal."""
    if any(issue['blocking'] for issue in report['issues']):
        raise AnnualCloseConflict('Resolve blocking issues and calculate a new annual close')
    if not isinstance(pool_custody := report.get('pool_custody'), bool):
        raise AnnualCloseConflict('Annual close report is missing its custody policy')

    totals: defaultdict[str, FVal] = defaultdict(FVal)
    balances: _Balances = {}
    receipts = _ReceiptChecks(pool_custody)
    positions: defaultdict[_PositionKey, FVal] = defaultdict(FVal)
    refs: set[str] = set()
    start = previous_ts = int(datetime(year, 1, 1, tzinfo=UTC).timestamp())
    end = int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp())
    try:
        for entry in report['journal']:
            if not isinstance(entry, dict) or not isinstance(key := entry.get('category'), str):
                raise AnnualCloseConflict('Annual close report has an invalid journal category')
            if not isinstance(ref := entry.get('ref'), str) or not ref.strip() or ref in refs:
                raise AnnualCloseConflict(
                    'Annual close report has an empty or duplicate journal reference',
                )
            refs.add(ref)
            if (
                    type(timestamp := entry.get('timestamp')) is not int or
                    not previous_ts <= timestamp < end or
                    (entry['treatment'] == 'opening' and timestamp != start)
            ):
                raise AnnualCloseConflict('Annual close report has an invalid journal timestamp')
            previous_ts = timestamp
            totals[key] = adjust_units(totals[key], _report_amount(entry, 'pnl'))
            _check_movement(entry, pool_custody, positions, balances, receipts)

        _check_inventory(report, policy, positions, balances, receipts)
        for row in report['categories']:
            if (
                    not isinstance(key := row.get('category'), str) or
                    totals.pop(key, None) != _report_amount(row, 'pnl')
            ):
                raise AnnualCloseConflict('Annual close report journal does not reconcile')
    except (KeyError, TypeError, ValueError, DecimalException) as e:
        raise AnnualCloseConflict('Annual close report has invalid journal or pool data') from e
    if totals:
        raise AnnualCloseConflict('Annual close report is missing journal categories')


def _encode_report(report: dict[str, Any]) -> str:
    """Compress large journals before taking the writer. Small revisions retain plain JSON."""
    if len(report['journal']) >= 256:
        data = json.dumps(report['journal'], separators=(',', ':'), allow_nan=False)
        report = {**report, 'journal': {
            'zlib': b64encode(zlib.compress(data.encode(), level=1)).decode('ascii'),
        }}
    return json.dumps(report, separators=(',', ':'), allow_nan=False).removesuffix('}')


def _verify_seal(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """Keep the verified metadata and checksum without retaining every ancestor's journal."""
    inputs_json, report_json = row[-2:]
    if not isinstance(inputs_json, str) or not isinstance(report_json, str):
        raise AnnualCloseConflict('Cannot verify the saved annual close report')
    prefix, field, suffix = report_json.rpartition(_CHECKSUM_FIELD)
    if not field or field + suffix != _checksum_suffix(_summary(row[:-2]), inputs_json, prefix):
        raise AnnualCloseConflict(
            'Annual close report or inputs changed since calculation. Recalculate the close.',
        )
    return (*row[:-2], suffix)


def _decode_revision(
        row: tuple[Any, ...],
        *,
        check_journal: bool = False,
        seals: dict[int, tuple[Any, ...]] | None = None,
) -> dict[str, Any]:
    summary = _summary(row[:-2])
    inputs_json, report_json = row[-2:]
    try:
        inputs = json.loads(inputs_json)
    except (ValueError, TypeError, RecursionError) as e:
        raise AnnualCloseConflict('Cannot read the saved annual close inputs') from e
    seal = None
    try:
        report = json.loads(report_json)
        if isinstance(report, dict) and isinstance(journal := report.get('journal'), dict):
            seal = _verify_seal(row)
            compressed = b64decode(journal['zlib'], validate=True)
            report['journal'] = json.loads(zlib.decompress(compressed))
    except (KeyError, ValueError, TypeError, RecursionError, zlib.error) as e:
        raise AnnualCloseConflict('Cannot read the saved annual close report') from e
    _check_report(report)
    report.pop(_CHECKSUM_KEY, None)
    if (
            not isinstance(inputs, dict) or
            type(summary['year']) is not int or
            inputs.get('year') != summary['year'] or
            inputs.get('parent_id') != summary['parent_id'] or
            inputs.get('policy', 'cost') != summary['policy'] or
            report['total_pnl'] != summary['total_pnl'] or
            len(report['issues']) != summary['issue_count']
    ):
        raise AnnualCloseConflict('Annual close report differs from the saved summary')

    if check_journal:
        if report.get('pool_custody') is not inputs.get('pool_custody', False):
            raise AnnualCloseConflict(
                'Annual close report differs from the selected custody policy',
            )
        _check_journal(report, summary['policy'], summary['year'])

    if seal is None:
        seal = _verify_seal(row)
    if seals is not None:
        seals[summary['identifier']] = seal
    return summary | {'inputs': inputs, 'report': report}


def _revision_row(cursor: DBCursor, identifier: int) -> tuple[Any, ...]:
    if (row := cursor.execute(
            f'SELECT {_DETAIL_COLUMNS} FROM annual_close_revisions WHERE identifier=?',
            (identifier,),
    ).fetchone()) is None:
        raise NotFoundError(f'Annual close revision {identifier} not found')
    return row


def get_revision(database: DBHandler, identifier: int) -> dict[str, Any]:
    with database.conn.read_ctx() as cursor:
        row = _revision_row(cursor, identifier)
    return _decode_revision(row)


def _latest_approved_id(cursor: DBCursor, year: int) -> int | None:
    return cursor.execute(
        'SELECT MAX(identifier) FROM annual_close_revisions WHERE approved=1 AND year=?',
        (year,),
    ).fetchone()[0]


def _parent_chain(cursor: DBCursor, year: int, parent_id: int | None) -> list[int]:
    """Follow approved openings until the first independent close, including indirect parents."""
    if parent_id is None:
        return []

    latest = {
        closed_year: (identifier, previous)
        for closed_year, identifier, previous in cursor.execute(
            'SELECT year, identifier, parent_id FROM annual_close_revisions '
            'WHERE approved=1 AND year<? ORDER BY identifier ASC',
            (year,),
        )
    }
    chain = []
    while parent_id is not None:
        year -= 1
        if (parent := latest.get(year)) is None or parent[0] != parent_id:
            raise AnnualCloseConflict(
                f'The selected parent is stale. Recalculate from the latest approved close '
                f'for {year} before continuing.',
            )
        chain.append(parent_id)
        parent_id = parent[1]
    return chain


def _restore_history_checks(report: dict[str, Any], checks: list[HistoryCheck]) -> None:
    if (digests := report.get('reconciled_history')) is not None:
        if len(digests) != len(checks):
            raise AnnualCloseConflict('Incomplete history for the adjusted opening.')
        checks[:] = [
            check.reconciled(digest) for check, digest in zip(checks, digests, strict=True)
        ]


class _Ancestors(NamedTuple):
    """Only sealed, approved revisions older than the next immediate opening."""

    seals: tuple[tuple[int, tuple[Any, ...]], ...] = ()
    checks: tuple[HistoryCheck, ...] = ()
    sources: frozenset[str] = frozenset()


class _VerifiedChain(NamedTuple):
    state: tuple[int, int]
    verified: frozenset[HistoryCheck]
    ancestors: _Ancestors


def _read_parent(
        cursor: DBCursor,
        year: int,
        parent_id: int,
        seals: dict[int, tuple[Any, ...]],
        recognized: set[str],
        checks: list[HistoryCheck],
        cached: _VerifiedChain | None,
) -> dict[str, Any]:
    """Always reconcile the immediate parent. Reuse an unchanged approved prefix."""
    chain = _parent_chain(cursor, year, parent_id)
    if cached is not None and tuple(reversed(chain[1:])) == tuple(
        identifier for identifier, _ in cached.ancestors.seals
    ):
        seals.update(cached.ancestors.seals)
        checks.extend(cached.ancestors.checks)
        recognized.update(cached.ancestors.sources)
        chain = [parent_id]

    for ancestor in reversed(chain):
        detail = _decode_revision(
            _revision_row(cursor, ancestor), check_journal=ancestor == parent_id, seals=seals,
        )
        _restore_history_checks(detail['report'], checks)
        checks.append(HistoryCheck.from_revision(detail))
        recognized.update(
            key for key, _ in recognized_sources(detail['report'], detail['inputs'])
        )
        if ancestor == parent_id:
            return detail['report']
    raise AnnualCloseConflict('Missing approved opening')


def _writer_state(connection: DBConnection) -> tuple[int, int]:
    """Track local writes and commits by other connections, always on the same writer.

    SQLite's data_version is only comparable on one connection. A pooled reader may
    be different on each checkout, and total_changes misses other connections entirely.
    """
    with connection.cursor() as cursor:
        return connection.total_changes, cursor.execute('PRAGMA data_version').fetchone()[0]


# Keep one verified chain per open writer. Any unrelated row change, including a trigger
# or a rolled-back edit, or a commit on another connection makes this a cache miss.
_verified_chains: WeakKeyDictionary[DBConnection, _VerifiedChain] = WeakKeyDictionary()
_chain_lock: Final = Lock()


def _verified_chain(
        connection: DBConnection,
        state: tuple[int, int],
) -> _VerifiedChain | None:
    with _chain_lock:
        cached = _verified_chains.get(connection)
    if cached is None or cached.state != state or connection.transaction_lock.locked():
        return None
    return cached


def _remember_chain(
        connection: DBConnection,
        state: tuple[int, int],
        checks: frozenset[HistoryCheck],
        revision_rows: int,
        ancestors: _Ancestors,
) -> None:
    # user_write also writes last_write_ts. Never advance past any other write.
    expected = (state[0] + revision_rows + 1, state[1])
    if (
        checks and not connection.transaction_lock.locked() and
        _writer_state(connection) == expected
    ):
        with _chain_lock:
            _verified_chains[connection] = _VerifiedChain(expected, checks, ancestors)


def _recheck_parents(
        cursor: DBCursor,
        year: int,
        parent_id: int | None,
        seals: dict[int, tuple[Any, ...]],
        changes: tuple[int, int],
) -> None:
    """Recheck freshness under the writer. Only reread journal bytes after a competing write."""
    if set(_parent_chain(cursor, year, parent_id)) != seals.keys():
        raise AnnualCloseConflict('Annual close ancestry changed. Recalculate the close.')
    if seals and _writer_state(cursor.connection) != changes:
        for identifier, seal in seals.items():
            if _verify_seal(_revision_row(cursor, identifier)) != seal:
                raise AnnualCloseConflict('Annual close parent changed. Recalculate the close.')


@contextmanager
def _revision_write(database: DBHandler, access: object) -> Generator[DBCursor]:
    """A disable during calculation or verification invalidates even a later re-enabled close."""
    with database.user_write() as cursor:
        if (
                not database.get_setting(cursor, 'annual_close_enabled') or
                access is not database.annual_close_access
        ):
            raise NotFoundError(ANNUAL_CLOSE_DISABLED)
        yield cursor


def delete_draft(database: DBHandler, identifier: int, access: object) -> None:
    """Keep approved evidence and any baseline still used by a saved comparison."""
    with _revision_write(database, access) as cursor:
        if (row := cursor.execute(
            'SELECT approved, year FROM annual_close_revisions WHERE identifier=?',
            (identifier,),
        ).fetchone()) is None:
            raise NotFoundError(f'Annual close revision {identifier} not found')
        if row[0]:
            raise AnnualCloseConflict('An approved annual close cannot be deleted.')
        if cursor.execute(
            'SELECT 1 FROM annual_close_revisions WHERE year=? AND identifier>? '
            "AND json_extract(inputs_json, '$.compare_to')=? LIMIT 1",
            (row[1], identifier, identifier),
        ).fetchone():
            raise AnnualCloseConflict('Another saved revision compares against this draft.')
        cursor.execute('DELETE FROM annual_close_revisions WHERE identifier=?', (identifier,))


def calculate_revision(
        database: DBHandler,
        inputs: dict[str, Any],
        *,
        access: object | None = None,
        before_commit: Callable[[], None] = checkpoint,
) -> dict[str, Any]:
    """Run the engine outside the write transaction and recheck the selected parent at insert."""
    if access is None:
        access = database.annual_close_access
    _validate_unicode(inputs)
    if _CHECKSUM_KEY in inputs:
        raise InputError('Annual close checksums cannot be supplied by the caller')
    previous = None
    changes = _writer_state(database.conn)
    cached = _verified_chain(database.conn, changes)
    seals: dict[int, tuple[Any, ...]] = {}
    recognized: set[str] = set()
    checks: list[HistoryCheck] = []
    if (parent_id := inputs.get('parent_id')) is not None:
        with database.conn.read_ctx() as cursor:
            if cursor.execute(
                    'SELECT 1 FROM annual_close_revisions '
                    'WHERE identifier=? AND approved=1 AND year=?',
                    (parent_id, inputs['year'] - 1),
            ).fetchone() is None:
                raise InputError('parent_id must identify an approved close for the previous year')
            previous = _read_parent(
                cursor, inputs['year'], parent_id, seals, recognized, checks, cached,
            )

    inputs_json = json.dumps(inputs, separators=(',', ':'))
    report = engine.calculate(database=database, inputs=inputs, previous=previous)
    _check_report(report)
    report.pop(_CHECKSUM_KEY, None)
    if recognized:
        for ref in dict.fromkeys(
            ref for key, ref in recognized_sources(report, inputs) if key in recognized
        ):
            report['issues'].append({
                'ref': ref, 'blocking': True,
                'message': 'Already recognized in a linked year. Reconcile the earlier close '
                'or exclude the duplicate entry.',
            })
    for ref in invoice_conflicts(report, checks):
        report['issues'].append({
            'ref': ref, 'blocking': True,
            'message': 'Check invoice details and allocations across linked years. Each receipt '
            'needs a positive allocation within the remaining booked EUR total.',
        })
    verified = cached.verified if cached else frozenset()
    writer_busy = database.conn.transaction_lock.locked()
    if 'opening_change_reason' in inputs:
        report['reconciled_history'] = [
            check.current_digest(database, reconcile=True) for check in checks
        ]
    else:
        matched: set[HistoryCheck] = set()
        for check in checks:
            if check.version != engine.HISTORY_VERSION:
                report['issues'].append({
                    'ref': 'opening', 'blocking': True,
                    'message': f'The {check.year} close used older accounting rules. '
                    'Recalculate it or reconcile the opening with replacement schedules.',
                })
            elif check not in verified and check.current_digest(database) != check.digest:
                report['issues'].append({
                    'ref': 'opening', 'blocking': True,
                    'message': f'History for {check.year} has changed. Check for events moved '
                    'before this year. Recalculate the earlier close or reconcile the opening.',
                })
            else:
                matched.add(check)
        if not writer_busy:
            verified = frozenset(matched)

    comparison_id = inputs.get('compare_to')
    confirmed = {entry['ref'] for entry in inputs.get('payments', ())}
    with database.conn.read_ctx() as cursor:
        approved_id = _latest_approved_id(cursor, inputs['year'])
        report['approved_baseline_id'] = approved_id
        # A plain replay needs no extra journal read unless the caller requested a comparison.
        if not report['settlements'] and not any(
            row.get('reason') and row['ref'] not in confirmed for row in report['journal']
        ):
            approved_id = None
        for baseline_id in dict.fromkeys((approved_id, comparison_id)):
            if baseline_id is None:
                continue
            baseline = cursor.execute(
                f'SELECT {_DETAIL_COLUMNS} FROM annual_close_revisions '
                'WHERE identifier=? AND year=?',
                (baseline_id, inputs['year']),
            ).fetchone()
            if baseline is None:
                raise InputError('compare_to must identify an existing revision of the same year')
            try:
                original = _decode_revision(baseline)['report']
                check_decisions(original, report, confirmed)
                if baseline_id == comparison_id:
                    report['comparison'] = compare_revisions(baseline_id, original, report)
            except (KeyError, TypeError, ValueError, DecimalException) as e:
                raise AnnualCloseConflict('Invalid annual close comparison data') from e

    report_prefix = _encode_report(report)
    checkpoint()
    with _revision_write(database, access) as cursor:
        _recheck_parents(cursor, inputs['year'], parent_id, seals, changes)
        if comparison_id is not None and cursor.execute(
            'SELECT 1 FROM annual_close_revisions WHERE identifier=?', (comparison_id,),
        ).fetchone() is None:
            raise AnnualCloseConflict('Comparison draft was deleted. Recalculate the close.')
        # Obtain the SQLite-assigned ID before sealing the JSON in the same transaction.
        summary = _summary(cursor.execute(
            'INSERT INTO annual_close_revisions(year, parent_id, created_at, policy, '
            "issue_count, total_pnl, inputs_json, report_json) VALUES (?, ?, ?, ?, ?, ?, '', '') "
            f'RETURNING {_SUMMARY_COLUMNS}',
            (
                inputs['year'], parent_id, ts_now(), inputs.get('policy', 'cost'),
                len(report['issues']), report['total_pnl'],
            ),
            redact_bindings=True,
        ).fetchone())
        cursor.execute(
            'UPDATE annual_close_revisions SET inputs_json=?, report_json=? WHERE identifier=?',
            (
                inputs_json,
                report_prefix + _checksum_suffix(summary, inputs_json, report_prefix),
                summary['identifier'],
            ),
            redact_bindings=True,
        )
        before_commit()  # A cancellation during serialization must roll back the reserved ID too.

    _remember_chain(
        cursor.connection, changes, verified, revision_rows=2,
        ancestors=cached.ancestors if cached else _Ancestors(),
    )
    return summary | {'inputs': inputs, 'report': report}


def _verify_history(database: DBHandler, checks: list[HistoryCheck]) -> None:
    try:
        for check in checks:
            if check.current_digest(database) != check.digest:
                raise AnnualCloseConflict(
                    f'History has changed for {check.year}. Recalculate the annual close.',
                )
    except InputError as e:
        raise AnnualCloseConflict(f'Cannot verify the annual close history: {e}') from e


_METADATA_WRITE: Final = re.compile(
    r'(?:INSERT(?: OR (?:REPLACE|IGNORE))? INTO|UPDATE|DELETE FROM) '
    r'(?:settings|key_value_cache)(?:\s|\(|$)', re.IGNORECASE | re.ASCII,
)


class _VerificationCounter:
    """Discount only direct metadata writes on the local writer during a retry.

    Unrecognized SQL, secondary effects such as triggers and commits by other connections
    still invalidate verification. Access is independently checked under the writer lock.
    """

    def __init__(self) -> None:
        self.metadata_rows = 0

    def observe(self, statement: str, rows: int) -> None:
        if _METADATA_WRITE.match(statement):
            self.metadata_rows += rows

    def state(self, connection: DBConnection) -> tuple[int, int]:
        changes, version = _writer_state(connection)
        return changes - self.metadata_rows, version


class _RetryVerification(Exception):
    """Roll back an empty write without advancing last_write_ts."""


@contextmanager
def _verified_write(
        database: DBHandler,
        access: object,
        checks: list[HistoryCheck],
) -> Generator[DBCursor]:
    """Require one stable pass over history without ever scanning it under the writer."""
    with ExitStack() as stack:
        counter = _VerificationCounter()
        for attempt in range(3):
            if attempt == 1:
                stack.enter_context(database.conn.observe_changes(counter.observe))
            # A pending writer can increment total_changes before its rows are visible.
            if attempt == 0:
                changes = _writer_state(database.conn)
                writer_busy = database.conn.transaction_lock.locked()
            else:
                with database.conn.write_ctx() as cursor:
                    changes = counter.state(cursor.connection)
                writer_busy = False
            pending = checks
            if attempt == 0 and len(checks) > 1 and (
                cached := _verified_chain(database.conn, changes)
            ) is not None:
                pending = [
                    check for check in checks[:-1] if check not in cached.verified
                ] + checks[-1:]
            _verify_history(database, pending)
            try:
                with _revision_write(database, access) as cursor:
                    if writer_busy or counter.state(cursor.connection) != changes:
                        raise _RetryVerification
                    yield cursor
                    return
            except _RetryVerification:
                continue
    raise AnnualCloseConflict('Database changed during verification. Retry approval.')


def approve_revision(
        database: DBHandler,
        identifier: int,
        *,
        access: object | None = None,
) -> dict[str, Any]:
    """Only the approval bit may change. Concurrent approvals compete for that one transition."""
    if access is None:
        access = database.annual_close_access
    changes = _writer_state(database.conn)
    seals: dict[int, tuple[Any, ...]] = {}
    recognized: set[str] = set()
    checks: list[HistoryCheck] = []
    with database.conn.read_ctx() as cursor:
        row = _revision_row(cursor, identifier)
        detail = _decode_revision(row, check_journal=True)
        if detail['approved']:
            raise AnnualCloseConflict(f'Annual close revision {identifier} is already approved')
        if detail['parent_id'] is not None:
            _read_parent(
                cursor, detail['year'], detail['parent_id'], seals, recognized, checks,
                _verified_chain(database.conn, changes),
            )
            if any(
                key in recognized
                for key, _ in recognized_sources(detail['report'], detail['inputs'])
            ):
                raise AnnualCloseConflict('A linked year already recognized this entry')

    if any(invoice_conflicts(detail['report'], checks)):
        raise AnnualCloseConflict('Invoice allocations do not reconcile across linked years.')

    # A replacement opening reconciles earlier history only for its own descendants.
    ancestors = _Ancestors(tuple(seals.items()), tuple(checks), frozenset(recognized))
    _restore_history_checks(detail['report'], checks)
    checks.append(HistoryCheck.from_revision(detail))
    if any(check.version != engine.HISTORY_VERSION for check in checks):
        raise AnnualCloseConflict('Recalculate or reconcile the close under current rules.')

    with _verified_write(database, access, checks) as cursor:
        if (current := _revision_row(cursor, identifier)) != row:
            if _summary(current[:-2])['approved']:
                raise AnnualCloseConflict(
                    f'Annual close revision {identifier} is already approved',
                )
            raise AnnualCloseConflict('Annual close draft changed. Recalculate the close.')
        if (
                (latest := _latest_approved_id(cursor, detail['year'])) is not None and
                latest > identifier
        ):
            raise AnnualCloseConflict('A newer revision for this year has already been approved')
        _recheck_parents(cursor, detail['year'], detail['parent_id'], seals, changes)
        if latest != detail['report']['approved_baseline_id']:
            raise AnnualCloseConflict('A different close was approved. Recalculate this draft.')
        if (assets := set().union(*(check.opening_assets for check in checks))) and any(
                asset in assets for asset, in cursor.execute(
                    "SELECT value FROM multisettings WHERE name='ignored_asset'",
                )
        ):
            raise AnnualCloseConflict('Annual inventory includes an ignored asset.')
        verified_state = _writer_state(cursor.connection)
        cursor.execute(
            'UPDATE annual_close_revisions SET approved=1 WHERE identifier=? AND approved=0',
            (identifier,),
        )
        if cursor.rowcount != 1:
            raise AnnualCloseConflict(f'Annual close revision {identifier} is already approved')

    _remember_chain(
        cursor.connection, verified_state, frozenset(checks), revision_rows=1, ancestors=ancestors,
    )
    detail['approved'] = True
    return detail
