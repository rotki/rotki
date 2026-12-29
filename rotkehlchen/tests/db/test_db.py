import dataclasses
import logging
import sqlite3
import tempfile
import time
from contextlib import closing, suppress
from copy import deepcopy
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.chain.accounts import BlockchainAccountData, BlockchainAccounts
from rotkehlchen.chain.evm.types import (
    DEFAULT_EVM_INDEXER_ORDER,
    DEFAULT_INDEXERS_ORDER,
    string_to_evm_address,
)
from rotkehlchen.connections.types import ConnectionIdentifier, connection_range_name
from rotkehlchen.constants import ONE, YEAR_IN_SECONDS, ZERO
from rotkehlchen.constants.assets import (
    A_1INCH,
    A_BTC,
    A_DAI,
    A_DOGE,
    A_ETH,
    A_ETH2,
    A_POL,
    A_USD,
    A_USDC,
)
from rotkehlchen.constants.misc import USERDB_NAME, USERSDIR_NAME
from rotkehlchen.data_handler import DataHandler
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.constants import (
    BINANCE_HISTORY_START_TS_KEY,
    COST_BASIS_CALCULATION_VERSION,
    HISTORICAL_BALANCES_CALCULATION_VERSION,
    HISTORY_MAPPING_KEY_STATE,
    KRAKEN_FUTURES_API_KEY_KEY,
    KRAKEN_FUTURES_API_SECRET_KEY,
    SQL_VARIABLE_CHUNK_SIZE,
    HistoryMappingState,
)
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.db.filtering import AddressbookFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.db.misc import (
    detect_sqlcipher_version,
    evaluate_integrity_check_rows,
    plaintext_db_integrity_check,
)
from rotkehlchen.db.queried_addresses import QueriedAddresses
from rotkehlchen.db.schema import DB_CREATE_USER_NOTES
from rotkehlchen.db.settings import (
    DEFAULT_ACTIVE_MODULES,
    DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY,
    DEFAULT_ASSET_MOVEMENT_AMOUNT_TOLERANCE,
    DEFAULT_ASSET_MOVEMENT_TIME_RANGE,
    DEFAULT_AUTO_CREATE_CALENDAR_REMINDERS,
    DEFAULT_AUTO_CREATE_PROFIT_EVENTS,
    DEFAULT_AUTO_DELETE_CALENDAR_ENTRIES,
    DEFAULT_AUTO_DETECT_TOKENS,
    DEFAULT_BALANCE_SAVE_FREQUENCY,
    DEFAULT_BEACON_RPC,
    DEFAULT_BRIDGE_MATCH_AMOUNT_TOLERANCE,
    DEFAULT_BRIDGE_MATCH_TIME_RANGE,
    DEFAULT_BTC_DERIVATION_GAP_LIMIT,
    DEFAULT_CHAINS_TO_SKIP_DETECTION,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_CSV_EXPORT_DELIMITER,
    DEFAULT_CURRENT_PRICE_ORACLES,
    DEFAULT_DATE_DISPLAY_FORMAT,
    DEFAULT_DISABLED_CHAIN_QUERIES,
    DEFAULT_DISPLAY_DATE_IN_LOCALTIME,
    DEFAULT_ETH_STAKING_TAXABLE_AFTER_WITHDRAWAL_ENABLED,
    DEFAULT_HISTORICAL_PRICE_ORACLES,
    DEFAULT_INCLUDE_CRYPTO2CRYPTO,
    DEFAULT_INCLUDE_FEES_IN_COST_BASIS,
    DEFAULT_INCLUDE_GAS_COSTS,
    DEFAULT_INFER_ZERO_TIMED_BALANCES,
    DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY,
    DEFAULT_INTERNAL_TXS_TO_REPULL,
    DEFAULT_LAST_DATA_MIGRATION,
    DEFAULT_MAIN_CURRENCY,
    DEFAULT_MCP_PRIVACY_MODE,
    DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
    DEFAULT_NFT_MEDIA_POLICY,
    DEFAULT_ORACLE_PENALTY_DURATION,
    DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT,
    DEFAULT_QUERY_RETRY_LIMIT,
    DEFAULT_READ_TIMEOUT,
    DEFAULT_SSF_GRAPH_MULTIPLIER,
    DEFAULT_TREAT_ETH2_AS_ETH,
    DEFAULT_UI_FLOATING_PRECISION,
    ROTKEHLCHEN_DB_VERSION,
    CachedSettings,
    DBSettings,
    ModifiableDBSettings,
    parse_frontend_settings,
)
from rotkehlchen.db.utils import DBAssetBalance, LocationData, SingleDBAssetBalance
from rotkehlchen.errors.api import AuthenticationError
from rotkehlchen.errors.misc import BackupTooLargeError, DBSchemaError, InputError
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BANKS,
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
    LOCATION_BITMEX,
    LOCATION_COINBASE,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
    LOCATION_POLONIEX,
    LOCATION_TOTAL,
)
from rotkehlchen.premium.premium import PremiumCredentials
from rotkehlchen.tests.utils.constants import (
    A_DAO,
    A_EUR,
    A_RDN,
    A_SDC,
    A_SDT2,
    A_SUSHI,
    A_XMR,
    DEFAULT_TESTS_MAIN_CURRENCY,
)
from rotkehlchen.tests.utils.factories import make_api_key, make_api_secret, make_evm_tx_hash
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.tests.utils.rotkehlchen import add_starting_balances, add_starting_nfts
from rotkehlchen.types import (
    DEFAULT_ADDRESS_NAME_PRIORITY,
    AddressbookEntry,
    ApiKey,
    ApiSecret,
    AssetAmount,
    CostBasisMethod,
    ExternalService,
    ExternalServiceApiCredentials,
    HexColorCode,
    LiquidityPoolProfitCalculationMethod,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.user_messages import MessagesAggregator
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.locations.types import LocationIdentifier

TABLES_AT_INIT = [
    'assets',
    'timed_balances',
    'timed_location_data',
    'balance_category',
    'external_service_credentials',
    'user_credentials',
    'integration_connections',
    'integration_connection_settings',
    'blockchain_accounts',
    'blockchain_balances_cache',
    'calendar',
    'evm_account_proxies',
    'evm_accounts_details',
    'multisettings',
    'evm_transactions',
    'evm_transactions_authorizations',
    'optimism_transactions',
    'evm_internal_transactions',
    'evm_internal_tx_conflicts',
    'evmtx_receipts',
    'evmtx_receipt_logs',
    'evmtx_receipt_log_topics',
    'evmtx_address_mappings',
    'evm_tx_mappings',
    'manually_tracked_balances',
    'locations',
    'location_aliases',
    'settings',
    'used_query_ranges',
    'margin_positions',
    'tag_mappings',
    'tags',
    'xpubs',
    'xpub_mappings',
    'eth2_validators',
    'eth_validators_data_cache',
    'event_metrics',
    'event_cost_basis',
    'event_interest_indices',
    'cost_basis_checkpoints',
    'annual_close_revisions',
    'user_liquidity_pools',
    'ignored_actions',
    'nfts',
    'history_events',
    'history_events_mappings',
    'ens_mappings',
    'address_book',
    'rpc_nodes',
    'user_notes',
    'chain_events_info',
    'bitcoin_events_addresses',
    'bitcoin_transactions',
    'bitcoin_tx_io',
    'bitcoin_tx_mappings',
    'bitcointx_address_mappings',
    'eth_staking_events_info',
    'skipped_external_events',
    'accounting_rule_events',
    'accounting_rules',
    'linked_rules_properties',
    'unresolved_remote_conflicts',
    'key_value_cache',
    'lido_csm_node_operators',
    'lido_csm_node_operator_metrics',
    'zksynclite_tx_type',
    'zksynclite_transactions',
    'zksynclite_swaps',
    'calendar_reminders',
    'cowswap_orders',
    'data_issues',
    'bucket_processing_stops',
    'remediation_plans',
    'remediation_plan_audit',
    'bucket_balance_checks',
    'wallet_balance_observations',
    'gnosispay_data',
    'historical_balance_cache',
    'solana_transactions',
    'solana_tx_account_keys',
    'solana_tx_instruction_accounts',
    'solana_tx_instructions',
    'solanatx_address_mappings',
    'solana_tx_mappings',
    'solana_ata_address_mappings',
    'history_event_links',
    'history_event_link_ignores',
    'history_events_backup',
    'chain_events_info_backup',
    'sqlite_sequence',  # created by SQLite for AUTOINCREMENT tables
]


def test_data_init_and_password(data_dir, username, sql_vm_instructions_cb):
    """DB Creation logic and tables at start testing"""
    msg_aggregator = MessagesAggregator()
    # Creating a new data dir should work
    users_dir = data_dir / USERSDIR_NAME
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    assert (users_dir / username).exists()

    # Trying to re-create it should throw
    with pytest.raises(AuthenticationError):
        data.unlock(username, '123', create_new=True, resume_from_backup=False)

    # Trying to unlock a non-existing user without create_new should throw
    with pytest.raises(AuthenticationError):
        data.unlock('otheruser', '123', create_new=False, resume_from_backup=False)

    # now relogin and check all tables are there
    del data
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=False, resume_from_backup=False)
    cursor = data.db.conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
    results = cursor.fetchall()
    results = [result[0] for result in results]
    assert set(results) == set(TABLES_AT_INIT)

    # finally logging in with wrong password should also fail
    data.logout()
    del data
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    with pytest.raises(AuthenticationError):
        data.unlock(username, '1234', create_new=False, resume_from_backup=False)
    data.logout()


@pytest.mark.parametrize('login_ts', [2000, 2010])
def test_login_preserves_last_write_after_backup(
        data_dir: Path,
        username: str,
        sql_vm_instructions_cb: int,
        login_ts: int,
) -> None:
    """Neither an immediate nor a later login is a new edit to a backed up profile."""
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.conn.write_ctx() as cursor:
        data.db.set_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS, Timestamp(2000))
        data.db.set_settings(cursor, ModifiableDBSettings(csv_export_delimiter='|'))
        data.db.set_setting(cursor, name='last_write_ts', value=Timestamp(2001))
    data.logout()

    with patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=Timestamp(login_ts)):
        data.unlock(username, '123', create_new=False, resume_from_backup=False)
    with data.db.conn.read_ctx() as cursor:
        assert data.db.get_settings(cursor).csv_export_delimiter == '|'
        assert data.db.get_setting(cursor, name='last_write_ts') == 2001
        assert data.db.get_static_cache(cursor, DBCacheStatic.LAST_BACKED_UP_WRITE_TS) == 2000
    data.logout()


def test_add_remove_exchange(database: DBHandler) -> None:
    """
    Tests that adding and removing an exchange connection in the DB works. It also tests
    that deleting a connection removes its progress and its non_syncing_exchanges entry.

    Also unknown exchanges should fail.
    """
    with pytest.raises(InputError):  # Test that an unknown exchange fails
        database.add_exchange('foo', LOCATION_EXTERNAL, ApiKey('api_key'), ApiSecret(b'api_secret'))  # noqa: E501

    with database.conn.read_ctx() as cursor:
        assert database.get_exchange_credentials(cursor) == []

    # add mock kraken and binance
    kraken1_id = database.add_exchange('kraken1', LOCATION_KRAKEN, (kraken_api_key1 := ApiKey('kraken_api_key')), (kraken_api_secret1 := ApiSecret(b'a3Jha2VuX2FwaV9zZWNyZXQ=')))  # noqa: E501
    kraken2_id = database.add_exchange('kraken2', LOCATION_KRAKEN, (kraken_api_key2 := ApiKey('kraken_api_key2')), (kraken_api_secret2 := ApiSecret(b'a3Jha2VuX2FwaV9zZWNyZXQy')))  # noqa: E501
    binance_id = database.add_exchange('binance', LOCATION_BINANCE, (binance_api_key := ApiKey('binance_api_key')), (binance_api_secret := ApiSecret(b'binance_api_secret')))  # noqa: E501
    with pytest.raises(InputError, match='already exists'):  # names are unique per connector
        database.add_exchange('kraken1', LOCATION_KRAKEN, make_api_key(), make_api_secret())

    def saved() -> set[tuple]:
        with database.conn.read_ctx() as cursor:
            return {
                (x.identifier, x.name, x.connector, x.location, x.api_key, x.api_secret)
                for x in database.get_exchange_credentials(cursor)
            }

    assert saved() == {
        (kraken1_id, 'kraken1', LOCATION_KRAKEN, LOCATION_KRAKEN, kraken_api_key1, kraken_api_secret1),  # noqa: E501
        (kraken2_id, 'kraken2', LOCATION_KRAKEN, LOCATION_KRAKEN, kraken_api_key2, kraken_api_secret2),  # noqa: E501
        (binance_id, 'binance', LOCATION_BINANCE, LOCATION_BINANCE, binance_api_key, binance_api_secret),  # noqa: E501
    }
    # a connection is its own location reference, so the exchange location is in use
    with database.conn.read_ctx() as cursor:
        assert DBLocations().usage(cursor, LOCATION_KRAKEN) == {'integration_connections': 2}

    # remove an exchange and see it works, along with its progress
    with database.user_write() as cursor:
        database.update_used_query_range(cursor, f'{kraken1_id}_history_events', Timestamp(0), Timestamp(1))  # noqa: E501
        database.set_non_syncing_exchanges(cursor, [kraken1_id, binance_id])
        database.remove_exchange(cursor, kraken1_id)
        assert database.get_used_query_range(cursor, f'{kraken1_id}_history_events') is None
        assert database.get_settings(cursor).non_syncing_exchanges == {binance_id}
        with pytest.raises(InputError, match='does not exist'):
            database.remove_exchange(cursor, kraken1_id)
    assert {x[0] for x in saved()} == {kraken2_id, binance_id}

    with database.user_write() as cursor:
        database.remove_exchange(cursor, kraken2_id)
    assert {x[0] for x in saved()} == {binance_id}


def test_export_import_db(data_dir: Path, username: str, sql_vm_instructions_cb: int) -> None:
    """Restore the exported balance and recover the last local edit from the safety copy."""
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    starting_balance = ManuallyTrackedBalance(
        identifier=-1,
        asset=A_EUR,
        label='foo',
        amount=FVal(10),
        location=LOCATION_BANKS,
        tags=None,
        balance_type=BalanceType.ASSET,
    )
    with data.db.user_write() as cursor:
        data.db.add_manually_tracked_balances(cursor, [starting_balance])

    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = data.db.export_unencrypted(tempdbfile)
        encoded_data, _ = data.compress_and_encrypt_db(tempdbpath, Timestamp(1700000000))
    # The server would return them decoded
    backup = data.decrypt_db(bytes(encoded_data))
    assert backup.legacy is False
    assert backup.last_modify_ts == 1700000000
    with data.db.user_write() as cursor:
        data.db.edit_manually_tracked_balances(
            cursor, [(local_balance := dataclasses.replace(starting_balance, amount=FVal(11)))],
        )

    data.restore_db(backup.user_db)
    with data.db.conn.read_ctx() as cursor:
        assert data.db.get_manually_tracked_balances(cursor) == [starting_balance]
    recovery_copy, = data.db.user_data_dir.glob('rotkehlchen_db_*.backup')
    data.logout()

    (recovered_dir := data_dir / USERSDIR_NAME / 'recovered').mkdir()
    recovery_copy.rename(recovered_dir / USERDB_NAME)
    data.unlock('recovered', '123', create_new=False, resume_from_backup=False)
    with data.db.conn.read_ctx() as cursor:
        assert data.db.get_manually_tracked_balances(cursor) == [local_balance]
    data.logout()


def test_restore_aborts_on_local_backup_failure(
        data_dir: Path,
        username: str,
        sql_vm_instructions_cb: int,
) -> None:
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with tempfile.NamedTemporaryFile(suffix='.db', delete_on_close=False) as tempdbfile:
        backup = data.db.export_unencrypted(tempdbfile).read_bytes()

    with (
        patch.object(data.db, 'import_unencrypted') as replace_db,
        patch.object(
            data.db.conn,
            'vacuum_into',
            side_effect=sqlcipher.OperationalError('disk full'),  # pylint: disable=no-member
        ),
        pytest.raises(OSError, match='Failed to back up the local database: disk full'),
    ):
        data.restore_db(backup)

    replace_db.assert_not_called()
    assert list(data.db.user_data_dir.glob('rotkehlchen_db_*.backup')) == []
    data.logout()


def test_compress_and_encrypt_db_too_large(data_dir, username, sql_vm_instructions_cb):
    """Test that a DB bigger than the tier limit is rejected before encrypting and that the
    plaintext temp file is removed"""
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with tempfile.NamedTemporaryFile(delete=False, suffix='.db') as tempdbfile:
        tempdbpath = data.db.export_unencrypted(tempdbfile)

    with patch('rotkehlchen.data_handler.encrypt_backup') as encrypt_mock, pytest.raises(BackupTooLargeError):  # noqa: E501
        data.compress_and_encrypt_db(tempdbpath, Timestamp(0), max_size_mb=0)  # 0 bytes limit

    assert not encrypt_mock.called
    assert not tempdbpath.exists()
    data.logout()


def test_export_unencrypted_failure_detaches_export_db(
        data_dir: Path,
        username: str,
        sql_vm_instructions_cb: int,
) -> None:
    """Test that a failed plaintext export does not leave the export DB attached, which
    would keep the file open and make every later export fail"""
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.conn.cursor() as cursor:
        attached_before = cursor.execute('PRAGMA database_list').fetchall()
    with tempfile.NamedTemporaryFile(suffix='.db', delete_on_close=False) as tempdbfile:
        # a table the export also creates makes sqlcipher_export fail midway
        with closing(sqlite3.connect(tempdbfile.name)) as conn:
            conn.execute('CREATE TABLE settings(name TEXT)')
            conn.commit()
        with pytest.raises(sqlcipher.OperationalError, match='table settings already exists'):  # pylint: disable=no-member
            data.db.export_unencrypted(tempdbfile)

    # not read_ctx(), which may read on a pooled connection instead of the one exporting
    with data.db.conn.cursor() as cursor:
        assert cursor.execute('PRAGMA database_list').fetchall() == attached_before

    with tempfile.NamedTemporaryFile(suffix='.db', delete_on_close=False) as tempdbfile:
        assert plaintext_db_integrity_check(data.db.export_unencrypted(tempdbfile)) == (True, None)
    data.logout()


def test_writing_fetching_data(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    existing_address = string_to_evm_address('0xd36029d76af6fE4A356528e4Dc66B2C18123597D')
    with data.db.user_write() as write_cursor:
        data.db.add_blockchain_accounts(
            write_cursor,
            [BlockchainAccountData(chain=SupportedBlockchain.BITCOIN, address='1CB7Pbji3tquDtMRp8mBkerimkFzWRkovS')],  # noqa: E501
        )
        data.db.add_blockchain_accounts(
            write_cursor,
            [
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=existing_address),  # noqa: E501
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address='0x80B369799104a47e98A553f3329812a44A7FaCDc'),  # noqa: E501
                # Add this to 2 evm chains
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'),  # noqa: E501
                BlockchainAccountData(chain=SupportedBlockchain.POLYGON_POS, address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'),  # noqa: E501
            ],
        )

    # add some metadata for only the eth mainnet address
    queried_addresses = QueriedAddresses(data.db)
    queried_addresses.add_queried_address_for_module(
        'makerdao_vaults',
        '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
    )  # now some for both
    with data.db.user_write() as write_cursor:
        data.db.save_tokens_for_address(
            write_cursor=write_cursor,
            address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_DAI, A_USDC],
        )
        data.db.save_tokens_for_address(
            write_cursor=write_cursor,
            address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
            blockchain=SupportedBlockchain.POLYGON_POS,
            tokens=[A_POL],
        )
        random_tx_hash_in_cache = str(make_evm_tx_hash())

        cache_data = (
            (DBCacheDynamic.EXTRA_INTERNAL_TX, {'chain_id': 1, 'tx_hash': random_tx_hash_in_cache, 'receiver': existing_address}, existing_address),  # noqa: E501
            (DBCacheDynamic.WITHDRAWALS_TS, {'address': existing_address}, Timestamp(1737327943)),
            (DBCacheDynamic.WITHDRAWALS_IDX, {'address': existing_address}, 4242),
        )
        for cache_key, kargs, value in cache_data:  # set and ensure value is set for each key
            data.db.set_dynamic_cache(write_cursor, cache_key, value, **kargs)
            assert data.db.get_dynamic_cache(write_cursor, cache_key, **kargs) == value

    with data.db.conn.read_ctx() as cursor:
        accounts = data.db.get_blockchain_accounts(cursor)
        assert isinstance(accounts, BlockchainAccounts)
        assert accounts.btc == ('1CB7Pbji3tquDtMRp8mBkerimkFzWRkovS',)
        # See that after addition the address has been checksummed
        assert set(accounts.eth) == {
            existing_address,
            '0x80B369799104a47e98A553f3329812a44A7FaCDc',
            '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
        }
        assert set(accounts.polygon_pos) == {'0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'}

    with data.db.user_write() as write_cursor:
        # Add existing account should fail
        with pytest.raises(InputError):  # pylint: disable=no-member
            data.db.add_blockchain_accounts(
                write_cursor,
                [BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=existing_address)],  # noqa: E501
            )
        # Remove non-existing account
        with pytest.raises(InputError):
            data.db.remove_single_blockchain_accounts(
                write_cursor,
                SupportedBlockchain.ETHEREUM,
                ['0x136029d76af6fE4A356528e4Dc66B2C18123597D'],
            )
        # Remove existing account
        data.db.remove_single_blockchain_accounts(
            write_cursor,
            SupportedBlockchain.ETHEREUM,
            [existing_address],
        )
        accounts = data.db.get_blockchain_accounts(write_cursor)
        assert set(accounts.eth) == {
            '0x80B369799104a47e98A553f3329812a44A7FaCDc',
            '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
        }
        for cache_key, kargs, _ in cache_data:  # check cache stuff got deleted
            assert data.db.get_dynamic_cache(write_cursor, cache_key, **kargs) is None

        # Remove only the polygon account
        data.db.remove_single_blockchain_accounts(
            write_cursor,
            SupportedBlockchain.POLYGON_POS,
            ['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'],
        )
        accounts = data.db.get_blockchain_accounts(write_cursor)
        assert set(accounts.eth) == {
            '0x80B369799104a47e98A553f3329812a44A7FaCDc',
            '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
        }
        assert accounts.polygon_pos == ()
        # and also make sure that the relevant meta data of the mainnet account are still there
        assert queried_addresses.get_queried_addresses_for_module(write_cursor, 'makerdao_vaults') == ('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',)  # noqa: E501
        assert data.db.get_tokens_for_address(
            cursor=write_cursor,
            address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
            blockchain=SupportedBlockchain.POLYGON_POS,
            token_exceptions=set(),
        ) == (None, None)
        eth_tokens, _ = data.db.get_tokens_for_address(
            cursor=write_cursor,
            address='0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12',
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )
        assert set(eth_tokens) == {A_DAI, A_USDC}

    with data.db.conn.read_ctx() as cursor:
        ignored_assets_before = data.db.get_ignored_asset_ids(cursor)

    success, already = data.add_ignored_assets([A_DAO])
    assert success == {A_DAO}
    assert len(already) == 0
    success, already = data.add_ignored_assets([A_DOGE])
    assert success == {A_DOGE}
    assert len(already) == 0
    success, already = data.add_ignored_assets([A_DOGE])
    assert already == {A_DOGE}
    assert len(success) == 0

    with data.db.conn.read_ctx() as cursor:
        ignored_asset_ids = data.db.get_ignored_asset_ids(cursor)
        assert ignored_asset_ids - ignored_assets_before == {A_DAO.identifier, A_DOGE.identifier}
        # Test removing asset that is not in the list
        success, already = data.remove_ignored_assets([A_RDN])
        assert already == {A_RDN}
        assert len(success) == 0
        success, already = data.remove_ignored_assets([A_DOGE])
        assert success == {A_DOGE}
        assert len(already) == 0
        assert data.db.get_ignored_asset_ids(cursor) - ignored_assets_before == {A_DAO.identifier}

        # With nothing inserted in settings make sure default values are returned
        result = data.db.get_settings(cursor)
        last_write_diff = ts_now() - result.last_write_ts

    # make sure last_write was within 3 secs
    assert 0 <= last_write_diff < 3
    expected_dict = {
        'have_premium': False,
        'ksm_rpc_endpoint': '',
        'dot_rpc_endpoint': '',
        'beacon_rpc_endpoint': DEFAULT_BEACON_RPC,
        'btc_mempool_api': '',
        'ui_floating_precision': DEFAULT_UI_FLOATING_PRECISION,
        'version': ROTKEHLCHEN_DB_VERSION,
        'include_crypto2crypto': DEFAULT_INCLUDE_CRYPTO2CRYPTO,
        'include_gas_costs': DEFAULT_INCLUDE_GAS_COSTS,
        'taxfree_after_period': YEAR_IN_SECONDS,
        'holding_period_enabled': False,
        'holding_period_length': 1,
        'holding_period_unit': 'years',
        'balance_save_frequency': DEFAULT_BALANCE_SAVE_FREQUENCY,
        'main_currency': DEFAULT_MAIN_CURRENCY.identifier,
        'date_display_format': DEFAULT_DATE_DISPLAY_FORMAT,
        'premium_should_sync': False,
        'submit_usage_analytics': True,
        'last_write_ts': 0,
        'active_modules': DEFAULT_ACTIVE_MODULES,
        'frontend_settings': '',
        'btc_derivation_gap_limit': DEFAULT_BTC_DERIVATION_GAP_LIMIT,
        'display_date_in_localtime': DEFAULT_DISPLAY_DATE_IN_LOCALTIME,
        'current_price_oracles': DEFAULT_CURRENT_PRICE_ORACLES,
        'historical_price_oracles': DEFAULT_HISTORICAL_PRICE_ORACLES,
        'evm_indexers_order': DEFAULT_INDEXERS_ORDER,
        'default_evm_indexer_order': DEFAULT_EVM_INDEXER_ORDER,
        'ssf_graph_multiplier': DEFAULT_SSF_GRAPH_MULTIPLIER,
        'last_data_migration': DEFAULT_LAST_DATA_MIGRATION,
        'non_syncing_exchanges': frozenset(),
        'evmchains_to_skip_detection': DEFAULT_CHAINS_TO_SKIP_DETECTION,
        'disabled_chain_queries': DEFAULT_DISABLED_CHAIN_QUERIES,
        'cost_basis_method': CostBasisMethod.FIFO,
        'lp_profit_calculation_method': LiquidityPoolProfitCalculationMethod.VALUE,
        'treat_eth2_as_eth': DEFAULT_TREAT_ETH2_AS_ETH,
        'eth_staking_taxable_after_withdrawal_enabled': DEFAULT_ETH_STAKING_TAXABLE_AFTER_WITHDRAWAL_ENABLED,  # noqa: E501
        'address_name_priority': DEFAULT_ADDRESS_NAME_PRIORITY,
        'include_fees_in_cost_basis': DEFAULT_INCLUDE_FEES_IN_COST_BASIS,
        'infer_zero_timed_balances': DEFAULT_INFER_ZERO_TIMED_BALANCES,
        'query_retry_limit': DEFAULT_QUERY_RETRY_LIMIT,
        'connect_timeout': DEFAULT_CONNECT_TIMEOUT,
        'read_timeout': DEFAULT_READ_TIMEOUT,
        'oracle_penalty_threshold_count': DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT,
        'oracle_penalty_duration': DEFAULT_ORACLE_PENALTY_DURATION,
        'auto_delete_calendar_entries': DEFAULT_AUTO_DELETE_CALENDAR_ENTRIES,
        'auto_create_calendar_reminders': DEFAULT_AUTO_CREATE_CALENDAR_REMINDERS,
        'ask_user_upon_size_discrepancy': DEFAULT_ASK_USER_UPON_SIZE_DISCREPANCY,
        'auto_detect_tokens': DEFAULT_AUTO_DETECT_TOKENS,
        'csv_export_delimiter': DEFAULT_CSV_EXPORT_DELIMITER,
        'asset_movement_amount_tolerance': DEFAULT_ASSET_MOVEMENT_AMOUNT_TOLERANCE,
        'asset_movement_time_range': DEFAULT_ASSET_MOVEMENT_TIME_RANGE,
        'bridge_match_amount_tolerance': DEFAULT_BRIDGE_MATCH_AMOUNT_TOLERANCE,
        'bridge_match_time_range': DEFAULT_BRIDGE_MATCH_TIME_RANGE,
        'negative_balance_dust_threshold': DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
        'suppress_missing_key_msg_services': [],
        'auto_create_profit_events': DEFAULT_AUTO_CREATE_PROFIT_EVENTS,
        'wallet_based_cost_tracking': False,
        'annual_close_enabled': False,
        'internal_txs_to_repull': DEFAULT_INTERNAL_TXS_TO_REPULL,
        'internal_tx_conflict_repull_frequency': DEFAULT_INTERNAL_TX_CONFLICT_REPULL_FREQUENCY,
        'mcp_privacy_mode': DEFAULT_MCP_PRIVACY_MODE,
        'ipfs_gateway': '',
        'nft_media_policy': DEFAULT_NFT_MEDIA_POLICY,
        'nft_media_whitelist': (),
    }
    assert len(expected_dict) == len(dataclasses.fields(DBSettings)), 'One or more settings are missing'  # noqa: E501

    # Make sure that results are the same. Comparing like this since we ignore last
    # write ts check
    for field in dataclasses.fields(result):
        assert field.name in expected_dict
        if field.name != 'last_write_ts':
            assert getattr(result, field.name) == expected_dict[field.name]
    data.logout()


def test_settings_entry_types(database):
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            premium_should_sync=True,
            include_crypto2crypto=True,
            ui_floating_precision=1,
            taxfree_after_period=1,
            include_gas_costs=True,
            balance_save_frequency=24,
            date_display_format='%d/%m/%Y %H:%M:%S %z',
            submit_usage_analytics=False,
            mcp_privacy_mode='strict',
        ))
        res = database.get_settings(cursor)

    assert isinstance(res.version, int)
    assert res.version == ROTKEHLCHEN_DB_VERSION
    assert isinstance(res.last_write_ts, int)
    assert isinstance(res.premium_should_sync, bool)
    assert res.premium_should_sync is True
    assert isinstance(res.include_crypto2crypto, bool)
    assert res.include_crypto2crypto is True
    assert isinstance(res.ui_floating_precision, int)
    assert res.ui_floating_precision == 1
    assert isinstance(res.taxfree_after_period, int)
    assert res.taxfree_after_period == 1
    assert isinstance(res.balance_save_frequency, int)
    assert res.balance_save_frequency == 24
    assert isinstance(res.main_currency, Asset)
    assert res.main_currency == DEFAULT_TESTS_MAIN_CURRENCY
    assert isinstance(res.date_display_format, str)
    assert res.date_display_format == '%d/%m/%Y %H:%M:%S %z'
    assert isinstance(res.submit_usage_analytics, bool)
    assert res.submit_usage_analytics is False
    assert res.mcp_privacy_mode == 'strict'
    assert isinstance(res.active_modules, tuple)
    assert res.active_modules == DEFAULT_ACTIVE_MODULES
    assert isinstance(res.frontend_settings, str)
    assert res.frontend_settings == ''
    assert isinstance(res.oracle_penalty_threshold_count, int)
    assert res.oracle_penalty_threshold_count == DEFAULT_ORACLE_PENALTY_THRESHOLD_COUNT
    assert isinstance(res.oracle_penalty_duration, int)
    assert res.oracle_penalty_duration == DEFAULT_ORACLE_PENALTY_DURATION


def test_key_value_cache_entry_types(database):
    with database.user_write() as cursor:
        for db_cache in (
            DBCacheStatic.LAST_BALANCE_SAVE,
            DBCacheStatic.LAST_DATA_UPLOAD_TS,
            DBCacheStatic.LAST_EVM_ACCOUNTS_DETECT_TS,
        ):
            database.set_static_cache(write_cursor=cursor, name=db_cache, value=123)
        cache = database.get_cache_for_api(cursor)
        default_value = database.get_static_cache(cursor=cursor, name=DBCacheStatic.LAST_DATA_UPDATES_TS)  # noqa: E501
    assert isinstance(cache[DBCacheStatic.LAST_BALANCE_SAVE.value], int)
    assert isinstance(cache[DBCacheStatic.LAST_DATA_UPLOAD_TS.value], int)
    assert (
        cache[DBCacheStatic.LAST_BALANCE_SAVE.value] ==
        cache[DBCacheStatic.LAST_DATA_UPLOAD_TS.value] == 123
    )
    assert default_value is None


def test_get_static_caches(database):
    with database.user_write() as cursor:
        database.set_static_cache(
            write_cursor=cursor,
            name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            value=(last_processing_ts := Timestamp(123)),
        )
        database.set_static_cache(
            write_cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            value=(stale_from_ts := '456'),
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(
            cursor=cursor,
            names=(
                DBCacheStatic.STALE_BALANCES_FROM_TS,
                DBCacheStatic.LAST_DATA_UPDATES_TS,
                DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
            ),
        ) == (stale_from_ts, None, last_processing_ts)


def test_cost_basis_static_caches(database):
    """The stale markers and the progress of a pass are stored as strings, like the balance
    markers they mirror, and the last processing marker as a timestamp."""
    names = (
        DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS,
        DBCacheStatic.COST_BASIS_PASS_PROCESSED_TS,
        DBCacheStatic.COST_BASIS_PASS_MODIFICATION_TS,
        DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
    )
    values = ('456', '789', '1000', '0', Timestamp(123))
    with database.user_write() as write_cursor:
        for name, value in zip(names, values, strict=True):
            database.set_static_cache(write_cursor=write_cursor, name=name, value=value)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_caches(cursor=cursor, names=names) == values
        assert isinstance(database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS,
        ), int)


def test_balance_save_frequency_check(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    # should_save_balances reads balance_save_frequency from CachedSettings, so initialize it
    # from the DB here (DataHandler.unlock does not, unlike the full Rotkehlchen.unlock_user).
    with data.db.conn.read_ctx() as cursor:
        CachedSettings().initialize(data.db.get_settings(cursor))

    now = int(time.time())
    data_save_ts = now - 24 * 60 * 60 + 20
    with data.db.user_write() as cursor:
        data.db.add_multiple_location_data(cursor, [LocationData(
            time=data_save_ts, location=LOCATION_KRAKEN, usd_value='1500',  # pylint: disable=no-member
        )])

        assert not data.db.should_save_balances(cursor)
        data.db.set_settings(cursor, ModifiableDBSettings(balance_save_frequency=5))
        assert data.db.should_save_balances(cursor)

        last_save_ts = data.db.get_last_balance_save_time(cursor)
        assert last_save_ts == data_save_ts
    data.logout()


def test_sqlcipher_detect_version():
    class QueryMock:
        def __init__(self, version):
            self.version = version

        def fetchone(self):
            return (self.version,)

    class ConnectionMock:
        def __init__(self, version):
            self.version = version

        def execute(self, command):  # pylint: disable=unused-argument
            return QueryMock(self.version)

        def close(self):
            pass

        def set_progress_handler(self, a, b) -> None:
            pass

    with patch('sqlcipher3.dbapi2.connect') as sql_mock:
        sql_mock.return_value = ConnectionMock('4.0.0 community')
        assert detect_sqlcipher_version() == 4
        sql_mock.return_value = ConnectionMock('4.0.1 something')
        assert detect_sqlcipher_version() == 4
        sql_mock.return_value = ConnectionMock('4.9.12 somethingelse')
        assert detect_sqlcipher_version() == 4

        sql_mock.return_value = ConnectionMock('5.10.13 somethingelse')
        assert detect_sqlcipher_version() == 5

        sql_mock.return_value = ConnectionMock('3.1.15 somethingelse')
        assert detect_sqlcipher_version() == 3

        sql_mock.return_value = ConnectionMock('no version')
        with pytest.raises(ValueError):
            detect_sqlcipher_version()


ASSET_BALANCES = [
    DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1451606400),
        asset=A_USD,
        amount=FVal('10'),
        usd_value=FVal('10'),
    ), DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1451606401),
        asset=A_ETH,
        amount=FVal('2'),
        usd_value=FVal('1.7068'),
    ), DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1465171200),
        asset=A_USD,
        amount=FVal('500'),
        usd_value=FVal('500'),
    ), DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1465171201),
        asset=A_ETH,
        amount=FVal('10'),
        usd_value=FVal('123'),
    ), DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1485907200),
        asset=A_USD,
        amount=FVal('350'),
        usd_value=FVal('350'),
    ), DBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1485907201),
        asset=A_ETH,
        amount=FVal('25'),
        usd_value=FVal('249.5'),
    ), DBAssetBalance(
        category=BalanceType.LIABILITY,
        time=Timestamp(1485907201),
        asset=A_ETH,
        amount=FVal('1'),
        usd_value=FVal('9.98'),
    ), DBAssetBalance(
        category=BalanceType.LIABILITY,
        time=Timestamp(1485907201),
        asset=A_DAI,
        amount=FVal('10'),
        usd_value=FVal('10.11'),
    ),
]


def test_query_timed_balances(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    with data.db.user_write() as cursor:
        data.db.set_settings(cursor, settings=ModifiableDBSettings(infer_zero_timed_balances=True))
        data.db.add_multiple_balances(cursor, ASSET_BALANCES)
        result = data.db.query_timed_balances(
            cursor=cursor,
            asset=A_USD,
            balance_type=BalanceType.ASSET,
            from_ts=1451606401,
            to_ts=1485907100,
        )
        assert len(result) == 2  # 1 from db + 1 inferred
        assert result[0].time == 1465171200
        assert result[0].category == BalanceType.ASSET
        assert result[0].amount == FVal('500')
        assert result[0].usd_value == FVal('500')

        all_data = data.db.query_timed_balances(
            cursor=cursor,
            asset=A_ETH,
            balance_type=BalanceType.ASSET,
            from_ts=1451606300,
            to_ts=1485907000,
        )
        assert len(all_data) == 3  # 2 from db + 1 inferred
        result = [x for x in all_data if x.amount != ZERO]
        assert len(result) == 2
        assert result[0].time == 1451606401
        assert result[0].category == BalanceType.ASSET
        assert result[0].amount == FVal('2')
        assert result[0].usd_value == FVal('1.7068')
        assert result[1].time == 1465171201
        assert result[1].category == BalanceType.ASSET
        assert result[1].amount == FVal('10')
        assert result[1].usd_value == FVal('123')

        all_data = data.db.query_timed_balances(cursor, A_ETH, balance_type=BalanceType.ASSET)
        assert len(all_data) == 5  # 3 from db + 2 inferred
        result = [x for x in all_data if x.amount != ZERO]
        assert len(result) == 3
        result = data.db.query_timed_balances(cursor, A_ETH, balance_type=BalanceType.LIABILITY)

    assert len(result) == 1
    assert result[0].time == 1485907201
    assert result[0].category == BalanceType.LIABILITY
    assert result[0].amount == FVal('1')
    assert result[0].usd_value == FVal('9.98')
    data.logout()


def test_query_collection_timed_balances(data_dir, username, sql_vm_instructions_cb):
    """Make sure that the collection timed balances get combined and sorted properly"""
    msg_aggregator = MessagesAggregator()
    a_ousdc = Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607')
    asset_balances = [
        DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1451606400),
            asset=A_USDC,
            amount=FVal('10'),
            usd_value=FVal('10'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1451606400),
            asset=a_ousdc,
            amount=FVal('10'),
            usd_value=FVal('10'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1461606400),
            asset=A_USDC,
            amount=FVal('20'),
            usd_value=FVal('20'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1461606400),
            asset=a_ousdc,
            amount=FVal('20'),
            usd_value=FVal('20'),
        ),
    ]
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    with data.db.user_write() as cursor:
        data.db.set_settings(cursor, settings=ModifiableDBSettings(infer_zero_timed_balances=True))
        data.db.add_multiple_balances(cursor, asset_balances)
        result = data.db.query_collection_timed_balances(
            cursor=cursor,
            collection_id=36,  # USDC collection
        )

    assert result == [SingleDBAssetBalance(
        time=Timestamp(1451606400),
        category=BalanceType.ASSET,
        usd_value=FVal(20),
        amount=FVal(20),
    ), SingleDBAssetBalance(
        category=BalanceType.ASSET,
        time=Timestamp(1461606400),
        amount=FVal(40),
        usd_value=FVal(40),
    )]
    data.logout()


@pytest.mark.parametrize('db_settings', [{'infer_zero_timed_balances': True}])
def test_query_collection_timed_balances_scans_once(database):
    """The zero-inference timed_balances scans depend only on the time range, not the asset,
    so for a collection they must be computed once and reused - not re-scanned per asset."""
    a_ousdc = Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607')
    asset_balances = [
        DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1451606400 + i * 10000000),
            asset=asset,
            amount=FVal('10'),
            usd_value=FVal('10'),
        )
        for i in range(3)
        for asset in (A_USDC, a_ousdc)
    ]
    with database.user_write() as cursor:
        database.add_multiple_balances(cursor, asset_balances)
        with (
            patch.object(
                database,
                '_count_distinct_balance_timestamps',
                wraps=database._count_distinct_balance_timestamps,
            ) as count_mock,
            patch.object(
                database,
                '_query_balance_timestamps_and_categories',
                wraps=database._query_balance_timestamps_and_categories,
            ) as scan_mock,
        ):
            database.query_collection_timed_balances(cursor=cursor, collection_id=36)

    # 2 assets in the collection, but each asset-independent scan must run exactly once
    assert count_mock.call_count == 1
    assert scan_mock.call_count == 1


def test_timed_balances_inferred_zero_balances(data_dir, username, sql_vm_instructions_cb):
    """
    Test that zero balance entries are inferred properly. (So that the chart in the frontend
    can properly show zero balance periods: https://github.com/rotki/rotki/issues/2822)
    """
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    asset = BalanceType.ASSET.serialize_for_db()
    liability = BalanceType.LIABILITY.serialize_for_db()

    timed_balance_entries = [
        (1514841100, 'ETH', '2', '0', asset),
        (1514851200, 'ETH', '2', '0', liability),
        (1514937600, 'BTC', '1', '0', asset),
        (1514937700, 'BTC', '1', '0', asset),
        (1514937800, 'BTC', '1', '0', asset),
        (1514937900, 'ETH', '3', '0', asset),
        (1514938000, 'BTC', '3', '0', asset),
        (1514938100, 'BTC', '1', '0', asset),
    ]

    with data.db.user_write() as write_cursor:
        data.db.set_settings(write_cursor, settings=ModifiableDBSettings(infer_zero_timed_balances=True))  # noqa: E501
        write_cursor.executemany(
            'INSERT INTO timed_balances(timestamp, currency, amount, usd_value, category) '
            'VALUES (?,?,?,?,?)',
            timed_balance_entries,
        )

        all_data = data.db.query_timed_balances(  # sorted by time in ascending order
            cursor=write_cursor,
            asset=A_ETH,
            balance_type=BalanceType.ASSET,
        )
        assert len(all_data) == 6  # 2 from db + 4 inferred zeros
        assert all_data[0].time == 1514841100
        assert all_data[0].amount == FVal('2')
        assert all_data[1].time == 1514851200
        assert all_data[1].amount == ZERO
        assert all_data[2].time == 1514937800
        assert all_data[2].amount == ZERO
        assert all_data[3].time == 1514937900
        assert all_data[3].amount == FVal('3')
        assert all_data[4].time == 1514938000
        assert all_data[4].amount == ZERO
        assert all_data[5].time == 1514938100
        assert all_data[5].amount == ZERO

        # Retest another case
        write_cursor.execute('DELETE FROM timed_balances')

        timed_balance_entries = [
            (1514841100, 'BTC', '1', '0', asset),
            (1514841100, 'ETC', '10', '0', asset),
            (1514842100, 'ETH', '2', '0', asset),
            (1514842100, 'BTC', '1', '0', asset),
            (1514843100, 'ETH', '2', '0', asset),
            (1514844100, 'BTC', '2', '0', asset),
            (1514845100, 'BTC', '2', '0', asset),
            (1514846100, 'BTC', '2', '0', asset),
            (1514847100, 'ETH', '2', '0', asset),
            (1514848100, 'BTC', '1', '0', asset),
            (1514848100, 'LTC', '5', '0', asset),
            (1514849100, 'BTC', '1', '0', asset),
        ]

        write_cursor.executemany(
            'INSERT INTO timed_balances(timestamp, currency, amount, usd_value, category) '
            'VALUES (?,?,?,?,?)',
            timed_balance_entries,
        )

        all_data = data.db.query_timed_balances(  # sorted by time in ascending order
            cursor=write_cursor,
            asset=A_ETH,
            balance_type=BalanceType.ASSET,
        )
        assert len(all_data) == 7  # 3 from db + 4 inferred zeros
        assert all_data[2].amount == ZERO
        assert all_data[2].time == 1514844100
        assert all_data[3].amount == ZERO
        assert all_data[3].time == 1514846100
        assert all_data[5].amount == ZERO
        assert all_data[5].time == 1514848100
        assert all_data[6].amount == ZERO
        assert all_data[6].time == 1514849100

        # Test a case with ssf_graph_multiplier on
        write_cursor.execute('DELETE FROM timed_balances')
        data.db.set_settings(write_cursor, settings=ModifiableDBSettings(treat_eth2_as_eth=True))
        data.db.set_settings(write_cursor, settings=ModifiableDBSettings(ssf_graph_multiplier=2))

        timed_balance_entries = [
            (1659748923, 'ETH', '2', '0', asset),
            (1659748923, 'ETH2', '10', '0', asset),
            # 312 timestamps with 0 balances will be added here due to the ssf_graph_multiplier
            (1686821381, 'ETH', '2', '0', asset),
            (1686821381, 'BTC', '1', '0', asset),
            (1686821381, 'LTC', '5', '0', asset),
            (1686822381, 'LTC', '5', '0', asset),  # inferred 0
            (1686823381, 'LTC', '5', '0', asset),
            (1686824381, 'LTC', '5', '0', asset),  # inferred 0
            (1686825013, 'ETH', '2', '0', asset),
            (1686825081, 'ETH', '2', '0', asset),
            (1686827028, 'ETH', '2', '0', asset),
        ]

        write_cursor.executemany(
            'INSERT INTO timed_balances(timestamp, currency, amount, usd_value, category) '
            'VALUES (?,?,?,?,?)',
            timed_balance_entries,
        )

        all_data = data.db.query_timed_balances(  # sorted by time in ascending order
            cursor=write_cursor,
            asset=A_ETH,
            balance_type=BalanceType.ASSET,
        )
    assert len(all_data) == 319  # 5 from db + 312 ssf_graph_multiplier zeros + 2 inferred zeros
    data.logout()


def test_query_owned_assets(data_dir, username, sql_vm_instructions_cb):
    """Test the get_owned_assets with also an unknown asset in the DB"""
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    with data.db.user_write() as cursor:
        balances = deepcopy(ASSET_BALANCES)
        balances.extend([
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=Timestamp(1488326400),
                asset=A_BTC,
                amount=ONE,
                usd_value=FVal('1222.66'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=Timestamp(1489326500),
                asset=A_XMR,
                amount=FVal(2),
                usd_value=FVal('33.8'),
            ),
        ])
        data.db.add_multiple_balances(cursor, balances)

        # also make sure that assets from trades are included
        DBHistoryEvents(data.db).add_history_events(
            write_cursor=cursor,
            history=[
                *create_swap_events(
                    timestamp=TimestampMS(1),
                    location=LOCATION_EXTERNAL,
                    spend=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    receive=AssetAmount(asset=A_ETH, amount=FVal('0.1')),
                    fee=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    group_identifier='trade1',
                ), *create_swap_events(
                    timestamp=TimestampMS(99),
                    location=LOCATION_EXTERNAL,
                    spend=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    receive=AssetAmount(asset=A_ETH, amount=FVal('0.1')),
                    fee=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    group_identifier='trade2',
                ), *create_swap_events(
                    timestamp=TimestampMS(1),
                    location=LOCATION_EXTERNAL,
                    spend=AssetAmount(asset=A_SDT2, amount=FVal('0.1')),
                    receive=AssetAmount(asset=A_SDC, amount=FVal('0.1')),
                    fee=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    group_identifier='trade3',
                ), *create_swap_events(
                    timestamp=TimestampMS(1),
                    location=LOCATION_EXTERNAL,
                    spend=AssetAmount(asset=A_1INCH, amount=FVal('0.1')),
                    receive=AssetAmount(asset=A_SUSHI, amount=FVal('0.1')),
                    fee=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    group_identifier='trade4',
                ), *create_swap_events(
                    timestamp=TimestampMS(3),
                    location=LOCATION_EXTERNAL,
                    spend=AssetAmount(asset=A_1INCH, amount=FVal('0.1')),
                    receive=AssetAmount(asset=A_SUSHI, amount=FVal('0.1')),
                    fee=AssetAmount(asset=A_BTC, amount=FVal('0.1')),
                    group_identifier='trade5',
                ),
            ])

    with data.db.conn.read_ctx() as cursor:
        assets_list = data.db.query_owned_assets(cursor)
    assert set(assets_list) == {A_USD, A_ETH, A_BTC, A_XMR, A_SDC, A_SDT2, A_SUSHI, A_1INCH}
    assert all(isinstance(x, Asset) for x in assets_list)
    warnings = consume_warnings(data.db.msg_aggregator)
    assert len(warnings) == 0
    data.logout()


def test_get_latest_location_value_distribution(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    add_starting_balances(data)
    distribution = data.db.get_latest_location_value_distribution()
    assert len(distribution) == 5
    assert all(entry.time == Timestamp(1491607800) for entry in distribution)
    assert {x.location: x.usd_value for x in distribution} == {
        'kraken': '2000',
        'poloniex': '100',
        'total': '10700.5',
        'banks': '10000',
        'blockchain': '200000',
    }
    data.logout()


def test_get_latest_asset_value_distribution(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    balances = add_starting_balances(data)

    assets = data.db.get_latest_asset_value_distribution()
    assert len(assets) == 4
    # Make sure they are sorted by usd value
    assert assets[0] == balances[1]
    assert assets[1] == balances[0]
    assert FVal(assets[0].usd_value) > FVal(assets[1].usd_value)
    assert assets[2] == balances[3]
    assert FVal(assets[1].usd_value) > FVal(assets[2].usd_value)
    assert assets[3] == balances[2]
    assert FVal(assets[2].usd_value) > FVal(assets[3].usd_value)

    # test that ignored assets are not ignored in the value distribution by location
    success, already = data.add_ignored_assets([A_BTC])
    assert success == {A_BTC}
    assert len(already) == 0
    assets = data.db.get_latest_asset_value_distribution()
    assert len(assets) == 3
    assert FVal(assets[0].usd_value) > FVal(assets[1].usd_value)
    assert FVal(assets[1].usd_value) > FVal(assets[2].usd_value)
    data.logout()


def test_get_netvalue_data(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    add_starting_balances(data)

    times, values = data.db.get_netvalue_data(Timestamp(0))
    assert len(times) == 3
    assert times[0] == 1451606400
    assert times[1] == 1461606500
    assert times[2] == 1491607800
    assert len(values) == 3
    assert values[0] == '1500'
    assert values[1] == '4500'
    assert values[2] == '10700.5'
    data.logout()


def test_get_netvalue_data_from_date(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    add_starting_balances(data)

    times, values = data.db.get_netvalue_data(Timestamp(1491607800))
    assert len(times) == 1
    assert times[0] == 1491607800
    assert len(values) == 1
    assert values[0] == '10700.5'
    data.logout()


def test_get_netvalue_without_nfts(data_dir, username, sql_vm_instructions_cb):
    """
    Test that the netvalue in a range of time is correctly queried with and without NFTs
    counted in the total.
    """
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    add_starting_nfts(data)
    start_ts = Timestamp(1488326400)

    times, values = data.db.get_netvalue_data(start_ts)
    assert len(times) == 4
    assert len(values) == 4
    assert values[0] == '3000'
    assert values[3] == '5500'

    times, values = data.db.get_netvalue_data(
        from_ts=start_ts,
        include_nfts=False,
    )
    assert len(times) == 4
    assert len(values) == 4
    assert values[0] == '2000'
    assert values[2] == '3000'
    assert values[3] == '4500'
    data.logout()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_get_netvalue_without_nfts_uses_exact_prefix(
        data_dir,
        username,
        sql_vm_instructions_cb,
):
    """Assets which only match the old SQL LIKE wildcard pattern are not NFTs."""
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.user_write() as write_cursor:
        write_cursor.execute('INSERT INTO assets(identifier) VALUES(?)', ('AnftXfoo',))
        write_cursor.execute(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES(?, ?, ?, ?, ?)',
            (
                BalanceType.ASSET.serialize_for_db(),  # pylint: disable=no-member
                (timestamp := Timestamp(1488326400)),
                'AnftXfoo',
                '1',
                '250',
            ),
        )
        data.db.add_multiple_location_data(write_cursor, [LocationData(
            time=timestamp,
            location=LOCATION_TOTAL,  # pylint: disable=no-member
            usd_value='250',
        )])

    assert data.db.get_netvalue_data(timestamp, include_nfts=False) == ([timestamp], ['250'])
    data.logout()


@pytest.mark.parametrize(('category', 'first', 'second', 'total'), [
    (BalanceType.ASSET, '0.1', '0.2', '200.3'),
    (BalanceType.LIABILITY, '125.10', '49.80', '25.10'),
    (BalanceType.ASSET, '10000000000000001', '0.25', '10000000000000201.25'),
    (BalanceType.ASSET, '0.1', 'NaN', '200.1'),  # a non-finite price from an imported CSV
])
def test_netvalue_ignored_positions_keep_exact_remainder(
        database: DBHandler,
        category: BalanceType,
        first: str,
        second: str,
        total: str,
) -> None:
    """Ignoring two positions leaves the third at exactly $200 under either NFT setting."""
    manager = '0xC36442b4a4522E871399CD717aBDD847Ab11FE88'
    tokens = [f'eip155:1/erc721:{manager}/{i}' for i in range(3)]
    with database.user_write() as cursor:
        database.add_asset_identifiers(cursor, tokens)
        cursor.executemany(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES(?, 100, ?, 1, ?)',
            [
                (BalanceType.ASSET.serialize_for_db(), tokens[0], '200'),
                (category.serialize_for_db(), tokens[1], first),
                (category.serialize_for_db(), tokens[2], second),
            ],
        )
        database.add_multiple_location_data(cursor, [LocationData(
            time=Timestamp(100), location=LOCATION_TOTAL, usd_value=total,
        )])
        for i in (1, 2):
            database.add_to_ignored_assets(cursor, Asset(f'_nft_{manager}_{i}'))

    for include_nfts in (False, True):
        assert database.get_netvalue_data(Timestamp(100), include_nfts) == ([100], ['200'])


def test_get_netvalue_with_liquidity_positions(database: DBHandler) -> None:
    """The NFT setting affects collectibles only. An ignored position is still excluded."""
    positions = (
        'eip155:1/erc721:0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e/7',
        '_nft_0xC36442b4a4522E871399CD717aBDD847Ab11FE88_8',
        'eip155:8453/erc721:0x827922686190790b37229fd06084350E74485b72/9',
        'eip155:10/erc721:0x416b433906b1B72FA758e166e239c43d68dC6F29/10',
        'eip155:137/erc721:0x8eF88E4c7CfbbaC1C163f7eddd4B578792201de6/11',
        'eip155:8453/erc721:0x84715977598247125C3D6E2e85370d1F6fDA1eaF/12',
    )
    # The same address on a different chain does not identify a position manager.
    ordinary = 'eip155:1/erc721:0x827922686190790b37229fd06084350E74485b72/9'
    with database.user_write() as cursor:
        database.add_asset_identifiers(cursor, [*positions, ordinary])
        cursor.executemany(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES(?, ?, ?, 1, 100)',
            [(BalanceType.ASSET.serialize_for_db(), 100, asset)
             for asset in (*positions, ordinary)],
        )
        database.add_multiple_location_data(cursor, [LocationData(
            time=Timestamp(100), location=LOCATION_TOTAL, usd_value='700',
        )])
        cursor.execute(
            "INSERT INTO multisettings(name, value) VALUES('ignored_asset', ?)",
            ('_nft_0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e_7',),
        )

    assert database.get_netvalue_data(Timestamp(100), include_nfts=True) == ([100], ['600'])
    assert database.get_netvalue_data(Timestamp(100), include_nfts=False) == ([100], ['500'])


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_get_netvalue_without_nfts_excludes_token_nfts(
        data_dir,
        username,
        sql_vm_instructions_cb,
):
    """Test that get_netvalue_data with include_nfts=False excludes all NFT forms:
    - _nft_* (legacy NFT directive)
    - eip155:*/erc721:* (canonical EVM ERC721)
    - eip155:*/erc1155:* (canonical EVM ERC1155)
    - solana/nft:* (Solana SPL NFT)
    while keeping fungible tokens (including ERC20 tokens) and non-EVM identifiers
    that might contain `/erc721:`.
    """
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    timestamp = Timestamp(1488326400)

    legacy_nft = '_nft_pickle'
    erc721_nft = 'eip155:1/erc721:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1'
    polygon_erc721_nft = 'eip155:137/erc721:0x701a038Af4bD0fc9b69A829DdcB64049e307c62D/42'
    solana_nft = 'solana/nft:HFQ4rcivJ4PnY5EWDFJigoDACNEEUfFP2eexTKCJ4VzF'
    erc1155_nft = 'eip155:1/erc1155:0x495f947276749Ce646f68AC8c248420045cb7b5e/7'
    erc20_token = 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'
    unrelated_non_evm_asset = 'other_chain/erc721:not_an_evm_nft'

    with data.db.user_write() as write_cursor:
        data.db.add_asset_identifiers(write_cursor, [
            A_BTC.identifier,
            legacy_nft,
            erc721_nft,
            polygon_erc721_nft,
            erc1155_nft,
            solana_nft,
            erc20_token,
            unrelated_non_evm_asset,
        ])
        data.db.add_multiple_balances(write_cursor, [
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=A_BTC,
                amount=FVal('1'),
                usd_value=FVal('1000'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(legacy_nft),
                amount=FVal('1'),
                usd_value=FVal('1000'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(erc721_nft),
                amount=FVal('1'),
                usd_value=FVal('1500'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(polygon_erc721_nft),
                amount=FVal('1'),
                usd_value=FVal('500'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(erc1155_nft),
                amount=FVal('3'),
                usd_value=FVal('300'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(solana_nft),
                amount=FVal('1'),
                usd_value=FVal('1000'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(erc20_token),
                amount=FVal('500'),
                usd_value=FVal('500'),
            ),
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=timestamp,
                asset=Asset(unrelated_non_evm_asset),
                amount=FVal('200'),
                usd_value=FVal('200'),
            ),
        ])
        data.db.add_multiple_location_data(write_cursor, [LocationData(
            time=timestamp,
            location=LOCATION_TOTAL,  # pylint: disable=no-member
            usd_value='6000',
        )])

    # With include_nfts=True, all assets are included in net value
    assert data.db.get_netvalue_data(timestamp, include_nfts=True) == ([timestamp], ['6000'])
    # With include_nfts=False:
    # - legacy NFT (1000), Ethereum ERC721 (1500), Polygon ERC721 (500),
    #   ERC1155 (300) and Solana NFT (1000) are excluded
    # - A_BTC (1000), erc20_token (500), and unrelated_non_evm_asset (200) are kept
    # Net value = 6000 - (1000 + 1500 + 500 + 300 + 1000) = 1700 (1000 + 500 + 200)
    assert data.db.get_netvalue_data(timestamp, include_nfts=False) == ([timestamp], ['1700'])
    data.logout()


def test_get_netvalue_data_with_ignored_assets(data_dir, username, sql_vm_instructions_cb):
    """Test that ignored assets are subtracted from the stored snapshot totals at query time.

    Regression test for https://github.com/rotki/rotki/issues/12764 where the net value graph
    kept showing the value of an asset that the user had already ignored. The subtraction has
    to happen when reading, so that unignoring the asset brings the value back.
    """
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.user_write() as write_cursor:
        data.db.add_multiple_balances(write_cursor, [DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1488326400),
            asset=A_BTC,
            amount=FVal('1'),
            usd_value=FVal('1000'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1488326400),
            asset=A_ETH,
            amount=FVal('10'),
            usd_value=FVal('500'),
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=Timestamp(1488326400),
            asset=A_EUR,
            amount=FVal('100'),
            usd_value=FVal('100'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1488426400),
            asset=A_BTC,
            amount=FVal('1'),
            usd_value=FVal('1200'),
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=Timestamp(1488426400),
            asset=A_ETH,
            amount=FVal('10'),
            usd_value=FVal('600'),
        )])
        data.db.add_multiple_location_data(write_cursor, [LocationData(
            time=Timestamp(1488326400),
            location=LOCATION_TOTAL,  # pylint: disable=no-member
            usd_value='1400',  # 1000 + 500 - 100 of liability
        ), LocationData(
            time=Timestamp(1488426400),
            location=LOCATION_TOTAL,  # pylint: disable=no-member
            usd_value='1800',
        )])

    assert data.db.get_netvalue_data(Timestamp(0)) == (
        [1488326400, 1488426400], ['1400', '1800'],
    )
    with data.db.user_write() as write_cursor:  # ignoring an asset removes it from the totals
        data.db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_ETH)

    assert data.db.get_netvalue_data(Timestamp(0)) == (
        [1488326400, 1488426400], ['900', '1200'],
    )
    with data.db.user_write() as write_cursor:  # an ignored liability adds back to the total
        data.db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_EUR)

    assert data.db.get_netvalue_data(Timestamp(0)) == (
        [1488326400, 1488426400], ['1000', '1200'],
    )
    with data.db.user_write() as write_cursor:  # unignoring restores the original totals
        data.db.remove_from_ignored_assets(write_cursor=write_cursor, asset=A_ETH)
        data.db.remove_from_ignored_assets(write_cursor=write_cursor, asset=A_EUR)

    assert data.db.get_netvalue_data(Timestamp(0)) == (
        [1488326400, 1488426400], ['1400', '1800'],
    )
    data.logout()


def test_get_netvalue_data_with_ignored_nft(data_dir, username, sql_vm_instructions_cb):
    """Test that an ignored NFT is only subtracted once when NFTs are also excluded"""
    data = DataHandler(data_dir, MessagesAggregator(), sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    add_starting_nfts(data)
    with data.db.user_write() as write_cursor:
        data.db.add_to_ignored_assets(write_cursor=write_cursor, asset=Asset('_nft_pickle'))

    start_ts = Timestamp(1488326400)
    assert data.db.get_netvalue_data(start_ts)[1] == ['2000', '3000', '3000', '4500']
    assert data.db.get_netvalue_data(
        from_ts=start_ts,
        include_nfts=False,
    )[1] == ['2000', '3000', '3000', '4500']
    data.logout()


def test_add_margin_positions(data_dir, username, caplog, sql_vm_instructions_cb):
    """Test that adding and retrieving margin positions from the DB works fine.

    Also duplicates should be ignored and an error returned
    """
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    margin1 = MarginPosition(
        location=LOCATION_BITMEX,
        open_time=1451606400,
        close_time=1451616500,
        profit_loss=FVal('1.0'),
        pl_currency=A_BTC,
        fee=FVal('0.01'),
        fee_currency=A_EUR,
        link='',
        notes='',
    )
    margin2 = MarginPosition(
        location=LOCATION_BITMEX,
        open_time=1451626500,
        close_time=1451636500,
        profit_loss=FVal('0.5'),
        pl_currency=A_BTC,
        fee=FVal('0.01'),
        fee_currency=A_EUR,
        link='',
        notes='',
    )
    margin3 = MarginPosition(
        location=LOCATION_POLONIEX,
        open_time=1452636501,
        close_time=1459836501,
        profit_loss=FVal('2.5'),
        pl_currency=A_BTC,
        fee=FVal('0.01'),
        fee_currency=A_EUR,
        link='',
        notes='',
    )

    # Add and retrieve the first 2 margins. All should be fine.
    with data.db.user_write() as cursor:
        data.db.add_margin_positions(cursor, [margin1, margin2])
        errors = consume_errors(msg_aggregator)
        warnings = consume_warnings(msg_aggregator)
        assert len(errors) == 0
        assert len(warnings) == 0
        returned_margins = data.db.get_margin_positions(cursor)
        assert returned_margins == [margin1, margin2]

        # Add the last 2 margins. Since margin2 already exists in the DB it should be
        # ignored and a warning should be logged
        data.db.add_margin_positions(cursor, [margin2, margin3])
        assert (
            'Did not add "Margin position with id 0a57acc1f4c09da0f194c59c4cd240e6'
            '8e2d36e56c05b3f7115def9b8ee3943f'
        ) in caplog.text
        returned_margins = data.db.get_margin_positions(cursor)
        assert returned_margins == [margin1, margin2, margin3]
    data.logout()


@pytest.mark.parametrize('ethereum_accounts', [[]])
def test_non_checksummed_eth_account_in_db(database, caplog):
    """
    Regression test for  https://github.com/rotki/rotki/issues/519

    This is a test for an occasion that should not happen in a normal run.
    Only if the user manually edits the DB and modifies a blockchain account
    to be non-checksummed then this scenario will happen.

    This test verifies that the user is warned and the address is skipped.
    """
    # Manually enter three blockchain ETH accounts one of which is only valid
    cursor = database.conn.cursor()
    valid_address = '0x9531C059098e3d194fF87FebB587aB07B30B1306'
    non_checksummed_address = '0xe7302e6d805656cf37bd6839a977fe070184bf45'
    invalid_address = 'dsads'
    cursor.executemany(
        'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
        (
            ('ETH', non_checksummed_address),
            ('ETH', valid_address),
            ('ETH', invalid_address)),
    )
    database.conn.commit()

    blockchain_accounts = database.get_blockchain_accounts(cursor)
    eth_accounts = blockchain_accounts.eth
    assert len(eth_accounts) == 1
    assert eth_accounts[0] == valid_address
    errors = consume_errors(database.msg_aggregator)
    warnings = consume_warnings(database.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 2  # one problem sent twice, held once with its newest sentence
    for address in (non_checksummed_address, invalid_address):
        assert any(f'Invalid ETH account in DB: {address}' in line for line in caplog.messages)


def test_can_unlock_db_with_disabled_taxfree_after_period(data_dir, username, sql_vm_instructions_cb):  # noqa: E501
    """Test that with taxfree_after_period being empty the DB can be opened

    Regression test for https://github.com/rotki/rotki/issues/587
    """
    # Set the setting
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.user_write() as cursor:
        data.db.set_settings(cursor, ModifiableDBSettings(taxfree_after_period=-1))

    # now relogin and check that no exception is thrown
    del data
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=False, resume_from_backup=False)
    with data.db.conn.read_ctx() as cursor:
        settings = data.db.get_settings(cursor)
    assert settings.taxfree_after_period is None
    data.logout()


def test_timed_balances_primary_key_works(user_data_dir, sql_vm_instructions_cb):
    """
    Test that adding two timed_balances with the same primary key
    i.e (time, currency, category) fails.
    """
    msg_aggregator = MessagesAggregator()
    db = DBHandler(
        user_data_dir=user_data_dir,
        password='123',
        msg_aggregator=msg_aggregator,
        initial_settings=None,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        resume_from_backup=False,
    )
    balances = [
        DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_BTC,
            amount='1.0',
            usd_value='8500',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_BTC,
            amount='1.1',
            usd_value='9100',
        ),
    ]

    with pytest.raises(InputError) as exc_info, db.user_write() as cursor:
        db.add_multiple_balances(cursor, balances)
    assert exc_info.errisinstance(InputError)
    assert 'Adding timed_balance failed' in str(exc_info.value)

    with db.user_write() as cursor:
        balances = db.query_timed_balances(cursor, asset=A_BTC, balance_type=BalanceType.ASSET)
        assert len(balances) == 0
        balances = [
            DBAssetBalance(
                category=BalanceType.ASSET,
                time=1590676728,
                asset=A_ETH,
                amount='1.0',
                usd_value='8500',
            ), DBAssetBalance(
                category=BalanceType.LIABILITY,
                time=1590676728,
                asset=A_ETH,
                amount='1.1',
                usd_value='9100',
            ),
        ]
        db.add_multiple_balances(cursor, balances)
    assert len(balances) == 2
    db.logout()


@pytest.mark.parametrize('db_settings', [{'treat_eth2_as_eth': True}])
def test_timed_balances_treat_eth2_as_eth(database):
    """
    Test that the setting to treat eth2 as eth calculates correctly the
    ETH2 + ETH values for graphs
    """
    balances = [
        DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_ETH,
            amount='1.0',
            usd_value='4000',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_ETH2,
            amount='0.4',
            usd_value='5000',
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=1590676729,
            asset=A_ETH2,
            amount='0.3',
            usd_value='2000',
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=1590676829,
            asset=A_ETH,
            amount='0.3',
            usd_value='2001',
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=1590677829,
            asset=A_ETH,
            amount='0.8',
            usd_value='1000',
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=1590677829,
            asset=A_ETH2,
            amount='0.5',
            usd_value='2000',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590777829,
            asset=A_ETH2,
            amount='0.5',
            usd_value='2000',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590877829,
            asset=A_BTC,
            amount='0.3',
            usd_value='500',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590877829,
            asset=A_ETH,
            amount='0.5',
            usd_value='2000',
        ), DBAssetBalance(
            category=BalanceType.LIABILITY,
            time=1590877829,
            asset=A_ETH,
            amount='0.5',
            usd_value='2000',
        ),
    ]

    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(infer_zero_timed_balances=True))
        database.add_multiple_balances(cursor, balances)
        balances = database.query_timed_balances(cursor, asset=A_BTC, balance_type=BalanceType.ASSET)  # noqa: E501
    assert len(balances) == 1
    expected_balances = [
        SingleDBAssetBalance(
            time=1590877829,
            amount=FVal('0.3'),
            usd_value=FVal('500'),
            category=BalanceType.ASSET,
        ),
    ]
    assert balances == expected_balances

    with database.conn.read_ctx() as cursor:
        balances = database.query_timed_balances(cursor, asset=A_ETH, balance_type=BalanceType.ASSET)  # noqa: E501
    expected_balances = [
        SingleDBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            amount=FVal('1.4'),
            usd_value=FVal('9000'),
        ), SingleDBAssetBalance(  # start of zero balance period
            category=BalanceType.ASSET,
            time=1590676729,
            amount=ZERO,
            usd_value=ZERO,
        ), SingleDBAssetBalance(  # end of zero balance period
            category=BalanceType.ASSET,
            time=1590677829,
            amount=ZERO,
            usd_value=ZERO,
        ), SingleDBAssetBalance(
            time=1590777829,
            amount=FVal('0.5'),
            usd_value=FVal('2000'),
            category=BalanceType.ASSET,
        ), SingleDBAssetBalance(
            time=1590877829,
            amount=FVal('0.5'),
            usd_value=FVal('2000'),
            category=BalanceType.ASSET,
        ),
    ]
    assert len(balances) == len(expected_balances)
    assert balances == expected_balances


def test_multiple_location_data_and_balances_same_timestamp(user_data_dir, sql_vm_instructions_cb):
    """
    Test that adding location and balance data with same timestamp raises an error
    and no balance/location is added.
    Regression test for https://github.com/rotki/rotki/issues/1043
    """
    msg_aggregator = MessagesAggregator()
    db = DBHandler(
        user_data_dir=user_data_dir,
        password='123',
        msg_aggregator=msg_aggregator,
        initial_settings=None,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        resume_from_backup=False,
    )

    balances = [
        DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_BTC,
            amount='1.0',
            usd_value='8500',
        ), DBAssetBalance(
            category=BalanceType.ASSET,
            time=1590676728,
            asset=A_BTC,
            amount='1.1',
            usd_value='9100',
        ),
    ]

    with pytest.raises(InputError) as exc_info, db.user_write() as cursor:
        db.add_multiple_balances(cursor, balances)
    assert 'Adding timed_balance failed.' in str(exc_info.value)
    assert exc_info.errisinstance(InputError)

    with db.conn.read_ctx() as cursor:
        balances = db.query_timed_balances(cursor=cursor, from_ts=0, to_ts=1590676728, asset=A_BTC, balance_type=BalanceType.ASSET)  # noqa: E501
    assert len(balances) == 0

    locations = [
        LocationData(
            time=1590676728,
            location='total',
            usd_value='55',
        ), LocationData(
            time=1590676728,
            location='total',
            usd_value='56',
        ),
    ]
    with pytest.raises(InputError) as exc_info, db.user_write() as cursor:
        db.add_multiple_location_data(cursor, locations)
    assert 'Tried to add a timed_location_data for' in str(exc_info.value)
    assert exc_info.errisinstance(InputError)

    locations = db.get_latest_location_value_distribution()
    assert len(locations) == 0
    db.logout()


def test_set_get_rotkehlchen_premium_credentials(data_dir, username, sql_vm_instructions_cb):
    """Test that setting the premium credentials and getting them back from the DB works
    """
    api_key = (
        'kWT/MaPHwM2W1KUEl2aXtkKG6wJfMW9KxI7SSerI6/QzchC45/GebPV9xYZy7f+VKBeh5nDRBJBCYn7WofMO4Q=='
    )
    secret = (
        'TEF5dFFrOFcwSXNrM2p1aDdHZmlndFRoMTZQRWJhU2dacTdscUZSeHZTRmJLRm5ZaVRlV2NYU'
        'llYR1lxMjlEdUtRdFptelpCYmlXSUZGRTVDNWx3NDNYbjIx'
    )
    credentials = PremiumCredentials(
        given_api_key=api_key,
        given_api_secret=secret,
    )

    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    with data.db.conn.read_ctx() as cursor:
        last_write_ts_before = data.db.get_setting(cursor, 'last_write_ts')
    data.db.set_rotkehlchen_premium(credentials)
    with data.db.conn.read_ctx() as cursor:
        returned_credentials = data.db.get_rotkehlchen_premium(cursor)
        # Setting premium credentials must not bump last_write_ts: a fresh
        # install needs an empty last_write_ts to sync state from the server.
        assert data.db.get_setting(cursor, 'last_write_ts') == last_write_ts_before
    assert returned_credentials == credentials
    assert returned_credentials.serialize_key() == api_key
    assert returned_credentials.serialize_secret() == secret
    data.logout()


def test_unlock_with_invalid_premium_data(data_dir, username, sql_vm_instructions_cb):
    """Test that invalid premium credentials unlock still works
    """
    # First manually write invalid data to the DB
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)
    cursor = data.db.conn.cursor()
    cursor.execute(
        'INSERT OR REPLACE INTO user_credentials(name, location, api_key, api_secret) VALUES (?, ?, ?, ?)',  # noqa: E501
        ('rotkehlchen', 'external', 'foo', 'boo'),
    )
    data.db.conn.commit()

    # now relogin and check that no exception is thrown
    del data
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=False, resume_from_backup=False)

    # and that an error is logged when trying to get premium
    with data.db.conn.read_ctx() as cursor:
        assert not data.db.get_rotkehlchen_premium(cursor)
    warnings = consume_warnings(msg_aggregator)
    errors = consume_errors(msg_aggregator)

    assert len(warnings) == 0
    assert len(errors) == 1
    assert 'Incorrect rotki API Key/Secret format found in the DB' in errors[0]
    data.logout()


@pytest.mark.parametrize('include_etherscan_key', [False])
@pytest.mark.parametrize('include_beaconchain_key', [False])
@pytest.mark.parametrize('include_blockscout_key', [False])
@pytest.mark.parametrize('include_cryptocompare_key', [False])
@pytest.mark.parametrize('include_opensea_key', [False])
def test_get_external_service_credentials(database):
    # Test that if the service is not in DB 'None' is returned
    for service in ExternalService:
        assert not database.get_external_service_credentials(service)

    # add entries for all services
    with database.user_write() as write_cursor:
        database.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(s, f'{s.name.lower()}_key') for s in ExternalService],  # noqa: E501
        )

    # now make sure that they are returned individually
    for service in ExternalService:
        credentials = database.get_external_service_credentials(service)
        assert credentials.service == service
        assert credentials.api_key == f'{service.name.lower()}_key'


def test_remove_queried_address_on_account_remove(data_dir, username, sql_vm_instructions_cb):
    msg_aggregator = MessagesAggregator()
    data = DataHandler(data_dir, msg_aggregator, sql_vm_instructions_cb)
    data.unlock(username, '123', create_new=True, resume_from_backup=False)

    with data.db.user_write() as write_cursor:
        data.db.add_blockchain_accounts(
            write_cursor,
            [BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address='0xd36029d76af6fE4A356528e4Dc66B2C18123597D')],  # noqa: E501
        )

    with data.db.conn.read_ctx() as cursor:
        queried_addresses = QueriedAddresses(data.db)
        queried_addresses.add_queried_address_for_module(
            'makerdao_vaults',
            '0xd36029d76af6fE4A356528e4Dc66B2C18123597D',
        )
        addresses = queried_addresses.get_queried_addresses_for_module(cursor, 'makerdao_vaults')
        assert '0xd36029d76af6fE4A356528e4Dc66B2C18123597D' in addresses

    with data.db.user_write() as write_cursor:
        data.db.remove_single_blockchain_accounts(
            write_cursor,
            SupportedBlockchain.ETHEREUM,
            ['0xd36029d76af6fE4A356528e4Dc66B2C18123597D'],
        )

    with data.db.conn.read_ctx() as cursor:
        addresses = queried_addresses.get_queried_addresses_for_module(cursor, 'makerdao_vaults')
    assert addresses is None
    data.logout()


def test_int_overflow_at_tuple_insertion(database, caplog):
    """Test that if somehow an int that will overflow makes it there we handle it

    Related: https://github.com/rotki/rotki/issues/2175
    """
    caplog.set_level(logging.INFO)
    with database.user_write() as cursor:
        database.add_margin_positions(cursor, [MarginPosition(
            location=LOCATION_KRAKEN,
            open_time=Timestamp(0),
            close_time=Timestamp(99999999999999999999999999999999999999999),
            profit_loss=ONE,
            pl_currency=A_BTC,
            fee=FVal('0.0001'),
            fee_currency=A_BTC,
            link='a link',
            notes='',
        )])

    errors = consume_errors(database.msg_aggregator)
    assert len(errors) == 1
    assert 'Failed to add "margin_position" to the DB with overflow error' in errors[0]
    assert 'Overflow error while trying to add "margin_position" tuples to the DB. Tuples:' in caplog.text  # noqa: E501


def test_all_balance_types_in_db(database):
    """
    Test that all balance_category in DB deserialize to a valid BalanceType
    """
    # Query for all balance_category rows
    cursor = database.conn.cursor()
    balance_types = cursor.execute('SELECT category, seq from balance_category')

    # We deserialize, then serialize and compare the result
    for category, seq in balance_types:
        deserialized_balance_type = BalanceType.deserialize_from_db(category)
        assert deserialized_balance_type.value == seq
        balance_type_serialization = BalanceType(
            deserialized_balance_type.value,
        ).serialize_for_db()
        assert category == balance_type_serialization


@pytest.mark.parametrize(('enum_class', 'table_name'), [
    (BalanceType, 'balance_category'),
])
def test_values_are_present_in_db(database, enum_class, table_name):
    """
    Check that all enum classes have the same number of possible values
    in the class definition as in the database
    """
    cursor = database.conn.cursor()
    query = f'SELECT COUNT(*) FROM {table_name} WHERE seq=?'

    for enum_class_entry in enum_class:
        r = cursor.execute(query, (enum_class_entry.value,))
        assert r.fetchone() == (1,), f'The value {enum_class_entry.value} for {table_name} enum is not found in the db. Please add it in rotkehlchen/db/schema.py'  # noqa: E501


def test_binance_pairs(database: DBHandler) -> None:
    identifier = database.add_exchange('binance', LOCATION_BINANCE, ApiKey('binance_api_key'), ApiSecret(b'binance_api_secret'))  # noqa: E501
    with database.user_write() as write_cursor:
        database.set_binance_pairs(write_cursor, identifier, ['ETHUSDC', 'ETHBTC', 'BNBBTC'])
    assert database.get_binance_pairs(identifier) == ['ETHUSDC', 'ETHBTC', 'BNBBTC']
    with database.user_write() as write_cursor:
        database.set_binance_pairs(write_cursor, identifier, [])
    assert database.get_binance_pairs(identifier) == []


def test_add_edit_remove_kraken_futures(database: DBHandler) -> None:
    """
    Tests that adding, editing and removing Kraken with Futures credentials in the DB works.
    It also test that deleting Kraken also removes the Futures API keys
    """
    identifier = database.add_exchange(
        'kraken1',
        LOCATION_KRAKEN,
        (kraken_api_key := ApiKey('kraken_api_key')),
        (kraken_api_secret := ApiSecret(b'a3Jha2VuX2FwaV9zZWNyZXQy')),
        kraken_futures_api_key=(kraken_futures_api_key := ApiKey('kraken_futures_api_key')),
        kraken_futures_api_secret=(kraken_futures_api_secret := ApiSecret(b'a3Jia2VuX2FwaV9zZWNyZXQy')),  # noqa: E501
    )
    with database.conn.read_ctx() as cursor:
        assert [(x.name, x.api_key, x.api_secret) for x in database.get_exchange_credentials(cursor)] == [  # noqa: E501
            ('kraken1', kraken_api_key, kraken_api_secret),
        ]
    kraken_extras = database.get_exchange_credentials_extras(identifier)
    assert kraken_extras[KRAKEN_FUTURES_API_KEY_KEY] == kraken_futures_api_key
    assert kraken_extras[KRAKEN_FUTURES_API_SECRET_KEY] == kraken_futures_api_secret

    with database.user_write() as cursor:
        database.edit_exchange(
            cursor,
            identifier,
            new_name=None,
            api_key=None,
            api_secret=None,
            passphrase=None,
            kraken_account_type=None,
            kraken_futures_api_key=(new_futures_api_key := ApiKey('new_kraken_futures_api_key')),
            kraken_futures_api_secret=(new_futures_api_secret := ApiSecret(b'a3Jia2VuX2FwaV9zZWNyZXQz')),  # noqa: E501
            binance_selected_trade_pairs=None,
            region=None,
        )
        assert [(x.name, x.api_key, x.api_secret) for x in database.get_exchange_credentials(cursor)] == [  # noqa: E501
            ('kraken1', kraken_api_key, kraken_api_secret),
        ]
    kraken_extras = database.get_exchange_credentials_extras(identifier)
    assert kraken_extras[KRAKEN_FUTURES_API_KEY_KEY] == new_futures_api_key
    assert kraken_extras[KRAKEN_FUTURES_API_SECRET_KEY] == new_futures_api_secret

    with database.user_write() as cursor:
        database.remove_exchange(cursor, identifier)
        assert database.get_exchange_credentials(cursor) == []
    assert database.get_exchange_credentials_extras(identifier) == {}


@pytest.mark.parametrize(('location', 'with_csv', 'custom_start_ts', 'expected_start_ts', 'expected_end_ts'), [  # noqa: E501
    (LOCATION_BINANCE, False, None, Timestamp(1800000000), Timestamp(1799999999)),
    (LOCATION_BINANCE, True, None, Timestamp(1763643255), Timestamp(1763643254)),
    (LOCATION_BINANCE, True, Timestamp(1700000000), Timestamp(1700000000), Timestamp(1699999999)),
    (LOCATION_BINANCE, False, Timestamp(0), Timestamp(0), None),
    (LOCATION_BINANCEUS, True, None, Timestamp(1763643255), Timestamp(1763643254)),
])
def test_add_binance_initializes_history_query_range(
        database: DBHandler,
        location: LocationIdentifier,
        with_csv: bool,
        custom_start_ts: Timestamp | None,
        expected_start_ts: Timestamp,
        expected_end_ts: Timestamp | None,
) -> None:
    """Binance API history starts at the chosen date, CSV boundary, or key creation."""
    if with_csv:
        with database.user_write() as write_cursor:
            DBHistoryEvents(database).add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    timestamp=TimestampMS(1763643255500),
                    sequence_index=0,
                    location=LOCATION_BINANCE,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_BTC,
                    amount=ONE,
                    group_identifier='binance_csv_event',
                ),
                mapping_values={
                    HISTORY_MAPPING_KEY_STATE: HistoryMappingState.IMPORTED_FROM_CSV,
                },
            )

    with patch('rotkehlchen.db.dbhandler.ts_now', return_value=Timestamp(1800000000)):
        identifier = database.add_exchange(
            name='binance1',
            connector=location,
            api_key=ApiKey('binance_api_key'),
            api_secret=ApiSecret(b'binance_api_secret'),
            binance_history_start_ts=custom_start_ts,
        )

    assert database.get_exchange_credentials_extras(identifier)[BINANCE_HISTORY_START_TS_KEY] == expected_start_ts  # noqa: E501
    with database.conn.read_ctx() as cursor:
        queried_range = database.get_used_query_range(
            cursor,
            connection_range_name(identifier, 'history_events'),
        )
        if expected_end_ts is None:
            assert queried_range is None
        else:
            assert queried_range == (Timestamp(0), expected_end_ts)


def test_edit_binance_pairs_keeps_history_events_query_range(database: DBHandler) -> None:
    """A newly selected pair bootstraps from the saved exchange timestamp."""
    identifier = database.add_exchange(
        name='binance1',
        connector=LOCATION_BINANCE,
        api_key=ApiKey('binance_api_key'),
        api_secret=ApiSecret(b'binance_api_secret'),
        binance_history_start_ts=Timestamp(1400000000),
    )
    with database.user_write() as write_cursor:
        database.update_used_query_range(
            write_cursor=write_cursor,
            name=(events_range := connection_range_name(identifier, 'history_events')),
            start_ts=Timestamp(0),
            end_ts=Timestamp(1500000000),
        )
        database.edit_exchange(
            write_cursor,
            identifier=identifier,
            new_name=None,
            api_key=ApiKey('new_binance_api_key'),
            api_secret=None,
            passphrase=None,
            kraken_account_type=None,
            kraken_futures_api_key=None,
            kraken_futures_api_secret=None,
            binance_selected_trade_pairs=['ETHBTC', 'BTCUSDT'],
            region=None,
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor, events_range) is not None, \
            'editing binance pairs should preserve the history events query range'
    assert database.get_exchange_credentials_extras(identifier)[BINANCE_HISTORY_START_TS_KEY] == Timestamp(1400000000)  # noqa: E501


def test_connection_progress_follows_its_identifier(database: DBHandler) -> None:
    """Query ranges, cursors and pair progress are keyed by the connection identifier.
    A rename keeps them, while deleting a connection drops exactly its own, even when
    another connection's name starts with the deleted one's."""
    main_id = database.add_exchange('main', LOCATION_BINANCE, make_api_key(), make_api_secret(), binance_history_start_ts=Timestamp(0))  # noqa: E501
    backup_id = database.add_exchange('main_backup', LOCATION_BINANCE, make_api_key(), make_api_secret(), binance_history_start_ts=Timestamp(0))  # noqa: E501

    def progress(identifier: ConnectionIdentifier) -> tuple:
        with database.conn.read_ctx() as cursor:
            return (
                database.get_used_query_range(cursor, connection_range_name(identifier, 'lending_history')),  # noqa: E501
                database.get_dynamic_cache(cursor=cursor, name=DBCacheDynamic.BINANCE_PAIR_LAST_ID, connection=identifier, queried_pair='ETHBTC'),  # noqa: E501
                database.get_dynamic_cache(cursor=cursor, name=DBCacheDynamic.LAST_CRYPTOTX_OFFSET, connection=identifier),  # noqa: E501
            )

    with database.user_write() as write_cursor:
        for identifier in (main_id, backup_id):
            database.update_used_query_range(write_cursor, connection_range_name(identifier, 'lending_history'), Timestamp(0), Timestamp(10))  # noqa: E501
            database.set_dynamic_cache(write_cursor=write_cursor, name=DBCacheDynamic.BINANCE_PAIR_LAST_ID, value=7, connection=identifier, queried_pair='ETHBTC')  # noqa: E501
            database.set_dynamic_cache(write_cursor=write_cursor, name=DBCacheDynamic.LAST_CRYPTOTX_OFFSET, value=42, connection=identifier)  # noqa: E501

    with database.user_write() as write_cursor:
        database.edit_exchange(
            write_cursor,
            identifier=main_id,
            new_name='renamed',
            api_key=None,
            api_secret=None,
            passphrase=None,
            kraken_account_type=None,
            kraken_futures_api_key=None,
            kraken_futures_api_secret=None,
            binance_selected_trade_pairs=None,
            region=None,
        )
    assert progress(main_id) == progress(backup_id) == ((Timestamp(0), Timestamp(10)), 7, 42)

    with database.user_write() as write_cursor:
        database.remove_exchange(write_cursor, main_id)
    assert progress(main_id) == (None, None, None)
    assert progress(backup_id) == ((Timestamp(0), Timestamp(10)), 7, 42)


def test_remove_multichain_address_keeps_tags_on_other_chains(database: DBHandler) -> None:
    """Removing a multi-chain address from one chain must not delete its tags while
    the same address is still tracked on another chain.

    Regression test: tag mappings are keyed by address only (a single mapping shared
    across chains), and removal previously deleted them unconditionally by address,
    wiping the tags of every other chain the address was still tracked on.
    """
    address = string_to_evm_address('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12')

    def has_tag() -> bool:
        with database.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT COUNT(*) FROM tag_mappings WHERE object_reference=? AND tag_name=?',
                (address, 'hot'),
            ).fetchone()[0] > 0

    with database.user_write() as write_cursor:
        database.add_tag(
            write_cursor=write_cursor,
            name='hot',
            description='hot wallet',
            background_color=HexColorCode('ffffff'),
            foreground_color=HexColorCode('000000'),
        )
        # the same address is tracked on two evm chains, tagged on both
        database.add_blockchain_accounts(
            write_cursor,
            [
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=address, tags=['hot']),  # noqa: E501
                BlockchainAccountData(chain=SupportedBlockchain.POLYGON_POS, address=address, tags=['hot']),  # noqa: E501
            ],
        )

    assert has_tag(), 'the tag mapping should exist after adding the tagged account'

    # removing the address from a single chain must keep the tag (still on the other)
    with database.user_write() as write_cursor:
        database.remove_single_blockchain_accounts(
            write_cursor, SupportedBlockchain.POLYGON_POS, [address],
        )
    assert has_tag(), 'tag must survive while the address is still tracked on another chain'

    # removing it from the last remaining chain should finally drop the tag mapping
    with database.user_write() as write_cursor:
        database.remove_single_blockchain_accounts(
            write_cursor, SupportedBlockchain.ETHEREUM, [address],
        )
    assert not has_tag(), 'tag mapping should be removed once the address is gone from all chains'


def test_fresh_db_adds_version(user_data_dir, sql_vm_instructions_cb):
    """Test that the DB version gets committed to a fresh DB.

    Regression test for https://github.com/rotki/rotki/issues/3744"""
    msg_aggregator = MessagesAggregator()
    db = DBHandler(
        user_data_dir=user_data_dir,
        password='123',
        msg_aggregator=msg_aggregator,
        initial_settings=None,
        sql_vm_instructions_cb=sql_vm_instructions_cb,
        resume_from_backup=False,
    )
    cursor = db.conn.cursor()
    query = cursor.execute(
        'SELECT value FROM settings WHERE name=?;', ('version',),
    )
    query = query.fetchall()
    assert len(query) != 0
    assert int(query[0][0]) == ROTKEHLCHEN_DB_VERSION
    db.logout()


def test_startup_early_v54_annual_close(database: DBHandler) -> None:
    """Earlier v54 profiles must unlock even without opting into annual close."""
    with database.user_write() as cursor:
        cursor.execute('DROP TABLE annual_close_revisions')
    with pytest.raises(DBSchemaError, match='annual_close_revisions'):
        database.conn.schema_sanity_check()

    database._run_actions_after_first_connection()
    with database.user_write() as cursor:
        assert database.get_setting(cursor, 'version') == ROTKEHLCHEN_DB_VERSION
        cursor.execute(
            'INSERT INTO annual_close_revisions(year, created_at, policy, issue_count, '
            'total_pnl, inputs_json, report_json) VALUES(?, ?, ?, ?, ?, ?, ?)',
            (2024, 1, 'annual_reset', 0, '0', '{"year":2024,"policy":"annual_reset"}', '{}'),
        )
    database._run_actions_after_first_connection()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT policy FROM annual_close_revisions').fetchone() == (
            'annual_reset',
        )
        assert database.get_setting(cursor, 'annual_close_enabled') is False


def test_db_schema_sanity_check(database: DBHandler, caplog) -> None:
    connection = database.conn
    # by default should run without problems
    connection.schema_sanity_check()
    # verify that the difference in text being upper or lower case doesn't affect the check
    with database.user_write() as write_cursor:
        write_cursor.execute('DROP TABLE user_notes')
        write_cursor.execute(DB_CREATE_USER_NOTES.lower())
    connection.schema_sanity_check()

    assert 'Your user database has the following unexpected tables' not in caplog.text, 'Found unexpected table in clean DB'  # noqa: E501
    with suppress(ValueError), database.user_write() as cursor:
        cursor.execute('DROP TABLE rpc_nodes')
        cursor.execute('CREATE TABLE rpc_nodes(column1 INTEGER)')
        cursor.execute('DROP TABLE ens_mappings')
        cursor.execute('CREATE TABLE ens_mappings(column2 TEXT)')
        with pytest.raises(DBSchemaError) as exception_info:
            connection.schema_sanity_check()
        raise ValueError('Do not persist any of the changes')

    assert 'in your user database differ' in str(exception_info.value)
    # Make sure that having an extra table does not break the sanity check
    with database.user_write() as cursor:
        cursor.execute('CREATE TABLE new_table(some_column integer)')
        connection.schema_sanity_check()
        assert "Your user database has the following unexpected tables: {'new_table'}" in caplog.text  # noqa: E501

    with database.user_write() as cursor:
        cursor.execute('DROP TABLE user_notes;')
        with pytest.raises(DBSchemaError) as exception_info:
            connection.schema_sanity_check()
    assert "Tables {'user_notes'} are missing" in str(exception_info.value)


def test_db_integrity_check(database: DBHandler) -> None:
    """The integrity check on a healthy user DB should pass and on a corrupted file fail."""
    ok, error = database.db_integrity_check()
    assert ok is True
    assert error is None


def test_plaintext_db_integrity_check(tmp_path: Path) -> None:
    """Verify the plaintext integrity check helper on healthy, corrupt and missing files."""
    healthy_db = tmp_path / 'healthy.db'
    with sqlite3.connect(healthy_db) as conn:
        conn.execute('CREATE TABLE foo (id INTEGER PRIMARY KEY, value TEXT)')
        conn.execute('INSERT INTO foo(value) VALUES (?)', ('bar',))
        conn.commit()
    ok, error = plaintext_db_integrity_check(healthy_db)
    assert ok is True
    assert error is None

    # Corrupt the file by overwriting most of it with garbage but keeping a sqlite header
    corrupted_db = tmp_path / 'corrupted.db'
    corrupted_db.write_bytes(b'SQLite format 3\x00' + b'\x00' * 1024)
    ok, error = plaintext_db_integrity_check(corrupted_db)
    assert ok is False
    assert error is not None and error != ''

    # Not a sqlite file at all
    not_a_db = tmp_path / 'not-a-db.db'
    not_a_db.write_bytes(b'this is plain text not a database')
    ok, error = plaintext_db_integrity_check(not_a_db)
    assert ok is False
    assert error is not None and error != ''


def test_evaluate_integrity_check_rows() -> None:
    """The row evaluator should return ok only on the canonical `ok` row from SQLite."""
    assert evaluate_integrity_check_rows([('ok',)]) == (True, None)
    ok, error = evaluate_integrity_check_rows([('row 1 missing from index foo',)])
    assert ok is False
    assert error == 'row 1 missing from index foo'
    ok, error = evaluate_integrity_check_rows([('error a',), ('error b',)])
    assert ok is False
    assert error == 'error a; error b'


def test_db_add_skipped_external_event_twice(database: DBHandler) -> None:
    """Test that adding same skipped event twice in the DB does not duplicate it"""
    data = {'event': 'someid', 'time': 'atime'}
    with database.user_write() as write_cursor:
        for _ in range(2):
            database.add_skipped_external_event(
                write_cursor=write_cursor,
                location=LOCATION_KRAKEN,
                data=data,
                extra_data=None,
            )
            assert write_cursor.execute('SELECT COUNT(*) FROM skipped_external_events').fetchone()[0] == 1  # noqa: E501


def test_ignored_assets_cache_consistency(database: DBHandler) -> None:
    """The ignored assets cache must never be filled from uncommitted or stale data.

    A task inside a write transaction reads its own uncommitted ignored assets
    which must not enter the cache, and a query that was in flight when the
    cache got invalidated must not write its potentially stale result back.
    """
    with database.conn.read_ctx() as cursor:
        base_ignored = database.get_ignored_asset_ids(cursor)  # populate the cache
    assert database._ignored_asset_ids_cache[False] == base_ignored
    assert A_DAI.identifier not in base_ignored

    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_DAI)  # invalidates the cache
        # the writing task reads its own uncommitted data ...
        assert A_DAI.identifier in database.get_ignored_asset_ids(write_cursor)
        # ... which must not have entered the cache since it is not committed yet
        assert database._ignored_asset_ids_cache == {}

    with database.conn.read_ctx() as cursor:  # after the commit the cache fills normally
        assert A_DAI.identifier in database.get_ignored_asset_ids(cursor)
    assert A_DAI.identifier in database._ignored_asset_ids_cache[False]

    # the result of a query in flight while an invalidation happened may not be cached
    flush_generation = database._ignored_assets_flush_generation
    assert database._may_cache_ignored_assets(flush_generation) is True
    database.invalidate_ignored_assets_cache()
    assert database._may_cache_ignored_assets(flush_generation) is False


def test_startup_check_settings(database: DBHandler) -> None:
    """
    Test that after first connection we remove connections from the non syncing exchanges
    setting that no longer exist
    """
    coinbase_id = database.add_exchange('Coinbase', LOCATION_COINBASE, make_api_key(), make_api_secret())  # noqa: E501
    with database.user_write() as write_cursor:
        database.set_non_syncing_exchanges(write_cursor, [coinbase_id, ConnectionIdentifier('gone')])  # noqa: E501

    database._run_actions_after_first_connection()
    with database.conn.read_ctx() as cursor:
        settings: DBSettings = database.get_settings(cursor)

    assert settings.non_syncing_exchanges == frozenset({coinbase_id})


@pytest.mark.parametrize('count', [0, 1, SQL_VARIABLE_CHUNK_SIZE, SQL_VARIABLE_CHUNK_SIZE * 2 + 1])
def test_add_asset_identifiers_bulk(database: DBHandler, count: int) -> None:
    identifiers = [f"bulk_asset_'_{idx}" for idx in range(count)]
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(
            write_cursor, [A_ETH.identifier, *identifiers, *identifiers],
        )
        database.add_asset_identifiers(write_cursor, identifiers)

    with database.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute(
            "SELECT identifier FROM assets WHERE identifier LIKE 'bulk_asset_%'",
        )} == set(identifiers)
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?',
            (A_ETH.identifier,),
        ).fetchone()[0] == 1


def test_add_asset_identifiers_after_rollback_and_deletion(database: DBHandler) -> None:
    identifier = 'bulk_asset_rollback'

    def insert_and_rollback() -> None:
        with database.user_write() as write_cursor:
            database.add_asset_identifiers(write_cursor, [identifier])
            raise ValueError('rollback asset insertion')

    with pytest.raises(ValueError, match='rollback asset insertion'):
        insert_and_rollback()

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', (identifier,),
        ).fetchone()[0] == 0

    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, [identifier])
        database.delete_asset_identifier(write_cursor, identifier)
        database.add_asset_identifiers(write_cursor, [identifier])

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', (identifier,),
        ).fetchone()[0] == 1


def test_address_book_primary_key(database: DBHandler):
    """Test that adding the same address twice to the database having
    the blockchain value as None replaces the existing entry.

    Regression test for https://github.com/rotki/rotki/issues/8350
    """
    db_addressbook = DBAddressbook(database)
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    entries = [
        AddressbookEntry(address=address, name='yabir.eth', blockchain=None),
        AddressbookEntry(address=address, name='yabirgb.eth', blockchain=None),
    ]
    with database.user_write() as write_cursor:
        db_addressbook.add_or_update_addressbook_entries(
            write_cursor=write_cursor,
            entries=entries,
        )

        assert db_addressbook.get_addressbook_entries(
            cursor=write_cursor,
            filter_query=AddressbookFilterQuery.make(),
        )[0] == [entries[1]]


@pytest.mark.parametrize(('raw', 'expected'), [
    ('{"client_id": "abc"}', {'client_id': 'abc'}),
    ('', {}),
    ('{not json', {}),
    ('["client_id"]', {}),
])
def test_parse_frontend_settings(raw: str, expected: dict) -> None:
    assert parse_frontend_settings(raw) == expected


@pytest.mark.parametrize(
    'state_source',
    ['event_metrics', 'bucket_processing_stops', 'last_processing_ts'],
)
@pytest.mark.parametrize('via_backup', [False, True])
def test_invalidate_outdated_historical_balances(
        database: DBHandler,
        state_source: str,
        via_backup: bool,
) -> None:
    """Upgrading a profile with pre-existing historical balance state marks balances stale from 0
    on login or backup restore without bumping `last_write_ts`, and subsequent logins are no-ops.
    """
    with database.user_write() as write_cursor:
        if state_source == 'event_metrics':
            dbevents = DBHistoryEvents(database)
            event_id = dbevents.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier='g_upgrade_metric',
                    sequence_index=0,
                    timestamp=TimestampMS(1_000),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
            )
            write_cursor.execute(
                'INSERT INTO event_metrics('
                'event_identifier, location, location_label, protocol, metric_key, '
                'metric_value, asset, timestamp, sequence_index, sort_key'
                ') VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?)',
                (event_id, LOCATION_KRAKEN, 'balance', '1', A_ETH.identifier, 1_000, 0, 1),
            )
        elif state_source == 'bucket_processing_stops':
            write_cursor.execute(
                'INSERT INTO bucket_processing_stops('
                'location, location_label, protocol, asset, event_identifier, '
                'event_timestamp, derived_balance_before_event, negative_amount, issue_kind'
                ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    LOCATION_KRAKEN,
                    '',
                    '',
                    A_ETH.identifier,
                    2,
                    2_000,
                    '1',
                    '-0.0000000000000000001',
                    'negative_balance',
                ),
            )
        else:
            database.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
                value=Timestamp(1234),
            )

        # Clear stale markers from fixture/setup to simulate an already-processed pre-PR DB.
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?)',
            (
                DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION.value,
            ),
        )

    last_write_ts_before = Timestamp(1_000)
    with database.conn.write_ctx() as write_cursor:
        database.set_setting(write_cursor, name='last_write_ts', value=last_write_ts_before)

    if via_backup:
        with tempfile.NamedTemporaryFile(delete=False) as tempdbfile:
            exported_path = database.export_unencrypted(tempdbfile)
        try:
            backup_bytes = exported_path.read_bytes()
        finally:
            exported_path.unlink(missing_ok=True)
        database.import_unencrypted(backup_bytes)
    else:
        database.invalidate_outdated_historical_balances()

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) == '0'
        mod_ts = database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        )
        assert mod_ts is not None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
        ) == str(HISTORICAL_BALANCES_CALCULATION_VERSION)
        if not via_backup:
            assert database.get_setting(cursor, name='last_write_ts') == last_write_ts_before

    # Simulate processing completing and clearing the stale marker; next login must not re-dirty.
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )

    database.invalidate_outdated_historical_balances()

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        ) == mod_ts


def test_invalidate_outdated_historical_balances_skips_fresh_db(database: DBHandler) -> None:
    """A fresh empty profile records the calculation version without marking balances stale."""
    last_write_ts_before = Timestamp(1_000)
    with database.conn.write_ctx() as write_cursor:
        database.set_setting(write_cursor, name='last_write_ts', value=last_write_ts_before)

    database.invalidate_outdated_historical_balances()

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        ) is None
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.HISTORICAL_BALANCES_CALCULATION_VERSION,
        ) == str(HISTORICAL_BALANCES_CALCULATION_VERSION)
        assert database.get_setting(cursor, name='last_write_ts') == last_write_ts_before


@pytest.mark.parametrize('via_backup', [False, True])
@pytest.mark.parametrize('missing_wallet_setting', [False, True])
def test_invalidate_outdated_cost_basis_rebuilds_once(
        database: DBHandler,
        via_backup: bool,
        missing_wallet_setting: bool,
) -> None:
    """Invalidate outdated rows on login or restore and preserve current rows on later logins."""
    dbevents = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        event_id = dbevents.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='g_upgrade_cb',
                sequence_index=0,
                timestamp=TimestampMS(1_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )
        write_cursor.execute(
            'INSERT INTO event_cost_basis('
            'event_identifier, location, location_label, protocol, asset, '
            'timestamp, sequence_index, direction, method'
            ') VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?)',
            (event_id, LOCATION_KRAKEN, A_ETH.identifier, 1_000, 0, 'receive', 'fifo'),
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
        if missing_wallet_setting:
            # Unreleased per-wallet results use the same calculation version as pooled results.
            write_cursor.execute("DELETE FROM settings WHERE name='wallet_based_cost_tracking'")
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
            value=str(
                COST_BASIS_CALCULATION_VERSION if missing_wallet_setting else
                COST_BASIS_CALCULATION_VERSION - 1,
            ),
        )

    last_write_ts_before = Timestamp(1_000)
    with database.conn.write_ctx() as write_cursor:
        database.set_setting(write_cursor, name='last_write_ts', value=last_write_ts_before)

    if via_backup:
        with tempfile.NamedTemporaryFile(delete=False) as tempdbfile:
            exported_path = database.export_unencrypted(tempdbfile)
        try:
            backup_bytes = exported_path.read_bytes()
        finally:
            exported_path.unlink(missing_ok=True)
        database.import_unencrypted(backup_bytes)
    else:
        database.invalidate_outdated_cost_basis()

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM event_cost_basis').fetchone()[0] == 0
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == '0'
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.COST_BASIS_CALCULATION_VERSION,
        ) == str(COST_BASIS_CALCULATION_VERSION)
        if not via_backup:
            assert database.get_setting(cursor, name='last_write_ts') == last_write_ts_before

    # Subsequent login with current version recorded must not re-mark cost basis stale.
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )

    database.invalidate_outdated_cost_basis()

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor=cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is None
