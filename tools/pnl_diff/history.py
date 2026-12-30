"""Rebuild and read history-based realized PnL on one disposable copy."""
import json
from collections import defaultdict
from decimal import localcontext
from typing import TYPE_CHECKING, Any

from rotkehlchen.accounting.cost_basis.lots import (
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_REWARD_AMOUNT,
    BasisSource,
    CostBasisDirection,
)
from rotkehlchen.accounting.cost_basis.pnl import (
    RealizedPnlGroupBy,
    get_unprocessed_from_ts,
    query_realized_pnl,
)
from rotkehlchen.accounting.cost_basis.report import (
    iter_cost_basis_event_rows,
    query_pnl_report_open_issue_ids,
)
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import AccountingRulesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tasks.liquidity_pool_profit import (
    lp_profit_processing_due,
    process_liquidity_pool_profits,
)
from rotkehlchen.types import CostBasisMethod, TimestampMS
from tools.pnl_diff.result import Entry, Pnl, Result

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import Timestamp


def _adjustments(database: DBHandler, end: Timestamp) -> set[tuple[str, int, str]]:
    with database.conn.read_ctx() as cursor:
        return set(cursor.execute(
            'SELECT h.group_identifier, h.identifier, h.amount FROM history_events h '
            'JOIN history_events_mappings m ON m.parent_identifier=h.identifier '
            'WHERE m.name=? AND m.value IN (?, ?) AND h.timestamp < ?',
            (
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.PROFIT_ADJUSTMENT.serialize_for_db(),
                HistoryMappingState.LP_PROFIT_ADJUSTMENT.serialize_for_db(),
                (end + 1) * 1000,
            ),
        ))


def _process(
        db: DBHandler,
        result: Result,
        from_ts: TimestampMS | None = None,
) -> TimestampMS | None:
    """Return the checkpoint this pass used, if any."""
    with db.conn.read_ctx() as cursor:
        generate = db.get_settings(cursor).auto_create_profit_events and (
            from_ts is None or lp_profit_processing_due(cursor)
        )
    if generate:
        lp = process_liquidity_pool_profits(db, PriceHistorian(), msg_aggregator=db.msg_aggregator)
        result.details['lp_gaps'] = [(g.group_identifier, g.reason) for g in lp.gaps]
        result.gap('lp_gaps', len(lp.gaps))
        result.gap('unmatched_lp_exits', len(lp.unmatched_exposures))
        if lp.processed_revision is None:
            result.failures.append('Liquidity pool processing did not finish.')
            return None

    # Splitting a withdrawal creates a reward and keeps the stale marker for the
    # scheduler's next pass. Let it settle once on our isolated copy as well.
    for _ in range(2):
        if process_historical_balances(db, db.msg_aggregator, from_ts=from_ts) is not True:
            result.failures.append('Historical balance processing did not finish.')
            return None
        with db.conn.read_ctx() as cursor:
            stale = db.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS)
        if stale is None:
            break
        from_ts = TimestampMS(int(stale))
    used: TimestampMS | None = None

    def record_restore(timestamp: TimestampMS) -> None:
        nonlocal used
        used = timestamp

    if process_cost_basis(
        database=db,
        msg_aggregator=db.msg_aggregator,
        on_checkpoint_restored=record_restore,
    ) is not True:
        result.failures.append('Cost basis processing did not finish.')
    return used


def _replay(db: DBHandler, end: Timestamp, result: Result) -> None:
    """Settle pending work before marking only the final event stale."""
    db.invalidate_outdated_historical_balances()
    db.invalidate_outdated_cost_basis()
    with db.conn.read_ctx() as cursor:
        processed, stale = db.get_static_caches(cursor, (
            DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            DBCacheStatic.STALE_BALANCES_FROM_TS,
        ))
        seeded = (
            processed is None or stale is not None or
            get_unprocessed_from_ts(cursor, db) is not None or
            cursor.execute('SELECT 1 FROM cost_basis_checkpoints LIMIT 1').fetchone() is None
        )

    if seeded:
        _process(db, result)
        if result.failures:
            return

    with db.user_write() as cursor:
        last_event = cursor.execute(
            'SELECT MAX(timestamp) FROM history_events WHERE timestamp < ?',
            ((end + 1) * 1000,),
        ).fetchone()[0]
        from_ts = TimestampMS(last_event or 0)
        mark_stale_from_ts(cursor, from_ts)
        result.details['seeded'] = seeded
        result.details['replay_from_ms'] = from_ts
        result.details['checkpoint_available'] = cursor.execute(
            'SELECT MAX(timestamp) FROM cost_basis_checkpoints WHERE timestamp <= ?', (from_ts,),
        ).fetchone()[0]
    result.details['checkpoint_used'] = _process(db, result, from_ts=from_ts)


def _read_report(
        database: DBHandler,
        filters: HistoryEventFilterQuery,
        result: Result,
) -> dict[str, Any]:
    report = query_realized_pnl(database, filters, group_by=RealizedPnlGroupBy.ASSET)
    result.total = Pnl(FVal(report['total_realized_pnl']), FVal(report['total_taxfree_pnl']))
    result.assets = {
        row['group_key']: Pnl(FVal(row['realized_pnl']), FVal(row['taxfree_pnl']))
        for row in report['breakdown']
    }
    return report


def _reconcile(database: DBHandler, filters: HistoryEventFilterQuery, result: Result) -> None:
    if not (errors := result.reconciliation_errors()):
        return

    # The query and the event export can add identical rows in different orders.
    # Recheck the sums of the stored decimals with extra precision, without changing
    # the published amounts or introducing any tolerance into the actual comparison.
    with localcontext() as context:
        context.prec *= 3
        precise = Result(entries=result.entries)
        _read_report(database, filters, precise)
        if precise.reconciliation_errors():
            result.failures.extend(errors)
        else:
            result.details['reconciled_at_precision'] = context.prec


def _unpriced_receipts(cursor: DBCursor) -> tuple[dict[str, int], set[str]]:
    """Find unpriced lots for in-period disposals.

    A matched transfer can carry a purchase dated after the sale. Only the disposal
    is bounded by the report dates, and its consumed lot IDs select the receipts.
    """
    receipts: dict[str, int] = {}
    shared_ids = set()
    # Unary + keeps the asset check but prevents SQLite from scanning every receipt
    # of that asset for each issue. The event ID narrows the lookup to the relevant rows.
    for created, event_id, raw_metadata in cursor.execute(
        'SELECT b.lot_created_id, b.event_identifier, b.lots_consumed_json FROM data_issues i '
        'JOIN event_cost_basis b ON b.event_identifier=i.event_identifier '
        'AND +b.asset=i.asset WHERE i.kind=? AND i.state IN (?, ?, ?) '
        'AND b.direction=? AND b.basis_source=? AND b.lot_created_id IS NOT NULL',
        (
            IssueKind.MISSING_PRICE.value, *OPEN_ISSUE_STATES,
            CostBasisDirection.RECEIVE.value, BasisSource.ZERO_COST.value,
        ),
    ):
        # ETH2 and The Graph retain the principal's lot IDs and create the reward under
        # the withdrawal ID. Uncovered principal can share that ID and the zero price.
        if raw_metadata and ETH2_REWARD_AMOUNT in (metadata := json.loads(raw_metadata)):
            lot_id = str(event_id)
            if lot_id in metadata.get(ETH2_PRINCIPAL_LOT_IDS, ()):
                shared_ids.add(lot_id)
        else:
            lot_id = created
        receipts[lot_id] = event_id
    return receipts, shared_ids


def run_history(
        database: DBHandler,
        start: Timestamp,
        end: Timestamp,
        result: Result,
        replay: bool = False,
) -> None:
    # Keep the effective settings for review even if a rule prevents any PnL row.
    result.details['profile_rules'] = [{
        'id': info.identifier,
        'kind': f'{info.event_key[0].serialize()}/{info.event_key[1].serialize()}',
        'counterparty': info.event_key[2],
        'event_ids': info.event_ids,
        'taxable': info.rule.taxable,
        'linked_setting': info.links.get('taxable'),
        'accounting_treatment': (
            treatment.serialize() if (treatment := info.rule.accounting_treatment) else None
        ),
        'count_cost_basis_pnl': info.rule.count_cost_basis_pnl,
        'count_entire_amount_spend': info.rule.count_entire_amount_spend,
        'links': info.links,
    } for info in DBAccountingRules(database).query_rules(
        AccountingRulesFilterQuery.make(),
    )[0] if not info.is_event_specific or info.event_ids]
    before = _adjustments(database, end)
    if replay:
        _replay(database, end, result)
    else:
        with database.user_write() as cursor:
            database.wipe_cost_basis(cursor)
        _process(database, result)

    after = _adjustments(database, end)
    result.details['changed_profit_groups'] = sorted({row[0] for row in before ^ after})
    filters = HistoryEventFilterQuery.make(
        from_ts=start,
        to_ts=end,
        exclude_ignored_assets=True,
        exclude_ignored_actions=True,
        exclude_untracked_withdrawals=True,
    )
    report = _read_report(database, filters, result)
    if report['stale']:
        result.failures.append('Realized PnL is stale.')
    result.gap('unpriced_events', report['num_unpriced_events'])
    result.gap('unruled_events', report['num_unruled_events'])
    readiness = report['report_readiness']
    result.details['readiness'] = readiness
    result.gap('open_issues', readiness['open_issues_count'])
    with database.conn.read_ctx() as cursor:
        if database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is not None:
            result.failures.append('Historical balances are stale.')
        method = CostBasisMethod.deserialize(report['method'])
        issue_scope = 'ts_start <= ?'
        issue_params = [*OPEN_ISSUE_STATES, readiness['evaluated_through_ts']]
        if method == CostBasisMethod.UK:
            # A matched acquisition after the report cutoff may be missing its price.
            issue_scope += ' OR id IN (SELECT value FROM json_each(?))'
            issue_params.append(json.dumps(list(query_pnl_report_open_issue_ids(
                database, filters, cursor,
            ))))
        issues = list(cursor.execute(
            'SELECT kind, ts_start, asset, event_identifier FROM data_issues '
            f'WHERE state IN (?, ?, ?) AND ({issue_scope}) ORDER BY ts_start, id',
            issue_params,
        ))
        result.details['issues'] = issues
        result.details['issues_before_period'] = sum(row[1] < start * 1000 for row in issues)
        result.gap('stopped_balances', cursor.execute(
            'SELECT COUNT(*) FROM bucket_processing_stops WHERE event_timestamp <= ?',
            (readiness['evaluated_through_ts'],),
        ).fetchone()[0])
        # A transfer retains the original lot ID even if the acquisition predates the report.
        # A pooled basis cannot be attributed to individual inventory lots.
        trace_lots = not method.uses_average_cost and method != CostBasisMethod.FRANCE
        missing_receipts, shared_ids = _unpriced_receipts(cursor) if trace_lots else ({}, set())
        ambiguous: dict[tuple[int, str, int], None] = {}
        provisional: defaultdict[tuple[int, str, int], FVal] = defaultdict(FVal)
        for event in iter_cost_basis_event_rows(cursor, filters):
            if event.direction != CostBasisDirection.SPEND.value and not (
                event.direction == CostBasisDirection.RECEIVE.value and event.is_taxable
            ):
                continue
            if (
                missing_receipts and event.is_taxable and event.realized_pnl is not None and
                event.counts_cost_basis is not False
            ):
                for lot in event.lots_consumed:
                    if (
                        not lot.get('moved') and
                        isinstance(lot_id := lot.get('lot_id'), str) and
                        (source := missing_receipts.get(lot_id)) is not None
                    ):
                        key = (event.event_identifier, event.asset_id, source)
                        if lot_id in shared_ids:
                            ambiguous[key] = None
                        else:
                            provisional[key] += FVal(lot['amount_consumed'])
            result.entries.append(Entry(
                asset=event.asset_id,
                location=event.location,
                group=event.group_identifier,
                timestamp_ms=event.timestamp_ms,
                event_id=event.event_identifier,
                kind=f'{event.event_type.serialize()}/{event.event_subtype.serialize()}',
                counterparty=event.counterparty,
                amount=str(event.amount),
                pnl=None if event.realized_pnl is None else Pnl(
                    FVal(event.realized_pnl), FVal(event.taxfree_pnl or '0'),
                ),
            ))
    if trace_lots:
        result.details['provisional_disposals'] = [
            (*key, str(amount)) for key, amount in provisional.items()
        ]
        result.gap('provisional_disposals', len({key[0] for key in provisional}))
        if ambiguous:
            result.details['ambiguous_provisional_disposals'] = list(ambiguous)
            result.gap('ambiguous_provisional_disposals', len({key[0] for key in ambiguous}))
    _reconcile(database, filters, result)
