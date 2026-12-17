from dataclasses import replace
from threading import Event
from time import sleep
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, Mock, patch

import pytest
from freezegun import freeze_time

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.concurrency import TaskCancelledError, checkpoint
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    HistoryMappingState,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.remediation.base import (
    RemediationOutcome,
    RemediationWorkerStuckError,
)
from rotkehlchen.history.data_issues.remediation.plans import (
    PlanKind,
    apply_plan,
    preview_redecode,
    verify_plan,
)
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.data_issues import (
    RedecodeCustomizedTransactionsStrategy,
    preview_transaction,
    retry_unmatched_exchange_transfer_issue,
    run_data_issue_remediation,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.fixtures.messages import MockedWsMessage, MockRotkiNotifier
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.tests.utils.messages import consume_errors
from rotkehlchen.types import (
    ChainID,
    ChecksumAddress,
    EvmTransaction,
    EVMTxHash,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from unittest.mock import _patch

    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.optimism.decoding.decoder import OptimismTransactionDecoder
    from rotkehlchen.concurrency import Task
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tasks.manager import TaskManager

pytestmark = [
    pytest.mark.accounting_update,
    pytest.mark.parametrize('use_clean_caching_directory', [True]),
]


def _make_event(
        tx_hash: EVMTxHash,
        amount: str,
        timestamp: int = 1_000,
        event_type: HistoryEventType = HistoryEventType.SPEND,
        location_label: str = TEST_ADDR1,
        address: ChecksumAddress | None = None,
        sequence_index: int = 0,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=tx_hash,
        sequence_index=sequence_index,
        timestamp=TimestampMS(timestamp),
        location=LOCATION_ETHEREUM,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(amount),
        location_label=location_label,
        address=address,
        notes='saved customized event',
    )


def _make_transaction(tx_hash: EVMTxHash, timestamp: int = 1) -> EvmTransaction:
    return EvmTransaction(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(timestamp),
        block_number=1,
        from_address=TEST_ADDR1,
        to_address=TEST_ADDR2,
        value=0,
        gas=21_000,
        gas_price=0,
        gas_used=0,
        input_data=b'',
        nonce=0,
    )


def _add_negative_balance_issue(
        database: DBHandler,
        customized: bool,
) -> tuple[int, EVMTxHash]:
    tx_hash = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[_make_transaction(tx_hash)],
            relevant_address=TEST_ADDR1,
        )
        event_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_make_event(tx_hash=tx_hash, amount='2'),
            mapping_values=(
                {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                if customized else None
            ),
        )
    assert event_id is not None
    issue_id = DataIssuesManager(database).write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
        payload={
            'event_identifier': event_id,
            'in_memory_negative_amount': '-1',
            'derived_balance_before_event': '1',
        },
        ts_start=1_000,
        ts_end=1_000,
    )
    return issue_id, tx_hash


def _get_saved_event_rows(database: DBHandler) -> tuple[list[tuple], list[tuple], list[tuple]]:
    with database.conn.read_ctx() as cursor:
        return (
            cursor.execute('SELECT * FROM history_events ORDER BY identifier').fetchall(),
            cursor.execute('SELECT * FROM chain_events_info ORDER BY identifier').fetchall(),
            cursor.execute(
                'SELECT * FROM history_events_mappings ORDER BY parent_identifier, name',
            ).fetchall(),
        )


def _wait_for_background_task(tasks: list[Task] | None) -> None:
    assert tasks is not None
    assert len(tasks) == 1
    task = tasks[0]
    task.join(timeout=10)
    assert task.dead, f'{task.task_name} did not finish'
    task.get()


def _spy_on_state_updates() -> _patch[MagicMock]:
    """Record the issue state writes of a run while still performing them."""
    return patch.object(
        DataIssuesManager,
        'update_state',
        autospec=True,
        side_effect=DataIssuesManager.update_state,
    )


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_remediation_sends_phase_websocket_updates(database: DBHandler) -> None:
    run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    notifier = cast('MockRotkiNotifier', database.msg_aggregator.rotki_notifier)
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'running',
        },
    )
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'completed',
        },
    )


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_remediation_sends_completed_websocket_update_on_failure(database: DBHandler) -> None:
    with (
        patch.object(
            DataIssuesManager,
            'list_issues',
            side_effect=RuntimeError('boom'),
        ),
        pytest.raises(RuntimeError),
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    notifier = cast('MockRotkiNotifier', database.msg_aggregator.rotki_notifier)
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'running',
        },
    )
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'completed',
        },
    )


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_stuck_worker_ends_run_and_sends_completed(database: DBHandler) -> None:
    """A worker ignoring cancellation must end the scheduled run, not keep it alive."""
    issue_id, _tx_hash = _add_negative_balance_issue(database=database, customized=True)
    release = Event()
    try:
        with (
            patch(
                'rotkehlchen.history.data_issues.remediation.base.CANCELLATION_GRACE_PERIOD',
                0.05,
            ),
            patch(
                'rotkehlchen.tasks.data_issues.RedecodeCustomizedTransactionsStrategy.timeout',
                0.2,
            ),
            patch(
                'rotkehlchen.tasks.data_issues.RedecodeCustomizedTransactionsStrategy.attempt',
                side_effect=lambda issue: release.wait(10),
            ),
            pytest.raises(RemediationWorkerStuckError, match='redecode_customized_transactions'),
        ):
            run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
    finally:
        release.set()

    notifier = cast('MockRotkiNotifier', database.msg_aggregator.rotki_notifier)
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'running',
        },
    )
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'completed',
        },
    )
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert issue.auto_remediation_attempts == []
    with database.conn.read_ctx() as cursor:  # recorded, so the scheduler does not rerun it
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
        ) is not None


@pytest.mark.parametrize('state', [IssueState.RESOLVED, IssueState.DISMISSED])
def test_remediation_skips_final_issues(database: DBHandler, state: IssueState) -> None:
    manager = DataIssuesManager(database)
    issue_id, _ = _add_negative_balance_issue(database=database, customized=True)
    if state == IssueState.RESOLVED:
        manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
        manager.update_state(issue_id, IssueState.RESOLVED)
    else:
        manager.dismiss(issue_id)

    run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    issue = manager.get_issue(issue_id)
    assert issue.state == state
    assert issue.auto_remediation_attempts == []


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('default_mock_price_value', [ONE])  # for the cost basis pass
@pytest.mark.usefixtures('ethereum_transaction_decoder', 'price_historian')
@pytest.mark.parametrize(('decoded_spend', 'missing_receipt', 'expected_result'), [
    (5, False, 'redecoding_would_change_balance'),
    (11, False, 'redecoding_would_not_change_balance'),
    (5, True, 'redecoding_would_change_balance'),
])
@freeze_time('2026-09-07 12:00:00')
def test_negative_balance_customized_spend_is_compared_with_real_decoder(
        database: DBHandler,
        task_manager: TaskManager,
        decoded_spend: int,
        missing_receipt: bool,
        expected_result: str,
) -> None:
    """Schedule balance processing and real previews, preserving events across attempts."""
    receive_tx_hash, spend_tx_hash = make_evm_tx_hash(), make_evm_tx_hash()
    spend_transaction = EvmTransaction(
        tx_hash=spend_tx_hash,
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(2),
        block_number=1,
        from_address=TEST_ADDR1,
        to_address=TEST_ADDR2,
        value=decoded_spend * 10**18,
        gas=21_000,
        gas_price=0,
        gas_used=0,
        input_data=b'',
        nonce=0,
    )
    receipt_data = {
        'transactionHash': str(spend_tx_hash),
        'type': '0x0',
        'status': 1,
        'contractAddress': None,
        'logs': [],
    }
    dbevents, dbtx = DBHistoryEvents(database), DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[spend_transaction],
            relevant_address=TEST_ADDR1,
        )
        if missing_receipt is False:
            dbtx.add_or_ignore_receipt_data(write_cursor, ChainID.ETHEREUM, receipt_data)
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=_make_event(
                tx_hash=receive_tx_hash,
                amount='10',
                event_type=HistoryEventType.RECEIVE,
            ),
        )
        dbevents.add_history_event(write_cursor, EvmEvent(
            tx_ref=spend_tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(2_000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(0),
            location_label=TEST_ADDR1,
            counterparty=CPT_GAS,
            notes='Burn 0 ETH for gas',
        ))
        saved_spend = _make_event(tx_hash=spend_tx_hash, amount='11', timestamp=2_000)
        saved_spend.sequence_index = 1
        spend_event_id = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=saved_spend,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
    assert spend_event_id is not None

    assert task_manager._maybe_run_data_issue_remediation() is None
    _wait_for_background_task(task_manager._maybe_process_historical_balances())
    issues_manager = DataIssuesManager(database)
    issues = issues_manager.list_issues(DataIssueFilters(kind=IssueKind.NEGATIVE_BALANCE))
    assert len(issues) == 1
    assert issues[0].kind == IssueKind.NEGATIVE_BALANCE
    assert issues[0].state == IssueState.OPEN
    assert issues[0].payload == {
        'event_identifier': spend_event_id,
        'in_memory_negative_amount': '-1',
        'derived_balance_before_event': '10',
    }
    saved_rows = _get_saved_event_rows(database)
    with database.conn.read_ctx() as cursor:
        saved_tx_mappings = cursor.execute('SELECT * FROM evm_tx_mappings').fetchall()
        assert database.get_static_cache(
            cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
        ) == ts_now()
    _wait_for_background_task(task_manager._maybe_run_data_issue_remediation())

    issue = issues_manager.get_issue(issues[0].id)
    assert issue.state == IssueState.UNRESOLVED
    assert len(issue.auto_remediation_attempts) == 1
    attempt = issue.auto_remediation_attempts[0]
    assert {
        key: value for key, value in attempt.items() if key not in {'reason', 'transactions'}
    } == {
        'attribution': 'system',
        'strategy': 'redecode_customized_transactions',
        'timestamp': ts_now(),
        'result': 'redecoding_failed' if missing_receipt else expected_result,
        'customized_transaction_count': 1,
        'changed_transaction_count': int(not missing_receipt and decoded_spend != 11),
    }
    if not missing_receipt and decoded_spend != 11:
        comparison = attempt['transactions'][0]
        assert comparison['tx_hash'] == str(spend_tx_hash)
        assert [event['amount'] for event in comparison['saved_events']] == ['0', '11']
        assert [event['customized'] for event in comparison['saved_events']] == [False, True]
        assert [event['amount'] for event in comparison['decoded_events']] == [
            '0', str(decoded_spend),
        ]
    else:
        assert 'transactions' not in attempt
    assert _get_saved_event_rows(database) == saved_rows
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT * FROM evm_tx_mappings').fetchall() == saved_tx_mappings
        assert database.get_static_cache(
            cursor, DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
        ) == ts_now()
    assert task_manager._maybe_run_data_issue_remediation() is None

    if missing_receipt:
        assert 'Missing transaction data' in attempt['reason']
        with database.user_write() as cursor:
            dbtx.add_or_ignore_receipt_data(cursor, ChainID.ETHEREUM, receipt_data)

    with freeze_time('2026-09-08 12:00:01'):
        _wait_for_background_task(task_manager._maybe_run_data_issue_remediation())
        issue = issues_manager.get_issue(issue.id)
        assert issue.state == IssueState.UNRESOLVED
        assert _get_saved_event_rows(database) == saved_rows
        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT * FROM evm_tx_mappings').fetchall() == saved_tx_mappings
            assert database.get_static_cache(
                cursor, DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
            ) == ts_now()

        if missing_receipt:
            assert len(issue.auto_remediation_attempts) == 2
            assert issue.auto_remediation_attempts[0] == attempt
            retry_attempt = issue.auto_remediation_attempts[1]
            assert retry_attempt['transactions'][0]['tx_hash'] == str(spend_tx_hash)
            assert {
                key: value for key, value in retry_attempt.items() if key != 'transactions'
            } == {
                'attribution': 'system',
                'strategy': 'redecode_customized_transactions',
                'timestamp': ts_now(),
                'result': expected_result,
                'customized_transaction_count': 1,
                'changed_transaction_count': 1,
            }
        else:
            assert issue.auto_remediation_attempts == [attempt]


@pytest.mark.parametrize(('preview_amount', 'expected_result', 'expected_changed'), [
    ('1', 'redecoding_would_change_balance', 1),
    ('2', 'redecoding_would_not_change_balance', 0),
])
def test_customized_transaction_redecode_comparison_preserves_saved_events(
        database: DBHandler,
        preview_amount: str,
        expected_result: str,
        expected_changed: int,
) -> None:
    issue_id, tx_hash = _add_negative_balance_issue(database=database, customized=True)
    saved_rows = _get_saved_event_rows(database)

    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[_make_event(tx_hash=tx_hash, amount=preview_amount)],
    ) as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    preview.assert_called_once()
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    comparisons = issue.auto_remediation_attempts[0].get('transactions', [])
    if expected_changed:
        assert len(comparisons) == 1
        comparison = comparisons[0]
        assert comparison['tx_hash'] == str(tx_hash)
        assert comparison['saved_events'][0]['amount'] == '2'
        assert comparison['saved_events'][0]['customized'] is True
        assert comparison['saved_events'][0]['balance_effect'] == '-2'
        assert comparison['decoded_events'][0]['amount'] == preview_amount
        assert comparison['decoded_events'][0]['customized'] is False
        assert comparison['decoded_events'][0]['balance_effect'] == f'-{preview_amount}'
        assert comparison['group_identifier'] == comparison['saved_events'][0]['group_identifier']
    else:
        assert comparisons == []
    assert issue.auto_remediation_attempts == [{
        'attribution': 'system',
        'strategy': 'redecode_customized_transactions',
        'timestamp': issue.auto_remediation_attempts[0]['timestamp'],
        'result': expected_result,
        'customized_transaction_count': 1,
        'changed_transaction_count': expected_changed,
        **({'transactions': comparisons} if expected_changed else {}),
    }]
    assert _get_saved_event_rows(database) == saved_rows


def test_redecode_comparison_ignores_sequence_index_changes(database: DBHandler) -> None:
    issue_id, tx_hash = _add_negative_balance_issue(database=database, customized=True)
    preview_event = _make_event(tx_hash=tx_hash, amount='2')
    preview_event.sequence_index = 7

    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[preview_event],
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    attempt = DataIssuesManager(database).get_issue(issue_id).auto_remediation_attempts[0]
    assert attempt['result'] == 'redecoding_would_not_change_balance'
    assert attempt['changed_transaction_count'] == 0


def test_normal_transaction_is_not_redecoded_for_negative_balance(database: DBHandler) -> None:
    """An account with nothing customized keeps its issue open, untouched by the pipeline."""
    issue_id, _tx_hash = _add_negative_balance_issue(database=database, customized=False)
    with (
        patch('rotkehlchen.tasks.data_issues.preview_transaction') as preview,
        _spy_on_state_updates() as update_state,
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    preview.assert_not_called()
    update_state.assert_not_called()
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert issue.auto_remediation_attempts == []


def test_transaction_customized_after_the_issue_is_not_compared(database: DBHandler) -> None:
    issue_id, _tx_hash = _add_negative_balance_issue(database=database, customized=False)
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[_make_transaction(later_tx_hash := make_evm_tx_hash(), timestamp=2)],
            relevant_address=TEST_ADDR1,
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_make_event(tx_hash=later_tx_hash, amount='1', timestamp=2_000),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with _spy_on_state_updates() as update_state:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    update_state.assert_not_called()
    assert DataIssuesManager(database).get_issue(issue_id).auto_remediation_attempts == []


def test_earlier_customized_transaction_in_negative_bucket_is_compared(
        database: DBHandler,
) -> None:
    customized_tx_hash, failing_tx_hash = make_evm_tx_hash(), make_evm_tx_hash()
    dbevents, dbtx = DBHistoryEvents(database), DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[_make_transaction(customized_tx_hash)],
            relevant_address=TEST_ADDR1,
        )
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=_make_event(
                tx_hash=customized_tx_hash,
                amount='1',
                event_type=HistoryEventType.RECEIVE,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
        failing_event_id = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=_make_event(tx_hash=failing_tx_hash, amount='2', timestamp=2_000),
        )
    assert failing_event_id is not None
    issue_id = DataIssuesManager(database).write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
        payload={
            'event_identifier': failing_event_id,
            'in_memory_negative_amount': '-1',
            'derived_balance_before_event': '1',
        },
        ts_start=2_000,
        ts_end=2_000,
    )

    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[_make_event(
            tx_hash=customized_tx_hash,
            amount='2',
            event_type=HistoryEventType.RECEIVE,
        )],
    ) as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    preview.assert_called_once()
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert issue.auto_remediation_attempts[0]['result'] == 'redecoding_would_change_balance'


@pytest.mark.parametrize(('saved_timestamp', 'saved_location_label'), [
    (1_000, TEST_ADDR2),
    (2_000, TEST_ADDR1),
])
def test_customized_transaction_with_changed_bucket_scope_is_compared(
        database: DBHandler,
        saved_timestamp: int,
        saved_location_label: str,
) -> None:
    customized_tx_hash = make_evm_tx_hash()
    issue_id, _failing_tx_hash = _add_negative_balance_issue(
        database=database,
        customized=False,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[_make_transaction(customized_tx_hash)],
            relevant_address=TEST_ADDR1,
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_make_event(
                tx_hash=customized_tx_hash,
                amount='1',
                timestamp=saved_timestamp,
                event_type=HistoryEventType.RECEIVE,
                location_label=saved_location_label,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[_make_event(
            tx_hash=customized_tx_hash,
            amount='1',
            event_type=HistoryEventType.RECEIVE,
        )],
    ) as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    preview.assert_called_once()
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert issue.auto_remediation_attempts[0]['result'] == 'redecoding_would_change_balance'
    assert issue.auto_remediation_attempts[0]['changed_transaction_count'] == 1


def test_customized_transaction_for_unrelated_account_is_not_compared(
        database: DBHandler,
) -> None:
    customized_tx_hash = make_evm_tx_hash()
    issue_id, _failing_tx_hash = _add_negative_balance_issue(
        database=database,
        customized=False,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[_make_transaction(customized_tx_hash)],
            relevant_address=TEST_ADDR2,
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=_make_event(
                tx_hash=customized_tx_hash,
                amount='1',
                event_type=HistoryEventType.RECEIVE,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with patch('rotkehlchen.tasks.data_issues.preview_transaction') as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    preview.assert_not_called()
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert issue.auto_remediation_attempts == []


def test_failed_redecode_comparison_preserves_saved_events(database: DBHandler) -> None:
    issue_id, _tx_hash = _add_negative_balance_issue(database=database, customized=True)
    saved_rows = _get_saved_event_rows(database)
    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        side_effect=RuntimeError('receipt unavailable'),
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert issue.auto_remediation_attempts[0] | {'timestamp': 0} == {
        'attribution': 'system',
        'strategy': 'redecode_customized_transactions',
        'timestamp': 0,
        'result': 'redecoding_failed',
        'customized_transaction_count': 1,
        'changed_transaction_count': 0,
        'reason': 'receipt unavailable',
    }
    assert _get_saved_event_rows(database) == saved_rows


def test_repeated_failed_comparison_records_every_attempt(database: DBHandler) -> None:
    issue_id, _tx_hash = _add_negative_balance_issue(database=database, customized=True)
    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        side_effect=RuntimeError('receipt unavailable'),
    ) as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    assert preview.call_count == 2
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert len(issue.auto_remediation_attempts) == 2
    assert all(
        attempt['result'] == 'redecoding_failed' for attempt in issue.auto_remediation_attempts
    )


def test_cancelled_comparison_records_no_attempt_and_is_retried(database: DBHandler) -> None:
    issue_id, tx_hash = _add_negative_balance_issue(database=database, customized=True)
    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        side_effect=(
            TaskCancelledError(),
            [_make_event(tx_hash=tx_hash, amount='2')],
        ),
    ) as preview:
        with pytest.raises(TaskCancelledError):
            run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.OPEN
        assert issue.auto_remediation_attempts == []
        with database.conn.read_ctx() as cursor:  # unrecorded, so the scheduler reruns it
            assert database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
            ) is None

        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    assert preview.call_count == 2
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert [attempt['result'] for attempt in issue.auto_remediation_attempts] == [
        'redecoding_would_not_change_balance',
    ]


def test_budget_timeout_records_a_single_attempt(database: DBHandler) -> None:
    issue_id, _ = _add_negative_balance_issue(database=database, customized=True)

    def never_finishes(**_kwargs: object) -> list[EvmEvent]:
        while True:
            checkpoint()
            sleep(0.01)

    with (
        patch('rotkehlchen.tasks.data_issues.preview_transaction', side_effect=never_finishes),
        patch.object(RedecodeCustomizedTransactionsStrategy, 'timeout', 0.2),
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert [attempt['attribution'] for attempt in issue.auto_remediation_attempts] == ['timeout']


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('rule_stage', [
    'address', 'input', 'event', 'post_decoding', 'enrichment',
])
@pytest.mark.parametrize('rule_error', [
    RemoteError('rule unavailable', cause=FailureCause.NETWORK),
    ValueError('rule unavailable'),
], ids=lambda error: type(error).__name__)
def test_decoder_rule_failure_is_reported_as_failed_comparison(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        rule_stage: str,
        rule_error: Exception,
) -> None:
    """A rule failure invalidates previews without changing normal decoding's error tolerance."""
    issue_id, tx_hash = _add_negative_balance_issue(database, customized=True)
    dbtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbtx.add_or_ignore_receipt_data(cursor, ChainID.ETHEREUM, {
            'transactionHash': str(tx_hash),
            'type': '0x0',
            'status': 1,
            'contractAddress': None,
            'logs': [{
                'logIndex': 0,
                'data': '0x' + (1000000).to_bytes(32, 'big').hex(),
                'address': (
                    '0xdAC17F958D2ee523a2206206994597C13D831ec7'
                    if rule_stage == 'enrichment' else TEST_ADDR2
                ),
                'topics': [
                    '0x' + ERC20_OR_ERC721_TRANSFER.hex(),
                    '0x' + '00' * 12 + TEST_ADDR1[2:],
                    '0x' + '00' * 12 + TEST_ADDR2[2:],
                ] if rule_stage == 'enrichment' else ['0x' + '01' * 32],
            }],
        })
    with database.conn.read_ctx() as cursor:
        receipt = dbtx.get_receipt(cursor, tx_hash, ChainID.ETHEREUM)
    assert receipt is not None
    saved_rows = _get_saved_event_rows(database)
    decoder = ethereum_transaction_decoder
    failing_rule = Mock(__name__='failing_rule', side_effect=rule_error)
    chains_aggregator = MagicMock()
    chains_aggregator.get_evm_manager.return_value.transactions_decoder = decoder

    with (
        patch.object(
            decoder,
            'rules',
            replace(
                decoder.rules,
                address_mappings=(
                    {TEST_ADDR2: (failing_rule,)} if rule_stage == 'address' else {}
                ),
                input_data_rules=(
                    {b'': {bytes.fromhex('01' * 32): failing_rule}}
                    if rule_stage == 'input' else {}
                ),
                event_rules=(
                    [failing_rule] if rule_stage == 'event' else
                    [decoder._maybe_decode_erc20_721_transfer]
                ),
                token_enricher_rules=[failing_rule] if rule_stage == 'enrichment' else [],
            ),
        ),
        patch.object(
            decoder,
            '_chain_specific_post_decoding_rules',
            return_value=[(0, failing_rule)] if rule_stage == 'post_decoding' else [],
        ),
    ):
        run_data_issue_remediation(database, chains_aggregator)
        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[0]['result'] == 'redecoding_failed'
        assert issue.auto_remediation_attempts[0]['reason'] == 'rule unavailable'
        failing_rule.assert_called_once()
        assert _get_saved_event_rows(database) == saved_rows

        events, _, _ = decoder._decode_transaction(
            transaction=_make_transaction(tx_hash),
            tx_receipt=receipt,
            write_buffer=[],
        )
        assert failing_rule.call_count == 2
        assert len(events) != 0
        assert any('failed' in message for message in consume_errors(decoder.msg_aggregator))


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_remediation_continues_to_next_issue_after_strategy_failure(
        database: DBHandler,
) -> None:
    """Continue after a strategy failure and retry only the failed issue on the next run."""
    _add_negative_balance_issue(database=database, customized=True)
    _add_negative_balance_issue(database=database, customized=True)
    with patch(
        'rotkehlchen.tasks.data_issues.RedecodeCustomizedTransactionsStrategy.attempt',
        side_effect=[
            RemoteError('receipt unavailable', cause=FailureCause.NETWORK),
            RemediationOutcome(False, 'system', 'No change needed'),
            RemediationOutcome(False, 'system', 'No change needed'),
        ],
    ) as attempt:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

        assert attempt.call_count == 2
        issues = DataIssuesManager(database).list_issues()
        assert len(issues) == 2
        assert all(issue.state == IssueState.UNRESOLVED for issue in issues)
        assert all(len(issue.auto_remediation_attempts) == 1 for issue in issues)
        assert issues[0].auto_remediation_attempts[0]['reason'] == 'receipt unavailable'
        with database.conn.read_ctx() as cursor:
            assert database.get_static_cache(
                cursor, DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
            ) is not None

        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

        assert attempt.call_count == 3
        issues = DataIssuesManager(database).list_issues()
        assert [len(issue.auto_remediation_attempts) for issue in issues] == [2, 1]
        assert issues[0].auto_remediation_attempts[0]['attribution'] == 'strategy_failed'
        assert issues[0].auto_remediation_attempts[-1]['attribution'] == 'system'

        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        assert attempt.call_count == 3


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_timed_out_remediation_is_retried(database: DBHandler) -> None:
    """Retry after a timeout, but stop retrying after a completed attempt."""
    _add_negative_balance_issue(database=database, customized=True)
    with patch(
        'rotkehlchen.history.data_issues.remediation.base.RemediationPipeline._attempt_with_budget',
        side_effect=[
            RemediationOutcome(False, 'timeout', 'Time budget exceeded'),
            RemediationOutcome(False, 'system', 'No change needed'),
        ],
    ) as attempt:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        issue = DataIssuesManager(database).list_issues()[0]
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[-1]['attribution'] == 'timeout'

        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        assert attempt.call_count == 2
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        assert attempt.call_count == 2

    issue = DataIssuesManager(database).get_issue(issue.id)
    assert issue.state == IssueState.UNRESOLVED
    assert len(issue.auto_remediation_attempts) == 2
    assert issue.auto_remediation_attempts[-1]['attribution'] == 'system'


def test_issue_is_compared_once_its_account_has_a_customized_transaction(
        database: DBHandler,
) -> None:
    issue_id, tx_hash = _add_negative_balance_issue(database=database, customized=False)
    manager = DataIssuesManager(database)
    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[_make_event(tx_hash=tx_hash, amount='2')],
    ) as preview:
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())
        preview.assert_not_called()
        assert manager.get_issue(issue_id).state == IssueState.OPEN

        with database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT INTO history_events_mappings(parent_identifier, name, value) '
                'SELECT identifier, ?, ? FROM history_events',
                (HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db()),
            )
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    issue = manager.get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert [attempt['result'] for attempt in issue.auto_remediation_attempts] == [
        'redecoding_would_not_change_balance',
    ]


def test_unresolved_issue_without_attempts_is_retried(database: DBHandler) -> None:
    """An unresolved issue parked with no attempt at all must still be examined again."""
    issue_id, tx_hash = _add_negative_balance_issue(database=database, customized=True)
    manager = DataIssuesManager(database)
    manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
    manager.update_state(issue_id, IssueState.UNRESOLVED)

    with patch(
        'rotkehlchen.tasks.data_issues.preview_transaction',
        return_value=[_make_event(tx_hash=tx_hash, amount='2')],
    ):
        run_data_issue_remediation(database=database, chains_aggregator=MagicMock())

    issue = manager.get_issue(issue_id)
    assert issue.state == IssueState.UNRESOLVED
    assert [attempt['result'] for attempt in issue.auto_remediation_attempts] == [
        'redecoding_would_not_change_balance',
    ]


def _add_unmatched_exchange_transfer_issue(database: DBHandler) -> int:
    with database.user_write() as write_cursor:
        movement_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=AssetMovement(
                group_identifier='kraken-uet-unmatched',
                timestamp=TimestampMS(1_000),
                location=LOCATION_KRAKEN,
                location_label='Kraken',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('1'),
            ),
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    assert movement_id is not None
    manager = DataIssuesManager(database)
    issue_id = manager.write_issue(
        kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        protocol=None,
        asset=A_ETH.identifier,
        payload={
            'event_identifier': movement_id,
            'group_identifier': 'kraken-uet-unmatched',
            'subtype': 'spend',
            'amount': '1',
        },
        ts_start=1_000,
        ts_end=1_000,
    )
    manager.retry_auto_remediation(issue_id)
    return issue_id


def _assert_remediation_phase_messages(database: DBHandler) -> None:
    notifier = cast('MockRotkiNotifier', database.msg_aggregator.rotki_notifier)
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'running',
        },
    )
    assert notifier.pop_message() == MockedWsMessage(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': 'completed',
        },
    )


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('outcome', ['no_match', 'missing_premium', 'failure', 'cancelled'])
def test_retry_unmatched_exchange_transfer_sends_phase_websocket_updates(
        database: DBHandler,
        outcome: str,
) -> None:
    """Explicit single-issue retries always emit running and completed remediation phase events."""
    issue_id = _add_unmatched_exchange_transfer_issue(database)
    chains_aggregator = MagicMock()
    if outcome == 'missing_premium':
        chains_aggregator.premium.fetch_limits.return_value = {'asset_movement_matching': False}
        retry_unmatched_exchange_transfer_issue(
            database=database,
            chains_aggregator=chains_aggregator,
            issue_id=issue_id,
        )
        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[-1]['attribution'] == 'missing_capability'
    elif outcome == 'no_match':
        retry_unmatched_exchange_transfer_issue(
            database=database,
            chains_aggregator=chains_aggregator,
            issue_id=issue_id,
        )
        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[-1]['attribution'] == 'no_match'
    elif outcome == 'failure':
        with (
            patch(
                'rotkehlchen.tasks.data_issues.CexOnchainMatchingStrategy',
                side_effect=RuntimeError('boom'),
            ),
            pytest.raises(RuntimeError, match='boom'),
        ):
            retry_unmatched_exchange_transfer_issue(
                database=database,
                chains_aggregator=chains_aggregator,
                issue_id=issue_id,
            )
        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[-1]['reason'] == 'processing_failed'
    else:
        with (
            patch(
                'rotkehlchen.tasks.data_issues.CexOnchainMatchingStrategy',
                side_effect=TaskCancelledError('cancelled'),
            ),
            pytest.raises(TaskCancelledError),
        ):
            retry_unmatched_exchange_transfer_issue(
                database=database,
                chains_aggregator=chains_aggregator,
                issue_id=issue_id,
            )
        issue = DataIssuesManager(database).get_issue(issue_id)
        assert issue.state == IssueState.UNRESOLVED
        assert issue.auto_remediation_attempts[-1]['reason'] == 'processing_cancelled'

    _assert_remediation_phase_messages(database)


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('scenario', [
    'deleted_before_start',
    'dismissed_before_start',
    'dismissed_before_non_premium_update',
    'deleted_before_non_premium_update',
    'deleted_after_matching',
    'deleted_after_reprocess',
    'dismissed_after_reprocess',
    'deleted_after_verification',
])
def test_retry_unmatched_exchange_transfer_handles_concurrent_deletion_or_state_change(
        database: DBHandler,
        caplog: pytest.LogCaptureFixture,
        scenario: str,
) -> None:
    """Concurrent deletion or dismissal of an issue returns cleanly with a warning."""
    issue_id = _add_unmatched_exchange_transfer_issue(database)
    manager = DataIssuesManager(database)
    chains_aggregator = MagicMock()

    def _delete_issue() -> None:
        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM data_issues WHERE id = ?', (issue_id,))

    with caplog.at_level('WARNING'):
        if scenario == 'deleted_before_start':
            _delete_issue()
            retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)
        elif scenario == 'dismissed_before_start':
            manager.dismiss(issue_id)
            retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)
            assert manager.get_issue(issue_id).state == IssueState.DISMISSED
        elif scenario in {'dismissed_before_non_premium_update', 'deleted_before_non_premium_update'}:  # noqa: E501
            def _check_premium(**_kwargs: object) -> bool:
                if scenario == 'dismissed_before_non_premium_update':
                    manager.dismiss(issue_id)
                else:
                    _delete_issue()
                return False

            with patch(
                'rotkehlchen.tasks.data_issues.has_premium_capability',
                side_effect=_check_premium,
            ):
                retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)
            if scenario == 'dismissed_before_non_premium_update':
                assert manager.get_issue(issue_id).state == IssueState.DISMISSED
        elif scenario == 'deleted_after_matching':
            with patch(
                'rotkehlchen.tasks.data_issues.RemediationPipeline.run',
                side_effect=lambda _issue: _delete_issue(),
            ):
                retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)
        elif scenario in {'deleted_after_reprocess', 'dismissed_after_reprocess'}:
            with patch(
                'rotkehlchen.tasks.data_issues.reprocess_balances_for_pending_matches',
                side_effect=lambda **_kwargs: (
                    _delete_issue()
                    if scenario == 'deleted_after_reprocess'
                    else manager.dismiss(issue_id)
                ),
            ):
                retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)
            if scenario == 'dismissed_after_reprocess':
                assert manager.get_issue(issue_id).state == IssueState.DISMISSED
        else:  # deleted_after_verification
            call_count = 0

            def _delete_on_second_pipeline_run(_issue: object) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 2:
                    _delete_issue()

            with patch(
                'rotkehlchen.tasks.data_issues.RemediationPipeline.run',
                side_effect=_delete_on_second_pipeline_run,
            ):
                retry_unmatched_exchange_transfer_issue(database, chains_aggregator, issue_id)

    assert any(str(issue_id) in record.getMessage() for record in caplog.records)
    _assert_remediation_phase_messages(database)


@pytest.mark.parametrize('optimism_accounts', [[TEST_ADDR1]])
def test_preview_transaction_uses_chain_specific_dbtx(
        database: DBHandler,
        optimism_transaction_decoder: OptimismTransactionDecoder,
) -> None:
    """Previewing an L2 transaction loads the chain-specific transaction subclass via decoder.dbtx."""  # noqa: E501
    tx_hash = make_evm_tx_hash()
    transaction = L2WithL1FeesTransaction(
        tx_hash=tx_hash,
        chain_id=ChainID.OPTIMISM,
        timestamp=Timestamp(1_000),
        block_number=100,
        from_address=TEST_ADDR1,
        to_address=TEST_ADDR2,
        value=10**18,
        gas=21_000,
        gas_price=1_000_000_000,
        gas_used=21_000,
        input_data=b'',
        nonce=1,
        l1_fee=1_000_000_000_000,
        tx_type=2,
    )
    dbtx = DBL2WithL1FeesTx(database)
    with database.user_write() as write_cursor:
        dbtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=TEST_ADDR1,
        )
        dbtx.add_or_ignore_receipt_data(write_cursor, ChainID.OPTIMISM, {
            'transactionHash': str(tx_hash),
            'type': '0x2',
            'status': 1,
            'contractAddress': None,
            'logs': [],
        })

    chains_aggregator = MagicMock()
    chains_aggregator.get_evm_manager.return_value.transactions_decoder = (
        optimism_transaction_decoder
    )

    with patch.object(
        optimism_transaction_decoder,
        'decode_transaction_without_persistence',
        wraps=optimism_transaction_decoder.decode_transaction_without_persistence,
    ) as decode_spy:
        events = preview_transaction(
            database=database,
            chains_aggregator=chains_aggregator,
            chain_id=ChainID.OPTIMISM,
            tx_hash=tx_hash,
            reload=False,
        )

    decode_spy.assert_called_once()
    passed_tx = decode_spy.call_args.kwargs['transaction']
    assert isinstance(passed_tx, L2WithL1FeesTransaction)
    assert passed_tx.tx_type == 2
    assert passed_tx.l1_fee == 1_000_000_000_000
    assert len(events) > 0
    assert any(event.event_subtype == HistoryEventSubType.FEE for event in events)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize(('decoded_spend', 'extra_later_spend', 'expected_verdict'), [
    (5, None, 'repaired'),
    (11, None, 'not_repaired'),
    (6, 5, 'new_problems_revealed'),
])
def test_redecode_plan_verify_marks_cascaded_baseline_deleted_without_id_collision(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        decoded_spend: int,
        extra_later_spend: int | None,
        expected_verdict: str,
) -> None:
    """Applying PlanKind.REDECODE deletes old customized events (cascading baseline issues away)
    and monotonic data_issues.id ensures replacement or newly revealed issues never collide with
    the deleted baseline issue IDs in verify_plan()."""
    receive_tx_hash, spend_tx_hash = make_evm_tx_hash(), make_evm_tx_hash()
    spend_transaction = EvmTransaction(
        tx_hash=spend_tx_hash,
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(2),
        block_number=1,
        from_address=TEST_ADDR1,
        to_address=TEST_ADDR2,
        value=decoded_spend * 10**18,
        gas=21_000,
        gas_price=0,
        gas_used=0,
        input_data=b'',
        nonce=0,
    )
    receipt_data = {
        'transactionHash': str(spend_tx_hash),
        'type': '0x0',
        'status': 1,
        'contractAddress': None,
        'logs': [],
    }
    dbevents, dbtx = DBHistoryEvents(database), DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[spend_transaction],
            relevant_address=TEST_ADDR1,
        )
        dbtx.add_or_ignore_receipt_data(write_cursor, ChainID.ETHEREUM, receipt_data)
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=_make_event(
                tx_hash=receive_tx_hash,
                amount='10',
                timestamp=1_000,
                event_type=HistoryEventType.RECEIVE,
            ),
        )
        saved_spend = _make_event(tx_hash=spend_tx_hash, amount='12', timestamp=2_000)
        old_spend_event_id = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=saved_spend,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
        if extra_later_spend is not None:
            dbevents.add_history_event(
                write_cursor=write_cursor,
                event=_make_event(
                    tx_hash=make_evm_tx_hash(),
                    amount=str(extra_later_spend),
                    timestamp=3_000,
                ),
            )
    assert old_spend_event_id is not None

    process_historical_balances(database, database.msg_aggregator)
    manager = DataIssuesManager(database)
    baseline_issues = manager.list_issues(DataIssueFilters(kind=IssueKind.NEGATIVE_BALANCE))
    assert len(baseline_issues) == 1
    baseline_issue_id = baseline_issues[0].id
    assert baseline_issues[0].event_identifier == old_spend_event_id

    chains_aggregator = MagicMock()
    chains_aggregator.get_evm_manager.return_value.transactions_decoder = (
        ethereum_transaction_decoder
    )
    plan = preview_redecode(
        database=database,
        chains_aggregator=chains_aggregator,
        group_identifiers=[saved_spend.group_identifier],
        replace_customized=True,
    )
    assert plan['kind'] == PlanKind.REDECODE
    assert plan['plan']['baseline']['open_issue_ids'] == [baseline_issue_id]

    apply_plan(
        database=database,
        chains_aggregator=chains_aggregator,
        plan_id=plan['plan_id'],
        approval_method='mcp_elicitation',
        approved_at=ts_now(),
    )
    verified = verify_plan(database=database, plan_id=plan['plan_id'])
    verification = verified['verification']
    assert verification['verdict'] == expected_verdict
    assert verification['baseline_issues'] == [
        {'issue_id': baseline_issue_id, 'state': 'deleted'},
    ]

    remaining_issues = manager.list_issues(DataIssueFilters(kind=IssueKind.NEGATIVE_BALANCE))
    if expected_verdict == 'repaired':
        assert remaining_issues == []
        assert verification['new_open_issue_ids'] == []
    else:
        assert len(remaining_issues) == 1
        replacement_issue = remaining_issues[0]
        assert replacement_issue.id > baseline_issue_id
        assert replacement_issue.event_identifier is not None
        assert replacement_issue.event_identifier > old_spend_event_id
        if expected_verdict == 'not_repaired':
            assert verification['new_open_issue_ids'] == []
        else:
            assert verification['new_open_issue_ids'] == [replacement_issue.id]
