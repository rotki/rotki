
import pytest

from rotkehlchen.banks.manager import BankManager
from rotkehlchen.db.updates import RotkiDataUpdater
from rotkehlchen.history.processing import HistoryProcessingCoordinator
from rotkehlchen.tasks.manager import TaskManager


class MockPremiumSyncManager:

    def __init__(self):
        pass

    def maybe_upload_data_to_server(self) -> None:
        pass


@pytest.fixture(name='max_tasks_num')
def fixture_max_tasks_num() -> int:
    """The max number of tasks below which the manager can schedule tasks

    By default -1 which disables the task manager
    """
    return -1


@pytest.fixture(name='api_tasks')
def fixture_api_tasks() -> list:
    return []


@pytest.fixture(name='enable_priority_tasks')
def fixture_enable_priority_tasks() -> bool:
    return False


@pytest.fixture(name='task_manager')
def fixture_task_manager(
        database,
        blockchain,
        max_tasks_num,
        task_supervisor,
        api_tasks,
        cryptocompare,
        coingecko,
        exchange_manager,
        messages_aggregator,
        use_function_scope_msg_aggregator,
        function_scope_messages_aggregator,
        username,
        enable_priority_tasks,
) -> TaskManager:
    msg_aggregator = function_scope_messages_aggregator if use_function_scope_msg_aggregator else messages_aggregator  # noqa: E501
    task_manager = TaskManager(
        max_tasks_num=max_tasks_num,
        task_supervisor=task_supervisor,
        api_tasks=api_tasks,
        database=database,
        cryptocompare=cryptocompare,
        coingecko=coingecko,
        premium_sync_manager=MockPremiumSyncManager(),  # type: ignore
        chains_aggregator=blockchain,
        exchange_manager=exchange_manager,
        bank_manager=BankManager(msg_aggregator=msg_aggregator),
        deactivate_premium=lambda: None,
        query_balances=lambda: None,
        activate_premium=lambda _: None,
        msg_aggregator=msg_aggregator,
        data_updater=RotkiDataUpdater(
            msg_aggregator=msg_aggregator,
            user_db=database,
            chains_aggregator=blockchain,
        ),
        username=username,
        history_processing_coordinator=HistoryProcessingCoordinator(),
    )
    task_manager.should_schedule = True
    if enable_priority_tasks is False:
        task_manager.priority_tasks_queue.clear()
    return task_manager
