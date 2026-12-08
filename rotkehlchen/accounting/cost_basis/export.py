"""Normalized, formula-free CSV and ZIP export for history-based PnL reports."""
import contextlib
import csv
import io
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast
from zipfile import ZIP_DEFLATED, ZipFile

from rotkehlchen.accounting.cost_basis.lots import CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import get_unprocessed_from_ts, load_lot_acquisitions
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    RULES_AND_SETTINGS_HEALTH_KEYS,
    RULES_AND_SETTINGS_METADATA_KEYS,
    CostBasisEventRow,
    PnlExportFile,
    PnlRuleScope,
    classify_pnl_event_category,
    format_rule_label,
    get_disposal_lots_and_amount,
    get_missing_lot_remainder,
    ignores_accounting_rule,
    includes_lot_disposals,
    is_acquisition_or_transfer_row,
    load_cost_basis_event_rows,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.accounting.export.csv import CSVWriteError
from rotkehlchen.accounting.export.explorers import (
    build_explorer_tx_url,
    get_transaction_explorers,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import AddressNotSupported, InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import AddressbookEntry, CostBasisMethod, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
    from typing import TextIO

    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.accounting_rules import RuleInformation
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.types import SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, BlockchainAddress

CANONICAL_EXPORT_ORDER: Final[tuple[PnlExportFile, ...]] = (
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.LOT_DISPOSALS,
    PnlExportFile.SUMMARY,
    PnlExportFile.RULES_AND_SETTINGS,
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
)

_EVENT_ROW_FILES: Final = frozenset({
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.LOT_DISPOSALS,
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
})
_COMMON_EVENT_FILES: Final = frozenset({
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
})
_SUMMARY_FILES: Final = frozenset({
    PnlExportFile.SUMMARY,
    PnlExportFile.RULES_AND_SETTINGS,
})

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

_FORMULA_PREFIXES: Final = ('=', '+', '-', '@', '\t', '\r', '\n')
_FORMULA_TRIGGER_CHARS: Final = ('=', '+', '-', '@')
_SAFE_FILENAME_RE: Final = re.compile(r'[^a-z0-9_-]+')
_ACB_METHOD: Final = CostBasisMethod.ACB.serialize()


class StaleCostBasisError(Exception):
    """Raised when exporting a PnL report while materialized cost basis is stale."""


class PnlExportResult(NamedTuple):
    """Output of a normalized PnL CSV/ZIP export."""
    paths: list[Path]
    download_path: Path | None
    download_name: str
    mimetype: str


def _sanitize_csv_text(value: str) -> str:
    """Neutralize leading spreadsheet formula triggers on non-numeric text cells."""
    if (
        value.startswith(_FORMULA_PREFIXES) or
        value.lstrip(' \t\r\n').startswith(_FORMULA_TRIGGER_CHARS)
    ):
        return f"'{value}"
    return value


def _sanitize_filename_token(value: str) -> str:
    """Restrict archive filename tokens to safe lowercase ASCII characters."""
    return _SAFE_FILENAME_RE.sub('_', value.lower()).strip('_') or 'unknown'


def _safe_utc_datetime(ts_sec: int) -> datetime | None:
    try:
        return datetime.fromtimestamp(ts_sec, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _format_utc_ts_and_date(ts_sec: int) -> tuple[str, str]:
    if (dt := _safe_utc_datetime(ts_sec)) is None:
        return str(ts_sec), ''
    ts_utc = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    return ts_utc, ts_utc[:10]


def _format_utc_timestamp(ts_sec: int) -> str:
    return _format_utc_ts_and_date(ts_sec)[0]


def _format_setting_value(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return '' if value is None else str(value)


def _format_period_slug(filter_query: HistoryBaseEntryFilterQuery) -> str:
    from_ts = filter_query.timestamp_filter.from_ts if filter_query.timestamp_filter else None
    to_ts = filter_query.timestamp_filter.to_ts if filter_query.timestamp_filter else None
    if from_ts is not None and to_ts is not None:
        start_dt = _safe_utc_datetime(from_ts)
        end_dt = _safe_utc_datetime(to_ts)
        if start_dt is not None and end_dt is not None:
            if (
                start_dt.year == end_dt.year and
                (start_dt.month, start_dt.day, start_dt.hour, start_dt.minute, start_dt.second) == (1, 1, 0, 0, 0) and  # noqa: E501
                (end_dt.month, end_dt.day, end_dt.hour, end_dt.minute, end_dt.second) == (12, 31, 23, 59, 59)  # noqa: E501
            ):
                return str(start_dt.year)
            return f'{start_dt.strftime("%Y%m%d")}_to_{end_dt.strftime("%Y%m%d")}'
        return f'{from_ts}_to_{to_ts}'
    if from_ts is not None:
        start_dt = _safe_utc_datetime(from_ts)
        return f'from_{start_dt.strftime("%Y%m%d") if start_dt is not None else from_ts}'
    if to_ts is not None:
        end_dt = _safe_utc_datetime(to_ts)
        return f'until_{end_dt.strftime("%Y%m%d") if end_dt is not None else to_ts}'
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
                if isinstance((val := parsed.get(key)), str) and val != '':
                    return val
    return ''


@dataclass
class _ExportContext:
    ccy: str
    delimiter: str
    rows: Sequence[CostBasisEventRow]
    summary: Mapping[str, Any] | None
    filter_query: HistoryBaseEntryFilterQuery
    rule_resolver: CostBasisRules | None
    location_paths: Mapping[LocationIdentifier, str]
    addressbook: Mapping[tuple[str, str], str]
    explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str]
    acquisitions: Mapping[str, Mapping[str, Any]]
    symbol_cache: dict[str, str] = field(default_factory=dict)
    fiat_cache: dict[str, bool] = field(default_factory=dict)
    account_label_cache: dict[tuple[str, str], str] = field(default_factory=dict)

    def resolve_asset_symbol(self, asset_id: str) -> str:
        """Resolve asset symbol and populate `fiat_cache` in a single `Asset` lookup."""
        if (symbol := self.symbol_cache.get(asset_id)) is not None:
            return symbol
        try:
            asset = Asset(asset_id)
            symbol, is_fiat = asset.symbol_or_name(), asset.is_fiat()
        except UnknownAsset:
            symbol, is_fiat = asset_id, False
        self.symbol_cache[asset_id] = symbol
        self.fiat_cache[asset_id] = is_fiat
        return symbol

    def resolve_rule_info(self, row: CostBasisEventRow) -> RuleInformation | None:
        """Resolve the effective accounting rule for `row`, honoring built-in rule exclusions."""
        if self.rule_resolver is None or ignores_accounting_rule(
            entry_type=row.entry_type,
            direction=row.direction,
            location=row.location,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            asset_id=row.asset_id,
        ):
            return None
        return self.rule_resolver.resolve_info(
            event_identifier=row.event_identifier,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            counterparty=row.counterparty,
        )

    def enrich_account_label(self, location: str, location_label: str | None) -> str:
        if not location_label:
            return ''
        cache_key = (location, location_label)
        if (cached := self.account_label_cache.get(cache_key)) is not None:
            return cached

        name: str | None = None
        with contextlib.suppress(KeyError):
            name = self.addressbook.get((location_label, location_to_chain(location).value))

        if name is None:
            with contextlib.suppress(AddressNotSupported):
                ecosystem_key = AddressbookEntry.get_ecosystem_key_by_address(
                    cast('BlockchainAddress', location_label),
                )
                name = self.addressbook.get((location_label, ecosystem_key))

        enriched = f'{location_label} [{name}]' if name else location_label
        self.account_label_cache[cache_key] = enriched
        return enriched

    def common_event_parts(
            self,
            row: CostBasisEventRow,
            *,
            amount: FVal | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Build shared `(leading, middle, trailing)` sanitized CSV cells for an event row."""
        ts_utc, date_str = _format_utc_ts_and_date(ts_ms_to_sec(TimestampMS(row.timestamp_ms)))
        asset_symbol = self.resolve_asset_symbol(row.asset_id)
        tx_hash = _decode_tx_hash(row.entry_type, row.tx_ref, row.extra_data)
        location_id = LocationIdentifier(row.location)
        explorer_url = build_explorer_tx_url(
            location=location_id,
            tx_hash=tx_hash or None,
            explorers=self.explorers,
        )
        leading = (
            str(row.event_identifier),
            _sanitize_csv_text(row.group_identifier),
            ts_utc,
            date_str,
        )
        middle = (
            row.event_type.serialize(),
            row.event_subtype.serialize(),
            _sanitize_csv_text(row.counterparty or ''),
            _sanitize_csv_text(row.location),
            _sanitize_csv_text(self.location_paths.get(location_id, row.location)),
            _sanitize_csv_text(self.enrich_account_label(row.location, row.location_label)),
            _sanitize_csv_text(row.protocol or ''),
            _sanitize_csv_text(asset_symbol),
            _sanitize_csv_text(row.asset_id),
            row.direction,
            str(row.amount if amount is None else amount),
        )
        trailing = (
            _sanitize_csv_text(tx_hash),
            _sanitize_csv_text(explorer_url),
            _sanitize_csv_text(row.notes or ''),
        )
        return leading, middle, trailing


def _get_disposal_lots_and_amount(row: CostBasisEventRow) -> tuple[list[dict[str, Any]], FVal]:
    return get_disposal_lots_and_amount(
        entry_type=row.entry_type,
        direction=row.direction,
        is_taxable=row.is_taxable,
        amount=row.amount,
        lots_consumed=row.lots_consumed,
    )


def _compute_tax_status(
        row: CostBasisEventRow,
        rule: BaseEventSettings | None,
        fiat_cache: dict[str, bool],
        disposal_lots: Sequence[dict[str, Any]],
        disposal_amount: FVal,
) -> str:
    if row.realized_pnl is None:
        return 'unpriced'
    if row.direction == CostBasisDirection.RECEIVE.value:
        return 'taxable'

    counts_cost_basis = includes_lot_disposals(
        rule=rule,
        proceeds=row.proceeds,
        realized_pnl=row.realized_pnl,
        is_swap_fee_override=row.swap_out_event_id is not None,
        counts_cost_basis=row.counts_cost_basis,
    )
    if not counts_cost_basis:
        return 'taxable'

    missing_amount = get_missing_lot_remainder(
        asset_identifier=row.asset_id,
        event_amount=disposal_amount,
        consumed_lots=disposal_lots,
        rule=rule,
        fiat_cache=fiat_cache,
        counts_cost_basis=True,
    )
    has_taxable = (
        any(lot.get('taxable', True) for lot in disposal_lots) or
        missing_amount > ZERO
    )
    has_taxfree = any(not lot.get('taxable', True) for lot in disposal_lots)
    if has_taxfree and (has_taxable or FVal(row.realized_pnl) != ZERO):
        return 'mixed'
    return 'tax_free' if has_taxfree else 'taxable'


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


def _resolve_spend_pnl_flags(
        row: CostBasisEventRow,
        rule_info: RuleInformation | None,
) -> tuple[bool, bool]:
    """Determine `(counts_cost_basis, count_entire_amount_spend)` for a priced taxable spend."""
    assert row.proceeds is not None and row.realized_pnl is not None
    if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
        return True, True

    event_proceeds = FVal(row.proceeds)
    event_basis = ZERO if row.basis_removed is None else FVal(row.basis_removed)
    expected_total = FVal(row.realized_pnl) + (
        ZERO if row.taxfree_pnl is None else FVal(row.taxfree_pnl)
    )
    persisted_counts = row.counts_cost_basis

    candidate: tuple[bool, bool] | None = None
    if row.swap_out_event_id is not None:
        candidate = (True, False)
    elif rule_info is not None:
        rule_candidate = (
            rule_info.rule.taxable and rule_info.rule.count_cost_basis_pnl,
            rule_info.rule.taxable and rule_info.rule.count_entire_amount_spend,
        )
        if persisted_counts is None or rule_candidate[0] == persisted_counts:
            candidate = rule_candidate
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

    if persisted_counts is not False:
        if expected_total == event_proceeds - event_basis:
            return True, False
        if expected_total == -event_basis and event_proceeds != ZERO:
            return True, True
    if (
        persisted_counts is not True and
        expected_total == -event_proceeds and
        event_basis != event_proceeds
    ):
        return False, True

    return (True, False) if candidate is None else candidate


def _iter_pnl_events_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if is_acquisition_or_transfer_row(row.is_taxable):
            continue

        rule_info = ctx.resolve_rule_info(row)
        rule = None if rule_info is None else rule_info.rule
        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
        )
        is_receive = row.direction == CostBasisDirection.RECEIVE.value
        disposal_lots, disposal_amount = (
            ([], row.amount) if is_receive else _get_disposal_lots_and_amount(row)
        )
        leading, middle, trailing = ctx.common_event_parts(row, amount=disposal_amount)

        if row.realized_pnl is None:
            unit_price_str = proceeds_str = taxable_pnl_str = taxfree_pnl_str = total_pnl_str = ''
        else:
            realized_val = FVal(row.realized_pnl)
            taxfree_val = ZERO if row.taxfree_pnl is None else FVal(row.taxfree_pnl)
            taxable_pnl_str = str(realized_val)
            taxfree_pnl_str = str(taxfree_val)
            total_pnl_str = str(realized_val + taxfree_val)
            if is_receive:
                unit_price_str = '' if row.basis_per_unit is None else str(FVal(row.basis_per_unit))  # noqa: E501
                proceeds_str = taxable_pnl_str
            elif row.proceeds is not None:
                proceeds_val = FVal(row.proceeds)
                proceeds_str = str(proceeds_val)
                unit_price_str = str(proceeds_val / disposal_amount) if disposal_amount > ZERO else ''  # noqa: E501
            else:
                proceeds_str = unit_price_str = ''

        if is_receive:
            cost_basis_str, lots_count_str, basis_source_str = '0', '0', row.basis_source or ''
        else:
            if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
                cost_basis_str = str(sum(
                    (
                        FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit'])
                        for lot in disposal_lots
                    ),
                    start=ZERO,
                ))
            else:
                cost_basis_str = '0' if row.basis_removed is None else str(FVal(row.basis_removed))
            lots_count_str, basis_source_str = str(len(disposal_lots)), ''

        yield (
            *leading,
            category.value,
            *middle,
            unit_price_str,
            proceeds_str,
            cost_basis_str,
            taxable_pnl_str,
            taxfree_pnl_str,
            total_pnl_str,
            _compute_tax_status(
                row=row,
                rule=rule,
                fiat_cache=ctx.fiat_cache,
                disposal_lots=disposal_lots,
                disposal_amount=disposal_amount,
            ),
            lots_count_str,
            basis_source_str,
            _sanitize_csv_text(format_rule_label(rule_info)),
            *trailing,
        )


def _iter_lot_disposals_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if (
            row.direction != CostBasisDirection.SPEND.value or
            row.is_taxable != 1 or
            row.proceeds is None or
            row.realized_pnl is None
        ):
            continue

        rule_info = ctx.resolve_rule_info(row)
        rule = None if rule_info is None else rule_info.rule
        if not includes_lot_disposals(
            rule=rule,
            proceeds=row.proceeds,
            realized_pnl=row.realized_pnl,
            is_swap_fee_override=row.swap_out_event_id is not None,
            counts_cost_basis=row.counts_cost_basis,
        ):
            continue

        disposal_lots, disposal_amount = _get_disposal_lots_and_amount(row)
        missing_amount = get_missing_lot_remainder(
            asset_identifier=row.asset_id,
            event_amount=disposal_amount,
            consumed_lots=disposal_lots,
            rule=rule,
            fiat_cache=ctx.fiat_cache,
            counts_cost_basis=True,
        )
        if len(disposal_lots) == 0 and missing_amount == ZERO:
            continue

        counts_cost_basis, count_entire_amount_spend = _resolve_spend_pnl_flags(row, rule_info)
        disposal_ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        disposal_ts_utc, disposal_date = _format_utc_ts_and_date(disposal_ts_sec)
        prefix = (
            str(row.event_identifier),
            _sanitize_csv_text(row.group_identifier),
            disposal_ts_utc,
            disposal_date,
            _sanitize_csv_text(row.location),
            _sanitize_csv_text(ctx.enrich_account_label(row.location, row.location_label)),
            _sanitize_csv_text(row.protocol or ''),
            _sanitize_csv_text(ctx.resolve_asset_symbol(row.asset_id)),
            _sanitize_csv_text(row.asset_id),
        )
        event_proceeds = FVal(row.proceeds)
        unit_price = event_proceeds / disposal_amount if disposal_amount > ZERO else ZERO
        is_acb = row.method == _ACB_METHOD

        entries: list[tuple[dict[str, Any] | None, FVal]] = [
            (lot, FVal(lot['amount_consumed'])) for lot in disposal_lots
        ]
        if missing_amount > ZERO:
            entries.append((None, missing_amount))

        total_entries_amount = sum((amt for _, amt in entries), start=ZERO)
        use_remainder_on_last = total_entries_amount == disposal_amount
        allocated_proceeds = ZERO
        last_idx = len(entries) - 1

        for idx, (lot, lot_amount) in enumerate(entries):
            if idx == last_idx and use_remainder_on_last:
                lot_proceeds = event_proceeds - allocated_proceeds
            else:
                lot_proceeds = lot_amount * unit_price
                allocated_proceeds += lot_proceeds

            if lot is None:
                lot_basis_per_unit = lot_cost_basis = ZERO
                acq_fields = ('missing_lot', '', '', '', '', '', 'missing_basis')
                row_taxable = True
            else:
                lot_id = str(lot['lot_id'])
                acquired_ts_sec = int(lot['acquired_at'])
                acquired_ts_utc, acquired_date = _format_utc_ts_and_date(acquired_ts_sec)
                lot_basis_per_unit = FVal(lot['basis_per_unit'])
                lot_cost_basis = lot_amount * lot_basis_per_unit
                lot_taxable = bool(lot['taxable'])
                acq = ctx.acquisitions.get(lot_id)
                acq_loc = LocationIdentifier(acq['location']) if acq is not None else None
                acq_location = '' if acq_loc is None else _sanitize_csv_text(acq_loc)
                acq_label = (
                    '' if acq_loc is None or acq is None
                    else _sanitize_csv_text(ctx.enrich_account_label(acq_loc, acq['location_label']))  # noqa: E501
                )
                holding_days = '' if is_acb else str((disposal_ts_sec - acquired_ts_sec) // DAY_IN_SECONDS)  # noqa: E501
                is_mixed_expense = (
                    not lot_taxable and count_entire_amount_spend and lot_proceeds != ZERO
                )
                term = 'mixed' if is_mixed_expense else ('taxable' if lot_taxable else 'tax_free')
                row_taxable = lot_taxable or is_mixed_expense
                acq_fields = (
                    _sanitize_csv_text(lot_id),
                    acquired_ts_utc,
                    acquired_date,
                    acq_location,
                    acq_label,
                    holding_days,
                    term,
                )

            lot_pnl = _lot_realized_pnl(
                lot_proceeds=lot_proceeds,
                lot_cost_basis=lot_cost_basis,
                counts_cost_basis=counts_cost_basis,
                count_entire_amount_spend=count_entire_amount_spend,
            )
            yield (
                *prefix,
                str(lot_amount),
                *acq_fields,
                str(lot_basis_per_unit),
                str(lot_cost_basis),
                str(lot_proceeds),
                str(lot_pnl),
                _format_setting_value(row_taxable),
                row.method,
            )


def _iter_summary_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    assert ctx.summary is not None
    breakdowns = ctx.summary['breakdowns']
    for section in ('by_category', 'by_asset', 'by_location', 'by_month'):
        for item in breakdowns[section]:
            yield (
                section,
                _sanitize_csv_text(str(item['key'])),
                str(item['num_events']),
                str(item['num_unpriced_events']),
                str(item['proceeds']),
                str(item['basis_removed']),
                str(item['realized_pnl']),
                str(item['taxfree_pnl']),
                str(item['total_pnl']),
            )

    totals = ctx.summary['totals']
    if totals['num_events'] > 0:
        yield (
            'grand_total',
            'total',
            str(totals['num_events']),
            str(totals['num_unpriced_events']),
            str(totals['proceeds']),
            str(totals['basis_removed']),
            str(totals['taxable_pnl']),
            str(totals['taxfree_pnl']),
            str(totals['total_pnl']),
        )


def _iter_rules_and_settings_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    assert ctx.summary is not None
    summary = ctx.summary
    tf = ctx.filter_query.timestamp_filter
    from_ts = tf.from_ts if tf else None
    to_ts = tf.to_ts if tf else None

    metadata_values = (
        _format_utc_timestamp(from_ts) if from_ts is not None else '',
        _format_utc_timestamp(to_ts) if to_ts is not None else '',
        _format_utc_timestamp(ts_now()),
        str(get_current_version().our_version),
        _sanitize_csv_text(str(summary['profit_currency'])),
    )
    for key, value in zip(RULES_AND_SETTINGS_METADATA_KEYS, metadata_values, strict=True):
        yield ('metadata', key, value, '', '', '', '')

    settings_snapshot = summary['settings']
    for setting_name in COST_BASIS_SETTINGS:
        yield (
            'setting',
            setting_name,
            _sanitize_csv_text(_format_setting_value(settings_snapshot.get(setting_name))),
            '',
            '',
            '',
            '',
        )

    health = summary['health']
    open_issues = health['open_data_issues']
    issues_notes = ', '.join(
        f'{kind}={count}' for kind, count in sorted(open_issues.get('by_kind', {}).items())
    )
    health_values = (
        (_format_setting_value(bool(health['stale'])), ''),
        (str(summary['totals']['num_unpriced_events']), ''),
        (str(open_issues['total']), issues_notes),
        (str(summary['unruled_events_count']), ''),
    )
    for key, (value, notes) in zip(RULES_AND_SETTINGS_HEALTH_KEYS, health_values, strict=True):
        yield ('data_health', key, value, '', '', '', notes)

    for rule in summary['applied_rules']:
        raw_scope = rule['scope']
        csv_scope = 'type' if raw_scope == PnlRuleScope.DEFAULT.value else raw_scope
        rule_notes = ''
        if raw_scope == PnlRuleScope.EVENT_OVERRIDE.value:
            rule_key = f"override #{rule['identifier']}"
            if event_ids := rule.get('event_ids'):
                rule_notes = f"event_ids={','.join(str(eid) for eid in event_ids)}"
        elif rule.get('counterparty'):
            rule_key = f"{rule['event_type']}/{rule['event_subtype']} ({rule['counterparty']})"
        else:
            rule_key = f"{rule['event_type']}/{rule['event_subtype']}"

        parts = [
            f"taxable={_format_setting_value(bool(rule['taxable']))}",
            f"cost_basis_pnl={_format_setting_value(bool(rule['count_cost_basis_pnl']))}",
            f"entire_spend={_format_setting_value(bool(rule['count_entire_amount_spend']))}",
        ]
        if rule.get('accounting_treatment'):
            parts.append(f"treatment={rule['accounting_treatment']}")
        yield (
            'rule',
            _sanitize_csv_text(rule_key),
            ', '.join(parts),
            csv_scope,
            str(rule['matched_events']),
            str(rule['pnl_impact']),
            _sanitize_csv_text(rule_notes),
        )


def _iter_acquisitions_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if not is_acquisition_or_transfer_row(row.is_taxable):
            continue

        leading, middle, trailing = ctx.common_event_parts(row)
        if row.direction == CostBasisDirection.RECEIVE.value:
            if row.basis_per_unit is None:
                basis_unit_str = total_basis_str = ''
            else:
                basis_unit = FVal(row.basis_per_unit)
                basis_unit_str = str(basis_unit)
                total_basis_str = str(row.amount * basis_unit)
            basis_source = row.basis_source or ''
            lot_ids = row.lot_created_id or ''
        else:
            if row.basis_removed is None:
                basis_unit_str = total_basis_str = ''
            else:
                total_basis = FVal(row.basis_removed)
                total_basis_str = str(total_basis)
                basis_unit_str = str(total_basis / row.amount) if row.amount > ZERO else ''
            basis_source = ''
            lot_ids = ','.join(dict.fromkeys(
                str(lot['lot_id']) for lot in row.lots_consumed if 'lot_id' in lot
            ))

        yield (
            *leading,
            *middle,
            basis_unit_str,
            total_basis_str,
            basis_source,
            _sanitize_csv_text(lot_ids),
            *trailing,
        )


_COMMON_PREFIX_HEADERS: Final = ('event_id', 'group_id', 'timestamp_utc', 'date')
_COMMON_MIDDLE_HEADERS: Final = (
    'event_type', 'event_subtype', 'counterparty', 'location', 'location_path', 'account_label',
    'protocol', 'asset_symbol', 'asset_id', 'direction', 'amount',
)
_COMMON_SUFFIX_HEADERS: Final = ('tx_hash', 'explorer_url', 'notes')

_CSV_SPEC: Final[dict[
    PnlExportFile,
    tuple[tuple[str, ...], Callable[[_ExportContext], Iterator[tuple[str, ...]]]],
]] = {
    PnlExportFile.PNL_EVENTS: (
        (
            *_COMMON_PREFIX_HEADERS, 'category', *_COMMON_MIDDLE_HEADERS,
            'unit_price_{ccy}', 'proceeds_{ccy}', 'cost_basis_{ccy}',
            'taxable_pnl_{ccy}', 'taxfree_pnl_{ccy}', 'total_pnl_{ccy}',
            'tax_status', 'lots_count', 'basis_source', 'rule_applied',
            *_COMMON_SUFFIX_HEADERS,
        ),
        _iter_pnl_events_rows,
    ),
    PnlExportFile.LOT_DISPOSALS: (
        (
            'disposal_event_id', 'group_id', 'disposal_timestamp_utc', 'disposal_date',
            'location', 'account_label', 'protocol', 'asset_symbol', 'asset_id',
            'amount_disposed', 'acquired_event_id', 'acquired_timestamp_utc', 'acquired_date',
            'acquired_location', 'acquired_account_label', 'holding_days', 'term',
            'basis_per_unit_{ccy}', 'cost_basis_{ccy}', 'proceeds_{ccy}',
            'realized_pnl_{ccy}', 'taxable', 'method',
        ),
        _iter_lot_disposals_rows,
    ),
    PnlExportFile.SUMMARY: (
        (
            'section', 'key', 'events', 'unpriced_events',
            'proceeds_{ccy}', 'cost_basis_{ccy}',
            'taxable_pnl_{ccy}', 'taxfree_pnl_{ccy}', 'total_pnl_{ccy}',
        ),
        _iter_summary_rows,
    ),
    PnlExportFile.RULES_AND_SETTINGS: (
        ('section', 'key', 'value', 'scope', 'matched_events', 'pnl_impact_{ccy}', 'notes'),
        _iter_rules_and_settings_rows,
    ),
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS: (
        (
            *_COMMON_PREFIX_HEADERS, *_COMMON_MIDDLE_HEADERS,
            'basis_per_unit_{ccy}', 'total_basis_{ccy}', 'basis_source', 'lot_ids',
            *_COMMON_SUFFIX_HEADERS,
        ),
        _iter_acquisitions_rows,
    ),
}


def _write_csv_file(file_kind: PnlExportFile, ctx: _ExportContext, stream: TextIO) -> None:
    header_templates, rows_fn = _CSV_SPEC[file_kind]
    writer = csv.writer(
        stream,
        delimiter=ctx.delimiter,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator='\r\n',
    )
    writer.writerow(tuple(col.format(ccy=ctx.ccy) for col in header_templates))
    writer.writerows(rows_fn(ctx))


def _write_csv_path(path: Path, file_kind: PnlExportFile, ctx: _ExportContext) -> None:
    with path.open('w', encoding='utf-8', newline='') as f:
        _write_csv_file(file_kind, ctx, f)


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
    ordered_files = [file_kind for file_kind in CANONICAL_EXPORT_ORDER if file_kind in requested]
    if len(ordered_files) == 0:
        raise InputError('At least one file must be selected for export')

    need_event_rows = bool(requested & _EVENT_ROW_FILES)
    need_common_parts = bool(requested & _COMMON_EVENT_FILES)
    need_summary = bool(requested & _SUMMARY_FILES)

    with database.conn.read_snapshot_ctx() as cursor:
        if (unprocessed_from_ts := get_unprocessed_from_ts(cursor=cursor, database=database)) is not None:  # noqa: E501
            raise StaleCostBasisError(
                'Cost basis is stale and must be recalculated before exporting',
            )

        settings = database.get_settings(cursor)
        ccy = settings.main_currency.serialize().lower()
        method = settings.cost_basis_method.serialize().lower()
        explorers = get_transaction_explorers(settings.frontend_settings) if need_common_parts else {}  # noqa: E501
        rule_resolver = (
            CostBasisRules(database=database, cursor=cursor)
            if need_summary or (requested & {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS})  # noqa: E501
            else None
        )
        rows = load_cost_basis_event_rows(cursor, filter_query) if need_event_rows else []
        summary: Mapping[str, Any] | None = (
            query_pnl_report_summary(
                database=database,
                filter_query=filter_query,
                cursor=cursor,
                settings=settings,
                rule_resolver=rule_resolver,
                rows=rows if need_event_rows else None,
                unprocessed_from_ts=unprocessed_from_ts,
            )
            if need_summary else None
        )
        location_paths = DBLocations().display_paths(cursor) if need_common_parts else {}
        addressbook: dict[tuple[str, str], str] = (
            {
                (address, blockchain): name
                for address, name, blockchain in cursor.execute(
                    'SELECT address, name, blockchain FROM address_book',
                )
            }
            if need_event_rows else {}
        )
        acquisitions: dict[str, dict[str, Any]] = (
            load_lot_acquisitions(
                cursor=cursor,
                lot_ids=(
                    lot['lot_id']
                    for row in rows
                    if row.direction == CostBasisDirection.SPEND.value and row.is_taxable == 1
                    for lot in row.lots_consumed
                    if isinstance(lot.get('lot_id'), str)
                ),
            )
            if PnlExportFile.LOT_DISPOSALS in requested else {}
        )

    ctx = _ExportContext(
        ccy=ccy,
        delimiter=settings.csv_export_delimiter,
        rows=rows,
        summary=summary,
        filter_query=filter_query,
        rule_resolver=rule_resolver,
        location_paths=location_paths,
        addressbook=addressbook,
        explorers=explorers,
        acquisitions=acquisitions,
    )

    temp_dir: Path | None = None
    try:
        if directory_path is not None:
            directory_path.mkdir(parents=True, exist_ok=True)
            written_paths: list[Path] = []
            for file_kind in ordered_files:
                file_path = directory_path / f'{file_kind.value}.csv'
                _write_csv_path(file_path, file_kind, ctx)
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
            _write_csv_path(file_path, only_file, ctx)
            return PnlExportResult(
                paths=[file_path],
                download_path=file_path,
                download_name=file_name,
                mimetype='text/csv',
            )

        period_slug = _format_period_slug(filter_query)
        zip_name = (
            f'rotki_pnl_{period_slug}_'
            f'{_sanitize_filename_token(ccy)}_{_sanitize_filename_token(method)}.zip'
        )
        zip_path = temp_dir / zip_name
        with ZipFile(file=zip_path, mode='w', compression=ZIP_DEFLATED) as archive:
            for file_kind in ordered_files:
                with (
                    archive.open(f'{file_kind.value}.csv', mode='w') as raw_entry,
                    io.TextIOWrapper(raw_entry, encoding='utf-8', newline='') as text_entry,
                ):
                    _write_csv_file(file_kind, ctx, text_entry)
        return PnlExportResult(
            paths=[zip_path],
            download_path=zip_path,
            download_name=zip_name,
            mimetype='application/zip',
        )
    except BaseException as e:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if isinstance(e, OSError):
            raise CSVWriteError(f'Failed to export PnL report CSV: {e!s}') from e
        raise
