from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.constants.assets import A_STETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.cost_basis_context import (
    get_missing_cost_basis_contexts_for_issues,
)
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.unit.test_historical_balances import _add_test_evm_transactions
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    assert_preloaded_parity,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    CostBasisMethod,
    EventMetricKey,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_ms_to_sec

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.mark.accounting_update
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('flagged', [False, True])
def test_rebased_wallet_sale(
        database: DBHandler,
        method: CostBasisMethod,
        flagged: bool,
) -> None:
    """Compare the balance reconciliation, lot coverage and filtered sale result."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    receive = make_evm_event(Timestamp(1), HistoryEventType.RECEIVE, '4', asset=A_STETH)
    spend = make_evm_event(Timestamp(2), HistoryEventType.SPEND, '5', asset=A_STETH)
    with database.user_write() as cursor:
        _add_test_evm_transactions(
            database, cursor,
            [(receive.tx_ref, Timestamp(1), 10), (spend.tx_ref, Timestamp(2), 20)],
        )
        events = DBHistoryEvents(database)
        events.add_history_event(write_cursor=cursor, event=receive)
        spend_id = events.add_history_event(write_cursor=cursor, event=spend)
    chains = MagicMock()
    lookup = chains.get_evm_manager.return_value.node_inquirer.get_historical_token_balance
    lookup.return_value = FVal(0)
    with patch.object(
        GlobalDBHandler, 'get_asset_ids_with_flag',
        return_value=frozenset({A_STETH.identifier} if flagged else ()),
    ):
        assert process_historical_balances(
            database, database.msg_aggregator, chains_aggregator=chains,
        )
        run_cost_basis(
            database,
            price_map={(A_STETH, Timestamp(1)): 10, (A_STETH, Timestamp(2)): 12},
            method=method,
        )
    with database.conn.read_ctx() as cursor:
        metrics = dict(cursor.execute(
            'SELECT metric_key,metric_value FROM event_metrics WHERE event_identifier=?',
            (spend_id,),
        ))
        row = cursor.execute(
            'SELECT basis_removed,proceeds,realized_pnl FROM event_cost_basis '
            "WHERE event_identifier=? AND direction='spend'",
            (spend_id,),
        ).fetchone()
    filters = HistoryEventFilterQuery.make(from_ts=Timestamp(2))
    report = query_pnl_report_summary(database, filters)
    assert_preloaded_parity(database, filters, report)
    active = [
        issue for issue in DataIssuesManager(database).list_issues() if issue.state == 'open'
    ]
    kinds = {issue.kind for issue in active}
    assert report['health']['open_data_issues']['total'] == (1 if flagged else 2)
    if flagged:
        lookup.assert_called_once()
        assert metrics == {
            EventMetricKey.BALANCE.serialize(): '0',
            EventMetricKey.REBASE_YIELD.serialize(): '1',
        }
        assert IssueKind.NEGATIVE_BALANCE not in kinds
    else:
        lookup.assert_not_called()
        assert IssueKind.NEGATIVE_BALANCE in kinds
    issue, = [issue for issue in active if issue.kind == IssueKind.MISSING_COST_BASIS]
    assert issue.payload['covered_amount'] == '4'
    assert issue.payload['uncovered_amount'] == '1'
    assert row == ('40', '60', '20')
    with database.conn.read_ctx() as cursor:
        context = get_missing_cost_basis_contexts_for_issues(cursor, [issue])[issue.id]
    if flagged:
        assert context.get('rebase_reconciliation') == {
            'event_identifier': spend_id,
            'timestamp': 2000,
            'adjustment': '1',
            'uncovered_amount': '1',
            'unexplained_amount': '0',
            'shortfalls_count': 1,
        }
    else:
        assert 'rebase_reconciliation' not in context


@pytest.mark.accounting_update
@pytest.mark.parametrize(('credit', 'balance', 'adjustment', 'gap'), [
    ('2', '0', '1', '2'),
    ('4', '0', '-1', '3'),
    ('1', '5', '7', '0'),
    ('1', None, None, None),
])
def test_shared_rebase_adjustment(
        database: DBHandler,
        credit: str,
        balance: str | None,
        adjustment: str | None,
        gap: str | None,
) -> None:
    """A later receipt closes the timestamp. Never attribute its adjustment to each spend."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    entries = [
        make_evm_event(Timestamp(1), HistoryEventType.RECEIVE, '4', asset=A_STETH),
        make_evm_event(
            Timestamp(2), HistoryEventType.SPEND, '5', asset=A_STETH, tx_ref=(tx := make_evm_tx_hash()),  # noqa: E501
        ),
        make_evm_event(
            Timestamp(2), HistoryEventType.SPEND, '2', sequence_index=1, asset=A_STETH, tx_ref=tx,
        ),
        make_evm_event(
            Timestamp(2), HistoryEventType.RECEIVE, credit, sequence_index=2, asset=A_STETH, tx_ref=tx,  # noqa: E501
        ),
    ]
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        _add_test_evm_transactions(database, cursor, [
            (entry.tx_ref, ts_ms_to_sec(entry.timestamp), 10 if idx == 0 else 20)
            for idx, entry in enumerate(entries[:2])
        ])
        for entry in entries:
            entry.identifier = db.add_history_event(cursor, entry)

    chains = MagicMock()
    inquirer = chains.get_evm_manager.return_value.node_inquirer
    inquirer.get_historical_token_balance.return_value = FVal(balance) if balance else None
    inquirer.has_archive_node.return_value = False
    with patch.object(
        GlobalDBHandler, 'get_asset_ids_with_flag', return_value=frozenset({A_STETH.identifier}),
    ):
        assert process_historical_balances(
            database, database.msg_aggregator, chains_aggregator=chains,
        )
        run_cost_basis(
            database, price_map={(A_STETH, Timestamp(1)): 10, (A_STETH, Timestamp(2)): 12},
        )

    inquirer.get_historical_token_balance.assert_called_once()
    issues = [
        issue for issue in DataIssuesManager(database).list_issues()
        if issue.kind == IssueKind.MISSING_COST_BASIS
    ]
    assert len(issues) == 2
    with database.conn.read_ctx() as cursor:
        for issue in issues:  # Fetch one issue at a time to simulate pagination.
            ctx = get_missing_cost_basis_contexts_for_issues(cursor, [issue])[issue.id]
            if balance is None:
                assert 'rebase_reconciliation' not in ctx
            else:
                assert ctx.get('rebase_reconciliation') == {
                    'event_identifier': entries[-1].identifier, 'timestamp': 2000,
                    'adjustment': adjustment, 'uncovered_amount': '3',
                    'unexplained_amount': gap, 'shortfalls_count': 2,
                }
        assert cursor.execute(
            "SELECT count(*) FROM event_cost_basis WHERE direction='receive'",
        ).fetchone()[0] == 2  # No materialized rebase income or additional lots.

    # Editing the receipt invalidates the historical measurement before either replay runs.
    entries[-1].amount += FVal(1)
    with database.user_write() as cursor:
        db.edit_history_event(cursor, entries[-1], mapping_state=None)
        assert all(
            'rebase_reconciliation' not in ctx
            for ctx in get_missing_cost_basis_contexts_for_issues(cursor, issues).values()
        )


@pytest.mark.accounting_update
def test_rebase_transfer_and_checkpoint(database: DBHandler) -> None:
    """Compare two distinct checkpoints and invalidate both by correcting the source receipt."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    entries = [
        make_evm_event(Timestamp(1), HistoryEventType.RECEIVE, '4', asset=A_STETH),
        make_evm_event(Timestamp(2), HistoryEventType.SPEND, '5', asset=A_STETH),
        make_evm_event(
            Timestamp(3), HistoryEventType.TRANSFER, '2', asset=A_STETH, address=TEST_ADDR2,
        ),
        make_evm_event(
            Timestamp(4), HistoryEventType.SPEND, '2', asset=A_STETH, location_label=TEST_ADDR2,
        ),
    ]
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        database.add_blockchain_accounts(cursor, [
            BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=addr)
            for addr in (TEST_ADDR1, TEST_ADDR2)
        ])
        _add_test_evm_transactions(database, cursor, [
            (entry.tx_ref, ts_ms_to_sec(entry.timestamp), idx)
            for idx, entry in enumerate(entries, start=10)
        ])
        for entry in entries[:2]:
            entry.identifier = db.add_history_event(cursor, entry)

    chains = MagicMock()
    lookup = chains.get_evm_manager.return_value.node_inquirer.get_historical_token_balance
    lookup.return_value = FVal(0)
    restored: list[TimestampMS] = []

    def replay(from_ts: TimestampMS | None = None) -> None:
        with (
            patch.object(
                GlobalDBHandler, 'get_asset_ids_with_flag',
                return_value=frozenset({A_STETH.identifier}),
            ),
            patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        ):
            historian.return_value.query_historical_price.return_value = Price(FVal(10))
            assert process_historical_balances(
                database, database.msg_aggregator, from_ts=from_ts, chains_aggregator=chains,
            )
            assert process_cost_basis(
                database, database.msg_aggregator, on_checkpoint_restored=restored.append,
            )

    def measurements() -> dict[int, str]:
        issues = DataIssuesManager(database).list_issues()
        with database.conn.read_ctx() as cursor:
            return {
                metric['event_identifier']: metric['adjustment']
                for ctx in get_missing_cost_basis_contexts_for_issues(cursor, issues).values()
                if (metric := ctx.get('rebase_reconciliation')) is not None
            }

    replay()
    assert measurements() == {entries[1].identifier: '1'}
    with database.user_write() as cursor:
        for entry in entries[2:]:
            entry.identifier = db.add_history_event(cursor, entry)

    replay(from_ts=entries[2].timestamp)
    assert restored == [2001]  # resume immediately after the first shortfall
    assert measurements() == {entries[1].identifier: '1', entries[2].identifier: '2'}
    assert lookup.call_count == 2

    with database.user_write() as cursor:
        cursor.execute('DELETE FROM cost_basis_checkpoints')
        mark_stale_from_ts(cursor, 0)
    replay()
    assert measurements() == {entries[1].identifier: '1', entries[2].identifier: '2'}
    entries[0].amount = FVal(7)
    with database.user_write() as cursor:
        db.edit_history_event(cursor, entries[0], mapping_state=None)
    assert measurements() == {}
    replay()
    assert measurements() == {}
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM event_metrics WHERE metric_key=?',
            (EventMetricKey.REBASE_YIELD.serialize(),),
        ).fetchone() is None
        assert cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE event_identifier=?',
            (entries[-1].identifier,),
        ).fetchone() == ('20',)


@pytest.mark.accounting_update
@pytest.mark.parametrize('missing_parent', [True, False])
def test_rebase_measurement_covers_all_shortfalls(
        database: DBHandler,
        missing_parent: bool,
) -> None:
    """A later spend at the same timestamp may have no block to verify its balance."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    entries = [
        make_evm_event(
            Timestamp(1), HistoryEventType.SPEND, '1', asset=A_STETH,
            sequence_index=0 if missing_parent else 7,
        ),
        make_evm_event(Timestamp(1), HistoryEventType.SPEND, '2', asset=A_STETH),
        make_evm_event(Timestamp(2), HistoryEventType.RECEIVE, '3', asset=A_STETH),
    ]
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        _add_test_evm_transactions(database, cursor, [
            (entry.tx_ref, ts_ms_to_sec(entry.timestamp), idx)
            for idx, entry in enumerate(entries, start=10) if not missing_parent or idx != 11
        ])
        for entry in entries:
            entry.identifier = db.add_history_event(cursor, entry)

    chains = MagicMock()
    lookup = chains.get_evm_manager.return_value.node_inquirer.get_historical_token_balance
    lookup.return_value = FVal(0)
    with patch.object(
        GlobalDBHandler, 'get_asset_ids_with_flag', return_value=frozenset({A_STETH.identifier}),
    ):
        assert process_historical_balances(
            database, database.msg_aggregator, chains_aggregator=chains,
        )
        run_cost_basis(
            database, price_map={(A_STETH, Timestamp(1)): 10, (A_STETH, Timestamp(2)): 12},
        )

    # The next timestamp can clear a stop. Its balance cannot complete the earlier check.
    assert [call.kwargs['block_number'] for call in lookup.call_args_list] == (
        [10, 12] if missing_parent else [11]
    )
    issues = [
        issue for issue in DataIssuesManager(database).list_issues()
        if issue.kind == IssueKind.MISSING_COST_BASIS
    ]
    assert len(issues) == 2
    with database.conn.read_ctx() as cursor:
        for issue in issues:
            context = get_missing_cost_basis_contexts_for_issues(cursor, [issue])[issue.id]
            if missing_parent:
                assert 'rebase_reconciliation' not in context
            else:
                # The earlier block has the higher raw sequence index.
                assert context.get('rebase_reconciliation') == {
                    'event_identifier': entries[1].identifier, 'timestamp': 1000,
                    'adjustment': '3', 'uncovered_amount': '3', 'unexplained_amount': '0',
                    'shortfalls_count': 2,
                }
