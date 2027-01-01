from typing import TYPE_CHECKING, Final, Literal

import pytest

from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis
from rotkehlchen.accounting.cost_basis.report import (
    load_cost_basis_event_rows,
    query_pnl_report_summary,
    query_unpriced_basis,
)
from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_EUR, A_USD, A_USDC
from rotkehlchen.db.accounting_rules import query_missing_accounting_rules
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.swap import create_swap_events_multi_fee
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_KRAKEN
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import AssetAmount, CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import EVMTxHash

_BUY: Final = Timestamp(1700000000)
_SWAP: Final = Timestamp(1700100000)
_SELL: Final = Timestamp(1700200000)


def _trade(
        spends: list[tuple[Asset, int]],
        receipts: list[tuple[Asset, int]],
        fees: tuple[tuple[Asset, int], ...] = (),
        tx_ref: EVMTxHash | None = None,
        sequence_start: int = 0,
) -> list[EvmSwapEvent]:
    if tx_ref is None:
        tx_ref = make_evm_tx_hash()
    events: list[EvmSwapEvent] = []
    groups: tuple[tuple[Literal[
        HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE,
    ], Sequence[tuple[Asset, int]]], ...] = (
        (HistoryEventSubType.SPEND, spends),
        (HistoryEventSubType.RECEIVE, receipts),
        (HistoryEventSubType.FEE, fees),
    )
    for subtype, legs in groups:
        for asset, amount in legs:
            events.append(EvmSwapEvent(
                tx_ref=tx_ref, sequence_index=sequence_start + len(events),
                timestamp=TimestampMS(_SWAP * 1000),
                location=LOCATION_ETHEREUM, location_label=TEST_ADDR1, counterparty='odos-v2',
                event_type=HistoryEventType.MULTI_TRADE, event_subtype=subtype,
                asset=asset, amount=FVal(amount),
            ))
    return events


@pytest.fixture(name='trades')
def fixture_trades(database: DBHandler) -> DBHandler:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.MULTI_TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    return database


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO, CostBasisMethod.UK, CostBasisMethod.CANADA,
])
def test_multi_trade_disposes_once_and_preserves_receipt_costs(
        trades: DBHandler,
        method: CostBasisMethod,
) -> None:
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        *_trade([(A_ETH, 1)], [(A_USDC, 1200), (A_DAI, 800)]),
    ], method=method, taxfree_after_period=-1, price_map={
        (A_ETH, _BUY): 1000, (A_ETH, _SWAP): 2000, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
    })
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '1000'
    assert summary['unruled_events_count'] == 0

    run_cost_basis(trades, [
        make_evm_event(_SELL, HistoryEventType.SPEND, amount='1200', asset=A_USDC),
        make_evm_event(_SELL, HistoryEventType.SPEND, amount='800', asset=A_DAI),
    ], price_map={
        (A_ETH, _SWAP): 2000, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
        (A_USDC, _SELL): 1, (A_DAI, _SELL): 1,
    })
    with trades.conn.read_ctx() as cursor:
        assert sorted(cursor.execute(
            'SELECT basis_removed, realized_pnl FROM event_cost_basis WHERE timestamp=?',
            (_SELL * 1000,),
        )) == [('1200', '0'), ('800', '0')]


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, ['100', '200', '2.02', '1.01']),
    (CostBasisMethod.UK, ['99.5', '199', '2.01', '1.005']),
])
def test_multi_trade_multiple_spends_and_fees(
        trades: DBHandler,
        method: CostBasisMethod,
        expected: list[str],
) -> None:
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1), (A_BTC, 1)], [(A_DAI, 50), (A_USDC, 200)], ((A_EUR, 1), (A_EUR, 2))),
    ], method=method, include_fees_in_cost_basis=True, price_map={
        (A_ETH, _BUY): 90, (A_BTC, _BUY): 180, (A_ETH, _SWAP): 100, (A_BTC, _SWAP): 200,
        (A_DAI, _SWAP): 2, (A_USDC, _SWAP): 1,
    })
    with trades.conn.read_ctx() as cursor:
        assert [row[0] for row in cursor.execute(
            'SELECT COALESCE(proceeds, basis_per_unit) FROM event_cost_basis '
            'WHERE timestamp=? AND sequence_index<4 ORDER BY sequence_index', (_SWAP * 1000,),
        )] == expected


@pytest.mark.parametrize('ignored', [True, False])
def test_multi_trade_unavailable_receipt(trades: DBHandler, ignored: bool) -> None:
    if ignored:
        with trades.user_write() as cursor:
            trades.add_to_ignored_assets(cursor, A_DAI)
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        *_trade([(A_ETH, 1)], [(A_USDC, 1200), (A_DAI, 800)]),
    ], price_map={(A_ETH, _BUY): 1000, (A_ETH, _SWAP): 2000, (A_USDC, _SWAP): 1})
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl FROM event_cost_basis WHERE timestamp=? ORDER BY sequence_index',
            (_SWAP * 1000,),
        )) == ([] if ignored else [('1000',), (None,), (None,)])
        assert list(cursor.execute('SELECT kind FROM data_issues')) == [
            (IssueKind.INCOMPLETE_SWAP.value if ignored else IssueKind.MISSING_PRICE.value,),
        ]


@pytest.mark.parametrize('fiat', [True, False])
def test_multi_trade_multiple_spends_one_receipt(trades: DBHandler, fiat: bool) -> None:
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1), (A_BTC, 1)], [(A_EUR if fiat else A_DAI, 330)], ((A_EUR, 3),)),
    ], include_fees_in_cost_basis=True, price_map={
        (A_ETH, _BUY): 90, (A_BTC, _BUY): 180, (A_ETH, _SWAP): 100, (A_BTC, _SWAP): 200,
    })
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT proceeds FROM event_cost_basis WHERE timestamp=? AND sequence_index<2 '
            'ORDER BY sequence_index', (_SWAP * 1000,),
        )) == ([('109',), ('218',)] if fiat else [('100',), ('200',)])
        if not fiat:
            assert cursor.execute(
                'SELECT basis_per_unit FROM event_cost_basis WHERE sequence_index=2',
            ).fetchone() == (str(FVal(303) / 330),)


@pytest.mark.parametrize('include', [True, False])
def test_multi_trade_unpriced_single_spend(trades: DBHandler, include: bool) -> None:
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        *_trade([(A_ETH, 1)], [(A_USDC, 1200), (A_DAI, 800)]),
    ], include_crypto2crypto=include, price_map={
        (A_ETH, _BUY): 1000, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
    })
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == ('1000' if include else '0')
    assert summary['unruled_events_count'] == 0


def test_multi_trade_france_carries_every_input(trades: DBHandler) -> None:
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1), (A_BTC, 1)], [(A_DAI, 50), (A_USDC, 200)]),
    ], method=CostBasisMethod.FRANCE, price_map={(A_ETH, _BUY): 100, (A_BTC, _BUY): 200})
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl, basis_per_unit FROM event_cost_basis WHERE timestamp=? '
            'ORDER BY sequence_index', (_SWAP * 1000,),
        )) == [('0', None), ('0', None), (None, '3'), (None, '0.75')]


def test_multi_trade_explicit_receipt_rule_prevents_partial_pairing(trades: DBHandler) -> None:
    events = _trade([(A_ETH, 1)], [(A_USDC, 1200), (A_DAI, 800)])
    prices = {(A_ETH, _BUY): 1000, (A_ETH, _SWAP): 2000, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1}
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE), *events,
    ], price_map=prices)
    add_accounting_rule(
        trades, HistoryEventType.MULTI_TRADE, HistoryEventSubType.RECEIVE,
        event_ids=[ids[-1]], taxable=True,
    )
    run_cost_basis(trades, price_map=prices)
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT basis_per_unit, realized_pnl FROM event_cost_basis WHERE sequence_index>0 '
            'ORDER BY sequence_index',
        )) == [('1', None), ('1', '800')]


def test_multi_trade_adjacent_exchanges_keep_separate_prices(trades: DBHandler) -> None:
    tx_ref = make_evm_tx_hash()
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1)], [(A_DAI, 40), (A_USDC, 60)], tx_ref=tx_ref),
        *_trade(
            [(A_BTC, 1)], [(A_DAI, 40), (A_USDC, 60)], tx_ref=tx_ref, sequence_start=3,
        ),
    ], price_map={
        (A_ETH, _BUY): 50, (A_BTC, _BUY): 100, (A_ETH, _SWAP): 100, (A_BTC, _SWAP): 200,
        (A_DAI, _SWAP): 1, (A_USDC, _SWAP): 1,
    })
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl, basis_per_unit FROM event_cost_basis WHERE timestamp=? '
            'ORDER BY sequence_index', (_SWAP * 1000,),
        )) == [('50', None), (None, '1'), (None, '1'), ('100', None), (None, '2'), (None, '2')]


@pytest.mark.parametrize('missing_asset', [A_DAI, A_USDC])
@pytest.mark.parametrize(('method', 'recovered_pnl'), [
    (CostBasisMethod.FIFO, '0'), (CostBasisMethod.UK, '-50'), (CostBasisMethod.CANADA, '-50'),
])
def test_unpriced_swap_preserves_inventory_and_recovers(
        trades: DBHandler,
        missing_asset: Asset,
        method: CostBasisMethod,
        recovered_pnl: str,
) -> None:
    """A missing quote on either receipt leaves the first USDC purchase ahead of the second."""
    sale = Timestamp(_SELL + 40 * 86400)
    prices = {
        (A_ETH, _BUY): 100, (A_ETH, _SWAP): 200, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
        (A_USDC, _SELL): 2, (A_USDC, sale): 1,
    }
    del prices[missing_asset, _SWAP]
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        *_trade([(A_ETH, 1)], [(A_USDC, 100), (A_DAI, 100)]),
        make_evm_event(_SELL, HistoryEventType.RECEIVE, amount='100', asset=A_USDC),
    ], method=method, taxfree_after_period=-1, price_map=prices)
    run_cost_basis(trades, [
        make_evm_event(sale, HistoryEventType.SPEND, amount='100', asset=A_USDC),
    ], price_map=prices)
    query = HistoryEventFilterQuery.make(from_ts=sale, assets=(A_USDC,))
    summary = query_pnl_report_summary(trades, query)
    assert summary['totals']['num_unpriced_events'] == 1
    assert summary['totals']['total_pnl'] == '0'
    assert summary['health']['open_data_issues']['by_kind'] == {'missing_price': 1}
    with trades.conn.read_ctx() as cursor:
        rows = load_cost_basis_event_rows(cursor, query)
        assert rows[0].realized_pnl is None
        assert rows[0].lots_consumed[0]['lot_id'] == str(ids[2])
        assert str(ids[2]) in query_unpriced_basis(cursor, rows, trades.get_settings(cursor)).lots

    prices[missing_asset, _SWAP] = 1
    with trades.user_write() as cursor:
        mark_stale_from_ts(cursor, _SWAP * 1000, include_balances=False)
    run_cost_basis(trades, price_map=prices)
    summary = query_pnl_report_summary(trades, query)
    assert summary['totals']['num_unpriced_events'] == 0
    assert summary['totals']['total_pnl'] == recovered_pnl
    assert summary['health']['open_data_issues']['total'] == 0


def test_multi_trade_known_receipt_with_unpriced_spends(trades: DBHandler) -> None:
    """A single quoted receipt has a known cost even if proceeds cannot be apportioned."""
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1), (A_BTC, 1)], [(A_USDC, 100)]),
        make_evm_event(_SELL, HistoryEventType.SPEND, amount='100', asset=A_USDC),
    ], price_map={
        (A_ETH, _BUY): 100, (A_BTC, _BUY): 200, (A_USDC, _SWAP): 2, (A_USDC, _SELL): 3,
    })
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl, basis_per_unit FROM event_cost_basis WHERE timestamp>=? '
            'ORDER BY timestamp, sequence_index', (_SWAP * 1000,),
        )) == [(None, None), (None, None), (None, '2'), ('100', None)]
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make(from_ts=_SELL))
    assert summary['health']['open_data_issues']['total'] == 0


def test_multi_trade_cross_wallet(trades: DBHandler) -> None:
    exchange = _trade([(A_ETH, 1)], [(A_USDC, 100), (A_DAI, 100)])
    for leg in exchange[1:]:
        leg.location_label = TEST_ADDR2
    run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        *exchange,
        make_evm_event(
            _SELL, HistoryEventType.SPEND, amount='100', asset=A_USDC, location_label=TEST_ADDR2,
        ),
    ], wallet_based_cost_tracking=True, price_map={
        (A_ETH, _BUY): 100, (A_ETH, _SWAP): 200, (A_USDC, _SWAP): 1,
        (A_DAI, _SWAP): 1, (A_USDC, _SELL): 2,
    })
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make(from_ts=_SELL))
    assert summary['totals']['total_pnl'] == '100'
    assert summary['health']['open_data_issues']['total'] == 0


@pytest.mark.parametrize('multi_fee', [True, False])
@pytest.mark.parametrize('taxable', [True, False])
def test_multi_trade_receipt_override(
        trades: DBHandler,
        multi_fee: bool,
        taxable: bool,
) -> None:
    """Changing the receipt rule cannot turn on taxable crypto disposals."""
    exchange = _trade(
        [(A_ETH, 1)], [(A_USDC, 200)] if multi_fee else [(A_USDC, 100), (A_DAI, 100)],
        ((A_EUR, 1), (A_EUR, 2)) if multi_fee else (),
    )
    prices = {(A_ETH, _BUY): 100, (A_ETH, _SWAP): 200, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1}
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE), *exchange,
    ], include_crypto2crypto=False, include_fees_in_cost_basis=True, price_map=prices)
    for leg, identifier in zip(exchange, ids[1:], strict=True):
        leg.identifier = identifier
    add_accounting_rule(
        trades, HistoryEventType.MULTI_TRADE, HistoryEventSubType.RECEIVE,
        event_ids=[ids[2]], taxable=taxable,
    )
    run_cost_basis(trades, price_map=prices)
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl, is_taxable FROM event_cost_basis WHERE timestamp=? '
            'ORDER BY sequence_index LIMIT 2', (_SWAP * 1000,),
        )) == [('0', 0), (str(exchange[1].amount) if taxable else None, int(taxable))]
    assert query_missing_accounting_rules(trades, exchange[1:]) == [
        EventAccountingRuleStatus.HAS_RULE,
        *([EventAccountingRuleStatus.PROCESSED] * (len(exchange) - 2)),
    ]


def test_multi_trade_history_on_partial_page(trades: DBHandler) -> None:
    exchange = _trade([(A_ETH, 1), (A_BTC, 1)], [(A_USDC, 100), (A_DAI, 200)], ((A_EUR, 1),))
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *exchange,
    ], price_map={
        (A_ETH, _BUY): 90, (A_BTC, _BUY): 180, (A_ETH, _SWAP): 100,
        (A_BTC, _SWAP): 200, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
    })
    for leg, identifier in zip(exchange, ids[2:], strict=True):
        leg.identifier = identifier
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['unruled_events_count'] == 0
    assert query_missing_accounting_rules(trades, [exchange[3]]) == [
        EventAccountingRuleStatus.PROCESSED,
    ]
    assert query_missing_accounting_rules(trades, exchange) == [
        EventAccountingRuleStatus.HAS_RULE, EventAccountingRuleStatus.HAS_RULE,
        EventAccountingRuleStatus.PROCESSED, EventAccountingRuleStatus.PROCESSED,
        EventAccountingRuleStatus.PROCESSED,
    ]


@pytest.mark.parametrize('missing_fee', [False, True])
def test_french_multi_purchase_missing_conversion(
        trades: DBHandler,
        french_accounting: None,
        missing_fee: bool,
) -> None:
    run_cost_basis(trades, [
        *_trade(
            [(A_EUR if missing_fee else A_USD, 200)], [(A_USDC, 100), (A_DAI, 100)],
            ((A_USD, 5),) if missing_fee else (),
        ),
        *make_swap_events(_SELL, spend=(A_USDC, '100'), receive=(A_EUR, '200')),
    ], include_fees_in_cost_basis=True, price_map={
        (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1, (A_DAI, _SELL): 1,
    })
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make(from_ts=_SELL))
    assert summary['totals']['num_unpriced_events'] == 1
    assert summary['health']['open_data_issues']['by_kind'] == {'missing_price': 1}


@pytest.mark.parametrize('missing', ['sale', 'fee', None])
def test_french_multi_sale(
        trades: DBHandler,
        french_accounting: None,
        missing: str | None,
) -> None:
    """EUR 600 invested, half the portfolio sold for EUR 400 gross and EUR 360 net."""
    run_cost_basis(trades, [
        *make_swap_events(_BUY, spend=(A_EUR, '300'), receive=(A_ETH, '3')),
        *make_swap_events(_BUY, spend=(A_EUR, '300'), receive=(A_BTC, '1')),
        *_trade(
            [(A_ETH, 1), (A_BTC, 1)], [(A_USD if missing == 'sale' else A_EUR, 400)],
            ((A_USD if missing == 'fee' else A_EUR, 40),),
        ),
        *make_swap_events(_SELL, spend=(A_ETH, '2'), receive=(A_EUR, '400')),
    ], include_fees_in_cost_basis=True, price_map={(A_ETH, _SWAP): 210, (A_BTC, _SWAP): 210})
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT basis_removed, realized_pnl FROM event_cost_basis WHERE timestamp>=? '
            'AND basis_per_unit IS NULL AND sequence_index<2 ORDER BY timestamp, sequence_index',
            (_SWAP * 1000,),
        )) == (
            [(None, None)] * 3 if missing == 'sale' else
            [('150', None if missing == 'fee' else '30')] * 2 + [('300', '100')]
        )
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['by_kind'] == (
        {} if missing is None else {'missing_price': 1}
    )
    later = query_pnl_report_summary(trades, HistoryEventFilterQuery.make(from_ts=_SELL))
    assert later['totals']['num_unpriced_events'] == int(missing == 'sale')
    assert later['totals']['total_pnl'] == ('0' if missing == 'sale' else '100')


def test_multi_trade_fee_override(trades: DBHandler) -> None:
    """Only fees left on the swap contribute to its acquisition cost."""
    exchange = _trade([(A_ETH, 1)], [(A_USDC, 100), (A_DAI, 100)], ((A_EUR, 2), (A_EUR, 8)))
    prices = {(A_ETH, _BUY): 100, (A_ETH, _SWAP): 200, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1}
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE), *exchange,
    ], include_fees_in_cost_basis=True, price_map=prices)
    add_accounting_rule(
        trades, HistoryEventType.MULTI_TRADE, HistoryEventSubType.FEE,
        event_ids=[ids[-1]], taxable=True, count_entire_amount_spend=True,
    )
    run_cost_basis(trades, price_map=prices)
    for leg, identifier in zip(exchange, ids[1:], strict=True):
        leg.identifier = identifier
    assert query_missing_accounting_rules(trades, exchange[-2:]) == [
        EventAccountingRuleStatus.PROCESSED, EventAccountingRuleStatus.HAS_RULE,
    ]
    with trades.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT basis_per_unit, realized_pnl FROM event_cost_basis WHERE sequence_index>0 '
            'ORDER BY sequence_index',
        )) == [('1.01', None), ('1.01', None), (None, '0'), (None, '-8')]


@pytest.mark.parametrize('override_idx', [0, 1])
def test_conflicting_spend_override(trades: DBHandler, override_idx: int) -> None:
    prices = {
        (A_ETH, _BUY): 100, (A_BTC, _BUY): 100, (A_ETH, _SWAP): 200, (A_BTC, _SWAP): 200,
        (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
    }
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_BTC),
        *_trade([(A_ETH, 1), (A_BTC, 1)], [(A_USDC, 200), (A_DAI, 200)]),
    ], include_crypto2crypto=False, price_map=prices)
    add_accounting_rule(
        trades, HistoryEventType.MULTI_TRADE, HistoryEventSubType.SPEND,
        event_ids=[ids[2 + override_idx]], taxable=False,
    )
    run_cost_basis(trades, price_map=prices)
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '0'
    assert summary['health']['open_data_issues']['by_kind'] == {'incomplete_swap': 1}


def test_multi_trade_zero_fee(trades: DBHandler) -> None:
    exchange = _trade([(A_ETH, 1)], [(A_USDC, 100), (A_DAI, 100)], ((A_EUR, 0),))
    ids = run_cost_basis(trades, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE), *exchange,
    ], include_crypto2crypto=False, price_map={
        (A_ETH, _BUY): 100, (A_ETH, _SWAP): 200, (A_USDC, _SWAP): 1, (A_DAI, _SWAP): 1,
    })
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '0'
    assert summary['unruled_events_count'] == 0
    exchange[-1].identifier = ids[-1]
    assert query_missing_accounting_rules(trades, [exchange[-1]]) == [
        EventAccountingRuleStatus.PROCESSED,
    ]


def test_exchange_trade_receipt_override(trades: DBHandler) -> None:
    add_accounting_rule(
        trades, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    exchange = create_swap_events_multi_fee(
        timestamp=TimestampMS(_SWAP * 1000), location=LOCATION_KRAKEN,
        spend=AssetAmount(A_EUR, FVal(100)), receive=AssetAmount(A_ETH, FVal(1)),
        group_identifier='exchange_trade',
        fees=[(AssetAmount(A_EUR, FVal(i)), None, None) for i in (1, 2)],
    )
    prices = {(A_ETH, _SWAP): 120}
    ids = run_cost_basis(trades, exchange, include_fees_in_cost_basis=True, price_map=prices)
    add_accounting_rule(
        trades, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
        event_ids=[ids[1]], taxable=True,
    )
    run_cost_basis(trades, price_map=prices)
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '120'
    for leg, identifier in zip(exchange, ids, strict=True):
        leg.identifier = identifier
    assert query_missing_accounting_rules(trades, exchange[1:]) == [
        EventAccountingRuleStatus.HAS_RULE,
        EventAccountingRuleStatus.PROCESSED, EventAccountingRuleStatus.PROCESSED,
    ]


@pytest.mark.parametrize('fiat_first', [True, False])
def test_french_mixed_receipts(
        trades: DBHandler,
        french_accounting: None,
        fiat_first: bool,
) -> None:
    """BOI-RPPM-PVBMC-30-20 §120. Reinvest only the token value after the cash payout."""
    receipts = [(A_EUR, 150), (A_USDC, 600)]
    ids = run_cost_basis(trades, [
        *make_swap_events(_BUY, spend=(A_EUR, '500'), receive=(A_ETH, '1')),
        *_trade([(A_ETH, 1)], receipts if fiat_first else receipts[::-1]),
    ], price_map={(A_ETH, _SWAP): 740, (A_USDC, _SWAP): 1})
    sale, _ = run_cost_basis(trades, [
        *make_swap_events(_SELL, spend=(A_USDC, '600'), receive=(A_EUR, '800')),
    ])
    rows = query_events_cost_basis(trades, [ids[2], sale])['entries']
    first, last = rows[str(ids[2])][0], rows[str(sale)][0]
    assert first['gross_proceeds'] == '750'
    assert first['realized_pnl'] == '250'
    assert last['basis_removed'] == '600'
    assert last['realized_pnl'] == '200'
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['total'] == summary['unruled_events_count'] == 0


def test_french_purchase_known_total(
        trades: DBHandler,
        french_accounting: None,
) -> None:
    """Prices at the sale determine the portfolio value. The original EUR cost is known."""
    ids = run_cost_basis(trades, [
        *_trade([(A_EUR, 100)], [(A_USDC, 100), (A_DAI, 100)], ((A_EUR, 10),)),
        *make_swap_events(_SELL, spend=(A_USDC, '100'), receive=(A_EUR, '100')),
    ], price_map={(A_USDC, _SWAP): 1, (A_DAI, _SELL): 1})
    rows = query_events_cost_basis(trades, ids)['entries']
    assert rows[str(ids[-2])][0]['realized_pnl'] == '45'
    assert sum(FVal(rows[str(i)][0]['portfolio_cost_added']) for i in ids[1:3]) == FVal(110)
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['total'] == 0


@pytest.mark.parametrize('fiat_first', [True, False])
def test_french_mixed_payment(
        trades: DBHandler,
        french_accounting: None,
        fiat_first: bool,
) -> None:
    """Cash paid reduces the consideration for the crypto sold, not the new investment."""
    payments = [(A_EUR, 450), (A_ETH, 1)]
    ids = run_cost_basis(trades, [
        *make_swap_events(_BUY, spend=(A_EUR, '300'), receive=(A_ETH, '1')),
        *_trade(payments if fiat_first else payments[::-1], [(A_USDC, 800)]),
        *make_swap_events(_SELL, spend=(A_USDC, '800'), receive=(A_EUR, '900')),
    ], price_map={(A_ETH, _SWAP): 340, (A_USDC, _SWAP): 1})
    sale = ids[3 if fiat_first else 2]
    rows = query_events_cost_basis(trades, [sale, ids[-2]])['entries']
    assert rows[str(sale)][0]['gross_proceeds'] == '350'
    assert rows[str(sale)][0]['realized_pnl'] == '50'
    assert rows[str(ids[-2])][0]['basis_removed'] == '800'
    assert rows[str(ids[-2])][0]['realized_pnl'] == '100'


@pytest.mark.parametrize('missing', ['payout', 'payment', 'conversion'])
def test_french_mixed_sale_missing_price(
        trades: DBHandler,
        french_accounting: None,
        missing: str,
) -> None:
    """A known ETH price cannot replace the consideration paid or received."""
    payments = [(A_ETH, 1)]
    receipts = [(A_USDC, 800)]
    if missing == 'payout':
        receipts.append((A_EUR, 150))
    else:
        payments.append((A_USD if missing == 'conversion' else A_EUR, 450))
    prices = {(A_ETH, _SWAP): 340}
    if missing == 'conversion':
        prices[A_USDC, _SWAP] = 1

    ids = run_cost_basis(trades, [
        *make_swap_events(_BUY, spend=(A_EUR, '300'), receive=(A_ETH, '1')),
        *_trade(payments, receipts),
    ], price_map=prices)
    row = query_events_cost_basis(trades, [ids[2]])['entries'][str(ids[2])][0]
    assert row['realized_pnl'] is None
    summary = query_pnl_report_summary(trades, HistoryEventFilterQuery.make())
    assert summary['health']['open_data_issues']['by_kind'] == {'missing_price': 1}
