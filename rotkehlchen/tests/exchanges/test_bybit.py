import json
import os
import warnings as test_warnings
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.rest_helpers.history_events import edit_grouped_swap_events
from rotkehlchen.assets.asset import Asset
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_ETH_MATIC, A_USDC, A_USDT
from rotkehlchen.constants.timing import DAY_IN_SECONDS, WEEK_IN_SECONDS
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.exchanges.bybit import (
    BYBIT_LAUNCH_TS,
    BYBIT_MAX_MOVEMENT_WINDOW,
    Bybit,
    bybit_symbol_to_base_quote,
)
from rotkehlchen.exchanges.exchange import HistoryEventQueue
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_state import get_bucket_stops
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_BYBIT,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.constants import A_SOL, A_XRP
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
from rotkehlchen.types import EventMetricKey, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


def bybit_account_mock(
        is_unified: bool,
        calls: dict[str, list[dict[str, Any]]],
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """
    Mock call to the bybit API.
    - if `is_unified` is set to true then the endpoint for the information of the account will
    return as if it was a unified account.
    - calls is a map of a URL to a list of call outputs consumed in the order provided.
    """
    iterators = {key: iter(val) for key, val in calls.items()}

    def _mock_authenticated_query(path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:  # pylint: disable=unused-argument  # noqa: E501
        if path == 'user/query-api':
            return {'note': 'rotki', 'uta': int(is_unified), 'time': 1702310552326}

        if (
            options is not None and 'startTime' in options and
            int(options['startTime']) < (ts_now() - DAY_IN_SECONDS * 365 * 2) * 1000
        ):
            # simulate an error on Bybit if we query a period of time that is older than the
            # maximum allowed in the API
            raise RemoteError(
                f'Invalid startTime provided: {options["startTime"]}',
                cause=FailureCause.NETWORK,
            )

        return next(iterators.get(path, iter([{}])))

    return _mock_authenticated_query


def test_query_balances(bybit_exchange: Bybit):
    balance_response = {'list': [
        {
            'accountIMRate': '',
            'accountLTV': '',
            'accountMMRate': '',
            'accountType': 'UNIFIED',
            'coin': [{
                'accruedInterest': '0',
                'availableToBorrow': '',
                'availableToWithdraw': '0.07681',
                'bonus': '0',
                'borrowAmount': '0',
                'coin': 'USDC',
                'collateralSwitch': True,
                'cumRealisedPnl': '0',
                'equity': '19.07681',
                'locked': '19',
                'marginCollateral': True,
                'spotHedgingQty': '0',
                'totalOrderIM': '0',
                'totalPositionIM': '0',
                'totalPositionMM': '0',
                'unrealisedPnl': '0',
                'usdValue': '19.07584719',
                'walletBalance': '19.07681',
            }, {
                'accruedInterest': '0',
                'availableToBorrow': '',
                'availableToWithdraw': '0.0025',
                'bonus': '0',
                'borrowAmount': '0',
                'coin': 'ETH',
                'collateralSwitch': True,
                'cumRealisedPnl': '0',
                'equity': '0.0025',
                'locked': '0',
                'marginCollateral': True,
                'spotHedgingQty': '0',
                'totalOrderIM': '0',
                'totalPositionIM': '0',
                'totalPositionMM': '0',
                'unrealisedPnl': '0',
                'usdValue': '5.55038468',
                'walletBalance': '0.0025',
            }, {
                'accruedInterest': '0',
                'availableToBorrow': '',
                'availableToWithdraw': '0.119',
                'bonus': '0',
                'borrowAmount': '0',
                'coin': 'SOL',
                'collateralSwitch': True,
                'cumRealisedPnl': '0',
                'equity': '0.119',
                'locked': '0',
                'marginCollateral': True,
                'spotHedgingQty': '0',
                'totalOrderIM': '0',
                'totalPositionIM': '0',
                'totalPositionMM': '0',
                'unrealisedPnl': '0',
                'usdValue': '8.22967611',
                'walletBalance': '0.119',
            }, {'accruedInterest': '0',
                'availableToBorrow': '',
                'availableToWithdraw': '20',
                'bonus': '0',
                'borrowAmount': '0',
                'coin': 'MATIC',
                'collateralSwitch': True,
                'cumRealisedPnl': '0',
                'equity': '20',
                'locked': '0',
                'marginCollateral': True,
                'spotHedgingQty': '0',
                'totalOrderIM': '0',
                'totalPositionIM': '0',
                'totalPositionMM': '0',
                'unrealisedPnl': '0',
                'usdValue': '16.77825124',
                'walletBalance': '20',
                },
            ],
            'totalAvailableBalance': '',
            'totalEquity': '49.63415922',
            'totalInitialMargin': '',
            'totalMaintenanceMargin': '',
            'totalMarginBalance': '',
            'totalPerpUPL': '0',
            'totalWalletBalance': '49.63415922',
        },
    ]}

    funding_balance_response = {
        'balance': [
            {'coin': 'BTC', 'transferBalance': '0', 'walletBalance': '0', 'bonus': ''},
            {'coin': 'MNT', 'transferBalance': '0', 'walletBalance': '0', 'bonus': ''},
            {'coin': 'EUR', 'transferBalance': '0', 'walletBalance': '0', 'bonus': ''},
            {'coin': 'XRP', 'transferBalance': '2', 'walletBalance': '2', 'bonus': ''},
            {'coin': 'ETH', 'transferBalance': '1', 'walletBalance': '1', 'bonus': ''},
            {'coin': 'USDT', 'transferBalance': '0', 'walletBalance': '0', 'bonus': ''},
            {'coin': 'USDC', 'transferBalance': '0.05', 'walletBalance': '0.05', 'bonus': ''},
        ],
    }

    mock_fn = bybit_account_mock(
        is_unified=True,
        calls={
            'account/wallet-balance': [balance_response],
            'asset/transfer/query-account-coins-balance': [funding_balance_response],
        },
    )
    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        assert bybit_exchange.query_balances()[0] == {
            A_SOL: Balance(amount=FVal('0.119'), value=FVal('0.1785')),
            Asset('eip155:1/erc20:0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'): Balance(amount=FVal('20'), value=FVal('30')),  # noqa: E501
            A_ETH: Balance(amount=FVal('1.0025'), value=FVal('1.50375')),  # 1 from funding + 0.0025 from unified account  # noqa: E501
            A_USDC: Balance(amount=FVal('19.12681'), value=FVal('28.690215')),
            A_XRP: Balance(amount=FVal(2), value=FVal(3)),  # only in funding
        }


@pytest.mark.freeze_time('2023-12-15 10:45:45 GMT')
def test_trades(bybit_exchange: Bybit) -> None:
    mock_fn = bybit_account_mock(is_unified=True, calls={
        'asset/deposit/query-record': [{'rows': [], 'nextPageCursor': ''} for _ in range(13)],
        'asset/withdraw/query-record': [{'rows': [], 'nextPageCursor': ''} for _ in range(13)],
        'order/history': [
            json.loads('{"nextPageCursor":"1573377285745286144%3A1702297188428%2C1573376610655280128%3A1702297107951","category":"spot","list":[{"symbol":"SOLUSDC","orderType":"Limit","orderLinkId":"1702297","orderId":"1573377285745286144","cancelType":"UNKNOWN","avgPrice":"69.71","stopOrderType":"","lastPriceOnCreated":"","orderStatus":"Filled","takeProfit":"0","cumExecValue":"8.29549","smpType":"None","triggerDirection":0,"blockTradeId":"","rejectReason":"EC_NoError","isLeverage":"0","price":"69.71","orderIv":"","createdTime":"1702297188428","tpTriggerBy":"","positionIdx":0,"timeInForce":"GTC","leavesValue":"0.00000","updatedTime":"1702297236826","side":"Buy","smpGroup":0,"triggerPrice":"0.00","cumExecFee":"0","slTriggerBy":"","leavesQty":"0.000","closeOnTrigger":false,"placeType":"","cumExecQty":"0.119","reduceOnly":false,"qty":"0.119","stopLoss":"0","smpOrderId":"","triggerBy":""},{"symbol":"SOLUSDC","orderType":"Limit","orderLinkId":"1702297166844","orderId":"1573377106254240768","cancelType":"CancelByUser","avgPrice":"","stopOrderType":"","lastPriceOnCreated":"","orderStatus":"Cancelled","takeProfit":"0","cumExecValue":"0.00000","smpType":"None","triggerDirection":0,"blockTradeId":"","rejectReason":"EC_PerCancelRequest","isLeverage":"0","price":"69.76","orderIv":"","createdTime":"1702297167031","tpTriggerBy":"","positionIdx":0,"timeInForce":"GTC","leavesValue":"0","updatedTime":"1702297176364","side":"Buy","smpGroup":0,"triggerPrice":"0.00","cumExecFee":"0","slTriggerBy":"","leavesQty":"0","closeOnTrigger":false,"placeType":"","cumExecQty":"0.000","reduceOnly":false,"qty":"0.120","stopLoss":"0","smpOrderId":"","triggerBy":""},{"symbol":"MATICUSDC","orderType":"Limit","orderLinkId":"1702297","orderId":"1573376610655280128","cancelType":"UNKNOWN","avgPrice":"0.8736","stopOrderType":"","lastPriceOnCreated":"","orderStatus":"Filled","takeProfit":"0","cumExecValue":"17.472000","smpType":"None","triggerDirection":0,"blockTradeId":"","rejectReason":"EC_NoError","isLeverage":"0","price":"0.8741","orderIv":"","createdTime":"1702297107951","tpTriggerBy":"","positionIdx":0,"timeInForce":"GTC","leavesValue":"0.010000","updatedTime":"1702297107954","side":"Buy","smpGroup":0,"triggerPrice":"0.0000","cumExecFee":"0","slTriggerBy":"","leavesQty":"0.00","closeOnTrigger":false,"placeType":"","cumExecQty":"20.00","reduceOnly":false,"qty":"20.00","stopLoss":"0","smpOrderId":"","triggerBy":""}]}'),
            json.loads('{"nextPageCursor":"","category":"spot","list":[]}'),
            json.loads('{"nextPageCursor":"1564184955935005696%3A1701201377324%2C1564184955935005696%3A1701201377324","category":"spot","list":[{"symbol":"ETHUSDC","orderType":"Limit","orderLinkId":"17012013","orderId":"1564184955935005696","cancelType":"UNKNOWN","avgPrice":"2062.28","stopOrderType":"","lastPriceOnCreated":"","orderStatus":"Filled","takeProfit":"0","cumExecValue":"5.1557000","smpType":"None","triggerDirection":0,"blockTradeId":"","rejectReason":"EC_NoError","isLeverage":"0","price":"2062.93","orderIv":"","createdTime":"1701201377324","tpTriggerBy":"","positionIdx":0,"timeInForce":"GTC","leavesValue":"0.0016250","updatedTime":"1701201377325","side":"Buy","smpGroup":0,"triggerPrice":"0.00","cumExecFee":"0","slTriggerBy":"","leavesQty":"0.00000","closeOnTrigger":false,"placeType":"","cumExecQty":"0.00250","reduceOnly":false,"qty":"0.00250","stopLoss":"0","smpOrderId":"","triggerBy":""}]}'),
        ] + [json.loads('{"nextPageCursor":"","category":"spot","list":[]}')] * 52,
    })

    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        events, _ = bybit_exchange.query_online_history_events(
            start_ts=Timestamp(ts_now() - DAY_IN_SECONDS * 365),
            end_ts=ts_now(),
        )

    assert events == [SwapEvent(
        group_identifier='6870b958a71561119578ac1c98d346fdcbe1ec89e0408fc9a1d825df17fc8f3a',
        timestamp=TimestampMS(1702297236826),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal('8.29549'),
        location_label='bybit',
    ), SwapEvent(
        group_identifier='6870b958a71561119578ac1c98d346fdcbe1ec89e0408fc9a1d825df17fc8f3a',
        timestamp=TimestampMS(1702297236826),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_SOL,
        amount=FVal('0.119'),
        location_label='bybit',
    ), SwapEvent(
        group_identifier='e17bb4a812dcbfd54c097cda3990f99fe38fb8d829843636051dc9be8dd9c12d',
        timestamp=TimestampMS(1702297107954),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal('17.472000'),
        location_label='bybit',
    ), SwapEvent(
        group_identifier='e17bb4a812dcbfd54c097cda3990f99fe38fb8d829843636051dc9be8dd9c12d',
        timestamp=TimestampMS(1702297107954),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH_MATIC,
        amount=FVal('20.00'),
        location_label='bybit',
    ), SwapEvent(
        group_identifier='294efd1df37cfe316f763f198ec6c471412d806497d2d2d5c90a2b53402db3ac',
        timestamp=TimestampMS(1701201377325),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal('5.1557000'),
        location_label='bybit',
    ), SwapEvent(
        group_identifier='294efd1df37cfe316f763f198ec6c471412d806497d2d2d5c90a2b53402db3ac',
        timestamp=TimestampMS(1701201377325),
        location=LOCATION_BYBIT,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal('0.00250'),
        location_label='bybit',
    )]


@pytest.mark.parametrize(('unit', 'qty'), [('quoteCoin', '100'), ('baseCoin', '0.002')])
def test_spot_market_buy(bybit_exchange: Bybit, unit: str, qty: str) -> None:
    """The same execution must produce identical events in either order unit."""
    with patch.object(bybit_exchange, '_api_query', return_value={'list': [{
        'symbol': 'BTCUSDT', 'orderType': 'Market', 'side': 'Buy', 'orderStatus': 'Filled',
        'orderId': '123', 'updatedTime': str((now := ts_now()) * 1000),
        'marketUnit': unit, 'qty': qty, 'avgPrice': '50000',
        'cumExecQty': '0.002', 'cumExecValue': '100',
        'cumFeeDetail': {'BTC': '0.000002'}, 'cumExecFee': '0.000001',
    }]}):
        events = bybit_exchange._query_trades(Timestamp(now - 3600), now)

    assert [(event.event_subtype, event.asset, event.amount) for event in events] == [
        (HistoryEventSubType.SPEND, A_USDT, FVal(100)),
        (HistoryEventSubType.RECEIVE, A_BTC, FVal('0.002')),
        (HistoryEventSubType.FEE, A_BTC, FVal('0.000002')),
    ]


def test_spot_partial_sell(bybit_exchange: Bybit) -> None:
    """Only final fills count. Preserve exact totals and separate fees by currency."""
    order = {
        'symbol': 'ETHUSDT', 'side': 'Sell', 'orderType': 'Limit', 'price': '2000',
        'orderId': '123', 'updatedTime': str((now := ts_now()) * 1000),
        'qty': '2', 'cumExecQty': '0.5', 'cumExecValue': '1000.012345',
        'orderStatus': 'PartiallyFilledCanceled', 'cumFeeDetail': {'USDT': '0.5', 'ETH': '0.0001'},
    }
    with patch.object(bybit_exchange, '_api_query', return_value={'list': [
        dict(order, orderStatus='PartiallyFilled'),
        dict(order, orderStatus='Filled', cumExecQty='0'),
        dict(order, orderStatus='Filled', cumExecValue=''),
        dict(order, orderStatus='Filled', cumExecValue='0'),
        dict(order, orderStatus='Filled', cumExecQty='NaN'),
        dict(order, orderStatus='Filled', cumExecValue=None),
        order,
    ]}):
        events = bybit_exchange._query_trades(Timestamp(now - 3600), now)

    assert [(event.event_subtype, event.asset, event.amount) for event in events] == [
        (HistoryEventSubType.SPEND, A_ETH, FVal('0.5')),
        (HistoryEventSubType.RECEIVE, A_USDT, FVal('1000.012345')),
        (HistoryEventSubType.FEE, A_ETH, FVal('0.0001')),
        (HistoryEventSubType.FEE, A_USDT, FVal('0.5')),
    ]


def _spot_order(timestamp: int, **kwargs: Any) -> dict[str, Any]:
    return {
        'symbol': 'BTCUSDT', 'side': 'Buy', 'orderStatus': 'Filled', 'orderType': 'Market',
        'orderId': '123', 'updatedTime': str(timestamp), 'qty': '100', 'avgPrice': '50000',
        'marketUnit': 'quoteCoin', 'cumExecQty': '0.002', 'cumExecValue': '100', **kwargs,
    }


def _repull_spot_order(bybit_exchange: Bybit, *orders: dict[str, Any]) -> list[HistoryBaseEntry]:
    with patch.object(bybit_exchange, '_api_query', side_effect=bybit_account_mock(
        is_unified=True,
        calls={
            'asset/deposit/query-record': [{'rows': []}],
            'asset/withdraw/query-record': [{'rows': []}],
            'order/history': [{'list': list(orders)}],
        },
    )):
        bybit_exchange.requery_online_history_events_into_queue(
            start_ts=(start_ts := Timestamp((now := ts_now()) - 3600)),
            end_ts=now,
            event_queue=HistoryEventQueue(bybit_exchange.db, 'bybit_history_events', start_ts),
        )

    with bybit_exchange.db.conn.read_ctx() as cursor:
        return bybit_exchange.history_events_db.get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
        )


def test_consecutive_spot_syncs(bybit_exchange: Bybit) -> None:
    """A fill halfway through the live second must be picked up by the next sync."""
    windows = []
    fill = (now := ts_now()) * 1000 + 500
    location = connection_range_name(bybit_exchange.connection_identifier, 'history_events')

    def mock_fn(path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == 'user/query-api':
            return {'uta': 1}
        if path != 'order/history':
            return {'rows': []}

        assert options is not None
        start, end = int(options['startTime']), int(options['endTime'])
        windows.append((start, end))
        return {'list': [_spot_order(fill)] if start <= fill <= end else []}

    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        for second in (now, now + 2):
            with patch('rotkehlchen.exchanges.exchange.ts_now', return_value=second):
                bybit_exchange.query_history_events()

            with bybit_exchange.db.conn.read_ctx() as cursor:
                assert bybit_exchange.db.get_used_query_range(cursor, location) == (0, second - 1)
                assert cursor.execute('SELECT timestamp FROM history_events').fetchall() == (
                    [] if second == now else [(fill,), (fill,)]
                )

    assert windows[-1] == (now * 1000, now * 1000 + 1999)
    assert all(0 <= end - start < WEEK_IN_SECONDS * 1000 for start, end in windows)
    assert all(left[1] + 1 == right[0] for left, right in pairwise(windows))


@pytest.mark.parametrize(('side', 'fees', 'asset'), [
    ('Buy', {'cumFeeDetail': {'USDT': '-0.01'}}, A_USDT),
    ('Buy', {'cumExecFee': '-0.01'}, A_USDT),
    ('Sell', {'cumExecFee': '-0.01'}, A_BTC),
    ('Sell', {'cumExecFee': '-0.01', 'feeCurrency': 'USDC'}, A_USDC),
])
def test_spot_rebate(bybit_exchange: Bybit, side: str, fees: dict[str, Any], asset: Asset) -> None:
    spend, receive, rebate = _repull_spot_order(
        bybit_exchange, _spot_order(ts_now() * 1000, side=side, **fees),
    )
    assert spend.group_identifier == receive.group_identifier == rebate.group_identifier
    assert (rebate.event_type, rebate.event_subtype, rebate.asset, rebate.amount) == (
        HistoryEventType.RECEIVE, HistoryEventSubType.CASHBACK, asset, FVal('0.01'),
    )


def test_spot_rebate_balance(bybit_exchange: Bybit) -> None:
    """A maker rebate credits the spent coin without stopping balance processing."""
    with bybit_exchange.db.user_write() as cursor:
        bybit_exchange.history_events_db.add_history_event(cursor, AssetMovement(
            location=LOCATION_BYBIT,
            location_label=bybit_exchange.name,
            timestamp=TimestampMS((timestamp := ts_now() * 1000) - 1000),
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal(100),
            unique_id='deposit',
        ))

    _repull_spot_order(bybit_exchange, _spot_order(timestamp, cumFeeDetail={'USDT': '-0.01'}))
    process_historical_balances(bybit_exchange.db, bybit_exchange.msg_aggregator)
    with bybit_exchange.db.conn.read_ctx() as cursor:
        assert get_bucket_stops(cursor) == {}
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE metric_key=? AND asset=? '
            'ORDER BY timestamp DESC, sequence_index DESC LIMIT 1',
            (EventMetricKey.BALANCE.serialize(), A_USDT.identifier),
        ).fetchone() == ('0.01',)


def test_repull_spot_fee_breakdown(bybit_exchange: Bybit) -> None:
    """Only a complete breakdown can replace the existing fees, including a change to zero."""
    order = _spot_order(ts_now() * 1000, cumFeeDetail={'BTC': '0.000002', 'USDT': '0.02'})
    initial = _repull_spot_order(bybit_exchange, order)
    assert [(event.asset, event.amount) for event in initial[2:]] == [
        (A_BTC, FVal('0.000002')), (A_USDT, FVal('0.02')),
    ]
    for details in ({'BTC': 'bad', 'USDT': '0.02'}, {'BTC': 'NaN'}, None):
        assert _repull_spot_order(bybit_exchange, dict(order, cumFeeDetail=details)) == initial

    # Even when the rebate coin sorts first, the swap fee must follow the trade legs.
    mixed = _repull_spot_order(
        bybit_exchange, dict(order, cumFeeDetail={'BTC': '-0.000002', 'USDT': '0.02'}),
    )
    assert [(event.event_subtype, event.asset, event.amount) for event in mixed[2:]] == [
        (HistoryEventSubType.FEE, A_USDT, FVal('0.02')),
        (HistoryEventSubType.CASHBACK, A_BTC, FVal('0.000002')),
    ]
    spend, receive, fee = _repull_spot_order(
        bybit_exchange, dict(order, cumFeeDetail={'USDT': '0.02'}),
    )
    assert [spend, receive] == initial[:2]
    assert (fee.asset, fee.amount) == (A_USDT, FVal('0.02'))
    assert _repull_spot_order(
        bybit_exchange, dict(order, cumFeeDetail={'USDT': '0'}),
    ) == initial[:2]


@pytest.mark.parametrize('add_fee', [True, False])
def test_repull_spot_rebate_rule(bybit_exchange: Bybit, add_fee: bool) -> None:
    """A fee before the same rebate must not take over its taxable override or delete it."""
    db = bybit_exchange.db
    order = _spot_order((timestamp := ts_now()) * 1000)
    before, after = {'USDT': '-1'}, {'BTC': '0.000002', 'USDT': '-1'}
    if not add_fee:
        before, after = after, before

    rebate = _repull_spot_order(bybit_exchange, dict(order, cumFeeDetail=before))[-1]
    assert rebate.identifier is not None
    add_accounting_rule(db, rebate.event_type, rebate.event_subtype, taxable=False)
    add_accounting_rule(
        db, rebate.event_type, rebate.event_subtype, taxable=True, event_ids=[rebate.identifier],
    )

    def realized_pnl() -> str:
        run_cost_basis(db, price_map={(A_BTC, timestamp): 50000, (A_USDT, timestamp): 1})
        return query_pnl_report_summary(db, HistoryEventFilterQuery.make())['totals']['total_pnl']

    assert realized_pnl() == '1'
    events = _repull_spot_order(bybit_exchange, dict(order, cumFeeDetail=after))
    assert realized_pnl() == '1'
    assert len(events) == 2 + len(after)
    assert events[-1].identifier == rebate.identifier
    assert events[-1].event_subtype == HistoryEventSubType.CASHBACK
    assert events[-1].sequence_index == len(events) - 1


def test_repeated_spot_fee_breakdown(bybit_exchange: Bybit) -> None:
    """A shorter final breakdown must not leave the same rebate at both positions."""
    order = _spot_order(ts_now() * 1000, cumFeeDetail={'BTC': '0.000002', 'USDT': '-1'})
    *_, rebate = _repull_spot_order(bybit_exchange, order)
    events = _repull_spot_order(bybit_exchange, order, dict(order, cumFeeDetail={'USDT': '-1'}))
    assert len(events) == 3
    assert (events[2].identifier, events[2].sequence_index) == (rebate.identifier, 2)


def test_repull_spot_fee_positions(bybit_exchange: Bybit) -> None:
    """Keep both fee identifiers when a third fee sorts ahead of them and amounts change."""
    order = _spot_order(ts_now() * 1000, cumFeeDetail={'USDC': '1', 'USDT': '2'})
    *_, usdc, usdt = _repull_spot_order(bybit_exchange, order)
    changed = dict(order, cumFeeDetail={'BTC': '0.000002', 'USDC': '2', 'USDT': '3'})
    expanded = _repull_spot_order(bybit_exchange, changed)
    assert [(e.identifier, e.sequence_index, e.asset, e.amount) for e in expanded[3:]] == [
        (usdc.identifier, 3, A_USDC, FVal(2)),
        (usdt.identifier, 4, A_USDT, FVal(3)),
    ]
    assert _repull_spot_order(bybit_exchange, changed) == expanded
    assert _repull_spot_order(bybit_exchange, order)[2:] == [usdc, usdt]


def test_repull_spot_removed_fee(bybit_exchange: Bybit) -> None:
    """The grouped editor marks the remaining legs as customized after deleting a fee."""
    events = _repull_spot_order(bybit_exchange, order := _spot_order(
        ts_now() * 1000, cumExecFee='0.000002',
    ))
    assert len(events) == 3
    with bybit_exchange.db.user_write() as cursor:
        edit_grouped_swap_events(
            events_db=bybit_exchange.history_events_db,
            write_cursor=cursor,
            events=events[:2],
            identifiers=[event.identifier for event in events if event.identifier is not None],
            group_identifier=events[0].group_identifier,
        )
    assert _repull_spot_order(bybit_exchange, order) == events[:2]


@pytest.mark.parametrize('customized', [False, True])
def test_repull_spot_trades(bybit_exchange: Bybit, customized: bool) -> None:
    """Re-pulling repairs old amounts in place and preserves manual edits and order IDs."""
    group_id = create_group_identifier_from_unique_id(location=LOCATION_BYBIT, unique_id='123')
    with bybit_exchange.db.user_write() as cursor:
        spend_id = bybit_exchange.history_events_db.add_history_event(
            write_cursor=cursor,
            event=SwapEvent(
                group_identifier=group_id,
                timestamp=(timestamp := TimestampMS(ts_now() * 1000)),
                location=LOCATION_BYBIT,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_USDT,
                amount=FVal(5000000),
                location_label=bybit_exchange.name,
            ),
        )
        receive_id = bybit_exchange.history_events_db.add_history_event(
            write_cursor=cursor,
            event=SwapEvent(
                group_identifier=group_id,
                timestamp=timestamp,
                location=LOCATION_BYBIT,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                amount=FVal('0.00199' if customized else '100'),
                location_label=bybit_exchange.name,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
            if customized else None,
        )

    for _ in range(2):
        spend, receive, fee = _repull_spot_order(
            bybit_exchange, _spot_order(timestamp, cumExecFee='0.000002'),
        )
        assert all(event.group_identifier == group_id for event in (spend, receive, fee))
        assert (spend.identifier, spend.asset, spend.amount) == (spend_id, A_USDT, FVal(100))
        assert (receive.identifier, receive.asset, receive.amount) == (
            receive_id, A_BTC, FVal('0.00199' if customized else '0.002'),
        )
        assert (fee.asset, fee.amount) == (A_BTC, FVal('0.000002'))


@pytest.mark.freeze_time('2023-12-01 00:00:00 GMT')
def test_deposit_withdrawals(bybit_exchange: Bybit) -> None:
    """Test that withdrawals and deposits get correctly processed.
    The queried window is [1701200010, 1701300880] (~1 day in Nov 2023). The withdrawal entry
    has updateTime=1702628676 (Dec 2023) which falls outside this window, so the API returns
    no withdrawals for the queried period.
    """
    mock_fn = bybit_account_mock(is_unified=True, calls={
        'asset/deposit/query-record': [
            json.loads('{"rows":[{"coin":"USDC","chain":"OP.E","amount":"79.993947","txID":"0xe9bce05f14cb35eeb762ed5ce109ab4676ed1459480f6196c82060c4e0c63b27","status":3,"toAddress":"0x6f8a9d0210ea4ac4808d8fa15368fc330f12dd0c","tag":"","depositFee":"","successAt":"1701200911000","confirmations":"34","txIndex":"4","blockHash":"0xa44d2adc02e19cb38486f3ea86857fb54011d70f404ea4671ee3c0a64ca256d8","batchReleaseLimit":"100000","depositType":"0"},{"coin":"USDC","chain":"OP.E","amount":"20","txID":"0xc2433faf5938e4be896127a15815952e99b41412b8aa0fbe239ce24c8bc435ab","status":3,"toAddress":"0x6f8a9d0210ea4ac4808d8fa15368fc330f12dd0c","tag":"","depositFee":"","successAt":"1701200780000","confirmations":"34","txIndex":"6","blockHash":"0x0d3fee0a9110924848d4be9e25a96582c8276c02ba30c38f90f0c70012d60fbd","batchReleaseLimit":"100000","depositType":"0"}],"nextPageCursor":"eyJtaW5JRCI6MzQ4Nzg4MzUsIm1heElEIjozNDg3OTAzM30="}'),
        ],
        'asset/withdraw/query-record': [
            # withdrawal updateTime (1702628676) is outside the queried window, so API returns empty  # noqa: E501
            json.loads('{"rows":[],"nextPageCursor":""}'),
        ],
        'order/history': [json.loads('{"nextPageCursor":"","category":"spot","list":[]}')],
    })
    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        movements, _ = bybit_exchange.query_online_history_events(
            start_ts=Timestamp(1701200010),
            end_ts=Timestamp(1701300880),
        )

    assert movements == [
        AssetMovement(
            timestamp=TimestampMS(1701200911000),
            location=LOCATION_BYBIT,
            location_label=bybit_exchange.name,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDC,
            amount=FVal('79.993947'),
            unique_id='0xe9bce05f14cb35eeb762ed5ce109ab4676ed1459480f6196c82060c4e0c63b27',
            extra_data={'transaction_id': '0xe9bce05f14cb35eeb762ed5ce109ab4676ed1459480f6196c82060c4e0c63b27'},  # noqa: E501
        ), AssetMovement(
            timestamp=TimestampMS(1701200780000),
            location=LOCATION_BYBIT,
            location_label=bybit_exchange.name,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDC,
            amount=FVal('20'),
            unique_id='0xc2433faf5938e4be896127a15815952e99b41412b8aa0fbe239ce24c8bc435ab',
            extra_data={'transaction_id': '0xc2433faf5938e4be896127a15815952e99b41412b8aa0fbe239ce24c8bc435ab'},  # noqa: E501
        ),
    ]  # no withdrawal: its updateTime (1702628676) falls outside the queried window


@pytest.mark.asset_test
@pytest.mark.skipif(
    'CI' in os.environ,
    reason='Cannot connect to server due to cloudflare blocking the github server',
)
def test_assets_are_known(bybit_exchange: Bybit):
    tickers = bybit_exchange._api_query(
        path='market/tickers',
        options={'category': 'spot'},
    )

    for ticker in tickers['list']:
        try:
            bybit_symbol_to_base_quote(ticker['symbol'])
        except UnknownAsset as e:
            test_warnings.warn(UserWarning(
                f'Found unknown asset {e.identifier} in Bybit. '
                f'Support for it has to be added',
            ))


@pytest.mark.freeze_time('2023-12-15 10:45:45 GMT')
def test_query_trades_range(bybit_exchange: Bybit) -> None:
    """Ensure that the correct ranges are requested when querying for trades in bybit.
    First we query the oldest timestamp possible and we then query towards closer timestamps.
    The query window is always 7 days.
    """
    range_calls = []

    def mock_fn(path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == 'user/query-api':
            return {'uta': 1}

        assert options is not None
        range_calls.append((int(options['startTime']), int(options['endTime'])))
        if (
            options is not None and 'startTime' in options and
            int(options['startTime']) < (ts_now() - DAY_IN_SECONDS * 365 * 2) * 1000
        ):
            # simulate an error on Bybit if we query a period of time that is older than the
            # maximum allowed in the API
            raise RemoteError(
                f'Invalid startTime provided: {options["startTime"]}',
                cause=FailureCause.NETWORK,
            )

        return json.loads('{"nextPageCursor":"","category":"spot","list":[]}')

    with (
        patch.object(bybit_exchange, '_api_query', side_effect=mock_fn),
        patch.object(bybit_exchange, '_query_deposits_withdrawals'),
    ):
        bybit_exchange.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=(end_ts := Timestamp((now := ts_now()) - DAY_IN_SECONDS * 365)),
        )  # remoteError is raised if we don't properly query the logic

    # oldest timestamp that can be queried (2 years) + 5 minutes of margin
    oldest_plus_delta = (now - DAY_IN_SECONDS * 365 * 2 + 60 * 5) * 1000
    assert range_calls[0] == (oldest_plus_delta, oldest_plus_delta + WEEK_IN_SECONDS * 1000 - 1)
    assert range_calls[1][1] - range_calls[1][0] == WEEK_IN_SECONDS * 1000 - 1
    assert range_calls[-1][1] == end_ts * 1000 + 999

    # A re-pull shorter than a week must not refresh trades after the requested end.
    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        bybit_exchange._query_trades(end_ts, end_ts)
    assert range_calls[-1] == (end_ts * 1000, end_ts * 1000 + 999)


def test_history_does_not_record_coverage_without_account_mode(bybit_exchange: Bybit) -> None:
    with (
        patch.object(bybit_exchange, '_api_query', return_value={}) as query_api,
        pytest.raises(RemoteError, match='missing or invalid account mode'),
    ):
        bybit_exchange.query_history_events()

    query_api.assert_called_once_with(path='user/query-api')
    with bybit_exchange.db.conn.read_ctx() as cursor:
        assert bybit_exchange.db.get_used_query_range(
            cursor, connection_range_name(bybit_exchange.connection_identifier, 'history_events'),
        ) is None


def test_query_deposit_withdrawal_range(bybit_exchange: Bybit) -> None:
    """Ensure deposits/withdrawals are queried in 30-day windows from
    max(start_ts, BYBIT_LAUNCH_TS) to end_ts, and that start_ts values before
    the launch date use the launch date as floor.
    """
    deposit_calls: list[tuple[int, int]] = []
    withdraw_calls: list[tuple[int, int]] = []

    def mock_fn(path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == 'user/query-api':
            return {'uta': 1}

        assert options is not None
        if path == 'asset/deposit/query-record':
            deposit_calls.append((options['startTime'] // 1000, options['endTime'] // 1000))
            return {'rows': [], 'nextPageCursor': ''}
        if path == 'asset/withdraw/query-record':
            withdraw_calls.append((options['startTime'] // 1000, options['endTime'] // 1000))
            return {'rows': [], 'nextPageCursor': ''}
        return {'nextPageCursor': '', 'category': 'spot', 'list': []}

    # Query a range spanning 2.5 windows (75 days) starting after the Bybit launch
    start_ts = Timestamp(BYBIT_LAUNCH_TS + DAY_IN_SECONDS * 5)
    end_ts = Timestamp(start_ts + DAY_IN_SECONDS * 75)
    expected_windows = [
        (start_ts, start_ts + BYBIT_MAX_MOVEMENT_WINDOW - 1),
        (start_ts + BYBIT_MAX_MOVEMENT_WINDOW, start_ts + BYBIT_MAX_MOVEMENT_WINDOW * 2 - 1),
        (start_ts + BYBIT_MAX_MOVEMENT_WINDOW * 2, end_ts),
    ]

    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        bybit_exchange.query_online_history_events(start_ts=start_ts, end_ts=end_ts)

    assert deposit_calls == expected_windows
    assert withdraw_calls == expected_windows

    # When start_ts is before the Bybit launch, the launch date should be used as the floor
    deposit_calls.clear()
    withdraw_calls.clear()
    end_ts_2 = Timestamp(BYBIT_LAUNCH_TS + DAY_IN_SECONDS * 10)

    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        bybit_exchange.query_online_history_events(start_ts=Timestamp(0), end_ts=end_ts_2)

    assert deposit_calls[0][0] == BYBIT_LAUNCH_TS
    assert deposit_calls[-1][1] == end_ts_2
    assert withdraw_calls[0][0] == BYBIT_LAUNCH_TS
    assert withdraw_calls[-1][1] == end_ts_2


def test_paginated_query_stops_without_cursor_on_full_page(bybit_exchange: Bybit) -> None:
    """When nextPageCursor is empty we should stop even if page has `limit` entries."""
    call_count = 0

    def mock_fn(path: str, options: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            raise AssertionError('pagination should stop after first full page without cursor')

        assert path == 'order/history'
        assert options['limit'] == 50
        return {
            'nextPageCursor': '',
            'category': 'spot',
            'list': [{'orderId': str(i)} for i in range(50)],
        }

    with patch.object(bybit_exchange, '_api_query', side_effect=mock_fn):
        result = bybit_exchange._paginated_api_query(
            endpoint='order/history',
            options={'limit': 50},
        )

    assert len(result) == 50
    assert call_count == 1


def test_query_balances_failures_report_the_cause(bybit_exchange: Bybit):
    bybit_exchange.first_connection_made = True
    with patch.object(
        bybit_exchange,
        '_api_query',
        side_effect=RemoteError('refused', cause=FailureCause.REMOTE_REJECTED),
    ):
        balances, _, cause = bybit_exchange.query_balances()

    assert balances is None
    assert cause == FailureCause.REMOTE_REJECTED

    with patch.object(
        bybit_exchange,
        '_api_query',
        return_value={'list': [{'coin': [{'coin': 'BTC', 'walletBalance': 'nope'}]}]},
    ):
        balances, _, cause = bybit_exchange.query_balances()

    assert balances is None
    assert cause == FailureCause.BAD_DATA
