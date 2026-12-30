"""Normalized, formula-free CSV and ZIP export for history-based PnL reports.

CSV contract:
- Monetary columns use the user's lowercase profit currency suffix `{ccy}` and emit raw
  unformatted decimal strings (empty string `''` means unknown/unpriced; `'0'` means exact zero).
- Text columns neutralize leading spreadsheet formula triggers (`=`, `+`, `-`, `@`, `\\t`, `\\r`,
  `\\n`, or leading whitespace before `=+-@`) by prefixing `'`.
- Linking keys: `pnl_events.event_id` == `lot_disposals.disposal_event_id`;
  `lot_disposals.acquired_event_id` references the origin acquisition `event_id` (or
  `'missing_lot'` when no acquisition lot covered that portion).
- Reconciliation policy:
  - In `pnl_events.csv`, `proceeds_{ccy}` reports recognized proceeds (`'0'` for expense-only
    spends and fiat fees where `count_cost_basis_pnl=False`, while `unit_price_{ccy}` and
    `expense_{ccy}` retain the market valuation). In `summary.csv`, `proceeds_{ccy}` also leaves
    out entire-amount spends (`count_cost_basis_pnl=True, count_entire_amount_spend=True`) whose
    `proceeds_{ccy}` and `expense_{ccy}` cancel out in net PnL, keeping
    `proceeds - basis_consumed == total_pnl` on the summary (which has no `expense_{ccy}` column).
  - `basis_consumed_{ccy}` is the inventory lot basis removed (matching `summary.csv`
    `basis_consumed_{ccy}`), `cost_basis_{ccy}` is the portion actually deducted in PnL (`'0'`
    for expense-only spends and fiat fees, matching `lot_disposals.csv` `cost_basis_{ccy}`), and
    `expense_{ccy}` is the full-spend deduction. Every priced row satisfies
    `proceeds - cost_basis - expense == total_pnl`.
  - Across `lot_disposals.csv` rows for a disposal, column sums equal the materialized
    `pnl_events.csv` row identically (`==`) for `amount_disposed`, `proceeds_{ccy}`,
    `cost_basis_{ccy}`, `expense_{ccy}`, `taxable_pnl_{ccy}`, and `taxfree_pnl_{ccy}`, and every
    row satisfies `taxable_pnl_{ccy} + taxfree_pnl_{ccy} == total_pnl_{ccy}` identically.
  - Because the last lot absorbs any 78-digit `Decimal` rounding residual needed to reconcile
    `taxable_pnl` and `taxfree_pnl` sums, on non-terminating rates the last lot's
    `proceeds - cost_basis - expense` and `sum(lot_total_pnl)` vs `pnl_events.total_pnl` can
    differ by a few ULPs relative to magnitude (78 significant digits).
- `summary.csv` sections (`by_category`, `by_asset`, `by_location`, `by_account`, `by_month`,
  `grand_total`) are alternative rollups and must NOT be summed across sections.
  Optional `by_holding_period` rows cover the capital component before expense deductions.
"""
import contextlib
import csv
import errno
import io
import json
import re
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast
from zipfile import ZIP_DEFLATED, ZipFile

from rotkehlchen.accounting.cost_basis.disposals import (
    HoldingPeriod,
    HoldingTerm,
    allocate_lot_amounts,
    disposal_entries,
    holding_period_amounts,
)
from rotkehlchen.accounting.cost_basis.lots import BasisSource, CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import (
    get_unprocessed_from_ts,
    is_internal_transfer_spend,
    resolve_cost_basis_row_rule,
)
from rotkehlchen.accounting.cost_basis.report import (
    BUILTIN_RULE_LABEL,
    DEFAULT_PNL_EXPORT_FILES,
    RULES_AND_SETTINGS_HEALTH_KEYS,
    RULES_AND_SETTINGS_METADATA_KEYS,
    UNKNOWN_MONTH_KEY,
    AcquisitionMovementType,
    CostBasisEventRow,
    PnlEventCategory,
    PnlExportFile,
    PnlRuleScope,
    UnpricedBasis,
    classify_pnl_event_category,
    get_disposal_lot_coverage,
    get_disposal_lots_and_amount,
    get_eth2_nontaxable_slashing_loss,
    has_eth2_slashing_principal_spend,
    ignores_accounting_rule,
    includes_lot_disposals,
    is_acquisition_or_transfer_row,
    is_valid_csv_delimiter,
    load_cost_basis_event_rows,
    parse_incomplete_swap_leg_ids,
    query_pnl_report_summary,
    query_unpriced_basis,
    resolve_effective_rule_label,
)
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.accounting.export.csv import CSVWriteError
from rotkehlchen.accounting.export.explorers import (
    build_explorer_tx_url,
    get_transaction_explorers,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2, UNKNOWN_VALIDATOR_INDEX
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.filtering import (
    DBAmountRangeFilter,
    DBAssetFilter,
    DBEqualsFilter,
    DBExcludedLocationsFilter,
    DBFilter,
    DBFullyIgnoredGroupsFilter,
    DBIgnoredActionsFilter,
    DBIgnoreValuesFilter,
    DBLocationFilter,
    DBMultiBytesFilter,
    DBMultiIntegerFilter,
    DBMultiStringFilter,
    DBNestedFilter,
    DBNullFilter,
    DBSubStringFilter,
    DBTimestampFilter,
    DBUntrackedWithdrawalsFilter,
    HistoryEventStateMarkersJoinsFilter,
)
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import AddressNotSupported, InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind
from rotkehlchen.history.events.structures.auto_notes import resolve_auto_notes
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import AddressbookEntry, CostBasisMethod, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
    from typing import TextIO

    from rotkehlchen.db.accounting_rules import RuleInformation
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.types import SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, BlockchainAddress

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
_AVERAGE_COST_METHODS: Final = frozenset(
    method.serialize() for method in CostBasisMethod if method.uses_average_cost
)
_FRANCE_METHOD: Final = CostBasisMethod.FRANCE.serialize()
_NARROW_ISSUE_EVENT_ID_LIMIT: Final = 500
_CATEGORY_LABELS: Final[dict[str, str]] = {
    PnlEventCategory.DISPOSAL.value: 'Disposal',
    PnlEventCategory.STAKING_REWARD.value: 'Staking Reward',
    PnlEventCategory.INCOME.value: 'Income',
    PnlEventCategory.FEE.value: 'Fee',
}


class StaleCostBasisError(Exception):
    """Raised when exporting a PnL report while materialized cost basis is stale."""


class PnlExportResult(NamedTuple):
    """Output of a normalized PnL CSV/ZIP export."""
    paths: list[Path]
    download_path: Path | None
    download_name: str
    mimetype: str


def _validate_csv_delimiter(delimiter: str) -> str:
    if not is_valid_csv_delimiter(delimiter):
        raise InputError(
            'Configured csv_export_delimiter must be a single character (not a quote or newline)',
        )
    return delimiter


def _sanitize_csv_text(value: str) -> str:
    """Neutralize leading spreadsheet formula triggers on non-numeric text cells."""
    if not value:
        return ''
    if (
        value.startswith(_FORMULA_PREFIXES) or
        value.lstrip(' \t\r\n').startswith(_FORMULA_TRIGGER_CHARS)
    ):
        return f"'{value}"
    return value


def _sanitize_filename_token(value: str) -> str:
    """Restrict archive/directory filename tokens to safe lowercase ASCII characters."""
    return _SAFE_FILENAME_RE.sub('_', value.lower()).strip('_') or 'unknown'


def _safe_utc_datetime(ts_sec: int) -> datetime | None:
    try:
        return datetime.fromtimestamp(ts_sec, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _format_utc_ts_and_date(
        ts_sec: int,
        ms: int = 0,
        *,
        include_ms: bool = True,
) -> tuple[str, str]:
    if (dt := _safe_utc_datetime(ts_sec)) is None:
        return (f'{ts_sec}.{ms:03d}' if include_ms else str(ts_sec)), ''
    date_str = f'{dt.year:04d}-{dt.month:02d}-{dt.day:02d}'
    frac = f'.{ms:03d}' if include_ms else ''
    return f'{date_str}T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}{frac}Z', date_str


def _format_utc_timestamp(ts_sec: int) -> str:
    return _format_utc_ts_and_date(ts_sec, include_ms=False)[0]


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


_SOLANA_SIGNATURE_BYTE_LEN: Final = 64


def _format_bytes_filter_value(column: str, value: bytes) -> str:
    """Serialize a bytes filter binding in the format accepted by the API."""
    if column == 'tx_ref' and len(value) == _SOLANA_SIGNATURE_BYTE_LEN:
        try:
            return str(Signature.from_bytes(value))
        except ValueError:
            return value.hex()
    return value.hex()


def _format_db_filter(db_filter: DBFilter) -> str | None:
    """Format a single `DBFilter` (recursing into nested filters) into a reproducible scope string."""  # noqa: E501
    if isinstance(
        db_filter,
        (
            DBTimestampFilter,
            DBIgnoredActionsFilter,
            DBUntrackedWithdrawalsFilter,
            DBFullyIgnoredGroupsFilter,
        ),
    ):
        return None
    if isinstance(db_filter, DBNestedFilter):
        sub_parts = [
            part for sub in db_filter.filters
            if (part := _format_db_filter(sub)) is not None
        ]
        if not sub_parts:
            return None
        if len(sub_parts) == 1:
            return sub_parts[0]
        joiner = ' AND ' if db_filter.and_op else ' OR '
        return f'({joiner.join(sub_parts)})'
    if isinstance(db_filter, DBAssetFilter):
        return f'asset={db_filter.asset.identifier}'
    if isinstance(db_filter, DBLocationFilter):
        return f'location={db_filter.location} ({db_filter.scope.value})'
    if isinstance(db_filter, DBExcludedLocationsFilter):
        locs = ','.join(sorted(str(loc) for loc in db_filter.locations))
        return f'excluded_locations={locs} ({db_filter.scope.value})'
    if isinstance(db_filter, DBMultiBytesFilter):
        vals = ','.join(sorted(
            _format_bytes_filter_value(db_filter.column, v) for v in db_filter.values
        ))
        op = '!=' if db_filter.operator.upper() == 'NOT IN' else '='
        return f'{db_filter.column}{op}{vals}'
    if isinstance(db_filter, DBMultiStringFilter):
        vals = json.dumps(sorted(str(v) for v in db_filter.values), separators=(',', ':'))
        op = '!=' if db_filter.operator.upper() == 'NOT IN' else '='
        return f'{db_filter.column}{op}{vals}'
    if isinstance(db_filter, DBMultiIntegerFilter):
        vals = ','.join(str(v) for v in sorted(db_filter.values))
        op = '!=' if db_filter.operator.upper() == 'NOT IN' else '='
        return f'{db_filter.column}{op}{vals}'
    if isinstance(db_filter, DBIgnoreValuesFilter):
        vals = json.dumps(sorted(str(v) for v in db_filter.values), separators=(',', ':'))
        return f'{db_filter.column}!={vals}'
    if isinstance(db_filter, DBNullFilter):
        cols = ','.join(sorted(db_filter.columns))
        return f'{cols} {db_filter.verb} NULL'
    if isinstance(db_filter, DBAmountRangeFilter):
        bounds: list[str] = []
        if db_filter.min_amount is not None:
            bounds.append(f'min_amount={db_filter.min_amount}')
        if db_filter.max_amount is not None:
            bounds.append(f'max_amount={db_filter.max_amount}')
        return '; '.join(bounds) if bounds else None
    if isinstance(db_filter, DBSubStringFilter):
        field_name = 'notes' if db_filter.field.startswith('COALESCE(notes,') else db_filter.field
        return f'{field_name}~{json.dumps(db_filter.search_string)}'
    if isinstance(db_filter, DBEqualsFilter):
        if db_filter.column == 'ignored' and db_filter.value == 0:
            return 'exclude_ignored_assets=true'
        if isinstance(db_filter.value, bytes):
            val = _format_bytes_filter_value(db_filter.column, db_filter.value)
        elif isinstance(db_filter.value, str):
            val = json.dumps(db_filter.value)
        else:
            val = str(db_filter.value)
        return f'{db_filter.column}={val}'

    clauses, bindings = db_filter.prepare()
    formatted_bindings = json.dumps(
        [b.hex() if isinstance(b, bytes) else b for b in bindings],
        separators=(',', ':'),
    )
    if clauses or bindings:
        return f'{type(db_filter).__name__}({"; ".join(clauses)} | {formatted_bindings})'
    return type(db_filter).__name__


def _format_filter_scope(filter_query: HistoryBaseEntryFilterQuery) -> str:
    """Summarize non-date filter constraints so exported reports are self-describing."""
    parts = [
        part for db_filter in filter_query.filters
        if (part := _format_db_filter(db_filter)) is not None
    ]

    if isinstance(filter_query.join_clause, HistoryEventStateMarkersJoinsFilter):
        markers = ','.join(sorted(m.serialize() for m in filter_query.join_clause.state_markers))
        parts.append(f'state_markers={markers}')

    return '; '.join(parts) if parts else 'all_events'


def _make_export_bundle_name(
        filter_query: HistoryBaseEntryFilterQuery,
        ccy: str,
        method: str,
) -> str:
    period_slug = _format_period_slug(filter_query)
    return (
        f'rotki_pnl_{period_slug}_'
        f'{_sanitize_filename_token(ccy)}_{_sanitize_filename_token(method)}'
    )


def _decode_tx_hash(
        entry_type: HistoryBaseEntryType,
        tx_ref: bytes | None,
        extra_data: str | None,
) -> str:
    if tx_ref:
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


class _LotAcquisitionInfo(NamedTuple):
    """Acquisition metadata for a consumed lot used in `lot_disposals.csv`."""
    timestamp_ms: int
    location: str
    location_label: str | None
    protocol: str | None
    basis_source: str
    validator_index: int | None


@dataclass
class _ExportContext:
    ccy: str
    delimiter: str
    rows: Sequence[CostBasisEventRow]
    summary: Mapping[str, Any] | None
    filter_query: HistoryBaseEntryFilterQuery
    rule_resolver: CostBasisRules
    location_paths: Mapping[LocationIdentifier, str]
    addressbook: Mapping[tuple[str, str], str]
    explorers: Mapping[SUPPORTED_EVM_EVMLIKE_CHAINS_TYPE, str]
    lot_acquisitions: Mapping[str, _LotAcquisitionInfo]
    open_event_issues: Mapping[int, str]
    unpriced_basis: UnpricedBasis
    canada: bool = False
    holding_period: HoldingPeriod | None = None
    raw_symbol_cache: dict[str, str] = field(default_factory=dict)
    symbol_cache: dict[str, str] = field(default_factory=dict)
    fiat_cache: dict[str, bool] = field(default_factory=dict)
    account_label_cache: dict[tuple[str, str], str] = field(default_factory=dict)
    location_path_cache: dict[LocationIdentifier, str] = field(default_factory=dict)
    ts_cache: dict[int, tuple[str, str]] = field(default_factory=dict)
    ts_ms_cache: dict[int, tuple[str, str]] = field(default_factory=dict)
    sanitized_cache: dict[str, str] = field(default_factory=dict)
    rule_cache: dict[int, tuple[RuleInformation | None, bool]] = field(default_factory=dict)

    def superficial_loss_column(self, amount: FVal | str) -> tuple[str, ...]:
        """Only Canadian reports extend the existing CSV layouts."""
        return (str(amount),) if self.canada else ()

    def disposal_basis(
            self,
            row: CostBasisEventRow,
            lots: Sequence[dict[str, Any]],
    ) -> tuple[str, str, str]:
        """Return status, attributable units and original acquisition IDs for numeric PnL."""
        if row.event_identifier in self.unpriced_basis.pooled_spends:
            return 'provisional_pool', '', ''
        if row.method in _AVERAGE_COST_METHODS or len(self.unpriced_basis.lots) == 0:
            return '', '', ''

        amount = ZERO
        sources = set()
        for lot in lots:
            if (
                not lot.get('moved') and isinstance(lot_id := lot.get('lot_id'), str) and
                lot_id in self.unpriced_basis.lots
            ):
                sources.add(lot_id)
                amount += FVal(lot['amount_consumed'])

        if len(sources) == 0:
            return '', '', ''
        ids = _sanitize_csv_text(','.join(sorted(sources)))
        if not sources.isdisjoint(self.unpriced_basis.shared):
            return 'provisional_shared', '', ids
        return 'provisional', str(amount), ids

    def lot_basis_status(self, row: CostBasisEventRow, lot_id: str | None) -> str:
        if lot_id is None and not row.uk_pending_prices:
            return ''
        if row.method in _AVERAGE_COST_METHODS:
            return (
                'provisional_pool' if row.event_identifier in self.unpriced_basis.pooled_spends
                else ''
            )
        if lot_id in self.unpriced_basis.shared:
            return 'provisional_shared'
        return 'provisional' if lot_id in self.unpriced_basis.lots else ''

    def format_ts_and_date(self, ts_sec: int) -> tuple[str, str]:
        if (cached := self.ts_cache.get(ts_sec)) is not None:
            return cached
        formatted = _format_utc_ts_and_date(ts_sec)
        self.ts_cache[ts_sec] = formatted
        return formatted

    def format_ts_ms_and_date(self, ts_ms: int) -> tuple[str, str]:
        if (cached := self.ts_ms_cache.get(ts_ms)) is not None:
            return cached
        ts_sec, ms = divmod(ts_ms, 1000)
        formatted = (
            self.format_ts_and_date(ts_sec) if ms == 0
            else _format_utc_ts_and_date(ts_sec, ms)
        )
        self.ts_ms_cache[ts_ms] = formatted
        return formatted

    def sanitize_cached(self, value: str) -> str:
        """Sanitize low-cardinality text cells (`location`, `protocol`, `asset_id`, etc.) with caching."""  # noqa: E501
        if not value:
            return ''
        if (cached := self.sanitized_cache.get(value)) is not None:
            return cached
        sanitized = _sanitize_csv_text(value)
        self.sanitized_cache[value] = sanitized
        return sanitized

    def resolve_raw_asset_symbol(self, asset_id: str) -> str:
        """Resolve unsanitized asset symbol and populate `fiat_cache` in one `Asset` lookup."""
        if (symbol := self.raw_symbol_cache.get(asset_id)) is not None:
            return symbol
        try:
            asset = Asset(asset_id)
            symbol, is_fiat = asset.symbol_or_name(), asset.is_fiat()
        except UnknownAsset:
            symbol, is_fiat = asset_id, False
        self.raw_symbol_cache[asset_id] = symbol
        self.fiat_cache[asset_id] = is_fiat
        return symbol

    def resolve_asset_symbol(self, asset_id: str) -> str:
        """Resolve CSV-sanitized asset symbol and populate `fiat_cache` in one `Asset` lookup."""
        if (symbol := self.symbol_cache.get(asset_id)) is not None:
            return symbol
        sanitized = _sanitize_csv_text(self.resolve_raw_asset_symbol(asset_id))
        self.symbol_cache[asset_id] = sanitized
        return sanitized

    def resolve_location_path(self, location_id: LocationIdentifier) -> str:
        """Resolve CSV-sanitized display path for `location_id`."""
        if (cached := self.location_path_cache.get(location_id)) is not None:
            return cached
        sanitized = _sanitize_csv_text(self.location_paths.get(location_id, location_id))
        self.location_path_cache[location_id] = sanitized
        return sanitized

    def resolve_rule(self, row: CostBasisEventRow) -> tuple[RuleInformation | None, bool]:
        """Resolve `(rule_info, rule_ignored)` for `row`, cached by `row.row_id` across CSV passes.

        Paired swap fees (`swap_out_event_id is not None`) are priced by `_price_swap` rather
        than any standalone fee rule, matching `query_pnl_report_summary` attribution.
        """
        if row.row_id > 0 and (cached := self.rule_cache.get(row.row_id)) is not None:
            return cached
        if (
            row.swap_out_event_id is not None or
            ignores_accounting_rule(
                entry_type=row.entry_type,
                direction=row.direction,
                location=row.location,
                event_type=row.event_type,
                event_subtype=row.event_subtype,
                asset_id=row.asset_id,
            )
        ):
            result: tuple[RuleInformation | None, bool] = (None, True)
        else:
            result = (
                resolve_cost_basis_row_rule(
                    self.rule_resolver,
                    event_identifier=row.event_identifier,
                    event_type=row.event_type,
                    event_subtype=row.event_subtype,
                    counterparty=row.counterparty,
                    basis_source=row.basis_source,
                    position_disposal_amount=row.position_disposal_amount,
                ),
                False,
            )
        if row.row_id > 0:
            self.rule_cache[row.row_id] = result
        return result

    def enrich_account_label(self, location: str, location_label: str | None) -> str:
        """Resolve CSV-sanitized account label enriched with addressbook name when available."""
        if not location_label:
            return ''
        cache_key = (location, location_label)
        if (cached := self.account_label_cache.get(cache_key)) is not None:
            return cached

        name: str | None = None
        if self.addressbook:
            with contextlib.suppress(KeyError):
                name = self.addressbook.get((location_label, location_to_chain(location).value))

            if name is None:
                with contextlib.suppress(AddressNotSupported):
                    ecosystem_key = AddressbookEntry.get_ecosystem_key_by_address(
                        cast('BlockchainAddress', location_label),
                    )
                    name = self.addressbook.get((location_label, ecosystem_key))

        enriched = _sanitize_csv_text(f'{location_label} [{name}]' if name else location_label)
        self.account_label_cache[cache_key] = enriched
        return enriched

    def resolve_bucket_account_label(
            self,
            location: str,
            location_label: str | None,
            protocol: str | None,
            validator_index: int | None,
    ) -> str:
        """Resolve display `account_label`, using validator ID on ETH2 validator-side buckets."""
        if (
            protocol == CPT_ETH2 and
            validator_index is not None and
            validator_index != UNKNOWN_VALIDATOR_INDEX
        ):
            return f'validator:{validator_index}'
        return self.enrich_account_label(location, location_label)

    def resolve_account_label(self, row: CostBasisEventRow) -> str:
        """Resolve display `account_label`, using validator ID on ETH2 validator-side rows."""
        return self.resolve_bucket_account_label(
            location=row.location,
            location_label=row.location_label,
            protocol=row.protocol,
            validator_index=row.validator_index,
        )

    def common_event_parts(
            self,
            row: CostBasisEventRow,
            *,
            amount: FVal | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Build shared `(leading, middle, trailing)` sanitized CSV cells for an event row."""
        ts_utc, date_str = self.format_ts_ms_and_date(row.timestamp_ms)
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
            self.sanitize_cached(row.counterparty or ''),
            self.sanitize_cached(row.location),
            self.resolve_location_path(location_id),
            self.resolve_account_label(row),
            self.sanitize_cached(row.protocol or ''),
            asset_symbol,
            self.sanitize_cached(row.asset_id),
            row.direction,
            str(row.amount if amount is None else amount),
        )
        notes = row.notes
        if notes is None:
            note_asset_id = row.event_asset_id if row.event_asset_id is not None else row.asset_id
            notes = resolve_auto_notes(
                entry_type_value=row.entry_type.serialize_for_db(),
                event_type=row.event_type,
                event_subtype=row.event_subtype,
                counterparty=row.counterparty,
                location=location_id,
                location_label=row.event_location_label,
                address=row.address,
                asset_id=note_asset_id,
                symbol=self.resolve_raw_asset_symbol(note_asset_id),
                amount=row.amount,
                validator_index=row.validator_index,
                is_exit_or_blocknumber=row.is_exit_or_blocknumber,
            )
        trailing = (
            self.open_event_issues.get(row.event_identifier, ''),
            _sanitize_csv_text(tx_hash),
            _sanitize_csv_text(explorer_url),
            _sanitize_csv_text(notes or ''),
        )
        return leading, middle, trailing


def _get_disposal_lots_and_amount(row: CostBasisEventRow) -> tuple[list[dict[str, Any]], FVal]:
    return get_disposal_lots_and_amount(
        entry_type=row.entry_type,
        direction=row.direction,
        is_taxable=row.is_taxable,
        amount=row.amount,
        lots_consumed=row.lots_consumed,
        position_disposal_amount=row.position_disposal_amount,
    )


def _compute_spend_tax_status(
        row: CostBasisEventRow,
        disposal_lots: Sequence[dict[str, Any]],
        missing_amount: FVal,
        *,
        counts_cost_basis: bool,
        realized_val: FVal,
) -> str:
    if not counts_cost_basis:
        return 'taxable'

    missing_taxable = missing_amount > ZERO and row.uncovered_taxable is not False
    has_taxable = any(lot.get('taxable', True) for lot in disposal_lots) or missing_taxable
    has_taxfree = (
        any(not lot.get('taxable', True) for lot in disposal_lots) or
        (missing_amount > ZERO and not missing_taxable)
    )
    if has_taxfree and (has_taxable or realized_val != ZERO):
        return 'mixed'
    return 'tax_free' if has_taxfree else 'taxable'


def _iter_pnl_events_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if is_acquisition_or_transfer_row(row.is_taxable):
            continue

        rule_info, rule_ignored = ctx.resolve_rule(row)
        rule = None if rule_info is None else rule_info.rule
        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
        )
        is_receive = row.direction == CostBasisDirection.RECEIVE.value
        eth2_bd = row.eth2_receive_breakdown if is_receive else None
        if is_receive:
            disposal_lots: list[dict[str, Any]] = []
            disposal_amount = row.amount if eth2_bd is None else eth2_bd.reward_amount
        else:
            disposal_lots, disposal_amount = _get_disposal_lots_and_amount(row)
        leading, middle, trailing = ctx.common_event_parts(row, amount=disposal_amount)

        counts_basis = True
        if not is_receive:
            counts_basis = (
                includes_lot_disposals(
                    rule=rule,
                    proceeds=row.proceeds,
                    realized_pnl=row.realized_pnl,
                    is_swap_fee_override=row.swap_out_event_id is not None,
                    counts_cost_basis=row.counts_cost_basis,
                )
                if row.realized_pnl is not None
                else (row.counts_cost_basis is not False)
            )

        realized_val: FVal | None
        if row.realized_pnl is None:
            realized_val = None
            unit_price_str = proceeds_str = expense_str = ''
            taxable_pnl_str = taxfree_pnl_str = total_pnl_str = ''
        else:
            realized_val = FVal(row.realized_pnl)
            taxfree_val = ZERO if row.taxfree_pnl is None else FVal(row.taxfree_pnl)
            taxable_pnl_str = str(realized_val)
            taxfree_pnl_str = str(taxfree_val)
            total_pnl_str = str(realized_val + taxfree_val)
            if is_receive:
                if eth2_bd is not None:
                    unit_price_str = str(eth2_bd.reward_basis_per_unit)
                else:
                    unit_price_str = '' if row.basis_per_unit is None else str(FVal(row.basis_per_unit))  # noqa: E501
                proceeds_str = taxable_pnl_str
                expense_str = '0'
            elif row.proceeds is not None:
                valuation = FVal(row.proceeds)
                proceeds_str = str(valuation) if counts_basis else '0'
                unit_price_str = str(valuation / disposal_amount) if disposal_amount > ZERO else ''
                expense_str = str(valuation) if row.counts_entire_amount_spend else '0'
            else:
                proceeds_str = unit_price_str = expense_str = ''

        missing_amount = ZERO
        exact_coverage = False
        if is_receive:
            basis_consumed_str = cost_basis_str = '0'
            lots_count_str, basis_source_str = '0', row.basis_source or ''
            tax_status = 'unpriced' if realized_val is None else 'taxable'
        else:
            if row.method == _FRANCE_METHOD:
                basis_consumed_str = row.basis_removed or ''
            elif row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
                basis_consumed_str = str(sum(
                    (
                        FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit'])
                        for lot in disposal_lots
                    ),
                    start=ZERO,
                ))
            else:
                basis_consumed_str = (
                    '0' if row.basis_removed is None else str(FVal(row.basis_removed))
                )
            cost_basis_str = basis_consumed_str if counts_basis else '0'
            lots_count_str, basis_source_str = str(len(disposal_lots)), ''
            if counts_basis and realized_val is not None:
                missing_amount, exact_coverage = get_disposal_lot_coverage(
                    row.asset_id, disposal_amount, disposal_lots, ctx.fiat_cache,
                )
            tax_status = (
                'unpriced' if realized_val is None
                else _compute_spend_tax_status(
                    row=row,
                    disposal_lots=disposal_lots,
                    missing_amount=missing_amount,
                    counts_cost_basis=counts_basis,
                    realized_val=realized_val,
                )
            )

        term_gains: tuple[str, ...] = ()
        if ctx.holding_period:
            term_gains = ('',) * len(HoldingTerm)
            if (
                counts_basis and not is_receive and
                row.proceeds is not None and realized_val is not None
            ):
                amounts = holding_period_amounts(
                    ctx.holding_period, row.timestamp_ms, disposal_lots, missing_amount,
                    disposal_amount, FVal(row.proceeds), FVal(basis_consumed_str),
                    exact_coverage=exact_coverage,
                )
                term_gains = tuple(
                    str(amounts[term][0] - amounts[term][1]) if term in amounts else ''
                    for term in HoldingTerm
                )

        yield (
            *leading,
            category.value,
            *middle,
            unit_price_str,
            proceeds_str,
            basis_consumed_str,
            cost_basis_str,
            expense_str,
            taxable_pnl_str,
            taxfree_pnl_str,
            total_pnl_str,
            tax_status,
            lots_count_str,
            basis_source_str,
            ctx.sanitize_cached(
                resolve_effective_rule_label(row, rule_info, rule_ignored=rule_ignored),
            ),
            *trailing,
            *(
                ctx.disposal_basis(row, disposal_lots)
                if counts_basis and not is_receive and realized_val is not None
                else ('', '', '')
            ),
            *ctx.superficial_loss_column(ZERO if is_receive else row.superficial_loss),
            *term_gains,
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

        rule_info, _ = ctx.resolve_rule(row)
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
        asset_symbol = ctx.resolve_asset_symbol(row.asset_id)
        missing_amount, exact_coverage = get_disposal_lot_coverage(
            asset_identifier=row.asset_id,
            event_amount=disposal_amount,
            consumed_lots=disposal_lots,
            fiat_cache=ctx.fiat_cache,
        )
        if len(disposal_lots) == 0 and missing_amount == ZERO:
            continue

        count_entire_amount_spend = bool(row.counts_entire_amount_spend)
        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
        ).value
        disposal_ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        disposal_ts_utc, disposal_date = ctx.format_ts_ms_and_date(row.timestamp_ms)
        prefix = (
            str(row.event_identifier),
            _sanitize_csv_text(row.group_identifier),
            disposal_ts_utc,
            disposal_date,
            category,
            ctx.sanitize_cached(row.location),
            ctx.resolve_account_label(row),
            ctx.sanitize_cached(row.protocol or ''),
            asset_symbol,
            ctx.sanitize_cached(row.asset_id),
        )
        event_proceeds = FVal(row.proceeds)
        event_realized_pnl = FVal(row.realized_pnl)
        event_taxfree_pnl = ZERO if row.taxfree_pnl is None else FVal(row.taxfree_pnl)
        pooled = row.method in _AVERAGE_COST_METHODS or row.method == _FRANCE_METHOD
        event_basis = ZERO if row.basis_removed is None else FVal(row.basis_removed)

        entries = disposal_entries(
            disposal_lots, missing_amount, row.uncovered_taxable is not False,
            missing_basis_per_unit=(
                event_basis / disposal_amount
                if row.method == _FRANCE_METHOD and missing_amount > ZERO else ZERO
            ),
        )

        if (
            row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
            row.method != _FRANCE_METHOD
        ):
            event_basis = sum(
                (
                    entry.amount * entry.basis_per_unit
                    for entry in entries if entry.lot is not None
                ),
                start=ZERO,
            )

        allocated = allocate_lot_amounts(
            entries,
            event_proceeds=event_proceeds,
            event_basis=event_basis,
            event_taxfree_pnl=event_taxfree_pnl,
            disposal_amount=disposal_amount,
            exact_coverage=exact_coverage,
            portfolio=row.method == _FRANCE_METHOD,
        )
        last_idx = len(entries) - 1
        allocated_taxable_pnl = allocated_taxfree_pnl = allocated_loss = ZERO
        for idx, (entry, (lot_proceeds, lot_cost_basis)) in enumerate(
            zip(entries, allocated, strict=True),
        ):
            lot = entry.lot
            lot_amount = entry.amount
            lot_basis_per_unit = entry.basis_per_unit
            lot_taxable = entry.taxable
            if lot is None:
                acq_fields = ('missing_lot', '', '', '', '', '', '')
                is_mixed_expense = (
                    not lot_taxable and count_entire_amount_spend and lot_proceeds != ZERO
                )
                lot_tax_status = (
                    'missing_basis' if lot_taxable
                    else ('mixed' if is_mixed_expense else 'tax_free')
                )
            else:
                lot_id = str(lot['lot_id'])
                acquired_ts_sec = int(lot['acquired_at'])
                lot_basis_source = lot.get('basis_source')
                if (acq := ctx.lot_acquisitions.get(lot_id)) is None:
                    acquired_ts_utc, acquired_date = ctx.format_ts_and_date(acquired_ts_sec)
                    acq_location = acq_label = ''
                    acq_basis_source = lot_basis_source if isinstance(lot_basis_source, str) else ''  # noqa: E501
                else:
                    acquired_ts_utc, acquired_date = ctx.format_ts_ms_and_date(acq.timestamp_ms)
                    acq_loc = LocationIdentifier(acq.location)
                    acq_location = ctx.sanitize_cached(acq_loc)
                    acq_label = ctx.resolve_bucket_account_label(
                        location=acq_loc,
                        location_label=acq.location_label,
                        protocol=acq.protocol,
                        validator_index=acq.validator_index,
                    )
                    acq_basis_source = (
                        lot_basis_source if isinstance(lot_basis_source, str) else acq.basis_source
                    )
                holding_days = (
                    '' if pooled else str((disposal_ts_sec - acquired_ts_sec) // DAY_IN_SECONDS)
                )
                is_mixed_expense = (
                    not lot_taxable and count_entire_amount_spend and lot_proceeds != ZERO
                )
                lot_tax_status = (
                    'mixed' if is_mixed_expense else ('taxable' if lot_taxable else 'tax_free')
                )
                acq_fields = (
                    _sanitize_csv_text(lot_id),
                    acquired_ts_utc,
                    acquired_date,
                    acq_location,
                    acq_label,
                    acq_basis_source,
                    holding_days,
                )

            lot_expense = lot_proceeds if count_entire_amount_spend else ZERO
            lot_loss = ZERO
            if row.superficial_loss > ZERO:
                lot_loss = (
                    row.superficial_loss - allocated_loss if idx == last_idx and exact_coverage
                    else row.superficial_loss * lot_amount / disposal_amount
                )
                allocated_loss += lot_loss

            if idx == last_idx and exact_coverage:
                lot_taxable_pnl = event_realized_pnl - allocated_taxable_pnl
                lot_taxfree_pnl = event_taxfree_pnl - allocated_taxfree_pnl
                lot_total_pnl = lot_taxable_pnl + lot_taxfree_pnl
            elif count_entire_amount_spend:
                if lot_taxable:
                    lot_taxable_pnl, lot_taxfree_pnl, lot_total_pnl = (
                        -lot_cost_basis, ZERO, -lot_cost_basis,
                    )
                else:
                    lot_taxable_pnl = -lot_proceeds
                    lot_taxfree_pnl = lot_proceeds - lot_cost_basis
                    lot_total_pnl = lot_taxable_pnl + lot_taxfree_pnl
            else:
                lot_total_pnl = lot_proceeds - lot_cost_basis
                if lot_taxable:
                    lot_taxable_pnl, lot_taxfree_pnl = lot_total_pnl, ZERO
                else:
                    lot_taxable_pnl, lot_taxfree_pnl = ZERO, lot_total_pnl
            if lot_loss > ZERO and not (idx == last_idx and exact_coverage):
                lot_taxable_pnl += lot_loss
                lot_total_pnl += lot_loss
            allocated_taxable_pnl += lot_taxable_pnl
            allocated_taxfree_pnl += lot_taxfree_pnl

            yield (
                *prefix,
                str(lot_amount),
                *acq_fields,
                str(lot_basis_per_unit),
                str(lot_cost_basis),
                str(lot_proceeds),
                str(lot_expense),
                str(lot_taxable_pnl),
                str(lot_taxfree_pnl),
                str(lot_total_pnl),
                lot_tax_status,
                row.method,
                ctx.lot_basis_status(row, None if lot is None else str(lot['lot_id'])),
                *ctx.superficial_loss_column(lot_loss),
                *((ctx.holding_period.classify(lot, row.timestamp_ms).value,)
                  if ctx.holding_period else ()),
            )


def _summary_row_label(ctx: _ExportContext, section: str, item: Mapping[str, Any]) -> str:
    key = str(item['key'])
    if section == 'by_holding_period':
        return key.replace('_', ' ').capitalize()
    if section == 'by_category':
        return _sanitize_csv_text(_CATEGORY_LABELS.get(key, key))
    if section == 'by_asset':
        return ctx.resolve_asset_symbol(key)
    if section == 'by_account':
        location, account = item['location'], item['location_label']
        path = ctx.resolve_location_path(LocationIdentifier(location))
        return f'{path} > {account}' if account else path
    if section == 'by_location':
        return ctx.resolve_location_path(LocationIdentifier(key))
    if section == 'by_month' and key == UNKNOWN_MONTH_KEY:
        return 'Unknown'
    return _sanitize_csv_text(key)


def _iter_summary_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    assert ctx.summary is not None
    breakdowns = ctx.summary['breakdowns']
    for section in ('by_category', 'by_asset', 'by_location', 'by_account', 'by_month', 'by_holding_period'):  # noqa: E501
        for item in breakdowns.get(section, ()):
            key = str(item['key'])
            yield (
                section,
                _sanitize_csv_text(key),
                _summary_row_label(ctx, section, item),
                str(item['num_events']),
                str(item['num_unpriced_events']),
                str(item['proceeds']),
                str(item['basis_removed']),
                str(item['realized_pnl']),
                str(item['taxfree_pnl']),
                str(item['total_pnl']),
                *ctx.superficial_loss_column(item.get('superficial_loss', '0')),
            )

    totals = ctx.summary['totals']
    if totals['num_events'] > 0:
        yield (
            'grand_total',
            'total',
            'Grand Total',
            str(totals['num_events']),
            str(totals['num_unpriced_events']),
            str(totals['proceeds']),
            str(totals['basis_removed']),
            str(totals['taxable_pnl']),
            str(totals['taxfree_pnl']),
            str(totals['total_pnl']),
            *ctx.superficial_loss_column(totals.get('superficial_loss', '0')),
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
        _sanitize_csv_text(_format_filter_scope(ctx.filter_query)),
        _format_utc_timestamp(ts_now()),
        str(get_current_version().our_version),
        _sanitize_csv_text(str(summary['profit_currency'])),
    )
    for key, value in zip(RULES_AND_SETTINGS_METADATA_KEYS, metadata_values, strict=True):
        yield ('metadata', key, value, '', '', '', '')

    settings_snapshot = summary['settings']
    for setting_name in settings_snapshot:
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


def _make_eth2_acquisition_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
        *,
        movement_type: AcquisitionMovementType,
        amount: FVal,
        total_basis: FVal,
        lot_ids: Sequence[str],
        basis_source: str = '',
) -> tuple[str, ...]:
    leading, middle, trailing = ctx.common_event_parts(row, amount=amount)
    basis_unit_str = str(total_basis / amount) if amount > ZERO else ''
    return (
        *leading,
        movement_type.value,
        *middle,
        basis_unit_str,
        str(total_basis),
        basis_source,
        _sanitize_csv_text(','.join(lot_ids)),
        BUILTIN_RULE_LABEL,
        *trailing,
    )


def _make_eth2_principal_spend_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
) -> tuple[str, ...]:
    if row.eth2_principal is not None:
        return _make_eth2_acquisition_row(
            ctx,
            row,
            movement_type=AcquisitionMovementType.TRANSFER,
            amount=row.eth2_principal.amount,
            total_basis=row.eth2_principal.basis,
            lot_ids=row.eth2_principal.lot_ids,
        )
    return _make_eth2_acquisition_row(
        ctx,
        row,
        movement_type=AcquisitionMovementType.TRANSFER,
        amount=row.amount,
        total_basis=ZERO,
        lot_ids=(),
    )


def _iter_acquisitions_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if not is_acquisition_or_transfer_row(row.is_taxable):
            # Mixed withdrawals report the reward in pnl_events and the principal here.
            if (
                row.direction == CostBasisDirection.RECEIVE.value and
                (bd := row.eth2_receive_breakdown) is not None
            ):
                yield _make_eth2_acquisition_row(
                    ctx,
                    row,
                    movement_type=(
                        AcquisitionMovementType.TRANSFER if bd.principal_lot_ids
                        else AcquisitionMovementType.ACQUISITION
                    ),
                    amount=bd.principal_amount,
                    # The income row keeps its market value. Attribute the pool's
                    # carried cost once to the acquisition portion of this receipt.
                    total_basis=bd.principal_basis + row.superficial_loss,
                    lot_ids=bd.principal_lot_ids or (str(row.event_identifier),),
                    basis_source=(
                        BasisSource.TRANSFER_IN.value if bd.principal_lot_ids
                        else row.basis_source or ''
                    ),
                )
            elif (
                row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
                row.direction == CostBasisDirection.SPEND.value
            ):
                if has_eth2_slashing_principal_spend(
                    entry_type=row.entry_type,
                    direction=row.direction,
                    is_taxable=row.is_taxable,
                    amount=row.amount,
                ):
                    # A taxable slashing ETH2 exit also transfers the surviving principal from the
                    # validator to the wallet; emit the validator-side spend leg to reconcile
                    # balances.
                    yield _make_eth2_principal_spend_row(ctx, row)
                if (cleanup := row.eth2_cleanup) is not None and cleanup.amount > ZERO:
                    # Emit leftover validator balance drained on exit as a separate adjustment.
                    yield _make_eth2_acquisition_row(
                        ctx,
                        row,
                        movement_type=AcquisitionMovementType.VALIDATOR_CLEANUP,
                        amount=cleanup.amount,
                        total_basis=cleanup.basis,
                        lot_ids=cleanup.lot_ids,
                    )
            continue

        # A non-taxable mixed ETH2 exit also combines principal transfer-in + reward acquisition;
        # emit both components separately so quantities and per-unit bases stay exact.
        if (
            row.direction == CostBasisDirection.RECEIVE.value and
            (bd := row.eth2_receive_breakdown) is not None
        ):
            yield _make_eth2_acquisition_row(
                ctx,
                row,
                movement_type=AcquisitionMovementType.TRANSFER,
                amount=bd.principal_amount,
                total_basis=bd.principal_basis,
                lot_ids=bd.principal_lot_ids,
                basis_source=BasisSource.TRANSFER_IN.value,
            )
            rule_info, rule_ignored = ctx.resolve_rule(row)
            leading, middle, trailing = ctx.common_event_parts(row, amount=bd.reward_amount)
            unit_basis = bd.reward_basis_per_unit
            reward_total = bd.reward_amount * unit_basis
            if row.superficial_loss > ZERO:
                reward_total += row.superficial_loss
                unit_basis = reward_total / bd.reward_amount
            yield (
                *leading,
                AcquisitionMovementType.ACQUISITION.value,
                *middle,
                str(unit_basis),
                str(reward_total),
                row.basis_source or '',
                str(row.event_identifier),
                resolve_effective_rule_label(row, rule_info, rule_ignored=rule_ignored),
                *trailing,
            )
            continue

        if (
            row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
            row.direction == CostBasisDirection.SPEND.value
        ):
            cleanup = row.eth2_cleanup
            has_cleanup = cleanup is not None and cleanup.amount > ZERO
            loss_lots, loss_amount = get_eth2_nontaxable_slashing_loss(
                entry_type=row.entry_type,
                direction=row.direction,
                is_taxable=row.is_taxable,
                lots_consumed=row.lots_consumed,
            )
            if loss_amount > ZERO:
                principal_amount = (
                    row.eth2_principal.amount if row.eth2_principal is not None else row.amount
                )
                if principal_amount > ZERO:
                    yield _make_eth2_principal_spend_row(ctx, row)
                loss_basis = sum(
                    (
                        FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit'])
                        for lot in loss_lots
                    ),
                    start=ZERO,
                )
                yield _make_eth2_acquisition_row(
                    ctx,
                    row,
                    movement_type=AcquisitionMovementType.SLASHING_LOSS,
                    amount=loss_amount,
                    total_basis=loss_basis,
                    lot_ids=tuple(dict.fromkeys(
                        str(lot['lot_id']) for lot in loss_lots if 'lot_id' in lot
                    )),
                )
                if cleanup is not None and has_cleanup:
                    yield _make_eth2_acquisition_row(
                        ctx,
                        row,
                        movement_type=AcquisitionMovementType.VALIDATOR_CLEANUP,
                        amount=cleanup.amount,
                        total_basis=cleanup.basis,
                        lot_ids=cleanup.lot_ids,
                    )
                continue
            if row.eth2_principal is not None or has_cleanup:
                if row.eth2_principal is not None:
                    yield _make_eth2_principal_spend_row(ctx, row)
                if cleanup is not None and has_cleanup:
                    yield _make_eth2_acquisition_row(
                        ctx,
                        row,
                        movement_type=AcquisitionMovementType.VALIDATOR_CLEANUP,
                        amount=cleanup.amount,
                        total_basis=cleanup.basis,
                        lot_ids=cleanup.lot_ids,
                    )
                continue

        # Consolidation events store zero on `history_events.amount`, carrying the moved validator
        # principal on `row.eth2_principal`.
        effective_amount = (
            row.position_disposal_amount
            if row.position_disposal_amount is not None
            else row.eth2_principal.amount
            if row.eth2_principal is not None
            else row.amount
        )
        leading, middle, trailing = ctx.common_event_parts(row, amount=effective_amount)
        if row.direction == CostBasisDirection.RECEIVE.value:
            if row.basis_per_unit is None or (
                row.method == _FRANCE_METHOD and
                row.basis_source == BasisSource.ZERO_COST.value and row.pool_basis is None
            ):
                basis_unit_str = total_basis_str = ''
            else:
                basis_unit = FVal(row.basis_per_unit)
                basis_unit_str = str(basis_unit)
                total_basis_str = (
                    str(row.eth2_principal.basis)
                    if row.eth2_principal is not None
                    else str(row.pool_basis) if row.pool_basis is not None
                    else str(effective_amount * basis_unit)
                )
                if row.superficial_loss > ZERO:
                    adjusted = FVal(total_basis_str) + row.superficial_loss
                    total_basis_str = str(adjusted)
                    basis_unit_str = str(adjusted / effective_amount)
            basis_source = row.basis_source or ''
            lot_ids = row.lot_created_id or ''
            movement_type = (
                AcquisitionMovementType.TRANSFER.value
                if basis_source == BasisSource.TRANSFER_IN.value
                else AcquisitionMovementType.ACQUISITION.value
            )
        else:
            if row.basis_removed is None:
                basis_unit_str = total_basis_str = ''
            else:
                total_basis = FVal(row.basis_removed)
                total_basis_str = str(total_basis)
                basis_unit_str = str(total_basis / effective_amount) if effective_amount > ZERO else ''  # noqa: E501
            basis_source = ''
            lot_ids = ','.join(dict.fromkeys(
                str(lot['lot_id']) for lot in row.lots_consumed if 'lot_id' in lot
            ))
            movement_type = (
                AcquisitionMovementType.TRANSFER.value
                if is_internal_transfer_spend(
                    direction=row.direction,
                    is_taxable=row.is_taxable,
                    proceeds=row.proceeds,
                    taxfree_pnl=row.taxfree_pnl,
                )
                else AcquisitionMovementType.NONTAXABLE_SPEND.value
            )

        rule_info, rule_ignored = ctx.resolve_rule(row)
        yield (
            *leading,
            movement_type,
            *middle,
            basis_unit_str,
            total_basis_str,
            basis_source,
            _sanitize_csv_text(lot_ids),
            ctx.sanitize_cached(
                resolve_effective_rule_label(row, rule_info, rule_ignored=rule_ignored),
            ),
            *trailing,
        )


_COMMON_PREFIX_HEADERS: Final = ('event_id', 'group_id', 'timestamp_utc', 'date')
_COMMON_MIDDLE_HEADERS: Final = (
    'event_type', 'event_subtype', 'counterparty', 'location', 'location_path', 'account_label',
    'protocol', 'asset_symbol', 'asset_id', 'direction', 'amount',
)
_COMMON_SUFFIX_HEADERS: Final = ('data_issues', 'tx_hash', 'explorer_url', 'notes')

_CSV_SPEC: Final[dict[
    PnlExportFile,
    tuple[tuple[str, ...], Callable[[_ExportContext], Iterator[tuple[str, ...]]]],
]] = {
    PnlExportFile.PNL_EVENTS: (
        (
            *_COMMON_PREFIX_HEADERS, 'category', *_COMMON_MIDDLE_HEADERS,
            'unit_price_{ccy}', 'proceeds_{ccy}', 'basis_consumed_{ccy}', 'cost_basis_{ccy}',
            'expense_{ccy}', 'taxable_pnl_{ccy}', 'taxfree_pnl_{ccy}', 'total_pnl_{ccy}',
            'tax_status', 'lots_count', 'basis_source', 'rule_applied',
            *_COMMON_SUFFIX_HEADERS, 'basis_status', 'unpriced_basis_amount',
            'unpriced_basis_event_ids',
        ),
        _iter_pnl_events_rows,
    ),
    PnlExportFile.LOT_DISPOSALS: (
        (
            'disposal_event_id', 'group_id', 'disposal_timestamp_utc', 'disposal_date',
            'category', 'location', 'account_label', 'protocol', 'asset_symbol', 'asset_id',
            'amount_disposed', 'acquired_event_id', 'acquired_timestamp_utc', 'acquired_date',
            'acquired_location', 'acquired_account_label', 'acquired_basis_source',
            'holding_days',
            'basis_per_unit_{ccy}', 'cost_basis_{ccy}', 'proceeds_{ccy}', 'expense_{ccy}',
            'taxable_pnl_{ccy}', 'taxfree_pnl_{ccy}', 'total_pnl_{ccy}',
            'tax_status', 'method', 'basis_status',
        ),
        _iter_lot_disposals_rows,
    ),
    PnlExportFile.SUMMARY: (
        (
            'section', 'key', 'label', 'events', 'unpriced_events',
            'proceeds_{ccy}', 'basis_consumed_{ccy}',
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
            *_COMMON_PREFIX_HEADERS, 'movement_type', *_COMMON_MIDDLE_HEADERS,
            'basis_per_unit_{ccy}', 'total_basis_{ccy}', 'basis_source', 'lot_ids',
            'rule_applied',
            *_COMMON_SUFFIX_HEADERS,
        ),
        _iter_acquisitions_rows,
    ),
}


def _load_lot_acquisition_info(
        cursor: DBCursor,
        lot_ids: Collection[str],
) -> dict[str, _LotAcquisitionInfo]:
    """Batch-load acquisition bucket provenance and basis source for numeric `lot_id`s."""
    numeric_ids = sorted({
        int(lot_id) for lot_id in lot_ids if lot_id.isascii() and lot_id.isdigit()
    })
    info: dict[str, _LotAcquisitionInfo] = {}
    for chunk, placeholders in get_query_chunks(data=numeric_ids):
        for (
            event_id, timestamp_ms, location, location_label, protocol, basis_source,
            validator_index,
        ) in cursor.execute(
            'SELECT he.identifier, he.timestamp, '
            'CASE WHEN ecb.event_identifier IS NOT NULL THEN ecb.location ELSE he.location END, '
            'CASE WHEN ecb.event_identifier IS NOT NULL THEN ecb.location_label '
            'ELSE he.location_label END, '
            'ecb.protocol, ecb.basis_source, esei.validator_index '
            'FROM history_events AS he '
            'LEFT JOIN event_cost_basis AS ecb '
            'ON ecb.event_identifier = he.identifier '
            "AND ecb.direction = 'receive' "
            'LEFT JOIN eth_staking_events_info AS esei '
            'ON esei.identifier = he.identifier '
            f'WHERE he.identifier IN ({placeholders})',
            chunk,
        ):
            info[str(event_id)] = _LotAcquisitionInfo(
                timestamp_ms=timestamp_ms,
                location=location,
                location_label=location_label,
                protocol=protocol,
                basis_source=basis_source or '',
                validator_index=validator_index,
            )
    return info


def _include_portfolio_issues(
        cursor: DBCursor,
        rows: Sequence[CostBasisEventRow],
        issues: dict[int, str],
) -> None:
    """Flag each French disposal with the open portfolio issues through its valuation time."""
    starts = list(cursor.execute(
        'SELECT kind, MIN(ts_start) FROM data_issues '
        f'WHERE state IN ({", ".join("?" * len(OPEN_ISSUE_STATES))}) GROUP BY kind',
        list(OPEN_ISSUE_STATES),
    ))
    if len(starts) == 0:
        return

    for row in rows:
        if (
            row.direction != CostBasisDirection.SPEND.value or
            row.is_taxable != 1 or row.counts_cost_basis is False
        ):
            continue
        kinds = {kind for kind, start in starts if start <= row.timestamp_ms}
        if current := issues.get(row.event_identifier):
            kinds.update(current.split(','))
        if len(kinds) != 0:
            issues[row.event_identifier] = ','.join(sorted(kinds))


def _load_open_event_data_issues(
        cursor: DBCursor,
        event_ids: Collection[int] | None = None,
) -> dict[int, str]:
    """Load open event-scoped data issues, including incomplete-swap leg matches.

    For narrow exports (`len(event_ids) <= _NARROW_ISSUE_EVENT_ID_LIMIT`), filters
    `event_identifier` in SQL via `json_each` on `idx_data_issues_state` and resolves
    `incomplete_swap` payloads separately via `idx_data_issues_kind_state` so SQLite does
    not stream unrelated open issues to Python. For broad or unfiltered exports, executes a
    single scan over `idx_data_issues_state`.
    """
    event_id_set = None if event_ids is None else set(event_ids)
    if event_id_set is not None and len(event_id_set) == 0:
        return {}

    state_placeholders = ', '.join('?' * len(OPEN_ISSUE_STATES))
    incomplete_swap_kind = IssueKind.INCOMPLETE_SWAP.value
    issues_by_event: defaultdict[int, set[str]] = defaultdict(set)

    if event_id_set is not None and len(event_id_set) <= _NARROW_ISSUE_EVENT_ID_LIMIT:
        for kind, event_id in cursor.execute(
            'SELECT kind, event_identifier '
            f'FROM data_issues WHERE state IN ({state_placeholders}) '
            'AND event_identifier IN (SELECT value FROM json_each(?))',
            [*OPEN_ISSUE_STATES, json.dumps(sorted(event_id_set))],
        ):
            issues_by_event[event_id].add(kind)

        for (payload_json,) in cursor.execute(
            'SELECT payload_json FROM data_issues '
            f'WHERE kind = ? AND state IN ({state_placeholders})',
            [incomplete_swap_kind, *OPEN_ISSUE_STATES],
        ):
            for leg_id in parse_incomplete_swap_leg_ids(payload_json):
                if leg_id in event_id_set:
                    issues_by_event[leg_id].add(incomplete_swap_kind)
    else:
        for kind, event_id, payload_json in cursor.execute(
            'SELECT kind, event_identifier, '
            'CASE WHEN kind = ? THEN payload_json END '
            f'FROM data_issues WHERE state IN ({state_placeholders}) '
            'AND (event_identifier IS NOT NULL OR kind = ?)',
            [incomplete_swap_kind, *OPEN_ISSUE_STATES, incomplete_swap_kind],
        ):
            if event_id is not None and (event_id_set is None or event_id in event_id_set):
                issues_by_event[event_id].add(kind)
            if payload_json:
                for leg_id in parse_incomplete_swap_leg_ids(payload_json):
                    if event_id_set is None or leg_id in event_id_set:
                        issues_by_event[leg_id].add(incomplete_swap_kind)

    return {
        eid: ','.join(sorted(kinds))
        for eid, kinds in issues_by_event.items()
    }


def _load_export_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
        requested: set[PnlExportFile],
        *,
        need_summary: bool,
) -> list[CostBasisEventRow]:
    """Load only the `event_cost_basis` slice required by the selected export files."""
    if not need_summary:
        if requested == {PnlExportFile.LOT_DISPOSALS}:
            return load_cost_basis_event_rows(
                cursor=cursor,
                filter_query=filter_query,
                is_taxable=1,
                direction=CostBasisDirection.SPEND,
                priced_only=True,
            )
        if requested <= {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS}:
            return load_cost_basis_event_rows(
                cursor=cursor,
                filter_query=filter_query,
                is_taxable=1,
            )
        if requested == {PnlExportFile.ACQUISITIONS_AND_TRANSFERS}:
            return load_cost_basis_event_rows(
                cursor=cursor,
                filter_query=filter_query,
                is_taxable=0,
                include_mixed_rows=True,
            )
    return load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query)


def _write_csv_file(file_kind: PnlExportFile, ctx: _ExportContext, stream: TextIO) -> None:
    header_templates, rows_fn = _CSV_SPEC[file_kind]
    if ctx.canada and file_kind in (
        PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY,
    ):
        header_templates = (*header_templates, 'superficial_loss_{ccy}')
    if ctx.holding_period:
        if file_kind == PnlExportFile.LOT_DISPOSALS:
            header_templates = (*header_templates, 'holding_period')
        elif file_kind == PnlExportFile.PNL_EVENTS:
            header_templates += tuple(f'{term.value}_gain_{{ccy}}' for term in HoldingTerm)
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


def _publish_directory_export(
        directory_path: Path,
        bundle_name: str,
        ordered_files: Sequence[PnlExportFile],
        ctx: _ExportContext,
) -> list[Path]:
    """Stage CSVs into a sibling temp directory and atomically publish a fresh export folder."""
    directory_path.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(mkdtemp(prefix='.rotki_pnl_tmp_', dir=directory_path))
    try:
        for file_kind in ordered_files:
            _write_csv_path(stage_dir / f'{file_kind.value}.csv', file_kind, ctx)

        suffix = 0
        while True:
            dir_name = bundle_name if suffix == 0 else f'{bundle_name}_{suffix}'
            candidate = directory_path / dir_name
            if candidate.exists():
                suffix += 1
                continue
            try:
                stage_dir.rename(candidate)
            except OSError as e:
                if e.errno in (errno.EEXIST, errno.ENOTEMPTY) or candidate.exists():
                    suffix += 1
                    continue
                raise
            return [candidate / f'{file_kind.value}.csv' for file_kind in ordered_files]
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def export_pnl_report(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        files: Collection[PnlExportFile] | None = None,
        directory_path: Path | None = None,
) -> PnlExportResult:
    """Export normalized, formula-free PnL report CSV(s) or ZIP archive.

    When `directory_path` is provided (Electron mode), stages the selected `.csv` files and
    atomically publishes them into a fresh `rotki_pnl_<period>_<ccy>_<method>` subdirectory
    without overwriting prior exports. When `directory_path` is None (web mode), writes a
    temporary `.zip` archive (`rotki_pnl_<period>_<ccy>_<method>.zip`) when multiple files are
    selected, or a single temporary `<file>.csv` when exactly one file is selected.

    May raise:
    - InputError: if `files` is empty or `csv_export_delimiter` is invalid.
    - StaleCostBasisError: if materialized cost basis is stale.
    - CSVWriteError: if writing to disk fails.
    """
    requested = set(DEFAULT_PNL_EXPORT_FILES) if files is None else set(files)
    ordered_files = [
        file_kind for file_kind in DEFAULT_PNL_EXPORT_FILES if file_kind in requested
    ]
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

        settings = database.get_settings(cursor).for_cost_basis()
        delimiter = _validate_csv_delimiter(settings.csv_export_delimiter)
        ccy = settings.main_currency.serialize().lower()
        method = settings.cost_basis_method.serialize().lower()
        explorers = get_transaction_explorers(settings.frontend_settings) if need_common_parts else {}  # noqa: E501
        rule_resolver = CostBasisRules(database=database, cursor=cursor)
        rows = (
            _load_export_rows(cursor, filter_query, requested, need_summary=need_summary)
            if need_event_rows else []
        )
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
        location_paths = (
            DBLocations().display_paths(cursor)
            if need_common_parts or PnlExportFile.SUMMARY in requested else {}
        )
        addressbook: dict[tuple[str, str], str] = (
            {
                (address, blockchain): name
                for address, name, blockchain in cursor.execute(
                    'SELECT address, name, blockchain FROM address_book',
                )
            }
            if need_event_rows else {}
        )
        unpriced_basis = (
            query_unpriced_basis(cursor, rows, settings)
            if requested & {PnlExportFile.LOT_DISPOSALS, PnlExportFile.PNL_EVENTS}
            else UnpricedBasis()
        )
        if PnlExportFile.LOT_DISPOSALS in requested:
            disposal_lot_ids = {
                lot['lot_id']
                for row in rows
                if (
                    row.direction == CostBasisDirection.SPEND.value and
                    row.is_taxable == 1 and
                    row.proceeds is not None and
                    row.realized_pnl is not None and
                    row.counts_cost_basis is not False
                )
                for lot in row.lots_consumed
                if not lot.get('moved') and isinstance(lot.get('lot_id'), str)
            }
            lot_acquisitions = _load_lot_acquisition_info(
                cursor=cursor,
                lot_ids=disposal_lot_ids,
            )
        else:
            lot_acquisitions = {}
        if need_common_parts and len(rows) > 0:
            open_event_issues = _load_open_event_data_issues(
                cursor=cursor,
                event_ids={row.event_identifier for row in rows},
            )
            if settings.cost_basis_method == CostBasisMethod.FRANCE:
                _include_portfolio_issues(cursor, rows, open_event_issues)
        else:
            open_event_issues = {}

    ctx = _ExportContext(
        ccy=ccy,
        delimiter=delimiter,
        rows=rows,
        summary=summary,
        filter_query=filter_query,
        rule_resolver=rule_resolver,
        location_paths=location_paths,
        addressbook=addressbook,
        explorers=explorers,
        lot_acquisitions=lot_acquisitions,
        open_event_issues=open_event_issues,
        unpriced_basis=unpriced_basis,
        canada=settings.cost_basis_method == CostBasisMethod.CANADA,
        holding_period=HoldingPeriod.from_settings(settings),
    )
    bundle_name = _make_export_bundle_name(filter_query=filter_query, ccy=ccy, method=method)

    temp_dir: Path | None = None
    try:
        if directory_path is not None:
            written_paths = _publish_directory_export(
                directory_path=directory_path,
                bundle_name=bundle_name,
                ordered_files=ordered_files,
                ctx=ctx,
            )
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

        zip_name = f'{bundle_name}.zip'
        zip_path = temp_dir / zip_name
        with ZipFile(file=zip_path, mode='w', compression=ZIP_DEFLATED) as archive:
            for file_kind in ordered_files:
                with (
                    archive.open(
                        f'{file_kind.value}.csv',
                        mode='w',
                        force_zip64=True,
                    ) as raw_entry,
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
