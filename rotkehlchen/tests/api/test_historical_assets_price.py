import random
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.manual_price_nfts import GNOSIS_POAP
from rotkehlchen.constants import DAY_IN_SECONDS, HOUR_IN_SECONDS, ONE, ZERO
from rotkehlchen.constants.assets import A_BTC, A_CRV, A_ETH, A_ETH_EURE, A_EUR, A_USD, A_WETH_ARB
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import LOCATION_EXTERNAL
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.types import ChainID, Price, Timestamp, TimestampMS, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


@pytest.fixture(name='historical_price_oracles_order')
def fixture_historical_price_oracles_order(
        cryptocompare_historical_price_oracles_order: tuple,
) -> tuple:
    """Override to use CryptoCompare-first order for VCR cassette compatibility."""
    return cryptocompare_historical_price_oracles_order


@pytest.mark.vcr(filter_query_parameters=['api_key'])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_get_historical_assets_price(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
        legacy_messages_via_websockets: bool,  # pylint: disable=unused-argument
) -> None:
    """Test given a list of asset-timestamp tuples it returns the asset price
    at the given timestamp.
    """
    async_query = random.choice([False, True])
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'assets_timestamp': [
                ['BTC', 1579543935],
                ['BTC', 1611166335],
                ['USD', 1579543935],
                ['GBP', 1548007935],
                ['GBP', 1611166335],
                ['XRP', 1611166335],
            ],
            'target_asset': 'USD',
            'async_query': async_query,
        },
    )
    result = assert_proper_response_with_result(
        response=response,
        rotkehlchen_api_server=rotkehlchen_api_server,
        async_query=async_query,
    )

    assert len(result) == 2
    assert result['assets']['BTC'] == {
        '1579543935': '8827.25596417741',
        '1611166335': '35538.1364151362',
    }
    assert result['assets']['USD'] == {'1579543935': '1'}
    assert result['assets']['GBP'] == {
        '1548007935': '1.287451',
        '1611166335': '1.365793',
    }
    assert result['assets']['XRP'] == {'1611166335': '0.295715040703119'}
    assert result['target_asset'] == 'USD'
    websocket_connection.wait_until_messages_num(num=3, timeout=2)
    for expected_processed_events in (0, 5, 6):
        assert websocket_connection.pop_message() == {
            'type': 'progress_updates',
            'data': {
                'total': 6,
                'processed': expected_processed_events,
                'subtype': 'multiple_prices_query_status',
            },
        }


@pytest.mark.freeze_time('2025-08-13 08:00:00 GMT')
def test_historical_assets_price_future_ts_error(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test error when setting or querying historical asset price with an invalid timestamp."""
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')
    for request_fnc, json in (
        (requests.put, {'from_asset': 'ETH', 'to_asset': 'USD', 'price': '1234', 'timestamp': 10000000000, 'source_type': str(HistoricalPriceOracle.MANUAL)}),  # noqa: E501
        (requests.post, {'assets_timestamp': [['BTC', 10000000000]], 'target_asset': 'USD'}),
    ):
        assert_error_response(
            response=request_fnc(url=url, json=json),
            contained_in_msg='Given date cannot be in the future',
            status_code=HTTPStatus.BAD_REQUEST,
        )


def _assert_expected_prices(
        data: list[dict[str, Any]],
        after_deletion: bool,
        crv_1611166340_price: str = '1.4',
) -> None:
    assert len(data) == 2 if after_deletion else 3

    expected_data = []
    if after_deletion is False:
        expected_data.append({
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166335,
            'price': '1.2',
        })

    expected_data.extend([{
        'from_asset': A_CRV.identifier,
        'to_asset': 'USD',
        'timestamp': 1611166340,
        'price': crv_1611166340_price,
    }, {
        'from_asset': A_CRV.identifier,
        'to_asset': 'USD',
        'timestamp': 1631166335,
        'price': '0',
    }])
    assert data == expected_data


def test_manual_historical_price(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
    ) -> None:
    # Test normal price
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166335,
            'price': '1.2',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    historical_price = globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611166335),
        max_seconds_distance=10,
    )
    assert historical_price is not None
    assert historical_price.price == FVal(1.2)
    assert historical_price.from_asset == A_CRV.identifier
    assert historical_price.to_asset == A_USD
    # Test with zero price
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1631166335,
            'price': '0',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    historical_price = globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1631166335),
        max_seconds_distance=10,
    )
    assert historical_price is not None
    assert historical_price.price == ZERO
    assert historical_price.from_asset == A_CRV.identifier
    assert historical_price.to_asset == A_USD

    # Test negative price fails properly
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166335,
            'price': '-1.20',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='A negative price is not allowed',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Test unknown asset fails properly
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': '_ceth_0xD71eCFF9342A5Ced620049e616c5035F1dB98621',
            'to_asset': 'USD',
            'timestamp': 1611166335,
            'price': '1.20',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Add another entry for curve at a different timestamp
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166340,
            'price': '1.30',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    # Try to edit entry
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166340,
            'price': '1.50',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    # Try to retrieve the assets price
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        params={
            'from_asset': A_CRV.identifier,
        },
    )
    data = assert_proper_sync_response_with_result(response)
    _assert_expected_prices(data, after_deletion=False, crv_1611166340_price='1.5')
    # Check that calling PUT for an existing price replaces the price
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166340,
            'price': '1.4',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        params={
            'from_asset': A_CRV.identifier,
        },
    )
    data = assert_proper_sync_response_with_result(response)
    _assert_expected_prices(data, after_deletion=False)
    # If we query against the to_asset we should get the same entry
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        params={
            'to_asset': 'USD',
        },
    )
    _assert_expected_prices(data, after_deletion=False)
    # Without the asset field should return all of them
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
    )
    data = assert_proper_sync_response_with_result(response)
    _assert_expected_prices(data, after_deletion=False)
    # Delete entry
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166335,
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    # If we query again we should only see two results
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        params={
            'from_asset': A_CRV.identifier,
        },
    )
    data = assert_proper_sync_response_with_result(response)
    _assert_expected_prices(data, after_deletion=True)
    # Delete an entry that is not in database
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166338,
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Failed to delete historical price',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )
    # Try to edit an entry that doesn't exists
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611166344,
            'price': '1.4',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Failed to edit historical price',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )


def test_historical_price_write_requires_source_type(
        rotkehlchen_api_server: APIServer,
) -> None:
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')

    for request_fnc, payload in (
        (requests.put, {
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'price': '1.20',
        }),
        (requests.patch, {
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'price': '1.20',
        }),
        (requests.delete, {
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
        }),
    ):
        assert_error_response(
            response=request_fnc(url=url, json=payload),
            contained_in_msg='source_type',
            status_code=HTTPStatus.BAD_REQUEST,
        )


def test_onchain_price_source(rotkehlchen_api_server: APIServer) -> None:
    """Only the unified onchain source can be written for Uniswap prices."""
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')
    payload = {'from_asset': 'ETH', 'to_asset': 'USD', 'timestamp': 1700000111, 'price': '2000'}
    for source in ('uniswapv2', 'uniswapv3'):
        assert_error_response(
            response=requests.put(url, json={**payload, 'source_type': source}),
            contained_in_msg=f'Invalid historical price oracle: {source}',
            status_code=HTTPStatus.BAD_REQUEST,
        )
    assert_simple_ok_response(requests.put(url, json={**payload, 'source_type': 'onchain'}))


def test_oracle_historical_price_write_operations(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')

    response = requests.put(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'price': '1.20',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)

    response = requests.put(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'price': '2.20',
            'source_type': str(HistoricalPriceOracle.COINGECKO),
        },
    )
    assert_simple_ok_response(response)

    manual_price = globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611167000),
        max_seconds_distance=10,
        sources=(HistoricalPriceOracle.MANUAL,),
    )
    coingecko_price = globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611167000),
        max_seconds_distance=10,
        sources=(HistoricalPriceOracle.COINGECKO,),
    )
    assert manual_price is not None
    assert coingecko_price is not None
    assert manual_price.price == FVal('1.2')
    assert coingecko_price.price == FVal('2.2')

    response = requests.patch(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'price': '2.40',
            'source_type': str(HistoricalPriceOracle.COINGECKO),
        },
    )
    assert_simple_ok_response(response)

    coingecko_price = globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611167000),
        max_seconds_distance=10,
        sources=(HistoricalPriceOracle.COINGECKO,),
    )
    assert coingecko_price is not None
    assert coingecko_price.price == FVal('2.4')

    response = requests.delete(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': 1611167000,
            'source_type': str(HistoricalPriceOracle.COINGECKO),
        },
    )
    assert_simple_ok_response(response)

    assert globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611167000),
        max_seconds_distance=10,
        sources=(HistoricalPriceOracle.COINGECKO,),
    ) is None
    assert globaldb.get_historical_price(
        from_asset=A_CRV,
        to_asset=A_USD,
        timestamp=Timestamp(1611167000),
        max_seconds_distance=10,
        sources=(HistoricalPriceOracle.MANUAL,),
    ) is not None


def test_historical_price_cache_only(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Test querying only cached historical prices with different cache periods

    Test that:
    1. With only_cache_period we get only cached prices that fall within +/- cache_period
       of the queried timestamp
    2. Missing prices are not shown in the response
    3. Invalid cache period fails properly
    """
    globaldb.add_historical_prices(entries=[
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1579543935),
            price=Price(FVal('30000')),
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
        HistoricalPrice(
            from_asset=A_BTC,
            to_asset=A_USD,
            timestamp=Timestamp(1579543935 + 2000),
            price=Price(FVal('31000')),
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
        HistoricalPrice(
            from_asset=A_ETH,
            to_asset=A_USD,
            timestamp=Timestamp(1579543935),
            price=Price(FVal('1400')),
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
        HistoricalPrice(
            from_asset=A_GBP,
            to_asset=A_USD,
            timestamp=Timestamp(1579543935),
            price=ZERO_PRICE,
            source=HistoricalPriceOracle.CRYPTOCOMPARE,
        ),
    ])

    # Test 1: Query with 1000-second cache period
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetspriceresource',
        ),
        json={
            'assets_timestamp': [
                ['BTC', 1579543935],  # exact match with first entry
                ['BTC', 1579544435],  # 500s after first entry
                ['BTC', 1579545935],  # 2000s after first entry
                ['BTC', 1579544935],  # 1000s after first entry
                ['BTC', 1579543435],  # 500s before first entry
                ['BTC', 1579542935],  # 1000s before first entry
                ['BTC', 1579542435],  # 1500s before first entry
                ['ETH', 1579543935],  # exact match
                ['XRP', 1579543935],  # no data in DB, no data is returned
                ['GBP', 1579543935],  # exact match
            ],
            'target_asset': 'USD',
            'only_cache_period': 1000,  # +/- 1000 seconds range
        },
    )

    result = assert_proper_sync_response_with_result(response)
    assert result['assets']['BTC'] == {
        '1579543935': '30000',  # exact match first entry
        '1579544435': '30000',  # within range of first entry
        '1579545935': '31000',  # exact match second entry
        '1579544935': '30000',  # at edge of first entry's range
        '1579543435': '30000',  # within range of first entry
        '1579542935': '30000',  # at edge of first entry's range
    }
    assert result['assets']['ETH'] == {'1579543935': '1400'}  # exact match
    assert result['assets']['GBP'] == {'1579543935': '0'}  # exact match
    assert result['target_asset'] == 'USD'

    # The next midnight is closer to the stored quote than a full day, but on a different day.
    midnight = 1579564800
    for same_day, expected in ((False, {'ETH': {str(midnight): '1400'}}), (True, {})):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
            json={
                'assets_timestamp': [['ETH', midnight]],
                'target_asset': 'USD',
                'only_cache_period': 86400,
                'same_day': same_day,
            },
        )
        assert assert_proper_sync_response_with_result(response)['assets'] == expected

    # Test 3: Test invalid cache period & zero cache
    for i in [-1, 0]:
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'historicalassetspriceresource',
            ),
            json={
                'assets_timestamp': [['BTC', 1579543935]],
                'target_asset': 'USD',
                'only_cache_period': i,  # negative period or zero value
            },
        )
        assert_error_response(
            response=response,
            contained_in_msg='Cache period must be a positive integer',
            status_code=HTTPStatus.BAD_REQUEST,
        )


def test_cached_poap_prices(rotkehlchen_api_server: APIServer) -> None:
    """An old oracle price must neither set a value nor hide a nearby manual price."""
    poap = get_or_create_evm_token(
        userdb=rotkehlchen_api_server.rest_api.rotkehlchen.data.db,
        chain_id=ChainID.GNOSIS, evm_address=GNOSIS_POAP, token_kind=TokenKind.ERC721,
        collectible_id='7', name='POAP', symbol='POAP', decimals=0,
    )
    assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        from_asset=poap, to_asset=A_USD, timestamp=(ts := Timestamp(1700000000)),
        source=HistoricalPriceOracle.DEFILLAMA, price=Price(FVal(42)),
    ))
    for expected in ('0', '1'):
        if expected == '1':
            assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
                from_asset=poap, to_asset=A_USD, timestamp=Timestamp(ts + 1),
                source=HistoricalPriceOracle.MANUAL, price=Price(ONE),
            ))
        for same_day in (False, True):
            response = requests.post(
                api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
                json={
                    'assets_timestamp': [[poap.identifier, ts]], 'target_asset': 'USD',
                    'only_cache_period': HOUR_IN_SECONDS, 'same_day': same_day,
                },
            )
            assert assert_proper_sync_response_with_result(response)['assets'] == {
                poap.identifier: {str(ts): expected},
            }


def test_daily_cache_unknown_assets(rotkehlchen_api_server: APIServer) -> None:
    """Only daily cache reads tolerate a removed source asset, including an all-removed batch."""
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')
    ts = 1704153600
    payload: dict[str, Any] = {
        'assets_timestamp': [['removed', ts], ['removed', ts + 1]],
        'target_asset': 'USD',
    }
    for options in ({}, {'same_day': True}, {'only_cache_period': DAY_IN_SECONDS}):
        assert_error_response(
            response=requests.post(url, json=payload | options),
            contained_in_msg='Unknown asset removed',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    payload.update(same_day=True, only_cache_period=DAY_IN_SECONDS)
    response = requests.post(url, json=payload)
    assert assert_proper_sync_response_with_result(response)['assets'] == {}
    for invalid, message in (
        ({'target_asset': 'removed'}, 'Unknown asset removed'),
        ({'assets_timestamp': [['removed', 10000000000]]}, 'Given date cannot be in the future'),
        ({'assets_timestamp': []}, 'Shorter than minimum length'),
    ):
        assert_error_response(
            response=requests.post(url, json=payload | invalid),
            contained_in_msg=message,
            status_code=HTTPStatus.BAD_REQUEST,
        )


def test_daily_cache_special_assets(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Use cached components, keep manual zeros and avoid per-timestamp special queries."""
    ts = Timestamp(1704153600)
    tomorrow = Timestamp(ts + DAY_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, ts, Price(FVal(120))),
        HistoricalPrice(A_WETH_ARB, A_USD, HistoricalPriceOracle.COINGECKO, ts, Price(FVal(5))),
        HistoricalPrice(A_WETH_ARB, A_USD, HistoricalPriceOracle.MANUAL, tomorrow, ZERO_PRICE),
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, tomorrow, Price(FVal(140))),
    ])
    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')
    with (
        patch.object(PriceHistorian, 'query_historical_price', side_effect=AssertionError),
        patch.object(GlobalDBHandler, 'get_historical_price', side_effect=AssertionError),
        patch.object(GlobalDBHandler, 'get_historical_prices', wraps=globaldb.get_historical_prices) as bulk,  # noqa: E501
    ):
        result = assert_proper_sync_response_with_result(requests.post(url, json={
            'assets_timestamp': [
                [asset, day] for day in (ts, tomorrow, tomorrow + DAY_IN_SECONDS)
                for asset in ('removed', 'eth2', 'KFEE', A_WETH_ARB.identifier)
            ],
            'target_asset': 'USD',
            'only_cache_period': DAY_IN_SECONDS,
            'same_day': True,
        }))
    assert bulk.call_count == 1
    assert result['assets'] == {
        'ETH2': {str(ts): '120', str(tomorrow): '140'},
        'KFEE': {str(day): '0.01' for day in (ts, tomorrow, tomorrow + DAY_IN_SECONDS)},
        A_WETH_ARB.identifier: {str(ts): '120', str(tomorrow): '0'},
    }


def test_daily_cache_inverse_fiat_components(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Fiat legs can be implicit. Invert only missing quotes and never divide by zero."""
    ts = Timestamp(1704153600)
    tomorrow = Timestamp(ts + DAY_IN_SECONDS)
    later = Timestamp(tomorrow + DAY_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, ts, Price(FVal(2000))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(FVal('0.8'))),
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.MANUAL, tomorrow, ZERO_PRICE),
        HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.MANUAL, tomorrow, Price(FVal(1000))),
        HistoricalPrice(A_EUR, A_ETH, HistoricalPriceOracle.MANUAL, tomorrow, ZERO_PRICE),
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.MANUAL, later, Price(FVal(2500))),
    ])
    with (
        patch.object(PriceHistorian, 'query_historical_price', side_effect=AssertionError),
        patch.object(GlobalDBHandler, 'get_historical_price', side_effect=AssertionError),
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
            json={
                'assets_timestamp': [
                    [asset, day] for day in (ts, tomorrow, later)
                    for asset in ('KFEE', A_ETH_EURE.identifier)
                ] + [['USD', later]],
                'target_asset': 'ETH',
                'only_cache_period': DAY_IN_SECONDS,
                'same_day': True,
            },
        ))
    assert result['assets'] == {
        'KFEE': {str(ts): '0.000005', str(later): '0.000004'},
        A_ETH_EURE.identifier: {str(ts): '0.000625', str(tomorrow): '0'},
        'USD': {str(later): '0.0004'},
    }


@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('historical_price_oracles_order', [(HistoricalPriceOracle.DEFILLAMA,)])
def test_daily_backfill_prices(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """A midnight fetch must ignore yesterday's direct and USD quotes and fill the daily cache."""
    ts = Timestamp(1704153600)
    previous = Timestamp(ts - 1800)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.DEFILLAMA, previous, Price(FVal(95))),
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, previous, Price(FVal(100))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.MANUAL, ts, Price(FVal('0.75'))),
    ])
    url = api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource')
    payload = {
        'asset': 'ETH2',
        'interval': DAY_IN_SECONDS,
        'from_timestamp': ts,
        'to_timestamp': ts + DAY_IN_SECONDS,
        'exclude_timestamps': [ts + DAY_IN_SECONDS],
    }

    def prices(**options: Any) -> dict[str, str]:
        response = requests.post(url, json=payload | options)
        return assert_proper_sync_response_with_result(response)['prices']

    oracle = PriceHistorian()._defillama
    with (
        patch.object(oracle, 'can_query_history', return_value=True),
        patch.object(oracle, 'query_historical_price', return_value=Price(FVal(120))) as query,
    ):
        assert prices() == {str(ts): '95'}
        assert prices(same_day=True, only_cache_period=DAY_IN_SECONDS) == {}
        query.assert_not_called()
        assert prices(same_day=True) == {str(ts): '90'}
        query.assert_called_once_with(from_asset=A_ETH, to_asset=A_USD, timestamp=ts)
        assert prices(same_day=True, only_cache_period=DAY_IN_SECONDS) == {str(ts): '90'}

        globaldb.add_historical_prices([
            HistoricalPrice(A_WETH_ARB, A_EUR, HistoricalPriceOracle.MANUAL, ts, ZERO_PRICE),
        ])
        assert prices(asset=A_WETH_ARB.identifier) == {str(ts): '95'}
        assert prices(asset=A_WETH_ARB.identifier, same_day=True) == {str(ts): '0'}
        query.assert_called_once()

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
        json={
            'assets_timestamp': [[asset, ts] for asset in ('ETH2', 'KFEE', A_ETH_EURE.identifier)],
            'target_asset': 'EUR',
            'only_cache_period': DAY_IN_SECONDS,
            'same_day': True,
        },
    )
    assert assert_proper_sync_response_with_result(response)['assets'] == {
        'ETH2': {str(ts): '90'},
        'KFEE': {str(ts): '0.0075'},
        A_ETH_EURE.identifier: {str(ts): '1'},
    }


def test_manual_historical_price_mutations_mark_cost_basis_stale(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that add/edit/delete of a manual historical price marks materialized cost basis
    stale (without marking balances stale) from the earliest affected event at or after
    `timestamp - HOUR_IN_SECONDS`, and does not mark stale when no such event exists.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    event_ts_sec = 1700000000
    event_ts_ms = TimestampMS(event_ts_sec * 1000)

    def clear_stale_markers() -> None:
        with db.user_write() as write_cursor:
            write_cursor.executemany(
                'DELETE FROM key_value_cache WHERE name=?',
                [
                    (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
                    (DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS.value,),
                    (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
                    (DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value,),
                ],
            )

    def read_stale_markers() -> tuple[str | None, str | None, str | None]:
        with db.conn.read_ctx() as cursor:
            return (
                db.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS),
                db.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_MODIFICATION_TS),
                db.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS),
            )

    with db.user_write() as write_cursor:
        DBHistoryEvents(db).add_history_events(
            write_cursor=write_cursor,
            history=[
                HistoryEvent(
                    group_identifier='crv_receive',
                    sequence_index=0,
                    timestamp=event_ts_ms,
                    location=LOCATION_EXTERNAL,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_CRV,
                    amount=ONE,
                ),
            ],
        )
    clear_stale_markers()

    url = api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource')

    # Price well after the event (beyond the 1-hour lookup window) should not mark stale
    response = requests.put(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': event_ts_sec + HOUR_IN_SECONDS + 10,
            'price': '1.2',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    assert read_stale_markers() == (None, None, None)

    # Price for an unrelated asset at the event timestamp should not mark stale
    response = requests.put(
        url,
        json={
            'from_asset': A_BTC.identifier,
            'to_asset': 'USD',
            'timestamp': event_ts_sec,
            'price': '35000',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    assert read_stale_markers() == (None, None, None)

    # Add price within the HOUR_IN_SECONDS lookup window of the CRV event -> marks cost basis stale
    price_ts = event_ts_sec + 1800
    response = requests.put(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': price_ts,
            'price': '1.2',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    cb_from_ts, cb_mod_ts, bal_from_ts = read_stale_markers()
    assert cb_from_ts == str(event_ts_ms)
    assert cb_mod_ts is not None
    assert bal_from_ts is None

    # Edit the manual price -> marks cost basis stale again, leaving balances untouched
    clear_stale_markers()
    response = requests.patch(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': price_ts,
            'price': '1.5',
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    cb_from_ts, cb_mod_ts, bal_from_ts = read_stale_markers()
    assert cb_from_ts == str(event_ts_ms)
    assert cb_mod_ts is not None
    assert bal_from_ts is None

    # Failed delete (nonexistent timestamp) should not mark stale
    clear_stale_markers()
    response = requests.delete(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': event_ts_sec + 900,
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert response.status_code == HTTPStatus.CONFLICT
    assert read_stale_markers() == (None, None, None)

    # Delete the manual price -> marks cost basis stale, leaving balances untouched
    response = requests.delete(
        url,
        json={
            'from_asset': A_CRV.identifier,
            'to_asset': 'USD',
            'timestamp': price_ts,
            'source_type': str(HistoricalPriceOracle.MANUAL),
        },
    )
    assert_simple_ok_response(response)
    cb_from_ts, cb_mod_ts, bal_from_ts = read_stale_markers()
    assert cb_from_ts == str(event_ts_ms)
    assert cb_mod_ts is not None
    assert bal_from_ts is None
