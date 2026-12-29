import hashlib
import hmac
import json
import os
import tempfile
import time
from base64 import b64decode
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, call, patch

import machineid
import pytest
import requests
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.websockets.typedefs import DBUploadStatusStep, WSMessageType
from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.constants.assets import A_EUR
from rotkehlchen.constants.misc import USERSDIR_NAME
from rotkehlchen.data_handler import RemoteBackup
from rotkehlchen.data_migrations.constants import LAST_USERDB_DATA_MIGRATION
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.api import (
    IncorrectApiKeyFormat,
    PremiumAuthenticationError,
    PremiumPermissionError,
    RotkehlchenPermissionError,
)
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    BackupTooLargeError,
    DBUpgradeError,
    RemoteBackupDowngrade,
    RemoteBackupMismatch,
    RemoteError,
    cause_for_status,
)
from rotkehlchen.premium.premium import (
    DOCKER_PLATFORM_KEY,
    DOCKER_SHORT_ID_HASH_LENGTH,
    DOCKER_SUPERVISOR_PATH,
    KUBERNETES_PLATFORM_KEY,
    UNKNOWN_CONTAINER_FALLBACK_ID_PREFIX,
    Premium,
    PremiumCredentials,
    RemoteMetadata,
    UserLimits,
    check_docker_container,
    extended_get_machine_id,
    get_kubernetes_pod_name,
    get_or_create_fallback_container_id,
    is_running_in_rotki_docker_image,
)
from rotkehlchen.premium.sync import PremiumSyncManager
from rotkehlchen.tests.utils.constants import A_GBP, DEFAULT_TESTS_MAIN_CURRENCY
from rotkehlchen.tests.utils.database import mock_db_schema_sanity_check
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.tests.utils.messages import consume_errors
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.tests.utils.premium import (
    VALID_PREMIUM_KEY,
    VALID_PREMIUM_SECRET,
    assert_db_got_replaced,
    create_patched_requests_get_for_premium,
    get_different_hash,
    setup_starting_environment,
)
from rotkehlchen.types import ChainID, Timestamp
from rotkehlchen.user_messages import MessagesAggregator
from rotkehlchen.utils.misc import ts_now
from rotkehlchen.utils.network import create_session

if TYPE_CHECKING:

    from collections.abc import Callable, Generator

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.rotkehlchen import Rotkehlchen


def _upload_messages(ws_mock: MagicMock) -> list:
    """The mocked websocket calls without the start/end messages of task manager tasks,
    which these tests do not check and which can land after the last upload message"""
    return [
        x for x in ws_mock.call_args_list
        if x.kwargs['message_type'] != WSMessageType.BACKGROUND_TASK_STATUS
    ]


@pytest.fixture(name='premium_remote_data')
def fixture_load_remote_premium_data() -> bytes:
    return (Path(__file__).resolve().parent.parent / 'data' / 'remote_encrypted_db.bin').read_bytes()  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [
    {'premium_should_sync': True},
    {'premium_should_sync': False},
])
def test_upload_data_to_server(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        db_password: str,
        db_settings: dict[str, bool],
) -> None:
    """Test our side of uploading data to the server"""
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        last_ts = rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
        )
        assert last_ts is None

    with rotkehlchen_instance.data.db.user_write() as write_cursor:
        # Write anything in the DB to set a non-zero last_write_ts
        rotkehlchen_instance.data.db.set_settings(
            write_cursor,
            ModifiableDBSettings(main_currency=A_GBP.resolve_to_fiat_asset()),
        )

    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        last_write_ts = rotkehlchen_instance.data.db.get_setting(cursor, name='last_write_ts')

    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = rotkehlchen_instance.data.db.export_unencrypted(tempdbfile)
        _, our_hash = rotkehlchen_instance.data.compress_and_encrypt_db(tempdbpath, Timestamp(0))
    remote_hash = get_different_hash(our_hash)

    def mock_successful_upload_data_to_server(
            url,  # pylint: disable=unused-argument
            data,
            files,
            timeout,  # pylint: disable=unused-argument
            headers,
    ):
        # Can't compare the data blob and its hash as it is encrypted and as such can be
        # different each time
        assert 'file_hash' in data
        assert 'total_size' in data
        assert data['last_modify_ts'] == last_write_ts
        assert 'nonce' in data
        assert data['compression'] == 'rkpbak1'
        assert headers['Backup-Format'] == '1'

        # Parse Content-Range header (in format: `bytes 0-524287/25000000`)
        content_range = headers['Content-Range']
        assert content_range.startswith('bytes ')
        range_info, total_size = content_range.replace('bytes ', '').split('/')
        start, end = range_info.split('-')

        expected_chunk_size = len(files['chunk_data'][1])  # chunk_data is a tuple (filename, data)
        assert int(end) - int(start) + 1 == expected_chunk_size

        if int(end) + 1 == int(total_size):  # last chunk, return ok
            return MockResponse(HTTPStatus.OK, '{"success": true}')
        else:  # intermediate chunk, return permanent redirect with upload_id
            return MockResponse(HTTPStatus.PARTIAL_CONTENT, '{"upload_id": "12345678"}')

    assert rotkehlchen_instance.premium is not None
    # Small enough that the zstd compressed backup still uploads in several chunks, which the
    # call_count and progress messages below assert
    chunk_size_patch = patch('rotkehlchen.premium.premium.UPLOAD_CHUNK_SIZE', 200000)
    ws_patch = patch.object(rotkehlchen_instance.msg_aggregator, 'add_message')
    patched_post = patch.object(
        rotkehlchen_instance.premium.session,
        'post',
        side_effect=mock_successful_upload_data_to_server,
    )
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=remote_hash,
        # Smaller Remote DB size
        metadata_data_size=2,
        saved_data=b'foo',
    )

    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS) is None  # noqa: E501

    now = ts_now()
    with patched_get, chunk_size_patch, patched_post as mocked_post, ws_patch as ws_mock:
        tasks = rotkehlchen_instance.task_manager._maybe_schedule_db_upload()  # type: ignore[union-attr]  # task_manager can't be none here
        if tasks is not None:
            wait(tasks)

        if db_settings['premium_should_sync'] is False:
            assert mocked_post.call_count == 0
            with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
                assert rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS) is None  # noqa: E501
            assert rotkehlchen_instance.premium_sync_manager.last_data_upload_ts == 0
            with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
                assert rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS) is None  # noqa: E501
            return

        assert mocked_post.call_count == 3  # uploads in three chunks
        # Check WS messages via mocking since the websocket_connection fixture doesn't work
        # with the rotkehlchen_instance fixture
        assert _upload_messages(ws_mock) == [
            call(message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS, data={'type': str(DBUploadStatusStep.COMPRESSING)}),  # noqa: E501
            call(message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS, data={'type': str(DBUploadStatusStep.ENCRYPTING)}),  # noqa: E501
            call(message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS, data={'type': str(DBUploadStatusStep.UPLOADING), 'current_chunk': 1, 'total_chunks': 3}),  # noqa: E501
            call(message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS, data={'type': str(DBUploadStatusStep.UPLOADING), 'current_chunk': 2, 'total_chunks': 3}),  # noqa: E501
            call(message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS, data={'type': str(DBUploadStatusStep.UPLOADING), 'current_chunk': 3, 'total_chunks': 3}),  # noqa: E501
            call(message_type=WSMessageType.DATABASE_UPLOAD_RESULT, data={'uploaded': True, 'actionable': False, 'message': None}),  # noqa: E501
        ]
        with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
            last_ts = rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS)  # noqa: E501
        db_msg = 'The last data upload timestamp should have been saved in the db as now'
        memory_msg = 'The last data upload timestamp should also be in memory'
        assert last_ts is not None, db_msg
        assert rotkehlchen_instance.premium_sync_manager.last_data_upload_ts is not None, memory_msg  # noqa: E501
        assert last_ts >= now and last_ts - now < 90, db_msg
        last_ts = rotkehlchen_instance.premium_sync_manager.last_data_upload_ts
        assert last_ts >= now and last_ts - now < 90, memory_msg
        with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:  # legacy backups refused now
            assert rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS) == last_ts  # noqa: E501

    # and now logout and login again and make sure that the last_data_upload_ts is correct
    rotkehlchen_instance.logout()
    rotkehlchen_instance.data.unlock(
        username=username,
        password=db_password,
        create_new=False,
        resume_from_backup=False,
    )
    assert last_ts == rotkehlchen_instance.premium_sync_manager.last_data_upload_ts
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert last_ts == rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS)  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_upload_data_to_server_too_big_for_tier(rotkehlchen_instance):
    """Test that a DB bigger than the tier limit is not encrypted nor uploaded and the user
    gets a message explaining why"""
    with rotkehlchen_instance.data.db.user_write() as write_cursor:
        # Write anything in the DB to set a non-zero last_write_ts
        rotkehlchen_instance.data.db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_EUR))  # noqa: E501

    patched_post = patch.object(
        rotkehlchen_instance.premium.session,
        'post',
        return_value=MockResponse(200, '{"success": true}'),
    )
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash='different_hash',
        metadata_data_size=2,
        saved_data='foo',
    )
    with (
        patched_get,
        patched_post as post_mock,
        patch.object(rotkehlchen_instance.premium, 'get_capabilities', return_value={'max_backup_size_mb': 1}),  # noqa: E501
        patch('rotkehlchen.data_handler.BYTES_PER_MB', 1),  # make the tiny test DB too big
        patch('rotkehlchen.data_handler.encrypt_backup') as encrypt_mock,
        patch.object(rotkehlchen_instance.msg_aggregator, 'add_message') as ws_mock,
    ):
        uploaded, message = rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server()

    assert uploaded is False
    assert message is not None
    assert '1 MB your plan allows' in message
    assert not encrypt_mock.called
    assert not post_mock.called
    assert _upload_messages(ws_mock)[-1] == call(
        message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
        data={'uploaded': False, 'actionable': False, 'message': message},
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_upload_does_not_make_local_db_look_newer(rotkehlchen_instance: Rotkehlchen) -> None:
    """The bookkeeping of a successful upload must not bump last_write_ts. Otherwise the DB
    would look newer than the backup it just uploaded and be uploaded again for nothing.
    A forced upload still goes ahead and a real user write makes the next upload due."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    session = rotkehlchen_instance.premium.session
    with db.user_write() as write_cursor:
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_EUR.resolve_to_fiat_asset()))  # noqa: E501
    with db.conn.read_ctx() as cursor:
        written_ts = db.get_setting(cursor, name='last_write_ts')

    def upload(remote_last_modify_ts: int, force_upload: bool = False) -> tuple[bool, int]:
        with (
            create_patched_requests_get_for_premium(
                session=session,
                metadata_last_modify_ts=remote_last_modify_ts,
                metadata_data_hash='remote_hash',
                metadata_data_size=2,
                saved_data=b'foo',
            ),
            patch.object(
                session,
                'post',
                return_value=MockResponse(HTTPStatus.OK, '{"success": true}'),
            ) as post_mock,
            # writes made during the upload get a later timestamp, so a bump would show
            patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=written_ts + 100),
        ):
            uploaded, _ = sync_manager.maybe_upload_data_to_server(force_upload=force_upload)
        return uploaded, post_mock.call_count

    assert upload(remote_last_modify_ts=0) == (True, 1)
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, name='last_write_ts') == written_ts
        assert db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS) is not None  # noqa: E501

    # the server now holds what we uploaded, so there is nothing new to upload
    assert upload(remote_last_modify_ts=written_ts) == (False, 0)
    assert upload(remote_last_modify_ts=written_ts, force_upload=True) == (True, 1)

    with (
        patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=written_ts + 200),
        db.user_write() as write_cursor,
    ):
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_GBP.resolve_to_fiat_asset()))  # noqa: E501
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, name='last_write_ts') == written_ts + 200
    assert upload(remote_last_modify_ts=written_ts) == (True, 1)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [
    {'ask_user_upon_size_discrepancy': True, 'premium_should_sync': True},
    {'ask_user_upon_size_discrepancy': False, 'premium_should_sync': True},
])
def test_upload_data_to_server_smaller_db(rotkehlchen_instance, db_settings: dict[str, bool]):
    """Test that if the server has bigger DB size no upload happens"""
    with rotkehlchen_instance.data.db.user_write() as cursor:
        last_ts = rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
        )
        assert last_ts is None
        # Write anything in the DB to set a non-zero last_write_ts
        rotkehlchen_instance.data.db.set_settings(cursor, ModifiableDBSettings(main_currency=A_EUR.resolve_to_asset_with_oracles()))  # noqa: E501

    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = rotkehlchen_instance.data.db.export_unencrypted(tempdbfile)
        _, our_hash = rotkehlchen_instance.data.compress_and_encrypt_db(tempdbpath, Timestamp(0))
    remote_hash = get_different_hash(our_hash)

    patched_post = patch.object(
        rotkehlchen_instance.premium.session,
        'post',
        return_value=MockResponse(200, '{"success": true}'),
    )
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=remote_hash,
        # larger DB than ours
        metadata_data_size=9999999999,
        saved_data=b'foo',
    )

    with patched_get, patched_post as post_mock:
        rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server()
        if db_settings['ask_user_upon_size_discrepancy'] is True:
            # Ensure upload mock is not called when `ask_user_upon_size_discrepancy` is set
            assert not post_mock.called
        else:
            # Ensure upload mock is called when `ask_user_upon_size_discrepancy` is unset
            assert post_mock.called


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_upload_aborts_on_local_db_integrity_failure(rotkehlchen_instance: Rotkehlchen) -> None:
    """If the local DB fails the integrity check, no upload happens and the user is notified."""
    with rotkehlchen_instance.data.db.user_write() as write_cursor:
        # Write to the DB so last_write_ts is non-zero and would normally trigger an upload
        rotkehlchen_instance.data.db.set_settings(
            write_cursor,
            ModifiableDBSettings(main_currency=A_EUR.resolve_to_asset_with_oracles()),
        )

    assert rotkehlchen_instance.premium is not None
    patched_post = patch.object(rotkehlchen_instance.premium.session, 'post')
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash='somehash',
        metadata_data_size=2,
        saved_data=b'foo',
    )
    integrity_message = 'row 1 missing from index foo'
    integrity_patch = patch.object(
        rotkehlchen_instance.data.db,
        'db_integrity_check',
        return_value=(False, integrity_message),
    )
    ws_patch = patch.object(rotkehlchen_instance.msg_aggregator, 'add_message')

    with patched_get, integrity_patch, patched_post as post_mock, ws_patch as ws_mock:
        success, error = rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server(
            force_upload=True,
        )

    assert success is False
    assert error is not None and integrity_message in error
    assert not post_mock.called
    assert _upload_messages(ws_mock) == [
        call(
            message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
            data={
                'uploaded': False,
                'actionable': True,
                'message': f'Local database failed the integrity check: {integrity_message}',
            },
        ),
    ]
    # The local last upload ts should remain unset since no upload happened
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
        ) is None


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_upload_handles_export_error(rotkehlchen_instance: Rotkehlchen, tmp_path: Path) -> None:
    """A failed export of the DB for an upload is reported like the other upload failures,
    counts as an attempt so the automatic upload is not retried right away, and the
    plaintext copy of the DB is removed"""
    assert rotkehlchen_instance.premium is not None
    sync_manager = rotkehlchen_instance.premium_sync_manager
    message = 'Could not export the database: database or disk is full'
    (tempdir := tmp_path / 'tempdir').mkdir()
    with (
        create_patched_requests_get_for_premium(
            session=rotkehlchen_instance.premium.session,
            metadata_last_modify_ts=0,
            metadata_data_hash='somehash',
            metadata_data_size=2,
            saved_data=b'foo',
        ),
        patch.object(tempfile, 'tempdir', str(tempdir)),
        patch(
            'rotkehlchen.db.dbhandler.DBHandler.export_unencrypted',
            side_effect=sqlcipher.OperationalError('database or disk is full'),  # pylint: disable=no-member
        ),
        patch.object(rotkehlchen_instance.msg_aggregator, 'add_message') as ws_mock,
    ):
        assert sync_manager.check_if_should_sync(force_upload=False) == (True, None)
        assert sync_manager.maybe_upload_data_to_server(force_upload=True) == (False, message)

    assert ws_mock.call_args_list == [call(
        message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
        data={'uploaded': False, 'actionable': True, 'message': message},
    )]
    assert sync_manager.check_if_should_sync(force_upload=False) == (False, None)
    assert list(tempdir.iterdir()) == []


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_upload_removes_exported_db_on_encryption_error(
        rotkehlchen_instance: Rotkehlchen,
        tmp_path: Path,
) -> None:
    """The plaintext copy of the DB exported for an upload is removed when the upload fails
    with an error that is not handled while compressing/encrypting it"""
    assert rotkehlchen_instance.premium is not None
    (tempdir := tmp_path / 'tempdir').mkdir()
    with (
        create_patched_requests_get_for_premium(
            session=rotkehlchen_instance.premium.session,
            metadata_last_modify_ts=0,
            metadata_data_hash='somehash',
            metadata_data_size=2,
            saved_data=b'foo',
        ),
        patch.object(tempfile, 'tempdir', str(tempdir)),
        patch('rotkehlchen.data_handler.encrypt_backup', side_effect=MemoryError()),
        pytest.raises(MemoryError),
    ):
        rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server(force_upload=True)

    assert list(tempdir.iterdir()) == []


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_new_account_can_pull_data(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    # Test that even with can_sync False, at start of new account we attempt data pull
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=True,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=False,
        remote_data=premium_remote_data,
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('submit_usage_analytics', [False, True])  # the remote DB has False
def test_try_premium_at_start_new_account_restore_keeps_initial_settings(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
        submit_usage_analytics: bool,
) -> None:
    """The settings a new account is created with survive the restore replacing its DB,
    while the settings that were not given keep the value of the restored DB"""
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=True,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=False,
        remote_data=premium_remote_data,
        initial_settings=ModifiableDBSettings(
            submit_usage_analytics=submit_usage_analytics,
            premium_should_sync=True,
        ),
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        settings = rotkehlchen_instance.data.db.get_settings(cursor)
    assert settings.submit_usage_analytics is submit_usage_analytics
    assert settings.premium_should_sync is True


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_new_account_rejects_data(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    # Test that even with can_sync False, at start of new account we attempt data pull
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=True,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=False,
        sync_database=False,
        remote_data=premium_remote_data,
    )
    msg = 'Test default main currency should be different from the restored currency'
    assert DEFAULT_TESTS_MAIN_CURRENCY != A_GBP, msg
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_setting(cursor, name='main_currency') == DEFAULT_TESTS_MAIN_CURRENCY  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_new_account_pull_old_data(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
):
    """
    Test that if the remote DB is of an old version its upgraded before replacing our current

    For a new account
    """
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=True,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=False,
        remote_data=(Path(__file__).resolve().parent.parent / 'data' / 'remote_old_encrypted_db.bin').read_bytes(),  # noqa: E501
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_can_pull_data(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=False,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=True,
        remote_data=premium_remote_data,
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:  # a legacy restore doesn't set it
        assert rotkehlchen_instance.data.db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS) is None  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_can_pull_old_data(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
):
    """
    Test that if the remote DB is of an old version its upgraded before replacing our current

    For an old account
    """
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=False,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=True,
        remote_data=(Path(__file__).resolve().parent.parent / 'data' / 'remote_encrypted_db.bin').read_bytes(),  # noqa: E501
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_doesnt_pull_data_with_no_premium_sync(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=False,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=False,
        remote_data=premium_remote_data,
    )
    # DB should not have changed
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_setting(cursor, name='main_currency') == DEFAULT_TESTS_MAIN_CURRENCY  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_older_remote_ts_smaller_remote_size(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=False,
        same_hash_with_remote=False,
        newer_remote_db=False,
        db_can_sync_setting=True,
        remote_data=premium_remote_data,
    )
    # DB should not have changed
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_setting(cursor, name='main_currency') == DEFAULT_TESTS_MAIN_CURRENCY  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_newer_remote_ts_smaller_remote_size(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    """Assure that newer remote ts and smaller remote size asks the user for sync"""
    with pytest.raises(RotkehlchenPermissionError):
        setup_starting_environment(
            rotkehlchen_instance=rotkehlchen_instance,
            username=username,
            premium_credentials=rotki_premium_credentials,
            first_time=False,
            same_hash_with_remote=False,
            newer_remote_db=True,
            db_can_sync_setting=True,
            sync_approval='unknown',
            remote_data=premium_remote_data,
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_password', ['different_password_than_remote_db_was_encoded_with'])
def test_try_premium_at_start_new_account_different_password_than_remote_db(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    """
    If we make a new account with api keys and provide a password different than
    the one the remote DB is encrypted with then make sure that PremiumAuthenticationError
    is thrown and that it is shown to the user.
    """
    with pytest.raises(PremiumAuthenticationError):
        setup_starting_environment(
            rotkehlchen_instance=rotkehlchen_instance,
            username=username,
            premium_credentials=rotki_premium_credentials,
            first_time=True,
            same_hash_with_remote=False,
            newer_remote_db=False,
            db_can_sync_setting=True,
            remote_data=premium_remote_data,
        )


WRONG_BACKUP_PASSWORD_MSG = (
    'Could not restore the backup from the rotki server. The given password can not unlock '
    'the database that was retrieved from the server. Make sure to use the same password as '
    'when the account was created.'
)


@contextmanager
def _mock_device_server(
        username: str,
        remote_data: bytes,
        check_status: HTTPStatus,
        register_status: HTTPStatus = HTTPStatus.CREATED,
        delete_status: HTTPStatus = HTTPStatus.OK,
) -> Generator[tuple[MagicMock, MagicMock]]:
    """Mocks the server for a new premium account with the real device registration and
    yields the mocks of the device register and delete requests"""
    session = create_session()
    with (
        patch('rotkehlchen.premium.premium.create_session', return_value=session),
        create_patched_requests_get_for_premium(
            session=session,
            metadata_last_modify_ts=0,
            metadata_data_hash='remote_hash',
            metadata_data_size=len(remote_data),
            saved_data=remote_data,
        ),
        patch.object(session, 'post', return_value=MockResponse(check_status, '{}')),
        patch.object(session, 'put', return_value=MockResponse(register_status, '{}')) as register_mock,  # noqa: E501
        patch.object(session, 'delete', return_value=MockResponse(delete_status, '{}')) as delete_mock,  # noqa: E501
        mock_db_schema_sanity_check(),
    ):
        yield register_mock, delete_mock

    if delete_mock.called:  # only ever the device of this machine
        assert delete_mock.call_args.kwargs['json']['device_identifier'] == extended_get_machine_id(username)  # noqa: E501


def _create_new_premium_account(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        premium_credentials: PremiumCredentials,
) -> None:
    rotkehlchen_instance.premium_sync_manager.try_premium_at_start(
        given_premium_credentials=premium_credentials,
        username=username,
        create_new=True,
        sync_approval='yes',
        sync_database=True,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_password', ['different_password_than_remote_db_was_encoded_with'])
@pytest.mark.parametrize(('check_status', 'register_status', 'removes_device'), [
    (HTTPStatus.NOT_FOUND, HTTPStatus.CREATED, True),  # registered by this attempt
    (HTTPStatus.OK, HTTPStatus.CREATED, False),  # registered before, so never re-registered
    (HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT, False),  # registered meanwhile by someone else
])
def test_failed_restore_removes_only_the_device_it_registered(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
        check_status: HTTPStatus,
        register_status: HTTPStatus,
        removes_device: bool,
) -> None:
    """A wrong backup password at account creation is found after the device got registered.
    That registration must then be undone so it doesn't take one of the plan's devices, while
    a device that was registered already is kept."""
    users_dir = rotkehlchen_instance.data.data_directory / USERSDIR_NAME
    with (
        _mock_device_server(
            username=username,
            remote_data=premium_remote_data,
            check_status=check_status,
            register_status=register_status,
        ) as (register_mock, delete_mock),
        pytest.raises(PremiumAuthenticationError) as e,
    ):
        _create_new_premium_account(rotkehlchen_instance, username, rotki_premium_credentials)

    assert str(e.value) == WRONG_BACKUP_PASSWORD_MSG
    assert register_mock.call_count == (check_status == HTTPStatus.NOT_FOUND)
    assert delete_mock.call_count == removes_device
    assert len(list(users_dir.glob(f'auto_backup_{username}_*'))) == 1  # kept for recovery


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_password', ['different_password_than_remote_db_was_encoded_with'])
def test_failed_restore_says_when_device_could_not_be_removed(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """If removing the new registration fails the restore error still says what went wrong,
    and the user learns the device stays registered"""
    with (
        _mock_device_server(
            username=username,
            remote_data=premium_remote_data,
            check_status=HTTPStatus.NOT_FOUND,
            delete_status=HTTPStatus.INTERNAL_SERVER_ERROR,
        ) as (_, delete_mock),
        pytest.raises(PremiumAuthenticationError) as e,
    ):
        _create_new_premium_account(rotkehlchen_instance, username, rotki_premium_credentials)

    assert delete_mock.call_count == 1
    assert str(e.value) == (
        f'{WRONG_BACKUP_PASSWORD_MSG} This device stays registered to your premium account. '
        'Remove it from your premium devices if you do not plan to create the account again.'
    )
    assert 'Could not remove the premium device registered by the failed account creation' in caplog.text  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_failed_db_replacement_removes_new_device(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
) -> None:
    """Errors replacing the DB with the backup go to the caller as they are, but the device
    registered for the failed account creation is removed first"""
    with (
        _mock_device_server(
            username=username,
            remote_data=premium_remote_data,
            check_status=HTTPStatus.NOT_FOUND,
        ) as (_, delete_mock),
        patch.object(rotkehlchen_instance.data, 'restore_db', side_effect=DBUpgradeError('newer')),
        pytest.raises(DBUpgradeError, match='newer'),
    ):
        _create_new_premium_account(rotkehlchen_instance, username, rotki_premium_credentials)

    assert delete_mock.call_count == 1


@pytest.mark.parametrize(('error', 'points_to_devices'), [
    (PremiumPermissionError('Device limit of 3 exceeded'), True),
    (RemoteError('Rotki server unavailable', cause=FailureCause.NETWORK), False),
])
def test_try_premium_at_start_old_account_device_limit_points_to_devices(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        error: Exception,
        points_to_devices: bool,
) -> None:
    """Logging in on a device past the plan's limit, as a recreated container with a new
    hostname is, says where to free up a device"""
    rotkehlchen_instance.data.db.set_rotkehlchen_premium(rotki_premium_credentials)
    with (
        patch('rotkehlchen.premium.premium.Premium.authenticate_device', side_effect=error),
        pytest.raises(PremiumAuthenticationError) as e,
    ):
        rotkehlchen_instance.premium_sync_manager.try_premium_at_start(
            given_premium_credentials=None,
            username=username,
            create_new=False,
            sync_approval='unknown',
            sync_database=True,
        )

    assert str(error) in str(e.value)
    assert ('_DEVICE_LIMIT_LINK_' in str(e.value)) is points_to_devices


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('premium_remote_data', [None])
def test_try_premium_at_start_first_time_no_previous_db(
        rotkehlchen_instance,
        username,
        rotki_premium_credentials,
        premium_remote_data,
):
    """Regression test for:
    - https://github.com/rotki/rotki/issues/1571
    - https://github.com/rotki/rotki/issues/2846
    """
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=True,
        same_hash_with_remote=False,
        newer_remote_db=False,
        db_can_sync_setting=True,
        remote_data=premium_remote_data,
    )
    # DB should not have changed and no exception raised
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_setting(cursor, name='main_currency') == DEFAULT_TESTS_MAIN_CURRENCY  # noqa: E501
        # DB should have the given rotki premium credentials saved in it since premium
        # was successfully initialized
        credentials = rotkehlchen_instance.data.db.get_rotkehlchen_premium(cursor)

    assert credentials is not None
    assert credentials.api_key == rotki_premium_credentials.api_key
    assert credentials.api_secret == rotki_premium_credentials.api_secret


def _v1_sync_ts(rotkehlchen_instance: Rotkehlchen) -> Timestamp | None:
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        return rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
        )


def _assert_db_not_replaced(rotkehlchen_instance: Rotkehlchen) -> None:
    with rotkehlchen_instance.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_instance.data.db.get_setting(cursor, name='main_currency') == DEFAULT_TESTS_MAIN_CURRENCY  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('first_time', [True, False])
def test_try_premium_at_start_can_pull_v1_data(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
        first_time: bool,
) -> None:
    """A backup in the current format restores, and from then on legacy ones are refused"""
    now = ts_now()
    setup_starting_environment(
        rotkehlchen_instance=rotkehlchen_instance,
        username=username,
        premium_credentials=rotki_premium_credentials,
        first_time=first_time,
        same_hash_with_remote=False,
        newer_remote_db=True,
        db_can_sync_setting=True,
        remote_data=premium_remote_data,
        reencrypt_remote_data=True,
    )
    assert_db_got_replaced(rotkehlchen_instance=rotkehlchen_instance, username=username)
    assert (v1_sync_ts := _v1_sync_ts(rotkehlchen_instance)) is not None and v1_sync_ts >= now


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_old_account_refuses_mismatched_v1_data(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
) -> None:
    """R4: the server reports a newer backup than the one it serves. Login goes on with
    the local DB and premium, and the user is told why the backup was not used."""
    with patch.object(rotkehlchen_instance.data, 'restore_db') as restore_db:
        setup_starting_environment(
            rotkehlchen_instance=rotkehlchen_instance,
            username=username,
            premium_credentials=rotki_premium_credentials,
            first_time=False,
            same_hash_with_remote=False,
            newer_remote_db=True,
            db_can_sync_setting=True,
            remote_data=premium_remote_data,
            reencrypt_remote_data=True,
            remote_header_ts_offset=-20,  # older than the local DB
        )
    assert restore_db.call_count == 0
    _assert_db_not_replaced(rotkehlchen_instance)
    assert _v1_sync_ts(rotkehlchen_instance) is None
    assert consume_errors(rotkehlchen_instance.msg_aggregator) == [str(RemoteBackupMismatch())]


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_new_account_refuses_mismatched_v1_data(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
) -> None:
    """R4 when creating an account: the creation is aborted with the reason"""
    with pytest.raises(PremiumAuthenticationError) as e:
        setup_starting_environment(
            rotkehlchen_instance=rotkehlchen_instance,
            username=username,
            premium_credentials=rotki_premium_credentials,
            first_time=True,
            same_hash_with_remote=False,
            newer_remote_db=True,
            db_can_sync_setting=True,
            remote_data=premium_remote_data,
            reencrypt_remote_data=True,
            remote_header_ts_offset=1,
        )
    assert str(e.value) == f'Could not restore the backup from the rotki server. {RemoteBackupMismatch()}'  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_try_premium_at_start_refuses_legacy_data_after_v1_sync(
        rotkehlchen_instance: Rotkehlchen,
        username: str,
        rotki_premium_credentials: PremiumCredentials,
        premium_remote_data: bytes,
) -> None:
    """R1: once this device synced a current format backup, a legacy one is refused
    without even decrypting it"""
    with rotkehlchen_instance.data.db.conn.write_ctx() as write_cursor:
        rotkehlchen_instance.data.db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
            value=Timestamp(1),
        )

    with patch('rotkehlchen.data_handler.decrypt_legacy') as decrypt_legacy:
        setup_starting_environment(
            rotkehlchen_instance=rotkehlchen_instance,
            username=username,
            premium_credentials=rotki_premium_credentials,
            first_time=False,
            same_hash_with_remote=False,
            newer_remote_db=True,
            db_can_sync_setting=True,
            remote_data=premium_remote_data,
        )
    assert decrypt_legacy.call_count == 0
    _assert_db_not_replaced(rotkehlchen_instance)
    assert consume_errors(rotkehlchen_instance.msg_aggregator) == [str(RemoteBackupDowngrade())]


def test_premium_credentials():
    """Test the premium credentials class"""
    # Test that improperly formatted keys are spotted
    with pytest.raises(IncorrectApiKeyFormat):
        credentials = PremiumCredentials('foo', 'boo')

    api_key = VALID_PREMIUM_KEY
    secret = VALID_PREMIUM_SECRET
    credentials = PremiumCredentials(
        given_api_key=api_key,
        given_api_secret=secret,
    )
    assert isinstance(credentials.api_key, str)
    assert credentials.api_key == api_key
    assert isinstance(credentials.api_secret, bytes)
    assert credentials.api_secret == b64decode(secret)


@pytest.mark.parametrize('ethereum_modules', [['uniswap', 'sushiswap']])
@pytest.mark.parametrize('start_with_valid_premium', [False])
def test_premium_toggle_chains_aggregator(
        blockchain,
        rotki_premium_credentials,
        username,
        database,
):
    """Tests that modules receive correctly the premium status when it's toggled"""
    for _, module in blockchain.iterate_modules():
        assert module.premium is None

    premium_obj = Premium(
        credentials=rotki_premium_credentials,
        username=username,
        msg_aggregator=MessagesAggregator(),
        db=database,
    )
    blockchain.activate_premium_status(premium_obj)
    for _, module in blockchain.iterate_modules():
        assert module.premium == premium_obj

    blockchain.deactivate_premium_status()
    for _, module in blockchain.iterate_modules():
        assert module.premium is None


@pytest.mark.parametrize('sql_vm_instructions_cb', [10])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_upload_data_to_server_db_already_in_use(rotkehlchen_instance):
    """Test that if the server has bigger DB size and context switch happens it
    all works out. Essentially a test for https://github.com/rotki/rotki/issues/5038
    where the DB is already in use error occurs.

    This can happen if we get into maybe_upload_data_to_server from 2 different greenlets
    and reach the export code from both.
    The solution was to add a lock in the entire maybe_upload_data_to_server.

    We emulate bigger size by just lowering sql_vm_instructions_cb to force a context switch

    Also this test checks for the deadlock (database locked message in the test) caused by doing DB
    operations in a different threadpool greenlet. The fix was to move only the compressing and
    encrypting into that thread greenlet but not the DB reading.
    """
    with rotkehlchen_instance.data.db.user_write() as cursor:
        last_ts = rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
        )
        assert last_ts is None
        # Write anything in the DB to set a non-zero last_write_ts
        rotkehlchen_instance.data.db.set_settings(cursor, ModifiableDBSettings(main_currency=A_EUR))  # noqa: E501
    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = rotkehlchen_instance.data.db.export_unencrypted(tempdbfile)
        _, our_hash = rotkehlchen_instance.data.compress_and_encrypt_db(tempdbpath, Timestamp(0))
        remote_hash = get_different_hash(our_hash)

    patched_post = patch.object(
        rotkehlchen_instance.premium.session,
        'post',
        return_value=MockResponse(200, '{"success": true}'),
    )
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=remote_hash,
        # larger DB than ours
        metadata_data_size=9999999999,
        saved_data='foo',
    )
    chain_manager = rotkehlchen_instance.chains_aggregator.get_evm_manager(ChainID.ETHEREUM)

    def mock_stuff(filter_query):
        """Just mock get_transaction_hashes_not_decoded which is called during
        get_and_decode_undecoded_transactions() to add some DB work and some sleeping.
        This triggers the threadpool deadlock problem in 50% of the test runs"""
        with chain_manager.node_inquirer.database.conn.read_ctx() as cursor:
            for _ in range(3):
                cursor.execute('SELECT * FROM settings').fetchall()

        time.sleep(.5)
        return []

    patched_get_hashes_not_decoded = patch.object(
        chain_manager.transactions_decoder.dbtx,
        'get_transaction_hashes_not_decoded',
        wraps=mock_stuff,
    )  # Mix in calls to decoding and calls to maybe_upload to emulate the deadlock of different threadpool greenlet that's mentioned in the docstring  # noqa: E501
    with patched_get_hashes_not_decoded, patch_decoder_reload_data(), patched_get, patched_post as post_mock:  # noqa: E501
        tasks = [
            spawn(rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server),
            spawn(chain_manager.transactions_decoder.get_and_decode_undecoded_transactions, True),
            spawn(rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server),
            spawn(chain_manager.transactions_decoder.get_and_decode_undecoded_transactions, True),
            spawn(rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server),
            spawn(chain_manager.transactions_decoder.get_and_decode_undecoded_transactions, True),
            spawn(rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server),
            spawn(chain_manager.transactions_decoder.get_and_decode_undecoded_transactions, True),
        ]
        wait(tasks)
        for g in tasks:
            assert g.exception is None, f'One of the tasks had an exception: {g.exception}'
        # The upload mock should not have been called since the remote DB is bigger
        assert not post_mock.called


@pytest.mark.parametrize('sql_vm_instructions_cb', [20])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_upload_data_to_server_db_locked(rotkehlchen_instance):
    """Test that if the server has big DB size and context switch happens it
    all works out. Essentially a test for https://github.com/rotki/rotki/issues/5038
    where the DB is locked part occurs.

    This can occur when there is a context switch between ATTACH/DETACH of the
    exported plaintext DB and a transaction is somehow open and stays open in
    another greenlet.

    We emulate bigger size by just lowering sql_vm_instructions_cb to force a context switch
    """

    db = rotkehlchen_instance.data.db

    def function_to_context_switch_to():
        """This is the function that export_unencrypted should context switch to.
        When the error occurred any detach or other operation here would result
        in database is locked.

        So to check this does not happen we make sure that when we come here
        the plaintext DB is not attached. Which is also the fix. To make that
        export occur under a critical section
        """
        with db.conn.read_ctx() as cursor:
            attached = {row[1] for row in cursor.execute('SELECT * FROM pragma_database_list;').fetchall()}  # noqa: E501
            assert 'plaintext' not in attached, 'the plaintext DB should not be attached here'

    with db.user_write() as cursor:
        last_ts = rotkehlchen_instance.data.db.get_static_cache(
            cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
        )
        assert last_ts is None
        # Write anything in the DB to set a non-zero last_write_ts
        rotkehlchen_instance.data.db.set_settings(cursor, ModifiableDBSettings(main_currency=A_EUR))  # noqa: E501

    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = rotkehlchen_instance.data.db.export_unencrypted(tempdbfile)
        _, our_hash = rotkehlchen_instance.data.compress_and_encrypt_db(tempdbpath, Timestamp(0))
    remote_hash = get_different_hash(our_hash)

    patched_post = patch.object(
        rotkehlchen_instance.premium.session,
        'post',
        return_value=MockResponse(200, '{"success": true}'),
    )
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=remote_hash,
        # larger DB than ours
        metadata_data_size=9999999999,
        saved_data='foo',
    )

    tasks = []
    with patched_get, patched_post as post_mock:
        tasks.extend((
            spawn(rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server),
            spawn(function_to_context_switch_to)))
        wait(tasks)
        for g in tasks:
            assert g.exception is None, f'One of the tasks had an exception: {g.exception}'
        # The upload mock should not have been called since the remote DB is bigger
        assert not post_mock.called


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_upload_data_error(rotkehlchen_instance: Rotkehlchen) -> None:
    """Test that we correctly handle errors from the nest server"""
    assert rotkehlchen_instance.premium is not None
    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = rotkehlchen_instance.data.db.export_unencrypted(tempdbfile)
        _, our_hash = rotkehlchen_instance.data.compress_and_encrypt_db(tempdbpath, Timestamp(0))
    remote_hash = get_different_hash(our_hash)
    patched_get = create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=remote_hash,
        # small size otherwise upload will fail with a different error
        metadata_data_size=2,
        saved_data=b'foo',
    )
    for (status_code, response_text, error_msg, expected_call_count) in (
        (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'Payload size is too big', 'Size limit reached', 1),
        (HTTPStatus.BAD_REQUEST, 'XYZ', 'Could not upload database backup due to: XYZ', 2),
        (HTTPStatus.BAD_REQUEST, '{"success":false,"msg":"Too big for your tier"}', 'Could not upload database backup due to: Too big for your tier', 2),  # noqa: E501
        # only the error_code marks a size limit rejection, which is not retried
        (HTTPStatus.BAD_REQUEST, '{"success":false,"msg":"Too big for your tier","error_code":"backup_size_limit_exceeded"}', 'The rotki server refused the backup because it is bigger than your plan allows.', 1),  # noqa: E501
    ):
        with patched_get, patch.object(
            rotkehlchen_instance.premium.session,
            'post',
            return_value=MockResponse(status_code, response_text),
        ) as mock_post, patch.object(rotkehlchen_instance.msg_aggregator, 'add_message') as ws_mock:  # noqa: E501
            status, error = rotkehlchen_instance.premium_sync_manager.maybe_upload_data_to_server()

        assert status is False
        assert error == error_msg
        assert mock_post.call_count == expected_call_count
        assert _upload_messages(ws_mock)[-1] == call(  # the automatic upload tells the user why
            message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
            data={'uploaded': False, 'actionable': False, 'message': error_msg},
        )


MISSING_BACKUP: Final = RemoteMetadata(
    upload_ts=Timestamp(0), last_modify_ts=Timestamp(0), data_size=0, data_hash='',
)
CURRENT_BACKUP: Final = RemoteMetadata(
    upload_ts=Timestamp(3000), last_modify_ts=Timestamp(2000), data_size=5, data_hash='a',
)


def _upload_failure_cache(db: DBHandler) -> tuple[Timestamp | str | None, ...]:
    with db.conn.read_ctx() as cursor:
        return db.get_static_caches(cursor=cursor, names=(
            DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
            DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
        ))


def _set_backup_state(
        db: DBHandler,
        last_write_ts: int,
        last_upload_ts: int = 0,
        last_sync_ts: int | None = None,
        failure: tuple[int, str] | None = None,
) -> None:
    """Sets when the DB was last written and backed up, and optionally a failure streak"""
    with db.conn.write_ctx() as write_cursor:
        db.set_setting(write_cursor, name='last_write_ts', value=Timestamp(last_write_ts))
        db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
            value=Timestamp(last_upload_ts),
        )
        if last_sync_ts is not None:
            db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                value=Timestamp(last_sync_ts),
            )
        if failure is not None:
            db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
                value=Timestamp(failure[0]),
            )
            db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
                value=failure[1],
            )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_upload_failure_streak(rotkehlchen_instance: Rotkehlchen) -> None:
    """A failed upload with local writes that no backup holds starts a failure streak.
    Later failures keep its start and update its reason, the streak survives a new session
    but is reported only after that session attempts an upload, and it ends once the remote
    backup holds all local writes."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000)
    assert sync_manager.get_upload_failure() is None

    for now, error, reason in (
        (3000, RemoteError('server down', cause=FailureCause.NETWORK), 'server_error'),
        (4000, PremiumAuthenticationError('key rejected'), 'authentication_failed'),
    ):
        with (
            patch.object(sync_manager, '_query_last_data_metadata', side_effect=error),
            patch('rotkehlchen.premium.sync.ts_now', return_value=Timestamp(now)),
        ):
            assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')
        assert sync_manager.get_upload_failure() == {'since': 3000, 'reason': reason}

    new_sync_manager = PremiumSyncManager(
        migration_manager=sync_manager.migration_manager,
        data=rotkehlchen_instance.data,
    )
    new_sync_manager.premium = rotkehlchen_instance.premium
    assert new_sync_manager.get_upload_failure() is None
    assert _upload_failure_cache(db) == (3000, 'authentication_failed')

    with create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=2000,
        metadata_data_hash='remote_hash',
        metadata_data_size=2,
        saved_data=b'foo',
    ):
        assert new_sync_manager.maybe_upload_data_to_server() == (
            False, 'Remote database is more recent than local',
        )
    assert new_sync_manager.upload_attempted is True
    assert new_sync_manager.get_upload_failure() is None
    assert _upload_failure_cache(db) == (None, None)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('restored', [False, True])
def test_upload_failure_with_nothing_at_risk_ends_the_streak(
        rotkehlchen_instance: Rotkehlchen,
        restored: bool,
) -> None:
    """A failed upload is no streak when every local write is already in a backup, whether
    this device uploaded it or restored it from the server"""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    _set_backup_state(
        db,
        last_write_ts=2000,
        last_upload_ts=0 if restored else 2000,
        last_sync_ts=2000 if restored else None,
        failure=(500, 'server_error'),
    )
    with patch.object(
        sync_manager,
        '_query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')

    assert _upload_failure_cache(db) == (None, None)
    assert sync_manager.get_upload_failure() is None


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_remote_holding_all_writes_becomes_the_baseline(rotkehlchen_instance: Rotkehlchen) -> None:
    """When the remote backup already holds every local write, that write becomes the backed
    up baseline, so a failure without a new write starts no streak but one after it does"""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000, failure=(500, 'server_error'))
    with create_patched_requests_get_for_premium(
        session=rotkehlchen_instance.premium.session,
        metadata_last_modify_ts=2000,
        metadata_data_hash='remote_hash',
        metadata_data_size=2,
        saved_data=b'foo',
    ):
        assert sync_manager.maybe_upload_data_to_server() == (
            False, 'Remote database is more recent than local',
        )
    assert _upload_failure_cache(db) == (None, None)
    with db.conn.read_ctx() as cursor:
        assert db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == 2000  # noqa: E501

    for last_write_ts, expected in ((2000, (None, None)), (2001, (3000, 'server_error'))):
        with db.conn.write_ctx() as write_cursor:
            db.set_setting(write_cursor, name='last_write_ts', value=Timestamp(last_write_ts))
        with (
            patch.object(
                sync_manager,
                '_query_last_data_metadata',
                side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
            ),
            patch('rotkehlchen.premium.sync.ts_now', return_value=Timestamp(3000)),
        ):
            assert sync_manager.maybe_upload_data_to_server(force_upload=True)[0] is False
        assert _upload_failure_cache(db) == expected


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': False}])
def test_failure_streak_counts_only_automatic_backups(rotkehlchen_instance: Rotkehlchen) -> None:
    """A manual upload failing while automatic backup is off starts no streak, so turning
    automatic backup on reports nothing old. Turning it off ends a running streak, from the
    settings or from deleting the server backup."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000)
    with patch.object(
        rotkehlchen_instance.premium,
        'get_capabilities',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.check_if_should_sync(force_upload=True)[0] is False
    assert _upload_failure_cache(db) == (None, None)

    assert rotkehlchen_instance.set_settings(ModifiableDBSettings(premium_should_sync=True)) == (True, '')  # noqa: E501
    assert sync_manager.get_upload_failure() is None

    for turn_off in (
        lambda: rotkehlchen_instance.set_settings(ModifiableDBSettings(premium_should_sync=False)),
        lambda: sync_manager._set_premium_should_sync(False),
    ):
        with db.user_write() as write_cursor:
            db.set_setting(write_cursor, name='premium_should_sync', value=True)
        _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000, failure=(500, 'server_error'))  # noqa: E501
        turn_off()
        assert _upload_failure_cache(db) == (None, None)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_successful_upload_ends_the_failure_streak(rotkehlchen_instance: Rotkehlchen) -> None:
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    session = rotkehlchen_instance.premium.session
    with db.user_write() as write_cursor:
        db.set_settings(write_cursor, ModifiableDBSettings(main_currency=A_EUR.resolve_to_fiat_asset()))  # noqa: E501
    with db.conn.read_ctx() as cursor:
        exported_write_ts = db.get_setting(cursor, name='last_write_ts')
    with db.conn.write_ctx() as write_cursor:
        db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
            value=Timestamp(500),
        )
        db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
            value='server_error',
        )

    with (
        create_patched_requests_get_for_premium(
            session=session,
            metadata_last_modify_ts=0,
            metadata_data_hash='remote_hash',
            metadata_data_size=2,
            saved_data=b'foo',
        ),
        patch.object(
            session,
            'post',
            return_value=MockResponse(HTTPStatus.OK, '{"success": true}'),
        ),
        # the upload finishes well after the snapshot's last write
        patch('rotkehlchen.premium.sync.ts_now', return_value=Timestamp(exported_write_ts + 50)),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (True, None)

    assert _upload_failure_cache(db) == (None, None)
    assert sync_manager.get_upload_failure() is None
    with db.conn.read_ctx() as cursor:
        assert db.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == exported_write_ts  # noqa: E501

    # A write made while the upload ran is newer than the snapshot but older than the time
    # the upload finished. It is in no backup, so a failed upload starts a streak.
    with db.conn.write_ctx() as write_cursor:
        db.set_setting(write_cursor, name='last_write_ts', value=Timestamp(exported_write_ts + 1))
    with patch.object(
        sync_manager,
        '_query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')
    assert _upload_failure_cache(db)[1] == 'server_error'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_backup_includes_edit_before_export(rotkehlchen_instance: Rotkehlchen) -> None:
    """An edit during the plan lookup is already in the file that goes to the server."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=(written_ts := ts_now()))

    def edit_before_export() -> dict[str, int]:
        with db.user_write() as cursor:
            db.set_settings(cursor, ModifiableDBSettings(csv_export_delimiter='|'))
        return {'max_backup_size_mb': 100}

    with (
        patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=Timestamp(written_ts + 1)),
        patch.object(premium, 'query_last_data_metadata', return_value=MISSING_BACKUP),
        patch.object(premium, 'get_capabilities', side_effect=edit_before_export),
        patch.object(premium, 'upload_data') as upload,
    ):
        assert sync_manager.maybe_upload_data_to_server() == (True, None)

    assert upload.call_args.kwargs['last_modify_ts'] == written_ts + 1
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, name='last_write_ts') == written_ts + 1
        assert db.get_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == written_ts + 1


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('edit', ['during', 'after', 'restore', 'restart', 'remote'])
def test_same_second_edit_remains_unbacked(
        rotkehlchen_instance: Rotkehlchen,
        edit: str,
) -> None:
    """Writes after the snapshot must be visible to failed and successful backup attempts."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=(written_ts := ts_now()))

    def edit_settings(**_kwargs: object) -> None:
        for delimiter in (';', '|'):
            with db.user_write() as cursor:
                db.set_settings(cursor, ModifiableDBSettings(csv_export_delimiter=delimiter))

    with patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=written_ts):
        if edit == 'restart':
            with db.conn.write_ctx() as cursor:
                db.set_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS, written_ts)
            sync_manager = PremiumSyncManager(
                migration_manager=sync_manager.migration_manager,
                data=rotkehlchen_instance.data,
            )
            sync_manager.premium = premium
        elif edit == 'restore':
            sync_manager._mark_restored_db_backed_up()
            rotkehlchen_instance.migration_manager.maybe_migrate_data()
            sync_manager.finish_restore_after_migrations()
            with db.conn.read_ctx() as cursor:
                assert db.get_setting(cursor, name='last_write_ts') == written_ts
        else:
            with (
                create_patched_requests_get_for_premium(
                    session=premium.session,
                    metadata_last_modify_ts=written_ts if edit == 'remote' else 0,
                    metadata_data_hash='remote_hash',
                    metadata_data_size=2,
                ),
                patch.object(premium, 'upload_data', side_effect=(
                    edit_settings if edit == 'during' else None
                )),
            ):
                assert sync_manager.maybe_upload_data_to_server() == (
                    (False, 'Remote database is more recent than local')
                    if edit == 'remote' else (True, None)
                )

        if edit != 'during':
            edit_settings()

    with patch.object(
        premium,
        'query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')
    assert _upload_failure_cache(db)[1] == 'server_error'

    with (
        create_patched_requests_get_for_premium(
            session=premium.session,
            metadata_last_modify_ts=written_ts,
            metadata_data_hash='remote_hash',
            metadata_data_size=2,
        ),
        patch.object(premium, 'upload_data') as upload,
    ):
        assert sync_manager.maybe_upload_data_to_server() == (True, None)
    assert upload.call_args.kwargs['last_modify_ts'] == written_ts + 1
    assert sync_manager.get_upload_failure() is None


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('perform_migrations', [True, False])
@pytest.mark.parametrize('deleted_at', [None, 'download', 'migration'])
def test_restored_db_migrations_are_not_at_risk(
        rotkehlchen_instance: Rotkehlchen,
        perform_migrations: bool,
        deleted_at: str | None,
) -> None:
    """A pending data migration after a restore writes to the DB.
    Those writes are no change a backup lacks, so a failed upload after them starts no streak,
    unless the backup disappeared during the restore."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=1000, last_upload_ts=0, failure=(500, 'server_error'))
    with db.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            ('last_data_migration', LAST_USERDB_DATA_MIGRATION - 1),
        )
    migrate = rotkehlchen_instance.migration_manager.maybe_migrate_data

    def download() -> bytes:
        if deleted_at == 'download':
            assert sync_manager.query_remote_backup() is None
        return b'backup'

    def migrate_restored_db() -> None:
        migrate()
        if deleted_at == 'migration':
            assert sync_manager.query_remote_backup() is None

    with (
        patch.object(premium, 'query_last_data_metadata', return_value=MISSING_BACKUP),
        patch.object(
            rotkehlchen_instance.migration_manager, 'maybe_migrate_data', migrate_restored_db,
        ),
        patch.object(
            rotkehlchen_instance.migration_manager, '_perform_migration', return_value=True,
        ) as perform_migration,
        patch.object(premium, 'pull_data', side_effect=download),
        patch.object(
            sync_manager.data,
            'decrypt_db',
            return_value=RemoteBackup(legacy=True, last_modify_ts=None, user_db=b''),
        ),
        patch.object(sync_manager.data, 'restore_db'),
    ):
        assert sync_manager._sync_data_from_server_and_replace_local(
            perform_migrations=perform_migrations,
            remote_metadata=CURRENT_BACKUP._replace(last_modify_ts=Timestamp(1000)),
        )[0] is True

        if not perform_migrations:  # what unlock does after the login's restore
            migrate_restored_db()
            sync_manager.finish_restore_after_migrations()

    perform_migration.assert_called_once()
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, name='last_data_migration') == LAST_USERDB_DATA_MIGRATION
        assert db.get_setting(cursor, name='last_write_ts') > 1000, 'the migrations wrote'
    with patch.object(
        sync_manager,
        '_query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server(force_upload=True)[0] is False
    if deleted_at is not None:
        assert _upload_failure_cache(db)[1] == 'server_error'
    else:
        assert _upload_failure_cache(db) == (None, None)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_deleted_remote_backup_puts_every_write_at_risk(rotkehlchen_instance: Rotkehlchen) -> None:
    """Once the server backup is deleted no write is in a backup, so a failed upload starts a
    streak even though this device uploaded after its last write"""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=3000)
    with db.conn.write_ctx() as write_cursor:
        db.set_static_cache(write_cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS, Timestamp(2000))

    with patch.object(rotkehlchen_instance.premium, 'delete_backup'):
        assert sync_manager.delete_remote_backup(data_hash='abc', disable_sync=False) is True

    with patch.object(
        sync_manager,
        '_query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')
    assert _upload_failure_cache(db)[1] == 'server_error'
    assert sync_manager.get_upload_failure() is not None


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('has_backed_up_write_ts', [False, True])
def test_backup_deleted_on_another_device(
        rotkehlchen_instance: Rotkehlchen,
        has_backed_up_write_ts: bool,
) -> None:
    """Seeing that the server holds no backup puts even previously backed up writes at risk."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=3000)
    if has_backed_up_write_ts:  # Older profiles have only the time of the last successful upload.
        with db.conn.write_ctx() as cursor:
            db.set_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS, Timestamp(2000))

    with patch.object(premium, 'query_last_data_metadata', return_value=MISSING_BACKUP):
        assert sync_manager.query_remote_backup() is None

    with patch.object(
        premium,
        'query_last_data_metadata',
        side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (False, 'Fetching metadata error')
    assert _upload_failure_cache(db)[1] == 'server_error'
    assert sync_manager.get_upload_failure() is not None
    with db.conn.read_ctx() as cursor:
        assert db.get_setting(cursor, name='last_write_ts') == 2000
        assert db.get_static_cache(cursor, DBCacheStatic.LAST_DATA_UPLOAD_TS) == 3000


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('remote_current', [False, True])
def test_missing_backup_reply_after_upload(
        rotkehlchen_instance: Rotkehlchen,
        remote_current: bool,
) -> None:
    """A late reply cannot undo an upload or the check that found the backup current."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=2000)

    def finish_upload_before_reply() -> RemoteMetadata:
        with (
            patch.object(
                premium,
                'query_last_data_metadata',
                return_value=CURRENT_BACKUP if remote_current else MISSING_BACKUP,
            ),
            patch.object(premium, 'get_capabilities', return_value={'max_backup_size_mb': 100}),
            patch.object(premium, 'upload_data'),
            patch('rotkehlchen.premium.sync.ts_now', return_value=Timestamp(3000)),
        ):
            if remote_current:
                assert sync_manager.maybe_upload_data_to_server() == (
                    False, 'Remote database is more recent than local',
                )
            else:
                assert sync_manager.maybe_upload_data_to_server() == (True, None)
        return MISSING_BACKUP

    with patch.object(premium, 'query_last_data_metadata', side_effect=finish_upload_before_reply):
        assert sync_manager.query_remote_backup() is None

    assert sync_manager.last_remote_data_upload_ts == 3000
    with db.conn.read_ctx() as cursor:
        assert db.get_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == 2000


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('deleted', [False, True])
def test_refresh_during_upload_check(rotkehlchen_instance: Rotkehlchen, deleted: bool) -> None:
    """Only clear the failure streak if the latest observation still covers the writes."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert (premium := rotkehlchen_instance.premium) is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000, failure=(1000, 'server_error'))
    latest = MISSING_BACKUP if deleted else CURRENT_BACKUP

    def reply_after_refresh() -> RemoteMetadata:
        with patch.object(premium, 'query_last_data_metadata', return_value=latest):
            sync_manager.refresh_remote_backup_info()
        return CURRENT_BACKUP

    with patch.object(premium, 'query_last_data_metadata', side_effect=reply_after_refresh):
        assert sync_manager.maybe_upload_data_to_server()[0] is False

    assert _upload_failure_cache(db) == ((1000, 'server_error') if deleted else (None, None))
    assert sync_manager.last_remote_data_upload_ts == latest.upload_ts
    with db.conn.read_ctx() as cursor:
        assert db.get_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == (
            0 if deleted else 2000
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_sync_check_reports_premium_server_errors_once_per_hour(
        rotkehlchen_instance: Rotkehlchen,
) -> None:
    """An error querying the premium plan in the sync check is a failed attempt. It is
    reported to the user for an automatic upload, and the server is not asked again until
    the next hourly attempt. A manual upload reports it through its API response instead."""
    db, sync_manager = rotkehlchen_instance.data.db, rotkehlchen_instance.premium_sync_manager
    assert rotkehlchen_instance.premium is not None
    _set_backup_state(db, last_write_ts=2000, last_upload_ts=1000)
    sync_manager.last_upload_attempt_ts = Timestamp(0)
    message = 'Could not query your premium plan due to: server down'
    with (
        patch.object(
            rotkehlchen_instance.premium,
            'get_capabilities',
            side_effect=RemoteError('server down', cause=FailureCause.NETWORK),
        ) as capabilities_mock,
        patch.object(rotkehlchen_instance.msg_aggregator, 'add_message') as ws_mock,
        patch('rotkehlchen.premium.sync.ts_now', return_value=Timestamp(5000)),
    ):
        assert sync_manager.check_if_should_sync(force_upload=False) == (False, message)
        assert sync_manager.check_if_should_sync(force_upload=False) == (False, None)
        assert sync_manager.check_if_should_sync(force_upload=True) == (False, message)

    assert capabilities_mock.call_count == 2
    assert _upload_messages(ws_mock) == [call(
        message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
        data={'uploaded': False, 'actionable': False, 'message': message},
    )]
    assert sync_manager.last_upload_attempt_ts == 5000
    assert sync_manager.get_upload_failure() == {'since': 5000, 'reason': 'server_error'}

    # with automatic backup off the streak is not reported
    with db.user_write() as write_cursor:
        db.set_settings(write_cursor, ModifiableDBSettings(premium_should_sync=False))
    assert sync_manager.get_upload_failure() is None


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('premium_limits_override', [{'max_backup_size_mb': 0}])
def test_upload_skipped_when_backup_limit_is_zero(rotkehlchen_instance: Rotkehlchen) -> None:
    """Test that upload is disabled when the premium tier does not allow backups."""
    assert rotkehlchen_instance.task_manager is not None
    with patch.object(
        rotkehlchen_instance.premium_sync_manager,
        'upload_data_to_server',
    ) as upload_mock:
        assert rotkehlchen_instance.task_manager._maybe_schedule_db_upload() is None
        success, message, restored_backup_ts = rotkehlchen_instance.premium_sync_manager.sync_data(
            action='upload',
            perform_migrations=False,
        )

    assert success is False
    assert message == 'Upload failed. Your premium plan does not include database backups.'
    assert restored_backup_ts is None
    upload_mock.assert_not_called()


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('device_limit', [1, 2])
@pytest.mark.usefixtures('desktop_device_id')
def test_device_limits(rotkehlchen_instance: Rotkehlchen, device_limit: int) -> None:
    """
    Test that registering new devices works both when we can register a new device and when the
    limit has been reached
    """
    device_registered = False
    device_limit_reached = device_limit == 1
    devices = {
        'devices': [
            {
                'device_name': 'laptop',
                'user': 'yabirgb',
                'device_identifier': '21312312',
            },
        ],
        'limit': device_limit,
    }

    def mock_devices_list(url, data, **kwargs):  # pylint: disable=unused-argument
        nonlocal devices
        if 'nest/1/devices' in url:
            return MockResponse(HTTPStatus.OK, json.dumps(devices))
        raise NotImplementedError('unexpected url')

    def mock_device_registration(url, **kwargs):  # pylint: disable=unused-argument
        nonlocal device_registered
        if device_limit_reached:
            return MockResponse(HTTPStatus.UNPROCESSABLE_ENTITY, json.dumps({'error': f'Device limit of {device_limit} exceeded'}))  # noqa: E501

        device_registered = True
        return MockResponse(HTTPStatus.CREATED, json.dumps({'registered': True}))

    def mock_device_check(url, **kwargs):  # pylint: disable=unused-argument
        # return NOT_FOUND to trigger device registration attempt
        status_code = HTTPStatus.OK if device_registered else HTTPStatus.NOT_FOUND
        return MockResponse(status_code, '')

    premium = rotkehlchen_instance.premium
    assert premium is not None

    with (
        patch.object(premium.session, 'get', side_effect=mock_devices_list),
        patch.object(premium.session, 'post', side_effect=mock_device_check),
        patch.object(premium.session, 'put', side_effect=mock_device_registration),
    ):
        if device_limit_reached is True:
            with pytest.raises(PremiumPermissionError):
                premium.authenticate_device()
        else:
            premium.authenticate_device()

    # check that the request to register the device was made when it is possible to register it
    assert device_registered != device_limit_reached


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_limits_caching(rotkehlchen_instance: Rotkehlchen) -> None:
    """Test that user limits are cached properly to avoid repeated API calls."""
    premium = rotkehlchen_instance.premium
    assert premium is not None

    premium._cached_limits = None
    assert premium._cached_limits is None

    limits_data: UserLimits = {  # mock server response for limits endpoint
        'asset_movement_matching': True,
        'current_tier': 'Pro',
        'eth_staked_limit': 32,
        'eth_staking_view': True,
        'event_analysis_view': True,
        'gnosispay': True,
        'graphs_view': True,
        'history_events_limit': 10000,
        'limit_of_devices': 3,
        'max_backup_size_mb': 100,
        'mcp': True,
        'monerium': True,
        'unlocks': {},
    }
    with patch.object(  # mock the external request
        premium.session,
        'get',
        return_value=MockResponse(200, json.dumps(limits_data)),
    ) as mock_get:  # multiple calls should use cache after first API hit
        for _i in range(3):
            assert premium.fetch_limits() == limits_data
            assert mock_get.call_count == 1  # should always be 1 after first call

    # check that cache is cleared when credentials are reset
    premium.reset_credentials(premium.credentials)
    assert premium._cached_limits is None

    with patch.object(  # after reset, next call should hit API again
        premium.session,
        'get',
        return_value=MockResponse(200, json.dumps(limits_data)),
    ) as mock_get:
        assert premium.fetch_limits() == limits_data
        assert mock_get.call_count == 1


def test_docker_device_version_update(rotki_premium_object, database):
    """Test that Docker device registration handles version updates correctly"""
    premium = rotki_premium_object
    premium.db = database  # Set the database for this test

    with (
        # Mock platform.system to return Linux (Docker detection)
        patch('rotkehlchen.premium.premium.platform.system', return_value='Linux'),
        # Mock check_docker_container to return a container ID
        patch('rotkehlchen.premium.premium.check_docker_container', return_value=('abc123def456', DOCKER_PLATFORM_KEY)),  # noqa: E501
        # Mock get_system_spec to control version
        patch('rotkehlchen.premium.premium.get_system_spec', return_value={'rotkehlchen': '1.0.0'}),  # noqa: E501
    ):
        # Test 1: Initial registration failure with device limit and no cached info
        with (
            patch.object(premium.session, 'put', return_value=MockResponse(HTTPStatus.UNPROCESSABLE_ENTITY, '{}')),  # noqa: E501
            patch.object(premium.session, 'delete') as mock_delete,
        ):
            # No cached info, should just fail
            with pytest.raises(PremiumPermissionError):
                premium._register_new_device('test_device_id')
            mock_delete.assert_not_called()

        # Save device info to cache for subsequent tests (same version as current)
        premium._set_docker_device_info('old_device_id', '1.0.0')

        # Test 2: Same version - should not delete old device
        with (
            patch.object(premium.session, 'put', return_value=MockResponse(HTTPStatus.UNPROCESSABLE_ENTITY, '{}')),  # noqa: E501
            patch.object(premium.session, 'delete') as mock_delete,
        ):
            with pytest.raises(PremiumPermissionError):
                premium._register_new_device('test_device_id')
            mock_delete.assert_not_called()

        # Update cached version to older version
        premium._set_docker_device_info('old_device_id', '0.8.0')

        # Test 3: Newer version - should delete old device and register new
        with (
            patch.object(premium.session, 'put', side_effect=[
                MockResponse(HTTPStatus.UNPROCESSABLE_ENTITY, '{}'),  # First attempt fails
                MockResponse(HTTPStatus.CREATED, '{}'),  # Second attempt after delete succeeds
            ]) as mock_put,
            patch.object(premium.session, 'delete', return_value=MockResponse(HTTPStatus.OK, '{}')) as mock_delete,  # noqa: E501
        ):
            premium._register_new_device('new_device_id')

            # Verify delete was called with old device
            mock_delete.assert_called_once()
            call_args = mock_delete.call_args
            assert call_args[1]['json']['device_identifier'] == 'old_device_id'

            # Verify registration was attempted twice
            assert mock_put.call_count == 2

            # Verify cache was updated with new device info
            cached_info = premium._get_docker_device_info()
            assert cached_info is not None
            assert cached_info[0] == 'new_device_id'
            assert cached_info[1] == '1.0.0'


def test_get_kubernetes_pod_name_reads_hostname():
    """Ensures pod name is read from /etc/hostname when K8s is detected."""
    with (
        patch.dict(os.environ, {'KUBERNETES_SERVICE_HOST': '1'}, clear=False),
        patch(
            'rotkehlchen.premium.premium.Path.read_text',
            return_value=(pod_id := 'test-pod-123'),
        ),
    ):
        assert get_kubernetes_pod_name() == pod_id
        assert check_docker_container() == (pod_id, KUBERNETES_PLATFORM_KEY)


def test_check_docker_container_detects_podman():
    """Ensures podman container IDs are detected and treated as docker platform."""
    podman_container_id = '235e0319f7ad6649a7e822f8d4e542eab7fe778de7c31663b5579fb080421249'
    mountinfo = (
        '27 23 0:22 / / rw,relatime - overlay overlay rw,lowerdir=/var/lib/containers/storage/overlay,'  # noqa: E501
        f'upperdir=/var/lib/containers/storage/overlay-containers/{podman_container_id}/userdata'
    )
    with (
        patch.dict(os.environ, {}, clear=True),
        patch('rotkehlchen.premium.premium.Path.read_text', return_value=mountinfo),
    ):
        assert check_docker_container() == (
            podman_container_id[:DOCKER_SHORT_ID_HASH_LENGTH],
            DOCKER_PLATFORM_KEY,
        )


def test_check_docker_container_detects_unraid_mountinfo() -> None:
    """Ensures unraid mountinfo paths detect docker container ID."""
    container_id = '2d66ed07ff76b4f5856eaeec47af0f473bea11737e017b0fd55552cbfe5c8eeb'
    mountinfo = (
        '89 63 0:50 /btrfs/subvolumes/e14c86c853dfe3ac7870d0859f4a40d2e93952c5283583060d9a7c951c36058b / rw,noatime - btrfs /dev/loop2 rw,discard=async,space_cache=v2,subvolid=271,subvol=/btrfs/subvolumes/e14c86c853dfe3ac7870d0859f4a40d2e93952c5283583060d9a7c951c36058b\n'  # noqa: E501
        f'101 89 0:50 /containers/{container_id}/resolv.conf /etc/resolv.conf rw,noatime - btrfs /dev/loop2 rw,discard=async,space_cache=v2,subvolid=5,subvol=/\n'  # noqa: E501
        f'102 89 0:50 /containers/{container_id}/hostname /etc/hostname rw,noatime - btrfs /dev/loop2 rw,discard=async,space_cache=v2,subvolid=5,subvol=/\n'  # noqa: E501
        f'103 89 0:50 /containers/{container_id}/hosts /etc/hosts rw,noatime - btrfs /dev/loop2 rw,discard=async,space_cache=v2,subvolid=5,subvol=/'  # noqa: E501
    )
    with (
        patch.dict(os.environ, {}, clear=True),
        patch('rotkehlchen.premium.premium.Path.read_text', return_value=mountinfo),
        patch('rotkehlchen.premium.premium.is_running_in_rotki_docker_image', return_value=False),
    ):
        assert check_docker_container() == (
            container_id[:DOCKER_SHORT_ID_HASH_LENGTH],
            DOCKER_PLATFORM_KEY,
        )


def test_extended_get_machine_id_uses_container_identifier() -> None:
    """Ensure extended_get_machine_id falls back to container identifier when needed."""
    username = 'test-user'
    container_identifier = 'abc123def456'

    with (
        patch('rotkehlchen.premium.premium.machineid.hashed_id', side_effect=machineid.MachineIdNotFound),  # noqa: E501
        patch('rotkehlchen.premium.premium.check_docker_container', return_value=(container_identifier, DOCKER_PLATFORM_KEY)),  # noqa: E501
    ):
        expected = hmac.new(
            key=username.encode(),
            msg=container_identifier.encode(),
            digestmod=hashlib.sha256,
        ).hexdigest()
        assert extended_get_machine_id(username) == expected


def test_extended_get_machine_id_handles_distroless_docker() -> None:
    """Ensure a missing shell does not prevent identifying the Docker container."""
    with (
        patch(
            'rotkehlchen.premium.premium.machineid.hashed_id',
            side_effect=FileNotFoundError(2, 'No such file or directory', '/bin/sh'),
        ),
        patch(
            'rotkehlchen.premium.premium.check_docker_container',
            return_value=((container_identifier := 'abc123def456'), DOCKER_PLATFORM_KEY),
        ),
    ):
        assert extended_get_machine_id(username := 'test-user') == hmac.new(
            key=username.encode(),
            msg=container_identifier.encode(),
            digestmod=hashlib.sha256,
        ).hexdigest()


def test_get_or_create_fallback_container_id_persists(tmp_path: Path) -> None:
    fallback_path = tmp_path / 'rotki-container-id'
    with patch('rotkehlchen.premium.premium.CONTAINER_FALLBACK_ID_FILE', fallback_path):
        generated_id = get_or_create_fallback_container_id()
        assert generated_id is not None
        assert generated_id.startswith(f'{UNKNOWN_CONTAINER_FALLBACK_ID_PREFIX}-')
        assert generated_id == fallback_path.read_text(encoding='utf-8').strip()
        assert get_or_create_fallback_container_id() == generated_id


def test_check_docker_container_uses_fallback_identifier() -> None:
    fallback_id = 'f' * 32
    with (
        patch.dict(os.environ, {}, clear=True),
        patch('rotkehlchen.premium.premium.Path.read_text', return_value='rootfs / rw'),
        patch('rotkehlchen.premium.premium.is_running_in_rotki_docker_image', return_value=True),
        patch('rotkehlchen.premium.premium.get_or_create_fallback_container_id', return_value=fallback_id),  # noqa: E501
    ):
        assert check_docker_container() == (fallback_id, DOCKER_PLATFORM_KEY)


def test_is_running_in_rotki_docker_image_detects_init_cmdline() -> None:
    with (
        patch('rotkehlchen.premium.premium.Path.read_bytes', return_value=f'{DOCKER_SUPERVISOR_PATH}\x00--mode\x00docker\x00'.encode()),  # noqa: E501
    ):
        assert is_running_in_rotki_docker_image() is True


class _ChunkUploadServer:
    """Stands in for session.post of a chunked backup upload. Answers each request with the
    next of the given responses, raising it if it is an exception, and records what was sent,
    the seconds slept between attempts and the (current, total) chunks reported as progress"""

    def __init__(self, *responses: MockResponse | Exception) -> None:
        self.responses = list(responses)
        self.ranges: list[str] = []
        self.upload_ids: list[str | None] = []
        self.chunks: list[bytes] = []
        self.sleeps: list[float] = []
        self.progress: list[tuple[int, int]] = []

    def post(self, url: str, data: dict, files: dict, headers: dict, timeout: int) -> MockResponse:
        assert 'nonce' in data  # every attempt is signed again
        self.ranges.append(headers['Content-Range'].removeprefix('bytes ').split('/')[0])
        self.upload_ids.append(data.get('upload_id'))
        self.chunks.append(files['chunk_data'][1])
        if isinstance(response := self.responses.pop(0), Exception):
            raise response
        return response

    def add_message(self, message_type: WSMessageType, data: dict) -> None:
        assert message_type == WSMessageType.DATABASE_UPLOAD_PROGRESS
        self.progress.append((data['current_chunk'], data['total_chunks']))


def _partial(upload_id: str = 'abc') -> MockResponse:
    return MockResponse(HTTPStatus.PARTIAL_CONTENT, json.dumps({'upload_id': upload_id}))


def _range_mismatch(expected_start: int, upload_id: str = 'abc') -> MockResponse:
    return MockResponse(
        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
        json.dumps({'error_code': 'range_mismatch', 'expected_start': expected_start, 'upload_id': upload_id}),  # noqa: E501
    )


# three chunks of the 10 byte chunk size patched in, shrinking down to 4 bytes
BACKUP_BLOB: Final = bytes(range(25))
DONE: Final = MockResponse(HTTPStatus.OK, '{"success": true}')
CUT_OFF_FAILURES: Final = (
    requests.exceptions.ReadTimeout('read timed out'),
    MockResponse(499, 'Client Closed Request'),
    MockResponse(HTTPStatus.REQUEST_TIMEOUT, 'Request Timeout'),
)


@pytest.fixture(name='chunk_upload')
def fixture_chunk_upload(
        rotki_premium_credentials: PremiumCredentials,
        username: str,
        database: DBHandler,
) -> Callable[[_ChunkUploadServer], None]:
    """Uploads BACKUP_BLOB in 10 byte chunks to the given fake server"""
    premium = Premium(
        credentials=rotki_premium_credentials,
        username=username,
        msg_aggregator=MessagesAggregator(),
        db=database,
    )

    def upload(server: _ChunkUploadServer) -> None:
        with (
            patch('rotkehlchen.premium.premium.UPLOAD_CHUNK_SIZE', 10),
            patch('rotkehlchen.premium.premium.MIN_UPLOAD_CHUNK_SIZE', 4),
            patch('rotkehlchen.premium.premium.cancellable_sleep', side_effect=server.sleeps.append),  # noqa: E501
            patch.object(premium.session, 'post', side_effect=server.post),
            patch.object(premium.msg_aggregator, 'add_message', side_effect=server.add_message),
        ):
            try:
                premium.upload_data(BACKUP_BLOB, our_hash='hash', last_modify_ts=Timestamp(1))
            finally:
                assert server.responses == []  # every response was asked for

    return upload


@pytest.mark.parametrize(('failure', 'expected_sleep'), [
    (requests.exceptions.ConnectionError('connection refused'), 2),
    (requests.exceptions.ConnectTimeout('connect timed out'), 2),
    (MockResponse(HTTPStatus.BAD_GATEWAY, '<html>bad gateway</html>'), 2),
    (MockResponse(HTTPStatus.TOO_MANY_REQUESTS, 'slow down', headers={'Retry-After': '7'}), 7),
    (MockResponse(HTTPStatus.TOO_MANY_REQUESTS, 'slow down', headers={'Retry-After': '999'}), 60),
    (MockResponse(HTTPStatus.TOO_MANY_REQUESTS, 'slow down'), 2),
])
def test_upload_retries_failed_chunk(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        failure: MockResponse | Exception,
        expected_sleep: float,
) -> None:
    """A chunk that failed in a way waiting can fix is sent again at the same size, after a
    delay, as part of the same upload instead of failing the whole upload"""
    chunk_upload(server := _ChunkUploadServer(_partial(), failure, _partial(), DONE))
    assert server.ranges == ['0-9', '10-19', '10-19', '20-24']
    assert server.upload_ids == [None, 'abc', 'abc', 'abc']
    assert server.sleeps == [expected_sleep]
    assert server.progress == [(1, 3), (2, 3), (3, 3)]


@pytest.mark.parametrize('failure', CUT_OFF_FAILURES)
def test_upload_shrinks_cut_off_chunk(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        failure: MockResponse | Exception,
) -> None:
    """A chunk cut off before it arrived is sent again at half the size, which the rest of
    the upload keeps, so a slow link that can't finish a whole chunk in time still can"""
    chunk_upload(server := _ChunkUploadServer(_partial(), failure, _partial(), _partial(), DONE))
    assert server.ranges == ['0-9', '10-19', '10-14', '15-19', '20-24']
    assert server.upload_ids == [None, 'abc', 'abc', 'abc', 'abc']
    assert server.sleeps == [2]
    assert server.progress == [(1, 3), (2, 3), (2, 4), (3, 4), (4, 4)]


def test_upload_resumes_from_expected_start(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """When the server answers a retried chunk with a range mismatch that says how much it
    already holds, the upload continues from there, even in the middle of a chunk"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(),
        MockResponse(HTTPStatus.BAD_GATEWAY, 'bad gateway'),  # the server got 15 of 20 bytes
        _range_mismatch(expected_start=15),
        DONE,
    ))
    assert server.ranges == ['0-9', '10-19', '10-19', '15-24']
    assert server.upload_ids == [None, 'abc', 'abc', 'abc']
    assert server.chunks[3] == BACKUP_BLOB[15:]
    assert server.sleeps == [2]  # resuming forward needs no wait
    assert server.progress == [(1, 3), (2, 3), (2, 2)]


def test_upload_resume_takes_upload_id_from_server(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """If the response to the first chunk was lost, the upload_id of the range mismatch
    is used to continue the upload the server holds"""
    chunk_upload(server := _ChunkUploadServer(
        requests.exceptions.ConnectionError('connection dropped'),
        _range_mismatch(expected_start=10, upload_id='xyz'),
        _partial(upload_id='xyz'),
        DONE,
    ))
    assert server.ranges == ['0-9', '0-9', '10-19', '20-24']
    assert server.upload_ids == [None, None, 'xyz', 'xyz']
    assert server.sleeps == [2]


def test_upload_restarts_when_server_names_another_upload(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A range mismatch about another upload than the one sent to starts a new upload
    instead of continuing one the client knows nothing about"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(),
        _range_mismatch(expected_start=10, upload_id='other'),
        _partial(upload_id='new'),
        _partial(upload_id='new'),
        DONE,
    ))
    assert server.ranges == ['0-9', '10-19', '0-9', '10-19', '20-24']
    assert server.upload_ids == [None, 'abc', None, 'new', 'new']
    assert server.sleeps == [2]  # backs off like a failed chunk


def test_upload_fails_when_server_keeps_naming_another_upload(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """Restarts for another upload use up the attempts of a failed chunk, so a server that
    keeps doing it fails the upload instead of being sent the backup back to back"""
    server = _ChunkUploadServer(
        _partial(),
        _range_mismatch(expected_start=10, upload_id='other'),
        *[_partial(), _range_mismatch(expected_start=10, upload_id='other')] * 3,
    )
    with pytest.raises(RemoteError):
        chunk_upload(server)

    assert server.ranges == ['0-9', '10-19'] * 4
    assert server.sleeps == [2, 5, 10]


@pytest.mark.parametrize('upload_id', [True, ''])
def test_upload_ignores_invalid_upload_id_in_range_mismatch(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        upload_id: bool | str,
) -> None:
    """An upload_id that is not a usable id, such as a bool or an empty string, is not sent
    with the next chunks"""
    chunk_upload(server := _ChunkUploadServer(
        MockResponse(
            HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
            json.dumps({'error_code': 'range_mismatch', 'expected_start': 0, 'upload_id': upload_id}),  # noqa: E501
        ),
        _partial(),
        _partial(),
        DONE,
    ))
    assert server.ranges == ['0-9', '0-9', '10-19', '20-24']
    assert server.upload_ids == [None, None, 'abc', 'abc']


def test_upload_starts_over_when_server_does_not_recognize_smaller_retry(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """Nest versions that recognize only a retry reaching the end as the stored backup answer
    the smaller retry of a cut off last chunk with a 416 to start over, which uploads the
    backup again"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(),
        _partial(),
        requests.exceptions.ReadTimeout('read timed out'),
        _range_mismatch(expected_start=0),
        *[_partial()] * 6,
        DONE,
    ))
    assert server.ranges == [  # the chunk stays smaller after the cut off
        '0-9', '10-19', '20-24', '20-23', '0-3', '4-7', '8-11', '12-15', '16-19', '20-23', '24-24',
    ]
    assert server.sleeps == [2, 2]


def test_upload_fails_when_server_goes_back(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A server that reports less of the upload than it already accepted fails the upload"""
    server = _ChunkUploadServer(_partial(), _partial(), _range_mismatch(expected_start=5))
    with pytest.raises(RemoteError, match='reported less of the upload'):
        chunk_upload(server)

    assert server.ranges == ['0-9', '10-19', '20-24']


def test_upload_is_bounded_when_server_oscillates(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A server that keeps sending the upload back to the start and forward again can't keep
    it going forever, as each move forward resets the retries of a chunk"""
    server = _ChunkUploadServer(
        _partial(),
        *[_range_mismatch(expected_start=0), _range_mismatch(expected_start=10)] * 11,
        _range_mismatch(expected_start=0),
    )
    with pytest.raises(RemoteError, match='after 24 requests'):  # 2 * ceil(25 / 4) + 10
        chunk_upload(server)

    assert len(server.ranges) == 24


@pytest.mark.parametrize('response_text', [
    '{"error": "Range mismatch"}',  # nest versions before expected_start
    '{"error_code": "range_mismatch", "expected_start": "15"}',
    '{"error_code": "range_mismatch", "expected_start": 25}',  # past the end of the backup
    'Range Not Satisfiable',
])
def test_upload_fails_on_416_without_expected_start(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        response_text: str,
) -> None:
    """A 416 that does not say where to continue fails the upload after the one immediate
    retry other refusals get, as before resuming existed"""
    mismatch = MockResponse(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, response_text)
    server = _ChunkUploadServer(_partial(), mismatch, mismatch)
    with pytest.raises(RemoteError, match='Could not upload database backup due to'):
        chunk_upload(server)

    assert server.ranges == ['0-9', '10-19', '10-19']
    assert server.sleeps == []


def test_upload_fails_when_range_mismatch_does_not_move(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A server that keeps asking for the range already sent uses up the retries"""
    server = _ChunkUploadServer(_partial(), *[_range_mismatch(expected_start=10)] * 4)
    with pytest.raises(RemoteError, match='Could not upload database backup due to'):
        chunk_upload(server)

    assert server.ranges == ['0-9', *['10-19'] * 4]
    assert server.sleeps == [2, 5, 10]


@pytest.mark.parametrize(('response', 'error'), [
    (MockResponse(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'Payload size is too big'), RemoteError),
    (MockResponse(HTTPStatus.BAD_REQUEST, '{"error_code": "backup_size_limit_exceeded"}'), BackupTooLargeError),  # noqa: E501
])
def test_upload_does_not_retry_size_rejections(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        response: MockResponse,
        error: type[Exception],
) -> None:
    """A backup the server refuses for its size fails at once, as retrying can't fix it"""
    server = _ChunkUploadServer(_partial(), response)
    with pytest.raises(error):
        chunk_upload(server)

    assert server.ranges == ['0-9', '10-19']
    assert server.sleeps == []


def test_upload_fails_when_server_errors_persist(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A chunk the server keeps failing fails the upload after the last delay"""
    server = _ChunkUploadServer(_partial(), *[MockResponse(HTTPStatus.SERVICE_UNAVAILABLE, 'x')] * 4)  # noqa: E501
    with pytest.raises(RemoteError) as exc_info:
        chunk_upload(server)

    assert exc_info.value.cause == cause_for_status(HTTPStatus.SERVICE_UNAVAILABLE)
    assert server.ranges == ['0-9', *['10-19'] * 4]
    assert server.sleeps == [2, 5, 10]


@pytest.mark.parametrize('failure', CUT_OFF_FAILURES)
def test_upload_fails_when_cut_offs_persist(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        failure: MockResponse | Exception,
) -> None:
    """A chunk that keeps getting cut off shrinks to the smallest size, which then gets the
    usual retries before the upload fails"""
    server = _ChunkUploadServer(_partial(), *[failure] * 6)
    with pytest.raises(RemoteError) as exc_info:
        chunk_upload(server)

    assert exc_info.value.cause == FailureCause.NETWORK  # not a refusal of the server
    if isinstance(failure, MockResponse):
        assert 'too slow' in str(exc_info.value)
    assert server.ranges == ['0-9', '10-19', '10-14', *['10-13'] * 4]
    assert server.sleeps == [2, 2, 2, 5, 10]


@pytest.mark.parametrize(('failure', 'retried_range'), [
    (requests.exceptions.ConnectionError('connection closed after the answer'), '20-24'),
    # a cut off retry is smaller, so it is no longer the last chunk
    (requests.exceptions.ReadTimeout('read timed out'), '20-23'),
])
def test_upload_done_when_retry_of_stored_last_chunk_gets_200(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        failure: Exception,
        retried_range: str,
) -> None:
    """When the answer to the last chunk is lost after the server stored it, the server
    answers the retry with a 200 as it holds the whole backup, which ends the upload"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(),
        _partial(),
        failure,
        MockResponse(HTTPStatus.OK, '{"success": true, "range": null, "upload_id": "abc", "msg": null}'),  # noqa: E501
    ))
    assert server.ranges == ['0-9', '10-19', '20-24', retried_range]
    assert server.sleeps == [2]


@pytest.mark.parametrize('response_text', [
    '<html>Sign in to the network</html>',
    '{"success": false}',
    '{"error": "upload failed"}',
])
def test_upload_fails_on_200_not_from_nest(
        chunk_upload: Callable[[_ChunkUploadServer], None],
        response_text: str,
) -> None:
    """A 200 that does not say the backup is stored, such as a captive portal's page, fails
    the upload instead of counting as a finished one"""
    server = _ChunkUploadServer(MockResponse(HTTPStatus.OK, response_text))
    with pytest.raises(RemoteError, match='unexpected answer') as exc_info:
        chunk_upload(server)

    assert exc_info.value.cause == FailureCause.BAD_DATA
    assert server.ranges == ['0-9']


def test_upload_resumes_when_upload_id_types_differ(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """The upload_id of a range mismatch is the same upload when only its json type differs"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(upload_id='42'),
        requests.exceptions.ConnectionError('connection dropped'),
        MockResponse(
            HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
            json.dumps({'error_code': 'range_mismatch', 'expected_start': 20, 'upload_id': 42}),
        ),
        DONE,
    ))
    assert server.ranges == ['0-9', '10-19', '10-19', '20-24']
    assert server.upload_ids == [None, '42', '42', '42']


def test_upload_keeps_immediate_retry_after_transient_failure(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A refusal after a transient failure of the same chunk still gets its immediate retry"""
    chunk_upload(server := _ChunkUploadServer(
        _partial(),
        MockResponse(HTTPStatus.BAD_GATEWAY, 'bad gateway'),
        MockResponse(HTTPStatus.UNAUTHORIZED, '{"error": "nonce already used"}'),
        _partial(),
        DONE,
    ))
    assert server.ranges == ['0-9', '10-19', '10-19', '10-19', '20-24']
    assert server.sleeps == [2]


def test_upload_fails_when_connection_errors_persist(
        chunk_upload: Callable[[_ChunkUploadServer], None],
) -> None:
    """A chunk that keeps failing to connect fails the upload at the same chunk size"""
    server = _ChunkUploadServer(_partial(), *[requests.exceptions.ConnectionError('refused')] * 4)
    with pytest.raises(RemoteError) as exc_info:
        chunk_upload(server)

    assert exc_info.value.cause == FailureCause.NETWORK
    assert server.ranges == ['0-9', *['10-19'] * 4]
    assert server.sleeps == [2, 5, 10]
