import logging
import shutil
import tempfile
import threading
from enum import Enum, StrEnum
from http import HTTPStatus
from itertools import count
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.websockets.typedefs import UserMessageRecord, WSMessageType
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants.misc import AUTO_BACKUP_DIR_PREFIX, USERSDIR_NAME
from rotkehlchen.crypto import is_backup_format
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.misc import plaintext_db_integrity_check
from rotkehlchen.errors.api import (
    PremiumAuthenticationError,
    PremiumPermissionError,
    RotkehlchenPermissionError,
)
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    BackupTooLargeError,
    DataIntegrityError,
    DBSchemaError,
    DBUpgradeError,
    RemoteBackupDowngrade,
    RemoteBackupError,
    RemoteBackupMismatch,
    RemoteError,
    SystemPermissionError,
    UnableToDecryptRemoteData,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import (
    Premium,
    PremiumCredentials,
    RemoteMetadata,
    premium_create_and_verify,
)
from rotkehlchen.types import Timestamp
from rotkehlchen.user_messages import BadData
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.data_handler import DataHandler
    from rotkehlchen.data_migrations.manager import DataMigrationManager
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.settings import ModifiableDBSettings

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

NO_REMOTE_BACKUP_MSG: Final = 'There is no database backup on the server.'
# How many bytes smaller than the remote backup the new backup can be right after a password
# change without asking the user. The rekey adds no data and only shifts the compressed size.
PASSWORD_CHANGE_SIZE_TOLERANCE_BYTES: Final = 1024


class CanSync(Enum):
    YES = 0
    NO = 1
    ASK_USER = 2


class UploadFailureReason(StrEnum):
    """Why the latest premium backup upload failed, so the user can be told what to do"""
    SERVER_ERROR = 'server_error'
    AUTHENTICATION_FAILED = 'authentication_failed'
    LOCAL_DB_CORRUPT = 'local_db_corrupt'
    EXPORT_FAILED = 'export_failed'
    BACKUP_TOO_LARGE = 'backup_too_large'
    SIZE_DISCREPANCY = 'size_discrepancy'


def _remote_failure_reason(
        error: RemoteError | PremiumAuthenticationError,
) -> UploadFailureReason:
    if isinstance(error, PremiumAuthenticationError):
        return UploadFailureReason.AUTHENTICATION_FAILED
    return UploadFailureReason.SERVER_ERROR


class SyncCheckResult(NamedTuple):
    # The result of the sync check
    can_sync: CanSync
    # If result is ASK_USER, what should the message be?
    message: str
    payload: dict[str, Any] | None
    # The metadata the decision was made on. Set whenever syncing is allowed, so that the
    # pulled backup can be checked against the same last_modify_ts.
    remote_metadata: RemoteMetadata | None = None


class PremiumSyncManager:

    def __init__(self, migration_manager: DataMigrationManager, data: DataHandler) -> None:
        # Initialize this with the value saved in the DB
        with data.db.conn.read_ctx() as cursor:
            data.db.conn.minimum_write_ts = max(
                data.db.get_setting(cursor, name='last_write_ts'),
                (data.db.get_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS) or 0) + 1,
            )
            # These 2 vars contain the timestamp of our side. When did this DB try to upload
            self.last_data_upload_ts = data.db.get_static_cache(
                cursor=cursor, name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
            )
            self.last_data_upload_ts = Timestamp(0) if self.last_data_upload_ts is None else self.last_data_upload_ts  # noqa: E501
            pending_password_change_ts = data.db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
            )
            self.last_upload_attempt_ts = (
                Timestamp(0) if pending_password_change_ts not in (None, Timestamp(0))
                else self.last_data_upload_ts
            )
        # This contains the last known successful DB upload timestamp in the remote.
        self.last_remote_data_upload_ts = 0  # gets populated only after the first API call
        # Order metadata reads when they start and local changes when they complete.
        # Replies can arrive out of order, even within a single timestamp.
        self._backup_revisions = count(1)
        self._backup_revision = 0
        self._remote_write_ts: Timestamp | None = None
        # Whether this session attempted an upload, which gates reporting the failure streak
        self.upload_attempted = False
        # Whether a restored DB still needs its baseline updated after migrations.
        self.restored_db_pending_migrations = False
        self.data = data
        self.migration_manager = migration_manager
        self.premium: Premium | None = None
        # Serializes database replacement with API-task cancellation. A logout or shutdown
        # must not cancel the restore task, or tear its session down, while the user DB is
        # being replaced and the replacement is being brought up to date.
        self.database_restore_lock = threading.Lock()
        # Held while uploading the DB and while deleting the remote backup, so that one
        # export is encrypted at a time and a deletion never runs beside an upload.
        self.upload_lock = threading.Lock()

    def _query_last_data_metadata(self) -> RemoteMetadata:
        """Query remote metadata and keep the last remote upload time up to date."""
        assert self.premium is not None, 'caller should make sure premium exists'
        revision = next(self._backup_revisions)
        metadata = self.premium.query_last_data_metadata()
        self._record_remote_backup(revision, metadata)
        return metadata

    def _record_remote_backup(self, revision: int, metadata: RemoteMetadata | None) -> None:
        """Publish the latest observation under the same writer lock as uploads and restores."""
        with self.data.db.conn.write_ctx() as cursor:  # don't bump last_write_ts
            if revision < self._backup_revision:
                return

            if metadata is None or metadata.upload_ts == metadata.last_modify_ts == 0:
                self.data.db.set_static_cache(
                    write_cursor=cursor,
                    name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                    value=Timestamp(0),
                )
                self.restored_db_pending_migrations = False

            self.last_remote_data_upload_ts = metadata.upload_ts if metadata is not None else 0
            self._remote_write_ts = (
                metadata.last_modify_ts if metadata is not None else Timestamp(0)
            )
            self._backup_revision = revision

    def refresh_remote_backup_info(self) -> None:
        """Asks the server which backup it stores, for premium that became active mid-session.

        The last remote upload time is otherwise only read at login and on uploads, so it would
        read as no backup until the next login. A failure leaves it as it was.
        """
        if self.premium is None:
            return

        try:
            self._query_last_data_metadata()
        except (RemoteError, PremiumAuthenticationError) as e:
            log.warning('Could not query the remote backup metadata after premium activation', error=str(e))  # noqa: E501

    def _can_sync_data_from_server(self, new_account: bool) -> SyncCheckResult:
        """
        Checks if the remote data can be pulled from the server.

        Returns a SyncCheckResult denoting whether we can pull for sure,
        whether we can't pull or whether the user should be asked. If the user
        should be asked a message is also returned
        """
        log.debug('can sync data from server -- start')
        if self.premium is None:
            return SyncCheckResult(can_sync=CanSync.NO, message='', payload=None)

        try:
            metadata = self._query_last_data_metadata()
        except (RemoteError, PremiumAuthenticationError) as e:
            log.debug('can sync data from server failed', error=str(e))
            return SyncCheckResult(can_sync=CanSync.NO, message='', payload=None)

        if new_account:
            return SyncCheckResult(
                can_sync=CanSync.YES,
                message='',
                payload=None,
                remote_metadata=metadata,
            )

        with self.data.db.conn.read_ctx() as cursor:
            if not self.data.db.get_setting(cursor, name='premium_should_sync'):
                # If it's not a new account and the db setting for premium syncing is off stop
                return SyncCheckResult(can_sync=CanSync.NO, message='', payload=None)

            our_last_write_ts = self.data.db.get_setting(cursor, name='last_write_ts')

        local_more_recent = our_last_write_ts >= metadata.last_modify_ts
        if local_more_recent:
            log.debug('sync from server stopped -- local is newer')
            return SyncCheckResult(can_sync=CanSync.NO, message='', payload=None)

        return SyncCheckResult(
            can_sync=CanSync.ASK_USER,
            message='Detected remote database more recent than local. ',
            payload={
                'local_last_modified': our_last_write_ts,
                'remote_last_modified': metadata.last_modify_ts,
            },
            remote_metadata=metadata,
        )

    def _sync_data_from_server_and_replace_local(
            self,
            perform_migrations: bool,
            remote_metadata: RemoteMetadata | None,
    ) -> tuple[bool, str, Timestamp | None]:
        """
        Performs syncing of data from server and replaces local db. If perform_migrations
        is True then once pulled any needed migrations will be performed. Otherwise,
        they are not and are expected to be done later down the line where all related
        modules are initialized.

        remote_metadata is the metadata that justified the pull, and the backup must carry
        the same last_modify_ts. Only a pull the user forced passes None, and then the
        metadata is queried here.

        Returns true for success and False for error/failure, an error message and the
        authenticated last_modify_ts of the restored backup. That timestamp is None for a
        legacy backup, which has none, and on failure.

        May raise:
        - PremiumAuthenticationError due to an UnableToDecryptRemoteData
        coming from decrypt_db. This happens when the given password
        does not match the one on the saved DB.
        - RemoteBackupError if the backup is refused. It needs a newer rotki version, is in
        the legacy format after this device already synced the current one, or does not
        match remote_metadata.
        """
        if self.premium is None:
            return False, 'Pulling failed. User does not have active premium.', None

        try:
            if remote_metadata is None:
                remote_metadata = self._query_last_data_metadata()
            result = self.premium.pull_data()
        except (RemoteError, PremiumAuthenticationError) as e:
            log.debug('sync from server -- pulling failed.', error=str(e))
            return False, f'Pulling failed: {e!s}', None

        if result is None:
            return False, NO_REMOTE_BACKUP_MSG, None

        if not is_backup_format(result):
            with self.data.db.conn.read_ctx() as cursor:
                v1_synced_ts = self.data.db.get_static_cache(
                    cursor=cursor,
                    name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                )
            if v1_synced_ts is not None:  # refuse before running the unauthenticated decryption
                raise RemoteBackupDowngrade

        try:
            backup = self.data.decrypt_db(result)
        except UnableToDecryptRemoteData as e:
            raise PremiumAuthenticationError(
                'The given password can not unlock the database that was retrieved from '
                'the server. Make sure to use the same password as when the account was created.',
            ) from e

        if backup.legacy is False and backup.last_modify_ts != remote_metadata.last_modify_ts:
            # With the check that the remote is newer than local, this stops the server from
            # passing off an older backup as the newer one its metadata reports
            raise RemoteBackupMismatch

        with self.database_restore_lock:
            # Cancellation may have won the lock before replacement started. Do not touch the
            # database after the cancelling path has begun tearing the session down.
            checkpoint()
            try:
                self.data.restore_db(backup.user_db)
            except DataIntegrityError as e:
                log.error('sync from server -- downloaded db integrity check failed', error=str(e))
                return False, str(e), None

            # The restored DB is the server's backup, failure streak of the device that
            # uploaded it included, so every write it has is backed up and no streak runs
            self._mark_restored_db_backed_up()

            if backup.legacy is False:  # after the restore, since it replaced the whole DB
                with self.data.db.conn.write_ctx() as write_cursor:  # don't bump last_write_ts
                    self.data.db.set_static_cache(
                        write_cursor=write_cursor,
                        name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                        value=ts_now(),
                    )
                    # A backup which decrypted successfully already uses the current password.
                    self.data.db.set_static_cache(
                        write_cursor=write_cursor,
                        name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
                        value=Timestamp(0),
                    )

            # Need to run migrations in case the app was updated since last sync and in
            # case this is a request to sync from the API, where all modules are initialized
            # and can be used during the migration. Otherwise if this is happening at login
            # migrations are run later down the line of the unlock process
            if perform_migrations:
                self.migration_manager.maybe_migrate_data()
                self.finish_restore_after_migrations()

        return True, '', backup.last_modify_ts

    def _mark_restored_db_backed_up(self, after_migrations: bool = False) -> None:
        """Records that every write of the just restored DB is in the server backup.

        Called again after data migrations, since applying a pending migration bumps
        `last_write_ts` without any user edits.
        """
        with self.data.db.conn.write_ctx() as write_cursor:  # don't bump last_write_ts
            if after_migrations and not self.restored_db_pending_migrations:
                return  # the backup disappeared during the migrations

            if not after_migrations:
                self._backup_revision = next(self._backup_revisions)

            # A deletion after the download also invalidates the baseline in the restored DB.
            missing = self._remote_write_ts == self.last_remote_data_upload_ts == 0
            self.restored_db_pending_migrations = not (after_migrations or missing)
            restored_ts = self.data.db.get_setting(write_cursor, name='last_write_ts')
            self.data.db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                value=Timestamp(0) if missing else restored_ts,
            )
            self.data.db.conn.minimum_write_ts = restored_ts + 1
            self.delete_failure_streak(write_cursor=write_cursor)

    def finish_restore_after_migrations(self) -> None:
        """Include data migrations in the restored baseline while the backup still exists."""
        if self.restored_db_pending_migrations:
            self._mark_restored_db_backed_up(after_migrations=True)

    def check_if_should_sync(self, force_upload: bool) -> tuple[bool, str | None]:
        """Returns whether the DB should be uploaded now and, if it can't be uploaded at all,
        the reason to show the user. Skipping an automatic upload due to the user setting or
        because one was attempted recently is not an error, so it comes with no reason."""
        if self.premium is None:
            return False, 'User does not have active premium.'

        if not force_upload:
            with self.data.db.conn.read_ctx() as cursor:
                if not self.data.db.get_setting(cursor, 'premium_should_sync'):
                    return False, None

            # Try an automatic upload only once per hour. This comes before the capabilities
            # query, which hits the server on every call while the server can't be reached.
            if ts_now() - self.last_upload_attempt_ts <= 3600:
                return False, None

        try:
            if self.premium.get_capabilities()['max_backup_size_mb'] == 0:
                log.debug('Skipping premium db backup because max size is zero')
                return False, 'Your premium plan does not include database backups.'
        except (RemoteError, PremiumAuthenticationError) as e:
            log.error('Could not query premium capabilities during sync check due to %s', e)
            message = f'Could not query your premium plan due to: {e!s}'
            self.last_upload_attempt_ts = ts_now()
            self._record_upload_failure(reason=_remote_failure_reason(e))
            if not force_upload:  # a manual upload reports this through its API response
                self.data.msg_aggregator.add_message(
                    message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
                    data={'uploaded': False, 'actionable': False, 'message': message},
                )
            return False, message

        return True, None

    def maybe_upload_data_to_server(
            self,
            force_upload: bool = False,
    ) -> tuple[bool, str | None]:
        """Like upload_data_to_server, but a backup too big for the tier is returned as a
        failure like any other. For the automatic upload task, where an exception would be
        reported a second time on top of the upload result message."""
        try:
            return self.upload_data_to_server(force_upload=force_upload, automatic=True)
        except BackupTooLargeError as e:
            return False, str(e)

    def upload_data_to_server(
            self,
            force_upload: bool = False,
            automatic: bool = False,
    ) -> tuple[bool, str | None]:
        """Uploads the DB under the upload lock, see _upload_data_to_server.

        An automatic upload reads the setting again once it holds the lock. It was scheduled
        before, so a deletion that turned automatic backup off meanwhile must stop it.
        """
        with self.upload_lock:
            if automatic and not force_upload:
                with self.data.db.conn.read_ctx() as cursor:
                    if not self.data.db.get_setting(cursor, 'premium_should_sync'):
                        log.debug('upload to server skipped -- automatic backup is off')
                        return False, None

            return self._upload_data_to_server(force_upload=force_upload)

    def _upload_data_to_server(
            self,
            force_upload: bool = False,
    ) -> tuple[bool, str | None]:
        """
        Returns a boolean value denoting whether we can upload the DB to the server.
        In case of error we also return a message to provide information to the user.

        We use a lock to prevent two greenlets from executing this logic at the
        same time since we want to export to plaintext only once to encrypt and that happens
        in a spawned thread inside this function.

        May raise:
        - BackupTooLargeError if the backup exceeds the size the tier allows, found either
        while compressing or by the server refusing it. The upload result message is sent
        before raising.
        """
        assert self.premium is not None, 'caller should make sure premium exists'
        log.debug('Starting maybe_upload_data_to_server')
        ok, integrity_error = self.data.db.db_integrity_check()
        if not ok:
            message = f'Local database failed the integrity check: {integrity_error}'
            log.error('upload to server aborted -- %s', message)
            return self._upload_failed(
                message=message,
                actionable=True,
                reason=UploadFailureReason.LOCAL_DB_CORRUPT,
            )

        try:
            metadata = self._query_last_data_metadata()
        except (RemoteError, PremiumAuthenticationError) as e:
            message = 'Fetching metadata error'
            log.debug(f'upload to server -- {message}', error=str(e))
            return self._upload_failed(
                message=message,
                actionable=False,
                reason=_remote_failure_reason(e),
            )

        # If the server already has these writes, keep later commits distinct from them.
        with self.data.db.conn.write_ctx() as cursor:
            our_last_write_ts = self.data.db.get_setting(cursor=cursor, name='last_write_ts')
            if remote_current := our_last_write_ts <= metadata.last_modify_ts and not force_upload:
                self.data.db.conn.minimum_write_ts = our_last_write_ts + 1
        if remote_current:
            message = 'Remote database is more recent than local'
            log.debug(
                f'upload to server stopped -- remote db({metadata.last_modify_ts}) '
                f'more recent than local({our_last_write_ts})',
            )
            self.data.msg_aggregator.add_message(
                message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
                data={'uploaded': False, 'actionable': True, 'message': message},
            )
            self.last_upload_attempt_ts = ts_now()
            # The remote backup holds everything we have, so nothing is at risk. A write after
            # the timestamp read above is not in it, so it stays at risk.
            self._clear_upload_failure(backed_up_write_ts=our_last_write_ts)
            return False, message

        try:
            max_backup_size_mb = self.premium.get_capabilities()['max_backup_size_mb']
        except (RemoteError, PremiumAuthenticationError) as e:
            log.warning('Could not query the max backup size, skipping size check', error=str(e))
            max_backup_size_mb = None

        # The export closes the file to reopen it by name, so it must not be deleted on close.
        # It is still deleted on every way out of this block, including errors while
        # exporting, compressing or encrypting.
        with tempfile.NamedTemporaryFile(suffix='.db', delete_on_close=False) as tempdbfile:
            try:
                tempdbpath, our_last_write_ts = self.data.db.export_unencrypted(
                    tempdbfile, for_backup=True,
                )
            except sqlcipher.OperationalError as e:  # pylint: disable=no-member
                message = f'Could not export the database: {e!s}'
                log.error('upload to server aborted -- %s', message)
                return self._upload_failed(
                    message=message,
                    actionable=True,
                    reason=UploadFailureReason.EXPORT_FAILED,
                )
            exported_ok, exported_error = plaintext_db_integrity_check(tempdbpath)
            if not exported_ok:
                message = f'Exported database failed the integrity check: {exported_error}'
                log.error('upload to server aborted -- %s', message)
                return self._upload_failed(
                    message=message,
                    actionable=True,
                    reason=UploadFailureReason.EXPORT_FAILED,
                )
            try:
                data, our_hash = self.data.compress_and_encrypt_db(
                    tempdbpath=tempdbpath,
                    last_modify_ts=our_last_write_ts,
                    max_size_mb=max_backup_size_mb,
                )
            except BackupTooLargeError as e:
                self._notify_backup_too_large(e)
                raise

        data_bytes_size = len(data)
        if data_bytes_size < metadata.data_size and not force_upload:
            with self.data.db.conn.read_ctx() as cursor:
                ask_user_upon_size_discrepancy = self.data.db.get_setting(
                    cursor=cursor, name='ask_user_upon_size_discrepancy',
                )
                pending_password_change_ts = self.data.db.get_static_cache(
                    cursor=cursor,
                    name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
                )
            # A remote backup from before the last password change can only be opened with
            # the old password, so replace it if the sizes differ only as much as a rekey can
            # make them. A much bigger remote backup still holds data we don't have.
            backup_has_old_password = (
                pending_password_change_ts is not None and
                metadata.last_modify_ts < pending_password_change_ts and
                metadata.data_size - data_bytes_size <= PASSWORD_CHANGE_SIZE_TOLERANCE_BYTES
            )
            if ask_user_upon_size_discrepancy is True and not backup_has_old_password:
                message = 'Remote database bigger than the local one'
                log.debug(
                    f'upload to server stopped -- remote db({metadata.data_size}) '
                    f'bigger than local({data_bytes_size})',
                )
                return self._upload_failed(
                    message=message,
                    actionable=True,
                    reason=UploadFailureReason.SIZE_DISCREPANCY,
                )

        try:
            self.premium.upload_data(
                data_blob=data,
                our_hash=our_hash,
                last_modify_ts=our_last_write_ts,
            )
        except BackupTooLargeError as e:
            self._notify_backup_too_large(e)
            raise
        except (RemoteError, PremiumAuthenticationError) as e:
            message = str(e)
            log.debug('upload to server -- upload error', error=message)
            return self._upload_failed(
                message=message,
                actionable=False,
                reason=_remote_failure_reason(e),
            )

        # update the last data upload value
        self.last_data_upload_ts = ts_now()
        # Not user_write(), whose last_write_ts bump would make the local DB look newer than
        # the backup just uploaded and so due for another upload
        with self.data.db.conn.write_ctx() as cursor:
            self._backup_revision = next(self._backup_revisions)
            self.restored_db_pending_migrations = False
            self.last_remote_data_upload_ts = self.last_data_upload_ts
            self._remote_write_ts = our_last_write_ts
            self.data.db.set_static_cache(
                write_cursor=cursor,
                name=DBCacheStatic.LAST_DATA_UPLOAD_TS,
                value=self.last_data_upload_ts,
            )
            self.data.db.set_static_cache(
                write_cursor=cursor,
                name=DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                value=self.last_data_upload_ts,
            )
            pending_password_change_ts = self.data.db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
            )
            if (
                    pending_password_change_ts is not None and
                    pending_password_change_ts != Timestamp(0) and
                    pending_password_change_ts <= our_last_write_ts
            ):
                self.data.db.set_static_cache(
                    write_cursor=cursor,
                    name=DBCacheStatic.PREMIUM_BACKUP_PASSWORD_CHANGE_TS,
                    value=Timestamp(0),
                )
                pending_password_change_ts = Timestamp(0)

            # The snapshot was exported at this write. Writes made while it uploaded are newer.
            self.data.db.set_static_cache(
                write_cursor=cursor,
                name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                value=our_last_write_ts,
            )
            self.upload_attempted = True
            self.delete_failure_streak(write_cursor=cursor)
            # Keep a replacement upload immediately due when the password changed after the
            # snapshot was encrypted. Do this while holding the DB write lock so a concurrent
            # password change either appears above or resets the gate after acquiring the lock.
            self.last_upload_attempt_ts = (
                Timestamp(0)
                if pending_password_change_ts not in (None, Timestamp(0))
                else self.last_data_upload_ts
            )

        self.data.msg_aggregator.add_message(
            message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
            data={'uploaded': True, 'actionable': False, 'message': None},
        )
        log.debug('upload to server -- success')
        return True, None

    def _notify_backup_too_large(self, error: BackupTooLargeError) -> None:
        log.error('upload to server aborted -- %s', error)
        self._upload_failed(
            message=str(error),
            actionable=False,
            reason=UploadFailureReason.BACKUP_TOO_LARGE,
        )

    def _upload_failed(
            self,
            message: str,
            actionable: bool,
            reason: UploadFailureReason,
    ) -> tuple[Literal[False], str]:
        """Reports a failed upload attempt to the user and records it in the failure streak"""
        self.data.msg_aggregator.add_message(
            message_type=WSMessageType.DATABASE_UPLOAD_RESULT,
            data={'uploaded': False, 'actionable': actionable, 'message': message},
        )
        self.last_upload_attempt_ts = ts_now()
        self._record_upload_failure(reason=reason)
        return False, message

    def _record_upload_failure(self, reason: UploadFailureReason) -> None:
        """Starts the failure streak, or keeps the time it began, when the local DB has writes
        that no backup holds. Without such writes nothing is at risk and the streak ends.

        A failure while automatic backup is off, so of a manual upload, starts no streak.
        Otherwise turning automatic backup on later would report it as failing since then.
        """
        self.upload_attempted = True
        try:
            with self.data.db.conn.write_ctx() as write_cursor:  # don't bump last_write_ts
                if not self.data.db.get_setting(write_cursor, 'premium_should_sync'):
                    self.delete_failure_streak(write_cursor=write_cursor)
                    return

                last_write_ts = self.data.db.get_setting(write_cursor, name='last_write_ts')
                backed_up_write_ts, last_upload_ts, last_sync_ts, failure_since = (
                    self.data.db.get_static_caches(
                        cursor=write_cursor,
                        names=(
                            DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                            DBCacheStatic.LAST_DATA_UPLOAD_TS,
                            DBCacheStatic.LAST_PREMIUM_BACKUP_V1_SYNC_TS,
                            DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
                        ),
                    )
                )
                # Not recorded before this was introduced. The time of the last upload or
                # restore is the closest stand-in, which misses writes made during it.
                backed_up_until = (
                    max(int(last_upload_ts or 0), int(last_sync_ts or 0))
                    if backed_up_write_ts is None
                    else int(backed_up_write_ts)
                )
                if last_write_ts <= backed_up_until:
                    self.delete_failure_streak(write_cursor=write_cursor)
                    return

                if failure_since is None:
                    self.data.db.set_static_cache(
                        write_cursor=write_cursor,
                        name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
                        value=ts_now(),
                    )
                self.data.db.set_static_cache(
                    write_cursor=write_cursor,
                    name=DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
                    value=reason.value,
                )
        except sqlcipher.DatabaseError as e:  # pylint: disable=no-member
            # The failure may be the local DB itself, and the upload result was already sent
            log.error('Could not record the failed premium backup upload due to %s', e)

    def _clear_upload_failure(self, backed_up_write_ts: Timestamp) -> None:
        """Ends the failure streak after an upload attempt found that the remote backup holds
        every local write up to backed_up_write_ts, and records that as the new baseline"""
        self.upload_attempted = True
        with self.data.db.conn.write_ctx() as write_cursor:  # don't bump last_write_ts
            if self._remote_write_ts is not None and self._remote_write_ts < backed_up_write_ts:
                return  # the latest observation no longer covers these writes

            self.data.db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_BACKED_UP_WRITE_TS,
                value=backed_up_write_ts,
            )
            self.delete_failure_streak(write_cursor=write_cursor)

    @staticmethod
    def delete_failure_streak(write_cursor: DBCursor) -> None:
        """Ends the failure streak. Also when automatic backup is turned off, since the streak
        counts failed automatic backups and must start over once they are turned on again."""
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS.value,
                DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON.value,
            ),
        )

    def get_upload_failure(self) -> dict[str, Any] | None:
        """Returns when the current streak of failed automatic backups began and the reason of
        the latest failure, or None if there is no streak to report.

        A streak is reported only once this session attempted an upload. The streak is kept
        across restarts, and at login the first attempt may well succeed.
        """
        if self.premium is None or self.upload_attempted is False:
            return None

        with self.data.db.conn.read_ctx() as cursor:
            if not self.data.db.get_setting(cursor, 'premium_should_sync'):
                return None
            since, reason = self.data.db.get_static_caches(
                cursor=cursor,
                names=(
                    DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS,
                    DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON,
                ),
            )

        if since is None or reason is None:
            return None

        return {'since': since, 'reason': reason}

    def query_remote_backup(self) -> RemoteMetadata | None:
        """Returns the metadata of the backup stored on the rotki server, or None if there
        is none.

        May raise:
        - RemoteError
        - PremiumAuthenticationError
        """
        metadata = self._query_last_data_metadata()
        if metadata.upload_ts == 0 and metadata.last_modify_ts == 0:
            return None  # the server reports zeros when it stores no backup

        return metadata

    def delete_remote_backup(self, data_hash: str, disable_sync: bool) -> bool:
        """Deletes the backup stored on the rotki server, if it still has the given hash.

        If disable_sync is True the automatic upload is turned off once the backup is gone.
        Both happen under the upload lock, and an automatic upload checks the setting under
        that lock, so none can put a backup back right after. Returns the value of
        premium_should_sync afterwards.

        A backup the server no longer has counts as deleted: the user just reviewed it, so it
        was deleted meanwhile, for example by this same request before a retry.

        It is refused while this device uploads a backup, instead of waiting for the upload:
        the upload changes the backup's hash, so the server would keep it anyway.

        May raise:
        - RemoteError, with the cause saying why the server refused, see Premium.delete_backup.
        RATE_LIMITED also when this device is uploading.
        - PremiumAuthenticationError
        """
        assert self.premium is not None, 'caller should make sure premium exists'
        if not self.upload_lock.acquire(blocking=False):
            raise RemoteError(
                'This device is uploading a backup. Try again once it finishes.',
                cause=FailureCause.RATE_LIMITED,
            )

        try:
            try:
                self.premium.delete_backup(data_hash=data_hash)
            except RemoteError as e:
                if e.cause != FailureCause.NOT_FOUND:
                    raise
                log.info('The premium backup to delete is already gone from the rotki server')

            # Under the lock, like an upload's own update, and before anything else can fail
            self._record_remote_backup(next(self._backup_revisions), None)
            with self.data.db.conn.read_ctx() as cursor:
                should_sync = self.data.db.get_setting(cursor, name='premium_should_sync')
            if disable_sync and should_sync:
                self._set_premium_should_sync(False)
                should_sync = False
        finally:
            self.upload_lock.release()

        log.info('Deleted the premium backup from the rotki server')
        return should_sync

    def _set_premium_should_sync(self, value: bool) -> None:
        # Not user_write(), whose last_write_ts bump would make the local DB look newer than
        # a backup another device uploaded, so the next upload would overwrite it
        with self.data.db.conn.write_ctx() as write_cursor:
            self.data.db.set_setting(
                write_cursor=write_cursor,
                name='premium_should_sync',
                value=value,
            )
            if value is False:
                self.delete_failure_streak(write_cursor=write_cursor)

    def sync_data(
            self,
            action: Literal['upload', 'download'],
            perform_migrations: bool,
    ) -> tuple[bool, str, Timestamp | None]:
        """The timestamp is the authenticated last_modify_ts of a downloaded backup, always
        None for an upload. See _sync_data_from_server_and_replace_local.

        May also raise:
        - BackupTooLargeError if the upload exceeds the size the tier allows
        """
        msg = ''
        if action == 'upload':
            should_sync, error_msg = self.check_if_should_sync(force_upload=True)
            if should_sync is False:
                success = False
            else:
                try:
                    success, error_msg = self.upload_data_to_server(force_upload=True)
                except BackupTooLargeError as e:
                    raise BackupTooLargeError(f'Upload failed. {e!s}') from e

            if not success:
                msg = 'Upload failed.'
                if error_msg is not None:
                    msg += f' {error_msg}'
            return success, msg, None

        return self._sync_data_from_server_and_replace_local(
            perform_migrations=perform_migrations,
            remote_metadata=None,  # a forced pull, so query what the server has now
        )

    def _sync_if_allowed(
            self,
            sync_approval: Literal['yes', 'no', 'unknown'],
            result: SyncCheckResult,
            perform_migrations: bool,
    ) -> None:
        """May raise:
        - PremiumAuthenticationError if the password can't decrypt the remote backup
        - RemoteBackupError if the remote backup is refused
        """
        # Querying the metadata again here would let the server report one last_modify_ts
        # to pass the "remote is newer" check and another one that matches an older backup
        assert result.can_sync == CanSync.NO or result.remote_metadata is not None
        if result.can_sync == CanSync.ASK_USER:
            if sync_approval == 'unknown':
                log.info('Remote DB is possibly newer. Ask user.')
                raise RotkehlchenPermissionError(result.message, result.payload)

            if sync_approval == 'yes':
                log.info('User approved data sync from server')
                # this may raise due to password
                self._sync_data_from_server_and_replace_local(
                    perform_migrations=perform_migrations,
                    remote_metadata=result.remote_metadata,
                )

            else:
                log.debug('Could sync data from server but user refused')
        elif result.can_sync == CanSync.YES:
            log.info('User approved data sync from server')
            self._sync_data_from_server_and_replace_local(  # may raise due to password
                perform_migrations=perform_migrations,
                remote_metadata=result.remote_metadata,
            )

    @staticmethod
    def maybe_add_device_limit_link(exception: Exception, msg: str) -> str:
        """Adds a placeholder to the error message to be replaced with a link to the docs in
        the frontend if the exception is a PremiumPermissionError."""
        if isinstance(exception, PremiumPermissionError):
            msg += ' _DEVICE_LIMIT_LINK_'

        return msg

    def _deregister_new_device(self) -> bool:
        """Removes the device registration this account creation made, so a failed attempt
        doesn't take one of the plan's devices. A device that was already registered is kept.

        Returns False if the registration could not be removed.
        """
        if self.premium is None:
            return True

        try:
            self.premium.deregister_new_device()
        except RemoteError as e:
            log.error(
                'Could not remove the premium device registered by the failed account '
                'creation: %s',
                e,
            )
            return False

        return True

    def _abort_new_syncing_premium_user(
            self,
            username: str,
            original_exception: PremiumAuthenticationError | PremiumPermissionError | RemoteError | RemoteBackupError,  # noqa: E501
            during_restore: bool = False,
    ) -> None:
        """At this point we are at a new user trying to create an account with
        premium API keys and we failed. But a directory was created. Remove it.
        But create a backup of it in case something went really wrong
        and the directory contained data we did not want to lose

        during_restore is True when the keys were verified, and so the device registered,
        but the remote backup could not be restored. Its errors are full sentences."""
        device_removed = self._deregister_new_device()
        user_data_dir = self.data.user_data_dir
        self.data.logout()  # wipes self.data.user_data_dir, so store it
        shutil.move(
            user_data_dir,  # type: ignore
            self.data.data_directory / USERSDIR_NAME / f'{AUTO_BACKUP_DIR_PREFIX}{username}_{ts_now()}',  # noqa: E501
        )
        if during_restore:
            message = f'Could not restore the backup from the rotki server. {original_exception!s}'
        else:
            if isinstance(original_exception, PremiumPermissionError):
                error_prefix = 'Could not activate premium on this device.'
            elif (
                isinstance(original_exception, RemoteError) and
                original_exception.error_code != HTTPStatus.UNAUTHORIZED
            ):
                error_prefix = 'Could not reach the rotki server to verify premium keys.'
            else:
                error_prefix = 'Could not verify keys for the new account.'

            message = self.maybe_add_device_limit_link(
                exception=original_exception,
                msg=f'{error_prefix} {original_exception!s}.',
            )

        if not device_removed:
            message += (
                ' This device stays registered to your premium account. Remove it from your '
                'premium devices if you do not plan to create the account again.'
            )

        raise PremiumAuthenticationError(message) from original_exception

    def try_premium_at_start(
            self,
            given_premium_credentials: PremiumCredentials | None,
            username: str,
            create_new: bool,
            sync_approval: Literal['yes', 'no', 'unknown'],
            sync_database: bool,
            initial_settings: ModifiableDBSettings | None = None,
    ) -> Premium | None:
        """
        Check if new user provided api pair or we already got one in the DB

        initial_settings are the settings the new account was created with. They are
        written again after a possible restore, since a restore replaces the whole DB.

        Returns the created premium if user's premium credentials were fine.

        If not it will raise PremiumAuthenticationError.

        If no credentials were given it returns None
        """

        if given_premium_credentials is not None:
            assert create_new, 'We should never get here for an already existing account'

            try:
                self.premium = premium_create_and_verify(
                    credentials=given_premium_credentials,
                    username=username,
                    msg_aggregator=self.data.msg_aggregator,
                    db=self.data.db,
                )
            except (PremiumAuthenticationError, PremiumPermissionError, RemoteError) as e:
                self._abort_new_syncing_premium_user(username=username, original_exception=e)

        # else, if we got premium data in the DB initialize it and try to sync with the server
        with self.data.db.conn.read_ctx() as cursor:
            db_credentials = self.data.db.get_rotkehlchen_premium(cursor)
        if db_credentials:
            assert not create_new, 'We should never get here for a new account'
            try:
                self.premium = premium_create_and_verify(
                    credentials=db_credentials,
                    username=username,
                    msg_aggregator=self.data.msg_aggregator,
                    db=self.data.db,
                )
            except (PremiumAuthenticationError, PremiumPermissionError, RemoteError) as e:
                message = self.maybe_add_device_limit_link(
                    exception=e,
                    msg=(
                        f'Could not authenticate with the rotkehlchen server with '
                        f'the API keys found in the Database. {e}'
                    ),
                )
                log.error(message)
                raise PremiumAuthenticationError(message) from e

        if self.premium is None:
            return None

        result = self._can_sync_data_from_server(new_account=create_new)
        if create_new:
            # if this is a new account, make sure the api keys are properly stored
            # in the DB
            if sync_database:
                try:
                    self._sync_if_allowed(
                        sync_approval=sync_approval,
                        result=result,
                        perform_migrations=False,  # will be done later during unlock
                    )
                except (PremiumAuthenticationError, RemoteBackupError) as e:
                    self._abort_new_syncing_premium_user(
                        username=username,
                        original_exception=e,
                        during_restore=True,
                    )
                except (DBUpgradeError, DBSchemaError, SystemPermissionError):
                    # Raised while replacing the DB. The caller cleans up the rest of the
                    # failed creation but knows nothing of the device
                    self._deregister_new_device()
                    raise

                if initial_settings is not None:
                    # don't bump last_write_ts, so a restored DB is not seen as newer
                    with self.data.db.conn.write_ctx() as write_cursor:
                        self.data.db.set_settings(write_cursor, initial_settings)

            self.data.db.set_rotkehlchen_premium(self.premium.credentials)
        else:
            try:
                self._sync_if_allowed(
                    sync_approval=sync_approval,
                    result=result,
                    perform_migrations=False,  # will be done later during unlock
                )
            except RemoteBackupError as e:
                # Keep the local DB and premium active, and say why the backup was not used
                log.error('sync from server -- remote backup refused', error=str(e))
                self.data.msg_aggregator.add_error(
                    str(e),
                    classification=BadData(record=UserMessageRecord.PREMIUM_BACKUP, error=str(e)),
                )

        # Success, return premium
        return self.premium
