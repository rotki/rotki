from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.types import EvmIndexer, SerializableChainIndexerOrder
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.logging import enter_exit_debug_log
from rotkehlchen.types import ChainID
from rotkehlchen.utils.progress import perform_userdb_migration_steps, progress_step

if TYPE_CHECKING:
    from rotkehlchen.data_migrations.progress import MigrationProgressHandler
    from rotkehlchen.rotkehlchen import Rotkehlchen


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
        with rotki.data.db.user_write() as write_cursor:
            orders = rotki.data.db.get_settings(write_cursor).evm_indexers_order.order
            if EvmIndexer.BLOCKSCOUT not in orders.get(ChainID.HYPERLIQUID, ()):
                return

            rotki.data.db.set_settings(write_cursor, ModifiableDBSettings(
                evm_indexers_order=SerializableChainIndexerOrder(
                    {**orders, ChainID.HYPERLIQUID: (EvmIndexer.ETHERSCAN,)},
                ),
            ))

    perform_userdb_migration_steps(rotki, progress_handler, should_vacuum=False)
