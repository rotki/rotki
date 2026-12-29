import datetime
import threading
import time
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest
import requests
from freezegun import freeze_time

from rotkehlchen.accounting.cost_basis.lots import BasisSource
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis
from rotkehlchen.api.websockets.typedefs import BackgroundTaskKind
from rotkehlchen.assets.asset import Asset, EvmToken, UnderlyingToken
from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.bitcoin.hdkey import HDKey
from rotkehlchen.chain.bitcoin.xpub import XpubData
from rotkehlchen.chain.ethereum.constants import LAST_GRAPH_DELEGATIONS
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails, ValidatorType
from rotkehlchen.chain.ethereum.modules.thegraph.constants import CONTRACT_STAKING
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.types import NodeName, WeightedNode, string_to_evm_address
from rotkehlchen.concurrency import (
    TaskCancelledError,
    cancellable_sleep,
    spawn as spawn_concurrent,
    wait,
)
from rotkehlchen.constants import HOUR_IN_SECONDS
from rotkehlchen.constants.assets import (
    A_BTC,
    A_COMP,
    A_DAI,
    A_ETH,
    A_GRT,
    A_LUSD,
    A_USDC,
    A_USDT,
    A_WETH,
)
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.constants.timing import DATA_UPDATES_REFRESH, DAY_IN_SECONDS, WEEK_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, DBCalendar, ReminderEntry
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings, ModifiableDBSettings
from rotkehlchen.db.utils import LocationData
from rotkehlchen.errors.api import PremiumAuthenticationError, PremiumPermissionError
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
    LOCATION_OPTIMISM,
    LOCATION_POLONIEX,
    LOCATION_TOTAL,
)
from rotkehlchen.premium.premium import (
    Premium,
    PremiumCredentials,
    RemoteMetadata,
    SubscriptionStatus,
)
from rotkehlchen.premium.sync import PremiumSyncManager
from rotkehlchen.serialization.deserialize import deserialize_timestamp
from rotkehlchen.tasks.assets import (
    _find_missing_tokens,
    detect_tokens_from_decoded_events,
    maybe_detect_new_tokens,
)
from rotkehlchen.tasks.bridges import process_bridge_transactions
from rotkehlchen.tasks.cost_basis import (
    COST_BASIS_PROCESSING_RETRY,
    COST_BASIS_RATE_LIMIT_RETRY,
    process_cost_basis,
)
from rotkehlchen.tasks.data_issues import (
    retry_unmatched_exchange_transfer_issue,
    run_data_issue_remediation,
)
from rotkehlchen.tasks.events import process_asset_movements
from rotkehlchen.tasks.manager import (
    BALANCE_INVESTIGATION_TASK_NAME,
    CURRENT_BALANCE_DETECTION_TASK_NAME,
    CURRENT_BALANCE_DETECTION_TIME_BUDGET,
    DATA_ISSUE_REMEDIATION_TASK_NAME,
    FLYING_TULIP_DEPOSITS_RETRY,
    HISTORICAL_BALANCE_PROCESSING_TASK_NAME,
    PREMIUM_STATUS_CHECK,
    TaskManager,
)
from rotkehlchen.tasks.utils import (
    prefetch_scheduler_task_timestamps,
    should_run_periodic_task,
)
from rotkehlchen.tests.utils.api import api_url_for, assert_ok_async_response
from rotkehlchen.tests.utils.ethereum import (
    TEST_ADDR1,
    TEST_ADDR2,
    get_decoded_events_of_transaction,
    setup_ethereum_transactions_test,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.tests.utils.mock import mock_evm_chains_with_transactions
from rotkehlchen.tests.utils.premium import VALID_PREMIUM_KEY, VALID_PREMIUM_SECRET
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    ChainID,
    ChecksumEvmAddress,
    Eth2PubKey,
    EvmTransaction,
    EVMTxHash,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.api.server import APIServer
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.ethereum.transactions import EthereumTransactions
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.exchanges.exchange import ExchangeInterface
    from rotkehlchen.exchanges.manager import ExchangeManager
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


@pytest.mark.parametrize('enable_priority_tasks', [True])
def test_potential_maybe_schedule_task(task_manager: TaskManager):
    """Check that all the _maybe_... tasks are included in the potential tasks."""
    tasks = {function.__name__ for function in task_manager.potential_tasks}
    expected_tasks = {
        func for func in dir(task_manager) if func.startswith('_maybe_')
    }

    assert expected_tasks == tasks
    assert [function.__name__ for function in task_manager.priority_tasks_queue] == [
        '_maybe_trigger_calendar_reminder',
    ]


@pytest.mark.parametrize('max_tasks_num', [2])
def test_finished_api_tasks_do_not_hold_scheduler_slots(task_manager: TaskManager) -> None:
    """A finished api task waits only for its client to read the result, which a closed
    window never does, so it must not keep the periodic tasks from being scheduled."""
    release = threading.Event()
    finished = [spawn_concurrent(lambda: None) for _ in range(2)]
    for task in finished:
        task.join()
    running = [spawn_concurrent(release.wait) for _ in range(2)]
    task_manager.potential_tasks = [MagicMock()]
    try:
        with patch.object(task_manager, '_run_scheduler_check', return_value=False) as check:
            task_manager.api_tasks[:] = finished
            task_manager._schedule()
            assert check.call_count == 1

            task_manager.api_tasks[:] = running
            task_manager._schedule()
            assert check.call_count == 1
    finally:
        release.set()
        for task in running:
            task.join()


def test_periodic_historical_balances_skip_active_remediation(task_manager: TaskManager) -> None:
    with (
        patch.object(
            task_manager.history_processing_coordinator,
            'is_history_fetching',
            return_value=False,
        ),
        patch.object(
            task_manager.task_supervisor,
            'has_task',
            side_effect=lambda name: name == DATA_ISSUE_REMEDIATION_TASK_NAME,
        ) as has_task,
    ):
        assert task_manager._maybe_process_historical_balances() is None

    assert has_task.call_args_list == [
        ((HISTORICAL_BALANCE_PROCESSING_TASK_NAME,), {}),
        ((DATA_ISSUE_REMEDIATION_TASK_NAME,), {}),
    ]


@pytest.mark.parametrize(('process_fn', 'match_target'), [
    (process_asset_movements, 'rotkehlchen.tasks.events.match_asset_movements'),
    (process_bridge_transactions, 'rotkehlchen.tasks.bridges.match_bridge_transactions'),
])
def test_event_matching_blocks_balance_admission_sites(
        task_manager: TaskManager,
        process_fn: Any,
        match_target: str,
) -> None:
    checked_while_matching = False

    def assert_blocked_during_matching(*_args: Any, **_kwargs: Any) -> None:
        nonlocal checked_while_matching
        checked_while_matching = True
        assert task_manager.history_processing_coordinator.is_history_fetching() is True
        assert task_manager._maybe_process_historical_balances() is None
        assert task_manager.trigger_historical_balance_processing() is False
        assert task_manager.trigger_cost_basis_reprocessing() is False
        assert task_manager.retry_data_issue_auto_remediation(
            issue_id=1,
            from_ts=TimestampMS(1000),
        ) is False
        assert task_manager._maybe_run_data_issue_remediation(force=True) is None
        assert task_manager._maybe_detect_current_balance_mismatches(force=True) is None

    with (
        patch.object(task_manager.task_supervisor, 'has_task', return_value=False),
        patch.object(task_manager, '_spawn_historical_balance_processing') as spawn,
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task,
        patch(match_target, side_effect=assert_blocked_during_matching),
    ):
        process_fn(
            database=task_manager.database,
            history_processing_coordinator=task_manager.history_processing_coordinator,
            should_auto_match=True,
        )
        assert checked_while_matching is True
        assert task_manager.history_processing_coordinator.is_history_fetching() is False
        spawn.assert_not_called()
        spawn_task.assert_not_called()

        assert task_manager._maybe_process_historical_balances() == spawn.return_value
        spawn.assert_called_once_with(from_ts=None, skip_balances=False)


def test_cost_basis_failure_applies_retry_cooldown(task_manager: TaskManager) -> None:
    now = ts_now()
    with task_manager.database.user_write() as write_cursor:  # left by the settings of the setup
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            value=now,
        )
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
            value=now,
        )

    with (
        patch.object(
            task_manager.history_processing_coordinator,
            'is_history_fetching',
            return_value=False,
        ),
        patch.object(task_manager.task_supervisor, 'has_task', return_value=False),
        patch.object(task_manager, '_spawn_historical_balance_processing') as spawn,
    ):
        assert task_manager._maybe_process_historical_balances() is None
        spawn.assert_not_called()

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
                value=Timestamp(now - COST_BASIS_PROCESSING_RETRY),
            )
        assert task_manager._maybe_process_historical_balances() == spawn.return_value
        spawn.assert_called_once_with(from_ts=None, skip_balances=True)
        spawn.reset_mock()

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
                value=now,
            )
            write_cursor.executemany(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                [
                    (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, '1000'),
                    (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, str(now * 1000)),
                ],
            )
        assert task_manager._maybe_process_historical_balances() == spawn.return_value
        spawn.assert_called_once_with(from_ts=None, skip_balances=True)


def test_cost_basis_rate_limit_stall_retries_sooner(task_manager: TaskManager) -> None:
    """A rate-limited cost basis stall retries after COST_BASIS_RATE_LIMIT_RETRY instead of
    waiting the full COST_BASIS_PROCESSING_RETRY cooldown."""
    now = ts_now()
    with task_manager.database.user_write() as write_cursor:
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            value=now,
        )
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='1000',
        )
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
            value='0',
        )
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
            value=now,
        )
        task_manager.database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.COST_BASIS_STALLED_REASON,
            value='rate_limited',
        )

    with (
        patch.object(
            task_manager.history_processing_coordinator,
            'is_history_fetching',
            return_value=False,
        ),
        patch.object(task_manager.task_supervisor, 'has_task', return_value=False),
        patch.object(task_manager, '_spawn_historical_balance_processing') as spawn,
    ):
        assert task_manager._maybe_process_historical_balances() is None
        spawn.assert_not_called()

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
                value=Timestamp(now - COST_BASIS_RATE_LIMIT_RETRY),
            )
        assert task_manager._maybe_process_historical_balances() == spawn.return_value
        spawn.assert_called_once_with(from_ts=None, skip_balances=True)
        spawn.reset_mock()

        # Non-rate-limited stalls still wait for COST_BASIS_PROCESSING_RETRY
        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.COST_BASIS_STALLED_REASON,
                value='network',
            )
        assert task_manager._maybe_process_historical_balances() is None
        spawn.assert_not_called()


def test_trigger_historical_balance_processing_reports_whether_it_runs(
        task_manager: TaskManager,
) -> None:
    """The trigger is true only when a completion message will follow."""
    with (
        patch.object(task_manager, '_spawn_historical_balance_processing') as spawn,
        patch.object(
            task_manager.history_processing_coordinator,
            'is_history_fetching',
            return_value=True,
        ) as is_history_fetching,
    ):
        assert task_manager.trigger_historical_balance_processing() is False
        with patch.object(task_manager.task_supervisor, 'has_task', return_value=True):
            assert task_manager.trigger_historical_balance_processing() is True
        spawn.assert_not_called()

        is_history_fetching.return_value = False
        assert task_manager.trigger_historical_balance_processing() is True
        spawn.assert_called_once_with(from_ts=None)


def test_retry_data_issue_auto_remediation_guards_against_running_remediation(
        task_manager: TaskManager,
) -> None:
    """Single-issue retries reject concurrent remediation runs, track CEX retries under
    DATA_ISSUE_REMEDIATION_TASK_NAME, and prevent trigger_historical_balance_processing from
    falsely reporting True while remediation is running."""
    with (
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task,
    ):
        with patch.object(
            task_manager.task_supervisor,
            'has_task',
            side_effect=lambda name: name == DATA_ISSUE_REMEDIATION_TASK_NAME,
        ):
            assert task_manager.retry_data_issue_auto_remediation(
                issue_id=7,
                from_ts=TimestampMS(1000),
                kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
            ) is False
            assert task_manager.retry_data_issue_auto_remediation(
                issue_id=8,
                from_ts=TimestampMS(1000),
                kind=IssueKind.REBASING_TOKEN,
            ) is False
            assert task_manager.trigger_historical_balance_processing() is False
        spawn_task.assert_not_called()

        assert task_manager.retry_data_issue_auto_remediation(
            issue_id=7,
            from_ts=TimestampMS(1000),
            kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
        ) is True
        spawn_task.assert_called_once_with(
            after_seconds=None,
            task_name=f'{DATA_ISSUE_REMEDIATION_TASK_NAME} for data issue 7',
            exception_is_error=True,
            kind=BackgroundTaskKind.HISTORICAL_BALANCES,
            method=retry_unmatched_exchange_transfer_issue,
            database=task_manager.database,
            chains_aggregator=task_manager.chains_aggregator,
            issue_id=7,
        )

    running_retry = task_manager.task_supervisor.spawn_and_track(
        after_seconds=None,
        task_name=f'{DATA_ISSUE_REMEDIATION_TASK_NAME} for data issue 7',
        exception_is_error=True,
        kind=BackgroundTaskKind.HISTORICAL_BALANCES,
        method=cancellable_sleep,
        seconds=10,
    )
    try:
        with (
            patch.object(task_manager, '_spawn_historical_balance_processing') as spawn_manual,
        ):
            assert task_manager.trigger_historical_balance_processing() is False
            assert task_manager.retry_data_issue_auto_remediation(
                issue_id=9,
                from_ts=TimestampMS(1000),
                kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
            ) is False
            spawn_manual.assert_not_called()
    finally:
        running_retry.request_cancellation('test cleanup')
        running_retry.join(timeout=5)


def test_trigger_cost_basis_reprocessing_wipes_and_respects_running_and_freshness(
        task_manager: TaskManager,
) -> None:
    """Cost basis reprocessing wipes under the lock, returns True without spawning when a pass
    is already running, and derives skip_balances from historical balance freshness.
    """
    def insert_checkpoint() -> None:
        with task_manager.database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO cost_basis_checkpoints(timestamp, state) VALUES (?, ?)',
                (1000, '{}'),
            )

    def set_cache(name: DBCacheStatic, value: int) -> None:
        with task_manager.database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (name.value, str(value)),
            )

    insert_checkpoint()

    with (
        patch.object(task_manager, '_spawn_historical_balance_processing') as spawn,
        patch.object(
            task_manager.history_processing_coordinator,
            'is_history_fetching',
            return_value=True,
        ) as is_history_fetching,
    ):
        assert task_manager.trigger_cost_basis_reprocessing() is False
        spawn.assert_not_called()
        with task_manager.database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone()[0] == 1

        is_history_fetching.return_value = False
        # When data issue remediation is running, reject without wiping or spawning
        with patch.object(
            task_manager.task_supervisor,
            'has_task',
            side_effect=lambda name: name == DATA_ISSUE_REMEDIATION_TASK_NAME,
        ):
            assert task_manager.trigger_cost_basis_reprocessing() is False
        spawn.assert_not_called()
        with task_manager.database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone()[0] == 1

        # When a processing pass is already running, wipe cost basis without spawning a second pass
        with patch.object(
            task_manager.task_supervisor,
            'has_task',
            side_effect=lambda name: name == HISTORICAL_BALANCE_PROCESSING_TASK_NAME,
        ):
            assert task_manager.trigger_cost_basis_reprocessing() is True
        spawn.assert_not_called()
        with task_manager.database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone()[0] == 0
            assert task_manager.database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            ) == '0'

        # Balances never processed -> runs full balance + cost basis pass
        insert_checkpoint()
        assert task_manager.trigger_cost_basis_reprocessing() is True
        spawn.assert_called_once_with(from_ts=None, skip_balances=False)

        # Fresh balances -> skips balance pass
        spawn.reset_mock()
        insert_checkpoint()
        set_cache(DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, ts_now())
        assert task_manager.trigger_cost_basis_reprocessing() is True
        spawn.assert_called_once_with(from_ts=None, skip_balances=True)

        # Stale balances -> runs balance pass from stale_from_ts as well
        spawn.reset_mock()
        insert_checkpoint()
        set_cache(DBCacheStatic.STALE_BALANCES_FROM_TS, 5000)
        assert task_manager.trigger_cost_basis_reprocessing() is True
        spawn.assert_called_once_with(from_ts=TimestampMS(5000), skip_balances=False)

    with task_manager.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone()[0] == 0
        assert task_manager.database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == '0'


@pytest.mark.parametrize('start_processing', [
    lambda task_manager: task_manager.trigger_historical_balance_processing(),
    lambda task_manager: task_manager.trigger_cost_basis_reprocessing(),
    lambda task_manager: task_manager.retry_data_issue_auto_remediation(
        issue_id=1,
        from_ts=TimestampMS(0),
    ),
])
@pytest.mark.parametrize('task_name', [
    CURRENT_BALANCE_DETECTION_TASK_NAME, BALANCE_INVESTIGATION_TASK_NAME,
])
def test_requested_processing_cancels_a_running_balance_detection(
        task_name: str,
        task_manager: TaskManager,
        start_processing: Callable[[TaskManager], bool],
) -> None:
    """The detection must have stopped before processing starts rewriting its balances."""
    detection = task_manager.task_supervisor.spawn_and_track(
        after_seconds=None,
        task_name=task_name,
        exception_is_error=True,
        method=cancellable_sleep,
        seconds=10,
    )
    detection_dead_at_spawn: list[bool] = []
    with (
        patch.object(
            task_manager.task_supervisor,
            'spawn_and_track',
            side_effect=lambda **_: detection_dead_at_spawn.append(detection.dead),
        ),
    ):
        assert start_processing(task_manager) is True

    assert detection_dead_at_spawn == [True]
    assert isinstance(detection.exception, TaskCancelledError)


def test_balance_work_admission_is_exclusive(task_manager: TaskManager) -> None:
    """A detection can't check whether processing runs while a processing run is being admitted."""
    with patch.object(
        task_manager.history_processing_coordinator,
        'is_history_fetching',
        return_value=True,
    ) as is_history_fetching:
        with task_manager._balance_work_admission:
            (detection := threading.Thread(
                target=task_manager._maybe_detect_current_balance_mismatches,
            )).start()
            detection.join(timeout=0.1)
            is_history_fetching.assert_not_called()

        detection.join(timeout=2)
        is_history_fetching.assert_called_once()


def test_data_issue_remediation_runs_daily_after_initial_processing(
        task_manager: TaskManager,
) -> None:
    with patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task:
        assert task_manager._maybe_run_data_issue_remediation() is None
        assert task_manager._maybe_run_data_issue_remediation(force=True) is None
        spawn_task.assert_not_called()

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                value=ts_now(),
            )

        assert task_manager._maybe_run_data_issue_remediation() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs == {
            'after_seconds': None,
            'task_name': DATA_ISSUE_REMEDIATION_TASK_NAME,
            'exception_is_error': True,
            'kind': BackgroundTaskKind.HISTORICAL_BALANCES,
            'method': run_data_issue_remediation,
            'database': task_manager.database,
            'chains_aggregator': task_manager.chains_aggregator,
        }

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
                value=ts_now(),
            )

        spawn_task.reset_mock()
        assert task_manager._maybe_run_data_issue_remediation() is None
        spawn_task.assert_not_called()

        assert task_manager._maybe_run_data_issue_remediation(force=True) == [
            spawn_task.return_value,
        ]

        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
                value=Timestamp(ts_now() - DAY_IN_SECONDS),
            )

        assert task_manager._maybe_run_data_issue_remediation() == [spawn_task.return_value]


def test_current_balance_detection_scope_follows_processing_passes(
        task_manager: TaskManager,
) -> None:
    def set_cache(name: DBCacheStatic, value: int) -> None:
        with task_manager.database.user_write() as write_cursor:
            task_manager.database.set_static_cache(
                write_cursor=write_cursor,
                name=name,
                value=Timestamp(value),
            )

    with patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task:
        set_cache(DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, ts_now())
        set_cache(DBCacheStatic.LAST_CURRENT_BALANCE_DETECTION_TS, ts_now())
        assert task_manager._maybe_detect_current_balance_mismatches() is None  # nothing due

        set_cache(DBCacheStatic.PENDING_DETECTION_FROM_TS, 5_000)
        assert task_manager._maybe_detect_current_balance_mismatches() == [
            spawn_task.return_value,
        ]
        assert spawn_task.call_args.kwargs['from_ts'] == 5_000
        assert spawn_task.call_args.kwargs['time_budget'] == CURRENT_BALANCE_DETECTION_TIME_BUDGET
        with task_manager.database.conn.read_ctx() as cursor:  # only the finished task clears it
            assert task_manager.database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PENDING_DETECTION_FROM_TS,
            ) == 5_000
        with task_manager.database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name = ?',
                (DBCacheStatic.PENDING_DETECTION_FROM_TS.value,),
            )
        assert task_manager._maybe_detect_current_balance_mismatches() is None

        set_cache(DBCacheStatic.PENDING_DETECTION_FROM_TS, 0)  # a full processing pass
        assert task_manager._maybe_detect_current_balance_mismatches() is not None
        assert spawn_task.call_args.kwargs['from_ts'] is None

        assert task_manager._maybe_detect_current_balance_mismatches(force=True) is not None
        assert spawn_task.call_args.kwargs['from_ts'] is None


@pytest.mark.parametrize('force', [False, True])
@pytest.mark.parametrize('active_task', [
    HISTORICAL_BALANCE_PROCESSING_TASK_NAME,
    DATA_ISSUE_REMEDIATION_TASK_NAME,
])
def test_data_issue_remediation_skips_active_history_tasks(
        task_manager: TaskManager,
        force: bool,
        active_task: str,
) -> None:
    with (
        patch.object(
            task_manager.task_supervisor,
            'has_task',
            side_effect=lambda name: name == active_task,
        ),
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task,
    ):
        assert task_manager._maybe_run_data_issue_remediation(force=force) is None

    spawn_task.assert_not_called()


def test_data_issue_remediation_records_completed_run(database: DBHandler) -> None:
    with freeze_time('2026-09-04 12:00:00'):
        run_data_issue_remediation(database, MagicMock())

        with database.conn.read_ctx() as cursor:
            assert database.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.LAST_DATA_ISSUE_REMEDIATION_TS,
            ) == ts_now()


@pytest.mark.parametrize('max_tasks_num', [5])
def test_cryptocompare_task_not_scheduled_without_api_key(task_manager: TaskManager) -> None:
    task_manager.potential_tasks = [task_manager._maybe_schedule_cryptocompare_query]
    task_manager.cryptocompare_queries = {cast('Any', MagicMock())}

    with (
        patch.object(task_manager.cryptocompare, 'has_api_key', return_value=False),
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_mock,
    ):
        task_manager.schedule()
        assert spawn_mock.call_count == 0

    assert len(task_manager.cryptocompare_queries) == 0


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_flying_tulip_deposits_scan_waits_after_unfinished_run(task_manager, ethereum_accounts):
    """A scan that did not finish saves no query timestamp. It must not be spawned again on
    every scheduler tick, but only once FLYING_TULIP_DEPOSITS_RETRY has passed."""
    with (
        freeze_time(start := datetime.datetime(2026, 11, 21, tzinfo=datetime.UTC)) as frozen,
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task,
    ):
        assert task_manager._maybe_query_flying_tulip_deposits() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs['addresses'] == tuple(ethereum_accounts)
        frozen.move_to(start + datetime.timedelta(seconds=FLYING_TULIP_DEPOSITS_RETRY - 1))
        assert task_manager._maybe_query_flying_tulip_deposits() is None  # spawned task saved nothing  # noqa: E501
        assert spawn_task.call_count == 1
        frozen.move_to(start + datetime.timedelta(seconds=FLYING_TULIP_DEPOSITS_RETRY))
        assert task_manager._maybe_query_flying_tulip_deposits() == [spawn_task.return_value]
        assert spawn_task.call_count == 2


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_query_ethereum_transactions(task_manager, ethereum_accounts):
    task_manager.potential_tasks = [task_manager._maybe_query_evm_transactions]
    now = ts_now()

    def tx_query_mock(address, start_ts, end_ts):
        assert address in ethereum_accounts
        assert start_ts == 0
        assert end_ts >= now

    ethereum = task_manager.chains_aggregator.get_chain_manager(SupportedBlockchain.ETHEREUM)
    tx_query_patch = patch.object(
        ethereum.transactions,
        'single_address_query_transactions',
        wraps=tx_query_mock,
    )
    timeout = 8
    deadline = time.monotonic() + timeout
    with tx_query_patch as tx_mock:
        # The task is spawned for a single address at a time, and the next one is only
        # scheduled once the previous task is out of running_tasks. Since the mock call
        # count goes up before the task thread actually finishes, a single schedule() per
        # address races the task's death, so keep ticking the scheduler -- as the real one
        # does -- until each address has been queried.
        for i in range(2):
            while tx_mock.call_count != i + 1:
                assert time.monotonic() < deadline, f'The transaction query was not scheduled within {timeout} seconds'  # noqa: E501
                task_manager.schedule()
                time.sleep(.2)

        task_manager.schedule()
        time.sleep(.5)
        assert tx_mock.call_count == 2, '3rd schedule should do nothing'


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_query_evm_transactions_skips_repeat_range_reads(task_manager, ethereum_accounts):
    """An up-to-date account's queried range is read once and then remembered in memory, so
    subsequent scheduler ticks skip the per-account queried-range DB read."""
    task_manager.potential_tasks = [task_manager._maybe_query_evm_transactions]
    # return a recent end_ts so every account is considered up to date (not queriable)
    range_patch = patch.object(
        DBEvmTx,
        'get_queried_range',
        return_value=(Timestamp(0), Timestamp(ts_now())),
    )
    with range_patch as range_mock:
        task_manager.schedule()
        time.sleep(.2)
        first_tick_reads = range_mock.call_count
        assert first_tick_reads >= 1, 'first tick reads the queried range from the DB'

        task_manager.schedule()
        time.sleep(.2)
        assert range_mock.call_count == first_tick_reads, 'later ticks skip the read (memoized)'


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_maybe_query_evm_transactions_skips_disabled_chain(
        task_manager,
        ethereum_accounts,
) -> None:
    """A disabled chain must not be scheduled by the periodic transaction task."""
    CachedSettings().update_entry(
        'disabled_chain_queries',
        {SupportedBlockchain.ETHEREUM: frozenset()},
    )
    try:
        with (
            patch.object(DBEvmTx, 'get_queried_range') as get_queried_range,
            patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_and_track,
        ):
            assert task_manager._maybe_query_evm_transactions() is None

        get_queried_range.assert_not_called()
        spawn_and_track.assert_not_called()
    finally:
        CachedSettings().update_entry('disabled_chain_queries', {})


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_maybe_detect_new_tokens_skips_disabled_address(
        rotkehlchen_instance: Rotkehlchen,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Token detection must not process events for a disabled address."""
    database = rotkehlchen_instance.data.db
    account = ethereum_accounts[0]
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                group_identifier='disabled-token-detection',
                sequence_index=0,
                timestamp=TimestampMS(2_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=ONE,
                location_label=account,
                tx_ref=make_evm_tx_hash(),
            ),
        )

    CachedSettings().update_entry(
        'disabled_chain_queries',
        {SupportedBlockchain.ETHEREUM: frozenset({account})},
    )
    try:
        with (
            patch.object(database, 'get_last_balance_save_time', return_value=Timestamp(0)),
            patch.object(
                database,
                'get_tokens_for_address',
                return_value=(None, None),
            ) as get_tokens,
            patch.object(database, 'save_tokens_for_address') as save_tokens,
        ):
            maybe_detect_new_tokens(database)

        get_tokens.assert_not_called()
        save_tokens.assert_not_called()
    finally:
        CachedSettings().update_entry('disabled_chain_queries', {})


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_schedule_xpub_derivation(task_manager, database):
    xpub = 'xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk'  # noqa: E501
    xpub_data1 = XpubData(
        xpub=HDKey.from_xpub(xpub=xpub, path='m'),
        blockchain=SupportedBlockchain.BITCOIN,
        derivation_path='m/0/0',
    )
    xpub_data2 = XpubData(
        xpub=HDKey.from_xpub(xpub=xpub, path='m'),
        blockchain=SupportedBlockchain.BITCOIN_CASH,
        derivation_path='m/0/0',
    )
    with database.user_write() as cursor:
        database.add_bitcoin_xpub(cursor, xpub_data1)
        database.add_bitcoin_xpub(cursor, xpub_data2)

    task_manager.potential_tasks = [task_manager._maybe_schedule_xpub_derivation]
    xpub_derive_patch = patch(
        'rotkehlchen.chain.bitcoin.xpub.XpubManager.check_for_new_xpub_addresses',
        return_value=None,
    )

    timeout = 4
    deadline = time.monotonic() + timeout
    with xpub_derive_patch as xpub_mock:
        task_manager.schedule()
        while xpub_mock.call_count != 2:
            assert time.monotonic() < deadline, f'xpub derivation query was not scheduled within {timeout} seconds'  # noqa: E501
            time.sleep(.2)


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_schedule_exchange_query(task_manager, exchange_manager, poloniex):
    now = ts_now()
    task_manager.potential_tasks = [task_manager._maybe_schedule_exchange_history_query]

    def mock_query_history(start_ts, end_ts):
        assert start_ts == 0
        assert end_ts >= now

    exchange_manager.connected_exchanges[LOCATION_POLONIEX] = [poloniex]
    poloniex_patch = patch.object(poloniex, 'query_online_history_events', wraps=mock_query_history)  # noqa: E501

    timeout = 5
    deadline = time.monotonic() + timeout
    with poloniex_patch as poloniex_mock:
        task_manager.schedule()
        while poloniex_mock.call_count != 1:
            assert time.monotonic() < deadline, f'exchange query was not scheduled within {timeout} seconds'  # noqa: E501
            time.sleep(.2)

        task_manager.schedule()
        time.sleep(.5)
        assert poloniex_mock.call_count == 1, '2nd schedule should do nothing'


def test_maybe_schedule_exchange_query_ignore_exchanges(
        task_manager: TaskManager,
        exchange_manager: ExchangeManager,
        poloniex: ExchangeInterface,
) -> None:
    """Verify that task manager respects the ignored exchanges when querying trades"""
    exchange_manager.connected_exchanges[LOCATION_POLONIEX] = [poloniex]
    task_manager.exchange_manager = exchange_manager
    with task_manager.database.user_write() as cursor:
        task_manager.database.set_settings(cursor, ModifiableDBSettings(
            non_syncing_exchanges=[poloniex.connection_identifier],
        ))
    assert task_manager._maybe_schedule_exchange_history_query() is None


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('one_receipt_in_db', [True, False])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_schedule_ethereum_txreceipts(
        task_manager,
        ethereum_manager,
        eth_transactions,
        database,
        one_receipt_in_db,
):
    task_manager.potential_tasks = [task_manager._maybe_schedule_evm_txreceipts]
    _, receipts = setup_ethereum_transactions_test(
        database=database,
        transaction_already_queried=True,
        one_receipt_in_db=one_receipt_in_db,
    )

    dbevmtx = DBEvmTx(database)
    timeout = 10
    tx_hash_1 = deserialize_evm_tx_hash('0x692f9a6083e905bdeca4f0293f3473d7a287260547f8cbccc38c5cb01591fcda')  # noqa: E501
    tx_hash_2 = deserialize_evm_tx_hash('0x6beab9409a8f3bd11f82081e99e856466a7daf5f04cca173192f79e78ed53a77')  # noqa: E501
    receipt_get_patch = patch.object(ethereum_manager.node_inquirer, 'get_transaction_receipt', wraps=ethereum_manager.node_inquirer.get_transaction_receipt)  # noqa: E501
    queried_receipts = set()
    deadline = time.monotonic() + timeout
    with receipt_get_patch as receipt_task_mock, mock_evm_chains_with_transactions():
        task_manager.schedule()
        with database.conn.read_ctx() as cursor:
            while len(queried_receipts) != 2:
                assert time.monotonic() < deadline, f'receipts query was not completed within {timeout} seconds'  # noqa: E501
                for txhash in (tx_hash_1, tx_hash_2):
                    if dbevmtx.get_receipt(cursor, txhash, ChainID.ETHEREUM) is not None:
                        queried_receipts.add(txhash)

                time.sleep(.3)

        task_manager.schedule()
        time.sleep(.5)
        assert receipt_task_mock.call_count == 1 if one_receipt_in_db else 2, '2nd schedule should do nothing'  # noqa: E501

    receipt1 = eth_transactions.get_or_query_transaction_receipt(tx_hash_1)
    assert receipt1 == receipts[0]
    receipt2 = eth_transactions.get_or_query_transaction_receipt(tx_hash_2)
    assert receipt2 == receipts[1]


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_schedule_txreceipts_checks_all_chains(task_manager: TaskManager) -> None:
    """Test that the receipts task is scheduled for a chain with transactions missing
    receipts even when a chain checked before it has none pending.

    Regression test for the loop returning None on the first chain with no pending
    receipts instead of continuing with the rest of the chains.
    """
    with (
        patch(
            'rotkehlchen.tasks.manager.EVM_CHAINS_WITH_TRANSACTIONS',
            new=(SupportedBlockchain.ETHEREUM, SupportedBlockchain.OPTIMISM),
        ),
        patch('rotkehlchen.tasks.manager.random.shuffle'),  # keep ethereum checked first
        patch('rotkehlchen.tasks.manager.DBEvmTx') as mock_evm_tx,
    ):
        mock_evm_tx.return_value.get_transaction_hashes_no_receipt.side_effect = [
            [],  # ethereum has no transactions missing receipts
            [make_evm_tx_hash()],  # optimism has one
        ]
        result = task_manager._maybe_schedule_evm_txreceipts()
        assert result is not None and len(result) == 1


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_schedule_txreceipts_skips_recently_clean_chain(task_manager: TaskManager) -> None:
    """A chain found to have no transactions missing receipts must not be re-scanned on the
    next tick, and must be scanned again once an insert invalidates it.

    Guards the per-tick full-table scan from running every scheduler tick on an idle wallet.
    """
    with (
        patch(
            'rotkehlchen.tasks.manager.EVM_CHAINS_WITH_TRANSACTIONS',
            new=(SupportedBlockchain.ETHEREUM,),
        ),
        patch('rotkehlchen.tasks.manager.DBEvmTx') as mock_evm_tx,
    ):
        scan = mock_evm_tx.return_value.get_transaction_hashes_no_receipt
        scan.return_value = []  # no transactions missing receipts

        assert task_manager._maybe_schedule_evm_txreceipts() is None
        assert scan.call_count == 1  # scanned once, then marked clean

        assert task_manager._maybe_schedule_evm_txreceipts() is None
        assert scan.call_count == 1, 'recently-clean chain should not be scanned again'

        # a newly added transaction invalidates the chain -> next tick scans again
        task_manager.database.pending_txs_tracker.mark_receipts_dirty(SupportedBlockchain.ETHEREUM)
        assert task_manager._maybe_schedule_evm_txreceipts() is None
        assert scan.call_count == 2


@pytest.mark.parametrize('max_tasks_num', [7])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_check_premium_status(rotkehlchen_api_server, username):
    """
    Test that the premium check tasks works correctly. The tests creates a valid subscription
    and verifies that after the task was scheduled the users premium is deactivated.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    for task in rotki.api_tasks:  # cancel any api tasks (e.g. login leftovers) to free capacity
        task.request_cancellation('Cancelled due to test cleanup')
    rotki.api_tasks.clear()
    task_manager = rotki.task_manager
    task_manager.potential_tasks = [task_manager._maybe_check_premium_status]
    task_manager.last_premium_status_check = ts_now() - 3601

    premium_credentials = PremiumCredentials(VALID_PREMIUM_KEY, VALID_PREMIUM_SECRET)
    mock_remote_metadata = RemoteMetadata(
        upload_ts=Timestamp(0),
        last_modify_ts=ts_now(),
        data_size=9494994,
        data_hash='',
    )
    premium = Premium(
        credentials=premium_credentials,
        username=username,
        msg_aggregator=rotki.msg_aggregator,
        db=rotki.data.db,
    )
    premium.status = SubscriptionStatus.ACTIVE

    def mock_check_premium_status():
        task_manager.last_premium_status_check = ts_now() - PREMIUM_STATUS_CHECK
        task_manager._maybe_check_premium_status()

    with (
        patch(
            'rotkehlchen.db.dbhandler.DBHandler.get_rotkehlchen_premium',
            MagicMock(return_value=premium_credentials),
        ),
        patch(  # premium coming back reads the remote backup, which must not reach the network
            'rotkehlchen.premium.premium.Premium.query_last_data_metadata',
            MagicMock(return_value=mock_remote_metadata),
        ) as query_metadata,
    ):
        assert premium.is_active() is True
        assert rotki.premium is not None

        with patch('rotkehlchen.premium.premium.Premium.authenticate_device', MagicMock(side_effect=PremiumAuthenticationError())):  # noqa: E501
            mock_check_premium_status()
            assert rotki.premium is None, (
                'Premium object is not None and should be'
                'deactivated after invalid premium credentials'
            )

        with patch('rotkehlchen.premium.premium.Premium.authenticate_device', MagicMock(return_value=mock_remote_metadata)):  # noqa: E501
            mock_check_premium_status()
            assert rotki.premium is not None, (
                'Premium object is None and Periodic check'
                "didn't reactivate the premium status"
            )
            query_metadata.assert_called_once()  # by the reactivation, not every check

        with patch(
            'rotkehlchen.premium.premium.Premium.authenticate_device',
            MagicMock(side_effect=RemoteError(cause=FailureCause.NETWORK)),
        ):
            for check_trial in range(3):
                mock_check_premium_status()
                assert rotki.premium is not None, f'Premium object is None and should be active after the {check_trial} periodic check'  # noqa: E501

            mock_check_premium_status()
            assert rotki.premium is None, 'Premium object is not None and should be deactivated after the 4th periodic check'  # noqa: E501

        with patch('rotkehlchen.premium.premium.Premium.authenticate_device', MagicMock(return_value=mock_remote_metadata)):  # noqa: E501
            mock_check_premium_status()
            assert rotki.premium is not None, "Premium object is None and Periodic check didn't reactivate the premium status"  # noqa: E501


@pytest.mark.parametrize('max_tasks_num', [1])
@pytest.mark.parametrize('use_function_scope_msg_aggregator', [True])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('error_case', [
    (RemoteError(cause=FailureCause.NETWORK), False),
    (PremiumAuthenticationError(), True),
])
def test_premium_status_error_conditions(
        task_manager: TaskManager,
        rotki_premium_credentials,
        error_case: tuple[Exception, bool],
) -> None:
    """Test premium status updates for network and authentication errors.

    Network errors should not mark subscription as expired.
    Authentication errors should mark subscription as expired.
    """
    task_manager.database.set_rotkehlchen_premium(rotki_premium_credentials)
    task_manager.potential_tasks = [task_manager._maybe_check_premium_status]
    with patch('rotkehlchen.premium.premium.Premium.authenticate_device', side_effect=error_case[0]):  # noqa: E501
        task_manager.premium_check_retries = 3
        task_manager.last_premium_status_check = Timestamp(ts_now() - Timestamp(PREMIUM_STATUS_CHECK))  # noqa: E501
        task_manager.schedule()
        wait([task for tasks in task_manager.running_tasks.values() for task in tasks])

        messages = task_manager.database.msg_aggregator.rotki_notifier.messages   # type: ignore[union-attr]  # rotki_notifier is MockRotkiNotifier
        assert messages[0].data == {'is_premium_active': False, 'expired': error_case[1]}


@pytest.mark.parametrize('max_tasks_num', [1])
@pytest.mark.parametrize('use_function_scope_msg_aggregator', [True])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_premium_device_limit_error(
        task_manager: TaskManager,
        rotki_premium_credentials,
) -> None:
    """Test that device limit errors send premium_status_update with reason."""
    task_manager.database.set_rotkehlchen_premium(rotki_premium_credentials)
    task_manager.potential_tasks = [task_manager._maybe_check_premium_status]

    device_limit_error = PremiumPermissionError('Device limit of 4 exceeded')
    with patch('rotkehlchen.premium.premium.Premium.authenticate_device', side_effect=device_limit_error):  # noqa: E501
        task_manager.last_premium_status_check = Timestamp(ts_now() - Timestamp(PREMIUM_STATUS_CHECK))  # noqa: E501
        task_manager.schedule()
        wait([task for tasks in task_manager.running_tasks.values() for task in tasks])

        messages = task_manager.database.msg_aggregator.rotki_notifier.messages   # type: ignore[union-attr]  # rotki_notifier is MockRotkiNotifier
        assert len(messages) == 1
        assert messages[0].message_type == 'premium_status_update'
        assert messages[0].data == {
            'is_premium_active': False,
            'expired': False,
            'reason': 'Device limit of 4 exceeded',
        }


@pytest.mark.parametrize('max_tasks_num', [5])
def test_update_snapshot_balances(rotkehlchen_instance: Rotkehlchen):
    database = rotkehlchen_instance.data.db
    db_history_events = DBHistoryEvents(database)
    with db_history_events.db.user_write() as write_cursor:
        database.add_multiple_location_data(
            write_cursor=write_cursor,
            location_data=[LocationData(
                time=Timestamp(2),
                location=LOCATION_ETHEREUM,
                usd_value='',
            )],
        )
        accounts = database.get_blockchain_accounts(write_cursor).get(SupportedBlockchain.ETHEREUM)
        db_history_events.add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(  # is before last_balance_save
                    group_identifier='0x15ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791',
                    sequence_index=1,
                    timestamp=TimestampMS(1000),
                    location=LOCATION_OPTIMISM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_USDT,
                    amount=ONE,
                    location_label=accounts[0],
                    tx_ref=make_evm_tx_hash(),
                ), EvmEvent(  # USDT was received before last_balance_save
                    group_identifier='0x25ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791',
                    sequence_index=1,
                    timestamp=TimestampMS(2000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=A_USDT,
                    amount=ZERO,
                    location_label=accounts[0],
                    tx_ref=make_evm_tx_hash(),
                ), EvmEvent(  # is a new receive event of this token after last_balance_save
                    group_identifier='0x75ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791',
                    sequence_index=1,
                    timestamp=TimestampMS(3000),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_DAI,
                    amount=ONE,
                    location_label=accounts[1],
                    tx_ref=make_evm_tx_hash(),
                ), EvmEvent(  # is a new receive event of this token after last_balance_save
                    group_identifier='0x35ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791',
                    sequence_index=1,
                    timestamp=TimestampMS(4000),
                    location=LOCATION_OPTIMISM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_USDC,
                    amount=ONE,
                    location_label=accounts[2],
                    tx_ref=make_evm_tx_hash(),
                ),
            ],
        )
        # prepopulate the database with tokens
        database.save_tokens_for_address(
            write_cursor=write_cursor,
            address=accounts[1],
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_COMP, A_LUSD],  # two tokens that we don't have in the events.
        )

    task_manager = rotkehlchen_instance.task_manager
    assert task_manager is not None
    task_manager.potential_tasks = [task_manager._maybe_update_snapshot_balances]
    timeout = 5
    deadline = time.monotonic() + timeout
    with (
        patch.object(task_manager, 'query_balances') as query_mock,
        patch.object(
            task_manager.database,
            'save_tokens_for_address',
            side_effect=database.save_tokens_for_address,
        ) as save_tokens_mock,
    ):
        task_manager.schedule()
        while query_mock.call_count != 1:
            assert time.monotonic() < deadline, f'Update snapshot balances was not completed within {timeout} seconds'  # noqa: E501
            time.sleep(.2)

        query_mock.assert_called_once_with(
            requested_save_data=True,
            save_despite_errors=False,
            timestamp=None,
            ignore_cache=True,
        )

        # USDT is not saved: one of its events is before last_balance_save
        # and the other is not of IN direction
        assert save_tokens_mock.call_count == 2
        assert save_tokens_mock.call_args_list[0].kwargs['address'] == accounts[1]
        assert save_tokens_mock.call_args_list[0].kwargs['blockchain'] == SupportedBlockchain.ETHEREUM  # noqa: E501
        assert set(save_tokens_mock.call_args_list[0].kwargs['tokens']) == {A_COMP, A_LUSD, A_DAI}
        assert save_tokens_mock.call_args_list[1].kwargs['address'] == accounts[2]
        assert save_tokens_mock.call_args_list[1].kwargs['blockchain'] == SupportedBlockchain.OPTIMISM  # noqa: E501
        assert save_tokens_mock.call_args_list[1].kwargs['tokens'] == [A_USDC]

    # verify that newly saved tokens respects the list of already existing tokens
    with database.conn.read_ctx() as cursor:
        tokens, _ = database.get_tokens_for_address(
            cursor=cursor,
            address=accounts[1],
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )
        assert set(tokens or {}) == {A_COMP, A_LUSD, A_DAI}


@pytest.mark.parametrize('max_tasks_num', [5])
def test_try_start_same_task(rotkehlchen_api_server):
    """Check that a scheduled task cannot be duplicated until it finishes."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # Using rotki.task_supervisor instead of pure TaskSupervisor() since patch.object
    # needs it for proper mocking
    spawn_patch = patch.object(
        rotki.task_supervisor,
        'spawn_and_track',
        wraps=rotki.task_supervisor.spawn_and_track,
    )
    task_started = threading.Event()
    allow_task_to_finish = threading.Event()

    def blocking_balance_query(**kwargs):  # pylint: disable=unused-argument
        task_started.set()
        assert allow_task_to_finish.wait(timeout=5) is True

    def simple_task():
        return [rotki.task_supervisor.spawn_and_track(
            method=lambda: time.sleep(0.1),
            after_seconds=None,
            task_name='Lol kek',
            exception_is_error=True,
        )]

    with (
        spawn_patch as patched,
        patch.object(
            rotki.task_manager,
            'query_balances',
            side_effect=blocking_balance_query,
        ) as query_balances,
    ):
        rotki.task_manager.potential_tasks = [rotki.task_manager._maybe_update_snapshot_balances]
        rotki.task_manager.schedule()
        assert task_started.wait(timeout=5) is True
        rotki.task_manager.schedule()
        assert patched.call_count == 1
        assert rotki.task_manager.running_tasks.keys() == {
            rotki.task_manager._maybe_update_snapshot_balances,
        }

        rotki.task_manager.potential_tasks = [simple_task]
        rotki.task_manager.schedule()
        assert patched.call_count == 2
        assert rotki.task_manager.running_tasks.keys() == {
            rotki.task_manager._maybe_update_snapshot_balances,
            simple_task,
        }
        wait(rotki.task_manager.running_tasks[simple_task])
        rotki.task_manager.potential_tasks = []
        rotki.task_manager.schedule()
        assert rotki.task_manager.running_tasks.keys() == {
            rotki.task_manager._maybe_update_snapshot_balances,
        }

        allow_task_to_finish.set()
        wait(rotki.task_manager.running_tasks[rotki.task_manager._maybe_update_snapshot_balances])
        rotki.task_manager.schedule()
        assert rotki.task_manager.running_tasks == {}
        query_balances.assert_called_once_with(
            requested_save_data=True,
            save_despite_errors=False,
            timestamp=None,
            ignore_cache=True,
        )


def test_should_run_periodic_task(database: DBHandler) -> None:
    """
    Check that should_run_periodic_task correctly reads the key_value_cache when they have been
    set and where the database doesn't have them yet.
    """
    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        refresh_period=DATA_UPDATES_REFRESH,
    ) is True

    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?)',
            (DBCacheStatic.LAST_DATA_UPDATES_TS.value, str(ts_now())),
        )

    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        refresh_period=DATA_UPDATES_REFRESH,
    ) is False

    # Trigger that the function returns true by having an old timestamp
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE key_value_cache SET value=? WHERE NAME=?',
            (str(ts_now() - DATA_UPDATES_REFRESH), DBCacheStatic.LAST_DATA_UPDATES_TS.value),
        )

    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        refresh_period=DATA_UPDATES_REFRESH,
    ) is True


def test_should_run_periodic_task_cached_timestamps(database: DBHandler) -> None:
    """When the key is present in the prefetched timestamps map its value is used (over the DB);
    when it is missing we fall back to a single DB read."""
    old_ts = str(ts_now() - DATA_UPDATES_REFRESH * 2)  # value stored in the DB -> would say "run"
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?)',
            (DBCacheStatic.LAST_DATA_UPDATES_TS.value, old_ts),
        )

    # the prefetch helper reads the stored value
    assert prefetch_scheduler_task_timestamps(database) == {DBCacheStatic.LAST_DATA_UPDATES_TS.value: old_ts}  # noqa: E501

    # a recent value in the cache map wins over the (old) DB value -> should not run
    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        refresh_period=DATA_UPDATES_REFRESH,
        cached_timestamps={DBCacheStatic.LAST_DATA_UPDATES_TS.value: str(ts_now())},
    ) is False

    # key absent from the cache map -> falls back to the DB read (old ts -> should run)
    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DATA_UPDATES_TS,
        refresh_period=DATA_UPDATES_REFRESH,
        cached_timestamps={},
    ) is True


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_cancel_running_tx_query_tasks(rotkehlchen_api_server, ethereum_accounts):
    """Test that using maybe_cancel_running_tx_query_tasks cooperatively stops the running tasks

    Also test that if called two times without a schedule() in between, no KeyErrors happen.
    These used to happen before a fix was introduced since the killed greenlet
    was not removed from the tx_query_task_greenlets and/or api_tasks.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    address = ethereum_accounts[0]
    rotki.task_manager.potential_tasks = [rotki.task_manager._maybe_query_evm_transactions]
    eth_manager = rotki.chains_aggregator.get_chain_manager(SupportedBlockchain.ETHEREUM)

    def patched_address_query_transactions(address, start_ts, end_ts):  # pylint: disable=unused-argument
        while True:  # busy wait :D just for the test
            cancellable_sleep(1)  # dies here with TaskCancelledError when cancelled

    query_patch = patch.object(
        eth_manager.transactions,
        'single_address_query_transactions',
        wraps=patched_address_query_transactions,
    )

    with query_patch:
        rotki.task_manager.schedule()  # Schedule the query
        greenlet = rotki.task_manager.running_tasks[rotki.task_manager._maybe_query_evm_transactions][0]  # noqa: E501
        assert greenlet.dead is False
        assert 'Query ethereum transaction' in greenlet.task_name
        # Running it twice to see it's handled properly and dead greenlet does not raise KeyErrors
        rotki.maybe_cancel_running_tx_query_tasks(SupportedBlockchain.ETHEREUM, [address])
        assert greenlet.dead is True
        rotki.maybe_cancel_running_tx_query_tasks(SupportedBlockchain.ETHEREUM, [address])
        assert greenlet.dead is True

        # Do a reschedule to see that this clears running greenlets
        rotki.task_manager.potential_tasks = []
        rotki.task_manager.schedule()
        assert len(rotki.task_manager.running_tasks) == 0


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_maybe_cancel_tx_query_tasks_all_accounts_refresh(
        rotkehlchen_api_server,
        ethereum_accounts,
):
    """Test that an api transactions refresh task without specific accounts (refresh all)
    is cancelled when one of the tracked addresses is removed, instead of raising a
    TypeError on the None accounts kwarg which made account removal fail."""
    rest_api = rotkehlchen_api_server.rest_api
    rotki = rest_api.rotkehlchen

    def blocking_refresh(**kwargs):  # pylint: disable=unused-argument
        while True:  # busy wait :D just for the test
            cancellable_sleep(1)  # dies here with TaskCancelledError when cancelled

    with patch.object(
        rest_api.transactions_service,
        'refresh_transactions',
        side_effect=blocking_refresh,
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={'async_query': True},  # no accounts given: refresh all tracked accounts
        )
        task_id = assert_ok_async_response(response)
        greenlet = next(g for g in rotki.api_tasks if g.task_id == task_id)
        time.sleep(.1)  # give the task a chance to start
        assert greenlet.dead is False
        rotki.maybe_cancel_running_tx_query_tasks(
            blockchain=SupportedBlockchain.ETHEREUM,
            addresses=[ethereum_accounts[0]],
        )
        assert greenlet.dead is True


@pytest.mark.parametrize('ethereum_accounts', [[
    '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
    '0x9531C059098e3d194fF87FebB587aB07B30B1306',
    '0x706A70067BE19BdadBea3600Db0626859Ff25D74',
]])
@pytest.mark.parametrize('ethereum_modules', [['eth2']])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_query_ethereum_withdrawals(task_manager, ethereum_accounts):
    task_manager.potential_tasks = [task_manager._maybe_query_withdrawals]
    eth2 = task_manager.chains_aggregator.get_module('eth2')
    with task_manager.database.user_write() as cursor:
        # Add an active and an exited validator, and also leave one address with no validators
        DBEth2(task_manager.database).add_or_update_validators(cursor, [
            ValidatorDetails(validator_index=1, public_key=Eth2PubKey('0xfoo1'), withdrawal_address=ethereum_accounts[0], validator_type=ValidatorType.DISTRIBUTING),  # noqa: E501
            ValidatorDetails(validator_index=2, public_key=Eth2PubKey('0xfoo2'), withdrawal_address=ethereum_accounts[1], validator_type=ValidatorType.DISTRIBUTING, exited_timestamp=Timestamp(1730000000)),  # noqa: E501
        ])

    def maybe_run_task(
            expected_call_count: int,
            expected_addresses: list[ChecksumEvmAddress],
    ) -> None:
        queried_addresses = []

        def mock_get_withdrawals(address, *args, **kwargs) -> set:
            """Assert that addresses queried matches the expected addresses."""
            queried_addresses.append(address)
            return set()

        with (
            patch.object(
                eth2.ethereum.etherscan,
                'get_withdrawals',
                side_effect=mock_get_withdrawals,
            ) as get_withdrawals_mock,
            patch.object(
                eth2,
                'detect_exited_validators',
                side_effect=lambda *args, **kwargs: None,
            ),
            patch.object(
                eth2.ethereum,
                'maybe_timestamp_to_block_range',
                return_value=('blocks', 0, 19000000),
            ),
        ):
            task_manager.schedule()
            wait(task_manager.task_supervisor.tasks)
            assert get_withdrawals_mock.call_count == expected_call_count
            assert queried_addresses == expected_addresses

    # Both addresses with validators should be queried initially
    maybe_run_task(expected_call_count=2, expected_addresses=ethereum_accounts[:2])
    # Shouldn't run now since all addresses are recently queried.
    maybe_run_task(expected_call_count=0, expected_addresses=[])

    # Move time into the future.
    with freeze_time(datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=HOUR_IN_SECONDS * 5)):  # noqa: E501
        # Only the address with an active validator should be queried.
        maybe_run_task(expected_call_count=1, expected_addresses=[ethereum_accounts[0]])


@pytest.mark.parametrize('ethereum_accounts', [['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12']])
@pytest.mark.parametrize('ethereum_modules', [['eth2']])
@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_query_produced_blocks(task_manager, ethereum_accounts):
    task_manager.potential_tasks = [task_manager._maybe_query_produced_blocks]
    original_get_and_store_blocks = task_manager.chains_aggregator.beaconchain._get_and_store_produced_blocks  # noqa: E501
    with task_manager.database.user_write() as cursor:
        # Add both an active and an exited validator
        DBEth2(task_manager.database).add_or_update_validators(cursor, [
            ValidatorDetails(validator_index=1, public_key=Eth2PubKey('0xfoo1'), withdrawal_address=ethereum_accounts[0], validator_type=ValidatorType.DISTRIBUTING),  # noqa: E501
            ValidatorDetails(validator_index=2, public_key=Eth2PubKey('0xfoo2'), withdrawal_address=ethereum_accounts[0], validator_type=ValidatorType.DISTRIBUTING, exited_timestamp=Timestamp(1730000000)),  # noqa: E501
        ])

    def maybe_run_task(expected_call_count: int, expected_indices: list[int]) -> None:

        def mock_get_blocks(indices: list[int], update_cache: bool = True, **kwargs: Any) -> None:
            """Assert that both validators are queried."""
            assert indices == expected_indices
            original_get_and_store_blocks(indices=indices, update_cache=update_cache, **kwargs)

        with (
            patch.object(
                task_manager.chains_aggregator.beaconchain,
                '_get_and_store_produced_blocks',
                side_effect=mock_get_blocks,
            ) as get_blocks_mock,
            patch.object(
                task_manager.chains_aggregator.beaconchain,
                '_query_chunked_endpoint_with_cursor_pagination',
                side_effect=lambda *args, **kwargs: [],
            ),
        ):
            task_manager.schedule()
            wait(task_manager.task_supervisor.tasks)  # wait for any scheduled task to finish
            assert get_blocks_mock.call_count == expected_call_count

    # Both validators should be queried initially
    maybe_run_task(expected_call_count=1, expected_indices=[1, 2])
    # Shouldn't run now since all indices are recently queried.
    maybe_run_task(expected_call_count=0, expected_indices=[])

    # Move time into the future.
    with freeze_time(datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=WEEK_IN_SECONDS)):  # noqa: E501
        # Should only query the active validator
        maybe_run_task(expected_call_count=1, expected_indices=[1])


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_detect_new_spam_tokens(
        task_manager: TaskManager,
        database: DBHandler,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that the task updating the list of known spam assets works correctly"""
    token = EvmToken.initialize(  # add a token that will be detected as spam
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name='$ vanityeth.org ($ vanityeth.org)',
        symbol='VANITYTOKEN',
    )
    globaldb.add_asset(asset=token)

    task_manager.potential_tasks = [task_manager._maybe_detect_new_spam_tokens]
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_detect_new_spam_tokens])  # wait for the task to finish since it might context switch while running  # noqa: E501

    updated_token = EvmToken(token.identifier)
    assert updated_token.protocol == SPAM_PROTOCOL
    with database.conn.read_ctx() as cursor:
        assert token.identifier in database.get_ignored_asset_ids(cursor=cursor)
        cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            (DBCacheStatic.LAST_SPAM_ASSETS_DETECT_KEY.value,),
        )
        assert deserialize_timestamp(cursor.fetchone()[0]) - ts_now() < 2  # saved timestamp should be recent  # noqa: E501


@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306']])
def test_maybe_detect_new_tokens_filters_events(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """Regression test for the detection query filters ending up in the LEFT JOIN's
    ON clause where they filtered nothing. Ignored assets and events older than the
    last balance save must not mark tokens as detected."""
    detected_token, ignored_token, old_token = tokens = [EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name=f'Detection test token {idx}',
        symbol=f'DTECT{idx}',
        decimals=18,
    ) for idx in range(3)]
    tokens.append(erc1155_token := EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        name='Detection test erc1155',
        symbol='DTECT1155',
        decimals=0,
        collectible_id='7',
    ))
    for token in tokens:
        globaldb.add_asset(asset=token)

    last_save_ts = Timestamp(ts_now() - HOUR_IN_SECONDS)
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(
            write_cursor=write_cursor,
            asset_identifiers=[token.identifier for token in tokens],
        )
        database.add_multiple_location_data(write_cursor=write_cursor, location_data=[
            LocationData(time=last_save_ts, location=LOCATION_TOTAL, usd_value='100'),
        ])
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=ignored_token)
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(timestamp * 1000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=token,
            amount=ONE,
            location_label=ethereum_accounts[0],
        ) for token, timestamp in (
            (detected_token, last_save_ts + 60),  # after the last save -> detected
            (ignored_token, last_save_ts + 60),  # ignored asset -> skipped
            (old_token, last_save_ts - 3600),  # before the last save -> skipped
            (erc1155_token, last_save_ts + 60),  # needs a check in the chain -> skipped
        )])

    maybe_detect_new_tokens(database)
    with database.conn.read_ctx() as cursor:
        assert database.get_tokens_for_address(
            cursor=cursor,
            address=ethereum_accounts[0],
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )[0] == [detected_token]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
def test_detect_tokens_from_decoded_events(
        database: DBHandler,
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
) -> None:
    """Tokens received in decoded events older than the last balance snapshot are cached if
    the event has a counterparty or the transaction was sent by a tracked account, and for
    erc721 only if the account still owns the specific token id. Position 61913 belongs to
    the same collection as the owned 61912 but to another account, so a positive collection
    balance must not be enough to cache it."""
    owned_nft, transferred_nft = (get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869'),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC721,
        collectible_id=collectible_id,
    ) for collectible_id in ('61912', '61913'))
    protocol_token, user_sent_token, spam_token = (get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ARBITRUM_ONE,
        name=name,
        symbol=name,
        decimals=18,
    ) for name in ('PROTO', 'SENT', 'SPAM'))
    with database.user_write() as write_cursor:  # snapshot newer than all the events
        database.add_multiple_location_data(write_cursor=write_cursor, location_data=[
            LocationData(time=ts_now(), location=LOCATION_TOTAL, usd_value='1'),
        ])
        DBEvmTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=(user_sent_tx := make_evm_tx_hash()),
                chain_id=ChainID.ARBITRUM_ONE,
                timestamp=Timestamp(1700000000),
                block_number=1,
                from_address=(user_address := arbitrum_one_accounts[0]),
                to_address=make_evm_address(),
                value=0,
                gas=1,
                gas_price=1,
                gas_used=1,
                input_data=b'',
                nonce=0,
            )],
            relevant_address=user_address,
        )

    events = [EvmEvent(
        tx_ref=tx_ref,
        sequence_index=idx,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=asset,
        amount=ONE,
        location_label=user_address,
        counterparty=counterparty,
    ) for idx, (asset, counterparty, tx_ref) in enumerate((
        (owned_nft, 'uniswap-v4', make_evm_tx_hash()),
        (transferred_nft, 'uniswap-v4', make_evm_tx_hash()),
        (protocol_token, 'uniswap-v4', make_evm_tx_hash()),
        (protocol_token, 'uniswap-v4', make_evm_tx_hash()),  # duplicated events are deduplicated
        (user_sent_token, None, user_sent_tx),  # no counterparty but sent by the user -> cached
        (spam_token, None, make_evm_tx_hash()),  # no counterparty, sent by others -> skipped
    ))]
    detect_tokens_from_decoded_events(
        database=database,
        evm_inquirer=arbitrum_one_inquirer,
        events=events,
    )

    def assert_cached_tokens() -> None:
        with database.conn.read_ctx() as cursor:
            assert set(database.get_tokens_for_address(
                cursor=cursor,
                address=user_address,
                blockchain=SupportedBlockchain.ARBITRUM_ONE,
                token_exceptions=set(),
            )[0] or []) == {owned_nft, protocol_token, user_sent_token}

    assert_cached_tokens()
    # re-decoding only re-checks the ownership of the nfts that are not cached yet, and a
    # failed check neither drops the valid cached tokens nor caches the transferred nft
    with patch.object(
        arbitrum_one_inquirer,
        'multicall_2',
        return_value=[(False, b'')],
    ) as multicall_mock:
        detect_tokens_from_decoded_events(
            database=database,
            evm_inquirer=arbitrum_one_inquirer,
            events=events,
        )

    assert multicall_mock.call_count == 1
    assert len(multicall_mock.call_args.kwargs['calls']) == 1
    assert_cached_tokens()


@pytest.mark.parametrize('number_of_arbitrum_one_accounts', [2])
@pytest.mark.parametrize('event_type', [HistoryEventType.RECEIVE, HistoryEventType.TRANSFER])
def test_detect_erc1155_from_decoded_events(
        database: DBHandler,
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        event_type: HistoryEventType,
) -> None:
    """Cache an ERC1155 token only for the recipient and only if it still has some of it.
    A failed check does not cache it, and it can be checked again later."""
    sender, recipient = arbitrum_one_accounts
    held, sold, reverting = tokens = [get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC1155,
        collectible_id=collectible_id,
    ) for collectible_id in ('1', '2', '3')]
    events = [EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ARBITRUM_ONE,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=token,
        amount=ONE,
        location_label=sender if event_type == HistoryEventType.TRANSFER else recipient,
        address=recipient if event_type == HistoryEventType.TRANSFER else make_evm_address(),
    ) for token in tokens]
    answers = {
        held.evm_address: (True, (4).to_bytes(32)),
        sold.evm_address: (True, bytes(32)),
        reverting.evm_address: (False, b''),
    }
    for side_effect, expected in (
        (RemoteError('down', cause=FailureCause.NETWORK), []),
        (lambda calls, **_kwargs: [answers[contract] for contract, _ in calls], [held]),
    ):
        with patch.object(arbitrum_one_inquirer, 'multicall_2', side_effect=side_effect):
            detect_tokens_from_decoded_events(
                database=database,
                evm_inquirer=arbitrum_one_inquirer,
                events=events,
            )
        with database.conn.read_ctx() as cursor:
            assert (database.get_tokens_for_address(
                cursor=cursor,
                address=recipient,
                blockchain=SupportedBlockchain.ARBITRUM_ONE,
                token_exceptions=set(),
            )[0] or []) == expected
            assert not database.get_cached_token_ids(
                cursor=cursor,
                address=sender,
                chain_id=ChainID.ARBITRUM_ONE,
                token_ids=[token.identifier for token in tokens],
            )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xf296Ec073248026F38289D604A118B6938eA208B']])
def test_decoding_does_not_cache_transferred_nft(
        database: DBHandler,
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
) -> None:
    """Decoding a mint of an nft that was later transferred away must not cache it even
    without a balance snapshot, where every decoded event is newer than the last save.
    The account still owns position 5714043 of the same collection, so only the ownerOf
    check of the decoded token id can tell that 5713988 is no longer owned."""
    with database.conn.read_ctx() as cursor:
        assert database.get_last_balance_save_time(cursor) == 0

    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=deserialize_evm_tx_hash('0x00c248c6090b2f59322fae914313069cdb98b1dfcbc073e44f5a116f1f90015c'),
    )
    transferred_nft = EvmToken('eip155:42161/erc721:0xC36442b4a4522E871399CD717aBDD847Ab11FE88/5713988')  # noqa: E501
    assert any(  # the decoded mint is a receive of the position by the account
        event.asset == transferred_nft and
        event.location_label == (user_address := arbitrum_one_accounts[0]) and
        event.maybe_get_direction() == EventDirection.IN
        for event in events
    )
    with database.conn.read_ctx() as cursor:
        assert transferred_nft not in (database.get_tokens_for_address(
            cursor=cursor,
            address=user_address,
            blockchain=SupportedBlockchain.ARBITRUM_ONE,
            token_exceptions=set(),
        )[0] or [])


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_tasks_dont_schedule_if_no_eth_address(task_manager: TaskManager) -> None:
    """Test that we don't execute extra logic in tasks if no ethereum address is tracked"""
    task_manager.should_schedule = True
    with (  # if we get to should_update_protocol_cache it means check did not work
        patch('rotkehlchen.chain.ethereum.utils.should_update_protocol_cache') as mocked_func,
    ):
        task_manager.potential_tasks = [task_manager._maybe_update_ilk_cache]
        task_manager.schedule()
        if len(task_manager.running_tasks) != 0:
            # this should not take long. Otherwise a long running task ran
            tasks = task_manager.running_tasks[task_manager._maybe_update_ilk_cache]
            wait(tasks, timeout=5)
            assert all(x.dead for x in tasks), 'a long running task ran'
        assert mocked_func.call_count == 0


@pytest.mark.parametrize('vcr_cassette_name', ['test_update_lending_protocol_tokens'])
@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('gnosis_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('scroll_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('arbitrum_one_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('polygon_pos_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='merkle', endpoint='https://eth.merkle.io', owned=True, blockchain=SupportedBlockchain.ETHEREUM), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('gnosis_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='gnosis', endpoint='https://1rpc.io/gnosis', owned=True, blockchain=SupportedBlockchain.GNOSIS), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('polygon_pos_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='polygon', endpoint='https://polygon.drpc.org', owned=True, blockchain=SupportedBlockchain.POLYGON_POS), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('base_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='llama', endpoint='https://base.llamarpc.com', owned=True, blockchain=SupportedBlockchain.BASE), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('arbitrum_one_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='meow', endpoint='https://arbitrum.meowrpc.com', owned=True, blockchain=SupportedBlockchain.ARBITRUM_ONE), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('optimism_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='mainnet-optimism', endpoint='https://mainnet.optimism.io', owned=True, blockchain=SupportedBlockchain.OPTIMISM), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('scroll_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='scroll', endpoint='https://rpc.scroll.io', owned=True, blockchain=SupportedBlockchain.SCROLL), active=True, weight=ONE),)])  # noqa: E501
def test_update_lending_protocol_underlying_assets_task(
        task_manager: TaskManager,
        globaldb: GlobalDBHandler,
        vcr_cassette_name,  # pylint: disable=unused-argument
        allow_gnosis_etherscan: None,
) -> None:
    """Test that the periodic task that updates underlying assets
    for lending protocols (Aave V3 and Spark) in globaldb works
    """
    aave_v3_expected = (
        (ChainID.ETHEREUM, '0xdF7f48892244C6106EA784609f7de10AB36F9c7e', '0x6c3ea9036406852006290770BEdFcAbA0e23A0e8'),  # noqa: E501
        (ChainID.ETHEREUM, '0x18eFE565A5373f430e2F809b97De30335B3ad96A', '0x40D16FC0246aD3160Ccc09B8D0D3A2cD28aE6C2f'),  # noqa: E501
        (ChainID.ETHEREUM, '0x102633152313C81cD80419b6EcF66d14Ad68949A', '0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'),  # noqa: E501
        (ChainID.ETHEREUM, '0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c', '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),  # noqa: E501
        (ChainID.OPTIMISM, '0x38d693cE1dF5AaDF7bC62595A37D667aD57922e5', '0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85'),  # noqa: E501
        (ChainID.OPTIMISM, '0xf329e36C7bF6E5E86ce2150875a84Ce77f477375', '0x76FB31fb4af56892A25e32cFC43De717950c9278'),  # noqa: E501
        (ChainID.POLYGON_POS, '0xA4D94019934D8333Ef880ABFFbF2FDd611C762BD', '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359'),  # noqa: E501
        (ChainID.POLYGON_POS, '0xf329e36C7bF6E5E86ce2150875a84Ce77f477375', '0xD6DF932A45C0f255f85145f286eA0b292B21C90B'),  # noqa: E501
        (ChainID.ARBITRUM_ONE, '0x6533afac2E7BCCB20dca161449A13A32D391fb00', '0x912CE59144191C1204E64559FE8253a0e49E6548'),  # noqa: E501
        (ChainID.ARBITRUM_ONE, '0x38d693cE1dF5AaDF7bC62595A37D667aD57922e5', '0x17FC002b466eEc40DaE837Fc4bE5c67993ddBd6F'),  # noqa: E501
        (ChainID.BASE, '0x4e65fE4DbA92790696d040ac24Aa414708F5c0AB', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),  # noqa: E501
        (ChainID.BASE, '0x59dca05b6c26dbd64b5381374aAaC5CD05644C28', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),  # noqa: E501
        (ChainID.GNOSIS, '0xa818F1B57c201E092C4A2017A91815034326Efd1', '0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1'),  # noqa: E501
        (ChainID.GNOSIS, '0x23e4E76D01B2002BE436CE8d6044b0aA2f68B68a', '0x6C76971f98945AE98dD7d4DFcA8711ebea946eA6'),  # noqa: E501
        (ChainID.SCROLL, '0x1D738a3436A8C49CefFbaB7fbF04B660fb528CbD', '0x06eFdBFf2a14a7c8E15944D1F4A48F9F95F663A4'),  # noqa: E501
        (ChainID.SCROLL, '0xf301805bE1Df81102C957f6d4Ce29d2B8c056B2a', '0x5300000000000000000000000000000000000004'),  # noqa: E501
    )

    spark_expected = (
        (ChainID.ETHEREUM, '0x9985dF20D7e9103ECBCeb16a84956434B6f06ae8', '0xae78736Cd615f374D3085123A210448E74Fc6393'),  # noqa: E501
        (ChainID.ETHEREUM, '0x4197ba364AE6698015AE5c1468f54087602715b2', '0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599'),  # noqa: E501
        (ChainID.GNOSIS, '0xC9Fe2D32E96Bb364c7d29f3663ed3b27E30767bB', '0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),  # noqa: E501
        (ChainID.GNOSIS, '0x868ADfDf12A86422524EaB6978beAE08A0008F37', '0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),  # noqa: E501
        (ChainID.GNOSIS, '0x629D562E92fED431122e865Cc650Bc6bdE6B96b0', '0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1'),  # noqa: E501
    )
    original_find_missing_tokens = _find_missing_tokens

    def wrapped_find_missing_tokens(*args, **kwargs):
        """Sort the response of _find_missing_tokens to have the same order in cassettes"""
        output = list(original_find_missing_tokens(*args, **kwargs))
        output.sort()
        return output

    for counterparty in (CPT_AAVE_V3, CPT_SPARK):
        expected_result = aave_v3_expected if counterparty == CPT_AAVE_V3 else spark_expected
        # check the aave v3 like underlying assets table in globaldb before running the task
        with globaldb.conn.write_ctx() as write_cursor:
            write_cursor.execute(  # remove all the aave-v3 like tokens
                'DELETE FROM assets WHERE identifier IN '
                '(SELECT identifier FROM evm_tokens WHERE protocol = ?);',
                (counterparty,),
            )
            assert write_cursor.execute(
                'SELECT COUNT(*) FROM evm_tokens WHERE protocol = ?;', (counterparty,),
            ).fetchone()[0] == 0

        task_to_run = (
            task_manager._maybe_update_aave_v3_underlying_assets
            if counterparty == CPT_AAVE_V3
            else task_manager._maybe_update_spark_underlying_assets
        )
        task_manager.potential_tasks = [task_to_run]

        with patch(
            'rotkehlchen.tasks.assets._find_missing_tokens',
            new=wrapped_find_missing_tokens,
        ):
            task_manager.schedule()
            wait(task_manager.running_tasks[task_to_run])  # wait for the task to finish since it might context switch while running  # noqa: E501

        # check the aave v3 like underlying assets table in globaldb after running the task
        with globaldb.conn.read_ctx() as write_cursor:
            assert write_cursor.execute(
                'SELECT COUNT(*) FROM evm_tokens WHERE protocol = ?;',
                (counterparty,),
            ).fetchone()[0] > 0
            assert write_cursor.execute(
                'SELECT COUNT(*) FROM underlying_tokens_list WHERE parent_token_entry IN '
                '(SELECT identifier FROM evm_tokens WHERE protocol = ?);',
                (counterparty,),
            ).fetchone()[0] > 0

        # test some specific tokens for all the supported chains
        for chain_id, token_address, underlying_token_address in expected_result:
            assert (db_token := globaldb.get_evm_token(
                address=string_to_evm_address(token_address),
                chain_id=chain_id,
            )) is not None, f'Expected token {token_address} but it does not exist'

            if counterparty == CPT_AAVE_V3:
                if db_token.evm_address == '0xdF7f48892244C6106EA784609f7de10AB36F9c7e':
                    assert (
                        db_token.name == 'Aave Ethereum EtherFi PYUSD' and
                        db_token.symbol == 'aEthEtherFiPYUSD' and
                        db_token.decimals == 6
                    )
                elif db_token.evm_address == '0xf301805bE1Df81102C957f6d4Ce29d2B8c056B2a':
                    assert (
                        db_token.name == 'Aave Scroll WETH' and
                        db_token.symbol == 'aScrWETH' and
                        db_token.decimals == 18
                    )
            elif counterparty == CPT_SPARK:
                if db_token.evm_address == '0x9985dF20D7e9103ECBCeb16a84956434B6f06ae8':
                    assert (
                        db_token.name == 'Spark rETH' and
                        db_token.symbol == 'sprETH' and
                        db_token.decimals == 18
                    )
                elif db_token.evm_address == '0x4197ba364AE6698015AE5c1468f54087602715b2':
                    assert (
                        db_token.name == 'Spark WBTC' and
                        db_token.symbol == 'spWBTC' and
                        db_token.decimals == 8
                    )

            assert (UnderlyingToken(
                address=string_to_evm_address(underlying_token_address),
                token_kind=TokenKind.ERC20,
                weight=ONE,
            ),) == db_token.underlying_tokens

        flags_map = globaldb.get_asset_ids_with_flags((
            AssetFlag.ACCRUING_INTEREST_SUPPLY,
            AssetFlag.ACCRUING_INTEREST_DEBT,
            AssetFlag.UNSUPPORTED_INTEREST,
        ))
        with globaldb.conn.read_ctx() as cursor:
            protocol_tokens = cursor.execute(
                'SELECT et.identifier, cad.symbol FROM evm_tokens AS et '
                'JOIN common_asset_details AS cad ON cad.identifier = et.identifier '
                'WHERE et.protocol = ?',
                (counterparty,),
            ).fetchall()

        supply_count = variable_debt_count = stable_debt_count = 0
        for identifier, symbol in protocol_tokens:
            if symbol.startswith('variableDebtEth') and symbol.endswith('GHO'):
                assert identifier in flags_map[AssetFlag.UNSUPPORTED_INTEREST]
            elif symbol.startswith('variableDebt'):
                assert identifier in flags_map[AssetFlag.ACCRUING_INTEREST_DEBT]
                variable_debt_count += 1
            elif symbol.startswith('stableDebt'):
                assert identifier in flags_map[AssetFlag.UNSUPPORTED_INTEREST]
                stable_debt_count += 1
            else:
                assert identifier in flags_map[AssetFlag.ACCRUING_INTEREST_SUPPLY]
                supply_count += 1

        assert supply_count > 0
        assert variable_debt_count > 0
        assert stable_debt_count > 0

        with task_manager.database.conn.read_ctx() as cursor:
            cache_key = (
                DBCacheStatic.LAST_AAVE_V3_ASSETS_UPDATE
                if counterparty == CPT_AAVE_V3
                else DBCacheStatic.LAST_SPARK_ASSETS_UPDATE
            )
            assert task_manager.database.get_static_cache(
                cursor=cursor,
                name=cache_key,
            ) is not None

        assert len(task_manager.database.msg_aggregator.rotki_notifier.messages) == 0  # type: ignore[union-attr]  # rotki_notifier is MockRotkiNotifier


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.freeze_time('2023-04-16 22:31:11 GMT')
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_send_ws_calendar_reminder(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
        legacy_messages_via_websockets: bool,  # pylint: disable=unused-argument
        freezer,
) -> None:
    """
    Test that reminders work correctly by:
    - Checking we get notifications.
    - Checking that older reminders for the same event are deleted.
    - Checking that unacknowledged reminders remain in the database.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    task_manager = rotki.task_manager
    assert task_manager is not None

    calendar_db = DBCalendar(database)
    for row in (
        ('Event without reminder', 'event with no reminder', 1713103499),  # 14/04/2024
        ('CRV unlock', 'Unlock date for CRV', 1713621899),  # 20/04/2024
        ('ENS renewal', 'renew yabir.eth', 1714399499),  # 29/04/2024
    ):
        calendar_db.create_calendar_entry(
            calendar=CalendarEntry(
                name=row[0],
                description=row[1],
                timestamp=Timestamp(row[2]),
                counterparty=None,
                address=None,
                blockchain=None,
                color=None,
                auto_delete=False,
            ),
        )
    with database.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO calendar_reminders(event_id, secs_before) VALUES (?, ?)',
            [
                (2, WEEK_IN_SECONDS),  # 13/04/2024
                (2, DAY_IN_SECONDS * 2),  # Added a second reminder for event 2
                (3, DAY_IN_SECONDS * 5),  # 24/04/2024
            ],
        )

    task_manager.potential_tasks = [task_manager._maybe_trigger_calendar_reminder]
    task_manager.schedule()
    if len(task_manager.running_tasks):
        wait(task_manager.running_tasks[task_manager._maybe_trigger_calendar_reminder])  # wait for the task to finish since it might context switch while running  # noqa: E501
    assert websocket_connection.messages_num() == 0

    # move the timestamp to trigger the first event and the event without reminder
    freezer.move_to(datetime.datetime(2024, 4, 19, 20, 0, 1, tzinfo=datetime.UTC))
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_trigger_calendar_reminder])  # wait for the task to finish since it might context switch while running  # noqa: E501
    websocket_connection.wait_until_messages_num(num=1, timeout=2)
    msg = websocket_connection.pop_message()
    assert msg == {
        'data': {
            'identifier': 2,
            'reminder': {
                'identifier': 2,
                'secs_before': DAY_IN_SECONDS * 2,
            },
            'name': 'CRV unlock',
            'description': 'Unlock date for CRV',
            'timestamp': 1713621899,
            'auto_delete': False,
        },
        'type': 'calendar_reminder',
    }

    # check that the older reminder for that event got deleted.
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM calendar_reminders WHERE event_id=2',
        ).fetchone()[0] == 1

    # move to the timestamp to trigger the second reminder. Even though we are after
    # the event, we should still get the notification
    freezer.move_to(datetime.datetime(2024, 5, 20, 20, 0, 1, tzinfo=datetime.UTC))
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_trigger_calendar_reminder])  # wait for the task to finish since it might context switch while running  # noqa: E501
    websocket_connection.wait_until_messages_num(num=2, timeout=5)
    msg = websocket_connection.pop_message()
    # first, we get the previous reminder since it was never acknowledged
    assert msg == {
        'data': {
            'identifier': 2,
            'reminder': {
                'identifier': 2,
                'secs_before': DAY_IN_SECONDS * 2,
            },
            'name': 'CRV unlock',
            'description': 'Unlock date for CRV',
            'timestamp': 1713621899,
            'auto_delete': False,
        },
        'type': 'calendar_reminder',
    }
    # the next websocket message will be the ens renewal reminder
    msg = websocket_connection.pop_message()
    assert msg == {
        'data': {
            'identifier': 3,
            'reminder': {
                'identifier': 3,
                'secs_before': DAY_IN_SECONDS * 5,
            },
            'name': 'ENS renewal',
            'description': 'renew yabir.eth',
            'timestamp': 1714399499,
            'auto_delete': False,
        },
        'type': 'calendar_reminder',
    }

    # ensure that we still have two reminders since they never got acknowledged
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM calendar_reminders').fetchone()[0] == 2


@pytest.mark.parametrize('max_tasks_num', [0])
@pytest.mark.parametrize('enable_priority_tasks', [True])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('use_function_scope_msg_aggregator', [True])
def test_priority_queue_runs_calendar_reminders_when_task_slots_full(
        task_manager: TaskManager,
) -> None:
    """Test that the calendar reminder check runs once from the priority queue even when
    the regular scheduler has no free task slots."""
    db_calendar = DBCalendar(task_manager.database)
    event_id = db_calendar.create_calendar_entry(CalendarEntry(
        name='Due reminder',
        description='Triggered from the priority queue',
        timestamp=ts_now(),
        counterparty=None,
        address=None,
        blockchain=None,
        color=None,
        auto_delete=False,
    ))
    with task_manager.database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO calendar_reminders(event_id, secs_before) VALUES (?, ?)',
            (event_id, DAY_IN_SECONDS),
        )

    regular_task = MagicMock(return_value=None)
    task_manager.potential_tasks = [regular_task]
    task_manager.should_schedule = True
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_trigger_calendar_reminder])

    assert regular_task.call_count == 0
    assert len(task_manager.priority_tasks_queue) == 0
    messages = task_manager.msg_aggregator.rotki_notifier.messages  # type: ignore[union-attr]  # rotki_notifier is MockRotkiNotifier
    assert len(messages) == 1
    assert messages[0].message_type == 'calendar_reminder'
    assert messages[0].data['identifier'] == event_id


@pytest.mark.parametrize('enable_priority_tasks', [True])
def test_priority_queue_respects_disabled_scheduling(task_manager: TaskManager) -> None:
    task_manager.should_schedule = False
    task_manager.schedule()

    assert [function.__name__ for function in task_manager.priority_tasks_queue] == [
        '_maybe_trigger_calendar_reminder',
    ]
    assert task_manager.running_tasks == {}


@pytest.mark.parametrize('max_tasks_num', [1])
def test_scheduler_runs_when_priority_queue_is_empty(task_manager: TaskManager) -> None:
    regular_task = MagicMock(return_value=None)
    task_manager.priority_tasks_queue.clear()
    task_manager.potential_tasks = [regular_task]
    task_manager.should_schedule = True

    task_manager.schedule()

    assert regular_task.call_count == 1


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.freeze_time('2023-04-16 22:31:11 GMT')
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_acknowledged_calendar_reminder_does_not_retrigger(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
        legacy_messages_via_websockets: bool,  # pylint: disable=unused-argument
        freezer,
) -> None:
    """Acknowledged reminders must not be re-sent on subsequent trigger cycles.

    Regression test: previously the trigger query ignored the `acknowledged`
    column, so reminders the user had dismissed kept reappearing.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    task_manager = rotki.task_manager
    assert task_manager is not None

    calendar_db = DBCalendar(database)
    calendar_db.create_calendar_entry(
        calendar=CalendarEntry(
            name='Bridge claim',
            description='Claim Optimism bridge deposit on Ethereum',
            timestamp=Timestamp(1713621899),  # 20/04/2024
            counterparty=None,
            address=None,
            blockchain=None,
            color=None,
            auto_delete=False,
        ),
    )
    calendar_db.create_reminder_entries([ReminderEntry(
        identifier=1,
        event_id=1,
        secs_before=0,
        acknowledged=False,
    )])

    freezer.move_to(datetime.datetime(2024, 4, 20, 20, 0, 1, tzinfo=datetime.UTC))
    task_manager.potential_tasks = [task_manager._maybe_trigger_calendar_reminder]
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_trigger_calendar_reminder])
    websocket_connection.wait_until_messages_num(num=1, timeout=2)
    websocket_connection.pop_message()

    calendar_db.update_reminder_entry(ReminderEntry(
        identifier=1,
        event_id=1,
        secs_before=0,
        acknowledged=True,
    ))

    freezer.move_to(datetime.datetime(2024, 4, 25, 20, 0, 1, tzinfo=datetime.UTC))
    task_manager.last_calendar_reminder_check = Timestamp(0)  # bypass 5-min throttle
    assert task_manager._maybe_trigger_calendar_reminder() is None
    assert task_manager.last_calendar_reminder_check != 0  # throttle set even on empty match
    assert websocket_connection.messages_num() == 0


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.freeze_time('2023-06-01 22:31:11 GMT')
@pytest.mark.parametrize('db_settings', [
    {'auto_delete_calendar_entries': False},
])
def test_calendar_entries_get_deleted(
        task_manager: TaskManager,
        freezer,
) -> None:
    """
    Tests the auto-deletion of calendar entries based on settings and reminder status:
    - Verifies entries are not deleted when auto_delete_calendar_entries is False
    - Confirms entries with auto_delete=True remain when their reminders are unacknowledged
    - Validates that entries with auto_delete=True are removed after their reminders are acknowledged
    """  # noqa: E501
    database = task_manager.database
    calendar_db = DBCalendar(database)
    calendar_id = calendar_db.create_calendar_entry(
        calendar=CalendarEntry(
            name='ENS renewal',
            description='renew yabir.eth',
            timestamp=Timestamp(1714399499),
            counterparty=None,
            address=None,
            blockchain=None,
            color=None,
            auto_delete=True,
        ),
    )
    calendar_db.create_calendar_entry(
        calendar=CalendarEntry(
            name='ENS renewal',
            description='renew hania.eth',
            timestamp=Timestamp(1714399499),
            counterparty=None,
            address=None,
            blockchain=None,
            color=None,
            auto_delete=False,
        ),
    )
    calendar_db.create_reminder_entries([ReminderEntry(
        identifier=1,
        event_id=calendar_id,
        secs_before=0,
        acknowledged=False,
    )])
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM calendar').fetchone()[0] == 2

    task_manager.potential_tasks = [task_manager._maybe_delete_past_calendar_events]
    task_manager.schedule()
    if len(task_manager.running_tasks):
        wait(task_manager.running_tasks[task_manager._maybe_delete_past_calendar_events])

    with database.conn.read_ctx() as cursor:  # event should be there because we don't delete due to the setting  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM calendar').fetchone()[0] == 2

    # change the setting and trigger the task again. Move the time to skip the task check
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            ('auto_delete_calendar_entries', str(True)),
        )
        CachedSettings().update_entry('auto_delete_calendar_entries', True)
    freezer.move_to(datetime.datetime(2024, 6, 4, 20, 0, 1, tzinfo=datetime.UTC))
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_delete_past_calendar_events])

    with database.conn.read_ctx() as cursor:  # the calendar should still be present as the reminder has not been acknowledged  # noqa: E501
        assert cursor.execute(
            'SELECT description FROM calendar',
        ).fetchall() == [('renew yabir.eth',), ('renew hania.eth',)]

    # acknowledge the reminder, move the time again and see that calendar entries that can be auto-deleted are removed  # noqa: E501
    freezer.move_to(datetime.datetime(2024, 6, 5, 20, 0, 1, tzinfo=datetime.UTC))
    calendar_db.update_reminder_entry(ReminderEntry(
            identifier=1,
            event_id=calendar_id,
            secs_before=0,
            acknowledged=True,
    ))
    task_manager.schedule()
    wait(task_manager.running_tasks[task_manager._maybe_delete_past_calendar_events])
    with database.conn.read_ctx() as cursor:  # events that are allowed to be deleted shouldn't be there anymore  # noqa: E501
        assert cursor.execute(
            'SELECT description FROM calendar',
        ).fetchall() == [('renew hania.eth',)]

    assert should_run_periodic_task(
        database=database,
        key_name=DBCacheStatic.LAST_DELETE_PAST_CALENDAR_EVENTS,
        refresh_period=DAY_IN_SECONDS,
    ) is False


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.freeze_time('2024-01-01 00:00:00 GMT')
@pytest.mark.parametrize('db_settings', [
    {'auto_create_calendar_reminders': False}, {'auto_create_calendar_reminders': True},
])
@pytest.mark.parametrize('ethereum_accounts', [['0xA01f6D0985389a8E106D3158A9441aC21EAC8D8c']])
@pytest.mark.parametrize('tx_hashes', [[
    deserialize_evm_tx_hash('0x4fdcd2632c6aa5549f884c9322943690e4f3c08e20a4dffe59e198ee737b54e8'),  # Register ENS  # noqa: E501
    deserialize_evm_tx_hash('0xd4fd01f50c3c86e7e119311d6830d975cf7d78d6906004d30370ffcbaabdff95'),  # Renew ENS  # noqa: E501
]])
def test_maybe_create_calendar_reminders(
        task_manager: TaskManager,
        ethereum_inquirer: EthereumInquirer,
        db_settings: dict[str, Any],
        tx_hashes: list[EVMTxHash],
        add_subgraph_api_key,  # pylint: disable=unused-argument
) -> None:
    """Test that creating calendar entries and reminders via a task works correctly."""
    database = task_manager.database
    calendar_db = DBCalendar(database)
    all_calendar_entries = calendar_db.query_calendar_entry(CalendarFilterQuery.make())
    assert all_calendar_entries['entries_total'] == 0

    for tx_hash in tx_hashes:
        get_decoded_events_of_transaction(
            evm_inquirer=ethereum_inquirer,
            tx_hash=tx_hash,
        )

    # Skip checking for airdrops since it would require extra mocking
    with patch('rotkehlchen.tasks.calendar.CalendarReminderCreator.maybe_create_airdrop_claim_reminder'):  # noqa: E501
        task_manager.potential_tasks = [task_manager._maybe_create_calendar_reminder]
        task_manager.schedule()
        if len(task_manager.running_tasks):
            wait(task_manager.running_tasks[task_manager._maybe_create_calendar_reminder])

    if db_settings['auto_create_calendar_reminders'] is False:
        assert calendar_db.query_calendar_entry(CalendarFilterQuery.make())['entries_total'] == 0
        return  # finish this test case because this setting will prevent creation of reminders

    new_calendar_entries = calendar_db.query_calendar_entry(CalendarFilterQuery.make())
    assert new_calendar_entries['entries_found'] == 1
    assert len(calendar_db.query_reminder_entry(
        event_id=new_calendar_entries['entries'][0].identifier,
    )['entries']) == 2  # Week before and day before

    with task_manager.database.conn.read_ctx() as cursor:
        assert (last_ran_ts := task_manager.database.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_CREATE_REMINDER_CHECK_TS,
        )) is not None and last_ran_ts - ts_now() < 5  # executed recently


def test_deadlock_logout(
        rotkehlchen_instance: Rotkehlchen,
        globaldb: GlobalDBHandler,  # pylint: disable=unused-argument
):
    """Test that a task cancelled at logout while holding packaged_db_lock through
    its context manager releases the lock itself when it dies at its next
    checkpoint. Logout must not force-release the lock: threads cannot die inside
    a with block without running its cleanup, so any holder at logout is a live
    thread, and stealing the lock from it would let the next session run e.g. an
    asset reset concurrently with the abandoned one."""
    task_manager = cast('TaskManager', rotkehlchen_instance.task_manager)
    task_manager.max_tasks_num = 10
    task_started = threading.Event()

    def task():
        """Task that holds the lock and dies at its next checkpoint on logout"""
        with GlobalDBHandler().packaged_db_lock:
            task_started.set()
            while True:
                cancellable_sleep(1)  # dies here with TaskCancelledError when cancelled

    def maybe_task():
        return [task_manager.task_supervisor.spawn_and_track(
            after_seconds=None,
            task_name='TEst',
            exception_is_error=True,
            method=task,
        )]

    # schedule the task and wait until it holds the lock
    task_manager.should_schedule = True
    task_manager.potential_tasks = [maybe_task]
    task_manager.schedule()
    assert task_started.wait(timeout=5) is True
    spawned_task = task_manager.running_tasks[maybe_task][0]

    # logout cancels the task and waits out the cancellation grace period
    rotkehlchen_instance.logout()
    assert spawned_task.dead is True

    # the dying task's context manager cleanup released the lock
    assert GlobalDBHandler().packaged_db_lock.acquire(timeout=5) is True
    GlobalDBHandler().packaged_db_lock.release()
    assert len(task_manager.running_tasks) == 0


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_snapshots_dont_happen_always(rotkehlchen_api_server: APIServer) -> None:
    """Regression test for an issue we had where the task for snapshots was
    creating a snapshot for each run of the background task.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    task_manager = cast('TaskManager', rotki.task_manager)

    task_manager.potential_tasks = [task_manager._maybe_update_snapshot_balances]
    task_manager.should_schedule = True

    query = 'SELECT COUNT(*) FROM timed_location_data'
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(query).fetchone()[0] == 0

        # Schedule the task and check that we got one snapshot.
        task_manager.schedule()
        wait(rotki.task_supervisor.tasks)
        assert cursor.execute(query).fetchone()[0] == 1

        # Schedule again. The job shouldn't run.
        task_manager.schedule()
        wait(rotki.task_supervisor.tasks)
        assert cursor.execute(query).fetchone()[0] == 1

        with patch(  # Force a new snapshot.
            'rotkehlchen.db.dbhandler.DBHandler.get_last_balance_save_time',
            return_value=Timestamp(0),
        ):
            time.sleep(1)  # wait for 1 second to save the next timestamp
            task_manager.last_balance_query_ts = Timestamp(0)  # reset last query timestamp
            task_manager.schedule()
            wait(rotki.task_supervisor.tasks)

        assert cursor.execute(query).fetchone()[0] == 2


@pytest.mark.parametrize('max_tasks_num', [5])
def test_failed_snapshot_waits_to_retry(rotkehlchen_api_server: APIServer) -> None:
    """Regression test for an issue where if the balance query failed,
    it would keep retrying over and over with no wait time.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    task_manager = rotki.task_manager
    assert task_manager is not None
    task_manager.potential_tasks = [task_manager._maybe_update_snapshot_balances]
    task_manager.should_schedule = True

    def mock_query_balances(**kwargs):
        """Raise RemoteError to simulate a failed balance snapshot."""
        raise RemoteError('failed', cause=FailureCause.NETWORK)

    with patch.object(
        target=rotki.chains_aggregator,
        attribute='query_balances',
        side_effect=mock_query_balances,
    ) as query_patch:
        # Schedule the task and check that we got one query_balances call
        task_manager.schedule()
        wait(rotki.task_supervisor.tasks)
        assert query_patch.call_count == 1

        # Schedule again - query_balances shouldn't get called a second time.
        task_manager.schedule()
        wait(rotki.task_supervisor.tasks)
        assert query_patch.call_count == 1

        # Move time into the future
        future_timestamp = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=WEEK_IN_SECONDS)  # noqa: E501
        with freeze_time(future_timestamp):
            # Schedule again - query_balances should get called a second time now.
            task_manager.schedule()
            wait(rotki.task_supervisor.tasks)
            assert query_patch.call_count == 2


@pytest.mark.parametrize('ethereum_accounts', [[
    '0xc37b40ABdB939635068d3c5f13E7faF686F03B65',  # delegated to L2
    '0x9531C059098e3d194fF87FebB587aB07B30B1306',  # delegated through vesting
    '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',  # did not delegate
]])
def test_graph_query_query_delegations(
        eth_transactions: EthereumTransactions,
        ethereum_accounts: list[ChecksumEvmAddress],
):
    """Check that log events for graph delegations are queried in chunks
    and we save the range queried correctly. Also ensures that only addresses
    that interacted with the L2 delegation are queried for logs.
    """
    dbevents, dbtx = DBHistoryEvents(eth_transactions.database), DBEvmTx(eth_transactions.database)
    contract_deployed_block = eth_transactions.evm_inquirer.contracts.contract(CONTRACT_STAKING).deployed_block  # noqa: E501
    normal_approved_adddres, vested_approved_address, target_block, mock_block_lapse = string_to_evm_address('0x7D91717579885BfCFec3Cb4B4C4fe71c1EedD4dE'), string_to_evm_address('0xdd9935e54332B4a33Ac72A68FD9Ab61e88e67E8F'), 20661371, 100_000  # noqa: E501
    for timestamp, user_address, approved_address in (
            (1, ethereum_accounts[0], normal_approved_adddres),
            (2, ethereum_accounts[1], vested_approved_address),
    ):
        with eth_transactions.database.user_write() as write_cursor:
            dbevents.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=(tx_hash := make_evm_tx_hash()),
                    sequence_index=1,
                    timestamp=TimestampMS(timestamp),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.APPROVE,
                    asset=A_GRT,
                    amount=ZERO,
                    location_label=user_address,
                    notes='Approve contract transfer',
                    counterparty=CPT_THEGRAPH,
                    address=approved_address,
                ),
            )

            dbtx.add_transactions(
                write_cursor=write_cursor,
                evm_transactions=[EvmTransaction(  # fake event used to extract the block number for the query of events  # noqa: E501
                    tx_hash=tx_hash,
                    chain_id=ChainID.ETHEREUM,
                    timestamp=Timestamp(timestamp),
                    block_number=contract_deployed_block + mock_block_lapse * timestamp,
                    from_address=user_address,
                    to_address=user_address,
                    value=0,
                    gas=35000,
                    gas_price=20000000000,
                    gas_used=30981,
                    input_data=b'',
                    nonce=1,
                )],
                relevant_address=user_address,
            )

    block_offset, address_check_counter = 0, 0

    def mock_get_logs(chain_id, contract_address, topics, from_block, to_block, existing_events):
        nonlocal block_offset, address_check_counter
        assert contract_address == CONTRACT_STAKING
        if from_block == 11546786:
            block_offset = 0
            match address_check_counter:
                case 0:  # check 1st address for user
                    assert topics[2] == f'0x000000000000000000000000{ethereum_accounts[0][2:].lower()}'  # noqa: E501
                case 1:  # check 1st address for delegator
                    assert topics[1] == f'0x000000000000000000000000{normal_approved_adddres[2:].lower()}'  # noqa: E501
                case 2:  # check 2nd address for user
                    assert topics[2] == f'0x000000000000000000000000{ethereum_accounts[1][2:].lower()}'  # noqa: E501
                case 3:  # check 2nd address for delegator, which would find the vested log
                    assert topics[1] == f'0x000000000000000000000000{vested_approved_address[2:].lower()}'  # noqa: E501

            address_check_counter += 1
        assert from_block == contract_deployed_block + mock_block_lapse + block_offset
        block_offset += to_block - from_block + 1
        return []

    with (
        patch('rotkehlchen.chain.evm.node_inquirer.EvmNodeInquirer.get_latest_block_number', return_value=target_block),  # noqa: E501
        patch.object(eth_transactions, '_graph_delegation_callback', wraps=eth_transactions._graph_delegation_callback) as callback_patch,  # noqa: E501
        # patch('rotkehlchen.externalapis.etherscan.Etherscan.get_logs', return_value=[]) as get_logs,  # noqa: E501
        patch('rotkehlchen.externalapis.etherscan.Etherscan.get_logs', wraps=mock_get_logs),
    ):
        eth_transactions.query_for_graph_delegation_txns(addresses=ethereum_accounts)
        assert callback_patch.call_count == 62  # math.ceil((target_block - from_block) / query_size) * 2  # noqa: E501
        with eth_transactions.database.conn.read_ctx() as cursor:
            for address in ethereum_accounts[:2]:
                assert eth_transactions.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.LAST_BLOCK_ID,
                    location=eth_transactions.evm_inquirer.chain_name,
                    location_name=LAST_GRAPH_DELEGATIONS,
                    account_id=address,
                ) == target_block

            # we expect two addresses and not all 3 tracked ones
            assert cursor.execute("SELECT COUNT(*) FROM key_value_cache WHERE name LIKE 'ethereum_GRAPH_DELEGATIONS%'").fetchone() == (2,)  # noqa: E501


COUNT_UNDECODED_TXS = (
    'rotkehlchen.chain.decoding.decoder.TransactionDecoder.count_undecoded_transactions'
)


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_maybe_decode_transactions(task_manager: TaskManager) -> None:
    task_manager.should_schedule = True
    task_manager.potential_tasks = [task_manager._maybe_decode_transactions]

    # When there are no transactions to decode we expect None
    with patch(COUNT_UNDECODED_TXS, return_value=0):
        result = task_manager._maybe_decode_transactions()
        assert result is None

    with (  # When there are Solana transactions to decode a greenlet should be spawned
        patch(COUNT_UNDECODED_TXS, return_value=5),
        patch(
            'rotkehlchen.tasks.manager.CHAINS_WITH_TRANSACTION_DECODERS',
            new=(SupportedBlockchain.SOLANA,),
        ),
    ):
        # the previous block marked solana clean; new work appearing in production always
        # goes through an invalidating DB write, so simulate that here
        task_manager.database.pending_txs_tracker.mark_decoding_dirty(SupportedBlockchain.SOLANA)
        result = task_manager._maybe_decode_transactions()
        assert result is not None and len(result) == 1


@pytest.mark.parametrize('max_tasks_num', [5])
@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_maybe_decode_transactions_checks_all_chains(task_manager: TaskManager) -> None:
    """Test that the decoding task is scheduled for a chain with undecoded transactions
    even when a chain checked before it has nothing to decode.

    Regression test for the loop returning None on the first chain with no pending
    work instead of continuing with the rest of the chains.
    """
    task_manager.should_schedule = True
    with (
        patch(
            'rotkehlchen.tasks.manager.CHAINS_WITH_TRANSACTION_DECODERS',
            new=(SupportedBlockchain.ETHEREUM, SupportedBlockchain.SOLANA),
        ),
        patch('rotkehlchen.tasks.manager.random.shuffle'),  # keep ethereum checked first
        patch(
            COUNT_UNDECODED_TXS,
            autospec=True,  # nothing on ethereum, solana has work
            side_effect=lambda decoder: 5 if decoder.chain_name == 'solana' else 0,
        ),
    ):
        result = task_manager._maybe_decode_transactions()
        assert result is not None and len(result) == 1


@pytest.mark.parametrize('max_tasks_num', [5])
def test_maybe_decode_transactions_skips_recently_clean_chain(task_manager: TaskManager) -> None:
    """A chain found to have nothing to decode must not be re-scanned on the next tick, and
    must be scanned again once an insert/redecode invalidates it.

    Guards the per-tick COUNT(DISTINCT) join scan from running every scheduler tick.
    """
    task_manager.should_schedule = True
    with (
        patch(
            'rotkehlchen.tasks.manager.CHAINS_WITH_TRANSACTION_DECODERS',
            new=(SupportedBlockchain.ETHEREUM,),
        ),
        patch(COUNT_UNDECODED_TXS, return_value=0) as count,  # nothing to decode
    ):

        assert task_manager._maybe_decode_transactions() is None
        assert count.call_count == 1  # scanned once, then marked clean

        assert task_manager._maybe_decode_transactions() is None
        assert count.call_count == 1, 'recently-clean chain should not be scanned again'

        # a new receipt / redecode invalidates the chain -> next tick scans again
        task_manager.database.pending_txs_tracker.mark_decoding_dirty(SupportedBlockchain.ETHEREUM)
        assert task_manager._maybe_decode_transactions() is None
        assert count.call_count == 2


def test_pending_txs_tracker_invalidated_on_db_writes(database: DBHandler) -> None:
    """The DB write paths that create pending work must invalidate the tracker, so the
    scheduler picks the work up on the next tick rather than only after the safety-net TTL.
    """
    tracker = database.pending_txs_tracker
    dbevmtx = DBEvmTx(database)
    now = ts_now()

    # adding a transaction (which has no receipt yet) marks the chain pending receipts
    tracker.mark_receipts_clean(SupportedBlockchain.ETHEREUM, now)
    tx = make_ethereum_transaction()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(write_cursor, [tx], relevant_address=None)
    assert tracker.should_scan_receipts(SupportedBlockchain.ETHEREUM, now) is True

    # adding its receipt marks the chain pending decoding
    tracker.mark_decoding_clean(SupportedBlockchain.ETHEREUM, now)
    with database.user_write() as write_cursor:
        dbevmtx.add_or_ignore_receipt_data(write_cursor, ChainID.ETHEREUM, {
            'transactionHash': tx.tx_hash.hex(),
            'type': '0x0',
            'status': 1,
            'contractAddress': None,
            'logs': [],
        })
    assert tracker.should_scan_decoding(SupportedBlockchain.ETHEREUM, now) is True


@pytest.mark.parametrize('max_tasks_num', [5])
def test_schedule_survives_failing_task_check(task_manager: TaskManager) -> None:
    """Test that a scheduling function raising during the schedule tick neither
    propagates out of schedule() nor prevents the remaining tasks from being checked.

    Regression test for the premium capabilities query in check_if_should_sync
    raising RemoteError through TaskManager.schedule() into the main loop,
    permanently killing the background task scheduler until app restart.
    """
    checked_after_failure = []

    def failing_check() -> None:
        raise RemoteError('rotki server unreachable', cause=FailureCause.NETWORK)

    def working_check() -> None:
        checked_after_failure.append(True)

    task_manager.potential_tasks = [failing_check, working_check]
    with patch('rotkehlchen.tasks.manager.random.shuffle'):  # keep the failing task first
        task_manager.schedule()

    assert checked_after_failure == [True]


def test_check_if_should_sync_survives_premium_errors() -> None:
    """Test that a remote/auth error when querying premium capabilities makes the
    db sync check return False instead of raising through the task scheduler.

    Regression test for the main loop greenlet dying on a transient premium
    server error (see test_schedule_survives_failing_task_check).
    """
    sync_manager = object.__new__(PremiumSyncManager)
    sync_manager.premium = MagicMock()
    for error in (RemoteError(
        'connection timeout',
        cause=FailureCause.NETWORK,
    ), PremiumAuthenticationError('key rejected')):
        sync_manager.premium.get_capabilities.side_effect = error
        # forced, so the check skips the setting and the hourly throttle, which need the DB
        with patch.object(sync_manager, '_record_upload_failure'):
            should_sync, reason = sync_manager.check_if_should_sync(force_upload=True)
        assert should_sync is False
        assert reason == f'Could not query your premium plan due to: {error!s}'


def test_stale_cost_basis_alone_is_processed_without_the_balances(
        task_manager: TaskManager,
) -> None:
    def set_cache(name: DBCacheStatic, value: int) -> None:
        with task_manager.database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (name.value, str(value)),
            )

    with task_manager.database.user_write() as write_cursor:  # left by the settings of the setup
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task:
        set_cache(DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, ts_now())
        # the cost basis was never processed
        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs['subject'] == {'operation': 'processing'}
        assert spawn_task.call_args.kwargs['skip_balances'] is True

        spawn_task.reset_mock()
        set_cache(DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS, ts_now())
        assert task_manager._maybe_process_historical_balances() is None
        set_cache(DBCacheStatic.STALE_COST_BASIS_FROM_TS, 5)  # left by a pass that just stopped
        assert task_manager._maybe_process_historical_balances() is None
        spawn_task.assert_not_called()

        # a change after the last pass, like another cost basis method, is picked up at once
        set_cache(DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS, ts_now() * 1000)
        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        set_cache(DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS, 0)

        set_cache(DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS, ts_now() - HOUR_IN_SECONDS)
        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs['skip_balances'] is True

        set_cache(DBCacheStatic.STALE_BALANCES_FROM_TS, 7)
        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        processing_kwargs = spawn_task.call_args.kwargs
        assert (processing_kwargs['skip_balances'], processing_kwargs['from_ts']) == (False, 7)


@pytest.mark.parametrize('shorten_window', [False, True])
def test_unmatched_transfer_deadline(task_manager: TaskManager, shorten_window: bool) -> None:
    """A fresh ledger still needs a check when a matching window expires or changes."""
    database = task_manager.database
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(asset_movement_time_range=60))
        movement_id = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS((now := ts_now()) * 1000 + 1),
                asset=A_ETH,
                amount=FVal(1),
                unique_id='awaiting-deposit',
            ),
        )
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
        ))
        database.set_static_cache(cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, now)

    manager = DataIssuesManager(database)
    filters = DataIssueFilters(kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER, state=IssueState.OPEN)
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch('rotkehlchen.tasks.cost_basis.ts_now', return_value=now) as processing_time,
        patch('rotkehlchen.tasks.manager.ts_now', return_value=now) as scheduler_time,
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn,
    ):
        historian.return_value.query_historical_price.return_value = Price(FVal(1000))
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert manager.list_issues(filters) == []
        scheduler_time.return_value = processing_time.return_value = Timestamp(now + 60)
        assert task_manager._maybe_process_historical_balances() is None
        if shorten_window:
            with database.user_write() as cursor:
                database.set_settings(cursor, ModifiableDBSettings(asset_movement_time_range=30))
        else:
            scheduler_time.return_value = processing_time.return_value = Timestamp(now + 61)

        assert task_manager._maybe_process_historical_balances() == [spawn.return_value]
        assert spawn.call_args.kwargs['skip_balances'] is True
        with patch('rotkehlchen.tasks.cost_basis._CostBasisPass') as replay:
            assert process_cost_basis(database, database.msg_aggregator) is True
            replay.assert_not_called()
        assert [issue.event_identifier for issue in manager.list_issues(filters)] == [movement_id]
        assert task_manager._maybe_process_historical_balances() is None

        # Extending the window clears the premature warning and schedules its new deadline.
        with database.user_write() as cursor:
            database.set_settings(cursor, ModifiableDBSettings(asset_movement_time_range=120))
        assert task_manager._maybe_process_historical_balances() == [spawn.return_value]
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert manager.list_issues(filters) == []
        assert task_manager._maybe_process_historical_balances() is None
        scheduler_time.return_value = processing_time.return_value = Timestamp(now + 121)
        assert task_manager._maybe_process_historical_balances() == [spawn.return_value]
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert [issue.event_identifier for issue in manager.list_issues(filters)] == [movement_id]
        assert task_manager._maybe_process_historical_balances() is None


def test_cost_basis_modified_during_pass_is_reprocessed_immediately(
        task_manager: TaskManager,
) -> None:
    """A cost-basis modification recorded before a pass finishes is reprocessed without waiting
    for the retry cooldown.
    """
    def set_cache(name: DBCacheStatic, value: int) -> None:
        with task_manager.database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                (name.value, str(value)),
            )

    now = ts_now()
    with task_manager.database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM key_value_cache WHERE name LIKE ?', ('stale_cost_%',))

    with patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task:
        set_cache(DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, now)
        set_cache(DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS, now)
        set_cache(DBCacheStatic.STALE_COST_BASIS_FROM_TS, 5)
        set_cache(DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS, (now - 5) * 1000)

        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs['skip_balances'] is True


def test_scheduler_reprocesses_cost_basis_when_global_collection_changes(
        task_manager: TaskManager,
) -> None:
    """Removing a matched asset from its GlobalDB collection while the profile is otherwise
    current must cause the production scheduler to start a cost-basis pass and report the
    affected events as stale until that pass completes.
    """
    database = task_manager.database
    dbevents = DBHistoryEvents(database)

    def _mock_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        del to_asset, timestamp
        if from_asset == A_ETH:
            return Price(FVal(1000))
        if from_asset == A_WETH:
            return Price(FVal(2500))
        return Price(FVal(1))

    with database.user_write() as write_cursor:
        eth_buy = HistoryEvent(
            group_identifier='cb-sched-1',
            sequence_index=0,
            timestamp=TimestampMS(1),
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1'),
        )
        wd = AssetMovement(
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(2),
            asset=A_ETH,
            amount=FVal('1'),
            unique_id='cb-sched-wd',
        )
        weth_recv = EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(3),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WETH,
            amount=FVal('1'),
        )
        eth_buy_id = dbevents.add_history_event(write_cursor=write_cursor, event=eth_buy)
        wd_id = dbevents.add_history_event(write_cursor=write_cursor, event=wd)
        weth_recv_id = dbevents.add_history_event(write_cursor=write_cursor, event=weth_recv)
        assert eth_buy_id is not None and wd_id is not None and weth_recv_id is not None
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (
                wd_id,
                weth_recv_id,
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
            ),
        )

    event_ids = [eth_buy_id, wd_id, weth_recv_id]
    with GlobalDBHandler().conn.read_ctx() as gcursor:
        saved_weth_mappings = gcursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?',
            (A_WETH.identifier,),
        ).fetchall()
        saved_btc_mappings = gcursor.execute(
            'SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?',
            (A_BTC.identifier,),
        ).fetchall()
    assert len(saved_weth_mappings) != 0 and len(saved_btc_mappings) != 0

    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian,
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task,
    ):
        historian.return_value.query_historical_price.side_effect = _mock_price
        assert process_cost_basis(database, database.msg_aggregator) is True
        initial_query = query_events_cost_basis(database=database, event_identifiers=event_ids)
        assert initial_query['stale'] == []
        assert initial_query['entries'][str(weth_recv_id)][0]['basis_per_unit'] == '1000'
        assert initial_query['entries'][str(weth_recv_id)][0]['basis_source'] == (
            BasisSource.TRANSFER_IN.value
        )

        # Keep balances fresh so only cost basis can trigger the scheduler.
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name = ?',
                (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
            )
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                value=ts_now(),
            )

        assert task_manager._maybe_process_historical_balances() is None
        spawn_task.assert_not_called()

        try:
            # Unrelated GlobalDB collection edits must not trigger a pass.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.execute(
                    'DELETE FROM multiasset_mappings WHERE asset = ?',
                    (A_BTC.identifier,),
                )
            assert task_manager._maybe_process_historical_balances() is None
            spawn_task.assert_not_called()

            # Removing WETH from its collection without touching user DB events makes both
            # the scheduler and the cost-basis query see the invalidation immediately.
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.execute(
                    'DELETE FROM multiasset_mappings WHERE asset = ?',
                    (A_WETH.identifier,),
                )

            assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
            assert spawn_task.call_args.kwargs['skip_balances'] is True

            stale_query = query_events_cost_basis(database=database, event_identifiers=event_ids)
            assert stale_query['stale'] == sorted([wd_id, weth_recv_id])
            assert str(weth_recv_id) not in stale_query['entries']

            # If a pass crashes unexpectedly before persisting the new revision, the scheduler
            # respects the failure retry cooldown instead of tight-looping.
            spawn_task.reset_mock()
            with database.user_write() as write_cursor:
                database.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.LAST_COST_BASIS_FAILURE_TS,
                    value=ts_now(),
                )
            assert task_manager._maybe_process_historical_balances() is None
            spawn_task.assert_not_called()

            # Once the pass runs to completion, WETH gets standalone basis, `stale` is empty,
            # and the scheduler declines to start another pass.
            assert process_cost_basis(database, database.msg_aggregator) is True
            refreshed_query = query_events_cost_basis(
                database=database,
                event_identifiers=event_ids,
            )
            assert refreshed_query['stale'] == []
            assert refreshed_query['entries'][str(weth_recv_id)][0]['basis_per_unit'] == (
                '2500'
            )
            assert refreshed_query['entries'][str(weth_recv_id)][0]['basis_source'] == (
                BasisSource.PRICE_ORACLE.value
            )

            assert task_manager._maybe_process_historical_balances() is None
            spawn_task.assert_not_called()
        finally:
            with GlobalDBHandler().conn.write_ctx() as gwrite:
                gwrite.executemany(
                    'INSERT OR IGNORE INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',  # noqa: E501
                    [*saved_weth_mappings, *saved_btc_mappings],
                )


def test_interrupted_balance_rebuild_takes_priority(task_manager: TaskManager) -> None:
    db = task_manager.database
    with db.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
        ))
        for name in (
            DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
            DBCacheStatic.INCOMPLETE_BALANCE_METRICS,
        ):
            db.set_static_cache(cursor, name, ts_now())

    with patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn_task:
        assert task_manager._maybe_detect_current_balance_mismatches(force=True) is None
        spawn_task.assert_not_called()
        assert task_manager._maybe_process_historical_balances() == [spawn_task.return_value]
        assert spawn_task.call_args.kwargs['skip_balances'] is False
        assert spawn_task.call_args.kwargs['from_ts'] is None
