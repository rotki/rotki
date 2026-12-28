from contextlib import closing, contextmanager
from threading import get_ident
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.annual import service
from rotkehlchen.constants.misc import USERDB_NAME
from rotkehlchen.db.utils import protect_password_sqlcipher
from rotkehlchen.errors.misc import NotFoundError
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor

pytestmark = [
    *ANNUAL_CLOSE_MARKS,
    pytest.mark.parametrize('db_settings', [{'annual_close_enabled': True}]),
]


def test_annual_close_existing_revisions_do_not_enable_approval(database: DBHandler) -> None:
    """A profile with drafts from before the setting existed still needs to opt in."""
    draft = service.calculate_revision(database, {'year': 2024})
    with database.user_write() as cursor:
        cursor.execute("DELETE FROM settings WHERE name='annual_close_enabled'")
        assert database.get_settings(cursor).annual_close_enabled is False
    with pytest.raises(NotFoundError, match='Annual close is disabled'):
        service.approve_revision(database, draft['identifier'])
    assert service.get_revision(database, draft['identifier']) == draft


def test_annual_close_verifies_each_snapshot_once_before_writing(database: DBHandler) -> None:
    """A long lineage must not require parsing old journals with the writer reserved."""
    inputs = {'year': 2020}
    for year in range(2021, 2025):
        parent = service.calculate_revision(database, inputs)
        service.approve_revision(database, parent['identifier'])
        inputs = {'year': year, 'parent_id': parent['identifier']}

    observed: list[int] = []
    decode = service._decode_revision

    def observe(row: tuple[Any, ...], **kwargs: Any) -> dict[str, Any]:
        assert database.conn.write_task_ident != get_ident()
        observed.append(row[1])
        return decode(row, **kwargs)

    with patch.object(service, '_decode_revision', side_effect=observe):
        child = service.calculate_revision(database, inputs)
        assert observed == [2023]
        observed.clear()
        service.approve_revision(database, child['identifier'])
        assert observed == [2024, 2023]

    with database.user_write() as cursor:
        cursor.execute("UPDATE annual_close_revisions SET report_json=report_json || ' ' WHERE year=2020")  # noqa: E501
    with pytest.raises(service.AnnualCloseConflict, match='changed since calculation'):
        service.calculate_revision(database, {'year': 2025, 'parent_id': child['identifier']})


@pytest.mark.parametrize('change_parent', [True, False])
def test_annual_close_changed_between_read_and_approval(
        database: DBHandler,
        change_parent: bool,
) -> None:
    parent = service.calculate_revision(database, {'year': 2023})
    service.approve_revision(database, parent['identifier'])
    child = service.calculate_revision(database, {'year': 2024, 'parent_id': parent['identifier']})
    write = database.user_write

    @contextmanager
    def changed() -> Generator[DBCursor]:
        with write() as cursor:
            cursor.execute(
                "UPDATE annual_close_revisions SET report_json=report_json || ' ' "
                'WHERE identifier=?',
                (parent['identifier'] if change_parent else child['identifier'],),
            )
        with write() as cursor:
            yield cursor

    with (
            patch.object(database, 'user_write', changed),
            pytest.raises(service.AnnualCloseConflict, match='changed'),
    ):
        service.approve_revision(database, child['identifier'])
    assert service.list_revisions(database)[0]['approved'] is False


@pytest.mark.parametrize('approve', [True, False])
def test_annual_close_parent_changed_by_another_connection(
        database: DBHandler,
        db_password: str,
        approve: bool,
) -> None:
    """Another connection does not increment the application writer's total_changes."""
    parent = service.calculate_revision(database, {'year': 2023})
    service.approve_revision(database, parent['identifier'])
    inputs = {'year': 2024, 'parent_id': parent['identifier']}
    child = service.calculate_revision(database, inputs)
    write = database.user_write

    @contextmanager
    def changed() -> Generator[DBCursor]:
        before = database.conn.total_changes
        with closing(sqlcipher.connect(  # pylint: disable=no-member
                str(database.user_data_dir / USERDB_NAME),
        )) as other:
            other.execute(f"PRAGMA key='{protect_password_sqlcipher(db_password)}'")
            other.execute(
                "UPDATE annual_close_revisions SET report_json=report_json || ' ' "
                'WHERE identifier=?',
                (parent['identifier'],),
            )
            other.commit()
        assert database.conn.total_changes == before
        with write() as cursor:
            yield cursor

    with patch.object(database, 'user_write', changed):
        if approve:
            with pytest.raises(service.AnnualCloseConflict, match='changed'):
                service.approve_revision(database, child['identifier'])
        else:
            with pytest.raises(service.AnnualCloseConflict, match='changed'):
                service.calculate_revision(database, inputs)
    assert len(revisions := service.list_revisions(database)) == 2
    assert revisions[0]['approved'] is False
