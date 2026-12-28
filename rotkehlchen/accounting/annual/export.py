"""Export an annual close entirely from its frozen revision."""
import csv
import json
import re
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from itertools import chain
from typing import TYPE_CHECKING, Any, Final
from zipfile import ZIP_DEFLATED, ZipFile

from rotkehlchen.errors.misc import InputError
from rotkehlchen.locations.constants import LOCATION_BANKS

from .reconciliation import (
    OPENING_CHANGE_FIELDS,
    POOL_CHANGE_FIELDS,
    POSITION_FIELDS,
    POSITION_VALUES,
    QUOTE_FIELDS,
    ROLL_FORWARD_FIELDS,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_JOURNAL_FIELDS: Final = (
    'ref', 'timestamp', 'group', 'matched_ref', 'pair', 'location', 'address', 'protocol',
    'native_asset', 'asset', 'amount', 'price', 'price_source', 'category', 'treatment',
    'original_category', 'original_treatment', 'reason', 'notes', 'basis', 'proceeds', 'pnl',
    'wrapped_asset', 'wrapped_amount',
)
_COST_FIELDS: Final = ('asset', 'avg cost', 'original avg cost', 'amount', 'depreciated')
_POSITION_FIELDS: Final = (
    'location', 'address', 'asset', 'amount', 'eur cost basis', 'protocol', 'pool',
    'receipt_asset', 'receipt_amount', 'pooled',
)
_CLOSING_FIELDS: Final = (*_COST_FIELDS, 'carry', 'outstanding')
POSITION_HEADER: Final = ','.join(_POSITION_FIELDS)
COST_HEADER: Final = ','.join(_CLOSING_FIELDS)
_PNL_TOTALS: Final = ('event_pnl', 'loss', 'reversal', 'total_pnl')
_SIGNED_NUMBER: Final = re.compile(r'[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')


def _csv_cell(value: object) -> str:
    """Keep signed decimals numeric while escaping spreadsheet formulas in any column."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    text = str(value)
    if text.startswith(("'", '\t', '\r', '\n')) or (
            text.lstrip().startswith(('=', '+', '-', '@', '\ufeff', '\x00')) and
            _SIGNED_NUMBER.fullmatch(text) is None
    ):
        return f"'{text}"
    return text


def unescape_csv_text(value: str) -> str:
    """Undo one export prefix, preserving literal apostrophes in custody labels."""
    if value.startswith("'") and _csv_cell(original := value[1:]) == value:
        return original
    return value


def _records(
        rows: Iterable[dict[str, Any]],
        header: tuple[str, ...],
) -> Iterator[tuple[str, ...]]:
    """The two opening CSVs use spaces in place of underscores in their headers."""
    yield header
    keys = tuple(column.replace(' ', '_') for column in header)
    for row in rows:
        yield tuple(_csv_cell(row.get(key)) for key in keys)


def _position_changes(rows: list[dict[str, Any]]) -> Iterator[tuple[str, ...]]:
    fields = tuple(
        f'{side}_{key}' for side in ('before', 'after') for key in POSITION_VALUES
        if key != 'arrival_timestamp' or any(f'{side}_{key}' in row for row in rows)
    )
    yield from _records(rows, (*POSITION_FIELDS, *fields))


def _cost_rows(report: dict[str, Any]) -> Iterator[tuple[str, ...]]:
    """Keep mappings even when pooled custody or a full disposal removed all native units."""
    fields = _CLOSING_FIELDS
    if not (mappings := report.get('effective_mappings')):
        yield from _records(report['pools'], fields)
        return
    yield from _records(chain(
        ({'asset': item['asset'], 'mapped_to': item['pool']} for item in mappings),
        report['pools'],
    ), (*fields, 'mapped to'))


def _pnl_rows(report: dict[str, Any]) -> Iterator[tuple[str, ...]]:
    yield 'category', 'pnl', 'kind'
    for row in report['categories']:
        yield _csv_cell(row['category']), _csv_cell(row['pnl']), 'category'
    for key in _PNL_TOTALS:
        yield key, _csv_cell(report[key]), 'total'


def _custody_cells(bucket: dict[str, str | None] | None) -> tuple[str, ...]:
    """Project a serialized custody bucket onto the four columns for one side of a movement."""
    if bucket is None:
        return ('', '', '', '')
    return (
        _csv_cell(bucket['location']), _csv_cell(bucket['location_label']),
        _csv_cell(bucket['protocol']), _csv_cell(bucket['asset']),
    )


def _journal_rows(report: dict[str, Any], wide: bool) -> Iterator[tuple[str, ...]]:
    """Carry the last frozen amount and cost of every pool across intervening events."""
    running = dict.fromkeys(
        (row['asset'] for row in chain(report['pools'], report['journal'])),
        ('0', '0'),
    ) if wide else {}
    if len(running) > 4096 or len(running) * len(report['journal']) > 1000000:
        raise InputError('Too many running balances. Download the compact journal instead.')
    columns = (f'{field}_{asset}' for asset in running for field in ('amount', 'cost'))
    fields: tuple[str, ...] = _JOURNAL_FIELDS
    if any('receipt_delta' in event for event in report['journal']):
        fields = (*fields, 'receipt_protocol', 'receipt_underlying', 'receipt_delta')
    yield (
        *fields,
        'source_location', 'source_address', 'source_protocol', 'source_asset',
        'destination_location', 'destination_address', 'destination_protocol', 'destination_asset',
        'balance', 'cost', *columns,
    )
    for row in report['journal']:
        event = {**row, 'notes': ''} if row.get('location') == LOCATION_BANKS else row
        totals = (_csv_cell(event['balance']), _csv_cell(event['cost']))
        if wide:
            running[event['asset']] = totals
        yield (
            *(_csv_cell(event.get(field)) for field in fields),
            *_custody_cells(event.get('source')),
            *_custody_cells(event.get('destination')),
            *totals,
            *chain.from_iterable(running.values()),
        )


def _write_csv(archive: ZipFile, name: str, rows: Iterable[tuple[str, ...]]) -> None:
    with (
        archive.open(name, 'w', force_zip64=True) as entry,
        TextIOWrapper(entry, encoding='utf-8', newline='') as stream,
    ):
        csv.writer(stream).writerows(rows)


def _manifest(detail: dict[str, Any]) -> dict[str, Any]:
    """Record the opening source and decisions without copying the uploaded CSVs."""
    inputs = detail['inputs']
    return {
        'version': 1,
        'history_digest': detail['report'].get('history_digest'),
        'input_digests': {
            key: sha256(value.encode()).hexdigest()
            for key, value in inputs.items() if key.endswith('_csv') and value
        },
        **{key: detail[key] for key in (
            'identifier', 'year', 'parent_id', 'approved', 'created_at', 'issue_count', 'policy',
        )},
        'opening': 'adjusted_parent' if 'opening_change_reason' in inputs else (
            'parent' if detail['parent_id'] is not None else
            'csv' if inputs.get('positions_csv') else 'zero'
        ),
        **({
            'opening_change_reason': inputs['opening_change_reason'],
            'opening_changes': {
                key: value for key, value in opening.items() if key not in ('changes', 'positions')
            },
        } if (opening := detail['report'].get('opening_changes')) is not None else {}),
        'threshold': inputs.get('threshold', '0.05'),
        'same_pool_swap': inputs.get('same_pool_swap', 'carry'),
        'principal_protocols': inputs.get('principal_protocols', []),
        'pool_custody': inputs.get('pool_custody', False),
        'allow_opening_rounding': inputs.get('allow_opening_rounding', False),
        'mappings': detail['report'].get('effective_mappings', inputs.get('mappings', [])),
        'prices': inputs.get('prices', []),
        **({'comparison': {
            key: value for key, value in comparison.items()
            if key not in ('changes', 'positions', 'settlements')
        }} if (comparison := detail['report'].get('comparison')) else {}),
        'rules': inputs.get('rules', []),
        'overrides': inputs.get('overrides', []),
        'notes': inputs.get('notes', ''),
        **{key: detail['report'][key] for key in _PNL_TOTALS},
    }


def export_report(detail: dict[str, Any], *, wide: bool = False) -> bytes:
    """Build the audit ZIP, including the two CSVs for opening the next year."""
    report = detail['report']
    averages = {pool['asset']: pool['avg_cost'] for pool in report['pools']}
    with ZipFile(buffer := BytesIO(), 'w', compression=ZIP_DEFLATED) as archive:
        _write_csv(archive, 'main.csv', _journal_rows(report, wide))
        _write_csv(archive, 'pnl_sums.csv', _pnl_rows(report))
        _write_csv(archive, 'amount_sums.csv', _records(report['pools'], (
            'asset', 'amount', 'cost', 'avg_cost', 'original_avg_cost', 'depreciated',
            'price', 'price_source', 'loss', 'reversal', 'carry', 'outstanding',
            *ROLL_FORWARD_FIELDS,
        )))
        if opening_changes := report.get('opening_changes'):
            _write_csv(archive, 'opening_changes.csv', _records(opening_changes['changes'], (
                'kind', 'name', 'change', *OPENING_CHANGE_FIELDS,
            )))
            _write_csv(
                archive, 'opening_position_changes.csv',
                _position_changes(opening_changes['positions']),
            )
        allocations = ('allocated_eur',) if any(
            'allocated_eur' in entry for entry in report.get('settlements', ())
        ) else ()
        if comparison := report.get('comparison'):
            _write_csv(archive, 'changes.csv', _records(comparison['changes'], (
                'kind', 'name', 'change', *POOL_CHANGE_FIELDS, 'pnl',
                *(f'{side}_{key}' for side in ('before', 'after') for key in QUOTE_FIELDS),
            )))
            if settlements := comparison.get('settlements'):
                _write_csv(archive, 'settlement_changes.csv', _records(settlements, (
                    'ref', *(f'{side}_{key}' for side in ('before', 'after') for key in (
                        'invoice', 'date', 'currency', 'amount', 'booked_eur', 'fee_booked',
                        'settlement_eur', 'difference', 'review_reason', 'allocated_eur',
                    )),
                )))
            if positions := comparison['positions']:
                _write_csv(archive, 'position_changes.csv', _position_changes(positions))
        pooled = report.get('pool_custody', False)
        deferred = report.get('deferred_splits', ())
        _write_csv(archive, 'location_sums.csv', _records(
            chain(
                ({**position, 'pooled': pooled, 'eur_cost_basis': averages[position['pool']]}
                 for position in report['positions']),
                ({
                    **row['bucket'], 'address': row['bucket']['location_label'],
                    'amount': row['amount'], 'eur_cost_basis': row['rate'], 'deferred_for': 'BSV',
                } for row in deferred),
            ),
            (*_POSITION_FIELDS, 'deferred_for') if deferred else _POSITION_FIELDS,
        ))
        _write_csv(archive, 'cost_data.csv', _cost_rows(report))
        if opening := report.get('opening_costs'):
            _write_csv(archive, 'starting_costs.csv', _records(opening, _COST_FIELDS))
        if missing := report.get('missing_prices'):
            _write_csv(archive, 'missing_prices.csv', _records(
                missing, ('asset', 'timestamp', 'price', 'reason'),
            ))
        _write_csv(archive, 'issues.csv', _records(
            report['issues'], ('ref', 'message', 'blocking', 'value_eur'),
        ))
        _write_csv(archive, 'settlements.csv', _records(report.get('settlements', []), (
            'ref', 'invoice', 'date', 'currency', 'amount', 'booked_eur', 'fee_booked',
            'settlement_eur', 'difference', 'review_reason', *allocations,
        )))
        if payments := detail['inputs'].get('payments'):
            _write_csv(archive, 'payments.csv', _records(payments, (
                'location', 'tx_hash', 'ref', 'asset', 'amount', 'address', 'timestamp',
            )))
        if kusama := detail['inputs'].get('kusama'):
            _write_csv(archive, 'kusama.csv', _records(kusama, (
                'network', 'kind', 'address', 'reference', 'timestamp', 'amount',
                'extrinsic_index',
            )))
        with archive.open('manifest.json', 'w') as manifest:
            manifest.write(json.dumps(_manifest(detail), ensure_ascii=False, indent=2).encode())
    return buffer.getvalue()
