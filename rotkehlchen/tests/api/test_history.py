import json
import os
import random
import time
from contextlib import ExitStack
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.accounting.constants import (
    FREE_PNL_EVENTS_LIMIT,
    FREE_REPORTS_LOOKUP_LIMIT,
)
from rotkehlchen.accounting.mixins.event import AccountingEventType
from rotkehlchen.chain.ethereum.oracles.uniswap import UniswapV2Oracle, UniswapV3Oracle
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_EUR
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import AccountingError
from rotkehlchen.externalapis.coingecko import Coingecko
from rotkehlchen.externalapis.cryptocompare import Cryptocompare
from rotkehlchen.externalapis.defillama import Defillama
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import (
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.manager import STEPS_PER_CEX
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.constants import ETH_ADDRESS1, ETH_ADDRESS2, ETH_ADDRESS3
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.tests.utils.history import (
    assert_pnl_debug_import,
    prepare_rotki_for_history_processing_test,
    prices,
)
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.tests.utils.pnl_report import query_api_create_and_get_report
from rotkehlchen.types import (
    AssetAmount,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize(
    'added_exchanges',
    [(LOCATION_BINANCE, LOCATION_POLONIEX, LOCATION_KRAKEN)],
)
@pytest.mark.parametrize('ethereum_accounts', [[ETH_ADDRESS1, ETH_ADDRESS2, ETH_ADDRESS3]])
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize(
    ('start_ts', 'end_ts'),
    [(0, 1601040361), (1539713237, 1539713238)],
)
@pytest.mark.parametrize('db_settings', [
    {'include_fees_in_cost_basis': True},
    {'include_fees_in_cost_basis': False},
])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_query_history(rotkehlchen_api_server_with_exchanges: APIServer, start_ts: Timestamp, end_ts: Timestamp, websocket_connection: WebsocketReader) -> None:   # noqa: E501
    """Test that the history processing REST API endpoint works. Similar to test_history.py

    Both a test for full and limited time range.
    Also tests different values of `include_fees_in_cost_basis`.
    """
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    with rotki.data.db.conn.read_ctx() as cursor:
        fees_in_cost_basis = rotki.data.db.get_settings(cursor).include_fees_in_cost_basis

    report_id, report_result, events_result = query_api_create_and_get_report(
        server=rotkehlchen_api_server_with_exchanges,
        start_ts=start_ts,
        end_ts=end_ts,
        prepare_mocks=True,
    )

    # Simply check that the results got returned here. The actual correctness of
    # accounting results is checked in other tests such as test_simple_accounting
    assert report_result['entries_found'] == 1
    assert report_result['entries_limit'] == FREE_REPORTS_LOOKUP_LIMIT
    report = report_result['entries'][0]
    assert len(report) == 10  # 10 entries in the report api endpoint
    assert report['first_processed_timestamp'] == 1428994442
    assert report['last_processed_timestamp'] == end_ts if end_ts == 1539713238 else 1566572401
    assert report['identifier'] == report_id

    overview = report['overview']
    if start_ts == 0:
        assert overview[str(AccountingEventType.ASSET_MOVEMENT)] is not None
        assert overview[str(AccountingEventType.TRANSACTION_EVENT)] is not None
        if fees_in_cost_basis is True:
            assert len(overview) == 3
            assert str(AccountingEventType.FEE) not in overview
        else:
            assert len(overview) == 4
            assert overview[str(AccountingEventType.FEE)] is not None
    elif fees_in_cost_basis is True:  # start_ts is 1539713237
        assert len(overview) == 1
        # Fees events are not taxable in this case, so they should not be included in total pnls.
        assert str(AccountingEventType.FEE) not in overview
    else:  # start_ts is 1539713237 and fees_in_cost_basis is False
        assert len(overview) == 2
        assert overview[str(AccountingEventType.FEE)] is not None
    assert overview[str(AccountingEventType.TRADE)] is not None

    settings = report['settings']
    assert len(settings) == 8
    assert settings['profit_currency'] == 'EUR'
    assert settings['calculate_past_cost_basis'] is True
    assert settings['include_crypto2crypto'] is True
    assert settings['include_gas_costs'] is True
    assert settings['taxfree_after_period'] == 31536000
    assert settings['cost_basis_method'] == 'fifo'
    assert settings['eth_staking_taxable_after_withdrawal_enabled'] is True
    assert settings['include_fees_in_cost_basis'] == fees_in_cost_basis

    assert events_result['entries_limit'] == FREE_PNL_EVENTS_LIMIT
    entries_length = 29
    assert events_result['entries_found'] == entries_length
    assert isinstance(events_result['entries'], list)
    # TODO: These events are not actually checked anywhere for correctness
    #       A test should probably be made for their correctness, even though
    #       they are assumed correct if the overview is correct
    assert len(events_result['entries']) == entries_length

    # And now make sure that messages have also been generated for the query of
    # the assets that can't be mapped to a known asset
    websocket_connection.wait_until_messages_num(num=20, timeout=10)
    non_status_messages = [msg for msg in websocket_connection.messages if msg['type'] != 'history_events_status']  # noqa: E501
    # poloniex and kraken assets that can't be mapped produce unknown-asset messages
    assert sorted(
        (msg['data']['identifier'], msg['data']['details'])
        for msg in non_status_messages if msg['type'] == 'exchange_unknown_asset'
    ) == sorted([
        ('NOEXISTINGASSET', 'trade'),
        ('NOTAREALASSET', 'trade'),
        ('EBT', 'asset movement'),
        ('IDONTEXIST', 'asset movement'),
        ('NOTAREALASSET', 'asset movement'),
        ('IDONTEXIST', 'asset movement'),
        ('IDONTEXISTEITHER', 'ledger event'),
        ('IDONTEXISTEITHER', 'ledger event'),
    ])
    assert [msg for msg in non_status_messages if msg['type'] == 'user_message'] == []

    response = requests.get(
        api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'historyactionableitemsresource',
        ),
    )
    result = assert_proper_sync_response_with_result(response=response, status_code=HTTPStatus.OK)
    assert len(result['missing_acquisitions']) == (10 if fees_in_cost_basis is False else 9)
    assert len(result['missing_prices']) == 0
    assert result['events_skipped_no_rule'] == 1
    assert result['report_id'] == 1


@pytest.mark.vcr(filter_query_parameters=['apikey'])  # This test doesn't have any recorded cassette. VCR is used here to ensure that the mocking logic works properly with no external requests made, otherwise a cassette error would be raised.  # noqa: E501
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize(
    'added_exchanges',
    [(LOCATION_BINANCE, LOCATION_POLONIEX, LOCATION_KRAKEN)],
)
@pytest.mark.parametrize('ethereum_accounts', [[ETH_ADDRESS1, ETH_ADDRESS2, ETH_ADDRESS3]])
@pytest.mark.parametrize('optimism_accounts', [[ETH_ADDRESS1]])
@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_query_history_remote_errors(rotkehlchen_api_server_with_exchanges: APIServer) -> None:
    """Test that the history processing REST API endpoint works. Similar to test_history.py"""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    setup = prepare_rotki_for_history_processing_test(
        rotki,
        should_mock_history_processing=True,
        remote_errors=True,
    )

    # Query history processing to start the history processing
    with ExitStack() as stack:
        for manager in setup:
            stack.enter_context(manager)
        response = requests.get(
            api_url_for(rotkehlchen_api_server_with_exchanges, 'historyprocessingresource'),
        )

    assert_proper_response(response)  # the remote errors are notes on a finished report
    assert 'cause' not in (data := response.json())
    assert any(
        x in data['message'] for x in ('invalid JSON', 'binance', 'Bittrex', 'Kraken', 'Poloniex')
    )
    warnings = consume_warnings(rotki.msg_aggregator)
    assert len(warnings) == 0
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 2
    assert 'kraken' in errors[0]
    # the indexers return invalid JSON too, which leaves the transactions of every chain
    # unqueried. They are reported in one error rather than one per chain.
    assert errors[1].startswith('Could not query all ethereum, optimism transactions. ')
    # The history processing is completely mocked away and omitted in this test.
    # because it is only for the history creation not its processing.
    # For history processing tests look at test_accounting.py and
    # test_accounting_events.py


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])  # no accounts so no history is pulled
@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_fatal_error_during_query_history(rotkehlchen_api_server: APIServer) -> None:
    """Test that an accounting error is propagated correctly to the api"""
    error_patch = patch(
        'rotkehlchen.accounting.accountant.Accountant._process_event',
        side_effect=AccountingError(message='mocked error'),
    )

    with error_patch:
        response = requests.get(
            api_url_for(rotkehlchen_api_server, 'historyprocessingresource'),
            json={'from_timestamp': 0, 'to_timestamp': 1, 'async_query': True},
        )
        task_id = assert_ok_async_response(response)
        outcome = wait_for_async_task(
            rotkehlchen_api_server,
            task_id,
        )
        assert outcome == {
            'result': 1,
            'message': 'mocked error',
            'cause': 'conflict',
            'status_code': HTTPStatus.CONFLICT,
        }
    assert _count_pnl_reports(rotkehlchen_api_server) == 1  # a fatal error keeps its report


def _start_report(server: APIServer) -> int:
    return assert_ok_async_response(requests.get(
        api_url_for(server, 'historyprocessingresource'),
        json={'from_timestamp': 0, 'to_timestamp': 1, 'async_query': True},
    ))


def _count_pnl_reports(server: APIServer) -> int:
    with server.rest_api.rotkehlchen.data.db.conn_transient.read_ctx() as cursor:
        return cursor.execute('SELECT COUNT(*) FROM pnl_reports').fetchone()[0]


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])  # no accounts so no history is pulled
@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_overlapping_and_cancelled_report_runs(rotkehlchen_api_server: APIServer) -> None:
    """A second report is refused while one runs, and a cancelled run leaves no
    empty report behind and an idle status"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    def block_until_cancelled(**kwargs: Any) -> None:  # pylint: disable=unused-argument
        while True:
            cancellable_sleep(0.1)  # dies here with TaskCancelledError when cancelled

    with patch(
        'rotkehlchen.accounting.accountant.Accountant._process_event',
        side_effect=block_until_cancelled,
    ):
        first_task_id = _start_report(rotkehlchen_api_server)
        deadline = time.monotonic() + 10
        while _count_pnl_reports(rotkehlchen_api_server) == 0:
            assert time.monotonic() < deadline, 'the first report never started processing'
            time.sleep(0.1)

        outcome = wait_for_async_task(rotkehlchen_api_server, _start_report(rotkehlchen_api_server))  # noqa: E501
        assert outcome == {
            'result': None,
            'message': 'A PnL report is already being generated',
            'status_code': HTTPStatus.CONFLICT,
            'cause': 'conflict',
        }
        # the debug export and import share the same history manager and accountant
        debug_url = api_url_for(rotkehlchen_api_server, 'historyprocessingdebugresource')
        assert_error_response(
            response=requests.post(debug_url, json={'from_timestamp': 0, 'to_timestamp': 1}),
            contained_in_msg='A PnL report is already being generated',
            status_code=HTTPStatus.CONFLICT,
        )
        assert_error_response(
            response=requests.put(debug_url, json={'filepath': str(
                Path(__file__).resolve().parent.parent / 'data' / 'pnl_debug.json',
            )}),
            contained_in_msg='A PnL report is already being generated',
            status_code=HTTPStatus.CONFLICT,
        )
        assert _count_pnl_reports(rotkehlchen_api_server) == 1

        first_task = next(task for task in rotki.api_tasks if task.task_id == first_task_id)
        assert_proper_sync_response_with_result(requests.delete(api_url_for(
            rotkehlchen_api_server,
            'specific_async_tasks_resource',
            task_id=first_task_id,
        )))
        first_task.join(timeout=10)
        assert first_task.dead

    assert _count_pnl_reports(rotkehlchen_api_server) == 0
    assert assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'historystatusresource'),
    )) == {'processing_state': '', 'total_progress': '0'}

    # the slot was released, so the next report goes through and keeps its report
    outcome = wait_for_async_task(rotkehlchen_api_server, _start_report(rotkehlchen_api_server))
    assert isinstance(outcome['result'], int)
    assert _count_pnl_reports(rotkehlchen_api_server) == 1


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('callbacks_num', [2, STEPS_PER_CEX + 2])
def test_history_query_progress_counts_exchange_steps_once(
        rotkehlchen_api_server: APIServer,
        callbacks_num: int,
) -> None:
    """The steps an exchange reports through its callbacks fall within its own budget,
    so the query progress ends at 100 instead of passing it. An exchange firing more
    callbacks than its budget does not make the progress go back."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    manager = rotki.history_querying_manager

    class FakeExchange:
        name = 'fake'

        def query_history_with_callbacks(self, new_step_data: tuple, **kwargs: Any) -> None:  # pylint: disable=unused-argument
            new_step_callback, exchange_name = new_step_data
            for idx in range(callbacks_num):
                new_step_callback(f'{exchange_name} step {idx}')

    exchanges = [FakeExchange(), FakeExchange()]
    seen_progress: list[FVal] = []
    original_increase = manager._increase_progress

    def record_progress(step: int, total_steps: int, step_by: int = 1) -> int:
        result = original_increase(step, total_steps, step_by)
        seen_progress.append(manager.progress)
        return result

    with (
        patch.object(rotki.exchange_manager, 'iterate_exchanges', return_value=exchanges),
        patch.object(rotki.exchange_manager, 'connected_and_syncing_exchanges_num', return_value=len(exchanges)),  # noqa: E501
        patch.object(manager, '_increase_progress', side_effect=record_progress),
    ):
        manager.get_history(start_ts=Timestamp(0), end_ts=Timestamp(1), has_premium=False)

    assert seen_progress == sorted(seen_progress)
    if callbacks_num <= STEPS_PER_CEX:
        assert seen_progress[-1] == FVal(100)


@pytest.mark.parametrize('have_decoders', [True])
def test_query_history_errors(rotkehlchen_api_server: APIServer) -> None:
    """Test that errors in the history query REST API endpoint are handled properly"""
    # invalid from timestamp value
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historyprocessingresource'),
        json={'from_timestamp': -1},
    )
    assert_error_response(
        response=response,
        contained_in_msg=(
            'Failed to deserialize a timestamp entry. Timestamps can not have negative values'
        ),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # invalid to timestamp value
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historyprocessingresource'),
        json={'from_timestamp': 0, 'to_timestamp': 'foo'},
    )
    assert_error_response(
        response=response,
        contained_in_msg=(
            'Failed to deserialize a timestamp entry from string foo'
        ),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # invalid async_query type
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historyprocessingresource'),
        json={'from_timestamp': 0, 'to_timestamp': 1, 'async_query': 'boo'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='async_query": ["Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
def test_query_history_external_exchanges(rotkehlchen_api_server: APIServer) -> None:
    """Test that history is processed for external exchanges too"""
    start_ts = Timestamp(0)
    end_ts = Timestamp(1631455982)

    # import blockfi trades
    dir_path = Path(__file__).resolve().parent.parent
    filepath = dir_path / 'data' / 'blockfi-trades.csv'
    json_data = {'source': 'blockfi_trades', 'file': str(filepath)}
    requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'dataimportresource',
        ), json=json_data,
    )

    # Query history processing to start the history processing
    _, report_result, events_result = query_api_create_and_get_report(
        server=rotkehlchen_api_server,
        start_ts=start_ts,
        end_ts=end_ts,
        prepare_mocks=False,
    )
    assert len(events_result['entries']) == 2
    overview = report_result['entries'][0]['overview']
    assert FVal('4645.8444065096').is_close(FVal(overview[str(AccountingEventType.TRADE)]['taxable']))  # noqa: E501


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize(
    'added_exchanges',
    [(LOCATION_BINANCE, LOCATION_POLONIEX, LOCATION_KRAKEN)],
)
@pytest.mark.parametrize('ethereum_accounts', [[ETH_ADDRESS1, ETH_ADDRESS2, ETH_ADDRESS3]])
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('ascending_timestamp', [False, True])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
def test_query_pnl_report_events_pagination_filtering(
        rotkehlchen_api_server_with_exchanges: APIServer,
        ascending_timestamp: bool,
) -> None:
    """Test that for PnL reports pagination, filtering and order work fine"""
    start_ts = Timestamp(0)
    end_ts = Timestamp(1601040361)
    report_id, _, _ = query_api_create_and_get_report(
        server=rotkehlchen_api_server_with_exchanges,
        start_ts=start_ts,
        end_ts=end_ts,
        prepare_mocks=True,
    )

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'per_report_data_resource',
            report_id=report_id,
        ),
    )
    events_result = assert_proper_sync_response_with_result(response)
    master_events = events_result['entries']

    events = []
    for offset in (0, 10, 20, 30, 40):
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'per_report_data_resource',
                report_id=report_id,
            ),
            json={
                'offset': offset,
                'limit': 10,
                'order_by_attributes': ['timestamp'],
                'ascending': [ascending_timestamp],
            },
        )
        events_result = assert_proper_sync_response_with_result(response)
        assert len(events_result['entries']) <= 10
        events.extend(events_result['entries'])

    if ascending_timestamp is False:
        assert master_events == events
    else:
        reverse_master = master_events[::-1]
        # Verify all events are there. Order should be ascending ... but
        # since some events have same timestamps order when ascending is not
        # guaranteed to be the exact reverse as when descending
        for x in events:
            assert x in reverse_master
            reverse_master.remove(x)

    assert len(events) == 29
    for idx, x in enumerate(events):
        if idx == len(events) - 1:
            break

        if ascending_timestamp:
            assert x['timestamp'] <= events[idx + 1]['timestamp']
        else:
            assert x['timestamp'] >= events[idx + 1]['timestamp']


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('have_decoders', [[True]])
def test_history_debug_export(rotkehlchen_api_server: APIServer, tmp_path: Path) -> None:
    """Check that the format of the data exported matches the expected type, and that the
    access token in the IPFS gateway's query is not exported."""
    tx_id = '10' + str(make_evm_tx_hash())  # add a random tx id to the ignore list to ensure that at least one kind of event is ignored and is not empty  # noqa: E501
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.add_to_ignored_action_ids(
            write_cursor=write_cursor,
            identifiers=[tx_id],
        )

    assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'ipfs_gateway': 'https://my.node/ipfs?token=secret'}},
    ))
    expected_keys = ('events', 'settings', 'ignored_events_ids', 'pnl_settings')
    now = ts_now()
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historyprocessingdebugresource',
        ),
        json={
            'from_timestamp': Timestamp(0),
            'to_timestamp': now,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert tuple(result.keys()) == expected_keys
    assert result['pnl_settings'] == {'from_timestamp': Timestamp(0), 'to_timestamp': now}
    assert result['ignored_events_ids'] == [tx_id]
    assert result['settings']['ipfs_gateway'] == 'https://my.node/ipfs'

    path = tmp_path / 'pnl_debug.json'
    path.write_text('previous', encoding='utf-8')
    assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'historyprocessingdebugresource'),
        json={'from_timestamp': 0, 'to_timestamp': now, 'directory_path': str(tmp_path)},
    ))
    exported = json.loads(path.read_text(encoding='utf-8'))
    assert exported['settings']['ipfs_gateway'] == 'https://my.node/ipfs'
    assert exported['ignored_events_ids'] == [tx_id]


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('have_decoders', [[True]])
@pytest.mark.skipif(
    os.name == 'nt' or os.geteuid() == 0,
    reason='Requires non-root POSIX directory permissions',
)
def test_history_debug_export_to_read_only_directory(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    """Check that an export that can't replace the file fails cleanly and keeps the old one"""
    path = tmp_path / 'pnl_debug.json'
    path.write_text('previous', encoding='utf-8')
    tmp_path.chmod(0o500)  # the file can be written, but not replaced
    try:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historyprocessingdebugresource'),
            json={'from_timestamp': 0, 'to_timestamp': ts_now(), 'directory_path': str(tmp_path)},
        )
    finally:
        tmp_path.chmod(0o700)

    assert_error_response(response, 'Permission denied', status_code=HTTPStatus.CONFLICT)
    assert response.json()['cause'] == FailureCause.LOCAL_DB
    assert path.read_text(encoding='utf-8') == 'previous'
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_history_debug_import(rotkehlchen_api_server: APIServer) -> None:
    method = random.choice(['PATCH', 'PUT'])
    async_query = random.choice([True, False])
    filepath = Path(__file__).resolve().parent.parent / 'data' / 'pnl_debug.json'
    if method == 'PUT':
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'historyprocessingdebugresource',
            ),
            json={
                'filepath': str(filepath),
                'async_query': async_query,
            },
        )
        assert assert_proper_response_with_result(
            response=response,
            rotkehlchen_api_server=rotkehlchen_api_server,
            async_query=async_query,
        )
    else:
        with open(str(filepath), encoding='utf8') as infile:
            response = requests.patch(
                api_url_for(
                    rotkehlchen_api_server,
                    'historyprocessingdebugresource',
                ),
                files={'filepath': infile},
                data={'async_query': async_query},
            )
            assert assert_proper_response_with_result(
                response=response,
                rotkehlchen_api_server=rotkehlchen_api_server,
                async_query=async_query,
            )
    assert_pnl_debug_import(
        filepath=filepath,
        database=rotkehlchen_api_server.rest_api.rotkehlchen.data.db,
    )


@pytest.mark.freeze_time('2023-05-11 15:06:00 GMT')  # set to make sure coingecko queries history ( < 1 year from events)  # noqa: E501
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
def test_missing_prices_in_pnl_report(rotkehlchen_api_server: APIServer) -> None:
    """
    Test missing prices propagated during the PNL report
    """
    # set environment
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.user_write() as write_cursor:
        db = DBHistoryEvents(rotki.data.db)
        db.add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='whatever',
                sequence_index=0,
                timestamp=TimestampMS(1665336822000),
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=FVal(0.5),
                asset=A_BTC,
            ), *create_swap_events(
                timestamp=TimestampMS(1665336822000),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(amount=FVal('1'), asset=A_EUR),
                receive=AssetAmount(amount=FVal('320'), asset=A_DAI),
                group_identifier='tradeid1',
            )],
        )

    PriceHistorian.__instance = None
    price_historian = PriceHistorian(
        data_directory=rotki.data.data_directory,
        cryptocompare=MagicMock(spec=Cryptocompare),
        coingecko=Coingecko(database=None),
        defillama=MagicMock(spec=Defillama),
        uniswapv2=MagicMock(spec=UniswapV2Oracle),
        uniswapv3=MagicMock(spec=UniswapV3Oracle),
    )
    price_historian.set_oracles_order([HistoricalPriceOracle.COINGECKO])
    coingecko_api_calls = 0

    def mock_coingecko_return(url: str, *args: Any, **kwargs: Any) -> MockResponse:  # pylint: disable=unused-argument
        nonlocal coingecko_api_calls
        coingecko_api_calls += 1
        return MockResponse(HTTPStatus.TOO_MANY_REQUESTS, '{}')

    coingecko_patch = patch.object(price_historian._coingecko.session, 'get', side_effect=mock_coingecko_return)  # noqa: E501
    # create the PNL report
    with coingecko_patch:
        query_api_create_and_get_report(
            server=rotkehlchen_api_server,
            start_ts=Timestamp(1665336820),
            end_ts=Timestamp(1665336823),
            prepare_mocks=False,
        )

    # get the information about the report
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'historyactionableitemsresource',
        ),
    )
    result = assert_proper_sync_response_with_result(response=response, status_code=HTTPStatus.OK)
    assert coingecko_api_calls == 1  # only BTC; EUR->DAI swap prices from the fiat leg
    assert result['report_id'] == 1
    assert result['missing_prices'] == [{
        'from_asset': 'BTC',
        'to_asset': 'EUR',
        'time': 1665336822,
        'rate_limited': True,
    }]
