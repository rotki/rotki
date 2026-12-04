import sqlite3
import tempfile
import time
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType, DBCursor
from rotkehlchen.db.utils import unlock_database
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize('sql_vm_instructions_cb', [1])
def test_wal_checkpoint_lock(database):
    """Test that verifies the fix for issue #5038.

    It reproduces the actual scenario where multiple concurrent readers during a WAL checkpoint
    can lead to a database locked error
    """
    errors, attempts, max_attempts = [], 0, 50

    def db_reader():
        """Simulate continuous global DB operations that trigger progress callbacks"""
        while attempts < max_attempts and len(errors) == 0:
            # These operations will trigger progress callbacks frequently
            with database.conn.read_ctx() as cursor:
                cursor.execute('SELECT identifier FROM assets LIMIT 50')
                cursor.fetchall()

            with database.conn.read_ctx() as cursor:
                cursor.execute('SELECT COUNT(*) FROM assets')
                cursor.fetchone()

            time.sleep(0)

    def checkpoint_worker():
        """Perform WAL checkpoint operations that should trigger the bug without the fix"""
        nonlocal attempts, errors

        while attempts < max_attempts and len(errors) == 0:
            attempts += 1

            try:
                # Add some data to ensure WAL has content to checkpoint
                with database.user_write() as write_cursor:
                    write_cursor.execute(
                        'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
                        (f'test_checkpoint_{attempts}', f'value_{attempts}'),
                    )

                # This is the critical operation that fails without the lock
                # The new wal_checkpoint() method should prevent the lock error
                database.conn.wal_checkpoint()

            except Exception as e:
                if 'locked' in str(e).lower():
                    errors.append(e)

    tasks = [
        spawn(db_reader),
        spawn(db_reader),  # Multiple readers for more callbacks
        spawn(checkpoint_worker),
    ]
    wait(tasks, timeout=30)

    # With the fix (using wal_checkpoint method with in_callback lock),
    # there should be no 'database table is locked' errors
    assert len(errors) == 0, f'WAL checkpoint failed with lock errors: {errors}'


def test_user_and_transient_db_wal_pragmas(database: DBHandler) -> None:
    """Verify user and transient DBs keep FULL durability by default, during rekey,
    and only downgrade to synchronous=NORMAL inside opt-in WAL write transactions."""
    def assert_default_pragmas(db: DBHandler) -> None:
        with db.conn.write_ctx() as cursor:
            assert cursor.execute('PRAGMA journal_mode').fetchone() == ('wal',)
            assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
            assert cursor.execute('PRAGMA cache_size').fetchone() == (-32768,)

        with db.conn.read_ctx() as cursor:
            assert db.conn._borrowed_reader.reader is not None  # must hit pooled reader
            assert cursor.execute('PRAGMA cache_size').fetchone() == (-32768,)

        with db.conn_transient.write_ctx() as cursor:
            assert cursor.execute('PRAGMA journal_mode').fetchone() == ('wal',)
            assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
            assert cursor.execute('PRAGMA cache_size').fetchone() == (-32768,)

    assert_default_pragmas(database)

    # Opt-in synchronous_normal=True downgrades only for the WAL transaction and restores FULL.
    with database.user_write(synchronous_normal=True) as cursor:
        assert cursor.execute('PRAGMA synchronous').fetchone() == (1,)  # NORMAL
    with database.conn.write_ctx() as cursor:
        assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL restored

    # Rollback/exception inside synchronous_normal=True also restores FULL.
    def _write_and_fail() -> None:
        with database.user_write(synchronous_normal=True) as cursor:
            assert cursor.execute('PRAGMA synchronous').fetchone() == (1,)  # NORMAL
            raise RuntimeError('boom')

    with pytest.raises(RuntimeError, match='boom'):
        _write_and_fail()
    with database.conn.write_ctx() as cursor:
        assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL restored

    # Nested synchronous_normal=True inside a durable write inherits FULL durability.
    with database.user_write() as outer_cursor:
        assert outer_cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
        with database.user_write(synchronous_normal=True) as inner_cursor:
            assert inner_cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # stays FULL

    # Rekeying both user and transient DBs must execute PRAGMA rekey with FULL durability.
    sync_at_rekey: list[tuple[int] | None] = []
    original_executescript = DBCursor.executescript

    def tracking_executescript(self: DBCursor, sql: str, *args, **kwargs):
        if 'PRAGMA REKEY' in sql.upper():
            sync_at_rekey.append(self.execute('PRAGMA synchronous').fetchone())
        return original_executescript(self, sql, *args, **kwargs)

    with patch.object(DBCursor, 'executescript', tracking_executescript):
        assert database.change_password('new_password_123') is True
    assert sync_at_rekey == [(2,), (2,)]  # FULL for both conn and conn_transient
    assert_default_pragmas(database)

    # Plaintext export remains valid and uses standard DELETE journal mode.
    with tempfile.NamedTemporaryFile(delete=False) as temp_file:
        exported_path = database.export_unencrypted(temp_file)
    try:
        conn = sqlite3.connect(exported_path)
        try:
            assert conn.execute('PRAGMA integrity_check;').fetchall() == [('ok',)]
            assert conn.execute('PRAGMA journal_mode;').fetchone() == ('delete',)
        finally:
            conn.close()
    finally:
        exported_path.unlink(missing_ok=True)


def test_unlock_database_pragmas_non_wal_and_no_optimizations(tmp_path: Path) -> None:
    """Verify non-WAL and in-memory DBs keep FULL durability even with synchronous_normal=True."""
    file_conn = DBConnection(
        path=str(tmp_path / 'no_opt.db'),
        connection_type=DBConnectionType.USER,
        sql_vm_instructions_cb=0,
    )
    try:
        unlock_database(
            db_connection=file_conn,
            password='123',
            sqlcipher_version=4,
            apply_optimizations=False,
        )
        with file_conn.write_ctx(synchronous_normal=True) as cursor:
            assert cursor.execute('PRAGMA journal_mode').fetchone() == ('delete',)
            assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
    finally:
        file_conn.close()

    mem_conn = DBConnection(
        path=':memory:',
        connection_type=DBConnectionType.USER,
        sql_vm_instructions_cb=0,
    )
    try:
        unlock_database(
            db_connection=mem_conn,
            password='123',
            sqlcipher_version=4,
            apply_optimizations=True,
        )
        with mem_conn.write_ctx(synchronous_normal=True) as cursor:
            assert cursor.execute('PRAGMA journal_mode').fetchone() == ('memory',)
            # Non-WAL journal mode must keep FULL synchronous durability.
            assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
    finally:
        mem_conn.close()


def test_unfinished_upgrade_restores_synchronous_before_delete_mode(database: DBHandler) -> None:
    """Verify leaving WAL mode for backup restore runs with synchronous=FULL."""
    user_data_dir = database.user_data_dir
    password = database.password
    with database.conn.read_ctx() as cursor:
        version = database.get_setting(cursor, 'version')

    database.create_db_backup()
    with database.user_write() as write_cursor:
        database.set_setting(write_cursor, 'ongoing_upgrade_from_version', version)
    database.logout()

    sync_at_delete: list[tuple[int] | None] = []
    original_execute = DBCursor.execute

    def tracking_execute(self: DBCursor, sql: str, *args, **kwargs):
        if sql.strip().upper().startswith('PRAGMA JOURNAL_MODE=DELETE'):
            sync_at_delete.append(original_execute(self, 'PRAGMA synchronous').fetchone())
        return original_execute(self, sql, *args, **kwargs)

    with patch.object(DBCursor, 'execute', tracking_execute):
        restored = DBHandler(
            user_data_dir=user_data_dir,
            password=password,
            msg_aggregator=MessagesAggregator(),
            initial_settings=None,
            sql_vm_instructions_cb=0,
            resume_from_backup=True,
        )
    try:
        assert sync_at_delete == [(2,)]  # FULL before switching to DELETE
        with restored.conn.write_ctx() as cursor:
            assert cursor.execute('PRAGMA journal_mode').fetchone() == ('wal',)
            assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)  # FULL
    finally:
        restored.logout()
