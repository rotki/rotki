"""Normalized, formula-free CSV and ZIP export for history-based PnL reports."""
import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast
from zipfile import ZIP_DEFLATED, ZipFile

from rotkehlchen.accounting.cost_basis.lots import CostBasisDirection
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    PnlExportFile,
    PnlRuleScope,
    RuleResolver,
    classify_pnl_event_category,
    format_rule_label,
    get_missing_lot_remainder,
    includes_lot_disposals,
    is_internal_transfer_spend,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.export.csv import CSVWriteError
from rotkehlchen.accounting.export.explorers import (
    build_explorer_tx_url,
    get_transaction_explorers,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants import ZERO
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import ALL_EVENTS_DATA_JOIN
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import AddressNotSupported, InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import AddressbookEntry, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.accounting_rules import RuleInformation
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.types import SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, BlockchainAddress

SECONDS_IN_DAY: Final = 86_400

CANONICAL_EXPORT_ORDER: Final[tuple[PnlExportFile, ...]] = (
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.LOT_DISPOSALS,
    PnlExportFile.SUMMARY,
    PnlExportFile.RULES_AND_SETTINGS,
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
)

_EVM_ENTRY_TYPES: Final = frozenset({
    HistoryBaseEntryType.EVM_EVENT,
    HistoryBaseEntryType.EVM_SWAP_EVENT,
    HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
    HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
})

_SOLANA_ENTRY_TYPES: Final = frozenset({
    HistoryBaseEntryType.SOLANA_EVENT,
    HistoryBaseEntryType.SOLANA_SWAP_EVENT,
})


class StaleCostBasisError(Exception):
    """Raised when exporting a PnL report while materialized cost basis is stale."""


class PnlExportResult(NamedTuple):
    """Output of a normalized PnL CSV/ZIP export."""
    paths: list[Path]
    download_path: Path | None
    download_name: str
    mimetype: str


class _CostBasisEventRow(NamedTuple):
    event_identifier: int
    group_identifier: str
    timestamp_ms: int
    entry_type: HistoryBaseEntryType
    event_type: HistoryEventType
    event_subtype: HistoryEventSubType
    counterparty: str | None
    location: str
    location_label: str | None
    protocol: str | None
    asset_id: str
    amount: FVal
    direction: str
    lot_created_id: str | None
    basis_per_unit: str | None
    basis_source: str | None
    lots_consumed: list[dict[str, Any]]
    proceeds: str | None
    realized_pnl: str | None
    taxfree_pnl: str | None
    basis_removed: str | None
    is_taxable: int
    method: str
    tx_ref: bytes | None
    extra_data: str | None
    notes: str | None


def _format_utc_timestamp(ts_sec: int) -> str:
    return datetime.fromtimestamp(ts_sec, tz=UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _format_utc_date(ts_sec: int) -> str:
    return datetime.fromtimestamp(ts_sec, tz=UTC).strftime('%Y-%m-%d')


def _format_period_slug(filter_query: HistoryBaseEntryFilterQuery) -> str:
    from_ts = filter_query.timestamp_filter.from_ts if filter_query.timestamp_filter else None
    to_ts = filter_query.timestamp_filter.to_ts if filter_query.timestamp_filter else None
    if from_ts is not None and to_ts is not None:
        start_dt = datetime.fromtimestamp(from_ts, tz=UTC)
        end_dt = datetime.fromtimestamp(to_ts, tz=UTC)
        if (
            start_dt.year == end_dt.year and
            (start_dt.month, start_dt.day, start_dt.hour, start_dt.minute, start_dt.second) == (1, 1, 0, 0, 0) and  # noqa: E501
            (end_dt.month, end_dt.day, end_dt.hour, end_dt.minute, end_dt.second) == (12, 31, 23, 59, 59)  # noqa: E501
        ):
            return str(start_dt.year)
        return f'{start_dt.strftime("%Y%m%d")}_to_{end_dt.strftime("%Y%m%d")}'
    if from_ts is not None:
        return f'from_{datetime.fromtimestamp(from_ts, tz=UTC).strftime("%Y%m%d")}'
    if to_ts is not None:
        return f'until_{datetime.fromtimestamp(to_ts, tz=UTC).strftime("%Y%m%d")}'
    return 'all_time'


def _decode_tx_hash(
        entry_type: HistoryBaseEntryType,
        tx_ref: bytes | None,
        extra_data: str | None,
) -> str:
    if tx_ref is not None:
        if entry_type in _EVM_ENTRY_TYPES:
            return f'0x{tx_ref.hex()}'
        if entry_type in _SOLANA_ENTRY_TYPES:
            try:
                return str(Signature.from_bytes(tx_ref))
            except ValueError:
                return tx_ref.hex()
        return tx_ref.hex()

    if extra_data:
        try:
            parsed = json.loads(extra_data)
        except json.JSONDecodeError:
            return ''
        if isinstance(parsed, dict):
            for key in ('transaction_id', 'reference'):
                val = parsed.get(key)
                if isinstance(val, str) and val != '':
                    return val
    return ''


def _enrich_account_label(
        location: str,
        location_label: str | None,
        addressbook: Mapping[tuple[str, str], str],
) -> str:
    if location_label is None or location_label == '':
        return ''

    name: str | None = None
    try:
        chain = location_to_chain(location)
    except KeyError:
        chain = None

    if chain is not None:
        name = addressbook.get((location_label, chain.value))

    if name is None:
        try:
            ecosystem_key = AddressbookEntry.get_ecosystem_key_by_address(
                cast('BlockchainAddress', location_label),
            )
        except AddressNotSupported:
            ecosystem_key = None
        if ecosystem_key is not None:
            name = addressbook.get((location_label, ecosystem_key))

    return f'{location_label} [{name}]' if name else location_label


def _resolve_asset_info(
        asset_id: str,
        cache: dict[str, tuple[str, bool]],
) -> tuple[str, bool]:
    """Return `(symbol_or_name, is_fiat)` for an asset identifier, cached."""
    if (cached := cache.get(asset_id)) is not None:
        return cached
    try:
        asset = Asset(asset_id)
        info = (asset.symbol_or_name(), asset.is_fiat())
    except UnknownAsset:
        info = (asset_id, False)
    cache[asset_id] = info
    return info


def _serialize_csv(
        headers: Sequence[str],
        rows: Sequence[Mapping[str, str]],
        delimiter: str,
) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=headers,
        delimiter=delimiter,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator='\r\n',
    )
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _load_cost_basis_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
) -> list[_CostBasisEventRow]:
    filters, bindings = filter_query.prepare(with_pagination=False, with_order=False)
    rows: list[_CostBasisEventRow] = []
    for raw in cursor.execute(
        'SELECT cost_basis.event_identifier, history_events.group_identifier, '
        'cost_basis.timestamp, history_events.entry_type, history_events.type, '
        'history_events.subtype, chain_events_info.counterparty, cost_basis.location, '
        'cost_basis.location_label, cost_basis.protocol, cost_basis.asset, '
        'history_events.amount, cost_basis.direction, cost_basis.lot_created_id, '
        'cost_basis.basis_per_unit, cost_basis.basis_source, cost_basis.lots_consumed_json, '
        'cost_basis.proceeds, cost_basis.realized_pnl, cost_basis.taxfree_pnl, '
        'cost_basis.basis_removed, cost_basis.is_taxable, cost_basis.method, '
        'chain_events_info.tx_ref, history_events.extra_data, history_events.notes '
        'FROM event_cost_basis AS cost_basis '
        'JOIN history_events ON history_events.identifier = cost_basis.event_identifier '
        'LEFT JOIN chain_events_info ON chain_events_info.identifier = cost_basis.event_identifier '  # noqa: E501
        'WHERE cost_basis.event_identifier IN '
        '(SELECT history_events.identifier AS history_events_identifier '
        f'{ALL_EVENTS_DATA_JOIN} {filters}) '
        'ORDER BY cost_basis.timestamp ASC, cost_basis.sequence_index ASC, cost_basis.id ASC',
        bindings,
    ):
        lots_raw = raw[16]
        lots_consumed = json.loads(lots_raw) if lots_raw else []
        rows.append(_CostBasisEventRow(
            event_identifier=raw[0],
            group_identifier=raw[1],
            timestamp_ms=raw[2],
            entry_type=HistoryBaseEntryType.deserialize_from_db(raw[3]),
            event_type=HistoryEventType.deserialize(raw[4]),
            event_subtype=HistoryEventSubType.deserialize(raw[5]),
            counterparty=raw[6],
            location=raw[7],
            location_label=raw[8],
            protocol=raw[9],
            asset_id=raw[10],
            amount=FVal(raw[11]),
            direction=raw[12],
            lot_created_id=raw[13],
            basis_per_unit=raw[14],
            basis_source=raw[15],
            lots_consumed=lots_consumed,
            proceeds=raw[17],
            realized_pnl=raw[18],
            taxfree_pnl=raw[19],
            basis_removed=raw[20],
            is_taxable=raw[21],
            method=raw[22],
            tx_ref=raw[23],
            extra_data=raw[24],
            notes=raw[25],
        ))
    return rows


def _load_acquisitions_metadata(
        cursor: DBCursor,
        rows: Sequence[_CostBasisEventRow],
) -> dict[str, tuple[str, str | None]]:
    """Batch-load `(location, location_label)` for every numeric `lot_id` consumed."""
    lot_ids = list({
        int(lot['lot_id'])
        for row in rows
        if row.direction == CostBasisDirection.SPEND.value
        for lot in row.lots_consumed
        if isinstance(lot.get('lot_id'), str) and lot['lot_id'].isdigit()
    })
    acquisitions: dict[str, tuple[str, str | None]] = {}
    for chunk, placeholders in get_query_chunks(data=lot_ids):
        for identifier, location, location_label in cursor.execute(
            'SELECT identifier, location, location_label '
            f'FROM history_events WHERE identifier IN ({placeholders})',
            chunk,
        ):
            acquisitions[str(identifier)] = (location, location_label)
    return acquisitions


def _is_pnl_event_row(row: _CostBasisEventRow) -> bool:
    if row.direction == CostBasisDirection.RECEIVE.value:
        return row.is_taxable == 1
    return not is_internal_transfer_spend(
        direction=row.direction,
        is_taxable=row.is_taxable,
        proceeds=row.proceeds,
        taxfree_pnl=row.taxfree_pnl,
    )


def _is_acquisition_or_transfer_row(row: _CostBasisEventRow) -> bool:
    if row.direction == CostBasisDirection.RECEIVE.value:
        return row.is_taxable == 0
    return is_internal_transfer_spend(
        direction=row.direction,
        is_taxable=row.is_taxable,
        proceeds=row.proceeds,
        taxfree_pnl=row.taxfree_pnl,
    )


def _compute_tax_status(
        row: _CostBasisEventRow,
        rule: BaseEventSettings | None,
        fiat_cache: dict[str, bool],
) -> str:
    if row.realized_pnl is None:
        return 'unpriced'
    if row.is_taxable == 0:
        return 'tax_free'
    if row.direction == CostBasisDirection.RECEIVE.value:
        return 'taxable'

    missing_amount = get_missing_lot_remainder(
        asset_identifier=row.asset_id,
        event_amount=row.amount,
        consumed_lots=row.lots_consumed,
        rule=rule,
        fiat_cache=fiat_cache,
    )
    has_taxable = any(
        lot.get('taxable', True) is True for lot in row.lots_consumed
    ) or missing_amount > ZERO
    has_taxfree = any(lot.get('taxable', True) is False for lot in row.lots_consumed)
    if has_taxfree and (has_taxable or FVal(row.realized_pnl) != ZERO):
        return 'mixed'
    if has_taxfree:
        return 'tax_free'
    return 'taxable'


def _build_pnl_events_csv(
        rows: Sequence[_CostBasisEventRow],
        ccy: str,
        rule_resolver: RuleResolver,
        location_paths: Mapping[LocationIdentifier, str],
        addressbook: Mapping[tuple[str, str], str],
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
        asset_cache: dict[str, tuple[str, bool]],
        fiat_cache: dict[str, bool],
        delimiter: str,
) -> str:
    headers = (
        'event_id',
        'group_id',
        'timestamp_utc',
        'date',
        'category',
        'event_type',
        'event_subtype',
        'counterparty',
        'location',
        'location_path',
        'account_label',
        'protocol',
        'asset_symbol',
        'asset_id',
        'direction',
        'amount',
        f'unit_price_{ccy}',
        f'proceeds_{ccy}',
        f'cost_basis_{ccy}',
        f'taxable_pnl_{ccy}',
        f'taxfree_pnl_{ccy}',
        f'total_pnl_{ccy}',
        'tax_status',
        'lots_count',
        'basis_source',
        'rule_applied',
        'tx_hash',
        'explorer_url',
        'notes',
    )
    csv_rows: list[dict[str, str]] = []
    for row in rows:
        if not _is_pnl_event_row(row):
            continue

        ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        rule_info = rule_resolver.resolve(
            event_identifier=row.event_identifier,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            counterparty=row.counterparty,
        )
        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
            rule=rule_info.rule if rule_info is not None else None,
        )
        asset_symbol, _ = _resolve_asset_info(row.asset_id, asset_cache)
        tx_hash = _decode_tx_hash(row.entry_type, row.tx_ref, row.extra_data)
        explorer_url = build_explorer_tx_url(
            location=LocationIdentifier(row.location),
            tx_hash=tx_hash or None,
            explorers=explorers,
        )

        is_receive = row.direction == CostBasisDirection.RECEIVE.value
        is_unpriced = row.realized_pnl is None
        if is_unpriced:
            unit_price_str = ''
            proceeds_str = ''
            taxable_pnl_str = ''
            taxfree_pnl_str = ''
            total_pnl_str = ''
        elif is_receive:
            realized_val = FVal(row.realized_pnl)  # type: ignore[arg-type]  # checked via is_unpriced
            taxfree_val = FVal(row.taxfree_pnl) if row.taxfree_pnl is not None else ZERO
            unit_price_str = (
                str(FVal(row.basis_per_unit)) if row.basis_per_unit is not None else ''
            )
            proceeds_str = str(realized_val)
            taxable_pnl_str = str(realized_val)
            taxfree_pnl_str = str(taxfree_val)
            total_pnl_str = str(realized_val + taxfree_val)
        else:
            if row.proceeds is not None:
                proceeds_val = FVal(row.proceeds)
                proceeds_str = str(proceeds_val)
                unit_price_str = str(proceeds_val / row.amount) if row.amount > ZERO else ''
            else:
                proceeds_str = ''
                unit_price_str = ''
            realized_val = FVal(row.realized_pnl)  # type: ignore[arg-type]  # checked via is_unpriced
            taxfree_val = FVal(row.taxfree_pnl) if row.taxfree_pnl is not None else ZERO
            taxable_pnl_str = str(realized_val)
            taxfree_pnl_str = str(taxfree_val)
            total_pnl_str = str(realized_val + taxfree_val)

        if is_receive:
            cost_basis_str = '0'
            lots_count_str = '0'
            basis_source_str = row.basis_source or ''
        else:
            cost_basis_str = str(FVal(row.basis_removed)) if row.basis_removed is not None else '0'
            lots_count_str = str(len(row.lots_consumed))
            basis_source_str = ''

        csv_rows.append({
            'event_id': str(row.event_identifier),
            'group_id': row.group_identifier,
            'timestamp_utc': _format_utc_timestamp(ts_sec),
            'date': _format_utc_date(ts_sec),
            'category': category.value,
            'event_type': row.event_type.serialize(),
            'event_subtype': row.event_subtype.serialize(),
            'counterparty': row.counterparty or '',
            'location': row.location,
            'location_path': location_paths.get(LocationIdentifier(row.location), row.location),
            'account_label': _enrich_account_label(row.location, row.location_label, addressbook),
            'protocol': row.protocol or '',
            'asset_symbol': asset_symbol,
            'asset_id': row.asset_id,
            'direction': row.direction,
            'amount': str(row.amount),
            f'unit_price_{ccy}': unit_price_str,
            f'proceeds_{ccy}': proceeds_str,
            f'cost_basis_{ccy}': cost_basis_str,
            f'taxable_pnl_{ccy}': taxable_pnl_str,
            f'taxfree_pnl_{ccy}': taxfree_pnl_str,
            f'total_pnl_{ccy}': total_pnl_str,
            'tax_status': _compute_tax_status(
                row=row,
                rule=rule_info.rule if rule_info is not None else None,
                fiat_cache=fiat_cache,
            ),
            'lots_count': lots_count_str,
            'basis_source': basis_source_str,
            'rule_applied': format_rule_label(rule_info),
            'tx_hash': tx_hash,
            'explorer_url': explorer_url,
            'notes': row.notes or '',
        })
    return _serialize_csv(headers=headers, rows=csv_rows, delimiter=delimiter)


def _resolve_spend_pnl_flags(
        row: _CostBasisEventRow,
        rule_info: RuleInformation | None,
) -> tuple[bool, bool]:
    """Determine `(counts_cost_basis, count_entire_amount_spend)` for a priced taxable spend."""
    assert row.proceeds is not None and row.realized_pnl is not None
    event_proceeds = FVal(row.proceeds)
    event_basis = FVal(row.basis_removed) if row.basis_removed is not None else ZERO
    expected_total = FVal(row.realized_pnl) + (
        FVal(row.taxfree_pnl) if row.taxfree_pnl is not None else ZERO
    )

    candidate: tuple[bool, bool] | None = None
    if rule_info is not None:
        candidate = (
            rule_info.rule.taxable and rule_info.rule.count_cost_basis_pnl,
            rule_info.rule.taxable and rule_info.rule.count_entire_amount_spend,
        )
    elif (
        row.entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
        row.event_subtype == HistoryEventSubType.FEE
    ):
        candidate = (True, True)

    if candidate is not None and _lot_realized_pnl(
        lot_proceeds=event_proceeds,
        lot_cost_basis=event_basis,
        counts_cost_basis=candidate[0],
        count_entire_amount_spend=candidate[1],
    ) == expected_total:
        return candidate

    if expected_total == event_proceeds - event_basis:
        return True, False
    if expected_total == -event_basis and event_proceeds != ZERO:
        return True, True
    if expected_total == -event_proceeds and event_basis != event_proceeds:
        return False, True

    return (True, False) if candidate is None else candidate


def _lot_realized_pnl(
        lot_proceeds: FVal,
        lot_cost_basis: FVal,
        counts_cost_basis: bool,
        count_entire_amount_spend: bool,
) -> FVal:
    pnl = -lot_proceeds if count_entire_amount_spend else ZERO
    if counts_cost_basis:
        pnl += lot_proceeds - lot_cost_basis
    return pnl


def _build_lot_disposals_csv(
        rows: Sequence[_CostBasisEventRow],
        ccy: str,
        rule_resolver: RuleResolver,
        acquisitions: Mapping[str, tuple[str, str | None]],
        addressbook: Mapping[tuple[str, str], str],
        asset_cache: dict[str, tuple[str, bool]],
        fiat_cache: dict[str, bool],
        delimiter: str,
) -> str:
    headers = (
        'disposal_event_id',
        'group_id',
        'disposal_timestamp_utc',
        'disposal_date',
        'location',
        'account_label',
        'protocol',
        'asset_symbol',
        'asset_id',
        'amount_disposed',
        'acquired_event_id',
        'acquired_timestamp_utc',
        'acquired_date',
        'acquired_location',
        'acquired_account_label',
        'holding_days',
        'term',
        f'basis_per_unit_{ccy}',
        f'cost_basis_{ccy}',
        f'proceeds_{ccy}',
        f'realized_pnl_{ccy}',
        'taxable',
        'method',
    )
    csv_rows: list[dict[str, str]] = []
    for row in rows:
        if (
            row.direction != CostBasisDirection.SPEND.value or
            row.is_taxable != 1 or
            row.proceeds is None or
            row.realized_pnl is None
        ):
            continue

        rule_info = rule_resolver.resolve(
            event_identifier=row.event_identifier,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            counterparty=row.counterparty,
        )
        if not includes_lot_disposals(
            rule=None if rule_info is None else rule_info.rule,
            proceeds=row.proceeds,
            realized_pnl=row.realized_pnl,
            taxfree_pnl=row.taxfree_pnl,
            basis_removed=row.basis_removed,
        ):
            continue
        missing_amount = get_missing_lot_remainder(
            asset_identifier=row.asset_id,
            event_amount=row.amount,
            consumed_lots=row.lots_consumed,
            rule=None if rule_info is None else rule_info.rule,
            fiat_cache=fiat_cache,
        )
        if len(row.lots_consumed) == 0 and missing_amount == ZERO:
            continue

        asset_symbol, _ = _resolve_asset_info(row.asset_id, asset_cache)
        counts_cost_basis, count_entire_amount_spend = _resolve_spend_pnl_flags(
            row=row,
            rule_info=rule_info,
        )

        disposal_ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        disposal_ts_utc = _format_utc_timestamp(disposal_ts_sec)
        disposal_date = _format_utc_date(disposal_ts_sec)
        account_label = _enrich_account_label(row.location, row.location_label, addressbook)
        event_proceeds = FVal(row.proceeds)
        unit_price = event_proceeds / row.amount if row.amount > ZERO else ZERO

        is_acb = row.method == 'acb'
        has_single_lot = len(row.lots_consumed) == 1 and FVal(row.lots_consumed[0]['amount_consumed']) == row.amount  # noqa: E501

        for lot in row.lots_consumed:
            lot_id = str(lot['lot_id'])
            acquired_ts_sec = int(lot['acquired_at'])
            lot_amount = FVal(lot['amount_consumed'])
            lot_basis_per_unit = FVal(lot['basis_per_unit'])
            lot_taxable = bool(lot['taxable'])

            lot_cost_basis = lot_amount * lot_basis_per_unit
            lot_proceeds = event_proceeds if has_single_lot else lot_amount * unit_price
            lot_pnl = _lot_realized_pnl(
                lot_proceeds=lot_proceeds,
                lot_cost_basis=lot_cost_basis,
                counts_cost_basis=counts_cost_basis,
                count_entire_amount_spend=count_entire_amount_spend,
            )

            acq = acquisitions.get(lot_id)
            acq_location = acq[0] if acq is not None else ''
            acq_account_label = (
                _enrich_account_label(acq[0], acq[1], addressbook)
                if acq is not None else ''
            )
            holding_days = (
                '' if is_acb
                else str((disposal_ts_sec - acquired_ts_sec) // SECONDS_IN_DAY)
            )
            csv_rows.append({
                'disposal_event_id': str(row.event_identifier),
                'group_id': row.group_identifier,
                'disposal_timestamp_utc': disposal_ts_utc,
                'disposal_date': disposal_date,
                'location': row.location,
                'account_label': account_label,
                'protocol': row.protocol or '',
                'asset_symbol': asset_symbol,
                'asset_id': row.asset_id,
                'amount_disposed': str(lot_amount),
                'acquired_event_id': lot_id,
                'acquired_timestamp_utc': _format_utc_timestamp(acquired_ts_sec),
                'acquired_date': _format_utc_date(acquired_ts_sec),
                'acquired_location': acq_location,
                'acquired_account_label': acq_account_label,
                'holding_days': holding_days,
                'term': 'taxable' if lot_taxable else 'tax_free',
                f'basis_per_unit_{ccy}': str(lot_basis_per_unit),
                f'cost_basis_{ccy}': str(lot_cost_basis),
                f'proceeds_{ccy}': str(lot_proceeds),
                f'realized_pnl_{ccy}': str(lot_pnl),
                'taxable': 'true' if lot_taxable else 'false',
                'method': row.method,
            })

        if missing_amount > ZERO:
            missing_proceeds = (
                event_proceeds if len(row.lots_consumed) == 0
                else missing_amount * unit_price
            )
            missing_pnl = _lot_realized_pnl(
                lot_proceeds=missing_proceeds,
                lot_cost_basis=ZERO,
                counts_cost_basis=counts_cost_basis,
                count_entire_amount_spend=count_entire_amount_spend,
            )
            csv_rows.append({
                'disposal_event_id': str(row.event_identifier),
                'group_id': row.group_identifier,
                'disposal_timestamp_utc': disposal_ts_utc,
                'disposal_date': disposal_date,
                'location': row.location,
                'account_label': account_label,
                'protocol': row.protocol or '',
                'asset_symbol': asset_symbol,
                'asset_id': row.asset_id,
                'amount_disposed': str(missing_amount),
                'acquired_event_id': 'missing_lot',
                'acquired_timestamp_utc': '',
                'acquired_date': '',
                'acquired_location': '',
                'acquired_account_label': '',
                'holding_days': '',
                'term': 'missing_basis',
                f'basis_per_unit_{ccy}': '0',
                f'cost_basis_{ccy}': '0',
                f'proceeds_{ccy}': str(missing_proceeds),
                f'realized_pnl_{ccy}': str(missing_pnl),
                'taxable': 'true',
                'method': row.method,
            })

    return _serialize_csv(headers=headers, rows=csv_rows, delimiter=delimiter)


def _build_summary_csv(
        summary: Mapping[str, Any],
        ccy: str,
        delimiter: str,
) -> str:
    headers = (
        'section',
        'key',
        'events',
        'unpriced_events',
        f'proceeds_{ccy}',
        f'cost_basis_{ccy}',
        f'taxable_pnl_{ccy}',
        f'taxfree_pnl_{ccy}',
        f'total_pnl_{ccy}',
    )
    breakdowns = summary['breakdowns']
    csv_rows: list[dict[str, str]] = [
        {
            'section': section,
            'key': str(item['key']),
            'events': str(item['num_events']),
            'unpriced_events': str(item['num_unpriced_events']),
            f'proceeds_{ccy}': str(item['proceeds']),
            f'cost_basis_{ccy}': str(item['basis_removed']),
            f'taxable_pnl_{ccy}': str(item['realized_pnl']),
            f'taxfree_pnl_{ccy}': str(item['taxfree_pnl']),
            f'total_pnl_{ccy}': str(item['total_pnl']),
        }
        for section in ('by_category', 'by_asset', 'by_location', 'by_month')
        for item in breakdowns[section]
    ]

    totals = summary['totals']
    if totals['num_events'] > 0:
        csv_rows.append({
            'section': 'grand_total',
            'key': 'total',
            'events': str(totals['num_events']),
            'unpriced_events': str(totals['num_unpriced_events']),
            f'proceeds_{ccy}': str(totals['proceeds']),
            f'cost_basis_{ccy}': str(totals['basis_removed']),
            f'taxable_pnl_{ccy}': str(totals['taxable_pnl']),
            f'taxfree_pnl_{ccy}': str(totals['taxfree_pnl']),
            f'total_pnl_{ccy}': str(totals['total_pnl']),
        })
    return _serialize_csv(headers=headers, rows=csv_rows, delimiter=delimiter)


def _format_setting_value(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if value is None:
        return ''
    return str(value)


def _build_rules_and_settings_csv(
        summary: Mapping[str, Any],
        filter_query: HistoryBaseEntryFilterQuery,
        ccy: str,
        delimiter: str,
) -> str:
    headers = (
        'section',
        'key',
        'value',
        'scope',
        'matched_events',
        f'pnl_impact_{ccy}',
        'notes',
    )
    csv_rows: list[dict[str, str]] = []

    def add_row(
            section: str,
            key: str,
            value: str,
            scope: str = '',
            matched_events: str = '',
            pnl_impact: str = '',
            notes: str = '',
    ) -> None:
        csv_rows.append({
            'section': section,
            'key': key,
            'value': value,
            'scope': scope,
            'matched_events': matched_events,
            f'pnl_impact_{ccy}': pnl_impact,
            'notes': notes,
        })

    from_ts = filter_query.timestamp_filter.from_ts if filter_query.timestamp_filter else None
    to_ts = filter_query.timestamp_filter.to_ts if filter_query.timestamp_filter else None
    add_row(
        'metadata',
        'period_start_utc',
        _format_utc_timestamp(from_ts) if from_ts is not None else '',
    )
    add_row(
        'metadata',
        'period_end_utc',
        _format_utc_timestamp(to_ts) if to_ts is not None else '',
    )
    add_row('metadata', 'exported_at_utc', _format_utc_timestamp(ts_now()))
    add_row('metadata', 'rotki_version', str(get_current_version().our_version))
    add_row('metadata', 'profit_currency', str(summary['profit_currency']))

    settings_snapshot = summary['settings']
    for setting_name in COST_BASIS_SETTINGS:
        add_row(
            'setting',
            setting_name,
            _format_setting_value(settings_snapshot.get(setting_name)),
        )

    health = summary['health']
    open_issues = health['open_data_issues']
    by_kind = open_issues.get('by_kind', {})
    issues_notes = ', '.join(f'{kind}={count}' for kind, count in sorted(by_kind.items()))
    add_row('data_health', 'stale', 'true' if health['stale'] else 'false')
    add_row('data_health', 'unpriced_events', str(summary['totals']['num_unpriced_events']))
    add_row('data_health', 'open_data_issues', str(open_issues['total']), notes=issues_notes)
    add_row('data_health', 'unruled_events', str(summary['unruled_events_count']))

    for rule in summary['applied_rules']:
        raw_scope = rule['scope']
        csv_scope = 'type' if raw_scope == PnlRuleScope.DEFAULT.value else raw_scope
        if raw_scope == PnlRuleScope.EVENT_OVERRIDE.value:
            rule_key = f"override #{rule['identifier']}"
            event_ids = rule.get('event_ids') or []
            rule_notes = f"event_ids={','.join(str(eid) for eid in event_ids)}" if event_ids else ''  # noqa: E501
        elif rule.get('counterparty'):
            rule_key = f"{rule['event_type']}/{rule['event_subtype']} ({rule['counterparty']})"
            rule_notes = ''
        else:
            rule_key = f"{rule['event_type']}/{rule['event_subtype']}"
            rule_notes = ''

        parts = [
            f"taxable={'true' if rule['taxable'] else 'false'}",
            f"cost_basis_pnl={'true' if rule['count_cost_basis_pnl'] else 'false'}",
            f"entire_spend={'true' if rule['count_entire_amount_spend'] else 'false'}",
        ]
        if rule.get('accounting_treatment'):
            parts.append(f"treatment={rule['accounting_treatment']}")
        add_row(
            section='rule',
            key=rule_key,
            value=', '.join(parts),
            scope=csv_scope,
            matched_events=str(rule['matched_events']),
            pnl_impact=str(rule['pnl_impact']),
            notes=rule_notes,
        )

    return _serialize_csv(headers=headers, rows=csv_rows, delimiter=delimiter)


def _build_acquisitions_and_transfers_csv(
        rows: Sequence[_CostBasisEventRow],
        ccy: str,
        location_paths: Mapping[LocationIdentifier, str],
        addressbook: Mapping[tuple[str, str], str],
        explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str],
        asset_cache: dict[str, tuple[str, bool]],
        delimiter: str,
) -> str:
    headers = (
        'event_id',
        'group_id',
        'timestamp_utc',
        'date',
        'event_type',
        'event_subtype',
        'counterparty',
        'location',
        'location_path',
        'account_label',
        'protocol',
        'asset_symbol',
        'asset_id',
        'direction',
        'amount',
        f'basis_per_unit_{ccy}',
        f'total_basis_{ccy}',
        'basis_source',
        'lot_ids',
        'tx_hash',
        'explorer_url',
        'notes',
    )
    csv_rows: list[dict[str, str]] = []
    for row in rows:
        if not _is_acquisition_or_transfer_row(row):
            continue

        ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        asset_symbol, _ = _resolve_asset_info(row.asset_id, asset_cache)
        tx_hash = _decode_tx_hash(row.entry_type, row.tx_ref, row.extra_data)
        explorer_url = build_explorer_tx_url(
            location=LocationIdentifier(row.location),
            tx_hash=tx_hash or None,
            explorers=explorers,
        )

        if row.direction == CostBasisDirection.RECEIVE.value:
            basis_unit = FVal(row.basis_per_unit) if row.basis_per_unit is not None else ZERO
            total_basis = row.amount * basis_unit
            basis_source = row.basis_source or ''
            lot_ids = row.lot_created_id or ''
        else:
            total_basis = FVal(row.basis_removed) if row.basis_removed is not None else ZERO
            basis_unit = total_basis / row.amount if row.amount > ZERO else ZERO
            basis_source = ''
            lot_ids = ','.join(dict.fromkeys(str(lot['lot_id']) for lot in row.lots_consumed))

        csv_rows.append({
            'event_id': str(row.event_identifier),
            'group_id': row.group_identifier,
            'timestamp_utc': _format_utc_timestamp(ts_sec),
            'date': _format_utc_date(ts_sec),
            'event_type': row.event_type.serialize(),
            'event_subtype': row.event_subtype.serialize(),
            'counterparty': row.counterparty or '',
            'location': row.location,
            'location_path': location_paths.get(LocationIdentifier(row.location), row.location),
            'account_label': _enrich_account_label(row.location, row.location_label, addressbook),
            'protocol': row.protocol or '',
            'asset_symbol': asset_symbol,
            'asset_id': row.asset_id,
            'direction': row.direction,
            'amount': str(row.amount),
            f'basis_per_unit_{ccy}': str(basis_unit),
            f'total_basis_{ccy}': str(total_basis),
            'basis_source': basis_source,
            'lot_ids': lot_ids,
            'tx_hash': tx_hash,
            'explorer_url': explorer_url,
            'notes': row.notes or '',
        })
    return _serialize_csv(headers=headers, rows=csv_rows, delimiter=delimiter)


def export_pnl_report(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        files: Collection[PnlExportFile] | None = None,
        directory_path: Path | None = None,
) -> PnlExportResult:
    """Export normalized, formula-free PnL report CSV(s) or ZIP archive.

    When `directory_path` is provided (Electron mode), writes each selected `.csv` file directly
    into `directory_path`. When `directory_path` is None (web mode), writes a temporary `.zip`
    archive (`rotki_pnl_<period>_<ccy>_<method>.zip`) when multiple files are selected, or a
    single temporary `<file>.csv` when exactly one file is selected.

    May raise:
    - InputError: if `files` is empty.
    - StaleCostBasisError: if materialized cost basis is stale.
    - CSVWriteError: if writing to disk fails.
    """
    requested = set(DEFAULT_PNL_EXPORT_FILES) if files is None else set(files)
    if len(requested) == 0:
        raise InputError('At least one file must be selected for export')

    ordered_files = [file_kind for file_kind in CANONICAL_EXPORT_ORDER if file_kind in requested]
    need_event_rows = bool(requested & {
        PnlExportFile.PNL_EVENTS,
        PnlExportFile.LOT_DISPOSALS,
        PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
    })

    with database.conn.read_ctx() as cursor:
        summary = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
        )
        if summary['health']['stale']:
            raise StaleCostBasisError(
                'Cost basis is stale and must be recalculated before exporting',
            )

        profit_currency = str(summary['profit_currency'])
        ccy = profit_currency.lower()
        method = str(summary['method']).lower()
        settings = database.get_settings(cursor)
        delimiter = settings.csv_export_delimiter
        explorers = get_transaction_explorers(settings.frontend_settings)
        rows = _load_cost_basis_rows(cursor, filter_query) if need_event_rows else []
        location_paths = DBLocations().display_paths(cursor) if need_event_rows else {}
        addressbook: dict[tuple[str, str], str] = (
            {
                (address, blockchain): name
                for address, name, blockchain in cursor.execute(
                    'SELECT address, name, blockchain FROM address_book',
                )
            }
            if need_event_rows else {}
        )
        acquisitions = (
            _load_acquisitions_metadata(cursor, rows)
            if PnlExportFile.LOT_DISPOSALS in requested else {}
        )
        rule_resolver = (
            RuleResolver(database, cursor=cursor)
            if requested & {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS} else None
        )

    asset_cache: dict[str, tuple[str, bool]] = {}
    fiat_cache: dict[str, bool] = {}
    rendered: dict[PnlExportFile, str] = {}
    for file_kind in ordered_files:
        if file_kind == PnlExportFile.PNL_EVENTS:
            assert rule_resolver is not None
            rendered[file_kind] = _build_pnl_events_csv(
                rows=rows,
                ccy=ccy,
                rule_resolver=rule_resolver,
                location_paths=location_paths,
                addressbook=addressbook,
                explorers=explorers,
                asset_cache=asset_cache,
                fiat_cache=fiat_cache,
                delimiter=delimiter,
            )
        elif file_kind == PnlExportFile.LOT_DISPOSALS:
            assert rule_resolver is not None
            rendered[file_kind] = _build_lot_disposals_csv(
                rows=rows,
                ccy=ccy,
                rule_resolver=rule_resolver,
                acquisitions=acquisitions,
                addressbook=addressbook,
                asset_cache=asset_cache,
                fiat_cache=fiat_cache,
                delimiter=delimiter,
            )
        elif file_kind == PnlExportFile.SUMMARY:
            rendered[file_kind] = _build_summary_csv(
                summary=summary,
                ccy=ccy,
                delimiter=delimiter,
            )
        elif file_kind == PnlExportFile.RULES_AND_SETTINGS:
            rendered[file_kind] = _build_rules_and_settings_csv(
                summary=summary,
                filter_query=filter_query,
                ccy=ccy,
                delimiter=delimiter,
            )
        elif file_kind == PnlExportFile.ACQUISITIONS_AND_TRANSFERS:
            rendered[file_kind] = _build_acquisitions_and_transfers_csv(
                rows=rows,
                ccy=ccy,
                location_paths=location_paths,
                addressbook=addressbook,
                explorers=explorers,
                asset_cache=asset_cache,
                delimiter=delimiter,
            )

    try:
        if directory_path is not None:
            directory_path.mkdir(parents=True, exist_ok=True)
            written_paths: list[Path] = []
            for file_kind in ordered_files:
                file_path = directory_path / f'{file_kind.value}.csv'
                file_path.write_text(rendered[file_kind], encoding='utf-8')
                written_paths.append(file_path)
            return PnlExportResult(
                paths=written_paths,
                download_path=None,
                download_name='',
                mimetype='',
            )

        temp_dir = Path(mkdtemp(prefix='rotki_pnl_'))
        if len(ordered_files) == 1:
            only_file = ordered_files[0]
            file_name = f'{only_file.value}.csv'
            file_path = temp_dir / file_name
            file_path.write_text(rendered[only_file], encoding='utf-8')
            return PnlExportResult(
                paths=[file_path],
                download_path=file_path,
                download_name=file_name,
                mimetype='text/csv',
            )

        period_slug = _format_period_slug(filter_query)
        zip_name = f'rotki_pnl_{period_slug}_{ccy}_{method}.zip'
        zip_path = temp_dir / zip_name
        with ZipFile(file=zip_path, mode='w', compression=ZIP_DEFLATED) as archive:
            for file_kind in ordered_files:
                archive.writestr(f'{file_kind.value}.csv', rendered[file_kind].encode('utf-8'))
        return PnlExportResult(
            paths=[zip_path],
            download_path=zip_path,
            download_name=zip_name,
            mimetype='application/zip',
        )
    except OSError as e:
        raise CSVWriteError(f'Failed to export PnL report CSV: {e!s}') from e
