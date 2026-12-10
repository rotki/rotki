import json
import logging
from typing import TYPE_CHECKING

from rotkehlchen.db.settings import (
    CachedSettings,
    ModifiableDBSettings,
    _deserialize_evm_indexers_order,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter, enter_exit_debug_log
from rotkehlchen.utils.progress import perform_userdb_migration_steps, progress_step

if TYPE_CHECKING:
    from rotkehlchen.data_migrations.progress import MigrationProgressHandler
    from rotkehlchen.rotkehlchen import Rotkehlchen

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


@enter_exit_debug_log()
def data_migration_31(rotki: Rotkehlchen, progress_handler: MigrationProgressHandler) -> None:
    """Introduced at v1.44.4.

    Hyperscan (Blockscout) stopped serving the Hyperliquid API, leaving Etherscan as the only
    supported Hyperliquid indexer. Users who never customized the order pick that up from the
    defaults, but an explicitly saved hyperliquid order containing blockscout would keep trying
    the dead endpoint. Replace any saved hyperliquid order that includes blockscout with
    etherscan.
    """
    @progress_step(description='Setting Etherscan as the Hyperliquid indexer')
    def _set_hyperliquid_indexer_to_etherscan(rotki: Rotkehlchen) -> None:
        updated_value: str | None = None
        with rotki.data.db.user_write() as write_cursor:
            if (result := write_cursor.execute(
                "SELECT value FROM settings WHERE name='evm_indexers_order'",
            ).fetchone()) is None:
                return  # never customized, the new default applies

            try:
                orders = json.loads(result[0])
            except json.JSONDecodeError as e:
                log.error(
                    'During migration 31 found a non-json evm_indexers_order entry. %s',
                    e,
                )
                return

            if (
                not isinstance(orders, dict) or
                not isinstance(hyperliquid_order := orders.get('hyperliquid'), list) or
                'blockscout' not in hyperliquid_order
            ):
                return

            orders['hyperliquid'] = ['etherscan']
            updated_value = json.dumps(orders)
            write_cursor.execute(
                "UPDATE settings SET value=? WHERE name='evm_indexers_order'",
                (updated_value,),
            )

        if updated_value is not None:
            CachedSettings().update_entries(ModifiableDBSettings(
                evm_indexers_order=_deserialize_evm_indexers_order(updated_value),
            ))

    perform_userdb_migration_steps(rotki, progress_handler, should_vacuum=False)
