import json
import logging
import shutil
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
from eth_utils.address import to_checksum_address
from freezegun import freeze_time
from rsqlite import IntegrityError

from rotkehlchen.assets.types import AssetFlag, AssetType
from rotkehlchen.chain.ethereum.utils import should_update_protocol_cache
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE, CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.constants.assets import A_ETH, A_PAX, A_SOL, A_STETH, A_USD, A_USDT
from rotkehlchen.constants.misc import GLOBALDB_NAME, GLOBALDIR_NAME
from rotkehlchen.constants.prices import (
    BITCOIN_GENESIS_BLOCK_TS,
    CRYPTOCOMPARE_INVALID_PRICE_TS_CUTOFF,
)
from rotkehlchen.db.drivers.sqlite import DBConnection, DBConnectionType
from rotkehlchen.db.utils import table_exists
from rotkehlchen.errors.misc import DBUpgradeError
from rotkehlchen.globaldb.cache import (
    compute_cache_key,
    globaldb_get_general_cache_keys_and_values_like,
    globaldb_get_general_cache_last_queried_ts_by_key,
    globaldb_get_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.upgrades.manager import maybe_upgrade_globaldb
from rotkehlchen.globaldb.upgrades.v2_v3 import OTHER_EVM_CHAINS_ASSETS
from rotkehlchen.globaldb.upgrades.v3_v4 import (
    MAKERDAO_ABI_GROUP_1,
    MAKERDAO_ABI_GROUP_2,
    MAKERDAO_ABI_GROUP_3,
    YEARN_ABI_GROUP_1,
    YEARN_ABI_GROUP_2,
    YEARN_ABI_GROUP_3,
    YEARN_ABI_GROUP_4,
)
from rotkehlchen.globaldb.upgrades.v5_v6 import V5_V6_UPGRADE_UNIQUE_CACHE_KEYS
from rotkehlchen.globaldb.utils import GLOBAL_DB_VERSION
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.locations.legacy_chars import V53_CHAR_TO_NAME, v53_char
from rotkehlchen.tests.conftest import TestEnvironment, requires_env
from rotkehlchen.tests.fixtures.globaldb import create_globaldb
from rotkehlchen.tests.utils.database import column_exists, index_exists
from rotkehlchen.tests.utils.globaldb import patch_for_globaldb_upgrade_to
from rotkehlchen.types import (
    CacheType,
    ChainID,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now
from rotkehlchen.utils.upgrades import UpgradeRecord

if TYPE_CHECKING:
    from rotkehlchen.user_messages import MessagesAggregator

# Needs on-disk globaldb files for upgrade paths and backups.
# TODO: Perhaps have a saved version of that global DB for the tests and query it too?
ASSETS_IN_V2_GLOBALDB: Final = 3095
YEARN_V1_ASSETS_IN_V3: Final = 32


def _count_sql_file_sentences(file_name: str, skip_statements: int = 0):
    """
    Count the sql lines in scripts used during upgrades. If the skip_statements argument is
    provided it ignores the [skip_statements first] statements and counts the rows for
    [the skip_statements + 1] statement.
    """
    insertions_made = 0
    skipped_statements = 0
    dir_path = Path(__file__).resolve().parent.parent.parent.parent
    with open(dir_path / 'data' / file_name, encoding='utf8') as f:
        insertions_made = 0
        line = ' '
        while line:
            line = f.readline()
            if skipped_statements < skip_statements:
                if ';' in line:
                    skipped_statements += 1
                continue

            if skipped_statements == skip_statements and 'INSERT' in line:
                insertions_made = 1
                continue

            insertions_made += 1
            if ';' in line:
                break

    return insertions_made - 1


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('custom_globaldb', ['v2_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [2])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v2_v3(globaldb: GlobalDBHandler, messages_aggregator):
    """Test globalDB upgrade v2->v3"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        assert globaldb.get_setting_value('version', 0) == 2
        cursor.execute(
            'SELECT COUNT(*) FROM price_history WHERE from_asset=? OR to_asset=?',
            ('BIFI', 'BIFI'),
        )
        assert cursor.fetchone()[0] == 2

        # Check that the expected assets are present
        ids_in_db = {row[0] for row in cursor.execute('SELECT * FROM user_owned_assets')}
        assert ids_in_db == {
            '_ceth_0x4E15361FD6b4BB609Fa63C81A2be19d873717870',
            '_ceth_0x429881672B9AE42b8EbA0E26cD9C73711b891Ca5',
            '_ceth_0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0',
            'BTC',
            'ETH',
            'USD',
            'EUR',
            'BCH',
            'BIFI',
        }

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 3)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 3
    assets_inserted_by_update = _count_sql_file_sentences('globaldb_v2_v3_assets.sql')
    with globaldb.conn.read_ctx() as cursor:
        # test that we have the same number of assets before and after the migration
        # So same assets as before plus the new ones we add via the sql file minus the ones we skip
        actual_assets_num = cursor.execute('SELECT COUNT(*) from assets').fetchone()[0]
        assert actual_assets_num == ASSETS_IN_V2_GLOBALDB + assets_inserted_by_update - len(OTHER_EVM_CHAINS_ASSETS)  # noqa: E501

        # Check that the properties of LUSD (ethereum token) have been correctly translated
        weth_token_data = cursor.execute("SELECT identifier, token_kind, chain, address, decimals, protocol FROM evm_tokens WHERE address = '0x5f98805A4E8be255a32880FDeC7F6728C6568bA0'").fetchone()  # noqa: E501
        assert weth_token_data[0] == 'eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0'
        assert TokenKind.deserialize_evm_from_db(weth_token_data[1]) == TokenKind.ERC20
        assert ChainID.deserialize_from_db(weth_token_data[2]) == ChainID.ETHEREUM
        assert weth_token_data[3] == '0x5f98805A4E8be255a32880FDeC7F6728C6568bA0'
        assert weth_token_data[4] == 18
        assert weth_token_data[5] is None
        weth_asset_data = cursor.execute("SELECT symbol, coingecko, cryptocompare, forked, started, swapped_for FROM common_asset_details WHERE identifier = 'eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0'").fetchone()  # noqa: E501
        assert weth_asset_data[0] == 'LUSD'
        assert weth_asset_data[1] == 'liquity-usd'
        assert weth_asset_data[2] == 'LUSD'
        assert weth_asset_data[3] is None
        assert weth_asset_data[4] == 1617611299
        assert weth_asset_data[5] is None
        weth_asset_data = cursor.execute("SELECT name, type FROM assets WHERE identifier = 'eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0'").fetchone()  # noqa: E501
        assert weth_asset_data[0] == 'LUSD Stablecoin'
        assert AssetType.deserialize_from_db(weth_asset_data[1]) == AssetType.EVM_TOKEN

        # Check that a normal asset also gets correctly mapped
        weth_asset_data = cursor.execute("SELECT symbol, coingecko, cryptocompare, forked, started, swapped_for FROM common_asset_details WHERE identifier = 'BCH'").fetchone()  # noqa: E501
        assert weth_asset_data[0] == 'BCH'
        assert weth_asset_data[1] == 'bitcoin-cash'
        assert weth_asset_data[2] is None
        assert weth_asset_data[3] == 'BTC'
        assert weth_asset_data[4] == 1501593374
        assert weth_asset_data[5] is None
        weth_asset_data = cursor.execute("SELECT name, type FROM assets WHERE identifier = 'BCH'").fetchone()  # noqa: E501
        assert weth_asset_data[0] == 'Bitcoin Cash'
        assert AssetType.deserialize_from_db(weth_asset_data[1]) == AssetType.OWN_CHAIN

        ids_in_db = {row[0] for row in cursor.execute('SELECT * FROM user_owned_assets')}
        assert ids_in_db == {
            'eip155:1/erc20:0x4E15361FD6b4BB609Fa63C81A2be19d873717870',
            'eip155:1/erc20:0x429881672B9AE42b8EbA0E26cD9C73711b891Ca5',
            'eip155:1/erc20:0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0',
            'BTC',
            'ETH',
            'USD',
            'EUR',
            'BCH',
            'eip155:56/erc20:0xCa3F508B8e4Dd382eE878A314789373D80A5190A',
        }

        # FLO asset is the one that is not an evm token but has `swapped_for` pointing to an evm
        # token. Here we check that its `swapped_for` field is updated properly.
        # 1. Check that FLO asset exists
        flo_swapped_for = cursor.execute(
            "SELECT swapped_for FROM common_asset_details WHERE identifier='FLO'",
        ).fetchone()
        assert flo_swapped_for is not None
        # 2. Check that its `swapped_for` was updated properly
        found_assets = cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier = ?', (flo_swapped_for[0],),
        ).fetchone()[0]
        # should have found one asset that FLO's swapped_for is pointing to
        assert found_assets == 1

        # Check that new evm tokens have been correctly upgraded in price_history. Checking BIFI
        cursor.execute("SELECT price FROM price_history WHERE from_asset == 'eip155:56/erc20:0xCa3F508B8e4Dd382eE878A314789373D80A5190A'")  # noqa: E501
        assert cursor.fetchone()[0] == '464.99'
        cursor.execute("SELECT price FROM price_history WHERE to_asset == 'eip155:56/erc20:0xCa3F508B8e4Dd382eE878A314789373D80A5190A'")  # noqa: E501
        assert cursor.fetchone()[0] == '0.00215058388'
        cursor.execute(
            'SELECT COUNT(*) FROM price_history WHERE from_asset=? OR to_asset=?',
            ('BIFI', 'BIFI'),
        )
        assert cursor.fetchone()[0] == 0
        assert GlobalDBHandler.get_schema_version() == 3


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v3_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [3])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v3_v4(globaldb: GlobalDBHandler, messages_aggregator):
    """Test the global DB upgrade from v3 to v4"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        assert globaldb.get_setting_value('version', 0) == 3
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name IN (?, ?)',
            ('table', 'contract_abi', 'contract_data'),
        )
        assert cursor.fetchone()[0] == 0
        cursor.execute('SELECT COUNT(*) from evm_tokens WHERE protocol=?', ('yearn-v1',))
        assert cursor.fetchone()[0] == YEARN_V1_ASSETS_IN_V3

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 4)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 4
    with globaldb.conn.read_ctx() as cursor:
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name IN (?, ?)',
            ('table', 'contract_abi', 'contract_data'),
        )
        assert cursor.fetchone()[0] == 2
        expected_contracts_length = 93 - 1 + 1 + 3 + 1  # len(eth_contracts) + 1 in dxdao file -1 by removing multicall1 + 3 the new optimism contracts + by adding liquity staking  # noqa: E501
        cursor.execute('SELECT COUNT(*) FROM contract_data')
        assert cursor.fetchone()[0] == expected_contracts_length

        groups = [MAKERDAO_ABI_GROUP_1, MAKERDAO_ABI_GROUP_2, MAKERDAO_ABI_GROUP_3, YEARN_ABI_GROUP_1, YEARN_ABI_GROUP_2, YEARN_ABI_GROUP_3, YEARN_ABI_GROUP_4]  # noqa: E501
        cursor.execute('SELECT COUNT(*) FROM contract_abi')
        assert cursor.fetchone()[0] == (  # len(eth_abi) + contracts_length - uniswap_NFT_MANAGER - 3 optimism contracts that share ABI with mainnet - len(7 abi groups) + 7  # noqa: E501
            15 +
            expected_contracts_length - 1 - 3 -
            sum(len(x) for x in groups) +
            len(groups)
        )

        # check balance scan, multicall and ds proxy registry are fine and in both chains
        cursor.execute('SELECT id from contract_abi WHERE name=?', ('BALANCE_SCAN',))
        balancescan_abi_id = cursor.fetchone()[0]
        cursor.execute('SELECT id from contract_abi WHERE name=?', ('MULTICALL2',))
        multicall_abi_id = cursor.fetchone()[0]
        cursor.execute('SELECT id from contract_abi WHERE name=?', ('DS_PROXY_REGISTRY',))
        ds_registry_abi_id = cursor.fetchone()[0]
        result = cursor.execute(
            'SELECT address, chain_id, abi, deployed_block FROM contract_data WHERE name=? ORDER BY chain_id',  # noqa: E501
            ('BALANCE_SCAN',),
        ).fetchall()
        assert result == [
            ('0x86F25b64e1Fe4C5162cDEeD5245575D32eC549db', 1, balancescan_abi_id, 9665853),
            ('0x1e21bc42FaF802A0F115dC998e2F0d522aDb1F68', 10, balancescan_abi_id, 46787373),
        ]
        result = cursor.execute(
            'SELECT address, chain_id, abi, deployed_block FROM contract_data WHERE name=? ORDER BY chain_id',  # noqa: E501
            ('MULTICALL2',),
        ).fetchall()
        assert result == [
            ('0x5BA1e12693Dc8F9c48aAD8770482f4739bEeD696', 1, multicall_abi_id, 12336033),
            ('0x2DC0E2aa608532Da689e89e237dF582B783E552C', 10, multicall_abi_id, 722566),
        ]
        result = cursor.execute(
            'SELECT address, chain_id, abi, deployed_block FROM contract_data WHERE name=? ORDER BY chain_id',  # noqa: E501
            ('DS_PROXY_REGISTRY',),
        ).fetchall()
        assert result == [
            ('0x4678f0a6958e4D2Bc4F1BAF7Bc52E8F3564f3fE4', 1, ds_registry_abi_id, 5834629),
            ('0x283Cc5C26e53D66ed2Ea252D986F094B37E6e895', 10, ds_registry_abi_id, 2944824),
        ]

        # check that old names are not in there
        assert cursor.execute(
            'SELECT COUNT(*) from contract_abi WHERE name in (?, ?, ?)',
            ('ETH_SCAN', 'ETH_MULTICALL', 'ETH_MULTICALL2'),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) from contract_data WHERE name in (?, ?, ?)',
            ('ETH_SCAN', 'ETH_MULTICALL', 'ETH_MULTICALL2'),
        ).fetchone()[0] == 0

        cursor.execute('SELECT COUNT(*) FROM asset_collections')
        assert cursor.fetchone()[0] == _count_sql_file_sentences('populate_asset_collections.sql')
        cursor.execute('SELECT COUNT(*) FROM multiasset_mappings')
        assert cursor.fetchone()[0] == _count_sql_file_sentences('populate_multiasset_mappings.sql')  # noqa: E501
        assert GlobalDBHandler.get_schema_version() == 4

        # test that the blockchain column is nullable
        with globaldb.conn.write_ctx() as write_cursor:
            write_cursor.execute("INSERT INTO address_book(address, blockchain, name) VALUES ('0xc37b40ABdB939635068d3c5f13E7faF686F03B65', NULL, 'yabir everywhere')")  # noqa: E501

        # test that address book entries were kept
        cursor.execute('SELECT * FROM address_book')
        assert cursor.fetchall() == [
            ('0xc37b40ABdB939635068d3c5f13E7faF686F03B65', 'ETH', 'yabir secret account'),
            ('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12', 'ETH', 'lefteris GTC'),
            ('0xc37b40ABdB939635068d3c5f13E7faF686F03B65', None, 'yabir everywhere'),
        ]

        # check that yearn tokens got their protocol updated
        cursor.execute('SELECT COUNT(*) from evm_tokens WHERE protocol=?', ('yearn-v1',))
        assert cursor.fetchone()[0] == 0
        cursor.execute('SELECT COUNT(*) from evm_tokens WHERE protocol=?', ('yearn_vaults_v1',))
        assert cursor.fetchone()[0] == YEARN_V1_ASSETS_IN_V3


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v4_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [4])
@pytest.mark.parametrize('reload_user_assets', [False])
@freeze_time('2023-03-20')  # freezing time just to make sure comparisons of timestamps won't fail
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v4_v5(globaldb: GlobalDBHandler, messages_aggregator):
    """Test the global DB upgrade from v4 to v5"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        assert globaldb.get_setting_value('version', 0) == 4
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name=?',
            ('table', 'default_rpc_nodes'),
        )
        assert cursor.fetchone()[0] == 0
        last_queried_ts = globaldb_get_general_cache_last_queried_ts_by_key(
            cursor=cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS,),
        )
        assert last_queried_ts == Timestamp(1676727187)  # 1676727187 is just some random value in the db  # noqa: E501
        pool_tokens_in_global_db = globaldb_get_general_cache_keys_and_values_like(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS,),
        )
        assert len(pool_tokens_in_global_db) > 0, 'There should be some pool tokens set'
        contracts_before_upgrade = cursor.execute(
            'SELECT address, chain_id, abi, deployed_block FROM contract_data',
        ).fetchall()
        assert len(contracts_before_upgrade) > 0, 'There should be some contracts'
        columns = [column_data[1] for column_data in cursor.execute('PRAGMA table_info(contract_data)')]  # noqa: E501
        assert 'name' in columns, 'The name column should be in the contract_data table'

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 5)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 5

    with globaldb.conn.read_ctx() as cursor:
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name=?',
            ('table', 'default_rpc_nodes'),
        )
        assert cursor.fetchone()[0] == 1

        # check that we have five nodes for each chain
        nodes_file_path = Path(__file__).resolve().parent.parent.parent.parent / 'data' / 'nodes.json'  # noqa: E501
        nodes_info = json.loads(nodes_file_path.read_text(encoding='utf8'))
        cursor.execute('SELECT COUNT(*) FROM default_rpc_nodes')
        assert cursor.fetchone()[0] == len(nodes_info)
        nodes_tuples_from_file = [
            (idx, node['name'], node['endpoint'], int(False), int(True), str(node['weight']), node['blockchain'])  # noqa: E501
            for idx, node in enumerate(nodes_info, start=1)
        ]

        nodes_tuples_from_db = cursor.execute('SELECT * FROM default_rpc_nodes').fetchall()
        assert nodes_tuples_from_db == nodes_tuples_from_file

        last_queried_ts = globaldb_get_general_cache_last_queried_ts_by_key(
            cursor=cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS,),
        )
        assert last_queried_ts == Timestamp(0)
        pool_tokens_in_global_db = globaldb_get_general_cache_keys_and_values_like(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS,),
        )
        assert len(pool_tokens_in_global_db) == 0, 'All curve pool tokens should have been deleted'
        contracts_after_upgrade = cursor.execute('SELECT * FROM contract_data').fetchall()
        assert contracts_after_upgrade == contracts_before_upgrade
        columns = [column_data[1] for column_data in cursor.execute('PRAGMA table_info(contract_data)')]  # noqa: E501
        assert 'name' not in columns, 'The name column should not be in the contract_data table'


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v5_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [5])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v5_v6(globaldb: GlobalDBHandler, messages_aggregator):
    """Test the global DB upgrade from v5 to v6"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        # check that unique_cache table is not present in the database
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name=?',
            ('table', 'unique_cache'),
        )
        assert cursor.fetchone()[0] == 0
        # get number of entries in general_cache before upgrade
        cursor.execute('SELECT COUNT(*) FROM general_cache')
        gen_cache_content_before = cursor.fetchone()[0]
        # check that unique_cache_keys content are still in general_cache
        unique_keys_to_num_entries = {}
        gen_cache_unique_key_content = 0
        for key_part in V5_V6_UPGRADE_UNIQUE_CACHE_KEYS:
            cursor.execute(
                'SELECT COUNT(*) FROM general_cache WHERE key LIKE ?',
                (f'{key_part.serialize()}%',),
            )
            unique_keys_to_num_entries[key_part] = int(cursor.fetchone()[0])
            gen_cache_unique_key_content += unique_keys_to_num_entries[key_part]

        # create a set of the old entries ensuring that the rows have checksummed addresses
        # for the identifiers in multiasset_mappings
        old_multiasset_mappings = set()
        cursor.execute('SELECT * FROM multiasset_mappings ORDER BY collection_id, asset')
        for collection_id, asset_id in cursor:
            address = asset_id.split(':')[-1]
            checksummed_address = to_checksum_address(address)
            new_id = asset_id.replace(address, checksummed_address)
            old_multiasset_mappings.add((collection_id, new_id))

    with globaldb.conn.write_ctx() as write_cursor:
        # add some dummy data into cache to verify behaviour during transfer.
        test_cache_key = next(iter(V5_V6_UPGRADE_UNIQUE_CACHE_KEYS)).serialize() + 'test'
        values = ['abc', 'xyz', '123']
        tuples = [(test_cache_key, value, ts_now()) for value in values]
        write_cursor.executemany(
            'INSERT OR REPLACE INTO general_cache '
            '(key, value, last_queried_ts) VALUES (?, ?, ?)',
            tuples,
        )

        # test you can add multiple combos of collection id and asset before upgrade
        write_cursor.execute(
            'INSERT INTO multiasset_mappings(collection_id, asset) VALUES(?, ?)',
            (7, 'eip155:1/erc20:0xD46bA6D942050d489DBd938a2C909A5d5039A161'),
        )
        write_cursor.execute(  # delete to preserve correctness and add 1 back
            'DELETE FROM multiasset_mappings WHERE collection_id=? AND asset=?',
            (7, 'eip155:1/erc20:0xD46bA6D942050d489DBd938a2C909A5d5039A161'),
        )
        write_cursor.execute(
            'INSERT INTO multiasset_mappings(collection_id, asset) VALUES(?, ?)',
            (7, 'eip155:1/erc20:0xD46bA6D942050d489DBd938a2C909A5d5039A161'),
        )

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 6)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )
    assert globaldb.get_setting_value('version', 0) == 6
    with globaldb.conn.read_ctx() as cursor:
        # check that unique_cache table is present in the database
        cursor.execute(
            'SELECT COUNT(*) FROM sqlite_master WHERE type=? and name=?',
            ('table', 'unique_cache'),
        )
        assert cursor.fetchone()[0] == 1
        # check that of dummy entry, only first value is transferred to unique_cache
        value = globaldb_get_unique_cache_value(cursor, (next(iter(V5_V6_UPGRADE_UNIQUE_CACHE_KEYS)), 'test'))  # type: ignore  # noqa: E501
        assert value == values[0]

        with globaldb.conn.write_ctx() as write_cursor:
            # delete dummy entry to maintain db consistency
            write_cursor.execute('DELETE FROM unique_cache WHERE key=?', (test_cache_key,))

            # Check we can't add already existing collection_id + asset to multiasset_mappings
            with pytest.raises(IntegrityError):
                write_cursor.execute(
                    'INSERT INTO multiasset_mappings(collection_id, asset) VALUES(?, ?)',
                    (7, 'eip155:1/erc20:0xD46bA6D942050d489DBd938a2C909A5d5039A161'),
                )

        # check that appropriate cache data is transferred
        for key_part in V5_V6_UPGRADE_UNIQUE_CACHE_KEYS:
            cursor.execute(
                'SELECT COUNT(*) FROM unique_cache WHERE key LIKE ?',
                (f'{key_part.serialize()}%',),
            )
            assert cursor.fetchone()[0] == unique_keys_to_num_entries[key_part]
            cursor.execute(
                'SELECT COUNT(*) FROM general_cache WHERE key LIKE ?',
                (f'{key_part.serialize()}%',),
            )
            assert cursor.fetchone()[0] == 0
        unique_cache_content = cursor.execute('SELECT COUNT(*) FROM unique_cache').fetchone()[0]
        # get number of entries in general_cache after upgrade
        gen_cache_content_after = cursor.execute('SELECT COUNT(*) FROM general_cache').fetchone()[0]  # noqa: E501
        assert gen_cache_unique_key_content == unique_cache_content
        assert gen_cache_content_before == gen_cache_content_after + gen_cache_unique_key_content
        assert set(cursor.execute(
            'SELECT * FROM multiasset_mappings ORDER BY collection_id, asset',
        )) == old_multiasset_mappings

        # test that the VELO asset got deleted
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?',
            ('VELO',),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) FROM common_asset_details WHERE identifier=?',
            ('VELO',),
        ).fetchone()[0] == 0


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v6_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [6])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v6_v7(globaldb: GlobalDBHandler, messages_aggregator):
    """Test the global DB upgrade from v6 to v7"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        # check that location_asset_mappings table is not present in the database
        assert table_exists(
            cursor=cursor,
            name='location_asset_mappings',
        ) is False
        # check that location_unsupported_assets table is not present in the database
        assert table_exists(
            cursor=cursor,
            name='location_unsupported_assets',
        ) is False

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 7)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )
    assert globaldb.get_setting_value('version', 0) == 7
    with globaldb.conn.read_ctx() as cursor:
        # check that location_asset_mappings table is present in the database
        assert table_exists(
            cursor=cursor,
            name='location_asset_mappings',
            schema="""CREATE TABLE IF NOT EXISTS location_asset_mappings (
                location TEXT,
                exchange_symbol TEXT NOT NULL,
                local_id TEXT NOT NULL COLLATE NOCASE,
                UNIQUE (location, exchange_symbol)
            );""",
        ) is True

        # check that location_unsupported_assets table is present in the database
        assert table_exists(
            cursor=cursor,
            name='location_unsupported_assets',
            schema="""CREATE TABLE IF NOT EXISTS location_unsupported_assets (
                location CHAR(1) NOT NULL,
                exchange_symbol TEXT NOT NULL,
                UNIQUE (location, exchange_symbol)
            );""",
        ) is True

        # check that correct number of exchanges mappings are present.
        # exact values can be tested by pasting this gist here and running it
        # https://gist.github.com/OjusWiZard/0a9544ac4e985be08736cc3296e3e0d3
        for exchange, expected_mappings_count in (
            (None, 33),
            (v53_char('kraken'), 228),
            (v53_char('poloniex'), 147),
            (v53_char('bittrex'), 121),
            (v53_char('binance'), 135),
            (v53_char('coinbase'), 78),
            (v53_char('coinbasepro'), 82),
            (v53_char('gemini'), 26),
            (v53_char('cryptocom'), 0),
            (v53_char('bitstamp'), 16),
            (v53_char('bitfinex'), 60),
            (v53_char('iconomi'), 36),
            (v53_char('kucoin'), 233),
            (v53_char('ftx'), 45),
            (v53_char('nexo'), 2),
            (v53_char('blockfi'), 5),
            (v53_char('uphold'), 37),
            (v53_char('bitpanda'), 41),
            (v53_char('okx'), 65),
            (v53_char('woo'), 32),
            (v53_char('bybit'), 78),
        ):
            assert cursor.execute(
                'SELECT COUNT(*) FROM location_asset_mappings WHERE location IS ?', (exchange,),
            ).fetchone()[0] == expected_mappings_count, f'Expected amount of mappings for {exchange} is not {expected_mappings_count}'  # noqa: E501

        # check that correct number of unsupported assets are present.
        # exact values can be tested by pasting this gist here and running it
        # https://gist.github.com/OjusWiZard/0a9544ac4e985be08736cc3296e3e0d3
        for location, expected_mappings_count in (
            (v53_char('binance'), 22),
            (v53_char('bitfinex'), 10),
            (v53_char('bittrex'), 125),
            (v53_char('ftx'), 65),
            (v53_char('gemini'), 10),
            (v53_char('iconomi'), 4),
            (v53_char('kucoin'), 233),
            (v53_char('okx'), 7),
            (v53_char('poloniex'), 133),
        ):
            assert cursor.execute(
                'SELECT COUNT(*) FROM location_unsupported_assets WHERE location = ?', (location,),
            ).fetchone()[0] == expected_mappings_count


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v7_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [7])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
# Resolving the fixture's currency needs asset tables that v7 predates.
@pytest.mark.parametrize('db_settings', [{'main_currency': None}])
def test_upgrade_v7_v8(globaldb: GlobalDBHandler, messages_aggregator, database):
    """Test the global DB upgrade from v7 to v8"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT protocol from evm_tokens where identifier=?',
            ('eip155:1/erc20:0xA0b73E1Ff0B80914AB6fe0444E65848C4C34450b',),
        ).fetchone()[0] == 'spam'
        assert cursor.execute(
            'SELECT COUNT(*) from general_cache where key=? AND value=?',
            ('SPAM_ASSET_FALSE_POSITIVE', 'eip155:1/erc20:0xA0b73E1Ff0B80914AB6fe0444E65848C4C34450b'),  # noqa: E501
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) FROM contract_data WHERE address=?',
            ('0xAB392016859663Ce1267f8f243f9F2C02d93bad8',),
        ).fetchone()[0] == 1

        # check that asset asset_collections table have duplicated entries
        unique_entries = {}
        duplicated_entries = set()
        for collection_id, name, symbol in cursor.execute('SELECT id, name, symbol FROM asset_collections;'):  # noqa: E501
            if (name, symbol) not in unique_entries:
                unique_entries[name, symbol] = collection_id
            else:
                duplicated_entries.add((collection_id, name, symbol))

        v7_multiasset_mappings = cursor.execute(
            'SELECT rowid, collection_id, asset FROM multiasset_mappings;',
        ).fetchall()

        cached_lp_tokens = set(cursor.execute("SELECT value FROM general_cache WHERE key LIKE 'CURVE_LP_TOKENS%'").fetchall())  # noqa: E501
        cached_pool_tokens = set(cursor.execute("SELECT value FROM general_cache WHERE key LIKE 'CURVE_POOL_TOKENS%'").fetchall())  # noqa: E501
        cached_underlying_tokens = set(cursor.execute("SELECT value FROM general_cache WHERE key LIKE 'CURVE_POOL_UNDERLYING_TOKENS%'").fetchall())  # noqa: E501
        cached_gauges = set(cursor.execute("SELECT value FROM unique_cache WHERE key LIKE 'CURVE_GAUGE_ADDRESS%'").fetchall())  # noqa: E501
        cached_pools = set(cursor.execute("SELECT value FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS%'").fetchall())  # noqa: E501

        assert len(cached_lp_tokens) == 973
        assert len(cached_pool_tokens) == 555
        assert len(cached_underlying_tokens) == 202
        assert len(cached_gauges) == 536
        assert len(cached_pools) == 973

        # cache with new keys doesn't exist yet
        assert cursor.execute("SELECT COUNT(*) FROM general_cache WHERE key LIKE 'CURVE_LP_TOKENS1%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM general_cache WHERE key LIKE 'CURVE_POOL_TOKENS1%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'CURVE_GAUGE_ADDRESS1%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS1%'").fetchone()[0] == 0  # noqa: E501

        # before update, the cache is not eligible to refresh, because last_queried_ts is ts_now()
        with globaldb.conn.write_ctx() as write_cursor:
            write_cursor.execute('UPDATE general_cache SET last_queried_ts=? WHERE key LIKE ?', (ts_now(), 'CURVE_LP_TOKENS%'))  # noqa: E501
        assert should_update_protocol_cache(database, CacheType.CURVE_LP_TOKENS) is False

    assert unique_entries['Wormhole Token', 'W'] == 263
    assert unique_entries['TokenFi', 'TOKEN'] == 264
    assert unique_entries['HTX', 'HTX'] == 265
    assert unique_entries['Kyber Network Crystal v2', 'KNC'] == 301
    assert unique_entries['PancakeSwap Token', 'CAKE'] == 302
    assert (262, 'Starknet', 'STRK') in duplicated_entries
    assert (303, 'Starknet', 'STRK') in duplicated_entries
    assert (304, 'Wormhole Token', 'W') in duplicated_entries
    assert (305, 'TokenFi', 'TOKEN') in duplicated_entries
    assert (306, 'HTX', 'HTX') in duplicated_entries

    # execute upgrade
    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 8)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )
    assert globaldb.get_setting_value('version', 0) == 8

    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT protocol from evm_tokens where identifier=?',
            ('eip155:1/erc20:0xA0b73E1Ff0B80914AB6fe0444E65848C4C34450b',),
        ).fetchone()[0] is None
        assert cursor.execute(
            'SELECT COUNT(*) from general_cache where key=? AND value=?',
            ('SPAM_ASSET_FALSE_POSITIVE', 'eip155:1/erc20:0xA0b73E1Ff0B80914AB6fe0444E65848C4C34450b'),  # noqa: E501
        ).fetchone()[0] == 1

        # check that asset_collections have unique entries now with correctly mapped ids
        assert table_exists(
            cursor=cursor,
            name='asset_collections',
            schema="""CREATE TABLE IF NOT EXISTS asset_collections (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                UNIQUE(name, symbol))
            """,
        ) is True

        for collection_id, name, symbol in (
            (260, 'Moon App', 'APP'),
            (261, 'Starknet', 'STRK'),
            (262, 'Wormhole Token', 'W'),
            (263, 'TokenFi', 'TOKEN'),
            (264, 'HTX', 'HTX'),
            (300, 'Kyber Network Crystal v2', 'KNC'),
            (301, 'PancakeSwap Token', 'CAKE'),
        ):
            assert cursor.execute(
                'SELECT COUNT(*) FROM asset_collections WHERE id=? AND name=? AND symbol=?',
                (collection_id, name, symbol),
            ).fetchone()[0] == 1

        # and multiasset_mappings are exactly same
        assert v7_multiasset_mappings == cursor.execute(
            'SELECT rowid, collection_id, asset FROM multiasset_mappings;',
        ).fetchall()

        assert cursor.execute(
            'SELECT COUNT(*) FROM contract_data WHERE address=?',
            ('0xAB392016859663Ce1267f8f243f9F2C02d93bad8',),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) FROM contract_data WHERE address=?',
            ('0xc97EE9490F4e3A3136A513DB38E3C7b47e69303B',),
        ).fetchone()[0] == 1

        # previous keys were deleted
        assert cursor.execute("SELECT COUNT(*) FROM general_cache WHERE key LIKE 'CURVE_LP_TOKENS0x%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM general_cache WHERE key LIKE 'CURVE_POOL_TOKENS0x%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'CURVE_GAUGE_ADDRESS0x%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS0x%'").fetchone()[0] == 0  # noqa: E501

        # values are same as in v7 with key containing the chain id
        assert set(cursor.execute("SELECT value FROM general_cache WHERE key LIKE 'CURVE_LP_TOKENS1%'").fetchall()) == cached_lp_tokens  # noqa: E501
        assert set(cursor.execute("SELECT value FROM general_cache WHERE key LIKE 'CURVE_POOL_TOKENS1%'").fetchall()) == cached_pool_tokens  # noqa: E501
        assert set(cursor.execute("SELECT value FROM unique_cache WHERE key LIKE 'CURVE_GAUGE_ADDRESS1%'").fetchall()) == cached_gauges  # noqa: E501
        assert set(cursor.execute("SELECT value FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS1%'").fetchall()) == cached_pools  # noqa: E501

        # CURVE_POOL_UNDERLYING_TOKENS should be deleted
        assert cursor.execute("SELECT COUNT(*) FROM general_cache WHERE key LIKE 'CURVE_POOL_UNDERLYING_TOKENS%'").fetchone()[0] == 0  # noqa: E501

        # ensure that now curve cache should be eligible to update
        assert should_update_protocol_cache(database, CacheType.CURVE_LP_TOKENS, '1') is True

    with (
        pytest.raises(IntegrityError),
        globaldb.conn.write_ctx() as write_cursor,
    ):
        write_cursor.execute(
            "INSERT INTO contract_abi(id, value, name) SELECT 100, value, 'yabir' FROM contract_abi WHERE id=1",  # noqa: E501
        )  # test that raises unique error when trying to copy an existing abi


@pytest.mark.parametrize('custom_globaldb', ['v8_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [8])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v8_v9(globaldb: GlobalDBHandler, messages_aggregator):
    """We use version 8 of the globaldb at 1.34.3 and we set the
    target_globaldb_version to version 8 to avoid an automatic update of the globaldb
    and insert some data in it before updating to v9.
    """
    bad_address, tether_address = '0xc37b40ABdB939635068d3c5f13E7faF686F03B65', '0x94b008aA00579c1307B0EF2c499aD98a8ce58e58'  # noqa: E501
    inserted_rows = [
        (bad_address, 'yabir.eth', None),
        (bad_address, 'yabirgb.eth', None),
        (tether_address, 'Black Tether', None),
    ]
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO address_book (address, name, blockchain) VALUES (?, ?, ?)',
            inserted_rows,
        )
        write_cursor.execute(
            "INSERT OR REPLACE INTO general_cache ('key', 'value', 'last_queried_ts') "
            "VALUES (?, ?, ?);",
            ('CURVE_LP_TOKENS1', '0xEd4064f376cB8d68F770FB1Ff088a3d0F3FF5c4d', 0),
        )  # entry to ensure that cache with wrong entries gets cleared correctly
        write_cursor.execute(
            'INSERT INTO underlying_tokens_list (identifier, parent_token_entry, weight) VALUES (?, ?, ?)',  # noqa: E501
            (A_USDT.identifier, A_USDT.identifier, 1),
        )
        write_cursor.execute(
            'INSERT INTO underlying_tokens_list (identifier, parent_token_entry, weight) VALUES (?, ?, ?)',  # noqa: E501
            (A_PAX.identifier, A_PAX.identifier, 1),
        )

    with globaldb.conn.read_ctx() as cursor:  # check we have the wrong case of an underlying token with itself as underlying in the Global DB before the upgrade  # noqa: E501
        underlying_count_before = cursor.execute(
            'SELECT COUNT(*) FROM underlying_tokens_list',
        ).fetchone()[0]
        assert cursor.execute(
            'SELECT COUNT(*) FROM underlying_tokens_list WHERE identifier=parent_token_entry',
        ).fetchone()[0] == 2

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 9)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 9
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(
            cursor=cursor,
            name='address_book',
            schema="""
            CREATE TABLE IF NOT EXISTS address_book (
                address TEXT NOT NULL,
                blockchain TEXT NOT NULL,
                name TEXT NOT NULL,
                PRIMARY KEY(address, blockchain)
            );
            """,
        )
        assert cursor.execute(
            'SELECT * FROM address_book WHERE address IN (?, ?)',
            (bad_address, tether_address),
        ).fetchall() == [
            (tether_address, 'NONE', 'Black Tether'),
            (bad_address, 'NONE', 'yabirgb.eth'),
        ]
        assert len(cursor.execute(
            "SELECT * FROM price_history_source_types WHERE type IN ('G', 'H') AND seq IN (7, 8);",
        ).fetchall()) == 2
        assert cursor.execute(
            "SELECT last_queried_ts FROM general_cache WHERE key LIKE 'CURVE_LP_TOKENS%' "
            'ORDER BY last_queried_ts ASC LIMIT 2',
        ).fetchall() == [(1718795451,), (1718795451,)]
        assert cursor.execute(  # Check that the two underlying tokens that havethemselves as underlying have been removed  # noqa: E501
            'SELECT COUNT(*) FROM underlying_tokens_list',
        ).fetchone()[0] == underlying_count_before - 2
        assert cursor.execute(
            'SELECT COUNT(*) FROM underlying_tokens_list WHERE identifier=parent_token_entry',
        ).fetchone()[0] == 0


@pytest.mark.parametrize('custom_globaldb', ['v9_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [9])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v9_v10(globaldb: GlobalDBHandler, messages_aggregator):
    """Test upgrade from v9 to v10 which adds main_asset column to asset_collections"""
    with globaldb.conn.read_ctx() as cursor:
        assert not column_exists(
            cursor=cursor,
            table_name='asset_collections',
            column_name='main_asset',
        )
        # get all collection groups and their first assets before upgrade
        pre_upgrade_groups = cursor.execute("""
            SELECT collection_id, MIN(asset) as first_asset
            FROM multiasset_mappings
            GROUP BY collection_id
            ORDER BY collection_id
        """).fetchall()

        mappings_count = cursor.execute('SELECT COUNT(*) FROM multiasset_mappings').fetchone()[0]

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 10)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 10

    with globaldb.conn.read_ctx() as cursor:
        assert column_exists(
            cursor=cursor,
            table_name='asset_collections',
            column_name='main_asset',
        )

        # verify number of mappings hasn't changed
        assert cursor.execute('SELECT COUNT(*) FROM multiasset_mappings').fetchone()[0] == mappings_count  # noqa: E501

        # verify each collection has its main asset properly set in asset_collections
        for collection_id, first_asset in pre_upgrade_groups:
            cursor.execute('SELECT main_asset FROM asset_collections WHERE id=?', (collection_id,))
            result = cursor.fetchone()
            if collection_id == 23:  # DAI special case
                assert result[0] == 'eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F'
            else:
                assert result[0] == first_asset


@pytest.mark.parametrize('custom_globaldb', ['v10_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [10])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v10_v11(globaldb: GlobalDBHandler, messages_aggregator):
    with globaldb.conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM price_history_source_types WHERE seq = 9')
        assert cursor.fetchone()[0] == 0
        assert len(cursor.execute(
            'SELECT name FROM sqlite_master WHERE type="index" and sql IS NOT NULL',
        ).fetchall()) == 0
        assert cursor.execute("SELECT COUNT(*) FROM asset_types WHERE type IN ('S', 'X')").fetchone()[0] == 2  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE identifier IN ('BIDR', 'TEDDY')").fetchone()[0] == 2  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM common_asset_details WHERE identifier IN ('BIDR', 'TEDDY')").fetchone()[0] == 2  # noqa: E501
        # Make sure that non movable binance assets have their type changed
        assert cursor.execute("SELECT type FROM assets WHERE identifier='BVND'").fetchone()[0] == 'S'  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE identifier='eip155:56/erc20:0x0409633A72D846fc5BBe2f98D88564D35987904D'").fetchone()[0] == 0  # noqa: E501

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 11)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 11
    with globaldb.conn.read_ctx() as cursor:
        cursor.execute('SELECT COUNT(*) FROM price_history_source_types WHERE seq = 9')
        assert cursor.fetchone()[0] == 1
        assert cursor.execute(
            'SELECT name FROM sqlite_master WHERE type="index" and sql IS NOT NULL',
        ).fetchall() == [
            ('idx_assets_identifier',),
            ('idx_evm_tokens_identifier',),
            ('idx_multiasset_mappings_asset',),
            ('idx_asset_collections_main_asset',),
            ('idx_user_owned_assets_asset_id',),
            ('idx_common_assets_identifier',),
            ('idx_price_history_identifier',),
            ('idx_location_mappings_identifier',),
            ('idx_underlying_tokens_lists_identifier',),
            ('idx_binance_pairs_identifier',),
            ('idx_multiasset_mappings_identifier',),
        ]
        assert cursor.execute("SELECT COUNT(*) FROM asset_types WHERE type IN ('S', 'X')").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE identifier IN ('BIDR', 'TEDDY')").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM common_asset_details WHERE identifier IN ('BIDR', 'TEDDY')").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT type FROM assets WHERE identifier='BVND'").fetchone()[0] == 'W'  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE identifier='eip155:56/erc20:0x0409633A72D846fc5BBe2f98D88564D35987904D'").fetchone()[0] == 1  # noqa: E501
        assert cursor.execute("SELECT swapped_for FROM common_asset_details WHERE identifier='PHX'").fetchone()[0] == 'eip155:56/erc20:0x0409633A72D846fc5BBe2f98D88564D35987904D'  # noqa: E501


@pytest.mark.parametrize('custom_globaldb', ['v11_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [11])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v11_v12(globaldb: GlobalDBHandler, messages_aggregator):
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM general_cache WHERE key IN (?, ?, ?, ?)',
            (
                CacheType.VELODROME_POOL_ADDRESS.serialize(),
                CacheType.VELODROME_GAUGE_ADDRESS.serialize(),
                CacheType.AERODROME_POOL_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_ADDRESS.serialize(),
            ),
        ).fetchone()[0] == 1914
        assert cursor.execute(
            'SELECT COUNT(*) FROM general_cache WHERE key IN (?, ?, ?, ?)',
            (
                CacheType.VELODROME_GAUGE_FEE_ADDRESS.serialize(),
                CacheType.VELODROME_GAUGE_BRIBE_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_BRIBE_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_FEE_ADDRESS.serialize(),
            ),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT value, last_queried_ts FROM unique_cache WHERE key = ?',
            (CacheType.CURVE_LENDING_VAULTS.serialize(),),
        ).fetchone() == ('10000', 1741813725)
        assert cursor.execute(
            'SELECT COUNT(*) FROM unique_cache WHERE key LIKE ? ESCAPE ?',
            ('CURVE\\_LENDING\\_VAULT\\_AMM%', '\\'),
        ).fetchone()[0] == 2
        assert cursor.execute(
            'SELECT COUNT(*) FROM unique_cache WHERE key LIKE ? ESCAPE ?',
            ('CURVE\\_LENDING\\_VAULT\\_COLLATERAL\\_TOKEN%', '\\'),
        ).fetchone()[0] == 2
        assert table_exists(cursor=cursor, name='counterparty_asset_mappings') is False
        assert cursor.execute('SELECT COUNT(*) FROM default_rpc_nodes').fetchone()[0] == 41
        assert {row[0] for row in cursor.execute('SELECT name FROM default_rpc_nodes WHERE endpoint=""')} == {  # noqa: E501
            'arbitrum one etherscan',
            'base etherscan',
            'bsc etherscan',
            'etherscan',
            'gnosis etherscan',
            'optimism etherscan',
            'polygon pos etherscan',
            'scroll etherscan',
        }

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 12)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 12
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(cursor=cursor, name='counterparty_asset_mappings') is True
        assert cursor.execute(
            'SELECT COUNT(*) FROM general_cache WHERE key IN (?, ?, ?, ?)',
            (
                CacheType.VELODROME_POOL_ADDRESS.serialize(),
                CacheType.VELODROME_GAUGE_ADDRESS.serialize(),
                CacheType.AERODROME_POOL_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_ADDRESS.serialize(),
            ),
        ).fetchone()[0] == 4420
        assert cursor.execute(
            'SELECT COUNT(*) FROM general_cache WHERE key IN (?, ?, ?, ?)',
            (
                CacheType.VELODROME_GAUGE_FEE_ADDRESS.serialize(),
                CacheType.VELODROME_GAUGE_BRIBE_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_BRIBE_ADDRESS.serialize(),
                CacheType.AERODROME_GAUGE_FEE_ADDRESS.serialize(),
            ),
        ).fetchone()[0] == 1194
        assert cursor.execute(
            'SELECT value, last_queried_ts FROM unique_cache WHERE key = ?',
            (CacheType.CURVE_LENDING_VAULTS.serialize(),),
        ).fetchone() == ('0', 0)
        assert cursor.execute(
            'SELECT COUNT(*) FROM unique_cache WHERE key LIKE ? ESCAPE ?',
            ('CURVE\\_LENDING\\_VAULT\\_AMM%', '\\'),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) FROM unique_cache WHERE key LIKE ? ESCAPE ?',
            ('CURVE\\_LENDING\\_VAULT\\_COLLATERAL\\_TOKEN%', '\\'),
        ).fetchone()[0] == 0
        assert cursor.execute('SELECT COUNT(*) FROM default_rpc_nodes').fetchone()[0] == 33
        assert cursor.execute(
            'SELECT COUNT(*) FROM default_rpc_nodes WHERE endpoint=""',
        ).fetchone()[0] == 0


@pytest.mark.parametrize('custom_globaldb', ['v12_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [12])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v12_v13(globaldb: GlobalDBHandler, messages_aggregator):
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(cursor=cursor, name='solana_tokens') is False
        assert index_exists(cursor=cursor, name='idx_solana_tokens_identifier') is False
        assert cursor.execute("SELECT COUNT(*) FROM token_kinds WHERE token_kind IN ('D', 'E')").fetchone()[0] == 0  # noqa: E501
        assert (solana_tokens_count := cursor.execute("SELECT COUNT(*) FROM assets WHERE type='Y'").fetchone()[0]) == 432  # noqa: E501
        assert cursor.execute("SELECT identifier, name FROM assets WHERE type='Y' LIMIT 10").fetchall() == [  # noqa: E501
            ('COPE', 'Cope'),
            ('FIDA', 'Bonfida'),
            ('HOLY', 'Holy Trinity'),
            ('RAY', 'Raydium'),
            ('MEDIA', 'Media Network'),
            ('STEP', 'Step Finance'),
            ('SNY', 'Synthetify Token'),
            ('MNGO', 'Mango'),
            ('MER-2', 'Mercurial'),
            ('ATLAS', 'Star Atlas'),
        ]
        assert (tokens_before := cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0]) == 12165  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM common_asset_details').fetchone()[0] == tokens_before  # noqa: E501
        assert cursor.execute('SELECT main_asset FROM asset_collections WHERE id IN (500, 501, 502) ORDER BY id').fetchall() == [  # noqa: E501
            ('COPE',),
            ('RAY',),
            ('MNGO',),
        ]
        assert cursor.execute('SELECT asset FROM multiasset_mappings WHERE collection_id IN (500, 501, 502) ORDER BY collection_id').fetchall() == [  # noqa: E501
            ('COPE',),
            ('RAY',),
            ('MNGO',),
        ]
        assert cursor.execute('SELECT * FROM user_owned_assets').fetchall() == [
            ('COPE',),
            ('RAY',),
            ('MNGO',),
        ]
        assert cursor.execute('SELECT from_asset, to_asset FROM price_history').fetchall() == [
            ('COPE', 'USD'),
            ('MNGO', 'ETH'),
            ('USD', 'RAY'),
        ]
        assert cursor.execute("SELECT exchange_symbol, local_id FROM location_asset_mappings WHERE exchange_symbol IN ('TRISIG', 'TRUMPSOL')").fetchall() == [  # noqa: E501
            ('TRISIG', 'TRISIG'),
            ('TRUMPSOL', 'TRUMP'),
            ('TRISIG', 'TRISIG'),
        ]
        assert cursor.execute("SELECT symbol, local_id FROM counterparty_asset_mappings WHERE symbol IN ('BONK', 'WIF', 'POPCAT')").fetchall() == [  # noqa: E501
            ('BONK', 'BONK'),
            ('WIF', 'WIF'),
            ('POPCAT', 'POPCAT'),
        ]
        assert cursor.execute('SELECT base_asset, quote_asset FROM binance_pairs').fetchall() == [
            ('COPE', 'USDT'),
            ('MNGO', 'USDT'),
            ('RAY', 'BUSD'),
        ]
        assert cursor.execute("SELECT identifier, name FROM assets WHERE type='Y' AND identifier IN ('HODLER','LAND','LEMON')").fetchall() == (user_added_tokens_before := [  # tokens that were added manually  # noqa: E501
            ('HODLER', 'The Little Hodler'),
            ('LAND', 'The Real Goal'),
            ('LEMON', 'Dog Stolen From Tesla'),
        ])
        assert table_exists(cursor=cursor, name='user_added_solana_tokens') is False

        protocol_mapping = {
            'aerodrome_pool': 'aerodrome',
            'velodrome_pool': 'velodrome',
            'pickle_jar': 'pickle finance',
            'SLP': 'sushiswap-v2',
            'UNI-V2': 'uniswap-v2',
            'UNI-V3': 'uniswap-v3',
            'yearn_vaults_v1': 'yearn-v1',
            'yearn_vaults_v2': 'yearn-v2',
            'yearn_vaults_v3': 'yearn-v3',
            'curve_pool': 'curve',
            'curve_lending_vaults': 'curve',
            'pendle': 'pendle',
            'hop_lp': 'hop',
            'morpho_vaults': 'morpho',
        }
        # Check that protocol names are still in old format before upgrade
        assert (protocol_tokens_count := cursor.execute(
            f"SELECT COUNT(*) FROM evm_tokens WHERE protocol IN ({','.join(['?' for _ in protocol_mapping])})",  # noqa: E501
            tuple(protocol_mapping),
        ).fetchone()[0]) > 0

        balancer_cache_mapping = {  # define before/after mapping for cache keys
            'BALANCER_GAUGES11': 'BALANCER_V1_GAUGES1',
            'BALANCER_GAUGES12': 'BALANCER_V2_GAUGES1',
            'BALANCER_GAUGES1001': 'BALANCER_V1_GAUGES100',
            'BALANCER_GAUGES1002': 'BALANCER_V2_GAUGES100',
            'BALANCER_GAUGES421611': 'BALANCER_V1_GAUGES42161',
            'BALANCER_GAUGES1372': 'BALANCER_V2_GAUGES137',
            'BALANCER_GAUGES84532': 'BALANCER_V2_GAUGES8453',
        }
        # Count existing balancer cache entries before upgrade
        assert (balancer_gauges := cursor.execute("SELECT key FROM general_cache WHERE key LIKE 'BALANCER_GAUGES%'").fetchall()) == [  # noqa: E501
            ('BALANCER_GAUGES1001',),
            ('BALANCER_GAUGES1002',),
            ('BALANCER_GAUGES11',),
            ('BALANCER_GAUGES11',),
            ('BALANCER_GAUGES12',),
            ('BALANCER_GAUGES12',),
            ('BALANCER_GAUGES1372',),
            ('BALANCER_GAUGES1462',),  # this is a malformed/invalid cache entry(balancer v2 is not on sonic chain)  # noqa: E501
            ('BALANCER_GAUGES421611',),
            ('BALANCER_GAUGES84532',),
        ]
        # Check several mappings that will be affected and get the existing mapping counts.
        assert cursor.execute(
            "SELECT * FROM location_asset_mappings WHERE exchange_symbol IN ('ABC', 'XYZ')",
        ).fetchall() == [('u', 'XYZ', 'BTC'), ('u', 'ABC', 'ETH'), ('G', 'ABC', 'ETH')]
        assert cursor.execute(
            "SELECT * FROM location_asset_mappings WHERE location = 'S'",
        ).fetchall() == [
            ('S', 'CAKE', 'eip155:56/erc20:0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82'),
            ('S', 'D', 'eip155:1/erc20:0x33b481CbBF3c24f2B3184Ee7Cb02dAAD1C4F49A8'),
        ]
        existing_binance_mapping_count = cursor.execute(
            "SELECT COUNT(*) FROM location_asset_mappings WHERE location = 'E'",
        ).fetchone()[0]
        # Verify some coinbasepro mappings exist
        existing_coinbasepro_mapping_count = cursor.execute(
            "SELECT COUNT(*) FROM location_asset_mappings WHERE location = 'K'",
        ).fetchone()[0]
        assert existing_coinbasepro_mapping_count > 0

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 13)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 13
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(cursor=cursor, name='solana_tokens') is True
        assert index_exists(cursor=cursor, name='idx_solana_tokens_identifier') is True
        assert cursor.execute("SELECT COUNT(*) FROM token_kinds WHERE token_kind IN ('D', 'E')").fetchone()[0] == 2  # noqa: E501
        assert cursor.execute("SELECT identifier, name FROM assets WHERE type='Y' LIMIT 10").fetchall() == [  # noqa: E501
            (cope_identifier := 'solana/token:8HGyAAB1yoM1ttS7pXjHMa3dukTFGQggnFFH3hJZgzQh', 'Cope'),  # noqa: E501
            ('solana/token:EchesyfXePKdLtoiZSL8pBe8Myagyy8ZRqsACNCFGnvp', 'Bonfida'),
            ('solana/token:3GECTP7H4Tww3w8jEPJCJtXUtXxiZty31S9szs84CcwQ', 'Holy Trinity'),
            (raydium_identifier := 'solana/token:4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R', 'Raydium'),  # noqa: E501
            ('solana/token:ETAtLmCmsoiEEKfNrHKJ2kYy3MoABhU6NQvpSfij5tDs', 'Media Network'),
            ('solana/token:StepAscQoEioFxxWGnh2sLBDFp9d8rvKz2Yp39iDpyT', 'Step Finance'),
            ('solana/token:4dmKkXNHdgYsXqBHCuMikNQWwVomZURhYvkkX5c4pQ7y', 'Synthetify Token'),
            (mango_identifier := 'solana/token:MangoCzJ36AjZyKwVj3VnYU4GTonjfVEnJmvvWaxLac', 'Mango'),  # noqa: E501
            ('solana/token:MERt85fc5boKw3BW1eYdxonEuJNvXbiMbs6hvheau5K', 'Mercurial'),
            ('solana/token:ATLASXmbPQxBUYbxPsV97usA3fPQYEqzQBUHgiFCUsXx', 'Star Atlas'),
        ]
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE identifier IN ('HODLSOL','TRISIG')").fetchone()[0] == 0  # noqa: E501
        # solana_tokens count reduced by 5: 2 duplicates removed + 3 user-added tokens migrated to AssetType.OTHER i.e. 'W'  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM solana_tokens').fetchone()[0] == solana_tokens_count - 5  # noqa: E501
        # token count reduced by 2 due to removal of duplicate HODLSOL and TRISIG entries
        assert cursor.execute('SELECT COUNT(*) FROM assets').fetchone()[0] == tokens_before - 2
        assert cursor.execute('SELECT COUNT(*) FROM common_asset_details').fetchone()[0] == tokens_before - 2  # noqa: E501
        # Ensure all solana tokens have corresponding entries in the assets table
        assert cursor.execute('SELECT COUNT(*) FROM solana_tokens s LEFT JOIN assets a ON s.identifier = a.identifier WHERE a.identifier IS NULL').fetchone()[0] == 0  # noqa: E501
        # Ensure all solana tokens have corresponding entries in the common_asset_details table
        assert cursor.execute('SELECT COUNT(*) FROM solana_tokens s LEFT JOIN common_asset_details c ON s.identifier = c.identifier WHERE c.identifier IS NULL').fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE type='Y' AND identifier NOT LIKE 'solana%'").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT main_asset FROM asset_collections WHERE id IN (500, 501, 502) ORDER BY id').fetchall() == [  # noqa: E501
            (cope_identifier,),
            (raydium_identifier,),
            (mango_identifier,),
        ]
        assert cursor.execute('SELECT asset FROM multiasset_mappings WHERE collection_id IN (500, 501, 502) ORDER BY collection_id').fetchall() == [  # noqa: E501
            (cope_identifier,),
            (raydium_identifier,),
            (mango_identifier,),
        ]
        assert cursor.execute('SELECT * FROM user_owned_assets').fetchall() == [
            (cope_identifier,),
            (raydium_identifier,),
            (mango_identifier,),
        ]
        assert cursor.execute('SELECT from_asset, to_asset FROM price_history').fetchall() == [
            (cope_identifier, 'USD'),
            (mango_identifier, 'ETH'),
            ('USD', raydium_identifier),
        ]
        assert cursor.execute("SELECT exchange_symbol, local_id FROM location_asset_mappings WHERE exchange_symbol IN ('TRISIG', 'TRUMPSOL')").fetchall() == [  # noqa: E501
            ('TRISIG', trisig_sol_identifier := 'solana/token:BLDiYcvm3CLcgZ7XUBPgz6idSAkNmWY6MBbm8Xpjpump'),  # noqa: E501
            ('TRUMPSOL', 'solana/token:6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN'),
            ('TRISIG', trisig_sol_identifier),
        ]
        assert cursor.execute("SELECT symbol, local_id FROM counterparty_asset_mappings WHERE symbol IN ('BONK', 'WIF', 'POPCAT')").fetchall() == [  # noqa: E501
            ('BONK', 'solana/token:DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263'),
            ('WIF', 'solana/token:EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm'),
            ('POPCAT', 'solana/token:7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr'),
        ]
        assert cursor.execute('SELECT base_asset, quote_asset FROM binance_pairs').fetchall() == [
            (raydium_identifier, 'BUSD'),
            (cope_identifier, 'USDT'),
            (mango_identifier, 'USDT'),
        ]
        # check that the temporary table was created and the assets' type changed.
        assert table_exists(cursor=cursor, name='user_added_solana_tokens') is True
        assert cursor.execute("SELECT COUNT(*) FROM assets WHERE type='Y' AND identifier IN ('HODLER','LAND','LEMON')").fetchone()[0] == 0  # noqa: E501
        assert cursor.execute("SELECT identifier, name FROM assets WHERE type='W' AND identifier IN ('HODLER','LAND','LEMON')").fetchall() == user_added_tokens_before  # noqa: E501

        # verify that old protocol names are gone and new counterparty identifiers are present
        for protocols, expected_count in (
            (protocol_mapping, 0),
            (protocol_mapping.values(), protocol_tokens_count),
        ):
            assert cursor.execute(
                f"SELECT COUNT(*) FROM evm_tokens WHERE protocol IN ({','.join(['?' for _ in protocols])})",  # noqa: E501
                tuple(protocols),
            ).fetchone()[0] == expected_count

        # Verify balancer cache migration: old keys gone, new keys exist with same count
        assert cursor.execute('SELECT COUNT(*) FROM general_cache WHERE key LIKE "BALANCER_GAUGES%"').fetchone()[0] == 0  # noqa: E501
        # `balancer_gauges_count - 1` because a malformed/unexpected balancer gauge cache entry got deleted  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM general_cache WHERE key IN (?, ?, ?, ?, ?, ?, ?)', list(balancer_cache_mapping.values())).fetchone()[0] == len(balancer_gauges) - 1  # noqa: E501
        # Check that the coinbaseprime mappings have been combined with the coinbase mappings.
        assert cursor.execute(
            "SELECT * FROM location_asset_mappings WHERE exchange_symbol IN ('ABC', 'XYZ')",
        ).fetchall() == [('G', 'XYZ', 'BTC'), ('G', 'ABC', 'ETH')]
        # Check the mappings counts
        for old_location, new_location, expected_new_count in (
            ('S', 'E', existing_binance_mapping_count),  # both binanceus mappings already exist for binance as well.  # noqa: E501
            ('u', 'G', 115),  # After coinbaseprime and coinbasepro migrations, all go to coinbase location.  # noqa: E501
            ('K', 'G', 115),  # All coinbasepro mappings are processed after coinbaseprime, resulting in 115 total.  # noqa: E501
        ):
            assert cursor.execute(
                'SELECT COUNT(*) FROM location_asset_mappings WHERE location=?',
                (new_location,),
            ).fetchone()[0] == expected_new_count
            assert cursor.execute(
                'SELECT COUNT(*) FROM location_asset_mappings WHERE location=?',
                (old_location,),
            ).fetchone()[0] == 0


@pytest.mark.parametrize('custom_globaldb', ['v2_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [2])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_unfinished_upgrades(globaldb: GlobalDBHandler, messages_aggregator):
    assert globaldb.used_backup is False
    globaldb.add_setting_value(  # Pretend that an upgrade was started
        name='ongoing_upgrade_from_version',
        value=2,
    )
    # There are no backups, so it is supposed to raise an error
    with pytest.raises(DBUpgradeError):
        create_globaldb(globaldb._data_directory, 0, messages_aggregator)

    globaldb.conn.wal_checkpoint()  # flush the wal file

    # Add a backup
    backup_path = globaldb._data_directory / GLOBALDIR_NAME / f'{ts_now()}_global_db_v2.backup'  # type: ignore  # _data_directory is definitely not null here
    shutil.copy(Path(__file__).parent.parent.parent / 'data' / 'v2_global.db', backup_path)
    backup_connection = DBConnection(
        path=str(backup_path),
        connection_type=DBConnectionType.GLOBAL,
        sql_vm_instructions_cb=0,
    )
    with backup_connection.write_ctx() as write_cursor:
        write_cursor.execute("INSERT INTO settings VALUES('is_backup', 'Yes')")  # mark as a backup
    backup_connection.close()

    globaldb = create_globaldb(globaldb._data_directory, 0, messages_aggregator)  # Now the backup should be used  # noqa: E501
    assert globaldb.used_backup is True
    # Check that there is no setting left
    assert globaldb.get_setting_value('ongoing_upgrade_from_version', -1) == -1
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT value FROM settings WHERE name=?', ('is_backup',)).fetchone()[0] == 'Yes'  # noqa: E501
    globaldb.cleanup()


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v13_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [13])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v13_v14(globaldb: GlobalDBHandler, messages_aggregator):
    """Test the global DB upgrade from v13 to v14 (SOL-2 to SOL migration)"""
    # Check the state before upgrading
    with globaldb.conn.read_ctx() as cursor:
        assert globaldb.get_setting_value('version', 0) == 13
        assert cursor.execute('SELECT identifier, name FROM assets WHERE identifier = ?', ((old_solana_id := 'SOL-2'),)).fetchall() == [  # noqa: E501
            (old_solana_id, 'Solana'),
        ]
        assert cursor.execute('SELECT identifier, symbol FROM common_asset_details WHERE identifier = ?', (old_solana_id,)).fetchall() == [  # noqa: E501
            (old_solana_id, 'SOL'),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM assets WHERE identifier = ?', ((new_solana_id := 'SOL'),)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM common_asset_details WHERE identifier = ?', (new_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT location, exchange_symbol, local_id FROM location_asset_mappings WHERE local_id = ? ORDER BY location, exchange_symbol', (old_solana_id,)).fetchall() == [  # noqa: E501
            (None, 'SOL', old_solana_id),
            ('C', 'SOL', old_solana_id),
            (']', 'Sol', old_solana_id),
        ]
        assert cursor.execute('SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?', (old_solana_id,)).fetchall() == [  # noqa: E501
            (512, old_solana_id),
        ]
        assert cursor.execute('SELECT id, name, symbol, main_asset FROM asset_collections WHERE main_asset = ?', (old_solana_id,)).fetchall() == [  # noqa: E501
            (512, 'Test Solana Collection', 'TSOL', old_solana_id),
        ]
        assert cursor.execute('SELECT asset_id FROM user_owned_assets WHERE asset_id = ?', (old_solana_id,)).fetchall() == [  # noqa: E501
            (old_solana_id,),
        ]
        assert cursor.execute('SELECT from_asset, to_asset FROM price_history WHERE from_asset = ? OR to_asset = ? ORDER BY timestamp', (old_solana_id, old_solana_id)).fetchall() == [  # noqa: E501
            (old_solana_id, 'USD'),
            ('BTC', old_solana_id),
        ]
        assert cursor.execute('SELECT pair, base_asset, quote_asset FROM binance_pairs WHERE base_asset = ? OR quote_asset = ? ORDER BY pair', (old_solana_id, old_solana_id)).fetchall() == [  # noqa: E501
            ('BTCSOL', 'BTC', old_solana_id),
            ('SOLUSD', old_solana_id, 'USD'),
        ]
        assert cursor.execute('SELECT counterparty, symbol, local_id FROM counterparty_asset_mappings WHERE local_id = ?', (old_solana_id,)).fetchall() == [  # noqa: E501
            ('solana', 'SOL', old_solana_id),
        ]
        assert globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.MORPHO_VAULTS,),  # type: ignore[arg-type]  # MORPHO_VAULTS was a unique cache key at the time of this upgrade
        ) == '123'
        assert cursor.execute("SELECT address, protocol FROM evm_tokens WHERE protocol LIKE 'balancer-%' ORDER BY address").fetchall() == [  # noqa: E501
            ('0x3C4D5E6F7890ABCDEF1234567890ABCDEF123456', 'balancer-v1'),  # should become balancer-v2  # noqa: E501
            ('0x42d9e44eeD903A0ee477C9C04D1D1730c5e87272', 'balancer-v1'),  # should remain balancer-v1  # noqa: E501
            ('0x46804462f147fF96e9CAFB20cA35A3B2600656DF', 'balancer-v1'),  # should become balancer-v2  # noqa: E501
            ('0x477a8982515e3A3D3aa6447b019b7c647e4162f8', 'balancer-v1'),  # should remain balancer-v1  # noqa: E501
            ('0x4E4e08bccC9C3b9852383f868d0240D4D338b46d', 'balancer-v1'),  # should become balancer-v2  # noqa: E501
            ('0x63E3951212cCCAFE3eDC7588FD4D20Ee5e7Ad73f', 'balancer-v1'),  # should become balancer-v2  # noqa: E501
            ('0x67A78f23f3eF0eA2b63d6Fb9d75B493930e5A5Fb', 'balancer-v1'),  # should remain balancer-v1  # noqa: E501
            ('0xa2ccad543FBE9332B87910BEABd941b86dD5F762', 'balancer-v1'),  # should become balancer-v2  # noqa: E501
        ]

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 14)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 14
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM assets WHERE identifier = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM common_asset_details WHERE identifier = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT identifier, name FROM assets WHERE identifier = ?', (new_solana_id,)).fetchall() == [  # noqa: E501
            (new_solana_id, 'Solana'),
        ]
        assert cursor.execute('SELECT identifier, symbol FROM common_asset_details WHERE identifier = ?', (new_solana_id,)).fetchall() == [  # noqa: E501
            (new_solana_id, 'SOL'),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM location_asset_mappings WHERE local_id = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT location, exchange_symbol, local_id FROM location_asset_mappings WHERE local_id = ? ORDER BY location, exchange_symbol', (new_solana_id,)).fetchall() == [  # noqa: E501
            (None, 'SOL', new_solana_id),
            ('C', 'SOL', new_solana_id),
            (']', 'Sol', new_solana_id),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM multiasset_mappings WHERE asset = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT collection_id, asset FROM multiasset_mappings WHERE asset = ?', (new_solana_id,)).fetchall() == [  # noqa: E501
            (512, new_solana_id),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM asset_collections WHERE main_asset = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT id, name, symbol, main_asset FROM asset_collections WHERE main_asset = ?', (new_solana_id,)).fetchall() == [  # noqa: E501
            (512, 'Solana', 'SOL', new_solana_id),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM user_owned_assets WHERE asset_id = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM user_owned_assets WHERE asset_id = ?', (new_solana_id,)).fetchone()[0] == 1  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM price_history WHERE from_asset = ? OR to_asset = ?', (old_solana_id, old_solana_id)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT from_asset, to_asset FROM price_history WHERE from_asset = ? OR to_asset = ? ORDER BY timestamp', (new_solana_id, new_solana_id)).fetchall() == [  # noqa: E501
            (new_solana_id, 'USD'),
            ('BTC', new_solana_id),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM binance_pairs WHERE base_asset = ? OR quote_asset = ?', (old_solana_id, old_solana_id)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT pair, base_asset, quote_asset FROM binance_pairs WHERE base_asset = ? OR quote_asset = ? ORDER BY pair', (new_solana_id, new_solana_id)).fetchall() == [  # noqa: E501
            ('BTCSOL', 'BTC', new_solana_id),
            ('SOLUSD', new_solana_id, 'USD'),
        ]
        assert cursor.execute('SELECT COUNT(*) FROM counterparty_asset_mappings WHERE local_id = ?', (old_solana_id,)).fetchone()[0] == 0  # noqa: E501
        assert cursor.execute('SELECT counterparty, symbol, local_id FROM counterparty_asset_mappings WHERE local_id = ?', (new_solana_id,)).fetchall() == [  # noqa: E501
            ('solana', 'SOL', new_solana_id),
        ]
        assert globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.MORPHO_VAULTS,),  # type: ignore[arg-type]  # MORPHO_VAULTS was a unique cache key at the time of this upgrade
        ) is None
        assert cursor.execute("SELECT address, protocol FROM evm_tokens WHERE protocol LIKE 'balancer-%' ORDER BY address").fetchall() == [  # noqa: E501
            ('0x3C4D5E6F7890ABCDEF1234567890ABCDEF123456', 'balancer-v2'),
            ('0x42d9e44eeD903A0ee477C9C04D1D1730c5e87272', 'balancer-v1'),
            ('0x46804462f147fF96e9CAFB20cA35A3B2600656DF', 'balancer-v2'),
            ('0x477a8982515e3A3D3aa6447b019b7c647e4162f8', 'balancer-v1'),
            ('0x4E4e08bccC9C3b9852383f868d0240D4D338b46d', 'balancer-v2'),
            ('0x63E3951212cCCAFE3eDC7588FD4D20Ee5e7Ad73f', 'balancer-v2'),
            ('0x67A78f23f3eF0eA2b63d6Fb9d75B493930e5A5Fb', 'balancer-v1'),
            ('0xa2ccad543FBE9332B87910BEABd941b86dD5F762', 'balancer-v2'),
        ]


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [14])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v14_v15(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test the global DB upgrade from v14 to v15"""
    assert globaldb.get_setting_value('version', 0) == 14

    with globaldb.conn.read_ctx() as cursor:
        for key, expected_value in [
            ('AURA_POOLS%', [
                ('AURA_POOLS8453', '29', 1767375960),
                ('AURA_POOLS42161', '109', 1767375961),
                ('AURA_POOLS1', '273', 1767375964),
            ]),
            ('MORPHO_VAULTS%', [
                ('MORPHO_VAULTSpolygon_pos', '53', 1767365352),
                ('MORPHO_VAULTSethereum', '389', 1767375981),
                ('MORPHO_VAULTSbase', '413', 1767375982),
            ]),
            ('STAKEDAO_V2_VAULTS%', [
                ('STAKEDAO_V2_VAULTSarbitrum_one', '27', 1767365328),
                ('STAKEDAO_V2_VAULTSbase', '8', 1767365340),
            ]),
            ('BEEFY_VAULTS%', [
                ('BEEFY_VAULTS10', '495', 1767261893),
                ('BEEFY_VAULTS1', '236', 1767261915),
                ('BEEFY_VAULTS100', '30', 1767262013),
            ]),
            ('PENDLE_YIELD_TOKENS%', [
                ('PENDLE_YIELD_TOKENS56', '139', 1767968088),
                ('PENDLE_YIELD_TOKENS42161', '390', 1767968249),
                ('PENDLE_YIELD_TOKENS1', '1598', 1767968461),
            ]),
        ]:
            assert cursor.execute(
                'SELECT key, value, last_queried_ts FROM unique_cache WHERE key LIKE ?',
                (key,),
            ).fetchall() == expected_value

        # Verify weights before upgrade
        assert cursor.execute(
            'SELECT parent_token_entry, SUM(CAST(weight AS REAL)) '
            'FROM underlying_tokens_list '
            'WHERE parent_token_entry IN (?, ?, ?, ?, ?) '
            'GROUP BY parent_token_entry ORDER BY parent_token_entry',
            (weight_test_parents := (
                'eip155:1/erc20:0x0000000000004946c0e9F43F4Dee607b0eF1fA1c',
                'eip155:1/erc20:0x00000000008FD4F395Ec6F12920bae9Cb6C722e4',
                'eip155:1/erc20:0x00000000441378008EA67F4284A57932B1c000a5',
                'eip155:1/erc20:0x000006c2A22ff4A44ff1f5d0F2ed65F781F55555',
                'eip155:1/erc20:0x0012940cf77a3cB5BADE409B96A60E22506CF7d0',
            )),
        ).fetchall() == [
            ('eip155:1/erc20:0x0000000000004946c0e9F43F4Dee607b0eF1fA1c', 1.000015259021896698),  # 2 tokens, > 1  # noqa: E501
            ('eip155:1/erc20:0x00000000008FD4F395Ec6F12920bae9Cb6C722e4', 1.000015649795537628),  # 3 tokens, > 1  # noqa: E501
            ('eip155:1/erc20:0x00000000441378008EA67F4284A57932B1c000a5', 0.916666666666666666),  # 3 tokens, < 1  # noqa: E501
            ('eip155:1/erc20:0x000006c2A22ff4A44ff1f5d0F2ed65F781F55555', 1.0),  # 1 token, unchanged  # noqa: E501
            ('eip155:1/erc20:0x0012940cf77a3cB5BADE409B96A60E22506CF7d0', 1.0),  # 2 tokens, unchanged  # noqa: E501
        ]
        assert cursor.execute(
            "SELECT COUNT(*) FROM common_asset_details WHERE identifier = 'VELO'",
        ).fetchone()[0] == 1

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 15)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 15
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?",
            ('idx_underlying_tokens_parent_entry',),
        ).fetchone()[0] == 1
        assert cursor.execute(
            "SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'AURA_POOLS%' "
            "OR key LIKE 'MORPHO_VAULTS%' OR key LIKE 'STAKEDAO_V2_VAULTS%' "
            "OR key LIKE 'BEEFY_VAULTS%' OR key LIKE 'PENDLE_YIELD_TOKENS%'",
        ).fetchone()[0] == 0

        # Verify all weights now sum to exactly 1 after upgrade
        assert cursor.execute(
            'SELECT parent_token_entry, SUM(CAST(weight AS REAL)) '
            'FROM underlying_tokens_list '
            'WHERE parent_token_entry IN (?, ?, ?, ?, ?) '
            'GROUP BY parent_token_entry ORDER BY parent_token_entry',
            weight_test_parents,
        ).fetchall() == [
            ('eip155:1/erc20:0x0000000000004946c0e9F43F4Dee607b0eF1fA1c', 1.0),  # normalized
            ('eip155:1/erc20:0x00000000008FD4F395Ec6F12920bae9Cb6C722e4', 1.0),  # normalized
            ('eip155:1/erc20:0x00000000441378008EA67F4284A57932B1c000a5', 1.0),  # normalized
            ('eip155:1/erc20:0x000006c2A22ff4A44ff1f5d0F2ed65F781F55555', 1.0),  # unchanged
            ('eip155:1/erc20:0x0012940cf77a3cB5BADE409B96A60E22506CF7d0', 1.0),  # unchanged
        ]
        assert cursor.execute(
            "SELECT COUNT(*) FROM common_asset_details WHERE identifier = 'VELO'",
        ).fetchone()[0] == 0


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [14])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v14_v15_post_asset_upgrade_velo_present(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test that the velo asset is handled properly in the v14 to v15 upgrade if it was already
    successfully added to the db by the asset upgrade.
    """
    assert globaldb.get_setting_value('version', 0) == 14
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute("DELETE FROM common_asset_details WHERE identifier = 'VELO'")
        write_cursor.execute("UPDATE settings SET value = 39 WHERE name = 'assets_version'")
        write_cursor.execute("INSERT INTO assets(identifier, name, type) VALUES('VELO', 'Velo', 'O');")  # noqa: E501
        write_cursor.execute(
            "INSERT INTO common_asset_details(identifier, symbol, "
            "coingecko, cryptocompare, forked, started, swapped_for) "
            "VALUES('VELO', 'VELO', 'velo', 'VELO', NULL, 1601266688, NULL);",
        )

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 15)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 15
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT * FROM assets WHERE identifier = 'VELO'",
        ).fetchone() == ('VELO', 'Velo', 'O')
        assert cursor.execute(
            "SELECT * FROM common_asset_details WHERE identifier = 'VELO'",
        ).fetchone() == ('VELO', 'VELO', 'velo', 'VELO', None, 1601266688, None)


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [14])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v14_v15_post_asset_upgrade_missing_velo(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test that the velo asset is handled properly in the v14 to v15 upgrade if the v39 asset
    upgrade has already run but failed to add the VELO asset due to the broken entry."""
    assert globaldb.get_setting_value('version', 0) == 14
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute("DELETE FROM common_asset_details WHERE identifier = 'VELO'")
        write_cursor.execute("UPDATE settings SET value = 39 WHERE name = 'assets_version'")

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 15)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 15
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT * FROM assets WHERE identifier = 'VELO'",
        ).fetchone() == ('VELO', 'Velo', 'O')
        assert cursor.execute(
            "SELECT * FROM common_asset_details WHERE identifier = 'VELO'",
        ).fetchone() == ('VELO', 'VELO', 'velo', 'VELO', None, 1601266688, None)


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [14])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v15_v16(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the global DB upgrade path that creates the price history timestamp-order index."""
    assert globaldb.get_setting_value('version', 0) == 14
    caplog.set_level(logging.INFO)
    cryptocompare_source_type = HistoricalPriceOracle.CRYPTOCOMPARE.serialize_for_db()
    aura_identifier = 'eip155:1/erc20:0xC0c293ce456fF0ED870ADd98a0828Dd4d2903DBF'
    legacy_yearn_cache_key = compute_cache_key((CacheType.YEARN_VAULTS,))
    ethereum_yearn_cache_key = compute_cache_key((
        CacheType.YEARN_VAULTS,
        str(ChainID.ETHEREUM.serialize_for_db()),
    ))
    non_ethereum_yearn_cache_entries = [
        ('YEARN_VAULTS10', '113', 1777275708),
        ('YEARN_VAULTS100', '8', 1777450835),
        ('YEARN_VAULTS137', '60', 1776174334),
        ('YEARN_VAULTS42161', '95', 1775643847),
        ('YEARN_VAULTS8453', '109', 1777450746),
    ]
    yearn_cache_entries_before = sorted([
        *non_ethereum_yearn_cache_entries,
        (legacy_yearn_cache_key, '759', 1777450661),
    ])
    yearn_cache_entries_after = sorted([
        *non_ethereum_yearn_cache_entries,
        (ethereum_yearn_cache_key, '759', 1777450661),
    ])
    assert yearn_cache_entries_before != yearn_cache_entries_after

    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT key, value, last_queried_ts FROM unique_cache WHERE key LIKE ? ORDER BY key',
            ('YEARN_VAULTS%',),
        ).fetchall() == yearn_cache_entries_before
        assert cursor.execute(
            'SELECT key, value, last_queried_ts FROM unique_cache WHERE key IN (?, ?)',
            (legacy_yearn_cache_key, ethereum_yearn_cache_key),
        ).fetchall() == [(legacy_yearn_cache_key, '759', 1777450661)]
        assert cursor.execute(
            'SELECT source_type, timestamp, price FROM price_history WHERE from_asset=? AND '
            'to_asset=? AND timestamp IN (?, ?) ORDER BY source_type, timestamp',
            (A_SOL.identifier, A_USD.identifier, 4381200, CRYPTOCOMPARE_INVALID_PRICE_TS_CUTOFF),
        ).fetchall() == [
            ('B', 4381200, '176.47'),
            (cryptocompare_source_type, 4381200, '176.47'),
            (cryptocompare_source_type, CRYPTOCOMPARE_INVALID_PRICE_TS_CUTOFF, '0.95'),
        ]
        assert cursor.execute(
            'SELECT timestamp, price FROM price_history WHERE from_asset=? AND to_asset=? '
            'AND source_type=? ORDER BY timestamp',
            (aura_identifier, A_USD.identifier, cryptocompare_source_type),
        ).fetchall() == [(4381200, '1.1'), (1262304000, '2.2')]
        assert cursor.execute(
            'SELECT timestamp, price FROM price_history WHERE from_asset=? AND to_asset=? '
            'AND source_type=? ORDER BY timestamp',
            ('AUD', A_USD.identifier, cryptocompare_source_type),
        ).fetchall() == [(4381200, '0.6'), (1262304000, '0.7')]

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 16)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 16
    assert 'Removed 5 invalid old Cryptocompare price entries.' in caplog.text
    with globaldb.conn.read_ctx() as cursor:
        assert index_exists(cursor=cursor, name='idx_price_history_timestamp_desc_order') is True
        assert cursor.execute(
            'SELECT key, value, last_queried_ts FROM unique_cache WHERE key LIKE ? ORDER BY key',
            ('YEARN_VAULTS%',),
        ).fetchall() == yearn_cache_entries_after
        assert cursor.execute(
            'SELECT key, value, last_queried_ts FROM unique_cache WHERE key IN (?, ?)',
            (legacy_yearn_cache_key, ethereum_yearn_cache_key),
        ).fetchall() == [(ethereum_yearn_cache_key, '759', 1777450661)]
        assert cursor.execute(
            'SELECT source_type, timestamp, price FROM price_history WHERE from_asset=? AND '
            'to_asset=? AND timestamp IN (?, ?) ORDER BY source_type, timestamp',
            (A_SOL.identifier, A_USD.identifier, 4381200, CRYPTOCOMPARE_INVALID_PRICE_TS_CUTOFF),
        ).fetchall() == [
            ('B', 4381200, '176.47'),
        ]
        assert cursor.execute(
            'SELECT timestamp, price FROM price_history WHERE from_asset=? AND to_asset=? '
            'AND source_type=? ORDER BY timestamp',
            (aura_identifier, A_USD.identifier, cryptocompare_source_type),
        ).fetchall() == []
        assert cursor.execute(
            'SELECT timestamp, price FROM price_history WHERE from_asset=? AND to_asset=? '
            'AND source_type=? AND timestamp IN (?, ?) ORDER BY timestamp',
            (
                'AUD',
                A_USD.identifier,
                cryptocompare_source_type,
                BITCOIN_GENESIS_BLOCK_TS,
                1262304000,
            ),
        ).fetchall() == [(1262304000, '0.7')]


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [14])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v16_v17(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test the global DB upgrade from v16 to v17, including address canonicalization
    and Hyperliquid Core token storage."""
    # a token created from an address that reached the db without being checksummed, plus a
    # reference to it from a child of assets and one from a child of evm_tokens
    lowercased = (checksummed := '0xaB19dE37aB19DE37AB19de37Ab19de37ab19de37').lower()
    old_identifier, new_identifier = f'eip155:1/erc20:{lowercased}', f'eip155:1/erc20:{checksummed}'  # noqa: E501
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            "INSERT INTO assets(identifier, name, type) VALUES(?, 'Lowercased', 'C')",
            (old_identifier,),
        )
        write_cursor.execute(
            'INSERT INTO evm_tokens(identifier, token_kind, chain, address, decimals) '
            "VALUES(?, 'A', 1, ?, 18)",
            (old_identifier, lowercased),
        )
        write_cursor.execute(
            'INSERT INTO user_owned_assets(asset_id) VALUES(?)', (old_identifier,),
        )
        write_cursor.execute(
            'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
            "VALUES(?, '1', ?)",
            (A_STETH.identifier, old_identifier),
        )

    assert globaldb.get_setting_value('version', 0) == 14
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(cursor=cursor, name='location_unsupported_assets') is True
        assert table_exists(cursor=cursor, name='asset_flags') is False
        assert cursor.execute(
            'SELECT COUNT(*) FROM price_history_source_types WHERE seq = 10',
        ).fetchone()[0] == 0
        expected_rebasing_assets = {A_STETH.identifier} | {
            row[0] for row in cursor.execute(
                'SELECT identifier FROM evm_tokens WHERE protocol = ?',
                (CPT_COMPOUND_V3,),
            )
        }
        assert table_exists(cursor=cursor, name='hyperliquid_tokens') is False
        assert index_exists(cursor=cursor, name='idx_hyperliquid_tokens_identifier') is False

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 17)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 17
    with globaldb.conn.read_ctx() as cursor:
        assert table_exists(cursor=cursor, name='location_unsupported_assets') is False
        assert [
            (row[1], row[5]) for row in cursor.execute('PRAGMA table_info(asset_flags)')
        ] == [('identifier', 1), ('flag', 2)]
        assert set(cursor.execute(
            'SELECT identifier FROM asset_flags WHERE flag = ?',
            (AssetFlag.REBASING,),
        )) == {(identifier,) for identifier in expected_rebasing_assets}
        assert cursor.execute(
            "SELECT seq FROM price_history_source_types WHERE type = 'J'",
        ).fetchone()[0] == 10
        assert index_exists(cursor=cursor, name='idx_price_history_identifier') is False
        assert index_exists(cursor=cursor, name='idx_price_history_pair_timestamp') is True
        # the non-checksummed token is now canonical, in the assets table, in its own row and
        # in every column referencing it. A case only change does not cascade, so each of
        # those had to be written by the upgrade itself
        assert cursor.execute(
            'SELECT address FROM evm_tokens WHERE identifier=?', (new_identifier,),
        ).fetchone() == (checksummed,)
        for table, column in (
                ('assets', 'identifier'),
                ('evm_tokens', 'identifier'),
                ('user_owned_assets', 'asset_id'),
                ('underlying_tokens_list', 'parent_token_entry'),
        ):
            assert cursor.execute(
                f'SELECT COUNT(*) FROM {table} WHERE {column}=? AND {column} GLOB ?',
                (new_identifier, f'*{checksummed}*'),  # GLOB is the case sensitive comparison
            ).fetchone()[0] == 1, f'{table}.{column} kept the non-canonical identifier'

        assert table_exists(cursor=cursor, name='hyperliquid_tokens') is True
        assert index_exists(cursor=cursor, name='idx_hyperliquid_tokens_identifier') is True
        assert cursor.execute(
            'SELECT seq FROM asset_types WHERE type=?',
            ('\\',),
        ).fetchone()[0] == 28


@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [17])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v17_v18(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    assert globaldb.get_setting_value('version', 0) == 17
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT COUNT(*) FROM price_history_source_types WHERE type='K'",
        ).fetchone()[0] == 0

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 18)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 18
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT seq FROM price_history_source_types WHERE type='K'",
        ).fetchone() == (11,)


def _check_origin_flags(globaldb: GlobalDBHandler) -> None:
    """Wrapped vault shares and unrelated OS tokens on other chains do not rebase."""
    with globaldb.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            "SELECT e.chain, a.symbol FROM evm_tokens e "
            "JOIN common_asset_details a ON a.identifier=e.identifier "
            "JOIN asset_flags f ON f.identifier=e.identifier "
            "WHERE f.flag=? AND a.symbol IN "
            "('OUSD', 'OETH', 'superOETHb', 'OS', 'WOETH', 'wsuperOETHb', 'wOS')",
            (AssetFlag.REBASING,),
        )) == {(1, 'OUSD'), (1, 'OETH'), (8453, 'superOETHb'), (146, 'OS')}


def test_packaged_origin_flags(globaldb: GlobalDBHandler) -> None:
    _check_origin_flags(globaldb)


@pytest.mark.parametrize('custom_globaldb', ['v14_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [18])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_upgrade_v18_v19(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
) -> None:
    """Test the global DB upgrade from v18 to v19 that adds Birdeye and ECB to the
    historical price sources table and the asset lookup indexes, and keys exchange asset
    mappings and binance pairs by connector identifier. It also adds the ERC1155 token kind."""
    assert globaldb.get_setting_value('version', 0) == 18
    with globaldb.conn.write_ctx() as write_cursor:
        # Keep a user flag and tolerate an already marked Origin token.
        write_cursor.execute(
            "INSERT INTO asset_flags(identifier, flag) "
            "SELECT identifier, ? FROM common_asset_details WHERE symbol='OETH'",
            (AssetFlag.REBASING,),
        )
        write_cursor.execute(
            'INSERT INTO asset_flags(identifier, flag) VALUES (?, ?)',
            (A_USDT.identifier, AssetFlag.REBASING),
        )
        assert write_cursor.execute(
            "SELECT COUNT(*) FROM price_history_source_types WHERE type IN ('L', 'M', 'N')",
        ).fetchone()[0] == 0
        write_cursor.executemany(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            "VALUES ('ETH', 'USD', ?, ?, ?)",
            [('G', 1700000000, '10.1234567890123456789'), ('H', 1700000001, '20'),
             ('G', 1700000002, '30'), ('H', 1700000002, '31'), ('A', 1700000002, '32')],
        )
        assert not table_exists(write_cursor, 'historical_price_misses')
        assert not table_exists(write_cursor, 'nft_metadata')
        assert write_cursor.execute(
            "SELECT COUNT(*) FROM token_kinds WHERE token_kind='F'",
        ).fetchone()[0] == 0
        assert write_cursor.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?",
            ('idx_evm_tokens_address_chain',),
        ).fetchone()[0] == 0
        mappings_before = write_cursor.execute(
            'SELECT location, exchange_symbol, local_id FROM location_asset_mappings',
        ).fetchall()
        assert {x[0] for x in mappings_before} >= {None, v53_char('kraken'), v53_char('binance')}
        write_cursor.executemany(  # the binance pairs of both binance locations
            'INSERT INTO binance_pairs(pair, base_asset, quote_asset, location) VALUES (?, ?, ?, ?)',  # noqa: E501
            [('ETHBTC', 'ETH', 'BTC', v53_char('binance')), ('ETHBTC', 'ETH', 'BTC', v53_char('binanceus'))],  # noqa: E501
        )
        # Seed representative lending & Spark Savings V2 tokens to cover every flag rule.
        aave_v3_stable_debt = 'eip155:1/erc20:0x1111111111111111111111111111111111111111'
        spark_lend_sp = 'eip155:1/erc20:0x2222222222222222222222222222222222222222'
        spark_lend_var_debt = 'eip155:1/erc20:0x3333333333333333333333333333333333333333'
        spark_lend_stable_debt = 'eip155:1/erc20:0x4444444444444444444444444444444444444444'
        spark_savings_v2_spusdc = 'eip155:1/erc20:0x28B3a8fb53B741A8Fd78c0fb9A6B2393d896a43d'
        underlying_dai = 'eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F'
        evm_type_db = AssetType.EVM_TOKEN.serialize_for_db()
        gho_debt = 'eip155:1/erc20:0x5555555555555555555555555555555555555555'
        for identifier, address, symbol, name, protocol in (
            (gho_debt, '0x5555555555555555555555555555555555555555', 'variableDebtEthGHO', 'GHO debt', CPT_AAVE_V3),  # noqa: E501
            (aave_v3_stable_debt, '0x1111111111111111111111111111111111111111', 'stableDebtEthDAI', 'Aave Stable Debt DAI', CPT_AAVE_V3),  # noqa: E501
            (spark_lend_sp, '0x2222222222222222222222222222222222222222', 'spDAI', 'Spark DAI', CPT_SPARK),  # noqa: E501
            (spark_lend_var_debt, '0x3333333333333333333333333333333333333333', 'variableDebtDAI', 'Spark Variable Debt DAI', CPT_SPARK),  # noqa: E501
            (spark_lend_stable_debt, '0x4444444444444444444444444444444444444444', 'stableDebtDAI', 'Spark Stable Debt DAI', CPT_SPARK),  # noqa: E501
            (spark_savings_v2_spusdc, '0x28B3a8fb53B741A8Fd78c0fb9A6B2393d896a43d', 'spUSDC', 'Spark Savings USDC', CPT_SPARK),  # noqa: E501
        ):
            write_cursor.execute(
                'INSERT OR REPLACE INTO assets(identifier, name, type) VALUES (?, ?, ?)',
                (identifier, name, evm_type_db),
            )
            write_cursor.execute(
                'INSERT OR REPLACE INTO common_asset_details(identifier, symbol) VALUES (?, ?)',
                (identifier, symbol),
            )
            write_cursor.execute(
                'INSERT OR REPLACE INTO evm_tokens(identifier, token_kind, chain, address, decimals, protocol) '  # noqa: E501
                "VALUES (?, 'A', 1, ?, 18, ?)",
                (identifier, address, protocol),
            )
        write_cursor.executemany(
            'INSERT OR IGNORE INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
            "VALUES (?, '1', ?)",
            [(underlying_dai, spark_lend_sp), (underlying_dai, spark_savings_v2_spusdc)],
        )
        expected_aave_v1_v2 = {
            row[0] for row in write_cursor.execute(
                'SELECT identifier FROM evm_tokens WHERE protocol IN (?, ?)',
                (CPT_AAVE, CPT_AAVE_V2),
            )
        }
        expected_aave_v3_supply = {
            row[0] for row in write_cursor.execute(
                'SELECT et.identifier FROM evm_tokens AS et '
                'JOIN common_asset_details AS cad ON cad.identifier = et.identifier '
                "WHERE et.protocol = ? AND cad.symbol GLOB 'a*'",
                (CPT_AAVE_V3,),
            )
        }
        expected_aave_v3_var_debt = {
            row[0] for row in write_cursor.execute(
                'SELECT et.identifier FROM evm_tokens AS et '
                'JOIN common_asset_details AS cad ON cad.identifier = et.identifier '
                "WHERE et.protocol = ? AND cad.symbol GLOB 'variableDebt*'",
                (CPT_AAVE_V3,),
            )
        }
        spark_savings_v1_ids = {
            row[0] for row in write_cursor.execute(
                'SELECT et.identifier FROM evm_tokens AS et '
                'JOIN common_asset_details AS cad ON cad.identifier = et.identifier '
                "WHERE et.protocol = ? AND cad.symbol IN ('sDAI', 'sUSDC', 'sUSDS')",
                (CPT_SPARK,),
            )
        }
        assert len(expected_aave_v1_v2) > 0
        assert len(expected_aave_v3_supply) > 0
        assert len(expected_aave_v3_var_debt) > 0
        assert len(spark_savings_v1_ids) == 3

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 19)
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 19
    _check_origin_flags(globaldb)
    assert A_USDT.identifier in GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING)
    with globaldb.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT seq FROM price_history_source_types WHERE type IN ('L', 'M', 'N') ORDER BY seq",  # noqa: E501
        ).fetchall() == [(12,), (13,), (14,)]
        assert cursor.execute(
            "SELECT type FROM price_history_source_types WHERE type IN ('G', 'H')",
        ).fetchone() is None
        assert cursor.execute(
            "SELECT timestamp, source_type, price FROM price_history WHERE from_asset='ETH' "
            "AND to_asset='USD' AND timestamp BETWEEN 1700000000 AND 1700000002 "
            "ORDER BY timestamp, source_type",
        ).fetchall() == [
            (1700000000, 'N', '10.1234567890123456789'), (1700000001, 'N', '20'),
            (1700000002, 'A', '32'), (1700000002, 'N', '31'),
        ]
        assert (price := globaldb.get_historical_price(
            from_asset=A_ETH,
            to_asset=A_USD,
            timestamp=Timestamp(1700000002),
            max_seconds_distance=0,
            sources=(HistoricalPriceOracle.ONCHAIN,),
        )) is not None
        assert price.price == 31
        assert cursor.execute(
            "SELECT seq FROM token_kinds WHERE token_kind='F'",
        ).fetchone() == (6,)
        for index_name, index_definition in (
                ('idx_evm_tokens_address_chain', 'onevm_tokens(address,chain)'),
                ('idx_evm_tokens_chain_protocol', 'onevm_tokens(chain,protocol)'),
                ('idx_common_asset_details_symbol_nocase', 'oncommon_asset_details(symbolcollatenocase)'),  # noqa: E501
                ('idx_multiasset_mappings_asset_nocase', 'onmultiasset_mappings(assetcollatenocase)'),  # noqa: E501
        ):
            assert cursor.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (index_name,),
            ).fetchone()[0].replace(' ', '').lower().endswith(index_definition)
        assert set(cursor.execute(
            'SELECT connector, exchange_symbol, local_id FROM connector_asset_mappings',
        ).fetchall()) == {
            (None if location is None else V53_CHAR_TO_NAME[location], symbol, local_id)
            for location, symbol, local_id in mappings_before
        }
        assert not table_exists(cursor, 'location_asset_mappings')
        assert table_exists(cursor, 'historical_price_misses')
        assert table_exists(cursor, 'nft_metadata')
        assert {row[0] for row in cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='connector_asset_mappings'",  # noqa: E501
        )} >= {'idx_connector_mappings_identifier'}
        assert cursor.execute(
            'SELECT connector FROM binance_pairs ORDER BY connector',
        ).fetchall() == [('binance',), ('binanceus',)]

        unsupported_ids = {
            row[0] for row in cursor.execute(
                'SELECT identifier FROM asset_flags WHERE flag = ?',
                (AssetFlag.UNSUPPORTED_INTEREST.value,),
            )
        }
        supply_ids = {
            row[0] for row in cursor.execute(
                'SELECT identifier FROM asset_flags WHERE flag = ?',
                (AssetFlag.ACCRUING_INTEREST_SUPPLY.value,),
            )
        }
        debt_ids = {
            row[0] for row in cursor.execute(
                'SELECT identifier FROM asset_flags WHERE flag = ?',
                (AssetFlag.ACCRUING_INTEREST_DEBT.value,),
            )
        }
        assert expected_aave_v1_v2 <= unsupported_ids
        assert {aave_v3_stable_debt, spark_lend_stable_debt, gho_debt} <= unsupported_ids
        assert supply_ids == expected_aave_v3_supply | {spark_lend_sp}
        assert debt_ids == (expected_aave_v3_var_debt - {gho_debt}) | {spark_lend_var_debt}
        all_flagged = unsupported_ids | supply_ids | debt_ids
        assert spark_savings_v1_ids.isdisjoint(all_flagged)
        assert spark_savings_v2_spusdc not in all_flagged


@pytest.mark.parametrize('has_onchain', [False, True])
def test_reopen_v19_with_uniswap_sources(
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
        has_onchain: bool,
) -> None:
    """Earlier development builds wrote v19 with legacy sources and cached misses."""
    with globaldb.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT INTO price_history_source_types(type, seq) VALUES (?, ?)',
            [('G', 7), ('H', 8)],
        )
        if has_onchain:
            cursor.execute("INSERT INTO price_history VALUES('ETH', 'USD', 'N', 123, '42')")
            cursor.execute("INSERT INTO historical_price_misses VALUES('ETH', 'N', 100, 200)")
        else:
            cursor.execute("DELETE FROM price_history_source_types WHERE type='N'")
        cursor.executemany(
            "INSERT INTO price_history VALUES('ETH', 'USD', ?, 123, ?)",
            [('G', '12'), ('H', '22')],
        )
        cursor.executemany(
            "INSERT INTO historical_price_misses VALUES('ETH', ?, 100, 200)", [('G',), ('B',)],
        )

    for _ in range(2):
        maybe_upgrade_globaldb(
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )
        with globaldb.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT source_type, price FROM price_history WHERE from_asset='ETH' "
                "AND to_asset='USD' AND timestamp=123",
            ).fetchall() == [('N', '42' if has_onchain else '22')]
            assert cursor.execute(
                "SELECT type FROM price_history_source_types WHERE type IN ('G', 'H')",
            ).fetchone() is None
            assert cursor.execute(
                "SELECT source_type FROM historical_price_misses WHERE from_asset='ETH' "
                'AND timestamp=100',
            ).fetchall() == [('B',)]
            assert cursor.execute('PRAGMA foreign_key_check').fetchone() is None


@pytest.mark.parametrize('custom_globaldb', ['v2_global.db'])
@pytest.mark.parametrize('target_globaldb_version', [2])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_applying_all_upgrade(globaldb: GlobalDBHandler, messages_aggregator):
    """Test globalDB upgrade from v2 to latest"""
    # Check the state before upgrading
    assert globaldb.get_setting_value('version', 0) == 2
    maybe_upgrade_globaldb(
        connection=globaldb.conn,
        global_dir=globaldb._data_directory / GLOBALDIR_NAME,  # type: ignore
        db_filename=GLOBALDB_NAME,
        msg_aggregator=messages_aggregator,
    )
    assert globaldb.get_setting_value('version', 0) == GLOBAL_DB_VERSION


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('custom_globaldb', ['v4_global.db'])
@requires_env([TestEnvironment.STANDARD])  # skip in nightlies due to github api rate limits
@pytest.mark.parametrize('target_globaldb_version', [4])
@pytest.mark.parametrize('reload_user_assets', [False])
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_assets_updates_applied_before_v10_change(globaldb, messages_aggregator):
    """Test that asset updates v17-31 are applied before db schema v10.

    Schema v10 adds the main_asset column which prevents pulling additional
    asset updates. This ensures compatible updates are applied first.
    """
    with globaldb.conn.read_ctx() as cursor:
        assert not column_exists(  # breaking schema change not present.
            cursor=cursor,
            table_name='asset_collections',
            column_name='main_asset',
        )

        # see that certain assets are not present in the db.
        rocket_pool_asset = 'eip155:1/erc20:0xD33526068D116cE69F19A9ee46F0bd304F21A51f'  # from update 24.  # noqa: E501
        compound_usdt_asset = 'eip155:1/erc20:0x3Afdc9BCA9213A35503b077a6072F3D0d5AB0840'  # from update 29  # noqa: E501
        morpho_asset = 'eip155:1/erc20:0x58D97B57BB95320F9a05dC918Aef65434969c2B2'  # from update 31  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM assets WHERE identifier IN (?, ?, ?)', (rocket_pool_asset, compound_usdt_asset, morpho_asset)).fetchone()[0] == 0  # noqa: E501

    with ExitStack() as stack:
        patch_for_globaldb_upgrade_to(stack, 10)
        maybe_upgrade_globaldb(
            globaldb=globaldb,
            connection=globaldb.conn,
            global_dir=globaldb._data_directory / GLOBALDIR_NAME,
            db_filename=GLOBALDB_NAME,
            msg_aggregator=messages_aggregator,
        )

    assert globaldb.get_setting_value('version', 0) == 10
    with globaldb.conn.read_ctx() as cursor:
        assert column_exists(
            cursor=cursor,
            table_name='asset_collections',
            column_name='main_asset',
        )
        # see that said assets are now present in the db
        assert cursor.execute('SELECT COUNT(*) FROM assets WHERE identifier IN (?, ?, ?)', (rocket_pool_asset, compound_usdt_asset, morpho_asset)).fetchone()[0] == 3  # noqa: E501


@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_foreign_keys_enabled_without_assets_update(tmp_path, messages_aggregator):
    """Ensure DB upgrades enable PRAGMAs even when asset updates are skipped."""
    root_dir = Path(__file__).resolve().parent.parent.parent.parent
    data_dir = tmp_path / GLOBALDIR_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / GLOBALDB_NAME
    shutil.copy(root_dir / 'data' / GLOBALDB_NAME, db_path)

    connection = DBConnection(
        path=db_path,
        connection_type=DBConnectionType.GLOBAL,
        sql_vm_instructions_cb=0,
    )
    try:
        with connection.write_ctx() as cursor:
            cursor.execute(
                'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?);',
                ('version', '13'),
            )
            cursor.executescript('PRAGMA foreign_keys=OFF;')
            cursor.executescript('PRAGMA journal_mode=DELETE;')

        with connection.read_ctx() as cursor:
            cursor.execute('PRAGMA foreign_keys;')
            assert cursor.fetchone()[0] == 0
            cursor.execute('PRAGMA journal_mode;')
            assert cursor.fetchone()[0].lower() == 'delete'

        observed = {}

        def fake_upgrade_step(connection: DBConnection, progress_handler: Any) -> None:
            with connection.read_ctx() as upgrade_cursor:
                upgrade_cursor.execute('PRAGMA foreign_keys;')
                observed['foreign_keys'] = upgrade_cursor.fetchone()[0]
                upgrade_cursor.execute('PRAGMA journal_mode;')
                observed['journal_mode'] = upgrade_cursor.fetchone()[0]

        upgrade_record = UpgradeRecord(
            from_version=13,
            function=fake_upgrade_step,
        )

        with ExitStack() as stack:
            stack.enter_context(patch(
                'rotkehlchen.globaldb.upgrades.manager.UPGRADES_LIST',
                [upgrade_record],
            ))
            stack.enter_context(patch(
                'rotkehlchen.globaldb.upgrades.manager.GLOBAL_DB_ASSETS_BREAKING_VERSIONS',
                set(),
            ))
            stack.enter_context(patch(
                'rotkehlchen.globaldb.utils.GLOBAL_DB_ASSETS_BREAKING_VERSIONS',
                set(),
            ))
            mocked_assets_updater = stack.enter_context(patch(
                'rotkehlchen.globaldb.upgrades.manager.AssetsUpdater',
            ))
            maybe_upgrade_globaldb(
                globaldb=object(),
                connection=connection,
                global_dir=data_dir,
                db_filename=GLOBALDB_NAME,
                msg_aggregator=messages_aggregator,
            )

        mocked_assets_updater.assert_not_called()
        with connection.read_ctx() as cursor:
            assert cursor.execute('PRAGMA foreign_keys;').fetchone()[0] == 1
            assert cursor.execute('PRAGMA journal_mode;').fetchone()[0].lower() == 'wal'
            cursor.execute("SELECT value FROM settings WHERE name='version';")
            assert cursor.fetchone()[0] == str(GLOBAL_DB_VERSION)
    finally:
        connection.close()


@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_asset_upgrade_run_before_breaking_versions(tmp_path, messages_aggregator):
    """Ensure asset updates run before each schema version that breaks their compatibility."""
    (data_dir := tmp_path / GLOBALDIR_NAME).mkdir(parents=True, exist_ok=True)
    shutil.copy(
        src=Path(__file__).resolve().parent.parent.parent.parent / 'data' / GLOBALDB_NAME,
        dst=(db_path := data_dir / GLOBALDB_NAME),
    )
    connection = DBConnection(
        path=db_path,
        connection_type=DBConnectionType.GLOBAL,
        sql_vm_instructions_cb=0,
    )
    try:
        for version, expected_calls in (('12', 2), ('13', 1), ('16', 1), ('17', 0)):
            with connection.write_ctx() as cursor:
                cursor.execute(
                    'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?);',
                    ('version', version),
                )

            with ExitStack() as stack:
                mocked_assets_updater = stack.enter_context(patch(
                    'rotkehlchen.globaldb.upgrades.manager.AssetsUpdater',
                ))
                stack.enter_context(patch(
                    'rotkehlchen.globaldb.upgrades.manager._perform_single_upgrade',
                ))
                maybe_upgrade_globaldb(
                    globaldb=object(),
                    connection=connection,
                    global_dir=data_dir,
                    db_filename=GLOBALDB_NAME,
                    msg_aggregator=messages_aggregator,
                )

            assert mocked_assets_updater.call_count == expected_calls
    finally:
        connection.close()
