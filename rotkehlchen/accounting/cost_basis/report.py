"""History-based PnL report summary queries and shared classification/rule helpers."""
import heapq
import json
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from rotkehlchen.accounting.cost_basis.base import remaining_after_consumption
from rotkehlchen.accounting.cost_basis.canada import (
    LOSS_PRICE_LINK,
    PENDING_POOL_PRICES,
    SUPERFICIAL_LOSS,
    CanadianPoolPrices,
)
from rotkehlchen.accounting.cost_basis.disposals import (
    HoldingPeriod,
    HoldingTerm,
    holding_period_amounts,
)
from rotkehlchen.accounting.cost_basis.france import trace_portfolio_prices
from rotkehlchen.accounting.cost_basis.lots import (
    ACB_INHERITED_RECEIPTS,
    ACB_POOL_DEPLETED,
    ACB_POOL_DEPLETED_SQL,
    ACB_POOL_RESET,
    ACB_SOURCE_EVENT_IDS,
    BASIS_DEPENDENCY_EVENT_IDS,
    BASIS_TRANSFER_IN_EVENT_ID,
    COUNTS_COST_BASIS,
    COUNTS_ENTIRE_AMOUNT_SPEND,
    ETH2_CLEANUP_AMOUNT,
    ETH2_CLEANUP_BASIS,
    ETH2_CLEANUP_LOT_IDS,
    ETH2_PRINCIPAL_AMOUNT,
    ETH2_PRINCIPAL_BASIS,
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_REWARD_AMOUNT,
    ETH2_REWARD_BASIS_PER_UNIT,
    POSITION_DISPOSAL_AMOUNT,
    PREFORK_PAYMENT_AMOUNT,
    SPEND_METADATA_KEYS,
    SWAP_OUT_EVENT_ID,
    TRANSFER_ACB_SOURCE_EVENT_IDS,
    UNCOVERED_TAXABLE,
    BasisSource,
    CostBasisDirection,
    Eth2ReceiveBreakdown,
    Eth2TransferSlice,
    sum_lot_quantities,
)
from rotkehlchen.accounting.cost_basis.pnl import (
    evaluated_through_ts_ms,
    get_unprocessed_from_ts,
    is_builtin_cost_basis_event,
    is_internal_transfer_spend,
    parse_receive_metadata,
    resolve_cost_basis_row_rule,
    with_pnl_timestamp_bounds,
)
from rotkehlchen.accounting.cost_basis.pools import (
    owner_pool,
    owner_pool_filter,
    pool_filter,
    pool_key_for,
)
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies, SharedPrice
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.accounting.cost_basis.swap_lookahead import event_buckets
from rotkehlchen.accounting.cost_basis.uk import (
    UK_DAY_SOURCES,
    UK_MATCH,
    UK_POOLED_AMOUNT,
    UK_TRANSFER_FEES,
)
from rotkehlchen.accounting.cost_basis.uk_prices import (
    UK_PENDING_INPUTS,
    UK_PENDING_PRICES,
    pending_price_inputs,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_KFEE
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import ALL_EVENTS_DATA_JOIN, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import serialize_db_setting
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import (
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import LOCATION_KRAKEN
from rotkehlchen.tasks.historical_balances import (
    Bucket,
    _get_wallet_protocol,
    get_single_exchange_labels,
    resolve_bucket_asset_ids,
)
from rotkehlchen.types import CostBasisMethod, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.accounting_rules import RuleInformation
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.db.settings import DBSettings


class PnlEventCategory(StrEnum):
    """Deterministic category grouping for realized event_cost_basis rows."""
    STAKING_REWARD = 'staking_reward'
    INCOME = 'income'
    FEE = 'fee'
    DISPOSAL = 'disposal'


class PnlRuleScope(StrEnum):
    """Scope classification of an applied accounting rule."""
    DEFAULT = 'default'
    PROTOCOL = 'protocol'
    EVENT_OVERRIDE = 'event_override'


class PnlExportFile(StrEnum):
    """Exportable CSV files for the history-based PnL report bundle."""
    PNL_EVENTS = 'pnl_events'
    LOT_DISPOSALS = 'lot_disposals'
    SUMMARY = 'summary'
    RULES_AND_SETTINGS = 'rules_and_settings'
    ACQUISITIONS_AND_TRANSFERS = 'acquisitions_and_transfers'


class AcquisitionMovementType(StrEnum):
    """Machine-readable classification of rows in `acquisitions_and_transfers.csv`."""
    ACQUISITION = 'acquisition'
    TRANSFER = 'transfer'
    SLASHING_LOSS = 'slashing_loss'
    VALIDATOR_CLEANUP = 'validator_cleanup'
    NONTAXABLE_SPEND = 'nontaxable_spend'


DEFAULT_PNL_EXPORT_FILES: Final[tuple[PnlExportFile, ...]] = (
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.LOT_DISPOSALS,
    PnlExportFile.SUMMARY,
    PnlExportFile.RULES_AND_SETTINGS,
    PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
)

CATEGORY_ORDER: Final[tuple[PnlEventCategory, ...]] = (
    PnlEventCategory.DISPOSAL,
    PnlEventCategory.STAKING_REWARD,
    PnlEventCategory.INCOME,
    PnlEventCategory.FEE,
)

RULES_AND_SETTINGS_METADATA_KEYS: Final[tuple[str, ...]] = (
    'period_start_utc',
    'period_end_utc',
    'filter_scope',
    'exported_at_utc',
    'rotki_version',
    'profit_currency',
)

BUILTIN_RULE_LABEL: Final = 'built_in'

RULES_AND_SETTINGS_HEALTH_KEYS: Final[tuple[str, ...]] = (
    'stale',
    'unpriced_events',
    'open_data_issues',
    'unruled_events',
)

RULES_AND_SETTINGS_STATIC_ROWS: Final = (
    len(RULES_AND_SETTINGS_METADATA_KEYS) +
    len(COST_BASIS_SETTINGS) +
    len(RULES_AND_SETTINGS_HEALTH_KEYS)
)
UNKNOWN_MONTH_KEY: Final = 'unknown'
MAX_UNRULED_EVENT_GROUPS: Final = 100
MAX_UNRULED_EVENTS_PER_GROUP: Final = 20

_UNSET: Final = 'unset'
_MAX_INLINE_FILTER_VALUES: Final = 500
_RULE_IGNORED_ENTRY_TYPES: Final = frozenset((
    HistoryBaseEntryType.ETH_BLOCK_EVENT,
    HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
    HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
))
# Issue kinds on a swap's pricing-dependency event (outgoing leg or capitalized fee) that can
# affect the price/value used to compute basis or proceeds.
_PRICING_DEPENDENCY_ISSUE_KINDS: Final = frozenset((
    IssueKind.MISSING_PRICE.value,
    IssueKind.INVALID_EVENT_AMOUNT.value,
))

_FULL_COST_BASIS_COLUMNS: Final = (
    'cost_basis.event_identifier, history_events.group_identifier, '
    'cost_basis.timestamp, history_events.entry_type, history_events.type, '
    'history_events.subtype, chain_events_info.counterparty, cost_basis.location, '
    'cost_basis.location_label, cost_basis.protocol, cost_basis.asset, '
    'history_events.amount, cost_basis.direction, cost_basis.lot_created_id, '
    'cost_basis.basis_per_unit, cost_basis.basis_source, cost_basis.lots_consumed_json, '
    'cost_basis.proceeds, cost_basis.realized_pnl, cost_basis.taxfree_pnl, '
    'cost_basis.basis_removed, cost_basis.is_taxable, cost_basis.method, '
    'chain_events_info.tx_ref, history_events.extra_data, history_events.notes, cost_basis.id, '
    'eth_staking_events_info.validator_index, chain_events_info.address, '
    'eth_staking_events_info.is_exit_or_blocknumber, history_events.location_label, '
    'history_events.asset'
)
_SUMMARY_COST_BASIS_COLUMNS: Final = (
    'cost_basis.event_identifier, cost_basis.location, '
    'cost_basis.location_label, cost_basis.protocol, cost_basis.asset, cost_basis.timestamp, '
    'cost_basis.direction, cost_basis.lot_created_id, cost_basis.basis_source, '
    'cost_basis.lots_consumed_json, cost_basis.proceeds, cost_basis.realized_pnl, '
    'cost_basis.taxfree_pnl, cost_basis.basis_removed, cost_basis.is_taxable, '
    'history_events.entry_type, history_events.type, history_events.subtype, '
    'history_events.amount, chain_events_info.counterparty, history_events.asset, cost_basis.id, '
    'history_events.group_identifier, history_events.location_label'
)
_ISSUE_SCOPE_COST_BASIS_COLUMNS: Final = (
    'cost_basis.id, cost_basis.event_identifier, cost_basis.location, '
    'cost_basis.location_label, cost_basis.protocol, cost_basis.asset, '
    'cost_basis.direction, cost_basis.lot_created_id, cost_basis.basis_source, '
    'cost_basis.lots_consumed_json, history_events.entry_type, '
    'cost_basis.is_taxable, cost_basis.realized_pnl IS NULL'
)


_INVALID_CSV_DELIMITERS: Final = ('\r', '\n', '"')


def is_valid_csv_delimiter(value: object) -> bool:
    """Return whether `value` is a single safe character usable as a CSV delimiter."""
    return isinstance(value, str) and len(value) == 1 and value not in _INVALID_CSV_DELIMITERS


class CostBasisEventRow(NamedTuple):
    """Materialized `event_cost_basis` row joined with its history event metadata."""
    event_identifier: int
    group_identifier: str
    timestamp_ms: TimestampMS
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
    basis_dependency_event_ids: tuple[int, ...] = ()
    row_id: int = 0
    swap_out_event_id: int | None = None
    counts_cost_basis: bool | None = None
    counts_entire_amount_spend: bool | None = None
    acb_source_event_ids: tuple[int, ...] | None = None
    basis_transfer_in_event_id: int | None = None
    uncovered_taxable: bool | None = None
    eth2_principal: Eth2TransferSlice | None = None
    eth2_cleanup: Eth2TransferSlice | None = None
    eth2_receive_breakdown: Eth2ReceiveBreakdown | None = None
    validator_index: int | None = None
    address: str | None = None
    is_exit_or_blocknumber: int | None = None
    event_location_label: str | None = None
    event_asset_id: str | None = None
    pool_basis: FVal | None = None
    position_disposal_amount: FVal | None = None
    superficial_loss: FVal = ZERO
    uk_pending_prices: tuple[int, ...] = ()


def _extract_int_field(entry: Mapping[str, Any], key: str) -> int | None:
    raw = entry.get(key)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _extract_bool_field(entry: Mapping[str, Any], key: str) -> bool | None:
    raw = entry.get(key)
    return raw if isinstance(raw, bool) else None


def _extract_fval_field(entry: Mapping[str, Any], key: str) -> FVal | None:
    raw = entry.get(key)
    return FVal(raw) if isinstance(raw, str) and raw != '' else None


def _extract_eth2_transfer_slice(
        entry: Mapping[str, Any],
        amount_key: str,
        basis_key: str,
        lot_ids_key: str | None = None,
) -> Eth2TransferSlice | None:
    if amount_key not in entry:
        return None
    if (
        (amount := _extract_fval_field(entry, amount_key)) is None or
        (basis := _extract_fval_field(entry, basis_key)) is None
    ):
        return None
    raw_lot_ids = entry.get(lot_ids_key) if lot_ids_key is not None else None
    lot_ids = tuple(str(lid) for lid in raw_lot_ids) if isinstance(raw_lot_ids, list) else ()
    return Eth2TransferSlice(amount=amount, basis=basis, lot_ids=lot_ids)


def _extract_eth2_receive_breakdown(metadata: Mapping[str, Any]) -> Eth2ReceiveBreakdown | None:
    if ETH2_REWARD_AMOUNT not in metadata:
        return None
    if (
        (principal_amount := _extract_fval_field(metadata, ETH2_PRINCIPAL_AMOUNT)) is None or
        (principal_basis := _extract_fval_field(metadata, ETH2_PRINCIPAL_BASIS)) is None or
        (reward_amount := _extract_fval_field(metadata, ETH2_REWARD_AMOUNT)) is None or
        (reward_basis := _extract_fval_field(metadata, ETH2_REWARD_BASIS_PER_UNIT)) is None
    ):
        return None
    raw_lot_ids = metadata.get(ETH2_PRINCIPAL_LOT_IDS)
    principal_lot_ids = (
        tuple(str(lid) for lid in raw_lot_ids) if isinstance(raw_lot_ids, list) else ()
    )
    return Eth2ReceiveBreakdown(
        principal_amount=principal_amount,
        principal_basis=principal_basis,
        principal_lot_ids=principal_lot_ids,
        reward_amount=reward_amount,
        reward_basis_per_unit=reward_basis,
    )


class _SpendMetadata(NamedTuple):
    lots: list[dict[str, Any]]
    payment_amount: FVal | None = None
    swap_out_event_id: int | None = None
    basis_dependency_event_ids: tuple[int, ...] = ()
    counts_cost_basis: bool | None = None
    counts_entire_amount_spend: bool | None = None
    basis_transfer_in_event_id: int | None = None
    uncovered_taxable: bool | None = None
    eth2_principal: Eth2TransferSlice | None = None
    eth2_cleanup: Eth2TransferSlice | None = None
    position_disposal_amount: FVal | None = None
    uk_pending_prices: tuple[int, ...] = ()
    superficial_loss: FVal = ZERO


def _spend_price_sources(first: Mapping[str, Any]) -> tuple[int, ...]:
    """Include future pool weights even when the unresolved receipt has no lot to follow."""
    return (*first.get(BASIS_DEPENDENCY_EVENT_IDS, ()), *first.get(PENDING_POOL_PRICES, ()))


def _parse_spend_lots(raw_json: str | None) -> _SpendMetadata:
    if not raw_json or not (lots := json.loads(raw_json)):
        return _SpendMetadata([])

    first = lots[0]
    eth2_principal = _extract_eth2_transfer_slice(
        first, ETH2_PRINCIPAL_AMOUNT, ETH2_PRINCIPAL_BASIS, ETH2_PRINCIPAL_LOT_IDS,
    )
    eth2_cleanup = _extract_eth2_transfer_slice(
        first, ETH2_CLEANUP_AMOUNT, ETH2_CLEANUP_BASIS, ETH2_CLEANUP_LOT_IDS,
    )
    if (
        'lot_id' not in first and
        'uncovered_amount' not in first and
        (UK_PENDING_INPUTS in first or any(key in first for key in SPEND_METADATA_KEYS))
    ):
        lots = lots[1:]
    # A pending UK purchase has no receipt. The sale itself can also be entirely
    # uncovered, in which case only this metadata survives and there is no lot.
    pending_prices = tuple(first.get(UK_PENDING_PRICES, ()))
    return _SpendMetadata(
        lots=lots,
        payment_amount=_extract_fval_field(first, PREFORK_PAYMENT_AMOUNT),
        swap_out_event_id=_extract_int_field(first, SWAP_OUT_EVENT_ID),
        basis_dependency_event_ids=_spend_price_sources(first),
        uk_pending_prices=pending_prices,
        counts_cost_basis=_extract_bool_field(first, COUNTS_COST_BASIS),
        counts_entire_amount_spend=_extract_bool_field(first, COUNTS_ENTIRE_AMOUNT_SPEND),
        basis_transfer_in_event_id=_extract_int_field(first, BASIS_TRANSFER_IN_EVENT_ID),
        uncovered_taxable=_extract_bool_field(first, UNCOVERED_TAXABLE),
        eth2_principal=eth2_principal,
        eth2_cleanup=eth2_cleanup,
        position_disposal_amount=_extract_fval_field(first, POSITION_DISPOSAL_AMOUNT),
        superficial_loss=_extract_fval_field(first, SUPERFICIAL_LOSS) or ZERO,
    )


class _ReceiveMetadata(NamedTuple):
    payment_amount: FVal | None = None
    pool_basis: FVal | None = None
    basis_dependency_event_ids: tuple[int, ...] = ()
    swap_out_event_id: int | None = None
    acb_source_event_ids: tuple[int, ...] | None = None
    eth2_receive_breakdown: Eth2ReceiveBreakdown | None = None
    eth2_principal: Eth2TransferSlice | None = None
    superficial_loss: FVal = ZERO


def _parse_receive_fields(raw_json: str | None) -> _ReceiveMetadata:
    metadata = parse_receive_metadata(raw_json)
    if not metadata:
        return _ReceiveMetadata()
    raw_acb_sources = metadata.get(ACB_SOURCE_EVENT_IDS)
    raw_transfer_acb_sources = metadata.get(TRANSFER_ACB_SOURCE_EVENT_IDS)
    acb_source_event_ids: tuple[int, ...] | None
    if raw_acb_sources or raw_transfer_acb_sources:
        acb_source_event_ids = tuple(raw_acb_sources or ()) + tuple(raw_transfer_acb_sources or ())
    else:
        acb_source_event_ids = None if raw_acb_sources is None else ()
    return _ReceiveMetadata(
        payment_amount=_extract_fval_field(metadata, PREFORK_PAYMENT_AMOUNT),
        pool_basis=_extract_fval_field(metadata, 'pool_basis'),
        superficial_loss=_extract_fval_field(metadata, SUPERFICIAL_LOSS) or ZERO,
        basis_dependency_event_ids=tuple(metadata.get(BASIS_DEPENDENCY_EVENT_IDS, ())),
        swap_out_event_id=_extract_int_field(metadata, SWAP_OUT_EVENT_ID),
        acb_source_event_ids=acb_source_event_ids,
        eth2_receive_breakdown=_extract_eth2_receive_breakdown(metadata),
        eth2_principal=_extract_eth2_transfer_slice(
            metadata, ETH2_PRINCIPAL_AMOUNT, ETH2_PRINCIPAL_BASIS,
        ),
    )


def _build_cost_basis_rows_query(
        columns: str,
        filters: str,
        *,
        ordered: bool,
        extra_clauses: Sequence[str] = (),
        include_eth_staking_info: bool = True,
) -> str:
    order_clause = (
        ' ORDER BY cost_basis.timestamp ASC, cost_basis.sequence_index ASC, cost_basis.id ASC'
        if ordered else ''
    )
    eth_staking_join = (
        'LEFT JOIN eth_staking_events_info '
        'ON eth_staking_events_info.identifier = cost_basis.event_identifier '
        if include_eth_staking_info else ''
    )
    extra_sql = ''.join(f' AND {clause}' for clause in extra_clauses)
    return (
        f'SELECT {columns} '
        'FROM event_cost_basis AS cost_basis '
        'JOIN history_events ON history_events.identifier = cost_basis.event_identifier '
        'LEFT JOIN chain_events_info ON chain_events_info.identifier = cost_basis.event_identifier '  # noqa: E501
        f'{eth_staking_join}'
        'WHERE cost_basis.event_identifier IN '
        '(SELECT history_events.identifier AS history_events_identifier '
        f'{ALL_EVENTS_DATA_JOIN} {filters}){extra_sql}{order_clause}'
    )


def iter_cost_basis_event_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
        *,
        is_taxable: int | None = None,
        direction: CostBasisDirection | None = None,
        priced_only: bool = False,
        include_mixed_rows: bool = False,
) -> Iterator[CostBasisEventRow]:
    """Stream ordered `event_cost_basis` rows with joined history event metadata."""
    pnl_filter_query = with_pnl_timestamp_bounds(filter_query)
    filters, base_bindings = pnl_filter_query.prepare(with_pagination=False, with_order=False)
    extra_clauses: list[str] = []
    extra_bindings: list[Any] = []
    if is_taxable is not None:
        if is_taxable == 0 and include_mixed_rows:
            # Staking exits can combine taxable rewards and non-taxable principal.
            # ETH2 also has mixed spend rows for slashing and validator cleanup.
            extra_clauses.append(
                '(cost_basis.is_taxable = 0 OR history_events.entry_type = ? OR '
                '(cost_basis.direction = ? AND '
                f"json_extract(cost_basis.lots_consumed_json, '$.{ETH2_REWARD_AMOUNT}') IS NOT NULL))",  # noqa: E501
            )
            extra_bindings.extend((
                HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
                CostBasisDirection.RECEIVE.value,
            ))
        else:
            extra_clauses.append('cost_basis.is_taxable = ?')
            extra_bindings.append(is_taxable)
    if direction is not None:
        extra_clauses.append('cost_basis.direction = ?')
        extra_bindings.append(direction.value)
    if priced_only:
        extra_clauses.append('cost_basis.proceeds IS NOT NULL AND cost_basis.realized_pnl IS NOT NULL')  # noqa: E501

    query_sql = _build_cost_basis_rows_query(
        columns=_FULL_COST_BASIS_COLUMNS,
        filters=filters,
        ordered=True,
        extra_clauses=extra_clauses,
        include_eth_staking_info=True,
    )
    bindings = [*base_bindings, *extra_bindings]
    for raw in cursor.execute(query_sql, bindings):
        if raw[12] == CostBasisDirection.SPEND.value:
            pool_basis = None
            spend_meta = _parse_spend_lots(raw[16])
            payment_amount = spend_meta.payment_amount
            superficial_loss = spend_meta.superficial_loss
            lots_consumed = spend_meta.lots
            swap_out_event_id = spend_meta.swap_out_event_id
            basis_dependency_event_ids = spend_meta.basis_dependency_event_ids
            uk_pending_prices = spend_meta.uk_pending_prices
            counts_cost_basis = spend_meta.counts_cost_basis
            counts_entire_amount_spend = spend_meta.counts_entire_amount_spend
            basis_transfer_in_event_id = spend_meta.basis_transfer_in_event_id
            uncovered_taxable = spend_meta.uncovered_taxable
            eth2_principal = spend_meta.eth2_principal
            eth2_cleanup = spend_meta.eth2_cleanup
            position_disposal_amount = spend_meta.position_disposal_amount
            acb_source_event_ids = None
            eth2_receive_breakdown = None
        else:
            recv_meta = _parse_receive_fields(raw[16])
            payment_amount = recv_meta.payment_amount
            superficial_loss = recv_meta.superficial_loss
            pool_basis = recv_meta.pool_basis
            lots_consumed = []
            counts_cost_basis = counts_entire_amount_spend = None
            basis_transfer_in_event_id = None
            uncovered_taxable = None
            eth2_cleanup = None
            position_disposal_amount = None
            basis_dependency_event_ids = recv_meta.basis_dependency_event_ids
            uk_pending_prices = ()
            swap_out_event_id = recv_meta.swap_out_event_id
            acb_source_event_ids = recv_meta.acb_source_event_ids
            eth2_receive_breakdown = recv_meta.eth2_receive_breakdown
            eth2_principal = recv_meta.eth2_principal
        yield CostBasisEventRow(
            event_identifier=raw[0],
            group_identifier=raw[1],
            timestamp_ms=TimestampMS(raw[2]),
            entry_type=HistoryBaseEntryType.deserialize_from_db(raw[3]),
            event_type=HistoryEventType.deserialize(raw[4]),
            event_subtype=HistoryEventSubType.deserialize(raw[5]),
            counterparty=raw[6],
            location=raw[7],
            location_label=raw[8],
            protocol=raw[9],
            asset_id=raw[10],
            amount=FVal(raw[11]) if payment_amount is None else payment_amount,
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
            basis_dependency_event_ids=basis_dependency_event_ids,
            uk_pending_prices=uk_pending_prices,
            row_id=raw[26],
            swap_out_event_id=swap_out_event_id,
            counts_cost_basis=counts_cost_basis,
            counts_entire_amount_spend=counts_entire_amount_spend,
            acb_source_event_ids=acb_source_event_ids,
            basis_transfer_in_event_id=basis_transfer_in_event_id,
            uncovered_taxable=uncovered_taxable,
            eth2_principal=eth2_principal,
            eth2_cleanup=eth2_cleanup,
            eth2_receive_breakdown=eth2_receive_breakdown,
            validator_index=raw[27],
            address=raw[28],
            is_exit_or_blocknumber=raw[29],
            event_location_label=raw[30],
            event_asset_id=raw[31],
            pool_basis=pool_basis,
            position_disposal_amount=position_disposal_amount,
            superficial_loss=superficial_loss,
        )


def load_cost_basis_event_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
        *,
        is_taxable: int | None = None,
        direction: CostBasisDirection | None = None,
        priced_only: bool = False,
        include_mixed_rows: bool = False,
) -> list[CostBasisEventRow]:
    """Materialize ordered `event_cost_basis` rows for multi-pass consumers (e.g. export)."""
    return list(iter_cost_basis_event_rows(
        cursor=cursor,
        filter_query=filter_query,
        is_taxable=is_taxable,
        direction=direction,
        priced_only=priced_only,
        include_mixed_rows=include_mixed_rows,
    ))


def get_rule_scope(rule_info: RuleInformation) -> PnlRuleScope:
    """Classify a rule as an event override, protocol-specific rule, or default rule."""
    if rule_info.is_event_specific:
        return PnlRuleScope.EVENT_OVERRIDE
    if rule_info.event_key[2] is not None:
        return PnlRuleScope.PROTOCOL
    return PnlRuleScope.DEFAULT


def format_rule_label(rule_info: RuleInformation | None) -> str:
    """Return a concise human-readable label for an applied accounting rule."""
    if rule_info is None:
        return 'none'
    if rule_info.is_event_specific:
        return f'override #{rule_info.identifier}'

    event_type, event_subtype, counterparty = rule_info.event_key
    base = f'{event_type.serialize()}/{event_subtype.serialize()}'
    if counterparty is not None:
        return f'{base} ({counterparty})'
    return base


def is_acquisition_or_transfer_row(is_taxable: int) -> bool:
    """Whether an event_cost_basis row belongs to acquisitions/transfers rather than PnL events."""
    return is_taxable == 0


def is_pnl_event_row(is_taxable: int) -> bool:
    """Whether an event_cost_basis row belongs to realized PnL events."""
    return is_taxable == 1


def has_eth2_slashing_principal_spend(
        entry_type: HistoryBaseEntryType,
        direction: str,
        is_taxable: int,
        amount: FVal,
) -> bool:
    """Whether a taxable ETH2 withdrawal spend row also moves principal lots to the wallet."""
    return (
        entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
        direction == CostBasisDirection.SPEND.value and
        is_taxable == 1 and
        amount > ZERO
    )


def _slashing_loss_amount(
        loss_lots: Sequence[Mapping[str, Any]],
        uncovered: Iterable[str],
) -> FVal:
    """A rounded loss can exceed the sum of its lots and create a spurious missing lot."""
    quantities = [FVal(lot['amount_consumed']).num for lot in loss_lots]
    quantities.extend(FVal(amount).num for amount in uncovered)
    return sum_lot_quantities(quantities)


def get_eth2_nontaxable_slashing_loss(
        entry_type: HistoryBaseEntryType,
        direction: str,
        is_taxable: int,
        lots_consumed: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], FVal]:
    """Return `(loss_lots, total_loss_amount)` for a non-taxable ETH2 slashing spend row."""
    if (
        entry_type != HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT or
        direction != CostBasisDirection.SPEND.value or
        is_taxable != 0
    ):
        return [], ZERO

    loss_lots = [
        dict(lot) for lot in lots_consumed
        if lot.get('moved') is False and 'lot_id' in lot
    ]
    return loss_lots, _slashing_loss_amount(
        loss_lots=loss_lots,
        uncovered=(
            lot['uncovered_amount'] for lot in lots_consumed
            if lot.get('moved') is False and 'uncovered_amount' in lot
        ),
    )


def classify_pnl_event_category(
        direction: CostBasisDirection | str,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        entry_type: HistoryBaseEntryType,
) -> PnlEventCategory:
    """Deterministically classify a realized event_cost_basis row into a report category."""
    if direction == CostBasisDirection.RECEIVE.value:
        if (
            event_type == HistoryEventType.STAKING or
            entry_type == HistoryBaseEntryType.ETH_BLOCK_EVENT
        ):
            return PnlEventCategory.STAKING_REWARD
        return PnlEventCategory.INCOME

    if event_subtype == HistoryEventSubType.FEE:
        return PnlEventCategory.FEE

    return PnlEventCategory.DISPOSAL


def _is_fiat_asset(asset_identifier: str, cache: dict[str, bool]) -> bool:
    if (cached := cache.get(asset_identifier)) is not None:
        return cached

    try:
        is_fiat = Asset(asset_identifier).is_fiat()
    except UnknownAsset:
        is_fiat = False
    cache[asset_identifier] = is_fiat
    return is_fiat


def get_disposal_lots_and_amount(
        entry_type: HistoryBaseEntryType,
        direction: str,
        is_taxable: int,
        amount: FVal,
        lots_consumed: list[dict[str, Any]],
        *,
        position_disposal_amount: FVal | None = None,
) -> tuple[list[dict[str, Any]], FVal]:
    """Return `(disposal_lots, disposal_amount)` for a taxable spend row.

    ETH2 slashing/exit-loss spends pack `loss_result.consumed` (plus an optional
    `uncovered_amount` metadata entry when validator lots do not cover the full slash) followed
    by `moved` principal lots into `lots_consumed_json` while `proceeds`/`realized_pnl` cover
    only the lost ETH. Position-release spends carry the disposed NFT liquidity fraction in
    `position_disposal_amount` because `history_events.amount` belongs to one withdrawn token leg.
    For loan repayments this field is the interest portion of the total amount spent.
    """
    if position_disposal_amount is not None and direction == CostBasisDirection.SPEND.value:
        return lots_consumed, position_disposal_amount

    if (
        entry_type != HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT or
        direction != CostBasisDirection.SPEND.value or
        is_taxable != 1
    ):
        return lots_consumed, amount

    loss_lots = [
        lot for lot in lots_consumed
        if not lot.get('moved', False) and 'lot_id' in lot
    ]
    total_loss_amount = _slashing_loss_amount(
        loss_lots=loss_lots,
        uncovered=(lot['uncovered_amount'] for lot in lots_consumed if 'uncovered_amount' in lot),
    )
    return loss_lots, total_loss_amount if total_loss_amount > ZERO else amount


def get_missing_lot_remainder(
        asset_identifier: str,
        event_amount: FVal,
        consumed_lots: Sequence[Mapping[str, Any]],
        rule: BaseEventSettings | None,
        *,
        fiat_cache: dict[str, bool] | None = None,
        counts_cost_basis: bool | None = None,
) -> FVal:
    """Return the uncovered disposal amount needing a `missing_lot` row, or ZERO.

    Fiat spends never track lots. Spends that do not realize cost-basis PnL do not emit
    missing-lot disposal rows unless `counts_cost_basis=True` is passed (e.g. after
    `includes_lot_disposals` detects a swap-fee override).
    """
    effective_counts = (
        (rule is None or rule.count_cost_basis_pnl)
        if counts_cost_basis is None else counts_cost_basis
    )
    if not effective_counts:
        return ZERO
    return get_disposal_lot_coverage(
        asset_identifier=asset_identifier,
        event_amount=event_amount,
        consumed_lots=consumed_lots,
        fiat_cache={} if fiat_cache is None else fiat_cache,
    )[0]


def get_disposal_lot_coverage(
        asset_identifier: str,
        event_amount: FVal,
        consumed_lots: Sequence[Mapping[str, Any]],
        fiat_cache: dict[str, bool],
) -> tuple[FVal, bool]:
    """Return the missing quantity and whether the resulting rows cover the disposal exactly.

    A missing row fills a shortfall. If the recorded lots exceed the disposal, allocating the
    event's residual proceeds and basis to the last lot would distort its value.
    """
    if _is_fiat_asset(asset_identifier, fiat_cache):
        return ZERO, False
    if not consumed_lots:
        return max(ZERO, event_amount), event_amount >= ZERO

    covered = (
        FVal(consumed_lots[0]['amount_consumed']) if len(consumed_lots) == 1
        else sum_lot_quantities([FVal(lot['amount_consumed']).num for lot in consumed_lots])
    )
    if covered >= event_amount:
        return ZERO, covered == event_amount

    return remaining_after_consumption(event_amount, covered), True


def _to_fval(value: FVal | str) -> FVal:
    return value if isinstance(value, FVal) else FVal(value)


def includes_lot_disposals(
        rule: BaseEventSettings | None,
        proceeds: FVal | str | None,
        realized_pnl: FVal | str | None,
        *,
        is_swap_fee_override: bool = False,
        counts_cost_basis: bool | None = None,
) -> bool:
    """Whether a priced taxable spend row belongs in `lot_disposals.csv`.

    When `counts_cost_basis` was persisted on the spend row (effective spend treatment), use it
    directly so stale summaries stay consistent with materialized PnL while rule edits await
    reprocessing. Otherwise, expense-only spends whose rule has `taxable=True`,
    `count_cost_basis_pnl=False`, and `count_entire_amount_spend=True` are excluded unless
    swap-fee pricing overrode them.
    """
    if proceeds is None or realized_pnl is None:
        return False
    if counts_cost_basis is not None:
        return counts_cost_basis
    if rule is None or rule.count_cost_basis_pnl or is_swap_fee_override:
        return True
    return not (rule.taxable and rule.count_entire_amount_spend)


@dataclass
class _BreakdownAccumulator:
    realized_pnl: FVal = ZERO
    taxfree_pnl: FVal = ZERO
    proceeds: FVal = ZERO
    basis_removed: FVal = ZERO
    superficial_loss: FVal = ZERO
    events: set[int] = field(default_factory=set)
    unpriced_events: set[int] = field(default_factory=set)

    @property
    def total_pnl(self) -> FVal:
        return self.realized_pnl + self.taxfree_pnl

    def add(
            self,
            event_id: int,
            realized_pnl: FVal,
            taxfree_pnl: FVal,
            proceeds: FVal,
            basis_removed: FVal,
            *,
            is_unpriced: bool,
            superficial_loss: FVal,
    ) -> None:
        self.events.add(event_id)
        if is_unpriced:
            self.unpriced_events.add(event_id)
        else:
            self.realized_pnl += realized_pnl
            self.taxfree_pnl += taxfree_pnl
            self.proceeds += proceeds
        self.basis_removed += basis_removed
        if superficial_loss > ZERO:
            self.superficial_loss += superficial_loss

    def serialize_superficial_loss(self) -> dict[str, str]:
        if self.superficial_loss == ZERO:
            return {}
        return {SUPERFICIAL_LOSS: str(self.superficial_loss)}

    def serialize(self, key: str) -> dict[str, Any]:
        return {
            'key': key,
            'realized_pnl': str(self.realized_pnl),
            'taxfree_pnl': str(self.taxfree_pnl),
            'total_pnl': str(self.total_pnl),
            'proceeds': str(self.proceeds),
            'basis_removed': str(self.basis_removed),
            **self.serialize_superficial_loss(),
            'num_events': len(self.events),
            'num_unpriced_events': len(self.unpriced_events),
        }


@dataclass
class _AccountAsset:
    """Only common event fields can filter history for an entire accounting bucket."""

    event_asset: str | None
    event_location_label: str | None
    amount_disposed: FVal = ZERO
    basis_removed: FVal = ZERO
    total_pnl: FVal = ZERO
    proceeds: FVal = ZERO
    unpriced: bool = False


@dataclass
class _AccountAccumulator(_BreakdownAccumulator):
    assets: dict[str, _AccountAsset] = field(default_factory=dict)

    def serialize_account(self, location: str, label: str | None) -> dict[str, Any]:
        return {
            **self.serialize(json.dumps([location, label], separators=(',', ':'))),
            'location': location,
            'location_label': label,
            'assets': [
                {
                    'asset': asset,
                    'event_asset': totals.event_asset,
                    'event_location_label': totals.event_location_label,
                    'amount_disposed': str(totals.amount_disposed),
                    'basis_removed': str(totals.basis_removed),
                    'total_pnl': str(totals.total_pnl),
                    'proceeds': str(totals.proceeds),
                    'unpriced': totals.unpriced,
                }
                for asset, totals in sorted(
                    self.assets.items(), key=lambda item: (-item[1].basis_removed, item[0]),
                )
            ],
        }


@dataclass
class _RuleAccumulator:
    rule_info: RuleInformation
    matched_event_ids: set[int] = field(default_factory=set)
    pnl_impact: FVal = ZERO

    def serialize(self) -> dict[str, Any]:
        rule = self.rule_info.rule
        event_type, event_subtype, counterparty = self.rule_info.event_key
        return {
            'identifier': self.rule_info.identifier,
            'scope': get_rule_scope(self.rule_info).value,
            'event_type': event_type.serialize(),
            'event_subtype': event_subtype.serialize(),
            'counterparty': counterparty,
            'event_ids': (
                sorted(self.matched_event_ids) if self.rule_info.is_event_specific else None
            ),
            'taxable': rule.taxable,
            'count_cost_basis_pnl': rule.count_cost_basis_pnl,
            'count_entire_amount_spend': rule.count_entire_amount_spend,
            'accounting_treatment': (
                rule.accounting_treatment.serialize()
                if rule.accounting_treatment is not None else None
            ),
            'matched_events': len(self.matched_event_ids),
            'pnl_impact': str(self.pnl_impact),
        }


class _SummaryRow(NamedTuple):
    event_id: int
    location: str
    location_label: str | None
    protocol: str | None
    asset: str
    timestamp_ms: TimestampMS
    direction: str
    lot_created_id: str | None
    basis_source: str | None
    lots_consumed_or_json: list[dict[str, Any]] | str | None
    proceeds_raw: str | None
    realized_pnl_raw: str | None
    taxfree_pnl_raw: str | None
    basis_removed_raw: str | None
    is_taxable: int
    entry_type: HistoryBaseEntryType
    event_type: HistoryEventType
    event_subtype: HistoryEventSubType
    amount_or_raw: FVal | str
    counterparty: str | None
    event_asset: str
    basis_dependency_event_ids: tuple[int, ...] = ()
    row_id: int = 0
    swap_out_event_id: int | None = None
    counts_cost_basis: bool | None = None
    counts_entire_amount_spend: bool | None = None
    acb_source_event_ids: tuple[int, ...] | None = None
    basis_transfer_in_event_id: int | None = None
    has_eth2_principal_receive: bool = False
    has_eth2_principal_spend: bool = False
    has_eth2_cleanup_spend: bool = False
    position_disposal_amount: FVal | None = None
    group_identifier: str = ''
    event_location_label: str | None = None
    superficial_loss: FVal = ZERO
    uk_pending_prices: tuple[int, ...] = ()


class _OpenIssueRow(NamedTuple):
    issue_id: int
    kind: str
    location: str
    location_label: str
    protocol: str
    asset: str
    event_identifier: int | None
    related_event_ids: tuple[int, ...] = ()


def parse_incomplete_swap_leg_ids(payload_json: str | None) -> tuple[int, ...]:
    if not payload_json:
        return ()
    try:
        payload = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(payload, dict):
        return ()
    present_legs = payload.get('present_legs')
    if not isinstance(present_legs, list):
        return ()
    return tuple(
        leg_id
        for leg in present_legs
        if (
            isinstance(leg, dict) and
            isinstance((leg_id := leg.get('event_identifier')), int) and
            not isinstance(leg_id, bool)
        )
    )


def _issue_matches_event_ids(issue: _OpenIssueRow, event_ids: set[int]) -> bool:
    return (
        (issue.event_identifier is not None and issue.event_identifier in event_ids) or
        any(leg_id in event_ids for leg_id in issue.related_event_ids)
    )


def _uses_bucket_matching(issue: _OpenIssueRow) -> bool:
    """Event-specific price and basis issues follow the exact lots or average they affect.
    Matching by account alone would carry them over to new acquisitions after a drain.
    """
    return issue.event_identifier is None or issue.kind not in (
        IssueKind.MISSING_PRICE.value, IssueKind.MISSING_COST_BASIS.value,
    )


def _month_key_utc(timestamp_ms: TimestampMS) -> str:
    """Return the UTC `YYYY-MM` breakdown key, or `UNKNOWN_MONTH_KEY` if out of calendar range."""
    try:
        dt = datetime.fromtimestamp(timestamp_ms // 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return UNKNOWN_MONTH_KEY
    return f'{dt.year:04d}-{dt.month:02d}'


@dataclass(slots=True)
class _BucketSet:
    """Normalized `(location, label, protocol, asset)` buckets and their `(location, label, protocol)` prefixes."""  # noqa: E501
    buckets: set[tuple[str, str, str, str]] = field(default_factory=set)
    prefixes: set[tuple[str, str, str]] = field(default_factory=set)

    def add(
            self,
            location: str,
            label: str | None,
            protocol: str | None,
            asset: str,
    ) -> None:
        prefix = (location, label or '', protocol or '')
        self.prefixes.add(prefix)
        self.buckets.add((*prefix, asset))

    def matches(
            self,
            location: str,
            label: str,
            protocol: str,
            asset: str,
    ) -> bool:
        return (
            (location, label, protocol, asset) in self.buckets or
            (asset == '' and (location, label, protocol) in self.prefixes)
        )


@dataclass(slots=True)
class _IssueScope:
    """Active buckets, events, and lot-lineage inputs collected during summary aggregation."""
    active_buckets: _BucketSet = field(default_factory=_BucketSet)
    active_event_ids: set[int] = field(default_factory=set)
    consumed_lot_event_ids: set[int] = field(default_factory=set)
    acb_spends: defaultdict[Bucket, set[int]] = field(default_factory=lambda: defaultdict(set))
    acb_source_event_ids: set[int] = field(default_factory=set)
    pricing_dependency_event_ids: set[int] = field(default_factory=set)
    uk_prices: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    uk_pending: defaultdict[tuple[int, str], set[int]] = field(
        default_factory=lambda: defaultdict(set),
    )
    price_dependencies: PnlPriceDependencies | None = None
    pool_prices: CanadianPoolPrices | None = None

    @property
    def has_lineage(self) -> bool:
        return bool(
            self.consumed_lot_event_ids or
            self.acb_spends or
            self.acb_source_event_ids or
            self.pricing_dependency_event_ids or
            self.uk_prices or self.uk_pending,
        )

    def record_price_sources(self, event_id: int, sources: Sequence[int]) -> None:
        self.pricing_dependency_event_ids.update(sources)
        if self.price_dependencies is not None:
            for source_id in sources:
                self.price_dependencies.price_consumers[source_id].add(event_id)

    def record_deferred_loss(
            self,
            event_id: int,
            lots_json: str | None,
            consumer: int | None = None,
    ) -> None:
        """A missing sale or fee price can change a later disposal through the denied loss."""
        if lots_json is None or LOSS_PRICE_LINK not in lots_json:
            return

        sources = _spend_price_sources(json.loads(lots_json)[0])
        self.pricing_dependency_event_ids.add(event_id)
        self.record_price_sources(event_id, sources)
        if self.price_dependencies is not None:
            self.price_dependencies.deferred_sales.add(event_id)
            if consumer is not None:
                self.price_dependencies.lot_consumers[event_id].add(consumer)

    def record_acb_sources(self, event_id: int, sources: Sequence[int]) -> None:
        self.acb_source_event_ids.update(sources)
        if self.price_dependencies is not None:
            for source_id in sources:
                self.price_dependencies.lot_consumers[source_id].add(event_id)

    def record_receive_dependencies(
            self,
            event_id: int,
            basis_source: str | None,
            dependencies: Sequence[int],
            acb_sources: Sequence[int] | None,
            is_acb: bool,
    ) -> None:
        """Track the same lot and pricing inputs for in-period and upstream receipts."""
        if basis_source == BasisSource.TRANSFER_IN.value:
            self.consumed_lot_event_ids.update(dependencies)
            if self.price_dependencies is not None:
                self.price_dependencies.transferred_principal_ids.add(event_id)
            if is_acb and acb_sources is None:
                acb_sources = dependencies or (event_id,)
        elif dependencies:
            self.record_price_sources(event_id, dependencies)
        if is_acb and acb_sources:
            self.record_acb_sources(event_id, acb_sources)

    def record_upstream_receipt(
            self,
            event_id: int,
            lots_json: str | None,
            basis_source: str | None,
            is_acb: bool,
    ) -> None:
        metadata = parse_receive_metadata(lots_json)
        if UK_DAY_SOURCES in metadata:
            # Even a residual unit in Section 104 uses the common acquisition rate.
            self.uk_prices.setdefault(event_id, set())
        self.record_receive_dependencies(
            event_id=event_id,
            basis_source=basis_source,
            dependencies=metadata.get(BASIS_DEPENDENCY_EVENT_IDS, ()),
            acb_sources=metadata.get(ACB_SOURCE_EVENT_IDS),
            is_acb=is_acb,
        )

    def record_cost_basis_row(
            self,
            *,
            row_id: int,
            event_id: int,
            location: str,
            location_label: str | None,
            protocol: str | None,
            asset: str,
            direction: str,
            lot_created_id: str | None,
            basis_source: str | None,
            entry_type: HistoryBaseEntryType,
            is_acb: bool,
            consumed_lots: Sequence[dict[str, Any]],
            basis_dependency_event_ids: tuple[int, ...],
            acb_source_event_ids: tuple[int, ...] | None,
            french_portfolio: bool = False,
            uk_pending_prices: tuple[int, ...] = (),
    ) -> None:
        """Record one materialized cost-basis row into active buckets, events, and lot lineage."""
        self.active_buckets.add(location, location_label, protocol, asset)
        self.active_event_ids.add(event_id)
        if french_portfolio and basis_source == BasisSource.TRANSFER_IN.value:
            # A reverse-dated transfer can reference a future purchase. Only follow that
            # purchase across the cutoff if an in-period disposal actually used its lot.
            return

        if direction == CostBasisDirection.SPEND.value:
            for anchor in uk_pending_prices:
                self.uk_pending[anchor, asset].add(event_id)
            if basis_dependency_event_ids:
                self.record_price_sources(event_id, basis_dependency_event_ids)
            if is_acb and row_id > 0 and any(
                'lot_id' in lot and not lot.get(UK_MATCH) for lot in consumed_lots
            ):
                sources = consumed_lots[0].get(ACB_SOURCE_EVENT_IDS, ())
                if sources:
                    # An early receipt fixed part or all of this withdrawal's average.
                    self.record_acb_sources(event_id, [i for i in sources if i != event_id])
                if event_id in sources or (
                    len(sources) == 0 and entry_type != HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT
                ):
                    bucket = Bucket(location, location_label, protocol, asset)
                    self.acb_spends[bucket].add(row_id)
        else:
            if is_acb and acb_source_event_ids and event_id in acb_source_event_ids:
                # A reverse-dated pooled receipt reserved its share at this row.
                self.acb_spends[Bucket(location, location_label, protocol, asset)].add(row_id)
                acb_source_event_ids = tuple(i for i in acb_source_event_ids if i != event_id)
            self.record_receive_dependencies(
                event_id, basis_source, basis_dependency_event_ids, acb_source_event_ids, is_acb,
            )
            if not is_acb and lot_created_id:
                self.consumed_lot_event_ids.update(
                    _iter_origin_lot_event_ids(lot_created_id, exclude_event_id=event_id),
                )

        for lot in consumed_lots:
            lot_id = lot.get('lot_id')
            if isinstance(lot_id, str) and lot_id.isascii() and lot_id.isdigit():
                origin_id = int(lot_id)
                if lot.get(UK_MATCH):
                    if fees := lot.get(UK_TRANSFER_FEES):
                        self.record_acb_sources(event_id, fees)
                    # An exit may also return principal. Only its reward price is matched.
                    self.uk_prices[origin_id].add(event_id)
                    continue
                self.consumed_lot_event_ids.add(origin_id)
                if (
                    self.price_dependencies is not None and
                    event_id in self.price_dependencies.basis_spend_ids and
                    (
                        not is_acb or entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT
                    ) and
                    not lot.get('moved', False)
                ):
                    self.price_dependencies.lot_consumers[origin_id].add(event_id)


def _iter_origin_lot_event_ids(
        lot_created_id: str | None,
        exclude_event_id: int,
) -> Iterator[int]:
    """Yield numeric origin lot event IDs carried into a transfer receipt."""
    if not lot_created_id:
        return
    for raw_lot_id in lot_created_id.split(','):
        if (
            raw_lot_id.isascii() and
            raw_lot_id.isdigit() and
            (lot_event_id := int(raw_lot_id)) != exclude_event_id
        ):
            yield lot_event_id


def _iter_summary_rows(
        read_cursor: DBCursor,
        filters: str,
        bindings: Sequence[Any],
        rows: Sequence[CostBasisEventRow] | None,
) -> Iterator[_SummaryRow]:
    if rows is not None:
        for r in rows:
            yield _SummaryRow(
                r.event_identifier, r.location, r.location_label, r.protocol,
                r.asset_id, r.timestamp_ms, r.direction, r.lot_created_id, r.basis_source,
                r.lots_consumed, r.proceeds, r.realized_pnl, r.taxfree_pnl, r.basis_removed,
                r.is_taxable, r.entry_type, r.event_type, r.event_subtype, r.amount,
                r.counterparty, r.event_asset_id or r.asset_id, r.basis_dependency_event_ids,
                r.row_id, r.swap_out_event_id,
                r.counts_cost_basis, r.counts_entire_amount_spend, r.acb_source_event_ids,
                r.basis_transfer_in_event_id,
                r.eth2_receive_breakdown is not None,
                r.eth2_principal is not None,
                r.eth2_cleanup is not None and r.eth2_cleanup.amount > ZERO,
                r.position_disposal_amount, r.group_identifier, r.event_location_label,
                r.superficial_loss,
                r.uk_pending_prices,
            )
        return

    query_sql = _build_cost_basis_rows_query(
        columns=_SUMMARY_COST_BASIS_COLUMNS,
        filters=filters,
        ordered=False,
        include_eth_staking_info=False,
    )
    for raw in read_cursor.execute(query_sql, bindings):
        yield _SummaryRow(
            raw[0], raw[1], raw[2], raw[3], raw[4], TimestampMS(raw[5]), raw[6], raw[7], raw[8],
            raw[9], raw[10], raw[11], raw[12], raw[13], raw[14],
            HistoryBaseEntryType.deserialize_from_db(raw[15]),
            HistoryEventType.deserialize(raw[16]),
            HistoryEventSubType.deserialize(raw[17]),
            raw[18], raw[19], raw[20], row_id=raw[21], group_identifier=raw[22],
            event_location_label=raw[23],
        )


def ignores_accounting_rule(
        entry_type: HistoryBaseEntryType,
        direction: str,
        location: str,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        asset_id: str,
) -> bool:
    """Whether `_CostBasisPass` ignores user accounting rules when processing this row."""
    return (
        entry_type in _RULE_IGNORED_ENTRY_TYPES or
        (
            entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
            direction == CostBasisDirection.RECEIVE.value
        ) or
        (
            location == LOCATION_KRAKEN and
            event_type == HistoryEventType.STAKING and
            event_subtype == HistoryEventSubType.REWARD and
            direction == CostBasisDirection.RECEIVE.value
        ) or
        (
            asset_id == A_KFEE.identifier and
            direction == CostBasisDirection.SPEND.value
        )
    )


def _ignores_accounting_rule(row: _SummaryRow) -> bool:
    return ignores_accounting_rule(
        entry_type=row.entry_type,
        direction=row.direction,
        location=row.location,
        event_type=row.event_type,
        event_subtype=row.event_subtype,
        asset_id=row.asset,
    )


def _is_builtin_cost_basis_event(row: _SummaryRow) -> bool:
    return is_builtin_cost_basis_event(
        entry_type=row.entry_type,
        event_type=row.event_type,
        asset_id=row.asset,
        group_identifier=row.group_identifier,
    )


def count_acquisitions_rows(
        *,
        entry_type: HistoryBaseEntryType,
        direction: str,
        is_taxable: int,
        amount: FVal,
        lots_consumed: Sequence[Mapping[str, Any]],
        has_eth2_principal_receive: bool,
        has_eth2_principal_spend: bool,
        has_eth2_cleanup_spend: bool,
) -> int:
    """Return the exact number of `acquisitions_and_transfers.csv` rows emitted for a row.

    Mirrors `_iter_acquisitions_rows` so `export_counts['acquisitions_and_transfers']` stays in
    exact parity across mixed ETH2 exits, slashing losses, and validator cleanups.
    """
    if not is_acquisition_or_transfer_row(is_taxable):
        if direction == CostBasisDirection.RECEIVE.value and has_eth2_principal_receive:
            return 1
        if (
            entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
            direction == CostBasisDirection.SPEND.value
        ):
            return (
                int(has_eth2_slashing_principal_spend(
                    entry_type=entry_type,
                    direction=direction,
                    is_taxable=is_taxable,
                    amount=amount,
                )) +
                int(has_eth2_cleanup_spend)
            )
        return 0

    if direction == CostBasisDirection.RECEIVE.value and has_eth2_principal_receive:
        return 2

    if (
        entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
        direction == CostBasisDirection.SPEND.value
    ):
        _, loss_amount = get_eth2_nontaxable_slashing_loss(
            entry_type=entry_type,
            direction=direction,
            is_taxable=is_taxable,
            lots_consumed=lots_consumed,
        )
        if loss_amount > ZERO:
            return int(amount > ZERO) + 1 + int(has_eth2_cleanup_spend)
        if has_eth2_principal_spend or has_eth2_cleanup_spend:
            return int(has_eth2_principal_spend) + int(has_eth2_cleanup_spend)

    return 1


def resolve_effective_rule_label(
        row: CostBasisEventRow,
        rule_info: RuleInformation | None,
        *,
        rule_ignored: bool | None = None,
) -> str:
    """Return rule label, `'built_in'` for engine-handled rows, or `'none'` when unruled.

    Shared boundary with `_SummaryAggregator` so filtering `rule_applied == 'none'` matches
    `unruled_events_count` reported in the summary and `rules_and_settings.csv`.
    """
    if is_acquisition_or_transfer_row(row.is_taxable):
        if is_internal_transfer_spend(
            direction=row.direction,
            is_taxable=row.is_taxable,
            proceeds=row.proceeds,
            taxfree_pnl=row.taxfree_pnl,
        ):
            if (
                row.basis_transfer_in_event_id is not None and
                rule_info is not None and
                rule_info.rule.accounting_treatment in (
                    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.LIQUIDITY_POOL,
                )
            ):
                return format_rule_label(rule_info)
            return BUILTIN_RULE_LABEL
        if (
            row.direction == CostBasisDirection.RECEIVE.value and
            row.basis_source == BasisSource.TRANSFER_IN.value
        ):
            return BUILTIN_RULE_LABEL

    if rule_ignored is None:
        rule_ignored = row.swap_out_event_id is not None or ignores_accounting_rule(
            entry_type=row.entry_type,
            direction=row.direction,
            location=row.location,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            asset_id=row.asset_id,
        )
    if rule_ignored:
        return BUILTIN_RULE_LABEL
    if rule_info is not None:
        return format_rule_label(rule_info)
    if is_builtin_cost_basis_event(
        entry_type=row.entry_type,
        event_type=row.event_type,
        asset_id=row.asset_id,
        group_identifier=row.group_identifier,
    ):
        return BUILTIN_RULE_LABEL
    return 'none'


def _prepare_constrained_filter(
        filter_query: HistoryBaseEntryFilterQuery,
        prepared_conditions: tuple[list[str], list[str], list[Any]],
        extra_conditions: Sequence[tuple[str, Sequence[Any]]],
) -> tuple[str, list[Any]]:
    """Append AND-bound `extra_conditions` to `filter_query`, parenthesizing OR predicates."""
    if filter_query.and_op:
        return filter_query.prepare(
            with_pagination=False,
            with_order=False,
            extra_conditions=[(sql, list(vals)) for sql, vals in extra_conditions],
            prepared_conditions=prepared_conditions,
        )

    query_parts = prepared_conditions[0].copy()
    filterstrings = prepared_conditions[1]
    bindings = prepared_conditions[2].copy()
    and_terms: list[str] = []
    if len(filterstrings) != 0:
        and_terms.append(f'({" OR ".join(filterstrings)})')
    for condition_sql, condition_bindings in extra_conditions:
        and_terms.append(f'({condition_sql})')
        bindings.extend(condition_bindings)

    if len(and_terms) != 0:
        if filter_query.join_clause is None:
            query_parts.append(f'WHERE {" AND ".join(and_terms)}')
        else:
            query_parts.append(f'AND ({" AND ".join(and_terms)})')

    return ' '.join(query_parts), bindings


def _acb_pool_query(
        pool: Bucket,
        last_row_id: int,
        method: CostBasisMethod,
) -> tuple[str, tuple[Any, ...]]:
    condition, bindings = (
        owner_pool_filter(pool) if method in (CostBasisMethod.CANADA, CostBasisMethod.UK)
        else pool_filter(pool)
    )
    query = (
        'SELECT id, direction, event_identifier, lots_consumed_json, basis_source, timestamp, '
        f'{ACB_POOL_DEPLETED_SQL}, '
        f"json_extract(lots_consumed_json, '$[0].{ACB_INHERITED_RECEIPTS}'), "
        f"CASE WHEN asset='BCH' THEN coalesce(json_extract(lots_consumed_json, "
        f"'$[0].{ACB_POOL_RESET}'), json_extract(lots_consumed_json, '$.{ACB_POOL_RESET}')) END "
        'FROM event_cost_basis '
        f'WHERE {condition} '
        'AND method = ? AND id <= ? ORDER BY id DESC'
    )
    return query, (*bindings, method.serialize(), last_row_id)


def _iter_acb_pool_receipts(
        read_cursor: DBCursor,
        pool: Bucket,
        spend_row_ids: set[int],
        method: CostBasisMethod,
        scope: _IssueScope,
) -> Iterator[tuple[int, str | None, str | None]]:
    """Walk materialized rows backwards in pass order, including deferred transfers.

    A spend depends on every receipt since the preceding drain, not just its consumed lots.
    A drain takes effect after its own spend, so that spend can still use the old pool.
    Extend spend_row_ids with Canadian sell-outs reached through a replacement receipt.
    """
    price_dependencies = scope.price_dependencies
    remaining_spends = len(spend_row_ids)
    next_spend: int | None = None
    reset_before_row = False
    for (
        row_id, direction, event_id, lots_json, basis_source, timestamp,
        depleted, inherited, reset,
    ) in read_cursor.execute(*_acb_pool_query(pool, max(spend_row_ids), method)):
        if depleted or reset_before_row:
            next_spend = None
        reset_before_row = reset
        if direction == CostBasisDirection.SPEND.value or row_id in spend_row_ids:
            if method == CostBasisMethod.CANADA and next_spend is not None:
                scope.record_deferred_loss(event_id, lots_json, next_spend)
            requested = row_id in spend_row_ids
            linked = (
                method == CostBasisMethod.CANADA and
                lots_json is not None and LOSS_PRICE_LINK in lots_json
            )
            included = requested or (
                linked and depleted and event_id in scope.acb_source_event_ids
            )
            if scope.pool_prices is not None and (included or (linked and next_spend is not None)):
                scope.pool_prices.add_spend(pool, event_id, timestamp, lots_json)
            if included:
                if requested:
                    remaining_spends -= 1
                else:
                    # The replacement was just yielded. Follow its earlier sale in this same
                    # scan, so the caller can load all the sale rows in a single batch.
                    spend_row_ids.add(row_id)
                # Chain pool snapshots instead of linking every receipt to every later spend.
                # Negative row IDs keep snapshots distinct from positive history event IDs.
                if price_dependencies is not None:
                    consumers = price_dependencies.lot_consumers[-row_id]
                    consumers.add(event_id)
                    if next_spend is not None:
                        consumers.add(next_spend)
                next_spend = -row_id
            elif next_spend is None and remaining_spends == 0:
                break
            if next_spend is not None and inherited is not None:
                for receipt in json.loads(inherited):
                    if price_dependencies is not None:
                        price_dependencies.lot_consumers[receipt].add(next_spend)
                    yield receipt, None, None
        elif next_spend is not None:
            if (
                method == CostBasisMethod.UK and lots_json and
                parse_receive_metadata(lots_json).get(UK_POOLED_AMOUNT) == '0'
            ):
                continue
            if basis_source == BasisSource.TRANSFER_IN.value and lots_json:
                metadata = parse_receive_metadata(lots_json)
                if (
                    ACB_SOURCE_EVENT_IDS in metadata and
                    not metadata[ACB_SOURCE_EVENT_IDS]
                ):
                    if metadata.get(BASIS_DEPENDENCY_EVENT_IDS):
                        yield event_id, lots_json, basis_source
                    continue
            if price_dependencies is not None:
                price_dependencies.lot_consumers[event_id].add(next_spend)
            yield event_id, lots_json, basis_source


def _load_uk_prices(cursor: DBCursor, scope: _IssueScope) -> None:
    """Trace daily unit prices separately from carried lots on mixed receipts.

    Each purchase points to the day's first receipt, which lists all the contributors.
    Follow these links in batches and group their price impacts once, without walking
    the principal's Section 104 history for a directly matched reward.
    """
    pending = set(scope.uk_prices)
    seen: set[int] = set()
    prices: defaultdict[int, SharedPrice] = defaultdict(SharedPrice)
    while pending:
        batch = pending
        seen.update(batch)
        pending = set()
        for chunk, placeholders in get_query_chunks(data=sorted(batch)):
            for event_id, lots_json in cursor.execute(
                'SELECT event_identifier, lots_consumed_json FROM event_cost_basis '
                f"WHERE direction='receive' AND event_identifier IN ({placeholders})",
                chunk,
            ):
                metadata = parse_receive_metadata(lots_json)
                sources = metadata.get(UK_DAY_SOURCES) or (event_id,)
                pending.update(source for source in sources if source not in seen)
                inputs = metadata.get(BASIS_DEPENDENCY_EVENT_IDS, ())
                scope.pricing_dependency_event_ids.update(inputs)
                if (dependencies := scope.price_dependencies) is not None:
                    price = prices[sources[0]]
                    price.consumers.update(scope.uk_prices.get(event_id, ()))
                    if metadata.get(UK_POOLED_AMOUNT) != '0':
                        price.consumers.update(dependencies.lot_consumers.get(event_id, ()))
                    dependencies.shared_prices[event_id].add(price)
                    for source in inputs:
                        dependencies.shared_prices[source].add(price)
    scope.pricing_dependency_event_ids.update(seen)


def _load_lot_lineage(
        read_cursor: DBCursor,
        scope: _IssueScope,
        *,
        settings: DBSettings,
) -> tuple[_BucketSet, set[int], set[int]]:
    """Load the events and buckets that contributed to consumed lots and ACB pools."""
    is_acb = settings.cost_basis_method.uses_average_cost
    pending = _IssueScope(
        consumed_lot_event_ids=set(scope.consumed_lot_event_ids),
        acb_source_event_ids=set(scope.acb_source_event_ids),
        pricing_dependency_event_ids=set(scope.pricing_dependency_event_ids),
        acb_spends=defaultdict(set, scope.acb_spends),
        uk_prices=scope.uk_prices,
        price_dependencies=scope.price_dependencies,
        pool_prices=(
            CanadianPoolPrices(read_cursor)
            if settings.cost_basis_method == CostBasisMethod.CANADA else None
        ),
    )
    visited_event_ids: set[int] = set()
    visited_acb_source_ids: set[int] = set()
    visited_acb_spends: set[int] = set()
    buckets = _BucketSet()

    pool_key = (
        owner_pool if settings.cost_basis_method in (CostBasisMethod.CANADA, CostBasisMethod.UK)
        else pool_key_for(settings.wallet_based_cost_tracking)
    )
    while pending.acb_spends or pending.consumed_lot_event_ids or pending.acb_source_event_ids:
        # Walk a shared asset's receipt history only once across all spending wallets.
        acb_batch: defaultdict[Bucket, set[int]] = defaultdict(set)
        for bucket, spend_ids in pending.acb_spends.items():
            acb_batch[pool_key(bucket)].update(spend_ids)
        pending.acb_spends.clear()
        for pool, spend_ids in acb_batch.items():
            for event_id, lots_json, basis_source in _iter_acb_pool_receipts(
                read_cursor=read_cursor,
                pool=pool,
                spend_row_ids=spend_ids,
                method=settings.cost_basis_method,
                scope=pending,
            ):
                pending.consumed_lot_event_ids.add(event_id)
                pending.record_upstream_receipt(event_id, lots_json, basis_source, is_acb)
            visited_acb_spends.update(spend_ids)

        event_batch = pending.consumed_lot_event_ids - visited_event_ids
        acb_source_batch = pending.acb_source_event_ids - visited_acb_source_ids
        pending.consumed_lot_event_ids.clear()
        pending.acb_source_event_ids.clear()
        visited_event_ids.update(event_batch)
        visited_acb_source_ids.update(acb_source_batch)
        for chunk, placeholders in get_query_chunks(data=sorted(event_batch | acb_source_batch)):
            for (
                row_id, event_id, location, label, protocol, asset, direction, lots_json,
                basis_source,
            ) in read_cursor.execute(
                'SELECT id, event_identifier, location, location_label, protocol, asset, '
                'direction, lots_consumed_json, basis_source '
                f'FROM event_cost_basis WHERE event_identifier IN ({placeholders})',
                chunk,
            ):
                buckets.add(location, label, protocol, asset)
                if event_id in event_batch and direction == CostBasisDirection.RECEIVE.value:
                    pending.record_upstream_receipt(event_id, lots_json, basis_source, is_acb)
                if event_id not in acb_source_batch:
                    continue
                if (
                    settings.cost_basis_method == CostBasisMethod.CANADA and
                    direction == CostBasisDirection.SPEND.value
                ):
                    pending.record_deferred_loss(event_id, lots_json)
                if row_id in visited_acb_spends:
                    continue

                # Early reservations and fees that use the last Section 104 units
                # take their average at the transfer receipt, even outside the report.
                if direction != CostBasisDirection.SPEND.value:
                    if basis_source != BasisSource.TRANSFER_IN.value:
                        continue

                    metadata = parse_receive_metadata(lots_json)
                    if event_id not in metadata.get(TRANSFER_ACB_SOURCE_EVENT_IDS, ()) and not (
                        settings.cost_basis_method == CostBasisMethod.UK and
                        metadata.get(ACB_POOL_DEPLETED)
                    ):
                        continue
                pending.acb_spends[Bucket(location, label, protocol, asset)].add(row_id)

    if pending.uk_prices:
        _load_uk_prices(read_cursor, pending)
    for inputs, price in pending_price_inputs(read_cursor, scope.uk_pending):
        pending.pricing_dependency_event_ids.update(inputs)
        if scope.price_dependencies is not None:
            for source in inputs:
                scope.price_dependencies.shared_prices[source].add(price)

    if pending.pool_prices is not None:
        pending.pool_prices.link(pending.pricing_dependency_event_ids, pending.price_dependencies)
    return (
        buckets, visited_event_ids | visited_acb_source_ids, pending.pricing_dependency_event_ids,
    )


@dataclass(slots=True)
class UnpricedBasis:
    """Evidence of an open acquisition price gap, independent of the numeric fallback."""
    lots: set[str] = field(default_factory=set)
    shared: set[str] = field(default_factory=set)
    pooled_spends: set[int] = field(default_factory=set)


def query_unpriced_basis(
        cursor: DBCursor,
        rows: Sequence[CostBasisEventRow],
        settings: DBSettings,
) -> UnpricedBasis:
    """Trace provisional costs across period boundaries without repricing a disposal."""
    result = UnpricedBasis()
    # French sales have a portfolio allocation or are explicitly unpriced. An inventory
    # lot's individual rate cannot make a French sale provisional.
    if len(rows) == 0 or settings.cost_basis_method == CostBasisMethod.FRANCE:
        return result

    # A matched withdrawal can carry a later-dated purchase into an earlier sale.
    # Lookup by event, keeping the asset check for events with several cost rows.
    # A missing quote on a payment, fee or sibling receipt can affect the lot's cost.
    unpriced_inputs: set[int] = set()
    for event_id, created, raw_metadata in cursor.execute(
        'SELECT i.event_identifier, b.lot_created_id, b.lots_consumed_json FROM data_issues i '
        'LEFT JOIN event_cost_basis b ON b.event_identifier=i.event_identifier '
        'AND +b.asset=i.asset AND b.direction=? AND b.basis_source=? '
        'AND b.lot_created_id IS NOT NULL '
        'WHERE i.kind=? AND i.state IN (?, ?, ?) AND i.event_identifier IS NOT NULL',
        (
            CostBasisDirection.RECEIVE.value, BasisSource.ZERO_COST.value,
            IssueKind.MISSING_PRICE.value, *OPEN_ISSUE_STATES,
        ),
    ):
        if created is None:
            unpriced_inputs.add(event_id)
            continue

        metadata = parse_receive_metadata(raw_metadata)
        if SWAP_OUT_EVENT_ID in metadata:
            # An unpriced receipt can also be the missing weight of sibling receipts.
            unpriced_inputs.add(event_id)
        if ETH2_REWARD_AMOUNT in metadata:
            # An exit may also move priced principal or create uncovered principal under
            # the same ID as the unpriced reward. Never claim an exact split for that ID.
            lot_id = str(event_id)
            if lot_id in metadata.get(ETH2_PRINCIPAL_LOT_IDS, ()):
                result.shared.add(lot_id)
            result.lots.add(lot_id)
        else:
            result.lots.add(created)

    # Swap legs always share a group. Check only those groups and require an
    # actual pricing dependency so another swap in the transaction stays priced.
    for chunk, placeholders in get_query_chunks(data=sorted(unpriced_inputs)):
        for created, raw_metadata in cursor.execute(
            'SELECT b.lot_created_id, b.lots_consumed_json FROM history_events h '
            'JOIN event_cost_basis b ON b.event_identifier=h.identifier '
            'WHERE h.group_identifier IN (SELECT group_identifier FROM history_events '
            f'WHERE identifier IN ({placeholders})) AND b.direction=? '
            'AND b.basis_source!=? AND b.lot_created_id IS NOT NULL '
            'AND b.lots_consumed_json IS NOT NULL',
            (*chunk, CostBasisDirection.RECEIVE.value, BasisSource.TRANSFER_IN.value),
        ):
            if not unpriced_inputs.isdisjoint(
                parse_receive_metadata(raw_metadata).get(BASIS_DEPENDENCY_EVENT_IDS, ()),
            ):
                result.lots.add(created)

    if unpriced_inputs and settings.cost_basis_method == CostBasisMethod.UK:
        # A skipped pool purchase has no receipt or lot to trace from the sale.
        groups: defaultdict[tuple[int, str], set[int]] = defaultdict(set)
        for row in rows:
            for anchor in row.uk_pending_prices:
                groups[anchor, row.asset_id].add(row.event_identifier)
        result.pooled_spends.update(SharedPrice.all_consumers(
            price for inputs, price in pending_price_inputs(cursor, groups)
            if not unpriced_inputs.isdisjoint(inputs)
        ))
    if not settings.cost_basis_method.uses_average_cost or (
        len(result.lots) == 0 and not (
            settings.cost_basis_method == CostBasisMethod.CANADA and unpriced_inputs
        )
    ):
        return result

    # ACB consumes the pool average even when the displayed lot has a known price.
    # Trace the existing pool snapshots once for all missing receipts, without the
    # per-issue preview limit used in the inbox.
    dependencies = PnlPriceDependencies()
    scope = _IssueScope(price_dependencies=dependencies)
    for row in rows:
        if (
            row.direction != CostBasisDirection.SPEND.value or not row.is_taxable or
            row.realized_pnl is None or row.counts_cost_basis is False or
            len(row.lots_consumed) == 0
        ):
            continue

        dependencies.basis_spend_ids.add(row.event_identifier)
        if settings.cost_basis_method == CostBasisMethod.CANADA and not unpriced_inputs.isdisjoint(
            row.lots_consumed[0].get(PENDING_POOL_PRICES, ()),
        ):
            result.pooled_spends.add(row.event_identifier)
        scope.record_cost_basis_row(
            row_id=row.row_id, event_id=row.event_identifier,
            location=row.location, location_label=row.location_label, protocol=row.protocol,
            asset=row.asset_id, direction=row.direction, lot_created_id=row.lot_created_id,
            basis_source=row.basis_source, entry_type=row.entry_type, is_acb=True,
            consumed_lots=row.lots_consumed,
            basis_dependency_event_ids=row.basis_dependency_event_ids,
            acb_source_event_ids=row.acb_source_event_ids,
        )
    _load_lot_lineage(cursor, scope, settings=settings)
    pending = {int(lot_id) for lot_id in result.lots if lot_id.isascii() and lot_id.isdigit()}
    if settings.cost_basis_method == CostBasisMethod.CANADA:
        # A missing fee affects the sale price, not the basis *of* that sale.
        # Only follow its downstream consumers (the surviving or replacement pool).
        affected = {
            consumer for missing in unpriced_inputs
            for consumer in dependencies.price_consumers.get(missing, ())
        }
        for source in unpriced_inputs | affected:
            pending.update(dependencies.lot_consumers.get(source, ()))
    if dependencies.shared_prices:
        pending.update(SharedPrice.all_consumers(
            price for source in pending for price in dependencies.shared_prices.get(source, ())
        ))
    seen = set()
    while pending:
        source = pending.pop()
        seen.add(source)
        pending.update(
            target for target in dependencies.lot_consumers.get(source, ()) if target not in seen
        )
    result.pooled_spends.update(seen & dependencies.basis_spend_ids)
    return result


def _collect_open_data_issues(
        read_cursor: DBCursor,
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        prepared_conditions: tuple[list[str], list[str], list[Any]],
        scope: _IssueScope,
        *,
        settings: DBSettings,
        fiat_cache: dict[str, bool],
) -> tuple[set[int], dict[str, int]]:
    """Collect open data issue IDs and per-kind counts affecting buckets, lot lineage, or events."""  # noqa: E501
    treat_eth2_as_eth = settings.treat_eth2_as_eth
    open_state_placeholders = ', '.join('?' * len(OPEN_ISSUE_STATES))
    issue_clauses = [f'state IN ({open_state_placeholders})']
    issue_bindings: list[Any] = [*OPEN_ISSUE_STATES]
    has_lineage = scope.has_lineage
    cutoff = evaluated_through_ts_ms(filter_query) if filter_query.and_op else None
    if cutoff is not None:
        issue_clauses.append('ts_start <= ?')
        issue_bindings.append(cutoff)

    open_issues = [
        _OpenIssueRow(
            issue_id=issue_id,
            kind=kind,
            location=location,
            location_label=location_label,
            protocol=protocol,
            asset=asset,
            event_identifier=event_identifier,
            related_event_ids=parse_incomplete_swap_leg_ids(payload_json),
        )
        for (
            issue_id, kind, location, location_label, protocol, asset,
            event_identifier, payload_json,
        ) in read_cursor.execute(
            'SELECT id, kind, location, location_label, protocol, asset, event_identifier, '
            'CASE WHEN kind = ? THEN payload_json END '
            f'FROM data_issues WHERE {" AND ".join(issue_clauses)}',
            [IssueKind.INCOMPLETE_SWAP.value, *issue_bindings],
        )
    ]

    matched_issue_ids: set[int] = set()
    issues_by_kind: defaultdict[str, int] = defaultdict(int)

    def record_bucket_matches(
            issues: Sequence[_OpenIssueRow],
            buckets: _BucketSet,
            event_ids: set[int] | None = None,
            pricing_event_ids: set[int] | None = None,
    ) -> list[_OpenIssueRow]:
        remaining: list[_OpenIssueRow] = []
        for issue in issues:
            if (
                # All earlier holdings and disposals can change a French allocation,
                # including events outside the report's asset, wallet or start date.
                settings.cost_basis_method == CostBasisMethod.FRANCE or
                (event_ids is not None and _issue_matches_event_ids(issue, event_ids)) or
                (
                    pricing_event_ids is not None and
                    issue.kind in _PRICING_DEPENDENCY_ISSUE_KINDS and
                    _issue_matches_event_ids(issue, pricing_event_ids)
                ) or
                (
                    _uses_bucket_matching(issue) and
                    buckets.matches(
                        location=issue.location,
                        label=issue.location_label,
                        protocol=issue.protocol,
                        asset=issue.asset,
                    )
                )
            ):
                matched_issue_ids.add(issue.issue_id)
                issues_by_kind[issue.kind] += 1
            else:
                remaining.append(issue)
        return remaining

    unmatched = record_bucket_matches(
        issues=open_issues,
        buckets=scope.active_buckets,
        event_ids=scope.active_event_ids,
    )
    check_post_cutoff = (
        cutoff is not None and
        has_lineage and
        read_cursor.execute(
            f'SELECT 1 FROM data_issues WHERE state IN ({open_state_placeholders}) '
            'AND ts_start > ? AND (event_identifier IS NOT NULL OR kind = ?) LIMIT 1',
            [*OPEN_ISSUE_STATES, cutoff, IssueKind.INCOMPLETE_SWAP.value],
        ).fetchone() is not None
    )
    if has_lineage and (
        unmatched or check_post_cutoff or
        (scope.price_dependencies is not None and IssueKind.MISSING_PRICE in issues_by_kind)
    ):
        lineage_buckets, lineage_event_ids, lineage_pricing_ids = _load_lot_lineage(
            read_cursor=read_cursor,
            scope=scope,
            settings=settings,
        )
        if unmatched:
            unmatched = record_bucket_matches(
                issues=unmatched,
                buckets=lineage_buckets,
                event_ids=lineage_event_ids,
                pricing_event_ids=lineage_pricing_ids,
            )
        # A reverse-dated matched movement can fund an in-period disposal from a later event.
        # Only exact dependencies, not bucket matches, cross the cutoff; pass them via
        # `json_each` so SQLite scans open issues once (plus incomplete swaps checked via
        # `present_legs`).
        if check_post_cutoff:
            assert cutoff is not None
            if post_cutoff_event_ids := sorted(lineage_event_ids | lineage_pricing_ids):
                for issue_id, kind, event_identifier in read_cursor.execute(
                    'SELECT id, kind, event_identifier FROM data_issues '
                    f'WHERE state IN ({open_state_placeholders}) AND ts_start > ? '
                    'AND kind != ? AND event_identifier IN (SELECT value FROM json_each(?))',
                    [
                        *OPEN_ISSUE_STATES,
                        cutoff,
                        IssueKind.INCOMPLETE_SWAP.value,
                        json.dumps(post_cutoff_event_ids),
                    ],
                ):
                    if (
                        event_identifier in lineage_event_ids or (
                            kind in _PRICING_DEPENDENCY_ISSUE_KINDS and
                            event_identifier in lineage_pricing_ids
                        )
                    ):
                        matched_issue_ids.add(issue_id)
                        issues_by_kind[kind] += 1
            if lineage_event_ids:
                for issue_id, event_identifier, payload_json in read_cursor.execute(
                    'SELECT id, event_identifier, payload_json FROM data_issues '
                    f'WHERE kind = ? AND state IN ({open_state_placeholders}) AND ts_start > ?',
                    [IssueKind.INCOMPLETE_SWAP.value, *OPEN_ISSUE_STATES, cutoff],
                ):
                    if (
                        event_identifier in lineage_event_ids or
                        any(
                            leg_id in lineage_event_ids
                            for leg_id in parse_incomplete_swap_leg_ids(payload_json)
                        )
                    ):
                        matched_issue_ids.add(issue_id)
                        issues_by_kind[IssueKind.INCOMPLETE_SWAP.value] += 1

    if len(unmatched) == 0:
        return matched_issue_ids, dict(issues_by_kind)

    candidate_event_ids = list({
        event_id
        for issue in unmatched
        for event_id in (
            *((issue.event_identifier,) if issue.event_identifier is not None else ()),
            *issue.related_event_ids,
        )
    })
    matched_event_ids: set[int] = set()
    for chunk, placeholders in get_query_chunks(data=candidate_event_ids):
        ev_filters, ev_bindings = _prepare_constrained_filter(
            filter_query=filter_query,
            prepared_conditions=prepared_conditions,
            extra_conditions=[(f'history_events.identifier IN ({placeholders})', chunk)],
        )
        matched_event_ids.update(
            row[0]
            for row in read_cursor.execute(
                'SELECT history_events.identifier AS history_events_identifier '
                f'{ALL_EVENTS_DATA_JOIN} {ev_filters}',
                ev_bindings,
            )
        )

    still_unmatched: list[_OpenIssueRow] = []
    for issue in unmatched:
        if _issue_matches_event_ids(issue, matched_event_ids):
            matched_issue_ids.add(issue.issue_id)
            issues_by_kind[issue.kind] += 1
        else:
            still_unmatched.append(issue)

    bucket_matchable = [issue for issue in still_unmatched if _uses_bucket_matching(issue)]
    if len(bucket_matchable) == 0:
        return matched_issue_ids, dict(issues_by_kind)

    # Collect buckets from unmaterialized filtered history_events using the same bucket effects
    # as the cost-basis pass so blocked buckets (including transfer destinations) surface issues.
    step3_extra: list[tuple[str, Sequence[Any]]] = [
        (
            (
                'NOT EXISTS (SELECT 1 FROM event_cost_basis '
                'WHERE event_cost_basis.event_identifier = history_events.identifier)'
            ),
            (),
        ),
        ('+history_events.ignored = 0', ()),
        (
            (
                'NOT EXISTS (SELECT 1 FROM ignored_actions '
                'WHERE ignored_actions.identifier = history_events.group_identifier)'
            ),
            (),
        ),
        (
            (
                'NOT EXISTS (SELECT 1 FROM multisettings '
                "WHERE name = 'ignored_asset' AND value = history_events.asset)"
            ),
            (),
        ),
    ]
    unmatched_locations = sorted({issue.location for issue in bucket_matchable})
    if len(unmatched_locations) <= _MAX_INLINE_FILTER_VALUES:
        step3_extra.append((
            f'+history_events.location IN ({", ".join("?" * len(unmatched_locations))})',
            unmatched_locations,
        ))

    step3_filters, step3_bindings = _prepare_constrained_filter(
        filter_query=filter_query,
        prepared_conditions=prepared_conditions,
        extra_conditions=step3_extra,
    )
    unmaterialized_event_ids = [
        row[0]
        for row in read_cursor.execute(
            'SELECT history_events.identifier AS history_events_identifier '
            f'{ALL_EVENTS_DATA_JOIN} {step3_filters}',
            step3_bindings,
        )
    ]
    if len(unmaterialized_event_ids) == 0:
        return matched_issue_ids, dict(issues_by_kind)

    history = DBHistoryEvents(database)
    single_exchange_labels = get_single_exchange_labels(cursor=read_cursor, database=database)
    fallback_buckets = _BucketSet()
    for chunk, _placeholders in get_query_chunks(data=unmaterialized_event_ids):
        events = history.get_history_events_internal(
            cursor=read_cursor,
            filter_query=HistoryEventFilterQuery.make(
                identifiers=list(chunk),
                exclude_ignored_actions=True,
            ),
        )
        swapped_asset_ids = resolve_bucket_asset_ids(events, treat_eth2_as_eth)
        for event in events:
            if event.amount == ZERO:
                continue

            _is_fiat_asset(event.asset.identifier, fiat_cache)
            buckets_dirs = event_buckets(
                event=event,
                treat_eth2_as_eth=treat_eth2_as_eth,
                swapped_asset_ids=swapped_asset_ids,
                fiat_asset_ids=fiat_cache,
                single_exchange_labels=single_exchange_labels,
            )
            if len(buckets_dirs) > 0:
                for bucket, _direction in buckets_dirs:
                    fallback_buckets.add(
                        bucket.location, bucket.location_label, bucket.protocol, bucket.asset,
                    )
            elif fiat_cache.get(event.asset.identifier):
                fallback_buckets.add(
                    event.location,
                    event.location_label,
                    _get_wallet_protocol(event),
                    event.asset.identifier,
                )
            if event.entry_type in (
                HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
                HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
            ):
                fallback_buckets.add(
                    event.location, event.location_label, CPT_ETH2, event.asset.identifier,
                )

    record_bucket_matches(bucket_matchable, fallback_buckets)
    return matched_issue_ids, dict(issues_by_kind)


@dataclass
class _UnruledGroupAccumulator:
    """Bounded accumulator for one `(event_type, event_subtype, counterparty)` unruled group."""
    event_ids: set[int] = field(default_factory=set)
    # Min-heap of `(timestamp_ms, event_id, asset, amount, location)` bounded to
    # `MAX_UNRULED_EVENTS_PER_GROUP` newest events.
    top_events: list[tuple[int, int, str, str, str]] = field(default_factory=list)

    def add(
            self,
            *,
            event_id: int,
            timestamp_ms: int,
            asset: str,
            amount: str,
            location: str,
    ) -> None:
        if event_id in self.event_ids:
            return
        self.event_ids.add(event_id)
        entry = (timestamp_ms, event_id, asset, amount, location)
        if len(self.top_events) < MAX_UNRULED_EVENTS_PER_GROUP:
            heapq.heappush(self.top_events, entry)
        elif entry[:2] > self.top_events[0][:2]:
            heapq.heapreplace(self.top_events, entry)


@dataclass
class _SummaryAggregator:
    """Streaming accumulator for `query_pnl_report_summary`."""
    unprocessed_from_ts: TimestampMS | None
    method: CostBasisMethod
    holding_period: HoldingPeriod | None = None
    by_holding_period: defaultdict[HoldingTerm, _BreakdownAccumulator] = field(
        default_factory=lambda: defaultdict(_BreakdownAccumulator),
    )
    spent: defaultdict[str, FVal] = field(default_factory=lambda: defaultdict(FVal))
    spent_value: FVal = ZERO
    priced_spends: int = 0
    unpriced_spends: int = 0
    totals_acc: _BreakdownAccumulator = field(default_factory=_BreakdownAccumulator)
    by_category: defaultdict[str, _BreakdownAccumulator] = field(
        default_factory=lambda: defaultdict(_BreakdownAccumulator),
    )
    by_asset: defaultdict[str, _BreakdownAccumulator] = field(
        default_factory=lambda: defaultdict(_BreakdownAccumulator),
    )
    by_location: defaultdict[str, _BreakdownAccumulator] = field(
        default_factory=lambda: defaultdict(_BreakdownAccumulator),
    )
    by_account: defaultdict[tuple[str, str | None], _AccountAccumulator] = field(
        default_factory=lambda: defaultdict(_AccountAccumulator),
    )
    by_month: defaultdict[str, _BreakdownAccumulator] = field(
        default_factory=lambda: defaultdict(_BreakdownAccumulator),
    )
    lots_consumed_count: int = 0
    taxfree_lots_count: int = 0
    pnl_events_count: int = 0
    lot_disposals_count: int = 0
    acquisitions_and_transfers_count: int = 0
    rule_accumulators: dict[int, _RuleAccumulator] = field(default_factory=dict)
    attributed_event_rule_ids: dict[int, int] = field(default_factory=dict)
    paired_swap_fee_pnl_by_out_id: defaultdict[int, FVal] = field(
        default_factory=lambda: defaultdict(lambda: ZERO),
    )
    unruled_event_ids: set[int] = field(default_factory=set)
    unruled_groups: defaultdict[tuple[str, str, str | None], _UnruledGroupAccumulator] = field(
        default_factory=lambda: defaultdict(_UnruledGroupAccumulator),
    )
    issue_scope: _IssueScope = field(default_factory=_IssueScope)
    fiat_cache: dict[str, bool] = field(default_factory=dict)

    def record_rule(
            self,
            rule_info: RuleInformation,
            event_id: int,
            pnl_impact: FVal = ZERO,
    ) -> None:
        if (acc := self.rule_accumulators.get(rule_info.identifier)) is None:
            acc = _RuleAccumulator(rule_info=rule_info)
            self.rule_accumulators[rule_info.identifier] = acc
        acc.matched_event_ids.add(event_id)
        acc.pnl_impact += pnl_impact
        self.attributed_event_rule_ids[event_id] = rule_info.identifier

    def process_row(self, row: _SummaryRow, rules: CostBasisRules) -> None:
        consumed_lots: list[dict[str, Any]] = []
        basis_dependency_event_ids: tuple[int, ...] = ()
        acb_source_event_ids: tuple[int, ...] | None = None
        swap_out_event_id = row.swap_out_event_id
        counts_cost_basis = row.counts_cost_basis
        counts_entire_amount_spend = row.counts_entire_amount_spend
        basis_transfer_in_event_id = row.basis_transfer_in_event_id
        has_eth2_principal_receive = row.has_eth2_principal_receive
        has_eth2_principal_spend = row.has_eth2_principal_spend
        has_eth2_cleanup_spend = row.has_eth2_cleanup_spend
        position_disposal_amount = row.position_disposal_amount
        uk_pending_prices = row.uk_pending_prices
        if row.direction == CostBasisDirection.SPEND.value:
            if isinstance(row.lots_consumed_or_json, list):
                consumed_lots = row.lots_consumed_or_json
                basis_dependency_event_ids = row.basis_dependency_event_ids
            elif row.lots_consumed_or_json:
                spend_meta = _parse_spend_lots(row.lots_consumed_or_json)
                if spend_meta.payment_amount is not None:
                    row = row._replace(amount_or_raw=spend_meta.payment_amount)
                if spend_meta.superficial_loss > ZERO:
                    row = row._replace(superficial_loss=spend_meta.superficial_loss)
                consumed_lots = spend_meta.lots
                swap_out_event_id = spend_meta.swap_out_event_id
                basis_dependency_event_ids = spend_meta.basis_dependency_event_ids
                uk_pending_prices = spend_meta.uk_pending_prices
                counts_cost_basis = spend_meta.counts_cost_basis
                counts_entire_amount_spend = spend_meta.counts_entire_amount_spend
                basis_transfer_in_event_id = spend_meta.basis_transfer_in_event_id
                has_eth2_principal_spend = spend_meta.eth2_principal is not None
                has_eth2_cleanup_spend = (
                    spend_meta.eth2_cleanup is not None and spend_meta.eth2_cleanup.amount > ZERO
                )
                position_disposal_amount = spend_meta.position_disposal_amount
        elif isinstance(row.lots_consumed_or_json, str):
            recv_meta = _parse_receive_fields(row.lots_consumed_or_json)
            if recv_meta.payment_amount is not None:
                row = row._replace(amount_or_raw=recv_meta.payment_amount)
            basis_dependency_event_ids = recv_meta.basis_dependency_event_ids
            swap_out_event_id = recv_meta.swap_out_event_id
            acb_source_event_ids = recv_meta.acb_source_event_ids
            has_eth2_principal_receive = recv_meta.eth2_receive_breakdown is not None
        else:
            basis_dependency_event_ids = row.basis_dependency_event_ids
            acb_source_event_ids = row.acb_source_event_ids

        self.issue_scope.record_cost_basis_row(
            row_id=row.row_id,
            event_id=row.event_id,
            location=row.location,
            location_label=row.location_label,
            protocol=row.protocol,
            asset=row.asset,
            direction=row.direction,
            lot_created_id=row.lot_created_id,
            basis_source=row.basis_source,
            entry_type=row.entry_type,
            is_acb=self.method.uses_average_cost,
            french_portfolio=self.method == CostBasisMethod.FRANCE,
            consumed_lots=consumed_lots,
            basis_dependency_event_ids=basis_dependency_event_ids,
            acb_source_event_ids=acb_source_event_ids,
            uk_pending_prices=uk_pending_prices,
        )

        is_paired_swap_fee = (
            row.direction == CostBasisDirection.SPEND.value and swap_out_event_id is not None
        )
        is_paired_swap_receive = (
            row.direction == CostBasisDirection.RECEIVE.value and swap_out_event_id is not None
        )
        is_paired_basis_transfer_spend = (
            row.direction == CostBasisDirection.SPEND.value and
            basis_transfer_in_event_id is not None
        )
        rule_info = (
            None if _ignores_accounting_rule(row)
            else resolve_cost_basis_row_rule(
                rules,
                event_identifier=row.event_id,
                event_type=row.event_type,
                event_subtype=row.event_subtype,
                counterparty=row.counterparty,
                basis_source=row.basis_source,
                position_disposal_amount=position_disposal_amount,
            )
        )

        amount = _to_fval(row.amount_or_raw)
        self.acquisitions_and_transfers_count += count_acquisitions_rows(
            entry_type=row.entry_type,
            direction=row.direction,
            is_taxable=row.is_taxable,
            amount=amount,
            lots_consumed=consumed_lots,
            has_eth2_principal_receive=has_eth2_principal_receive,
            has_eth2_principal_spend=has_eth2_principal_spend,
            has_eth2_cleanup_spend=has_eth2_cleanup_spend,
        )

        if row.direction == CostBasisDirection.SPEND.value:
            self._record_spending(
                row, amount, position_disposal_amount, counts_entire_amount_spend,
            )

        if is_acquisition_or_transfer_row(row.is_taxable):
            self._process_non_taxable_row(
                row=row,
                rule_info=rule_info,
                is_paired_swap_receive=is_paired_swap_receive,
                is_paired_swap_fee=is_paired_swap_fee,
                is_paired_basis_transfer_spend=is_paired_basis_transfer_spend,
            )
            return

        self._process_taxable_row(
            row=row,
            rule_info=rule_info,
            consumed_lots=consumed_lots,
            paired_swap_out_event_id=swap_out_event_id if is_paired_swap_fee else None,
            counts_cost_basis=counts_cost_basis,
            counts_entire_amount_spend=counts_entire_amount_spend,
            position_disposal_amount=position_disposal_amount,
        )

    def _record_spending(
            self,
            row: _SummaryRow,
            amount: FVal,
            position_disposal_amount: FVal | None,
            counts_entire_amount_spend: bool | None,
    ) -> None:
        """Keep the original spend value before expense rules zero report proceeds.
        Mixed repayments store interest as the disposal amount. Interest-only installments
        expense the full payment without a separate amount.
        """
        if row.event_subtype == HistoryEventSubType.PAYBACK_DEBT:
            if not counts_entire_amount_spend:
                return
            if position_disposal_amount is not None:
                amount = position_disposal_amount
        elif (
            row.event_type != HistoryEventType.SPEND and
            row.event_subtype != HistoryEventSubType.FEE
        ):
            return

        self.spent[row.event_asset] += amount
        if row.proceeds_raw is None:
            self.unpriced_spends += 1
        else:
            self.priced_spends += 1
            self.spent_value += FVal(row.proceeds_raw)

    def _can_attribute_rule(self, row: _SummaryRow) -> bool:
        return self.unprocessed_from_ts is None or row.timestamp_ms < self.unprocessed_from_ts

    def _process_non_taxable_row(
            self,
            row: _SummaryRow,
            rule_info: RuleInformation | None,
            *,
            is_paired_swap_receive: bool,
            is_paired_swap_fee: bool,
            is_paired_basis_transfer_spend: bool,
    ) -> None:
        if not self._can_attribute_rule(row):
            return

        transfer_spend = is_internal_transfer_spend(
            direction=row.direction,
            is_taxable=row.is_taxable,
            proceeds=row.proceeds_raw,
            taxfree_pnl=row.taxfree_pnl_raw,
        )
        is_basis_transfer_spend = (
            transfer_spend and
            is_paired_basis_transfer_spend and
            rule_info is not None and
            rule_info.rule.accounting_treatment in (
                TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.LIQUIDITY_POOL,
            )
        )
        if not (
            is_basis_transfer_spend or (
                not transfer_spend and (
                    row.direction == CostBasisDirection.SPEND.value or
                    row.basis_source != BasisSource.TRANSFER_IN.value
                )
            )
        ):
            return

        if is_paired_swap_receive or is_paired_swap_fee:
            return

        if rule_info is not None:
            self.record_rule(rule_info, row.event_id)
        elif (
            not _is_builtin_cost_basis_event(row) and
            row.event_id not in self.unruled_event_ids
        ):
            self.unruled_event_ids.add(row.event_id)
            group_key = (
                row.event_type.serialize(),
                row.event_subtype.serialize(),
                row.counterparty,
            )
            self.unruled_groups[group_key].add(
                event_id=row.event_id,
                timestamp_ms=row.timestamp_ms,
                asset=row.event_asset,
                amount=str(row.amount_or_raw),
                location=row.location,
            )

    def _process_taxable_spend(
            self,
            row: _SummaryRow,
            rule: BaseEventSettings | None,
            consumed_lots: list[dict[str, Any]],
            row_proceeds: FVal,
            row_realized_pnl: FVal,
            row_basis_removed: FVal,
            *,
            is_unpriced: bool,
            is_paired_swap_fee: bool,
            counts_cost_basis: bool | None,
            counts_entire_amount_spend: bool | None,
            position_disposal_amount: FVal | None = None,
    ) -> tuple[FVal, FVal, FVal]:
        event_amount = _to_fval(row.amount_or_raw)
        disposal_lots, disposal_amount = get_disposal_lots_and_amount(
            entry_type=row.entry_type,
            direction=row.direction,
            is_taxable=row.is_taxable,
            amount=event_amount,
            lots_consumed=consumed_lots,
            position_disposal_amount=position_disposal_amount,
        )
        if (
            row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT and
            self.method != CostBasisMethod.FRANCE
        ):
            row_basis_removed = sum(
                (
                    FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit'])
                    for lot in disposal_lots
                ),
                start=ZERO,
            )
        self.lots_consumed_count += len(disposal_lots)
        self.taxfree_lots_count += sum(
            1 for lot in disposal_lots if not lot.get('taxable', True)
        )
        recognizes_disposal = (
            not is_unpriced and
            row.proceeds_raw is not None and
            includes_lot_disposals(
                rule=rule,
                proceeds=row_proceeds,
                realized_pnl=row_realized_pnl,
                is_swap_fee_override=is_paired_swap_fee,
                counts_cost_basis=counts_cost_basis,
            )
        )
        is_entire_amount_spend = (
            counts_entire_amount_spend
            if counts_entire_amount_spend is not None
            else (
                not is_paired_swap_fee and (
                    (rule is not None and rule.taxable and rule.count_entire_amount_spend) or
                    (
                        rule is None and
                        row.entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
                        row.event_subtype == HistoryEventSubType.FEE
                    )
                )
            )
        )
        if recognizes_disposal:
            missing, exact_coverage = get_disposal_lot_coverage(
                asset_identifier=row.asset,
                event_amount=disposal_amount,
                consumed_lots=disposal_lots,
                fiat_cache=self.fiat_cache,
            )
            self.lot_disposals_count += len(disposal_lots) + int(missing > ZERO)
            if self.holding_period is not None:
                for term, (value, cost) in holding_period_amounts(
                    self.holding_period, row.timestamp_ms, disposal_lots,
                    missing, disposal_amount, row_proceeds, row_basis_removed,
                    exact_coverage=exact_coverage,
                ).items():
                    self.by_holding_period[term].add(
                        row.event_id, value - cost, ZERO, value, cost,
                        is_unpriced=False, superficial_loss=ZERO,
                    )
            if is_entire_amount_spend:
                row_proceeds = ZERO
        else:
            row_proceeds = ZERO

        if not recognizes_disposal and not (is_unpriced and counts_cost_basis is not False):
            disposal_amount = ZERO

        return row_proceeds, row_basis_removed, disposal_amount

    def _process_taxable_row(
            self,
            row: _SummaryRow,
            rule_info: RuleInformation | None,
            consumed_lots: list[dict[str, Any]],
            *,
            paired_swap_out_event_id: int | None,
            counts_cost_basis: bool | None,
            counts_entire_amount_spend: bool | None,
            position_disposal_amount: FVal | None = None,
    ) -> None:
        self.pnl_events_count += 1
        is_unpriced = row.realized_pnl_raw is None
        if row.realized_pnl_raw is None:
            row_realized_pnl = ZERO
            row_taxfree_pnl = ZERO
        else:
            row_realized_pnl = FVal(row.realized_pnl_raw)
            row_taxfree_pnl = (
                ZERO if row.taxfree_pnl_raw is None else FVal(row.taxfree_pnl_raw)
            )

        if row.direction == CostBasisDirection.RECEIVE.value:
            row_proceeds = ZERO if is_unpriced else row_realized_pnl
            row_basis_removed = ZERO
            # A replacement receipt carries the same adjustment as the original disposal.
            superficial_loss = ZERO
        else:
            superficial_loss = row.superficial_loss
            row_proceeds = ZERO if row.proceeds_raw is None else FVal(row.proceeds_raw)
            row_basis_removed = (
                ZERO if row.basis_removed_raw is None else FVal(row.basis_removed_raw)
            )

        rule = None if rule_info is None else rule_info.rule
        if row.direction == CostBasisDirection.SPEND.value:
            row_proceeds, row_basis_removed, disposed = self._process_taxable_spend(
                row=row,
                rule=rule,
                consumed_lots=consumed_lots,
                row_proceeds=row_proceeds,
                row_realized_pnl=row_realized_pnl,
                row_basis_removed=row_basis_removed,
                is_unpriced=is_unpriced,
                is_paired_swap_fee=paired_swap_out_event_id is not None,
                counts_cost_basis=counts_cost_basis,
                counts_entire_amount_spend=counts_entire_amount_spend,
                position_disposal_amount=position_disposal_amount,
            )
        else:
            disposed = ZERO

        account = self.by_account[row.location, row.location_label]
        if (asset := account.assets.get(row.asset)) is None:
            asset = account.assets[row.asset] = _AccountAsset(
                event_asset=row.event_asset,
                event_location_label=row.event_location_label,
            )
        else:
            if row.event_asset != asset.event_asset:
                asset.event_asset = None
            if row.event_location_label != asset.event_location_label:
                asset.event_location_label = None

        asset.amount_disposed += disposed
        asset.basis_removed += row_basis_removed
        asset.total_pnl += row_realized_pnl + row_taxfree_pnl
        asset.unpriced |= is_unpriced
        if not is_unpriced:
            asset.proceeds += row_proceeds

        category = classify_pnl_event_category(
            direction=row.direction,
            event_type=row.event_type,
            event_subtype=row.event_subtype,
            entry_type=row.entry_type,
        )
        month_key = _month_key_utc(row.timestamp_ms)
        for acc in (
            self.totals_acc,
            self.by_category[category.value],
            self.by_asset[row.asset],
            self.by_location[row.location],
            account,
            self.by_month[month_key],
        ):
            acc.add(
                event_id=row.event_id,
                realized_pnl=row_realized_pnl,
                taxfree_pnl=row_taxfree_pnl,
                proceeds=row_proceeds,
                basis_removed=row_basis_removed,
                is_unpriced=is_unpriced,
                superficial_loss=superficial_loss,
            )

        if self._can_attribute_rule(row):
            if paired_swap_out_event_id is not None:
                self.paired_swap_fee_pnl_by_out_id[paired_swap_out_event_id] += (
                    row_realized_pnl + row_taxfree_pnl
                )
            elif rule_info is not None:
                self.record_rule(rule_info, row.event_id, row_realized_pnl + row_taxfree_pnl)

    def apply_paired_swap_fee_pnl(self) -> None:
        """Credit paired swap fees' PnL to their outgoing swap rule when both legs are in scope."""
        for out_event_id, fee_pnl in self.paired_swap_fee_pnl_by_out_id.items():
            if (rule_id := self.attributed_event_rule_ids.get(out_event_id)) is not None:
                acc = self.rule_accumulators[rule_id]
                if acc.rule_info.rule.accounting_treatment in (
                    TxAccountingTreatment.SWAP, TxAccountingTreatment.LIQUIDITY_POOL,
                ):
                    acc.pnl_impact += fee_pnl

    def attribute_unmaterialized_swap_out_rules(
            self,
            read_cursor: DBCursor,
            filter_query: HistoryBaseEntryFilterQuery,
            prepared_conditions: tuple[list[str], list[str], list[Any]],
            rules: CostBasisRules,
    ) -> None:
        """Attribute in-scope OUT legs recorded on a materialized receive or fee."""
        if not rules.has_swap_rules():
            return

        out_filters, out_bindings = _prepare_constrained_filter(
            filter_query=filter_query,
            prepared_conditions=prepared_conditions,
            extra_conditions=[
                ('+history_events.ignored = 0', ()),
                (
                    (
                        'NOT EXISTS (SELECT 1 FROM event_cost_basis '
                        'WHERE event_identifier = history_events.identifier)'
                    ),
                    (),
                ),
                (
                    (
                        'EXISTS (SELECT 1 FROM history_events AS swap_leg '
                        'JOIN event_cost_basis AS cb ON cb.event_identifier = swap_leg.identifier '
                        'WHERE swap_leg.group_identifier = history_events.group_identifier '
                        'AND (? IS NULL OR cb.timestamp < ?) '
                        'AND CASE WHEN cb.direction = ? AND cb.basis_source != ? '
                        f"THEN json_extract(cb.lots_consumed_json, '$.{SWAP_OUT_EVENT_ID}') "
                        'WHEN cb.direction = ? '
                        f"THEN json_extract(cb.lots_consumed_json, '$[0].{SWAP_OUT_EVENT_ID}') "
                        'END = history_events.identifier)'
                    ),
                    (
                        self.unprocessed_from_ts,
                        self.unprocessed_from_ts,
                        CostBasisDirection.RECEIVE.value,
                        BasisSource.TRANSFER_IN.value,
                        CostBasisDirection.SPEND.value,
                    ),
                ),
            ],
        )
        for (
            out_id, timestamp_raw, entry_type_raw, event_type_raw, event_subtype_raw,
            counterparty, asset,
        ) in read_cursor.execute(
            'SELECT history_events.identifier AS history_events_identifier, '
            'history_events.timestamp, history_events.entry_type, '
            'history_events.type, history_events.subtype, '
            'chain_events_info.counterparty, history_events.asset '
            f'{ALL_EVENTS_DATA_JOIN} {out_filters}',
            out_bindings,
        ):
            if (
                self.unprocessed_from_ts is not None and
                timestamp_raw >= self.unprocessed_from_ts
            ):
                continue
            entry_type = HistoryBaseEntryType.deserialize_from_db(entry_type_raw)
            if entry_type in _RULE_IGNORED_ENTRY_TYPES or asset == A_KFEE.identifier:
                continue
            rule_info = rules.resolve_info(
                event_identifier=out_id,
                event_type=HistoryEventType.deserialize(event_type_raw),
                event_subtype=HistoryEventSubType.deserialize(event_subtype_raw),
                counterparty=counterparty,
            )
            if (
                rule_info is not None and
                rule_info.rule.accounting_treatment == TxAccountingTreatment.SWAP
            ):
                self.record_rule(rule_info, out_id)


def _serialize_breakdown_by_abs_pnl(
        breakdowns: Mapping[str, _BreakdownAccumulator],
) -> list[dict[str, Any]]:
    return [
        acc.serialize(key)
        for key, acc in sorted(
            breakdowns.items(),
            key=lambda item: (-abs(item[1].total_pnl), item[0]),
        )
    ]


def _build_summary_response(
        agg: _SummaryAggregator,
        *,
        profit_currency: str,
        method: str,
        serialized_settings: dict[str, Any],
        resolved_unprocessed_from_ts: TimestampMS | None,
        rules_attribution_complete: bool,
        open_issues_total: int,
        issues_by_kind: Mapping[str, int],
) -> dict[str, Any]:
    def _category_realized(cat: PnlEventCategory) -> FVal:
        return acc.realized_pnl if (acc := agg.by_category.get(cat.value)) is not None else ZERO

    by_category_rows = [
        agg.by_category[cat.value].serialize(cat.value)
        for cat in CATEGORY_ORDER
        if cat.value in agg.by_category
    ]
    by_asset_rows = _serialize_breakdown_by_abs_pnl(agg.by_asset)
    by_location_rows = _serialize_breakdown_by_abs_pnl(agg.by_location)
    by_account_rows = [
        acc.serialize_account(location, label)
        for (location, label), acc in sorted(
            agg.by_account.items(),
            key=lambda item: (-item[1].basis_removed, item[0][0], item[0][1] or '', item[0][1] is None),  # noqa: E501
        )
    ]
    by_month_rows = [
        acc.serialize(key)
        for key, acc in sorted(agg.by_month.items(), key=itemgetter(0))
    ]

    best_gainer = min(
        ((key, acc.total_pnl) for key, acc in agg.by_asset.items() if acc.total_pnl > ZERO),
        key=lambda item: (-item[1], item[0]),
        default=None,
    )
    top_gainer = (
        None if best_gainer is None
        else {'asset': best_gainer[0], 'total_pnl': str(best_gainer[1])}
    )
    worst_loss = min(
        ((key, acc.total_pnl) for key, acc in agg.by_asset.items() if acc.total_pnl < ZERO),
        key=itemgetter(1, 0),
        default=None,
    )
    largest_loss = (
        None if worst_loss is None
        else {'asset': worst_loss[0], 'total_pnl': str(worst_loss[1])}
    )

    net_fee_pnl = (
        fee_acc.total_pnl
        if (fee_acc := agg.by_category.get(PnlEventCategory.FEE.value)) is not None else ZERO
    )

    applied_rules = [
        acc.serialize()
        for acc in sorted(
            agg.rule_accumulators.values(),
            key=lambda item: (-len(item.matched_event_ids), item.rule_info.identifier),
        )
    ]

    default_rule_counts: defaultdict[tuple[str, str], int] = defaultdict(int)
    for (event_type, event_subtype, _), group in agg.unruled_groups.items():
        default_rule_counts[event_type, event_subtype] += len(group.event_ids)

    unruled_event_groups = [
        {
            'event_type': event_type,
            'event_subtype': event_subtype,
            'counterparty': counterparty,
            'count': len(acc.event_ids),
            'default_rule_count': default_rule_counts[event_type, event_subtype],
            'events': [
                {
                    'event_identifier': event_id,
                    'asset': asset,
                    'amount': amount,
                    'timestamp': timestamp_ms,
                    'location': location,
                }
                for timestamp_ms, event_id, asset, amount, location in sorted(
                    acc.top_events,
                    key=itemgetter(0, 1),
                    reverse=True,
                )
            ],
        }
        for (event_type, event_subtype, counterparty), acc in sorted(
            agg.unruled_groups.items(),
            key=lambda item: (
                -len(item[1].event_ids),
                item[0][0],
                item[0][1],
                item[0][2] is not None,
                item[0][2] or '',
            ),
        )[:MAX_UNRULED_EVENT_GROUPS]
    ]

    term_rows = [
        agg.by_holding_period[term].serialize(term.value)
        for term in HoldingTerm if term in agg.by_holding_period
    ]
    summary_rows_count = (
        len(term_rows) +
        len(by_category_rows) +
        len(by_asset_rows) +
        len(by_location_rows) +
        len(by_account_rows) +
        len(by_month_rows) +
        (1 if len(agg.totals_acc.events) > 0 else 0)
    )

    return {
        'profit_currency': profit_currency,
        'method': method,
        'spending': {
            'assets': [
                {'asset': asset, 'amount': str(amount)}
                for asset, amount in sorted(agg.spent.items())
            ],
            'value': str(agg.spent_value),
            'priced': agg.priced_spends,
            'unpriced': agg.unpriced_spends,
        },
        'totals': {
            'taxable_pnl': str(agg.totals_acc.realized_pnl),
            'taxfree_pnl': str(agg.totals_acc.taxfree_pnl),
            'total_pnl': str(agg.totals_acc.total_pnl),
            'proceeds': str(agg.totals_acc.proceeds),
            'basis_removed': str(agg.totals_acc.basis_removed),
            **agg.totals_acc.serialize_superficial_loss(),
            'disposals_taxable_pnl': str(_category_realized(PnlEventCategory.DISPOSAL)),
            'income_taxable_pnl': str(
                _category_realized(PnlEventCategory.STAKING_REWARD) +
                _category_realized(PnlEventCategory.INCOME),
            ),
            'fees_taxable_pnl': str(_category_realized(PnlEventCategory.FEE)),
            'num_events': len(agg.totals_acc.events),
            'num_unpriced_events': len(agg.totals_acc.unpriced_events),
            'lots_consumed_count': agg.lots_consumed_count,
            'taxfree_lots_count': agg.taxfree_lots_count,
        },
        'insights': {
            'top_gainer': top_gainer,
            'largest_loss': largest_loss,
            'net_fee_pnl': str(net_fee_pnl),
        },
        'breakdowns': {
            'by_category': by_category_rows,
            'by_asset': by_asset_rows,
            'by_location': by_location_rows,
            'by_account': by_account_rows,
            'by_month': by_month_rows,
            **({'by_holding_period': term_rows} if agg.holding_period else {}),
        },
        'settings': serialized_settings,
        'applied_rules': applied_rules,
        'rules_attribution_complete': rules_attribution_complete,
        'unruled_events_count': len(agg.unruled_event_ids),
        'unruled_event_groups': unruled_event_groups,
        'health': {
            'stale': resolved_unprocessed_from_ts is not None,
            'unprocessed_from_ts': resolved_unprocessed_from_ts,
            'open_data_issues': {
                'total': open_issues_total,
                'by_kind': dict(sorted(issues_by_kind.items())),
            },
        },
        'export_counts': {
            PnlExportFile.PNL_EVENTS.value: agg.pnl_events_count,
            PnlExportFile.LOT_DISPOSALS.value: agg.lot_disposals_count,
            PnlExportFile.SUMMARY.value: summary_rows_count,
            PnlExportFile.RULES_AND_SETTINGS.value: (
                RULES_AND_SETTINGS_STATIC_ROWS + len(applied_rules) +
                len(serialized_settings) - len(COST_BASIS_SETTINGS)
            ),
            PnlExportFile.ACQUISITIONS_AND_TRANSFERS.value: agg.acquisitions_and_transfers_count,
        },
    }


def query_pnl_report_summary(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        cursor: DBCursor | None = None,
        *,
        settings: DBSettings | None = None,
        rule_resolver: CostBasisRules | None = None,
        rows: Sequence[CostBasisEventRow] | None = None,
        unprocessed_from_ts: TimestampMS | Literal['unset'] | None = _UNSET,
) -> dict[str, Any]:
    """Compute the full history-based PnL report summary in a single read transaction.

    When `cursor` is provided, reuses the caller's read transaction so composite callers
    such as CSV/ZIP export observe a single consistent database snapshot. Optional
    `settings`, `rule_resolver`, `rows`, and `unprocessed_from_ts` let callers that already
    loaded them in the same snapshot avoid duplicate queries.
    All monetary totals are accumulated in Python using `FVal` to preserve exact precision.
    Rule attribution and the unruled count only cover events before the unprocessed boundary;
    the response flags attribution as incomplete if the requested period overlaps that boundary.
    """
    filter_query = with_pnl_timestamp_bounds(filter_query)
    prepared_conditions = filter_query.prepare_conditions()
    filters, bindings = filter_query.prepare(
        with_pagination=False,
        with_order=False,
        prepared_conditions=prepared_conditions,
    )

    cursor_ctx = database.conn.read_snapshot_ctx() if cursor is None else nullcontext(cursor)
    with cursor_ctx as read_cursor:
        resolved_unprocessed_from_ts = (
            get_unprocessed_from_ts(cursor=read_cursor, database=database)
            if unprocessed_from_ts == _UNSET else unprocessed_from_ts
        )
        resolved_settings = (
            database.get_settings(read_cursor) if settings is None else settings
        ).for_cost_basis()
        profit_currency = resolved_settings.main_currency.serialize()
        method = resolved_settings.cost_basis_method.serialize()
        serialized_settings = {
            key: serialize_db_setting(getattr(resolved_settings, key), key, is_modifiable=False)
            for key in COST_BASIS_SETTINGS
        }
        rules = (
            CostBasisRules(database=database, cursor=read_cursor)
            if rule_resolver is None else rule_resolver
        )
        if (period := HoldingPeriod.from_settings(resolved_settings)) is not None:
            serialized_settings.update(
                holding_period_enabled=True,
                holding_period_length=period.length,
                holding_period_unit=period.unit,
            )
        agg = _SummaryAggregator(
            holding_period=period,
            unprocessed_from_ts=resolved_unprocessed_from_ts,
            method=resolved_settings.cost_basis_method,
        )
        for row in _iter_summary_rows(read_cursor, filters, bindings, rows):
            agg.process_row(row, rules)

        agg.attribute_unmaterialized_swap_out_rules(
            read_cursor=read_cursor,
            filter_query=filter_query,
            prepared_conditions=prepared_conditions,
            rules=rules,
        )
        agg.apply_paired_swap_fee_pnl()
        matched_issue_ids, issues_by_kind = _collect_open_data_issues(
            read_cursor=read_cursor,
            database=database,
            filter_query=filter_query,
            prepared_conditions=prepared_conditions,
            scope=agg.issue_scope,
            settings=resolved_settings,
            fiat_cache=agg.fiat_cache,
        )
        open_issues_total = len(matched_issue_ids)

    return _build_summary_response(
        agg=agg,
        profit_currency=profit_currency,
        method=method,
        serialized_settings=serialized_settings,
        resolved_unprocessed_from_ts=resolved_unprocessed_from_ts,
        rules_attribution_complete=(
            resolved_unprocessed_from_ts is None or (
                filter_query.and_op and
                (through := evaluated_through_ts_ms(filter_query)) is not None and
                through < resolved_unprocessed_from_ts
            )
        ),
        open_issues_total=open_issues_total,
        issues_by_kind=issues_by_kind,
    )


def query_pnl_report_open_issue_ids(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        cursor: DBCursor | None = None,
        *,
        price_dependencies: PnlPriceDependencies | None = None,
        trace_price_impact: bool = True,
) -> set[int]:
    """Return the open issues counted by the summary.

    The unpriced event count covers the whole report. Only pages that can show missing
    prices need reverse dependencies and the additional lineage walk for their impact.
    """
    filter_query = with_pnl_timestamp_bounds(filter_query)
    prepared_conditions = filter_query.prepare_conditions()
    filters, bindings = filter_query.prepare(
        with_pagination=False,
        with_order=False,
        prepared_conditions=prepared_conditions,
    )
    query_sql = _build_cost_basis_rows_query(
        columns=_ISSUE_SCOPE_COST_BASIS_COLUMNS,
        filters=filters,
        ordered=False,
        include_eth_staking_info=False,
    )

    cursor_ctx = database.conn.read_snapshot_ctx() if cursor is None else nullcontext(cursor)
    with cursor_ctx as read_cursor:
        resolved_settings = database.get_settings(read_cursor).for_cost_basis()
        is_acb = resolved_settings.cost_basis_method.uses_average_cost
        last_unpriced_row_id = 0
        scope = _IssueScope(price_dependencies=price_dependencies if trace_price_impact else None)
        for (
            row_id, event_id, location, location_label, protocol, asset, direction,
            lot_created_id, basis_source, lots_consumed_json, entry_type_raw, is_taxable, unpriced,
        ) in read_cursor.execute(query_sql, bindings):
            if price_dependencies is not None and is_pnl_event_row(is_taxable) and unpriced:
                price_dependencies.unpriced_event_ids.add(event_id)
            consumed_lots: list[dict[str, Any]] = []
            basis_dependency_event_ids: tuple[int, ...] = ()
            uk_pending_prices: tuple[int, ...] = ()
            acb_source_event_ids: tuple[int, ...] | None = None
            if direction == CostBasisDirection.SPEND.value:
                if lots_consumed_json:
                    spend_meta = _parse_spend_lots(lots_consumed_json)
                    consumed_lots = spend_meta.lots
                    basis_dependency_event_ids = spend_meta.basis_dependency_event_ids
                    uk_pending_prices = spend_meta.uk_pending_prices
                    if (
                        scope.price_dependencies is not None and is_pnl_event_row(is_taxable) and
                        spend_meta.counts_cost_basis is not False
                    ):
                        scope.price_dependencies.basis_spend_ids.add(event_id)
                        if unpriced:
                            last_unpriced_row_id = max(last_unpriced_row_id, row_id)
            elif isinstance(lots_consumed_json, str):
                recv_meta = _parse_receive_fields(lots_consumed_json)
                basis_dependency_event_ids = recv_meta.basis_dependency_event_ids
                acb_source_event_ids = recv_meta.acb_source_event_ids

            scope.record_cost_basis_row(
                row_id=row_id,
                event_id=event_id,
                location=location,
                location_label=location_label,
                protocol=protocol,
                asset=asset,
                direction=direction,
                lot_created_id=lot_created_id,
                basis_source=basis_source,
                entry_type=HistoryBaseEntryType.deserialize_from_db(entry_type_raw),
                is_acb=is_acb,
                french_portfolio=resolved_settings.cost_basis_method == CostBasisMethod.FRANCE,
                consumed_lots=consumed_lots,
                basis_dependency_event_ids=basis_dependency_event_ids,
                acb_source_event_ids=acb_source_event_ids,
                uk_pending_prices=uk_pending_prices,
            )

        matched_issue_ids, _ = _collect_open_data_issues(
            read_cursor=read_cursor,
            database=database,
            filter_query=filter_query,
            prepared_conditions=prepared_conditions,
            scope=scope,
            settings=resolved_settings,
            fiat_cache={},
        )
        if (
            matched_issue_ids and scope.price_dependencies is not None and
            resolved_settings.cost_basis_method == CostBasisMethod.FRANCE
        ):
            trace_portfolio_prices(read_cursor, scope.price_dependencies, last_unpriced_row_id)
        return matched_issue_ids
