import base64
import hashlib
import logging
import shutil
import tempfile
import zlib
from compression import zstd
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock
from typing import TYPE_CHECKING, Final, NamedTuple

from sqlcipher3 import dbapi2 as sqlcipher  # pylint: disable=no-name-in-module

from rotkehlchen.api.websockets.typedefs import DBUploadStatusStep, WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants.misc import AUTO_BACKUP_DIR_PREFIX, USERDB_NAME, USERSDIR_NAME
from rotkehlchen.crypto import decrypt_backup, decrypt_legacy, encrypt_backup, is_backup_format
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType
from rotkehlchen.db.misc import detect_sqlcipher_version, plaintext_db_integrity_check
from rotkehlchen.db.utils import unlock_database
from rotkehlchen.errors.api import AuthenticationError
from rotkehlchen.errors.misc import (
    BackupTooLargeError,
    DataIntegrityError,
    RemoteBackupError,
    SystemPermissionError,
)
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.backup_container import (
    MALFORMED_BACKUP_MSG,
    USER_DB_ENTRY,
    build_container,
    decompress_entry,
    read_container,
)
from rotkehlchen.utils.atomic_export import atomic_export
from rotkehlchen.utils.misc import timestamp_to_date, ts_now

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.settings import ModifiableDBSettings
    from rotkehlchen.types import Timestamp
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

BUFFERSIZE = 64 * 1024
# 6 trades a little size for speed: 9 is ~55% slower for only ~5 MB less on a large DB,
# and levels 12-15 compress no better than 9
BACKUP_ZSTD_LEVEL: Final = 6
BYTES_PER_MB: Final = 1024 * 1024


class RemoteBackup(NamedTuple):
    """A remote backup that was decrypted and decompressed but not applied yet"""
    legacy: bool  # in the format from before encrypt_backup
    # Authenticated, so the server can't change it. None for a legacy backup.
    last_modify_ts: Timestamp | None
    user_db: bytes  # the plaintext DB


class DataHandler:

    def __init__(
            self,
            data_directory: Path,
            msg_aggregator: MessagesAggregator,
            sql_vm_instructions_cb: int,
    ):
        self.logged_in = False
        self.data_directory = data_directory
        self.username = 'no_user'
        self.msg_aggregator = msg_aggregator
        self.sql_vm_instructions_cb = sql_vm_instructions_cb
        self._valuation_exclusions_lock = Lock()

    def _get_user_data_dir(self, username: str) -> Path:
        """Return the user's directory after ensuring the name is one safe path component.

        May raise:
        - SystemPermissionError if the username is not a safe path component within the users
          directory.
        """
        users_dir = self.data_directory / USERSDIR_NAME
        user_data_dir = users_dir / username
        if (
            username in {'.', '..'} or
            PurePosixPath(username).name != username or
            PureWindowsPath(username).name != username or
            user_data_dir.resolve().parent != users_dir.resolve()
        ):
            raise SystemPermissionError(
                f'Data dir for user {username} is not in the users directory. '
                'Usernames may not contain path separators.',
            )

        return user_data_dir

    def check_password(self, username: str, password: str) -> bool:
        """Cheaply verify a user's password without the full unlock.

        Opens the encrypted user DB and applies the sqlcipher key (the same check
        `DBHandler._connect` relies on) but skips migrations/data loading, then
        closes. Used by the `authenticate` endpoint to mint a session token before
        the heavy async login. Must only be called when no user is logged in (the
        authenticate-first flow), since it briefly registers a USER connection.

        Returns True if the password opens the DB, False on a wrong password or a
        missing/unreadable DB.
        """
        try:
            user_db = self._get_user_data_dir(username) / USERDB_NAME
        except SystemPermissionError:
            return False

        if not user_db.exists():
            return False

        try:
            connection = DBConnection(
                path=str(user_db),
                connection_type=DBConnectionType.USER,
                sql_vm_instructions_cb=self.sql_vm_instructions_cb,
            )
        except sqlcipher.OperationalError:  # pylint: disable=no-member
            return False

        try:
            unlock_database(
                db_connection=connection,
                password=password,
                sqlcipher_version=detect_sqlcipher_version(),
                apply_optimizations=False,
            )
        except sqlcipher.DatabaseError:  # pylint: disable=no-member
            return False
        finally:
            connection.close()

        return True

    def logout(self) -> None:
        if self.logged_in:
            self.username = 'no_user'
            self.user_data_dir: Path | None = None
            db = getattr(self, 'db', None)
            if db is not None:
                with self.db.conn.read_ctx() as cursor:
                    self.db.update_owned_assets_in_globaldb(cursor)
                self.db.logout()
            self.logged_in = False

    def unlock(
            self,
            username: str,
            password: str,
            create_new: bool,
            resume_from_backup: bool,
            initial_settings: ModifiableDBSettings | None = None,
    ) -> Path:
        """Unlocks a user, either logging them in or creating a new user

        May raise:
        - SystemPermissionError if there are permission errors when accessing the DB
        or a directory in the user's filesystem
        - AuthenticationError if the given user does not exist, or if
        sqlcipher version problems are detected
        - DBUpgradeError if the rotki DB version is newer than the software or
        there is a DB upgrade and there is an error or if the version is older
        than the one supported.
        - DBSchemaError if database schema is malformed
        """
        user_data_dir = self._get_user_data_dir(username)
        if create_new:
            if username.startswith(AUTO_BACKUP_DIR_PREFIX):  # get_users() would not list it
                raise AuthenticationError(
                    f'Usernames starting with {AUTO_BACKUP_DIR_PREFIX} are reserved for '
                    'backups of failed logins. Choose a different name.',
                )

            try:
                if (user_data_dir / USERDB_NAME).exists():
                    raise AuthenticationError(
                        f'User {username} already exists. User data dir: {user_data_dir}',
                    )

                user_data_dir.mkdir(parents=True, exist_ok=True)
            except PermissionError as e:
                raise SystemPermissionError(
                    f'Failed to create directory for user: {e!s}',
                ) from e

        else:
            try:
                if not user_data_dir.exists():
                    raise AuthenticationError(f'User {username} does not exist')

                if not (user_data_dir / USERDB_NAME).exists():
                    raise PermissionError

            except PermissionError as e:
                # This is bad. User directory exists but database is missing.
                # Or either DB or user directory can't be accessed due to permissions
                # Make a backup of the directory that user should probably remove
                # on their own. At the same time delete the directory so that a new
                # user account can be created
                shutil.move(
                    user_data_dir,
                    self.data_directory / USERSDIR_NAME / f'{AUTO_BACKUP_DIR_PREFIX}{username}_{ts_now()}',  # noqa: E501
                )

                raise SystemPermissionError(
                    f'User {username} exists but DB is missing. Somehow must have been manually '
                    'deleted or is corrupt or access permissions do not allow reading. '
                    'Please recreate the user account. '
                    'A backup of the user directory was created.',
                ) from e

        self.db: DBHandler = DBHandler(
            user_data_dir=user_data_dir,
            password=password,
            msg_aggregator=self.msg_aggregator,
            initial_settings=initial_settings,
            sql_vm_instructions_cb=self.sql_vm_instructions_cb,
            resume_from_backup=resume_from_backup,
        )
        self.user_data_dir = user_data_dir
        self.logged_in = True
        self.username = username
        return user_data_dir

    def add_ignored_assets(self, assets: Sequence[Asset]) -> tuple[set[Asset], set[Asset]]:
        """Adds ignored assets to the DB.

        Returns the set of assets that have been ignored and the set of assets that were already
        ignored.
        """
        already_ignored, to_ignore = set(), set()
        with self.db.conn.read_ctx() as cursor:
            ignored_asset_ids = self.db.get_ignored_asset_ids(cursor)
            for asset in assets:
                if asset.identifier in ignored_asset_ids:
                    already_ignored.add(asset)
                else:
                    to_ignore.add(asset)

        with self.db.user_write() as write_cursor:
            for asset in to_ignore:
                self.db.add_to_ignored_assets(write_cursor=write_cursor, asset=asset)

        return to_ignore, already_ignored

    def remove_ignored_assets(self, assets: list[Asset]) -> tuple[set[Asset], set[Asset]]:
        """Removes ignored assets from the DB.

        Returns the set of assets that have been unignored and the set of assets that weren't
        ignored.
        """
        not_ignored, to_unignore = set(), set()
        with self.db.conn.read_ctx() as cursor:
            ignored_asset_ids = self.db.get_ignored_asset_ids(cursor)
            for asset in assets:
                if asset.identifier not in ignored_asset_ids:
                    not_ignored.add(asset)
                else:
                    to_unignore.add(asset)

        with self.db.user_write() as write_cursor:
            for asset in to_unignore:
                self.db.remove_from_ignored_assets(write_cursor=write_cursor, asset=asset)

        return to_unignore, not_ignored

    def load_valuation_excluded_assets(self) -> None:
        """Makes the Inquirer skip current prices of the assets the user excluded from valuation"""
        with self._valuation_exclusions_lock, self.db.conn.read_ctx() as cursor:
            excluded_ids = self.db.get_valuation_excluded_asset_ids(cursor)
            Inquirer.valuation_excluded_ids = frozenset(
                excluded_ids | self.db.get_tokens_of_nfts(cursor, excluded_ids),
            )

    def modify_valuation_excluded_assets(
            self,
            asset_ids: Sequence[str],
            exclude: bool,
    ) -> tuple[set[str], set[str]]:
        """Excludes the given assets from current valuation or includes them again.

        Identifiers rather than assets, so that an exclusion of a since deleted asset can still be
        removed. Returns the identifiers that changed and the ones already in the requested state.
        """
        with self._valuation_exclusions_lock:
            with self.db.conn.read_ctx() as cursor:
                excluded_ids = self.db.get_valuation_excluded_asset_ids(cursor)

            requested = set(asset_ids)
            changed = requested - excluded_ids if exclude else requested & excluded_ids
            if changed:
                with self.db.user_write() as write_cursor:
                    if exclude:
                        self.db.add_valuation_excluded_assets(write_cursor, changed)
                    else:
                        self.db.remove_valuation_excluded_assets(write_cursor, changed)
                now_excluded = excluded_ids | changed if exclude else excluded_ids - changed
                with self.db.conn.read_ctx() as cursor:  # the balances have the token of an NFT
                    changed_tokens = self.db.get_tokens_of_nfts(cursor, changed)
                    now_excluded_tokens = self.db.get_tokens_of_nfts(cursor, now_excluded)
                if not exclude:
                    Inquirer.remove_cache_prices_for_asset(
                        assets_to_invalidate={Asset(x) for x in changed | changed_tokens},
                    )
                Inquirer.valuation_excluded_ids = frozenset(now_excluded | now_excluded_tokens)

        return changed, requested - changed

    def get_users(self) -> dict[str, str]:
        """Returns a dict with all users in the system.

        Each key is a user's name and the value is denoting whether that
        particular user is logged in or not. Directories moved aside after a failed login or
        account creation are left out, since they are kept only for recovery.
        """
        users = {}
        users_dir = self.data_directory / USERSDIR_NAME
        if not users_dir.exists():
            return {}

        for x in users_dir.iterdir():
            try:
                if (
                    x.is_dir() and
                    not x.name.startswith(AUTO_BACKUP_DIR_PREFIX) and
                    (x / USERDB_NAME).exists()
                ):
                    users[x.name] = 'loggedin' if x.name == self.username else 'loggedout'
            except PermissionError:
                # ignore directories that can't be accessed
                continue

        return users

    def compress_and_encrypt_db(
            self,
            tempdbpath: Path,
            last_modify_ts: Timestamp,
            max_size_mb: int | None = None,
    ) -> tuple[bytearray, str]:
        """Compress the plaintext DB at tempdbpath and encrypt it as a premium backup
        whose authenticated header carries last_modify_ts

        If max_size_mb is given we stop compressing as soon as the compressed DB reaches
        that size, since the server would reject the upload anyway.

        zstd(DB) -> RKC1 container (backup_container.py) -> RKPBAK01 envelope (crypto.py)

        Returns the encrypted backup and the b64 encoded hash of it

        May raise:
        - BackupTooLargeError if the compressed DB reaches max_size_mb
        """
        self.msg_aggregator.add_message(
            message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS,
            data={'type': str(DBUploadStatusStep.COMPRESSING)},
        )
        compressor = zstd.ZstdCompressor(options={
            zstd.CompressionParameter.compression_level: BACKUP_ZSTD_LEVEL,
            zstd.CompressionParameter.checksum_flag: 1,
        })
        compressed_data = bytearray()
        # The compressed size is unknown until the end, so we check it while compressing and
        # stop as soon as it reaches the limit. Like the server we use MiB and reject at the
        # limit. The server measures the encrypted file, which is a few hundred bytes bigger,
        # so a backup just under the limit may still be rejected there.
        max_size_bytes = None if max_size_mb is None else max_size_mb * BYTES_PER_MB
        with open(tempdbpath, 'rb') as src_f:
            block = src_f.read(BUFFERSIZE)
            while block:
                compressed_data += compressor.compress(block)
                if max_size_bytes is not None and len(compressed_data) >= max_size_bytes:
                    break

                block = src_f.read(BUFFERSIZE)
            else:
                compressed_data += compressor.flush()

        if max_size_bytes is not None and len(compressed_data) >= max_size_bytes:
            tempdbpath.unlink(missing_ok=True)
            raise BackupTooLargeError(
                f'The compressed database does not fit in the {max_size_mb} MB '
                f'your plan allows for backups.',
            )

        self.msg_aggregator.add_message(
            message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS,
            data={'type': str(DBUploadStatusStep.ENCRYPTING)},
        )
        encrypted_data = encrypt_backup(
            password=self.db.password.encode(),
            last_modify_ts=last_modify_ts,
            payload=build_container(user_db=compressed_data),
        )
        # We rehash the data on the server side to check that it was uploaded correctly,
        # so the hash we send must be of the encrypted data that is actually uploaded.
        data_hash = base64.b64encode(
            hashlib.sha256(encrypted_data).digest(),
        ).decode()
        # cleanup temp file to avoid windows problem (https://github.com/rotki/rotki/issues/5051)
        tempdbpath.unlink()
        return encrypted_data, data_hash

    def decrypt_db(self, encrypted_data: bytes) -> RemoteBackup:
        """Decrypt and decompress the backup we received from the server, without applying it

        May Raise:
        - UnableToDecryptRemoteData if the password is wrong or the backup was modified
        - RemoteBackupError if the backup needs a newer rotki version or is malformed
        """
        log.info('Decrypt and decompress DB')
        password = self.db.password.encode()
        if not is_backup_format(encrypted_data):
            try:
                user_db = zlib.decompress(decrypt_legacy(password, encrypted_data))
            except zlib.error as e:
                raise RemoteBackupError(MALFORMED_BACKUP_MSG) from e

            return RemoteBackup(legacy=True, last_modify_ts=None, user_db=user_db)

        last_modify_ts, payload = decrypt_backup(password=password, data=encrypted_data)
        return RemoteBackup(
            legacy=False,
            last_modify_ts=last_modify_ts,
            user_db=decompress_entry(read_container(payload)[USER_DB_ENTRY]),
        )

    def restore_db(self, user_db: bytes) -> None:
        """Replace our local Database with the plaintext DB of a decrypted remote backup

        May Raise:
        - DBUpgradeError if the rotki DB version is newer than the software or
        there is a DB upgrade and there is an error or if the version is older
        than the one supported.
        - SystemPermissionError if the DB file permissions are not correct
        - DataIntegrityError if the downloaded database fails the SQLite integrity check
        - OSError if the local recovery copy cannot be written
        """
        log.info('Restore DB from remote backup')
        # Verify the downloaded plaintext DB before letting it overwrite the local one
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdirname:  # needed on windows, see https://tinyurl.com/tmp-win-err  # noqa: E501
            tempdbpath = Path(tmpdirname) / 'remote.db'
            tempdbpath.write_bytes(user_db)
            ok, integrity_error = plaintext_db_integrity_check(tempdbpath)
        if not ok:
            message = f'Downloaded database failed the integrity check: {integrity_error}'
            log.error(message)
            raise DataIntegrityError(message)

        # A copy of the main file alone omits commits still in the WAL.
        date = timestamp_to_date(ts=ts_now(), formatstr='%Y_%m_%d_%H_%M_%S', treat_as_local=True)
        with atomic_export(self.db.user_data_dir / f'rotkehlchen_db_{date}.backup') as staged:
            staged.close()  # SQLite opens the snapshot by path, including on Windows.
            try:
                self.db.conn.vacuum_into(Path(staged.name))
            except sqlcipher.Error as e:  # pylint: disable=no-member
                raise OSError(f'Failed to back up the local database: {e!s}') from e

        self.db.import_unencrypted(user_db)
