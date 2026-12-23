from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.mixins.event import AccountingEventType
from rotkehlchen.accounting.pnl import PNL, PnlTotals
from rotkehlchen.accounting.structures.processed_event import ProcessedAccountingEvent
from rotkehlchen.accounting.types import MissingPrice
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_ETH2, A_EUR, A_KFEE, A_USD, A_USDT
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.upgrades.v53_v54 import _convert_margin_positions
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryBaseEntry, HistoryEvent
from rotkehlchen.history.events.structures.swap import SwapEvent, create_swap_events
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BLOCKCHAIN,
    LOCATION_COINBASE,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.utils.accounting import (
    accounting_create_and_process_history,
    accounting_history_process,
    check_pnls_and_csv,
    get_calculated_asset_amount,
)
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.history import prices
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings, no_message_errors
from rotkehlchen.types import AssetAmount, Price, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.accounting.accountant import Accountant
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset


@pytest.mark.vcr
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('dont_mock_price_for', [[A_KFEE]])
def test_kfee_price_in_accounting(accountant, google_service):
    """Test that KFEEs are correctly handled during accounting
    KFEE price is fixed at $0.01

    VCR is used to prevent live queries when recursive calls bypass price mocking
    See: https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=125504145
    """
    history = [
        HistoryEvent(
            group_identifier='1',
            sequence_index=0,
            timestamp=TimestampMS(1539713238000),  # 178.615 EUR/ETH
            location=LOCATION_COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        ), HistoryEvent(
            group_identifier='2',
            sequence_index=0,
            timestamp=TimestampMS(1539713238000),  # 0.863329 USD/EUR. 1 KFEE = $0.01 so 8.633 EUR
            location=LOCATION_COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_KFEE,
            amount=FVal(1000),
        ), *create_swap_events(
            timestamp=TimestampMS(1609537953000),  # PNL: 598.26 ETH/EUR -> PNL: 0.02 * 598.26 - 0.02*178.615 ->  8.3929  # noqa: E501
            location=LOCATION_KRAKEN,
            group_identifier='1xyz',
            spend=AssetAmount(asset=A_ETH, amount=FVal('0.02')),
            receive=AssetAmount(asset=A_USDT, amount=FVal('0.02') * FVal(1000)),
            fee=AssetAmount(asset=A_KFEE, amount=FVal(30)),  # KFEE is not taken into account
        ),
    ]
    accounting_history_process(
        accountant,
        start_ts=Timestamp(1539713238),
        end_ts=Timestamp(1624395187),
        history_list=history,
    )
    no_message_errors(accountant.msg_aggregator)
    expected_pnls = PnlTotals({
        AccountingEventType.TRADE: PNL(taxable=ZERO, free=FVal('8.3929')),
        AccountingEventType.TRANSACTION_EVENT: PNL(taxable=FVal('187.24829'), free=ZERO),
    })
    check_pnls_and_csv(accountant, expected_pnls, google_service)


@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_fees_count_in_cost_basis(accountant, google_service):
    """Make sure that asset amounts used in fees are reduced."""
    history = [*create_swap_events(
        timestamp=TimestampMS(1609537953000),
        location=LOCATION_KRAKEN,
        group_identifier='1xyz',
        spend=AssetAmount(asset=A_EUR, amount=ONE * FVal('598.26')),
        receive=AssetAmount(asset=A_ETH, amount=ONE),
        fee=AssetAmount(asset=A_EUR, amount=ONE),
    ),
    # fee: 0.5 * 1862.06 -> 931.03
    # PNL: 0.5 * 1862.06 - 0.5 * 599.26 - fee -> -299.63
    *create_swap_events(
        timestamp=TimestampMS(1624395186000),
        location=LOCATION_KRAKEN,
        group_identifier='2xyz',
        spend=AssetAmount(asset=A_ETH, amount=FVal('0.5')),
        receive=AssetAmount(asset=A_EUR, amount=FVal('0.5') * FVal('1862.06')),
        fee=AssetAmount(asset=A_ETH, amount=FVal('0.5')),
    ),
    # No ETH is owned at this point.
    # PNL: 0.5 * 1837.31 -> 918.655
    *create_swap_events(
        timestamp=TimestampMS(1625001464000),
        location=LOCATION_KRAKEN,
        group_identifier='3xyz',
        spend=AssetAmount(asset=A_ETH, amount=FVal('0.5')),
        receive=AssetAmount(asset=A_EUR, amount=FVal('0.5') * FVal('1837.31')),
    )]
    accounting_history_process(
        accountant=accountant,
        start_ts=Timestamp(1436979735),
        end_ts=Timestamp(1625001466),
        history_list=history,
    )

    expected_pnls = PnlTotals({
        AccountingEventType.TRADE: PNL(taxable=FVal('619.025'), free=ZERO),
    })
    assert get_calculated_asset_amount(accountant.pots[0].cost_basis, A_ETH) is None
    warnings = consume_warnings(accountant.msg_aggregator)
    assert len(warnings) == 0
    check_pnls_and_csv(accountant, expected_pnls, google_service)


@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('db_settings', [{'include_fees_in_cost_basis': False}])
def test_fees_in_received_asset(accountant, google_service):
    """
    Test the sell trade where the fee is nominated in the asset received. We had a bug
    where the PnL report said that there was no documented acquisition.
    """
    history = [
        HistoryEvent(
            group_identifier='1',
            sequence_index=0,
            timestamp=TimestampMS(1539713238000),  # 178.615 EUR/ETH
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        ),
        # Sell 0.02 ETH for USDT with rate 1000 USDT/ETH and 0.10 USDT fee
        # So acquired 20 USDT for 0.02 ETH + 0.10 USDT
        # So acquired 20 USDT for 0.02 * 598.26 + 0.10 * 0.89 -> 12.0542 EUR
        # So paid 12.0542/20 -> 0.60271 EUR/USDT
        *create_swap_events(
            timestamp=TimestampMS(1609537953000),  # 0.89 EUR/USDT
            location=LOCATION_BINANCE,
            group_identifier='1xyz',
            spend=AssetAmount(asset=A_ETH, amount=FVal('0.02')),  # 598.26 EUR/ETH
            receive=AssetAmount(asset=A_USDT, amount=FVal('0.02') * FVal(1000)),  # PNL: 598.26 ETH/EUR -> PNL: 0.02 * 598.26 - 0.02*178.615 ->  8.3929  # noqa: E501
            fee=AssetAmount(amount=FVal('0.10'), asset=A_USDT),
        ),
    ]

    accounting_history_process(
        accountant,
        start_ts=Timestamp(1539713238),
        end_ts=Timestamp(1624395187),
        history_list=history,
    )
    no_message_errors(accountant.msg_aggregator)
    assert get_calculated_asset_amount(accountant.pots[0].cost_basis, A_USDT).is_close('19.90')
    expected_pnls = PnlTotals({
        AccountingEventType.TRADE: PNL(taxable=ZERO, free=FVal('8.3929')),
        AccountingEventType.FEE: PNL(taxable=FVal('-0.059826'), free=ZERO),
        AccountingEventType.TRANSACTION_EVENT: PNL(taxable=FVal('178.615'), free=ZERO),
    })
    check_pnls_and_csv(accountant, expected_pnls, google_service)


@pytest.mark.parametrize('mocked_price_queries', [{
    'ETH': {'GBP': {1609537953: FVal('534.94')}},
    'USD': {'GBP': {1609537953: FVal('0.741076')}},
}])
@pytest.mark.parametrize('should_mock_price_queries', [True])
def test_main_currency_is_respected(
        accountant: Accountant,
        mocked_price_queries: dict[str, dict[str, dict[int, FVal]]],
) -> None:
    """Verify that the price after processing trades respects the main currency. We change the
    main currency to GBP and assert the price for a trade using a different currency as quote.
    """
    with accountant.db.conn.write_ctx() as cursor:
        accountant.db.set_setting(cursor, name='main_currency', value=A_GBP)

    trade_rate = Price(FVal('2403.20'))
    history = create_swap_events(
        timestamp=TimestampMS(1609537953000),
        location=LOCATION_EXTERNAL,
        group_identifier='1xyz',
        spend=AssetAmount(asset=A_ETH2, amount=FVal('0.04')),
        receive=AssetAmount(asset=A_USD, amount=FVal('0.04') * trade_rate),
        fee=AssetAmount(asset=A_EUR, amount=ZERO),
    )
    accounting_history_process(
        accountant=accountant,
        start_ts=Timestamp(1436979735),
        end_ts=Timestamp(1625001466),
        history_list=history,
    )
    errors = consume_errors(accountant.msg_aggregator)
    warnings = consume_warnings(accountant.msg_aggregator)
    assert len(warnings) == len(errors) == 0
    # Check that the price is correctly computed in GBP
    assert accountant.pots[0].processed_events[0].price == trade_rate * mocked_price_queries['USD']['GBP'][1609537953]  # noqa: E501


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
def test_process_events_with_duplicate_timestamps(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Verify that events with the same timestamp are properly processed.
    Regression test for https://github.com/orgs/rotki/projects/11?pane=issue&itemId=115660014
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    history: list[HistoryBaseEntry] = [AssetMovement(
        timestamp=TimestampMS(1500000000000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('100'),
    )]
    history.extend(create_swap_events(
        timestamp=TimestampMS(1624791600000),
        location=LOCATION_KRAKEN,
        group_identifier='1xyz',
        spend=AssetAmount(asset=A_EUR, amount=FVal('50')),
        receive=AssetAmount(asset=A_ETH, amount=FVal('0.04')),
    ))
    history.extend(create_swap_events(
        timestamp=TimestampMS(1624791600000),
        location=LOCATION_KRAKEN,
        group_identifier='2xyz',
        spend=AssetAmount(asset=A_EUR, amount=FVal('50')),
        receive=AssetAmount(asset=A_ETH, amount=FVal('0.04')),
    ))
    with rotki.data.db.conn.write_ctx() as write_cursor:
        DBHistoryEvents(rotki.data.db).add_history_events(
            write_cursor=write_cursor,
            history=history,
        )
        rotki.data.db.add_margin_positions(
            write_cursor=write_cursor,
            margin_positions=[MarginPosition(
                location=LOCATION_KRAKEN,
                open_time=Timestamp(1607900400),
                close_time=Timestamp(1624791600),
                profit_loss=FVal('0.5'),
                pl_currency=A_ETH,
                fee=ZERO,
                fee_currency=A_EUR,
                link='',
            )],
        )
        _convert_margin_positions(rotki.data.db, write_cursor)

    _, events = accounting_create_and_process_history(
        rotki=rotki,
        start_ts=Timestamp(0),
        end_ts=Timestamp(1624791600),
    )
    assert len(events) == 5  # margin position and the spend/receive from both swaps
    assert events[4].event_type == AccountingEventType.TRANSACTION_EVENT
    for i in range(4):
        assert events[i].event_type == AccountingEventType.TRADE


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
def test_fiat_income_taxable_pnl(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Check that fiat IN events are properly counted as taxable income.
    Regression test for https://github.com/rotki/rotki/issues/10419
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.conn.write_ctx() as write_cursor:
        DBHistoryEvents(rotki.data.db).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='event1',
                sequence_index=0,
                timestamp=(event_ts_ms := TimestampMS(1500000000000)),
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=(event_amount := FVal('100')),
            )],
        )

    expected_event = ProcessedAccountingEvent(
        event_type=AccountingEventType.TRANSACTION_EVENT,
        notes='',
        location=LOCATION_EXTERNAL,
        timestamp=(event_ts := ts_ms_to_sec(event_ts_ms)),
        asset=A_EUR,
        free_amount=ZERO,
        taxable_amount=event_amount,
        price=Price(ONE),
        pnl=PNL(taxable=event_amount, free=ZERO),
        cost_basis=None,
        index=0,
        extra_data={'direction': 'in'},
    )
    expected_event.count_cost_basis_pnl = True
    _, events = accounting_create_and_process_history(
        rotki=rotki,
        start_ts=Timestamp(0),
        end_ts=Timestamp(event_ts + 1),
    )
    assert events == [expected_event]


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('initialize_accounting_rules', [True])
@pytest.mark.parametrize('mocked_price_queries', [prices])
def test_deposit_asset_is_neutral(rotkehlchen_api_server: APIServer) -> None:
    """Regression test for an issue where DEPOSIT/DEPOSIT_ASSET events were not being handled
    correctly. Checks that a history like `receive -> exchange withdrawal -> deposit asset -> swap`
    doesn't have missing acquisitions and doesn't have an accounting event for the deposit asset.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.conn.write_ctx() as write_cursor:
        DBHistoryEvents(rotki.data.db).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='event1',
                sequence_index=0,
                timestamp=(acquisition_ts := TimestampMS(1539713238000)),
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=(eth_amount := FVal('0.123')),
            ), AssetMovement(
                timestamp=TimestampMS(1539713238000),
                location=LOCATION_EXTERNAL,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=eth_amount,
            ), HistoryEvent(
                group_identifier='event2',
                sequence_index=0,
                timestamp=(event_ts_ms := TimestampMS(1569924574000)),
                location=LOCATION_BLOCKCHAIN,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=eth_amount,
            ), SwapEvent(
                group_identifier='event3',
                timestamp=(event_ts_ms := TimestampMS(1609537953000)),
                location=LOCATION_BLOCKCHAIN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=eth_amount,
            ), SwapEvent(
                group_identifier='event3',
                timestamp=(event_ts_ms := TimestampMS(1609537953000)),
                location=LOCATION_BLOCKCHAIN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDT,
                amount=FVal('300'),
            )],
        )

    _, events = accounting_create_and_process_history(
        rotki=rotki,
        start_ts=Timestamp(0),
        end_ts=Timestamp(ts_ms_to_sec(event_ts_ms) + 10),
    )

    assert len(events) == 3
    assert events[0].event_type == AccountingEventType.TRANSACTION_EVENT
    assert events[0].timestamp == ts_ms_to_sec(acquisition_ts)
    assert events[1].event_type == AccountingEventType.TRADE
    assert events[2].event_type == AccountingEventType.TRADE

    assert len(rotki.accountant.pots[0].cost_basis.missing_acquisitions) == 0
    assert len(used_acquisitions := rotki.accountant.pots[0].cost_basis.get_events(asset=A_ETH).used_acquisitions) == 1  # noqa: E501
    assert used_acquisitions[0].amount == eth_amount
    assert used_acquisitions[0].timestamp == ts_ms_to_sec(acquisition_ts)


@pytest.mark.parametrize('accounting_initialize_parameters', [True])
def test_get_prices_for_swap_fiat_price_unavailable(accountant: Accountant) -> None:
    """Test that if a fiat asset's price query fails, get_prices_for_swap handles
    it gracefully instead of crashing.

    Regression test for https://github.com/rotki/rotki/issues/11267
    """
    pot, ts = accountant.pots[0], Timestamp(1609537953)
    eth_price, call_count = Price(FVal('598.26')), 0

    def mock_get_rate(asset, timestamp):
        """Mock price fetcher that simulates failures based on call_count.

        - call_count 0-1: Fails for EUR (fiat), succeeds for ETH
        - call_count 2: Fails for all assets (simulates complete price unavailability)
        - call_count 3+: Succeeds for all assets
        """
        if call_count < 2 and asset == A_EUR:
            raise NoPriceForGivenTimestamp(
                from_asset=A_EUR,
                to_asset=pot.profit_currency,
                time=timestamp,
            )
        if call_count == 2:
            raise NoPriceForGivenTimestamp(
                from_asset=asset,
                to_asset=pot.profit_currency,
                time=timestamp,
            )
        return eth_price

    for amount_in, asset_in, amount_out, asset_out, expected_none_result in (
        (ONE, A_ETH, FVal('598.26'), A_EUR, False),
        (FVal('598.26'), A_EUR, ONE, A_ETH, False),
        (ONE, A_ETH, FVal('598.26'), A_EUR, True),
    ):
        with patch.object(pot, 'get_rate_in_profit_currency', side_effect=mock_get_rate):
            result = pot.get_prices_for_swap(
                timestamp=ts,
                amount_in=amount_in,
                asset_in=asset_in,
                amount_out=amount_out,
                asset_out=asset_out,
                fees_info=[],
            )
        assert (result is None) == expected_none_result
        call_count += 1


@pytest.mark.parametrize('rate_limited', [True, False])
@pytest.mark.parametrize('accounting_initialize_parameters', [True])
def test_missing_price_keeps_rate_limit(accountant: Accountant, rate_limited: bool) -> None:
    """A price missing because the oracles rate limited us is reported as rate limited,
    while a price no oracle has is reported as plainly missing."""
    ts = Timestamp(1609537953)

    def mock_get_rate(asset, timestamp):
        raise NoPriceForGivenTimestamp(
            from_asset=asset,
            to_asset=A_EUR,
            time=timestamp,
            rate_limited=rate_limited,
        )

    with patch.object(accountant.pots[0], 'get_rate_in_profit_currency', side_effect=mock_get_rate):  # noqa: E501
        accounting_history_process(
            accountant=accountant,
            start_ts=Timestamp(0),
            end_ts=Timestamp(1640493374),
            history_list=[HistoryEvent(
                group_identifier='1',
                sequence_index=0,
                timestamp=ts_sec_to_ms(ts),
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )],
        )

    assert accountant.pots[0].cost_basis.missing_prices == {
        MissingPrice(from_asset=A_ETH, to_asset=A_EUR, time=ts, rate_limited=rate_limited),
    }


@pytest.mark.parametrize('accounting_initialize_parameters', [True])
def test_swap_with_rate_limited_out_price_is_reported(accountant: Accountant) -> None:
    """A swap whose out price was rate limited and whose in price does not exist is
    reported as rate limited instead of being skipped silently."""
    ts = Timestamp(1609537953)

    def mock_get_rate(asset, timestamp):
        raise NoPriceForGivenTimestamp(
            from_asset=asset,
            to_asset=A_EUR,
            time=timestamp,
            rate_limited=asset == A_ETH,
        )

    with patch.object(accountant.pots[0], 'get_rate_in_profit_currency', side_effect=mock_get_rate):  # noqa: E501
        accounting_history_process(
            accountant=accountant,
            start_ts=Timestamp(0),
            end_ts=Timestamp(1640493374),
            history_list=create_swap_events(
                timestamp=ts_sec_to_ms(ts),
                location=LOCATION_KRAKEN,
                group_identifier='1xyz',
                spend=AssetAmount(asset=A_ETH, amount=ONE),
                receive=AssetAmount(asset=A_USDT, amount=FVal('598.26')),
            ),
        )

    assert accountant.pots[0].cost_basis.missing_prices == {
        MissingPrice(from_asset=A_ETH, to_asset=A_EUR, time=ts, rate_limited=True),
    }


@pytest.mark.parametrize('accounting_initialize_parameters', [True])
def test_get_prices_for_swap_evaluates_legs_lazily(accountant: Accountant) -> None:
    """get_prices_for_swap only queries the preferred leg when it succeeds, and falls back
    (even across a rate-limit error on the preferred leg) when it fails."""
    pot, ts = accountant.pots[0], Timestamp(1609537953)
    queried: list[Asset] = []

    def mock_get_rate(asset: Asset, timestamp: Timestamp) -> Price:
        queried.append(asset)
        if asset == A_ETH:
            return Price(FVal('2000'))
        if asset == A_EUR:
            return Price(FVal('1'))
        if asset == A_USDT:
            return Price(FVal('0.9'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=pot.profit_currency, time=timestamp)  # noqa: E501

    with patch.object(pot, 'get_rate_in_profit_currency', side_effect=mock_get_rate):
        # Crypto -> crypto: prefers out (ETH), skips in (USDT)
        queried.clear()
        result = pot.get_prices_for_swap(
            timestamp=ts,
            amount_in=FVal('2000'),
            asset_in=A_USDT,
            amount_out=ONE,
            asset_out=A_ETH,
            fees_info=[],
        )
        assert result == (Price(FVal('2000')), Price(FVal('1')))
        assert queried == [A_ETH]

        # Crypto -> fiat: prefers in (EUR), skips out (ETH)
        queried.clear()
        result = pot.get_prices_for_swap(
            timestamp=ts,
            amount_in=FVal('2000'),
            asset_in=A_EUR,
            amount_out=ONE,
            asset_out=A_ETH,
            fees_info=[],
        )
        assert result == (Price(FVal('2000')), Price(FVal('1')))
        assert queried == [A_EUR]

        # Fiat -> crypto: prefers out (EUR), skips in (ETH)
        queried.clear()
        result = pot.get_prices_for_swap(
            timestamp=ts,
            amount_in=ONE,
            asset_in=A_ETH,
            amount_out=FVal('2000'),
            asset_out=A_EUR,
            fees_info=[],
        )
        assert result == (Price(FVal('1')), Price(FVal('2000')))
        assert queried == [A_EUR]

    # Rate-limited preferred leg still falls back to secondary leg when secondary succeeds
    def rate_limited_out(asset: Asset, timestamp: Timestamp) -> Price:
        queried.append(asset)
        if asset == A_ETH:
            raise NoPriceForGivenTimestamp(
                from_asset=asset,
                to_asset=pot.profit_currency,
                time=timestamp,
                rate_limited=True,
            )
        return Price(FVal('1'))

    with patch.object(pot, 'get_rate_in_profit_currency', side_effect=rate_limited_out):
        queried.clear()
        result = pot.get_prices_for_swap(
            timestamp=ts,
            amount_in=FVal('2000'),
            asset_in=A_USDT,
            amount_out=ONE,
            asset_out=A_ETH,
            fees_info=[],
        )
        assert result == (Price(FVal('2000')), Price(FVal('1')))
        assert queried == [A_ETH, A_USDT]


@pytest.mark.parametrize('accounting_initialize_parameters', [True])
def test_swap_reports_incoming_rate_limit_when_both_legs_fail(accountant: Accountant) -> None:
    """Keep reporting the incoming asset even when the fiat leg is queried first."""
    pot, ts = accountant.pots[0], Timestamp(1609537953)
    errors = [
        NoPriceForGivenTimestamp(
            from_asset=asset,
            to_asset=pot.profit_currency,
            time=ts,
            rate_limited=True,
        ) for asset in (A_GBP, A_ETH)
    ]
    with (
        patch.object(pot, 'get_rate_in_profit_currency', side_effect=errors),
        pytest.raises(NoPriceForGivenTimestamp) as exc_info,
    ):
        pot.get_prices_for_swap(
            timestamp=ts,
            amount_in=FVal('2000'),
            asset_in=A_GBP,
            amount_out=ONE,
            asset_out=A_ETH,
            fees_info=[],
        )
    assert exc_info.value.from_asset == A_GBP
