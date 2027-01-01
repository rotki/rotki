import base64
import threading
import uuid
from argparse import Namespace
from unittest import mock

import pytest

from rotkehlchen.api.rest import RestAPI
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.concurrency import CancellationToken, Task, TaskCancelledError
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.errors.misc import SystemPermissionError
from rotkehlchen.exchanges.constants import EXCHANGES_WITH_PASSPHRASE, SUPPORTED_EXCHANGES
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.locations.constants import (
    LOCATION_COINBASE,
    LOCATION_EXTERNAL,
)
from rotkehlchen.rotkehlchen import Rotkehlchen
from rotkehlchen.tests.fixtures.messages import MockRotkiNotifier
from rotkehlchen.tests.utils.factories import make_api_key, make_api_secret, make_random_bytes
from rotkehlchen.types import ApiSecret


def test_main_loop_keeps_scheduling_after_indexer_analytics_error() -> None:
    rotki = object.__new__(Rotkehlchen)
    rotki.shutdown_event = mock.MagicMock()
    rotki.shutdown_event.wait.side_effect = [False, False, True]
    rotki.indexer_stats = mock.MagicMock()
    rotki.indexer_stats.maybe_flush.side_effect = [RuntimeError("can't start new thread"), None]
    rotki.task_manager = mock.MagicMock()
    rotki.args = Namespace(disable_task_manager=False)

    with mock.patch('rotkehlchen.rotkehlchen.log') as log:
        rotki.main_loop()

    assert rotki.task_manager.schedule.call_count == 2
    log.exception.assert_called_once_with('Failed to flush indexer usage analytics')


def test_logout_closes_substrate_connections() -> None:
    """An open WebSocket connection keeps its threads and socket alive on its own, so
    logging out has to close the Substrate managers and not just drop them."""
    rotki = object.__new__(Rotkehlchen)
    rotki.user_is_logged_in = True
    for attribute in (
        'data', 'exchange_manager', 'bank_manager', 'task_manager', 'task_supervisor',
        'cryptocompare', 'defillama', 'coingecko', 'alchemy', 'moralis', 'birdeye',
        'msg_aggregator', 'history_querying_manager', 'data_importer',
    ):
        setattr(rotki, attribute, mock.MagicMock())
    rotki.indexer_stats = None
    rotki.chains_aggregator = chains_aggregator = mock.MagicMock()

    with (
        mock.patch.object(Rotkehlchen, 'deactivate_premium_status'),
        mock.patch('rotkehlchen.rotkehlchen.Inquirer'),
        mock.patch('rotkehlchen.rotkehlchen.CachedSettings'),
    ):
        rotki._logout()

    chains_aggregator.kusama.close.assert_called_once_with()
    chains_aggregator.polkadot.close.assert_called_once_with()


def test_logout_does_not_wait_for_indexer_analytics() -> None:
    rotki = object.__new__(Rotkehlchen)
    rotki.user_is_logged_in = True
    for attribute in (
        'data', 'exchange_manager', 'bank_manager', 'task_manager', 'task_supervisor',
        'cryptocompare', 'defillama', 'coingecko', 'alchemy', 'moralis', 'birdeye',
        'msg_aggregator', 'chains_aggregator', 'history_querying_manager',
        'data_importer',
    ):
        setattr(rotki, attribute, mock.MagicMock())
    stats = mock.MagicMock()
    rotki.indexer_stats = stats
    stats.wait_for_close.side_effect = AssertionError('logout waited for upload')

    with (
        mock.patch.object(Rotkehlchen, 'deactivate_premium_status'),
        mock.patch('rotkehlchen.rotkehlchen.Inquirer') as inquirer,
        mock.patch('rotkehlchen.rotkehlchen.CachedSettings'),
    ):
        rotki._logout()

    stats.start_close.assert_called_once_with()
    stats.wait_for_close.assert_not_called()
    assert vars(rotki)['indexer_stats'] is None
    assert vars(rotki)['_closing_indexer_stats'] is stats
    assert vars(rotki)['user_is_logged_in'] is False
    stats.wait_for_close.reset_mock(side_effect=True)
    rotki.wait_for_indexer_stats_close()
    stats.wait_for_close.assert_called_once_with()
    assert vars(rotki)['_closing_indexer_stats'] is None
    inquirer.assert_called_once()


def test_shutdown_waits_for_indexer_analytics_after_cleanup() -> None:
    rest_api = object.__new__(RestAPI)
    events: list[str] = []
    rest_api.rotkehlchen = mock.MagicMock()
    rest_api.main_loop_task = mock.MagicMock()
    rest_api.stop_event = mock.MagicMock()
    rest_api.rotkehlchen.shutdown.side_effect = lambda: events.append('logout')
    rest_api.main_loop_task.join.side_effect = lambda: events.append('main loop')
    rest_api.rotkehlchen.wait_for_indexer_stats_close.side_effect = lambda: events.append('wait')
    rest_api.stop_event.set.side_effect = lambda: events.append('stop event')

    with (
        mock.patch.object(
            rest_api,
            '_cancel_api_tasks',
            side_effect=lambda reason: events.append(f'cancel:{reason}'),
        ),
        mock.patch('rotkehlchen.api.rest.GlobalDBHandler') as global_db,
        mock.patch(
            'rotkehlchen.api.rest.logging.shutdown',
            side_effect=lambda: events.append('logging'),
        ),
    ):
        global_db.return_value.cleanup.side_effect = lambda: events.append('global DB')
        rest_api.stop()

    assert events == [
        'cancel:Cancelled due to shutdown',
        'logout',
        'main loop',
        'global DB',
        'wait',
        'logging',
        'stop event',
    ]


def test_cancel_api_tasks_without_initialized_premium_sync_manager() -> None:
    rest_api = object.__new__(RestAPI)
    rest_api.rotkehlchen = object.__new__(Rotkehlchen)
    task = Task(name='pending', target=(command := mock.Mock()), token=CancellationToken())
    rest_api.rotkehlchen.api_tasks = [task]
    rest_api.task_lock = threading.Semaphore()
    rest_api.api_tasks_stop_reason = None

    rest_api._cancel_api_tasks(reason='Cancelled before login')

    assert rest_api.rotkehlchen.api_tasks == []
    task.start().join()
    command.assert_not_called()
    assert isinstance(task.exception, TaskCancelledError)
    assert rest_api.api_tasks_stop_reason == 'Cancelled before login'


def test_initializing_exchanges(uninitialized_rotkehlchen):
    """Test that initializing exchanges for which credentials exist in the DB works

    This also tests db.get_exchange_credentials() since we also pretend to have
    a premium subscription credentials and that function should not return it.
    """
    rotki = uninitialized_rotkehlchen
    username = 'someusername'
    db_password = '123'
    rotki.data.unlock(username, db_password, create_new=True, resume_from_backup=False)
    database = rotki.data.db
    # Mock having connections for all exchanges and premium credentials

    credentials = []
    for location in SUPPORTED_EXCHANGES:
        passphrase = None
        if location in EXCHANGES_WITH_PASSPHRASE:
            passphrase = 'supersecretpassphrase'
        if location == LOCATION_COINBASE:
            credentials.append(
                (str(location), location, str(uuid.uuid4()), base64.b64encode(make_random_bytes(32)).decode(), passphrase),  # noqa: E501
            )
        else:
            credentials.append(
                (str(location), location, make_api_key(), make_api_secret().decode(), passphrase),  # pylint: disable=no-member
            )
    with rotki.data.db.user_write() as write_cursor:
        for name, connector, api_key, api_secret, passphrase in credentials:
            DBConnections.add(write_cursor, name=name, connector=connector, location=connector, api_key=api_key, api_secret=ApiSecret(api_secret.encode()), passphrase=passphrase)  # noqa: E501
        write_cursor.execute(
            'INSERT OR REPLACE INTO user_credentials(name, location, api_key, api_secret) VALUES (?, ?, ?, ?)',  # noqa: E501
            ('rotkehlchen', LOCATION_EXTERNAL, make_api_key(), make_api_secret().decode()),  # pylint: disable=no-member
        )

    with rotki.data.db.conn.read_ctx() as cursor:
        rotki.exchange_manager.initialize_exchanges(
            connections=rotki.data.db.get_exchange_credentials(cursor),
            database=database,
        )

    assert all(location in rotki.exchange_manager.connected_exchanges for location in SUPPORTED_EXCHANGES)  # noqa: E501


@mock.patch('os.access')
def test_initializing_rotki_with_datadir_with_wrong_permissions(mock_os_access, cli_args):
    mock_os_access.return_value = False
    with pytest.raises(SystemPermissionError):
        Rotkehlchen(args=cli_args)


def test_solana_tokens_migration_notification(uninitialized_rotkehlchen):
    """Test that Solana tokens migration notification is sent when table exists"""
    rotki = uninitialized_rotkehlchen
    rotki.msg_aggregator.rotki_notifier = MockRotkiNotifier()

    # Create user_added_solana_tokens table in globaldb
    with GlobalDBHandler().conn.write_ctx() as cursor:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_added_solana_tokens (
                identifier TEXT PRIMARY KEY NOT NULL COLLATE NOCASE
            )
        """)
        cursor.execute("INSERT INTO user_added_solana_tokens VALUES ('token1'), ('token2')")

    # Mock greenlet spawning to avoid background tasks
    with (
        mock.patch.object(rotki.task_supervisor, 'spawn_and_track'),
        mock.patch.object(DataIssuesManager, 'reset_orphaned_remediations') as reset_mock,
    ):
        # Unlock user
        rotki.unlock_user(
            user='testuser',
            password='123',
            create_new=True,
            sync_approval='unknown',
            premium_credentials=None,
            resume_from_backup=False,
        )

    reset_mock.assert_called_once_with()

    # Check notification
    messages = rotki.msg_aggregator.rotki_notifier.messages
    assert len(messages) == 1
    assert messages[0].message_type == WSMessageType.SOLANA_TOKENS_MIGRATION
    assert messages[0].data == {'identifiers': ['token1', 'token2']}
