import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.accounting.debugimporter.json import DebugHistoryImporter
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.tests.utils.history import assert_pnl_debug_import

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def test_pnl_debug_import(database):
    pnl_debug_file = Path(__file__).resolve().parent.parent / 'data' / 'pnl_debug.json'

    json_importer = DebugHistoryImporter(database)
    status, msg, data = json_importer.import_history_debug(pnl_debug_file)
    assert status is True
    assert msg == ''
    assert len(data['events']) == 9
    assert 'from_timestamp' in data['pnl_settings']
    assert 'to_timestamp' in data['pnl_settings']

    assert isinstance(data['pnl_settings']['from_timestamp'], int) is True
    assert isinstance(data['pnl_settings']['to_timestamp'], int) is True

    # compare data from json and db.
    assert_pnl_debug_import(filepath=pnl_debug_file, database=database)


@pytest.mark.parametrize('enabled', [False, True])
def test_pnl_debug_preserves_annual_close_opt_in(
        database: DBHandler,
        tmp_path: Path,
        enabled: bool,
) -> None:
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(annual_close_enabled=enabled))

    path = tmp_path / 'debug.json'
    path.write_text(json.dumps({
        'events': [],
        'ignored_events_ids': [],
        'settings': {'annual_close_enabled': not enabled, 'ui_floating_precision': 5},
        'pnl_settings': {'from_timestamp': 0, 'to_timestamp': 1},
    }), encoding='utf8')
    success, message, _ = DebugHistoryImporter(database).import_history_debug(path)
    assert success, message
    with database.conn.read_ctx() as cursor:
        settings = database.get_settings(cursor)
    assert settings.annual_close_enabled is enabled
    assert settings.ui_floating_precision == 5
