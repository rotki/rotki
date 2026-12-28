import base64
import hashlib
import hmac
import json
import sqlite3
import tempfile
import threading
from contextlib import ExitStack, closing
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
import requests

from rotkehlchen.accounting.constants import FREE_PNL_EVENTS_LIMIT, FREE_REPORTS_LOOKUP_LIMIT
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.data_handler import RemoteBackup
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteBackupDowngrade, RemoteError
from rotkehlchen.premium.premium import (
    Premium,
    PremiumCredentials,
    RemoteMetadata,
    _key_rejected_error,
    get_free_capabilities,
)
from rotkehlchen.premium.sync import (
    PASSWORD_CHANGE_SIZE_TOLERANCE_BYTES,
    PremiumSyncManager,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_async_response,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.tests.utils.premium import (
    VALID_PREMIUM_KEY,
    VALID_PREMIUM_SECRET,
    create_patched_requests_get_for_premium,
)
from rotkehlchen.types import Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Iterator
    from tempfile import _TemporaryFileWrapper

    from rotkehlchen.api.server import APIServer


@pytest.fixture
def mock_upload_preparation(rotkehlchen_api_server: APIServer) -> Iterator[None]:
    """Keep upload-result tests independent of full database export and backup encryption."""
    def export_small_db(tempdbfile: _TemporaryFileWrapper[bytes]) -> Path:
        tempdbpath = Path(tempdbfile.name)
        tempdbfile.close()
        with closing(sqlite3.connect(tempdbpath)) as conn:
            conn.execute('CREATE TABLE backup(payload BLOB)')
        return tempdbpath

    def prepared_backup(tempdbpath: Path, **_kwargs: object) -> tuple[bytearray, str]:
        tempdbpath.unlink()
        return bytearray(b'backup payload'), 'backup-hash'

    data = rotkehlchen_api_server.rest_api.rotkehlchen.data
    with (
        patch.object(data.db, 'export_unencrypted', side_effect=export_small_db),
        patch.object(
            data,
            'compress_and_encrypt_db',
            side_effect=prepared_backup,
        ),
    ):
        yield


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('mock_upload_preparation')
def test_upload_db(rotkehlchen_api_server: APIServer) -> None:
    """Just a smoke test that the api works fine. Would have prevented:
    https://github.com/rotki/rotki/issues/6524.

    We don't test the actual upload here, as the various scenarios are tested in
    tests/integration/test_premium.py
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    patches = [patch.object(
        rotki.premium.session,
        verb,
        return_value=MockResponse(200, '{}'),
    ) for verb in ('put', 'post')]
    patches.append(create_patched_requests_get_for_premium(
        session=rotki.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=b'',
        metadata_data_size=9999999999,
        saved_data=b'foo',
    ))

    with ExitStack() as stack:
        [stack.enter_context(patch) for patch in patches]  # pylint: disable=expression-not-assigned
        response = requests.put(api_url_for(
            rotkehlchen_api_server,  # testing normal flow works fine
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'upload'})
        task_id = assert_ok_async_response(response)
        result = wait_for_async_task(rotkehlchen_api_server, task_id)
        assert result['message'] == ''
        assert result['result'] is True

        response = requests.put(api_url_for(
            rotkehlchen_api_server,  # test for invalid action arg
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'invalid_action'})
        assert_error_response(response, contained_in_msg='Must be one of: upload, download')


SIZE_LIMIT_MSG = 'Uploaded database is bigger than the maximum allowed for your tier'


def _force_upload(rotkehlchen_api_server: APIServer, post_response: MockResponse) -> dict:
    """Forces an upload against a server answering every chunk with post_response and
    returns the outcome of the task"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with (
        create_patched_requests_get_for_premium(
            session=rotki.premium.session,
            metadata_last_modify_ts=0,
            metadata_data_hash='remote_hash',
            metadata_data_size=2,
            saved_data=b'foo',
        ),
        patch.object(rotki.premium.session, 'post', return_value=post_response),
    ):
        response = requests.put(api_url_for(
            rotkehlchen_api_server,
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'upload'})
        task_id = assert_ok_async_response(response)
        return wait_for_async_task(rotkehlchen_api_server, task_id)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('mock_upload_preparation')
def test_upload_db_failure_reason_is_returned(rotkehlchen_api_server: APIServer) -> None:
    """A failed forced upload must return its reason as an error, not as result False with the
    reason in the message, which the frontend would drop. A server error that is not marked
    as a size limit rejection stays a gateway error, whatever its message says."""
    assert_error_async_response(
        _force_upload(rotkehlchen_api_server, MockResponse(
            HTTPStatus.BAD_REQUEST,
            json.dumps({'success': False, 'msg': SIZE_LIMIT_MSG}),
        )),
        contained_in_msg=f'Upload failed. Could not upload database backup due to: {SIZE_LIMIT_MSG}',  # noqa: E501
        status_code=HTTPStatus.BAD_GATEWAY,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('mock_upload_preparation')
def test_upload_db_refused_by_server_for_size(rotkehlchen_api_server: APIServer) -> None:
    """A backup the server refuses for exceeding the tier's size is a conflict with the plan,
    not a gateway error, and retrying it is pointless"""
    outcome = _force_upload(rotkehlchen_api_server, MockResponse(
        HTTPStatus.BAD_REQUEST,
        json.dumps({
            'success': False,
            'msg': SIZE_LIMIT_MSG,
            'error_code': 'backup_size_limit_exceeded',
        }),
    ))
    assert_error_async_response(
        outcome,
        contained_in_msg='Upload failed. The rotki server refused the backup because it is bigger than your plan allows.',  # noqa: E501
        status_code=HTTPStatus.CONFLICT,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('premium_limits_override', [{'max_backup_size_mb': 1}])
def test_upload_db_too_big_for_tier(rotkehlchen_api_server: APIServer) -> None:
    """A backup found too big for the tier before uploading is a conflict too"""
    with patch('rotkehlchen.data_handler.BYTES_PER_MB', 1):  # make the tiny test DB too big
        outcome = _force_upload(rotkehlchen_api_server, MockResponse(HTTPStatus.OK, '{}'))

    assert_error_async_response(
        outcome,
        contained_in_msg='Upload failed. The compressed database does not fit in the 1 MB your plan allows for backups.',  # noqa: E501
        status_code=HTTPStatus.CONFLICT,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_upload_db_plan_without_backups(rotkehlchen_api_server: APIServer) -> None:
    """A forced upload on a plan that includes no backups says so, instead of a bare
    'Upload failed.' that leaves the user guessing"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with (
        patch.object(rotki.premium, 'get_capabilities', return_value={'max_backup_size_mb': 0}),
        patch.object(rotki.premium_sync_manager, 'upload_data_to_server') as upload_mock,
    ):
        response = requests.put(api_url_for(
            rotkehlchen_api_server,
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'upload'})
        task_id = assert_ok_async_response(response)
        assert_error_async_response(
            response_data=wait_for_async_task(rotkehlchen_api_server, task_id),
            contained_in_msg='Upload failed. Your premium plan does not include database backups.',
            status_code=HTTPStatus.BAD_GATEWAY,
        )
    upload_mock.assert_not_called()


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('remote_size', ['smaller', 'slightly_bigger', 'over_tolerance'])
def test_password_change_makes_backup_upload_due(
        rotkehlchen_api_server: APIServer,
        username: str,
        db_password: str,
        remote_size: Literal['smaller', 'slightly_bigger', 'over_tolerance'],
) -> None:
    """The backup on the server is encrypted with the password it was made with. After a
    password change it is replaced at the next scheduled upload, even though it holds the
    latest data and an upload was attempted less than an hour ago. That also holds when it
    is a few bytes bigger than the new backup, since the compressed size shifts slightly,
    but not when the difference exceeds the small byte tolerance and so may represent data
    this DB lacks. Once replaced, a bigger remote backup is refused again."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    db, sync_manager = rotki.data.db, rotki.premium_sync_manager
    with db.conn.read_ctx() as cursor:
        backup_ts = db.get_setting(cursor, name='last_write_ts')
    recent_upload_ts = ts_now()
    sync_manager.last_upload_attempt_ts = recent_upload_ts
    with db.conn.write_ctx() as write_cursor:
        db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
            value=recent_upload_ts,
        )
    with patch.object(rotki.premium, 'get_capabilities', return_value={'max_backup_size_mb': 100}):
        assert sync_manager.check_if_should_sync(force_upload=False) == (False, None)
        # Use the same second as the previous write to verify that changing the password
        # still advances last_write_ts strictly past the remote backup timestamp.
        with patch('rotkehlchen.db.dbhandler.ts_now', return_value=backup_ts):
            assert_simple_ok_response(requests.patch(
                api_url_for(rotkehlchen_api_server, 'userpasswordchangeresource', name=username),
                json={'name': username, 'current_password': db_password, 'new_password': 'foo'},
            ))
        with db.conn.read_ctx() as cursor:
            assert db.get_setting(cursor, name='last_write_ts') == (
                password_change_ts := Timestamp(backup_ts + 1)
            )
            assert db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
            ) == password_change_ts

        # Recreating the manager simulates an app restart before the scheduled upload.
        # The persisted password-change marker must keep the upload immediately due.
        restarted_sync_manager = PremiumSyncManager(
            migration_manager=sync_manager.migration_manager,
            data=rotki.data,
        )
        restarted_sync_manager.premium = rotki.premium
        sync_manager = restarted_sync_manager
        assert sync_manager.last_upload_attempt_ts == 0

        with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
            new_backup, _ = rotki.data.compress_and_encrypt_db(
                tempdbpath=db.export_unencrypted(tempdbfile),
                last_modify_ts=password_change_ts,
            )
        # Bigger than the new backup, yet within the small absolute tolerance, so that only
        # the remote modification time decides the size check.
        within_tolerance_size = len(new_backup) + 100
        over_tolerance_size = len(new_backup) + PASSWORD_CHANGE_SIZE_TOLERANCE_BYTES + 1
        with (
            create_patched_requests_get_for_premium(
                session=rotki.premium.session,
                metadata_last_modify_ts=backup_ts,
                metadata_data_hash='remote_hash',
                metadata_data_size={
                    'smaller': 2,
                    'slightly_bigger': within_tolerance_size,
                    'over_tolerance': over_tolerance_size,
                }[remote_size],
                saved_data=b'foo',
            ),
            patch.object(
                rotki.premium.session,
                'post',
                return_value=MockResponse(HTTPStatus.OK, '{"success": true}'),
            ) as post_mock,
        ):
            assert sync_manager.check_if_should_sync(force_upload=False) == (True, None)
            if remote_size == 'over_tolerance':
                assert sync_manager.maybe_upload_data_to_server() == (
                    False, 'Remote database bigger than the local one',
                )
                assert post_mock.call_count == 0
                return

            assert sync_manager.maybe_upload_data_to_server() == (True, None)
            assert post_mock.call_count == 1
        with db.conn.read_ctx() as cursor:
            assert db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
            ) == 0

        # the remote backup now has the new password, so the size check applies to it again
        with db.conn.write_ctx() as write_cursor:
            db.set_setting(write_cursor, name='last_write_ts', value=password_change_ts + 100)
        with (
            create_patched_requests_get_for_premium(
                session=rotki.premium.session,
                metadata_last_modify_ts=password_change_ts,
                metadata_data_hash='remote_hash',
                metadata_data_size=len(new_backup) * 2,
                saved_data=b'foo',
            ),
            patch.object(rotki.premium.session, 'post') as post_mock,
        ):
            assert sync_manager.maybe_upload_data_to_server() == (
                False, 'Remote database bigger than the local one',
            )
        assert post_mock.call_count == 0


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_password_change_during_backup_upload_stays_due(
        rotkehlchen_api_server: APIServer,
        username: str,
        db_password: str,
) -> None:
    """An upload encrypted before a password change must not satisfy that password change."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    db, sync_manager = rotki.data.db, rotki.premium_sync_manager
    with db.conn.read_ctx() as cursor:
        backup_ts = db.get_setting(cursor, name='last_write_ts')

    def change_password_during_upload(*args: object, **kwargs: object) -> MockResponse:
        assert_simple_ok_response(requests.patch(
            api_url_for(rotkehlchen_api_server, 'userpasswordchangeresource', name=username),
            json={'name': username, 'current_password': db_password, 'new_password': 'foo'},
        ))
        return MockResponse(HTTPStatus.OK, '{"success": true}')

    with (
        create_patched_requests_get_for_premium(
            session=rotki.premium.session,
            metadata_last_modify_ts=Timestamp(backup_ts - 1),
            metadata_data_hash='remote_hash',
            metadata_data_size=2,
            saved_data=b'foo',
        ),
        patch.object(rotki.premium.session, 'post', side_effect=change_password_during_upload),
    ):
        assert sync_manager.maybe_upload_data_to_server() == (True, None)

    with db.conn.read_ctx() as cursor:
        pending_password_change_ts = db.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
        )
    assert pending_password_change_ts is not None
    assert pending_password_change_ts > backup_ts
    assert sync_manager.last_upload_attempt_ts == 0


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_pull_db_without_remote_backup(rotkehlchen_api_server: APIServer) -> None:
    """A forced download with no backup on the server is a not found, not a gateway error"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with (
        patch.object(rotki.premium_sync_manager, '_query_last_data_metadata'),
        patch.object(rotki.premium, 'pull_data', return_value=None),
    ):
        response = requests.put(api_url_for(
            rotkehlchen_api_server,
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'download'})
        task_id = assert_ok_async_response(response)
        assert_error_async_response(
            response_data=wait_for_async_task(rotkehlchen_api_server, task_id),
            contained_in_msg='There is no database backup on the server.',
            status_code=HTTPStatus.NOT_FOUND,
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize(('legacy', 'restored_backup_ts'), [(True, None), (False, 1760882400)])
def test_pull_db(
        rotkehlchen_api_server: APIServer,
        legacy: bool,
        restored_backup_ts: Timestamp | None,
) -> None:
    """Just a smoke test that the api works fine for this endpoint, and that a forced
    download returns the authenticated timestamp of the restored backup.

    Actual functionality tested in tests/integration/test_premium.py
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    patches = [patch.object(
        rotki.premium.session,
        verb,
        return_value=MockResponse(200, '{}'),
    ) for verb in ('put', 'post')]
    patches.extend((
        create_patched_requests_get_for_premium(
            session=rotki.premium.session,
            metadata_last_modify_ts=restored_backup_ts or 0,
            metadata_data_hash=b'',
            metadata_data_size=9999999999,
            saved_data=b'foo',
        ), patch.object(
            rotki.premium_sync_manager.data,
            'decrypt_db',
            return_value=RemoteBackup(legacy=legacy, last_modify_ts=restored_backup_ts, user_db=b''),  # noqa: E501
        ), patch.object(
            rotki.premium_sync_manager.data,
            'restore_db',
            return_value=None,
        )))

    with ExitStack() as stack:
        [stack.enter_context(patch) for patch in patches]  # pylint: disable=expression-not-assigned
        response = requests.put(api_url_for(
            rotkehlchen_api_server,  # testing normal flow works fine
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'download'})
        task_id = assert_ok_async_response(response)
        result = wait_for_async_task(rotkehlchen_api_server, task_id)
        assert result['message'] == ''
        assert result['result'] == {'last_modify_ts': restored_backup_ts}


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_logout_waits_for_database_restore(
        rotkehlchen_api_server: APIServer,
        username: str,
) -> None:
    """Logout must neither cancel the restore task nor tear its database down mid-replacement."""
    rest_api = rotkehlchen_api_server.rest_api
    rotki = rest_api.rotkehlchen
    assert rotki.premium is not None
    restore_started = threading.Event()
    finish_restore = threading.Event()
    cancellation_started = threading.Event()
    cancel_api_tasks = rest_api._cancel_api_tasks

    def paused_restore(_user_db: bytes) -> None:
        restore_started.set()
        assert finish_restore.wait(timeout=10), 'Test did not release the paused database restore'

    def tracked_cancel_api_tasks(reason: str) -> None:
        cancellation_started.set()
        cancel_api_tasks(reason)

    with (
        create_patched_requests_get_for_premium(
            session=rotki.premium.session,
            metadata_last_modify_ts=0,
            metadata_data_hash=b'',
            metadata_data_size=9999999999,
            saved_data=b'backup',
        ),
        patch.object(
            rotki.premium_sync_manager.data,
            'decrypt_db',
            return_value=RemoteBackup(legacy=True, last_modify_ts=None, user_db=b'database'),
        ),
        patch.object(rotki.premium_sync_manager.data, 'restore_db', side_effect=paused_restore),
        patch.object(rotki.premium_sync_manager.migration_manager, 'maybe_migrate_data'),
        patch.object(rest_api, '_cancel_api_tasks', side_effect=tracked_cancel_api_tasks),
        patch.object(rotki, 'logout', wraps=rotki.logout) as logout,
    ):
        response = requests.put(api_url_for(
            rotkehlchen_api_server,
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'download'})
        task_id = assert_ok_async_response(response)
        assert restore_started.wait(timeout=10), 'Database restore did not start'
        task = next(task for task in rotki.api_tasks if task.task_id == task_id)
        assert task.cancellation_token is not None

        logout_response: list[requests.Response] = []
        logout_thread = threading.Thread(target=lambda: logout_response.append(requests.patch(
            api_url_for(rotkehlchen_api_server, 'usersbynameresource', name=username),
            json={'action': 'logout'},
        )))
        logout_thread.start()
        assert cancellation_started.wait(timeout=10), 'Logout did not try to cancel API tasks'

        assert logout_thread.is_alive()
        assert task.cancellation_token.cancelled is False
        assert logout.call_count == 0
        assert rotki.user_is_logged_in is True

        finish_restore.set()
        logout_thread.join(timeout=10)

        assert logout_thread.is_alive() is False
        assert len(logout_response) == 1
        assert_simple_ok_response(logout_response[0])
        assert logout.call_count == 1
        assert rotki.user_is_logged_in is False


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_pull_db_refuses_legacy_backup_after_v1_sync(rotkehlchen_api_server: APIServer) -> None:
    """A forced download of a legacy backup, once this device synced the current format,
    fails with a message saying which device to update"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with rotki.data.db.conn.write_ctx() as write_cursor:
        rotki.data.db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
            value=Timestamp(1),
        )

    with create_patched_requests_get_for_premium(
        session=rotki.premium.session,
        metadata_last_modify_ts=0,
        metadata_data_hash=b'',
        metadata_data_size=9999999999,
        saved_data=(Path(__file__).resolve().parent.parent / 'data' / 'remote_encrypted_db.bin').read_bytes(),  # noqa: E501
    ), patch.object(rotki.data, 'restore_db') as restore_db:
        response = requests.put(api_url_for(
            rotkehlchen_api_server,
            'userpremiumsyncresource',
        ), json={'async_query': True, 'action': 'download'})
        task_id = assert_ok_async_response(response)
        assert_error_async_response(
            response_data=wait_for_async_task(rotkehlchen_api_server, task_id),
            contained_in_msg=str(RemoteBackupDowngrade()),
            status_code=HTTPStatus.CONFLICT,
        )
    assert restore_db.call_count == 0


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('username', ['yabirgb'])
def test_get_premium_devices(
        rotkehlchen_api_server: APIServer,
        desktop_device_id: str,
) -> None:
    """Test the GET /premium/devices endpoint with mocked external requests."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    devices_data = {
        'devices': [
            {
                'device_name': 'laptop',
                'user': 'yabirgb',
                'device_identifier': '21312312',
            },
            {
                'device_name': 'desktop',
                'user': 'yabirgb',
                'device_identifier': desktop_device_id,
            },
        ],
        'limit': 3,
    }

    with patch.object(  # mock the external request
        rotki.premium.session,
        'get',
        return_value=MockResponse(200, json.dumps(devices_data)),
    ) as mock_get:
        response = requests.get(api_url_for(
            rotkehlchen_api_server,
            'premiumdevicesresource',
        ))
        result = assert_proper_sync_response_with_result(response)
        assert result == devices_data | {'current_device_id': desktop_device_id}

        # verify the external request was made correctly
        mock_get.assert_called_once()


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_premium_devices_error(rotkehlchen_api_server: APIServer) -> None:
    """Test the GET /premium/devices endpoint with external request error."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    # Mock external request error
    with patch.object(
        rotki.premium.session,
        'get',
        side_effect=requests.exceptions.RequestException('Network error'),
    ):
        response = requests.get(api_url_for(
            rotkehlchen_api_server,
            'premiumdevicesresource',
        ))
        assert_error_response(
            response=response,
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='Network error',
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('desktop_device_id')
def test_delete_premium_device(rotkehlchen_api_server: APIServer) -> None:
    """Test the DELETE /premium/devices endpoint with mocked external requests."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    with patch.object(  # mock the external request
        rotki.premium.session,
        'delete',
        return_value=MockResponse(200, '{}'),
    ) as mock_delete:
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'premiumdevicesresource'),
            json={'device_identifier': '21312312'},
        )
        result = assert_proper_sync_response_with_result(response)
        assert result is True

        # verify the external request was made correctly
        mock_delete.assert_called_once()


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('desktop_device_id')
def test_delete_premium_device_error(rotkehlchen_api_server: APIServer) -> None:
    """Test the DELETE /premium/devices endpoint with external request error."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    with patch.object(   # mock external request error
        rotki.premium.session,
        'delete',
        side_effect=requests.exceptions.RequestException('Network error'),
    ):
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'premiumdevicesresource'),
            json={'device_identifier': '21312312'},
        )
        assert_error_response(
            response=response,
            status_code=HTTPStatus.BAD_GATEWAY,
            contained_in_msg='Network error',
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('desktop_device_id')
def test_authenticate_device_race_condition(rotkehlchen_api_server: APIServer) -> None:
    """Test device authentication handles race condition when
     device is registered by another process."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    # mock the check endpoint to return NOT_FOUND (device not registered)
    check_response = MockResponse(HTTPStatus.NOT_FOUND, '{}')

    # mock the registration endpoint to return 409
    # (simulating race condition where device was registered by another process)
    register_response = MockResponse(
        HTTPStatus.CONFLICT,
        '{"error": "Device with this identifier already exists"}',
    )
    register_response.url = 'https://test.com'  # Add missing url attribute

    with (
        patch.object(rotki.premium.session, 'post', return_value=check_response),
        patch.object(rotki.premium.session, 'put', return_value=register_response),
    ):
        # This should complete successfully despite the 409 error (race condition handled)
        rotki.premium.authenticate_device()  # Should not raise an exception


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_edit_premium_device(rotkehlchen_api_server: APIServer, caplog: pytest.LogCaptureFixture) -> None:  # noqa: E501
    """Test the PATCH /premium/devices endpoint with both success and error cases."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    for patch_response, is_error in [
        (MockResponse(200, '{}'), False),
        (MockResponse(409, 'Network issue'), True),
    ]:
        with patch.object(
            rotki.premium.session,
            'patch',
            return_value=patch_response,
        ) as mock_patch:
            response = requests.patch(
                api_url_for(rotkehlchen_api_server, 'premiumdevicesresource'),
                json={
                    'device_identifier': 'device_abc',
                    'device_name': 'new name',
                },
            )
            if is_error:
                assert_error_response(
                    response=response,
                    status_code=HTTPStatus.CONFLICT,
                    contained_in_msg='Failed to contact rotki server.',
                )
                assert 'Network issue' in caplog.text
            else:
                assert assert_proper_sync_response_with_result(response)

            mock_patch.assert_called_once()


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('username', ['yabirgb'])
def test_delete_current_device_fails(
        rotkehlchen_api_server: APIServer,
        desktop_device_id: str,
) -> None:
    """Test that deleting the current device returns an error."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None

    with patch.object(
        target=rotki.premium.session,
        attribute='delete',
        return_value=MockResponse(200, '{}'),
    ) as mock_delete:
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'premiumdevicesresource'),
            json={'device_identifier': desktop_device_id},
        )
        assert_error_response(
            response=response,
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='Cannot delete the current device',
        )

        # The external request should not be made because validation fails first
        mock_delete.assert_not_called()


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_premium_capabilities(rotkehlchen_api_server: APIServer) -> None:
    """Test the GET /premium/capabilities endpoint."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with patch.object(
        rotki.premium,
        'fetch_limits',
        return_value={
            'current_tier': 'Advanced',
            'limit_of_devices': 4,
            'pnl_events_limit': 100000,
            'max_backup_size_mb': 600,
            'history_events_limit': 100000,
            'reports_lookup_limit': 300,
            'eth_staked_limit': 384,
            'eth_staking_view': True,
            'graphs_view': True,
            'event_analysis_view': False,
            'asset_movement_matching': True,
            'gnosispay': True,
            'monerium': False,
            'mcp': True,
            'unlocks': {
                'eth_staking_view': 'Basic',
                'graphs_view': 'Basic',
                'event_analysis_view': 'Basic',
                'asset_movement_matching': 'Basic',
                'gnosispay': 'Advanced',
                'monerium': 'Advanced',
                'mcp': 'Basic',
            },
        },
    ):
        response = requests.get(api_url_for(
            rotkehlchen_api_server,
            'premiumcapabilitiesresource',
        ))
        result = assert_proper_sync_response_with_result(response)

        assert result == {
            'current_tier': 'Advanced',
            'limit_of_devices': 4,
            'pnl_events_limit': 100000,
            'max_backup_size_mb': 600,
            'history_events_limit': 100000,
            'reports_lookup_limit': 300,
            'eth_staked_limit': 384,
            'eth_staking_view': {
                'enabled': True,
                'minimum_tier': 'Basic',
            },
            'graphs_view': {
                'enabled': True,
                'minimum_tier': 'Basic',
            },
            'event_analysis_view': {
                'enabled': False,
                'minimum_tier': 'Basic',
            },
            'asset_movement_matching': {
                'enabled': True,
                'minimum_tier': 'Basic',
            },
            'gnosispay': {
                'enabled': True,
                'minimum_tier': 'Advanced',
            },
            'monerium': {
                'enabled': False,
                'minimum_tier': 'Advanced',
            },
            'mcp': {
                'enabled': True,
                'minimum_tier': 'Basic',
            },
        }


@pytest.mark.parametrize('start_with_valid_premium', [False])
def test_get_free_user_capabilities(rotkehlchen_api_server: APIServer) -> None:
    """Test the GET /premium/capabilities endpoint for a free user."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is None
    with patch(
        'rotkehlchen.api.rest.get_free_capabilities',
        return_value={
            'current_tier': 'Free',
            'limit_of_devices': 0,
            'pnl_events_limit': FREE_PNL_EVENTS_LIMIT,
            'max_backup_size_mb': 0,
            'history_events_limit': FREE_HISTORY_EVENTS_LIMIT,
            'reports_lookup_limit': FREE_REPORTS_LOOKUP_LIMIT,
            'eth_staked_limit': 0,
            'eth_staking_view': {
                'enabled': False,
                'minimum_tier': 'Basic',
            },
            'graphs_view': {
                'enabled': False,
                'minimum_tier': 'lite',
            },
            'event_analysis_view': {
                'enabled': False,
                'minimum_tier': 'lite',
            },
            'asset_movement_matching': {
                'enabled': False,
                'minimum_tier': 'Basic',
            },
            'gnosispay': {
                'enabled': False,
                'minimum_tier': 'Advanced',
            },
            'monerium': {
                'enabled': False,
                'minimum_tier': 'Advanced',
            },
        },
    ):
        response = requests.get(api_url_for(
            rotkehlchen_api_server,
            'premiumcapabilitiesresource',
        ))
        result = assert_proper_sync_response_with_result(response)

        assert result == {
            'current_tier': 'Free',
            'limit_of_devices': 0,
            'pnl_events_limit': FREE_PNL_EVENTS_LIMIT,
            'max_backup_size_mb': 0,
            'history_events_limit': FREE_HISTORY_EVENTS_LIMIT,
            'reports_lookup_limit': FREE_REPORTS_LOOKUP_LIMIT,
            'eth_staked_limit': 0,
            'eth_staking_view': {
                'enabled': False,
                'minimum_tier': 'Basic',
            },
            'graphs_view': {
                'enabled': False,
                'minimum_tier': 'lite',
            },
            'event_analysis_view': {
                'enabled': False,
                'minimum_tier': 'lite',
            },
            'asset_movement_matching': {
                'enabled': False,
                'minimum_tier': 'Basic',
            },
            'gnosispay': {
                'enabled': False,
                'minimum_tier': 'Advanced',
            },
            'monerium': {
                'enabled': False,
                'minimum_tier': 'Advanced',
            },
        }


def test_free_capabilities_expose_every_unlock() -> None:
    """get_free_capabilities() must surface a block for each known capability.

    The endpoint test above patches this function out, so without this test the real
    implementation never runs and a capability missing from it goes unnoticed.
    """
    unlocks = {
        'eth_staking_view': 'Supporter',
        'graphs_view': 'Basic',
        'event_analysis_view': 'Basic',
        'asset_movement_matching': 'Basic',
        'gnosispay': 'Basic',
        'monerium': 'Basic',
        'mcp': 'Basic',
    }
    with patch(
        'rotkehlchen.premium.premium.fetch_capability_unlocks',
        return_value=unlocks,
    ):
        capabilities = get_free_capabilities()

    assert capabilities['current_tier'] == 'Free'
    for name, minimum_tier in unlocks.items():
        assert capabilities[name] == {  # type: ignore[literal-required]  # keys are capability names
            'enabled': False,
            'minimum_tier': minimum_tier,
        }, f'free capability {name} missing or not matching its unlock tier'


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_query_remote_backup(rotkehlchen_api_server: APIServer) -> None:
    """GET /premium/sync returns the backup on the server, with the hash a deletion names"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with create_patched_requests_get_for_premium(
        session=rotki.premium.session,
        metadata_last_modify_ts=Timestamp(1760882400),
        metadata_data_hash='  abc  ',  # nest stores the hash padded
        metadata_data_size=4242,
    ):
        response = requests.get(api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'))
        assert assert_proper_sync_response_with_result(response) == {'backup': {
            'upload_ts': 1337,
            'last_modify_ts': 1760882400,
            'data_size': 4242,
            'data_hash': 'abc',
        }}

    with patch.object(
        rotki.premium.session,
        'get',
        return_value=MockResponse(
            HTTPStatus.OK,
            '{"upload_ts": 0, "last_modify_ts": 0, "data_hash": "", "data_size": 0}',
        ),
    ):
        response = requests.get(api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'))
        assert assert_proper_sync_response_with_result(response) == {'backup': None}


@pytest.mark.parametrize('start_with_valid_premium', [False])
def test_remote_backup_endpoints_need_premium(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource')
    for response in (requests.get(url), requests.delete(url, json={'data_hash': ''})):
        assert_error_response(
            response=response,
            status_code=HTTPStatus.FORBIDDEN,
            contained_in_msg='does not have a premium subscription',
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize('disable_sync', [True, False])
def test_delete_remote_backup(rotkehlchen_api_server: APIServer, disable_sync: bool) -> None:
    """Deleting sends a request signed over the hash and a nonce, as nest checks it, and
    turns the automatic upload off only when asked to"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    rotki.premium_sync_manager.last_remote_data_upload_ts = 1337
    with patch.object(
        rotki.premium.session,
        'delete',
        return_value=MockResponse(HTTPStatus.OK, '{"success": true}'),
    ) as mock_delete:
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'),
            json={'async_query': True, 'data_hash': 'abc', 'disable_sync': disable_sync},
        )
        result = wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(response))
        assert result['result'] == {'premium_should_sync': not disable_sync}

    mock_delete.assert_called_once()
    call = mock_delete.call_args.kwargs
    assert call['url'] == f'{rotki.premium.rotki_nest}backup'
    assert list(call['json']) == ['data_hash', 'nonce']
    assert call['json']['data_hash'] == 'abc'
    assert abs(call['json']['nonce'] - 1000 * ts_now()) < 60_000
    expected_message = b'/api/1/backup' + hashlib.sha256(
        urlencode(call['json']).encode(),
    ).hexdigest().encode()
    expected_signature = base64.b64encode(hmac.new(
        rotki.premium.credentials.api_secret,
        expected_message,
        hashlib.sha512,
    ).digest())
    assert rotki.premium.session.headers['API-SIGN'] == expected_signature

    assert rotki.premium_sync_manager.last_remote_data_upload_ts == 0
    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_setting(cursor, 'premium_should_sync') is not disable_sync


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
@pytest.mark.parametrize(('server_status', 'server_body', 'status_code', 'message'), [
    (HTTPStatus.CONFLICT, '{"success": false, "error_code": "backup_changed"}', HTTPStatus.BAD_GATEWAY, 'changed since it was reviewed'),  # noqa: E501
    (HTTPStatus.CONFLICT, '{"success": false, "error_code": "backup_busy"}', HTTPStatus.BAD_GATEWAY, 'being updated'),  # noqa: E501
    (HTTPStatus.BAD_REQUEST, '{"success": false, "error_code": "stale_request"}', HTTPStatus.BAD_GATEWAY, 'clock of this device'),  # noqa: E501
    (HTTPStatus.INTERNAL_SERVER_ERROR, '{"success": false, "msg": "Couldn\'t delete backup"}', HTTPStatus.BAD_GATEWAY, "Couldn't delete backup"),  # noqa: E501
    (HTTPStatus.UNAUTHORIZED, '{"error": "API KEY signature mismatch"}', HTTPStatus.BAD_GATEWAY, 'signature mismatch'),  # noqa: E501
])
def test_delete_remote_backup_refused(
        rotkehlchen_api_server: APIServer,
        server_status: HTTPStatus,
        server_body: str,
        status_code: HTTPStatus,
        message: str,
) -> None:
    """A refused deletion says why and leaves the automatic upload as it was. Turning it
    off and on again must not make the local DB look newer than the backup the server kept,
    or the next upload would overwrite a backup another device made."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    last_write_ts = Timestamp(1700000000)  # older than now, so a bump to now would show
    with rotki.data.db.conn.write_ctx() as write_cursor:
        rotki.data.db.set_setting(write_cursor, name='last_write_ts', value=last_write_ts)
    with patch.object(
        rotki.premium.session,
        'delete',
        return_value=MockResponse(server_status, server_body),
    ):
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'),
            json={'async_query': True, 'data_hash': 'abc'},
        )
        assert_error_async_response(
            response_data=wait_for_async_task(
                rotkehlchen_api_server,
                assert_ok_async_response(response),
            ),
            contained_in_msg=message,
            status_code=status_code,
        )

    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_setting(cursor, 'premium_should_sync') is True
        assert rotki.data.db.get_setting(cursor, 'last_write_ts') == last_write_ts


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_delete_remote_backup_while_uploading(rotkehlchen_api_server: APIServer) -> None:
    """A deletion is refused while this device uploads, instead of waiting for an upload
    that changes the backup's hash, and it leaves the automatic upload as it was"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with (
        rotki.premium_sync_manager.upload_lock,
        patch.object(rotki.premium.session, 'delete') as mock_delete,
    ):
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'),
            json={'async_query': True, 'data_hash': 'abc'},
        )
        assert_error_async_response(
            response_data=wait_for_async_task(
                rotkehlchen_api_server,
                assert_ok_async_response(response),
            ),
            contained_in_msg='This device is uploading a backup',
            status_code=HTTPStatus.BAD_GATEWAY,
        )

    mock_delete.assert_not_called()
    assert rotki.premium_sync_manager.upload_lock.acquire(blocking=False)
    rotki.premium_sync_manager.upload_lock.release()
    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_setting(cursor, 'premium_should_sync') is True


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_delete_remote_backup_already_gone(rotkehlchen_api_server: APIServer) -> None:
    """A backup the server no longer has counts as deleted, as when a retried DELETE finds
    the backup its first attempt removed, so the automatic upload stays off"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with patch.object(
        rotki.premium.session,
        'delete',
        return_value=MockResponse(
            HTTPStatus.NOT_FOUND,
            '{"success": false, "error_code": "backup_not_found"}',
        ),
    ):
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'userpremiumsyncresource'),
            json={'async_query': True, 'data_hash': 'abc'},
        )
        result = wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(response))
        assert result['result'] == {'premium_should_sync': False}

    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_setting(cursor, 'premium_should_sync') is False


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': False}])
def test_automatic_upload_checks_setting_under_lock(rotkehlchen_api_server: APIServer) -> None:
    """An automatic upload scheduled before automatic backup was turned off, for example by
    a deletion, reads the setting again once it holds the upload lock and does nothing"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    with patch.object(rotki.premium_sync_manager, '_query_last_data_metadata') as query:
        assert rotki.premium_sync_manager.maybe_upload_data_to_server() == (False, None)

    query.assert_not_called()


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_delete_remote_backup_forgets_upload_ts_under_lock(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Once the server deleted the backup, the remembered upload time is cleared before
    anything else can fail, while the upload lock is still held"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.premium is not None
    sync_manager = rotki.premium_sync_manager
    sync_manager.last_remote_data_upload_ts = 1337
    upload_ts_under_lock = []

    def failing_setting_write(value: bool) -> None:
        upload_ts_under_lock.append((sync_manager.last_remote_data_upload_ts, sync_manager.upload_lock.locked()))  # noqa: E501
        raise sqlite3.OperationalError('disk I/O error')

    with (
        patch.object(
            rotki.premium.session,
            'delete',
            return_value=MockResponse(HTTPStatus.OK, '{"success": true}'),
        ),
        patch.object(sync_manager, '_set_premium_should_sync', side_effect=failing_setting_write),
        pytest.raises(sqlite3.OperationalError),
    ):
        sync_manager.delete_remote_backup(data_hash='abc', disable_sync=True)

    assert upload_ts_under_lock == [(0, True)]
    assert sync_manager.last_remote_data_upload_ts == 0
    assert sync_manager.upload_lock.locked() is False


@pytest.mark.parametrize('start_with_valid_premium', [False])
@pytest.mark.parametrize('metadata_fails', [False, True])
def test_premium_added_mid_session_reads_remote_backup(
        rotkehlchen_api_server: APIServer,
        username: str,
        metadata_fails: bool,
) -> None:
    """Premium added mid-session asks the server which backup it stores, so the menu's last
    upload time is right without a new login. A failed query does not stop the activation."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    credentials = PremiumCredentials(VALID_PREMIUM_KEY, VALID_PREMIUM_SECRET)
    premium = Premium(
        credentials=credentials,
        username=username,
        msg_aggregator=rotki.msg_aggregator,
        db=rotki.data.db,
    )
    metadata = RemoteMetadata(
        upload_ts=Timestamp(1760882460),
        last_modify_ts=Timestamp(1760882400),
        data_size=4242,
        data_hash='abc',
    )
    failure = RemoteError('unreachable', cause=FailureCause.NETWORK) if metadata_fails else None
    with (
        patch('rotkehlchen.rotkehlchen.premium_create_and_verify', return_value=premium),
        patch.object(
            premium,
            'query_last_data_metadata',
            side_effect=failure,
            return_value=metadata,
        ),
    ):
        rotki.set_premium_credentials(credentials)

    assert rotki.premium is premium
    expected = 0 if metadata_fails else 1760882460
    assert rotki.premium_sync_manager.last_remote_data_upload_ts == expected


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_premium_reactivation_reads_remote_backup_only_when_it_was_off(
        rotkehlchen_api_server: APIServer,
) -> None:
    """The hourly premium check activates premium after every successful check. Only a
    reactivation after premium was off reads the remote backup, not every check."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    premium = rotki.premium
    assert premium is not None
    with patch.object(rotki.premium_sync_manager, 'refresh_remote_backup_info') as refresh:
        rotki.activate_premium_status(premium)  # an hourly check while premium is active
        refresh.assert_not_called()

        rotki.deactivate_premium_status()
        rotki.activate_premium_status(premium)  # premium coming back
        refresh.assert_called_once()


def test_set_premium_credentials_rejected_key(rotkehlchen_api_server: APIServer) -> None:
    """A key the rotki server rejects with a 401 says so, instead of reading like a
    network problem."""
    rejected = MockResponse(
        HTTPStatus.UNAUTHORIZED,
        '{"error":"API key not found or user not allowed to use premium"}',
    )
    with patch('requests.Session.post', return_value=rejected):
        response = requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'usersbynameresource',
                name=rotkehlchen_api_server.rest_api.rotkehlchen.data.username,
            ),
            json={
                'premium_api_key': VALID_PREMIUM_KEY,
                'premium_api_secret': VALID_PREMIUM_SECRET,
            },
        )

    assert_error_response(
        response=response,
        contained_in_msg=(
            'The rotki server rejected the premium API key: '
            'API key not found or user not allowed to use premium'
        ),
        status_code=HTTPStatus.FORBIDDEN,
    )
    assert 'Failed to contact rotki server' not in response.json()['message']


@pytest.mark.parametrize('body', ['', '{}', '{"error":" "}', '<html>Unauthorized</html>'])
def test_key_rejected_error_without_reason(body: str) -> None:
    """A 401 without a usable reason gives a complete message, without the raw body"""
    error = _key_rejected_error(MockResponse(HTTPStatus.UNAUTHORIZED, body))  # type: ignore[arg-type]
    assert str(error) == 'The rotki server rejected the premium API key'
    assert error.error_code == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.usefixtures('desktop_device_id')
def test_register_device_rejected_key(rotkehlchen_api_server: APIServer) -> None:
    """A 401 at device registration also gives the server's reason"""
    premium = rotkehlchen_api_server.rest_api.rotkehlchen.premium
    assert premium is not None
    with (
        patch.object(premium.session, 'post', return_value=MockResponse(HTTPStatus.NOT_FOUND, '{}')),  # noqa: E501
        patch.object(premium.session, 'put', return_value=MockResponse(
            HTTPStatus.UNAUTHORIZED,
            '{"error":"API key not found or user not allowed to use premium"}',
        )),
        pytest.raises(RemoteError, match='rejected the premium API key: API key not found'),
    ):
        premium.authenticate_device()
