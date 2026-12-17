import os
import shutil
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
import requests

from rotkehlchen.api.server import cors_origin_patterns
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_CRYPTOCOM,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.constants import A_CRO
from rotkehlchen.tests.utils.dataimport import (
    CRYPTOCOM_FIRST_TIMESTAMP,
    CRYPTOCOM_LAST_TIMESTAMP,
    assert_all_events_have_csv_marker,
    assert_binance_import_results,
    assert_bisq_trades_import_results,
    assert_bitcoin_tax_trades_import_results,
    assert_bitmex_import_wallet_history,
    assert_bitstamp_trades_import_results,
    assert_bittrex_import_results,
    assert_blockfi_trades_import_results,
    assert_blockfi_transactions_import_results,
    assert_blockpit_import_results,
    assert_coinbasepro_import_results,
    assert_cointracking_import_results,
    assert_cryptocom_import_results,
    assert_cryptocom_special_events_import_results,
    assert_custom_cointracking,
    assert_krak_import_results,
    assert_kucoin_import_results,
    assert_nexo_results,
    assert_rotki_generic_events_import_results,
    assert_rotki_generic_trades_import_results,
    assert_shapeshift_trades_import_results,
    assert_uphold_transactions_import_results,
)
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.api.server import APIServer
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


mocked_prices = {
    'BTC': {
        'USD': {
            1576738800: FVal('7159.26'),
            1576825200: FVal('7203.41'),
            1576911600: FVal('7159.47'),
            1576998000: FVal('7517.58'),
            1577084400: FVal('7326.6'),
            1577170800: FVal('7260.91'),
            1577257200: FVal('7202.72'),
        },
    },
}


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('file_upload', [True, False])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_data_import_cointracking(
        rotkehlchen_api_server: APIServer,
        file_upload: bool,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that the data import endpoint works successfully for cointracking

    To test that data import works both with specifying filepath and uploading
    the file try both ways in this test.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    filepath = dir_path / 'data' / 'cointracking_trades_list.csv'

    with open(filepath, 'rb') as infile:
        if file_upload:
            files = {'file': infile}
            response = requests.post(
                api_url_for(
                    rotkehlchen_api_server,
                    'dataimportresource',
                ),
                files=files,
                data={'source': 'cointracking'},
            )
        else:
            json_data = {'source': 'cointracking', 'file': str(filepath)}
            response = requests.put(
                api_url_for(
                    rotkehlchen_api_server,
                    'dataimportresource',
                ), json=json_data,
            )

    result = assert_proper_sync_response_with_result(response)
    assert result is True
    # And also assert data was imported successfully
    assert_cointracking_import_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('origin', [
    'https://foreign.example',
    'http://localhost.evil:4242',
])
def test_data_import_rejects_foreign_origin(
        rotkehlchen_api_server: APIServer,
        origin: str,
) -> None:
    """Non-safe requests reject browser requests from foreign origins."""
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'cointracking_trades_list.csv'
    import_url = api_url_for(rotkehlchen_api_server, 'dataimportresource')

    with filepath.open('rb') as infile:
        response = requests.post(
            import_url,
            files={'file': infile},
            data={'source': 'cointracking'},
            headers={'Origin': origin},
        )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json() == {
        'result': None,
        'cause': 'forbidden',
        'message': 'Cross-origin requests are not allowed',
    }

    # Verify form-encoded POST without multipart is also rejected
    response = requests.post(
        import_url,
        data={'source': 'cointracking', 'file': str(filepath)},
        headers={'Origin': origin},
    )
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json() == {
        'result': None,
        'cause': 'forbidden',
        'message': 'Cross-origin requests are not allowed',
    }


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_data_import_allows_same_origin(
        rotkehlchen_api_server: APIServer,
        scheme: str,
) -> None:
    """Same-origin requests succeed even when behind a reverse proxy handling HTTPS."""
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'cointracking_trades_list.csv'
    import_url = api_url_for(rotkehlchen_api_server, 'dataimportresource')
    same_origin = f'{scheme}://{urlsplit(import_url).netloc}'

    with filepath.open('rb') as infile:
        response = requests.post(
            import_url,
            files={'file': infile},
            data={'source': 'cointracking'},
            headers={'Origin': same_origin},
        )

    assert_proper_sync_response_with_result(response)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize(('origin', 'host', 'expected_status'), [
    ('http://nas.lan:8084', 'nas.lan:8084', HTTPStatus.OK),  # nginx `Host $http_host`
    ('https://rotki.example.com:8443', 'rotki.example.com:8443', HTTPStatus.OK),
    ('http://nas.lan', 'nas.lan', HTTPStatus.OK),  # default port, no port on either side
    ('http://nas.lan:8084', 'nas.lan', HTTPStatus.FORBIDDEN),  # nginx `Host $host` drops it
    ('http://nas.lan:3000', 'nas.lan', HTTPStatus.FORBIDDEN),  # another app on the host
    ('http://nas.lan:9000', 'nas.lan:8084', HTTPStatus.FORBIDDEN),
    ('http://evil.example:8084', 'nas.lan:8084', HTTPStatus.FORBIDDEN),
])
def test_data_import_behind_reverse_proxy(
        rotkehlchen_api_server: APIServer,
        origin: str,
        host: str,
        expected_status: HTTPStatus,
) -> None:
    """Behind a proxy only the origin the browser used may write.

    The proxy has to forward the `Host` with its port (nginx `$http_host`). A `Host`
    without a port is the default port, so any other port on that hostname is refused.
    """
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'cointracking_trades_list.csv'
    with filepath.open('rb') as infile:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'dataimportresource'),
            files={'file': infile},
            data={'source': 'cointracking'},
            headers={'Origin': origin, 'Host': host},
        )

    assert response.status_code == expected_status


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize(('origin', 'expected_status'), [
    ('app://localhost', HTTPStatus.OK),  # the packaged desktop app
    ('http://localhost:5173', HTTPStatus.OK),  # the dev server
    ('http://localhost', HTTPStatus.OK),  # a frontend on the default port
    ('app://evil', HTTPStatus.FORBIDDEN),
    ('http://localhost.evil.com', HTTPStatus.FORBIDDEN),
])
def test_data_import_follows_configured_cors_origins(
        rotkehlchen_api_server: APIServer,
        origin: str,
        expected_status: HTTPStatus,
) -> None:
    """Cross-origin writes pass exactly when the origin matches the packaged app's CORS list."""
    rotkehlchen_api_server.cors_origins = cors_origin_patterns(['app://localhost', 'http://localhost:*'])
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'cointracking_trades_list.csv'
    with filepath.open('rb') as infile:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'dataimportresource'),
            files={'file': infile},
            data={'source': 'cointracking'},
            headers={'Origin': origin},
        )

    assert response.status_code == expected_status


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize(('source', 'filename', 'assert_fn'), [
    ('cryptocom', 'cryptocom_trades_list.csv', assert_cryptocom_import_results),
    ('cryptocom', 'cryptocom_special_events.csv', assert_cryptocom_special_events_import_results),
    ('blockfi_transactions', 'blockfi-transactions.csv', assert_blockfi_transactions_import_results),  # noqa: E501
    ('blockfi_trades', 'blockfi-trades.csv', assert_blockfi_trades_import_results),
    ('shapeshift_trades', 'shapeshift-trade-history.csv', assert_shapeshift_trades_import_results),
    ('uphold_transactions', 'uphold-transaction-history.csv', assert_uphold_transactions_import_results),  # noqa: E501
    ('bisq_trades', 'bisq_trades.csv', assert_bisq_trades_import_results),
    ('bitstamp', 'bitstamp.csv', assert_bitstamp_trades_import_results),
    ('blockpit', 'blockpit_transactions.csv', assert_blockpit_import_results),
    ('coinbasepro', 'coinbasepro.csv', assert_coinbasepro_import_results),
    ('krak', 'krak_sample.csv', assert_krak_import_results),
])
def test_data_import_simple(
        rotkehlchen_api_server: APIServer,
        source: str,
        filename: str,
        assert_fn: Callable[[Rotkehlchen], None],
) -> None:
    """Test that the data import endpoint works for simple single-file sources."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    filepath = Path(__file__).resolve().parent.parent / 'data' / filename
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'dataimportresource'),
        json={'source': source, 'file': str(filepath)},
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_fn(rotki)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('mocked_price_queries', [mocked_prices])
def test_data_import_cryptocom_with_timezone(rotkehlchen_api_server: APIServer) -> None:
    """Test that the cryptocom importer respects the provided timezone."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'cryptocom_trades_list.csv'
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'dataimportresource'),
        json={'source': 'cryptocom', 'file': str(filepath), 'timezone': 'Asia/Shanghai'},
    )
    assert assert_proper_sync_response_with_result(response) is True

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('history_events_identifier', True),
            ]),
        )

    assert len(events) == 39
    timezone_shift = 8 * 60 * 60 * 1000
    assert [event.timestamp for event in events[:2]] == [
        CRYPTOCOM_FIRST_TIMESTAMP - timezone_shift,
        CRYPTOCOM_FIRST_TIMESTAMP - timezone_shift,
    ]
    assert [event.timestamp for event in events[-2:]] == [
        CRYPTOCOM_LAST_TIMESTAMP - timezone_shift,
        CRYPTOCOM_LAST_TIMESTAMP - timezone_shift,
    ]
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_data_import_cryptocom_dpos_interest(rotkehlchen_api_server: APIServer) -> None:
    """Test that Crypto.com DPoS interest rows are imported and related locks are skipped."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with TemporaryDirectory() as tempdir:
        filepath = Path(tempdir) / 'cryptocom_dpos_interest.csv'
        filepath.write_text(
            'Timestamp (UTC),Transaction Description,Currency,Amount,To Currency,To Amount,Native Currency,Native Amount,Native Amount (in USD),Transaction Kind,Transaction Hash\n'  # noqa: E501
            '2024-04-12 08:15:21,Cardholder CRO Stake Reward,CRO,6.12345,,,EUR,0.31,0.35,finance.lockup.dpos_compound_interest.crypto_wallet,\n'  # noqa: E501
            '2024-05-19 17:42:08,CRO Stake Reward,CRO,2.5,,,EUR,0.13,0.15,finance.dpos.non_compound_interest.crypto_wallet,\n'  # noqa: E501
            '2024-05-19 17:43:08,CRO Lockup,CRO,-100,,,EUR,-5.2,-6.0,finance.lockup.dpos_lock.crypto_wallet,\n',  # noqa: E501
            encoding='utf-8',
        )

        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'dataimportresource'),
            json={'source': 'cryptocom', 'file': str(filepath)},
        )

    assert assert_proper_sync_response_with_result(response) is True
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('history_events_identifier', True),
            ]),
        )

    assert len(events) == 2
    for event, timestamp, amount, description in zip(
            events,
            (TimestampMS(1712909721000), TimestampMS(1716140528000)),
            (FVal('6.12345'), FVal('2.5')),
            ('Cardholder CRO Stake Reward', 'CRO Stake Reward'),
            strict=True,
    ):
        assert event.timestamp == timestamp
        assert event.location == LOCATION_CRYPTOCOM
        assert event.location_label == 'Crypto.com App'
        assert event.event_type == HistoryEventType.RECEIVE
        assert event.event_subtype == HistoryEventSubType.NONE
        assert event.asset == A_CRO
        assert event.amount == amount
        assert event.notes == f'{description}\nSource: crypto.com (CSV import)'

    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_data_import_bitmex_wallet_history(rotkehlchen_api_server: APIServer) -> None:
    """Test that the data import endpoint works successfully for BitMEX wallet history"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'bitmex_wallet_history.csv'

    json_data = {'source': 'bitmex_wallet_history', 'file': str(filepath)}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result is True
    # And also assert data was imported successfully
    assert_bitmex_import_wallet_history(rotki)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_data_import_nexo(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that the data import endpoint works successfully for nexo"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'nexo.csv'

    json_data = {'source': 'nexo', 'file': str(filepath)}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result is True
    # And also assert data was imported successfully
    assert_nexo_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('file_upload', [True, False])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_data_import_wrong_extension(
        rotkehlchen_api_server: APIServer,
        file_upload: bool,
) -> None:
    """Test that uploading a file without the proper extension fails"""
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'cointracking_trades_list.csv'

    # Let's also try to upload a file without the csv prefix
    with TemporaryDirectory() as temp_directory:
        bad_filepath = Path(temp_directory) / 'somefile.bad'
        shutil.copyfile(filepath, bad_filepath)
        with open(bad_filepath, 'rb') as infile:
            if file_upload:
                files = {'file': infile}
                response = requests.post(
                    api_url_for(
                        rotkehlchen_api_server,
                        'dataimportresource',
                    ),
                    files=files,
                    data={'source': 'cointracking'},
                )
            else:
                json_data = {'source': 'cointracking', 'file': str(bad_filepath)}
                response = requests.put(
                    api_url_for(
                        rotkehlchen_api_server,
                        'dataimportresource',
                    ), json=json_data,
                )

    assert_error_response(
        response=response,
        contained_in_msg='does not end in any of .csv',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_data_import_errors(
        rotkehlchen_api_server: APIServer,
        tmpdir_factory: pytest.TempdirFactory,
) -> None:
    """Test that errors in the data import endpoint are handled correctly"""
    dir_path = Path(__file__).resolve().parent.parent
    corrupt_nexo_filepath = dir_path / 'data' / 'corrupt_nexo.csv'
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking', 'file': str(corrupt_nexo_filepath)},
    )
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.conn.read_ctx() as cursor:
        events_result = DBHistoryEvents(database).get_history_events_and_limit_info(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
        )
    assert events_result.entries_found == 0

    filepath = dir_path / 'data' / 'cointracking_trades_list.csv'

    # Test that if filepath is missing, an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='file": ["Missing data for required field',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if source is missing, an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'filepath': str(filepath)},
    )
    assert_error_response(
        response=response,
        contained_in_msg='source": ["Missing data for required field',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if source is an invalid type an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 55, 'filepath': str(filepath)},
    )
    assert_error_response(
        response=response,
        contained_in_msg='"source": ["Failed to deserialize DataImportSource value',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if source is invalid an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'somewhere', 'file': str(filepath)},
    )
    assert_error_response(
        response=response,
        contained_in_msg='"source": ["Failed to deserialize DataImportSource value',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking', 'file': str(filepath), 'timezone': 'Europe/Madird'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Please use an IANA timezone',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if filepath is invalid type an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking', 'file': 22},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Provided non string or file type for file',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if filepath is not a valid path an error is returned
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking', 'file': '/not/a/valid/path'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Given path /not/a/valid/path does not exist',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test that if filepath is a directory an error is returned
    test_dir = str(tmpdir_factory.mktemp('test_dir'))
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json={'source': 'cointracking', 'file': test_dir},
    )
    assert_error_response(
        response=response,
        contained_in_msg='is not a file',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('file_upload', [True, False])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_data_import_custom_format(rotkehlchen_api_server: APIServer, file_upload: bool) -> None:
    """Test that the data import endpoint works successfully for cointracking
    when using custom date formats at the moment of making the import

    To test that data import works both with specifying filepath and uploading
    the file try both ways in this test.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    filepath = dir_path / 'data' / 'cointracking_custom_dates.csv'

    with open(filepath, 'rb') as infile:
        if file_upload:
            files = {'file': infile}
            response = requests.post(
                api_url_for(
                    rotkehlchen_api_server,
                    'dataimportresource',
                ),
                files=files,
                data={'source': 'cointracking', 'timestamp_format': '%d/%m/%Y %H:%M'},
            )
        else:
            json_data = {
                'source': 'cointracking',
                'file': str(filepath),
                'timestamp_format': '%d/%m/%Y %H:%M',
            }
            response = requests.put(
                api_url_for(
                    rotkehlchen_api_server,
                    'dataimportresource',
                ), json=json_data,
            )

    result = assert_proper_sync_response_with_result(response)
    assert result is True
    # And also assert data was imported successfully
    assert_custom_cointracking(rotki)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
@pytest.mark.vcr(filter_query_parameters=['api_key'])
@pytest.mark.freeze_time('2026-08-27 12:00:00 GMT')  # pin coingecko's 1 year history window
def test_data_import_binance_history(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that the data import endpoint works successfully for binance data"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'binance_history.csv'

    json_data = {'source': 'binance', 'file': str(filepath)}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result is True
    assert_binance_import_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_data_import_rotki_generic_trades(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that data import works for rotki generic trades import csv file. The file names
    luno, which is no location, so it is only imported once mapped to one."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'rotki_generic_trades.csv'

    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'dataimportresource'),
            json={'source': 'rotki_trades', 'file': str(filepath)},
        ),
        contained_in_msg='Map them first',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0

    json_data = {'source': 'rotki_trades', 'file': str(filepath), 'location_mappings': {'luno': 'external'}}  # noqa: E501
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    first_import_max_id = assert_rotki_generic_trades_import_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)

    # purge the existing entries to avoid duplicates
    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute('DELETE FROM history_events')

    # check that passing `timestamp_format` does not break anything
    json_data = {
        'source': 'rotki_trades',
        'file': str(filepath),
        'timestamp_format': '%Y-%m-%d %H:%M:%S',
        'location_mappings': {'luno': 'external'},
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_rotki_generic_trades_import_results(
        rotki=rotki,
        websocket_connection=websocket_connection,
        identifier_offset=first_import_max_id,
    )
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_data_import_rotki_generic_events(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that data import works for rotki generic events import csv file."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'rotki_generic_events.csv'

    json_data = {'source': 'rotki_events', 'file': str(filepath), 'location_mappings': {'luno': 'external', 'cex': 'external'}}  # noqa: E501
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_rotki_generic_events_import_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)


@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_docker_async_import(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that docker async csv import using POST on /import is initialized properly
        The test doesn't wait for import completion, it only tests successful import initialization
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'binance_history.csv'
    with open(filepath, 'rb') as infile:
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'dataimportresource',
            ), data={
                'async_query': True,
                'source': 'binance',
            }, files={
                'file': infile,
            },
        )
        result = assert_proper_sync_response_with_result(response)
        outcome = wait_for_async_task(rotkehlchen_api_server, result['task_id'])
    assert outcome['message'] == ''
    assert outcome['result'] is True
    assert_binance_import_results(rotki, websocket_connection)
    assert_all_events_have_csv_marker(rotki)


def test_bitcoin_tax_import(rotkehlchen_api_server: APIServer) -> None:
    """Test that data import works for Bitcoin_Tax csv files of types trades and spending."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent / 'data'

    # First test a trades type csv import
    json_data = {'source': 'bitcoin_tax', 'file': str(dir_path / 'bitcoin_tax_trades.csv')}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_bitcoin_tax_trades_import_results(rotki, 'bitcoin_tax_trades.csv')

    # Reimport the same csv file to test that no new events are created
    json_data = {'source': 'bitcoin_tax', 'file': str(dir_path / 'bitcoin_tax_trades.csv')}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_bitcoin_tax_trades_import_results(rotki, 'bitcoin_tax_trades.csv')

    # After the trades have been successfully imported, test a spending/income type csv import
    json_data = {'source': 'bitcoin_tax', 'file': str(dir_path / 'bitcoin_tax_spending.csv')}
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert_bitcoin_tax_trades_import_results(rotki, 'bitcoin_tax_spending.csv')
    assert_all_events_have_csv_marker(rotki)


def test_bittrex_history_import(rotkehlchen_api_server: APIServer) -> None:
    """Test that data import works both for bittrex csv files"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    for filename, time_format in (
        ('bittrex_tx_history.csv', None),
        ('bittrex_tx_history_deposits.csv', '%m/%d/%Y %I:%M:%S %p'),
        ('bittrex_tx_history_deposits_old.csv', '%Y-%m-%d %H:%M:%S'),
        ('bittrex_tx_history_withdrawals.csv', '%m/%d/%Y %I:%M:%S %p'),
        ('bittrex_tx_history_withdrawals_old.csv', '%Y-%m-%d %H:%M:%S'),
        ('bittrex_order_history.csv', None),
        ('bittrex_order_history_old.csv', '%m/%d/%Y %I:%M:%S %p'),
        ('bittrex_order_history_older.csv', '%m/%d/%Y %I:%M:%S %p'),
    ):
        filepath = dir_path / 'data' / filename
        json_data = {'source': 'bittrex', 'file': str(filepath), 'timestamp_format': time_format}
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'dataimportresource',
            ), json=json_data,
        )
        assert assert_proper_sync_response_with_result(response) is True

    assert_bittrex_import_results(rotki)
    assert_all_events_have_csv_marker(rotki)


def test_kucoin_history_import(rotkehlchen_api_server: APIServer) -> None:
    """Test that data import works for both kucoin csv files"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dir_path = Path(__file__).resolve().parent.parent
    for filename, time_format in (
        ('kucoin_order_history.csv', None),
        ('kucoin_order_history_old.csv', '%Y/%m/%d %H:%M:%S'),
    ):
        filepath = dir_path / 'data' / filename
        json_data = {'source': 'kucoin', 'file': str(filepath), 'timestamp_format': time_format}
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'dataimportresource',
            ), json=json_data,
        )
        assert assert_proper_sync_response_with_result(response) is True

    assert_kucoin_import_results(rotki)
    assert_all_events_have_csv_marker(rotki)
