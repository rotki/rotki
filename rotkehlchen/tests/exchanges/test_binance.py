import datetime
import hashlib
import hmac
import json
import os
import warnings as test_warnings
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, call, patch
from urllib.parse import urlencode

import pytest
import requests

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.converters import asset_from_binance
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants.assets import A_BNB, A_BTC, A_DOT, A_ETH, A_EUR, A_USDT, A_WBTC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import BINANCE_MARKETS_KEY
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.exchanges.binance import (
    API_TIME_INTERVAL_CONSTRAINT_TS,
    BINANCE_ASSETS_STARTING_WITH_LD,
    BINANCE_LAUNCH_TS,
    BINANCE_SIMPLE_EARN_TIME_INTERVAL_CONSTRAINT_TS,
    Binance,
    BinancePermissionError,
    trade_from_binance,
)
from rotkehlchen.exchanges.exchange import HistoryEventQueue
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
)
from rotkehlchen.tests.utils.constants import A_ADA, A_AXS, A_BUSD, A_LUNA, A_RDN
from rotkehlchen.tests.utils.exchanges import (
    BINANCE_CONVERT_TRADES_RESPONSE,
    BINANCE_DEPOSITS_HISTORY_RESPONSE,
    BINANCE_FIATBUY_RESPONSE,
    BINANCE_FIATDEPOSITS_RESPONSE,
    BINANCE_FIATSELL_RESPONSE,
    BINANCE_FIATWITHDRAWS_RESPONSE,
    BINANCE_MYTRADES_RESPONSE,
    BINANCE_WITHDRAWALS_HISTORY_RESPONSE,
    assert_binance_asset_movements_result,
    mock_binance_balance_response,
)
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import ApiKey, ApiSecret, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now_in_ms

if TYPE_CHECKING:
    from rotkehlchen.history.events.structures.asset_movement import AssetMovement
    from rotkehlchen.history.price import PriceHistorian


def test_name():
    exchange = Binance('binance1', 'a', b'a', object(), object())
    assert exchange.location == LOCATION_BINANCE
    assert exchange.name == 'binance1'


def test_trade_from_binance(function_scope_binance):
    binance = function_scope_binance
    binance_trades_list = [
        {
            'symbol': 'RDNETH',
            'id': 1,
            'orderId': 1,
            'price': FVal(0.0063213),
            'qty': FVal(5.0),
            'commission': FVal(0.005),
            'commissionAsset': 'RDN',
            'time': 1512561941000,
            'isBuyer': True,
            'isMaker': False,
            'isBestMatch': True,
        }, {
            'symbol': 'ETHUSDT',
            'id': 2,
            'orderId': 2,
            'price': FVal(481.0),
            'qty': FVal(0.505),
            'commission': FVal(0.242905),
            'commissionAsset': 'USDT',
            'time': 1531117990000,
            'isBuyer': False,
            'isMaker': True,
            'isBestMatch': True,
        }, {
            'symbol': 'BTCUSDT',
            'id': 3,
            'orderId': 3,
            'price': FVal(6376.39),
            'qty': FVal(0.051942),
            'commission': FVal(0.00005194),
            'commissionAsset': 'BTC',
            'time': 1531728338000,
            'isBuyer': True,
            'isMaker': False,
            'isBestMatch': True,
        }, {
            'symbol': 'ADAUSDT',
            'id': 4,
            'orderId': 4,
            'price': FVal(0.17442),
            'qty': FVal(285.2),
            'commission': FVal(0.00180015),
            'commissionAsset': 'BNB',
            'time': 1531871806000,
            'isBuyer': False,
            'isMaker': True,
            'isBestMatch': True,
        },
    ]
    our_expected_list = [
        [SwapEvent(
            timestamp=TimestampMS(1512561941000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.03160650'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1512561941000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_RDN,
            amount=FVal('5.0'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1512561941000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_RDN,
            amount=FVal('0.005'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1',
            ),
            location_label=binance.name,
        )],
        [SwapEvent(
            timestamp=TimestampMS(1531117990000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.505'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='2',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531117990000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('242.9050'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='2',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531117990000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_USDT,
            amount=FVal('0.242905'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='2',
            ),
            location_label=binance.name,
        )],
        [SwapEvent(
            timestamp=TimestampMS(1531728338000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDT,
            amount=FVal('331.20244938'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='3',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531728338000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=FVal('0.051942'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='3',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531728338000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BTC,
            amount=FVal('0.00005194'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='3',
            ),
            location_label=binance.name,
        )],
        [SwapEvent(
            timestamp=TimestampMS(1531871806000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ADA,
            amount=FVal('285.2'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='4',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531871806000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('49.744584'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='4',
            ),
            location_label=binance.name,
        ), SwapEvent(
            timestamp=TimestampMS(1531871806000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.00180015'),
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='4',
            ),
            location_label=binance.name,
        )],
    ]

    for idx, binance_trade in enumerate(binance_trades_list):
        _, events = trade_from_binance(
            binance_trade,
            binance.symbols_to_pair,
            location=LOCATION_BINANCE,
            exchange_name=binance.name,
        )
        assert events == our_expected_list[idx]
        assert isinstance(events[2].asset, Asset)


@pytest.mark.skipif(
    'CI' in os.environ,
    reason='https://twitter.com/LefterisJP/status/1598107187184037888',
)
@pytest.mark.asset_test
def test_binance_assets_are_known(inquirer):  # pylint: disable=unused-argument
    exchange_data = requests.get('https://api3.binance.com/api/v3/exchangeInfo').json()
    binance_assets = set()
    assets_starting_with_ld = set()
    for pair_symbol in exchange_data['symbols']:
        for atype in ('baseAsset', 'quoteAsset'):
            symbol = pair_symbol[atype]
            if symbol.startswith('LD'):
                assets_starting_with_ld.add(symbol)
            binance_assets.add(symbol)

    sorted_assets = sorted(binance_assets)
    missing_assets = {
        'OLDSKY',  # no information in the platform about the asset
    }

    for binance_asset in sorted_assets:
        try:
            _ = asset_from_binance(binance_asset)
        except UnknownAsset as e:
            if binance_asset not in missing_assets:
                test_warnings.warn(UserWarning(
                    f'Found unknown asset {e.identifier} with symbol {binance_asset} in binance. '
                    f'Support for it has to be added',
                ))

    assert assets_starting_with_ld == set(BINANCE_ASSETS_STARTING_WITH_LD)


def test_binance_query_balances_include_features(function_scope_binance: Binance):
    """Test that querying binance balances includes the futures wallet"""
    binance = function_scope_binance
    with patch.object(
        target=binance.session,
        attribute='request',
        side_effect=mock_binance_balance_response,
    ):
        balances, msg, _ = binance.query_balances()

    assert msg == ''
    assert len(balances) == 7
    assert balances[A_BTC].amount == FVal('4723849.39208129')
    assert balances[A_ETH].amount == FVal('4763368.68006011')
    assert balances[A_BUSD].amount == FVal('5.82211108')
    assert balances[A_USDT].amount == FVal('202.01000000')
    assert balances[A_DOT].amount == FVal('500.55')
    assert balances[A_WBTC].amount == FVal('2.1')
    assert balances[A_AXS].amount == FVal('122.09202928')


def test_binance_query_trade_history(function_scope_binance: Binance):
    """Test that turning a binance trade as returned by the server to our format works"""
    binance = function_scope_binance

    def mock_my_trades(url, params, **kwargs):  # pylint: disable=unused-argument
        if 'myTrades' in url:
            if params.get('symbol') == 'BNBBTC':
                text = BINANCE_MYTRADES_RESPONSE
            else:
                text = '[]'
        elif 'fiat/payments' in url:
            from_ts, to_ts = params.get('startTime'), params.get('endTime')
            if params.get('transactionType') == 0:
                if from_ts < 1624529919000 < to_ts:
                    text = BINANCE_FIATBUY_RESPONSE
                else:
                    text = '[]'
            elif params.get('transactionType') == 1:
                if from_ts < 1628529919000 < to_ts:
                    text = BINANCE_FIATSELL_RESPONSE
                else:
                    text = '[]'
            else:
                raise AssertionError('Unexpected binance request in test')
        else:
            text = '[]'

        return MockResponse(200, text)

    with patch.object(binance.session, 'request', side_effect=mock_my_trades):
        events, _ = binance.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=Timestamp(1638529919),
        )

    with function_scope_binance.db.conn.read_ctx() as cursor:
        assert function_scope_binance.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.BINANCE_PAIR_LAST_ID,
            connection=function_scope_binance.connection_identifier,
            queried_pair='BNBBTC',
        ) == 28457

    assert events == [SwapEvent(
        timestamp=TimestampMS(1499865549590),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('48.0000120000000000'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='28457',
        ),
        location_label=binance.name,
    ), SwapEvent(
        timestamp=TimestampMS(1499865549590),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BNB,
        amount=FVal('12.00000000'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='28457',
        ),
        location_label=binance.name,
    ), SwapEvent(
        timestamp=TimestampMS(1499865549590),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BNB,
        amount=FVal('10.10000000'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='28457',
        ),
        location_label=binance.name,
    ), SwapEvent(
        timestamp=TimestampMS(1624529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        amount=FVal('19.800000064'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='353fca443f06466db0c4dc89f94f027a',
        ),
        location_label=binance.name,
    ), SwapEvent(
        timestamp=TimestampMS(1624529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_LUNA,
        amount=FVal('4.462'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='353fca443f06466db0c4dc89f94f027a',
        ),
        location_label=binance.name,
    ), SwapEvent(
        timestamp=TimestampMS(1624529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_EUR,
        amount=FVal('0.2'),
        location_label=binance.name,
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='353fca443f06466db0c4dc89f94f027a',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1628529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('4.462'),
        location_label=binance.name,
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='463fca443f06466db0c4dc89f94f027a',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1628529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('19.800000064'),
        location_label=binance.name,
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='463fca443f06466db0c4dc89f94f027a',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1628529919000),
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_EUR,
        amount=FVal('0.2'),
        location_label=binance.name,
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BINANCE,
            unique_id='463fca443f06466db0c4dc89f94f027a',
        ),
    )]


def test_binance_query_history_events_failure_keeps_range(function_scope_binance):
    """Test that a failing sub-query makes query_online_history_events report no progress,
    so the base class does not mark the range as queried.

    Regression test for end_ts being returned unconditionally even when a sub-query
    raised: the failed window was saved as queried and its deposits/withdrawals/fiat
    movements were never fetched again.
    """
    def query_success(**kwargs):
        return []

    def query_failure(**kwargs):
        raise RemoteError('boom', cause=FailureCause.NETWORK)

    binance = function_scope_binance
    end_ts = Timestamp(1638529919)
    with (
        patch.object(binance, '_query_online_asset_movements', query_success),
        patch.object(binance, '_query_online_trade_history', query_failure),
    ):
        _, actual_end_ts = binance.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=end_ts,
        )
    assert actual_end_ts == Timestamp(0)

    with (  # and when nothing fails the full range is reported as queried
        patch.object(binance, '_query_online_asset_movements', query_success),
        patch.object(binance, '_query_online_trade_history', query_success),
    ):
        _, actual_end_ts = binance.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=end_ts,
        )
    assert actual_end_ts == end_ts


def test_binance_flushes_asset_movements_before_trade_failure(
        function_scope_binance: Binance,
) -> None:
    event_queue = MagicMock(spec=HistoryEventQueue)
    asset_movement = MagicMock()
    with (
        patch.object(
            function_scope_binance,
            '_query_online_asset_movements',
            return_value=[asset_movement],
        ),
        patch.object(
            function_scope_binance,
            '_query_online_trade_history',
            side_effect=RemoteError('failed to query trades', cause=FailureCause.NETWORK),
        ),
    ):
        _, actual_end_ts = function_scope_binance._query_online_history_events(
            start_ts=Timestamp(1),
            end_ts=Timestamp(2),
            force_refresh=False,
            event_queue=event_queue,
        )

    event_queue.flush.assert_called_once_with([asset_movement])
    assert actual_end_ts == Timestamp(1)


def test_binance_history_query_persists_completed_pairs_on_rate_limit(
        function_scope_binance: Binance,
) -> None:
    """Completed pairs remain committed when a later pair repeatedly exhausts its 429 retries."""
    binance = function_scope_binance
    binance.selected_pairs = ['BNBBTC', 'BNBBTC', 'ETHBTC']
    first_trade = json.loads(BINANCE_MYTRADES_RESPONSE)[0] | {'id': 1, 'commission': '0'}
    second_trade = first_trade | {
        'symbol': 'ETHBTC',
        'id': 2,
        'commissionAsset': 'ETH',
        'time': 1609459201000,
    }
    with (
        patch.object(binance, '_query_online_asset_movements', return_value=[]),
        patch.object(binance, '_query_online_fiat_payments', return_value=[]),
        patch.object(binance, '_query_online_convert_trades', return_value=[]),
        patch.object(
            binance,
            'api_query_list',
            side_effect=(
                [first_trade],
                RemoteError(
                    'HTTP status code: 429 after exhausting the retries',
                    cause=FailureCause.NETWORK,
                ),
                RemoteError(
                    'HTTP status code: 429 after exhausting the retries',
                    cause=FailureCause.NETWORK,
                ),
                [second_trade],
            ),
        ) as mock_api_query,
        patch('rotkehlchen.exchanges.exchange.ts_now', return_value=Timestamp(1800000000)),
    ):
        binance.query_history_events()
        binance.query_history_events()

        assert [
            (
                entry.kwargs['options']['symbol'],
                entry.kwargs['options'].get('fromId'),
                entry.kwargs['options'].get('startTime'),
            )
            for entry in mock_api_query.call_args_list
        ] == [
            ('BNBBTC', 0, None),
            ('ETHBTC', 0, None),
            ('ETHBTC', 0, None),
        ]

        with binance.db.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM history_events WHERE group_identifier=?',
                (create_group_identifier_from_unique_id(
                    location=LOCATION_BINANCE,
                    unique_id='1',
                ),),
            ).fetchone()[0] == 2
            assert binance.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.BINANCE_PAIR_LAST_ID,
                connection=binance.connection_identifier,
                queried_pair='BNBBTC',
            ) == 1
            assert binance.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS,
                connection=binance.connection_identifier,
                queried_pair='BNBBTC',
            ) == Timestamp(1800000000)
            assert binance.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.BINANCE_PAIR_LAST_ID,
                connection=binance.connection_identifier,
                queried_pair='ETHBTC',
            ) is None
            assert cursor.execute(
                'SELECT COUNT(*) FROM used_query_ranges WHERE name=?',
                (connection_range_name(binance.connection_identifier, 'history_events'),),
            ).fetchone()[0] == 0

        binance.query_history_events()

    with binance.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier IN (?, ?)',
            (
                create_group_identifier_from_unique_id(
                    location=LOCATION_BINANCE,
                    unique_id='1',
                ),
                create_group_identifier_from_unique_id(
                    location=LOCATION_BINANCE,
                    unique_id='2',
                ),
            ),
        ).fetchone()[0] == 4
        assert binance.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.BINANCE_PAIR_LAST_ID,
            connection=binance.connection_identifier,
            queried_pair='ETHBTC',
        ) == 2
        assert binance.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS,
            connection=binance.connection_identifier,
            queried_pair='ETHBTC',
        ) == Timestamp(1800000000)
        assert cursor.execute(
            'SELECT COUNT(*) FROM used_query_ranges WHERE name=?',
            (connection_range_name(binance.connection_identifier, 'history_events'),),
        ).fetchone()[0] == 1


def test_binance_query_trade_history_unexpected_data(function_scope_binance):
    """Test that turning a binance trade that contains unexpected data is handled gracefully"""
    binance = function_scope_binance
    binance.cache_ttl_secs = 0
    original_selected_pairs = binance.selected_pairs

    def mock_my_trades(url, params, **kwargs):  # pylint: disable=unused-argument
        if params.get('symbol') == 'BNBBTC' or params.get('symbol') == 'doesnotexist':
            text = BINANCE_MYTRADES_RESPONSE
        else:
            text = '[]'

        return MockResponse(200, text)

    def query_binance_and_test(input_trade_str, query_specific_markets=None):
        patch_get = patch.object(binance.session, 'request', side_effect=mock_my_trades)
        patch_response = patch(
            'rotkehlchen.tests.exchanges.test_binance.BINANCE_MYTRADES_RESPONSE',
            new=input_trade_str,
        )
        binance.selected_pairs = query_specific_markets if query_specific_markets is not None else original_selected_pairs  # noqa: E501
        with patch_get, patch_response:
            events, _ = binance.query_online_history_events(
                start_ts=Timestamp(0),
                end_ts=Timestamp(1564301134),
            )

        assert len(events) == 0

    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"qty": "12.00000000"',
        '"qty": "dsadsad"',
    )
    query_binance_and_test(input_str)

    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"price": "4.00000100"',
        '"price": null',
    )
    query_binance_and_test(input_str)

    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"symbol": "BNBBTC"',
        '"symbol": "nonexistingmarket"',
    )
    query_binance_and_test(
        input_str,
        query_specific_markets=['doesnotexist'],
    )

    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"time": 1499865549590',
        '"time": "sadsad"',
    )
    query_binance_and_test(input_str)

    # Delete an entry
    input_str = BINANCE_MYTRADES_RESPONSE.replace('"isBuyer": true,', '')
    query_binance_and_test(input_str)

    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"commission": "10.10000000"',
        '"commission": "fdfdfdsf"',
    )
    query_binance_and_test(input_str)

    # unknown fee currency
    input_str = BINANCE_MYTRADES_RESPONSE.replace(
        '"commissionAsset": "BNB"',
        '"commissionAsset": "DSDSDS"',
    )
    query_binance_and_test(input_str)


def test_binance_query_deposits_withdrawals(function_scope_binance: Binance) -> None:
    """Test the happy case of binance deposit withdrawal query

    NB: set `start_ts` and `end_ts` with a difference less than 90 days to
    prevent requesting with a time delta.
    """
    start_ts = 1508022000  # 2017-10-15
    end_ts = 1636400907
    binance = function_scope_binance

    def mock_get_history_events(url, params, **kwargs):  # pylint: disable=unused-argument
        from_ts, to_ts = params.get('startTime'), params.get('endTime')
        if 'capital/deposit' in url:
            if from_ts >= 1508022000000 and to_ts <= 1515797999999:
                response_str = BINANCE_DEPOSITS_HISTORY_RESPONSE
            else:
                response_str = '[]'
        elif 'capital/withdraw' in url:
            if from_ts <= 1508198532000 <= to_ts:
                response_str = BINANCE_WITHDRAWALS_HISTORY_RESPONSE
            else:
                response_str = '[]'
        elif 'fiat/orders' in url:
            from_ts, to_ts = params.get('startTime'), params.get('endTime')
            if params.get('transactionType') == 0:
                if from_ts < 1626144956000 < to_ts:
                    response_str = BINANCE_FIATDEPOSITS_RESPONSE
                else:
                    response_str = '[]'
            elif params.get('transactionType') == 1:
                if from_ts < 1636144956000 < to_ts:
                    response_str = BINANCE_FIATWITHDRAWS_RESPONSE
                else:
                    response_str = '[]'
            else:
                raise AssertionError('Unexpected binance request in test')
        elif 'myTrades' in url or 'fiat/payments' in url or 'convert/tradeFlow' in url:
            response_str = '[]'
        else:
            raise AssertionError('Unexpected binance request in test')

        return MockResponse(200, response_str)

    with patch.object(binance.session, 'request', side_effect=mock_get_history_events):
        movements, _ = binance.query_online_history_events(
            start_ts=Timestamp(start_ts),
            end_ts=Timestamp(end_ts),
        )

    errors = consume_errors(binance.msg_aggregator)
    warnings = consume_warnings(binance.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    assert_binance_asset_movements_result(
        movements=cast('list[AssetMovement]', movements),
        location=LOCATION_BINANCE,
        got_fiat=True,
    )


def test_binance_query_deposits_withdrawals_unexpected_data(function_scope_binance):
    """Test that we handle unexpected deposit withdrawal query data gracefully

    NB: set `start_ts` and `end_ts` with a difference less than 90 days to
    prevent requesting with a time delta.
    """
    start_ts = 1508022000  # 2017-10-15
    end_ts = 1508540400  # 2017-10-21 (less than 90 days since `start_ts`)
    binance = function_scope_binance

    def mock_binance_and_query(deposits, withdrawals, expected_warnings_num, expected_errors_num):

        def mock_get_history_events(url, **kwargs):  # pylint: disable=unused-argument
            if 'deposit' in url:
                response_str = deposits
            else:
                response_str = withdrawals

            return MockResponse(200, response_str)

        with patch.object(binance.session, 'request', side_effect=mock_get_history_events):
            movements, _ = binance.query_online_history_events(
                start_ts=Timestamp(start_ts),
                end_ts=Timestamp(end_ts),
            )

        if expected_errors_num == 0 and expected_warnings_num == 0:
            if len(movements) == 2:
                assert movements[1].event_subtype == HistoryEventSubType.FEE
            else:
                assert len(movements) == 1
        else:
            assert len(movements) == 0

    def check_permutations_of_input_invalid_data(deposits, withdrawals):
        # First make sure it works with normal data
        mock_binance_and_query(
            deposits,
            withdrawals,
            expected_warnings_num=0,
            expected_errors_num=0,
        )
        testing_deposits = 'amount' in deposits

        # From here and on test unexpected data
        # invalid timestamp
        if testing_deposits:
            new_deposits = deposits.replace('1508198532000', '"dasdd"')
            new_withdrawals = withdrawals
        else:
            new_deposits = deposits
            new_withdrawals = withdrawals.replace('"2017-10-17 00:02:12"', '"dasdd"')
        mock_binance_and_query(
            new_deposits,
            new_withdrawals,
            expected_warnings_num=0,
            expected_errors_num=1,
        )

        # invalid asset
        if testing_deposits:
            new_deposits = deposits.replace('"ETH"', '[]')
            new_withdrawals = withdrawals
        else:
            new_deposits = deposits
            new_withdrawals = withdrawals.replace('"ETH"', '[]')
        mock_binance_and_query(
            new_deposits,
            new_withdrawals,
            expected_warnings_num=0,
            expected_errors_num=1,
        )

        # Unknown asset
        if testing_deposits:
            new_deposits = deposits.replace('"ETH"', '"dasdsDSDSAD"')
            new_withdrawals = withdrawals
        else:
            new_deposits = deposits
            new_withdrawals = withdrawals.replace('"ETH"', '"dasdsDSDSAD"')
        mock_binance_and_query(
            new_deposits,
            new_withdrawals,
            expected_warnings_num=1,
            expected_errors_num=0,
        )

        # Invalid amount
        if testing_deposits:
            new_deposits = deposits.replace('0.04670582', 'null')
            new_withdrawals = withdrawals
        else:
            new_deposits = deposits
            new_withdrawals = withdrawals.replace('0.04670582', 'null')
        mock_binance_and_query(
            new_deposits,
            new_withdrawals,
            expected_warnings_num=0,
            expected_errors_num=1,
        )

        # Missing Key Error
        if testing_deposits:
            new_deposits = deposits.replace('"amount": 0.04670582,', '')
            new_withdrawals = withdrawals
        else:
            new_deposits = deposits
            new_withdrawals = withdrawals.replace('"amount": 0.04670582,', '')
        mock_binance_and_query(
            new_deposits,
            new_withdrawals,
            expected_warnings_num=0,
            expected_errors_num=1,
        )

    # To make the test easy to write the values for deposit/withdrawal attributes
    # are the same in the two examples below
    empty_deposits = '[]'
    empty_withdrawals = '[]'
    input_withdrawals = """[{
        "id":"7213fea8e94b4a5593d507237e5a555b",
        "amount": 0.04670582,
        "transactionFee": 0.01,
        "address": "0x6915f16f8791d0a1cc2bf47c13a6b2a92000504b",
        "coin": "ETH",
        "txId": "0xdf33b22bdb2b28b1f75ccd201a4a4m6e7g83jy5fc5d5a9d1340961598cfcb0a1",
        "applyTime": "2017-10-17 00:02:12",
        "status": 4
        }]"""
    check_permutations_of_input_invalid_data(
        deposits=empty_deposits,
        withdrawals=input_withdrawals,
    )

    input_deposits = """[{
        "insertTime": 1508198532000,
        "amount": 0.04670582,
        "coin": "ETH",
        "address": "0x6915f16f8791d0a1cc2bf47c13a6b2a92000504b",
        "txId": "0xdf33b22bdb2b28b1f75ccd201a4a4m6e7g83jy5fc5d5a9d1340961598cfcb0a1",
        "status": 1
        }]"""
    check_permutations_of_input_invalid_data(
        deposits=input_deposits,
        withdrawals=empty_withdrawals,
    )


def test_binance_query_deposits_withdrawals_gte_89_days(function_scope_binance):
    """Test the not so happy case of binance deposit withdrawal query

    From `start_ts` to `end_ts` there is a difference gte 89 days, which forces
    to request using a time delta (from API_TIME_INTERVAL_CONSTRAINT_TS). As
    the `mock_get_deposit_withdrawal()` results are the same as in
    `test_binance_query_deposits_withdrawals`, we only assert the number of
    movements.

    NB: this test implementation must mock 8 requests instead of 4.
    """
    start_ts = 0  # Defaults to BINANCE_LAUNCH_TS
    end_ts = BINANCE_LAUNCH_TS + API_TIME_INTERVAL_CONSTRAINT_TS  # eq 89 days after
    binance = function_scope_binance

    def get_time_delta_deposit_result():
        yield from [
            BINANCE_DEPOSITS_HISTORY_RESPONSE,
            '[]',
        ]

    def get_time_delta_withdraw_result():
        yield from [
            '[]',
            BINANCE_WITHDRAWALS_HISTORY_RESPONSE,
        ]

    def get_fiat_deposit_result():
        yield from [
            '[]',
            BINANCE_FIATDEPOSITS_RESPONSE,
        ]

    def get_fiat_withdraw_result():
        yield from [
            BINANCE_FIATWITHDRAWS_RESPONSE,
            '[]',
        ]

    def mock_get_history_events(url, params, **kwargs):  # pylint: disable=unused-argument
        if 'capital/deposit' in url:
            response_str = next(get_deposit_result)
        elif 'capital/withdraw' in url:
            response_str = next(get_withdraw_result)
        elif 'fiat/orders' in url:
            if params.get('transactionType') == 0:
                response_str = next(get_fiat_deposit_result)
            elif params.get('transactionType') == 1:
                response_str = next(get_fiat_withdraw_result)
            else:
                raise AssertionError('Unexpected binance request in test')
        elif 'myTrades' in url or 'fiat/payments' in url or 'convert/tradeFlow' in url:
            response_str = '[]'
        else:
            raise AssertionError('Unexpected binance request in test')

        return MockResponse(200, response_str)

    get_deposit_result = get_time_delta_deposit_result()
    get_withdraw_result = get_time_delta_withdraw_result()
    get_fiat_deposit_result = get_fiat_deposit_result()
    get_fiat_withdraw_result = get_fiat_withdraw_result()

    with patch.object(binance.session, 'request', side_effect=mock_get_history_events):
        movements, _ = binance.query_online_history_events(
            start_ts=Timestamp(start_ts),
            end_ts=Timestamp(end_ts),
        )

    errors = consume_errors(binance.msg_aggregator)
    warnings = consume_warnings(binance.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    assert len(movements) == 9


@pytest.mark.freeze_time(datetime.datetime(2020, 11, 24, 3, 14, 15, tzinfo=datetime.UTC))
def test_api_query_list_calls_with_time_delta(function_scope_binance):
    """Test the `api_query_list()` arguments when deposit/withdraw history
    requests involve a time delta.

    From `start_ts` to `end_ts` there is a difference gte 89 days, which forces
    to request using a time delta (from API_TIME_INTERVAL_CONSTRAINT_TS).
    """
    now_ts_ms = int(datetime.datetime.now(tz=datetime.UTC).timestamp()) * 1000
    start_ts = 0  # Defaults to BINANCE_LAUNCH_TS
    end_ts = BINANCE_LAUNCH_TS + API_TIME_INTERVAL_CONSTRAINT_TS  # eq 89 days after
    expected_calls = [
        call(
            'sapi',
            'capital/deposit/hisrec',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1500001200000,
                'endTime': 1507690799999,
            },
        ),
        call(
            'sapi',
            'capital/deposit/hisrec',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1507690800000,
                'endTime': 1507690800000,
            },
        ),
        call(
            'sapi',
            'capital/withdraw/history',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1500001200000,
                'endTime': 1507690799999,
            },
        ),
        call(
            'sapi',
            'capital/withdraw/history',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1507690800000,
                'endTime': 1507690800000,
            },
        ),
        call(
            'sapi',
            'fiat/orders',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1500001200000,
                'endTime': 1507690799999,
                'transactionType': 0,
            },
        ),
        call(
            'sapi',
            'fiat/orders',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1507690800000,
                'endTime': 1507690800000,
                'transactionType': 0,
            },
        ),
        call(
            'sapi',
            'fiat/orders',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1500001200000,
                'endTime': 1507690799999,
                'transactionType': 1,
            },
        ),
        call(
            'sapi',
            'fiat/orders',
            options={
                'timestamp': now_ts_ms,
                'startTime': 1507690800000,
                'endTime': 1507690800000,
                'transactionType': 1,
            },
        ),
    ]
    binance = function_scope_binance

    with patch.object(binance, 'api_query_list') as mock_api_query_list:
        binance.query_online_history_events(
            start_ts=Timestamp(start_ts),
            end_ts=Timestamp(end_ts),
        )
        assert mock_api_query_list.call_args_list[:8] == expected_calls


@pytest.mark.freeze_time(datetime.datetime(2020, 11, 24, 3, 14, 15, tzinfo=datetime.UTC))
@pytest.mark.parametrize('db_settings', [{'query_retry_limit': 2}])
def test_api_query_retry_on_status_code_429(function_scope_binance):
    """Test when Binance API returns 429 and the request is retried, the
    signature is not polluted by any attribute from the previous call.
    """
    binance = function_scope_binance
    offset_ms = 1000
    call_options = {
        'fromId': 0,
        'limit': 1000,
        'symbol': 'BUSDUSDT',
        'recvWindow': 10000,
        'timestamp': str(ts_now_in_ms() + offset_ms),
    }
    signature = hmac.new(
        binance.secret,
        urlencode(call_options).encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    call_options['signature'] = signature
    base_url = 'https://api.binance.com/api/v3/myTrades'

    # NB: all calls must have the same signature (time frozen)
    expected_calls = [
        call(method='GET', url=base_url, params=call_options, timeout=(30, 30)),
    ] * 3

    def get_mocked_response():
        yield from [MockResponse(429, '[]'), MockResponse(418, '[]'), MockResponse(418, '[]')]

    def mock_response(url, timeout, *args, **kwargs):  # pylint: disable=unused-argument
        return next(get_response)

    get_response = get_mocked_response()
    with (
        patch.object(binance, 'offset_ms', new=1000),
        patch('rotkehlchen.exchanges.binance.cancellable_sleep') as sleep,
        patch.object(binance.session, 'request', side_effect=mock_response) as binance_mock_get,
    ):
        with pytest.raises(RemoteError) as e:
            binance.api_query(
                api_type='api',
                method='myTrades',
                options={
                    'fromId': 0,
                    'limit': 1000,
                    'symbol': 'BUSDUSDT',
                },
            )

        assert 'myTrades failed with HTTP status code: 418' in str(e.value)
        assert sleep.call_args_list == [call(5), call(10)]
        assert binance_mock_get.call_args_list == expected_calls


def test_binance_query_trade_history_custom_markets(function_scope_binance):
    """Test that custom pairs are queried correctly"""
    binance_api_key = ApiKey('binance_api_key')
    binance_api_secret = ApiSecret(b'binance_api_secret')
    function_scope_binance.connection_identifier = function_scope_binance.db.add_exchange(
        name='binance',
        connector=LOCATION_BINANCE,
        api_key=binance_api_key,
        api_secret=binance_api_secret,
    )
    binance = function_scope_binance

    markets = ['ETHBTC', 'BNBBTC', 'BTCUSDC']
    binance.edit_exchange_extras({BINANCE_MARKETS_KEY: markets})
    count = 0
    seen = set()

    def mock_my_trades(url, params, *args, **kwargs):  # pylint: disable=unused-argument
        nonlocal count
        if 'myTrades' in url:
            count += 1
            market = params.get('symbol')
            assert market in markets and market not in seen
            seen.add(market)
        text = '[]'
        return MockResponse(200, text)

    with patch.object(binance.session, 'request', side_effect=mock_my_trades):
        binance.query_online_history_events(start_ts=Timestamp(0), end_ts=Timestamp(1564301134))

    assert count == len(markets)


@pytest.mark.parametrize('binance_location', [LOCATION_BINANCE, LOCATION_BINANCEUS])
def test_binance_new_pair_trade_query_starts_at_history_range(
        function_scope_binance: Binance,
) -> None:
    """New and empty pairs use their own durable history progress instead of the shared range."""
    function_scope_binance.selected_pairs = ['BNBBTC']
    function_scope_binance.history_start_ts = Timestamp(1600000000)
    first_end_ts = Timestamp(1800000000)
    second_end_ts = Timestamp(1900000000)
    with (
        patch.object(function_scope_binance, '_query_online_fiat_payments', return_value=[]),
        patch.object(function_scope_binance, '_query_online_convert_trades', return_value=[]),
        patch.object(function_scope_binance, 'api_query_list', return_value=[]) as query,
    ):
        function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1700000000),
            end_ts=first_end_ts,
        )
        # The same range is already complete for this pair, even though the shared range may be
        # retried because another Binance source failed.
        function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1700000000),
            end_ts=first_end_ts,
        )
        function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(first_end_ts + 1),
            end_ts=second_end_ts,
        )
        function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1650000000),
            end_ts=Timestamp(1650000100),
            force_refresh=True,
        )

    assert query.call_args_list == [call(
        'api',
        'myTrades',
        options={
            'symbol': 'BNBBTC',
            'limit': 1000,
            'startTime': 1600000000000,
        },
    ), call(
        'api',
        'myTrades',
        options={
            'symbol': 'BNBBTC',
            'limit': 1000,
            'startTime': 1800000001000,
        },
    ), call(
        'api',
        'myTrades',
        options={
            'symbol': 'BNBBTC',
            'limit': 1000,
            'startTime': 1650000000000,
        },
    )]
    with function_scope_binance.db.conn.read_ctx() as cursor:
        assert function_scope_binance.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS,
            connection=function_scope_binance.connection_identifier,
            queried_pair='BNBBTC',
        ) == second_end_ts


def test_binance_batches_empty_pair_query_progress(function_scope_binance: Binance) -> None:
    """Empty pair checkpoints share a single DB transaction when an event queue is provided."""
    function_scope_binance.selected_pairs = ['BNBBTC', 'ETHBTC']
    function_scope_binance.history_start_ts = Timestamp(1600000000)
    event_queue = MagicMock(spec=HistoryEventQueue)
    with (
        patch.object(function_scope_binance, '_query_online_fiat_payments', return_value=[]),
        patch.object(function_scope_binance, '_query_online_convert_trades', return_value=[]),
        patch.object(function_scope_binance, 'api_query_list', return_value=[]),
    ):
        function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1600000000),
            end_ts=Timestamp(1600000100),
            event_queue=event_queue,
        )

    assert event_queue.flush.call_count == 1
    assert event_queue.flush.call_args.args == ()
    assert event_queue.flush.call_args.kwargs['cursor_update'].keywords['pairs_progress'] == {
        'BNBBTC': (None, Timestamp(1600000100)),
        'ETHBTC': (None, Timestamp(1600000100)),
    }


def test_binance_cursorless_pair_finds_later_trade_with_start_time(
        function_scope_binance: Binance,
) -> None:
    """A start-only bootstrap returns the oldest trade without scanning empty daily windows."""
    function_scope_binance.selected_pairs = ['BNBBTC']
    function_scope_binance.history_start_ts = Timestamp(1600000000)
    trade = json.loads(BINANCE_MYTRADES_RESPONSE)[0] | {
        'commission': '0',
        'id': 1,
        'time': 1600086401000,
    }
    with (
        patch.object(function_scope_binance, '_query_online_fiat_payments', return_value=[]),
        patch.object(function_scope_binance, '_query_online_convert_trades', return_value=[]),
        patch.object(
            function_scope_binance,
            'api_query_list',
            return_value=[trade],
        ) as query,
    ):
        events = function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1600000000),
            end_ts=Timestamp(1600172800),
        )

    assert len(events) == 2
    assert [entry.kwargs['options'] for entry in query.call_args_list] == [{
        'symbol': 'BNBBTC',
        'limit': 1000,
        'startTime': 1600000000000,
    }]
    with function_scope_binance.db.conn.read_ctx() as cursor:
        assert function_scope_binance.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.BINANCE_PAIR_LAST_QUERY_TS,
            connection=function_scope_binance.connection_identifier,
            queried_pair='BNBBTC',
        ) == Timestamp(1600172800)


def test_binance_trade_id_pagination_stops_at_query_end(
        function_scope_binance: Binance,
) -> None:
    """ID pagination after a full bootstrap page excludes trades beyond the requested range."""
    function_scope_binance.selected_pairs = ['BNBBTC']
    start_ts = Timestamp(1600000000)
    end_ts = Timestamp(start_ts + 2)
    base_trade = json.loads(BINANCE_MYTRADES_RESPONSE)[0] | {'commission': '0'}
    first_page = [
        base_trade | {'id': trade_id, 'time': start_ts * 1000 + trade_id}
        for trade_id in range(1000)
    ]
    second_page = [
        base_trade | {'id': 1000, 'time': end_ts * 1000},
        base_trade | {'id': 1001, 'time': end_ts * 1000 + 1},
    ]
    with (
        patch.object(function_scope_binance, '_query_online_fiat_payments', return_value=[]),
        patch.object(function_scope_binance, '_query_online_convert_trades', return_value=[]),
        patch.object(
            function_scope_binance,
            'api_query_list',
            side_effect=(first_page, second_page),
        ) as query,
    ):
        events = function_scope_binance._query_online_trade_history(
            start_ts=start_ts,
            end_ts=end_ts,
            force_refresh=True,
        )

    assert len(events) == 2002
    assert all(event.timestamp <= TimestampMS(end_ts * 1000) for event in events)
    assert [entry.kwargs['options'] for entry in query.call_args_list] == [{
        'symbol': 'BNBBTC',
        'limit': 1000,
        'startTime': start_ts * 1000,
    }, {
        'symbol': 'BNBBTC',
        'limit': 1000,
        'fromId': 1000,
    }]


@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_binance_query_lending_interests_history(
        function_scope_binance: Binance,
        price_historian: PriceHistorian,
):
    binance_api_key = ApiKey('binance_api_key')
    binance_api_secret = ApiSecret(b'binance_api_secret')
    function_scope_binance.connection_identifier = function_scope_binance.db.add_exchange(
        name='binance',
        connector=LOCATION_BINANCE,
        api_key=binance_api_key,
        api_secret=binance_api_secret,
    )
    binance = function_scope_binance

    def mock_my_lendings(url, params, *args, **kwargs):  # pylint: disable=unused-argument
        if 'simple-earn/flexible/history/rewardsRecord' in url:
            if (request_type := params.get('type')) == 'BONUS':
                return MockResponse(200, """{
                    "rows": [{
                        "asset": "BUSD",
                        "rewards": "0.00006408",
                        "projectId": "USDT001",
                        "type": "BONUS",
                        "time": 7775998000
                    }],
                    "total": 2
                }""")
            elif request_type == 'REALTIME':
                return MockResponse(200, """{
                    "rows": [{
                        "asset": "USDT",
                        "rewards": "0.00687654",
                        "projectId": "USDT001",
                        "type": "REALTIME",
                        "time": 7775999000
                    }],
                    "total": 2
                }""")
            else:
                return MockResponse(200, """{
                    "rows": [{
                        "asset": "USDT",
                        "rewards": "0.00687654",
                        "projectId": "USDT001",
                        "type": "REWARDS",
                        "time": 7776000000
                    }],
                    "total": 1
                }""")
        elif 'simple-earn/locked/history/rewardsRecord' in url:
            return MockResponse(200, """{
                "rows": [{
                    "positionId": "123123",
                    "time": 0,
                    "asset": "BNB",
                    "lockPeriod": "30",
                    "amount": "21312.23223"
                }],
                "total": 1
            }""")
        return MockResponse(200, '[]')

    with (
        patch.object(binance.session, 'request', side_effect=mock_my_lendings),
        binance.db.conn.read_ctx() as cursor,
    ):
        for count, location in [
            (0, LOCATION_BINANCEUS),
            (4, LOCATION_BINANCE),
        ]:
            binance.location = location
            binance.query_lending_interests_history(
                cursor=binance.db.conn.cursor(),
                start_ts=Timestamp(0),
                end_ts=Timestamp(API_TIME_INTERVAL_CONSTRAINT_TS),
            )

            assert cursor.execute(
                'SELECT COUNT(*) FROM history_events WHERE subtype="reward" AND location=?;',
                (location,),
            ).fetchone()[0] == count

    assert len(consume_errors(binance.msg_aggregator)) == 0
    assert len(consume_warnings(binance.msg_aggregator)) == 0


@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_binance_query_lending_interests_history_chunks_30_days(
        function_scope_binance: Binance,
        price_historian: PriceHistorian,  # pylint: disable=unused-argument
):
    """Regression test for https://github.com/rotki/rotki/issues/12416

    The Simple Earn rewards history endpoints (flexible & locked) reject ranges larger than
    30 days with error -6021 "Query time range too large". A range larger than 30 days must be
    split into chunks of at most 30 days, otherwise the very first request fails.
    """
    binance = function_scope_binance
    binance.connection_identifier = binance.db.add_exchange(
        name='binance',
        connector=LOCATION_BINANCE,
        api_key=ApiKey('binance_api_key'),
        api_secret=ApiSecret(b'binance_api_secret'),
    )
    requested_windows: list[tuple[int, int]] = []
    max_window_ms = BINANCE_SIMPLE_EARN_TIME_INTERVAL_CONSTRAINT_TS * 1000

    def mock_my_lendings(url, params, *args, **kwargs):  # pylint: disable=unused-argument
        if 'simple-earn' in url and 'rewardsRecord' in url:
            window = params['endTime'] - params['startTime']
            requested_windows.append((params['startTime'], params['endTime']))
            # mimic Binance: reject anything wider than the 30-day limit
            if window > max_window_ms:
                return MockResponse(
                    400,
                    '{"code": -6021, "msg": "Query time range too large"}',
                )
        return MockResponse(200, '{"rows": [], "total": 0}')

    # query a range spanning ~89 days, which previously was sent as a single request
    with (
        patch.object(binance.session, 'request', side_effect=mock_my_lendings),
        binance.db.conn.read_ctx() as cursor,
    ):
        binance.query_lending_interests_history(
            cursor=cursor,
            start_ts=BINANCE_LAUNCH_TS,
            end_ts=Timestamp(BINANCE_LAUNCH_TS + API_TIME_INTERVAL_CONSTRAINT_TS),
        )

    assert consume_errors(binance.msg_aggregator) == []  # no window was rejected
    assert len(requested_windows) > 1  # the range had to be chunked
    for start_time, end_time in requested_windows:
        assert end_time - start_time <= max_window_ms

    assert len(consume_errors(binance.msg_aggregator)) == 0
    assert len(consume_warnings(binance.msg_aggregator)) == 0


def test_binance_query_convert_trades(function_scope_binance: Binance) -> None:
    """Test that Binance Convert trades are queried and deserialized correctly"""
    def mock_convert_trades(url, params, *args, **kwargs):  # pylint: disable=unused-argument
        if 'convert/tradeFlow' in url:
            return MockResponse(200, BINANCE_CONVERT_TRADES_RESPONSE)
        elif 'myTrades' in url:
            return MockResponse(200, '[]')
        elif 'fiat/payments' in url:
            return MockResponse(200, '{"data": [], "total": 0}')
        return MockResponse(200, '[]')

    with patch.object(function_scope_binance.session, 'request', side_effect=mock_convert_trades):
        assert function_scope_binance._query_online_trade_history(
            start_ts=Timestamp(1674537700),
            end_ts=Timestamp(1674538000),
        ) == [SwapEvent(
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1674537715234',
            ),
            sequence_index=0,
            timestamp=TimestampMS(1674537715234),
            location=LOCATION_BINANCE,
            location_label='binance',
            asset=A_BTC,
            amount=FVal('0.001'),
            event_subtype=HistoryEventSubType.SPEND,
        ), SwapEvent(
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1674537715234',
            ),
            sequence_index=1,
            timestamp=TimestampMS(1674537715234),
            location=LOCATION_BINANCE,
            location_label='binance',
            asset=A_USDT,
            amount=FVal('30.521'),
            event_subtype=HistoryEventSubType.RECEIVE,
        ), SwapEvent(
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1674537815234',
            ),
            sequence_index=0,
            timestamp=TimestampMS(1674537815234),
            location=LOCATION_BINANCE,
            location_label='binance',
            asset=A_ETH,
            amount=FVal('0.1'),
            event_subtype=HistoryEventSubType.SPEND,
        ), SwapEvent(
            group_identifier=create_group_identifier_from_unique_id(
                location=LOCATION_BINANCE,
                unique_id='1674537815234',
            ),
            sequence_index=1,
            timestamp=TimestampMS(1674537815234),
            location=LOCATION_BINANCE,
            location_label='binance',
            asset=A_BNB,
            amount=FVal('0.5'),
            event_subtype=HistoryEventSubType.RECEIVE,
        )]

    assert len(consume_errors(function_scope_binance.msg_aggregator)) == 0
    assert len(consume_warnings(function_scope_binance.msg_aggregator)) == 0


@pytest.mark.parametrize(('error', 'expected_cause'), [
    ('API-key format invalid', FailureCause.AUTH),
    ('Signature for this request is not valid', FailureCause.AUTH),
    ('Timestamp for this request was outside', FailureCause.REMOTE_REJECTED),
])
def test_validate_api_key_known_errors(function_scope_binance: Binance, error, expected_cause):
    with patch.object(
        function_scope_binance,
        'api_query_dict',
        side_effect=RemoteError(error, cause=FailureCause.REMOTE_REJECTED),
    ):
        valid, _, cause = function_scope_binance.validate_api_key()

    assert valid is False
    assert cause == expected_cause


def test_validate_api_key_unreachable_is_network(function_scope_binance: Binance):
    with patch.object(
        function_scope_binance.session,
        'request',
        side_effect=requests.exceptions.ConnectionError,
    ):
        valid, _, cause = function_scope_binance.validate_api_key()

    assert valid is False
    assert cause == FailureCause.NETWORK


def test_query_balances_fails_when_neither_wallet_answers(function_scope_binance: Binance):
    function_scope_binance.first_connection_made = True
    down = RemoteError('down', cause=FailureCause.NETWORK)
    with (
        patch.object(function_scope_binance, 'api_query_dict', side_effect=down),
        patch.object(
            function_scope_binance,
            'api_query_list',
            side_effect=BinancePermissionError('refused'),
        ),
    ):
        balances, _, cause = function_scope_binance.query_balances()

    assert balances is None
    assert cause == FailureCause.NETWORK


def test_query_balances_fails_for_a_key_refused_by_both_wallets(function_scope_binance: Binance):
    function_scope_binance.first_connection_made = True
    refused = BinancePermissionError('refused')
    with (
        patch.object(function_scope_binance, 'api_query_dict', side_effect=refused),
        patch.object(function_scope_binance, 'api_query_list', side_effect=refused),
    ):
        balances, _, cause = function_scope_binance.query_balances()

    assert balances is None
    assert cause == FailureCause.AUTH


@pytest.mark.parametrize('spot_refused', [True, False])
def test_query_balances_works_for_a_key_restricted_from_one_wallet(
        function_scope_binance: Binance,
        spot_refused: bool,
):
    function_scope_binance.first_connection_made = True
    refused = BinancePermissionError('refused')
    with (
        patch.object(
            function_scope_binance,
            'api_query_dict',
            side_effect=refused if spot_refused else None,
            return_value={'balances': []},
        ),
        patch.object(
            function_scope_binance,
            'api_query_list',
            side_effect=None if spot_refused else refused,
            return_value=[],
        ),
    ):
        balances, _, cause = function_scope_binance.query_balances()

    assert balances == {}
    assert cause is None


def test_query_balances_failure_keeps_the_remote_cause(function_scope_binance: Binance):
    function_scope_binance.first_connection_made = True
    with patch.object(function_scope_binance, 'api_query_dict', return_value={}):
        balances, _, cause = function_scope_binance.query_balances()

    assert balances is None
    assert cause == FailureCause.BAD_DATA
