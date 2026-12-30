"""Describe the actual inputs after any schema upgrades and before accounting writes."""
import hashlib
import json
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.exchanges.margin import margin_events
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.locations.constants import LOCATION_BITMEX
from rotkehlchen.utils.misc import satoshis_to_btc

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import Timestamp
    from tools.pnl_diff.result import Result


def _fingerprint(cursor: DBCursor, query: str) -> dict[str, int | str]:
    digest = hashlib.sha256()
    count = 0
    for row in cursor.execute(query):
        digest.update(json.dumps(row).encode())
        count += 1
    return {'count': count, 'sha256': digest.hexdigest()}


def _check_margin_positions(
        db: DBHandler,
        cursor: DBCursor,
        end: Timestamp,
        result: Result,
) -> None:
    """Both calculators now rely on the same v53 migration. Check for missing settlements."""
    expected: Counter[tuple[str, int, str, str, FVal]] = Counter()
    for original in db.get_margin_positions(cursor, to_ts=end):
        position = original
        if (
            position.location == LOCATION_BITMEX and
            position.link == 'Imported from BitMEX CSV file. Transact Type: RealisedPNL'
        ):
            position = replace(position, fee=satoshis_to_btc(position.fee))
        for event in margin_events(position):
            expected[
                event.group_identifier, event.sequence_index, event.event_subtype.serialize(),
                event.asset.identifier, event.amount,
            ] += 1

    if expected:
        for group, index, subtype, asset, amount in cursor.execute(
            "SELECT group_identifier, sequence_index, subtype, asset, amount FROM history_events "
            "WHERE type='margin' AND timestamp < ?", ((end + 1) * 1000,),
        ):
            key = (group, index, subtype, asset, FVal(amount))
            if key in expected:
                expected[key] -= 1
        result.gap('unmatched_margin_legs', sum(abs(count) for count in expected.values()))
        result.details['unmatched_margin_groups'] = sorted({
            key[0] for key, count in expected.items() if count
        })


def record_inputs(db: DBHandler, start: Timestamp, end: Timestamp, result: Result) -> None:
    with db.conn.read_ctx() as cursor:
        settings = db.get_settings(cursor).for_cost_basis().serialize()
        events, in_period, last_fraction = cursor.execute(
            'SELECT COUNT(*), COUNT(*) FILTER (WHERE timestamp >= ?), '
            'COUNT(*) FILTER (WHERE timestamp > ?) FROM history_events WHERE timestamp < ?',
            (start * 1000, end * 1000, (end + 1) * 1000),
        ).fetchone()
        result.inputs = {
            'start': start,
            'end': end,
            'user_version': settings['version'],
            'global_version': GlobalDBHandler.get_setting_value('version', -1),
            'assets_version': GlobalDBHandler.get_setting_value('assets_version', -1),
            'settings': {key: settings[key] for key in (
                *COST_BASIS_SETTINGS, 'auto_create_profit_events', 'historical_price_oracles',
            )},
            'events_through_end': events,
            'events_in_period': in_period,
            'rules': _fingerprint(cursor, 'SELECT * FROM accounting_rules ORDER BY identifier'),
            'rule_events': _fingerprint(
                cursor, 'SELECT * FROM accounting_rule_events ORDER BY identifier',
            ),
            'rule_links': _fingerprint(
                cursor, 'SELECT * FROM linked_rules_properties ORDER BY identifier',
            ),
            'ignored_assets': _fingerprint(
                cursor,
                "SELECT value FROM multisettings WHERE name='ignored_asset' ORDER BY value",
            ),
            'ignored_actions': _fingerprint(
                cursor, 'SELECT identifier FROM ignored_actions ORDER BY identifier',
            ),
        }
        result.details['legacy_settings'] = {
            key: settings[key] for key in (
                'calculate_past_cost_basis', 'use_asset_collections_in_cost_basis',
            ) if key in settings
        }
        result.details['legacy_end_boundary_events'] = last_fraction
        result.gap('empty_period', int(in_period == 0))
        _check_margin_positions(db, cursor, end, result)
