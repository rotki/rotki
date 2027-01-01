import json
import logging
import re
import uuid
from dataclasses import replace
from decimal import DecimalException
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Final

from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.errors.misc import DBUpgradeError
from rotkehlchen.exchanges.margin import margin_events
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.locations.constants import LOCATION_BITMEX, LOCATION_HYPERLIQUID
from rotkehlchen.locations.legacy_chars import (
    V53_LEGACY_LOCATION_CHARS,
    V53_LOCATION_CHAR_TO_IDENTIFIER,
)
from rotkehlchen.locations.types import LocationTreeError
from rotkehlchen.logging import RotkehlchenLogsAdapter, enter_exit_debug_log
from rotkehlchen.types import EVM_CHAINS_WITH_TRANSACTIONS
from rotkehlchen.utils.misc import satoshis_to_btc, ts_now, ts_now_in_ms
from rotkehlchen.utils.progress import perform_userdb_upgrade_steps, progress_step

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.upgrade_manager import DBUpgradeProgressHandler

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

_HYPERLIQUID_ARB_USDC: Final = 'eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'
_HYPERLIQUID_PERP_NOTES_PREFIX: Final = 'Hyperliquid perp trade - '

_OBSOLETE_ADJUSTMENT_CONFLICTS: Final = tuple(
    {
        'event_type': 'adjustment',
        'event_subtype': subtype,
        'counterparty': None,
        'taxable': True,
        'count_entire_amount_spend': True,
        'count_cost_basis_pnl': True,
        'accounting_treatment': None,
    }
    for subtype in ('receive', 'spend')
)


# v54 definitions of every table whose location column moves from the one-character encoding to
# a text identifier, with the name of that column. `{table}` is the name to create the table as.
# Every column but credential locations references the location tree. Derived tables may lose
# rows with an unknown location, all other tables fail the upgrade instead.
_V54_LOCATION_TABLES: Final = (
    ('history_events', 'location', False, """
CREATE TABLE {table} (
    identifier INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    entry_type INTEGER NOT NULL,
    group_identifier TEXT NOT NULL,
    sequence_index INTEGER NOT NULL,
    timestamp INTEGER NOT NULL,
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    notes TEXT,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    extra_data TEXT,
    ignored INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(asset) REFERENCES assets(identifier) ON UPDATE CASCADE,
    UNIQUE(group_identifier, sequence_index)
);"""),
    ('history_events_backup', 'location', False, """
CREATE TABLE {table} (
    identifier INTEGER NOT NULL PRIMARY KEY,
    entry_type INTEGER NOT NULL,
    group_identifier TEXT NOT NULL,
    sequence_index INTEGER NOT NULL,
    timestamp INTEGER NOT NULL,
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    notes TEXT,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    extra_data TEXT,
    ignored INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(asset) REFERENCES assets(identifier) ON UPDATE CASCADE,
    UNIQUE(group_identifier, sequence_index)
);"""),
    ('timed_location_data', 'location', False, """
CREATE TABLE {table} (
    timestamp INTEGER,
    location TEXT NOT NULL REFERENCES locations(identifier),
    usd_value TEXT,
    PRIMARY KEY (timestamp, location)
);"""),
    ('manually_tracked_balances', 'location', False, """
CREATE TABLE {table} (
    id INTEGER PRIMARY KEY,
    asset TEXT NOT NULL,
    label TEXT NOT NULL UNIQUE,
    amount TEXT,
    location TEXT NOT NULL REFERENCES locations(identifier),
    category CHAR(1) NOT NULL DEFAULT('A') REFERENCES balance_category(category),
    FOREIGN KEY(asset) REFERENCES assets(identifier) ON UPDATE CASCADE
);"""),
    ('margin_positions', 'location', False, """
CREATE TABLE {table} (
    id TEXT PRIMARY KEY,
    location TEXT NOT NULL REFERENCES locations(identifier),
    open_time INTEGER,
    close_time INTEGER,
    profit_loss TEXT,
    pl_currency TEXT NOT NULL,
    fee TEXT,
    fee_currency TEXT,
    link TEXT,
    notes TEXT,
    FOREIGN KEY(pl_currency) REFERENCES assets(identifier) ON UPDATE CASCADE,
    FOREIGN KEY(fee_currency) REFERENCES assets(identifier) ON UPDATE CASCADE
);"""),
    ('skipped_external_events', 'location', False, """
CREATE TABLE {table} (
    identifier INTEGER NOT NULL PRIMARY KEY,
    data TEXT NOT NULL,
    location TEXT NOT NULL REFERENCES locations(identifier),
    extra_data TEXT,
    UNIQUE(data, location)
);"""),
    ('bitcoin_transactions', 'location', False, """
CREATE TABLE {table} (
    identifier INTEGER NOT NULL PRIMARY KEY,
    location TEXT NOT NULL REFERENCES locations(identifier),
    tx_id TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    block_height INTEGER NOT NULL,
    fee INTEGER NOT NULL,
    vin_count INTEGER,
    vout_count INTEGER,
    UNIQUE(location, tx_id)
);"""),
    ('event_metrics', 'location', True, """
CREATE TABLE {table} (
    id INTEGER NOT NULL PRIMARY KEY,
    event_identifier INTEGER NOT NULL REFERENCES history_events(identifier) ON DELETE CASCADE,
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT,
    protocol TEXT,
    metric_key TEXT NOT NULL,
    metric_value TEXT NOT NULL,
    asset TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    sequence_index INTEGER NOT NULL,
    sort_key INTEGER NOT NULL,
    UNIQUE(event_identifier, location_label, protocol, metric_key, asset)
);"""),
    ('bucket_processing_stops', 'location', True, """
CREATE TABLE {table} (
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT '',
    asset TEXT NOT NULL,
    event_identifier INTEGER NOT NULL,
    event_timestamp INTEGER NOT NULL,
    derived_balance_before_event TEXT NOT NULL,
    negative_amount TEXT NOT NULL,
    issue_kind TEXT NOT NULL DEFAULT 'negative_balance',
    PRIMARY KEY (location, location_label, protocol, asset)
) WITHOUT ROWID;"""),
    ('bucket_balance_checks', 'location', True, """
CREATE TABLE {table} (
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT NOT NULL,
    asset TEXT NOT NULL,
    derived_balance TEXT NOT NULL,
    observed_balance TEXT NOT NULL,
    latest_event_identifier INTEGER,
    observed_at INTEGER NOT NULL,
    compared_at INTEGER NOT NULL,
    observation_id INTEGER,
    adjustment_amount TEXT,
    adjustment_reason TEXT,
    PRIMARY KEY (location, location_label, asset)
) WITHOUT ROWID;"""),
    ('user_credentials', 'location', False, """
CREATE TABLE {table} (
    name TEXT NOT NULL,
    location TEXT NOT NULL,
    api_key TEXT,
    api_secret TEXT,
    passphrase TEXT,
    PRIMARY KEY (name, location)
);"""),
    ('user_credentials_mappings', 'credential_location', False, """
CREATE TABLE {table} (
    credential_name TEXT NOT NULL,
    credential_location TEXT NOT NULL,
    setting_name TEXT NOT NULL,
    setting_value TEXT NOT NULL,
    FOREIGN KEY(credential_name, credential_location) REFERENCES user_credentials(name, location) ON DELETE CASCADE ON UPDATE CASCADE,
    PRIMARY KEY (credential_name, credential_location, setting_name)
);"""),  # noqa: E501
)


def _add_location_tree(write_cursor: DBCursor) -> None:
    """Create and seed the location tree, add the legacy protocol-labelled locations that
    user data still references and fill the temporary old-to-new mapping table."""
    write_cursor.execute("""
    CREATE TABLE locations (
        identifier TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        parent_identifier TEXT REFERENCES locations(identifier),
        is_builtin INTEGER NOT NULL CHECK(is_builtin IN (0, 1)),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
        icon TEXT,
        image TEXT,
        CHECK(identifier != ''),
        CHECK(name != ''),
        CHECK(parent_identifier IS NULL OR parent_identifier != identifier)
    );""")
    write_cursor.execute(
        'CREATE INDEX idx_locations_parent ON locations(parent_identifier);',
    )
    write_cursor.execute(
        'CREATE UNIQUE INDEX unique_locations_sibling_name '
        'ON locations(parent_identifier, name COLLATE NOCASE);',
    )
    write_cursor.execute("""
    CREATE TABLE location_aliases (
        alias TEXT NOT NULL COLLATE NOCASE PRIMARY KEY,
        location_identifier TEXT NOT NULL REFERENCES locations(identifier) ON DELETE CASCADE,
        CHECK(alias != '')
    );""")
    DBLocations.seed_builtin_locations(write_cursor)

    # the old location table lists every enum member, so only real references count as usage
    legacy_placeholders = ','.join('?' * len(V53_LEGACY_LOCATION_CHARS))
    referenced_legacy: set[str] = set()
    for table, column, _, _ in _V54_LOCATION_TABLES:
        referenced_legacy.update(row[0] for row in write_cursor.execute(
            f'SELECT DISTINCT {column} FROM {table} WHERE {column} IN ({legacy_placeholders})',
            tuple(V53_LEGACY_LOCATION_CHARS),
        ))

    mapping = dict(V53_LOCATION_CHAR_TO_IDENTIFIER)
    for char in sorted(referenced_legacy):
        mapping[char] = DBLocations.add_legacy_location(write_cursor, char)

    write_cursor.execute(
        'CREATE TEMP TABLE location_char_mapping (old TEXT PRIMARY KEY, new TEXT NOT NULL)',
    )
    write_cursor.executemany(
        'INSERT INTO location_char_mapping(old, new) VALUES (?, ?)', list(mapping.items()),
    )


def _rebuild_location_table(
        write_cursor: DBCursor,
        table: str,
        column: str,
        derived: bool,
        create_sql: str,
) -> None:
    """Recreate a table with a text location column, mapping every old character through
    location_char_mapping. Foreign keys must be off so that dropping the old table does not
    cascade into its children. Indexes are recreated as they were.

    May raise DBUpgradeError if a non-derived table holds an unknown location.
    """
    columns = [row[1] for row in write_cursor.execute(f'PRAGMA table_info({table})')]
    indexes = [row[0] for row in write_cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
        (table,),
    )]
    old_count = write_cursor.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    unmapped = write_cursor.execute(
        f'SELECT COUNT(*) FROM {table} WHERE {column} NOT IN '
        '(SELECT old FROM location_char_mapping)',
    ).fetchone()[0]
    if unmapped != 0:
        if not derived:
            raise DBUpgradeError(f'{unmapped} rows of {table} have an unknown location')
        log.warning('Dropping %s rows of %s with an unknown location', unmapped, table)

    write_cursor.execute(create_sql.format(table=f'{table}_new'))
    write_cursor.execute(
        f'INSERT INTO {table}_new({", ".join(columns)}) SELECT '
        f'{", ".join("M.new" if x == column else f"T.{x}" for x in columns)} '
        f'FROM {table} T JOIN location_char_mapping M ON T.{column}=M.old',
    )
    if (new_count := write_cursor.execute(f'SELECT COUNT(*) FROM {table}_new').fetchone()[0]) != old_count - unmapped:  # noqa: E501
        raise DBUpgradeError(f'{table} has {new_count} rows after the upgrade instead of {old_count - unmapped}')  # noqa: E501
    write_cursor.execute(f'DROP TABLE {table}')
    write_cursor.execute(f'ALTER TABLE {table}_new RENAME TO {table}')
    for index_sql in indexes:
        write_cursor.execute(index_sql)


# Tails, after `{location}_{name}_`, of the v53 key_value_cache keys of each connector. They are
# per connector, since a connection named `main_last_cryptotx` would otherwise claim the
# `bitstamp_main_last_cryptotx_offset` key of `main` through a generic tail. Each placeholder is
# one underscore-free segment, so that the keys of `main` are not confused with `main_backup`.
_V53_BINANCE_CACHE_TAILS: Final = ('[^_]+', '[^_]+_last_query_ts')  # pair progress
_V53_ACCOUNT_CACHE_TAILS: Final = ('[^_]+_last_query_ts', '[^_]+_last_query_id')  # per account cursors  # noqa: E501
_V53_BANK_CACHE_TAILS: Final = ('bank_session', '[^_]+_last_query_ts')  # session and per account cursors  # noqa: E501
_V53_CONNECTOR_CACHE_TAILS: Final = {
    'bitstamp': ('last_cryptotx_offset',),
    'binance': _V53_BINANCE_CACHE_TAILS,
    'binanceus': _V53_BINANCE_CACHE_TAILS,
    'qonto': _V53_BANK_CACHE_TAILS,
    'fints': _V53_BANK_CACHE_TAILS,
}
_V53_CONNECTION_RANGE_KINDS: Final = ('history_events', 'history_events_futures', 'margins', 'lending_history')  # noqa: E501
_V53_BANK_CONNECTORS: Final = ('qonto', 'fints')
_NFT_MEDIA_DOMAIN_RE: Final = re.compile(r'(?=.{1,253}\Z)[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})+')


def _key_suppressed_binance_accounts_by_connection(
        write_cursor: DBCursor,
        identifiers: dict[tuple[str, str], str],
) -> None:
    """Replace the `{connector}:{name}` entries of suppress_binance_pairs_missing with connection
    identifiers, dropping those of connections that do not exist.

    v53 stored frontend_settings without validating it, so a value that does not parse is left
    as it is, since it must not abort the whole upgrade.
    """
    if (row := write_cursor.execute(
        "SELECT value FROM settings WHERE name='frontend_settings'",
    ).fetchone()) is None:
        return

    try:
        frontend_settings = json.loads(row[0])
    except (TypeError, json.JSONDecodeError) as e:
        log.warning('Leaving frontend settings that can not be parsed as they are: %s', e)
        return

    if isinstance(frontend_settings, dict) and isinstance(suppressed := frontend_settings.get('suppress_binance_pairs_missing'), list):  # noqa: E501
        frontend_settings['suppress_binance_pairs_missing'] = sorted(
            identifiers[connector, name] for entry in suppressed
            if isinstance(entry, str) and len(parts := entry.split(':', 1)) == 2
            and ((connector := parts[0]), (name := parts[1])) in identifiers
        )
        write_cursor.execute(
            "UPDATE settings SET value=? WHERE name='frontend_settings'",
            (json.dumps(frontend_settings),),
        )


def _move_credentials_to_connections(write_cursor: DBCursor) -> None:
    """Give every exchange and bank credential a stable connection identifier, and key its
    settings, query ranges, caches and non-syncing entry by that identifier instead of by
    location and name. Premium credentials stay in user_credentials.

    Bank connectors put their data at the shared Banks location.
    """
    write_cursor.execute("""
CREATE TABLE IF NOT EXISTS integration_connections (
    identifier TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    connector_identifier TEXT NOT NULL,
    location_identifier TEXT NOT NULL REFERENCES locations(identifier),
    api_key TEXT,
    api_secret TEXT,
    passphrase TEXT,
    UNIQUE(connector_identifier, name)
);""")
    write_cursor.execute("""
CREATE TABLE IF NOT EXISTS integration_connection_settings (
    connection_identifier TEXT NOT NULL REFERENCES integration_connections(identifier) ON DELETE CASCADE,
    setting_name TEXT NOT NULL,
    setting_value TEXT NOT NULL,
    PRIMARY KEY (connection_identifier, setting_name)
);""")  # noqa: E501
    locations = {row[0] for row in write_cursor.execute('SELECT identifier FROM locations')}
    credentials = write_cursor.execute(
        'SELECT name, location, api_key, api_secret, passphrase FROM user_credentials '
        "WHERE name != 'rotkehlchen'",
    ).fetchall()
    identifiers: dict[tuple[str, str], str] = {}
    # longer names first, so that a name that prefixes another one never claims its caches
    for name, connector, api_key, api_secret, passphrase in sorted(credentials, key=lambda x: -len(x[0])):  # noqa: E501
        location = 'banks' if connector in _V53_BANK_CONNECTORS else connector
        if location not in locations:
            log.warning('Dropping %s credentials %s of an unknown connector', connector, name)
            continue

        identifiers[connector, name] = (identifier := str(uuid.uuid4()))
        write_cursor.execute(
            'INSERT INTO integration_connections(identifier, name, connector_identifier, '
            'location_identifier, api_key, api_secret, passphrase) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (identifier, name, connector, location, api_key, api_secret, passphrase),
        )
        write_cursor.execute(
            'INSERT INTO integration_connection_settings(connection_identifier, setting_name, '
            'setting_value) SELECT ?, setting_name, setting_value FROM user_credentials_mappings '
            'WHERE credential_name=? AND credential_location=?',
            (identifier, name, connector),
        )
        write_cursor.executemany(
            'UPDATE OR REPLACE used_query_ranges SET name=? WHERE name=?',
            [(f'{identifier}_{kind}', f'{connector}_{kind}_{name}') for kind in _V53_CONNECTION_RANGE_KINDS],  # noqa: E501
        )
        cache_name = name.encode().hex() if connector in _V53_BANK_CONNECTORS else name
        old_prefix = f'{connector}_{cache_name}_'
        write_cursor.executemany(
            'UPDATE OR REPLACE key_value_cache SET name=? WHERE name=?',
            [
                (f'{identifier}_{key.removeprefix(old_prefix)}', key)
                for key, in write_cursor.execute(
                    'SELECT name FROM key_value_cache WHERE substr(name, 1, ?)=?',
                    (len(old_prefix), old_prefix),
                ).fetchall()
                if any(re.fullmatch(x, key.removeprefix(old_prefix)) for x in _V53_CONNECTOR_CACHE_TAILS.get(connector, _V53_ACCOUNT_CACHE_TAILS))  # noqa: E501
            ],
        )

    if (row := write_cursor.execute(
        "SELECT value FROM settings WHERE name='non_syncing_exchanges'",
    ).fetchone()) is not None:
        write_cursor.execute(
            "UPDATE settings SET value=? WHERE name='non_syncing_exchanges'",
            (json.dumps(sorted(
                identifiers[key] for entry in json.loads(row[0])
                if (key := (entry['location'], entry['name'])) in identifiers
            )),),
        )

    _key_suppressed_binance_accounts_by_connection(write_cursor, identifiers)
    write_cursor.execute("DELETE FROM user_credentials WHERE name != 'rotkehlchen'")
    write_cursor.execute('DROP TABLE user_credentials_mappings')
    if len(violations := write_cursor.execute('PRAGMA foreign_key_check(integration_connections)').fetchall()) != 0:  # noqa: E501
        raise DBUpgradeError(f'Connections with unknown locations: {violations}')


def _get_history_events_high_water_mark(write_cursor: DBCursor) -> int:
    """Return the highest history event identifier present across live events, backups,
    and data issues so AUTOINCREMENT on history_events never reuses a pre-upgrade ID."""
    row = write_cursor.execute(
        'SELECT MAX(identifier) FROM ('
        'SELECT MAX(identifier) AS identifier FROM history_events '
        'UNION ALL '
        'SELECT MAX(identifier) AS identifier FROM history_events_backup '
        'UNION ALL '
        'SELECT MAX(event_identifier) AS identifier FROM data_issues'
        ')',
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def _ensure_sqlite_sequence_at_least(
        write_cursor: DBCursor,
        table: str,
        min_seq: int,
) -> None:
    """Ensure sqlite_sequence for an AUTOINCREMENT table is at least min_seq
    without lowering it."""
    if min_seq <= 0:
        return
    row = write_cursor.execute(
        'SELECT seq FROM sqlite_sequence WHERE name=?',
        (table,),
    ).fetchone()
    if row is None:
        write_cursor.execute(
            'INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)',
            (table, min_seq),
        )
    elif (row[0] or 0) < min_seq:
        write_cursor.execute(
            'UPDATE sqlite_sequence SET seq=? WHERE name=?',
            (min_seq, table),
        )


def _recreate_data_issues_table(write_cursor: DBCursor) -> None:
    """Drop and recreate the unreleased data_issues table with the v54 schema and indexes."""
    write_cursor.execute('DROP TABLE IF EXISTS data_issues')
    write_cursor.execute("""
CREATE TABLE data_issues (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT '',
    asset TEXT NOT NULL DEFAULT '',
    event_identifier INTEGER REFERENCES history_events(identifier) ON DELETE CASCADE,
    ts_start INTEGER NOT NULL,
    ts_end INTEGER NOT NULL,
    severity TEXT NOT NULL,
    state TEXT NOT NULL,
    auto_remediation_attempts_json TEXT NOT NULL DEFAULT '[]',
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    resolved_at INTEGER,
    other_cost_basis_decision TEXT
);""")
    for index_sql in (
        'CREATE INDEX IF NOT EXISTS idx_data_issues_state ON data_issues(state)',
        'CREATE INDEX IF NOT EXISTS idx_data_issues_kind_state ON data_issues(kind, state)',
        'CREATE INDEX IF NOT EXISTS idx_data_issues_location_label_asset ON data_issues(location, location_label, asset)',  # noqa: E501
        'CREATE INDEX IF NOT EXISTS idx_data_issues_event_identifier ON data_issues(event_identifier)',  # noqa: E501
        'CREATE UNIQUE INDEX IF NOT EXISTS unique_data_issues_event_scope ON data_issues(kind, location, location_label, protocol, asset, event_identifier) WHERE event_identifier IS NOT NULL',  # noqa: E501
        'CREATE UNIQUE INDEX IF NOT EXISTS unique_data_issues_bucket_scope ON data_issues(kind, location, location_label, protocol, asset) WHERE event_identifier IS NULL',  # noqa: E501
    ):
        write_cursor.execute(index_sql)


def _approx_equal_usd(a: FVal, b: FVal) -> bool:
    """Match the snapshot editor's approxEqualUsd, including its one-cent floor."""
    if not (a.num.is_finite() and b.num.is_finite()):
        return False

    return abs(a - b) <= max(FVal('0.01'), max(abs(a), abs(b)) * FVal('1e-8'))


def _snapshot_total_with_nfts(
        cursor: DBCursor,
        timestamp: int,
        locations: dict[str, str],
) -> FVal | None:
    """Only restore a missing NFT amount when the other locations confirm the full total."""
    if 'H' not in locations or len(locations) == 1:
        return None

    stored = FVal(locations['H'])
    locations_sum = sum((FVal(v) for key, v in locations.items() if key != 'H'), ZERO)
    if stored == locations_sum:  # no discrepancy, or the locations also exclude NFTs
        return None

    full = nfts = ZERO
    for category, is_nft, usd_value in cursor.execute(
        "SELECT category, currency GLOB '_nft_*', usd_value FROM timed_balances WHERE timestamp=?",
        (timestamp,),
    ):
        value = FVal(usd_value) if category == 'A' else -FVal(usd_value)
        full += value
        if is_nft:
            nfts += value

    if (
        not _approx_equal_usd(stored, full) and
        _approx_equal_usd(stored, full - nfts) and
        _approx_equal_usd(locations_sum, full)
    ):
        return full
    return None


def _convert_margin_positions(db: DBHandler, write_cursor: DBCursor) -> None:
    """Keep the original rows for recovery. Only history events feed accounting."""
    history = DBHistoryEvents(db)
    # Standalone positions predate account labels. Never guess between accounts.
    labels = dict(write_cursor.execute(
        'SELECT location_identifier, MIN(name) FROM integration_connections '
        'GROUP BY location_identifier HAVING COUNT(*)=1',
    ))
    for position in db.get_margin_positions(write_cursor):
        imported = (
            position.location == LOCATION_BITMEX and
            position.link == 'Imported from BitMEX CSV file. Transact Type: RealisedPNL'
        )
        # The old importer converted PnL to BTC but left the CSV fee in satoshis.
        for event in margin_events(
            position=(
                replace(position, fee=satoshis_to_btc(position.fee))
                if imported else position
            ),
            location_label=None if imported else labels.get(position.location),
        ):
            history.add_history_event(
                write_cursor=write_cursor,
                event=event,
                mapping_values={
                    HISTORY_MAPPING_KEY_STATE: HistoryMappingState.IMPORTED_FROM_CSV,
                } if imported else None,
            )


def replace_uniswap_oracles(write_cursor: DBCursor) -> None:
    """Keep the first position of either legacy oracle in each configured order."""
    rows = write_cursor.execute(
        "SELECT name, value FROM settings WHERE name IN "
        "('current_price_oracles', 'historical_price_oracles') AND value LIKE '%uniswapv%'",
    ).fetchall()
    for setting_name, value in rows:
        try:
            oracles = json.loads(value)
        except (TypeError, json.JSONDecodeError) as e:
            log.warning('Leaving %s that cannot be parsed as it is: %s', setting_name, e)
            continue

        if not isinstance(oracles, list) or not all(isinstance(x, str) for x in oracles):
            continue
        if not any(oracle in ('uniswapv2', 'uniswapv3') for oracle in oracles):
            continue

        new_oracles = list(dict.fromkeys(
            'onchain' if oracle in ('uniswapv2', 'uniswapv3') else oracle
            for oracle in oracles
        ))
        write_cursor.execute(
            'UPDATE settings SET value=? WHERE name=?',
            (json.dumps(new_oracles), setting_name),
        )


@enter_exit_debug_log(name='UserDB v53->v54 upgrade')
def upgrade_v53_to_v54(db: DBHandler, progress_handler: DBUpgradeProgressHandler) -> None:
    """Upgrades the DB from v53 to v54. This happened in 1.45."""
    history_events_hwm = 0
    # Deleting an event cascades to its rule link. Changing its type in place leaves
    # a rule that no longer matches the event when the user edits it.
    with db.conn.read_ctx() as cursor:
        groups_with_rules = {row[0] for row in cursor.execute(
            'SELECT H.group_identifier FROM accounting_rule_events R '
            'JOIN history_events H ON H.identifier=R.event_id',
        )}

    @progress_step(description='Store claimable withdrawal balances.')
    def _add_awaiting_claim_balance(write_cursor: DBCursor) -> None:
        write_cursor.execute(
            'ALTER TABLE blockchain_balances_cache '
            "ADD COLUMN awaiting_claim TEXT NOT NULL DEFAULT '0'",
        )
        write_cursor.execute(
            'ALTER TABLE blockchain_balances_cache '
            "ADD COLUMN claims TEXT NOT NULL DEFAULT '[]'",
        )

    @progress_step(description='Add capability statuses to RPC nodes.')
    def _add_rpc_node_capabilities(write_cursor: DBCursor) -> None:
        write_cursor.execute(
            'ALTER TABLE rpc_nodes ADD COLUMN is_archive INTEGER CHECK (is_archive IN (0, 1))',
        )
        write_cursor.execute(
            'ALTER TABLE rpc_nodes ADD COLUMN is_pruned INTEGER CHECK (is_pruned IN (0, 1))',
        )

    @progress_step(description='Remove notes that rotki now generates from event data.')
    def _remove_generated_notes(write_cursor: DBCursor) -> None:
        """Notes of gas, approvals, deploys, transactions to self, plain transfers, ETH staking
        events and Solana fees are since this version generated at read time from the event's
        other columns. Null every stored note that equals the text rotki generated for it,
        matching the templates of the decoders of this version. Any other note, be it edited by
        the user, extended by a protocol decoder or written with a symbol the asset no longer
        has, stays stored.

        The asset symbols the decoders wrote into the notes are only in the global DB, so they
        are copied into a temporary table for the exact comparison.
        """
        write_cursor.execute(  # staking event notes were never read back from the DB
            'UPDATE history_events SET notes=NULL WHERE entry_type IN (3, 4, 5)',  # withdrawal, block, deposit  # noqa: E501
        )
        user_assets = {row[0] for row in write_cursor.execute('SELECT identifier FROM assets')}
        with GlobalDBHandler().conn.read_ctx() as global_cursor:
            symbols = [
                (identifier, symbol) for identifier, symbol in global_cursor.execute(
                    'SELECT A.identifier, COALESCE(C.symbol, A.name) FROM assets AS A '
                    'LEFT JOIN common_asset_details AS C ON A.identifier=C.identifier',
                ) if identifier in user_assets and symbol is not None
            ]
        write_cursor.execute('CREATE TEMP TABLE asset_symbols(identifier TEXT PRIMARY KEY COLLATE NOCASE, symbol TEXT NOT NULL)')  # noqa: E501
        write_cursor.executemany('INSERT OR IGNORE INTO asset_symbols VALUES (?, ?)', symbols)
        evm_basics = (
            'FROM history_events H JOIN chain_events_info C ON C.identifier=H.identifier '
            'JOIN asset_symbols S ON S.identifier=H.asset WHERE H.entry_type=2 AND ('  # evm event
        )
        write_cursor.execute(
            'UPDATE history_events SET notes=NULL WHERE identifier IN (SELECT H.identifier '
            f'{evm_basics}'
            "(H.subtype='fee' AND C.counterparty='gas' AND ("
            "(H.type='spend' AND H.notes='Burn ' || H.amount || ' ' || S.symbol || ' for gas') OR "
            "(H.type='fail' AND H.notes='Burn ' || H.amount || ' ' || S.symbol || ' for gas of a failed transaction')"  # noqa: E501
            ')) OR '
            "(H.type='informational' AND H.subtype='approve' AND C.counterparty IS NULL AND ("
            "(H.amount='0' AND H.notes='Revoke ' || S.symbol || ' spending approval of ' || H.location_label || ' by ' || C.address) OR "  # noqa: E501
            "(H.amount!='0' AND H.notes='Set ' || S.symbol || ' spending approval of ' || H.location_label || ' by ' || C.address || ' to ' || H.amount)"  # noqa: E501
            ')) OR '
            "(H.type='deploy' AND H.notes='Deploy a new contract at ' || C.address) OR "
            "(H.type='transaction to self' AND H.subtype='none' AND ("
            "(H.amount='0' AND H.notes='No value transaction to self') OR "
            "(H.amount!='0' AND H.notes='Transaction to self of ' || H.amount || ' ' || S.symbol)"
            '))'
            '))',
        )
        # Plain transfers. The verb and preposition follow the type. Native asset transfers
        # name only the other side, token transfers both. The location codes and native asset
        # identifiers are those of the EVM chains with transactions at this version.
        verb = "CASE H.type WHEN 'spend' THEN 'Send' WHEN 'receive' THEN 'Receive' WHEN 'transfer' THEN 'Transfer' WHEN 'deposit' THEN 'Deposit' ELSE 'Withdraw' END"  # noqa: E501
        outgoing = "H.type IN ('spend', 'transfer', 'deposit')"
        other_side = 'COALESCE(C.counterparty, C.address)'
        amount_and_symbol = "H.amount || ' ' || S.symbol"
        native_asset = (
            "((H.location IN ('f', 'g', 'i', 'j', 'n', 'o', char(127)) AND H.asset='ETH') OR "  # ethereum, optimism, arbitrum, base, scroll, zksync lite, robinhood  # noqa: E501
            "(H.location='h' AND H.asset='eip155:137/erc20:0x0000000000000000000000000000000000001010') OR "  # polygon  # noqa: E501
            "(H.location='k' AND H.asset='XDAI') OR (H.location='v' AND H.asset='BNB') OR "  # gnosis, bsc  # noqa: E501
            "(H.location='y' AND H.asset='HYPE') OR (H.location='z' AND H.asset='MON') OR "  # hyperliquid, monad  # noqa: E501
            "(H.location='~' AND H.asset='S'))"  # sonic
        )
        write_cursor.execute(
            'UPDATE history_events SET notes=NULL WHERE identifier IN (SELECT H.identifier '
            f'{evm_basics}'
            "((H.type IN ('spend', 'receive', 'transfer') AND H.subtype='none' AND C.counterparty IS NULL) OR "  # noqa: E501
            "(H.type='deposit' AND H.subtype='deposit asset' AND C.counterparty IS NOT NULL) OR "
            "(H.type='withdrawal' AND H.subtype='remove asset' AND C.counterparty IS NOT NULL)"
            ') AND ('
            f"({native_asset} AND H.notes={verb} || ' ' || {amount_and_symbol} || ' ' || CASE WHEN {outgoing} THEN 'to' ELSE 'from' END || ' ' || {other_side}) OR "  # noqa: E501
            f"(NOT {native_asset} AND H.asset NOT LIKE '%/erc721:%' AND ("
            f"({outgoing} AND H.notes={verb} || ' ' || {amount_and_symbol} || ' from ' || H.location_label || ' to ' || {other_side}) OR "  # noqa: E501
            f"(NOT {outgoing} AND H.notes={verb} || ' ' || {amount_and_symbol} || ' from ' || {other_side} || ' to ' || H.location_label)"  # noqa: E501
            '))'
            ')))',
        )
        write_cursor.execute(  # solana fees and plain transfers naming the other side
            'UPDATE history_events SET notes=NULL WHERE identifier IN (SELECT H.identifier '
            'FROM history_events H JOIN chain_events_info C ON C.identifier=H.identifier '
            'JOIN asset_symbols S ON S.identifier=H.asset WHERE H.entry_type=9 AND ('  # solana event  # noqa: E501
            "(H.type='spend' AND H.subtype='fee' AND C.counterparty='gas' AND H.notes='Spend ' || H.amount || ' SOL as transaction fee') OR "  # noqa: E501
            "(((H.type IN ('spend', 'receive', 'transfer') AND H.subtype='none' AND C.counterparty IS NULL) OR "  # noqa: E501
            "(H.type='deposit' AND H.subtype='deposit asset' AND C.counterparty IS NOT NULL) OR "
            "(H.type='withdrawal' AND H.subtype='remove asset' AND C.counterparty IS NOT NULL)"
            f") AND H.notes={verb} || ' ' || {amount_and_symbol} || ' ' || CASE WHEN {outgoing} THEN 'to' ELSE 'from' END || ' ' || {other_side})"  # noqa: E501
            '))',
        )
        write_cursor.execute('DROP TABLE asset_symbols')

    @progress_step(description='Add bucket processing stops and balance checks.')
    def _add_bucket_reconciliation_tables(write_cursor: DBCursor) -> None:
        """Buckets whose processing stopped on a negative balance are only known to the
        processor from now on. Also capture the pre-upgrade history_events high-water mark
        before any v54 event deletions or data_issues recreation, and mark balances and cost
        basis stale from 0 if any unreleased v53 data_issues rows will be dropped.
        """
        nonlocal history_events_hwm
        history_events_hwm = _get_history_events_high_water_mark(write_cursor)
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS bucket_processing_stops (
    location CHAR(1) NOT NULL,
    location_label TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT '',
    asset TEXT NOT NULL,
    event_identifier INTEGER NOT NULL,
    event_timestamp INTEGER NOT NULL,
    derived_balance_before_event TEXT NOT NULL,
    negative_amount TEXT NOT NULL,
    issue_kind TEXT NOT NULL DEFAULT 'negative_balance',
    PRIMARY KEY (location, location_label, protocol, asset)
) WITHOUT ROWID;
        """)
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS bucket_balance_checks (
    location CHAR(1) NOT NULL,
    location_label TEXT NOT NULL,
    asset TEXT NOT NULL,
    derived_balance TEXT NOT NULL,
    observed_balance TEXT NOT NULL,
    latest_event_identifier INTEGER,
    observed_at INTEGER NOT NULL,
    compared_at INTEGER NOT NULL,
    observation_id INTEGER,
    adjustment_amount TEXT,
    adjustment_reason TEXT,
    PRIMARY KEY (location, location_label, asset)
) WITHOUT ROWID;
        """)
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS event_interest_indices (
    event_identifier INTEGER PRIMARY KEY REFERENCES history_events(identifier) ON DELETE CASCADE,
    interest_index TEXT NOT NULL
);
        """)
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS wallet_balance_observations (
    blockchain TEXT NOT NULL,
    address TEXT NOT NULL,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    observation_id INTEGER NOT NULL,
    observation_index TEXT,
    PRIMARY KEY (blockchain, address, asset)
) WITHOUT ROWID;
        """)
        if write_cursor.execute('SELECT 1 FROM data_issues LIMIT 1').fetchone() is not None:
            now_ms = str(ts_now_in_ms())
            write_cursor.executemany(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                [
                    (DBCacheStatic.STALE_BALANCES_FROM_TS.value, '0'),
                    (DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value, now_ms),
                    (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value, '0'),
                    (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value, now_ms),
                ],
            )

    @progress_step(description='Mark Bitcoin and Bitcoin Cash mining rewards to be decoded again.')
    def _reset_bitcoin_coinbase_transactions(write_cursor: DBCursor) -> None:
        """Coinbase transactions are since this version decoded as mining rewards, which
        takes their zero-valued addressless coinbase input to recognize them. What was
        queried before is in one of three states:

        - Saved with that input, as blockchain.info returns it. Nothing is missing, so they
          only need to be decoded again.
        - Saved without any input, as the mempool-like explorers were deserialized before
          this version was released. Those return whole transactions and leave the input
          count unset, and any other transaction has at least one input, so a transaction
          saved like that can only be a coinbase one. The input is added here and they are
          decoded again.
        - Not saved at all, since the response of blockcypher for bitcoin and of haskoin for
          bitcoin cash failed to deserialize. Haskoin is the main bitcoin cash explorer and
          blockcypher is what bitcoin falls back to whenever blockchain.info fails, which
          leaves no trace of having happened. So the per-address last queried block of both
          chains is reset to zero and the next transaction query pulls the full history
          again. The checkpoint rows are updated rather than deleted: a missing row means
          the address was never queried and would be treated as newly tracked, which these
          already-queried addresses must not go through.

        Transactions with customized or matched events stay marked as decoded, same as
        when redecoding a chain.
        """
        write_cursor.execute(
            "UPDATE key_value_cache SET value='0' WHERE "
            "name LIKE 'last\\_btc\\_tx\\_block\\_%' ESCAPE '\\' OR "
            "name LIKE 'last\\_bch\\_tx\\_block\\_%' ESCAPE '\\'",
        )
        write_cursor.execute(
            'INSERT INTO bitcoin_tx_io(tx_id, direction, io_index, value, address, script) '
            'SELECT T.identifier, 1, 0, 0, NULL, NULL FROM bitcoin_transactions T '
            'WHERE T.vin_count IS NULL AND NOT EXISTS('
            'SELECT 1 FROM bitcoin_tx_io WHERE tx_id=T.identifier AND direction=1)',  # inputs
        )
        write_cursor.execute(
            'DELETE FROM bitcoin_tx_mappings WHERE value=0 AND tx_id IN ('  # 0 is TX_DECODED
            'SELECT T.identifier FROM bitcoin_transactions T WHERE '
            '(T.vin_count IS NULL OR T.vin_count=1) AND '
            '(SELECT COUNT(*) FROM bitcoin_tx_io WHERE tx_id=T.identifier AND direction=1)=1 AND '  # inputs  # noqa: E501
            'EXISTS(SELECT 1 FROM bitcoin_tx_io WHERE tx_id=T.identifier AND direction=1 '
            'AND value=0 AND address IS NULL) AND '
            'NOT EXISTS(SELECT 1 FROM chain_events_info C '
            'INNER JOIN history_events H ON H.identifier=C.identifier '
            'INNER JOIN history_events_mappings M ON M.parent_identifier=C.identifier '
            "WHERE lower(hex(C.tx_ref))=T.tx_id AND H.location=T.location AND M.name='state' "
            'AND M.value IN (1, 3)))',  # customized, matched
        )

    @progress_step(description='Record the start of new NFT notifications for tracked accounts.')
    def _record_nft_notification_cutoff(write_cursor: DBCursor) -> None:
        """Both NFT transfer queries start from genesis, even if the first sync is delayed."""
        cutoff = str(ts_now())
        write_cursor.executemany(
            'INSERT INTO evm_accounts_details(account, chain_id, key, value) '
            "SELECT account, ?, 'nft_notification_cutoff', ? FROM blockchain_accounts "
            'WHERE blockchain=?',
            [(chain.to_chain_id().serialize_for_db(), cutoff, chain.value)
             for chain in EVM_CHAINS_WITH_TRANSACTIONS],
        )

    @progress_step(description='Mark transactions with ERC1155 transfers to be decoded again.')
    def _reset_erc1155_transactions(write_cursor: DBCursor) -> None:
        """ERC1155 transfers are decoded since this version. The logs of the transactions are
        already saved, so the ones with a transfer from or to a tracked address only need to be
        decoded again. Their events are deleted since their sequence indexes may change.
        Contracts of market positions are left out, since their transfers are not decoded.

        The decoder ignores the transactions that have no events. The ones that are reset may
        have events now, so they are no longer ignored.

        Transactions with customized or matched events stay marked as decoded, same as
        when redecoding a chain.
        """
        if len(addresses := {
            bytes(12) + bytes.fromhex(row[0][2:]) for row in write_cursor.execute(
                "SELECT DISTINCT account FROM blockchain_accounts WHERE account LIKE '0x%' "
                'AND length(account)=42',
            )
        }) == 0:
            return

        transactions = {row[:3] for row in write_cursor.execute(
            'SELECT E.identifier, E.chain_id, E.tx_hash, P.topic FROM evmtx_receipt_log_topics T '
            'INNER JOIN evmtx_receipt_log_topics P ON P.log=T.log AND P.topic_index IN (2, 3) '
            'INNER JOIN evmtx_receipt_logs L ON L.identifier=T.log '
            'INNER JOIN evm_transactions E ON E.identifier=L.tx_id '
            'WHERE T.topic_index=0 AND T.topic IN (?, ?) AND L.address NOT IN (?, ?, ?, ?)',
            (  # keccak of TransferSingle and TransferBatch, and then the position contracts
                b'\xc3\xd5\x81h\xc5\xaes\x97s\x1d\x06=[\xbf=exTBsC\xf4\xc0\x83$\x0fz\xac\xaa-\x0fb',
                b'J9\xdc\x06\xd4\xc0\xdb\xc6Kp\xaf\x90\xfdi\x8a#:Q\x8a\xa5\xd0~Y]\x98;\x8c\x05&\xc8\xf7\xfb',
                '0xC59b0e4De5F1248C1140964E0fF287B192407E0C',  # ethereum
                '0xCeAfDD6bc0bEF976fdCd1112955828E00543c0Ce',  # gnosis
                '0x4D97DCd97eC945f40cF65F87097ACe5EA0476045',  # polygon
                '0x006F54F7f9A22e0000CC2AB60031000000ae9fEF',  # polygon
            ),
        ) if row[3] in addresses}
        tx_groups = []
        for tx_id, chain_id, tx_hash in transactions:
            if (group_identifier := f'{chain_id}0x{tx_hash.hex()}') in groups_with_rules:
                continue

            if write_cursor.execute(
                'SELECT EXISTS(SELECT 1 FROM history_events H '
                'INNER JOIN history_events_mappings M ON M.parent_identifier=H.identifier '
                "WHERE H.group_identifier=? AND M.name='state' AND M.value IN (1, 3))",  # customized, matched  # noqa: E501
                (group_identifier,),
            ).fetchone()[0] == 0:
                tx_groups.append((tx_id, group_identifier))

        write_cursor.executemany(  # if there are events then it was the user who ignored them
            'DELETE FROM ignored_actions WHERE identifier=? AND NOT EXISTS('
            'SELECT 1 FROM history_events WHERE group_identifier=ignored_actions.identifier)',
            [(group_identifier,) for _, group_identifier in tx_groups],
        )
        write_cursor.executemany(
            'DELETE FROM history_events WHERE group_identifier=?',
            [(group_identifier,) for _, group_identifier in tx_groups],
        )
        write_cursor.executemany(
            'DELETE FROM evm_tx_mappings WHERE tx_id=? AND value=0',  # 0 is TX_DECODED
            [(tx_id,) for tx_id, _ in tx_groups],
        )

    @progress_step(description='Add an index for the contracts of transaction logs.')
    def _add_receipt_logs_address_index(write_cursor: DBCursor) -> None:
        """Used to check if the user has used a contract, when it sends them an ERC1155 token"""
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_evmtx_receipt_logs_address '
            'ON evmtx_receipt_logs(address, tx_id)',
        )

    @progress_step(description='Store the address type of bitcoin xpubs.')
    def _add_xpub_type(write_cursor: DBCursor) -> None:
        """Taproot xpubs share the xpub prefix with legacy ones, so the type chosen when
        adding them is now stored. Existing taproot xpubs are recognized by any of their
        derived addresses being a taproot (bc1p) address. One with no saved address can't
        be told apart from a legacy xpub."""
        write_cursor.execute('ALTER TABLE xpubs ADD COLUMN xpub_type TEXT')
        write_cursor.execute(
            "UPDATE xpubs SET xpub_type='p2tr' WHERE blockchain='BTC' AND EXISTS("
            'SELECT 1 FROM xpub_mappings M WHERE M.xpub=xpubs.xpub AND '
            'M.derivation_path=xpubs.derivation_path AND M.blockchain=xpubs.blockchain AND '
            "M.address LIKE 'bc1p%')",
        )

    @progress_step(description='Restore NFT values missing from snapshot totals.')
    def _repair_snapshot_totals(write_cursor: DBCursor) -> None:
        # Before the location conversion, H is the total. The old checkbox only recognized
        # _nft_ identifiers. Use the currency index to skip snapshots without them.
        updates = []
        with db.conn.read_ctx() as cursor:
            rows = cursor.execute(
                'SELECT timestamp, location, usd_value FROM timed_location_data '
                'WHERE timestamp IN '
                "(SELECT timestamp FROM timed_balances WHERE currency GLOB '_nft_*') "
                'ORDER BY timestamp',
            )
            for timestamp, group in groupby(rows, key=itemgetter(0)):
                try:
                    total = _snapshot_total_with_nfts(
                        cursor=write_cursor,
                        timestamp=timestamp,
                        locations={location: value for _, location, value in group},
                    )
                except (ValueError, DecimalException) as e:
                    log.warning('Skipping snapshot at %s with invalid USD value: %s', timestamp, e)
                    continue
                if total is not None:
                    updates.append((str(total), timestamp))

        write_cursor.executemany(
            "UPDATE timed_location_data SET usd_value=? WHERE timestamp=? AND location='H'",
            updates,
        )

    @progress_step(description='Create the location tree.')
    def _create_location_tree(write_cursor: DBCursor) -> None:
        _add_location_tree(write_cursor)

    @progress_step(description='Convert the locations of history events.')
    def _convert_history_event_locations(write_cursor: DBCursor) -> None:
        write_cursor.switch_foreign_keys('OFF')
        try:
            for entry in _V54_LOCATION_TABLES[:2]:
                _rebuild_location_table(write_cursor, *entry)
            _ensure_sqlite_sequence_at_least(
                write_cursor=write_cursor,
                table='history_events',
                min_seq=history_events_hwm,
            )
        finally:
            write_cursor.switch_foreign_keys('ON')

    @progress_step(description='Convert the locations of balances, snapshots and credentials.')
    def _convert_other_locations(write_cursor: DBCursor) -> None:
        write_cursor.switch_foreign_keys('OFF')
        try:
            for entry in _V54_LOCATION_TABLES[2:]:
                _rebuild_location_table(write_cursor, *entry)
            _recreate_data_issues_table(write_cursor)
        finally:
            write_cursor.switch_foreign_keys('ON')

    @progress_step(description='Remove the old location table and verify the location tree.')
    def _finish_location_tree(write_cursor: DBCursor) -> None:
        # v34->v35 dropped the unused amm_swaps table, but some databases still have one, and its
        # foreign key to the old location table would block dropping that table
        write_cursor.execute('DROP VIEW IF EXISTS combined_trades_view')
        write_cursor.execute('DROP TABLE IF EXISTS amm_swaps')
        write_cursor.execute('DROP TABLE location')
        write_cursor.execute('DROP TABLE location_char_mapping')
        for table, _, _, _ in _V54_LOCATION_TABLES:
            if len(violations := [
                row for row in write_cursor.execute(f'PRAGMA foreign_key_check({table})')
                if row[2] == 'locations'
            ]) != 0:
                raise DBUpgradeError(f'{table} has rows with unknown locations: {violations}')
        if len(violations := write_cursor.execute('PRAGMA foreign_key_check(data_issues)').fetchall()) != 0:  # noqa: E501
            raise DBUpgradeError(f'data_issues has invalid foreign key references: {violations}')
        try:
            DBLocations().validate_tree(write_cursor)
        except LocationTreeError as e:
            raise DBUpgradeError(f'Invalid location tree after the upgrade: {e!s}') from e

    @progress_step(description='Move exchange and bank credentials to connections.')
    def _move_credentials(write_cursor: DBCursor) -> None:
        _move_credentials_to_connections(write_cursor)

    @progress_step(description='Key Lido CSM node operators by staking module.')
    def _add_lido_csm_staking_module(write_cursor: DBCursor) -> None:
        """Operator ids are only unique within one Lido staking module, so they are now
        keyed together with the StakingRouter id of their module. Every operator tracked
        so far belongs to the original CSM, whose module id is 3.
        """
        write_cursor.execute(
            'ALTER TABLE lido_csm_node_operator_metrics '
            'RENAME TO lido_csm_node_operator_metrics_old',
        )
        write_cursor.execute(
            'ALTER TABLE lido_csm_node_operators RENAME TO lido_csm_node_operators_old',
        )
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS lido_csm_node_operators (
    staking_module_id INTEGER NOT NULL,
    node_operator_id INTEGER NOT NULL,
    address TEXT NOT NULL,
    blockchain TEXT GENERATED ALWAYS AS ('ETH') VIRTUAL,
    FOREIGN KEY(blockchain, address)
        REFERENCES blockchain_accounts(blockchain, account)
        ON DELETE CASCADE,
    PRIMARY KEY(staking_module_id, node_operator_id)
);
        """)
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS lido_csm_node_operator_metrics (
    staking_module_id INTEGER NOT NULL,
    node_operator_id INTEGER NOT NULL,
    operator_type_id INTEGER,
    bond_current TEXT,
    bond_required TEXT,
    bond_claimable TEXT,
    total_deposited_validators INTEGER,
    rewards_pending TEXT,
    updated_ts INTEGER,
    FOREIGN KEY(staking_module_id, node_operator_id)
        REFERENCES lido_csm_node_operators(staking_module_id, node_operator_id)
        ON UPDATE CASCADE ON DELETE CASCADE,
    PRIMARY KEY(staking_module_id, node_operator_id)
);
        """)
        write_cursor.execute(
            'INSERT INTO lido_csm_node_operators(staking_module_id, node_operator_id, address) '
            'SELECT 3, node_operator_id, address FROM lido_csm_node_operators_old',
        )
        write_cursor.execute(
            'INSERT INTO lido_csm_node_operator_metrics(staking_module_id, node_operator_id, '
            'operator_type_id, bond_current, bond_required, bond_claimable, '
            'total_deposited_validators, rewards_pending, updated_ts) '
            'SELECT 3, node_operator_id, operator_type_id, bond_current, bond_required, '
            'bond_claimable, total_deposited_validators, rewards_pending, updated_ts '
            'FROM lido_csm_node_operator_metrics_old',
        )
        write_cursor.execute('DROP TABLE lido_csm_node_operator_metrics_old')
        write_cursor.execute('DROP TABLE lido_csm_node_operators_old')

    @progress_step(description='Index chain events by counterparty.')
    def _add_counterparty_index(write_cursor: DBCursor) -> None:
        """Lets the event queries that filter by counterparty start from the few events
        of that counterparty instead of searching through all of history_events."""
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_chain_events_info_counterparty '
            'ON chain_events_info(counterparty)',
        )

    @progress_step(description='Add remediation plans and their audit trail.')
    def _add_remediation_plans(write_cursor: DBCursor) -> None:
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS remediation_plans (
    identifier TEXT NOT NULL PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    evidence_revision TEXT NOT NULL,
    plan TEXT NOT NULL,
    result TEXT,
    applied_at INTEGER
);""")
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS remediation_plan_audit (
    identifier INTEGER NOT NULL PRIMARY KEY,
    plan_identifier TEXT NOT NULL REFERENCES remediation_plans(identifier) ON DELETE CASCADE,
    timestamp INTEGER NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL
);""")

    @progress_step(description='Add user-marked liquidity pools.')
    def _add_user_liquidity_pools(write_cursor: DBCursor) -> None:
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS user_liquidity_pools (
    chain_id INTEGER NOT NULL,
    address TEXT NOT NULL,
    lp_token_address TEXT,
    label TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chain_id, address)
);
""")
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_history_events_mappings_name_value '
            'ON history_events_mappings(name, value, parent_identifier);',
        )

    @progress_step(description='Add the cost basis of history events.')
    def _add_event_cost_basis(write_cursor: DBCursor) -> None:
        """Runs after the location conversion, so the table is created with the text
        location of v54 and does not need to be rebuilt."""
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS event_cost_basis (
    id INTEGER NOT NULL PRIMARY KEY,
    event_identifier INTEGER NOT NULL REFERENCES history_events(identifier) ON DELETE CASCADE,
    location TEXT NOT NULL REFERENCES locations(identifier),
    location_label TEXT,
    protocol TEXT,
    asset TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    sequence_index INTEGER NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('receive', 'spend')),
    lot_created_id TEXT,
    basis_per_unit TEXT,
    basis_source TEXT,
    lots_consumed_json TEXT,
    proceeds TEXT,
    realized_pnl TEXT,
    taxfree_pnl TEXT,
    basis_removed TEXT,
    post_spend_basis_remaining TEXT,
    is_taxable INTEGER NOT NULL DEFAULT 0 CHECK(is_taxable IN (0, 1)),
    method TEXT NOT NULL CHECK(
        method IN ('fifo', 'lifo', 'hifo', 'acb', 'france', 'canada', 'uk')),
    UNIQUE(event_identifier, location, location_label, protocol, asset, direction)
);
        """)
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_event_cost_basis_bucket '
            'ON event_cost_basis(location, location_label, asset)',
        )
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_event_cost_basis_timestamp_sequence '
            'ON event_cost_basis(timestamp, sequence_index)',
        )
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_event_cost_basis_method ON event_cost_basis(method)',
        )
        write_cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_event_cost_basis_asset_method '
            'ON event_cost_basis(asset, method)',
        )
        write_cursor.execute("""
CREATE TABLE IF NOT EXISTS cost_basis_checkpoints (
    timestamp INTEGER NOT NULL PRIMARY KEY,
    state TEXT NOT NULL
);
        """)

    @progress_step(description='Remove obsolete adjustment accounting rule conflicts.')
    def _remove_obsolete_accounting_rule_conflicts(write_cursor: DBCursor) -> None:
        identifiers = []
        for identifier, remote_data in write_cursor.execute(
            'SELECT identifier, remote_data FROM unresolved_remote_conflicts WHERE type=1',
        ):
            try:
                rule_data = json.loads(remote_data)
            except json.JSONDecodeError:
                continue

            if rule_data in _OBSOLETE_ADJUSTMENT_CONFLICTS:
                identifiers.append((identifier,))

        write_cursor.executemany(
            'DELETE FROM unresolved_remote_conflicts WHERE identifier=?',
            identifiers,
        )

    @progress_step(description='Convert Hyperliquid perp trade events to margin events.')
    def _convert_hyperliquid_perp_trades_to_margin(write_cursor: DBCursor) -> None:
        """Hyperliquid perpetual fills used to be saved as synthetic spot `trade` spend/receive
        pairs of the underlying contract asset, causing negative balances on shorts and skewed
        spot balances on longs. Convert uncustomized perp fill groups in-place to collateral-
        settled `margin` events using the `closed_pnl` already stored in `extra_data`, and reset
        the Hyperliquid Core history query ranges so any previously skipped perp fills are
        backfilled on the next sync.
        """
        customized_state = HistoryMappingState.CUSTOMIZED.serialize_for_db()
        perp_groups = [
            row[0]
            for row in write_cursor.execute(
                'SELECT DISTINCT h.group_identifier FROM history_events h '
                'WHERE h.location=? AND +h.type=? AND h.notes LIKE ? '
                'AND NOT EXISTS ('
                '    SELECT 1 FROM history_events h2 '
                '    INNER JOIN history_events_mappings m ON m.parent_identifier=h2.identifier '
                '    WHERE h2.group_identifier=h.group_identifier '
                '    AND m.name=? AND m.value=?'
                ')',
                (
                    LOCATION_HYPERLIQUID,
                    'trade',
                    f'{_HYPERLIQUID_PERP_NOTES_PREFIX}%',
                    HISTORY_MAPPING_KEY_STATE,
                    customized_state,
                ),
            )
        ]

        for group_identifier in perp_groups:
            if group_identifier in groups_with_rules:
                continue

            rows = write_cursor.execute(
                'SELECT identifier, entry_type, sequence_index, timestamp, location_label, '
                'asset, amount, notes, type, subtype, extra_data, ignored '
                'FROM history_events '
                'WHERE group_identifier=? AND location=? '
                'ORDER BY sequence_index ASC',
                (group_identifier, LOCATION_HYPERLIQUID),
            ).fetchall()
            trade_legs = [
                row for row in rows
                if row[8] == 'trade'
                and row[9] in {'spend', 'receive'}
                and (row[7] or '').startswith(_HYPERLIQUID_PERP_NOTES_PREFIX)
            ]
            if not trade_legs:
                continue

            fee_or_rebate_rows = [
                row for row in rows
                if (row[8] == 'trade' and row[9] == 'fee')
                or (row[8] == 'receive' and row[9] == 'cashback')
            ]

            first_leg = trade_legs[0]
            _, entry_type, _, timestamp, location_label, _, _, notes, _, _, raw_extra, _ = first_leg  # noqa: E501
            extra_data: dict[str, object] = {}
            if raw_extra:
                try:
                    parsed_extra = json.loads(raw_extra)
                except json.JSONDecodeError:
                    parsed_extra = {}
                if isinstance(parsed_extra, dict):
                    extra_data = parsed_extra

            closed_pnl = ZERO
            if (raw_closed_pnl := extra_data.get('closed_pnl')) is not None:
                try:
                    closed_pnl = FVal(str(raw_closed_pnl))
                except ValueError:
                    closed_pnl = ZERO

            market = extra_data.get('market')
            direction = extra_data.get('direction')
            if not isinstance(direction, str) or not direction:
                direction = (notes or '').removeprefix(_HYPERLIQUID_PERP_NOTES_PREFIX)

            settlement_row = fee_or_rebate_rows[0] if fee_or_rebate_rows else None
            if settlement_row is None:
                for leg in trade_legs:
                    if leg[5] == _HYPERLIQUID_ARB_USDC:
                        settlement_row = leg
                        break
            if settlement_row is None:
                # Fall back to the quote leg when a custom/test USDC identifier was used.
                quote_subtype = 'spend' if extra_data.get('side') == 'B' else 'receive'
                for leg in trade_legs:
                    if leg[9] == quote_subtype:
                        settlement_row = leg
                        break
            if settlement_row is None:
                settlement_row = first_leg
            settlement_asset = settlement_row[5]
            ignored = settlement_row[11]

            write_cursor.executemany(
                'DELETE FROM history_events WHERE identifier=?',
                [(leg[0],) for leg in trade_legs],
            )

            next_seq = 0
            if closed_pnl != ZERO:
                pnl_subtype = 'profit' if closed_pnl > ZERO else 'loss'
                pnl_notes = (
                    f'Hyperliquid perp realized PnL for {market} ({direction})'
                    if isinstance(market, str) and market
                    else f'Hyperliquid perp realized PnL ({direction})'
                )
                write_cursor.execute(
                    'INSERT INTO history_events('
                    'entry_type, group_identifier, sequence_index, timestamp, location, '
                    'location_label, asset, amount, notes, type, subtype, extra_data, ignored'
                    ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        entry_type,
                        group_identifier,
                        next_seq,
                        timestamp,
                        LOCATION_HYPERLIQUID,
                        location_label,
                        settlement_asset,
                        str(abs(closed_pnl)),
                        pnl_notes,
                        'margin',
                        pnl_subtype,
                        raw_extra,
                        ignored,
                    ),
                )
                next_seq += 1

            for row in fee_or_rebate_rows:
                row_id, row_type, row_subtype = row[0], row[8], row[9]
                if row_type == 'trade' and row_subtype == 'fee':
                    fee_notes = (
                        f'Hyperliquid perp fee for {market} ({direction})'
                        if isinstance(market, str) and market
                        else 'Hyperliquid perp fee'
                    )
                    write_cursor.execute(
                        'UPDATE history_events SET sequence_index=?, type=?, subtype=?, notes=? '
                        'WHERE identifier=?',
                        (next_seq, 'spend', 'fee', fee_notes, row_id),
                    )
                else:
                    write_cursor.execute(
                        'UPDATE history_events SET sequence_index=? WHERE identifier=?',
                        (next_seq, row_id),
                    )
                next_seq += 1

        # Historical balances have not been computed in any v53 DB yet, so we do not need
        # to invalidate or clear them after rewriting these events.
        write_cursor.execute(
            'DELETE FROM used_query_ranges WHERE name LIKE ? ESCAPE ?',
            ('hyperliquid\\_core\\_history\\_%', '\\'),
        )

    @progress_step(description='Add persistent sync IDs to calendar entries.')
    def _add_calendar_sync_ids(write_cursor: DBCursor) -> None:
        write_cursor.execute('ALTER TABLE calendar ADD COLUMN sync_id TEXT')
        calendar_ids = [
            row[0] for row in write_cursor.execute('SELECT identifier FROM calendar')
        ]
        write_cursor.executemany(
            'UPDATE calendar SET sync_id=? WHERE identifier=?',
            [(uuid.uuid4().hex, identifier) for identifier in calendar_ids],
        )
        write_cursor.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_calendar_sync_id ON calendar(sync_id)',
        )

    @progress_step(description='Move the NFT image setting to the backend.')
    def _move_nft_image_settings(write_cursor: DBCursor) -> None:
        """The setting now also decides from which servers rotki loads NFT metadata.

        Showing all images was the default and was stored like an explicit choice, or not at all,
        so everyone who did not turn it off keeps it. Only new users start with the whitelist.
        """
        render_all, domains = True, []
        if (row := write_cursor.execute(
            "SELECT value FROM settings WHERE name='frontend_settings'",
        ).fetchone()) is not None:
            try:
                frontend_settings = json.loads(row[0])
            except (TypeError, json.JSONDecodeError):  # already logged by the connections step
                frontend_settings = None

            if isinstance(frontend_settings, dict):
                render_all = frontend_settings.pop('render_all_nft_images', True) is not False
                stored = frontend_settings.pop('whitelisted_domains_for_nft_images', None)
                for entry in stored if isinstance(stored, list) else []:
                    try:
                        domain = str(entry).strip().lower().encode('idna').decode()
                    except UnicodeError:
                        domain = ''
                    # An entry that is not a domain never matched any image
                    if _NFT_MEDIA_DOMAIN_RE.fullmatch(domain) is not None and domain not in domains:  # noqa: E501
                        domains.append(domain)

                write_cursor.execute(
                    "UPDATE settings SET value=? WHERE name='frontend_settings'",
                    (json.dumps(frontend_settings),),
                )

        write_cursor.executemany(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            [
                ('nft_media_policy', 'all' if render_all else 'whitelisted'),
                ('nft_media_whitelist', json.dumps(domains)),
            ],
        )

    @progress_step(description='Record where the prices of NFTs come from.')
    def _add_nft_price_source(write_cursor: DBCursor) -> None:
        """A price that is not manual can be of OpenSea, either the last sale of the NFT (S) or
        the floor of its collection there (C), or the floor of its collection on CoinGecko (F).
        Before there were floor prices, all of them were of OpenSea, without knowing which (O)."""
        write_cursor.execute(
            'ALTER TABLE nfts ADD COLUMN price_source TEXT '
            "CHECK (price_source IN ('O', 'S', 'C', 'F'))",
        )
        write_cursor.execute(
            "UPDATE nfts SET price_source='O' "
            'WHERE manual_price=0 AND CAST(last_price AS REAL) != 0',
        )

    @progress_step(description='Keep the names and images of OpenSea apart from the metadata.')
    def _add_nft_opensea_columns(write_cursor: DBCursor) -> None:
        """The name and image of an NFT come from its metadata, else from OpenSea. Before there
        was metadata, all of them were of OpenSea."""
        write_cursor.execute('ALTER TABLE nfts ADD COLUMN opensea_name TEXT')
        write_cursor.execute('ALTER TABLE nfts ADD COLUMN opensea_image_url TEXT')
        write_cursor.execute('UPDATE nfts SET opensea_name=name, opensea_image_url=image_url')

    @progress_step(description='Converting closed margin positions to history events')
    def _add_margin_events(write_cursor: DBCursor) -> None:
        _convert_margin_positions(db, write_cursor)

    @progress_step(description='Replace Uniswap V2 and V3 price oracles with onchain prices.')
    def _replace_uniswap_oracles(write_cursor: DBCursor) -> None:
        replace_uniswap_oracles(write_cursor)

    perform_userdb_upgrade_steps(db=db, progress_handler=progress_handler, should_vacuum=True)
