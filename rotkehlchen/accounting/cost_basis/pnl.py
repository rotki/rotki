"""Reads of the cost basis that is materialized on history events."""
import copy
import json
from dataclasses import replace
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.accounting.cost_basis.canada import SUPERFICIAL_LOSS, earliest_affected_sale
from rotkehlchen.accounting.cost_basis.disposals import HoldingPeriod
from rotkehlchen.accounting.cost_basis.france import GROSS_PROCEEDS, PORTFOLIO_VALUE
from rotkehlchen.accounting.cost_basis.lots import (
    COUNTS_COST_BASIS,
    POSITION_DISPOSAL_AMOUNT,
    SWAP_OUT_EVENT_ID,
    BasisSource,
    CostBasisDirection,
)
from rotkehlchen.accounting.cost_basis.matched_transfers import get_collections_stale_from_ts
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.accounting.cost_basis.uk import uk_replay_start
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import CPT_HARVEST_FINANCE
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_KFEE
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.filtering import (
    ALL_EVENTS_DATA_JOIN,
    DBAssetFilter,
    DBExcludedLocationsFilter,
    DBLocationFilter,
    DBMultiStringFilter,
    DBNestedFilter,
)
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.exchanges.margin import MARGIN_GROUP_PREFIX
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import (
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.types import CostBasisMethod, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from rotkehlchen.db.accounting_rules import RuleInformation
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import DBFilter, HistoryBaseEntryFilterQuery

BUILTIN_RULE_FREE_ENTRY_TYPES: Final = frozenset((
    HistoryBaseEntryType.ASSET_MOVEMENT_EVENT,
    HistoryBaseEntryType.ETH_BLOCK_EVENT,
    HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
    HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
))
BUILTIN_RULE_FREE_EVENT_TYPES: Final = frozenset((
    HistoryEventType.TRANSFER,
    HistoryEventType.EXCHANGE_TRANSFER,
))


def is_builtin_cost_basis_event(
        entry_type: HistoryBaseEntryType,
        event_type: HistoryEventType,
        asset_id: str,
        group_identifier: str,
) -> bool:
    """Whether an event without a matching rule is handled by built-in cost-basis mechanics."""
    return (
        entry_type in BUILTIN_RULE_FREE_ENTRY_TYPES or
        event_type in BUILTIN_RULE_FREE_EVENT_TYPES or
        (event_type == HistoryEventType.MARGIN and group_identifier.startswith(MARGIN_GROUP_PREFIX)) or  # noqa: E501
        asset_id == A_KFEE.identifier
    )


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


def resolve_cost_basis_row_rule(
        rules: CostBasisRules,
        *,
        event_identifier: int,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        counterparty: str | None,
        basis_source: str | None,
        position_disposal_amount: FVal | None = None,
) -> RuleInformation | None:
    """Resolve the rule used to price this row, including inferred staking rewards."""
    if (
        counterparty in (CPT_THEGRAPH, CPT_HARVEST_FINANCE) and
        basis_source in (BasisSource.PRICE_ORACLE.value, BasisSource.ZERO_COST.value) and (
            (event_type, event_subtype) == (
                HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
            ) or (
                counterparty == CPT_THEGRAPH and
                event_type == HistoryEventType.INFORMATIONAL and
                event_subtype == HistoryEventSubType.NONE
            )
        )
    ):
        event_type, event_subtype = HistoryEventType.RECEIVE, HistoryEventSubType.REWARD

    rule_info = rules.resolve_info(
        event_identifier=event_identifier,
        event_type=event_type,
        event_subtype=event_subtype,
        counterparty=counterparty,
    )
    if (
        position_disposal_amount is not None and
        event_subtype != HistoryEventSubType.PAYBACK_DEBT and
        (rule_info is None or rule_info.rule.accounting_treatment is None)
    ):
        return rules.resolve_info(
            event_identifier=None,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            counterparty=counterparty,
        ) or rule_info
    return rule_info


def evaluated_through_ts_ms(filter_query: HistoryBaseEntryFilterQuery) -> int | None:
    """Return the inclusive last millisecond covered by `filter_query`, or None if unbounded.

    For second-precision `to_ts` scaled to milliseconds (`scaling_factor = 1000`), this returns
    `to_ts * 1000 + 999` — matching `with_pnl_timestamp_bounds`'s half-open `< (to_ts + 1) * 1000`
    predicate so sub-second events and issues inside the ending second are included while the
    first millisecond of the next second is excluded.
    """
    ts_filter = filter_query.timestamp_filter
    if ts_filter.to_ts is None:
        return None
    if ts_filter.scaling_factor is not None:
        return ((ts_filter.to_ts + 1) * ts_filter.scaling_factor).to_int(exact=False) - 1
    return int(ts_filter.to_ts)


def with_pnl_timestamp_bounds(
        filter_query: HistoryBaseEntryFilterQuery,
) -> HistoryBaseEntryFilterQuery:
    """Return a shallow copy of `filter_query` whose second-precision `to_ts` includes the
    entire ending second (`< (to_ts + 1) * scaling_factor`).

    Scoped to PnL queries so historical balance reads and other `DBTimestampFilter` callers keep
    their existing `<= to_ts * scaling_factor` boundary.
    """
    ts_filter = filter_query.timestamp_filter
    if (
        ts_filter.to_ts is None or
        ts_filter.scaling_factor is None or
        ts_filter.inclusive_end_second
    ):
        return filter_query

    pnl_ts_filter = replace(ts_filter, inclusive_end_second=True)
    pnl_query = copy.copy(filter_query)
    pnl_query.timestamp_filter = pnl_ts_filter
    pnl_query.filters = [
        pnl_ts_filter if f is ts_filter else f
        for f in filter_query.filters
    ]
    return pnl_query


def _open_issue_scope_clauses(
        filter_query: HistoryBaseEntryFilterQuery,
) -> tuple[list[str], list[Any]]:
    """Extract asset, location, and location_label scope predicates applicable to `data_issues`."""
    if not filter_query.and_op:
        return [], []

    clauses: list[str] = []
    bindings: list[Any] = []
    for db_filter in filter_query.filters:
        target: DBFilter | None = None
        if (
            (isinstance(db_filter, DBAssetFilter) and db_filter.asset_key == 'asset') or
            isinstance(db_filter, DBLocationFilter | DBExcludedLocationsFilter) or
            (
                isinstance(db_filter, DBMultiStringFilter) and
                db_filter.column in {'asset', 'location_label'}
            )
        ):
            target = db_filter
        elif isinstance(db_filter, DBNestedFilter) and not db_filter.and_op:
            # Chain-specific queries wrap location_labels as `(location_label IN ... OR
            # address IN ...)`; `data_issues` only has `location_label`.
            target = next(
                (
                    sub for sub in db_filter.filters
                    if isinstance(sub, DBMultiStringFilter) and sub.column == 'location_label'
                ),
                None,
            )

        if target is not None:
            sub_clauses, sub_bindings = target.prepare()
            clauses.extend(sub_clauses)
            bindings.extend(sub_bindings)

    return clauses, bindings


def _query_open_issues_by_kind(
        cursor: DBCursor,
        filter_query: HistoryBaseEntryFilterQuery | None,
        evaluated_through_ts: int | None,
        dependency_db: DBHandler | None = None,
) -> dict[str, int]:
    """Count unresolved issues through the report end, optionally by asset and location."""
    open_state_placeholders = ', '.join('?' * len(OPEN_ISSUE_STATES))
    clauses = [f'state IN ({open_state_placeholders})']
    bindings: list[Any] = [*OPEN_ISSUE_STATES]
    if evaluated_through_ts is not None:
        clauses.append('ts_start <= ?')
        bindings.append(evaluated_through_ts)
    scope_clauses, scope_bindings = (
        _open_issue_scope_clauses(filter_query) if filter_query is not None else ([], [])
    )
    clauses.extend(scope_clauses)
    bindings.extend(scope_bindings)
    where = ' AND '.join(clauses)
    if (
        filter_query is not None and dependency_db is not None and
        (scope_clauses or evaluated_through_ts is not None) and
        cursor.execute(
            'SELECT 1 FROM data_issues WHERE state IN (?, ?, ?) LIMIT 1', tuple(OPEN_ISSUE_STATES),
        ).fetchone() is not None
    ):
        # A purchase outside the selected period or wallet can set a sale's basis.
        # Count each issue once, including those also matching the ordinary filters.
        from rotkehlchen.accounting.cost_basis.report import query_pnl_report_open_issue_ids

        if ids := query_pnl_report_open_issue_ids(dependency_db, filter_query, cursor):
            where = f'({where}) OR id IN (SELECT value FROM json_each(?))'
            bindings.append(json.dumps(list(ids)))
    query = f'SELECT kind, COUNT(*) FROM data_issues WHERE {where} GROUP BY kind ORDER BY kind'
    return {
        kind: count
        for kind, count in cursor.execute(query, bindings)
        if count > 0
    }


def _count_unruled_events(
        cursor: DBCursor,
        database: DBHandler,
        filters: str,
        bindings: list[Any],
        unprocessed_from_ts: TimestampMS | None,
) -> int:
    """Count processed, distinct non-taxable events without a rule or built-in treatment.

    A transaction may contain several unrelated actions. Only the paired receipts and
    fees carry a swap's outgoing event ID, even if a filter hides the outgoing leg.
    """
    rules = CostBasisRules(database=database, cursor=cursor)
    unruled: set[int] = set()
    for (
        event_id, group_id, event_type_raw, event_subtype_raw, entry_type_raw, counterparty,
        asset, direction, basis_source, proceeds, taxfree_pnl, position_amount,
    ) in cursor.execute(
        'SELECT cost_basis.event_identifier, he.group_identifier, he.type, he.subtype, '
        'he.entry_type, cei.counterparty, cost_basis.asset, cost_basis.direction, '
        'cost_basis.basis_source, cost_basis.proceeds, cost_basis.taxfree_pnl, '
        f"json_extract(cost_basis.lots_consumed_json, '$[0].{POSITION_DISPOSAL_AMOUNT}') "
        'FROM event_cost_basis AS cost_basis '
        'JOIN history_events AS he ON he.identifier = cost_basis.event_identifier '
        'LEFT JOIN chain_events_info AS cei ON cei.identifier = he.identifier '
        'WHERE cost_basis.is_taxable = 0 AND cost_basis.basis_source IS NOT ? '
        'AND (? IS NULL OR cost_basis.timestamp < ?) '
        'AND json_extract(cost_basis.lots_consumed_json, CASE cost_basis.direction '
        f"WHEN ? THEN '$.{SWAP_OUT_EVENT_ID}' ELSE '$[0].{SWAP_OUT_EVENT_ID}' END) IS NULL "
        'AND cost_basis.event_identifier IN '
        '(SELECT history_events.identifier AS history_events_identifier '
        f'{ALL_EVENTS_DATA_JOIN} {filters})',
        (
            BasisSource.TRANSFER_IN.value, unprocessed_from_ts, unprocessed_from_ts,
            CostBasisDirection.RECEIVE.value, *bindings,
        ),
    ):
        if event_id in unruled or is_internal_transfer_spend(direction, 0, proceeds, taxfree_pnl):
            continue

        try:
            event_type = HistoryEventType.deserialize(event_type_raw)
            event_subtype = HistoryEventSubType.deserialize(event_subtype_raw)
        except ValueError:
            continue
        if not is_builtin_cost_basis_event(
            HistoryBaseEntryType.deserialize_from_db(entry_type_raw), event_type, asset, group_id,
        ) and resolve_cost_basis_row_rule(
            rules,
            event_identifier=event_id,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=counterparty,
            basis_source=basis_source,
            position_disposal_amount=None if position_amount is None else FVal(position_amount),
        ) is None:
            unruled.add(event_id)

    return len(unruled)


class RealizedPnlGroupBy(StrEnum):
    """What the realized PnL can be broken down by.

    The first four are parts of the bucket that the spend was made from. The rest are the
    period of the spend in UTC, using ISO 8601 weeks.
    """
    ASSET = auto()
    LOCATION = auto()
    LOCATION_LABEL = auto()
    PROTOCOL = auto()
    DAY = auto()
    WEEK = auto()
    MONTH = auto()
    YEAR = auto()


GROUP_KEY_SQL: Final = {
    RealizedPnlGroupBy.ASSET: 'cost_basis.asset',
    RealizedPnlGroupBy.LOCATION: 'cost_basis.location',
    RealizedPnlGroupBy.LOCATION_LABEL: 'cost_basis.location_label',
    RealizedPnlGroupBy.PROTOCOL: 'cost_basis.protocol',
    RealizedPnlGroupBy.DAY: "strftime('%Y-%m-%d', cost_basis.timestamp / 1000, 'unixepoch')",
    RealizedPnlGroupBy.WEEK: "strftime('%G-W%V', cost_basis.timestamp / 1000, 'unixepoch')",
    RealizedPnlGroupBy.MONTH: "strftime('%Y-%m', cost_basis.timestamp / 1000, 'unixepoch')",
    RealizedPnlGroupBy.YEAR: "strftime('%Y', cost_basis.timestamp / 1000, 'unixepoch')",
}


def query_realized_pnl(
        database: DBHandler,
        filter_query: HistoryBaseEntryFilterQuery,
        group_by: RealizedPnlGroupBy | None,
) -> dict[str, Any]:
    """Sum what the history events matching the filter realized, optionally by group.

    Nothing is computed here other than the sums, which are taken over the rows that the cost
    basis pass wrote. So the result is only as fresh as that pass, which is what `stale` says,
    and it is in the profit currency and cost basis method that the pass ran with.

    The amounts are summed here and not in SQLite, where they would be summed as floats.
    `report_readiness.evaluated_through_ts` reports the inclusive last millisecond evaluated
    (i.e. `to_ts * 1000 + 999` when bounded by a second-precision `to_ts`, or `None` if unbounded).
    """
    pnl_filter_query = with_pnl_timestamp_bounds(filter_query)
    filters, bindings = pnl_filter_query.prepare(with_pagination=False, with_order=False)
    evaluated_through_ts = evaluated_through_ts_ms(pnl_filter_query)
    groups: dict[str | None, tuple[FVal, FVal, FVal, set[int], set[int]]] = {}
    all_unpriced_events: set[int] = set()
    with database.conn.read_snapshot_ctx() as cursor:
        unprocessed_from_ts = get_unprocessed_from_ts(cursor=cursor, database=database)
        is_stale = unprocessed_from_ts is not None
        method = database.get_settings(cursor).cost_basis_method
        portfolio = method == CostBasisMethod.FRANCE
        for (
            group_key, realized_pnl, taxfree_pnl, basis_removed, event_identifier, taxable,
        ) in cursor.execute(
            f'SELECT {"NULL" if group_by is None else GROUP_KEY_SQL[group_by]}, '
            'cost_basis.realized_pnl, cost_basis.taxfree_pnl, cost_basis.basis_removed, '
            'cost_basis.event_identifier, cost_basis.is_taxable '
            'FROM event_cost_basis AS cost_basis '
            'WHERE (cost_basis.direction = ? '
            'OR (cost_basis.direction = ? AND cost_basis.is_taxable = 1)) '
            'AND cost_basis.event_identifier IN '
            '(SELECT history_events.identifier AS history_events_identifier '
            f'{ALL_EVENTS_DATA_JOIN} {filters})',
            (CostBasisDirection.SPEND.value, CostBasisDirection.RECEIVE.value, *bindings),
        ):
            pnl, taxfree, basis, events, unpriced_events = groups.get(
                group_key,
                (ZERO, ZERO, ZERO, set(), set()),
            )
            events.add(event_identifier)
            # Moving inventory between accounts or assets does not withdraw French capital.
            if basis_removed is not None and (taxable or not portfolio):
                basis += FVal(basis_removed)
            if realized_pnl is None:
                unpriced_events.add(event_identifier)
                all_unpriced_events.add(event_identifier)
            else:
                pnl += FVal(realized_pnl)
                if taxfree_pnl is not None:
                    taxfree += FVal(taxfree_pnl)
            groups[group_key] = (
                pnl,
                taxfree,
                basis,
                events,
                unpriced_events,
            )

        # A price or inventory gap on any asset or account can affect a French sale.
        open_issues_by_kind = _query_open_issues_by_kind(
            cursor=cursor,
            filter_query=None if portfolio else filter_query,
            evaluated_through_ts=evaluated_through_ts,
            dependency_db=database if method in (
                CostBasisMethod.CANADA, CostBasisMethod.UK,
            ) else None,
        )
        # An asset filter on a sale can exclude the missing price of an acquisition
        # carried through a conversion. Preserve readiness for unrelated dismissed issues.
        unresolved_basis = len(open_issues_by_kind) == 0 and any(
            cursor.execute(
                'SELECT 1 FROM event_cost_basis c, json_each(c.lots_consumed_json) lot '
                f'WHERE c.event_identifier IN ({placeholders}) AND c.direction=? '
                "AND json_extract(lot.value, '$.basis_source')=? LIMIT 1",
                (*chunk, CostBasisDirection.SPEND.value, BasisSource.UNPRICED.value),
            ).fetchone() is not None
            for chunk, placeholders in get_query_chunks(data=list(all_unpriced_events))
        )
        num_unruled_events = _count_unruled_events(
            cursor=cursor,
            database=database,
            filters=filters,
            bindings=bindings,
            unprocessed_from_ts=unprocessed_from_ts,
        )

    open_issues_count = sum(open_issues_by_kind.values())
    num_unpriced_events = len(all_unpriced_events)
    return {
        'total_realized_pnl': str(sum((pnl for pnl, _, _, _, _ in groups.values()), start=ZERO)),
        'total_taxfree_pnl': str(sum((taxfree for _, taxfree, _, _, _ in groups.values()), start=ZERO)),  # noqa: E501
        'num_unpriced_events': num_unpriced_events,
        'num_unruled_events': num_unruled_events,
        'breakdown': [{
            'group_key': group_key,
            'realized_pnl': str(pnl),
            'taxfree_pnl': str(taxfree),
            'basis_removed': str(basis),
            'num_events': len(events),
            'num_unpriced_events': len(unpriced_events),
        } for group_key, (pnl, taxfree, basis, events, unpriced_events) in sorted(
            groups.items(),
            key=lambda item: item[0] or '',
        )],
        'stale': is_stale,
        'method': method.serialize(),
        'report_readiness': {
            'ready': not is_stale and open_issues_count == 0 and not unresolved_basis,
            'stale': is_stale,
            'open_issues_count': open_issues_count,
            'open_issues_by_kind': open_issues_by_kind,
            'num_unpriced_events': num_unpriced_events,
            'num_unruled_events': num_unruled_events,
            'evaluated_through_ts': evaluated_through_ts,
        },
    }


def get_unprocessed_from_ts(
        cursor: DBCursor,
        database: DBHandler,
        collections_revision: str | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
        *,
        include_lookback: bool = True,
) -> TimestampMS | None:
    """The timestamp from which events still need cost basis processing, or None if none do.

    Includes the progress of an unfinished pass while nothing has changed since it started, as
    well as any matched-transfer invalidation caused by GlobalDB asset collection changes.
    """
    (
        stale_from_ts,
        last_processing_ts,
        modification_ts,
        pass_processed_ts,
        pass_modification_ts,
    ) = database.get_static_caches(
        cursor=cursor,
        names=(
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
            DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
            DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
            DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS,
        ),
    )
    unprocessed_from_ts = (
        0 if last_processing_ts is None
        else None if stale_from_ts is None
        else int(stale_from_ts)
    )
    resume_ts = (
        int(pass_processed_ts)
        if pass_processed_ts is not None and pass_modification_ts == (modification_ts or '0')
        else None
    )
    if unprocessed_from_ts is not None and resume_ts is not None:
        unprocessed_from_ts = max(unprocessed_from_ts, resume_ts)

    if unprocessed_from_ts != 0 and (collections_stale_from_ts := get_collections_stale_from_ts(
        cursor=cursor,
        database=database,
        collections_revision=collections_revision,
        single_exchange_labels=single_exchange_labels,
    )) is not None:
        unprocessed_from_ts = (
            int(collections_stale_from_ts)
            if unprocessed_from_ts is None
            else min(unprocessed_from_ts, int(collections_stale_from_ts))
        )

    if (
        include_lookback and unprocessed_from_ts and
        cursor.execute(
            "SELECT 1 FROM settings WHERE name='cost_basis_method' AND value=?",
            (CostBasisMethod.UK.serialize(),),
        ).fetchone()
    ):
        return uk_replay_start(unprocessed_from_ts)
    if unprocessed_from_ts and unprocessed_from_ts != resume_ts:
        return earliest_affected_sale(cursor, unprocessed_from_ts)
    return None if unprocessed_from_ts is None else TimestampMS(unprocessed_from_ts)


def load_lot_acquisitions(
        cursor: DBCursor,
        lot_ids: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Batch-load acquisition metadata from `history_events` for numeric `lot_id`s."""
    numeric_ids = list({
        int(lot_id) for lot_id in lot_ids if lot_id.isascii() and lot_id.isdigit()
    })
    acquisitions: dict[str, dict[str, Any]] = {}
    for chunk, placeholders in get_query_chunks(data=numeric_ids):
        for identifier, group_identifier, location, location_label, timestamp in cursor.execute(
            'SELECT identifier, group_identifier, location, location_label, timestamp '
            f'FROM history_events WHERE identifier IN ({placeholders})',
            chunk,
        ):
            acquisitions[str(identifier)] = {
                'identifier': identifier,
                'group_identifier': group_identifier,
                'location': location,
                'location_label': location_label,
                'timestamp': timestamp,
            }
    return acquisitions


def parse_receive_metadata(raw_json: str | None) -> dict[str, Any]:
    if raw_json and isinstance(metadata := json.loads(raw_json), dict):
        return metadata
    return {}


def query_events_cost_basis(
        database: DBHandler,
        event_identifiers: list[int],
) -> dict[str, Any]:
    """Return what the cost basis pass materialized for each of the given history events.

    An event has one entry per bucket and direction it affected, so a transfer between two
    accounts has two, and events that do not affect any lots have none and are left out. Events
    at or after the stale marker are waiting to be calculated, so their identifiers are returned
    in `stale` instead of their entries. That excludes the events a pass that has not finished
    already wrote the rows of, as long as nothing changed since it started.

    Each lot a spend consumed comes with the history event that acquired it, if that event
    still exists. That is the original acquisition also for lots that have since moved between
    accounts. A lot named after a transfer is what arrived with no known history.
    """
    entries: dict[str, list[dict[str, Any]]] = {}
    lots: list[dict[str, Any]] = []
    stale: list[int] = []
    with database.conn.read_snapshot_ctx() as cursor:
        settings = database.get_settings(cursor).for_cost_basis()
        method = settings.cost_basis_method.serialize()
        period = HoldingPeriod.from_settings(settings)
        unprocessed_from_ts = get_unprocessed_from_ts(cursor=cursor, database=database)
        for chunk, placeholders in get_query_chunks(data=event_identifiers):
            if unprocessed_from_ts is not None:
                stale.extend(
                    identifier for (identifier,) in cursor.execute(
                        'SELECT identifier FROM history_events '
                        f'WHERE identifier IN ({placeholders}) AND timestamp >= ? '
                        'ORDER BY identifier',
                        (*chunk, unprocessed_from_ts),
                    )
                )
                if unprocessed_from_ts <= 0:
                    continue

            timestamp_filter = '' if unprocessed_from_ts is None else ' AND timestamp < ?'
            bindings = chunk if unprocessed_from_ts is None else [*chunk, unprocessed_from_ts]
            for row in cursor.execute(
                'SELECT event_identifier, direction, location, location_label, protocol, asset, '
                'method, lot_created_id, basis_per_unit, basis_source, lots_consumed_json, '
                'proceeds, realized_pnl, taxfree_pnl, basis_removed, post_spend_basis_remaining, '
                'timestamp, is_taxable '
                f'FROM event_cost_basis WHERE event_identifier IN ({placeholders})'
                f'{timestamp_filter} ORDER BY timestamp, sequence_index, id',
                bindings,
            ):
                entry: dict[str, Any] = {
                    'direction': row[1],
                    'location': row[2],
                    'location_label': row[3],
                    'protocol': row[4],
                    'asset': row[5],
                    'method': row[6],
                }
                if row[1] == CostBasisDirection.RECEIVE.value:
                    entry |= {
                        'lot_ids': row[7].split(',') if row[7] else [],
                        'basis_per_unit': row[8],
                        'basis_source': row[9],
                    }
                    if row[10] and SUPERFICIAL_LOSS in row[10]:
                        entry[SUPERFICIAL_LOSS] = json.loads(row[10])[SUPERFICIAL_LOSS]
                    if (
                        settings.cost_basis_method == CostBasisMethod.FRANCE and
                        row[9] != BasisSource.TRANSFER_IN.value
                    ):
                        metadata = parse_receive_metadata(row[10])
                        if 'pool_basis' in metadata or row[9] == BasisSource.ZERO_COST.value:
                            entry['portfolio_cost_added'] = metadata.get('pool_basis')
                else:
                    raw_lots = json.loads(row[10])
                    if raw_lots and GROSS_PROCEEDS in raw_lots[0]:
                        entry[GROSS_PROCEEDS] = raw_lots[0][GROSS_PROCEEDS]
                        entry[PORTFOLIO_VALUE] = raw_lots[0].get(PORTFOLIO_VALUE)
                    if raw_lots and (loss := raw_lots[0].get(SUPERFICIAL_LOSS)) is not None:
                        entry[SUPERFICIAL_LOSS] = loss
                    classify = (
                        period is not None and row[17] and row[11] is not None and
                        row[12] is not None and len(raw_lots) > 0 and
                        raw_lots[0].get(COUNTS_COST_BASIS, True)
                    )
                    entry |= {
                        'lots': (consumed_lots := [{
                            'lot_id': lot['lot_id'],
                            'acquired_at': lot['acquired_at'],
                            'amount': lot['amount_consumed'],
                            'basis_per_unit': lot['basis_per_unit'],
                            'taxable': lot['taxable'],
                            'acquisition': None,
                            **({'holding_period': period.classify(lot, row[16]).value}
                               if period and classify and not lot.get('moved') else {}),
                        } for lot in raw_lots if 'lot_id' in lot]),
                        # A gift has a value for the spending report but no sale proceeds.
                        'proceeds': None if not row[17] and GROSS_PROCEEDS in entry else row[11],
                        'realized_pnl': row[12],
                        'taxfree_pnl': row[13],
                        'basis_removed': row[14],
                        'basis_remaining': row[15],
                    }
                    lots.extend(consumed_lots)

                entries.setdefault(str(row[0]), []).append(entry)

        acquisitions = load_lot_acquisitions(
            cursor=cursor,
            lot_ids=(lot['lot_id'] for lot in lots if isinstance(lot.get('lot_id'), str)),
        )

    for lot in lots:
        lot['acquisition'] = acquisitions.get(lot['lot_id'])

    return {
        'entries': entries,
        'stale': stale,
        'method': method,
    }
