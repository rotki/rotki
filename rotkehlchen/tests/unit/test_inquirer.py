import datetime
import json
import math
import os
import threading
from dataclasses import replace
from http import HTTPStatus
from itertools import starmap
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal
from unittest import mock
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
import requests
from freezegun import freeze_time
from web3 import HTTPProvider, Web3

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset, CustomAsset, EvmToken, FiatAsset, UnderlyingToken
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.utils import TokenEncounterInfo, get_or_create_evm_token
from rotkehlchen.chain.ethereum.modules.sushiswap.constants import CPT_SUSHISWAP_V2
from rotkehlchen.chain.ethereum.modules.yearn.constants import CPT_YEARN_V3
from rotkehlchen.chain.evm.contracts import find_matching_event_abi
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    CPT_BALANCER_V1,
    CPT_BALANCER_V2,
    CPT_BALANCER_V3,
    CPT_BEETS_V2,
    CPT_BEETS_V3,
)
from rotkehlchen.chain.evm.decoding.balancer.utils import get_balancer_pool_price
from rotkehlchen.chain.evm.decoding.beefy_finance.constants import CPT_BEEFY_FINANCE
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE, CURVE_CHAIN_ID
from rotkehlchen.chain.evm.decoding.curve.curve_cache import (
    query_curve_data,
)
from rotkehlchen.chain.evm.decoding.kiln.constants import CPT_KILN
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.pendle.constants import CPT_PENDLE
from rotkehlchen.chain.evm.decoding.quickswap.constants import (
    CPT_QUICKSWAP_V2,
    CPT_QUICKSWAP_V3,
    CPT_QUICKSWAP_V4,
)
from rotkehlchen.chain.evm.decoding.stakedao.constants import CPT_STAKEDAO
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V2,
    CPT_UNISWAP_V3,
    CPT_UNISWAP_V4,
)
from rotkehlchen.chain.evm.decoding.velodrome.constants import CPT_AERODROME, CPT_VELODROME
from rotkehlchen.chain.evm.decoding.woo_fi.constants import CPT_WOO_FI
from rotkehlchen.chain.evm.node_inquirer import _query_web3_get_logs, construct_event_filter_params
from rotkehlchen.chain.evm.types import (
    NodeName,
    WeightedNode,
    string_to_evm_address,
)
from rotkehlchen.chain.gnosis.transactions import ADDED_RECEIVER_ABI, BLOCKREWARDS_ADDRESS
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.concurrency.cancellation import (
    CancellationToken,
    TaskCancelledError,
    run_cancellable,
)
from rotkehlchen.constants import DAY_IN_SECONDS, ONE, ZERO
from rotkehlchen.constants.assets import (
    A_AAVE,
    A_AVAX,
    A_BNB,
    A_BSQ,
    A_BTC,
    A_CRV,
    A_DAI,
    A_ETC,
    A_ETH,
    A_ETH_EURE,
    A_EUR,
    A_KFEE,
    A_LINK,
    A_OP,
    A_USD,
    A_USDC,
    A_USDT,
    A_WETH_ARB,
    A_XDAI,
    A_YV1_DAI,
    A_YV1_USDC,
    A_YV1_WETH,
)
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.resolver import ethaddress_to_identifier, evm_address_to_identifier
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NotERC20Conformant, RemoteError, TokenQueryFailed
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_unique_cache_value_at_ts
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.globaldb.manual_price_oracles import ManualCurrentOracle
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import (
    BTC_PER_BSQ,
    CURRENT_PRICE_CACHE_SECS,
    DEFAULT_RATE_LIMIT_WAITING_TIME,
    CachedPriceEntry,
    CurrentPriceOracle,
    Inquirer,
    get_underlying_asset_price,
)
from rotkehlchen.interfaces import CurrentPriceOracleInterface
from rotkehlchen.tests.conftest import TestEnvironment, requires_env
from rotkehlchen.tests.unit.decoders.test_curve_lend import (
    fixture_ethereum_vault_token,  # noqa: F401
    fixture_ethereum_vault_underlying_token,  # noqa: F401
)
from rotkehlchen.tests.utils.constants import A_CNY, A_JPY
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import (
    EVM_CHAINS_WITH_TRANSACTIONS,
    ApiKey,
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    Price,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.arbitrum_one.manager import ArbitrumOneManager
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.optimism.node_inquirer import OptimismInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


UNDERLYING_ASSET_PRICES = {
    A_AAVE: FVal('100'),
    A_LINK: FVal('25'),
    A_CRV: FVal('10'),
    A_USD: FVal('1'),
}


@pytest.mark.skipif(
    'CI' in os.environ,
    reason='This test would contribute in rate limiting of these apis',
)
def test_query_price_for_not_supported_fiat_asset(inquirer: Inquirer):
    """Check that if we can't find the price for a fiat currency we correctly return None"""
    current_price = inquirer.query_historical_fiat_exchange_rates(
        from_fiat_currency=A_USD.resolve_to_fiat_asset(),
        to_fiat_currency=FiatAsset('NGN'),
        timestamp=ts_now(),
    )
    assert current_price is None


@pytest.mark.skipif(
    'CI' in os.environ,
    reason='This test would contribute in rate limiting of these apis',
)
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_switching_to_backup_api(inquirer):
    count = 0
    original_get = requests.get

    def mock_xratescom_fail(url, timeout):  # pylint: disable=unused-argument
        nonlocal count
        count += 1
        if 'www.x-rates.com' in url:
            return MockResponse(501, '{"msg": "some error")')
        return original_get(url)

    with patch('requests.get', side_effect=mock_xratescom_fail):
        usd, eur = A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset()
        result, oracle = inquirer._query_fiat_pair(usd, eur)
        assert result and isinstance(result, FVal)
        assert count > 1, 'requests.get should have been called more than once'
        assert oracle == CurrentPriceOracle.FIAT


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_fiat_pair_caching(inquirer):
    def mock_xratescom_exchange_rate(from_currency: Asset):  # pylint: disable=unused-argument
        return {A_EUR: FVal('0.9165902841')}
    usd, eur = A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset()
    with patch('rotkehlchen.inquirer.get_current_xratescom_exchange_rates', side_effect=mock_xratescom_exchange_rate):  # noqa: E501
        result = inquirer._query_fiat_pair(usd, eur)
        assert result[0] == FVal('0.9165902841')

    # Now outside the mocked response, we should get same value due to caching
    assert inquirer._query_fiat_pair(usd, eur)[0] == FVal('0.9165902841')


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_fiat_pair_uses_older_rate_when_sources_fail(
        inquirer: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """If no fiat rates source can be reached, the current rate falls back to one cached
    within the last month, as it does when the sources lack the pair."""
    usd, eur = A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset()
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=usd,
        to_asset=eur,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=Timestamp(ts_now() - 10 * DAY_IN_SECONDS),
        price=(rate := Price(FVal('0.91'))),
    ))
    error = RemoteError('down', cause=FailureCause.NETWORK)
    with (
        patch('rotkehlchen.inquirer.get_current_xratescom_exchange_rates', side_effect=error) as xratescom,  # noqa: E501
        patch('rotkehlchen.inquirer.get_current_frankfurter_exchange_rates', side_effect=error) as frankfurter,  # noqa: E501
    ):
        assert inquirer._query_fiat_pair(usd, eur) == (rate, CurrentPriceOracle.FIAT)

    assert xratescom.call_count == frankfurter.call_count == 1


@pytest.mark.vcr
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_historical_fiat_rate_falls_back_to_frankfurter(inquirer: Inquirer) -> None:
    """Test that if x-rates.com fails, the historical fiat rate comes from frankfurter
    and only the requested rate is cached at the UTC day start"""
    with patch(
        'rotkehlchen.externalapis.xratescom._scrape_xratescom_exchange_rates',
        side_effect=RemoteError('x-rates.com is down', cause=FailureCause.NETWORK),
    ) as xratescom_mock:
        assert inquirer.query_historical_fiat_exchange_rates(
            from_fiat_currency=(eur := A_EUR.resolve_to_fiat_asset()),
            to_fiat_currency=A_USD.resolve_to_fiat_asset(),
            timestamp=Timestamp(1762776000),  # 2025-11-10 12:00 UTC
        ) == (rate := Price(FVal('1.1571')))

    assert xratescom_mock.call_count == 1
    assert GlobalDBHandler.get_historical_price(
        from_asset=eur,
        to_asset=A_USD,
        timestamp=Timestamp(1762732800),  # 2025-11-10 00:00 UTC
        max_seconds_distance=0,
        sources=(HistoricalPriceOracle.XRATESCOM,),
    ) == HistoricalPrice(
        from_asset=eur,
        to_asset=A_USD,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=Timestamp(1762732800),
        price=rate,
    )
    assert GlobalDBHandler.get_historical_price(
        from_asset=eur,
        to_asset=A_JPY,
        timestamp=Timestamp(1762732800),
        max_seconds_distance=0,
    ) is None


@pytest.mark.vcr
@pytest.mark.freeze_time('2026-11-11 12:00:00 GMT')
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_current_fiat_rate_falls_back_to_frankfurter(inquirer: Inquirer) -> None:
    """Test that if x-rates.com fails, the current fiat rate comes from frankfurter"""
    with patch(
        'rotkehlchen.externalapis.xratescom._scrape_xratescom_exchange_rates',
        side_effect=RemoteError('x-rates.com is down', cause=FailureCause.NETWORK),
    ) as xratescom_mock:
        result = inquirer._query_fiat_pair(
            base=(usd := A_USD.resolve_to_fiat_asset()),
            quote=A_EUR.resolve_to_fiat_asset(),
        )

    assert xratescom_mock.call_count == 1
    assert result is not None
    assert result[1] == CurrentPriceOracle.FIAT
    assert result[0] > ZERO
    with patch('rotkehlchen.inquirer.get_current_xratescom_exchange_rates') as current:
        assert inquirer._query_fiat_pair(usd, A_EUR.resolve_to_fiat_asset()) == result
        current.assert_not_called()
    assert GlobalDBHandler.get_historical_price(usd, A_EUR, ts_now(), DAY_IN_SECONDS) is None


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fallback_to_cached_values_within_a_month(inquirer):  # pylint: disable=unused-argument
    def mock_api_remote_fail(url, timeout):  # pylint: disable=unused-argument
        return MockResponse(500, '{"msg": "shit hit the fan"')

    # Get a date 15 days ago and insert a cached entry for EUR JPY then
    # Get a date 31 days ago and insert a cache entry for EUR CNY then
    now = ts_now()
    eurjpy_val = Price(FVal('124.123'))
    cache_data = [HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_JPY,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=Timestamp(now - 86400 * 15),
        price=eurjpy_val,
    ), HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_CNY,
        source=HistoricalPriceOracle.XRATESCOM,
        timestamp=Timestamp(now - 86400 * 31),
        price=Price(FVal('7.719')),
    )]
    GlobalDBHandler.add_historical_prices(cache_data)

    with patch('requests.get', side_effect=mock_api_remote_fail):
        # We fail to find a response but then go back 15 days and find the cached response
        result = inquirer._query_fiat_pair(
            A_EUR.resolve_to_fiat_asset(),
            A_JPY.resolve_to_fiat_asset(),
        )
        assert result[0] == eurjpy_val
        # The cached response for EUR CNY is too old so we will fail here
        assert inquirer._query_fiat_pair(
            A_EUR.resolve_to_fiat_asset(),
            A_CNY.resolve_to_fiat_asset(),
        ) is None


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_parsing_forex_cache_works(
        inquirer,
        data_dir,
        mocked_current_prices,
        current_price_oracles_order,
):  # pylint: disable=unused-argument
    price = Price(FVal('124.123'))
    with GlobalDBHandler().conn.write_ctx() as cursor:
        globaldb_set_unique_cache_value_at_ts(
            write_cursor=cursor,
            key_parts=(CacheType.CURRENT_FIAT_RATE, 'EUR', 'JPY'),
            timestamp=Timestamp(ts_now() - 2000),
            value=str(price),
        )
    assert inquirer._query_fiat_pair(A_EUR, A_JPY)[0] == price


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fallback_to_coingecko(inquirer: Inquirer):
    """Cryptocompare does not return current prices for some assets.
    For those we are going to be using coingecko"""
    price = inquirer.find_usd_price(EvmToken('eip155:1/erc20:0xFca59Cd816aB1eaD66534D82bc21E7515cE441CF'), skip_onchain=True)  # RARI # noqa: E501
    assert price != ZERO_PRICE
    price = inquirer.find_usd_price(EvmToken('eip155:1/erc20:0x679131F591B4f369acB8cd8c51E68596806c3916'), skip_onchain=True)  # TLN # noqa: E501
    assert price != ZERO_PRICE


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_usd_price_cache(inquirer, freezer):  # pylint: disable=unused-argument
    call_count = 0

    def mock_query_price(from_assets, to_asset):  # pylint: disable=unused-argument
        from_asset = from_assets[0]
        assert from_asset.identifier == 'ETH'
        assert to_asset.identifier == 'USD'
        nonlocal call_count
        if call_count == 0:
            price = Price(FVal('1'))
        elif call_count in {1, 2}:
            price = Price(FVal('2'))
        else:
            raise AssertionError('Called too many times for this test')

        call_count += 1
        return {from_asset: price}

    cc_patch = patch.object(
        inquirer._cryptocompare,
        'query_multiple_current_prices',
        wraps=mock_query_price,
    )
    uncached_cc_patch = patch.object(
        inquirer._cryptocompare,
        'query_multiple_current_prices_uncached',
        wraps=inquirer._cryptocompare.query_multiple_current_prices_uncached,
    )
    api_key_patch = patch.object(
        inquirer._cryptocompare,
        '_get_api_key',
        return_value=ApiKey('test'),
    )
    with api_key_patch:
        inquirer.set_oracles_order(oracles=[CurrentPriceOracle.CRYPTOCOMPARE])

    with cc_patch as cc, uncached_cc_patch as uncached_cc:
        price = inquirer.find_usd_price(A_ETH)
        assert cc.call_count == 1
        assert price == Price(FVal('1'))

        # next time we run, make sure it's the cache
        price = inquirer.find_usd_price(A_ETH)
        assert cc.call_count == 1
        assert price == Price(FVal('1'))

        # now move forward in time to invalidate the cache
        freezer.move_to(datetime.datetime.fromtimestamp(
            ts_now() + CURRENT_PRICE_CACHE_SECS + 1,
            tz=datetime.UTC,
        ))
        price = inquirer.find_usd_price(A_ETH)
        assert cc.call_count == 2
        assert price == Price(FVal('2'))

        # also test that ignore_cache works
        price = inquirer.find_usd_price(A_ETH)
        assert cc.call_count == 2
        assert price == Price(FVal('2'))
        price = inquirer.find_usd_price(A_ETH, ignore_cache=True)
        assert cc.call_count == 3
        assert uncached_cc.call_count == 1
        assert price == Price(FVal('2'))


def test_set_oracles_order(inquirer):
    inquirer.set_oracles_order([CurrentPriceOracle.COINGECKO])

    assert inquirer._oracles == [CurrentPriceOracle.COINGECKO]
    assert inquirer._oracle_instances == [inquirer._coingecko]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_usd_price_all_rate_limited_in_last(inquirer):
    """Test zero price is returned when all the oracles have exceeded the rate
    limits requesting the USD price of an asset.
    """
    class OracleMock(CurrentPriceOracleInterface):
        def __init__(self, name):
            self.rate_limited_in_last_call_count = 0
            self.query_current_price_call_count = 0
            super().__init__(name)

        def rate_limited_in_last(self, seconds):
            self.rate_limited_in_last_call_count += 1
            return True

        def query_current_price(self, from_asset, to_asset):
            self.query_current_price_call_count += 1

    inquirer._oracle_instances = [OracleMock('x') for _ in inquirer._oracles]

    price = inquirer.find_usd_price(A_BTC)
    assert price == ZERO_PRICE
    for oracle_instance in inquirer._oracle_instances:
        assert oracle_instance.rate_limited_in_last_call_count == 1
        assert oracle_instance.query_current_price_call_count == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_usd_price_no_price_found(inquirer):
    """Test zero price is returned when all the oracles
    are unable to find the USD price of an asset.
    """
    inquirer._oracle_instances = [MagicMock() for _ in inquirer._oracles]

    for oracle_instance in inquirer._oracle_instances:
        oracle_instance.query_multiple_current_prices.return_value = {}

    price = inquirer.find_usd_price(A_BTC)

    assert price == ZERO_PRICE
    for oracle_instance in inquirer._oracle_instances:
        assert oracle_instance.query_multiple_current_prices.call_count == 1


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_usd_price_via_second_oracle(inquirer):
    """Test price is returned via the second oracle when the first oracle fails
    requesting the USD price of an asset.
    """
    inquirer._oracle_instances = [MagicMock() for _ in inquirer._oracles]

    expected_price = Price(FVal('30000'))
    inquirer._oracle_instances[0].query_multiple_current_prices.side_effect = RemoteError(
        'oracle failed',
        cause=FailureCause.NETWORK,
    )
    inquirer._oracle_instances[1].query_multiple_current_prices.return_value = {A_BTC: expected_price}  # noqa: E501

    price = inquirer.find_usd_price(A_BTC)

    assert price == expected_price
    for oracle_instance in inquirer._oracle_instances[0:2]:
        assert oracle_instance.query_multiple_current_prices.call_count == 1


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_usd_price_manual_prices_preference(inquirer, globaldb):
    """Test that manual prices is checked first before all other oracles
    and special price calculations."""
    inquirer._oracle_instances = [MagicMock() for _ in inquirer._oracles]
    manual_price = Price(FVal('30000'))
    globaldb.add_manual_latest_price(from_asset=A_BTC, to_asset=A_USD, price=manual_price)

    assert inquirer.find_usd_price(A_BTC) == manual_price

    for oracle_instance in inquirer._oracle_instances:
        assert oracle_instance.query_current_price.call_count == 0


def test_price_asset_preparation_and_manual_lookup_are_batched(
        inquirer: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """A cold 100-asset batch must use bulk DB lookups instead of three queries per asset."""
    with globaldb.conn.read_ctx() as cursor:
        assets = list(starmap(
            Asset,
            cursor.execute('SELECT identifier FROM assets LIMIT 100'),
        ))

    AssetResolver.clean_memory_cache()
    Inquirer._cached_current_price.clear()
    with (
        patch.object(
            GlobalDBHandler,
            'get_collection_main_assets',
            wraps=GlobalDBHandler.get_collection_main_assets,
        ) as collection_query,
        patch.object(
            AssetResolver,
            'bulk_check_existence',
            wraps=AssetResolver.bulk_check_existence,
        ) as existence_query,
        patch.object(
            GlobalDBHandler,
            'get_manual_current_prices',
            wraps=GlobalDBHandler.get_manual_current_prices,
        ) as manual_query,
        patch.object(
            GlobalDBHandler,
            'get_collection_main_asset',
            side_effect=AssertionError('used scalar collection lookup'),
        ),
        patch.object(
            GlobalDBHandler,
            'get_manual_current_price',
            side_effect=AssertionError('used scalar manual-price lookup'),
        ),
        patch.object(
            Asset,
            'check_existence',
            side_effect=AssertionError('used scalar existence lookup'),
        ),
    ):
        _, _, unpriced_assets = Inquirer._preprocess_assets_to_query(
            from_assets=assets,
            to_asset=A_USD,
            ignore_cache=True,
        )
        Inquirer._get_manual_prices(from_assets=unpriced_assets, to_asset=A_USD)

    assert len(unpriced_assets) == 100
    assert collection_query.call_count == 1
    assert existence_query.call_count == 1
    assert manual_query.call_count == 1


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_query_normalizes_asset_in_place(inquirer: Inquirer, globaldb) -> None:
    """A case-insensitive DB match must keep the caller's asset usable as the result key."""
    asset = Asset('eTh')
    expected_price = Price(FVal('1234'))
    Inquirer._cached_current_price.clear()
    with (
        patch.object(Inquirer, '_get_manual_prices', return_value=([asset], {})),
        patch.object(Inquirer, '_query_fiat_pairs', return_value=([asset], {})),
        patch.object(Inquirer, '_get_special_prices', return_value=([asset], {})),
        patch.object(
            Inquirer,
            '_query_oracle_instances',
            return_value={A_ETH: (expected_price, CurrentPriceOracle.COINGECKO)},
        ),
    ):
        assert Inquirer.find_price(asset, A_USD) == expected_price

    assert asset.identifier == A_ETH.identifier


def test_manual_price_batch_isolates_asset_errors(globaldb) -> None:
    """A failed denomination conversion must not discard other manual prices in the batch."""
    btc = A_BTC.resolve_to_asset_with_oracles()
    eth = A_ETH.resolve_to_asset_with_oracles()
    manual_prices = {
        btc: (A_EUR, Price(FVal(2))),
        eth: (A_JPY, Price(FVal(3))),
    }
    with (
        patch.object(GlobalDBHandler, 'get_manual_current_prices', return_value=manual_prices),
        patch.object(Inquirer, 'find_price', side_effect=(RemoteError(
            'boom',
            cause=FailureCause.NETWORK,
        ), Price(FVal(4)))),
    ):
        assert ManualCurrentOracle().query_multiple_current_prices(
            from_assets=[btc, eth],
            to_asset=A_USD.resolve_to_asset_with_oracles(),
        ) == {eth: Price(FVal(12))}


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [True])
@pytest.mark.parametrize('mocked_current_prices', [UNDERLYING_ASSET_PRICES])
@pytest.mark.parametrize('ignore_mocked_prices_for', [['eip155:1/erc20:0xc37b40ABdB939635068d3c5f13E7faF686F03B65', 'USD']])  # noqa: E501
def test_price_underlying_tokens(inquirer, globaldb):
    aave_weight, link_weight, crv_weight = FVal('0.6'), FVal('0.2'), FVal('0.2')
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    identifier = ethaddress_to_identifier(address)
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test',
        symbol='YAB',
        underlying_tokens=[
            UnderlyingToken(address=A_AAVE.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=aave_weight),  # noqa: E501
            UnderlyingToken(address=A_LINK.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=link_weight),  # noqa: E501
            UnderlyingToken(address=A_CRV.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=crv_weight),  # noqa: E501
        ],
    )
    globaldb.add_asset(token)

    price = inquirer.find_price(EvmToken(identifier), A_USD)
    assert price == FVal(67)


def test_price_underlying_tokens_unpriced_when_a_leg_is_missing(inquirer, globaldb):
    """Regression test: a token valued from its underlying tokens must be reported as
    unpriced when any underlying leg has no price, instead of returning a too-low partial
    sum that the user would mistake for the real value."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    identifier = ethaddress_to_identifier(address)
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Test',
        symbol='YAB',
        underlying_tokens=[
            UnderlyingToken(address=A_AAVE.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=FVal('0.5')),  # noqa: E501
            UnderlyingToken(address=A_LINK.resolve_to_evm_token().evm_address, token_kind=TokenKind.ERC20, weight=FVal('0.5')),  # noqa: E501
        ],
    )
    globaldb.add_asset(token)

    def mock_find(asset, *args, **kwargs):  # AAVE is priced, LINK can't be priced
        if asset == A_AAVE:
            return Price(FVal('100')), CurrentPriceOracle.COINGECKO
        return ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN

    with patch.object(Inquirer, 'find_usd_price_and_oracle', side_effect=mock_find):
        price, _ = get_underlying_asset_price(EvmToken(identifier))

    assert price is None  # before the fix this returned 50 (0.5 * 100), half the real value

    # sanity check: when every leg is priced the correct weighted sum is still returned
    with patch.object(
        Inquirer,
        'find_usd_price_and_oracle',
        return_value=(Price(FVal('100')), CurrentPriceOracle.COINGECKO),
    ):
        price, _ = get_underlying_asset_price(EvmToken(identifier))

    assert price == Price(FVal('100'))  # 0.5 * 100 + 0.5 * 100


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_uniswap_v2_lp_token_price(inquirer, ethereum_manager, globaldb):
    """Tests that the Uniswap v2 lp token's price is correctly found. The special price
    calculation that is needed, is applied based on the protocol attribute of the lp token"""
    identifier = ethaddress_to_identifier(string_to_evm_address('0xa2107FA5B38d9bbd2C461D6EDf11B11A50F6b974'))  # LINK ETH POOL  # noqa: E501
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(  # the protocol attribute is missing from the packaged db for this token as of this commit and is necessary for price calculation  # noqa: E501
            'UPDATE evm_tokens SET protocol=? WHERE identifier=?',
            (CPT_UNISWAP_V2, identifier),
        )
    AssetResolver.clean_memory_cache(identifier)
    inquirer.inject_evm_managers([(ChainID.ETHEREUM, ethereum_manager)])
    price = inquirer.find_lp_price_from_uniswaplike_pool(token=EvmToken(identifier))
    assert price is not None


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_uniswap_v2_like_lp_token_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Tests that LP token prices are correctly found for protocols
    similar to Uniswap V2 (Sushiswap & Quickswap V2).
    """
    assert inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x397FF1542f962076d0BFE58eA045FfA2d347ACa0'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        protocol=CPT_SUSHISWAP_V2,
    )).is_close('259718796.476933')
    assert inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x6EeFA7f8136B5BfB260BdfF148206668216D8A73'),
        chain_id=ChainID.POLYGON_POS,
        token_kind=TokenKind.ERC20,
        protocol=CPT_QUICKSWAP_V2,
    )).is_close('0.040227')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_quickswap_algrebra_lp_token_price(database: DBHandler, inquirer_defi: Inquirer) -> None:  # noqa: E501
    """Tests that Quickswap V3/V4 Algebra LP token prices are correctly found."""
    assert inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x8eF88E4c7CfbbaC1C163f7eddd4B578792201de6'),
        chain_id=ChainID.POLYGON_POS,
        token_kind=TokenKind.ERC721,
        collectible_id='181062',
        protocol=CPT_QUICKSWAP_V3,
    )).is_close('1993.637500')
    assert inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x84715977598247125C3D6E2e85370d1F6fDA1eaF'),
        chain_id=ChainID.BASE,
        token_kind=TokenKind.ERC721,
        collectible_id='2782',
        protocol=CPT_QUICKSWAP_V4,
    )).is_close('1540.218529')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_velodrome_v2_lp_token_price(inquirer, optimism_manager):
    """Tests that the Velodrome v2 lp token's price is correctly found. The special price
    calculation that is needed, is applied based on the protocol attribute of the lp token"""
    token = get_or_create_evm_token(
        userdb=optimism_manager.node_inquirer.database,
        evm_address=string_to_evm_address('0xd25711EdfBf747efCE181442Cc1D8F5F8fc8a0D3'),
        chain_id=ChainID.OPTIMISM,
        protocol=CPT_VELODROME,
    )
    inquirer.inject_evm_managers([(ChainID.OPTIMISM, optimism_manager)])
    price = inquirer.find_lp_price_from_uniswaplike_pool(token=token)
    assert price is not None


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_aerodrome_lp_token_price(inquirer, base_manager):
    get_or_create_evm_token(  # wBLT token
        userdb=base_manager.node_inquirer.database,
        evm_address=string_to_evm_address('0x4E74D4Db6c0726ccded4656d0BCE448876BB4C7A'),
        chain_id=ChainID.BASE,
    )
    token = get_or_create_evm_token(  # wBLT/USDC pool token
        userdb=base_manager.node_inquirer.database,
        evm_address=string_to_evm_address('0x4299f2004C4Ee942dC7A70356c112aE507597268'),
        chain_id=ChainID.BASE,
        protocol=CPT_AERODROME,
    )
    inquirer.inject_evm_managers([(ChainID.BASE, base_manager)])
    price = inquirer.find_usd_price(asset=token)
    assert price.is_close(FVal('65026635.229284'))


@pytest.mark.vcr(filter_query_parameters=['apikey'], match_on=['uri', 'method', 'body'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_curve_lp_token_price(
        inquirer: Inquirer,
        blockchain: ChainsAggregator,
        allow_gnosis_etherscan: None,
):
    tested_tokens: dict[ChainID, tuple[str, FVal]] = {
        ChainID.ETHEREUM: ('0xA3D87FffcE63B53E0d54fAa1cc983B7eB0b74A9c', FVal('954.52')),
        # 3CRV-OP-gauge
        ChainID.OPTIMISM: ('0x4456d13Fc6736e8e8330394c0C622103E06ea419', FVal('1741.90')),
        # Curve.fi amDAI/amUSDC/amUSDT (am3CRV)
        ChainID.POLYGON_POS: ('0xE7a24EF0C5e95Ffb0f6684b813A78F2a3AD7D171', FVal('1.14')),
        # crvUSDT-gauge
        ChainID.ARBITRUM_ONE: ('0xB08FEf57bFcc5f7bF0EF69C0c090849d497C8F8A', FVal('0.95')),
        # tricrypto
        ChainID.BASE: ('0x63Eb7846642630456707C3efBb50A03c79B89D81', FVal('1.03')),
        # crvusdusdt-gauge
        ChainID.GNOSIS: ('0xC2EfDbC1a21D82A677380380eB282a963A6A6ada', FVal('4.17')),
    }

    inquirer.inject_evm_managers([
        (chain.to_chain_id(), blockchain.get_chain_manager(chain))
        for chain in EVM_CHAINS_WITH_TRANSACTIONS
    ])

    def mock_requests_get_dict(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        data = '{"success":true,"data":{"poolData":[]}}'
        if 'ethereum' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"13","address":"0xc5424B857f758E906013F3555Dad202e4bdB4567","coinsAddresses":["0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE","0x5e74C9036fb86BD7eCdcb084a0673EFc32eA31cb","0x0000000000000000000000000000000000000000","0x0000000000000000000000000000000000000000"],"decimals":["18","18","0","0"],"virtualPrice":"1022544696800681177","amplificationCoefficient":"256","totalSupply":"581359417384096649242","name":"Curve.fi ETH/sETH","assetType":"1","lpTokenAddress":"0xA3D87FffcE63B53E0d54fAa1cc983B7eB0b74A9c","priceOracle":null,"symbol":"eCRV","implementation":"","assetTypeName":"eth","coins":[{"address":"0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE","usdPrice":2632.241002641705,"poolBalance":"1290872184122706593","decimals":18,"symbol":"ETH","name":"Ether","isBasePoolLpToken":false},{"address":"0x5e74C9036fb86BD7eCdcb084a0673EFc32eA31cb","usdPrice":35.29032411900043,"decimals":"18","isBasePoolLpToken":false,"symbol":"sETH","name":"Synth sETH","poolBalance":"704765740260606139191"}],"poolUrls":{"swap":["https://curve.finance/dex/#/ethereum/pools/seth/swap","https://classic.curve.finance/seth"],"deposit":["https://curve.finance/dex/#/ethereum/pools/seth/deposit","https://classic.curve.finance/seth/deposit"],"withdraw":["https://curve.finance/dex/#/ethereum/pools/seth/withdraw","https://classic.curve.finance/seth/withdraw"]},"usdTotal":28269.298093981502,"isMetaPool":false,"usdTotalExcludingBasePool":28269.298093981502,"gaugeAddress":"0x3c0ffff15ea30c35d7a85b85c0782d6c94e1d238","usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":false,"exchange_extended":false},"creationTs":1608493181,"creationBlockNumber":11491884,"blockchainId":"ethereum","registryId":"main"}]}}'  # noqa: E501
        elif 'polygon' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"1","address":"0x445FE580eF8d70FF569aB36e80c647af338db351","coinsAddresses":["0x27F8D03b3a2196956ED754baDc28D73be8830A6e","0x1a13F4Ca1d028320A707D99520AbFefca3998b7F","0x60D55F02A771d515e077c9C2403a1ef324885CeC","0x0000000000000000000000000000000000000000"],"decimals":["18","6","6","0"],"virtualPrice":"1143924935345788686","amplificationCoefficient":"2000","totalSupply":"3711547331622363973039639","name":"Curve.fi amDAI/amUSDC/amUSDT","assetType":"0","lpTokenAddress":"0xE7a24EF0C5e95Ffb0f6684b813A78F2a3AD7D171","priceOracle":null,"priceOracles":null,"symbol":"am3CRV","implementation":"","assetTypeName":"usd","coins":[{"address":"0x27F8D03b3a2196956ED754baDc28D73be8830A6e","usdPrice":1.000288979881758,"decimals":"18","isBasePoolLpToken":false,"symbol":"amDAI","name":"Aave Matic Market DAI","poolBalance":"1494464515488270210711695"},{"address":"0x1a13F4Ca1d028320A707D99520AbFefca3998b7F","usdPrice":1,"decimals":"6","isBasePoolLpToken":false,"symbol":"amUSDC","name":"Aave Matic Market USDC","poolBalance":"1752243768284"},{"address":"0x60D55F02A771d515e077c9C2403a1ef324885CeC","usdPrice":1.000661794006466,"decimals":"6","isBasePoolLpToken":false,"symbol":"amUSDT","name":"Aave Matic Market USDT","poolBalance":"999082314902"}],"poolUrls":{"swap":["https://curve.finance/dex/#/polygon/pools/aave/swap","https://polygon.curve.finance/aave"],"deposit":["https://curve.finance/dex/#/polygon/pools/aave/deposit","https://polygon.curve.finance/aave/deposit"],"withdraw":["https://curve.finance/dex/#/polygon/pools/aave/withdraw","https://polygon.curve.finance/aave/withdraw"]},"usdTotal":4246883.655541215,"isMetaPool":false,"usdTotalExcludingBasePool":4246883.655541215,"gaugeAddress":"0x20759f567bb3ecdb55c817c9a1d13076ab215edc","gaugeRewards":[],"gaugeCrvApy":[0,0],"usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":false,"exchange_extended":false},"creationTs":1618858763,"creationBlockNumber":13479484,"blockchainId":"polygon","registryId":"main"}]}}'  # noqa: E501
        elif 'arbitrum' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"factory-tricrypto-14","address":"0x845C8bc94610807fCbaB5dd2bc7aC9DAbaFf3c55","coinsAddresses":["0x498Bf2B1e120FeD3ad3D42EA2165E9b73f99C1e5","0x912CE59144191C1204E64559FE8253a0e49E6548","0x11cDb42B0EB46D95f990BeDD4695A6e3fA034978"],"decimals":["18","18","18"],"virtualPrice":"1061783803412022284","amplificationCoefficient":"2700000","name":"TriCRV-ARBITRUM","symbol":"crvUSDARBCRV","totalSupply":"239450912655153305414480","implementationAddress":"0xd7E72f3615aa65b92A4DBdC211E296a35512988B","priceOracle":0.40505112916445524,"priceOracles":[0.40505112916445524,0.7554053528418562],"implementation":"tricrypto-1","assetTypeName":"unknown","coins":[{"address":"0x498Bf2B1e120FeD3ad3D42EA2165E9b73f99C1e5","usdPrice":0.9998903298726577,"decimals":"18","isBasePoolLpToken":false,"symbol":"crvUSD","name":"Curve.Fi USD Stablecoin","poolBalance":"171717245832186736715564"},{"address":"0x912CE59144191C1204E64559FE8253a0e49E6548","usdPrice":0.40469188122577615,"decimals":"18","isBasePoolLpToken":false,"symbol":"ARB","name":"Arbitrum","poolBalance":"422864520270847135254315"},{"address":"0x11cDb42B0EB46D95f990BeDD4695A6e3fA034978","usdPrice":0.7543715671495874,"decimals":"18","isBasePoolLpToken":false,"symbol":"CRV","name":"Curve DAO Token","poolBalance":"226328931262273636508176"}],"poolUrls":{"swap":["https://curve.finance/dex/#/arbitrum/pools/factory-tricrypto-14/swap","https://arbitrum.curve.finance/factory-tricrypto-14"],"deposit":["https://curve.finance/dex/#/arbitrum/pools/factory-tricrypto-14/deposit","https://arbitrum.curve.finance/factory-tricrypto-14/deposit"],"withdraw":["https://curve.finance/dex/#/arbitrum/pools/factory-tricrypto-14/withdraw","https://arbitrum.curve.finance/factory-tricrypto-14/withdraw"]},"lpTokenAddress":"0x845C8bc94610807fCbaB5dd2bc7aC9DAbaFf3c55","usdTotal":513564.36235962645,"isMetaPool":false,"usdTotalExcludingBasePool":513564.36235962645,"gaugeAddress":"0xb08fef57bfcc5f7bf0ef69c0c090849d497c8f8a","gaugeRewards":[{"gaugeAddress":"0xb08fef57bfcc5f7bf0ef69c0c090849d497c8f8a","tokenPrice":0.9999032464217948,"name":"Curve.Fi USD Stablecoin","symbol":"crvUSD","decimals":"18","apy":0,"metaData":{"rate":"8267195767195767","periodFinish":1710194345},"tokenAddress":"0x498Bf2B1e120FeD3ad3D42EA2165E9b73f99C1e5"},{"gaugeAddress":"0xb08fef57bfcc5f7bf0ef69c0c090849d497c8f8a","tokenPrice":0.40469188122577615,"name":"Arbitrum","symbol":"ARB","decimals":"18","apy":0,"metaData":{"rate":"5046681367634384","periodFinish":1747086305},"tokenAddress":"0x912CE59144191C1204E64559FE8253a0e49E6548"}],"gaugeCrvApy":[0.03434120589142292,0.0858530147285573],"usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":false,"exchange_extended":true},"creationTs":1705181645,"creationBlockNumber":170169787,"blockchainId":"arbitrum","registryId":"factory-tricrypto","factory":true}]}}'  # noqa: E501
        elif 'optimism' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"factory-tricrypto-0","address":"0x4456d13Fc6736e8e8330394c0C622103E06ea419","coinsAddresses":["0xC52D7F23a2e460248Db6eE192Cb23dD12bDDCbf6","0x68f180fcCe6836688e9084f035309E29Bf0A2095","0x4200000000000000000000000000000000000006"],"decimals":["18","8","18"],"virtualPrice":"1026058244404784142","amplificationCoefficient":"540000","name":"Tricrypto-crvUSD","symbol":"3c-crvUSD","totalSupply":"206330118314705274159","implementationAddress":"0x0458ea5F4CD00E873264Be2031Ceb8f9d9b3116c","priceOracle":107809.79726857698,"priceOracles":[107809.79726857698,2650.749012273789],"implementation":"","assetTypeName":"unknown","coins":[{"address":"0xC52D7F23a2e460248Db6eE192Cb23dD12bDDCbf6","usdPrice":0.9998913378083019,"decimals":"18","isBasePoolLpToken":false,"symbol":"crvUSD","name":"Curve.Fi USD Stablecoin","poolBalance":"140414653142932467698454"},{"address":"0x68f180fcCe6836688e9084f035309E29Bf0A2095","usdPrice":107893.29977891193,"decimals":"8","isBasePoolLpToken":false,"symbol":"WBTC","name":"Wrapped BTC","poolBalance":"129651652"},{"address":"0x4200000000000000000000000000000000000006","usdPrice":2643.836568272872,"decimals":"18","isBasePoolLpToken":false,"symbol":"WETH","name":"Wrapped Ether","poolBalance":"52117579692910262745"}],"poolUrls":{"swap":["https://curve.finance/dex/#/optimism/pools/factory-tricrypto-0/swap","https://optimism.curve.finance/factory-tricrypto-0"],"deposit":["https://curve.finance/dex/#/optimism/pools/factory-tricrypto-0/deposit","https://optimism.curve.finance/factory-tricrypto-0/deposit"],"withdraw":["https://curve.finance/dex/#/optimism/pools/factory-tricrypto-0/withdraw","https://optimism.curve.finance/factory-tricrypto-0/withdraw"]},"lpTokenAddress":"0x4456d13Fc6736e8e8330394c0C622103E06ea419","usdTotal":418075.2039816388,"isMetaPool":false,"usdTotalExcludingBasePool":418075.2039816388,"gaugeAddress":"0x3050a62335948e008c6241b3ef9a81a8c0613b76","gaugeRewards":[{"gaugeAddress":"0x3050a62335948e008c6241b3ef9a81a8c0613b76","tokenPrice":0.7778376599158858,"name":"Optimism","symbol":"OP","decimals":"18","apy":14.717377979394996,"metaData":{"rate":"2389549858431262","periodFinish":1748468645},"tokenAddress":"0x4200000000000000000000000000000000000042"}],"gaugeCrvApy":[0,0],"usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":true,"exchange_extended":false},"creationTs":1711848343,"creationBlockNumber":118124783,"blockchainId":"optimism","registryId":"factory-tricrypto","factory":true}]}}'  # noqa: E501
        elif 'xdai' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"factory-stable-ng-12","address":"0x892406491a47eF0Db3AbaD92064Fb5551ff776E0","coinsAddresses":["0xaBEf652195F98A91E490f047A5006B71c85f058d","0x4ECaBa5870353805a9F068101A40E0f32ed605C6"],"decimals":["18","6"],"virtualPrice":"1000836248551486011","amplificationCoefficient":"1000","totalSupply":"202133923683225478645","name":"crvUSD/USDT","implementationAddress":"0x3d6cB2F6DcF47CDd9C13E4e3beAe9af041d8796a","symbol":"crvusdusdt","implementation":"plainstableng","assetTypeName":"unknown","coins":[{"address":"0xaBEf652195F98A91E490f047A5006B71c85f058d","usdPrice":0.9998905206292624,"decimals":"18","isBasePoolLpToken":false,"symbol":"crvUSD","name":"Curve.Fi USD Stablecoin from Mainnet","poolBalance":"101630853153718948066"},{"address":"0x4ECaBa5870353805a9F068101A40E0f32ed605C6","usdPrice":1.0005218800809865,"decimals":"6","isBasePoolLpToken":false,"symbol":"USDT","name":"Tether USD on xDai","poolBalance":"100672107"}],"poolUrls":{"swap":["https://curve.finance/dex/#/gnosis/pools/factory-stable-ng-12/swap","https://xdai.curve.finance/factory-stable-ng-12"],"deposit":["https://curve.finance/dex/#/gnosis/pools/factory-stable-ng-12/deposit","https://xdai.curve.finance/factory-stable-ng-12/deposit"],"withdraw":["https://curve.finance/dex/#/gnosis/pools/factory-stable-ng-12/withdraw","https://xdai.curve.finance/factory-stable-ng-12/withdraw"]},"lpTokenAddress":"0x892406491a47eF0Db3AbaD92064Fb5551ff776E0","usdTotal":202.3443724392224,"isMetaPool":false,"usdTotalExcludingBasePool":202.3443724392224,"gaugeAddress":"0xc2efdbc1a21d82a677380380eb282a963a6a6ada","gaugeRewards":[{"gaugeAddress":"0xc2efdbc1a21d82a677380380eb282a963a6a6ada","tokenPrice":1.0004593482853341,"name":"Curve.Fi USD Stablecoin from Mainnet","symbol":"crvUSD","decimals":"18","apy":0,"metaData":{"rate":"8267195767195767","periodFinish":1708788705},"tokenAddress":"0xaBEf652195F98A91E490f047A5006B71c85f058d"}],"gaugeCrvApy":[null,null],"usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":true,"exchange_extended":false},"creationTs":1706738200,"creationBlockNumber":32225654,"blockchainId":"xdai","registryId":"factory-stable-ng","factory":true}]}}'  # noqa: E501
        elif 'base' in url:
            data = '{"success":true,"data":{"poolData":[{"id":"factory-stable-ng-0","address":"0x63Eb7846642630456707C3efBb50A03c79B89D81","coinsAddresses":["0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913","0x59D9356E565Ab3A36dD77763Fc0d87fEaf85508C"],"decimals":["6","18"],"virtualPrice":"1038127731677528393","amplificationCoefficient":"1500","totalSupply":"96323776763917376762926","name":"USDC/USDM","implementationAddress":"0xf3A6aa40cf048a3960E9664847E9a7be025a390a","symbol":"usdc-usdm","implementation":"plainstableng","assetTypeName":"unknown","coins":[{"address":"0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913","usdPrice":1,"decimals":"6","isBasePoolLpToken":false,"symbol":"USDC","name":"USD Coin","poolBalance":"69704034393"},{"address":"0x59D9356E565Ab3A36dD77763Fc0d87fEaf85508C","usdPrice":0.9920451843592847,"decimals":"18","isBasePoolLpToken":false,"symbol":"USDM","name":"Mountain Protocol USD","poolBalance":"30298471535951393821337"}],"poolUrls":{"swap":["https://curve.finance/dex/#/base/pools/factory-stable-ng-0/swap"],"deposit":["https://curve.finance/dex/#/base/pools/factory-stable-ng-0/deposit"],"withdraw":["https://curve.finance/dex/#/base/pools/factory-stable-ng-0/withdraw"]},"lpTokenAddress":"0x63Eb7846642630456707C3efBb50A03c79B89D81","usdTotal":99761.48717368743,"isMetaPool":false,"usdTotalExcludingBasePool":99761.48717368743,"gaugeAddress":"0xa5ac7470555781974f8772f23191a749a413cba4","gaugeRewards":[],"gaugeCrvApy":[0,0],"usesRateOracle":false,"isBroken":false,"hasMethods":{"exchange_received":false,"exchange_extended":false},"creationTs":1702561647,"creationBlockNumber":7886150,"blockchainId":"base","registryId":"factory-stable-ng","factory":true}]}}'  # noqa: E501

        return json.loads(data)

    with patch(
        target='rotkehlchen.chain.evm.decoding.curve.curve_cache.request_get_dict',
        new=mock_requests_get_dict,
    ):
        inquirer.set_oracles_order([CurrentPriceOracle.DEFILLAMA])
        for chain_id in CURVE_CHAIN_ID:
            manager = inquirer.get_evm_manager(chain_id)
            manager.node_inquirer.ensure_cache_data_is_updated(
                cache_type=CacheType.CURVE_LP_TOKENS,
                query_method=query_curve_data,
                chain_id=manager.node_inquirer.chain_id,
                cache_key_parts=(str(manager.node_inquirer.chain_id.serialize_for_db()),),
            )

    with GlobalDBHandler().conn.write_ctx() as write_cursor:  # querying curve lp token price normally triggers curve cache query. Set all query ts to now, so it does not happen.  # noqa: E501
        write_cursor.execute('UPDATE general_cache SET last_queried_ts=? WHERE key LIKE ?', (ts_now(), 'CURVE_LP_TOKENS%'))  # noqa: E501

    for chain_id, (address, price) in tested_tokens.items():
        manager = inquirer.get_evm_manager(chain_id)
        get_or_create_evm_token(
            userdb=manager.node_inquirer.database,
            evm_address=string_to_evm_address(address),
            chain_id=chain_id,
            evm_inquirer=manager.node_inquirer,
            encounter=TokenEncounterInfo(description='test curve lp token', should_notify=False),
        )
        assert inquirer.find_usd_price(EvmToken(evm_address_to_identifier(
            address=address,
            chain_id=chain_id,
            token_type=TokenKind.ERC20,
        ))).is_close(price, max_diff='0.1')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_zero_supply_curve_lp_price(inquirer_defi: Inquirer):
    """Regression test for a division by zero error when querying the price of a curve lp token
    for a pool with zero supply."""
    with patch('rotkehlchen.chain.evm.decoding.curve.curve_cache.request_get_dict'):
        assert inquirer_defi.find_usd_price(
            asset=Asset('eip155:1/erc20:0xdBE35AAD9f07c631ECD29d72b9D1c226D099729e'),
        ) == ZERO_PRICE


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_kiln_receipt_token_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Kiln pooled staking receipt tokens (here Ledger Live psETH) are priced at their
    ETH exchange rate, which only grows from 1 as staking rewards accrue."""
    pseth_price = inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5DB5235b5C7e247488784986e58019fFFd98FdA4'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_KILN,
    ))
    assert FVal('1.05') < pseth_price / inquirer_defi.find_usd_price(A_ETH) < FVal('1.5')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_kiln_vault_token_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Kiln DeFi vault shares (here Ledger Live cwAaveUSDT) are priced at the amount of
    the underlying asset one share converts to, which only grows from 1 with interest."""
    vault_price = inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x924e38bdFDa04990Fc78FEc258E8B83B3478B1Af'),
        chain_id=ChainID.ETHEREUM,
        evm_inquirer=inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer,
        protocol=CPT_KILN,
        underlying_tokens=[UnderlyingToken(
            address=A_USDT.resolve_to_evm_token().evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    ))
    assert ONE < vault_price / inquirer_defi.find_usd_price(A_USDT) < FVal('1.5')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_kfee_price(inquirer):
    price = inquirer.find_usd_price(A_KFEE)
    assert FVal(price) == FVal(0.01)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_kfee_price_non_usd(inquirer):
    """Test that we can query KFEE price in non-USD currency"""
    kfee_eur_price = inquirer.find_price(from_asset=A_KFEE, to_asset=A_EUR)
    usd_eur_rate = inquirer.find_price(from_asset=A_USD, to_asset=A_EUR)
    assert kfee_eur_price.is_close(FVal(0.01) * usd_eur_rate), 'kfee price in EUR should be 0.01 USD * USD/EUR rate'  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_bsq_price_non_usd(inquirer: Inquirer) -> None:
    """Test that we can query BSQ price in non-USD currency"""
    bsq_eur_price = Inquirer.find_price(from_asset=A_BSQ, to_asset=A_EUR)
    btc_eur_price = Inquirer.find_price(from_asset=A_BTC, to_asset=A_EUR)
    assert bsq_eur_price.is_close(btc_eur_price * BTC_PER_BSQ, max_diff='0.0001'), 'BSQ price in EUR should be close to BTC price in EUR * BTC_PER_BSQ'  # noqa: E501


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_eur_pegged_asset_special_price(inquirer: Inquirer) -> None:
    """Test that assets in the EURe collection (collection 240) are priced
    using the EUR exchange rate via _get_special_prices."""
    # Verify the asset is loaded in the cached set
    assert A_ETH_EURE.identifier in Inquirer.eur_pegged_assets

    # Test pricing to USD: EUR→USD rate is used via _query_fiat_pair
    eur_usd_rate = Price(FVal('1.1'))
    with patch.object(Inquirer, '_query_fiat_pair', return_value=(eur_usd_rate, CurrentPriceOracle.FIAT)):  # noqa: E501
        assets_without_price, found_prices = Inquirer._get_special_prices(
            from_assets=[A_ETH_EURE],
            to_asset=A_USD,
        )

    assert len(assets_without_price) == 0
    assert A_ETH_EURE in found_prices
    price, oracle = found_prices[A_ETH_EURE]
    assert price == eur_usd_rate
    assert oracle == CurrentPriceOracle.FIAT

    # Test that when EUR→target price is unavailable, the asset is not priced
    with patch.object(Inquirer, '_query_fiat_pair', return_value=None):
        assets_without_price, found_prices = Inquirer._get_special_prices(
            from_assets=[A_ETH_EURE],
            to_asset=A_USD,
        )

    assert A_ETH_EURE not in found_prices
    assert A_ETH_EURE in assets_without_price


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_eur_pegged_asset_special_price_non_usd(inquirer: Inquirer) -> None:
    """Test that EURe collection assets are correctly priced in non-USD target currencies."""
    eur_jpy_rate = Price(FVal('162.5'))

    def mock_query_fiat_pair(base, quote):  # pylint: disable=unused-argument
        if base == A_EUR.resolve_to_fiat_asset() and quote == A_JPY.resolve_to_fiat_asset():
            return (eur_jpy_rate, CurrentPriceOracle.FIAT)
        return None

    with (
        patch.object(Inquirer, '_query_fiat_pair', side_effect=mock_query_fiat_pair),
        patch.object(Inquirer, 'find_price', return_value=ZERO_PRICE),
    ):
        assets_without_price, found_prices = Inquirer._get_special_prices(
            from_assets=[A_ETH_EURE, A_KFEE],
            to_asset=A_JPY,
        )

    # EURe should be priced at the EUR→JPY rate
    price, oracle = found_prices[A_ETH_EURE]
    assert price == eur_jpy_rate
    assert oracle == CurrentPriceOracle.FIAT
    # KFEE has a USD price of 0.01, but USD→JPY returned ZERO_PRICE, so it cannot be
    # converted to the target currency. It must be reported as unpriced rather than
    # returning the USD value labeled as JPY, which would corrupt the valuation.
    assert A_KFEE not in found_prices
    assert A_KFEE in assets_without_price


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_eur_pegged_collection_asset_to_crypto_target(inquirer: Inquirer) -> None:
    """EURe collection assets are worth 1 EUR and should be converted to crypto targets."""
    eur_btc_price = Price(FVal('0.000009'))
    with patch.object(Inquirer, 'find_price', return_value=eur_btc_price) as find_price_mock:
        prices = Inquirer.find_prices(from_assets=[A_ETH_EURE], to_asset=A_BTC, ignore_cache=True)

    assert prices[A_ETH_EURE] == eur_btc_price
    find_price_mock.assert_called_once_with(from_asset=A_EUR, to_asset=A_BTC)


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_eur_pegged_collection_asset_to_crypto_target_unavailable(inquirer: Inquirer) -> None:
    """Regression test for EURe collection assets when the target currency is crypto.

    If the EUR->target rate is unavailable, the collection main asset must remain in the
    unpriced list so the normal oracle fallback can assign ZERO_PRICE. Otherwise collection
    replacement later tries to copy a missing main-asset price and raises KeyError.
    """
    main_eure = Asset('eip155:1/erc20:0x39b8B6385416f4cA36a20319F70D28621895279D')
    with (
        patch.object(Inquirer, 'find_price', return_value=ZERO_PRICE),  # EUR->BTC unavailable
        patch.object(
            Inquirer,
            '_query_oracle_instances',
            return_value={main_eure: (ZERO_PRICE, CurrentPriceOracle.BLOCKCHAIN)},
        ),
    ):
        prices = Inquirer.find_prices(from_assets=[A_ETH_EURE], to_asset=A_BTC, ignore_cache=True)

    assert prices[A_ETH_EURE] == ZERO_PRICE


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_special_price_unpriced_when_target_rate_unavailable(inquirer: Inquirer) -> None:
    """Regression test: a special-asset USD price must not be returned labeled as a
    non-USD target currency when the USD->target rate is unavailable. Otherwise e.g. a
    0.01 USD KFEE value would be shown as 0.01 of the (very different) target currency.
    """
    with patch.object(Inquirer, 'find_price', return_value=ZERO_PRICE):  # USD->EUR unavailable
        assets_without_price, found_prices = Inquirer._get_special_prices(
            from_assets=[A_KFEE],
            to_asset=A_EUR,
        )
    assert A_KFEE not in found_prices, 'the USD value must not be returned as the EUR price'
    assert A_KFEE in assets_without_price

    # sanity: when the USD->EUR rate IS available, KFEE is converted correctly
    with patch.object(Inquirer, 'find_price', return_value=Price(FVal('0.9'))):
        assets_without_price, found_prices = Inquirer._get_special_prices(
            from_assets=[A_KFEE],
            to_asset=A_EUR,
        )
    assert A_KFEE not in assets_without_price
    assert found_prices[A_KFEE][0] == Price(FVal('0.009'))  # 0.01 USD * 0.9 USD/EUR


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_special_price_cached_for_non_usd_target(inquirer: Inquirer) -> None:
    """Regression test: for a non-USD target currency the underlying onchain USD price of a
    protocol/LP token must be queried only once and then served from cache (converted to the
    target currency). Previously only the USD price was cached while lookups used the
    (asset, target) key, so every balance refresh re-ran the underlying onchain price query
    (e.g. a curve/yearn multicall) for non-USD main currencies.
    """
    token = A_CRV  # a plain evm token that reaches the _maybe_get_evm_token_usd_price branch
    with (
        patch.object(
            Inquirer,
            '_maybe_get_evm_token_usd_price',
            return_value=(Price(FVal('1.05')), CurrentPriceOracle.BLOCKCHAIN),
        ) as usd_price_mock,
        patch.object(Inquirer, 'find_price', return_value=Price(FVal('0.9'))),  # USD->EUR rate
    ):
        first = Inquirer.find_prices(from_assets=[token], to_asset=A_EUR, ignore_cache=True)
        second = Inquirer.find_prices(from_assets=[token], to_asset=A_EUR)

    # the second (normal) refresh must hit the cache instead of re-querying the onchain price
    assert usd_price_mock.call_count == 1, 'onchain USD price must be queried only once across refreshes'  # noqa: E501
    assert first[token].is_close(FVal('1.05') * FVal('0.9'))  # 1.05 USD * 0.9 USD/EUR
    assert second[token] == first[token]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_asset_with_no_api_oracles(inquirer_defi: Inquirer) -> None:
    """Test that uniswap oracles correctly query USD price of assets."""
    price = inquirer_defi.find_usd_price(A_LINK, ignore_cache=True)
    inquirer_defi.set_oracles_order(oracles=[CurrentPriceOracle.UNISWAPV2])
    price_uni_v2 = inquirer_defi.find_usd_price(A_LINK, ignore_cache=True)
    inquirer_defi.set_oracles_order(oracles=[CurrentPriceOracle.UNISWAPV3])
    price_uni_v3 = inquirer_defi.find_usd_price(A_LINK, ignore_cache=True)

    assert price != ZERO_PRICE
    assert price_uni_v2 != ZERO_PRICE
    assert price_uni_v3 != ZERO_PRICE
    assert price != price_uni_v2
    assert price != price_uni_v3
    assert abs(price - price_uni_v2) / price < FVal('0.05')
    assert abs(price - price_uni_v3) / price < FVal('0.05')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_non_ethereum_evm_token(inquirer_defi, globaldb):
    """
    This test checks that `inquirer.find_usd_price` does not fail with
    "'NoneType' object has no attribute 'underlying_tokens'" when an evm token
    that's not from the Ethereum chain is passed.

    https://github.com/rotki/rotki/blob/a2cc1676f874ece1ddfe84686d8dfcc82ed6ffcf/rotkehlchen/inquirer.py#L611
    """
    address = string_to_evm_address('0x2656f02bc30427Ed9d380E20CEc5E04F5a7A50FE')
    evm_address_to_identifier(
        address=address,
        chain_id=ChainID.BINANCE_SC,
        token_type=TokenKind.ERC20,
    )
    token = EvmToken.initialize(
        address=address,
        chain_id=ChainID.BINANCE_SC,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='SLOUGI',
        symbol='SLOUGI',
    )
    globaldb.add_asset(token)

    # Since the asset is not from a valid chain the query will fail and return zero
    assert inquirer_defi.find_usd_price(EvmToken(token.identifier)) == ZERO


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_for_custom_assets(inquirer, database, globaldb):
    db_custom_assets = DBCustomAssets(database)
    db_custom_assets.add_custom_asset(CustomAsset.initialize(
        identifier='id',
        name='my name',
        custom_asset_type='oh my type',
    ))
    asset = Asset('id')
    # check that inquirer doesn't fail if there is no price for a custom asset
    assert inquirer.find_usd_price(asset) == ZERO
    globaldb.add_manual_latest_price(
        from_asset=asset,
        to_asset=A_USD,
        price=Price(FVal(10)),
    )
    Inquirer._cached_current_price.remove((asset, A_USD))
    assert inquirer.find_usd_price(asset) == Price(FVal(10))


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_with_custom_asset_as_target(inquirer, database):
    """Regression test for a custom asset used as the price target (to_asset).

    A custom asset has no oracles, so resolving the target to an AssetWithOracles inside
    _query_oracle_instances used to raise WrongAssetType and crash the query task. The
    leftover from_assets (which already missed the manual price layer) should instead be
    reported as unpriced (ZERO_PRICE) without raising.
    """
    DBCustomAssets(database).add_custom_asset(CustomAsset.initialize(
        identifier='custom-target-id',
        name='my custom target',
        custom_asset_type='oh my type',
    ))
    custom_target = Asset('custom-target-id')
    # BTC has no manual price into the custom asset, so it reaches _query_oracle_instances
    inquirer._oracle_instances = [MagicMock() for _ in inquirer._oracles]
    assert inquirer.find_price(from_asset=A_BTC, to_asset=custom_target) == ZERO_PRICE
    for oracle_instance in inquirer._oracle_instances:
        assert oracle_instance.query_current_price.call_count == 0


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_coingecko_handles_rate_limit(inquirer):
    """
    Test that the mechanism to ignore coingecko when the user gets rate limited works as expected
    """
    coingecko_api_calls = 0

    def mock_coingecko_return(url, *args, **kwargs):  # pylint: disable=unused-argument
        nonlocal coingecko_api_calls
        coingecko_api_calls += 1
        return MockResponse(HTTPStatus.TOO_MANY_REQUESTS, '{}')

    coingecko_patch = patch.object(inquirer._coingecko.session, 'get', side_effect=mock_coingecko_return)  # noqa: E501
    inquirer.set_oracles_order(oracles=[CurrentPriceOracle.COINGECKO])
    with coingecko_patch:
        # Query a price and get rate limited
        price = inquirer.find_usd_price(A_ETH)
        assert price == ZERO_PRICE
        assert inquirer._coingecko.last_rate_limit > 0
        # Now try again, since we are rate limited the price query will fail
        assert inquirer.find_usd_price(A_ETH, ignore_cache=True) == ZERO_PRICE
        # Change the last_rate_limit time to allow for further calls
        inquirer._coingecko.last_rate_limit = ts_now() - (DEFAULT_RATE_LIMIT_WAITING_TIME + 10)
        inquirer.find_usd_price(A_ETH, ignore_cache=True)
        # Check that the last price query contacted coingecko api
        assert coingecko_api_calls == 2


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_punishing_of_oracles_works(inquirer):
    defillama_patch = patch.object(inquirer._defillama.session, 'get', return_value=MockResponse(HTTPStatus.OK, '{"coins":{"coingecko:bitcoin":{"price":100.14,"symbol":"BTC","timestamp":1668592376,"confidence":0.99}}}'))  # noqa: E501
    coingecko_patch = patch.object(inquirer._coingecko.session, 'get', side_effect=requests.exceptions.RequestException('An unexpected error occurred!'))  # noqa: E501
    inquirer.set_oracles_order(oracles=[CurrentPriceOracle.COINGECKO, CurrentPriceOracle.DEFILLAMA])  # noqa: E501
    inquirer._coingecko.msg_aggregator = (msg_aggregator := MagicMock())

    with coingecko_patch as coingecko_mock, defillama_patch as defillama_mock:
        for counter in range(1, 7):
            assert inquirer.find_usd_price(A_BTC, ignore_cache=True) > ZERO_PRICE
            # check that coingecko is not called the sixth time and is already penalized.
            if counter == 6:
                assert coingecko_mock.call_count == 5
                assert inquirer._coingecko.is_penalized() is True
                msg_aggregator.add_message.assert_called_once_with(
                    message_type=WSMessageType.ORACLE_PENALIZED,
                    data={
                        'oracle': 'coingecko',
                        'reason': 'errors',
                        'penalty_duration': CachedSettings().oracle_penalty_duration,
                    },
                )
            else:
                assert coingecko_mock.called is True
                assert defillama_mock.called is True
                assert msg_aggregator.add_message.called is False

        # move the current time forward and check that coingecko is still penalized
        penalty_duration = CachedSettings().oracle_penalty_duration
        with freeze_time(datetime.datetime.fromtimestamp(
                ts_now() + penalty_duration / 2,
                tz=datetime.UTC,
        )):
            assert inquirer._coingecko.is_penalized() is True

        # move the current time forward. The penalty expired but the probe still fails,
        # so coingecko stays penalized without any real query reaching it
        with freeze_time(datetime.datetime.fromtimestamp(
                ts_now() + penalty_duration + 1,
                tz=datetime.UTC,
        )):
            assert inquirer._coingecko.is_penalized() is True
            assert coingecko_mock.call_count == 6  # only the probe
            assert msg_aggregator.add_message.call_count == 2  # told again it is set aside
            assert msg_aggregator.add_message.call_args.kwargs['data']['reason'] == 'timeout'

    # with the probe answering again the penalty is lifted once it expires
    with (
        freeze_time(datetime.datetime.fromtimestamp(ts_now() + 2 * penalty_duration + 2, tz=datetime.UTC)),  # noqa: E501
        patch.object(inquirer._coingecko.session, 'get', return_value=MockResponse(HTTPStatus.OK, '{"gecko_says":"(V3) To the Moon!"}')) as coingecko_mock,  # noqa: E501
    ):
        assert inquirer._coingecko.is_penalized() is False
        assert coingecko_mock.call_count == 1
        assert inquirer._coingecko.is_penalized() is False
        assert coingecko_mock.call_count == 1  # probed once, not on every check
        assert msg_aggregator.add_message.call_count == 2  # recovery is not a penalty


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_oracle_timeout_penalizes_immediately(inquirer):
    """A host that accepts the connection and then goes silent is set aside after a single
    timeout instead of stalling threshold-many price queries for the full read timeout each"""
    defillama_patch = patch.object(inquirer._defillama.session, 'get', return_value=MockResponse(HTTPStatus.OK, '{"coins":{"coingecko:bitcoin":{"price":100.14,"symbol":"BTC","timestamp":1668592376,"confidence":0.99}}}'))  # noqa: E501
    coingecko_patch = patch.object(inquirer._coingecko.session, 'get', side_effect=requests.exceptions.ReadTimeout('Read timed out.'))  # noqa: E501
    inquirer.set_oracles_order(oracles=[CurrentPriceOracle.COINGECKO, CurrentPriceOracle.DEFILLAMA])  # noqa: E501

    inquirer._coingecko.msg_aggregator = (msg_aggregator := MagicMock())
    with defillama_patch, coingecko_patch as coingecko_mock:
        for _ in range(3):
            assert inquirer.find_usd_price(A_BTC, ignore_cache=True) > ZERO_PRICE

        assert coingecko_mock.call_count == 1
        assert inquirer._coingecko.is_penalized() is True

    msg_aggregator.add_message.assert_called_once_with(
        message_type=WSMessageType.ORACLE_PENALIZED,
        data={
            'oracle': 'coingecko',
            'reason': 'timeout',
            'penalty_duration': CachedSettings().oracle_penalty_duration,
        },
    )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_yearn_vaults_v2_price(inquirer_defi, globaldb):
    """
    When this test was written yearn vaults query was relying in the underlying token
    being correctly recorded in the global DB. To emulate that we make sure one is
    missing.

    This test makes sure if underlying token is missing the chain is asked for it
    and it's recorded in the DB, so that next time price is asked, that remote query
    is not done again.
    """
    yvusdc = EvmToken('eip155:1/erc20:0x5f18C75AbDAe578b483E5F43f12a39cF75b973a9')
    yvdai = EvmToken('eip155:1/erc20:0xdA816459F1AB5631232FE5e97a05BBBb94970c95')

    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE from underlying_tokens_list WHERE parent_token_entry=?',
            (yvdai.identifier,),
        )

    for token, underlying_token in ((yvusdc, A_USDC), (yvdai, A_DAI)):
        price = inquirer_defi.find_yearn_price(token, 'YEARN_VAULT_V2')
        assert price is not None

        with globaldb.conn.read_ctx() as cursor:
            result = globaldb.fetch_underlying_tokens(cursor, token.identifier)
            assert result and result[0].address == underlying_token.resolve_to_evm_token().evm_address  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_yearn_vaults_v3_price(
        database: DBHandler,
        inquirer_defi: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """Check that we can find the price of a yearn v3 vault asset.
    The v3 assets are retrieved via query_yearn_vaults when the app runs,
    so the vault asset isn't in the global db yet and must be added manually here.
    """
    crvusd_address = string_to_evm_address('0xf939E0A03FB07F59A73314E73794Be0E57ac1b4E')
    yvcrvusd = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xBF319dDC2Edc1Eb6FDf9910E39b37Be221C8805F'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='yvcrvUSD-2',
        name='crvUSD-2 yVault',
        decimals=18,
        protocol=CPT_YEARN_V3,
        started=Timestamp(1713104219),
        underlying_tokens=[UnderlyingToken(
            address=crvusd_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )

    price = inquirer_defi.find_yearn_price(yvcrvusd, 'YEARN_VAULT_V3')
    assert price is not None

    with globaldb.conn.read_ctx() as cursor:
        result = globaldb.fetch_underlying_tokens(cursor, yvcrvusd.identifier)
        assert result and result[0].address == crvusd_address


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_gearbox_lp_price(inquirer: Inquirer, arbitrum_one_manager: ArbitrumOneManager):
    dwethv3 = EvmToken('eip155:42161/erc20:0x04419d3509f13054f60d253E0c79491d9E683399')
    sdwethv3 = EvmToken('eip155:42161/erc20:0x6773fF780Dd38175247795545Ee37adD6ab6139a')

    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE from underlying_tokens_list WHERE parent_token_entry=?',
            (sdwethv3.identifier,),
        )
    inquirer.inject_evm_managers([(ChainID.ARBITRUM_ONE, arbitrum_one_manager)])
    for token, underlying_token in ((sdwethv3, A_WETH_ARB), (dwethv3, A_WETH_ARB)):
        price = inquirer.find_gearbox_price(token)
        assert price is not None

        with GlobalDBHandler().conn.read_ctx() as cursor:
            result = GlobalDBHandler.fetch_underlying_tokens(cursor, token.identifier)
            assert result and result[0].address == underlying_token.resolve_to_evm_token().evm_address  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_protocol_price_fallback_to_oracle(inquirer_defi):
    """Test that if the onchain price query fails for a known protocol token,
    the external oracles are still queried and provide us (potentially) with an answer
    """
    yvusdc = EvmToken('eip155:1/erc20:0x5f18C75AbDAe578b483E5F43f12a39cF75b973a9')
    yearn_patch = patch('rotkehlchen.inquirer.get_underlying_asset_price', side_effect=lambda *args: (None, None))  # noqa: E501
    with yearn_patch:
        price = inquirer_defi.find_usd_price(yvusdc)
    assert price is not None and price != ZERO


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_yearn_v1_vault_token_price(inquirer_defi):
    """Regression test for https://github.com/rotki/rotki/pull/8838
    Similar prices were found by this method with and without the change in PR 8838
    """
    assert inquirer_defi.find_usd_price(A_YV1_USDC).is_close(FVal(1.10959), max_diff=1e-5)
    assert inquirer_defi.find_usd_price(A_YV1_WETH).is_close(FVal(2555.94460), max_diff=1e-5)
    assert inquirer_defi.find_usd_price(A_YV1_DAI).is_close(FVal(1.15431), max_diff=1e-5)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_cache_is_hit_for_collection(inquirer: Inquirer):
    """Test that the price for a collection is saved to cache and not queried for every asset.

    Querying one member of a multi-chain collection (wstETH on mainnet) and then another member
    (wstETH on optimism) must return the same price with only a single oracle query, since every
    member normalizes to the collection main asset on cache lookup.
    """
    wsteth = Asset('eip155:1/erc20:0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0')
    wsteth_op = Asset('eip155:10/erc20:0x1F32b1c2345538c0c6f582fCB022739c4A194Ebb')
    with mock.patch.object(
        Inquirer,
        '_query_oracle_instances',
        wraps=inquirer._query_oracle_instances,
    ) as oracle_query:
        wsteth_price = inquirer.find_usd_price(wsteth)
        wsteth_op_price = inquirer.find_usd_price(wsteth_op)

    assert wsteth_price != ZERO_PRICE
    assert wsteth_op_price == wsteth_price
    assert oracle_query.call_count == 1


def _cache_and_return_price(
        from_assets: list[Asset],
        to_asset: Asset,
        price: Price,
) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
    """Act as the oracles do for a found price: cache it, then return it"""
    for asset in from_assets:
        Inquirer.set_cached_price(
            cache_key=(asset, to_asset),
            cached_price=CachedPriceEntry(price=price, time=ts_now(), oracle=CurrentPriceOracle.COINGECKO),  # noqa: E501
        )
    return dict.fromkeys(from_assets, (price, CurrentPriceOracle.COINGECKO))


def _signal_waiters(arrived: threading.Semaphore) -> Any:
    """Patch the wait for an in-flight price so each waiter releases `arrived` before waiting"""
    original_wait = Inquirer._wait_inflight_price

    def wait(entry: Any) -> None:
        arrived.release()
        original_wait(entry)

    return mock.patch.object(Inquirer, '_wait_inflight_price', side_effect=wait)


def _start_price_threads(
        inquirer: Inquirer,
        num_threads: int,
        results: list[Price],
        errors: list[BaseException],
) -> list[threading.Thread]:
    def price_eth() -> None:
        try:
            results.append(inquirer.find_usd_price(A_ETH))
        except BaseException as e:  # collected to be asserted on by the test
            errors.append(e)

    threads = [threading.Thread(target=price_eth) for _ in range(num_threads)]
    for thread in threads:
        thread.start()
    return threads


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_concurrent_price_queries_hit_oracle_once(inquirer: Inquirer) -> None:
    """Concurrent callers pricing the same asset must share one oracle query.

    The owner is held inside the oracle until every other caller has missed the (still empty)
    cache and is waiting for it, so without coalescing each of them would query the oracle.
    """
    num_waiters, in_oracle, release, arrived = 4, threading.Event(), threading.Event(), threading.Semaphore(0)  # noqa: E501
    results: list[Price] = []
    errors: list[BaseException] = []

    def slow_oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        in_oracle.set()
        assert release.wait(timeout=10)
        return _cache_and_return_price(from_assets, to_asset, Price(FVal(2)))

    with (
        _signal_waiters(arrived),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=slow_oracle_query) as oracle_query,  # noqa: E501
    ):
        threads = _start_price_threads(inquirer, 1, results, errors)
        assert in_oracle.wait(timeout=10)
        threads += _start_price_threads(inquirer, num_waiters, results, errors)
        assert all(arrived.acquire(timeout=10) for _ in range(num_waiters))
        release.set()
        for thread in threads:
            thread.join(timeout=20)

    assert errors == []
    assert oracle_query.call_count == 1
    assert results == [Price(FVal(2))] * (num_waiters + 1)


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_forced_price_supersedes_pending_query(inquirer: Inquirer) -> None:
    """A forced query fetches immediately and an older reply cannot overwrite its price."""
    started, release = threading.Event(), threading.Event()
    results: list[Price] = []
    errors: list[BaseException] = []

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            ignore_cache: bool = False,
            **kwargs: Any,
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        if not ignore_cache:
            started.set()
            assert release.wait(timeout=10)
        return _cache_and_return_price(
            from_assets, to_asset, Price(FVal(2 if ignore_cache else 1)),
        )

    with (
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query),
        mock.patch.object(Inquirer, '_wait_inflight_price', side_effect=AssertionError),
    ):
        thread = _start_price_threads(inquirer, 1, results, errors)[0]
        try:
            assert started.wait(timeout=10)
            assert inquirer.find_usd_price(A_ETH, ignore_cache=True) == 2
        finally:
            release.set()
            thread.join(timeout=10)

    assert errors == []
    assert results == [Price(ONE)]
    assert (cached := Inquirer.get_cached_current_price_entry((A_ETH, A_USD))) is not None
    assert cached.price == 2


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_cached_between_cache_check_and_claim_is_not_queried_again(
        inquirer: Inquirer,
) -> None:
    """A caller that missed the cache, and only claims after another caller has queried,
    cached and released the same price, must take the cached price instead of querying."""
    missed_cache, other_done = threading.Event(), threading.Event()
    results: list[Price] = []
    original_preprocess = Inquirer._preprocess_assets_to_query

    def preprocess(*args: Any, **kwargs: Any) -> Any:
        result = original_preprocess(*args, **kwargs)
        if threading.current_thread() is not threading.main_thread():
            missed_cache.set()
            assert other_done.wait(timeout=10)
        return result

    with (
        mock.patch.object(Inquirer, '_preprocess_assets_to_query', side_effect=preprocess),
        mock.patch.object(
            Inquirer,
            '_query_oracle_instances',
            side_effect=lambda from_assets, to_asset, skip_onchain=False: _cache_and_return_price(from_assets, to_asset, Price(FVal(2))),  # noqa: E501
        ) as oracle_query,
    ):
        thread = threading.Thread(target=lambda: results.append(inquirer.find_usd_price(A_ETH)))
        thread.start()
        assert missed_cache.wait(timeout=10)
        assert inquirer.find_usd_price(A_ETH) == Price(FVal(2))  # claims, queries and releases
        other_done.set()
        thread.join(timeout=10)

    assert oracle_query.call_count == 1
    assert results == [Price(FVal(2))]


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_waiters_of_failed_owner_retry_once(inquirer: Inquirer) -> None:
    """If the owner of a price query raises, its waiters must not all retry. One of them
    queries again and the others take its result."""
    num_waiters, in_oracle, release, arrived = 4, threading.Event(), threading.Event(), threading.Semaphore(0)  # noqa: E501
    results: list[Price] = []
    errors: list[BaseException] = []

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        if not in_oracle.is_set():  # the owner
            in_oracle.set()
            assert release.wait(timeout=10)
            raise RemoteError('owner failed', cause=FailureCause.NETWORK)
        return _cache_and_return_price(from_assets, to_asset, Price(FVal(2)))

    with (
        _signal_waiters(arrived),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query) as oracle_query_mock,  # noqa: E501
    ):
        threads = _start_price_threads(inquirer, 1, results, errors)
        assert in_oracle.wait(timeout=10)
        threads += _start_price_threads(inquirer, num_waiters, results, errors)
        assert all(arrived.acquire(timeout=10) for _ in range(num_waiters))
        release.set()
        for thread in threads:
            thread.join(timeout=20)

    assert [str(x) for x in errors] == ['owner failed']
    assert oracle_query_mock.call_count == 2
    assert results == [Price(FVal(2))] * num_waiters
    assert len(Inquirer._inflight_prices) == 0


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_waiters_of_expired_owner_retry_once(inquirer: Inquirer) -> None:
    """If the owner of a price query misses its deadline, one waiter takes the query over and
    the others wait for it. The late owner must not remove the entry of the one taking over."""
    num_waiters, arrived = 4, threading.Semaphore(0)
    in_first, release_first = threading.Event(), threading.Event()
    in_second, release_second = threading.Event(), threading.Event()
    results: list[Price] = []
    errors: list[BaseException] = []

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        in_query, release = (in_second, release_second) if in_first.is_set() else (in_first, release_first)  # noqa: E501
        in_query.set()
        assert release.wait(timeout=10)
        return _cache_and_return_price(from_assets, to_asset, Price(FVal(2)))

    with (
        mock.patch('rotkehlchen.inquirer.INFLIGHT_PRICE_WAIT_SECS', 3),
        _signal_waiters(arrived),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query) as oracle_query_mock,  # noqa: E501
    ):
        threads = _start_price_threads(inquirer, 1, results, errors)
        assert in_first.wait(timeout=10)
        threads += _start_price_threads(inquirer, num_waiters, results, errors)
        assert all(arrived.acquire(timeout=10) for _ in range(num_waiters))
        assert in_second.wait(timeout=10)  # the deadline passed and one waiter took over
        release_first.set()  # the late owner finishes while the takeover is still running
        threads[0].join(timeout=10)
        assert len(Inquirer._inflight_prices) == 1  # the takeover's entry is still registered
        release_second.set()
        for thread in threads:
            thread.join(timeout=20)

    assert errors == []
    assert oracle_query_mock.call_count == 2
    assert results == [Price(FVal(2))] * (num_waiters + 1)


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_cancelled_waiter_stops_promptly(inquirer: Inquirer) -> None:
    """A task waiting on another call's price query must stop soon after being cancelled
    instead of waiting for the owner or the deadline."""
    in_oracle, release, arrived = threading.Event(), threading.Event(), threading.Semaphore(0)
    token, errors = CancellationToken(), []

    def slow_oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        in_oracle.set()
        assert release.wait(timeout=10)
        return _cache_and_return_price(from_assets, to_asset, Price(FVal(2)))

    def cancellable_waiter() -> None:
        try:
            run_cancellable(token, inquirer.find_usd_price, A_ETH)
        except TaskCancelledError as e:
            errors.append(e)

    with (
        _signal_waiters(arrived),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=slow_oracle_query),
    ):
        threads = _start_price_threads(inquirer, 1, [], [])
        assert in_oracle.wait(timeout=10)
        threads.append(waiter := threading.Thread(target=cancellable_waiter))
        waiter.start()
        assert arrived.acquire(timeout=10)
        start = monotonic()
        token.cancel('test')
        waiter.join(timeout=10)
        assert monotonic() - start < 1
        release.set()
        threads[0].join(timeout=10)

    assert len(errors) == 1


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_cancelled_waiter_does_not_take_published_price(inquirer: Inquirer) -> None:
    """A waiting task cancelled right before the owner publishes its result must stop
    instead of taking the result and carrying on.

    The cancellation check interval is raised so that the wait can only end by the owner
    publishing, which is the path that has to check for cancellation too."""
    in_oracle, release, arrived = threading.Event(), threading.Event(), threading.Semaphore(0)
    token, errors = CancellationToken(), []
    owner_results: list[Price] = []
    results: list[Price] = []

    def slow_oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        in_oracle.set()
        assert release.wait(timeout=10)
        return _cache_and_return_price(from_assets, to_asset, Price(FVal(2)))

    def cancellable_waiter() -> None:
        try:
            results.append(run_cancellable(token, inquirer.find_usd_price, A_ETH))
        except TaskCancelledError as e:
            errors.append(e)

    with (
        mock.patch('rotkehlchen.inquirer.INFLIGHT_PRICE_CANCEL_CHECK_SECS', 30),
        _signal_waiters(arrived),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=slow_oracle_query),
    ):
        threads = _start_price_threads(inquirer, 1, owner_results, [])
        assert in_oracle.wait(timeout=10)
        threads.append(waiter := threading.Thread(target=cancellable_waiter))
        waiter.start()
        assert arrived.acquire(timeout=10)
        token.cancel('test')
        release.set()
        for thread in threads:
            thread.join(timeout=10)

    assert owner_results == [Price(FVal(2))]
    assert results == []
    assert len(errors) == 1


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_query_of_old_session_is_not_shared_after_clear(inquirer: Inquirer) -> None:
    """A call made after Inquirer.clear() (logout) must not wait on, or take the result of,
    a price query that was started before it."""
    in_oracle, release = threading.Event(), threading.Event()

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        if not in_oracle.is_set():  # the query of the old session
            in_oracle.set()
            assert release.wait(timeout=10)
            return {x: (Price(FVal(1)), CurrentPriceOracle.COINGECKO) for x in from_assets}
        return {x: (Price(FVal(2)), CurrentPriceOracle.COINGECKO) for x in from_assets}

    with (
        mock.patch('rotkehlchen.inquirer.INFLIGHT_PRICE_WAIT_SECS', 5),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query) as oracle_query_mock,  # noqa: E501
    ):
        threads = _start_price_threads(inquirer, 1, [], [])
        assert in_oracle.wait(timeout=10)
        Inquirer.clear()
        start = monotonic()
        assert inquirer.find_usd_price(A_ETH) == Price(FVal(2))
        assert monotonic() - start < 2  # did not wait for the old session's query
        release.set()
        threads[0].join(timeout=10)

    assert oracle_query_mock.call_count == 2
    assert len(Inquirer._inflight_prices) == 0


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_nested_price_query_does_not_wait_on_own_claim(inquirer: Inquirer) -> None:
    """A price handler pricing a component asset while its outer call owns that asset's claim
    must query it directly instead of waiting for a result it is itself blocking."""
    nested_prices: list[Price] = []

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,  # pylint: disable=unused-argument
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        if A_BTC in from_assets and len(nested_prices) == 0:  # price ETH while owning ETH
            nested_prices.append(inquirer.find_usd_price(A_ETH))
        return {x: (Price(FVal(2)), CurrentPriceOracle.COINGECKO) for x in from_assets}

    start = monotonic()
    with (
        mock.patch('rotkehlchen.inquirer.INFLIGHT_PRICE_WAIT_SECS', 5),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query),
    ):
        prices = inquirer.find_usd_prices([A_ETH, A_BTC])

    assert monotonic() - start < 2  # nobody sat out the wait timeout
    assert prices[A_ETH] == prices[A_BTC] == Price(FVal(2))
    assert nested_prices == [Price(FVal(2))]
    assert len(Inquirer._inflight_prices) == 0  # the nested call released nothing it didn't claim


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_nested_price_queries_of_two_threads_do_not_deadlock(inquirer: Inquirer) -> None:
    """Two threads that each hold claims and then price an asset the other one claimed
    (as a liquidity token handler pricing its underlying would) must not wait on each other."""
    barrier = threading.Barrier(2, timeout=5)  # both threads hold their claims before nesting
    finished: list[list[Asset]] = []

    def oracle_query(
            from_assets: list[Asset],
            to_asset: Asset,  # pylint: disable=unused-argument
            skip_onchain: bool = False,  # pylint: disable=unused-argument
    ) -> dict[Asset, tuple[Price, CurrentPriceOracle]]:
        if A_BTC in from_assets or A_DAI in from_assets:  # the outer calls, not the nested ones
            barrier.wait()
            inquirer.find_usd_price(A_USDC if A_BTC in from_assets else A_ETH)
        return {x: (Price(FVal(2)), CurrentPriceOracle.COINGECKO) for x in from_assets}

    def price(assets: list[Asset]) -> None:
        inquirer.find_usd_prices(assets)
        finished.append(assets)

    start = monotonic()
    with (
        mock.patch('rotkehlchen.inquirer.INFLIGHT_PRICE_WAIT_SECS', 3),
        mock.patch.object(Inquirer, '_query_oracle_instances', side_effect=oracle_query),
    ):
        threads = [
            threading.Thread(target=price, args=([A_BTC, A_ETH],)),
            threading.Thread(target=price, args=([A_DAI, A_USDC],)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

    assert len(finished) == 2  # both threads priced everything without raising
    assert monotonic() - start < 2  # nobody sat out the wait timeout


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@requires_env([TestEnvironment.NIGHTLY])
def test_usd_price(inquirer: Inquirer, globaldb: GlobalDBHandler):
    """Check that price is queried for tokens in different chains using defillama"""
    inquirer.set_oracles_order(oracles=[CurrentPriceOracle.DEFILLAMA])
    globaldb.add_asset(EvmToken.initialize(
        address=string_to_evm_address('0x66a2A913e447d6b4BF33EFbec43aAeF87890FBbc'),
        chain_id=ChainID.BOBA,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='USDC',
        symbol='USDC',
    ))
    globaldb.add_asset(EvmToken.initialize(
        address=string_to_evm_address('0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7'),
        chain_id=ChainID.AVALANCHE,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Wrapped Avax',
        symbol='WAVAX',
    ))

    globaldb.add_asset(EvmToken.initialize(
        address=string_to_evm_address('0x15C3Eb3B621d1Bff62CbA1c9536B7c1AE9149b57'),
        chain_id=ChainID.EVMOS,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='USD Coin on Axelar',
        symbol='USDC',
    ))
    globaldb.add_asset(EvmToken.initialize(
        address=string_to_evm_address('0xA8CE8aee21bC2A48a5EF670afCc9274C7bbbC035'),
        chain_id=ChainID.POLYGON_ZKEVM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='USD Coin',
        symbol='USDC',
    ))

    for token in (  # era, nova and celo are not tracked by coingecko
        Asset('eip155:1/erc20:0xC18360217D8F7Ab5e7c516566761Ea12Ce7F9D72'),  # ethereum
        Asset('eip155:10/erc20:0x4200000000000000000000000000000000000006'),  # optimism
        Asset('eip155:56/erc20:0x111111111117dC0aa78b770fA6A738034120C302'),  # binance
        Asset('eip155:100/erc20:0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),  # gnosis
        Asset('eip155:137/erc20:0x0000000000000000000000000000000000001010'),  # polygon
        Asset('eip155:250/erc20:0x841FAD6EAe12c286d1Fd18d1d525DFfA75C7EFFE'),  # fantom
        Asset('eip155:8453/erc20:0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA'),  # base
        Asset('eip155:42161/erc20:0x5979D7b546E38E414F7E9822514be443A4800529'),  # arb
        Asset('eip155:43114/erc20:0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7'),  # avax
        Asset('eip155:288/erc20:0x66a2A913e447d6b4BF33EFbec43aAeF87890FBbc'),  # boba
        Asset('eip155:1101/erc20:0xA8CE8aee21bC2A48a5EF670afCc9274C7bbbC035'),  # zkevm
    ):
        price = inquirer.find_usd_price(token)
        assert price != ZERO


@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.parametrize(('endpoint', 'provider_capabilities'), [
    ('https://persisted-archive-status.example.com', None),
    ('https://eth.llamarpc.com', (False, True)),
    ('https://eth-mainnet.public.blastapi.io', (False, False)),
])
@pytest.mark.parametrize('stored_archive_status', [None, True, False])
@pytest.mark.parametrize('stored_pruned_status', [None, True, False])
def test_connect_rpc_reuses_persisted_capabilities(
        ethereum_inquirer: EthereumInquirer,
        database,
        stored_archive_status: bool | None,
        stored_pruned_status: bool | None,
        endpoint: str,
        provider_capabilities: tuple[bool, bool] | None,
):
    node = WeightedNode(
        node_info=NodeName(
            name='persisted archive status',
            endpoint=endpoint,
            owned=True,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
        active=True,
        weight=ONE,
    )
    database.add_rpc_node(node)
    database.set_rpc_node_capabilities(node.node_info, stored_archive_status, stored_pruned_status)

    web3 = MagicMock()
    web3.is_connected.return_value = True
    web3.net.version = '1'
    web3.eth.block_number = 1
    with (
        patch.object(
            ethereum_inquirer,
            '_init_web3',
            return_value=(web3, node.node_info.endpoint),
        ),
        patch.object(
            ethereum_inquirer,
            'determine_capabilities',
            return_value=(True, False),
        ) as probe,
        patch.object(ethereum_inquirer, '_have_archive', return_value=True) as archive_probe,
        patch.object(ethereum_inquirer, '_is_pruned', return_value=False) as pruned_probe,
    ):
        success, message = ethereum_inquirer.attempt_connect(node=node.node_info)

    assert success is True
    assert message == ''
    if provider_capabilities is not None:
        assert database.get_rpc_node_capabilities(node.node_info) == (
            stored_archive_status, stored_pruned_status,
        )
        assert ethereum_inquirer.rpc_mapping[node.node_info].is_archive is provider_capabilities[0]
        assert ethereum_inquirer.rpc_mapping[node.node_info].is_pruned is provider_capabilities[1]
        probe.assert_not_called()
        archive_probe.assert_not_called()
        pruned_probe.assert_not_called()
        return

    assert database.get_rpc_node_capabilities(node.node_info) == (True, False)
    assert ethereum_inquirer.rpc_mapping[node.node_info].is_archive is True
    assert ethereum_inquirer.rpc_mapping[node.node_info].is_pruned is False
    if stored_archive_status is not True and stored_pruned_status is not False:
        probe.assert_called_once_with(web3)
    else:
        probe.assert_not_called()
        assert archive_probe.call_count == (stored_archive_status is not True)
        assert pruned_probe.call_count == (stored_pruned_status is not False)


@pytest.mark.parametrize('change_endpoint', [False, True])
def test_rpc_node_edit_preserves_capabilities_only_for_same_endpoint(database, change_endpoint):
    node = database.get_rpc_nodes(SupportedBlockchain.ETHEREUM)[0]
    database.set_rpc_node_capabilities(node.node_info, is_archive=True, is_pruned=False)
    edited_node = replace(
        node,
        node_info=node.node_info._replace(
            name='edited node',
            endpoint=(
                'https://edited-node.example.com' if change_endpoint else node.node_info.endpoint
            ),
        ),
    )
    database.update_rpc_node(edited_node)

    assert database.get_rpc_node_capabilities(edited_node.node_info) == (
        (None, None) if change_endpoint else (True, False)
    )


@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.parametrize('block_identifier', [123, 'latest'])
@pytest.mark.parametrize('response', [
    {'error': {'code': -32000, 'message': 'missing trie node'}},
    {'error': {'code': -32000, 'message': 'header not found'}},
    {'error': {'code': -32000, 'message': 'state not available'}},
    {'error': {'code': -32000, 'message': 'historical state pruned'}},
    {'error': {'code': -32005, 'message': 'rate limit exceeded'}},
    {'error': {'code': 3, 'message': 'execution reverted'}},
    {'result': '0x'},
    requests.Timeout('query timed out'),
])
def test_failed_archive_query_preserves_capabilities(
        ethereum_inquirer: EthereumInquirer,
        database,
        block_identifier,
        response,
):
    node = WeightedNode(
        node_info=NodeName(
            name='failing archive node',
            endpoint='https://failing-archive-node.example.com',
            owned=True,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
        active=True,
        weight=ONE,
    )
    database.add_rpc_node(node)
    database.set_rpc_node_capabilities(node.node_info, is_archive=True, is_pruned=False)
    web3 = Web3(HTTPProvider(node.node_info.endpoint))
    web3.middleware_onion.clear()
    ethereum_inquirer.rpc_mapping[node.node_info] = RPCNode(
        rpc_client=web3,
        is_pruned=False,
        is_archive=True,
    )
    with (
        patch.object(
            web3.provider,
            'make_request',
            side_effect=response if isinstance(response, requests.Timeout) else None,
            return_value=(
                None if isinstance(response, requests.Timeout) else
                {'jsonrpc': '2.0', 'id': 1, **response}
            ),
        ) as request,
        pytest.raises(RemoteError),
    ):
        ethereum_inquirer.call_contract(
            contract_address=(address := A_DAI.resolve_to_evm_token().evm_address),
            abi=ethereum_inquirer.contracts.erc20_abi,
            method_name='balanceOf',
            arguments=[address],
            call_order=[node],
            block_identifier=block_identifier,
        )

    assert request.call_count >= 1
    assert database.get_rpc_node_capabilities(node.node_info) == (True, False)
    assert ethereum_inquirer.rpc_mapping[node.node_info].is_archive is True
    if isinstance(response, requests.Timeout):
        assert node.node_info.name not in ethereum_inquirer.failed_to_connect_nodes
        assert ethereum_inquirer.is_node_in_cooldown(node.node_info)
        assert node not in ethereum_inquirer.get_archive_call_order()


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('network_mocking', [False])
def test_connect_rpc_with_hex_chainid(ethereum_inquirer: EthereumInquirer):
    """Test that connecting to an RPC that returns the chain id as an hex value
    instead of an integer works correctly
    """
    success, msg = ethereum_inquirer.attempt_connect(
        node=NodeName(
            name='reth',
            endpoint='https://eth.merkle.io',
            owned=True,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
    )
    assert success is True and msg == ''


@pytest.mark.parametrize('network_mocking', [False])
def test_connect_rpc_with_broken_version_response(ethereum_inquirer: EthereumInquirer):
    """Test that a node replying to net_version with a non-string result, such as an error
    object, only fails the connection instead of raising and killing the querying task"""
    with (
        patch('web3.main.Web3.is_connected', return_value=True),
        patch(
            'web3.net.Net.version',
            new_callable=PropertyMock,
            return_value={'code': 503, 'message': 'server unavailable'},
        ),
    ):
        success, msg = ethereum_inquirer.attempt_connect(
            node=NodeName(
                name='broken node',
                endpoint='https://1rpc.io/eth',
                owned=False,
                blockchain=SupportedBlockchain.ETHEREUM,
            ),
        )

    assert success is False
    assert 'unexpected node version response' in msg


@pytest.mark.parametrize('error', [
    requests.HTTPError('410 Client Error: Gone for url: https://eth1.lava.build/'),
    requests.ConnectionError('Failed to resolve eth1.lava.build'),
])
def test_connect_rpc_failure_reports_reason(ethereum_inquirer: EthereumInquirer, error):
    """Test that a dead node's connection failure carries the reason the request failed"""
    with patch.object(HTTPProvider, 'make_request', side_effect=error):
        success, msg = ethereum_inquirer.attempt_connect(node=NodeName(
            name='dead node',
            endpoint='https://eth1.lava.build',
            owned=False,
            blockchain=SupportedBlockchain.ETHEREUM,
        ))

    assert success is False
    assert str(error) in msg


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fake_symbol_doesnt_query_cc(inquirer: Inquirer):
    """Test that a token that has the symbol of another token (like USDC) doesn't trigger
    a price query"""
    with patch.object(inquirer._cryptocompare, '_get_api_key', return_value=ApiKey('test')):
        inquirer.set_oracles_order(oracles=[CurrentPriceOracle.CRYPTOCOMPARE])
    token = EvmToken.initialize(
        address=string_to_evm_address('0x9fca10428566808CC9175412491dF4681cF39cE4'),
        chain_id=ChainID.GNOSIS,
        token_kind=TokenKind.ERC20,
        name='Fake USDC',
        symbol='USDC',
        decimals=18,
    )
    assert inquirer.find_usd_price(token) == ZERO


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_recursion_in_inquirer(inquirer: Inquirer, globaldb: GlobalDBHandler):
    """Test that if a token has itself as underlying token we don't create an
    infinite recursion querying its price"""
    a_usdt = A_USDT.resolve_to_evm_token()
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO underlying_tokens_list(identifier, weight, parent_token_entry) '
            'VALUES(?, ?, ?)',
            (a_usdt.identifier, '1', a_usdt.identifier),
        )

    AssetResolver.clean_memory_cache(A_USDT.identifier)
    assert inquirer.find_usd_price(A_USDT) != ZERO


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_recursion_handling_in_inquirer(inquirer: Inquirer, globaldb: GlobalDBHandler):
    """This is a regression test that checks for the handling of the recursion error in the inquirer."""  # noqa: E501
    a_usdt = A_USDT.resolve_to_evm_token()
    with globaldb.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO price_history(from_asset, to_asset, source_type, price, timestamp) VALUES(?, ?, ?, ?, ?)',  # noqa: E501
            (a_usdt.identifier, A_BTC.identifier, 'E', '5', ts_now()),
        )
        write_cursor.execute(
            'INSERT INTO price_history(from_asset, to_asset, source_type, price, timestamp) VALUES(?, ?, ?, ?, ?)',  # noqa: E501
            (A_BTC.identifier, a_usdt.identifier, 'E', '2', ts_now()),
        )

    price, oracle = inquirer.find_usd_price_and_oracle(A_USDT)
    assert oracle == CurrentPriceOracle.MANUALCURRENT
    assert price == Price(FVal('10.010'))


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_vthor_price(inquirer_defi: Inquirer, database: DBHandler):
    """Test that we can query price for vTHOR using the ratio that it maintains with THOR"""
    inquirer_defi._oracle_instances = [inquirer_defi._defillama]
    get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xa5f2211B9b8170F694421f2046281775E8468044'),
        chain_id=ChainID.ETHEREUM,
        symbol='THOR',
        name='THORSwap Token',
        decimals=18,
    )
    get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x815C23eCA83261b6Ec689b60Cc4a58b54BC24D8D'),
        chain_id=ChainID.ETHEREUM,
        symbol='vTHOR',
        name='vTHOR',
        decimals=18,
    )

    price = inquirer_defi.find_usd_price(
        asset=Asset('eip155:1/erc20:0x815C23eCA83261b6Ec689b60Cc4a58b54BC24D8D'),
    )
    assert price.is_close(FVal(0.97656), max_diff='1e-5')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_morpho_vault_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Test that we get the correct price for Morpho vault tokens."""
    usual_boosted_usdc_vault = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xd63070114470f685b75B74D60EEc7c1113d33a3D'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='USUALUSDC+',
        name='Usual Boosted USDC',
        decimals=18,
        protocol=CPT_MORPHO,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    price = inquirer_defi.find_usd_price(asset=usual_boosted_usdc_vault)
    assert price.is_close(FVal(1.02611), max_diff='1e-5')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_balancer_pool_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Test that we get the correct price for Balancer pool tokens."""
    pufeth_wseth_token = get_or_create_evm_token(  # v2 pool
        userdb=database,
        evm_address=string_to_evm_address('0x63E0d47A6964aD1565345Da9bfA66659F4983F02'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='pufETH/wstETH',
        name='Balancer pufETH/wstETH',
        decimals=18,
        protocol=CPT_BALANCER_V2,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ), UnderlyingToken(
            address=string_to_evm_address('0xD9A442856C234a39a81a089C06451EBAa4306a72'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        )],
    )
    prf_usdc_token = get_or_create_evm_token(  # v1 pool without liquidity
        userdb=database,
        evm_address=string_to_evm_address('0x19AD01cDc68d831F8E97A2CF9f552D16315eF175'),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        symbol='50PRF-50USDC',
        name='Balancer CoW AMM 50 PRF 50 USDC',
        decimals=18,
        protocol=CPT_BALANCER_V1,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0x1310952Bc5594852459Ee45bfD0df70b34Ac5509'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ), UnderlyingToken(
            address=string_to_evm_address('0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        )],
    )
    ring_wsteth_token = get_or_create_evm_token(  # v1 pool with liquidity
        userdb=database,
        evm_address=string_to_evm_address('0xAeF24dd15Ad265319A5F0Bfa53bF3CD328375B7B'),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        symbol='BCoW-50RING-50wstETH',
        name='Balancer CoW AMM 50 RING 50 wstETH',
        decimals=18,
        protocol=CPT_BALANCER_V1,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0x9e523234D36973f9e38642886197D023C88e307e'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ), UnderlyingToken(
            address=string_to_evm_address('0x5979D7b546E38E414F7E9822514be443A4800529'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        )],
    )
    bal_weth_token = get_or_create_evm_token(  # v2 weighted pool
        userdb=database,
        evm_address=string_to_evm_address('0x5c6Ee304399DBdB9C8Ef030aB642B10820DB8F56'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='B-80BAL-20WETH',
        name='Balancer 80 BAL 20 WETH',
        decimals=18,
        protocol=CPT_BALANCER_V2,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0xba100000625a3754423978a60c9317c58a424e3D'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.8'),
        ), UnderlyingToken(
            address=string_to_evm_address('0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.2'),
        )],
    )
    price = inquirer_defi.find_usd_price(asset=bal_weth_token)
    assert price.is_close(FVal('0.6438844087'), max_diff='1e-8')

    # composable stable pool, whose own BPT is excluded from its tokens and supply.
    # It was drained in the November 2025 exploit, hence the tiny price.
    price = inquirer_defi.find_usd_price(asset=pufeth_wseth_token)
    assert price.is_close(FVal('0.0000536156952'), max_diff='1e-14')

    price = inquirer_defi.find_usd_price(asset=ring_wsteth_token)
    assert price.is_close(FVal('1.3063961883'), max_diff='1e-8')

    price = inquirer_defi.find_usd_price(asset=prf_usdc_token)
    assert price == ZERO_PRICE  # This CoW AMM pool has zero liquidity and supply, so ZERO_PRICE is correct  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_balancer_v3_pool_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    oseth_waweth_token = get_or_create_evm_token(  # v3 pool
        userdb=database,
        evm_address=string_to_evm_address('0x57c23c58B1D8C3292c15BEcF07c62C5c52457A42'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='osETH-waWETH',
        name='Balancer osETH-waWETH',
        decimals=18,
        protocol=CPT_BALANCER_V3,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0x0bfc9d54Fc184518A81162F8fB99c2eACa081202'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ), UnderlyingToken(
            address=string_to_evm_address('0xf1C9acDc66974dFB6dEcB12aA385b9cD01190E38'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        )],
    )
    fluid_wsteth_weth_token = get_or_create_evm_token(  # another v3 pool
        userdb=database,
        evm_address=string_to_evm_address('0x6b31a94029fd7840d780191B6D63Fa0D269bd883'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='Surge Fluid wstETH-wETH',
        name='Balancer Surge Fluid wstETH-wETH',
        decimals=18,
        protocol=CPT_BALANCER_V3,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address('0x2411802D8BEA09be0aF8fD8D08314a63e706b29C'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ), UnderlyingToken(
            address=string_to_evm_address('0x90551c1795392094FE6D29B758EcCD233cFAa260'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        )],
    )

    wrapped_tokens = (  # Aave static aTokens, which are ERC4626 vaults
        '0x7Bc3485026Ac48b6cf9BaF0A377477Fff5703Af8',
        '0xC71Ea051a5F82c67ADcF634c36FFE6334793D24C',
        '0xD4fa2D31b7968E448877f69A96DE69f5de8cD23E',
    )
    boosted_stables_token = get_or_create_evm_token(  # v3 pool of ERC4626 wrapped tokens
        userdb=database,
        evm_address=string_to_evm_address('0x85B2b559bC2D21104C4DEFdd6EFcA8A20343361D'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='Aave GHO/USDT/USDC',
        name='Balancer Aave GHO/USDT/USDC',
        decimals=18,
        protocol=CPT_BALANCER_V3,
        underlying_tokens=[UnderlyingToken(
            address=string_to_evm_address(address),
            token_kind=TokenKind.ERC20,
            weight=FVal(1) / 3,
        ) for address in wrapped_tokens],
    )
    price = inquirer_defi.find_usd_price(asset=oseth_waweth_token)
    assert price.is_close(FVal('1493.9754197779'), max_diff='1e-8')

    price = inquirer_defi.find_usd_price(asset=fluid_wsteth_weth_token)
    assert price.is_close(FVal('1505.8228657521'), max_diff='1e-8')

    price = inquirer_defi.find_usd_price(asset=boosted_stables_token)
    assert price.is_close(FVal('1.0621243181'), max_diff='1e-8')

    # when no oracle prices the ERC4626 wrapped tokens, their underlying tokens are used
    real_find_usd_prices = Inquirer.find_usd_prices
    with patch.object(
        target=Inquirer,
        attribute='find_usd_prices',
        side_effect=lambda assets, **kwargs: {
            asset: ZERO_PRICE if asset.identifier.split(':')[-1] in wrapped_tokens else price
            for asset, price in real_find_usd_prices(assets, **kwargs).items()
        },
    ):
        assert FVal('1.0621342670').is_close(get_balancer_pool_price(
            pool_token=boosted_stables_token,
            evm_inquirer=inquirer_defi.get_evm_manager(chain_id=ChainID.ETHEREUM).node_inquirer,
            inquirer=inquirer_defi,
        ), max_diff='1e-8')


def _price_mocked_balancer_v2_pool(
        balances: list[int],
        total_supply: int,
        prices: dict[str, Price],
        token_b: Literal['broken', 'plain', 'vault'],
        pool_decimals: int | None = 18,
) -> tuple[Price, MagicMock, MagicMock]:
    """Price a mocked v2 pool of tokens A and B, with no node or oracle queried.

    `prices` maps token addresses to their oracle price. Token B is either `broken`
    (creating it as an asset fails), a `plain` token, or an ERC4626 `vault` wrapping
    token U one to one. Returns the price, the token creation mock and the price query mock.
    """
    def call_contract(method_name: str, arguments: list[int] | None = None, **_: Any) -> Any:
        if method_name == 'asset' and token_b != 'vault':
            raise RemoteError('not an ERC4626 vault', cause=FailureCause.REMOTE_REJECTED)

        return {
            'getPoolId': b'',
            'getPoolTokens': (['A', 'B'], balances, 0),
            'totalSupply': total_supply,
            'asset': 'U',
            'convertToAssets': arguments[0] if arguments else 0,
        }[method_name]

    def create_token(evm_address: str, **_: Any) -> MagicMock:
        if evm_address == 'B' and token_b == 'broken':
            raise NotERC20Conformant('B is broken')
        return MagicMock(identifier=evm_address, decimals=18)

    (evm_inquirer := MagicMock()).call_contract.side_effect = call_contract
    (inquirer := MagicMock()).find_usd_prices.side_effect = lambda assets: {
        asset: prices.get(asset.identifier, ZERO_PRICE) for asset in assets
    }
    with patch(
        'rotkehlchen.chain.evm.decoding.balancer.utils.get_or_create_evm_token',
        side_effect=create_token,
    ) as create_token_mock:
        return get_balancer_pool_price(
            pool_token=MagicMock(
                protocol=CPT_BALANCER_V2,
                evm_address='P',
                decimals=pool_decimals,
            ),
            evm_inquirer=evm_inquirer,
            inquirer=inquirer,
        ), create_token_mock, inquirer.find_usd_prices


def test_balancer_pool_price_skips_empty_and_drained_tokens() -> None:
    """An empty pool and a token the pool holds none of are never created or priced."""
    price, create_token_mock, find_prices_mock = _price_mocked_balancer_v2_pool(
        balances=[0, 0],
        total_supply=0,
        prices={},
        token_b='plain',
    )
    assert price == ZERO_PRICE
    assert create_token_mock.call_count == 0
    assert find_prices_mock.call_count == 0

    # B can't be created, so the pool is only priced if the drained B is skipped
    price, create_token_mock, find_prices_mock = _price_mocked_balancer_v2_pool(
        balances=[2 * 10**18, 0],
        total_supply=10**18,
        prices={'A': Price(FVal(3))},
        token_b='broken',
    )
    assert price == FVal(6)
    assert [x.kwargs['evm_address'] for x in create_token_mock.call_args_list] == ['A']
    assert [[a.identifier for a in x.args[0]] for x in find_prices_mock.call_args_list] == [['A']]


def test_balancer_pool_price_missing_supply_decimals() -> None:
    assert _price_mocked_balancer_v2_pool(
        balances=[10**18, 10**18],
        total_supply=10**18,
        prices={'A': Price(ONE), 'B': Price(ONE)},
        token_b='plain',
        pool_decimals=None,
    )[0] == ZERO_PRICE


@pytest.mark.parametrize(('token_b', 'prices', 'expected'), [
    ('plain', {'A': Price(FVal(2))}, ZERO_PRICE),  # B has no price
    ('vault', {'A': Price(FVal(2))}, ZERO_PRICE),  # nor does the token U that B wraps
    ('vault', {'A': Price(FVal(2)), 'U': Price(FVal(5))}, FVal(7)),  # B is priced from U
])
def test_balancer_pool_price_unpriced_token(
        token_b: Literal['plain', 'vault'],
        prices: dict[str, Price],
        expected: FVal,
) -> None:
    """A pool with a token that has no price is not priced, rather than understated."""
    assert _price_mocked_balancer_v2_pool(
        balances=[10**18, 10**18],
        total_supply=10**18,
        prices=prices,
        token_b=token_b,
    )[0] == expected


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('vault', [False, True])
def test_balancer_price_recovers_after_metadata_timeout(database, inquirer_defi, vault):
    fixed_token = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        name='Fixed token',
        symbol='FIXED',
        decimals=18,
    )
    missing_token = EvmToken.initialize(
        address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
    )
    GlobalDBHandler.add_asset(missing_token)
    wrapper = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        name='Vault',
        symbol='VAULT',
        decimals=18,
    )
    component = wrapper if vault else missing_token
    pool = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        name='Balancer LP',
        symbol='BPT',
        decimals=18,
        protocol=CPT_BALANCER_V2,
        underlying_tokens=[UnderlyingToken(
            address=token.evm_address,
            token_kind=TokenKind.ERC20,
            weight=FVal('0.5'),
        ) for token in (fixed_token, component)],
    )
    for token in (fixed_token, missing_token):
        GlobalDBHandler.add_manual_latest_price(from_asset=token, to_asset=A_USD, price=Price(ONE))

    evm_inquirer = inquirer_defi.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    with (
        patch.object(evm_inquirer, 'call_contract', side_effect=lambda method_name, **_: {
            'getPoolId': b'pool id',
            'getPoolTokens': (
                [fixed_token.evm_address, component.evm_address],
                [10**18, 10**18 if vault else 100 * 10**6],
                0,
            ),
            'totalSupply': 10**18,
            'asset': missing_token.evm_address,
            'convertToAssets': 100 * 10**6,
        }[method_name]),
        patch.object(evm_inquirer, 'get_erc20_contract_info_and_missing', side_effect=[
            TokenQueryFailed('metadata timed out'),
            ({'name': 'Six decimal token', 'symbol': 'SIX', 'decimals': 6}, frozenset()),
        ]) as metadata,
        patch.object(Inquirer, '_query_oracle_instances', return_value={}),
    ):
        assert inquirer_defi.find_usd_price(pool) == ZERO_PRICE
        assert inquirer_defi.find_usd_price(pool) == FVal(101)
        assert inquirer_defi.find_usd_price(pool) == FVal(101)
        assert metadata.call_count == 2


@pytest.mark.parametrize(('protocol', 'method', 'vault_result'), [
    (CPT_BEETS_V2, 'getPoolTokens', (['underlying'], [10**18], 0)),
    (CPT_BEETS_V3, 'getPoolTokenInfo', (['underlying'], [], [10**18], [])),
])
def test_beets_pool_pricing_uses_its_vault_version(protocol, method, vault_result):
    underlying = MagicMock(identifier='underlying', decimals=18)
    inquirer = MagicMock()
    inquirer.find_usd_prices.return_value = {underlying: Price(FVal('5'))}
    evm_inquirer = MagicMock()
    evm_inquirer.call_contract.side_effect = lambda method_name, **kwargs: {
        'getPoolId': b'pool id',
        method: vault_result,
        'totalSupply': 10**18,
    }[method_name]
    with patch(
        'rotkehlchen.chain.evm.decoding.balancer.utils.get_or_create_evm_token',
        return_value=underlying,
    ):
        assert get_balancer_pool_price(
            pool_token=MagicMock(protocol=protocol, evm_address=make_evm_address(), decimals=18),
            evm_inquirer=evm_inquirer,
            inquirer=inquirer,
        ) == FVal('5')


def test_balancer_snapshot_prices_an_untagged_lp_token(database, inquirer_defi):
    pool = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        name='Balancer LP',
        symbol='BPT',
        decimals=18,
    )
    assert pool.protocol is None
    with (
        patch(
            'rotkehlchen.inquirer.balancer_snapshot_addresses',
            return_value={pool.evm_address: 2},
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses',
            return_value={pool.evm_address},
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value={
                'chain_id': ChainID.ETHEREUM.value,
                'version': 2,
                'block': 23_000_000,
                'pools': [{
                    'address': pool.evm_address,
                    'name': pool.name,
                    'symbol': pool.symbol,
                    'decimals': pool.decimals,
                    'tokens': [make_evm_address()],
                    'gauges': [],
                }],
            },
        ) as request,
        patch(
            'rotkehlchen.inquirer.get_balancer_pool_price',
            return_value=(expected := Price(FVal('5'))),
        ) as price_pool,
    ):
        assert inquirer_defi._maybe_get_evm_token_usd_price(pool) == (expected, CurrentPriceOracle.BLOCKCHAIN)  # noqa: E501  # pylint: disable=protected-access
        request.assert_called_once()
        price_pool.assert_called_once()
        assert price_pool.call_args.kwargs['pool_token'].protocol == CPT_BALANCER_V2


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_curve_lending_vault_price(
        inquirer_defi: Inquirer,
        ethereum_vault_token: EvmToken,
) -> None:
    """Test that we get the correct price for Curve lending vault tokens."""
    assert inquirer_defi.find_usd_price(asset=ethereum_vault_token) == FVal('0.001070537672945388847465')  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_savings_crvusd_price(inquirer_defi: Inquirer) -> None:
    """Test that we get the correct price for scrvUSD token"""
    price = inquirer_defi.find_usd_price(asset=Asset('eip155:1/erc20:0x0655977FEb2f289A4aB78af67BAB0d17aAb84367'))  # noqa: E501
    assert price == FVal('1.041968030723485250')


@pytest.mark.vcr(filter_query_parameters=['apikey'], match_on=['uri', 'method', 'body'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_pendle_yield_tokens_prices(database: DBHandler, inquirer_defi: Inquirer) -> None:
    """Test that we get the correct prices for Pendle yield tokens"""
    sy_lbtc = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xaee0844A089d4De3677CDB1d0AE4595a89963E78'),
        chain_id=ChainID.BASE,
        token_kind=TokenKind.ERC20,
        symbol='SY-LBTC',
        name='SY-LBTC',
        decimals=8,
        protocol=CPT_PENDLE,
    )
    pt_frax_usdc = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x5fe30Ac5cb1aBB0e44CdffB2916c254AEb368650'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='PT-FRAX-USDC',
        name='PT FRAX-USDC',
        decimals=18,
        protocol=CPT_PENDLE,
    )
    yt_wsteth = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x1DFe41cc7F7860BA7f1076ca6d0fedD707c87A00'),
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        symbol='YT-wstETH',
        name='YT-wstETH',
        decimals=18,
        protocol=CPT_PENDLE,
    )
    wbeth_lpt = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x080f52A881ba96EEE2268682733C857c560e5dd4'),
        chain_id=ChainID.BINANCE_SC,
        token_kind=TokenKind.ERC20,
        symbol='PENDLE-LPT',
        name='LP wBETH',
        decimals=18,
        protocol=CPT_PENDLE,
    )

    price = inquirer_defi.find_usd_price(asset=wbeth_lpt)
    assert price == FVal('3924.2561187168935')

    price = inquirer_defi.find_usd_price(asset=yt_wsteth)
    assert price == ZERO_PRICE

    price = inquirer_defi.find_usd_price(asset=pt_frax_usdc)
    assert price == FVal('0.9995812288525858')

    price = inquirer_defi.find_usd_price(asset=sy_lbtc)
    assert price == FVal('86045.28028742706')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_stakedao_gauge_price(ethereum_inquirer: EthereumInquirer, database: DBHandler, inquirer_defi: Inquirer) -> None:  # noqa: E501
    """Test that we get the correct prices for StakeDAO gauges"""
    sdcrv_gauge = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x7f50786A0b15723D741727882ee99a0BF34e3466'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='sdCRV-gauge',
        name='Stake DAO sdCRV Gauge',
        decimals=18,
        protocol=CPT_STAKEDAO,
        underlying_tokens=[
            UnderlyingToken(
                address=get_or_create_evm_token(
                    userdb=database,
                    evm_address=string_to_evm_address('0xD1b5651E55D4CeeD36251c61c50C889B36F6abB5'),
                    chain_id=ChainID.ETHEREUM,
                    token_kind=TokenKind.ERC20,
                    symbol='sdCRV',
                    name='Stake DAO CRV',
                    decimals=18,
                ).evm_address,
                token_kind=TokenKind.ERC20,
                weight=ONE,
            ),
        ],
    )
    oeth_weth_gauge = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_inquirer=ethereum_inquirer,
        evm_address=string_to_evm_address('0x3311bfA7853892CAaBA24C58B4365AAeD6fe64e4'),
        chain_id=ChainID.ETHEREUM,
        protocol=CPT_STAKEDAO,
        underlying_tokens=[UnderlyingToken(
            address=get_or_create_evm_token(
                userdb=ethereum_inquirer.database,
                evm_inquirer=ethereum_inquirer,
                evm_address=string_to_evm_address('0xcc7d5785AD5755B6164e21495E07aDb0Ff11C2A8'),
                chain_id=ChainID.ETHEREUM,
                protocol=CPT_CURVE,
            ).evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    with patch.object(
        target=inquirer_defi.get_evm_manager(chain_id=ChainID.ETHEREUM),
        attribute='assure_curve_cache_is_queried_and_decoder_updated',
    ):  # prevent curve cache update.
        assert inquirer_defi.find_usd_price(oeth_weth_gauge) == FVal('2665.123154399471')

    assert inquirer_defi.find_usd_price(sdcrv_gauge) == FVal('0.372365')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_beefy_finance_vaults_price(ethereum_inquirer: EthereumInquirer, database: DBHandler, inquirer_defi: Inquirer) -> None:  # noqa: E501
    """Test that we get the correct prices for Beefy finance vaults"""
    moo_usdc_usdf_vault = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x0014E0be19De3118b5b29842dd1696a2A98EB9Db'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='mooCurveUSDC-USDf',
        name='Moo Curve USDC-USDf',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
        underlying_tokens=[
            UnderlyingToken(
                address=get_or_create_evm_token(
                    userdb=database,
                    evm_address=string_to_evm_address('0x72310DAAed61321b02B08A547150c07522c6a976'),
                    chain_id=ChainID.ETHEREUM,
                    token_kind=TokenKind.ERC20,
                    symbol='USDC/USDf',
                    name='USDC/USDf',
                    decimals=18,
                ).evm_address,
                token_kind=TokenKind.ERC20,
                weight=ONE,
            ),
        ],
    )
    assert inquirer_defi.find_usd_price(moo_usdc_usdf_vault) == FVal('1.0074269375538866276900513693847072')  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_beefy_finance_boost_vault_price(
        database: DBHandler,
        inquirer_defi: Inquirer,
) -> None:
    """Test that we get the correct price for Beefy finance boost vault (rmoo) tokens.
    This particular vault is a bit special - it wraps a clm vault (cowVelomooBIFI-USDC) in a
    standard vault (mooBeefyVeloMooBIFI-USDC), which is then boosted (rmooBeefyVeloMooBIFI-USDC).
    """
    moo_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x436001D53b77cB0AA636F8124C65dC2c92A46D91'),
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        symbol='mooBeefyVeloMooBIFI-USDC',
        name='Moo Beefy Velo mooBIFI-USDC',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
        underlying_tokens=[UnderlyingToken(
            address=get_or_create_evm_token(
                userdb=database,
                evm_address=string_to_evm_address('0xD4768E30180786e875a4909472c9826b18931E43'),
                chain_id=ChainID.OPTIMISM,
                token_kind=TokenKind.ERC20,
                symbol='cowVelomooBIFI-USDC',
                name='Cow Velo mooBIFI-USDC',
                decimals=18,
                protocol=CPT_BEEFY_FINANCE,
            ).evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    rmoo_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xc36Ae0469EC19EefD6923f2e4445a782644A0371'),
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        symbol='rmooBeefyVeloMooBIFI-USDC',
        name='Reward Moo Beefy Velo mooBIFI-USDC',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
        underlying_tokens=[UnderlyingToken(
            address=moo_token.evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    assert inquirer_defi.find_usd_price(rmoo_token) == FVal('58.80633126452384511790859841155348819836104460605700')  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_beefy_finance_clm_vaults_price(
        database: DBHandler,
        inquirer_defi: Inquirer,
) -> None:
    """Test that we get the correct prices for Beefy finance CLM vault tokens.
    Checks both the cow token and the rcow token (reward pool token that always has the
    same price as the cow token)
    """
    cow_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xc0Fdb17dd0811e9a6855b9bb0C6c0bbC2194C98F'),
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        symbol='cowUniswapOpUSDC-WETH',
        name='Cow Uniswap Op USDC-WETH',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
    )
    rcow_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0x2e6513098909aF0de22648ed7EDF2E529E4D34b2'),
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        symbol='rcowUniswapOpUSDC-WETH',
        name='Reward Cow Uniswap Arb WBTC-USDT',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
        underlying_tokens=[UnderlyingToken(
            address=cow_token.evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    cow_price = inquirer_defi.find_usd_price(cow_token)
    rcow_price = inquirer_defi.find_usd_price(rcow_token)
    assert cow_price == rcow_price == FVal('2867.90676977741868831673')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_beefy_finance_reward_pool_vault_price(ethereum_inquirer: EthereumInquirer, database: DBHandler, inquirer_defi: Inquirer) -> None:  # noqa: E501
    """Test that we get the correct prices for Beefy finance reward pool vaults"""
    vault_token = get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xb1F131437e314614313aAb3a3016FA05c1b0e087'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='rBIFI',
        name='Beefy Reward Pool',
        decimals=18,
        protocol=CPT_BEEFY_FINANCE,
        underlying_tokens=[UnderlyingToken(
            address=get_or_create_evm_token(
                userdb=database,
                evm_address=string_to_evm_address('0xB1F1ee126e9c96231Cc3d3fAD7C08b4cf873b1f1'),
                chain_id=ChainID.ETHEREUM,
                token_kind=TokenKind.ERC20,
                symbol='BIFI',
                name='Beefy',
                decimals=18,
                coingecko='beefy-finance',
            ).evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    assert inquirer_defi.find_usd_price(vault_token) == FVal('185.4')


@pytest.mark.vcr(
    match_on=['etherscan_matcher', 'rpc_body_matcher'],
    filter_headers=['Cookie', 'X-API-Key'],
)
@pytest.mark.parametrize((
    'arbitrum_one_manager_connect_at_start',
    'base_manager_connect_at_start',
    'optimism_manager_connect_at_start',
    'binance_sc_manager_connect_at_start',
), [tuple(
    (WeightedNode(node_info=node, active=True, weight=ONE),) for node in (
        NodeName('Arb1', 'https://arb1.arbitrum.io/rpc', True, SupportedBlockchain.ARBITRUM_ONE),
        NodeName('Base', 'https://mainnet.base.org', True, SupportedBlockchain.BASE),
        NodeName('OP', 'https://mainnet.optimism.io', True, SupportedBlockchain.OPTIMISM),
        NodeName('BSC', 'https://bsc-dataseed.binance.org', True, SupportedBlockchain.BINANCE_SC),
    )
)], ids=['public-rpc'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_uniswap_v3_position_price(
        database: DBHandler,
        inquirer_defi: Inquirer,
) -> None:
    """Value active liquidity and claimable tokens on each supported Uniswap V3 chain."""
    inquirer_defi.set_oracles_order([CurrentPriceOracle.DEFILLAMA])

    def get_position_price(
            token_address: ChecksumEvmAddress,
            token_id: str,
            chain_id: ChainID,
    ) -> Price:
        return inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
            userdb=database,
            evm_address=token_address,
            chain_id=chain_id,
            token_kind=TokenKind.ERC721,
            symbol=f'UNI-V3-POS-{token_id}',
            name=f'Uniswap V3 Positions #{token_id}',
            collectible_id=token_id,
            protocol=CPT_UNISWAP_V3,
        ))

    assert get_position_price(
        token_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        token_id='1428219',
        chain_id=ChainID.ETHEREUM,
    ).is_close(FVal('6910.39741'), max_diff='1e-5')

    assert get_position_price(
        token_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        token_id='5811571',
        chain_id=ChainID.ARBITRUM_ONE,
    ).is_close(FVal('99.19091'), max_diff='1e-5')

    assert get_position_price(
        token_address=string_to_evm_address('0x03a520b32C04BF3bEEf7BEb72E919cf822Ed34f1'),
        token_id='7038079',
        chain_id=ChainID.BASE,
    ).is_close(FVal('5060.85681'), max_diff='1e-5')

    assert get_position_price(
        token_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        token_id='3020522',
        chain_id=ChainID.POLYGON_POS,
    ).is_close(FVal('3194.57429'), max_diff='1e-5')

    assert get_position_price(
        token_address=string_to_evm_address('0xC36442b4a4522E871399CD717aBDD847Ab11FE88'),
        token_id='1151657',
        chain_id=ChainID.OPTIMISM,
    ).is_close(FVal('345.29325'), max_diff='1e-5')
    assert get_position_price(
        token_address=string_to_evm_address('0x7b8A01B39D58278b5DE7e48c8449c9f4F5170613'),
        token_id='3024647',
        chain_id=ChainID.BINANCE_SC,
    ).is_close(FVal('995.61779'), max_diff='1e-5')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_uniswap_v4_position_price(database: DBHandler, inquirer_defi: Inquirer) -> None:
    assert inquirer_defi.find_usd_price(asset=get_or_create_evm_token(
        userdb=database,
        evm_address=string_to_evm_address('0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869'),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC721,
        collectible_id='61912',
        symbol='UNI-V4-POS-61912',
        name='Uniswap V4 Positions #61912',
        protocol=CPT_UNISWAP_V4,
    )).is_close(FVal('122.70417'), max_diff='1e-5')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_xwoo_price(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        database: DBHandler,
        inquirer_defi: Inquirer,
) -> None:
    """Test that we get the correct price for WOOFi's xWOO token"""
    xwoo_token = get_or_create_evm_token(
        userdb=database,
        evm_inquirer=arbitrum_one_inquirer,
        evm_address=string_to_evm_address('0x9321785D257b3f0eF7Ff75436a87141C683DC99d'),
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        protocol=CPT_WOO_FI,
        underlying_tokens=[UnderlyingToken(
            address=get_or_create_evm_token(
                userdb=database,
                evm_inquirer=arbitrum_one_inquirer,
                evm_address=string_to_evm_address('0xcAFcD85D8ca7Ad1e1C6F82F651fA15E33AEfD07b'),
                chain_id=ChainID.ARBITRUM_ONE,
                token_kind=TokenKind.ERC20,
            ).evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    assert inquirer_defi.find_usd_price(xwoo_token).is_close('0.018658', max_diff='1e-6')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_find_woo_fi_supercharger_vault_token_price(
        optimism_inquirer: OptimismInquirer,
        database: DBHandler,
        inquirer_defi: Inquirer,
) -> None:
    """Test that we get the correct price for a WOOFi supercharger vault token."""
    vault_token = get_or_create_evm_token(
        userdb=database,
        evm_inquirer=optimism_inquirer,
        evm_address=string_to_evm_address('0xcA7184eA1cb4cF04d49Bf219c49a39231299dA26'),  # weOP
        chain_id=ChainID.OPTIMISM,
        token_kind=TokenKind.ERC20,
        protocol=CPT_WOO_FI,
        underlying_tokens=[UnderlyingToken(
            address=A_OP.resolve_to_evm_token().evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    )
    assert inquirer_defi.find_usd_price(vault_token).is_close('0.142405', max_diff='1e-6')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.freeze_time('2024-10-21 18:00:00 GMT')
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fiat_to_fiat(inquirer):
    """Test that fiat to fiat works for current prices and goes through the fiat oracle path"""
    inquirer.set_oracles_order([CurrentPriceOracle.COINGECKO, CurrentPriceOracle.DEFILLAMA])
    with patch.object(Inquirer, '_query_fiat_pair', wraps=Inquirer._query_fiat_pair) as _query_fiat_pair:  # noqa: E501, RUF052
        price = inquirer.find_price(A_USD, A_EUR)
        assert price == FVal('0.924303')
        _query_fiat_pair.assert_called_once_with(
            base=A_USD.resolve_to_fiat_asset(),
            quote=A_EUR.resolve_to_fiat_asset(),
        )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_price_of_assets_in_collection(inquirer):
    """
    Test that the inquirer can correctly find the USD price of the main asset and
    secondary assets in a collection.

    Checks that:
    - The price of the main asset (DAI) is close to the expected price of 1 USD.
    - The price of the secondary asset (xDAI) is the same as the main asset price.
    """
    dai_price = inquirer.find_usd_price(A_DAI)
    assert dai_price.is_close(Price(ONE), max_diff='0.01')

    xdai_price = inquirer.find_usd_price(A_XDAI)
    assert xdai_price == dai_price


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_errors_web3_logs():
    """
    1rpc.io/gnosis has a limit of 1000 logs per query. This test
    ensure that the amount of queries made to the node is the minimum
    possible and that the limits are respected. Also tests that errors
    from `Web3Exception` are processed correctly in the logs logic.

    We had an issue where the error was not handled properly and block_range
    was getting reset after every successful query.
    """
    provider = HTTPProvider(
        endpoint_uri='https://1rpc.io/gnosis',
        request_kwargs={'timeout': 10},
    )
    web3 = Web3(provider=provider)
    address = '0xc37b40ABdB939635068d3c5f13E7faF686F03B65'
    count = 0
    make_request = web3.HTTPProvider.make_request
    start_block, end_block = 50000, 60000

    def wrapper(*args, **kwargs):
        nonlocal count
        count += 1
        return make_request(*args, **kwargs)

    _, filter_args = construct_event_filter_params(
        event_abi=find_matching_event_abi(abi=ADDED_RECEIVER_ABI, event_name='AddedReceiver'),
        abi_codec=Web3().codec,
        contract_address=BLOCKREWARDS_ADDRESS,
        argument_filters={'receiver': address},
        from_block=start_block,
        to_block=end_block,
    )
    with patch.object(web3.HTTPProvider, 'make_request', new=wrapper):
        _query_web3_get_logs(
            web3=web3,
            filter_args=filter_args,
            from_block=start_block,
            to_block=end_block,
            contract_address=BLOCKREWARDS_ADDRESS,
            event_name='AddedReceiver',
            argument_filters={'receiver': address},
            initial_block_range=20000,
        )
        assert count == math.ceil((end_block - start_block) / 999) + 1  # + 1 is the failed request


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_bsq_price(inquirer: Inquirer) -> None:
    """Test that we can query bisq for market prices"""
    btc_price = Inquirer.find_usd_price(A_BTC)
    bsq_price = Inquirer.find_usd_price(A_BSQ.resolve_to_crypto_asset())
    assert bsq_price.is_close(btc_price * BTC_PER_BSQ)


@pytest.mark.vcr(filter_query_parameters=['apikey', 'api_key'])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_batch_price_query(inquirer: Inquirer):
    """Test that finding multiple prices at once works as expected."""
    inquirer._cryptocompare.api_key = ApiKey('dummy-api-key')
    inquirer._cryptocompare.last_ts = ts_now()
    inquirer.set_oracles_order((
        CurrentPriceOracle.COINGECKO,
        CurrentPriceOracle.DEFILLAMA,
        CurrentPriceOracle.CRYPTOCOMPARE,
    ))
    assert inquirer.find_prices(
        from_assets=[A_BTC, A_BNB, A_AVAX],
        to_asset=A_ETH,
    ) == {A_BTC: FVal('40.344918'), A_BNB: FVal('0.2697573'), A_AVAX: FVal('0.00958953')}

    assert inquirer.find_prices_and_oracles(
        from_assets=[A_ETC, A_AAVE],
        to_asset=A_USDT,
    ) == {
        A_ETC: (FVal('19.9960'), CurrentPriceOracle.DEFILLAMA),
        A_AAVE: (FVal('212.35752'), CurrentPriceOracle.DEFILLAMA),
    }

    assert inquirer.find_usd_prices(
        assets=[A_BTC, A_BNB, A_AVAX],
    ) == {A_BTC: FVal('88927'), A_BNB: FVal('594.59'), A_AVAX: FVal('21.14')}

    assert inquirer.find_usd_prices_and_oracles(
        assets=[
            A_ETC,
            A_AAVE,
            (a_air := Asset('eip155:1/erc20:0x27Dce1eC4d3f72C3E457Cc50354f1F975dDEf488')),
        ],
    ) == {
        A_ETC: (FVal('20.0'), CurrentPriceOracle.COINGECKO),
        A_AAVE: (FVal('212.45'), CurrentPriceOracle.COINGECKO),
        a_air: (FVal('0.01054'), CurrentPriceOracle.CRYPTOCOMPARE),
    }


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fiat_pair_prices_are_cached_and_invalidated(inquirer: Inquirer) -> None:
    """Resolved fiat pair prices must be cached in _cached_current_price and invalidated."""
    Inquirer._cached_current_price.clear()
    expected = Price(FVal('0.91'))
    with patch.object(
        Inquirer,
        '_query_fiat_pair',
        return_value=(expected, CurrentPriceOracle.FIAT),
    ) as query_mock:
        assert Inquirer.find_price(A_USD, A_EUR) == expected
        assert Inquirer.find_price(A_USD, A_EUR) == expected
        assert query_mock.call_count == 1

        Inquirer.remove_cache_prices_for_asset({A_USD})
        assert Inquirer.find_price(A_USD, A_EUR) == expected
        assert query_mock.call_count == 2


def test_manual_current_prices_memory_cache_and_invalidation(globaldb: GlobalDBHandler) -> None:
    """Manual current prices are cached in memory and invalidated on add/delete."""
    # Prime cache (initially empty)
    assert GlobalDBHandler.get_manual_current_prices([A_BTC, A_ETH]) == {}
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert GlobalDBHandler.get_manual_current_prices([A_BTC, A_ETH]) == {}
        assert GlobalDBHandler.get_manual_current_price(A_BTC) is None
        read_spy.assert_not_called()

    # Add a manual price -> cache invalidated and reloaded
    manual_price = Price(FVal('50000'))
    GlobalDBHandler.add_manual_latest_price(from_asset=A_BTC, to_asset=A_USD, price=manual_price)
    assert globaldb.get_manual_current_prices([A_BTC, A_ETH]) == {A_BTC: (A_USD, manual_price)}
    assert GlobalDBHandler.get_manual_current_price(Asset('btc')) == (A_USD, manual_price)
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert GlobalDBHandler.get_manual_current_prices([Asset('btc'), A_ETH]) == {
            A_BTC: (A_USD, manual_price),
        }
        read_spy.assert_not_called()

    # Delete manual price -> cache invalidated
    GlobalDBHandler.delete_manual_latest_price(asset=A_BTC)
    assert GlobalDBHandler.get_manual_current_price(A_BTC) is None


def _insert_manual_eth_price(cursor: DBCursor, price: str) -> None:
    cursor.execute(
        'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
        'VALUES (?, ?, ?, ?, ?)',
        ('ETH', 'USD', HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db(), ts_now(), price),
    )


@pytest.mark.parametrize('warm_cache', [True, False])
@pytest.mark.parametrize('use_savepoint', [True, False])
def test_manual_current_prices_cache_skips_uncommitted_and_rolled_back_writes(
        globaldb: GlobalDBHandler,
        warm_cache: bool,
        use_savepoint: bool,
) -> None:
    """Active writes must see their own changes without caching rolled-back rows."""
    if warm_cache:
        assert globaldb.get_manual_current_price(A_ETH) is None

    with (  # noqa: PT012  # rollback must follow the reads inside the transaction
        pytest.raises(RuntimeError, match='rollback'),
        (globaldb.conn.savepoint_ctx() if use_savepoint else globaldb.conn.write_ctx()) as cursor,
    ):
        _insert_manual_eth_price(cursor, '9999')
        expected = (A_USD, Price(FVal('9999')))
        assert globaldb.get_manual_current_price(A_ETH) == expected
        assert globaldb.get_manual_current_prices([A_ETH]) == {A_ETH: expected}
        raise RuntimeError('rollback')

    assert globaldb.get_manual_current_price(A_ETH) is None
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert globaldb.get_manual_current_price(A_ETH) is None
        read_spy.assert_not_called()


def test_manual_prices_skip_cache_if_state_changes_during_read(globaldb: GlobalDBHandler) -> None:
    """Do not publish rows read across a concurrent write."""
    states = [globaldb.get_change_state(), None]
    with patch.object(globaldb, 'get_change_state', side_effect=states):
        assert globaldb.get_manual_current_price(A_ETH) is None
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert globaldb.get_manual_current_price(A_ETH) is None
        read_spy.assert_called_once()


def test_manual_current_oracle_processing_pairs_thread_local(globaldb: GlobalDBHandler) -> None:
    """Concurrent threads querying the same pair must not race or falsely flag recursion."""
    oracle = ManualCurrentOracle()
    btc = A_BTC.resolve_to_asset_with_oracles()
    usd = A_USD.resolve_to_asset_with_oracles()
    manual_price = Price(FVal('100'))
    GlobalDBHandler.add_manual_latest_price(from_asset=A_BTC, to_asset=A_EUR, price=manual_price)
    barrier = threading.Barrier(2)
    results: list[Price] = []
    errors: list[BaseException] = []

    def fake_find_price(from_asset: Asset, to_asset: Asset) -> Price:
        barrier.wait(timeout=5)
        return Price(FVal('2'))

    def worker() -> None:
        try:
            results.append(oracle.query_current_price(btc, usd))
        except BaseException as exc:
            errors.append(exc)

    with patch.object(Inquirer, 'find_price', side_effect=fake_find_price):
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

    assert errors == []
    assert results == [Price(FVal('200')), Price(FVal('200'))]


def test_manual_prices_follow_committed_writes(globaldb: GlobalDBHandler) -> None:
    """A committed change outside the price helpers must invalidate an already warm cache."""
    assert globaldb.get_manual_current_price(A_ETH) is None
    with globaldb.conn.write_ctx() as cursor:
        _insert_manual_eth_price(cursor, '42')
    assert globaldb.get_manual_current_price(A_ETH) == (A_USD, Price(FVal(42)))


def test_manual_price_lookup_isolates_invalid_rows(globaldb: GlobalDBHandler) -> None:
    """An invalid price for an unrelated pair must not break all current price lookups."""
    with globaldb.conn.write_ctx() as cursor:
        _insert_manual_eth_price(cursor, 'bad')
    assert globaldb.get_manual_current_prices([A_BTC]) == {}
    assert globaldb.get_manual_current_price(A_BTC) is None


def test_price_cache_keys_match_sqlite_nocase(globaldb: GlobalDBHandler) -> None:
    """SQLite NOCASE folds ASCII letters only. The Kelvin sign is distinct from K."""
    asset, other = Asset('KRW'), Asset('\N{KELVIN SIGN}RW')
    price, ts = Price(FVal(2)), ts_now()
    globaldb.add_manual_latest_price(from_asset=asset, to_asset=A_USD, price=price)
    assert globaldb.get_manual_current_price(Asset('krw')) == (A_USD, price)
    assert globaldb.get_manual_current_price(other) is None
    result = globaldb.get_historical_prices(
        [(asset, A_USD, ts), (other, A_USD, ts)],
        max_seconds_distance=60,
    )
    assert result[0] is not None and result[0].price == price
    assert result[1] is None


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_fiat_pair_cache_invalidates_on_historical_price_mutations(
        inquirer: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """Cached fiat pair rates must invalidate on historical add, edit, delete, and rollback."""
    Inquirer._cached_current_price.clear()
    now = ts_now()
    manual_ts = Timestamp(now - 60)
    with globaldb.conn.write_ctx() as cursor:
        globaldb_set_unique_cache_value_at_ts(
            write_cursor=cursor,
            key_parts=(CacheType.CURRENT_FIAT_RATE, 'EUR', 'USD'),
            timestamp=Timestamp(now - 120),
            value='1.05',
        )
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=manual_ts,
        price=Price(FVal('1.10')),
    ))

    # First read populates the in-memory cache; second read must serve from memory.
    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.10'))
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.10'))
        read_spy.assert_not_called()

    # Edit manual price -> cached fiat pair must immediately reflect the updated rate.
    assert globaldb.edit_manual_price(HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=manual_ts,
        price=Price(FVal('1.20')),
    )) is True
    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.20'))

    # Add a newer manual price -> cached fiat pair must immediately reflect the new rate.
    newer_ts = Timestamp(now - 10)
    assert globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=newer_ts,
        price=Price(FVal('1.25')),
    )) is True
    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.25'))

    # Delete manual prices -> the cached current quote becomes visible again.
    assert globaldb.delete_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=newer_ts,
        source_type=HistoricalPriceOracle.MANUAL,
    ) is True
    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.20'))
    assert globaldb.delete_historical_price(
        from_asset=A_EUR,
        to_asset=A_USD,
        timestamp=manual_ts,
        source_type=HistoricalPriceOracle.MANUAL,
    ) is True
    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.05'))

    # Rolled-back write must be visible inside the transaction without poisoning the cache.
    with (  # noqa: PT012  # rollback must follow the lookup inside the transaction
        pytest.raises(RuntimeError, match='rollback'),
        globaldb.conn.write_ctx() as cursor,
    ):
        cursor.execute(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            'VALUES (?, ?, ?, ?, ?)',
            ('EUR', 'USD', HistoricalPriceOracle.MANUAL.serialize_for_db(), now, '9.99'),
        )
        assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('9.99'))
        raise RuntimeError('rollback')

    assert Inquirer.find_price(A_EUR, A_USD) == Price(FVal('1.05'))


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_manual_current_prices_deterministic_selection_with_multiple_rows(
        inquirer: Inquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """Multiple MANUAL_CURRENT rows for one asset must select deterministically across
    single/bulk, cold/warm, and Inquirer lookups, even with mixed-case stored identifiers."""
    manual_current = HistoricalPriceOracle.MANUAL_CURRENT.serialize_for_db()
    with globaldb.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            'VALUES (?, ?, ?, ?, ?)',
            [
                # Different denominations: EUR precedes USD even with a later timestamp
                ('BTC', 'USD', manual_current, 1000, '42'),
                ('BTC', 'EUR', manual_current, 2000, '37'),
                # Same denomination, different timestamps: earlier timestamp wins
                ('ETH', 'USD', manual_current, 2000, '3500'),
                ('ETH', 'USD', manual_current, 1000, '3000'),
            ],
        )

    expected_btc = (A_EUR, Price(FVal('37')))
    expected_eth = (A_USD, Price(FVal('3000')))

    # Cold bulk read, warm bulk read, and single lookups must all agree
    assert globaldb.get_manual_current_prices([A_BTC, A_ETH]) == {
        A_BTC: expected_btc,
        A_ETH: expected_eth,
    }
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert globaldb.get_manual_current_prices([A_BTC, A_ETH]) == {
            A_BTC: expected_btc,
            A_ETH: expected_eth,
        }
        assert globaldb.get_manual_current_price(A_BTC) == expected_btc
        assert globaldb.get_manual_current_price(A_ETH) == expected_eth
        read_spy.assert_not_called()

    # Mixed-case stored identifiers must return canonical keys, stay consistent across
    # cold/warm reads, and be picked up by Inquirer without falling through to external oracles
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'DELETE FROM price_history WHERE source_type=? AND from_asset=?',
            (manual_current, 'BTC'),
        )
        cursor.executemany(
            'INSERT INTO price_history(from_asset, to_asset, source_type, timestamp, price) '
            'VALUES (?, ?, ?, ?, ?)',
            [
                ('btc', 'EUR', manual_current, 2000, '37'),
                ('BTC', 'USD', manual_current, 1000, '42'),
            ],
        )

    cold_result = globaldb.get_manual_current_prices([A_BTC])
    assert cold_result == {A_BTC: expected_btc}
    with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
        assert globaldb.get_manual_current_prices([A_BTC]) == cold_result
        assert globaldb.get_manual_current_price(A_BTC) == expected_btc
        read_spy.assert_not_called()

    Inquirer._cached_current_price.clear()
    globaldb.add_single_historical_price(HistoricalPrice(
        from_asset=A_EUR,
        to_asset=A_USD,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=ts_now(),
        price=Price(FVal('2')),
    ))
    with patch.object(
        Inquirer,
        '_query_oracle_instances',
        side_effect=AssertionError('should not fall through to external oracles'),
    ):
        assert Inquirer.find_prices_and_oracles([A_BTC], A_USD) == {
            A_BTC: (Price(FVal('74')), CurrentPriceOracle.MANUALCURRENT),
        }
        assert Inquirer.find_price(A_BTC, A_USD, ignore_cache=True) == Price(FVal('74'))
