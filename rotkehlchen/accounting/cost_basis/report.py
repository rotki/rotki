"""History-based PnL report summary queries and shared classification/rule helpers."""
import contextlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.accounting.cost_basis.lots import BasisSource, CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import get_unprocessed_from_ts
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.db.accounting_rules import DBAccountingRules, RuleInformation
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import ALL_EVENTS_DATA_JOIN, AccountingRulesFilterQuery
from rotkehlchen.db.settings import serialize_db_setting
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueState
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery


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

OPEN_DATA_ISSUE_STATES: Final[tuple[str, ...]] = (
    IssueState.OPEN.value,
    IssueState.AUTO_REMEDIATING.value,
    IssueState.UNRESOLVED.value,
)

# 5 metadata rows + 8 COST_BASIS_SETTINGS rows + 4 data_health rows
RULES_AND_SETTINGS_STATIC_ROWS: Final = 5 + len(COST_BASIS_SETTINGS) + 4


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
                for event_id in rule_info.event_ids:
                    self._by_event[event_id] = rule_info

    def resolve(
            self,
            event_identifier: int,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
    ) -> RuleInformation | None:
        """Return the matching RuleInformation for an event, or None if unruled."""
        if (rule_info := self._by_event.get(event_identifier)) is not None:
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


def get_missing_lot_remainder(
        asset_identifier: str,
        event_amount: FVal,
        consumed_lots: Sequence[Mapping[str, Any]],
        rule: BaseEventSettings | None,
        *,
        fiat_cache: dict[str, bool] | None = None,
) -> FVal:
    """Return the uncovered disposal amount needing a `missing_lot` row, or ZERO.

    Fiat spends never track lots, and spends whose rule has `count_cost_basis_pnl=False`
    do not emit missing-lot disposal rows.
    """
    if rule is not None and not rule.count_cost_basis_pnl:
        return ZERO
    if _is_fiat_asset(asset_identifier, {} if fiat_cache is None else fiat_cache):
        return ZERO

    consumed_sum = sum(
        (FVal(lot['amount_consumed']) for lot in consumed_lots),
        start=ZERO,
    )
    remainder = event_amount - consumed_sum
    return max(ZERO, remainder)


def includes_lot_disposals(
        rule: BaseEventSettings | None,
        proceeds: str | None,
        realized_pnl: str | None,
        taxfree_pnl: str | None,
        basis_removed: str | None,
) -> bool:
    """Whether a priced taxable spend row belongs in `lot_disposals.csv`.

    Expense-only spends whose rule has `count_cost_basis_pnl=False` realize no cost-basis
    gain/loss (just like fiat fees) and are excluded unless swap-fee pricing overrode them
    to realize `-basis_removed`.
    """
    if rule is None or rule.count_cost_basis_pnl:
        return True
    if proceeds is None or realized_pnl is None:
        return False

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


def query_pnl_report_summary(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        cursor: DBCursor | None = None,
) -> dict[str, Any]:
    """Compute the full history-based PnL report summary in a single read transaction.

    When `cursor` is provided, reuses the caller's read transaction so composite callers
    such as CSV/ZIP export observe a single consistent database snapshot.
    All monetary totals are accumulated in Python using `FVal` to preserve exact precision.
    """
    filters, bindings = filter_query.prepare(with_pagination=False, with_order=False)

    by_category: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_asset: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_location: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)
    by_month: dict[str, _BreakdownAccumulator] = defaultdict(_BreakdownAccumulator)

    total_taxable_pnl = ZERO
    total_taxfree_pnl = ZERO
    total_proceeds = ZERO
    total_basis_removed = ZERO
    disposals_taxable_pnl = ZERO
    income_taxable_pnl = ZERO
    fees_taxable_pnl = ZERO

    realized_event_ids: set[int] = set()
    unpriced_event_ids: set[int] = set()
    lots_consumed_count = 0
    taxfree_lots_count = 0

    pnl_events_count = 0
    lot_disposals_count = 0
    acquisitions_and_transfers_count = 0

    rule_accumulators: dict[int, _RuleAccumulator] = {}
    unruled_event_ids: set[int] = set()
    active_buckets: set[tuple[str, str, str, str]] = set()
    active_bucket_prefixes: set[tuple[str, str, str]] = set()
    fiat_cache: dict[str, bool] = {}

    cursor_ctx = (
        database.conn.read_ctx()
        if cursor is None else contextlib.nullcontext(cursor)
    )
    with cursor_ctx as read_cursor:
        stale_from_ts, last_processing_ts = database.get_static_caches(
            cursor=read_cursor,
            names=(
                DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
            ),
        )
        unprocessed_from_ts = get_unprocessed_from_ts(cursor=read_cursor, database=database)
        settings = database.get_settings(read_cursor)
        profit_currency = settings.main_currency.serialize()
        method = settings.cost_basis_method.serialize()
        serialized_settings = {
            key: serialize_db_setting(getattr(settings, key), key, is_modifiable=False)
            for key in COST_BASIS_SETTINGS
        }
        rules = RuleResolver(database=database, cursor=read_cursor)

        for (
            event_id,
            location,
            location_label,
            protocol,
            asset,
            timestamp_ms,
            direction,
            basis_source,
            lots_consumed_json,
            proceeds_raw,
            realized_pnl_raw,
            taxfree_pnl_raw,
            basis_removed_raw,
            is_taxable,
            raw_entry_type,
            raw_event_type,
            raw_event_subtype,
            raw_event_amount,
            counterparty,
        ) in read_cursor.execute(
            'SELECT '
            'cost_basis.event_identifier, cost_basis.location, cost_basis.location_label, '
            'cost_basis.protocol, cost_basis.asset, cost_basis.timestamp, cost_basis.direction, '
            'cost_basis.basis_source, cost_basis.lots_consumed_json, cost_basis.proceeds, '
            'cost_basis.realized_pnl, cost_basis.taxfree_pnl, cost_basis.basis_removed, '
            'cost_basis.is_taxable, history_events.entry_type, history_events.type, '
            'history_events.subtype, history_events.amount, chain_events_info.counterparty '
            'FROM event_cost_basis AS cost_basis '
            'JOIN history_events ON history_events.identifier = cost_basis.event_identifier '
            'LEFT JOIN chain_events_info ON chain_events_info.identifier = history_events.identifier '  # noqa: E501
            'WHERE cost_basis.event_identifier IN '
            '(SELECT history_events.identifier AS history_events_identifier '
            f'{ALL_EVENTS_DATA_JOIN} {filters})',
            bindings,
        ):
            normalized_label = location_label or ''
            normalized_protocol = protocol or ''
            active_buckets.add((location, normalized_label, normalized_protocol, asset))
            active_bucket_prefixes.add((location, normalized_label, normalized_protocol))

            event_type = HistoryEventType.deserialize(raw_event_type)
            event_subtype = HistoryEventSubType.deserialize(raw_event_subtype)
            entry_type = HistoryBaseEntryType.deserialize_from_db(raw_entry_type)
            rule_info = rules.resolve(
                event_identifier=event_id,
                event_type=event_type,
                event_subtype=event_subtype,
                counterparty=counterparty,
            )

            transfer_spend = is_internal_transfer_spend(
                direction=direction,
                is_taxable=is_taxable,
                proceeds=proceeds_raw,
                taxfree_pnl=taxfree_pnl_raw,
            )
            is_nontaxable_receive = (
                direction == CostBasisDirection.RECEIVE.value and is_taxable == 0
            )
            if transfer_spend or is_nontaxable_receive:
                acquisitions_and_transfers_count += 1
                is_basis_transfer_spend = (
                    transfer_spend and
                    rule_info is not None and
                    rule_info.rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER
                )
                is_transfer_row = transfer_spend or basis_source == BasisSource.TRANSFER_IN.value
                if is_basis_transfer_spend:
                    assert rule_info is not None
                    acc = rule_accumulators.get(rule_info.identifier)
                    if acc is None:
                        acc = _RuleAccumulator(rule_info=rule_info)
                        rule_accumulators[rule_info.identifier] = acc
                    acc.matched_event_ids.add(event_id)
                elif not is_transfer_row:
                    if rule_info is not None:
                        acc = rule_accumulators.get(rule_info.identifier)
                        if acc is None:
                            acc = _RuleAccumulator(rule_info=rule_info)
                            rule_accumulators[rule_info.identifier] = acc
                        acc.matched_event_ids.add(event_id)
                    else:
                        unruled_event_ids.add(event_id)
                continue

            pnl_events_count += 1
            realized_event_ids.add(event_id)
            is_unpriced = realized_pnl_raw is None
            if is_unpriced:
                unpriced_event_ids.add(event_id)
                row_realized_pnl = ZERO
                row_taxfree_pnl = ZERO
            else:
                row_realized_pnl = FVal(realized_pnl_raw)
                row_taxfree_pnl = (
                    ZERO if taxfree_pnl_raw is None else FVal(taxfree_pnl_raw)
                )

            if direction == CostBasisDirection.RECEIVE.value:
                row_proceeds = ZERO if is_unpriced else row_realized_pnl
                row_basis_removed = ZERO
            else:
                row_proceeds = ZERO if proceeds_raw is None else FVal(proceeds_raw)
                row_basis_removed = (
                    ZERO if basis_removed_raw is None else FVal(basis_removed_raw)
                )

            if direction == CostBasisDirection.SPEND.value and is_taxable == 1:
                consumed_lots = json.loads(lots_consumed_json) if lots_consumed_json else []
                lots_consumed_count += len(consumed_lots)
                taxfree_lots_count += sum(
                    1 for lot in consumed_lots if not lot.get('taxable', True)
                )
                if not is_unpriced and includes_lot_disposals(
                    rule=None if rule_info is None else rule_info.rule,
                    proceeds=proceeds_raw,
                    realized_pnl=realized_pnl_raw,
                    taxfree_pnl=taxfree_pnl_raw,
                    basis_removed=basis_removed_raw,
                ):
                    lot_disposals_count += len(consumed_lots)
                    missing_remainder = get_missing_lot_remainder(
                        asset_identifier=asset,
                        event_amount=FVal(raw_event_amount),
                        consumed_lots=consumed_lots,
                        rule=None if rule_info is None else rule_info.rule,
                        fiat_cache=fiat_cache,
                    )
                    if missing_remainder > ZERO:
                        lot_disposals_count += 1

            category = classify_pnl_event_category(
                direction=direction,
                event_type=event_type,
                event_subtype=event_subtype,
                entry_type=entry_type,
                rule=None if rule_info is None else rule_info.rule,
            )

            total_taxable_pnl += row_realized_pnl
            total_taxfree_pnl += row_taxfree_pnl
            total_proceeds += row_proceeds
            total_basis_removed += row_basis_removed
            if category == PnlEventCategory.DISPOSAL:
                disposals_taxable_pnl += row_realized_pnl
            elif category in (PnlEventCategory.STAKING_REWARD, PnlEventCategory.INCOME):
                income_taxable_pnl += row_realized_pnl
            else:
                fees_taxable_pnl += row_realized_pnl

            month_key = _month_key_utc(timestamp_ms)
            for container, key in (
                (by_category, category.value),
                (by_asset, asset),
                (by_location, location),
                (by_month, month_key),
            ):
                container[key].add(
                    event_id=event_id,
                    realized_pnl=row_realized_pnl,
                    taxfree_pnl=row_taxfree_pnl,
                    proceeds=row_proceeds,
                    basis_removed=row_basis_removed,
                    is_unpriced=is_unpriced,
                )

            if rule_info is not None:
                acc = rule_accumulators.get(rule_info.identifier)
                if acc is None:
                    acc = _RuleAccumulator(rule_info=rule_info)
                    rule_accumulators[rule_info.identifier] = acc
                acc.matched_event_ids.add(event_id)
                acc.pnl_impact += row_realized_pnl + row_taxfree_pnl
            elif is_taxable == 0:
                unruled_event_ids.add(event_id)

        # Also collect buckets directly from filtered history_events so buckets blocked by a
        # prior-period data issue (which have no event_cost_basis rows in this period) still
        # surface their open issues.
        filtered_wallet_buckets: set[tuple[str, str, str]] = set()
        filtered_wallet_prefixes: set[tuple[str, str]] = set()
        filtered_protocol_buckets: set[tuple[str, str, str, str]] = set()
        filtered_protocol_prefixes: set[tuple[str, str, str]] = set()
        for ev_location, ev_label, ev_counterparty, ev_asset in read_cursor.execute(
            'SELECT DISTINCT '
            "history_events.location, COALESCE(history_events.location_label, ''), "
            "COALESCE(chain_events_info.counterparty, ''), history_events.asset "
            f'{ALL_EVENTS_DATA_JOIN} {filters}',
            bindings,
        ):
            filtered_wallet_buckets.add((ev_location, ev_label, ev_asset))
            filtered_wallet_prefixes.add((ev_location, ev_label))
            if ev_counterparty != '':
                filtered_protocol_buckets.add((ev_location, ev_label, ev_counterparty, ev_asset))
                filtered_protocol_prefixes.add((ev_location, ev_label, ev_counterparty))

        issues_by_kind: dict[str, int] = {}
        open_issues_total = 0
        for (
            kind,
            issue_location,
            issue_label,
            issue_protocol,
            issue_asset,
            matches_filtered_event,
        ) in read_cursor.execute(
            'SELECT data_issues.kind, data_issues.location, data_issues.location_label, '
            'data_issues.protocol, data_issues.asset, '
            'CASE WHEN data_issues.event_identifier IS NOT NULL '
            'AND data_issues.event_identifier IN '
            '(SELECT history_events.identifier AS history_events_identifier '
            f'{ALL_EVENTS_DATA_JOIN} {filters}) '
            'THEN 1 ELSE 0 END '
            'FROM data_issues WHERE data_issues.state IN (?, ?, ?)',
            (*bindings, *OPEN_DATA_ISSUE_STATES),
        ):
            matches_bucket = (
                bool(matches_filtered_event) or
                (issue_location, issue_label, issue_protocol, issue_asset) in active_buckets or
                (
                    issue_asset == '' and
                    (issue_location, issue_label, issue_protocol) in active_bucket_prefixes
                ) or
                (
                    issue_protocol == '' and (
                        (issue_location, issue_label, issue_asset) in filtered_wallet_buckets or
                        (
                            issue_asset == '' and
                            (issue_location, issue_label) in filtered_wallet_prefixes
                        )
                    )
                ) or
                (
                    issue_protocol != '' and (
                        (
                            issue_location,
                            issue_label,
                            issue_protocol,
                            issue_asset,
                        ) in filtered_protocol_buckets or
                        (
                            issue_asset == '' and
                            (
                                issue_location,
                                issue_label,
                                issue_protocol,
                            ) in filtered_protocol_prefixes
                        )
                    )
                )
            )
            if matches_bucket:
                issues_by_kind[kind] = issues_by_kind.get(kind, 0) + 1
                open_issues_total += 1

    # Remove any event_id that matched a rule on another row
    ruled_event_ids = {
        eid for acc in rule_accumulators.values() for eid in acc.matched_event_ids
    }
    unruled_event_ids -= ruled_event_ids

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

    top_gainer: dict[str, str] | None = None
    top_gainer_pnl = ZERO
    largest_loss: dict[str, str] | None = None
    largest_loss_pnl = ZERO
    for asset_key, asset_acc in sorted(by_asset.items(), key=itemgetter(0)):
        asset_total = asset_acc.total_pnl
        if asset_total > top_gainer_pnl:
            top_gainer_pnl = asset_total
            top_gainer = {'asset': asset_key, 'total_pnl': str(asset_total)}
        if asset_total < largest_loss_pnl:
            largest_loss_pnl = asset_total
            largest_loss = {'asset': asset_key, 'total_pnl': str(asset_total)}

    deductible_fees = (
        by_category[PnlEventCategory.FEE.value].total_pnl
        if PnlEventCategory.FEE.value in by_category else ZERO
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
        (1 if len(realized_event_ids) > 0 else 0)
    )

    return {
        'profit_currency': profit_currency,
        'method': method,
        'totals': {
            'taxable_pnl': str(total_taxable_pnl),
            'taxfree_pnl': str(total_taxfree_pnl),
            'total_pnl': str(total_taxable_pnl + total_taxfree_pnl),
            'proceeds': str(total_proceeds),
            'basis_removed': str(total_basis_removed),
            'disposals_taxable_pnl': str(disposals_taxable_pnl),
            'income_taxable_pnl': str(income_taxable_pnl),
            'fees_taxable_pnl': str(fees_taxable_pnl),
            'num_events': len(realized_event_ids),
            'num_unpriced_events': len(unpriced_event_ids),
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
            'stale': stale_from_ts is not None or last_processing_ts is None,
            'unprocessed_from_ts': unprocessed_from_ts,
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
