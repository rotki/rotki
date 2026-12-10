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
  - In `pnl_events.csv`, `basis_consumed_{ccy}` is the inventory lot basis removed (matching
    `summary.csv` `basis_consumed_{ccy}`), `cost_basis_{ccy}` is the portion actually deducted in
    PnL (`'0'` for expense-only spends where `count_cost_basis_pnl=False`, matching
    `lot_disposals.csv` `cost_basis_{ccy}`), and `expense_{ccy}` is the full-spend deduction.
  - Across `lot_disposals.csv` rows for a disposal, column sums equal the materialized
    `pnl_events.csv` row identically (`==`) for `amount_disposed`, `proceeds_{ccy}`,
    `cost_basis_{ccy}`, `expense_{ccy}`, `taxable_pnl_{ccy}`, and `taxfree_pnl_{ccy}`, and every
    row satisfies `taxable_pnl_{ccy} + taxfree_pnl_{ccy} == total_pnl_{ccy}` identically.
  - Because the last lot absorbs any 78-digit `Decimal` rounding residual needed to reconcile
    `taxable_pnl` and `taxfree_pnl` sums, on non-terminating rates the last lot's
    `proceeds - cost_basis - expense` and `sum(lot_total_pnl)` vs `pnl_events.total_pnl` can
    differ by a few ULPs relative to magnitude (78 significant digits).
- `summary.csv` sections (`by_category`, `by_asset`, `by_location`, `by_month`, `grand_total`)
  are alternative rollups of the same grand total and must NOT be summed across sections.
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

from rotkehlchen.accounting.cost_basis.lots import BasisSource, CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import get_unprocessed_from_ts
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
    classify_pnl_event_category,
    get_disposal_lots_and_amount,
    get_eth2_nontaxable_slashing_loss,
    get_missing_lot_remainder,
    has_eth2_slashing_principal_spend,
    ignores_accounting_rule,
    includes_lot_disposals,
    is_acquisition_or_transfer_row,
    load_cost_basis_event_rows,
    parse_incomplete_swap_leg_ids,
    query_pnl_report_summary,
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
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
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
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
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
_INVALID_CSV_DELIMITERS: Final = ('\r', '\n', '"')
_SAFE_FILENAME_RE: Final = re.compile(r'[^a-z0-9_-]+')
_ACB_METHOD: Final = CostBasisMethod.ACB.serialize()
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
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in _INVALID_CSV_DELIMITERS:  # noqa: E501
        raise InputError(
            'Configured csv_export_delimiter must be a single character (not a quote or newline)',
        )
    return delimiter


def _sanitize_csv_text(value: str) -> str:
    """Neutralize leading spreadsheet formula triggers on non-numeric text cells."""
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


_MAX_SCOPED_ISSUE_EVENT_IDS: Final = 5_000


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
            return None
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
    location: str
    location_label: str | None
    basis_source: str


class _DisposalLotEntry(NamedTuple):
    """Pre-parsed disposal lot entry to avoid repeated `FVal` conversions."""
    lot: dict[str, Any] | None
    amount: FVal
    basis_per_unit: FVal
    taxable: bool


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
    symbol_cache: dict[str, str] = field(default_factory=dict)
    fiat_cache: dict[str, bool] = field(default_factory=dict)
    account_label_cache: dict[tuple[str, str], str] = field(default_factory=dict)
    location_path_cache: dict[LocationIdentifier, str] = field(default_factory=dict)

    def resolve_asset_symbol(self, asset_id: str) -> str:
        """Resolve CSV-sanitized asset symbol and populate `fiat_cache` in one `Asset` lookup."""
        if (symbol := self.symbol_cache.get(asset_id)) is not None:
            return symbol
        try:
            asset = Asset(asset_id)
            symbol, is_fiat = _sanitize_csv_text(asset.symbol_or_name()), asset.is_fiat()
        except UnknownAsset:
            symbol, is_fiat = _sanitize_csv_text(asset_id), False
        self.symbol_cache[asset_id] = symbol
        self.fiat_cache[asset_id] = is_fiat
        return symbol

    def resolve_location_path(self, location_id: LocationIdentifier) -> str:
        """Resolve CSV-sanitized display path for `location_id`."""
        if (cached := self.location_path_cache.get(location_id)) is not None:
            return cached
        sanitized = _sanitize_csv_text(self.location_paths.get(location_id, location_id))
        self.location_path_cache[location_id] = sanitized
        return sanitized

    def resolve_rule_info(self, row: CostBasisEventRow) -> RuleInformation | None:
        """Resolve the effective accounting rule for `row`, honoring built-in rule exclusions.

        Paired swap fees (`swap_out_event_id is not None`) are priced by `_price_swap` rather
        than any standalone fee rule, matching `query_pnl_report_summary` attribution.
        """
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
            return None
        return self.rule_resolver.resolve_info(
            event_identifier=row.event_identifier,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            counterparty=row.counterparty,
        )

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

    def resolve_account_label(self, row: CostBasisEventRow) -> str:
        """Resolve display `account_label`, using validator ID on ETH2 validator-side rows."""
        if (
            row.protocol == CPT_ETH2 and
            row.validator_index is not None and
            row.validator_index != UNKNOWN_VALIDATOR_INDEX
        ):
            return f'validator:{row.validator_index}'
        return self.enrich_account_label(row.location, row.location_label)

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
            self.resolve_location_path(location_id),
            self.resolve_account_label(row),
            _sanitize_csv_text(row.protocol or ''),
            asset_symbol,
            _sanitize_csv_text(row.asset_id),
            row.direction,
            str(row.amount if amount is None else amount),
        )
        trailing = (
            self.open_event_issues.get(row.event_identifier, ''),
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


def _counts_entire_amount_spend(row: CostBasisEventRow, rule: BaseEventSettings | None) -> bool:
    """Return whether a taxable spend deducted full spend proceeds, using persisted state."""
    if row.counts_entire_amount_spend is not None:
        return row.counts_entire_amount_spend
    if (
        row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT or
        row.swap_out_event_id is not None
    ):
        return True
    if rule is not None:
        return rule.taxable and rule.count_entire_amount_spend
    return (
        row.entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
        row.event_subtype == HistoryEventSubType.FEE
    )


def _is_missing_remainder_taxable(
        row: CostBasisEventRow,
        disposal_lots: Sequence[dict[str, Any]],
        count_entire_amount_spend: bool,
) -> bool:
    """Return whether an uncovered disposal remainder was treated as taxable by the engine."""
    if row.uncovered_taxable is not None:
        return row.uncovered_taxable
    # Fallback for rows materialized before `uncovered_taxable` was persisted: the engine only
    # treats a dust shortfall as tax-free when every matched lot is tax-free.
    if (
        disposal_lots and
        all(not lot.get('taxable', True) for lot in disposal_lots) and
        row.proceeds is not None and
        row.realized_pnl is not None
    ):
        realized = FVal(row.realized_pnl)
        if count_entire_amount_spend:
            return realized != -FVal(row.proceeds)
        return realized != ZERO
    return True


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
    missing_taxable = (
        missing_amount > ZERO and
        _is_missing_remainder_taxable(
            row=row,
            disposal_lots=disposal_lots,
            count_entire_amount_spend=_counts_entire_amount_spend(row, rule),
        )
    )
    has_taxable = any(lot.get('taxable', True) for lot in disposal_lots) or missing_taxable
    has_taxfree = (
        any(not lot.get('taxable', True) for lot in disposal_lots) or
        (missing_amount > ZERO and not missing_taxable)
    )
    if has_taxfree and (has_taxable or FVal(row.realized_pnl) != ZERO):
        return 'mixed'
    return 'tax_free' if has_taxfree else 'taxable'


def _allocate_lot_amounts(
        entries: Sequence[_DisposalLotEntry],
        *,
        event_proceeds: FVal,
        event_basis: FVal,
        event_taxfree_pnl: FVal,
        disposal_amount: FVal,
        exact_coverage: bool,
) -> list[tuple[FVal, FVal]]:
    """Allocate `(lot_proceeds, lot_cost_basis)` per disposal entry so sums reconcile exactly."""
    unit_price = event_proceeds / disposal_amount if disposal_amount > ZERO else ZERO

    # 1. Allocate cost basis with remainder on the last non-missing lot so sum == event_basis.
    cost_bases: list[FVal] = []
    last_lot_idx = max((i for i, e in enumerate(entries) if e.lot is not None), default=-1)
    allocated_basis = ZERO
    for idx, entry in enumerate(entries):
        if entry.lot is None:
            basis = ZERO
        elif idx == last_lot_idx and exact_coverage:
            basis = event_basis - allocated_basis
        else:
            basis = entry.amount * entry.basis_per_unit
            allocated_basis += basis
        cost_bases.append(basis)

    # 2. Partition proceeds across tax-free vs taxable classes so both PnL sums reconcile exactly.
    taxfree_indices = [i for i, e in enumerate(entries) if not e.taxable]
    taxable_indices = [i for i, e in enumerate(entries) if e.taxable]
    proceeds_list: list[FVal] = [ZERO] * len(entries)
    if not exact_coverage:
        for idx, entry in enumerate(entries):
            proceeds_list[idx] = entry.amount * unit_price
        return list(zip(proceeds_list, cost_bases, strict=True))

    if taxfree_indices and taxable_indices:
        taxfree_basis_sum = sum((cost_bases[i] for i in taxfree_indices), start=ZERO)
        target_taxfree_proceeds = event_taxfree_pnl + taxfree_basis_sum
        target_taxable_proceeds = event_proceeds - target_taxfree_proceeds
    elif taxfree_indices:
        target_taxfree_proceeds = event_proceeds
        target_taxable_proceeds = ZERO
    else:
        target_taxfree_proceeds = ZERO
        target_taxable_proceeds = event_proceeds

    for group_indices, target_proceeds in (
        (taxfree_indices, target_taxfree_proceeds),
        (taxable_indices, target_taxable_proceeds),
    ):
        if not group_indices:
            continue
        allocated_group = ZERO
        last_group_idx = group_indices[-1]
        for idx in group_indices:
            if idx == last_group_idx:
                proceeds_list[idx] = target_proceeds - allocated_group
            else:
                lot_proceeds = entries[idx].amount * unit_price
                proceeds_list[idx] = lot_proceeds
                allocated_group += lot_proceeds

    return list(zip(proceeds_list, cost_bases, strict=True))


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
        eth2_bd = row.eth2_receive_breakdown if is_receive else None
        if is_receive:
            disposal_lots: list[dict[str, Any]] = []
            disposal_amount = row.amount if eth2_bd is None else eth2_bd.reward_amount
        else:
            disposal_lots, disposal_amount = _get_disposal_lots_and_amount(row)
        leading, middle, trailing = ctx.common_event_parts(row, amount=disposal_amount)

        if row.realized_pnl is None:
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
                proceeds_val = FVal(row.proceeds)
                proceeds_str = str(proceeds_val)
                unit_price_str = str(proceeds_val / disposal_amount) if disposal_amount > ZERO else ''  # noqa: E501
                expense_str = (
                    str(proceeds_val) if _counts_entire_amount_spend(row, rule) else '0'
                )
            else:
                proceeds_str = unit_price_str = expense_str = ''

        if is_receive:
            basis_consumed_str = cost_basis_str = '0'
            lots_count_str, basis_source_str = '0', row.basis_source or ''
        else:
            if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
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
            cost_basis_str = basis_consumed_str if counts_basis else '0'
            lots_count_str, basis_source_str = str(len(disposal_lots)), ''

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
            _compute_tax_status(
                row=row,
                rule=rule,
                fiat_cache=ctx.fiat_cache,
                disposal_lots=disposal_lots,
                disposal_amount=disposal_amount,
            ),
            lots_count_str,
            basis_source_str,
            _sanitize_csv_text(resolve_effective_rule_label(row, rule_info)),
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
        asset_symbol = ctx.resolve_asset_symbol(row.asset_id)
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

        count_entire_amount_spend = _counts_entire_amount_spend(row, rule)
        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
        ).value
        disposal_ts_sec = ts_ms_to_sec(TimestampMS(row.timestamp_ms))
        disposal_ts_utc, disposal_date = _format_utc_ts_and_date(disposal_ts_sec)
        prefix = (
            str(row.event_identifier),
            _sanitize_csv_text(row.group_identifier),
            disposal_ts_utc,
            disposal_date,
            category,
            _sanitize_csv_text(row.location),
            ctx.resolve_account_label(row),
            _sanitize_csv_text(row.protocol or ''),
            asset_symbol,
            _sanitize_csv_text(row.asset_id),
        )
        event_proceeds = FVal(row.proceeds)
        event_realized_pnl = FVal(row.realized_pnl)
        event_taxfree_pnl = ZERO if row.taxfree_pnl is None else FVal(row.taxfree_pnl)
        is_acb = row.method == _ACB_METHOD

        entries: list[_DisposalLotEntry] = [
            _DisposalLotEntry(
                lot=lot,
                amount=FVal(lot['amount_consumed']),
                basis_per_unit=FVal(lot['basis_per_unit']),
                taxable=bool(lot.get('taxable', True)),
            )
            for lot in disposal_lots
        ]
        if missing_amount > ZERO:
            entries.append(_DisposalLotEntry(
                lot=None,
                amount=missing_amount,
                basis_per_unit=ZERO,
                taxable=_is_missing_remainder_taxable(
                    row=row,
                    disposal_lots=disposal_lots,
                    count_entire_amount_spend=count_entire_amount_spend,
                ),
            ))

        if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
            event_basis = sum(
                (
                    entry.amount * entry.basis_per_unit
                    for entry in entries if entry.lot is not None
                ),
                start=ZERO,
            )
        else:
            event_basis = ZERO if row.basis_removed is None else FVal(row.basis_removed)

        exact_coverage = sum((entry.amount for entry in entries), start=ZERO) == disposal_amount
        allocated = _allocate_lot_amounts(
            entries,
            event_proceeds=event_proceeds,
            event_basis=event_basis,
            event_taxfree_pnl=event_taxfree_pnl,
            disposal_amount=disposal_amount,
            exact_coverage=exact_coverage,
        )
        last_idx = len(entries) - 1
        allocated_taxable_pnl = allocated_taxfree_pnl = ZERO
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
                acquired_ts_utc, acquired_date = _format_utc_ts_and_date(acquired_ts_sec)
                lot_basis_source = lot.get('basis_source')
                if (acq := ctx.lot_acquisitions.get(lot_id)) is None:
                    acq_location = acq_label = ''
                    acq_basis_source = lot_basis_source if isinstance(lot_basis_source, str) else ''  # noqa: E501
                else:
                    acq_loc = LocationIdentifier(acq.location)
                    acq_location = _sanitize_csv_text(acq_loc)
                    acq_label = ctx.enrich_account_label(acq_loc, acq.location_label)
                    acq_basis_source = (
                        lot_basis_source if isinstance(lot_basis_source, str) else acq.basis_source
                    )
                holding_days = '' if is_acb else str((disposal_ts_sec - acquired_ts_sec) // DAY_IN_SECONDS)  # noqa: E501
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
            )


def _summary_row_label(ctx: _ExportContext, section: str, key: str) -> str:
    if section == 'by_category':
        return _sanitize_csv_text(_CATEGORY_LABELS.get(key, key))
    if section == 'by_asset':
        return ctx.resolve_asset_symbol(key)
    if section == 'by_location':
        return ctx.resolve_location_path(LocationIdentifier(key))
    if section == 'by_month' and key == UNKNOWN_MONTH_KEY:
        return 'Unknown'
    return _sanitize_csv_text(key)


def _iter_summary_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    assert ctx.summary is not None
    breakdowns = ctx.summary['breakdowns']
    for section in ('by_category', 'by_asset', 'by_location', 'by_month'):
        for item in breakdowns[section]:
            key = str(item['key'])
            yield (
                section,
                _sanitize_csv_text(key),
                _summary_row_label(ctx, section, key),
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
            'Grand Total',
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
        _sanitize_csv_text(_format_filter_scope(ctx.filter_query)),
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


def _make_eth2_principal_receive_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
) -> tuple[str, ...]:
    assert row.eth2_receive_breakdown is not None
    bd = row.eth2_receive_breakdown
    leading, middle, trailing = ctx.common_event_parts(row, amount=bd.principal_amount)
    basis_unit_str = (
        str(bd.principal_basis / bd.principal_amount)
        if bd.principal_amount > ZERO else ''
    )
    return (
        *leading,
        AcquisitionMovementType.TRANSFER.value,
        *middle,
        basis_unit_str,
        str(bd.principal_basis),
        BasisSource.TRANSFER_IN.value,
        _sanitize_csv_text(','.join(bd.principal_lot_ids)),
        BUILTIN_RULE_LABEL,
        *trailing,
    )


def _make_eth2_principal_spend_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
) -> tuple[str, ...]:
    principal_amount = (
        row.eth2_principal_amount if row.eth2_principal_amount is not None else row.amount
    )
    if row.eth2_principal_basis is not None:
        total_basis = row.eth2_principal_basis
    else:
        moved_lots = [lot for lot in row.lots_consumed if lot.get('moved')]
        total_basis = sum(
            (FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit']) for lot in moved_lots),
            start=ZERO,
        )
    basis_unit_str = str(total_basis / principal_amount) if principal_amount > ZERO else ''
    if row.eth2_principal_lot_ids is not None:
        lot_ids = ','.join(row.eth2_principal_lot_ids)
    else:
        moved_lots = [lot for lot in row.lots_consumed if lot.get('moved')]
        lot_ids = ','.join(dict.fromkeys(
            str(lot['lot_id']) for lot in moved_lots if 'lot_id' in lot
        ))
    leading, middle, trailing = ctx.common_event_parts(row, amount=principal_amount)
    return (
        *leading,
        AcquisitionMovementType.TRANSFER.value,
        *middle,
        basis_unit_str,
        str(total_basis),
        '',
        _sanitize_csv_text(lot_ids),
        BUILTIN_RULE_LABEL,
        *trailing,
    )


def _make_eth2_nontaxable_loss_spend_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
        loss_lots: Sequence[dict[str, Any]],
        loss_amount: FVal,
) -> tuple[str, ...]:
    loss_basis = sum(
        (FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit']) for lot in loss_lots),
        start=ZERO,
    )
    basis_unit_str = str(loss_basis / loss_amount) if loss_amount > ZERO else ''
    lot_ids = ','.join(dict.fromkeys(
        str(lot['lot_id']) for lot in loss_lots if 'lot_id' in lot
    ))
    leading, middle, trailing = ctx.common_event_parts(row, amount=loss_amount)
    return (
        *leading,
        AcquisitionMovementType.SLASHING_LOSS.value,
        *middle,
        basis_unit_str,
        str(loss_basis),
        '',
        _sanitize_csv_text(lot_ids),
        BUILTIN_RULE_LABEL,
        *trailing,
    )


def _make_eth2_cleanup_spend_row(
        ctx: _ExportContext,
        row: CostBasisEventRow,
) -> tuple[str, ...]:
    assert row.eth2_cleanup_amount is not None
    assert row.eth2_cleanup_basis is not None
    cleanup_amount = row.eth2_cleanup_amount
    cleanup_basis = row.eth2_cleanup_basis
    basis_unit_str = str(cleanup_basis / cleanup_amount) if cleanup_amount > ZERO else ''
    lot_ids = ','.join(row.eth2_cleanup_lot_ids) if row.eth2_cleanup_lot_ids else ''
    leading, middle, trailing = ctx.common_event_parts(row, amount=cleanup_amount)
    return (
        *leading,
        AcquisitionMovementType.VALIDATOR_CLEANUP.value,
        *middle,
        basis_unit_str,
        str(cleanup_basis),
        '',
        _sanitize_csv_text(lot_ids),
        BUILTIN_RULE_LABEL,
        *trailing,
    )


def _iter_acquisitions_rows(ctx: _ExportContext) -> Iterator[tuple[str, ...]]:
    for row in ctx.rows:
        if not is_acquisition_or_transfer_row(row.is_taxable):
            # A mixed principal+reward ETH2 exit has `is_taxable=1` for its reward leg; emit the
            # non-taxable principal transfer-in component here so quantities reconcile end-to-end.
            if (
                row.direction == CostBasisDirection.RECEIVE.value and
                row.eth2_receive_breakdown is not None
            ):
                yield _make_eth2_principal_receive_row(ctx, row)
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
                if row.eth2_cleanup_amount is not None and row.eth2_cleanup_amount > ZERO:
                    # Emit leftover validator balance drained on exit as a separate adjustment.
                    yield _make_eth2_cleanup_spend_row(ctx, row)
            continue

        # A non-taxable mixed ETH2 exit also combines principal transfer-in + reward acquisition;
        # emit both components separately so quantities and per-unit bases stay exact.
        if (
            row.direction == CostBasisDirection.RECEIVE.value and
            (bd := row.eth2_receive_breakdown) is not None
        ):
            yield _make_eth2_principal_receive_row(ctx, row)
            leading, middle, trailing = ctx.common_event_parts(row, amount=bd.reward_amount)
            yield (
                *leading,
                AcquisitionMovementType.ACQUISITION.value,
                *middle,
                str(bd.reward_basis_per_unit),
                str(bd.reward_amount * bd.reward_basis_per_unit),
                row.basis_source or '',
                str(row.event_identifier),
                BUILTIN_RULE_LABEL,
                *trailing,
            )
            continue

        if (
            row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
            row.direction == CostBasisDirection.SPEND.value
        ):
            has_cleanup = row.eth2_cleanup_amount is not None and row.eth2_cleanup_amount > ZERO
            loss_lots, loss_amount = get_eth2_nontaxable_slashing_loss(
                entry_type=row.entry_type,
                direction=row.direction,
                is_taxable=row.is_taxable,
                lots_consumed=row.lots_consumed,
            )
            if loss_amount > ZERO:
                principal_amount = (
                    row.eth2_principal_amount if row.eth2_principal_amount is not None else row.amount  # noqa: E501
                )
                if principal_amount > ZERO:
                    yield _make_eth2_principal_spend_row(ctx, row)
                yield _make_eth2_nontaxable_loss_spend_row(ctx, row, loss_lots, loss_amount)
                if has_cleanup:
                    yield _make_eth2_cleanup_spend_row(ctx, row)
                continue
            if row.eth2_principal_basis is not None or has_cleanup:
                if row.eth2_principal_basis is not None:
                    yield _make_eth2_principal_spend_row(ctx, row)
                if has_cleanup:
                    yield _make_eth2_cleanup_spend_row(ctx, row)
                continue

        effective_amount = (
            row.eth2_principal_amount
            if row.direction == CostBasisDirection.SPEND.value and row.eth2_principal_amount is not None  # noqa: E501
            else row.amount
        )
        leading, middle, trailing = ctx.common_event_parts(row, amount=effective_amount)
        if row.direction == CostBasisDirection.RECEIVE.value:
            if row.basis_per_unit is None:
                basis_unit_str = total_basis_str = ''
            else:
                basis_unit = FVal(row.basis_per_unit)
                basis_unit_str = str(basis_unit)
                total_basis_str = str(effective_amount * basis_unit)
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
                if (
                    row.basis_transfer_in_event_id is not None or
                    row.entry_type in {
                        HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
                        HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
                    } or
                    row.event_type in {
                        HistoryEventType.TRANSFER,
                        HistoryEventType.DEPOSIT,
                        HistoryEventType.WITHDRAWAL,
                    }
                )
                else AcquisitionMovementType.NONTAXABLE_SPEND.value
            )

        rule_info = ctx.resolve_rule_info(row)
        yield (
            *leading,
            movement_type,
            *middle,
            basis_unit_str,
            total_basis_str,
            basis_source,
            _sanitize_csv_text(lot_ids),
            _sanitize_csv_text(resolve_effective_rule_label(row, rule_info)),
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
            *_COMMON_SUFFIX_HEADERS,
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
            'tax_status', 'method',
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
    """Batch-load acquisition location, account label, and basis source for numeric `lot_id`s."""
    numeric_ids = sorted({
        int(lot_id) for lot_id in lot_ids if lot_id.isascii() and lot_id.isdigit()
    })
    info: dict[str, _LotAcquisitionInfo] = {}
    for chunk, placeholders in get_query_chunks(data=numeric_ids):
        for event_id, location, location_label, basis_source in cursor.execute(
            'SELECT he.identifier, he.location, he.location_label, ecb.basis_source '
            'FROM history_events AS he '
            'LEFT JOIN event_cost_basis AS ecb '
            'ON ecb.event_identifier = he.identifier '
            "AND ecb.direction = 'receive' "
            'AND ecb.basis_source IS NOT NULL '
            f'WHERE he.identifier IN ({placeholders})',
            chunk,
        ):
            info[str(event_id)] = _LotAcquisitionInfo(
                location=location,
                location_label=location_label,
                basis_source=basis_source or '',
            )
    return info


def _load_open_event_data_issues(
        cursor: DBCursor,
        event_ids: Collection[int] | None = None,
) -> dict[int, str]:
    """Load open event-scoped data issues, including incomplete-swap leg matches.

    When `event_ids` is provided and small enough for chunked `IN` predicates, filters directly in
    SQLite so narrow exports avoid streaming unrelated open issues into Python.
    """
    event_id_set = None if event_ids is None else set(event_ids)
    if event_id_set is not None and len(event_id_set) == 0:
        return {}

    state_placeholders = ', '.join('?' * len(OPEN_ISSUE_STATES))
    incomplete_swap_kind = IssueKind.INCOMPLETE_SWAP.value
    issues_by_event: defaultdict[int, set[str]] = defaultdict(set)

    if event_id_set is not None and len(event_id_set) <= _MAX_SCOPED_ISSUE_EVENT_IDS:
        for chunk, id_placeholders in get_query_chunks(data=sorted(event_id_set)):
            for kind, event_id in cursor.execute(
                'SELECT kind, event_identifier FROM data_issues '
                f'WHERE state IN ({state_placeholders}) '
                f'AND event_identifier IN ({id_placeholders})',
                [*OPEN_ISSUE_STATES, *chunk],
            ):
                issues_by_event[event_id].add(kind)

        for (payload_json,) in cursor.execute(
            'SELECT payload_json FROM data_issues '
            f'WHERE kind = ? AND state IN ({state_placeholders})',
            [incomplete_swap_kind, *OPEN_ISSUE_STATES],
        ):
            if payload_json:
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
                include_eth2_mixed_rows=True,
            )
    return load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query)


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

        settings = database.get_settings(cursor)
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
        if PnlExportFile.LOT_DISPOSALS in requested:
            disposal_lot_ids = {
                lot['lot_id']
                for row in rows
                if (
                    row.direction == CostBasisDirection.SPEND.value and
                    row.is_taxable == 1 and
                    row.proceeds is not None and
                    row.realized_pnl is not None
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
            tf = filter_query.timestamp_filter
            is_filtered = (
                tf.from_ts is not None or
                tf.to_ts is not None or
                _format_filter_scope(filter_query) != 'all_events'
            )
            issue_event_ids = (
                {row.event_identifier for row in rows}
                if is_filtered or len(rows) <= _MAX_SCOPED_ISSUE_EVENT_IDS else None
            )
            open_event_issues = _load_open_event_data_issues(
                cursor=cursor,
                event_ids=issue_event_ids,
            )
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
