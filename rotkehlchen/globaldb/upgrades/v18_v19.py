import logging
from typing import TYPE_CHECKING

from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.globaldb.schema import DB_CREATE_HISTORICAL_PRICE_MISSES, DB_CREATE_NFT_METADATA
from rotkehlchen.locations.legacy_chars import V53_CHAR_TO_NAME
from rotkehlchen.logging import RotkehlchenLogsAdapter, enter_exit_debug_log
from rotkehlchen.utils.progress import perform_globaldb_upgrade_steps, progress_step

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBConnection, DBCursor
    from rotkehlchen.db.upgrade_manager import DBUpgradeProgressHandler

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


@enter_exit_debug_log(name='globaldb v18->v19 upgrade')
def migrate_to_v19(
        connection: DBConnection,
        progress_handler: DBUpgradeProgressHandler,
) -> None:
    """Add Birdeye and ECB as historical price sources, indexes for asset lookups, historical price
    misses caching table, table for the metadata of NFTs, and key exchange asset mappings and
    binance pairs by connector identifier instead of a location character. Mark unwrapped
    Origin tokens as rebasing.

    This upgrade takes place in v1.45
    """

    @progress_step('Adding Birdeye and ECB to price_history_source_types')
    def _add_price_sources(write_cursor: DBCursor) -> None:
        write_cursor.executemany(
            'INSERT OR IGNORE INTO price_history_source_types(type, seq) VALUES (?, ?)',
            [('L', 12), ('M', 13)],
        )

    @progress_step('Adding the ERC1155 token kind')
    def _add_erc1155_token_kind(write_cursor: DBCursor) -> None:
        write_cursor.execute(
            'INSERT OR IGNORE INTO token_kinds(token_kind, seq) VALUES (?, ?)',
            ('F', 6),
        )

    @progress_step('Adding historical_price_misses table')
    def _add_historical_price_misses_table(write_cursor: DBCursor) -> None:
        write_cursor.execute(DB_CREATE_HISTORICAL_PRICE_MISSES)

    @progress_step('Adding nft_metadata table')
    def _add_nft_metadata_table(write_cursor: DBCursor) -> None:
        write_cursor.execute(DB_CREATE_NFT_METADATA)

    @progress_step('Adding indexes for asset lookups')
    def _add_asset_lookup_indexes(write_cursor: DBCursor) -> None:
        """Add indexes for token identity, protocol, symbol and collection lookups.

        The two NOCASE indexes match the collation the joins against assets(identifier)
        inherit, which the existing BINARY indexes cannot serve.
        """
        for query in (
            'CREATE INDEX IF NOT EXISTS idx_evm_tokens_address_chain ON evm_tokens (address, chain);',  # noqa: E501
            'CREATE INDEX IF NOT EXISTS idx_evm_tokens_chain_protocol ON evm_tokens (chain, protocol);',  # noqa: E501
            'CREATE INDEX IF NOT EXISTS idx_common_asset_details_symbol_nocase ON common_asset_details (symbol COLLATE NOCASE);',  # noqa: E501
            'CREATE INDEX IF NOT EXISTS idx_multiasset_mappings_asset_nocase ON multiasset_mappings (asset COLLATE NOCASE);',  # noqa: E501
        ):
            write_cursor.execute(query)

    @progress_step('Storing exchange locations as text identifiers')
    def _convert_location_characters(write_cursor: DBCursor) -> None:
        write_cursor.execute(
            'CREATE TEMP TABLE location_char_mapping (old TEXT PRIMARY KEY, new TEXT NOT NULL)',
        )
        write_cursor.executemany(
            'INSERT INTO location_char_mapping(old, new) VALUES (?, ?)',
            list(V53_CHAR_TO_NAME.items()),
        )
        for table in ('location_asset_mappings', 'binance_pairs'):
            if (unknown := write_cursor.execute(
                f'DELETE FROM {table} WHERE location IS NOT NULL AND location NOT IN '
                '(SELECT old FROM location_char_mapping)',
            ).rowcount) != 0:
                log.warning('Removed %s %s rows with an unknown location', unknown, table)
            write_cursor.execute(
                f'UPDATE {table} SET location=(SELECT new FROM location_char_mapping '
                f'WHERE old={table}.location) WHERE location IS NOT NULL',
            )
        write_cursor.execute('DROP TABLE location_char_mapping')

    @progress_step('Keying asset mappings and binance pairs by connector')
    def _rename_to_connectors(write_cursor: DBCursor) -> None:
        """The rows describe the symbol namespace of a connector, not where an event
        happened. The converted names are already the connector identifiers."""
        write_cursor.execute('DROP INDEX IF EXISTS idx_location_mappings_identifier')
        write_cursor.execute('ALTER TABLE location_asset_mappings RENAME TO connector_asset_mappings')  # noqa: E501
        write_cursor.execute('ALTER TABLE connector_asset_mappings RENAME COLUMN location TO connector')  # noqa: E501
        write_cursor.execute('CREATE INDEX IF NOT EXISTS idx_connector_mappings_identifier ON connector_asset_mappings (local_id)')  # noqa: E501
        write_cursor.execute('ALTER TABLE binance_pairs RENAME COLUMN location TO connector')

    @progress_step('Mark unwrapped Origin tokens as rebasing')
    def _mark_origin_tokens(write_cursor: DBCursor) -> None:
        # Match the contracts, since other assets share the OS ticker.
        write_cursor.execute(
            'INSERT OR IGNORE INTO asset_flags(identifier, flag) '
            'SELECT identifier, ? FROM evm_tokens WHERE identifier IN (?, ?, ?, ?)',
            (
                AssetFlag.REBASING,
                'eip155:1/erc20:0x2A8e1E676Ec238d8A992307B495b45B3fEAa5e86',  # OUSD
                'eip155:1/erc20:0x856c4Efb76C1D1AE02e20CEB03A2A6a08b0b8dC3',  # OETH
                'eip155:8453/erc20:0xDBFeFD2e8460a6Ee4955A68582F85708BAEA60A3',  # superOETHb
                'eip155:146/erc20:0xb1e25689D55734FD3ffFc939c4C3Eb52DFf8A794',  # OS
            ),
        )

    perform_globaldb_upgrade_steps(
        connection=connection,
        progress_handler=progress_handler,
        should_vacuum=False,
    )
