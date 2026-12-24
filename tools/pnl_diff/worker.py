"""One engine per interpreter so rotki singletons never see another engine's state."""
import json
import logging
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from rotkehlchen.constants.misc import DEFAULT_SQL_VM_INSTRUCTIONS_CB, USERDB_NAME
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.settings import CachedSettings, ModifiableDBSettings
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import TRACE, add_logging_level
from rotkehlchen.types import CostBasisMethod, Timestamp
from rotkehlchen.user_messages import MessagesAggregator
from tools.pnl_diff.history import run_history
from tools.pnl_diff.inputs import record_inputs
from tools.pnl_diff.prices import FrozenPrices
from tools.pnl_diff.result import Result
from tools.pnl_diff.snapshot import REVIEW_DB_NAME, open_user


def _offline(event: str, _args: tuple[object, ...]) -> None:
    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'socket.gethostbyname'):
        raise RuntimeError(f'Unexpected network access in offline PnL run ({event}).')


def run(
        engine: str,
        root: Path,
        password: str,
        start: Timestamp,
        end: Timestamp,
        method: str | None,
) -> None:
    result = Result()
    messages = MessagesAggregator()
    prices_path = root.parent / 'prices.json'
    prices = FrozenPrices(prices_path)
    original_version = None
    if engine == 'history':
        with open_user(root / 'user' / USERDB_NAME, password) as user, user.read_ctx() as cursor:
            original_version = int(cursor.execute(
                "SELECT value FROM settings WHERE name='version'",
            ).fetchone()[0])
    with ExitStack() as stack:
        globaldb = GlobalDBHandler(
            data_dir=root,
            perform_assets_updates=False,
            sql_vm_instructions_cb=DEFAULT_SQL_VM_INSTRUCTIONS_CB,
            msg_aggregator=messages,
        )
        stack.callback(globaldb.conn.close)
        if globaldb.used_backup:
            raise ValueError('The global database could not be opened without a fallback.')
        db = DBHandler(
            user_data_dir=root / 'user',
            password=password,
            msg_aggregator=messages,
            sql_vm_instructions_cb=DEFAULT_SQL_VM_INSTRUCTIONS_CB,
            initial_settings=None,
            resume_from_backup=False,
        )
        stack.callback(db.logout)
        with db.conn.read_ctx() as cursor:
            CachedSettings().initialize(db.get_settings(cursor))
        if method is not None:
            with db.user_write() as cursor:
                db.set_settings(cursor, ModifiableDBSettings(
                    cost_basis_method=CostBasisMethod.deserialize(method),
                ))
        record_inputs(db, start, end, result)
        if original_version is not None and original_version != result.inputs['user_version']:
            # Migrations can create and renumber events. Save their encrypted source rows
            # before balance processing splits withdrawals or generates profit events.
            db.conn.vacuum_into(root.parent / REVIEW_DB_NAME)

        # The cache-only special asset lookup needs the EUR collection normally
        # populated by the online Inquirer at application startup.
        with globaldb.conn.read_ctx() as cursor:
            Inquirer.eur_pegged_assets = {row[0] for row in cursor.execute(
                'SELECT asset FROM multiasset_mappings WHERE collection_id=240',
            )}
        with patch.object(PriceHistorian, '__new__', lambda _cls: prices):
            if engine == 'legacy':
                from tools.pnl_diff.legacy import run_legacy

                run_legacy(db, start, end, result, prices)
            else:
                run_history(db, start, end, result, replay=engine == 'checkpoint')

    held, dropped = messages.consume_held()
    result.details['messages'] = [
        message['data']['value'] for message in held if message['type'] == 'user_message'
    ]
    result.gap('processing_messages', len(result.details['messages']))
    result.details['dropped_notifications'] = dropped
    result.details['price_requests'] = len(prices.requested)
    result.details['price_misses'] = sorted(key for key in prices.misses if key[2] <= end)
    result.gap('price_misses', len(result.details['price_misses']))
    if engine != 'checkpoint':
        prices.save(prices_path)
    result.save(root.parent / f'{engine}.json')


if __name__ == '__main__':
    add_logging_level('TRACE', TRACE)
    logging.disable(logging.CRITICAL)
    sys.addaudithook(_offline)
    params = json.load(sys.stdin)
    run(root=Path(params.pop('root')), **params)
