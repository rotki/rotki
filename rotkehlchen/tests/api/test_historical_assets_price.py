import random
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
import requests

from rotkehlchen.api.v1.schemas import ManualPriceSchema, TimedHistoricalPriceSchema
from rotkehlchen.constants import HOUR_IN_SECONDS, ONE, ZERO
from rotkehlchen.constants.assets import A_BTC, A_CRV, A_ETH, A_USD
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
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
from rotkehlchen.types import Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.globaldb.handler import GlobalDBHandler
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


@pytest.mark.usefixtures('globaldb')
@pytest.mark.parametrize(('schema', 'extra'), [
    (ManualPriceSchema(), {}),
    (TimedHistoricalPriceSchema(), {
        'timestamp': 1611166335, 'source_type': str(HistoricalPriceOracle.MANUAL),
    }),
], ids=['latest', 'historical'])
def test_price_schema_validation(schema: ManualPriceSchema, extra: dict[str, Any]) -> None:
    """Current and historical price writes accept finite, non-negative decimals."""
    data = {'from_asset': 'ETH', 'to_asset': 'USD', **extra}
    for raw in (
            'Infinity', '-Infinity', '  +iNf ', 'NaN', '-sNaN42',
            float('inf'), float('-inf'), float('nan'),
    ):
        assert schema.validate(data | {'price': raw}) == {'price': ['Price must be finite']}, raw

    assert schema.validate(data | {'price': '-0.01'}) == {
        'price': ['A negative price is not allowed'],
    }
    for value in ('0', '-0.00', '1.25', '1e400'):
        assert schema.load(data | {'price': value})['price'] == FVal(value)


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


@pytest.mark.accounting_update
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
