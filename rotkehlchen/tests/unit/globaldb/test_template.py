from contextlib import closing
from typing import TYPE_CHECKING

import pytest
import rsqlite

if TYPE_CHECKING:
    from rotkehlchen.globaldb.handler import GlobalDBHandler


def test_globaldb_template_isolation(
        globaldb: GlobalDBHandler,
        globaldb_template: rsqlite.Connection,
) -> None:
    """A committed change to the test database must not reach the next clone."""
    with pytest.raises(rsqlite.OperationalError, match='readonly'):
        globaldb_template.execute('CREATE TABLE forbidden (id INTEGER)')

    query = "SELECT value FROM settings WHERE name='version'"
    with globaldb.conn.write_ctx() as cursor:
        version = cursor.execute(query).fetchone()
        assert version is not None
        cursor.execute("DELETE FROM settings WHERE name='version'")
        cursor.execute('CREATE TABLE local_only (id INTEGER)')
        cursor.execute('INSERT INTO local_only VALUES (1)')

    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(query).fetchone() is None
        assert cursor.execute('SELECT id FROM local_only').fetchone() == (1,)

    with closing(rsqlite.connect(':memory:')) as clone:
        globaldb_template.backup(clone)
        assert clone.execute(query).fetchone() == version
        assert clone.execute(
            "SELECT name FROM sqlite_master WHERE name='local_only'",
        ).fetchone() is None


@pytest.mark.parametrize('use_in_memory_globaldb', [True, False])
def test_globaldb_source(
        globaldb: GlobalDBHandler,
        request: pytest.FixtureRequest,
        use_in_memory_globaldb: bool,
) -> None:
    """Disk-backed databases and opt-out runs must bypass the shared snapshot."""
    expected = use_in_memory_globaldb and not request.config.getoption('no_globaldb_template')
    assert ('globaldb_template' in request.fixturenames) is expected
    with globaldb.conn.read_ctx() as cursor:
        filename = cursor.execute('PRAGMA database_list').fetchone()[2]
        assert (filename == '') is use_in_memory_globaldb


@pytest.mark.parametrize('custom_globaldb', ['v4_global_before_migration1.db'])
@pytest.mark.parametrize('target_globaldb_version', [4])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('run_globaldb_migrations', [False])
def test_custom_globaldb_bypasses_template(
        globaldb: GlobalDBHandler,
        request: pytest.FixtureRequest,
) -> None:
    assert 'globaldb_template' not in request.fixturenames
    assert globaldb.get_setting_value('version', 0) == 4
