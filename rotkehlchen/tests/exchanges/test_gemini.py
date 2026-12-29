import json
import os
import warnings as test_warnings
from base64 import b64decode
from collections import defaultdict
from http import HTTPStatus
from unittest.mock import call, patch

import pytest

from rotkehlchen.api.websockets.typedefs import UserMessageKey, UserMessageRecord, WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_ETH, A_GUSD, A_LINK, A_USD, A_USDC
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset, UnprocessableTradePair
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.exchanges.gemini import gemini_symbol_to_base_quote
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_GEMINI,
)
from rotkehlchen.tests.fixtures.exchanges.gemini import (
    SANDBOX_GEMINI_WP_API_KEY,
    SANDBOX_GEMINI_WP_API_SECRET,
)
from rotkehlchen.tests.utils.constants import A_LTC, A_PAXG, A_ZEC
from rotkehlchen.tests.utils.cost_basis_report import run_cost_basis
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now


@pytest.mark.parametrize('db_settings', [{'query_retry_limit': 3}])
def test_rate_limit_does_not_sleep_after_last_attempt(sandbox_gemini) -> None:
    response = MockResponse(HTTPStatus.TOO_MANY_REQUESTS, '')
    with (
        patch.object(sandbox_gemini.session, 'request', return_value=response) as request_mock,
        patch('rotkehlchen.exchanges.gemini.cancellable_sleep') as sleep_mock,
    ):
        result = sandbox_gemini._query_continuously(method='get', endpoint='symbols')

    assert result is response
    assert request_mock.call_count == 3
    assert sleep_mock.call_args_list == [call(1), call(1.5)]


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
def test_gemini_validate_key(sandbox_gemini):
    """Test that validate api key works for a correct api key

    Uses the Gemini sandbox
    """
    result, msg, _ = sandbox_gemini.validate_api_key()
    assert result is True
    assert msg == ''


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
@pytest.mark.parametrize('gemini_sandbox_api_secret', [b'16NFMLWrVWf1TrHQtVExRFmBovnq'])
def test_gemini_wrong_secret(sandbox_gemini):
    """Test that giving wrong api secret is detected

    Uses the Gemini sandbox
    """
    result, _, check_cause = sandbox_gemini.validate_api_key()
    assert not result
    assert check_cause == FailureCause.AUTH
    balances, msg, balances_cause = sandbox_gemini.query_balances()
    assert balances is None
    assert balances_cause == FailureCause.AUTH
    assert 'Invalid API Key or API secret' in msg


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
@pytest.mark.parametrize('gemini_sandbox_api_key', ['fddad'])
def test_gemini_wrong_key(sandbox_gemini):
    """Test that giving wrong api key is detected

    Uses the Gemini sandbox
    """
    result, _, _ = sandbox_gemini.validate_api_key()
    assert not result
    balances, msg, _ = sandbox_gemini.query_balances()
    assert balances is None
    assert 'Invalid API Key or API secret' in msg


@pytest.mark.asset_test
@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
@pytest.mark.parametrize('gemini_test_base_uri', ['https://api.gemini.com'])
def test_gemini_all_symbols_are_known(sandbox_gemini):
    """Test that the gemini trade pairs are all supported by rotki

    Use the real gemini API
    """
    symbols = sandbox_gemini._public_api_query('symbols')
    for symbol in symbols:
        try:
            base, quote = gemini_symbol_to_base_quote(symbol)
            assert base is not None
            assert quote is not None

        except UnprocessableTradePair as e:
            if symbol[-4:] != 'perp':
                test_warnings.warn(UserWarning(
                    f'UnprocessableTradePair in Gemini. {e}',
                ))
        except UnknownAsset as e:
            test_warnings.warn(UserWarning(
                f'Unknown Gemini asset detected. {e} Symbol: {symbol}',
            ))


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
@pytest.mark.parametrize('gemini_sandbox_api_key', [SANDBOX_GEMINI_WP_API_KEY])
@pytest.mark.parametrize('gemini_sandbox_api_secret', [SANDBOX_GEMINI_WP_API_SECRET])
def test_gemini_wrong_key_permissions(sandbox_gemini):
    """Test that using a gemini key that does not have the auditor permission is detected"""
    result, _, _ = sandbox_gemini.validate_api_key()
    assert not result


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_gemini_query_balances(sandbox_gemini):
    """Test that querying the balances endpoint works correctly

    Uses the Gemini sandbox
    """
    balances, msg, _ = sandbox_gemini.query_balances()
    assert msg == ''
    assert len(balances) == 6

    assert balances[A_USD].amount == FVal('723384.71365986583339')
    assert balances[A_USD].usd_value == balances[A_USD].amount
    assert balances[A_ETH].amount == FVal('59985.07921584')
    assert balances[A_ETH].usd_value > ZERO
    assert balances[A_LTC].amount == FVal('60000')
    assert balances[A_LTC].usd_value > ZERO
    assert balances[A_BTC].amount == FVal('2888.7177526197')
    assert balances[A_BTC].usd_value > ZERO
    assert balances[A_ZEC].amount == FVal('60000')
    assert balances[A_ZEC].usd_value > ZERO
    assert balances[A_BCH].amount == FVal('60000')
    assert balances[A_BCH].usd_value > ZERO


def test_gemini_query_trades(sandbox_gemini) -> None:
    """Preserve the execution time on all three trade legs, even across trading pairs."""
    with (
        patch.object(sandbox_gemini, '_query_asset_movements', return_value=[]),
        patch.object(sandbox_gemini, '_public_api_query', return_value=['btcusd', 'ethusd']),
        patch.object(sandbox_gemini, '_private_api_query', side_effect=[[{
            'tid': 560627330, 'timestamp': 1584720549, 'timestampms': 1584720549210,
            'type': 'Buy', 'amount': '0.5', 'price': '6622.63',
            'fee_currency': 'USD', 'fee_amount': '33.11315',
        }], [{
            'tid': 560628883, 'timestamp': 1584721109, 'timestampms': 1584721109942,
            'type': 'Sell', 'amount': '1', 'price': '20.00',
            'fee_currency': 'USD', 'fee_amount': '0.20',
        }]]),
    ):
        events, _ = sandbox_gemini.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=Timestamp(1584881354),
        )

    assert events == [SwapEvent(
        timestamp=TimestampMS(1584720549210),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USD,
        amount=FVal('3311.315'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560627330',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1584720549210),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.5'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560627330',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1584720549210),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('33.11315'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560627330',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1584721109942),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('1'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560628883',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1584721109942),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USD,
        amount=FVal('20.00'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560628883',
        ),
    ), SwapEvent(
        timestamp=TimestampMS(1584721109942),
        location=LOCATION_GEMINI,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('0.20'),
        location_label='gemini',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='560628883',
        ),
    )]


def test_gemini_sale_after_reward_in_same_second(sandbox_gemini) -> None:
    """Truncating these times puts the sale before the reward in accounting group order."""
    with (
        patch.object(sandbox_gemini, '_public_api_query', return_value=['ethusd']),
        patch.object(sandbox_gemini, '_private_api_query', side_effect=[[{
            'timestampms': 1704067200120, 'type': 'Reward', 'amount': '1',
            'currency': 'ETH', 'eid': 100, 'status': 'Complete',
        }], [{
            'timestampms': 1704067200960, 'timestamp': 1704067200, 'type': 'Sell',
            'tid': 101, 'amount': '1', 'price': '1500', 'fee_currency': 'USD', 'fee_amount': '0',
        }]]),
    ):
        events, _ = sandbox_gemini.query_online_history_events(
            start_ts=Timestamp(0), end_ts=Timestamp(1704067201),
        )

    run_cost_basis(
        database=sandbox_gemini.db,
        events=events,
        price_map={(A_ETH, Timestamp(1704067200)): 1200},
        main_currency=A_USD,
    )
    with sandbox_gemini.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT 1 FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchone() is None
        assert cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE timestamp=? AND asset=?',
            (1704067200960, A_ETH.identifier),
        ).fetchone() == ('1200',)


@pytest.mark.skipif('CI' in os.environ, reason='temporarily skip gemini in CI')
def test_gemini_query_all_trades_pagination(sandbox_gemini):
    """Test that querying the trades endpoint works correctly including
    combining results from multiple requests

    Uses the Gemini sandbox at which we've made quite a few test trades
    """
    with patch.object(sandbox_gemini, '_query_asset_movements'):
        events, _ = sandbox_gemini.query_online_history_events(
            start_ts=Timestamp(0),
            end_ts=ts_now(),
        )

    identifiers = defaultdict(int)
    for event in events:
        # The same group_identifier can be present up to 3 times (spend/receive/fee events).
        assert identifiers[event.group_identifier] <= 3, 'trade included multiple times in the results'  # noqa: E501
        identifiers[event.group_identifier] += 1

    assert len(events) == 1773


# Taken from the API docs
TRANSFERS_RESPONSE = """[
   {
      "type":"Deposit",
      "status":"Advanced",
      "timestampms":1507913541275,
      "eid":320013281,
      "currency":"USD",
      "amount":"36.00",
      "method":"ACH"
   },
   {
      "type":"Deposit",
      "status":"Advanced",
      "timestampms":1499990797452,
      "eid":309356152,
      "currency":"ETH",
      "amount":"100",
      "txHash":"605c5fa8bf99458d24d61e09941bc443ddc44839d9aaa508b14b296c0c8269b2"
   },
   {
      "type":"Deposit",
      "status":"Complete",
      "timestampms":1495550176562,
      "eid":298112782,
      "currency":"BTC",
      "amount":"1500",
      "txHash":"163eeee4741f8962b748289832dd7f27f754d892f5d23bf3ea6fba6e350d9ce3",
      "outputIdx":0
   },
   {
      "type":"Deposit",
      "status":"Advanced",
      "timestampms":1458862076082,
      "eid":265799530,
      "currency":"USD",
      "amount":"500.00",
      "method":"ACH"
   },
   {
      "type":"Withdrawal",
      "status":"Complete",
      "timestampms":1450403787001,
      "eid":82897811,
      "currency":"BTC",
      "amount":"5",
      "txHash":"c458b86955b80db0718cfcadbff3df3734a906367982c6eb191e61117b810bbb",
      "outputIdx":0,
      "destination":"mqjvCtt4TJfQaC7nUgLMvHwuDPXMTEUGqx"
   },
   {
      "type": "Withdrawal",
      "status": "Complete",
      "timestampms": 1535451930431,
      "eid": 341167014,
      "currency": "USD",
      "amount": "1.00",
      "txHash": "7bffd85893ee8e72e31061a84d25c45f2c4537c2f765a1e79feb06a7294445c3",
      "destination": "0xd24400ae8BfEBb18cA49Be86258a3C749cf46853"
   }
]"""


def test_gemini_query_deposits_withdrawals(sandbox_gemini) -> None:
    """Keep the original millisecond timestamps when saving deposits and withdrawals."""
    with (
        patch.object(sandbox_gemini.session, 'request', return_value=MockResponse(200, TRANSFERS_RESPONSE)),  # noqa: E501
        patch.object(sandbox_gemini, '_query_trades', return_value=[]),
    ):
        sandbox_gemini.query_history_events()

    with sandbox_gemini.db.conn.read_ctx() as cursor:
        movements = DBHistoryEvents(sandbox_gemini.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_GEMINI),
        )

    assert len(movements) == 6
    expected_movements = [AssetMovement(
        identifier=1,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1535451930431),
        asset=A_USD,
        amount=FVal('1.00'),
        unique_id='341167014',
        extra_data={
            'address': '0xd24400ae8BfEBb18cA49Be86258a3C749cf46853',
            'transaction_id': '7bffd85893ee8e72e31061a84d25c45f2c4537c2f765a1e79feb06a7294445c3',
        },
    ), AssetMovement(
        identifier=6,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1507913541275),
        asset=A_USD,
        amount=FVal('36.00'),
        unique_id='320013281',
    ), AssetMovement(
        identifier=5,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1499990797452),
        asset=A_ETH,
        amount=FVal('100'),
        unique_id='309356152',
        extra_data={'transaction_id': '605c5fa8bf99458d24d61e09941bc443ddc44839d9aaa508b14b296c0c8269b2'},  # noqa: E501
    ), AssetMovement(
        identifier=4,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1495550176562),
        asset=A_BTC,
        amount=FVal('1500'),
        unique_id='298112782',
        extra_data={'transaction_id': '163eeee4741f8962b748289832dd7f27f754d892f5d23bf3ea6fba6e350d9ce3'},  # noqa: E501
    ), AssetMovement(
        identifier=3,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1458862076082),
        asset=A_USD,
        amount=FVal('500.00'),
        unique_id='265799530',
    ), AssetMovement(
        identifier=2,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1450403787001),
        asset=A_BTC,
        amount=FVal('5'),
        unique_id='82897811',
        extra_data={
            'address': 'mqjvCtt4TJfQaC7nUgLMvHwuDPXMTEUGqx',
            'transaction_id': 'c458b86955b80db0718cfcadbff3df3734a906367982c6eb191e61117b810bbb',
        },
    )]
    # The deposits should be returned with the oldest first (so given list is reversed)
    assert movements == expected_movements[::-1]


@pytest.mark.parametrize('db_settings', [{'query_retry_limit': 3}])
def test_gemini_v2_transfers(sandbox_gemini):
    """Test that transfers are queried from the v2 endpoint with the v2 parameters
    and that v2-only transfer types and withdrawal fees are handled.

    Regression test for https://github.com/rotki/rotki/issues/13697
    """
    # v2 returns the most recent entry first
    transfers = [{
        'type': 'Withdrawal',
        'status': 'Complete',
        'timestampms': 1772818620354,
        'eid': 368598436530,
        'currency': 'USDC',
        'amount': '0.01',
        'network': 'ethereum',
        'feeAmount': '0.118856',
        'feeCurrency': 'USDC',
        'txHash': '714a15c4fd2d37629d27e56a63aaec5f91e0053dde3eb357be71663c1197b391',
        'destination': '0x83cFb8C13f06716b449E5D24F5b4cc6Cc64a189A',
        'withdrawalId': '69ab0b0f-3c76-433d-84a5-c8bcc6718411',
    }, {
        'type': 'AdminCredit',
        'status': 'Complete',
        'timestampms': 1772034480500,
        'eid': 368474658615,
        'currency': 'ETH',
        'amount': '0.5',
        'purpose': 'reimbursement',
    }, {
        'type': 'AdminDebit',
        'status': 'Complete',
        'timestampms': 1772034480391,
        'eid': 368474658614,
        'currency': 'ETH',
        'amount': '1',
        'purpose': 'compliance hold',
    }, {
        'type': 'Deposit',
        'status': 'Advanced',
        'timestampms': 1771990797452,
        'eid': 309356152,
        'currency': 'USD',
        'amount': '100',
        'method': 'ACH',
    }]
    requests_seen = []

    def mock_request(method, url, *args, **kwargs):
        requests_seen.append((method, url, kwargs))
        return MockResponse(200, json.dumps(transfers))

    with patch.object(sandbox_gemini.session, 'request', side_effect=mock_request):
        movements = sandbox_gemini._query_asset_movements(
            start_ts=Timestamp(0),
            end_ts=Timestamp(2000000000),
        )

    assert len(requests_seen) == 1
    method, url, kwargs = requests_seen[0]
    assert method == 'post'
    assert url == f'{sandbox_gemini.base_uri}/v2/transfers'
    payload = json.loads(b64decode(kwargs['headers']['X-GEMINI-PAYLOAD']))
    assert payload['request'] == '/v2/transfers'
    assert payload['limit_transfers'] == 50

    assert len(movements) == 5
    deposit, admin_debit, admin_credit, withdrawal, fee = movements
    assert deposit.event_subtype == HistoryEventSubType.RECEIVE
    assert deposit.asset == A_USD
    assert deposit.amount == FVal('100')
    assert deposit.group_identifier == create_group_identifier_from_unique_id(
        location=LOCATION_GEMINI,
        unique_id='309356152',
    )

    assert admin_debit.event_subtype == HistoryEventSubType.SPEND
    assert admin_debit.asset == A_ETH
    assert admin_debit.amount == FVal('1')
    assert admin_debit.group_identifier == create_group_identifier_from_unique_id(
        location=LOCATION_GEMINI,
        unique_id='368474658614',
    )

    assert admin_credit.event_subtype == HistoryEventSubType.RECEIVE
    assert admin_credit.asset == A_ETH
    assert admin_credit.amount == FVal('0.5')
    assert admin_credit.group_identifier == create_group_identifier_from_unique_id(
        location=LOCATION_GEMINI,
        unique_id='368474658615',
    )

    assert withdrawal.event_subtype == HistoryEventSubType.SPEND
    assert withdrawal.asset == A_USDC
    assert withdrawal.amount == FVal('0.01')
    assert withdrawal.group_identifier == create_group_identifier_from_unique_id(
        location=LOCATION_GEMINI,
        unique_id='368598436530',
    )

    assert fee.event_subtype == HistoryEventSubType.FEE
    assert fee.asset == withdrawal.asset
    assert fee.amount == FVal('0.118856')
    assert fee.group_identifier == withdrawal.group_identifier
    assert withdrawal.timestamp == fee.timestamp == 1772818620354
    assert admin_debit.timestamp == 1772034480391
    assert admin_credit.timestamp == 1772034480500


@pytest.mark.parametrize('endpoint', ['mytrades', 'transfers'])
def test_gemini_inclusive_end(sandbox_gemini, endpoint: str) -> None:
    """The next history sync starts at end_ts + 1 and cannot recover the last milliseconds."""
    with patch.object(sandbox_gemini, '_private_api_query', return_value=[
        {'timestampms': 8000}, {'timestampms': 7999}, {'timestampms': 7000},
    ]):
        assert sandbox_gemini._get_paginated_query(
            endpoint=endpoint, start_ts=Timestamp(7), end_ts=Timestamp(7),
        ) == [{'timestampms': 7000}, {'timestampms': 7999}]


def test_gemini_v2_transfers_pagination(sandbox_gemini):
    """Test that a multi-page transfers query stays strictly oldest-first and that
    the end_ts cutoff only drops entries past it instead of whole pages.

    Regression test for the pagination bug reported in
    https://github.com/rotki/rotki/pull/13805
    """
    limit = 50  # the transfers pagination limit set in _get_paginated_query

    def make_page(first_ts_ms: int, count: int) -> list[dict]:
        # Gemini returns the most recent entry of a page first
        return [{
            'type': 'Deposit',
            'status': 'Complete',
            'timestampms': first_ts_ms - i * 100,
            'eid': first_ts_ms - i * 100,
            'currency': 'USD',
            'amount': '1',
        } for i in range(count)]

    pages = {
        0: make_page(5900, limit),
        5901: make_page(10900, limit),
        10901: make_page(11900, 10),
    }
    api_calls = []

    def mock_private_api_query(*, endpoint: str, options: dict | None = None) -> list[dict]:
        assert options is not None
        api_calls.append((endpoint, dict(options)))
        return pages[options['timestamp']]

    with patch.object(sandbox_gemini, '_private_api_query', side_effect=mock_private_api_query):
        result = sandbox_gemini._get_paginated_query(
            endpoint='transfers',
            start_ts=Timestamp(0),
            end_ts=Timestamp(7),  # falls inside the second page
        )

    assert [call[0] for call in api_calls] == ['transfers'] * 2
    assert api_calls[0][1]['timestamp'] == Timestamp(0)
    assert api_calls[1][1]['timestamp'] == 5901
    # page 1 (1000-5900ms) plus all of seconds 6 and 7 from page 2 (6000-7900ms);
    # the loop stops after page 2 since its newest entry is past end_ts
    assert [entry['timestampms'] for entry in result] == list(range(1000, 8000, 100))

    api_calls.clear()
    with patch.object(sandbox_gemini, '_private_api_query', side_effect=mock_private_api_query):
        result = sandbox_gemini._get_paginated_query(
            endpoint='transfers',
            start_ts=Timestamp(0),
            end_ts=Timestamp(20),
        )

    assert len(api_calls) == 3
    assert [entry['timestampms'] for entry in result] == list(range(1000, 11901, 100))


def test_gemini_history_timestamp(sandbox_gemini) -> None:
    """String millisecond timestamps work for both the page cursor and the time filter."""
    with patch.object(sandbox_gemini, '_private_api_query', side_effect=[
        [{'timestampms': str(ts)} for ts in range(5000, 0, -100)],
        [{'timestampms': '8000'}, {'timestampms': 6000}],
    ]) as query:
        entries = sandbox_gemini._get_paginated_query(
            endpoint='transfers', start_ts=Timestamp(0), end_ts=Timestamp(6),
        )

    assert query.call_count == 2
    assert query.call_args.kwargs['options']['timestamp'] == 5001
    assert [entry['timestampms'] for entry in entries] == [*range(100, 5001, 100), 6000]


@pytest.mark.parametrize('entry', [
    None, {}, {'timestampms': 'invalid'}, {'timestampms': True}, {'timestampms': -1},
    {'timestampms': 'Infinity'}, {'timestampms': 'sNaN'}, {'timestampms': '1.2'},
    {'timestampms': str(2**63)},
])
def test_gemini_invalid_history_timestamp(sandbox_gemini, entry: object) -> None:
    with (
        patch.object(sandbox_gemini, '_private_api_query', return_value=[entry]),
        pytest.raises(RemoteError, match=r'timestampms.*transfers') as error,
    ):
        sandbox_gemini._get_paginated_query(
            endpoint='transfers', start_ts=Timestamp(0), end_ts=Timestamp(6),
        )
    assert error.value.cause == FailureCause.BAD_DATA


def test_gemini_repeated_history_page(sandbox_gemini) -> None:
    """A full page that ignores the cursor must not keep the sync running indefinitely."""
    page = [{'timestampms': str(ts)} for ts in range(5000, 0, -100)]
    with (
        patch.object(sandbox_gemini, '_private_api_query', side_effect=[page, page, []]) as query,
        pytest.raises(RemoteError, match=r'Gemini transfers.*advance') as error,
    ):
        sandbox_gemini._get_paginated_query(
            endpoint='transfers', start_ts=Timestamp(0), end_ts=Timestamp(6),
        )
    assert query.call_count == 2
    assert error.value.cause == FailureCause.BAD_DATA


def test_gemini_invalid_trade_timestamp_message(sandbox_gemini) -> None:
    """The trade error shown to the user should identify unreadable exchange data."""
    with (
        patch.object(sandbox_gemini, '_private_api_query', return_value=[{'timestampms': 'bad'}]),
        pytest.raises(RemoteError, match=r'timestampms.*mytrades') as error,
    ):
        sandbox_gemini._get_trades_for_symbol('btcusd', Timestamp(0), Timestamp(6))

    held, _ = sandbox_gemini.msg_aggregator.consume_held()
    message, = [item['data'] for item in held if item['type'] == WSMessageType.USER_MESSAGE]
    assert message['key'] == UserMessageKey.BAD_DATA
    assert message['fields'] == {'record': UserMessageRecord.TRADE, 'error': str(error.value)}
    assert str(error.value) in message['value']


def test_gemini_credit_card_reward(sandbox_gemini):
    """Test that a credit card reward transfer is saved as a reward instead of being
    reported as an error, next to a regular deposit.

    Regression test for https://github.com/rotki/rotki/issues/9006
    """
    transfers = [{
        'type': 'Reward',
        'status': 'Complete',
        'timestampms': 1733168176629,
        'eid': 261710778017,
        'currency': 'ETH',
        'amount': '0.000161',
        'method': 'CreditCard',
    }, {
        'type': 'Deposit',
        'status': 'Advanced',
        'timestampms': 1507913541275,
        'eid': 320013281,
        'currency': 'USD',
        'amount': '36.00',
        'method': 'ACH',
    }]
    with (
        patch.object(sandbox_gemini, '_get_paginated_query', return_value=transfers),
        patch.object(sandbox_gemini, '_query_trades', return_value=[]),
    ):
        sandbox_gemini.query_history_events()

    with sandbox_gemini.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(sandbox_gemini.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_GEMINI),
        )

    assert events == [AssetMovement(
        identifier=2,
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1507913541275),
        asset=A_USD,
        amount=FVal('36.00'),
        unique_id='320013281',
    ), HistoryEvent(
        identifier=1,
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_GEMINI,
            unique_id='261710778017',
        ),
        sequence_index=0,
        timestamp=TimestampMS(1733168176629),
        location=LOCATION_GEMINI,
        location_label=sandbox_gemini.name,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_ETH,
        amount=FVal('0.000161'),
        notes='Receive 0.000161 ETH as a Gemini reward',
    )]
    held, _ = sandbox_gemini.msg_aggregator.consume_held()
    assert not any(message['type'] == WSMessageType.USER_MESSAGE for message in held)


@pytest.mark.parametrize(('endpoint', 'limit'), [('transfers', 50), ('mytrades', 500)])
@pytest.mark.parametrize('repeat', ['full', 'short', 'overlap'])
def test_gemini_repeated_page(sandbox_gemini, endpoint: str, limit: int, repeat: str) -> None:
    """A repeated or overlapping page must leave the range available for a retry."""
    page = [{'timestampms': 1000000 - i} for i in range(limit)]
    if repeat == 'full':
        responses = [page, page]
    elif repeat == 'short':
        responses = [page, page[:1]]
    else:
        responses = [page, [{'timestampms': 1000001}, {'timestampms': 1000000}]]
    if endpoint == 'mytrades':
        responses.insert(0, [])  # transfers are queried before trades

    with (
        patch.object(sandbox_gemini, '_public_api_query', return_value=['btcusd']),
        patch.object(sandbox_gemini, '_private_api_query', side_effect=responses) as query,
        pytest.raises(RemoteError, match=f'{endpoint}.*did not advance') as error,
    ):
        sandbox_gemini.query_history_events()

    assert error.value.cause == FailureCause.BAD_DATA
    assert query.call_count == len(responses)
    with sandbox_gemini.db.conn.read_ctx() as cursor:
        assert sandbox_gemini.db.get_used_query_range(
            cursor=cursor,
            name=connection_range_name(sandbox_gemini.connection_identifier, 'history_events'),
        ) is None


def test_gemini_symbol_to_base_quote():
    """Test quote asset detection and validation for gemini symbols"""
    assert gemini_symbol_to_base_quote('btcusd') == (A_BTC, A_USD)
    assert gemini_symbol_to_base_quote('linkbtc') == (A_LINK, A_BTC)
    assert gemini_symbol_to_base_quote('btcgusd') == (A_BTC, A_GUSD)
    assert gemini_symbol_to_base_quote('linkpaxg') == (A_LINK, A_PAXG)
    assert gemini_symbol_to_base_quote('ctxrlusd') == (Asset('CTX'), Asset('RLUSD'))
    assert gemini_symbol_to_base_quote('moodengusd') == (Asset('solana/token:ED5nyyWEzpPPiWimP8vYm7sD7TD3LAt3Q3gRTWHzPJBY'), A_USD)  # noqa: E501

    with pytest.raises(UnprocessableTradePair):
        gemini_symbol_to_base_quote('btcusdperp')
    with pytest.raises(UnknownAsset):
        gemini_symbol_to_base_quote('zzzusd')
    with pytest.raises(UnknownAsset):
        gemini_symbol_to_base_quote('linkzzz')


def test_permission_error_is_auth_without_the_sandbox(sandbox_gemini):
    with patch.object(sandbox_gemini, '_query_continuously', return_value=MockResponse(
        HTTPStatus.FORBIDDEN,
        '{}',
    )):
        balances, _, balances_cause = sandbox_gemini.query_balances()
        valid, _, check_cause = sandbox_gemini.validate_api_key()

    assert balances is None
    assert balances_cause == FailureCause.AUTH
    assert valid is False
    assert check_cause == FailureCause.AUTH
