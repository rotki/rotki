"""UK share identification through the history, cost basis and PnL pipelines."""
import csv
import json
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.accounting.cost_basis.base import AssetAcquisitionEvent, BaseCostBasisMethod
from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.pnl import (
    get_unprocessed_from_ts,
    query_events_cost_basis,
    query_realized_pnl,
)
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.uk_custody import CONVERTED_ORDER, UKCustody
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_3CRV, A_DAI, A_ETC, A_ETH, A_GRT, A_USDC, A_WETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_KRAKEN
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_eth2_validators,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.tests.utils.wrapped import AWETH, reserve_events
from rotkehlchen.types import CostBasisMethod, Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent


def _ts(date: str) -> Timestamp:
    return Timestamp(int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()))


def _swap_rule(database: DBHandler) -> None:
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )


def _replay_from(
        database: DBHandler,
        prices: dict[tuple[Asset, Timestamp], int],
        restart: Timestamp,
) -> None:
    restored: list[TimestampMS] = []
    run_cost_basis(
        database,
        price_map=lambda asset, currency, ts: Price(FVal(prices[asset, ts])),
        on_checkpoint_restored=restored.append,
    )
    assert restored == [restart * 1000]


def _pool(database: DBHandler, asset: Asset = A_ETH) -> tuple[FVal, FVal]:
    with database.conn.read_ctx() as cursor:
        state = json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()[0])
    assert state['uk_reserved'] == {}
    for bucket, holdings in state['uk_section104'][1]:
        if bucket[-1] == asset.identifier:
            quantity, basis = holdings['acb']
            return FVal(quantity), FVal(basis)
    return ZERO, ZERO


@pytest.mark.parametrize(('trades', 'gains', 'quantity', 'basis'), [
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22251
    ([
        ('01-01', 100, 1000), ('09-18', 50, 125000), ('12-01', -50, 300000),
    ], [258000], 100, 84000),
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22252
    ([
        ('01-01', 5000, 500), ('06-23', -1000, 800), ('06-23', 1600, 1000),
        ('06-23', -500, 600),
    ], ['462.5'], 5100, '562.5'),
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22253
    ([
        ('01-01', 2000, 1000), ('03-31', -1000, 400), ('04-20', -500, 150),
        ('04-21', 700, 175), ('04-28', 500, 100), ('05-01', 500, 150),
    ], [165, 20], 2200, 1060),
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22254
    ([
        ('01-01', 8000, 1000), ('01-31', -5000, 500), ('01-31', 4000, 320),
        ('01-31', 1000, 75), ('01-31', 1000, 70), ('01-31', -2000, 142),
        ('01-31', 500, 35),
    ], ['79.5'], 7500, '937.5'),
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22255
    ([
        ('01-01', 14000, 200000), ('08-30', -4000, 160000), ('09-11', 500, 17500),
    ], [92500], 10500, 150000),
    # https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22256
    ([
        ('01-01', 100000, 300000), ('07-31', 10000, 45000), ('07-31', -30000, 150000),
        ('08-05', -20000, 100000), ('08-06', 50000, 225000), ('08-07', -100000, 150000),
    ], [15000, 10000, 150000 - FVal(3450000) / 11], 10000, FVal(345000) / 11),
])
def test_hmrc_pooling_examples(
        database: DBHandler,
        trades: list[tuple[str, int, int]],
        gains: list[int | str | FVal],
        quantity: int,
        basis: int | str | FVal,
) -> None:
    """HMRC examples 1-6. Positive quantities are buys. Keep pence and fractional
    costs throughout, including where HMRC presents the result in whole pounds.
    """
    _swap_rule(database)
    events: list[EvmEvent] = []
    sale_dates = {}
    for idx, (day, amount, value) in enumerate(trades):
        if amount < 0:
            sale_dates[len(events)] = day
        coin, fiat = (A_ETH, str(abs(amount))), (A_GBP, str(value))
        events.extend(make_swap_events(
            timestamp=_ts(f'2024-{day}T12:00:{idx:02d}'),
            spend=coin if amount < 0 else fiat,
            receive=fiat if amount < 0 else coin,
        ))

    ids = run_cost_basis(database, events, method=CostBasisMethod.UK, main_currency=A_GBP)
    rows = query_events_cost_basis(database, ids)['entries']
    daily: dict[str, FVal] = {}
    for idx, day in sale_dates.items():
        sale = rows[str(ids[idx])][0]
        assert sale['method'] == 'uk'
        daily[day] = daily.get(day, ZERO) + FVal(sale['realized_pnl'])
    for actual, expected in zip(daily.values(), gains, strict=True):
        assert actual.is_close(expected, max_diff='1e-60')
    pooled, cost = _pool(database)
    assert pooled == quantity
    assert cost.is_close(basis, max_diff='1e-60')
    expected_pnl = sum(daily.values(), start=ZERO)
    query = HistoryEventFilterQuery.make()
    assert FVal(query_realized_pnl(database, query, None)['total_realized_pnl']) == expected_pnl
    assert FVal(query_pnl_report_summary(database, query)['totals']['total_pnl']) == expected_pnl


def test_hmrc_token_swaps(database: DBHandler) -> None:
    """HMRC example 7 uses two market values for each exchange of tokens G and H.
    https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22257
    """
    _swap_rule(database)
    events = make_swap_events(
        _ts('2024-01-01'), spend=(A_GBP, '300000'), receive=(A_ETH, '100000'),
    )
    prices = {}
    for day, outgoing, sold, value_out, incoming, bought, value_in in (
        ('08-31T12:00', A_ETH, 1000, 3200, A_DAI, 10000, 3200),
        ('08-31T13:00', A_DAI, 5000, 1700, A_ETH, 600, 1920),
        ('08-31T14:00', A_ETH, 550, 1760, A_DAI, 5000, 1650),
        ('09-04', A_DAI, 2000, 560, A_ETH, 180, 558),
        ('09-16', A_ETH, 400, 1080, A_DAI, 4000, 1080),
        ('10-27', A_DAI, 12000, 2400, A_ETH, 900, 2430),
    ):
        timestamp = _ts(f'2024-{day}')
        events.extend(make_swap_events(
            timestamp, spend=(outgoing, str(sold)), receive=(incoming, str(bought)),
        ))
        prices[outgoing, timestamp] = FVal(value_out) / sold
        prices[incoming, timestamp] = FVal(value_in) / bought

    ids = run_cost_basis(database, events, prices, method=CostBasisMethod.UK, main_currency=A_GBP)
    rows = query_events_cost_basis(database, ids)['entries']
    gains = [FVal(rows[str(event_id)][0]['realized_pnl']) for event_id in ids[2::2]]
    assert (gains[0] + gains[2]).is_close(280)
    assert gains[1].is_close(1920 - FVal(4960) / 3)
    assert gains[3].is_close(18)
    assert gains[4].is_close(-120)
    assert gains[5].is_close(2430 - FVal(9920) / 3 - 540)
    assert _pool(database) == (99730, 298890)
    assert _pool(database, A_DAI) == (0, 0)


def test_hmrc_token_fee(database: DBHandler) -> None:
    """The token paid as a fee is itself a disposal. Deduct its market value just once.
    https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22280
    """
    _swap_rule(database)
    sold = _ts('2024-06-01')
    _, _, sale, _, fee = run_cost_basis(
        database, [
            *make_swap_events(_ts('2024-01-01'), spend=(A_GBP, '20000'), receive=(A_ETH, '10000')),
            *make_swap_events(
                sold, spend=(A_ETH, '1000'), receive=(A_GBP, '5000'), fee=(A_ETH, '1'),
            ),
        ], {(A_ETH, sold): 5}, method=CostBasisMethod.UK, main_currency=A_GBP,
        include_fees_in_cost_basis=True,
    )
    entries = query_events_cost_basis(database, [sale, fee])['entries']
    assert entries[str(sale)][0]['proceeds'] == '4995'
    assert entries[str(sale)][0]['realized_pnl'] == '2995'
    assert entries[str(fee)][0]['realized_pnl'] == '3'
    assert _pool(database) == (8999, 17998)
    result = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert result['totals']['total_pnl'] == '2998'


@pytest.mark.parametrize(('paid', 'received', 'proceeds', 'cost'), [
    (140, 1, 147, 143),
    (140, None, 137, 143),
    (None, 1, 147, 153),
])
def test_uk_purchase_and_exchange_fees(
        database: DBHandler,
        paid: int | None,
        received: int | None,
        proceeds: int,
        cost: int,
) -> None:
    """https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22150
    The GBP purchase fee goes into cost. Split the crypto exchange fee equally.
    When only one side has a price, that quote values both legs before fees.
    """
    _swap_rule(database)
    date = _ts('2024-07-01')
    _, _, _, sale, _, _ = run_cost_basis(
        database, [
            *make_swap_events(
                _ts('2024-01-01'), spend=(A_GBP, '200'), receive=(A_ETH, '2'), fee=(A_GBP, '4'),
            ),
            *make_swap_events(
                date, spend=(A_ETH, '1'), receive=(A_DAI, '150'), fee=(A_GBP, '6'),
            ),
        ], {(A_ETH, date): paid, (A_DAI, date): received},
        method=CostBasisMethod.UK, main_currency=A_GBP, include_fees_in_cost_basis=True,
    )
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['basis_removed'] == '102'
    assert entry['proceeds'] == str(proceeds)
    assert entry['realized_pnl'] == str(proceeds - 102)
    assert _pool(database) == (1, 102)
    assert _pool(database, A_DAI) == (150, cost)


@pytest.mark.parametrize(
    ('include_crypto', 'taxable'), [(False, True), (True, False), (True, True)],
)
@pytest.mark.parametrize(('fee', 'missing_eth'), [(6, False), (0, False), (6, True)])
def test_uk_token_swap_disposal_settings(
        database: DBHandler,
        include_crypto: bool,
        taxable: bool,
        fee: int,
        missing_eth: bool,
) -> None:
    """Only a taxable token disposal needs its own proceeds quote and shares the fee.
    The receiving token's price is still needed if the payment has no quote.
    """
    _swap_rule(database)
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND, 'uniswap',
        taxable=taxable, count_cost_basis_pnl=taxable,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    date = _ts('2024-07-01')
    disposal = include_crypto and taxable
    requested: list[Asset] = []

    def quote(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        assert timestamp == date
        requested.append(from_asset)
        if from_asset == A_ETH:
            if missing_eth:
                raise NoPriceForGivenTimestamp(from_asset, to_asset, timestamp)
            return Price(FVal(140))
        assert from_asset == A_DAI
        if not disposal and fee == 0:
            raise NoPriceForGivenTimestamp(from_asset, to_asset, timestamp, rate_limited=True)
        return Price(FVal(1))

    ids = run_cost_basis(
        database, [
            *make_swap_events(_ts('2024-01-01'), spend=(A_GBP, '100'), receive=(A_ETH, '1')),
            *make_swap_events(
                date, spend=(A_ETH, '1'), receive=(A_DAI, '150'), counterparty='uniswap',
                fee=(A_GBP, str(fee)) if fee else None,
            ),
            *make_swap_events(_ts('2024-09-01'), spend=(A_DAI, '150'), receive=(A_GBP, '200')),
        ], quote, method=CostBasisMethod.UK, main_currency=A_GBP,
        include_crypto2crypto=include_crypto, include_fees_in_cost_basis=True,
    )
    entries = query_events_cost_basis(database, ids)['entries']
    cost = (150 if missing_eth else 140) + (fee // 2 if disposal else fee)
    gain = 50 - fee // 2 if disposal else 0
    assert entries[str(ids[2])][0]['realized_pnl'] == str(gain)
    assert FVal(entries[str(ids[-2])][0]['basis_removed']).is_close(cost)
    assert FVal(entries[str(ids[-2])][0]['realized_pnl']).is_close(200 - cost)
    assert requested == ([A_ETH, A_DAI] if disposal or missing_eth else [A_ETH])
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready']
    assert FVal(report['total_realized_pnl']).is_close(gain + 200 - cost)


@pytest.mark.parametrize(('disposal', 'purchase', 'within_window'), [
    ('2024-07-01T12:00', '2024-07-31T22:59:59', True),
    ('2024-02-29T12:00', '2024-03-31T00:00', False),
    # Spring forward. The purchase is less than 30 x 24 hours later but on day 31.
    ('2024-03-30T23:30', '2024-04-29T23:00', False),
    # Fall back. This is still day 30 even though more than 31 x 24 hours elapsed.
    ('2024-09-28T23:10', '2024-10-29T23:59:59', True),
])
def test_uk_calendar_days(
        database: DBHandler,
        disposal: str,
        purchase: str,
        within_window: bool,
) -> None:
    """https://www.gov.uk/hmrc-internal-manuals/capital-gains-manual/cg51560"""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    bought, sold, rebought = _ts('2023-01-01'), _ts(disposal), _ts(purchase)
    first, sale, later = run_cost_basis(
        database, [
            make_evm_event(bought, HistoryEventType.RECEIVE),
            make_evm_event(sold, HistoryEventType.SPEND, location_label=TEST_ADDR2),
            make_evm_event(rebought, HistoryEventType.RECEIVE),
        ], {(A_ETH, bought): 5, (A_ETH, sold): 20, (A_ETH, rebought): 12},
        method=CostBasisMethod.UK, main_currency=A_GBP, wallet_based_cost_tracking=True,
        taxfree_after_period=86400,
    )
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['realized_pnl'] == ('8' if within_window else '15')
    assert entry['lots'][0]['lot_id'] == str(later if within_window else first)
    assert entry['lots'][0]['taxable'] is True
    assert _pool(database) == (1, 5 if within_window else 12)
    settings = query_pnl_report_summary(database, HistoryEventFilterQuery.make())['settings']
    assert settings['wallet_based_cost_tracking'] is False
    assert settings['taxfree_after_period'] is None
    with database.conn.read_ctx() as cursor:
        saved = database.get_settings(cursor)
    assert saved.wallet_based_cost_tracking is True
    assert saved.taxfree_after_period == 86400


def test_uk_same_day_beats_earlier_sales(database: DBHandler) -> None:
    """A later disposal has first call on its day's buys. Excess goes to the oldest sale.
    https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22200
    """
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    events = []
    prices = {}
    for date, amount, price in (
        ('2024-01-01', 10, 1),
        ('2024-06-20', -2, 20),
        ('2024-06-23T22:30', -3, 20),
        ('2024-06-23T23:30', 4, 5),  # 00:30 on 24 June in the UK
        ('2024-06-24T11:00', -2, 20),
        ('2024-06-24T14:00', 1, 10),
    ):
        timestamp = _ts(date)
        events.append(make_evm_event(
            timestamp, HistoryEventType.SPEND if amount < 0 else HistoryEventType.RECEIVE,
            str(abs(amount)),
        ))
        prices[A_ETH, timestamp] = price

    opening, oldest, second, earlier, same_day, later = run_cost_basis(
        database, events, prices, method=CostBasisMethod.UK,
    )
    rows = query_events_cost_basis(database, [oldest, second, same_day])['entries']
    assert [rows[str(sale)][0]['basis_removed'] for sale in (oldest, second, same_day)] == [
        '12', '8', '12',
    ]
    used: dict[int, FVal] = {}
    for entries in rows.values():
        for lot in entries[0]['lots']:
            key = int(lot['lot_id'])
            used[key] = used.get(key, ZERO) + FVal(lot['amount'])
    assert used == {opening: 2, earlier: 4, later: 1}
    assert _pool(database) == (8, 8)


def test_uk_backdated_changes(database: DBHandler) -> None:
    """An import, edit or deletion on day 30 must invalidate the sale and its report."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, disposal = _ts('2024-01-01'), _ts('2024-09-28T23:10')
    purchase = _ts('2024-10-29T23:59')
    prices = {(A_ETH, initial): 5, (A_ETH, disposal): 20, (A_ETH, purchase): 12}
    _, sale = run_cost_basis(
        database, [
            make_evm_event(initial, HistoryEventType.RECEIVE, '4'),
            make_evm_event(disposal, HistoryEventType.SPEND, '2'),
        ], prices, method=CostBasisMethod.UK,
    )
    query = HistoryEventFilterQuery.make(to_ts=disposal)
    assert query_realized_pnl(database, query, None)['total_realized_pnl'] == '30'
    history = DBHistoryEvents(database)
    buy = make_evm_event(purchase, HistoryEventType.RECEIVE, '2')
    with database.user_write() as cursor:
        buy.identifier = history.add_history_event(cursor, buy)
        assert buy.identifier is not None

    for expected in ('16', '23', '30'):
        assert query_events_cost_basis(database, [sale])['stale'] == [sale]
        assert query_realized_pnl(database, query, None)['stale'] is True
        run_cost_basis(database, price_map=prices)
        assert query_realized_pnl(database, query, None)['total_realized_pnl'] == expected
        assert query_pnl_report_summary(database, query)['totals']['total_pnl'] == expected
        materialized = query_events_cost_basis(database, [sale])
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [sale]) == materialized
        if expected == '16':
            with database.user_write() as cursor:
                buy.amount = FVal(1)
                history.edit_history_event(cursor, buy, mapping_state=None)
        elif expected == '23':
            with database.user_write() as cursor:
                cursor.execute('DELETE FROM history_events WHERE identifier=?', (buy.identifier,))

    run_cost_basis(database, [make_evm_event(purchase, HistoryEventType.RECEIVE)], prices)
    assert query_realized_pnl(database, query, None)['total_realized_pnl'] == '23'
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(cost_basis_method=CostBasisMethod.FIFO))
    assert query_events_cost_basis(database, [sale])['stale'] == [sale]
    run_cost_basis(database, price_map=prices)
    assert query_realized_pnl(database, query, None)['total_realized_pnl'] == '30'
    run_cost_basis(database, price_map=prices, method=CostBasisMethod.UK)
    assert query_realized_pnl(database, query, None)['total_realized_pnl'] == '23'


@patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1)
def test_uk_daily_checkpoint_with_reserved_purchase(database: DBHandler) -> None:
    """The Jan 10 sale already owns one Jan 25 unit when replay begins after Jan 10."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    bought, sold, second, restart, rebought, new = (
        _ts(date) for date in (
            '2024-01-01', '2024-01-10', '2024-01-10T12:00',
            '2024-01-15', '2024-01-25', '2024-02-20',
        )
    )
    prices = {
        (A_ETH, bought): 5, (A_ETH, sold): 20, (A_DAI, second): 1,
        (A_DAI, restart): 1, (A_ETH, rebought): 12, (A_ETH, new): 20,
    }
    ids = run_cost_basis(
        database, [
            make_evm_event(bought, HistoryEventType.RECEIVE, '2'),
            make_evm_event(sold, HistoryEventType.SPEND),
            make_evm_event(second, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(restart, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(rebought, HistoryEventType.RECEIVE, '2'),
        ], prices, method=CostBasisMethod.UK,
    )
    assert _pool(database) == (3, 22)
    with database.conn.read_ctx() as cursor:
        states = dict(cursor.execute('SELECT timestamp, state FROM cost_basis_checkpoints'))
    assert second * 1000 not in states
    assert json.loads(states[restart * 1000])['uk_reserved'] == {str(ids[4]): '1'}
    with database.user_write() as cursor:
        sale_id = DBHistoryEvents(database).add_history_event(
            cursor, make_evm_event(new, HistoryEventType.SPEND, '3'),
        )
        assert sale_id is not None
    _replay_from(database, prices, restart)
    assert _pool(database) == (0, 0)
    incremental = query_events_cost_basis(database, [*ids, sale_id])
    assert FVal(incremental['entries'][str(sale_id)][0]['basis_removed']).is_close(22)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [*ids, sale_id]) == incremental


def test_uk_transfer_with_opening_holding(database: DBHandler) -> None:
    """A same-day match is still held by the owner until it is disposed of."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, purchase, move, disposal = (
        _ts(date) for date in (
            '2024-01-01', '2024-03-01T10:00', '2024-03-01T11:00', '2024-03-01T12:00',
        )
    )
    old, new, transfer, sale = run_cost_basis(
        database, [
            make_evm_event(initial, HistoryEventType.RECEIVE),
            make_evm_event(purchase, HistoryEventType.RECEIVE, '2'),
            make_evm_event(move, HistoryEventType.TRANSFER, '3', address=TEST_ADDR2),
            make_evm_event(disposal, HistoryEventType.SPEND, '2', location_label=TEST_ADDR2),
        ], {(A_ETH, initial): 5, (A_ETH, purchase): 12, (A_ETH, disposal): 20},
        method=CostBasisMethod.UK, wallet_based_cost_tracking=True,
    )
    entries = query_events_cost_basis(database, [transfer, sale])['entries']
    moved = next(row for row in entries[str(transfer)] if row['direction'] == 'spend')
    assert {lot['lot_id'] for lot in moved['lots']} == {str(old), str(new)}
    assert moved['basis_removed'] == '29'
    assert moved['realized_pnl'] == '0'
    assert entries[str(sale)][0]['basis_removed'] == '24'
    assert _pool(database) == (1, 5)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['total'] == 0


def test_uk_exact_matches_at_different_scales(database: DBHandler) -> None:
    """A small sale shares the day with a much larger one. Both have exact matches."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    large, small, first, second = (
        _ts(date) for date in (
            '2024-01-01', '2024-01-01T12:00', '2024-01-02', '2024-01-02T12:00',
        )
    )
    sale, tiny_sale, buy, tiny_buy = run_cost_basis(
        database, [
            make_evm_event(large, HistoryEventType.SPEND),
            make_evm_event(small, HistoryEventType.SPEND, '1e-82'),
            make_evm_event(first, HistoryEventType.RECEIVE),
            make_evm_event(second, HistoryEventType.RECEIVE, '1e-82'),
        ], {(A_ETH, large): 2, (A_ETH, small): 2, (A_ETH, first): 1, (A_ETH, second): 1},
        method=CostBasisMethod.UK,
    )
    entries = query_events_cost_basis(database, [sale, tiny_sale])['entries']
    assert entries[str(sale)][0]['lots'][0]['lot_id'] == str(buy)
    assert entries[str(tiny_sale)][0]['lots'][0]['lot_id'] == str(tiny_buy)
    assert FVal(entries[str(tiny_sale)][0]['basis_removed']) == FVal('1e-82')
    assert _pool(database) == (0, 0)


def test_uk_price_retry_preserves_replay_window(database: DBHandler) -> None:
    """Do not publish partial matches or compound the lookback when a price times out."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, disposal, purchase = _ts('2023-09-01'), _ts('2024-01-10'), _ts('2024-01-31')
    prices = {(A_ETH, initial): 5, (A_ETH, disposal): 20, (A_ETH, purchase): 12}
    _, sale = run_cost_basis(
        database, [
            make_evm_event(initial, HistoryEventType.RECEIVE),
            make_evm_event(disposal, HistoryEventType.SPEND),
        ], prices, method=CostBasisMethod.UK,
    )
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            cursor, make_evm_event(purchase, HistoryEventType.RECEIVE),
        )

    def quote(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == purchase:
            raise NoPriceForGivenTimestamp(from_asset, to_asset, timestamp, rate_limited=True)
        return Price(FVal(prices[from_asset, timestamp]))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = quote
        for _ in range(2):
            assert process_cost_basis(database, database.msg_aggregator) is False
            assert query_events_cost_basis(database, [sale])['stale'] == [sale]
            with database.conn.read_ctx() as cursor:
                assert get_unprocessed_from_ts(cursor, database) == _ts('2024-01-01') * 1000
                assert cursor.execute(
                    'SELECT realized_pnl FROM event_cost_basis WHERE event_identifier=?', (sale,),
                ).fetchone() == ('15',)

    run_cost_basis(database, price_map=prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['realized_pnl'] == '8'


def _stake_grt(date: str, amount: str, subtype: HistoryEventSubType) -> EvmEvent:
    return make_evm_event(
        _ts(date), HistoryEventType.STAKING, amount, subtype, asset=A_GRT,
        counterparty=CPT_THEGRAPH,
    )


@pytest.mark.parametrize('stake_before_purchase', [True, False])
def test_uk_stake_return_before_same_day_sale(
        database: DBHandler,
        stake_before_purchase: bool,
) -> None:
    """Returning principal neither dilutes the day's purchase nor creates missing units."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    opening, buy, first, second = (
        _ts(date) for date in ('2024-01-01', '2024-03-01T10:00', '2024-03-01T12:00', '2024-03-02')
    )
    principal = '1' if stake_before_purchase else '3'
    events = [
        make_evm_event(opening, HistoryEventType.RECEIVE, asset=A_GRT),
        make_evm_event(buy, HistoryEventType.RECEIVE, '2', asset=A_GRT),
        _stake_grt('2024-03-01T11:00', principal, HistoryEventSubType.REMOVE_ASSET),
        make_evm_event(first, HistoryEventType.SPEND, '2', asset=A_GRT),
        make_evm_event(second, HistoryEventType.SPEND, asset=A_GRT),
    ]
    events.insert(1 if stake_before_purchase else 2, _stake_grt(
        '2024-01-02' if stake_before_purchase else '2024-03-01T10:30',
        principal, HistoryEventSubType.DEPOSIT_ASSET,
    ))
    ids = run_cost_basis(
        database, events, {
            (A_GRT, opening): 5, (A_GRT, buy): 12, (A_GRT, first): 20, (A_GRT, second): 20,
        }, method=CostBasisMethod.UK, main_currency=A_GBP, auto_create_profit_events=False,
    )
    entries = query_events_cost_basis(database, ids)['entries']
    assert entries[str(ids[-2])][0]['basis_removed'] == '24'
    assert entries[str(ids[-1])][0]['basis_removed'] == '5'
    assert _pool(database, A_GRT) == (0, 0)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['total'] == 0


@pytest.mark.parametrize('split', [True, False])
def test_uk_match_only_staking_reward(database: DBHandler, split: bool) -> None:
    """Of three withdrawn units, only the one earned can match a prior sale."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    opening, sale, withdrawal = _ts('2024-01-01'), _ts('2024-02-27'), _ts('2024-03-01')
    events = [
        make_evm_event(opening, HistoryEventType.RECEIVE, '4', asset=A_GRT),
        _stake_grt('2024-01-02', '2', HistoryEventSubType.DEPOSIT_ASSET),
        make_evm_event(sale, HistoryEventType.SPEND, '2', asset=A_GRT),
        _stake_grt('2024-03-01', '2' if split else '3', HistoryEventSubType.REMOVE_ASSET),
    ]
    if split:
        events.append(make_evm_event(
            withdrawal, HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.REWARD,
            asset=A_GRT, counterparty=CPT_THEGRAPH,
        ))
    ids = run_cost_basis(
        database, events, {(A_GRT, opening): 5, (A_GRT, sale): 20, (A_GRT, withdrawal): 12},
        method=CostBasisMethod.UK, main_currency=A_GBP, auto_create_profit_events=False,
    )
    entries = query_events_cost_basis(database, ids)['entries']
    assert entries[str(ids[2])][0]['basis_removed'] == '17'
    assert entries[str(ids[2])][0]['realized_pnl'] == '23'
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '35'  # £23 gain plus £12 reward income.
    assert _pool(database, A_GRT) == (3, 15)


def _validator_deposit(timestamp: Timestamp) -> EthDepositEvent:
    return EthDepositEvent(
        tx_ref=make_evm_tx_hash(), validator_index=42, sequence_index=0,
        timestamp=TimestampMS(timestamp * 1000), amount=FVal(32), depositor=TEST_ADDR1,
    )


def test_uk_match_validator_exit_reward(database: DBHandler) -> None:
    """The reward on exit is a new acquisition even when returned with principal."""
    add_eth2_validators(database)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    opening, deposit, sale, withdrawal = (
        _ts(date) for date in ('2024-01-01', '2024-01-03', '2024-02-27', '2024-03-01')
    )
    _, _, sold, exited = run_cost_basis(
        database, [
            make_evm_event(opening, HistoryEventType.RECEIVE, '33'),
            _validator_deposit(deposit),
            make_evm_event(sale, HistoryEventType.SPEND),
            EthWithdrawalEvent(
                validator_index=42, timestamp=TimestampMS(withdrawal * 1000),
                amount=FVal(33), withdrawal_address=TEST_ADDR1, is_exit=True,
            ),
        ], {(A_ETH, opening): 5, (A_ETH, deposit): 10, (A_ETH, sale): 20, (A_ETH, withdrawal): 12},
        method=CostBasisMethod.UK, main_currency=A_GBP,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    row = query_events_cost_basis(database, [sold])['entries'][str(sold)][0]
    assert row['basis_removed'] == '12'
    assert row['realized_pnl'] == '8'
    assert row['lots'][0]['lot_id'] == str(exited)
    assert _pool(database) == (33, 165)


def test_uk_validator_principal_remains_in_owner_pool(database: DBHandler) -> None:
    """A self-staked validator changes custody, not the owner's Section 104 average."""
    add_eth2_validators(database)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    opening, deposit, purchase, sale = (
        _ts(date) for date in ('2024-01-01', '2024-01-03', '2024-02-27', '2024-03-01')
    )
    ids = run_cost_basis(
        database, [
            make_evm_event(opening, HistoryEventType.RECEIVE, '32'),
            _validator_deposit(deposit),
            make_evm_event(purchase, HistoryEventType.RECEIVE, '8'),
            make_evm_event(sale, HistoryEventType.SPEND),
        ], {
            (A_ETH, opening): 1000, (A_ETH, deposit): 1000, (A_ETH, purchase): 2000,
            (A_ETH, sale): 2500,
        }, method=CostBasisMethod.UK, main_currency=A_GBP, treat_eth2_as_eth=True,
    )
    row = query_events_cost_basis(database, ids)['entries'][str(ids[-1])][0]
    assert row['basis_removed'] == '1200'
    assert row['realized_pnl'] == '1300'
    assert row['basis_remaining'] == '46800'
    assert _pool(database) == (39, 46800)


@pytest.mark.parametrize('remaining', [0, 1])
@patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1)
def test_uk_fork_inherits_only_physical_holdings(database: DBHandler, remaining: int) -> None:
    """A sale before the DAO fork can match a repurchase after the fork."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    opening, sale, restart, repurchase, buy, disposal = (
        _ts(f'2016-{date}') for date in (
            '03-01', '07-19', '07-19T23:00', '07-21', '08-30', '10-01',
        )
    )
    prices = {
        (A_ETH, opening): 5, (A_ETH, sale): 20, (A_DAI, restart): 1,
        (A_ETH, repurchase): 12, (A_ETC, buy): 30, (A_ETC, disposal): 40,
    }
    ids = run_cost_basis(
        database, [
            make_evm_event(opening, HistoryEventType.RECEIVE, str(remaining + 1)),
            make_evm_event(sale, HistoryEventType.SPEND),
            make_evm_event(restart, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(repurchase, HistoryEventType.RECEIVE),
            make_evm_event(buy, HistoryEventType.RECEIVE, asset=A_ETC),
            make_evm_event(disposal, HistoryEventType.SPEND, str(remaining + 1), asset=A_ETC),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP,
    )
    full = query_events_cost_basis(database, ids)
    assert full['entries'][str(ids[1])][0]['basis_removed'] == '12'
    assert full['entries'][str(ids[-1])][0]['basis_removed'] == str(30 + remaining * 5)
    assert _pool(database, A_ETC) == (0, 0)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(_ts('2016-08-19') * 1000))
    _replay_from(database, prices, restart)  # Midnight BST, before the DAO fork.
    assert query_events_cost_basis(database, ids) == full
    assert _pool(database, A_ETC) == (0, 0)


def test_uk_out_of_range_timestamp(database: DBHandler) -> None:
    """An accepted timestamp past year 9999 must not block reading earlier results."""
    add_nontaxable_receive_rule(database)
    opening, future = _ts('2024-01-01'), Timestamp(253402300800)
    ids = run_cost_basis(
        database, [make_evm_event(opening, HistoryEventType.RECEIVE)], {(A_ETH, opening): 5},
        method=CostBasisMethod.UK,
    )
    before = query_events_cost_basis(database, ids)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            cursor, make_evm_event(future, HistoryEventType.RECEIVE),
        )
    assert query_events_cost_basis(database, ids) == before
    run_cost_basis(database, price_map={(A_ETH, future): 12})
    assert _pool(database) == (2, 17)


@pytest.mark.parametrize('repurchase', [False, True])
def test_uk_same_day_purchase_before_conversion(database: DBHandler, repurchase: bool) -> None:
    """A later basis transfer from a different asset must not dilute a same-day purchase."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    opening, purchase, transfer, sale = (
        _ts(date) for date in (
            '2024-01-01', '2024-03-01T10:00', '2024-03-01T11:00', '2024-03-01T12:00',
        )
    )
    sold, rebought = _ts('2024-02-10'), _ts('2024-02-15')
    events = [make_evm_event(opening, HistoryEventType.RECEIVE, '2')]
    if repurchase:
        events.extend((
            make_evm_event(sold, HistoryEventType.SPEND, '2'),
            make_evm_event(rebought, HistoryEventType.RECEIVE, '2'),
        ))
    ids = run_cost_basis(
        database, [
            *events,
            make_evm_event(purchase, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(
                transfer, HistoryEventType.DEPOSIT, '2', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ),
            make_evm_event(
                transfer, HistoryEventType.RECEIVE, '2', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_DAI, tx_ref=tx_ref, sequence_index=1,
            ),
            make_evm_event(sale, HistoryEventType.SPEND, asset=A_DAI),
        ], {
            (A_ETH, opening): 5, (A_ETH, sold): 20, (A_ETH, rebought): 8,
            (A_DAI, purchase): 12, (A_DAI, sale): 20,
        },
        method=CostBasisMethod.UK, main_currency=A_GBP,
    )
    row = query_events_cost_basis(database, ids)['entries'][str(ids[-1])][0]
    assert row['basis_removed'] == '12'
    assert row['lots'][0]['lot_id'] == str(ids[-4])
    assert _pool(database, A_DAI) == (2, 10)


@pytest.mark.parametrize(('opening_asset', 'purchased', 'wrapped'), [
    (A_ETH, '2', '1'), (A_ETH, '2', '2'), (A_ETH, '2', '3'),
    (A_WETH, '1', '1'), (A_WETH, '2', '1'), (A_WETH, '2', '2'),
])
@pytest.mark.parametrize('shares', ['1', '8'])
@pytest.mark.parametrize('protocol', [None, 'curve'])
def test_uk_wrapping_reserved_units(
        database: DBHandler,
        opening_asset: Asset,
        purchased: str,
        wrapped: str,
        shares: str,
        protocol: str | None,
) -> None:
    """Only the opening ETH or WETH belongs to Section 104 as the direct matches move."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, protocol,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    initial, buy, wrap, redeem, sell, final = (
        _ts(date) for date in (
            '2024-01-01', '2024-03-01T10:00', '2024-03-01T11:00',
            '2024-03-01T11:30', '2024-03-01T12:00', '2024-04-15',
        )
    )
    deposit, withdrawal = make_evm_tx_hash(), make_evm_tx_hash()
    *_, sale, last = run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE, asset=opening_asset),
        make_evm_event(buy, HistoryEventType.RECEIVE, purchased),
        make_evm_event(
            wrap, HistoryEventType.DEPOSIT, wrapped, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            tx_ref=deposit, counterparty=protocol,
        ),
        make_evm_event(
            wrap, HistoryEventType.RECEIVE, shares, HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_WETH, tx_ref=deposit, sequence_index=1, counterparty=protocol,
        ),
        make_evm_event(
            redeem, HistoryEventType.SPEND, shares, HistoryEventSubType.RETURN_WRAPPED,
            asset=A_WETH, tx_ref=withdrawal, counterparty=protocol,
        ),
        make_evm_event(
            redeem, HistoryEventType.WITHDRAWAL, wrapped, HistoryEventSubType.REDEEM_WRAPPED,
            tx_ref=withdrawal, sequence_index=1, counterparty=protocol,
        ),
        make_evm_event(sell, HistoryEventType.SPEND, purchased),
        make_evm_event(final, HistoryEventType.SPEND, asset=opening_asset),
    ], {
        (opening_asset, initial): 5, (A_ETH, buy): 12, (A_ETH, sell): 20,
        (opening_asset, final): 20,
    }, method=CostBasisMethod.UK, main_currency=A_GBP)
    entries = query_events_cost_basis(database, [sale, last])['entries']
    assert entries[str(sale)][0]['basis_removed'] == str(12 * int(purchased))
    assert FVal(entries[str(last)][0]['basis_removed']).is_close(5, max_diff='1e-70')
    assert _pool(database) == _pool(database, A_WETH) == (0, 0)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['open_issues_count'] == 0


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('prior_quote', [None, 10])
def test_uk_reprice_earlier_match(
        database: DBHandler,
        interval: int,
        prior_quote: int | None,
) -> None:
    """A price recovered during replay must update the matched sale before the replay window."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, sale, checkpoint, purchase, later = (
        _ts(date) for date in (
            '2024-01-01', '2024-01-10', '2024-01-15', '2024-01-25', '2024-02-20',
        )
    )
    prices = {
        (A_ETH, initial): 5, (A_ETH, sale): 20, (A_DAI, checkpoint): 1,
        (A_ETH, purchase): prior_quote, (A_DAI, later): 1,
    }
    query = HistoryEventFilterQuery.make(to_ts=sale)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, sold, _, bought = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE),
            make_evm_event(sale, HistoryEventType.SPEND),
            make_evm_event(checkpoint, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(purchase, HistoryEventType.RECEIVE),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        assert query_realized_pnl(database, query, None)['report_readiness'][
            'open_issues_count'
        ] == int(prior_quote is None)
        prices[A_ETH, purchase] = 12
        run_cost_basis(database, [
            make_evm_event(later, HistoryEventType.RECEIVE, asset=A_DAI),
        ], prices)
    entries = query_events_cost_basis(database, [sold, bought])['entries']
    assert entries[str(bought)][0]['basis_per_unit'] == '12'
    assert entries[str(sold)][0]['basis_removed'] == '12'
    report = query_realized_pnl(database, query, None)
    assert report['total_realized_pnl'] == '8'
    assert report['report_readiness']['open_issues_count'] == 0


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('matched_transfer', [False, True])
def test_uk_reprice_day_across_replay_boundary(
        database: DBHandler,
        interval: int,
        matched_transfer: bool,
) -> None:
    """A group or matched transfer pulls replay back to 23:58 BST on June 21.
    The sale points at the first purchase that London day, on June 20 in UTC.
    """
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, sale, checkpoint, first, before, second, after, later = (
        _ts(date) for date in (
            '2024-06-01', '2024-06-10', '2024-06-15', '2024-06-20T23:30',
            '2024-06-21T22:58', '2024-06-21T22:59', '2024-06-21T23:01', '2024-07-22',
        )
    )
    prices = {
        (A_ETH, initial): 5, (A_ETH, sale): 20, (A_DAI, checkpoint): 1,
        (A_ETH, first): 10, (A_DAI, before): 1, (A_DAI, after): 1, (A_DAI, later): 1,
    }
    tx = make_evm_tx_hash()
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        outgoing = history.add_history_event(cursor, make_evm_event(
            before, HistoryEventType.SPEND, asset=A_DAI, tx_ref=tx,
        ))
        if matched_transfer:
            incoming = history.add_history_event(cursor, AssetMovement(
                timestamp=TimestampMS(after * 1000), location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE, asset=A_DAI, amount=FVal(1),
            ))
            cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (incoming, outgoing, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )
        else:
            history.add_history_event(cursor, make_evm_event(
                after, HistoryEventType.RECEIVE, asset=A_DAI, tx_ref=tx, sequence_index=1,
            ))

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE),
            make_evm_event(sale, HistoryEventType.SPEND),
            make_evm_event(checkpoint, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(first, HistoryEventType.RECEIVE),
            make_evm_event(second, HistoryEventType.RECEIVE),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        assert query_events_cost_basis(database, ids)['entries'][str(ids[1])][0][
            'basis_removed'
        ] == '5'
        prices[A_ETH, second] = 20
        run_cost_basis(database, [
            make_evm_event(later, HistoryEventType.RECEIVE, asset=A_DAI),
        ], prices)
        incremental = query_events_cost_basis(database, ids)
        assert incremental['entries'][str(ids[1])][0]['basis_removed'] == '15'
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, ids) == incremental


@pytest.mark.parametrize('other_wallet', [False, True])
def test_uk_cross_wallet_readiness(database: DBHandler, other_wallet: bool) -> None:
    """A matched purchase's missing quote affects the selling wallet exactly once."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, sale, purchase = _ts('2024-01-01'), _ts('2024-04-04'), _ts('2024-04-10')
    run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE),
        make_evm_event(sale, HistoryEventType.SPEND),
        make_evm_event(
            purchase, HistoryEventType.RECEIVE,
            location_label=TEST_ADDR2 if other_wallet else TEST_ADDR1,
        ),
    ], {(A_ETH, initial): 5, (A_ETH, sale): 20}, method=CostBasisMethod.UK)
    for end in (sale, purchase, None):
        query = HistoryEventFilterQuery.make(
            from_ts=sale, to_ts=end, location_labels=[TEST_ADDR1],
        )
        health = query_pnl_report_summary(database, query)['health']
        assert health['open_data_issues']['total'] == 1
        readiness = query_realized_pnl(database, query, None)['report_readiness']
        assert readiness['open_issues_by_kind'] == {'missing_price': 1}
        assert readiness['ready'] is False


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.SWAP, TxAccountingTreatment.LIQUIDITY_POOL,
])
@pytest.mark.parametrize('fee', [False, True])
def test_uk_liquidity_token_exchange(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        fee: bool,
) -> None:
    """HMRC CRYPTO61674, retaining fractional sterling. Also test redemption and shared fees.

    https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto61674
    https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22150
    """
    add_nontaxable_receive_rule(database)
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(database, kind, subtype, 'curve', accounting_treatment=treatment)
    initial, join, redeem = _ts('2024-01-01'), _ts('2024-06-01'), _ts('2024-08-01')
    events = [
        make_evm_event(initial, HistoryEventType.RECEIVE, '100', asset=asset)
        for asset in (A_DAI, A_USDC)
    ]
    for timestamp, legs in (
        (join, (
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, '10', A_DAI),
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, '5', A_USDC),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, '1', A_3CRV),
        )),
        (redeem, (
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, '1', A_3CRV),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, '10', A_DAI),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, '5', A_USDC),
        )),
    ):
        tx = make_evm_tx_hash()
        events.extend(make_evm_event(
            timestamp, kind, quantity, subtype, asset=asset, tx_ref=tx,
            sequence_index=idx, counterparty='curve',
        ) for idx, (kind, subtype, quantity, asset) in enumerate(legs))
        if fee:
            events.append(make_evm_event(
                timestamp, HistoryEventType.SPEND, '2', HistoryEventSubType.FEE, asset=A_DAI,
                tx_ref=tx, sequence_index=3, counterparty='curve',
            ))
    ids = run_cost_basis(database, events, {
        (A_DAI, initial): 1, (A_USDC, initial): '0.5',
        (A_DAI, join): 1, (A_USDC, join): '0.6', (A_3CRV, join): 15,
        (A_DAI, redeem): 1, (A_USDC, redeem): 2, (A_3CRV, redeem): 18,
    }, method=CostBasisMethod.UK, main_currency=A_GBP, include_fees_in_cost_basis=True)
    entries = query_events_cost_basis(database, ids)['entries']
    first, second, mint = (entries[str(idx)][0] for idx in ids[2:5])
    assert first['basis_removed'] == '10'
    assert second['basis_removed'] == '2.5'
    net = 15 - int(fee)
    assert FVal(first['proceeds']).is_close(FVal(net * 10) / 13, max_diff='1e-70')
    assert FVal(first['proceeds']) + FVal(second['proceeds']) == net
    assert mint['basis_per_unit'] == str(13 + int(fee))
    start = 5 + int(fee)
    burn, left, right = (entries[str(idx)][0] for idx in ids[start:start + 3])
    assert burn['proceeds'] == str(20 - int(fee))
    assert FVal(left['basis_per_unit']) * 10 + FVal(right['basis_per_unit']) * 5 == 18 + int(fee)


@pytest.mark.parametrize(('kind', 'subtype'), [
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
    (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.RECEIVE),
])
@pytest.mark.parametrize('days', [0, 3])
def test_uk_undated_transfer(
        database: DBHandler,
        kind: HistoryEventType,
        subtype: HistoryEventSubType,
        days: int,
) -> None:
    """An arrival changes custody but cannot date a same-day or 30-day acquisition."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, sale, final = _ts('2024-01-01'), _ts('2024-02-01'), _ts('2024-04-01')
    arrival = _ts(f'2024-02-0{days + 1}T12:00')
    _, sold, _, last = run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE),
        make_evm_event(sale, HistoryEventType.SPEND),
        make_evm_event(arrival, kind, event_subtype=subtype),
        make_evm_event(final, HistoryEventType.SPEND),
    ], {
        (A_ETH, initial): 5, (A_ETH, sale): 20, (A_ETH, arrival): 12, (A_ETH, final): 20,
    }, method=CostBasisMethod.UK, main_currency=A_GBP)
    rows = query_events_cost_basis(database, [sold, last])['entries']
    assert rows[str(sold)][0]['basis_removed'] == '5'
    assert rows[str(last)][0]['basis_removed'] == '12'
    assert _pool(database) == (0, 0)


def _curve_purchase(when: Timestamp, redeem: bool = False) -> list[EvmEvent]:
    tx = make_evm_tx_hash()
    legs = (
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, '1', A_3CRV),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, '7', A_DAI),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, '5', A_USDC),
    ) if redeem else (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, '7', A_DAI),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, '5', A_USDC),
        (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, '1', A_3CRV),
    )
    return [
        make_evm_event(
            when, kind, amount, subtype, asset=asset, tx_ref=tx, sequence_index=i,
            counterparty='curve',
        ) for i, (kind, subtype, amount, asset) in enumerate(legs)
    ]


def _curve_matching_rules(database: DBHandler) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, 'curve',
        accounting_treatment=TxAccountingTreatment.SWAP,
    )


def _check_pending_sale(
        database: DBHandler,
        tmp_path: Path,
        asset: Asset,
        sale: Timestamp,
        sold: int,
        missing: int,
        affected: bool,
        missing_basis: bool = False,
) -> None:
    query = HistoryEventFilterQuery.make(from_ts=sale, to_ts=sale, assets=(asset,))
    report = query_realized_pnl(database, query, None)
    expected_issues = {'missing_price': 1} if affected else {}
    if missing_basis:
        expected_issues['missing_cost_basis'] = 1
    assert report['report_readiness']['ready'] == (len(expected_issues) == 0)
    assert report['report_readiness']['open_issues_by_kind'] == expected_issues
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, query, price_dependencies=dependencies,
    )) == len(expected_issues)
    assert dependencies.impact(missing) == ({
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
    } if affected else None)
    _check_pending_csv(database, tmp_path, query, affected)


def _check_pending_csv(
        database: DBHandler,
        tmp_path: Path,
        query: HistoryEventFilterQuery,
        affected: bool,
) -> None:
    exported = export_pnl_report(
        database=database, filter_query=query, directory_path=tmp_path,
        files=(PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
    )
    assert len(exported.paths) == 2
    for path in exported.paths:
        with path.open(encoding='utf-8') as file:
            assert {row['basis_status'] for row in csv.DictReader(file)} == {
                'provisional_pool' if affected else '',
            }


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('opening', 'existing', 'join_date', 'affected', 'basis'), [
    (False, '0', '2024-01-24', True, '12'),  # No lot at all until the missing quote arrives.
    (True, '0', '2024-01-24', True, '12'),
    (True, '0.5', '2024-01-24', True, '10'),
    (True, '1', '2024-01-24', False, '8'),  # Already fully matched on an earlier day.
    (True, '0', '2024-02-09', True, '12'),  # Day 30.
    (True, '0', '2024-02-10', False, '5'),  # Day 31.
])
def test_uk_new_matching_receipt(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        opening: bool,
        existing: str,
        join_date: str,
        affected: bool,
        basis: str,
) -> None:
    """A missing leg can suppress a whole acquisition. Retry must revisit retained sales
    even when they had no match or already reserved part of another receipt.
    """
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, 'curve',
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    initial, sale, purchase, checkpoint, join, later = (
        _ts(date) for date in (
            '2024-01-01', '2024-01-10', '2024-01-12', '2024-01-15', join_date, '2024-02-20',
        )
    )
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1,
        (A_3CRV, sale): 20, (A_3CRV, purchase): 8, (A_DAI, checkpoint): 1,
        (A_DAI, join): 1, (A_3CRV, join): 12, (A_DAI, later): 1,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(database, [
            *([make_evm_event(initial, HistoryEventType.RECEIVE, asset=A_3CRV)]
              if opening else []),
            make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
            make_evm_event(initial, HistoryEventType.RECEIVE, '5', asset=A_USDC),
            make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV),
            *([make_evm_event(purchase, HistoryEventType.RECEIVE, existing, asset=A_3CRV)]
              if existing != '0' else []),
            make_evm_event(checkpoint, HistoryEventType.RECEIVE, asset=A_DAI),
            *_curve_purchase(join),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        assert str(ids[-1]) not in query_events_cost_basis(database, ids)['entries']
        sold = ids[3 if opening else 2]
        query = HistoryEventFilterQuery.make(from_ts=sale, to_ts=sale)
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['ready'] is not affected
        expected_issues = {'missing_price': 1} if affected else {}
        if not opening:
            expected_issues['missing_cost_basis'] = 1
        assert report['report_readiness']['open_issues_by_kind'] == expected_issues
        _check_pending_sale(
            database, tmp_path, A_3CRV, sale, sold, ids[-2], affected, missing_basis=not opening,
        )

        # A retry can recover the USDC quote but lose the DAI quote. The receipt
        # stays absent and the retained sale must still point to the open issue.
        prices[A_USDC, join] = 1
        del prices[A_DAI, join]
        run_cost_basis(database, [
            make_evm_event(later, HistoryEventType.RECEIVE, asset=A_DAI),
        ], prices)
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['open_issues_by_kind'] == expected_issues
        retry = Timestamp(later + 1)
        prices[A_DAI, join] = prices[A_DAI, retry] = 1
        run_cost_basis(database, [
            make_evm_event(retry, HistoryEventType.RECEIVE, asset=A_DAI),
        ], prices)
        incremental = query_events_cost_basis(database, ids)
        assert incremental['entries'][str(sold)][0]['basis_removed'] == basis
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['ready']
        assert report['total_realized_pnl'] == str(20 - FVal(basis))
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, ids) == incremental


@patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1)
@pytest.mark.parametrize(('dates', 'later', 'expected'), [
    (['01-10', '01-17'], [8], ['12', '8']),
    (['01-10', '01-27'], [8], ['12', '5.75']),  # Released £8 receipt enters the pool.
    (['01-10', '01-17', '01-19'], [8, 9], ['12', '8', '9']),
    (['01-25'], [], ['6.75']),  # £15 plus £12 across four Section 104 units.
    (['02-24'], [], ['6.75']),  # An earlier purchase can matter beyond 30 days.
])
def test_uk_unpriced_purchase(
        database: DBHandler,
        tmp_path: Path,
        dates: list[str],
        later: list[int],
        expected: list[str],
) -> None:
    """A missing purchase can release a chain of reservations or enter the holding."""
    _curve_matching_rules(database)
    initial, join = _ts('2024-01-01'), _ts('2024-01-24')
    sales = [_ts(f'2024-{day}') for day in dates]
    purchases = [_ts(f'2024-01-{26 + i}') for i in range(len(later))]
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1, (A_DAI, join): 1,
        (A_3CRV, join): 12, **{(A_3CRV, sale): 20 for sale in sales},
        **{(A_3CRV, ts): cost for ts, cost in zip(purchases, later, strict=True)},
    }
    _, _, _, _, missing, _, *sold = run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE, '3', asset=A_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, '5', asset=A_USDC),
        *_curve_purchase(join),
        *(make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV) for sale in sales),
    ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
    if later:
        run_cost_basis(database, [
            make_evm_event(ts, HistoryEventType.RECEIVE, asset=A_3CRV) for ts in purchases
        ], prices)
    entries = query_events_cost_basis(database, sold)['entries']
    assert entries[str(sold[-1])][0]['basis_removed'] == '5'
    for ts, event_id in zip(sales, sold, strict=True):
        _check_pending_sale(database, tmp_path, A_3CRV, ts, event_id, missing, True)

    prices[A_USDC, join] = 1
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(join * 1000))
    # The 30-day lookback reaches before the first purchase, even with daily checkpoints.
    restored: list[TimestampMS] = []
    run_cost_basis(database, price_map=prices, on_checkpoint_restored=restored.append)
    assert restored == []
    repaired = query_events_cost_basis(database, sold)['entries']
    assert [repaired[str(sale)][0]['basis_removed'] for sale in sold] == expected
    _check_pending_sale(database, tmp_path, A_3CRV, sales[-1], sold[-1], missing, False)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, sold)['entries'] == repaired


@pytest.mark.parametrize('redeem', [False, True])
@pytest.mark.parametrize(('taxable', 'include_crypto', 'treatment'), [
    (True, False, TxAccountingTreatment.SWAP),
    (False, True, TxAccountingTreatment.SWAP),
    (False, True, TxAccountingTreatment.LIQUIDITY_POOL),
])
def test_uk_unpriced_swap(
        database: DBHandler,
        tmp_path: Path,
        redeem: bool,
        taxable: bool,
        include_crypto: bool,
        treatment: TxAccountingTreatment,
) -> None:
    """A SWAP receipt is an acquisition even when its funding disposal isn't taxed."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    operation = _curve_purchase(join := _ts('2024-01-24'), redeem)
    add_accounting_rule(
        database, operation[0].event_type, operation[0].event_subtype, 'curve',
        taxable=taxable, accounting_treatment=treatment,
    )
    initial, sale = _ts('2024-01-01'), _ts('2024-01-10')
    asset = A_DAI if redeem else A_3CRV
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 5, (A_USDC, initial): 1,
        (asset, sale): 20, (A_DAI, join): 1, (A_3CRV, join): 12,
    }
    _, _, _, sold, *legs = run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE, asset=A_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, '5', asset=A_USDC),
        make_evm_event(sale, HistoryEventType.SPEND, asset=asset),
        *operation,
    ], prices, method=CostBasisMethod.UK, main_currency=A_GBP,
        include_crypto2crypto=include_crypto,
    )
    affected = treatment == TxAccountingTreatment.SWAP
    _check_pending_sale(database, tmp_path, asset, sale, sold, legs[2 if redeem else 1], affected)
    prices[A_USDC, join] = 1
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(join * 1000))
    run_cost_basis(database, price_map=prices)
    repaired = query_events_cost_basis(database, [sold])
    assert repaired['entries'][str(sold)][0]['basis_removed'] == (
        ('1' if redeem else '12') if affected else '5'
    )
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sold]) == repaired


@pytest.mark.parametrize('interval', [1, 10000])
def test_uk_unpriced_purchase_pool_lifetime(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
) -> None:
    """An unresolved holding survives replay, but cannot contaminate a fresh holding."""
    _curve_matching_rules(database)
    initial, join, sale, empty, new, final = (
        _ts(f'2024-{day}') for day in ('01-01', '01-24', '03-01', '03-15', '05-01', '07-01')
    )
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1, (A_DAI, join): 1,
        (A_3CRV, join): 12, (A_3CRV, sale): 20, (A_3CRV, empty): 20,
        (A_3CRV, new): 23, (A_3CRV, final): 27,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, missing, _ = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE, '3', asset=A_3CRV),
            make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
            make_evm_event(initial, HistoryEventType.RECEIVE, '5', asset=A_USDC),
            *_curve_purchase(join),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        sold, = run_cost_basis(database, [
            make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV),
        ], prices)
        _check_pending_sale(database, tmp_path, A_3CRV, sale, sold, missing, True)
        _, _, last = run_cost_basis(database, [
            make_evm_event(empty, HistoryEventType.SPEND, '3', asset=A_3CRV),
            make_evm_event(new, HistoryEventType.RECEIVE, asset=A_3CRV),
            make_evm_event(final, HistoryEventType.SPEND, asset=A_3CRV),
        ], prices)
        # The fourth unit still lacks cost basis in the old holding. The new
        # holding shares neither the price gap nor the provisional CSV status.
        query = HistoryEventFilterQuery.make(from_ts=final, to_ts=final, assets=(A_3CRV,))
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['open_issues_by_kind'] == {'missing_cost_basis': 1}
        assert query_pnl_report_open_issue_ids(database, query) == set()
        _check_pending_csv(database, tmp_path, query, affected=False)
        assert query_events_cost_basis(database, [last])['entries'][str(last)][0][
            'basis_removed'
        ] == '23'


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('second', [False, True])
def test_uk_unpriced_alternatives(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        second: bool,
) -> None:
    """Either missing join could match the first sale and put old units back in the pool."""
    _curve_matching_rules(database)
    opening, first, join, other, later, last = (
        _ts(f'2024-{day}') for day in ('01-01', '01-10', '01-24', '01-26', '02-20', '02-23')
    )
    prices = {
        (A_3CRV, opening): 5, (A_DAI, opening): 1, (A_USDC, opening): 1,
        (A_3CRV, first): 20, (A_DAI, join): 1, (A_3CRV, join): 12,
        (A_DAI, other): 2, (A_3CRV, other): 19,
        (A_3CRV, later): 17, (A_3CRV, last): 20,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, _, sold, _, gap, _, *extra = run_cost_basis(database, [
            make_evm_event(opening, HistoryEventType.RECEIVE, asset=A_3CRV),
            make_evm_event(opening, HistoryEventType.RECEIVE, '14', asset=A_DAI),
            make_evm_event(opening, HistoryEventType.RECEIVE, '10', asset=A_USDC),
            make_evm_event(first, HistoryEventType.SPEND, asset=A_3CRV),
            *_curve_purchase(join),
            *(_curve_purchase(other) if second else []),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        _, final = run_cost_basis(database, [
            make_evm_event(later, HistoryEventType.RECEIVE, asset=A_3CRV),
            make_evm_event(last, HistoryEventType.SPEND, asset=A_3CRV),
        ], prices)
        entries = query_events_cost_basis(database, [sold, final])['entries']
        assert entries[str(sold)][0]['basis_removed'] == '5'
        assert entries[str(final)][0]['basis_removed'] == '17'
        for ts, target in ((first, sold), (last, final)):
            query = HistoryEventFilterQuery.make(from_ts=ts, to_ts=ts, assets=(A_3CRV,))
            dependencies = PnlPriceDependencies()
            issues = query_pnl_report_open_issue_ids(
                database, query, price_dependencies=dependencies,
            )
            assert len(issues) == 1 + int(second)
            report = query_realized_pnl(database, query, None)
            assert report['report_readiness']['open_issues_by_kind'] == {
                'missing_price': 1 + int(second),
            }
            for source in [gap, *extra[1:2]]:
                assert dependencies.impact(source) == {
                    'direct': False, 'affected_events_count': 1, 'affected_event_ids': [target],
                }
            _check_pending_csv(database, tmp_path, query, True)

        repair = other if second else join
        prices[A_USDC, repair] = 1
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, TimestampMS(repair * 1000))
        run_cost_basis(database, price_map=prices)
        repaired = query_events_cost_basis(database, [sold, final])
        assert repaired['entries'][str(sold)][0]['basis_removed'] == ('19' if second else '12')
        assert repaired['entries'][str(final)][0]['basis_removed'] == '11'
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [sold, final]) == repaired


def test_uk_released_pending_match(database: DBHandler, tmp_path: Path) -> None:
    """A second missing purchase can hide the release of a later priced purchase."""
    _curve_matching_rules(database)
    opening, sold, first, later, second, bought = (
        _ts(f'2024-01-{day}') for day in ('01', '10', '11', '17', '19', '26')
    )
    prices = {
        (A_3CRV, opening): 5, (A_DAI, opening): 1, (A_USDC, opening): 1,
        (A_3CRV, sold): 20, (A_3CRV, later): 20, (A_3CRV, bought): 17,
        (A_DAI, first): 1, (A_3CRV, first): 12, (A_DAI, second): 2, (A_3CRV, second): 19,
    }
    *_, gap, _, sale, _, other, _, _ = run_cost_basis(database, [
        make_evm_event(opening, HistoryEventType.RECEIVE, '2', asset=A_3CRV),
        make_evm_event(opening, HistoryEventType.RECEIVE, '14', asset=A_DAI),
        make_evm_event(opening, HistoryEventType.RECEIVE, '10', asset=A_USDC),
        make_evm_event(sold, HistoryEventType.SPEND, asset=A_3CRV),
        *_curve_purchase(first),
        make_evm_event(later, HistoryEventType.SPEND, asset=A_3CRV),
        *_curve_purchase(second),
        make_evm_event(bought, HistoryEventType.RECEIVE, asset=A_3CRV),
    ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
    original = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert original['basis_removed'] == '5'
    query = HistoryEventFilterQuery.make(identifiers=[sale])
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, query, price_dependencies=dependencies,
    )) == 2
    for source in (gap, other):
        assert dependencies.impact(source) == {
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
        }
    _check_pending_csv(database, tmp_path, query, True)
    prices[A_USDC, first] = 1
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(first * 1000))
    run_cost_basis(database, price_map=prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['basis_removed'] == '17'
    _check_pending_sale(database, tmp_path, A_3CRV, later, sale, other, True)


def _curve_transfer_rules(database: DBHandler) -> None:
    _curve_matching_rules(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, 'curve',
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )


@pytest.mark.parametrize('interval', [1, 10000])
def test_uk_unpriced_transfer(database: DBHandler, tmp_path: Path, interval: int) -> None:
    """Both payouts inherit the missing price affecting the cost of the burned share."""
    _curve_transfer_rules(database)
    initial, join, redeem, sale = (
        _ts(f'2024-{day}') for day in ('01-01', '01-24', '02-14', '02-23')
    )
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1,
        (A_DAI, join): 1, (A_3CRV, join): 12, (A_DAI, redeem): 1, (A_USDC, redeem): 1,
        (A_DAI, sale): 2, (A_USDC, sale): 2,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, missing, _ = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE, '3', asset=A_3CRV),
            make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
            make_evm_event(initial, HistoryEventType.RECEIVE, '5', asset=A_USDC),
            *_curve_purchase(join),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        run_cost_basis(database, _curve_purchase(redeem, redeem=True), prices)
        dai, usdc = run_cost_basis(database, [
            make_evm_event(sale, HistoryEventType.SPEND, '7', asset=A_DAI),
            make_evm_event(sale, HistoryEventType.SPEND, '5', asset=A_USDC),
        ], prices)
        entries = query_events_cost_basis(database, [dai, usdc])['entries']
        assert FVal(entries[str(dai)][0]['basis_removed']).is_close(FVal(35) / 12)
        for asset, sold in ((A_DAI, dai), (A_USDC, usdc)):
            _check_pending_sale(database, tmp_path, asset, sale, sold, missing, True)
        prices[A_USDC, join] = 1
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, TimestampMS(join * 1000))
        run_cost_basis(database, price_map=prices)
        repaired = query_events_cost_basis(database, [dai, usdc])
        for asset, sold, basis in ((A_DAI, dai, '3.9375'), (A_USDC, usdc, '2.8125')):
            assert repaired['entries'][str(sold)][0]['basis_removed'] == basis
            _check_pending_sale(database, tmp_path, asset, sale, sold, missing, False)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [dai, usdc]) == repaired


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('exit_gap', [False, True])
def test_uk_unpriced_allocation(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        exit_gap: bool,
) -> None:
    """A missing exit weight or a wholly skipped join affects both carried payouts.

    Neither transfer creates a purchase for the earlier DAI sale.
    """
    _curve_transfer_rules(database)
    initial, join, first, redeem, last = (
        _ts(f'2024-{day}') for day in ('01-01', '01-24', '02-01', '02-14', '03-20')
    )
    prices = {
        (A_3CRV, initial): 24, (A_DAI, initial): 1, (A_USDC, initial): 1,
        (A_DAI, first): 2, (A_DAI, join): 1, (A_3CRV, join): 12,
        (A_DAI, redeem): 1, (A_DAI, last): 2, (A_USDC, last): 2,
    }
    if not exit_gap:
        prices[A_USDC, redeem] = 1
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, source, _, earlier = run_cost_basis(database, [
            make_evm_event(
                initial, HistoryEventType.RECEIVE, '14' if exit_gap else '21', asset=A_DAI,
            ),
            make_evm_event(
                initial, HistoryEventType.RECEIVE, '5' if exit_gap else '10', asset=A_USDC,
            ),
            *([make_evm_event(initial, HistoryEventType.RECEIVE, asset=A_3CRV)]
              if exit_gap else _curve_purchase(join)),
            make_evm_event(first, HistoryEventType.SPEND, '7', asset=A_DAI),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        _, _, payout = run_cost_basis(database, _curve_purchase(redeem, redeem=True), prices)
        missing, repair = (payout, redeem) if exit_gap else (source, join)
        dai, usdc = run_cost_basis(database, [
            make_evm_event(last, HistoryEventType.SPEND, '7', asset=A_DAI),
            make_evm_event(last, HistoryEventType.SPEND, '5', asset=A_USDC),
        ], prices)
        _check_pending_sale(database, tmp_path, A_DAI, first, earlier, missing, False)
        entries = query_events_cost_basis(database, [dai, usdc])['entries']
        for asset, sold, cost in (
            (A_DAI, dai, '7' if exit_gap else '3.5'),
            (A_USDC, usdc, '5' if exit_gap else '2.5'),
        ):
            assert entries[str(sold)][0]['basis_removed'] == cost
            _check_pending_sale(
                database, tmp_path, asset, last, sold, missing, True, missing_basis=not exit_gap,
            )

        prices[A_USDC, repair] = 1
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, TimestampMS(repair * 1000))
        run_cost_basis(database, price_map=prices)
        ids = [earlier, dai, usdc]
        repaired = query_events_cost_basis(database, ids)
        assert repaired['entries'][str(earlier)][0]['basis_removed'] == '7'
        for asset, sold, cost in (
            (A_DAI, dai, '10.5' if exit_gap else '7'),
            (A_USDC, usdc, '7.5' if exit_gap else '5'),
        ):
            assert repaired['entries'][str(sold)][0]['basis_removed'] == cost
            _check_pending_sale(database, tmp_path, asset, last, sold, missing, False)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, ids) == repaired


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('covered', [False, True])
def test_uk_unpriced_join_weights(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        covered: bool,
) -> None:
    """Only a short deposit needs fallback market weights to allocate carried units."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, 'curve',
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    initial, first, join, sale = (
        _ts(f'2024-{day}') for day in ('01-01', '01-10', '01-24', '03-24')
    )
    prices = {
        (A_3CRV, initial): 24, (A_DAI, initial): 1, (A_USDC, initial): 1,
        (A_3CRV, first): 30, (A_DAI, join): 1, (A_3CRV, sale): 30,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, earlier, _, missing, _ = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE, '2', asset=A_3CRV),
            make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
            make_evm_event(
                initial, HistoryEventType.RECEIVE, '5' if covered else '3', asset=A_USDC,
            ),
            make_evm_event(first, HistoryEventType.SPEND, asset=A_3CRV),
            *_curve_purchase(join),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        sold, = run_cost_basis(database, [
            make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV),
        ], prices)
        entries = query_events_cost_basis(database, [earlier, sold])['entries']
        assert entries[str(earlier)][0]['basis_removed'] == '24'
        assert entries[str(sold)][0]['basis_removed'] == ('18' if covered else '24')
        _check_pending_sale(database, tmp_path, A_3CRV, first, earlier, missing, False)
        _check_pending_sale(database, tmp_path, A_3CRV, sale, sold, missing, not covered)
        prices[A_USDC, join] = 1
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, TimestampMS(join * 1000))
        run_cost_basis(database, price_map=prices)
        repaired = query_events_cost_basis(database, [earlier, sold])
        assert repaired['entries'][str(earlier)][0]['basis_removed'] == '24'
        assert repaired['entries'][str(sold)][0]['basis_removed'] == ('18' if covered else '17')
        query = HistoryEventFilterQuery.make(identifiers=[sold])
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['open_issues_by_kind'] == (
            {} if covered else {'missing_cost_basis': 1}
        )
        _check_pending_csv(database, tmp_path, query, False)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [earlier, sold]) == repaired


def _pending_storage(database: DBHandler) -> tuple[int, int, int]:
    """Count all references, including the contents of shared groups."""
    with database.conn.read_ctx() as cursor:
        refs, size = cursor.execute(
            "SELECT SUM(json_array_length(lots_consumed_json, '$[0].uk_pending_prices')), "
            "SUM(length(lots_consumed_json)) FROM event_cost_basis "
            "WHERE direction='spend' AND asset=?", (A_3CRV.identifier,),
        ).fetchone()
        nested = cursor.execute(
            'SELECT COALESCE(SUM(json_array_length(g.value)), 0) FROM event_cost_basis b, '
            "json_each(b.lots_consumed_json, '$[0].uk_pending_group') g "
            "WHERE b.direction='spend' AND b.asset=?", (A_3CRV.identifier,),
        ).fetchone()[0]
    return refs, nested, size


@pytest.mark.parametrize('count', [80, 160, 320])
@pytest.mark.parametrize('multi_day', [False, True])
def test_uk_unpriced_purchase_storage(database: DBHandler, count: int, multi_day: bool) -> None:
    """Share both a single purchase day and an unchanged set of days across draws."""
    _curve_matching_rules(database)
    initial, join = _ts('2024-01-01'), _ts('2024-01-24')
    sale = _ts('2025-01-10' if multi_day else '2024-01-10')
    dates = [Timestamp(join + i * (86400 if multi_day else 1)) for i in range(count)]
    _, _, _, *ids = run_cost_basis(database, [
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count), asset=A_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count * 7), asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count * 5), asset=A_USDC),
        *(make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV) for _ in range(count)),
        *(event for day in dates for event in _curve_purchase(day)),
    ], {
        (A_3CRV, initial): 5, (A_3CRV, sale): 20, (A_DAI, initial): 1, (A_USDC, initial): 1,
        **{(A_DAI, day): 1 for day in dates},
        **{(A_3CRV, day): 12 for day in dates},
    }, method=CostBasisMethod.UK, main_currency=A_GBP)
    refs, nested, size = _pending_storage(database)
    assert refs == count
    assert nested == (count if multi_day else 0)
    assert size < 300 * count
    dependencies = PnlPriceDependencies()
    issues = query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=sale, to_ts=sale),
        price_dependencies=dependencies,
    )
    assert len(issues) == count
    for leg in (ids[count + 1], ids[-2]):
        impact = dependencies.impact(leg)
        assert impact is not None
        assert impact['affected_events_count'] == count
    # The first draw and the price inputs can both be outside the filtered sale report.
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=[ids[count - 1]]),
    )) == count


@pytest.mark.parametrize('count', [160, 320, 640])
def test_uk_growing_price_groups(database: DBHandler, count: int) -> None:
    """Each day's sale can refer to the prior group and the new gap, even across a checkpoint."""
    _curve_matching_rules(database)
    initial = _ts('2023-12-01')
    prices = {(A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1}
    events = [
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count * 2), asset=A_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count * 7), asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, str(count * 5), asset=A_USDC),
    ]
    for day in range(count):
        join = Timestamp(_ts('2024-01-01') + day * 86400)
        sale = Timestamp(join + 3600)
        events.extend(_curve_purchase(join))
        events.append(make_evm_event(sale, HistoryEventType.SPEND, asset=A_3CRV))
        prices[A_3CRV, join], prices[A_DAI, join], prices[A_3CRV, sale] = 12, 1, 20
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 200):
        ids = run_cost_basis(
            database, events, prices, method=CostBasisMethod.UK, main_currency=A_GBP,
        )
    inputs, sales = ids[4::4], ids[6::4]
    refs, nested, size = _pending_storage(database)
    assert refs <= 2 * count
    assert nested <= 2 * count
    assert size < 500 * count
    for index in (0, count // 2, count - 1):
        assert len(query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(identifiers=[sales[index]]),
        )) == index + 1
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=sales), price_dependencies=dependencies,
    )) == count
    edges = dependencies.lot_consumers
    counts = MagicMock(wraps=edges)
    dependencies.lot_consumers = counts
    for index, event_id in enumerate(inputs):
        impact = dependencies.impact(event_id)
        assert impact is not None
        assert impact['affected_events_count'] == count - index
        assert impact['affected_event_ids'] == sales[index:index + 100]
    assert counts.get.call_count < 6 * count


@pytest.mark.parametrize('interval', [1, 10000])
def test_uk_growing_price_replay(database: DBHandler, tmp_path: Path, interval: int) -> None:
    """A later transfer carries earlier groups to both payouts, including from a checkpoint."""
    _curve_transfer_rules(database)
    initial, exit_ts, sale = _ts('2024-01-01'), _ts('2024-03-01'), _ts('2024-05-01')
    prices = {
        (A_3CRV, initial): 5, (A_DAI, initial): 1, (A_USDC, initial): 1,
        (A_DAI, exit_ts): 1, (A_USDC, exit_ts): 1, (A_DAI, sale): 2, (A_USDC, sale): 2,
    }
    events = [
        make_evm_event(initial, HistoryEventType.RECEIVE, '3', asset=A_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, '21', asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, '15', asset=A_USDC),
    ]
    days = [_ts(f'2024-01-{i}') for i in (10, 11, 12)]
    for day in days:
        draw = Timestamp(day + 3600)
        prices[A_3CRV, day], prices[A_DAI, day], prices[A_3CRV, draw] = 12, 1, 20
        events.extend(_curve_purchase(day))
        events.append(make_evm_event(draw, HistoryEventType.SPEND, '0.5', asset=A_3CRV))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(
            database, events, prices, method=CostBasisMethod.UK, main_currency=A_GBP,
        )
        inputs = ids[4::4]
        run_cost_basis(database, _curve_purchase(exit_ts, redeem=True), prices)
        sales = run_cost_basis(database, [
            make_evm_event(sale, HistoryEventType.SPEND, '7', asset=A_DAI),
            make_evm_event(sale, HistoryEventType.SPEND, '5', asset=A_USDC),
        ], prices)
        query = HistoryEventFilterQuery.make(identifiers=sales)
        for remaining in (3, 2, 1, 0):
            dependencies = PnlPriceDependencies()
            assert len(query_pnl_report_open_issue_ids(
                database, query, price_dependencies=dependencies,
            )) == remaining
            for source in inputs[:remaining]:
                assert dependencies.impact(source) == {
                    'direct': False, 'affected_events_count': 2, 'affected_event_ids': sales,
                }
            _check_pending_csv(database, tmp_path, query, remaining != 0)
            if remaining != 0:
                prices[A_USDC, repair := days[remaining - 1]] = 1
                with database.user_write() as cursor:
                    mark_stale_from_ts(cursor, TimestampMS(repair * 1000))
                run_cost_basis(database, price_map=prices)
        repaired = query_events_cost_basis(database, sales)
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, sales) == repaired


def test_uk_shared_daily_price_impact(database: DBHandler) -> None:
    """One day's quotes fund a direct match and the rest of the pool. Ranking every gap
    must share the downstream walk, including when the report starts after the purchases.
    """
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    sale, purchase, final = _ts('2024-01-10'), _ts('2024-01-20'), _ts('2024-04-30')
    direct, *receipts, pooled = run_cost_basis(database, [
        make_evm_event(sale, HistoryEventType.SPEND),
        *(make_evm_event(Timestamp(purchase + i), HistoryEventType.RECEIVE) for i in range(64)),
        make_evm_event(final, HistoryEventType.SPEND),
    ], {(A_ETH, sale): 20, (A_ETH, final): 30}, method=CostBasisMethod.UK, main_currency=A_GBP)
    for query, expected in (
        (HistoryEventFilterQuery.make(to_ts=sale), [direct]),
        (HistoryEventFilterQuery.make(from_ts=final), [pooled]),
        (HistoryEventFilterQuery.make(), [direct, pooled]),
    ):
        dependencies = PnlPriceDependencies()
        query_pnl_report_open_issue_ids(database, query, price_dependencies=dependencies)
        edges = dependencies.lot_consumers
        counts = MagicMock(wraps=edges)
        counts.__iter__.side_effect = edges.__iter__
        counts.__getitem__.side_effect = edges.__getitem__
        dependencies.lot_consumers = counts
        for receipt in receipts:
            assert dependencies.impact(receipt) == {
                'direct': False,
                'affected_events_count': len(expected),
                'affected_event_ids': expected,
            }
        assert counts.get.call_count < len(receipts) * 5


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('before', 'after'), [('1', '2'), ('2', '1')])
def test_uk_replayed_quantity(
        database: DBHandler,
        before: str,
        after: str,
        interval: int,
) -> None:
    """A changed quantity can alter a retained match without changing its daily unit rate."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    initial, sale, checkpoint, purchase, later = (
        _ts(date) for date in (
            '2024-01-01', '2024-01-10', '2024-01-15', '2024-01-25', '2024-02-20',
        )
    )
    prices = {
        (A_ETH, initial): 5, (A_ETH, sale): 20, (A_DAI, checkpoint): 1,
        (A_ETH, purchase): 12, (A_DAI, later): 1,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, sold, _, bought = run_cost_basis(database, [
            make_evm_event(initial, HistoryEventType.RECEIVE, '2'),
            make_evm_event(sale, HistoryEventType.SPEND, '2'),
            make_evm_event(checkpoint, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(purchase, HistoryEventType.RECEIVE, before),
        ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
        # Simulate the planner finding a different eligible amount on an unrelated replay.
        # Editing through the history API would already invalidate the sale directly.
        with database.user_write() as cursor:
            cursor.execute(
                'UPDATE history_events SET amount=? WHERE identifier=?', (after, bought),
            )
        run_cost_basis(database, [
            make_evm_event(later, HistoryEventType.RECEIVE, asset=A_DAI),
        ], prices)
        incremental = query_events_cost_basis(database, [sold, bought])
        assert incremental['entries'][str(sold)][0]['basis_removed'] == (
            '17' if after == '1' else '24'
        )
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [sold, bought]) == incremental


def _wrapped_asset_rules(database: DBHandler, burn_protocol: str | None = CPT_WETH) -> None:
    _swap_rule(database)
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        burn_protocol, taxable=False, count_cost_basis_pnl=False,
    )


def _wrap_eth(
        timestamp: Timestamp,
        quantity: str = '1',
        *,
        redeem: bool = False,
) -> list[EvmEvent]:
    return reserve_events(
        timestamp, supply=not redeem, amount=quantity, protocol=CPT_WETH,
        asset=A_ETH, token_asset=A_WETH,
    )


@pytest.mark.parametrize(('other_buy', 'open_match'), [
    ('2024-03-01T09:30', False),
    ('2024-03-01T11:00:10', False),
    ('2024-03-01T12:30', False),
    ('2024-03-02', True),
])
def test_uk_wrap_preserves_direct_match(
        database: DBHandler,
        other_buy: str,
        open_match: bool,
) -> None:
    """Unrelated WETH trades cannot change the cost of the same-day ETH sale.
    An open 30-day match can make WETH custody and the holding equal at redemption.
    """
    _wrapped_asset_rules(database)
    events: list[EvmEvent] = []
    if open_match:
        events.extend(make_swap_events(
            _ts('2024-01-01'), spend=(A_GBP, '10'), receive=(A_WETH, '2'),
        ))
        events.extend(make_swap_events(
            _ts('2024-02-27'), spend=(A_WETH, '1'), receive=(A_GBP, '20'),
        ))
    ids = run_cost_basis(database, [
        *events,
        *make_swap_events(
            _ts('2024-03-01T10:00'), spend=(A_GBP, '12'), receive=(A_ETH, '1'),
        ),
        *_wrap_eth(_ts('2024-03-01T11:00')),
        *make_swap_events(
            _ts(other_buy), spend=(A_GBP, '13' if open_match else '5'), receive=(A_WETH, '1'),
        ),
        *_wrap_eth(_ts('2024-03-01T12:00'), redeem=True),
        *make_swap_events(
            _ts('2024-03-01T13:00'), spend=(A_ETH, '1'), receive=(A_GBP, '20'),
        ),
    ], method=CostBasisMethod.UK, main_currency=A_GBP)
    restored: list[TimestampMS] = []
    ids.extend(run_cost_basis(database, make_swap_events(
        _ts('2024-06-01'), spend=(A_WETH, '2' if open_match else '1'), receive=(A_GBP, '40'),
    ), on_checkpoint_restored=restored.append))
    last_trade = _ts(other_buy if open_match else '2024-03-01T13:00')
    assert restored == [last_trade * 1000 + 1]
    rows = query_events_cost_basis(database, ids)['entries']
    if open_match:
        assert rows[str(ids[2])][0]['basis_removed'] == '13'
    assert rows[str(ids[-4])][0]['basis_removed'] == '12'
    assert rows[str(ids[-2])][0]['basis_removed'] == ('10' if open_match else '5')
    assert _pool(database) == _pool(database, A_WETH) == (0, 0)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready']
    assert report['total_realized_pnl'] == ('45' if open_match else '43')
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
    run_cost_basis(database)
    assert query_events_cost_basis(database, ids)['entries'] == rows


def test_uk_conversion_queues() -> None:
    """Partial fee exclusions preserve queue order, clones and the shared average."""
    manager = UKCustody()
    for timestamp, order, cost in ((1, 0, 5), (2, CONVERTED_ORDER, 12), (3, CONVERTED_ORDER, 13)):
        manager.add_in_event(AssetAcquisitionEvent(
            amount=FVal(1), timestamp=Timestamp(timestamp), rate=Price(FVal(cost)), index=order,
        ), order=order)
    manager.restore_totals(FVal(3), FVal(30))
    original = manager.clone()
    with closing(manager.excluding_acquisitions(lambda lot: lot.timestamp != 3)) as eligible:
        assert next(eligible).timestamp == 3
        manager.consume_result(FVal('0.5'), A_WETH)
    assert [lot.timestamp for lot in manager.peek_acquisitions()] == [2, 3, 1]
    assert (manager.current_amount, manager.current_total_acb) == (FVal('2.5'), 25)
    with manager.ordinary_first():
        assert next(manager.processing_iterator()).timestamp == 1
        manager.consume_result(FVal(1), A_WETH)
        assert next(manager.processing_iterator()).timestamp == 2
    assert (manager.current_amount, manager.current_total_acb) == (FVal('1.5'), 15)
    assert [lot.remaining_amount for lot in original.peek_acquisitions()] == [1, 1, 1]
    assert (original.current_amount, original.current_total_acb) == (3, 30)


def test_uk_intervening_sales(database: DBHandler) -> None:
    """Selling ordinary WETH must not re-scan the converted ETH on every draw."""
    _wrapped_asset_rules(database)
    count = 64
    visits = 0
    iterate = BaseCostBasisMethod.processing_iterator

    def counted(manager: BaseCostBasisMethod) -> Iterator[AssetAcquisitionEvent]:
        nonlocal visits
        for lot in iterate(manager):
            visits += 1
            yield lot

    opening = _ts('2024-01-01')
    buy, wrap, sell, redeem, last = (
        _ts(f'2024-03-01T{hour}:00') for hour in ('09', '10', '11', '12', '13')
    )
    with patch.object(BaseCostBasisMethod, 'processing_iterator', counted):
        *_, sale, _ = run_cost_basis(database, [
            *make_swap_events(
                opening, spend=(A_GBP, str(count * 5)), receive=(A_WETH, str(count)),
            ),
            *(event for i in range(count) for event in make_swap_events(
                Timestamp(buy + i), spend=(A_GBP, '12'), receive=(A_ETH, '1'),
            )),
            *(event for i in range(count) for event in _wrap_eth(Timestamp(wrap + i))),
            *(event for i in range(count) for event in make_swap_events(
                Timestamp(sell + i), spend=(A_WETH, '1'), receive=(A_GBP, '20'),
            )),
            *_wrap_eth(redeem, str(count), redeem=True),
            *make_swap_events(
                last, spend=(A_ETH, str(count)), receive=(A_GBP, str(count * 20)),
            ),
        ], method=CostBasisMethod.UK, main_currency=A_GBP)
    assert visits < 30 * count
    assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0][
        'basis_removed'
    ] == str(count * 12)
    assert _pool(database) == _pool(database, A_WETH) == (0, 0)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def test_uk_partial_redemptions_skip_older_holding(database: DBHandler) -> None:
    """Each redemption should avoid scanning the older WETH holding."""
    _wrapped_asset_rules(database)
    count = 64
    visits = 0
    iterate = BaseCostBasisMethod.processing_iterator

    def counted(manager: BaseCostBasisMethod) -> Iterator[AssetAcquisitionEvent]:
        nonlocal visits
        for lot in iterate(manager):
            visits += 1
            yield lot

    opening, redeem = _ts('2024-01-01'), _ts('2024-03-01T12:00')
    with patch.object(BaseCostBasisMethod, 'processing_iterator', counted):
        *_, sale, _ = run_cost_basis(database, [
            *(event for i in range(count) for event in make_swap_events(
                Timestamp(opening + i), spend=(A_GBP, '5'), receive=(A_WETH, '1'),
            )),
            *make_swap_events(
                _ts('2024-03-01T10:00'), spend=(A_GBP, str(count * 12)),
                receive=(A_ETH, str(count)),
            ),
            *_wrap_eth(_ts('2024-03-01T11:00'), str(count)),
            *(event for i in range(count) for event in _wrap_eth(
                Timestamp(redeem + i), redeem=True,
            )),
            *make_swap_events(
                _ts('2024-03-01T13:00'), spend=(A_ETH, str(count)),
                receive=(A_GBP, str(count * 20)),
            ),
        ], method=CostBasisMethod.UK, main_currency=A_GBP)
    assert visits < 20 * count
    assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0][
        'basis_removed'
    ] == str(count * 12)
    assert _pool(database) == (0, 0)
    assert _pool(database, A_WETH) == (count, count * 5)


@pytest.mark.parametrize('paired', [False, True])
@pytest.mark.parametrize('sale_date', ['2024-03-01', '2024-03-05'])
def test_uk_unpriced_claim(
        database: DBHandler,
        tmp_path: Path,
        paired: bool,
        sale_date: str,
) -> None:
    """A later aToken sale inherits the missing deposit price even without a mint."""
    _wrapped_asset_rules(database, CPT_AAVE_V2)
    add_nontaxable_receive_rule(database)
    token = Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')
    initial, supply, sale = map(_ts, ('2024-01-01', '2024-02-01', sale_date))
    tx = make_evm_tx_hash()
    events = [
        make_evm_event(initial, HistoryEventType.RECEIVE, asset=A_WETH),
        make_evm_event(
            supply, HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_WETH, counterparty=CPT_AAVE_V2, tx_ref=tx,
        ),
    ]
    if paired:
        events.append(make_evm_event(
            supply, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
            asset=token, counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=1,
        ))
    opening, *_ = run_cost_basis(
        database, events, method=CostBasisMethod.UK, main_currency=A_GBP,
    )
    restored: list[TimestampMS] = []
    sold, _ = run_cost_basis(database, make_swap_events(
        sale, spend=(token, '1'), receive=(A_GBP, '200'),
    ), on_checkpoint_restored=restored.append)
    # Only the later sale leaves the supply outside its 30-day replay window.
    assert restored == ([] if sale_date == '2024-03-01' else [supply * 1000 + 1])
    _check_pending_sale(database, tmp_path, token, sale, sold, opening, True)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(initial * 1000))
    run_cost_basis(database, price_map={(A_WETH, initial): 100})
    row = query_events_cost_basis(database, [sold])['entries'][str(sold)][0]
    assert row['basis_removed'] == '100'
    _check_pending_sale(database, tmp_path, token, sale, sold, opening, False)


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('protocol', 'paired'), [
    (CPT_WETH, True), (CPT_AAVE_V2, True), (CPT_AAVE_V2, False),
])
def test_uk_redemption_matching(
        database: DBHandler,
        protocol: str,
        paired: bool,
        interval: int,
) -> None:
    """Only new interest can replace the earlier sale, even with an explicit carry rule."""
    _wrapped_asset_rules(database, protocol)
    weth = protocol == CPT_WETH
    asset, token = (A_ETH, A_WETH) if weth else (A_WETH, AWETH)
    quantity = '1' if weth else '1.2'
    bought, supplied, sold, returned, final = map(_ts, (
        '2024-01-01', '2024-01-21', '2024-03-31', '2024-04-03', '2024-05-30',
    ))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, first, _ = run_cost_basis(database, [
            *make_swap_events(bought, spend=(A_GBP, '200'), receive=(asset, '2')),
            *reserve_events(
                supplied, supply=True, asset=asset, token_asset=token, protocol=protocol,
            ),
            *make_swap_events(sold, spend=(asset, '1'), receive=(A_GBP, '60')),
        ], method=CostBasisMethod.UK, main_currency=A_GBP)
        prices = {(asset, returned): 125}
        *_, receipt, last, _ = run_cost_basis(database, [
            *reserve_events(
                returned, supply=False, amount=quantity, paired=paired,
                asset=asset, token_asset=token, protocol=protocol,
            ),
            *make_swap_events(final, spend=(asset, quantity), receive=(A_GBP, '240')),
        ], prices)
        if weth:
            add_accounting_rule(
                database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                protocol, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER, event_ids=[receipt],
            )
            run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [first, last])['entries']
    assert rows[str(first)][0]['basis_removed'] == ('100' if weth else '105')
    assert rows[str(last)][0]['basis_removed'] == ('100' if weth else '120')
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(identifiers=[receipt]), None,
    )['total_realized_pnl'] == ('0' if weth else '25')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def test_uk_taxable_burn_repurchase(database: DBHandler) -> None:
    """Only the principal disposed of is reserved against the later aToken purchase."""
    _wrapped_asset_rules(database, CPT_AAVE_V2)
    returned = _ts('2024-03-01')
    prices = {(AWETH, returned): 60, (A_WETH, returned): 125}
    *_, burn, _, _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(_ts('2024-01-01'), spend=(A_GBP, '100'), receive=(A_WETH, '1')),
        *reserve_events(_ts('2024-02-01'), supply=True),
        *reserve_events(returned, supply=False, amount='1.2'),
        *make_swap_events(_ts('2024-03-04'), spend=(A_GBP, '96'), receive=(AWETH, '1.2')),
        *make_swap_events(_ts('2024-08-01'), spend=(AWETH, '1.2'), receive=(A_GBP, '240')),
    ], prices, method=CostBasisMethod.UK, main_currency=A_GBP)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        event_ids=[burn],
    )
    run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [burn, sale])['entries']
    assert rows[str(burn)][0]['basis_removed'] == '80'
    assert rows[str(burn)][0]['realized_pnl'] == '-20'
    assert FVal(rows[str(sale)][0]['basis_removed']).is_close(116)


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('sold_at', ['09:00', '11:30', '12:30'])
@pytest.mark.parametrize('quantity', ['0.4', '1', '1.5'])
def test_uk_spend_during_wrap(
        database: DBHandler,
        interval: int,
        sold_at: str,
        quantity: str,
) -> None:
    """An ordinary WETH sale cannot consume the ETH earmarked for a same-day match."""
    _wrapped_asset_rules(database)
    remaining = 2 - FVal(quantity)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(database, [
            *make_swap_events(
                _ts('2024-01-01'), spend=(A_GBP, '10'), receive=(A_WETH, '2'),
            ),
            *make_swap_events(
                _ts('2024-03-01T10:00'), spend=(A_GBP, '12'), receive=(A_ETH, '1'),
            ),
            *_wrap_eth(_ts('2024-03-01T11:00')),
            *make_swap_events(
                _ts(f'2024-03-01T{sold_at}'), spend=(A_WETH, quantity), receive=(A_GBP, '20'),
            ),
            *_wrap_eth(_ts('2024-03-01T12:00'), redeem=True),
            *make_swap_events(
                _ts('2024-03-01T13:00'), spend=(A_ETH, '1'), receive=(A_GBP, '20'),
            ),
        ], method=CostBasisMethod.UK, main_currency=A_GBP)
        last, _ = run_cost_basis(database, make_swap_events(
            _ts('2024-06-01'), spend=(A_WETH, str(remaining)), receive=(A_GBP, '20'),
        ))
    rows = query_events_cost_basis(database, [ids[6], ids[10], last])['entries']
    assert FVal(rows[str(ids[6])][0]['basis_removed']) == FVal(quantity) * 5
    assert rows[str(ids[10])][0]['basis_removed'] == '12'
    assert FVal(rows[str(last)][0]['basis_removed']) == remaining * 5
    assert _pool(database) == _pool(database, A_WETH) == (0, 0)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready']
    assert report['total_realized_pnl'] == '38'


@pytest.mark.parametrize('interval', [1, 10000])
def test_uk_curve_redemption(database: DBHandler, interval: int) -> None:
    """A two-asset Curve redemption carries cost without replacing an earlier DAI sale."""
    _swap_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, 'curve',
        taxable=False, count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    tx, returned = make_evm_tx_hash(), _ts('2024-03-15')
    prices = {(A_DAI, returned): 2, (A_USDC, returned): 2}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, first, _ = run_cost_basis(database, [
            *make_swap_events(_ts('2024-01-01'), spend=(A_GBP, '80'), receive=(A_DAI, '100')),
            *make_swap_events(_ts('2024-01-02'), spend=(A_GBP, '200'), receive=(A_3CRV, '100')),
            *make_swap_events(_ts('2024-03-01'), spend=(A_DAI, '100'), receive=(A_GBP, '150')),
        ], method=CostBasisMethod.UK, main_currency=A_GBP)
        burn, *receipts = run_cost_basis(database, [
            make_evm_event(
                returned, HistoryEventType.SPEND, '100', HistoryEventSubType.RETURN_WRAPPED,
                asset=A_3CRV, tx_ref=tx, counterparty='curve',
            ),
            *(make_evm_event(
                returned, HistoryEventType.WITHDRAWAL, '100', HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, tx_ref=tx, sequence_index=i, counterparty='curve',
            ) for i, asset in enumerate((A_DAI, A_USDC), start=1)),
        ], prices)
        second, _, last, _ = run_cost_basis(database, [
            *make_swap_events(_ts('2024-06-01'), spend=(A_DAI, '100'), receive=(A_GBP, '300')),
            *make_swap_events(_ts('2024-06-02'), spend=(A_USDC, '100'), receive=(A_GBP, '300')),
        ], prices)
    rows = query_events_cost_basis(database, [first, burn, *receipts, second, last])['entries']
    assert rows[str(first)][0]['realized_pnl'] == '70'
    for receipt in receipts:
        assert rows[str(receipt)][0]['basis_source'] == 'transfer_in'
    for sale in (second, last):
        assert rows[str(sale)][0]['basis_removed'] == '100'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready']
    assert report['total_realized_pnl'] == '470'


def test_uk_same_day_receipt_token_repurchase(database: DBHandler) -> None:
    """A same-day purchase in another wallet replaces the sale, preserving pooled cost."""
    _wrapped_asset_rules(database, CPT_AAVE_V2)
    supplied = _ts('2024-02-01')
    *_, sold, _, _, _ = run_cost_basis(database, [
        *make_swap_events(_ts('2024-01-01'), spend=(A_GBP, '100'), receive=(A_WETH, '1')),
        *reserve_events(supplied, supply=True),
        *make_swap_events(Timestamp(supplied + 1), spend=(AWETH, '1'), receive=(A_GBP, '125')),
        *make_swap_events(
            Timestamp(supplied + 2), spend=(A_GBP, '125'), receive=(AWETH, '1'),
            location_label=TEST_ADDR2,
        ),
    ], method=CostBasisMethod.UK, main_currency=A_GBP)
    _, _, final, _ = run_cost_basis(database, [
        *reserve_events(_ts('2024-03-01'), supply=False, second_wallet=True),
        *make_swap_events(
            _ts('2024-08-01'), spend=(A_WETH, '1'), receive=(A_GBP, '200'),
            location_label=TEST_ADDR2,
        ),
    ])
    rows = query_events_cost_basis(database, [sold, final])['entries']
    assert rows[str(sold)][0]['basis_removed'] == '125'
    assert rows[str(final)][0]['basis_removed'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
