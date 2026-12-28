from typing import TYPE_CHECKING

import pytest

from rotkehlchen.constants.misc import USERDB_NAME
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.tests.utils.database import (
    DEFAULT_TEST_DB_PASSWORD,
    SQLCIPHER_DEFAULT_KDF_ITER,
    set_sqlcipher_default_kdf_iter,
)
from rotkehlchen.tests.utils.globaldb import create_initial_globaldb_test_tokens
from rotkehlchen.types import ExternalService
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.rotkehlchen import Rotkehlchen


def test_userdb_template_isolation_and_pragmas(
        database: DBHandler,
        userdb_template: bytes,
        tmp_path: Path,
) -> None:
    """Committed writes stay isolated and production SQLite pragmas remain intact."""
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)
        assert cursor.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        asset_count = cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0]
        assert asset_count > 0

    with database.user_write() as cursor:
        cursor.execute('CREATE TABLE local_only (id INTEGER)')
        cursor.execute('INSERT INTO local_only VALUES (42)')
        cursor.execute('DELETE FROM assets')

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT id FROM local_only').fetchone() == (42,)
        assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone() == (0,)

    clone_dir = tmp_path / 'clone'
    clone_dir.mkdir()
    (clone_dir / USERDB_NAME).write_bytes(userdb_template)
    cloned_db = DBHandler(
        user_data_dir=clone_dir,
        password=DEFAULT_TEST_DB_PASSWORD,
        msg_aggregator=MessagesAggregator(),
        initial_settings=None,
        sql_vm_instructions_cb=0,
        resume_from_backup=False,
    )
    try:
        with cloned_db.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT name FROM sqlite_master WHERE name='local_only'",
            ).fetchone() is None
            assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0] == asset_count
    finally:
        cloned_db.disconnect()


def test_userdb_template_respects_opt_out(
        database: DBHandler,
        request: pytest.FixtureRequest,
) -> None:
    """Normal runs clone the worker template unless --no-userdb-template is set."""
    expected = not request.config.getoption('no_userdb_template')
    assert ('userdb_template' in request.fixturenames) is expected
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0] > 0


@pytest.mark.parametrize('db_password', ['custom_password'])
def test_custom_password_bypasses_userdb_template(
        database: DBHandler,
        request: pytest.FixtureRequest,
) -> None:
    assert 'userdb_template' not in request.fixturenames
    assert database.password == 'custom_password'


@pytest.mark.parametrize('skip_sync_globaldb_assets', [True])
def test_skip_sync_globaldb_assets_bypasses_userdb_template(
        database: DBHandler,
        request: pytest.FixtureRequest,
) -> None:
    assert 'userdb_template' not in request.fixturenames
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone() == (0,)


@pytest.mark.parametrize('remove_global_assets', [['ETH']])
def test_modified_globaldb_bypasses_userdb_template(
        database: DBHandler,
        request: pytest.FixtureRequest,
) -> None:
    assert 'userdb_template' not in request.fixturenames
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT identifier FROM assets WHERE identifier='ETH'",
        ).fetchone() is None


@pytest.mark.parametrize('generatable_user_ethereum_tokens', [True])
@pytest.mark.parametrize('user_ethereum_tokens', [create_initial_globaldb_test_tokens])
def test_user_ethereum_tokens_bypasses_userdb_template(
        database: DBHandler,
        request: pytest.FixtureRequest,
) -> None:
    assert 'userdb_template' not in request.fixturenames
    token_id = create_initial_globaldb_test_tokens()[0].identifier
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM assets WHERE identifier=?',
            (token_id,),
        ).fetchone() is not None


def test_default_kdf_bypasses_userdb_template(request: pytest.FixtureRequest) -> None:
    """Tests using SQLCipher's default KDF iterations must not clone the fast-KDF template."""
    previous = set_sqlcipher_default_kdf_iter(SQLCIPHER_DEFAULT_KDF_ITER)
    try:
        database = request.getfixturevalue('database')
        assert database is not None
        assert 'userdb_template' not in request.fixturenames
    finally:
        set_sqlcipher_default_kdf_iter(previous)


def test_rotkehlchen_instance_uses_userdb_template(
        rotkehlchen_instance: Rotkehlchen,
        request: pytest.FixtureRequest,
) -> None:
    """rotkehlchen_instance clones the worker template and applies full test fixture setup."""
    expected = not request.config.getoption('no_userdb_template')
    assert ('userdb_template' in request.fixturenames) is expected
    db = rotkehlchen_instance.data.db
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('PRAGMA synchronous').fetchone() == (2,)
        assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0] > 0
        assert cursor.execute('SELECT COUNT(*) FROM rpc_nodes').fetchone()[0] > 0
    assert db.get_external_service_credentials(ExternalService.ETHERSCAN) is not None
