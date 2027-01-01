import random
import threading
import time
from collections import defaultdict
from contextlib import ExitStack
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet, BalanceType
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.chain.aggregator import CHAIN_TO_BALANCE_PROTOCOLS
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY
from rotkehlchen.chain.ethereum.modules.makerdao.vaults import MakerdaoVault
from rotkehlchen.chain.evm.types import NodeName, WeightedNode, string_to_evm_address
from rotkehlchen.concurrency import result_of, spawn
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ONE, ZERO
from rotkehlchen.constants.assets import (
    A_AVAX,
    A_BTC,
    A_DAI,
    A_ETH,
    A_EUR,
    A_KSM,
    A_LUSD,
    A_USD,
    A_USDC,
    A_USDT,
)
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.settings import CachedSettings, ModifiableDBSettings
from rotkehlchen.db.utils import LocationData
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.exchanges.binance import Binance
from rotkehlchen.exchanges.exchange import ExchangeQueryBalances
from rotkehlchen.exchanges.poloniex import Poloniex
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import (
    LOCATION_BANKS,
    LOCATION_BINANCE,
    LOCATION_BITCOIN,
    LOCATION_BLOCKCHAIN,
    LOCATION_COINBASE,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
    LOCATION_OPTIMISM,
    LOCATION_POLONIEX,
    LOCATION_TOTAL,
)
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.tests.api.test_liquity import make_liquity_proxy_patch
from rotkehlchen.tests.utils.api import (
    ASYNC_TASK_WAIT_TIMEOUT,
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
    wait_for_async_task_with_result,
)
from rotkehlchen.tests.utils.avalanche import AVALANCHE_ACC1_AVAX_ADDR, AVALANCHE_ACC2_AVAX_ADDR
from rotkehlchen.tests.utils.balances import get_asset_balance_total
from rotkehlchen.tests.utils.blockchain import (
    assert_btc_balances_result,
    assert_eth_balances_result,
)
from rotkehlchen.tests.utils.constants import A_RDN
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.exchanges import (
    assert_binance_balances_result,
    create_test_coinbase,
    try_get_first_exchange,
)
from rotkehlchen.tests.utils.factories import (
    UNIT_BTC_ADDRESS1,
    UNIT_BTC_ADDRESS2,
    make_evm_address,
)
from rotkehlchen.tests.utils.messages import consume_error_payloads
from rotkehlchen.tests.utils.rotkehlchen import BalancesTestSetup, setup_balances
from rotkehlchen.tests.utils.substrate import KUSAMA_TEST_NODES, SUBSTRATE_ACC1_KSM_ADDR
from rotkehlchen.types import (
    SUPPORTED_EVM_CHAINS,
    ChainID,
    Price,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.balances import BlockchainBalancesUpdate
    from rotkehlchen.chain.evm.tokens import DetectedTokenBalancesType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader
    from rotkehlchen.types import BTCAddress, ChecksumEvmAddress

# how long a source waits at the barrier before deciding the others are not coming
CONCURRENT_QUERY_TIMEOUT: Final = 15


def assert_all_balances(
        result: dict[str, Any],
        db: DBHandler,
        expected_data_in_db: bool,
        setup: BalancesTestSetup,
) -> None:
    total_eth = get_asset_balance_total(A_ETH, setup)
    total_rdn = get_asset_balance_total(A_RDN, setup)
    total_btc = get_asset_balance_total(A_BTC, setup)
    total_eur = get_asset_balance_total(A_EUR, setup)

    assert len(result) == 4
    assert result['liabilities'] == {}
    assets = result['assets']
    assert FVal(assets['ETH']['amount']) == total_eth
    assert assets['ETH']['value'] is not None
    assert assets['ETH']['percentage_of_net_value'] is not None
    assert FVal(assets[A_RDN.identifier]['amount']) == total_rdn
    assert assets[A_RDN.identifier]['value'] is not None
    assert assets[A_RDN.identifier]['percentage_of_net_value'] is not None
    assert FVal(assets['BTC']['amount']) == total_btc
    assert assets['BTC']['value'] is not None
    assert assets['BTC']['percentage_of_net_value'] is not None
    if total_eur != ZERO:
        assert FVal(assets['EUR']['amount']) == total_eur
        assert assets['EUR']['percentage_of_net_value'] is not None

    assert result['net_value'] is not None
    # every chain holding balances is its own location
    chain_locations = set()
    if total_eth != ZERO or total_rdn != ZERO:
        chain_locations.add(LOCATION_ETHEREUM)
    if any(FVal(x) != ZERO for x in setup.btc_balances):
        chain_locations.add(LOCATION_BITCOIN)
    expected_locations = {
        LOCATION_BINANCE,
        LOCATION_POLONIEX,
        *chain_locations,
        *(x.location for x in setup.manually_tracked_balances),
    }
    assert result['location'].keys() == expected_locations
    for location in expected_locations:
        assert result['location'][location]['value'] is not None
        assert result['location'][location]['percentage_of_net_value'] is not None

    with db.conn.read_ctx() as cursor:
        eth_tbalances = db.query_timed_balances(cursor=cursor, asset=A_ETH, balance_type=BalanceType.ASSET)  # noqa: E501
        if not expected_data_in_db:
            assert len(eth_tbalances) == 0
        else:
            assert len(eth_tbalances) == 1
            assert FVal(eth_tbalances[0].amount) == total_eth

        btc_tbalances = db.query_timed_balances(cursor=cursor, asset=A_BTC, balance_type=BalanceType.ASSET)  # noqa: E501
        if not expected_data_in_db:
            assert len(btc_tbalances) == 0
        else:
            assert len(btc_tbalances) == 1
            assert FVal(btc_tbalances[0].amount) == total_btc

        rdn_tbalances = db.query_timed_balances(cursor=cursor, asset=A_RDN, balance_type=BalanceType.ASSET)  # noqa: E501
        if not expected_data_in_db:
            assert len(rdn_tbalances) == 0
        else:
            assert len(rdn_tbalances) == 1
            assert FVal(rdn_tbalances[0].amount) == total_rdn

        times, net_values = db.get_netvalue_data(Timestamp(0))
        if not expected_data_in_db:
            assert len(times) == 0
            assert len(net_values) == 0
        else:
            assert len(times) == 1
            assert len(net_values) == 1

        location_data = db.get_latest_location_value_distribution()
        if not expected_data_in_db:
            assert len(location_data) == 0
        else:
            assert {x.location for x in location_data} == expected_locations | {LOCATION_TOTAL}


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_all_balances(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that using the query all balances endpoint works

    Test that balances from various sources are returned. Such as exchanges,
    blockchain and manually tracked balances"""
    # Disable caching of query results
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    rotki.chains_aggregator.cache_ttl_secs = 0
    setup = setup_balances(
        rotki=rotki,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=btc_accounts,
        manually_tracked_balances=[ManuallyTrackedBalance(
            identifier=-1,
            asset=A_EUR,
            label='My EUR bank',
            amount=FVal('1550'),
            location=LOCATION_BANKS,
            tags=None,
            balance_type=BalanceType.ASSET,
        )],
    )
    # Fetch shared prices before the exchanges and chains race to batch them with other assets.
    Inquirer.find_holding_prices([A_BTC, A_ETH])

    # Test that all balances request saves data on a fresh account
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ), json={'async_query': True},
        )
        outcome = assert_proper_response_with_result(
            response=response,
            rotkehlchen_api_server=rotkehlchen_api_server_with_exchanges,
            async_query=True,
        )

    # the mocked exchange balances hold assets rotki can't map, and nothing else goes wrong
    assert sorted(
        (error['type'], error['data'].get('location'), error['data'].get('identifier'))
        for error in consume_error_payloads(rotki.msg_aggregator)
    ) == [
        ('exchange_unknown_asset', 'binance', 'IDONTEXIST'),
        ('exchange_unknown_asset', 'poloniex', 'CNOTE'),
        ('exchange_unknown_asset', 'poloniex', 'IDONTEXIST'),
    ]
    assert_all_balances(
        result=outcome,
        db=rotki.data.db,
        expected_data_in_db=True,
        setup=setup,
    )

    with rotki.data.db.conn.read_ctx() as cursor:
        last_save_timestamp = rotki.data.db.get_last_balance_save_time(cursor)
        # now do the same but check to see if the balance save frequency delay works
        # and thus data will not be saved
        with ExitStack() as stack:
            setup.enter_all_patches(stack)
            response = requests.get(
                api_url_for(
                    rotkehlchen_api_server_with_exchanges,
                    'allbalancesresource',
                ),
            )
        assert_proper_response(response)
        new_save_timestamp = rotki.data.db.get_last_balance_save_time(cursor)
        assert last_save_timestamp == new_save_timestamp

        # wait for at least 1 second to make sure that new balances can be saved.
        # Can't save balances again if it's the same timestamp
        time.sleep(1)
        # now do the same but test that balance are saved since the balance save frequency delay
        # is overridden via `save_data` = True
        with ExitStack() as stack:
            setup.enter_all_patches(stack)
            response = requests.get(
                api_url_for(
                    rotkehlchen_api_server_with_exchanges,
                    'allbalancesresource',
                ), json={'save_data': True},
            )
        assert_proper_response(response)
        new_save_timestamp = rotki.data.db.get_last_balance_save_time(cursor)
        assert last_save_timestamp != new_save_timestamp


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_all_balances_ignore_cache(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that using the query all balances endpoint can ignore the cache"""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    setup = setup_balances(rotki, ethereum_accounts, btc_accounts)
    binance = try_get_first_exchange(rotki.exchange_manager, LOCATION_BINANCE, Binance)
    assert binance is not None
    poloniex = try_get_first_exchange(rotki.exchange_manager, LOCATION_POLONIEX, Poloniex)
    assert poloniex is not None
    eth_query_patch = patch.object(
        rotki.chains_aggregator,
        'query_eth_balances',
        wraps=rotki.chains_aggregator.query_eth_balances,
    )
    btc_query_patch = patch.object(
        rotki.chains_aggregator.bitcoin,
        'query_balances',
        wraps=rotki.chains_aggregator.bitcoin.query_balances,
    )
    tokens_query_patch = patch.object(
        rotki.chains_aggregator.ethereum,
        'query_evm_tokens',
        wraps=rotki.chains_aggregator.ethereum.query_evm_tokens,
    )
    original_binance_query_dict = binance.api_query_dict
    binance_query_patch = patch.object(binance, 'api_query_dict', wraps=binance.api_query_dict)
    poloniex_query_patch = patch.object(poloniex, 'api_query_list', wraps=poloniex.api_query_list)
    check_for_new_xpub_addresses_patch = patch(
        'rotkehlchen.chain.bitcoin.xpub.XpubManager.check_for_new_xpub_addresses',
        return_value=None,
    )

    with ExitStack() as stack:
        assert setup.poloniex_patch is not None
        stack.enter_context(setup.poloniex_patch)
        assert setup.binance_patch is not None
        stack.enter_context(setup.binance_patch)
        etherscan_mock = stack.enter_context(setup.etherscan_patch)
        stack.enter_context(setup.bitcoin_patch)
        stack.enter_context(setup.evmtokens_max_chunks_patch)
        stack.enter_context(setup.beaconchain_patch)
        function_call_counters = [
            stack.enter_context(eth_query_patch),
            stack.enter_context(btc_query_patch),
            stack.enter_context(tokens_query_patch),
            stack.enter_context(binance_query_patch),
            stack.enter_context(poloniex_query_patch),
            stack.enter_context(check_for_new_xpub_addresses_patch),
        ]

        # Query all balances for the first time and test it works
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ),
        )
        result = assert_proper_sync_response_with_result(response)
        assert_all_balances(
            result=result,
            db=rotki.data.db,
            expected_data_in_db=True,
            setup=setup,
        )
        for fn in function_call_counters:
            if fn._mock_wraps == original_binance_query_dict:
                assert fn.call_count == 2
            # addresses are not derived from xpubs when `ignore_cache` is False
            elif fn._mock_name == 'check_for_new_xpub_addresses':
                assert fn.call_count == 0
            else:
                assert fn.call_count == 1
        full_query_etherscan_count = etherscan_mock.call_count

        # Query all balances second time and assert cache was used
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ),
        )
        result = assert_proper_sync_response_with_result(response)
        assert_all_balances(
            result=result,
            db=rotki.data.db,
            expected_data_in_db=True,
            setup=setup,
        )
        msg = 'call count should stay the same since cache should have been used'
        for fn in function_call_counters:
            if fn._mock_wraps == original_binance_query_dict:
                assert fn.call_count == 2, msg
            # addresses are not derived from xpubs when `ignore_cache` is False
            elif fn._mock_name == 'check_for_new_xpub_addresses':
                assert fn.call_count == 0, msg
            else:
                assert fn.call_count == 1, msg
        msg = 'etherscan call_count should have remained the same due to no token detection '
        assert etherscan_mock.call_count == full_query_etherscan_count, msg

        # Now query all balances but request cache ignoring
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ), json={'ignore_cache': True},
        )
        result = assert_proper_sync_response_with_result(response)
        assert_all_balances(
            result=result,
            db=rotki.data.db,
            expected_data_in_db=True,
            setup=setup,
        )
        msg = 'call count should increase since cache should have been ignored'
        for fn in function_call_counters:
            if fn._mock_wraps == original_binance_query_dict:
                assert fn.call_count == 4, msg
            # addresses are derived from xpubs when `ignore_cache` is True
            elif fn._mock_name == 'check_for_new_xpub_addresses':
                assert fn.call_count == 1, msg  # only BTC has accounts in this test
            else:
                assert fn.call_count == 2, msg

        msg = 'etherscan call count should have doubled after forced token detection'
        assert etherscan_mock.call_count == full_query_etherscan_count * 2, msg


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('tags', [[{
    'name': 'private',
    'description': 'My private accounts',
    'background_color': 'ffffff',
    'foreground_color': '000000',
}]])
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_all_balances_with_manually_tracked_balances(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
        manually_tracked_balances: list[ManuallyTrackedBalance],
) -> None:
    """Test that using the query all balances endpoint also includes manually tracked balances

    This test allows caching of results as is default in production and makes sure
    that result is the same after queryign balances twice and cache is hit. Serves
    as a regression test for https://github.com/rotki/rotki/issues/5847
    """
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    manually_tracked_balances = [ManuallyTrackedBalance(
        identifier=-1,
        asset=A_BTC,
        label='XPUB BTC wallet',
        amount=FVal('10'),
        location=LOCATION_BLOCKCHAIN,
        tags=None,
        balance_type=BalanceType.ASSET,
    ), ManuallyTrackedBalance(
        identifier=-1,
        asset=A_BTC,
        label='BTC in hardware wallet',
        amount=FVal('20'),
        location=LOCATION_BLOCKCHAIN,
        tags=['private'],
        balance_type=BalanceType.ASSET,
    ), ManuallyTrackedBalance(
        identifier=-1,
        asset=A_ETH,
        label='ETH in a not supported exchange wallet',
        amount=FVal('10'),
        location=LOCATION_EXTERNAL,
        tags=['private'],
        balance_type=BalanceType.ASSET,
    ), ManuallyTrackedBalance(
        identifier=-1,
        asset=A_EUR,
        label='N26 account',
        amount=FVal('12500.15'),
        location=LOCATION_BANKS,
        tags=None,
        balance_type=BalanceType.ASSET,
    ), ManuallyTrackedBalance(
        identifier=-1,
        asset=A_EUR,
        label='Deutsche Bank account',
        amount=FVal('1337.1337'),
        location=LOCATION_BANKS,
        tags=None,
        balance_type=BalanceType.ASSET,
    )]
    setup = setup_balances(
        rotki=rotki,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=btc_accounts,
        manually_tracked_balances=manually_tracked_balances,
    )
    # query all balances first time and see manual balances are also there
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ),
        )
    result = assert_proper_sync_response_with_result(response)
    assert_all_balances(
        result=result,
        db=rotki.data.db,
        expected_data_in_db=True,
        setup=setup,
    )
    # query again, hit cache and check result. Test for https://github.com/rotki/rotki/issues/5847
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ),
        )
    result = assert_proper_sync_response_with_result(response)
    assert_all_balances(
        result=result,
        db=rotki.data.db,
        expected_data_in_db=True,
        setup=setup,
    )


def test_query_all_balances_errors(rotkehlchen_api_server: APIServer) -> None:
    """Test that errors are handled correctly by the all balances endpoint"""
    # invoke the endpoint with non-boolean save_data
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'allbalancesresource',
        ), json={'save_data': 14545},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # invoke the endpoint with non-boolean async_query
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'allbalancesresource',
        ), json={'async_query': 14545},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )


def test_query_all_balances_warms_price_cache(rotkehlchen_api_server: APIServer) -> None:
    """Test that query_balances starts by prefetching prices for the assets of the
    latest balance snapshot in a single batched call, excluding nft identifiers and
    assets only present in older snapshots."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT OR IGNORE INTO assets(identifier) VALUES (?)',
            [
                (A_DAI.identifier,),
                (A_ETH.identifier,),
                (A_LUSD.identifier,),
                ((nft_id := '_nft_0xdeadbeef_1'),),
            ],
        )
        write_cursor.executemany(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES (?, ?, ?, ?, ?)',
            [
                ((asset_category := BalanceType.ASSET.serialize_for_db()), 1, A_DAI.identifier, '1', '1'),  # older snapshot. Not prefetched  # noqa: E501
                (asset_category, 2, A_ETH.identifier, '1', '1'),
                (BalanceType.LIABILITY.serialize_for_db(), 2, A_LUSD.identifier, '1', '1'),  # liabilities also get prefetched  # noqa: E501
                (asset_category, 2, nft_id, '1', '1'),  # nfts are excluded
            ],
        )

    with patch.object(Inquirer, 'find_main_currency_prices', return_value={}) as price_mock:
        rotki.query_balances(requested_save_data=False)

    assert price_mock.call_count != 0
    assert set(price_mock.call_args_list[0].args[0]) == {A_ETH, A_LUSD}


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_query_all_balances_applies_exclusion_to_cached_balances(
        rotkehlchen_api_server: APIServer,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    exchange = create_test_coinbase(database=rotki.data.db, msg_aggregator=rotki.msg_aggregator)
    rotki.exchange_manager.connected_exchanges[LOCATION_COINBASE].append(exchange)
    eth = A_ETH.resolve_to_asset_with_oracles()
    cached = {eth: Balance(amount=FVal(2), value=FVal(20))}
    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
        json={'assets': [A_ETH.identifier]},
    ))
    with rotki.data.db.user_write() as cursor:
        rotki.data.db.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        cursor.execute('INSERT OR IGNORE INTO assets(identifier) VALUES (?)', (A_ETH.identifier,))
        cursor.execute(
            'INSERT INTO timed_balances(category, timestamp, currency, amount, usd_value) '
            'VALUES (?, ?, ?, ?, ?)',
            (BalanceType.ASSET.serialize_for_db(), 1, A_ETH.identifier, '2', '20'),
        )

    with (
        patch.object(exchange, 'query_balances', return_value=ExchangeQueryBalances(cached, '')),
        patch.object(Inquirer, 'find_main_currency_prices') as price_mock,
    ):
        result = rotki.query_balances(requested_save_data=True, timestamp=Timestamp(2))

    price_mock.assert_not_called()
    assert result['assets'][A_ETH]['amount'] == FVal(2)
    assert result['assets'][A_ETH]['value'] == ZERO
    assert result['location'][str(LOCATION_COINBASE)]['value'] == ZERO
    assert result['net_value'] == ZERO
    assert cached[eth].value == FVal(20)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, usd_value FROM timed_balances WHERE currency=? ORDER BY timestamp',
            (A_ETH.identifier,),
        ).fetchall() == [(1, '20'), (2, '0')]


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('ethereum_modules', [[]])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_snapshot_after_including_asset_in_valuation(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Cached balances must follow valuation changes in both directions."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    exchange = create_test_coinbase(database=rotki.data.db, msg_aggregator=rotki.msg_aggregator)
    rotki.exchange_manager.connected_exchanges[LOCATION_COINBASE].append(exchange)
    with rotki.data.db.user_write() as cursor:
        rotki.data.db.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))

    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'latestassetspriceresource'),
        json={'from_asset': 'ETH', 'to_asset': 'USD', 'price': '10'},
    ))
    url = api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource')
    with (
        patch.object(exchange, '_api_query', return_value=[
            {'balance': {'currency': 'ETH', 'amount': '2'}},
        ]) as coinbase_query,
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer, 'get_multi_balance',
            return_value={ethereum_accounts[0]: ONE},
        ) as chain_query,
        patch.object(
            rotki.chains_aggregator, 'query_eth_balances',
            side_effect=rotki.chains_aggregator.ethereum.query_evm_chain_balances,
        ),
    ):
        initial = rotki.query_balances(requested_save_data=True, timestamp=Timestamp(1))
        assert initial['net_value'] == 30
        assert_proper_response(requests.put(url, json={'assets': ['ETH']}))
        excluded = rotki.query_balances(requested_save_data=True, timestamp=Timestamp(2))
        assert excluded['assets'][A_ETH]['amount'] == 3
        assert excluded['net_value'] == ZERO
        assert (balances := exchange.query_balances().balances) is not None
        assert balances[A_ETH.resolve_to_asset_with_oracles()].value == ZERO
        assert rotki.chains_aggregator.totals.assets[A_ETH][DEFAULT_BALANCE_LABEL].value == ZERO
        assert_proper_response(requests.delete(url, json={'assets': ['ETH']}))
        restored = rotki.query_balances(requested_save_data=True, timestamp=Timestamp(3))
        assert restored['net_value'] == 30
        assert restored['location'][str(LOCATION_COINBASE)]['value'] == 20
        assert restored['location'][str(LOCATION_ETHEREUM)]['value'] == 10
        assert_proper_response(requests.delete(url, json={'assets': ['ETH']}))
        rotki.query_balances(requested_save_data=True, timestamp=Timestamp(4))
        assert coinbase_query.call_count == chain_query.call_count == 3
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT timestamp, usd_value FROM timed_balances WHERE currency=? ORDER BY timestamp',
            (A_ETH.identifier,),
        ).fetchall() == [(1, '30'), (2, '0'), (3, '30'), (4, '30')]


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_query_all_balances_saves_snapshot_when_fiat_apis_are_down(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that a balance snapshot is saved with a non-USD main currency while all the
    fiat rates sources are unreachable. The main currency to USD rate must come from the
    cached current fiat rate instead of a historical query that has no oracle able to
    answer it, which used to make the whole balance query task die."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.set_settings(write_cursor, ModifiableDBSettings(
            main_currency=A_EUR.resolve_to_asset_with_oracles(),
        ))
        write_cursor.execute(
            'INSERT INTO manually_tracked_balances(asset, label, amount, location, category) '
            'VALUES (?, ?, ?, ?, ?)',
            (
                A_EUR.identifier,
                'bank',
                '100',
                LOCATION_BANKS,
                BalanceType.ASSET.serialize_for_db(),
            ),
        )

    GlobalDBHandler.add_historical_prices([HistoricalPrice(  # cached rate older than a day
        from_asset=A_USD,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=Timestamp(ts_now() - 2 * DAY_IN_SECONDS),
        price=Price(FVal('0.8')),
    )])
    with (
        patch(
            'rotkehlchen.externalapis.xratescom._scrape_xratescom_exchange_rates',
            side_effect=RemoteError('x-rates.com is down', cause=FailureCause.NETWORK),
        ),
        patch(
            'rotkehlchen.externalapis.frankfurter._query_frankfurter_exchange_rates',
            side_effect=RemoteError('frankfurter is down', cause=FailureCause.NETWORK),
        ),
    ):
        result = rotki.query_balances(requested_save_data=True)

    assert result['net_value'] == FVal(100)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT currency, amount, usd_value FROM timed_balances',
        ).fetchall() == [(A_EUR.identifier, '100', '125')]


def test_query_all_balances_queries_sources_concurrently(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that query_balances queries all the exchanges and the chains in parallel.

    Every source blocks on a shared barrier, so a serial query can never get past the first
    source and the barrier breaks instead of the test hanging.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    for exchange_name in ('coinbase1', 'coinbase2'):
        rotki.exchange_manager.connected_exchanges[LOCATION_COINBASE].append(create_test_coinbase(
            database=rotki.data.db,
            msg_aggregator=rotki.msg_aggregator,
            name=exchange_name,
        ))

    assert len(exchanges := list(rotki.exchange_manager.iterate_exchanges())) == 2
    barrier = threading.Barrier(parties=len(exchanges) + 1, timeout=CONCURRENT_QUERY_TIMEOUT)

    def blocking_exchange_query(**kwargs: Any) -> ExchangeQueryBalances:
        barrier.wait()
        return ExchangeQueryBalances({}, '')

    def blocking_chain_query(**kwargs: Any) -> BlockchainBalancesUpdate:
        barrier.wait()
        return rotki.chains_aggregator.get_balances_update(chain=None)

    with ExitStack() as stack:
        for exchange in exchanges:
            stack.enter_context(patch.object(
                exchange,
                'query_balances',
                side_effect=blocking_exchange_query,
            ))
        stack.enter_context(patch.object(
            rotki.chains_aggregator,
            'query_balances',
            side_effect=blocking_chain_query,
        ))
        rotki.query_balances(requested_save_data=False)


def test_protocol_balances_all_chains(rotkehlchen_api_server: APIServer) -> None:
    """Test that all chains in CHAIN_TO_BALANCE_PROTOCOLS get their protocol balances queried.
    Regression test for https://github.com/rotki/rotki/pull/9173
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    for chain in SUPPORTED_EVM_CHAINS:
        rotki.chains_aggregator.accounts.add(
            blockchain=chain,
            address=string_to_evm_address('0x706A70067BE19BdadBea3600Db0626859Ff25D74'),
        )

    # patch _query_protocols_with_balance to record how many chains are queried,
    # and also patch query_evm_chain_balances since we don't need it taking time here.
    with (patch(
            'rotkehlchen.chain.evm.manager.EvmManager.query_protocols_with_balance',
        ) as mock_query_protocols_with_balance,
        patch('rotkehlchen.chain.evm.manager.EvmManager.query_evm_chain_balances'),
    ):
        rotki.chains_aggregator.query_balances()

    assert len(CHAIN_TO_BALANCE_PROTOCOLS) == mock_query_protocols_with_balance.call_count


@pytest.mark.vcr(match_on=['etherscan_matcher', 'rpc_body_matcher'])
@pytest.mark.parametrize('db_settings', [{'main_currency': A_USD}], ids=['usd'])
@pytest.mark.parametrize('arbitrum_one_manager_connect_at_start', [(WeightedNode(
    node_info=NodeName(
        name='Blast',
        endpoint='https://arbitrum-one.public.blastapi.io',
        owned=True,
        blockchain=SupportedBlockchain.ARBITRUM_ONE,
    ),
    active=True,
    weight=ONE,
),)], ids=['archive'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
def test_uniswap_v3_v4_balances(
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check that Uniswap V3 and V4 LP balances are properly detected via the erc721 token
    detection logic (using history event processing).
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    node = rotki.chains_aggregator.arbitrum_one.node_inquirer
    # The V3 position has since been emptied. Pin the contract reads to when it earned fees.
    call_contract = node.call_contract

    def call_at_snapshot(**kwargs: Any) -> Any:
        kwargs['block_identifier'] = 417_000_000
        return call_contract(**kwargs)

    monkeypatch.setattr(node, 'call_contract', call_at_snapshot)
    for tx_hash in (
        '0x0ca4942007ea1e93a7b979da6066bb9b5ac25c14ebd8a8a4002bd03c339c0606',
        '0xe2b6233758c84618e8f08c8df0782e45b3ba4a012c8d5fe0b4281fae7cbcce50',
    ):
        get_decoded_events_of_transaction(
            evm_inquirer=node,
            tx_hash=deserialize_evm_tx_hash(tx_hash),
        )

    with patch.object(  # patch the erc20 token detection
            target=rotki.chains_aggregator.arbitrum_one.tokens,
            attribute='_detect_tokens',
            return_value=({(user_address := arbitrum_one_accounts[0]): []}, set(), {}),
    ):
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'detecttokensresource',
                blockchain=SupportedBlockchain.ARBITRUM_ONE.serialize(),
            ),
            json={'async_query': False, 'addresses': arbitrum_one_accounts},
        )

    result = assert_proper_sync_response_with_result(response)
    assert result[user_address]['tokens'] == [
        (v3_nft := 'eip155:42161/erc721:0xC36442b4a4522E871399CD717aBDD847Ab11FE88/4818837'),
        (v4_nft := 'eip155:42161/erc721:0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869/61912'),
    ]

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        json={'blockchain': SupportedBlockchain.ARBITRUM_ONE.serialize()},
    )
    result = assert_proper_sync_response_with_result(response)
    asset_balances = result['per_account']['arbitrum_one'][user_address]['assets']
    assert asset_balances[v3_nft]['uniswap-v3']['amount'] == '1'
    # At the recorded prices, $14.52 of liquidity plus $1.08 in fees, rounded to cents.
    assert FVal(asset_balances[v3_nft]['uniswap-v3']['value']).is_close('15.60', max_diff='0.005')
    assert asset_balances[v4_nft]['uniswap-v4']['amount'] == '1'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
def test_historical_positions_decoded_after_snapshot_are_detected(
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        rotkehlchen_api_server: APIServer,
) -> None:
    """Regression test for https://github.com/rotki/rotki/issues/13226

    Positions minted before the latest balance snapshot but decoded after it must show up
    in the first fresh balance query without an explicit token re-detection.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.user_write() as write_cursor:  # snapshot newer than both mints
        rotki.data.db.add_multiple_location_data(
            write_cursor=write_cursor,
            location_data=[LocationData(
                time=ts_now(),
                location=LOCATION_TOTAL,
                usd_value='1',
            )],
        )

    for tx_hash in (
        '0x0ca4942007ea1e93a7b979da6066bb9b5ac25c14ebd8a8a4002bd03c339c0606',
        '0xe2b6233758c84618e8f08c8df0782e45b3ba4a012c8d5fe0b4281fae7cbcce50',
    ):
        get_decoded_events_of_transaction(
            evm_inquirer=rotki.chains_aggregator.arbitrum_one.node_inquirer,
            tx_hash=deserialize_evm_tx_hash(tx_hash),
        )

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        json={'blockchain': SupportedBlockchain.ARBITRUM_ONE.serialize()},
    )
    result = assert_proper_sync_response_with_result(response)
    asset_balances = result['per_account']['arbitrum_one'][arbitrum_one_accounts[0]]['assets']
    assert asset_balances['eip155:42161/erc721:0xC36442b4a4522E871399CD717aBDD847Ab11FE88/4818837']['uniswap-v3']['amount'] == '1'  # noqa: E501
    assert asset_balances['eip155:42161/erc721:0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869/61912']['uniswap-v4']['amount'] == '1'  # noqa: E501


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE,)])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_balance_snapshot_error_message(
        rotkehlchen_api_server_with_exchanges: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """
    Test that an error in the general balance snapshot is caught and a websocket message is sent
    """
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    binance = try_get_first_exchange(rotki.exchange_manager, LOCATION_BINANCE, Binance)

    def mock_binance_method() -> None:
        raise RemoteError('Made a booboo', cause=FailureCause.NETWORK)

    binance_patch = patch.object(binance, 'first_connection', side_effect=mock_binance_method)
    with binance_patch:
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ),
        )

    result = assert_proper_sync_response_with_result(response)
    assert result == {'assets': {}, 'liabilities': {}, 'location': {}, 'net_value': '0'}
    websocket_connection.wait_until_messages_num(num=2, timeout=10)
    assert websocket_connection.messages_num() == 2
    msg = websocket_connection.pop_message()
    assert msg == {
        'type': 'user_message',
        'data': {
            'value': 'binance account API request failed. Could not reach binance due to Made a booboo',  # noqa: E501
            'verbosity': 'error',
            'key': 'network',
            'subject': 'binance',
            'fields': {'record': 'balance', 'error': 'Made a booboo'},
            'group': ['error', 'network', 'binance', 'balance'],
        },
    }
    assert websocket_connection.messages_num() == 1
    msg = websocket_connection.pop_message()
    assert msg == {
        'type': 'balance_snapshot_error',
        'data': {
            'location': 'binance',
            'error': 'binance account API request failed. Could not reach binance due to Made a booboo',  # noqa: E501
        },
    }
    assert websocket_connection.messages_num() == 0


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('separate_blockchain_calls', [True, False])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_multiple_balance_queries_not_concurrent(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
        separate_blockchain_calls: bool,
) -> None:
    """Test multiple different balance query requests happening concurrently

    This tests that if multiple balance query requests happen concurrently we
    do not end up doing them multiple times, but reuse the results thanks to cache.

    Try running both all blockchain balances in one call and each blockchain call separately.
    """
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    setup = setup_balances(rotki, ethereum_accounts, btc_accounts)

    multieth_balance_patch = patch.object(
        rotki.chains_aggregator.ethereum.node_inquirer,
        'get_multi_balance',
        wraps=rotki.chains_aggregator.ethereum.node_inquirer.get_multi_balance,
    )
    btc_balances_patch = patch(
        'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager.query_balances',
        wraps=rotki.chains_aggregator.bitcoin.query_balances,
    )
    binance = try_get_first_exchange(rotki.exchange_manager, LOCATION_BINANCE, Binance)
    assert binance is not None
    binance_querydict_patch = patch.object(binance, 'api_query_dict', wraps=binance.api_query_dict)

    # Test all balances request by requesting to not save the data
    with ExitStack() as stack:
        setup.enter_all_patches(stack)
        eth = stack.enter_context(multieth_balance_patch)
        btc = stack.enter_context(btc_balances_patch)
        bn = stack.enter_context(binance_querydict_patch)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ), json={'async_query': True},
        )
        task_id_all = assert_ok_async_response(response)
        response = requests.get(api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'named_exchanges_balances_resource',
            location='binance',
        ), json={'async_query': True})
        task_id_one_exchange = assert_ok_async_response(response)
        if separate_blockchain_calls:
            response = requests.post(api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'blockchainbalancesresource',
            ), json={'async_query': True, 'blockchain': 'ETH'})
            task_id_blockchain_eth = assert_ok_async_response(response)
            response = requests.post(api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'blockchainbalancesresource',
            ), json={'async_query': True, 'blockchain': 'BTC'})
            task_id_blockchain_btc = assert_ok_async_response(response)
        else:
            response = requests.post(api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'blockchainbalancesresource',
            ), json={'async_query': True})
            task_id_blockchain = assert_ok_async_response(response)

        outcome_all = wait_for_async_task_with_result(
            rotkehlchen_api_server_with_exchanges,
            task_id_all,
            timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
        )
        outcome_one_exchange = wait_for_async_task(
            rotkehlchen_api_server_with_exchanges,
            task_id_one_exchange,
            timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
        )
        if separate_blockchain_calls:
            outcome_eth = wait_for_async_task_with_result(
                rotkehlchen_api_server_with_exchanges,
                task_id_blockchain_eth,
                timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
            )
            outcome_btc = wait_for_async_task_with_result(
                rotkehlchen_api_server_with_exchanges,
                task_id_blockchain_btc,
                timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
            )
        else:
            outcome_blockchain = wait_for_async_task_with_result(
                rotkehlchen_api_server_with_exchanges,
                task_id_blockchain,
                timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
            )
        # either refresh may win the query lock first: the explicit refresh always
        # queries, while the all-balances one may then be served from the fresh cache
        assert (refresh_eth_calls := eth.call_count) in (1, 2), 'eth balance query should happen at most once per refresh call'  # noqa: E501
        assert (refresh_btc_calls := btc.call_count) in (1, 2), 'btc balance query should happen at most once per refresh call'  # noqa: E501
        assert_proper_sync_response_with_result(requests.get(api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'named_blockchain_balances_resource',
            blockchain=SupportedBlockchain.ETHEREUM.serialize(),
        )))
        assert_proper_sync_response_with_result(requests.get(api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'named_blockchain_balances_resource',
            blockchain=SupportedBlockchain.BITCOIN.serialize(),
        )))
        assert eth.call_count == refresh_eth_calls, 'eth balance query should not increase on cached GET'  # noqa: E501
        assert btc.call_count == refresh_btc_calls, 'btc balance query should not increase on cached GET'  # noqa: E501
        assert bn.call_count == 2, 'binance balance query should do 2 calls'

    assert_all_balances(
        result=outcome_all,
        db=rotki.data.db,
        expected_data_in_db=True,
        setup=setup,
    )
    assert_binance_balances_result(outcome_one_exchange['result']['totals']['binance'])
    if not separate_blockchain_calls:
        outcome_eth = outcome_blockchain
        outcome_btc = outcome_blockchain

    assert_eth_balances_result(
        rotki=rotki,
        result=outcome_eth,
        eth_accounts=ethereum_accounts,
        eth_balances=setup.eth_balances,
        token_balances=setup.token_balances,
        also_btc=not separate_blockchain_calls,
        expect_non_zero_values=False,
    )
    assert_btc_balances_result(
        result=outcome_btc,
        btc_accounts=btc_accounts,
        btc_balances=setup.btc_balances,
        also_eth=not separate_blockchain_calls,
        expect_non_zero_values=False,
    )


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_blockchain_balances_only_cache_does_not_query_chain(
        rotkehlchen_api_server: APIServer,
) -> None:
    """A cache-only GET returns an empty result without falling back to the chain."""
    chains_aggregator = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator
    with patch.object(chains_aggregator, 'query_balances') as query_mock:
        result = assert_proper_sync_response_with_result(requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'named_blockchain_balances_resource',
                blockchain=SupportedBlockchain.ETHEREUM.serialize(),
            ),
            params={'only_cache': True},
        ))

    query_mock.assert_not_called()
    assert result == {
        'per_account': {},
        'totals': {'assets': {}, 'liabilities': {}},
    }


@pytest.mark.parametrize('number_of_eth_accounts', [2])
def test_blockchain_balances_cache_skips_disabled_entries(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Cached balance responses omit fully disabled chains and disabled addresses."""
    active_address, disabled_address = ethereum_accounts
    optimism_address = string_to_evm_address('0x586AD5760a2fe5847c58deEc2933e11B5f595dBF')
    active_balance = BalanceSheet()
    active_balance.assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE)
    disabled_balance = BalanceSheet()
    disabled_balance.assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=FVal(2))
    optimism_balance = BalanceSheet()
    optimism_balance.assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=FVal(3))
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        db.set_blockchain_balances_cache(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            balances={
                active_address: active_balance,
                disabled_address: disabled_balance,
            },
        )
        db.set_blockchain_balances_cache(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.OPTIMISM,
            balances={optimism_address: optimism_balance},
        )

    CachedSettings().update_entry(
        'disabled_chain_queries',
        {
            SupportedBlockchain.ETHEREUM: frozenset({disabled_address}),
            SupportedBlockchain.OPTIMISM: frozenset(),
        },
    )
    try:
        result = assert_proper_sync_response_with_result(requests.get(
            api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
            params={'only_cache': True},
        ))

        assert set(result['per_account']) == {SupportedBlockchain.ETHEREUM.serialize()}
        assert set(result['per_account']['eth']) == {active_address}
        assert result['per_account']['eth'][active_address]['assets'][A_ETH.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '1'  # noqa: E501
        assert result['totals']['assets'][A_ETH.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '1'

        with db.conn.read_ctx() as cursor:
            cached_balances = db.get_blockchain_balances_cache(cursor=cursor)
        assert set(cached_balances.eth) == {active_address, disabled_address}
        assert set(cached_balances.optimism) == {optimism_address}
    finally:
        CachedSettings().update_entry('disabled_chain_queries', {})


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('disable_during_detection', [False, True])
def test_token_detection_finishing_after_chain_disabled(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        disable_during_detection: bool,
) -> None:
    """Token detection completing after its chain got disabled must not recreate the cache.

    Otherwise the detected balances outlive the timestamp the settings cleanup deleted, and
    once the chain is enabled again a cache-only read reports them with a zero value.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    tokens = rotki.chains_aggregator.get_chain_manager(SupportedBlockchain.ETHEREUM).tokens
    dai_balance = BalanceSheet()
    dai_balance.assets[A_DAI][DEFAULT_BALANCE_LABEL] = Balance(amount=FVal(5))
    with database.user_write() as write_cursor:
        database.set_blockchain_balances_cache(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            balances={(address := ethereum_accounts[0]): dai_balance},
        )
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
            value=Timestamp(1),
            blockchain=SupportedBlockchain.ETHEREUM.serialize(),
        )

    started, release = threading.Event(), threading.Event()

    def detect_tokens(*args: Any, **kwargs: Any) -> tuple[
            dict[ChecksumEvmAddress, list[Asset]],
            set[ChecksumEvmAddress],
            DetectedTokenBalancesType,
    ]:
        started.set()
        assert release.wait(10)
        return {address: [A_DAI]}, set(), {address: {A_DAI: FVal(5)}}

    try:
        with (
            patch.object(GlobalDBHandler, 'get_token_detection_data', return_value=([], [])),
            patch.object(tokens, '_detect_tokens', side_effect=detect_tokens),
            patch.object(tokens, 'maybe_detect_proxies_tokens', return_value=None),
        ):
            detection_task = spawn(tokens._query_new_tokens, addresses=[address])
            try:
                assert started.wait(10)
                assert_proper_response(requests.put(
                    api_url_for(rotkehlchen_api_server, 'settingsresource'),
                    json={'settings': {'disabled_chain_queries': (
                        {SupportedBlockchain.ETHEREUM.serialize(): []}
                        if disable_during_detection else {}
                    )}},
                ))
            finally:
                release.set()
                detection_task.join(10)

            assert detection_task.dead
            result_of(detection_task)

        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM blockchain_balances_cache WHERE blockchain=?',
                (SupportedBlockchain.ETHEREUM.serialize(),),
            ).fetchone()[0] == (0 if disable_during_detection else 1)
            assert database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
                blockchain=SupportedBlockchain.ETHEREUM.serialize(),
            ) == (None if disable_during_detection else Timestamp(1))

        assert_proper_response(requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'disabled_chain_queries': {}}},
        ))
        with patch.object(
            rotki.chains_aggregator,
            'get_price_for_cached_balances',
            return_value=Price(FVal(2)),
        ):
            result = assert_proper_sync_response_with_result(requests.get(
                api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
                params={'only_cache': True},
            ))

        if disable_during_detection:
            assert SupportedBlockchain.ETHEREUM.serialize() not in result['per_account']
        else:
            assert result['per_account']['eth'][address]['assets'][A_DAI.identifier][DEFAULT_BALANCE_LABEL] == {  # noqa: E501
                'amount': '5',
                'value': '10',
            }
    finally:
        CachedSettings().update_entry('disabled_chain_queries', {})


@pytest.mark.parametrize('number_of_eth_accounts', [1])
@pytest.mark.parametrize('disabled_validator_indices', [None, [], [0], [0, 1], [2]], ids=[
    'enabled', 'whole-chain', 'one-validator', 'all-validators', 'untracked-validator',
])
def test_disabled_beacon_chain_does_not_trigger_balance_refresh(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        disabled_validator_indices: list[int] | None,
) -> None:
    """A missing beacon timestamp requires a refresh only while validators remain enabled."""
    chains_aggregator = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator
    database = chains_aggregator.database
    pubkeys = [f'0x{index:096x}' for index in range(3)]
    eth_balance = BalanceSheet()
    eth_balance.assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE)
    with database.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO eth2_validators(public_key, validator_type, ownership_proportion) '
            'VALUES(?, 0, ?)',
            [(pubkey, '1') for pubkey in pubkeys[:2]],
        )
        database.set_blockchain_balances_cache(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            balances={ethereum_accounts[0]: eth_balance},
        )
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
            value=Timestamp(1),
            blockchain=SupportedBlockchain.ETHEREUM.serialize(),
        )

    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'disabled_chain_queries': (
            {} if disabled_validator_indices is None else {
                SupportedBlockchain.ETHEREUM_BEACONCHAIN.serialize(): [
                    pubkeys[index] for index in disabled_validator_indices
                ],
            }
        )}},
    ))
    with (
        patch.object(chains_aggregator, 'get_price_for_cached_balances', return_value=Price(ONE)),
        patch.object(
            chains_aggregator,
            'query_balances',
            return_value=chains_aggregator.get_balances_update(
                chain=None,
                from_cache=True,
                only_cache=True,
            ),
        ) as query_mock,
    ):
        for _ in range(2):
            result = assert_proper_sync_response_with_result(requests.get(
                api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
            ))
            assert result['per_account']['eth'][ethereum_accounts[0]]['assets'][A_ETH.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '1'  # noqa: E501
            assert result['last_refresh_ts'] == {SupportedBlockchain.ETHEREUM.serialize(): 1}

    assert query_mock.call_count == (
        0 if disabled_validator_indices in ([], [0, 1]) else 2
    )


@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_balances_caching_mixup(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that querying the balances in a specific order does not mix up the caches.

    This tests for the problem seen where the bitcoin balances being empty and
    queried first returned an empty result for the ethereum balances.
    Note: It is hard to VCR because https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=70913478
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    setup = setup_balances(
        rotki,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=None,
        eth_balances=['1000000000000000000'],
        token_balances={A_RDN.resolve_to_evm_token(): ['2000000000000000000']},
        original_queries=['zerion'],
    )

    # Test all balances request by requesting to not save the data
    with ExitStack() as stack:
        setup.enter_blockchain_patches(stack)
        response_btc = requests.post(api_url_for(
            rotkehlchen_api_server,
            'named_blockchain_balances_resource',
            blockchain=SupportedBlockchain.BITCOIN.serialize(),
        ), json={'async_query': True})
        eth_chain_key = SupportedBlockchain.ETHEREUM.serialize()
        response_eth = requests.post(api_url_for(
            rotkehlchen_api_server,
            'named_blockchain_balances_resource',
            blockchain=eth_chain_key,
        ), json={'async_query': True})
        task_id_btc = assert_ok_async_response(response_btc)
        task_id_eth = assert_ok_async_response(response_eth)
        result_btc = wait_for_async_task_with_result(
            rotkehlchen_api_server,
            task_id_btc,
        )
        result_eth = wait_for_async_task_with_result(
            server=rotkehlchen_api_server,
            task_id=task_id_eth,
            timeout=ASYNC_TASK_WAIT_TIMEOUT * 2,
        )
        assert result_eth['per_account'][eth_chain_key][ethereum_accounts[0]]['assets'][A_ETH.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '1'  # noqa: E501
        assert result_eth['per_account'][eth_chain_key][ethereum_accounts[0]]['assets'][A_RDN.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '2'  # noqa: E501
        assert result_eth['totals']['assets'][A_ETH.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '1'  # noqa: E501
        assert result_eth['totals']['assets'][A_RDN.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '2'  # noqa: E501
        assert result_eth['per_account'][eth_chain_key][ethereum_accounts[0]]['assets'][A_RDN.identifier][DEFAULT_BALANCE_LABEL]['amount'] == '2'  # noqa: E501
        assert result_btc['per_account'] == {}
        assert result_btc['totals']['assets'] == {}
        assert result_btc['totals']['liabilities'] == {}


@pytest.mark.vcr(match_on=['uri', 'method', 'raw_body'], allow_playback_repeats=True)
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('kusama_manager_connect_at_start', [[KUSAMA_TEST_NODES[0]]])
@pytest.mark.parametrize('ksm_accounts', [[SUBSTRATE_ACC1_KSM_ADDR, 'Hyn23aznM9sRZEkMXDQXePi81iYTZLQRveLU5JNA5oxkuyD']])  # noqa: E501
def test_query_ksm_balances(rotkehlchen_api_server: APIServer, ksm_accounts: list[str]) -> None:
    """Test query the KSM balances when multiple accounts are set up works as
    expected.
    """
    ksm_chain_key = SupportedBlockchain.KUSAMA.serialize()
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'named_blockchain_balances_resource',
            blockchain=ksm_chain_key,
        ),
        json={'async_query': True},
    )
    task_id = assert_ok_async_response(response)
    result = wait_for_async_task_with_result(rotkehlchen_api_server, task_id)

    # Check per account
    account_1_balances = result['per_account'][ksm_chain_key][ksm_accounts[0]]
    assert 'liabilities' in account_1_balances
    asset_ksm = account_1_balances['assets'][A_KSM.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(asset_ksm['amount']) >= ZERO
    assert FVal(asset_ksm['value']) >= ZERO

    account_2_balances = result['per_account'][ksm_chain_key][ksm_accounts[1]]
    assert 'liabilities' in account_2_balances
    asset_ksm = account_2_balances['assets'][A_KSM.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(asset_ksm['amount']) >= ZERO
    assert FVal(asset_ksm['value']) >= ZERO

    # Check totals
    assert 'liabilities' in result['totals']
    total_ksm = result['totals']['assets'][A_KSM.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(total_ksm['amount']) >= ZERO
    assert FVal(total_ksm['value']) >= ZERO


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('avax_accounts', [[AVALANCHE_ACC1_AVAX_ADDR, AVALANCHE_ACC2_AVAX_ADDR]])
def test_query_avax_balances(rotkehlchen_api_server: APIServer) -> None:
    """Test query the AVAX balances when multiple accounts are set up works as
    expected.
    """
    async_query = random.choice([False, True])
    setup = setup_balances(
        rotki=rotkehlchen_api_server.rest_api.rotkehlchen,
        ethereum_accounts=None,
        btc_accounts=None,
        eth_balances=None,
        token_balances=None,
        btc_balances=None,
    )
    avax_chain_key = SupportedBlockchain.AVALANCHE.serialize()
    with ExitStack() as stack:
        setup.enter_blockchain_patches(stack)
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'named_blockchain_balances_resource',
                blockchain=avax_chain_key,
            ),
            json={'async_query': async_query},
        )
        if async_query:
            task_id = assert_ok_async_response(response)
            result = wait_for_async_task_with_result(rotkehlchen_api_server, task_id)
        else:
            result = assert_proper_sync_response_with_result(response)

    # Check per account
    account_1_balances = result['per_account'][avax_chain_key][AVALANCHE_ACC1_AVAX_ADDR]
    assert 'liabilities' in account_1_balances
    asset_avax = account_1_balances['assets'][A_AVAX.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(asset_avax['amount']) >= ZERO
    assert FVal(asset_avax['value']) >= ZERO

    account_2_balances = result['per_account'][avax_chain_key][AVALANCHE_ACC2_AVAX_ADDR]
    assert 'liabilities' in account_2_balances
    asset_avax = account_2_balances['assets'][A_AVAX.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(asset_avax['amount']) >= ZERO
    assert FVal(asset_avax['value']) >= ZERO

    # Check totals
    assert 'liabilities' in result['totals']
    total_avax = result['totals']['assets'][A_AVAX.identifier][DEFAULT_BALANCE_LABEL]
    assert FVal(total_avax['amount']) >= ZERO
    assert FVal(total_avax['value']) >= ZERO


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.freeze_time('2025-06-23 08:00:00 GMT')
@pytest.mark.parametrize('ethereum_accounts', [['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12']])
def test_ethereum_tokens_detection(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    account = ethereum_accounts[0]

    def query_detect_eth_tokens() -> dict[str, Any]:
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'detecttokensresource',
                blockchain=SupportedBlockchain.ETHEREUM.serialize(),
            ), json={
                'async_query': False,
                'only_cache': True,
                'addresses': ethereum_accounts,
            },
        )
        return assert_proper_sync_response_with_result(response)

    empty_tokens_result = {
        account: {
            'tokens': None,
            'last_update_timestamp': None,
        },
    }
    assert query_detect_eth_tokens() == empty_tokens_result

    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    cur_time = ts_now()
    with db.user_write() as write_cursor:
        db.save_tokens_for_address(
            write_cursor=write_cursor,
            address=account,
            blockchain=SupportedBlockchain.ETHEREUM,
            tokens=[A_RDN, A_DAI],
        )
    result = query_detect_eth_tokens()
    assert set(result[account]['tokens']) == {A_DAI.identifier, A_RDN.identifier}
    assert result[account]['last_update_timestamp'] >= cur_time


@pytest.mark.parametrize('number_of_eth_accounts', [2])
def test_ethereum_tokens_detection_skips_disabled_addresses(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Implicit token detection queries only addresses enabled by the user setting."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    disabled_address = ethereum_accounts[0]
    active_address = ethereum_accounts[1]
    CachedSettings().update_entry(
        'disabled_chain_queries',
        {SupportedBlockchain.ETHEREUM: frozenset({disabled_address})},
    )
    try:
        with patch.object(
            rotki.chains_aggregator.ethereum.tokens,
            'detect_tokens',
            return_value={},
        ) as detect_tokens:
            response = requests.post(
                api_url_for(
                    rotkehlchen_api_server,
                    'detecttokensresource',
                    blockchain=SupportedBlockchain.ETHEREUM.serialize(),
                ),
                json={'async_query': False},
            )

        assert_proper_sync_response_with_result(response)
        detect_tokens.assert_called_once()
        assert detect_tokens.call_args.kwargs['addresses'] == (active_address,)
    finally:
        CachedSettings().update_entry('disabled_chain_queries', {})


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('ignore_mocked_prices_for', [['ETH', 'eip155:1/erc20:0x255Aa6DF07540Cb5d3d297f0D0D4D84cb52bc8e6']])  # noqa: E501
@pytest.mark.parametrize('default_mock_price_value', [FVal(1.5)])
def test_balances_behaviour_with_manual_current_prices(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Checks that manual current price is used in balances querying endpoints"""
    setup = setup_balances(
        rotki=rotkehlchen_api_server.rest_api.rotkehlchen,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=None,
        eth_balances=[str(int(1e18)), str(2 * int(1e18))],
        token_balances={A_RDN.resolve_to_evm_token(): [str(int(1e18)), str(int(4e18))]},
        manual_current_prices=[(A_ETH, A_BTC, Price(FVal(10))), (A_RDN, A_ETH, Price(FVal(2)))],
    )
    with ExitStack() as stack:
        setup.enter_ethereum_patches(stack)
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'allbalancesresource',
            ),
        )
        result = assert_proper_sync_response_with_result(response)
        # (3 ETH) * (10 BTC per ETH) * (1,5 USD per BTC) = 45 USD of ETH
        eth_result = result['assets'][A_ETH.identifier]
        assert eth_result['amount'] == '3'
        assert eth_result['value'] == '45'
        # (5 RDN) * (2 ETH per RDN) * (10 BTC per RDN) * (1,5 USD per BTC) = 150 USD of RDN
        rdn_result = result['assets']['eip155:1/erc20:0x255Aa6DF07540Cb5d3d297f0D0D4D84cb52bc8e6']
        assert rdn_result['amount'] == '5'


@pytest.mark.parametrize('ethereum_modules', [['makerdao_vaults']])
@pytest.mark.parametrize('ethereum_accounts', [['0x7e574e063903b1D6DFf54A9C8B1260e6E068d35e']])
def test_blockchain_balances_refresh(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Checks that blockchain balances are refreshed properly when the endpoint is called"""
    chains_aggregator = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator
    makerdao_vault = [MakerdaoVault(
        identifier=0,
        collateral_type='ctype',
        owner=ethereum_accounts[0],
        collateral_asset=A_USDT.resolve_to_crypto_asset(),
        collateral=Balance(amount=FVal(3), value=FVal(54)),
        debt=Balance(amount=ZERO),
        collateralization_ratio=None,
        liquidation_ratio=ZERO,
        liquidation_price=None,
        urn=ethereum_accounts[0],
        stability_fee=ZERO,
    )]
    vaults_patch = patch('rotkehlchen.chain.ethereum.modules.makerdao.vaults.MakerdaoVaults.get_vaults', side_effect=lambda: makerdao_vault)  # noqa: E501

    a_usdc = A_USDC.resolve_to_evm_token()
    a_dai = A_DAI.resolve_to_evm_token()
    account_balance = {ethereum_accounts[0]: BalanceSheet(
        assets=defaultdict(lambda: defaultdict(Balance), {
            a_usdc: defaultdict(Balance, {DEFAULT_BALANCE_LABEL: Balance(amount=ONE, value=FVal(24))}),  # noqa: E501
            a_dai: defaultdict(Balance, {DEFAULT_BALANCE_LABEL: Balance(amount=FVal(2), value=FVal(42))}),  # noqa: E501
        }),
    )}
    account_balance_patch = patch.object(chains_aggregator.balances, 'eth', account_balance)

    def mock_query_tokens(addresses: list[ChecksumEvmAddress]) -> tuple[dict, dict]:
        mock_balances = {ethereum_accounts[0]: {a_usdc: FVal(23), a_dai: FVal(3)}}
        mock_prices = {a_usdc: Price(FVal(10)), a_dai: Price(FVal(11))}
        return (mock_balances, mock_prices) if len(addresses) != 0 else ({}, {})

    query_tokens_patch = patch('rotkehlchen.chain.evm.tokens.EvmTokens.query_tokens_for_addresses', side_effect=mock_query_tokens)  # noqa: E501
    price_inquirer_patch = patch('rotkehlchen.inquirer.Inquirer.find_price', side_effect=lambda *args, **kwargs: Price(ZERO))  # noqa: E501
    proxies_inquirer_patch = patch('rotkehlchen.chain.evm.proxies_inquirer.EvmProxiesInquirer.get_accounts_having_proxy', side_effect=dict)  # noqa: E501
    multieth_balance_patch = patch.object(chains_aggregator.ethereum.node_inquirer, 'get_multi_balance', lambda accounts: {ethereum_accounts[0]: ZERO})  # noqa: E501
    protocols_patch = patch('rotkehlchen.chain.aggregator.CHAIN_TO_BALANCE_PROTOCOLS', side_effect={ChainID.ETHEREUM: ()})  # noqa: E501

    with account_balance_patch, query_tokens_patch, price_inquirer_patch, vaults_patch, multieth_balance_patch, protocols_patch, proxies_inquirer_patch:  # noqa: E501

        def query_blockchain_balance(num: int) -> Any:
            """Refreshes blockchain balances `num` number of times"""
            result = None
            for _ in range(num):
                response = requests.post(api_url_for(
                    rotkehlchen_api_server,
                    'blockchainbalancesresource',
                ), json={'async_query': False, 'blockchain': 'ETH'})
                result = assert_proper_sync_response_with_result(response)
            assert result is not None
            return result

        one_time_query_result = query_blockchain_balance(1)
        assert one_time_query_result['per_account']['eth'][ethereum_accounts[0]]['assets'] == {
            A_USDC.identifier: {DEFAULT_BALANCE_LABEL: {'amount': '23', 'value': '230'}},
            A_DAI.identifier: {DEFAULT_BALANCE_LABEL: {'amount': '3', 'value': '33'}},
            A_USDT.identifier: {'makerdao vault': {'amount': '3', 'value': '54'}},
        }

        repeated_query_result = query_blockchain_balance(4)
        assert 'last_refresh_ts' in one_time_query_result
        assert 'last_refresh_ts' in repeated_query_result
        one_time_query_result.pop('last_refresh_ts', None)
        repeated_query_result.pop('last_refresh_ts', None)
        assert one_time_query_result == repeated_query_result


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('btc_accounts', [[UNIT_BTC_ADDRESS1, UNIT_BTC_ADDRESS2]])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_balances_with_threshold(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that balance filtering by USD value threshold works for all balance types"""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen

    manually_tracked_balances = [
        ManuallyTrackedBalance(
            identifier=-1,
            asset=A_EUR,
            label='Small EUR',
            amount=ONE,
            location=LOCATION_BANKS,
            tags=None,
            balance_type=BalanceType.ASSET,
        ),
        ManuallyTrackedBalance(
            identifier=-2,
            asset=A_USD,
            label='USD',
            amount=FVal('10'),
            location=LOCATION_BANKS,
            tags=None,
            balance_type=BalanceType.ASSET,
        ),
        ManuallyTrackedBalance(
            identifier=-3,
            asset=A_BTC,
            label='Large BTC',
            amount=ONE,
            location=LOCATION_EXTERNAL,
            tags=None,
            balance_type=BalanceType.ASSET,
        ),
    ]

    setup = setup_balances(
        rotki=rotki,
        ethereum_accounts=ethereum_accounts,
        btc_accounts=btc_accounts,
        manually_tracked_balances=manually_tracked_balances,
        eth_balances=['100000000000000000', '200000000000000000'],  # 0.1 and 0.2 ETH
        token_balances={
            A_DAI.resolve_to_evm_token(): ['5000000000000000000', '0'],  # 5 DAI and 0 DAI
            A_USDC.resolve_to_evm_token(): ['1000000', '2000000'],  # 1 USDC and 2 USDC
        },
        liabilities={
            A_DAI.resolve_to_evm_token(): ['15000000000000000000', '10'],
        },
        btc_balances=['1000000000000', '1'],
    )

    threshold = FVal(10)  # Set threshold to 10 USD
    with ExitStack() as stack:
        setup.enter_all_patches(stack)

        results = []
        for endpoint in (
            'blockchainbalancesresource',
            'exchangebalancesresource',
            'manuallytrackedbalancesresource',
        ):
            response = requests.get(
                api_url_for(
                    rotkehlchen_api_server_with_exchanges,
                    endpoint,
                ),
               params={'value_threshold': threshold.to_int(exact=True)},
            )
            results.append(assert_proper_sync_response_with_result(response))

        blockchain_result, exchange_result, manual_result = results

        # Assert blockchain balances
        for chain, chain_balances in blockchain_result['per_account'].items():
            for address, balances in chain_balances.items():
                if chain == 'btc':
                    for balance in balances.values():
                        assert FVal(balance['value']) > threshold
                else:
                    assets = balances['assets']
                    for balance in assets.values():
                        assert FVal(balance['value']) > threshold

                    if address == ethereum_accounts[0]:
                        assert balances['liabilies'] == {A_DAI: FVal(15)}
                    else:
                        assert balances['liabilies'] == {}  # value gets filtered

        # Assert exchange balances
        assert len(exchange_result['totals']) != 0
        for location_balances in exchange_result['totals'].values():
            assert len(location_balances) != 0
            for balance in location_balances.values():
                assert FVal(balance['value']) > threshold

        # Assert manual balances
        assert len(manual_result['balances']) != 0
        for balance in manual_result['balances']:
            assert FVal(balance['value']) > threshold


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x136f6A2b398eaeED4a33a58B26E52FA7056FD4e7']])
@pytest.mark.parametrize('ethereum_modules', [['liquity']])
def test_query_liquity_balances(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test querying Liquity balances works correctly.
    Regression test to ensure Liquity liabilities are shown in dashboard balances.
    """
    with make_liquity_proxy_patch(
        user_address=ethereum_accounts[0],
        proxy_address=string_to_evm_address('0x7F7A44b2cA9db79D4b295687A596ee88961007e9'),
    ):
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'named_blockchain_balances_resource',
                blockchain=(eth_chain_key := SupportedBlockchain.ETHEREUM.serialize()),
            ),
            json={'async_query': True},
        )
        task_id = assert_ok_async_response(response)
        # wait under the patch: the async task thread needs it while running
        result = wait_for_async_task_with_result(rotkehlchen_api_server, task_id)

    account_balances = result['per_account'][eth_chain_key][ethereum_accounts[0]]
    assert account_balances['assets'] == {A_ETH: {
        DEFAULT_BALANCE_LABEL: {'amount': '0.068955497233628915', 'value': '0.1034332458504433725'},  # noqa: E501
        CPT_LIQUITY: {'amount': '4.08915844880891399', 'value': '6.133737673213370985'},
    }}
    assert account_balances['liabilities'] == {A_LUSD: {CPT_LIQUITY: {'amount': '2188.673572189031978055', 'value': '3283.0103582835479670825'}}}  # noqa: E501


@pytest.mark.freeze_time('2026-01-01 00:00:00 GMT')
@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_balance_snapshot_saves_manual_prices_as_historical(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that saving balance snapshots saves manual prices as historical data."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # add a manual current price for ETH to EUR
    GlobalDBHandler.add_manual_latest_price(
        from_asset=A_ETH,
        to_asset=A_EUR,
        price=Price(ONE),
    )

    # Get initial count of historical prices for ETH -> EUR
    with GlobalDBHandler().conn.read_ctx() as cursor:
        initial_prices = cursor.execute(
            'SELECT from_asset, to_asset, source_type, timestamp, price FROM price_history '
            'WHERE from_asset=? AND to_asset=?',
            (A_ETH.identifier, A_EUR.identifier),
        ).fetchall()
        assert len(initial_prices) == 1

    # Setup balances with some ETH
    setup = setup_balances(
        rotki=rotki,
        btc_accounts=None,
        ethereum_accounts=ethereum_accounts,
    )
    with ExitStack() as stack:
        setup.enter_blockchain_patches(stack)

        # Query balances which should trigger the price saving
        result = assert_proper_sync_response_with_result(requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'allbalancesresource',
            ),
            json={'save_data': True},  # Ensure data is saved
        ))
        assert A_ETH in result['assets']

        # Check that a new historical price was saved
        with GlobalDBHandler().conn.read_ctx() as cursor:
            new_prices = cursor.execute(
                'SELECT from_asset, to_asset, source_type, timestamp, price FROM price_history '
                'WHERE from_asset=? AND to_asset=?',
                (A_ETH.identifier, A_EUR.identifier),
            ).fetchall()

        # Should have one more price than before
        assert len(new_prices) == len(initial_prices) + 1
        # Find the newly added historical manual price. SQL row order is not guaranteed and
        # may change when price_history indexes change.
        historical_manual_prices = [
            entry for entry in new_prices
            if entry[2] == HistoricalPriceOracle.MANUAL.serialize_for_db()
        ]
        assert len(historical_manual_prices) == 1
        from_asset, to_asset, source_type, _, price_str = historical_manual_prices[0]
        assert from_asset == A_ETH.identifier
        assert to_asset == A_EUR.identifier
        assert source_type == HistoricalPriceOracle.MANUAL.serialize_for_db()
        assert FVal(price_str) == ONE


@pytest.mark.vcr(match_on=['solana_rpc_matcher'])
@pytest.mark.freeze_time('2026-04-01 08:00:00 GMT')
# Keep the existing cassette name and its CoinGecko-only price queries.
@pytest.mark.parametrize('current_price_oracles_order', [
    pytest.param((CurrentPriceOracle.COINGECKO,), id=pytest.HIDDEN_PARAM),
])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('solana_accounts', [[
    'FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa',
    '5DxRG8hTcBfeCL7pz7NVMZSeqrQAiDJ5pv5RR9pM84ey',
]])
def test_solana_balances_multiple_accounts(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that querying balances for multiple solana accounts works and check the
    balances for several common tokens (one token from each account).
    """
    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'allbalancesresource'),
    ))
    assert result['assets']['SOL']['amount'] == '0.575151805'
    assert result['assets']['solana/token:9BEcn9aPEmhSPbPQeFGjidRiEKki46fVQDyPpSQXPA2D']['amount'] == '48329.774397'  # jupiter lend USDC  # noqa: E501
    assert result['assets']['solana/token:2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo']['amount'] == '0.338918'  # Paypal USD  # noqa: E501


@pytest.mark.vcr(match_on=['solana_rpc_matcher'])
@pytest.mark.freeze_time('2026-03-31 08:00:00 GMT')
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('solana_accounts', [[
    'Ho2Tst4ReVypbqBscy2zUeFyrrwvjtQeEbhoE7P1MHna',
]])
def test_solana_staking_balances(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that querying balances for a solana account with staked SOL correctly
    includes the staked balance"""
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        json={'blockchain': 'SOLANA', 'async_query': False},
    ))
    account_balances = result['per_account']['solana'][solana_accounts[0]]
    sol_balances = account_balances['assets']['SOL']
    assert sol_balances['address']['amount'] == '0.29973152'
    assert sol_balances['staking']['amount'] == '5339.085328049'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12', '0x9531C059098e3d194fF87FebB587aB07B30B1306']])  # noqa: E501
def test_blockchain_balances_specific_addresses(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that querying blockchain balances for specific addresses works correctly"""

    # Query only the first address
    partial_result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        json={
            'blockchain': 'ETH',
            'async_query': False,
            'addresses': [ethereum_accounts[0]],
        },
    ))

    # Verify that only the specified address is in the result
    eth_balances = partial_result['per_account']['eth']
    assert len(eth_balances) == 1
    assert ethereum_accounts[0] in eth_balances

    # Test with another address - this returns the existing balances dict with
    # the new balances of the recently added address merged in
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        json={
            'blockchain': 'ETH',
            'async_query': False,
            'addresses': [ethereum_accounts[1]],
        },
    ))

    # Verify that both addresses are in the result
    eth_balances = result['per_account']['eth']
    for address in ethereum_accounts:
        assert address in eth_balances


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address(), make_evm_address()]])
def test_refresh_blockchain_balances_value_threshold(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that a refresh filters its response by the value threshold, the way a cached
    read does, without filtering the tracked balances that other consumers read."""
    chains_aggregator = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator
    big_address, small_address = chains_aggregator.accounts.eth

    def mock_query_chain_balances(blockchain: SupportedBlockchain, **kwargs: Any) -> None:
        with chains_aggregator.balances_lock:
            chains_aggregator.balances.eth[big_address].assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE, value=FVal(100))  # noqa: E501
            chains_aggregator.balances.eth[small_address].assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE, value=FVal(2))  # noqa: E501

    with patch.object(chains_aggregator, '_query_chain_balances', side_effect=mock_query_chain_balances):  # noqa: E501
        filtered = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'named_blockchain_balances_resource', blockchain='eth'),  # noqa: E501
            json={'async_query': False, 'value_threshold': '10'},
        ))
        unfiltered = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'named_blockchain_balances_resource', blockchain='eth'),  # noqa: E501
            json={'async_query': False},
        ))

    assert set(filtered['per_account']['eth']) == {big_address}
    assert set(unfiltered['per_account']['eth']) == {big_address, small_address}
    assert set(chains_aggregator.balances.eth) == {big_address, small_address}


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_blockchain_balances_partial_chain_failure(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that when every node of one chain fails, querying all blockchain balances
    returns the balances of the other chains with the failure named in the message, and
    that the balance snapshot keeps the blockchain balances instead of dropping them all.
    Regression test for https://github.com/rotki/rotki/issues/12795"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    chains_aggregator = rotki.chains_aggregator
    eth_address, optimism_address = chains_aggregator.accounts.eth[0], chains_aggregator.accounts.optimism[0]  # noqa: E501
    with chains_aggregator.balances_lock:
        chains_aggregator.balances.optimism[optimism_address].assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=FVal(5), value=FVal(10))  # from a previous successful query  # noqa: E501
        chains_aggregator.totals = chains_aggregator.balances.recalculate_totals()

    def mock_query_chain_balances(blockchain: SupportedBlockchain, **kwargs: Any) -> None:
        if blockchain == SupportedBlockchain.OPTIMISM:
            raise RemoteError(
                'Error querying information from optimism',
                cause=FailureCause.NETWORK,
            )
        with chains_aggregator.balances_lock:
            chains_aggregator.balances.eth[eth_address].assets[A_ETH][DEFAULT_BALANCE_LABEL] = Balance(amount=ONE, value=FVal(2))  # noqa: E501
            chains_aggregator.totals = chains_aggregator.balances.recalculate_totals()

    with patch.object(chains_aggregator, '_query_chain_balances', side_effect=mock_query_chain_balances):  # noqa: E501
        result = assert_proper_sync_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
                json={'async_query': False},
            ),
            message='Failed to query optimism balances: Error querying information from optimism',
        )
        assert result['failed_chains'] == {'optimism': 'Error querying information from optimism'}
        assert result['per_account']['eth'][eth_address]['assets'] == {A_ETH.identifier: {DEFAULT_BALANCE_LABEL: {'amount': '1', 'value': '2'}}}  # noqa: E501
        assert result['per_account']['optimism'][optimism_address]['assets'] == {A_ETH.identifier: {DEFAULT_BALANCE_LABEL: {'amount': '5', 'value': '10'}}}  # noqa: E501
        assert result['totals']['assets'] == {A_ETH.identifier: {DEFAULT_BALANCE_LABEL: {'amount': '6', 'value': '12'}}}  # noqa: E501

        # querying the failing chain alone is still an error
        assert_error_response(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
                json={'async_query': False, 'blockchain': 'OPTIMISM'},
            ),
            contained_in_msg='Error querying information from optimism',
            status_code=HTTPStatus.BAD_GATEWAY,
        )

        # the snapshot is not saved on a failure unless errors are ignored, but when it is
        # saved the blockchain balances are all still there
        for ignore_errors in (False, True):
            result = assert_proper_sync_response_with_result(requests.get(
                api_url_for(rotkehlchen_api_server, 'allbalancesresource'),
                json={'async_query': False, 'save_data': True, 'ignore_errors': ignore_errors},
            ))
            assert result['assets'][A_ETH.identifier]['amount'] == '6'
            assert result['location'].keys() == {LOCATION_ETHEREUM, LOCATION_OPTIMISM}
            websocket_connection.wait_until_messages_num(num=1, timeout=10)
            assert websocket_connection.pop_message() == {
                'type': 'balance_snapshot_error',
                'data': {
                    'location': 'optimism balances query',
                    'error': 'Error querying information from optimism',
                },
            }
            with rotki.data.db.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT COUNT(*) FROM timed_location_data WHERE location IN (?, ?)',
                    (LOCATION_ETHEREUM, LOCATION_OPTIMISM),
                ).fetchone()[0] == 2 * int(ignore_errors)
