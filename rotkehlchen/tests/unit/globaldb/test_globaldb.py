import itertools
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import pytest
import rsqlite

from rotkehlchen.assets.asset import (
    Asset,
    CryptoAsset,
    CustomAsset,
    EvmToken,
    FiatAsset,
    UnderlyingToken,
)
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.types import AccruingAsset, AssetFlag, AssetType
from rotkehlchen.assets.utils import (
    check_if_spam_token,
    get_or_create_evm_token,
    symbol_to_asset_or_token,
)
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import (
    A_BAT,
    A_CRV,
    A_DAI,
    A_DOGE,
    A_ETH,
    A_LUSD,
    A_PICKLE,
    A_REP,
    A_USD,
    A_USDT,
)
from rotkehlchen.constants.misc import GLOBALDB_NAME, GLOBALDIR_NAME, NFT_DIRECTIVE
from rotkehlchen.constants.resolver import ethaddress_to_identifier, evm_address_to_identifier
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.filtering import CustomAssetsFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_values,
    globaldb_get_unique_cache_last_queried_ts_by_key,
    globaldb_get_unique_cache_value,
    globaldb_set_general_cache_values,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GLOBAL_DB_VERSION, GlobalDBHandler
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_BLOCKFI,
)
from rotkehlchen.tests.fixtures.globaldb import create_globaldb
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.globaldb import (
    create_initial_globaldb_test_tokens,
    globaldb_get_general_cache_last_queried_ts,
)
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    AssetAmount,
    CacheType,
    ChainID,
    Timestamp,
    TimestampMS,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.db.dbhandler import DBHandler


selfkey_address = string_to_evm_address('0x4CC19356f2D37338b9802aa8E8fc58B0373296E7')
selfkey_asset = EvmToken.initialize(
    name='Selfkey',
    symbol='KEY',
    started=Timestamp(1508803200),
    forked=None,
    swapped_for=None,
    address=selfkey_address,
    chain_id=ChainID.ETHEREUM,
    token_kind=TokenKind.ERC20,
    decimals=18,
    cryptocompare=None,
    coingecko='selfkey',
    protocol=None,
)
mobi_asset = CryptoAsset.initialize(
    identifier='MOBI',
    name='Mobius',
    symbol='MOBI',
    asset_type=AssetType.STELLAR_TOKEN,
    started=Timestamp(1501632000),
    forked=None,
    swapped_for=None,
    cryptocompare=None,
    coingecko='mobius',
)


A_yDAI = Asset('eip155:1/erc20:0x19D3364A399d251E894aC732651be8B0E4e85001')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('generatable_user_ethereum_tokens', [True])
@pytest.mark.parametrize('user_ethereum_tokens', [create_initial_globaldb_test_tokens])
def test_get_ethereum_token_identifier(globaldb):
    user_tokens = create_initial_globaldb_test_tokens()
    with globaldb.conn.read_ctx() as cursor:
        assert globaldb.get_evm_token_identifier(
            cursor=cursor,
            address='0xnotexistingaddress',
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
        ) is None
        token_0_id = globaldb.get_evm_token_identifier(
            cursor=cursor,
            address=user_tokens[0].evm_address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
        )
    assert token_0_id == user_tokens[0].identifier


def test_open_new_globaldb_with_old_rotki(tmpdir_factory, sql_vm_instructions_cb, messages_aggregator):  # noqa: E501
    """Test for https://github.com/rotki/rotki/issues/2781"""
    # clean the previous resolver memory cache, as it
    # may have cached results from a discarded database
    AssetResolver().clean_memory_cache()
    version = 9999999999
    root_dir = Path(__file__).resolve().parent.parent.parent.parent
    source_db_path = root_dir / 'tests' / 'data' / f'v{version}_global.db'
    new_data_dir = Path(tmpdir_factory.mktemp('test_data_dir'))
    new_global_dir = new_data_dir / GLOBALDIR_NAME
    new_global_dir.mkdir(parents=True, exist_ok=True)
    copyfile(source_db_path, new_global_dir / GLOBALDB_NAME)
    with pytest.raises(ValueError) as excinfo:
        create_globaldb(new_data_dir, sql_vm_instructions_cb, messages_aggregator)

    msg = (
        f'Tried to open a rotki version intended to work with GlobalDB v{GLOBAL_DB_VERSION} '
        f'but the GlobalDB found in the system is v{version}. Bailing ...'
    )
    assert msg in str(excinfo.value)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_add_edit_token_with_wrong_swapped_for(globaldb):
    """Test that giving a non-existing swapped_for token in the DB raises InputError

    This can only be unit tested since via the API, marshmallow checks for Asset existence already
    """
    # To unit test it we need to even hack it a bit. Make a new token, add it in the DB
    # then delete it and then try to add a new one referencing the old one. Since we
    # need to obtain a valid EvmToken object
    address_to_delete = make_evm_address()
    token_to_delete = EvmToken.initialize(
        address=address_to_delete,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='willdell',
        symbol='DELME',
    )
    token_to_delete_id = token_to_delete.identifier
    globaldb.add_asset(token_to_delete)
    asset_to_delete = Asset(token_to_delete_id)
    globaldb.delete_asset_by_identifier(token_to_delete_id)

    # now try to add a new token with swapped_for pointing to a non existing token in the DB
    with pytest.raises(InputError):
        globaldb.add_asset(EvmToken.initialize(
            address=make_evm_address(),
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
            swapped_for=asset_to_delete,
        ))

    # now edit a new token with swapped_for pointing to a non existing token in the DB
    resolved_bat = A_BAT.resolve_to_evm_token()
    bat_custom = globaldb.get_evm_token(address=resolved_bat.evm_address, chain_id=ChainID.ETHEREUM)  # noqa: E501
    bat_custom = EvmToken.initialize(
        address=resolved_bat.evm_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=resolved_bat.decimals,
        name=resolved_bat.name,
        symbol=resolved_bat.symbol,
        started=resolved_bat.started,
        swapped_for=asset_to_delete,
        coingecko=resolved_bat.coingecko,
        cryptocompare=resolved_bat.cryptocompare,
        protocol=None,
    )
    with pytest.raises(InputError):
        globaldb.edit_evm_token(bat_custom)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_check_asset_exists(globaldb):
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='1',
        asset_type=AssetType.OWN_CHAIN,
        name='Lolcoin',
        symbol='LOLZ',
        started=0,
    ))
    globaldb.add_asset(FiatAsset.initialize(
        identifier='2',
        name='Lolcoin',
        symbol='LOLZ',
    ))
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='3',
        asset_type=AssetType.OMNI_TOKEN,
        name='Lolcoin',
        symbol='LOLZ',
        started=0,
    ))
    assert not globaldb.check_asset_exists(CryptoAsset.initialize(identifier='foo', asset_type=AssetType.TRON_TOKEN, name='foo', symbol='FOO'))  # noqa: E501
    assert not globaldb.check_asset_exists(CryptoAsset.initialize(identifier='foo', asset_type=AssetType.TRON_TOKEN, name='Lolcoin', symbol='LOLZ'))  # noqa: E501
    assert globaldb.check_asset_exists(FiatAsset.initialize(identifier='lolcoin', name='Lolcoin', symbol='LOLZ')) == ['2']  # noqa: E501
    assert globaldb.check_asset_exists(CryptoAsset.initialize(identifier='lolz', asset_type=AssetType.OMNI_TOKEN, name='Lolcoin', symbol='LOLZ')) == ['3']  # noqa: E501

    # now add another asset already existing, but with different ID. See both returned
    globaldb.add_asset(FiatAsset.initialize(
        identifier='4',
        name='Euro',
        symbol='EUR',
    ))
    assert globaldb.check_asset_exists(FiatAsset.initialize(identifier='mieur', name='Euro', symbol='EUR')) == ['EUR', '4']  # noqa: E501


def test_check_existence_caches_db_lookups(globaldb):
    """check_existence should hit the globaldb only once per asset and reuse the
    cache afterwards. This is the per-event-row hot path during deserialization, so
    repeated/identical identifiers must not re-query the globaldb."""
    AssetResolver.clean_memory_cache()
    with patch.object(
            GlobalDBHandler,
            'asset_id_exists',
            wraps=GlobalDBHandler.asset_id_exists,
    ) as mock_exists:
        # case-insensitive variants of the same asset should all normalize and only query once
        assert AssetResolver.check_existence('eTh') == 'ETH'
        assert AssetResolver.check_existence('ETH') == 'ETH'
        assert AssetResolver.check_existence('eth') == 'ETH'
        assert mock_exists.call_count == 1

        # invalidating the cache for that asset forces exactly one fresh lookup
        AssetResolver.clean_memory_cache('ETH')
        assert AssetResolver.check_existence('ETH') == 'ETH'
        assert mock_exists.call_count == 2

    AssetResolver.clean_memory_cache()
    assert AssetResolver.bulk_check_existence({'eTh', 'usd'}) == (
        {'eTh': 'ETH', 'usd': 'USD'},
        set(),
    )


def test_bulk_collection_main_assets_match_scalar(globaldb) -> None:
    """Scalar and bulk lookups must agree, including for assets in multiple collections."""
    eth_cbbtc = 'eip155:1/erc20:0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf'
    for asset_id, expected in (
            ('eip155:137/erc20:0xc2132D05D31c914a87C6611C10748AEb04B58e8F', A_USDT.identifier),
            ('eip155:8453/erc20:0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf', eth_cbbtc),
            (eth_cbbtc, eth_cbbtc),
    ):
        assert GlobalDBHandler.get_collection_main_asset(asset_id) == expected
        assert GlobalDBHandler.get_collection_main_assets({asset_id}) == {asset_id: expected}


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_get_asset_with_symbol(globaldb):
    # both categories of assets
    asset_data = globaldb.get_assets_with_symbol('KEY')
    bihukey_address = string_to_evm_address('0x4Cd988AfBad37289BAAf53C13e98E2BD46aAEa8c')
    renbtc_address = string_to_evm_address('0xEB4C2781e4ebA804CE9a9803C67d0893436bB27D')
    expected_assets = {
        selfkey_asset,
        EvmToken.initialize(
            name='Bihu KEY',
            symbol='KEY',
            started=Timestamp(1507822985),
            forked=None,
            swapped_for=None,
            address=bihukey_address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC20,
            decimals=18,
            cryptocompare='BIHU',
            coingecko='key',
            protocol=None,
        ), CryptoAsset.initialize(
            identifier='KEY-3',
            name='KeyCoin',
            symbol='KEY',
            asset_type=AssetType.OWN_CHAIN,
            started=Timestamp(1405382400),
            forked=None,
            swapped_for=None,
            cryptocompare='KEYC',
            coingecko='',
        )}
    assert expected_assets.issubset(set(asset_data))
    assert all('key' in asset.symbol.lower() for asset in asset_data) is True
    # only non-ethereum token
    assert globaldb.get_assets_with_symbol('MOBI') == [mobi_asset]
    # only ethereum token
    expected_assets = [
        Asset('eip155:1/erc20:0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9').resolve_to_evm_token(),
        Asset('eip155:137/erc20:0xD6DF932A45C0f255f85145f286eA0b292B21C90B').resolve_to_evm_token(),
        Asset('eip155:56/erc20:0xfb6115445Bff7b52FeB98650C87f44907E58f802').resolve_to_evm_token(),
        Asset('eip155:534352/erc20:0x79379C0E09a41d7978f883a56246290eE9a8c4d3').resolve_to_evm_token(),
        Asset('eip155:42161/erc20:0xba5DdD1f9d7F570dc94a51479a000E3BCE967196').resolve_to_evm_token(),
        Asset('eip155:10/erc20:0x76FB31fb4af56892A25e32cFC43De717950c9278').resolve_to_evm_token(),
        Asset('eip155:250/erc20:0x6a07A792ab2965C72a5B8088d3a069A7aC3a993B').resolve_to_evm_token(),
        Asset('eip155:8453/erc20:0x63706e401c06ac8513145b7687A14804d17f814b').resolve_to_evm_token(),
    ]
    assert globaldb.get_assets_with_symbol('AAVE') == expected_assets
    # finally non existing asset
    assert globaldb.get_assets_with_symbol('DASDSADSDSDSAD') == []

    # also check that symbol comparison is case insensitive for many arg combinations
    expected_renbtc = [EvmToken.initialize(
        name='renBTC',
        symbol='renBTC',
        started=1585090944,
        forked=None,
        swapped_for=None,
        address=renbtc_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=8,
        cryptocompare=None,
        coingecko='renbtc',
        protocol=None,
    ), EvmToken.initialize(
        name='renBTC',
        symbol='renBTC',
        started=None,
        forked=None,
        swapped_for=None,
        address='0xDBf31dF14B66535aF65AaC99C32e9eA844e14501',
        chain_id=ChainID.POLYGON_POS,
        token_kind=TokenKind.ERC20,
        decimals=8,
        cryptocompare='',
        coingecko='renbtc',
        protocol=None,
    ), EvmToken.initialize(
        name='renBTC',
        symbol='renBTC',
        started=1605069649,
        forked=None,
        swapped_for=None,
        address='0xfCe146bF3146100cfe5dB4129cf6C82b0eF4Ad8c',
        chain_id=ChainID.BINANCE_SC,
        token_kind=TokenKind.ERC20,
        decimals=8,
        cryptocompare='',
        coingecko='renbtc',
        protocol=None,
    ),
        EvmToken('eip155:10/erc20:0x85f6583762Bc76d775eAB9A7456db344f12409F7'),
        EvmToken('eip155:137/erc20:0x8117214C361098915E6ec1a108dEF4e63F3C9ee5'),
        EvmToken('eip155:42161/erc20:0xDBf31dF14B66535aF65AaC99C32e9eA844e14501'),
    ]
    for x in itertools.product(('ReNbTc', 'renbtc', 'RENBTC', 'rEnBTc'), (None, AssetType.EVM_TOKEN)):  # noqa: E501
        assert globaldb.get_assets_with_symbol(*x) == expected_renbtc


@pytest.mark.parametrize(('enum_class', 'table_name'), [
    (AssetType, 'asset_types'),
    (HistoricalPriceOracle, 'price_history_source_types'),
])
def test_enum_values_are_present_in_global_db(globaldb, enum_class, table_name):
    """
    Check that all enum classes have the same number of possible values
    in the class definition as in the database
    """
    cursor = globaldb.conn.cursor()
    query = f'SELECT COUNT(*) FROM {table_name} WHERE seq=?'

    for enum_class_entry in enum_class:
        r = cursor.execute(query, (enum_class_entry.value,))
        assert r.fetchone() == (1,), f'Did not find {table_name} entry for value {enum_class_entry.value}'  # noqa: E501


def test_globaldb_pragma_foreign_keys(globaldb):
    """
    This tests verifies the behaviour of sqlite at the moment of
    activating and deactivating PRAGMA foreign_keys. As per what
    we could test and the documentation says for the change to
    take effect it needs that no transaction is pending.

    In this test we do:
    - Deactivate the check, insert assets and activate it again
    - Deactivate them and activate them again without pending transactions

    The reason for this test's existence is to verify our assumptions on sqlite
    and PRAGMAs and to check that they hold for the versions we use. If this test
    fails we know that something has changed and we will need to adjust our strategy.
    """
    cursor = globaldb.conn.cursor()
    cursor.switch_foreign_keys('OFF')
    cursor.execute('PRAGMA foreign_keys')
    # Now restrictions should be disabled
    assert cursor.fetchone()[0] == 0

    cursor.execute(
        """
        INSERT INTO evm_tokens(identifier, token_kind, chain, address, decimals, protocol) VALUES(
        'eip155:100/erc20:0xD178b20C6007572bD1FD01D205cC20D32B4a6017', 'A', 'A',
        '0xD178b20c6007572bD1FD01D205cC20D32B4A6017', 18, NULL)
        """,
    )
    cursor.execute(
        """
        INSERT INTO assets(identifier, name, type) VALUES(
        'eip155:100/erc20:0xD178b20C6007572bD1FD01D205cC20D32B4a6017', 'Aidus', 'C')
        """,
    )
    cursor.execute(
        """
        INSERT INTO common_asset_details(identifier, symbol, coingecko, cryptocompare,
        forked, started, swapped_for)
        VALUES('eip155:100/erc20:0xD178b20C6007572bD1FD01D205cC20D32B4a6017',
        NULL, 'AIDU', '', NULL, 123, NULL);
        """,
    )
    # activate them again
    cursor.switch_foreign_keys('ON')
    cursor.execute('PRAGMA foreign_keys')
    assert cursor.fetchone()[0] == 1

    # deactivate them
    cursor.switch_foreign_keys('OFF')
    globaldb.conn.commit()
    cursor.execute('PRAGMA foreign_keys')
    assert cursor.fetchone()[0] == 0
    cursor.switch_foreign_keys('ON')
    cursor.execute('PRAGMA foreign_keys')
    # Now restrictions should be enabled
    assert cursor.fetchone()[0] == 1


@pytest.mark.parametrize('failure', ['soft', 'hard', 'user'])
def test_asset_reset_rollback(
        globaldb: GlobalDBHandler,
        database: DBHandler,
        failure: str,
) -> None:
    """Fail the copy after deletion and check both write connections before any retry."""
    globaldb.add_asset(CryptoAsset.initialize(
        identifier=(asset_id := 'test-reset-asset'),
        asset_type=AssetType.OWN_CHAIN,
        name='Reset test',
        symbol='RST',
    ))
    with database.user_write() as cursor:
        database.add_asset_identifiers(cursor, [asset_id])

    with (database if failure == 'user' else globaldb).conn.write_ctx() as cursor:
        cursor.execute(
            "CREATE TEMP TRIGGER fail_copy BEFORE INSERT ON assets "
            "BEGIN SELECT RAISE(ABORT, 'asset copy failed'); END",
        )

    if failure == 'soft':
        success, message = globaldb.soft_reset_assets_list()
    else:
        success, message = globaldb.hard_reset_assets_list(user_db=database, force=True)

    assert success is False
    assert message == 'Failed to restore assets. Read logs to get more information.'
    for connection in (globaldb.conn, database.conn):
        with connection.cursor() as cursor:
            assert set(cursor.execute(
                'SELECT identifier FROM assets WHERE identifier IN (?, ?)',
                (asset_id, A_ETH.identifier),
            )) == {(asset_id,), (A_ETH.identifier,)}
            assert cursor.execute('PRAGMA foreign_keys').fetchone() == (1,)
            assert 'clean_db' not in {row[1] for row in cursor.execute('PRAGMA database_list')}
        assert not connection._in_transaction()


def test_global_db_restore(globaldb, database):
    """
    Check that the user can recreate assets information from the packaged
    database with rotki (hard reset). The test adds a new asset, restores
    the database and checks that the added token is not in there and that
    the amount of assets is the expected
    """
    packaged_flags = globaldb.get_asset_ids_with_flags(tuple(AssetFlag))
    assert all(packaged_flags.values())

    # Add a custom eth token
    address_to_delete = make_evm_address()
    token_to_delete = EvmToken.initialize(
        address=address_to_delete,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='willdell',
        symbol='DELME',
    )
    globaldb.add_asset(token_to_delete)
    # Add a token with underlying token
    with_underlying_address = make_evm_address()
    with_underlying = EvmToken.initialize(
        address=with_underlying_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Not a scam',
        symbol='NSCM',
        started=0,
        underlying_tokens=[UnderlyingToken(
            address=address_to_delete,
            token_kind=TokenKind.ERC20,
            weight=1,
        )],
    )
    globaldb.add_asset(with_underlying)
    # Add asset that is not a token
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='1',
        asset_type=AssetType.OWN_CHAIN,
        name='Lolcoin',
        symbol='LOLZ',
        started=0,
    ))
    # Add asset that is not a token
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='2',
        asset_type=AssetType.OWN_CHAIN,
        name='Lolcoin2',
        symbol='LOLZ2',
        started=0,
    ))
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor, '1')
        database.add_asset_identifiers(write_cursor, '2')

    # Try to reset DB it if we have a trade that uses a custom asset
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=create_swap_events(
                timestamp=TimestampMS(12312312000),
                location=LOCATION_BLOCKFI,
                group_identifier='this-is-so-unique',
                spend=AssetAmount(
                    asset=symbol_to_asset_or_token('LOLZ'),
                    amount=FVal(2),
                ),
                receive=AssetAmount(
                    asset=symbol_to_asset_or_token('LOLZ2'),
                    amount=ONE,
                ),
            ),
        )
    with patch.object(database, 'query_owned_assets', wraps=database.query_owned_assets) as query:
        status, _ = GlobalDBHandler().hard_reset_assets_list(database)
        query.assert_called_once()
    assert status is False
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM history_events WHERE location=?',
            (LOCATION_BLOCKFI,),
        )
    status, msg = GlobalDBHandler().hard_reset_assets_list(database, True)
    assert status, msg
    assert globaldb.get_asset_ids_with_flags(tuple(AssetFlag)) == packaged_flags
    cursor = globaldb.conn.cursor()
    query = f"SELECT COUNT(*) FROM evm_tokens where address == '{address_to_delete}';"
    r = cursor.execute(query)
    assert r.fetchone() == (0,), 'Ethereum token should have been deleted'
    query = f"SELECT COUNT(*) FROM evm_tokens where address == '{address_to_delete}';"
    r = cursor.execute(query)
    assert r.fetchone() == (0,), 'Ethereum token should have been deleted from assets'
    query = f"SELECT COUNT(*) FROM evm_tokens where address == '{with_underlying_address}';"
    r = cursor.execute(query)
    assert r.fetchone() == (0,), 'Token with underlying token should have been deleted from assets'
    query = f"SELECT COUNT(*) FROM evm_tokens where address == '{with_underlying_address}';"
    r = cursor.execute(query)
    assert r.fetchone() == (0,)
    query = f"SELECT COUNT(*) FROM underlying_tokens_list where identifier == '{ethaddress_to_identifier(address_to_delete)}';"  # noqa: E501
    r = cursor.execute(query)
    assert r.fetchone() == (0,)
    query = "SELECT COUNT(*) FROM assets where identifier == '1';"
    r = cursor.execute(query)
    assert r.fetchone() == (0,), 'Non ethereum token should be deleted'
    # Check that the user database is correctly updated
    query = 'SELECT identifier from assets'
    r = cursor.execute(query)
    user_db_cursor = database.conn.cursor()
    user_db_cursor.execute(query)
    assert r.fetchall() == user_db_cursor.fetchall()

    # Check that the number of assets is the expected
    root_dir = Path(__file__).resolve().parent.parent.parent.parent
    builtin_database = root_dir / 'data' / GLOBALDB_NAME
    conn = rsqlite.connect(builtin_database)
    cursor_clean_db = conn.cursor()
    tokens_expected = cursor_clean_db.execute('SELECT COUNT(*) FROM assets;')
    tokens_local = cursor.execute('SELECT COUNT(*) FROM assets;')
    assert tokens_expected.fetchone() == tokens_local.fetchone()
    cursor.execute('SELECT asset_id FROM user_owned_assets')
    msg = 'asset id in trade should not be in the owned table'
    assert "'2'" not in [entry[0] for entry in cursor.fetchall()], msg
    conn.close()


def test_global_db_reset(globaldb, database):
    """
    Check that the user can recreate assets information from the packaged
    database with rotki (soft reset). The test adds a new asset, restores
    the database and checks that the added tokens are still in the database.
    In addition a token is edited and we check that was correctly restored.
    """
    # Add a custom eth token
    address_to_delete = make_evm_address()
    token_to_delete = EvmToken.initialize(
        address=address_to_delete,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='willdell',
        symbol='DELME',
    )
    globaldb.add_asset(token_to_delete)
    # Add a token with underlying token
    with_underlying_address = make_evm_address()
    with_underlying = EvmToken.initialize(
        address=with_underlying_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Not a scam',
        symbol='NSCM',
        started=0,
        underlying_tokens=[UnderlyingToken(
            address=address_to_delete,
            token_kind=TokenKind.ERC20,
            weight=1,
        )],
    )
    globaldb.add_asset(with_underlying)
    # Add asset that is not a token
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='1',
        asset_type=AssetType.OWN_CHAIN,
        name='Lolcoin',
        symbol='LOLZ',
        started=0,
    ))
    # Edit one token
    one_inch_update = EvmToken.initialize(
        address='0x111111111117dC0aa78b770fA6A738034120C302',
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name='1inch boi',
        symbol='1INCH',
        decimals=18,
    )
    GlobalDBHandler.edit_evm_token(one_inch_update)

    # Add some data to the tables that reference assets to make sure that it is not
    # touched by the reset
    historical_price = HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_DAI,
        source=HistoricalPriceOracle.COINGECKO,
        timestamp=1337,
        price=ONE,
    )
    GlobalDBHandler.add_single_historical_price(historical_price)
    GlobalDBHandler.add_historical_price_misses(
        from_asset=A_ETH,
        misses=[(HistoricalPriceOracle.COINGECKO, Timestamp(1338))],
    )
    GlobalDBHandler.add_historical_price_misses(
        from_asset=token_to_delete,
        misses=[(HistoricalPriceOracle.COINGECKO, Timestamp(1338))],
    )
    GlobalDBHandler.add_user_owned_assets([A_ETH, A_DAI, A_CRV])
    db_custom_assets = DBCustomAssets(database)
    custom_asset = CustomAsset.initialize(
        identifier=str(uuid4()),
        name='My favorite lamborgini',
        custom_asset_type='Sport car',
        notes='It is so fast and so furious!',
    )
    db_custom_assets.add_custom_asset(custom_asset)
    with GlobalDBHandler().conn.write_ctx() as cursor:
        # TODO: when we fill data about collections into our packaged db, also add a check
        # that collections are properly reset.

        # Create a new collection
        cursor.execute(
            'INSERT INTO asset_collections (name, symbol, main_asset) VALUES (?, ?, ?)',
            ('New collection', 'NEWCOLLECTION', A_REP.identifier),
        )
        new_collection_id = cursor.lastrowid
        cursor.executemany(
            'INSERT INTO multiasset_mappings(collection_id, asset) VALUES (?, ?)',
            (
                (new_collection_id, A_CRV.identifier),  # put some assets into the new collection
                (new_collection_id, A_REP.identifier),  # put some assets into the new collection
                (new_collection_id, A_LUSD.identifier),
            ),
        )

        # Read original information from underlying tokens before the reset
        # get yDAI's underlying tokens
        ydai_underlying_tokens = cursor.execute(
            'SELECT * FROM underlying_tokens_list WHERE parent_token_entry=?',
            (A_yDAI.identifier,),
        ).fetchall()
        assert len(ydai_underlying_tokens) > 0
        # And put something extra in there which should be deleted by the reset
        cursor.execute(
            'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) VALUES (?, ?, ?)',  # noqa: E501
            (A_CRV.identifier, '1.0', A_yDAI.identifier),
        )

    status, _ = GlobalDBHandler().soft_reset_assets_list()
    assert status
    cursor = globaldb.conn.cursor()
    query = 'SELECT COUNT(*) FROM evm_tokens where address == ?;'
    r = cursor.execute(query, (address_to_delete,))
    assert r.fetchone() == (1,), 'Custom ethereum tokens should not been deleted'
    query = 'SELECT COUNT(*) FROM evm_tokens where address == ?;'
    r = cursor.execute(query, (address_to_delete,))
    assert r.fetchone() == (1,)
    query = 'SELECT COUNT(*) FROM evm_tokens where address == ?;'
    r = cursor.execute(query, (with_underlying_address,))
    assert r.fetchone() == (1,), 'Ethereum token with underlying token should not be deleted'
    query = 'SELECT COUNT(*) FROM evm_tokens where address == ?;'
    r = cursor.execute(query, (with_underlying_address,))
    assert r.fetchone() == (1,)
    query = 'SELECT COUNT(*) FROM underlying_tokens_list where identifier == ?;'
    r = cursor.execute(query, (ethaddress_to_identifier(address_to_delete),))
    assert r.fetchone() == (1,)
    query = "SELECT COUNT(*) FROM assets where identifier == '1';"
    r = cursor.execute(query)
    assert r.fetchone() == (1,), 'Non ethereum token added should be in the db'
    # Check that the 1inch token was correctly fixed
    assert EvmToken('eip155:1/erc20:0x111111111117dC0aa78b770fA6A738034120C302').name != '1inch boi'  # noqa: E501

    # Check that the number of assets is the expected
    root_dir = Path(__file__).resolve().parent.parent.parent.parent
    builtin_database = root_dir / 'data' / GLOBALDB_NAME
    conn = rsqlite.connect(builtin_database)
    cursor_clean_db = conn.cursor()
    tokens_expected = cursor_clean_db.execute('SELECT COUNT(*) FROM assets;')
    tokens_local = cursor.execute('SELECT COUNT(*) FROM assets;')
    assert tokens_expected.fetchone()[0] + 4 == tokens_local.fetchone()[0]

    # Check that data that was not supposed to be reset was not touched
    historical_price_after_reset = GlobalDBHandler().get_historical_price(
        from_asset=historical_price.from_asset,
        to_asset=historical_price.to_asset,
        timestamp=historical_price.timestamp,
        max_seconds_distance=0,
    )
    assert historical_price_after_reset == historical_price
    assert GlobalDBHandler.get_historical_price_misses(A_ETH, (Timestamp(1338),)) == set()
    assert GlobalDBHandler.get_historical_price_misses(token_to_delete, (Timestamp(1338),)) == {
        (HistoricalPriceOracle.COINGECKO, Timestamp(1338)),
    }
    expected_owned_assets = [(A_ETH.identifier,), (A_DAI.identifier,), (A_CRV.identifier,)]
    assert cursor.execute('SELECT * FROM user_owned_assets').fetchall() == expected_owned_assets
    entries, _, entries_total = db_custom_assets.get_custom_assets_and_limit_info(
        CustomAssetsFilterQuery.make(),
    )
    assert entries == [custom_asset]
    assert entries_total == 1

    # Check that manually added collection was not touched
    new_collection_after_reset = cursor.execute(
        'SELECT name, symbol FROM asset_collections WHERE id=?',
        (new_collection_id,),
    ).fetchall()
    assert new_collection_after_reset == [('New collection', 'NEWCOLLECTION')]
    new_collection_assets = cursor.execute(
        'SELECT asset FROM multiasset_mappings WHERE collection_id=? ORDER BY asset DESC',
        (new_collection_id,),
    ).fetchall()
    assert new_collection_assets == [(A_CRV.identifier,), (A_LUSD.identifier,), (A_REP.identifier,)]  # noqa: E501

    # Check that extra underlying token was deleted
    ydai_underlying_tokens_after_upgrade = cursor.execute(
        'SELECT * FROM underlying_tokens_list WHERE parent_token_entry=?',
        (A_yDAI.identifier,),
    ).fetchall()
    assert ydai_underlying_tokens_after_upgrade == ydai_underlying_tokens
    conn.close()


def test_add_user_owned_asset_nft(globaldb):
    """
    Test that adding an NFT user owned asset does not make it into the global DB.
    Otherwise a foreign key error will occur.
    """
    cursor = globaldb.conn.cursor()
    result = cursor.execute('SELECT asset_id FROM user_owned_assets').fetchall()
    initial_assets = {x[0] for x in result}

    globaldb.add_user_owned_assets([A_DAI])
    globaldb.add_user_owned_assets([
        A_PICKLE,
        Asset('_nft_0xfoo_24'),
        A_CRV,
        Asset('_nft_0xboo_2441'),
    ])

    result = cursor.execute('SELECT asset_id FROM user_owned_assets').fetchall()
    new_assets = {x[0] for x in result}
    assert new_assets - initial_assets == {A_DAI.identifier, A_PICKLE.identifier, A_CRV.identifier}
    assert all(not x.startswith(NFT_DIRECTIVE) for x in new_assets)


def test_asset_deletion(globaldb):
    """This test checks that deletion of both evm token and normal asset works as expected"""
    def check_tables(asset_id: str, expected_count: int, also_eth: bool):
        """Util function to check that data in the tables is correct. Checks that provided
        `asset_id` either exists or doesn't exist in all tables by comparing number of found
        entries with `expected_count` which should be either 1 or 0 respectively. If `also_eth`
        is True also checks evm-related tables (`evm_tokens` and `underlying_tokens_list`)."""
        queries = [
            'SELECT * FROM assets WHERE identifier=?',
            'SELECT * FROM common_asset_details WHERE identifier=?',
        ]
        if also_eth is True:
            queries += [
                'SELECT * FROM evm_tokens WHERE identifier=?',
                'SELECT * FROM underlying_tokens_list WHERE parent_token_entry=?',
            ]
        results = []
        with globaldb.conn.read_ctx() as cursor:
            for query in queries:
                res = cursor.execute(query, (asset_id,)).fetchall()
                results.append(len(res))

        assert all(x == expected_count for x in results)

    # Creating custom evm token to also check that underlying tokens are cleared
    token_data = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='a',
        name='b',
        decimals=0,
        underlying_tokens=[UnderlyingToken(
            address=make_evm_address(),
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    # Create token
    globaldb.add_asset(token_data)
    # Check that it was created
    check_tables(
        asset_id=token_data.identifier,
        expected_count=1,
        also_eth=True,
    )

    # Then delete this token
    GlobalDBHandler.delete_asset_by_identifier(token_data.identifier)
    # Check that it was deleted
    check_tables(
        asset_id=token_data.identifier,
        expected_count=0,
        also_eth=True,
    )

    asset_id = 'USD'
    # Check that asset exists
    check_tables(
        asset_id=asset_id,
        expected_count=1,
        also_eth=False,
    )
    # Delete asset
    GlobalDBHandler.delete_asset_by_identifier(identifier=asset_id)
    # Check that it was deleted properly
    check_tables(
        asset_id=asset_id,
        expected_count=0,
        also_eth=False,
    )


@pytest.mark.parametrize('globaldb_upgrades', [[]])
@pytest.mark.parametrize('run_globaldb_migrations', [False])
@pytest.mark.parametrize('custom_globaldb', ['v4_global_before_migration1.db'])
def test_general_cache(globaldb):
    """
    Test that cache in the globaldb works properly. Tests insertion, deletion and reading.

    Used an older globalDB that is not pre-populated so that CURVE_POOLTOKENS and
    other flags are simpler to test.
    """

    ts_test_start = ts_now()
    with globaldb.conn.write_ctx() as write_cursor:
        # write some values
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS,),
            values=['abc'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS, '123'),
            values=['xyz', 'klm'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS, '123'),
            values=['abc', 'klm'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS, '456'),
            values=['def', 'klm'],
        )

    with GlobalDBHandler().conn.read_ctx() as cursor:
        # check that we can read saved values
        values_0 = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS,),
        )
        assert values_0 == ['abc']
        values_1 = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_TOKENS, '123'),
        )
        assert values_1 == ['klm', 'xyz']
        values_2 = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS, '123'),
        )
        assert values_2 == ['abc', 'klm']
        values_3 = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS, '456'),
        )
        assert values_3 == ['def', 'klm']
        values_4 = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.CURVE_LP_TOKENS, 'NO VALUE'),
        )
        assert len(values_4) == 0

        # check that timestamps were saved properly
        ts_test_end = ts_now()
        last_queried_ts_0 = globaldb_get_general_cache_last_queried_ts(
            cursor=cursor,
            key_parts=[CacheType.CURVE_POOL_TOKENS, '123'],
            value='xyz',
        )
        assert ts_test_end >= last_queried_ts_0 >= ts_test_start
        last_queried_ts_1 = globaldb_get_general_cache_last_queried_ts(
            cursor=cursor,
            key_parts=[CacheType.CURVE_POOL_TOKENS, '123'],
            value='NON-EXISTENT',
        )
        assert last_queried_ts_1 is None


@pytest.mark.parametrize('run_globaldb_migrations', [False])
def test_unique_cache(globaldb):
    """
    Test that the added unique cache table in the globaldb works properly.
    Tests insertion, deletion and reading.
    """
    ts_test_start = ts_now()
    with globaldb.conn.write_ctx() as write_cursor:
        # write some values
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, '0x123'),
            value='abc',
        )
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.MAKERDAO_VAULT_ILK, '0x456'),
            value='xyz',
        )
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_GAUGE_ADDRESS, '123'),
            value='abc',
        )
    with GlobalDBHandler().conn.read_ctx() as cursor:
        # check that we can read saved values
        values_0 = globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, '0x123'),
        )
        assert values_0 == 'abc'
        values_1 = globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.MAKERDAO_VAULT_ILK, '0x456'),
        )
        assert values_1 == 'xyz'
        values_2 = globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.CURVE_GAUGE_ADDRESS, '123'),
        )
        assert values_2 == 'abc'
        # check that timestamps were saved properly
        ts_test_end = ts_now()
        last_queried_ts_0 = globaldb_get_unique_cache_last_queried_ts_by_key(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, '0x123'),
        )
        assert ts_test_end >= last_queried_ts_0 >= ts_test_start
        last_queried_ts_1 = globaldb_get_unique_cache_last_queried_ts_by_key(
            cursor=cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, 'abc'),
        )
        assert last_queried_ts_1 == 0
    with globaldb.conn.write_ctx() as write_cursor:
        # check that value in db is overwritten and not appended.
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, '0x123'),
            value='def',
        )
        values_3 = globaldb_get_unique_cache_value(
            cursor=write_cursor,
            key_parts=(CacheType.CURVE_POOL_ADDRESS, '0x123'),
        )
        assert values_3 == 'def'


def test_edit_token_with_missing_information(database):
    """
    Test that editing a token that already exists with missing information doesn't
    raise any error and the information is updated
    """
    token_address = make_evm_address()
    peth = get_or_create_evm_token(
        userdb=database,
        symbol='IDONTEXIST',
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        evm_address=token_address,
    )
    assert peth.name == peth.identifier
    assert peth.decimals == 18

    # Querying adding missing key information should update the asset
    peth = get_or_create_evm_token(
        userdb=database,
        symbol='IDONTEXIST',
        name='IDONTEXIST NAME',
        decimals=18,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        evm_address=token_address,
    )
    assert peth.name == 'IDONTEXIST NAME'
    assert peth.decimals == 18

    # Test that editing the name works multiple times. Regression test for a problem where
    # the name was only updated if the existing name was still the same as the identifier.
    peth = get_or_create_evm_token(
        userdb=database,
        name='IDONTEXIST NAME EDITED',
        chain_id=ChainID.ETHEREUM,
        evm_address=token_address,
    )
    assert peth.name == 'IDONTEXIST NAME EDITED'


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_packaged_db_check_for_constant_assets(globaldb: GlobalDBHandler):
    """Check that UnknownAsset & WrongAssetType is not raised for an asset in CONSTANT_ASSETS"""
    # delete one entry in `CONSTANT_ASSETS`
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute('DELETE FROM assets WHERE identifier=?;', (A_LUSD.identifier,))
        assert cursor.rowcount == 1
    # now resolve the asset and check that no error is raised
    lusd = A_LUSD.resolve_to_evm_token()
    assert lusd.asset_type == AssetType.EVM_TOKEN
    assert lusd.identifier == A_LUSD.identifier

    # delete another asset and try checking its existence
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute('DELETE FROM assets WHERE identifier=?;', (A_DAI.identifier, ))
        assert cursor.rowcount == 1
    # now check the asset type is correct and does not raise an error
    assert A_DAI.is_evm_token() is True

    # check that UnknownAsset is properly raised for an asset that does not
    # truly exist
    with pytest.raises(UnknownAsset):
        Asset('i-dont-exist').resolve()

    # check that if the type of asset is changed, resolving to the real type
    # does not raise a `WrongAssetType` exception
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute('UPDATE assets SET type=? WHERE identifier=?;', (AssetType.FIAT.serialize_for_db(), A_DAI.identifier))  # noqa: E501
        cursor.execute('UPDATE assets SET type=? WHERE identifier=?;', (AssetType.EVM_TOKEN.serialize_for_db(), A_USD.identifier))  # noqa: E501
        assert cursor.rowcount == 1

    dai = A_DAI.resolve_to_evm_token()
    usd = A_USD.resolve_to_fiat_asset()
    assert dai.asset_type == AssetType.EVM_TOKEN
    assert dai.identifier == A_DAI.identifier
    assert usd.identifier == A_USD.identifier
    assert usd.asset_type == AssetType.FIAT

    # check that the information was correctly updated locally
    with globaldb.conn.read_ctx() as cursor:
        cursor.execute('SELECT type FROM assets WHERE identifier=?;', (A_DAI.identifier,))
        assert AssetType.deserialize_from_db(cursor.fetchone()[0]) == AssetType.EVM_TOKEN
        cursor.execute('SELECT type FROM assets WHERE identifier=?;', (A_USD.identifier,))
        assert AssetType.deserialize_from_db(cursor.fetchone()[0]) == AssetType.FIAT
        cursor.execute('SELECT type FROM assets WHERE identifier=?;', (A_LUSD.identifier,))
        assert AssetType.deserialize_from_db(cursor.fetchone()[0]) == AssetType.EVM_TOKEN


def test_get_assets_missing_information_by_symbol(globaldb):
    """
    Verify that querying assets by symbol doesn't raise error if any of the
    assets have missing information
    """
    token_address = string_to_evm_address('0x3031745E732dcE8fECccc94AcA13D5fa18F1012d')
    token = EvmToken.initialize(
        address=token_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name=None,
        symbol='BPTTT',
    )
    globaldb.add_asset(token)

    assets = globaldb.get_assets_with_symbol('BPTTT')
    assert assets[0].name == token.identifier
    token = EvmToken.initialize(
        address=token_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test token',
        symbol='BPTTT',
    )
    globaldb.edit_evm_token(token)
    assets = globaldb.get_assets_with_symbol('BPTTT')
    assert len(assets) == 1
    assert assets[0].name == 'Test token'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_for_spam_tokens(database: DBHandler, ethereum_inquirer: EthereumInquirer) -> None:
    """Test different cases of spam assets that we already know"""
    assert check_if_spam_token(symbol='USDC', name='USD-SWAP˳COM') is True  # test for unicode symbols that might resemble dots  # noqa: E501
    # $ aavereward.com
    token = EvmToken(ethaddress_to_identifier(string_to_evm_address('0x39cf57b4dECb8aE3deC0dFcA1E2eA2C320416288')))  # noqa: E501
    assert check_if_spam_token(symbol=token.symbol, name=token.name) is True
    # Visit https://op-reward.xyz and claim rewards
    token = EvmToken(evm_address_to_identifier(address='0x168fbA6072EE467931484a418EDeb5FcC1B9fb79', chain_id=ChainID.OPTIMISM, token_type=TokenKind.ERC20))  # noqa: E501
    assert check_if_spam_token(symbol=token.symbol, name=token.name) is True
    # $ USDCGift.com <- Visit to claim bonus
    token = EvmToken(ethaddress_to_identifier(string_to_evm_address('0x68Ca006dB91312Cd60a2238Ce775bE5F9f738bBa')))  # noqa: E501
    assert check_if_spam_token(symbol=token.symbol, name=token.name) is True
    # test adding now $RPL Claim at RPoolBonus.com
    token = get_or_create_evm_token(
        userdb=database,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        evm_address=string_to_evm_address('0x245151454C790EB870498e9E5B590145fAC1463F'),
        evm_inquirer=ethereum_inquirer,
    )
    assert token.protocol == SPAM_PROTOCOL
    with database.conn.read_ctx() as cursor:
        assert token.identifier in database.get_ignored_asset_ids(cursor)

    bad_strings = (
        '$ vanityeth.org ($ vanityeth.org)',  # contains $ and .
        'hUSDC.cc (USDC at https://hUSDC.cc)',  # contains a url
        'wHEX (Unwrap: http://HEXPool.io)',  # contains a io domain
        'https://arbonus.site to claim reward.',  # contains the word claim
        'UrgentDT.com ASAP to secure your wallet. A hacker has access to your funds.',  # positive by the url check  # noqa: E501
        'AaveV3LP.com - Visit to claim bonus rewards',
        'LPBalancer.xyz',  # simple url with
        '$ BonusUSDC.com - Visit to claim bonus',
        'https://dydx2.pro to claim reward',
        'Visit https://afcoc.xyz to claim rewards.',
        'https://www.apitrade.pro/vipinvite.htm',
        'DAIBonus.com <- Visit to claim bonus',
        '$ https://agbonus.fun to receive reward.',
        'Rewards Token From https://mcpool.xyz',
    )

    for bad_string in bad_strings:
        assert check_if_spam_token(symbol=bad_string, name='PLACEHOLDER') is True
        assert check_if_spam_token(symbol='PLACEHOLDER', name=bad_string) is True

    assert check_if_spam_token(  # check that curve factories do not get detected as spam
        symbol='crvUSDUSDC-f',
        name='Curve.fi Factory Plain Pool: crvUSD/USDC',
    ) is False

    # check that if an asset is provided with protocol we don't label it as spam
    token = get_or_create_evm_token(
        userdb=database,
        name='Curve.fi Factory Crypto Pool: EtherTulip.com',
        symbol='PETAL-f',
        decimals=18,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        evm_address=make_evm_address(),
        protocol=CPT_CURVE,
    )
    assert token.protocol == CPT_CURVE
    with database.conn.read_ctx() as cursor:
        assert token.identifier not in database.get_ignored_asset_ids(cursor)

    # check for names that used `-` and then something that could be a url extension
    assert check_if_spam_token(
        symbol='yvCurve-LINK',
        name='Curve LINK Pool yVault',
    ) is False


def test_get_evm_tokens_underlying_tokens_match_per_token_query(globaldb):
    """The batched underlying tokens read must equal the per-token read, order included"""
    tokens = globaldb.get_evm_tokens(chain_id=ChainID.ETHEREUM, ignore_spam=False)
    assert any(token.underlying_tokens for token in tokens)
    with globaldb.conn.read_ctx() as cursor:
        for token in tokens:
            assert tuple(token.underlying_tokens or ()) == globaldb.fetch_underlying_tokens(
                cursor, token.identifier,
            )


def test_get_evm_tokens(globaldb):
    tokens = globaldb.get_evm_tokens(chain_id=ChainID.POLYGON_POS)
    assert tokens and not any(token.protocol == SPAM_PROTOCOL for token in tokens)
    assert all(token.chain_id == ChainID.POLYGON_POS for token in tokens)
    tokens = globaldb.get_evm_tokens(chain_id=ChainID.POLYGON_POS, ignore_spam=False)
    assert tokens and any(token.protocol == SPAM_PROTOCOL for token in tokens)

    tokens = globaldb.get_evm_tokens(chain_id=ChainID.ETHEREUM, protocol=CPT_COMPOUND)
    assert tokens and all(token.protocol == CPT_COMPOUND for token in tokens)
    tokens_without_exception = len(tokens)
    exception_address = tokens[0].evm_address
    tokens = globaldb.get_evm_tokens(chain_id=ChainID.ETHEREUM, protocol=CPT_COMPOUND, exceptions=(exception_address,))  # noqa: E501
    assert len(tokens) == tokens_without_exception - 1
    assert not any(token.evm_address == exception_address for token in tokens)


def test_assets_in_same_collection(globaldb: GlobalDBHandler):
    """Check that we get the expected related assets when querying assets in a collection"""
    wsteth = Asset('eip155:1/erc20:0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0')
    related_assets = globaldb.get_assets_in_same_collection(identifier=wsteth.identifier)

    assert related_assets == (
        wsteth,
        Asset('eip155:10/erc20:0x1F32b1c2345538c0c6f582fCB022739c4A194Ebb'),
        Asset('eip155:100/erc20:0x6C76971f98945AE98dD7d4DFcA8711ebea946eA6'),
        Asset('eip155:143/erc20:0x10Aeaf63194db8d453d4D85a06E5eFE1dd0b5417'),
        Asset('eip155:42161/erc20:0x5979D7b546E38E414F7E9822514be443A4800529'),
        Asset('eip155:534352/erc20:0xf610A9dfB7C89644979b4A0f27063E9e7d7Cda32'),
        Asset('eip155:8453/erc20:0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452'),
    )

    # check an asset with no related assets
    assert globaldb.get_assets_in_same_collection(identifier=A_DOGE.identifier) == (A_DOGE,)


def test_check_wal_mode_of_package_db(globaldb: GlobalDBHandler) -> None:
    """
    If the packaged db is modified and the wal mode is activated users can have issues
    when the database is in a read only device. To avoid such issues we need to ensure
    that no new files are created and this is why we prevent from shipping the dpackaged database
    in WAL mode.
    """
    with globaldb.packaged_db_conn().cursor() as cursor:
        journal_mode = cursor.execute('PRAGMA journal_mode').fetchone()[0]

    assert journal_mode == 'delete'


def test_error_bad_underlying_token(globaldb: GlobalDBHandler):
    """Test that we raise error if we try to add a token as its own underlying token"""
    a_lusd = A_LUSD.resolve_to_evm_token()
    with (
        pytest.raises(InputError),
        globaldb.conn.write_ctx() as write_cursor,
    ):
        globaldb._add_underlying_tokens(
            write_cursor=write_cursor,
            parent_token_identifier=A_LUSD.identifier,
            underlying_tokens=[UnderlyingToken(address=a_lusd.evm_address, token_kind=TokenKind.ERC20, weight=ONE)],  # noqa: E501
            chain_id=a_lusd.chain_id,
        )


def test_solana_token_query_produces_no_deserialization_warnings(globaldb: GlobalDBHandler, caplog) -> None:  # noqa: E501
    """Test that querying solana tokens by symbol doesn't log TokenKind deserialization warnings."""  # noqa: E501
    globaldb.get_assets_with_symbol(
       symbol='BONK',  # any solana token symbol works
       asset_type=AssetType.SOLANA_TOKEN,
    )
    assert 'has wrong asset type. Failed to deserialize TokenKind DB value from non string value: None' not in caplog.text  # noqa: E501


def test_resolve_asset_from_packaged_and_store_edit_solana_token(globaldb: GlobalDBHandler) -> None:  # noqa: E501
    """Test that resolve_asset_from_packaged_and_store calls
    edit_solana_token when asset exists.
    """
    catino_asset = Asset('solana/token:1A3CZ3b8f878LfqpT3stoiDC7C1EDMjda6A1xHakkMF').resolve_to_solana_token()  # noqa: E501
    assert catino_asset.asset_type == AssetType.SOLANA_TOKEN

    # Modify the asset data in database to simulate an outdated version
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'UPDATE assets SET name=? WHERE identifier=?',
            ('Modified Test Name', catino_asset.identifier),
        )

    # clear cache again to see the modified version
    # and verify asset has modified name
    AssetResolver.clean_memory_cache()
    modified_asset = catino_asset.resolve_to_solana_token()
    assert modified_asset.name == 'Modified Test Name'

    # now call resolve_asset_from_packaged_and_store which should update the existing asset
    # and verify asset is updated back to original packaged data
    globaldb.resolve_asset_from_packaged_and_store(identifier=catino_asset.identifier)
    AssetResolver.clean_memory_cache()
    restored_asset = catino_asset.resolve_to_solana_token()
    assert restored_asset.asset_type == AssetType.SOLANA_TOKEN
    assert restored_asset.name != 'Modified Test Name'  # Should be restored to original name


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_globaldb_nocase_join_query_plans(globaldb: GlobalDBHandler) -> None:
    """Verify joins between BINARY and COLLATE NOCASE identifier columns use indexes, not scans."""
    executed_queries: list[tuple[str, tuple]] = []
    original_read_ctx = globaldb.conn.read_ctx

    class _RecordingCursor:
        def __init__(self, inner) -> None:
            self._inner = inner

        def execute(self, sql: str, params=()):
            executed_queries.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __iter__(self):
            return iter(self._inner)

    @contextmanager
    def recording_read_ctx():
        with original_read_ctx() as cursor:
            yield _RecordingCursor(cursor)

    with globaldb.conn.read_ctx() as cursor:
        parent_id = cursor.execute(
            'SELECT parent_token_entry FROM underlying_tokens_list LIMIT 1',
        ).fetchone()[0]
        recording = _RecordingCursor(cursor)
        underlying = globaldb.fetch_underlying_tokens(recording, parent_id)  # type: ignore[arg-type]

    assert len(underlying) > 0
    fetch_sql, fetch_params = executed_queries[-1]
    with globaldb.conn.read_ctx() as cursor:
        plan_lines = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {fetch_sql}', fetch_params)
        ]
    assert any('idx_underlying_tokens_parent_entry' in line for line in plan_lines), plan_lines
    assert any('sqlite_autoindex_evm_tokens_1' in line for line in plan_lines), plan_lines
    assert not any(line.startswith('SCAN ') for line in plan_lines), plan_lines

    # Check _get_tokens_from_db underlying tokens query plan
    executed_queries.clear()
    with patch.object(globaldb.conn, 'read_ctx', recording_read_ctx):
        tokens = globaldb.get_evm_tokens(chain_id=ChainID.ETHEREUM, protocol=CPT_COMPOUND)
    assert len(tokens) > 0
    underlying_queries = [
        (sql, params) for sql, params in executed_queries if 'underlying_tokens_list' in sql
    ]
    assert len(underlying_queries) == 1
    bulk_sql, bulk_params = underlying_queries[0]
    with globaldb.conn.read_ctx() as cursor:
        bulk_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {bulk_sql}', bulk_params)
        ]
    assert any('idx_underlying_tokens_parent_entry' in line for line in bulk_plan), bulk_plan
    assert any('sqlite_autoindex_evm_tokens_1' in line for line in bulk_plan), bulk_plan
    assert not any('SCAN ' in line or 'AUTOMATIC' in line for line in bulk_plan), bulk_plan

    # Check custom_assets join plans in resolve_asset and retrieve_assets_optimized
    custom_asset = CustomAsset.initialize(
        identifier=f'custom_{uuid4().hex}',
        name='Plan Test Custom',
        custom_asset_type='collectible',
        notes='note',
    )
    globaldb.add_asset(custom_asset)
    executed_queries.clear()
    with patch.object(globaldb.conn, 'read_ctx', recording_read_ctx):
        resolved = globaldb.resolve_asset(custom_asset.identifier)
        retrieved = list(
            globaldb.retrieve_assets_optimized(asset_ids=[custom_asset.identifier]),
        )
    assert resolved == custom_asset
    assert retrieved == [custom_asset]
    custom_queries = [(sql, params) for sql, params in executed_queries if 'custom_assets' in sql]
    assert len(custom_queries) == 2
    with globaldb.conn.read_ctx() as cursor:
        for custom_sql, custom_params in custom_queries:
            custom_plan = [
                row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {custom_sql}', custom_params)
            ]
            assert any(
                'sqlite_autoindex_custom_assets_1' in line for line in custom_plan
            ), custom_plan
            assert not any('SCAN B' in line for line in custom_plan), custom_plan


def test_get_asset_ids_with_flags(globaldb: GlobalDBHandler) -> None:
    """Verify batch flag queries and packaged global.db lending/Spark Savings classifications."""
    assert globaldb.get_asset_ids_with_flags(()) == {}

    flags = globaldb.get_asset_ids_with_flags((
        AssetFlag.REBASING,
        AssetFlag.UNSUPPORTED_INTEREST,
        AssetFlag.ACCRUING_INTEREST_SUPPLY,
        AssetFlag.ACCRUING_INTEREST_DEBT,
    ))
    assert set(flags.keys()) == {
        AssetFlag.REBASING,
        AssetFlag.UNSUPPORTED_INTEREST,
        AssetFlag.ACCRUING_INTEREST_SUPPLY,
        AssetFlag.ACCRUING_INTEREST_DEBT,
    }
    # Excluding older lending positions must not change historical rebase processing.
    for identifier in (
        'eip155:1/erc20:0xfC1E690f61EFd961294b3e1Ce3313fBD8aa4f85d',
        'eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3',
    ):
        assert identifier in flags[AssetFlag.UNSUPPORTED_INTEREST]
        assert identifier not in flags[AssetFlag.REBASING]
    # Aave v3 aTokens & variableDebt tokens are flagged for accrued-interest reconciliation.
    assert 'eip155:1/erc20:0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c' in flags[AssetFlag.ACCRUING_INTEREST_SUPPLY]  # aEthUSDC  # noqa: E501
    assert 'eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004' in flags[AssetFlag.ACCRUING_INTEREST_DEBT]  # variableDebtEthUSDC  # noqa: E501
    # Spark Savings ERC-4626 vaults (V1 & V2) are not flagged.
    all_flagged = set().union(*flags.values())
    for spark_savings_id in (
        'eip155:100/erc20:0xaf204776c7245bF4147c2612BF6e5972Ee483701',  # sDAI
        'eip155:1/erc20:0xBc65ad17c5C0a2A4D159fa5a503f4992c7B545FE',  # sUSDC
        'eip155:1/erc20:0xa3931d71877C0E7a3148CB7Eb4463524FEc27fbD',  # sUSDS
        'eip155:1/erc20:0x28B3a8fb53B741A8Fd78c0fb9A6B2393d896a43d',  # spUSDC V2
        'eip155:1/erc20:0xe2e7a17dFf93280dec073C995595155283e3C372',  # spUSDT V2
    ):
        assert spark_savings_id not in all_flagged


def test_set_asset_flag_skips_write_ctx_on_noop(globaldb: GlobalDBHandler) -> None:
    """set_asset_flag avoids acquiring write_ctx when the flag already has the desired state."""
    identifier = A_DAI.identifier
    flag = AssetFlag.ACCRUING_INTEREST_SUPPLY
    assert identifier not in globaldb.get_asset_ids_with_flag(flag)

    with patch.object(globaldb.conn, 'write_ctx', wraps=globaldb.conn.write_ctx) as write_ctx_spy:
        assert globaldb.set_asset_flag(identifier, flag, enabled=False) is False
        assert write_ctx_spy.call_count == 0

        assert globaldb.set_asset_flag(identifier, flag, enabled=True) is True
        assert write_ctx_spy.call_count == 1
        assert identifier in globaldb.get_asset_ids_with_flag(flag)

        assert globaldb.set_asset_flag(identifier, flag, enabled=True) is False
        assert write_ctx_spy.call_count == 1

        assert globaldb.set_asset_flag(identifier, flag, enabled=False) is True
        assert write_ctx_spy.call_count == 2
        assert identifier not in globaldb.get_asset_ids_with_flag(flag)

        assert globaldb.set_asset_flag(identifier, flag, enabled=False) is False
        assert write_ctx_spy.call_count == 2


def test_get_accruing_assets(globaldb: GlobalDBHandler) -> None:
    supply = 'eip155:1/erc20:0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c'
    debt = 'eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004'
    assets = globaldb.get_accruing_assets()
    assert assets[supply] == AccruingAsset(CPT_AAVE_V3, 6, AssetFlag.ACCRUING_INTEREST_SUPPLY)
    assert assets[debt] == AccruingAsset(CPT_AAVE_V3, 6, AssetFlag.ACCRUING_INTEREST_DEBT)
    assert globaldb.get_accruing_assets(supply) == {supply: assets[supply]}
    assert globaldb.get_accruing_assets(A_ETH.identifier) == {}
    # Rebasing-only and unflagged assets are excluded.
    assert 'eip155:1/erc20:0xfC1E690f61EFd961294b3e1Ce3313fBD8aa4f85d' not in assets
    assert 'eip155:100/erc20:0xaf204776c7245bF4147c2612BF6e5972Ee483701' not in assets

    # Keep the classification even when the token metadata is missing.
    assert globaldb.set_asset_flag(
        A_ETH.identifier, AssetFlag.ACCRUING_INTEREST_SUPPLY, enabled=True,
    ) is True
    try:
        assert globaldb.get_accruing_assets(A_ETH.identifier) == {
            A_ETH.identifier: AccruingAsset(None, None, AssetFlag.ACCRUING_INTEREST_SUPPLY),
        }
    finally:
        globaldb.set_asset_flag(
            A_ETH.identifier, AssetFlag.ACCRUING_INTEREST_SUPPLY, enabled=False,
        )
