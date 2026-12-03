"""History-based PnL report summary queries and shared classification/rule helpers."""
import contextlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from rotkehlchen.accounting.cost_basis.lots import BasisSource, CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import (
    BUILTIN_RULE_FREE_ENTRY_TYPES,
    evaluated_through_ts_ms,
    get_unprocessed_from_ts,
)
from rotkehlchen.accounting.cost_basis.swap_lookahead import NON_PAIR_RECEIVE_SUBTYPES
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_KFEE
from rotkehlchen.db.accounting_rules import DBAccountingRules, RuleInformation
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import ALL_EVENTS_DATA_JOIN, AccountingRulesFilterQuery
from rotkehlchen.db.settings import serialize_db_setting
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.types import TimestampMS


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


DEFAULT_PNL_EXPORT_FILES: Final[tuple[PnlExportFile, ...]] = (
    PnlExportFile.PNL_EVENTS,
    PnlExportFile.LOT_DISPOSALS,
    PnlExportFile.SUMMARY,
    PnlExportFile.RULES_AND_SETTINGS,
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
    'exported_at_utc',
    'rotki_version',
    'profit_currency',
)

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

_UNSET: Final = 'unset'
_BUILTIN_RULE_FREE_EVENT_TYPES: Final = frozenset((
    HistoryEventType.TRANSFER,
    HistoryEventType.EXCHANGE_TRANSFER,
))
_RULE_IGNORED_ENTRY_TYPES: Final = frozenset((
    HistoryBaseEntryType.ETH_BLOCK_EVENT,
    HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
    HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
))


class CostBasisEventRow(NamedTuple):
    """Materialized `event_cost_basis` row joined with its history event metadata."""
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


def iter_cost_basis_event_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
) -> Iterator[CostBasisEventRow]:
    """Stream ordered `event_cost_basis` rows with joined history event metadata."""
    filters, bindings = filter_query.prepare(with_pagination=False, with_order=False)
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
        yield CostBasisEventRow(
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
            lots_consumed=json.loads(lots_raw) if lots_raw else [],
            proceeds=raw[17],
            realized_pnl=raw[18],
            taxfree_pnl=raw[19],
            basis_removed=raw[20],
            is_taxable=raw[21],
            method=raw[22],
            tx_ref=raw[23],
            extra_data=raw[24],
            notes=raw[25],
        )


def load_cost_basis_event_rows(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
) -> list[CostBasisEventRow]:
    """Materialize ordered `event_cost_basis` rows for multi-pass consumers (e.g. export)."""
    return list(iter_cost_basis_event_rows(cursor=cursor, filter_query=filter_query))


class RuleResolver:
    """Resolves the accounting rule applicable to an event, matching cost basis pass precedence.

    Precedence:
    1. Event-specific override rule
    2. Type/subtype rule with exact counterparty
    3. Default type/subtype rule (counterparty is None)
    """

    def __init__(self, database: DBHandler, cursor: DBCursor | None = None) -> None:
        self._by_event: dict[int, RuleInformation] = {}
        self._by_type: dict[
            tuple[HistoryEventType, HistoryEventSubType, str | None],
            RuleInformation,
        ] = {}
        for rule_info in DBAccountingRules(database).query_rules(
            filter_query=AccountingRulesFilterQuery.make(),
            cursor=cursor,
        )[0]:
            if not rule_info.is_event_specific:
                self._by_type[rule_info.event_key] = rule_info
            elif rule_info.event_ids is not None:
                self._by_event.update(dict.fromkeys(rule_info.event_ids, rule_info))

    def resolve(
            self,
            event_identifier: int | None,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
    ) -> RuleInformation | None:
        """Return the matching RuleInformation for an event, or None if unruled."""
        if (
            event_identifier is not None and
            (rule_info := self._by_event.get(event_identifier)) is not None
        ):
            return rule_info

        if counterparty is not None and (
            rule_info := self._by_type.get((event_type, event_subtype, counterparty))
        ) is not None:
            return rule_info

        return self._by_type.get((event_type, event_subtype, None))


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


def is_internal_transfer_spend(
        direction: str,
        is_taxable: int,
        proceeds: str | None,
        taxfree_pnl: str | None,
) -> bool:
    """Whether an event_cost_basis row is the spend side of a non-taxable internal transfer.

    `_CostBasisPass.transfer()` and principal-only ETH2 withdrawals write spend rows with
    `is_taxable=0`, `proceeds=None`, `realized_pnl='0'`, and `taxfree_pnl=None`, whereas
    non-taxable `_spend()` rows always write `taxfree_pnl='0'`.
    """
    return (
        direction == CostBasisDirection.SPEND.value and
        is_taxable == 0 and
        proceeds is None and
        taxfree_pnl is None
    )


def is_acquisition_or_transfer_row(is_taxable: int) -> bool:
    """Whether an event_cost_basis row belongs to acquisitions/transfers rather than PnL events."""
    return is_taxable == 0


def is_pnl_event_row(is_taxable: int) -> bool:
    """Whether an event_cost_basis row belongs to realized PnL events."""
    return is_taxable == 1


def classify_pnl_event_category(
        direction: CostBasisDirection | str,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        entry_type: HistoryBaseEntryType,
        rule: BaseEventSettings | None,
) -> PnlEventCategory:
    """Deterministically classify a realized event_cost_basis row into a report category."""
    if direction == CostBasisDirection.RECEIVE.value:
        if (
            event_type == HistoryEventType.STAKING or
            entry_type == HistoryBaseEntryType.ETH_BLOCK_EVENT
        ):
            return PnlEventCategory.STAKING_REWARD
        return PnlEventCategory.INCOME

    if (
        event_subtype == HistoryEventSubType.FEE or
        (rule is not None and rule.count_entire_amount_spend)
    ):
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
        realized_pnl: str | None,
        taxfree_pnl: str | None,
        amount: FVal,
        lots_consumed: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], FVal]:
    """Return `(disposal_lots, disposal_amount)` for a taxable spend row.

    ETH2 slashing/exit-loss spends pack `loss_result.consumed` followed by `moved` principal lots
    into `lots_consumed_json` while `proceeds`/`realized_pnl` cover only the lost ETH.
    """
    if (
        entry_type != HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT or
        direction != CostBasisDirection.SPEND.value or
        is_taxable != 1
    ):
        return lots_consumed, amount

    if any('moved' in lot for lot in lots_consumed):
        tagged_loss_lots = [lot for lot in lots_consumed if not lot.get('moved', False)]
        tagged_amount = sum((FVal(lot['amount_consumed']) for lot in tagged_loss_lots), start=ZERO)
        return tagged_loss_lots, tagged_amount if tagged_amount > ZERO else amount

    lot_metrics = [
        (lot, amt := FVal(lot['amount_consumed']), amt * FVal(lot['basis_per_unit']))
        for lot in lots_consumed
    ]
    total_consumed = sum((amt for _, amt, _ in lot_metrics), start=ZERO)
    expected_loss_amount = total_consumed - amount if total_consumed > amount else None

    if realized_pnl is None:
        if expected_loss_amount is None:
            return lots_consumed, amount

        loss_lots: list[dict[str, Any]] = []
        acc_amount = ZERO
        for lot, lot_amount, _ in lot_metrics:
            loss_lots.append(lot)
            acc_amount += lot_amount
            if acc_amount >= expected_loss_amount:
                break
        return loss_lots, acc_amount

    target_loss_basis = -(
        FVal(realized_pnl) + (ZERO if taxfree_pnl is None else FVal(taxfree_pnl))
    )
    loss_lots = []
    acc_basis = ZERO
    acc_amount = ZERO
    for idx, (lot, lot_amount, lot_basis) in enumerate(lot_metrics):
        loss_lots.append(lot)
        acc_basis += lot_basis
        acc_amount += lot_amount
        next_has_basis = idx + 1 < len(lot_metrics) and lot_metrics[idx + 1][2] > ZERO
        basis_reached = (
            acc_basis >= target_loss_basis if target_loss_basis > ZERO else True
        )
        if basis_reached and (
            expected_loss_amount is None or
            acc_amount >= expected_loss_amount or
            (target_loss_basis > ZERO and next_has_basis)
        ):
            break

    disposal_amount = acc_amount if acc_amount > ZERO else (expected_loss_amount or amount)
    return loss_lots, disposal_amount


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
    if _is_fiat_asset(asset_identifier, {} if fiat_cache is None else fiat_cache):
        return ZERO

    consumed_sum = sum(
        (FVal(lot['amount_consumed']) for lot in consumed_lots),
        start=ZERO,
    )
    return max(ZERO, event_amount - consumed_sum)


def includes_lot_disposals(
        rule: BaseEventSettings | None,
        proceeds: str | None,
        realized_pnl: str | None,
        taxfree_pnl: str | None,
        basis_removed: str | None,
        *,
        is_swap_fee_override: bool = False,
) -> bool:
    """Whether a priced taxable spend row belongs in `lot_disposals.csv`.

    Expense-only spends whose rule has `count_cost_basis_pnl=False` realize no cost-basis
    gain/loss (just like fiat fees) and are excluded unless swap-fee pricing overrode them
    to realize `-basis_removed`.
    """
    if rule is None or rule.count_cost_basis_pnl or is_swap_fee_override:
        return True
    if proceeds is None or realized_pnl is None:
        return False
    if not rule.taxable or not rule.count_entire_amount_spend:
        return True

    event_proceeds = FVal(proceeds)
    event_basis = ZERO if basis_removed is None else FVal(basis_removed)
    expected_total = FVal(realized_pnl) + (
        ZERO if taxfree_pnl is None else FVal(taxfree_pnl)
    )
    return expected_total == -event_basis and event_basis != event_proceeds


@dataclass
class _BreakdownAccumulator:
    realized_pnl: FVal = ZERO
    taxfree_pnl: FVal = ZERO
    proceeds: FVal = ZERO
    basis_removed: FVal = ZERO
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
    ) -> None:
        self.events.add(event_id)
        if is_unpriced:
            self.unpriced_events.add(event_id)
        else:
            self.realized_pnl += realized_pnl
            self.taxfree_pnl += taxfree_pnl
            self.proceeds += proceeds
        self.basis_removed += basis_removed

    def serialize(self, key: str) -> dict[str, Any]:
        return {
            'key': key,
            'realized_pnl': str(self.realized_pnl),
            'taxfree_pnl': str(self.taxfree_pnl),
            'total_pnl': str(self.total_pnl),
            'proceeds': str(self.proceeds),
            'basis_removed': str(self.basis_removed),
            'num_events': len(self.events),
            'num_unpriced_events': len(self.unpriced_events),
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


def _month_key_utc(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms // 1000, tz=UTC).strftime('%Y-%m')


def _matches_active_bucket(
        location: str,
        label: str,
        protocol: str,
        asset: str,
        buckets: set[tuple[str, str, str, str]],
        prefixes: set[tuple[str, str, str]],
) -> bool:
    return (
        (location, label, protocol, asset) in buckets or
        (asset == '' and (location, label, protocol) in prefixes)
    )


class _SummaryRow(NamedTuple):
    event_id: int
    group_identifier: str
    location: str
    location_label: str | None
    protocol: str | None
    asset: str
    timestamp_ms: int
    direction: str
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


def _iter_summary_rows(
        read_cursor: DBCursor,
        filters: str,
        bindings: Sequence[Any],
        rows: Sequence[CostBasisEventRow] | None,
) -> Iterator[_SummaryRow]:
    if rows is not None:
        for r in rows:
            yield _SummaryRow(
                r.event_identifier, r.group_identifier, r.location, r.location_label, r.protocol,
                r.asset_id, r.timestamp_ms, r.direction, r.basis_source, r.lots_consumed,
                r.proceeds, r.realized_pnl, r.taxfree_pnl, r.basis_removed, r.is_taxable,
                r.entry_type, r.event_type, r.event_subtype, r.amount, r.counterparty,
            )
        return

    for raw in read_cursor.execute(
        'SELECT '
        'cost_basis.event_identifier, history_events.group_identifier, cost_basis.location, '
        'cost_basis.location_label, cost_basis.protocol, cost_basis.asset, cost_basis.timestamp, '
        'cost_basis.direction, cost_basis.basis_source, cost_basis.lots_consumed_json, '
        'cost_basis.proceeds, cost_basis.realized_pnl, cost_basis.taxfree_pnl, '
        'cost_basis.basis_removed, cost_basis.is_taxable, history_events.entry_type, '
        'history_events.type, history_events.subtype, history_events.amount, '
        'chain_events_info.counterparty '
        'FROM event_cost_basis AS cost_basis '
        'JOIN history_events ON history_events.identifier = cost_basis.event_identifier '
        'LEFT JOIN chain_events_info ON chain_events_info.identifier = history_events.identifier '
        'WHERE cost_basis.event_identifier IN '
        '(SELECT history_events.identifier AS history_events_identifier '
        f'{ALL_EVENTS_DATA_JOIN} {filters})',
        bindings,
    ):
        yield _SummaryRow(
            raw[0], raw[1], raw[2], raw[3], raw[4], raw[5], raw[6], raw[7], raw[8], raw[9],
            raw[10], raw[11], raw[12], raw[13], raw[14],
            HistoryBaseEntryType.deserialize_from_db(raw[15]),
            HistoryEventType.deserialize(raw[16]),
            HistoryEventSubType.deserialize(raw[17]),
            raw[18], raw[19],
        )


def _ignores_accounting_rule(row: _SummaryRow) -> bool:
    """Whether `_CostBasisPass` ignores user accounting rules when processing `row`."""
    return (
        row.entry_type in _RULE_IGNORED_ENTRY_TYPES or
        (
            row.entry_type == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT and
            row.direction == CostBasisDirection.RECEIVE.value
        ) or
        (
            row.asset == A_KFEE.identifier and
            row.direction == CostBasisDirection.SPEND.value
        )
    )


def _is_builtin_cost_basis_event(row: _SummaryRow) -> bool:
    """Whether an event without a matching rule is handled by built-in cost-basis mechanics."""
    return (
        row.entry_type in BUILTIN_RULE_FREE_ENTRY_TYPES or
        row.event_type in _BUILTIN_RULE_FREE_EVENT_TYPES or
        row.asset == A_KFEE.identifier
    )


def _is_companion_leg_candidate(
        row: _SummaryRow,
        *,
        include_fees_in_cost_basis: bool,
) -> bool:
    """Whether an unruled row matches a swap companion-leg shape."""
    if row.direction == CostBasisDirection.RECEIVE.value:
        return row.event_subtype not in NON_PAIR_RECEIVE_SUBTYPES
    return (
        include_fees_in_cost_basis and
        row.direction == CostBasisDirection.SPEND.value and
        row.event_subtype == HistoryEventSubType.FEE and
        row.counterparty != CPT_GAS
    )


def _is_companion_candidate_covered(
        group_id: str,
        direction: str,
        event_type: HistoryEventType,
        ruled_swap_types_by_group: Mapping[str, set[HistoryEventType]],
) -> bool:
    if direction == CostBasisDirection.RECEIVE.value:
        return group_id in ruled_swap_types_by_group
    return event_type in ruled_swap_types_by_group.get(group_id, ())


def _populate_swap_groups(
        read_cursor: DBCursor,
        rules: RuleResolver,
        group_ids: Sequence[str],
        ruled_swap_types_by_group: dict[str, set[HistoryEventType]],
) -> None:
    """Resolve `SWAP` event types from sibling `history_events` for `group_ids`."""
    for chunk, placeholders in get_query_chunks(data=group_ids):
        for (
            sib_id,
            sib_group,
            sib_entry_type_raw,
            sib_type_raw,
            sib_subtype_raw,
            sib_cpt,
        ) in read_cursor.execute(
            'SELECT he.identifier, he.group_identifier, he.entry_type, '
            'he.type, he.subtype, cei.counterparty '
            'FROM history_events AS he '
            'LEFT JOIN chain_events_info AS cei ON cei.identifier = he.identifier '
            f'WHERE he.group_identifier IN ({placeholders})',
            chunk,
        ):
            try:
                sib_entry_type = HistoryBaseEntryType.deserialize_from_db(sib_entry_type_raw)
                sib_type = HistoryEventType.deserialize(sib_type_raw)
                sib_subtype = HistoryEventSubType.deserialize(sib_subtype_raw)
            except ValueError:
                continue
            if sib_entry_type in _RULE_IGNORED_ENTRY_TYPES:
                continue
            sib_rule_info = rules.resolve(
                event_identifier=sib_id,
                event_type=sib_type,
                event_subtype=sib_subtype,
                counterparty=sib_cpt,
            )
            if (
                sib_rule_info is not None and
                sib_rule_info.rule.accounting_treatment == TxAccountingTreatment.SWAP
            ):
                ruled_swap_types_by_group.setdefault(sib_group, set()).add(sib_type)


def _count_open_data_issues(
        read_cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery,
        filters: str,
        bindings: Sequence[Any],
        active_buckets: set[tuple[str, str, str, str]],
        active_bucket_prefixes: set[tuple[str, str, str]],
) -> tuple[int, dict[str, int]]:
    """Count open data issues affecting buckets or events in the filtered query."""
    issue_clauses = ['state IN (?, ?, ?)']
    issue_bindings: list[Any] = [*OPEN_ISSUE_STATES]
    if (
        filter_query.and_op and
        (evaluated_through_ts := evaluated_through_ts_ms(filter_query)) is not None
    ):
        issue_clauses.append('ts_start <= ?')
        issue_bindings.append(evaluated_through_ts)

    open_issues = read_cursor.execute(
        'SELECT kind, location, location_label, protocol, asset, event_identifier '
        f'FROM data_issues WHERE {" AND ".join(issue_clauses)}',
        issue_bindings,
    ).fetchall()
    if len(open_issues) == 0:
        return 0, {}

    issues_by_kind: dict[str, int] = {}
    open_issues_total = 0

    def record_bucket_matches(
            issues: Sequence[tuple[str, str, str, str, str, int | None]],
    ) -> list[tuple[str, str, str, str, str, int | None]]:
        nonlocal open_issues_total
        remaining: list[tuple[str, str, str, str, str, int | None]] = []
        for issue in issues:
            kind, loc, label, proto, asset, _ = issue
            if _matches_active_bucket(
                loc, label, proto, asset, active_buckets, active_bucket_prefixes,
            ):
                issues_by_kind[kind] = issues_by_kind.get(kind, 0) + 1
                open_issues_total += 1
            else:
                remaining.append(issue)
        return remaining

    if not (unmatched := record_bucket_matches(open_issues)):
        return open_issues_total, issues_by_kind

    candidate_event_ids = list({eid for *_, eid in unmatched if eid is not None})
    matched_event_ids: set[int] = set()
    for chunk, placeholders in get_query_chunks(data=candidate_event_ids):
        if filter_query.and_op:
            ev_filters, ev_bindings = filter_query.prepare(
                with_pagination=False,
                with_order=False,
                extra_conditions=[(f'history_events.identifier IN ({placeholders})', list(chunk))],
            )
            query_sql = (
                'SELECT history_events.identifier AS history_events_identifier '
                f'{ALL_EVENTS_DATA_JOIN} {ev_filters}'
            )
        else:
            query_sql = (
                'SELECT history_events_identifier FROM '
                '(SELECT history_events.identifier AS history_events_identifier '
                f'{ALL_EVENTS_DATA_JOIN} {filters}) '
                f'WHERE history_events_identifier IN ({placeholders})'
            )
            ev_bindings = [*bindings, *chunk]
        matched_event_ids.update(row[0] for row in read_cursor.execute(query_sql, ev_bindings))

    still_unmatched: list[tuple[str, str, str, str, str, int | None]] = []
    for issue in unmatched:
        kind, *_, issue_event_id = issue
        if issue_event_id is not None and issue_event_id in matched_event_ids:
            issues_by_kind[kind] = issues_by_kind.get(kind, 0) + 1
            open_issues_total += 1
        else:
            still_unmatched.append(issue)

    if len(still_unmatched) == 0:
        return open_issues_total, issues_by_kind

    # Collect buckets directly from filtered history_events so buckets blocked by a prior-period
    # data issue (which have no event_cost_basis rows in this period) still surface open issues.
    for ev_location, ev_label, ev_counterparty, ev_asset in read_cursor.execute(
        'SELECT DISTINCT '
        "history_events.location, COALESCE(history_events.location_label, ''), "
        "COALESCE(chain_events_info.counterparty, ''), history_events.asset "
        'FROM history_events '
        'LEFT JOIN chain_events_info ON chain_events_info.identifier = history_events.identifier '
        'WHERE history_events.identifier IN '
        '(SELECT history_events.identifier AS history_events_identifier '
        f'{ALL_EVENTS_DATA_JOIN} {filters})',
        bindings,
    ):
        active_buckets.add((ev_location, ev_label, '', ev_asset))
        active_bucket_prefixes.add((ev_location, ev_label, ''))
        if ev_counterparty != '':
            active_buckets.add((ev_location, ev_label, ev_counterparty, ev_asset))
            active_bucket_prefixes.add((ev_location, ev_label, ev_counterparty))

    record_bucket_matches(still_unmatched)
    return open_issues_total, issues_by_kind


def query_pnl_report_summary(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        cursor: DBCursor | None = None,
        *,
        settings: DBSettings | None = None,
        rule_resolver: RuleResolver | None = None,
        rows: Sequence[CostBasisEventRow] | None = None,
        unprocessed_from_ts: TimestampMS | Literal['unset'] | None = _UNSET,
) -> dict[str, Any]:
    """Compute the full history-based PnL report summary in a single read transaction.

    When `cursor` is provided, reuses the caller's read transaction so composite callers
    such as CSV/ZIP export observe a single consistent database snapshot. Optional
    `settings`, `rule_resolver`, `rows`, and `unprocessed_from_ts` let callers that already
    loaded them in the same snapshot avoid duplicate queries.
    All monetary totals are accumulated in Python using `FVal` to preserve exact precision.
    """
    filters, bindings = filter_query.prepare(with_pagination=False, with_order=False)

    totals_acc = _BreakdownAccumulator()
    by_category: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_asset: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_location: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_month: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)

    lots_consumed_count = 0
    taxfree_lots_count = 0
    pnl_events_count = 0
    lot_disposals_count = 0
    acquisitions_and_transfers_count = 0

    rule_accumulators: dict[int, _RuleAccumulator] = {}
    unruled_event_ids: set[int] = set()
    ruled_swap_types_by_group: dict[str, set[HistoryEventType]] = defaultdict(set)
    companion_leg_candidates: list[tuple[int, str, str, HistoryEventType]] = []
    ambiguous_swap_fee_disposals: list[tuple[str, HistoryEventType, int]] = []
    active_buckets: set[tuple[str, str, str, str]] = set()
    active_bucket_prefixes: set[tuple[str, str, str]] = set()
    fiat_cache: dict[str, bool] = {}

    def record_rule(rule_info: RuleInformation, event_id: int, pnl_impact: FVal = ZERO) -> None:
        if (acc := rule_accumulators.get(rule_info.identifier)) is None:
            acc = _RuleAccumulator(rule_info=rule_info)
            rule_accumulators[rule_info.identifier] = acc
        acc.matched_event_ids.add(event_id)
        acc.pnl_impact += pnl_impact

    cursor_ctx = (
        database.conn.read_ctx()
        if cursor is None else contextlib.nullcontext(cursor)
    )
    with cursor_ctx as read_cursor:
        resolved_unprocessed_from_ts = (
            get_unprocessed_from_ts(cursor=read_cursor, database=database)
            if unprocessed_from_ts == _UNSET else unprocessed_from_ts
        )
        resolved_settings = (
            database.get_settings(read_cursor) if settings is None else settings
        )
        profit_currency = resolved_settings.main_currency.serialize()
        method = resolved_settings.cost_basis_method.serialize()
        serialized_settings = {
            key: serialize_db_setting(getattr(resolved_settings, key), key, is_modifiable=False)
            for key in COST_BASIS_SETTINGS
        }
        rules = (
            RuleResolver(database=database, cursor=read_cursor)
            if rule_resolver is None else rule_resolver
        )

        for row in _iter_summary_rows(read_cursor, filters, bindings, rows):
            normalized_label = row.location_label or ''
            normalized_protocol = row.protocol or ''
            active_buckets.add((row.location, normalized_label, normalized_protocol, row.asset))
            active_bucket_prefixes.add((row.location, normalized_label, normalized_protocol))

            rule_info = (
                None if _ignores_accounting_rule(row)
                else rules.resolve(
                    event_identifier=row.event_id,
                    event_type=row.event_type,
                    event_subtype=row.event_subtype,
                    counterparty=row.counterparty,
                )
            )
            if (
                rule_info is not None and
                rule_info.rule.accounting_treatment == TxAccountingTreatment.SWAP
            ):
                ruled_swap_types_by_group[row.group_identifier].add(row.event_type)

            if is_acquisition_or_transfer_row(row.is_taxable):
                acquisitions_and_transfers_count += 1
                transfer_spend = is_internal_transfer_spend(
                    direction=row.direction,
                    is_taxable=row.is_taxable,
                    proceeds=row.proceeds_raw,
                    taxfree_pnl=row.taxfree_pnl_raw,
                )
                is_basis_transfer_spend = (
                    transfer_spend and
                    rule_info is not None and
                    rule_info.rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER
                )
                if is_basis_transfer_spend or (
                    not transfer_spend and (
                        row.direction == CostBasisDirection.SPEND.value or
                        row.basis_source != BasisSource.TRANSFER_IN.value
                    )
                ):
                    if rule_info is not None:
                        record_rule(rule_info, row.event_id)
                    elif not _is_builtin_cost_basis_event(row):
                        if _is_companion_leg_candidate(
                            row=row,
                            include_fees_in_cost_basis=resolved_settings.include_fees_in_cost_basis,
                        ):
                            companion_leg_candidates.append((
                                row.event_id,
                                row.group_identifier,
                                row.direction,
                                row.event_type,
                            ))
                        else:
                            unruled_event_ids.add(row.event_id)
                continue

            pnl_events_count += 1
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
            else:
                row_proceeds = ZERO if row.proceeds_raw is None else FVal(row.proceeds_raw)
                row_basis_removed = (
                    ZERO if row.basis_removed_raw is None else FVal(row.basis_removed_raw)
                )

            rule = None if rule_info is None else rule_info.rule
            if row.direction == CostBasisDirection.SPEND.value and row.is_taxable == 1:
                if isinstance(row.lots_consumed_or_json, list):
                    consumed_lots = row.lots_consumed_or_json
                else:
                    consumed_lots = (
                        json.loads(row.lots_consumed_or_json) if row.lots_consumed_or_json else []
                    )
                event_amount = (
                    row.amount_or_raw
                    if isinstance(row.amount_or_raw, FVal) else FVal(row.amount_or_raw)
                )
                disposal_lots, _ = get_disposal_lots_and_amount(
                    entry_type=row.entry_type,
                    direction=row.direction,
                    is_taxable=row.is_taxable,
                    realized_pnl=row.realized_pnl_raw,
                    taxfree_pnl=row.taxfree_pnl_raw,
                    amount=event_amount,
                    lots_consumed=consumed_lots,
                )
                if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT:
                    row_basis_removed = sum(
                        (
                            FVal(lot['amount_consumed']) * FVal(lot['basis_per_unit'])
                            for lot in disposal_lots
                        ),
                        start=ZERO,
                    )
                lots_consumed_count += len(disposal_lots)
                taxfree_lots_count += sum(
                    1 for lot in disposal_lots if not lot.get('taxable', True)
                )
                if not is_unpriced and row.proceeds_raw is not None:
                    missing_remainder = (
                        ZERO if row.entry_type == HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT
                        else get_missing_lot_remainder(
                            asset_identifier=row.asset,
                            event_amount=event_amount,
                            consumed_lots=disposal_lots,
                            rule=rule,
                            fiat_cache=fiat_cache,
                            counts_cost_basis=True,
                        )
                    )
                    event_disposal_rows = len(disposal_lots) + (
                        1 if missing_remainder > ZERO else 0
                    )
                    if includes_lot_disposals(
                        rule=rule,
                        proceeds=row.proceeds_raw,
                        realized_pnl=row.realized_pnl_raw,
                        taxfree_pnl=row.taxfree_pnl_raw,
                        basis_removed=str(row_basis_removed),
                    ):
                        lot_disposals_count += event_disposal_rows
                    elif (
                        not resolved_settings.include_fees_in_cost_basis and
                        row.event_subtype == HistoryEventSubType.FEE and
                        row.counterparty != CPT_GAS and
                        event_disposal_rows > 0 and
                        row_realized_pnl + row_taxfree_pnl == -row_basis_removed
                    ):
                        ambiguous_swap_fee_disposals.append((
                            row.group_identifier,
                            row.event_type,
                            event_disposal_rows,
                        ))

            category = classify_pnl_event_category(
                direction=row.direction,
                event_type=row.event_type,
                event_subtype=row.event_subtype,
                entry_type=row.entry_type,
                rule=rule,
            )

            month_key = _month_key_utc(row.timestamp_ms)
            for acc in (
                totals_acc,
                by_category[category.value],
                by_asset[row.asset],
                by_location[row.location],
                by_month[month_key],
            ):
                acc.add(
                    event_id=row.event_id,
                    realized_pnl=row_realized_pnl,
                    taxfree_pnl=row_taxfree_pnl,
                    proceeds=row_proceeds,
                    basis_removed=row_basis_removed,
                    is_unpriced=is_unpriced,
                )

            if rule_info is not None:
                record_rule(rule_info, row.event_id, row_realized_pnl + row_taxfree_pnl)

        unresolved_companions = [
            candidate for candidate in companion_leg_candidates
            if not _is_companion_candidate_covered(
                group_id=candidate[1],
                direction=candidate[2],
                event_type=candidate[3],
                ruled_swap_types_by_group=ruled_swap_types_by_group,
            )
        ]
        unresolved_fee_disposals: list[tuple[str, HistoryEventType, int]] = []
        for group_id, event_type, event_disposal_rows in ambiguous_swap_fee_disposals:
            if event_type in ruled_swap_types_by_group.get(group_id, ()):
                lot_disposals_count += event_disposal_rows
            else:
                unresolved_fee_disposals.append((group_id, event_type, event_disposal_rows))

        unresolved_groups = sorted({
            *(group_id for _, group_id, _, _ in unresolved_companions),
            *(group_id for group_id, _, _ in unresolved_fee_disposals),
        })
        if len(unresolved_groups) > 0:
            _populate_swap_groups(
                read_cursor=read_cursor,
                rules=rules,
                group_ids=unresolved_groups,
                ruled_swap_types_by_group=ruled_swap_types_by_group,
            )

        for event_id, group_id, direction, event_type in unresolved_companions:
            if not _is_companion_candidate_covered(
                group_id=group_id,
                direction=direction,
                event_type=event_type,
                ruled_swap_types_by_group=ruled_swap_types_by_group,
            ):
                unruled_event_ids.add(event_id)

        for group_id, event_type, event_disposal_rows in unresolved_fee_disposals:
            if event_type in ruled_swap_types_by_group.get(group_id, ()):
                lot_disposals_count += event_disposal_rows

        open_issues_total, issues_by_kind = _count_open_data_issues(
            read_cursor=read_cursor,
            filter_query=filter_query,
            filters=filters,
            bindings=bindings,
            active_buckets=active_buckets,
            active_bucket_prefixes=active_bucket_prefixes,
        )

    def _category_realized(cat: PnlEventCategory) -> FVal:
        return acc.realized_pnl if (acc := by_category.get(cat.value)) is not None else ZERO

    by_category_rows = [
        by_category[cat.value].serialize(cat.value)
        for cat in CATEGORY_ORDER
        if cat.value in by_category
    ]
    by_asset_rows = [
        acc.serialize(key)
        for key, acc in sorted(
            by_asset.items(),
            key=lambda item: (-abs(item[1].total_pnl), item[0]),
        )
    ]
    by_location_rows = [
        acc.serialize(key)
        for key, acc in sorted(
            by_location.items(),
            key=lambda item: (-abs(item[1].total_pnl), item[0]),
        )
    ]
    by_month_rows = [
        acc.serialize(key)
        for key, acc in sorted(by_month.items(), key=itemgetter(0))
    ]

    best_gainer = min(
        ((key, acc.total_pnl) for key, acc in by_asset.items() if acc.total_pnl > ZERO),
        key=lambda item: (-item[1], item[0]),
        default=None,
    )
    top_gainer = (
        None if best_gainer is None
        else {'asset': best_gainer[0], 'total_pnl': str(best_gainer[1])}
    )
    worst_loss = min(
        ((key, acc.total_pnl) for key, acc in by_asset.items() if acc.total_pnl < ZERO),
        key=itemgetter(1, 0),
        default=None,
    )
    largest_loss = (
        None if worst_loss is None
        else {'asset': worst_loss[0], 'total_pnl': str(worst_loss[1])}
    )

    deductible_fees = (
        fee_acc.total_pnl
        if (fee_acc := by_category.get(PnlEventCategory.FEE.value)) is not None else ZERO
    )

    applied_rules = [
        acc.serialize()
        for acc in sorted(
            rule_accumulators.values(),
            key=lambda item: (-len(item.matched_event_ids), item.rule_info.identifier),
        )
    ]

    summary_rows_count = (
        len(by_category_rows) +
        len(by_asset_rows) +
        len(by_location_rows) +
        len(by_month_rows) +
        (1 if len(totals_acc.events) > 0 else 0)
    )

    return {
        'profit_currency': profit_currency,
        'method': method,
        'totals': {
            'taxable_pnl': str(totals_acc.realized_pnl),
            'taxfree_pnl': str(totals_acc.taxfree_pnl),
            'total_pnl': str(totals_acc.total_pnl),
            'proceeds': str(totals_acc.proceeds),
            'basis_removed': str(totals_acc.basis_removed),
            'disposals_taxable_pnl': str(_category_realized(PnlEventCategory.DISPOSAL)),
            'income_taxable_pnl': str(
                _category_realized(PnlEventCategory.STAKING_REWARD) +
                _category_realized(PnlEventCategory.INCOME),
            ),
            'fees_taxable_pnl': str(_category_realized(PnlEventCategory.FEE)),
            'num_events': len(totals_acc.events),
            'num_unpriced_events': len(totals_acc.unpriced_events),
            'lots_consumed_count': lots_consumed_count,
            'taxfree_lots_count': taxfree_lots_count,
        },
        'insights': {
            'top_gainer': top_gainer,
            'largest_loss': largest_loss,
            'deductible_fees': str(deductible_fees),
        },
        'breakdowns': {
            'by_category': by_category_rows,
            'by_asset': by_asset_rows,
            'by_location': by_location_rows,
            'by_month': by_month_rows,
        },
        'settings': serialized_settings,
        'applied_rules': applied_rules,
        'unruled_events_count': len(unruled_event_ids),
        'health': {
            'stale': resolved_unprocessed_from_ts is not None,
            'unprocessed_from_ts': resolved_unprocessed_from_ts,
            'open_data_issues': {
                'total': open_issues_total,
                'by_kind': dict(sorted(issues_by_kind.items())),
            },
        },
        'export_counts': {
            PnlExportFile.PNL_EVENTS.value: pnl_events_count,
            PnlExportFile.LOT_DISPOSALS.value: lot_disposals_count,
            PnlExportFile.SUMMARY.value: summary_rows_count,
            PnlExportFile.RULES_AND_SETTINGS.value: (
                RULES_AND_SETTINGS_STATIC_ROWS + len(applied_rules)
            ),
            PnlExportFile.ACQUISITIONS_AND_TRANSFERS.value: acquisitions_and_transfers_count,
        },
    }
