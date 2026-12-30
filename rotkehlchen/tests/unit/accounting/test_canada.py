"""Canadian capital losses through the materialized cost basis and report pipeline."""
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.canada import CanadianACB, _day, _window_start
from rotkehlchen.accounting.cost_basis.eth2 import validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.pnl import (
    query_events_cost_basis,
    query_realized_pnl,
)
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_AUTO_STAKE,
)
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants.assets import A_DAI, A_ETC, A_ETH, A_GRT, A_GRT_ARB, A_USD, A_WETH
from rotkehlchen.constants.timing import ETH_DAO_FORK_TS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import DBSettings, ModifiableDBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

_DAY: Final = 86400
_SALE: Final = 1711987200  # April 1 2024, noon in Toronto


def _at(day: int) -> Timestamp:
    return Timestamp(_SALE + day * _DAY)


def _run(
        database: DBHandler,
        trades: list[tuple[int, int, int | str]],
        **settings: Any,
) -> list[dict[str, Any]]:
    """Each trade is a day relative to the sale, a signed quantity, and a unit price."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    ids = run_cost_basis(
        database=database,
        events=[make_evm_event(
            timestamp=_at(day),
            event_type=HistoryEventType.RECEIVE if quantity > 0 else HistoryEventType.SPEND,
            amount=str(abs(quantity)),
        ) for day, quantity, _ in trades],
        price_map={(A_ETH, _at(day)): price for day, _, price in trades},
        method=CostBasisMethod.CANADA,
        **settings,
    )
    entries = query_events_cost_basis(database, ids)['entries']
    return [entries[str(event_id)][0] for event_id in ids]


def test_canadian_average_cost(database: DBHandler) -> None:
    """CRA T4037, Identical properties, Example 1, with dates shifted and a final sale.

    https://www.canada.ca/en/revenue-agency/services/forms-publications/publications/t4037/capital-gains.html
    """
    _, _, sale, _, final = _run(database, [
        (-500, 100, 15), (-400, 150, 20), (0, -200, 18), (60, 350, 21), (90, -400, 22),
    ], taxfree_after_period=_DAY, wallet_based_cost_tracking=True)
    assert sale['basis_removed'] == '3600'
    assert FVal(sale['basis_remaining']).is_close('900', max_diff='1e-70')
    assert sale['realized_pnl'] == '0'
    assert final['basis_removed'] == '8250'
    assert final['lots'][0]['basis_per_unit'] == '20.625'
    assert final['taxfree_pnl'] == '0'
    assert final['realized_pnl'] == '550'
    assert 'superficial_loss' not in final


def test_cra_partial_loss_and_later_sales(database: DBHandler) -> None:
    """CRA 2002-0133535. Illustrative opening prices give the specified $2,000 March loss.
    https://taxinterpretations.com/cra/severed-letters/2002-0133535
    """
    _, march, april_buy, april_sale, _, october = _run(database, [
        (-90, 200, 20), (-17, -200, 10), (0, 150, '12.50'), (19, -100, '37.50'),
        (30, 250, 10), (183, -200, 5),
    ], main_currency=Asset('CAD').resolve_to_fiat_asset())
    assert march['superficial_loss'] == april_buy['superficial_loss'] == '1500'
    assert march['realized_pnl'] == '-500'
    assert april_sale['lots'][0]['basis_per_unit'] == '22.5'
    assert april_sale['basis_removed'] == '2250'
    assert april_sale['basis_remaining'] == '1125'
    assert april_sale['realized_pnl'] == '1500'
    # The letter rounds $3,625 / 300 to $12.08 before multiplying. Keep full precision.
    assert FVal(october['basis_remaining']).is_close(FVal(3625) / 3, max_diff='1e-70')
    assert FVal(october['realized_pnl']).is_close(-FVal(4250) / 3, max_diff='1e-70')


def test_canada_extreme_dates(database: DBHandler) -> None:
    """History outside the civil calendar still has ordered days and a bounded lookback."""
    for timestamp in (-(2**63), -62135596800001, 253402300800000, 10**18, 2**63 - 1):
        assert _day(timestamp) < _day(timestamp + 2 * _DAY * 1000)
        assert 0 <= _window_start(timestamp) <= max(timestamp, 0)
    add_nontaxable_receive_rule(database)
    buy, = run_cost_basis(database, [
        make_evm_event(_at(-60), HistoryEventType.RECEIVE),
    ], {(A_ETH, _at(-60)): 10}, method=CostBasisMethod.CANADA)
    future = Timestamp(253402300800)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            cursor, make_evm_event(future, HistoryEventType.RECEIVE),
        )
    assert query_events_cost_basis(database, [buy])['stale'] == []
    run_cost_basis(database, price_map={(A_ETH, future): 20})
    assert query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(to_ts=_at(0)),
    )['health']['stale'] is False


def test_cra_partial_repurchase(database: DBHandler) -> None:
    """CRA IT-456R, paragraph 12. The quantities are from the example, prices illustrative.

    https://www.canada.ca/en/revenue-agency/services/forms-publications/publications/it456r/archived-capital-property-some-adjustments-cost-base.html
    """
    _, sale, _, final = _run(database, [
        (-60, 50, 10), (0, -20, 6), (10, 15, 12), (60, -45, 14),
    ])
    assert sale['proceeds'] == '120'
    assert sale['basis_removed'] == '200'
    assert sale['superficial_loss'] == '60'  # 15/20 of 80
    assert sale['realized_pnl'] == '-20'
    assert sale['basis_remaining'] == '360'
    assert final['basis_removed'] == '540'
    assert final['realized_pnl'] == '90'
    assert final['basis_remaining'] == '0'
    realized = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
    assert realized['method'] == 'canada'
    assert realized['total_realized_pnl'] == '70'


def test_cra_purchases_on_both_sides(database: DBHandler) -> None:
    """CRA 2004-0073011E5. The loss of 200 and unit prices illustrate the CRA quantities.

    https://taxinterpretations.com/cra/severed-letters/2004-0073011e5
    """
    _, _, sale, _, final = _run(database, [
        (-45, 50, 10), (-15, 10, 10), (0, -50, 6), (15, 10, 10), (60, -20, 14),
    ])
    assert sale['superficial_loss'] == '80'  # min(50, 20, 20) / 50
    assert sale['realized_pnl'] == '-120'
    assert sale['basis_remaining'] == '180'
    assert final['basis_removed'] == '280'
    assert final['realized_pnl'] == '0'


def test_cra_closing_balance_includes_older_units(database: DBHandler) -> None:
    """CRA 2023-0972451E5. Use 80 for the opening unit, instead of the example's 60,
    to reproduce its 30 loss in an average-cost pool without the employee share election.

    https://taxinterpretations.com/cra/severed-letters/2023-0972451e5
    """
    _, _, sale, final = _run(database, [
        (-300, 1, 80), (-5, 4, 80), (0, -3, 70), (60, -2, 100),
    ])
    assert sale['superficial_loss'] == '20'  # min(3, 4, 2) / 3
    assert sale['realized_pnl'] == '-10'
    assert sale['basis_remaining'] == '180'
    assert final['realized_pnl'] == '20'


@pytest.mark.parametrize(('replacement', 'denied'), [
    ('2024-03-01T23:59:59-05:00', '0'),
    ('2024-03-02T00:00:00-05:00', '40'),
    ('2024-04-01T11:59:59-04:00', '40'),
    ('2024-04-01T12:00:01-04:00', '40'),
    ('2024-05-01T23:59:59-04:00', '40'),
    ('2024-05-02T00:00:00-04:00', '0'),
])
def test_calendar_window(database: DBHandler, replacement: str, denied: str) -> None:
    """The first day is before spring DST. The entire last day qualifies, past 30 * 24h."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    buy = Timestamp(int(datetime.fromisoformat(replacement).timestamp()))
    _, sale_id, buy_id, final_id = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-80), HistoryEventType.RECEIVE, '10'),
            make_evm_event(_at(0), HistoryEventType.SPEND, '10'),
            make_evm_event(buy, HistoryEventType.RECEIVE, '10', location_label=TEST_ADDR2),
            make_evm_event(_at(90), HistoryEventType.SPEND, '10'),
        ],
        price_map={(A_ETH, ts): price for ts, price in (
            (_at(-80), 10), (_at(0), 6), (buy, 10), (_at(90), 15),
        )},
        method=CostBasisMethod.CANADA,
        wallet_based_cost_tracking=True,
    )
    rows = query_events_cost_basis(database, [sale_id, buy_id, final_id])['entries']
    assert rows[str(sale_id)][0]['superficial_loss'] == denied
    assert rows[str(sale_id)][0]['realized_pnl'] == str(FVal(denied) - 40)
    assert rows[str(buy_id)][0].get('superficial_loss', '0') == (
        denied if buy > _at(0) else '0'
    )
    assert rows[str(final_id)][0]['basis_removed'] == str(100 + FVal(denied))
    assert rows[str(final_id)][0]['realized_pnl'] == str(50 - FVal(denied))


def test_replacement_gone_at_end_of_window(database: DBHandler) -> None:
    _, sale, _, second, _, final = _run(database, [
        (-60, 10, 10), (0, -10, 6), (1, 4, 10), (30, -4, 12), (31, 4, 10), (75, -4, 10),
    ])
    assert sale['superficial_loss'] == '0'
    assert sale['realized_pnl'] == '-40'
    assert second['realized_pnl'] == '8'
    assert final['basis_removed'] == '40'
    assert final['realized_pnl'] == '0'


def test_chained_superficial_losses(database: DBHandler) -> None:
    """Each overlapping sale uses the adjusted cost and its own end-of-window balance."""
    _, sale, first_buy, resale, second_buy, final, _, later = _run(database, [
        (-60, 10, 10), (0, -10, 6), (1, 10, 7), (10, -10, 8), (11, 10, 9),
        (60, -10, 15), (90, 1, 1), (100, -1, 2),
    ])
    assert sale['superficial_loss'] == first_buy['superficial_loss'] == '40'
    assert sale['realized_pnl'] == '0'
    assert resale['basis_removed'] == '110'
    assert resale['superficial_loss'] == second_buy['superficial_loss'] == '30'
    assert resale['realized_pnl'] == '0'
    assert final['basis_removed'] == '120'
    assert final['realized_pnl'] == '30'
    assert later['realized_pnl'] == '1'


def test_incremental_overlapping_partial_sales(database: DBHandler) -> None:
    """A later receipt changes both sales, including the average used for the second loss."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, _at(day)): price for day, price in (
        (-60, 10), (0, 4), (10, 4), (20, 5), (90, 12),
    )}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, sale, second = run_cost_basis(
            database=database,
            events=[
                make_evm_event(_at(-60), HistoryEventType.RECEIVE, '80'),
                make_evm_event(_at(0), HistoryEventType.SPEND, '20'),
                make_evm_event(_at(10), HistoryEventType.SPEND, '10'),
            ],
            price_map=prices,
            method=CostBasisMethod.CANADA,
        )
        entries = query_events_cost_basis(database, [sale, second])['entries']
        assert entries[str(sale)][0]['realized_pnl'] == '-120'
        assert entries[str(second)][0]['realized_pnl'] == '-60'
        run_cost_basis(database, [
            make_evm_event(_at(20), HistoryEventType.RECEIVE, '10'),
        ], price_map=prices)
        final, = run_cost_basis(database, [
            make_evm_event(_at(90), HistoryEventType.SPEND, '60'),
        ], price_map=prices)
    entries = query_events_cost_basis(database, [sale, second, final])['entries']
    assert entries[str(sale)][0]['realized_pnl'] == '-60'
    assert entries[str(sale)][0]['basis_remaining'] == '660'
    assert entries[str(second)][0]['basis_removed'] == '110'
    assert entries[str(second)][0]['superficial_loss'] == '70'
    assert entries[str(second)][0]['realized_pnl'] == '0'
    assert FVal(entries[str(final)][0]['basis_removed']).is_close('670', max_diff='1e-70')
    assert FVal(entries[str(final)][0]['realized_pnl']).is_close('50', max_diff='1e-70')


def test_repurchase_after_a_gain(database: DBHandler) -> None:
    _, sale, buy, final = _run(database, [
        (-60, 10, 10), (0, -4, 15), (5, 4, 7), (60, -10, 10),
    ])
    assert 'superficial_loss' not in sale and 'superficial_loss' not in buy
    assert sale['realized_pnl'] == '20'
    assert final['basis_removed'] == '88'
    assert final['realized_pnl'] == '12'


def test_forked_holdings_count_toward_closing_balance(database: DBHandler) -> None:
    """Five of the inherited units are still held after disposing of both replacements."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    buy, sale, repurchase, resale = (Timestamp(ETH_DAO_FORK_TS + n) for n in (-1, 1, 2, 3))
    prices = {(A_ETH, buy): 10, (A_ETC, sale): 6, (A_ETC, repurchase): 8, (A_ETC, resale): 20}
    _, sale_id, _, resale_id = run_cost_basis(database, [
        make_evm_event(buy, HistoryEventType.RECEIVE, '10'),
        make_evm_event(sale, HistoryEventType.SPEND, '5', asset=A_ETC),
        make_evm_event(repurchase, HistoryEventType.RECEIVE, '2', asset=A_ETC),
        make_evm_event(resale, HistoryEventType.SPEND, '2', asset=A_ETC),
    ], prices, method=CostBasisMethod.CANADA)
    rows = query_events_cost_basis(database, [sale_id, resale_id])['entries']
    assert rows[str(sale_id)][0]['superficial_loss'] == '8'
    assert rows[str(sale_id)][0]['basis_remaining'] == '58'
    assert FVal(rows[str(resale_id)][0]['basis_removed']).is_close(FVal(148) / 7, max_diff='1e-70')


def test_pooled_transfer_is_not_a_purchase(database: DBHandler) -> None:
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    _, sale, _, final = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-80), HistoryEventType.RECEIVE, '10'),
            make_evm_event(_at(0), HistoryEventType.SPEND, '5'),
            make_evm_event(_at(5), HistoryEventType.TRANSFER, '5', address=TEST_ADDR2),
            make_evm_event(_at(60), HistoryEventType.SPEND, '5', location_label=TEST_ADDR2),
        ],
        price_map={(A_ETH, _at(-80)): 10, (A_ETH, _at(0)): 6, (A_ETH, _at(60)): 15},
        method=CostBasisMethod.CANADA,
        wallet_based_cost_tracking=True,
    )
    entries = query_events_cost_basis(database, [sale, final])['entries']
    assert entries[str(sale)][0]['superficial_loss'] == '0'
    assert entries[str(sale)][0]['realized_pnl'] == '-20'
    assert entries[str(final)][0]['basis_removed'] == '50'


@pytest.mark.parametrize(('kind', 'subtype'), [
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
    (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.RECEIVE),
])
@pytest.mark.parametrize('arrival_day', [-5, 5])
@pytest.mark.parametrize(('first_day', 'recent_purchase'), [
    (-60, False), (-10, False), (-60, True),
])
def test_standalone_arrival_is_not_a_purchase(
        database: DBHandler,
        kind: HistoryEventType,
        subtype: HistoryEventSubType,
        arrival_day: int,
        first_day: int,
        recent_purchase: bool,
) -> None:
    """An arrival with no acquisition date counts for closing ownership, never purchases."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, _at(i)): 10 for i in (first_day, -10, arrival_day)}
    prices[A_ETH, _at(0)] = 6
    before = [make_evm_event(_at(first_day), HistoryEventType.RECEIVE, '10')]
    if recent_purchase:
        before.append(make_evm_event(_at(-10), HistoryEventType.RECEIVE, '2'))
    arrival = make_evm_event(_at(arrival_day), kind, '5', subtype)
    if arrival_day < 0:
        before.append(arrival)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, before, prices, method=CostBasisMethod.CANADA)
        sale, *_ = run_cost_basis(database, [
            make_evm_event(_at(0), HistoryEventType.SPEND, '12' if recent_purchase else '5'),
            *([arrival] if arrival_day > 0 else []),
        ], prices)
        incremental = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
        with database.user_write() as cursor:
            database.wipe_cost_basis(cursor)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0] == incremental
        assert incremental['superficial_loss'] == ('8' if recent_purchase else '0')
        assert incremental['realized_pnl'] == ('-40' if recent_purchase else '-20')


@pytest.mark.parametrize('wrapped', [True, False])
def test_pre_sale_purchase_and_return_of_principal(database: DBHandler, wrapped: bool) -> None:
    """After selling every liquid unit, a transfer back cannot lose the denied loss."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    if wrapped:
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
        tx_ref = make_evm_tx_hash()
        initial = [make_evm_event(_at(-90), HistoryEventType.RECEIVE, '5')]
        withdrawal = [
            make_evm_event(
                _at(5), HistoryEventType.DEPOSIT, '5', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=A_DAI, tx_ref=tx_ref,
            ),
            make_evm_event(
                _at(5), HistoryEventType.RECEIVE, '5', HistoryEventSubType.RECEIVE_WRAPPED,
                tx_ref=tx_ref, sequence_index=1,
            ),
        ]
        initial.append(make_evm_event(_at(-80), HistoryEventType.RECEIVE, '5', asset=A_DAI))
    else:
        initial = [
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '10'),
            make_evm_event(
                _at(-80), HistoryEventType.DEPOSIT, '5', HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                counterparty='aave-v2',
            ),
        ]
        withdrawal = [make_evm_event(
            _at(5), HistoryEventType.WITHDRAWAL, '5', HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            counterparty='aave-v2',
        )]
    prices = {
        (A_ETH, _at(-90)): 10, (A_DAI, _at(-80)): 10, (A_ETH, _at(-1)): 10,
        (A_ETH, _at(0)): 6, (A_ETH, _at(60)): 15,
    }
    ids = run_cost_basis(database, [
        *initial,
        make_evm_event(_at(-1), HistoryEventType.RECEIVE, '5'),
        make_evm_event(_at(0), HistoryEventType.SPEND, '10'),
        *withdrawal,
        make_evm_event(_at(60), HistoryEventType.SPEND, '5'),
    ], prices, method=CostBasisMethod.CANADA)
    sale, receipt, final = ids[3], ids[-2], ids[-1]
    result = query_events_cost_basis(database, [sale, receipt, final])['entries']
    assert result[str(sale)][0]['superficial_loss'] == '20'
    assert result[str(sale)][0]['realized_pnl'] == '-20'
    assert result[str(final)][0]['basis_removed'] == '70'
    assert result[str(final)][0]['realized_pnl'] == '5'
    if wrapped:
        assert result[str(receipt)][0]['superficial_loss'] == '20'
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM cost_basis_checkpoints')
        database.set_static_cache(
            cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS, str(_at(60) * 1000),
        )
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [final])['entries'][str(final)] == result[str(final)]


def test_protocol_principal_in_average_and_closing_balance(database: DBHandler) -> None:
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    _, _, _, sale, _, final = run_cost_basis(database, [
        make_evm_event(_at(-90), HistoryEventType.RECEIVE, '32'),
        make_evm_event(
            _at(-80), HistoryEventType.DEPOSIT, '32', HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            counterparty='aave-v2',
        ),
        make_evm_event(_at(-1), HistoryEventType.RECEIVE, '8'),
        make_evm_event(_at(0), HistoryEventType.SPEND, '8'),
        make_evm_event(
            _at(40), HistoryEventType.WITHDRAWAL, '32', HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            counterparty='aave-v2',
        ),
        make_evm_event(_at(60), HistoryEventType.SPEND, '32'),
    ], {
        (A_ETH, _at(-90)): 1000, (A_ETH, _at(-1)): 2000, (A_ETH, _at(0)): 1000,
        (A_ETH, _at(60)): 1500,
    }, method=CostBasisMethod.CANADA)
    result = query_events_cost_basis(database, [sale, final])['entries']
    assert result[str(sale)][0]['basis_removed'] == '9600'
    assert result[str(sale)][0]['superficial_loss'] == '1600'
    assert result[str(sale)][0]['realized_pnl'] == '0'
    assert result[str(final)][0]['basis_removed'] == '40000'
    assert result[str(final)][0]['realized_pnl'] == '8000'


@pytest.mark.parametrize('transfer', [True, False])
def test_canadian_custody_updates_touch_only_moved_balances(transfer: bool) -> None:
    """Moving principal and adding new purchases should each take linear work in aggregate."""
    count = 64
    principal = FVal(32)
    wallet = Bucket('', None, None, A_ETH.identifier)
    lots = BucketLots[Bucket](DBSettings(cost_basis_method=CostBasisMethod.CANADA))
    canada = CanadianACB(lots)
    lots.obtain(wallet, '1', count * principal, FVal(10), _at(-60))

    def deposit() -> None:
        for i in range(count):
            lots.transfer(wallet, validator_eth2_bucket(i), A_ETH, principal)

    if not transfer:
        deposit()
    with (
        patch.object(lots, '_for_write', wraps=lots._for_write) as writes,
        patch.object(lots, 'amount_remaining', wraps=lots.amount_remaining) as reads,
    ):
        if transfer:
            deposit()
        else:
            for i in range(count):
                lots.obtain(wallet, str(i + 2), principal, FVal(30), _at(0))
                assert canada.quantity(A_ETH.identifier) == (count + i + 1) * principal
        assert writes.call_count <= 4 * count
        assert reads.call_count <= 4 * count

    expected = principal * (10 if transfer else 20)
    assert lots.basis_remaining(validator_eth2_bucket(0)) == expected
    assert lots.basis_remaining(validator_eth2_bucket(count - 1)) == expected
    assert canada.quantity(A_ETH.identifier) == count * principal * (1 if transfer else 2)
    sale = lots.spend(validator_eth2_bucket(0), A_ETH, principal, _at(60))
    assert sale.taxable_basis == expected


@pytest.mark.parametrize('extract', [True, False])
def test_canadian_single_bucket_multilot_rounding(extract: bool) -> None:
    """Without a denial or a second custodian, preserve ACB's per-lot rounding exactly."""
    wallet = Bucket('', None, None, A_ETH.identifier)

    def remaining(method: CostBasisMethod) -> FVal:
        lots = BucketLots[Bucket](DBSettings(cost_basis_method=method))
        if method == CostBasisMethod.CANADA:
            CanadianACB(lots)
        lots.obtain(wallet, '1', FVal(1), FVal(10), _at(-60))
        lots.obtain(wallet, '2', FVal(2), FVal(20), _at(-50))
        if extract:
            lots.extract(wallet, A_ETH, FVal(2))
        else:
            lots.spend(wallet, A_ETH, FVal(2), _at(0))
        return lots.basis_remaining(wallet)

    assert remaining(CostBasisMethod.CANADA) == remaining(CostBasisMethod.ACB)


def test_canadian_fork_preserves_small_remaining_lot() -> None:
    """The fork's shared total must keep all units, even below the rounded bucket amount."""
    wallet = Bucket('', None, None, A_ETH.identifier)
    child = wallet._replace(asset=A_ETC.identifier)
    lots = BucketLots[Bucket](DBSettings(cost_basis_method=CostBasisMethod.CANADA))
    canada = CanadianACB(lots)
    tiny = FVal('1e-90')
    lots.obtain(wallet, '1', FVal(32), FVal(10), _at(-60))
    lots.obtain(wallet, '2', tiny, FVal(10), _at(-50))
    assert lots.inherit_lots(wallet, child, _at(-90))
    state = canada.serialize_state()
    lots.restore_state(*lots.serialize_state())
    canada.restore_state(state)
    assert lots.spend(child, A_ETC, FVal(32), _at(0)).taxable_basis == 320
    assert canada.quantity(child.asset) == tiny
    assert lots.basis_remaining(child) == tiny * 10
    lots.drop_bucket(wallet)
    assert canada.quantity(wallet.asset) == 0
    assert canada.quantity(child.asset) == tiny


def test_identical_pool_rounding_after_checkpoint(database: DBHandler) -> None:
    """Reopening an empty wallet changes insertion order, but not who gets the final digit."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {
        (A_ETH, _at(-90)): '1', (A_ETH, _at(-5)): '1', (A_ETH, _at(0)): '0.5',
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '2'),
            *[make_evm_event(
                _at(day), HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                counterparty=protocol,
            ) for day, protocol in [(-80, 'aave-v2'), (-79, 'aave-v3')]],
            make_evm_event(_at(-5), HistoryEventType.RECEIVE, '2'),
        ], prices, method=CostBasisMethod.CANADA)
        sale, = run_cost_basis(database, [
            make_evm_event(_at(0), HistoryEventType.SPEND),
        ], prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['superficial_loss'] == '0.5'
    assert FVal(row['basis_remaining']).is_close(FVal('3.5') / 3, max_diff='1e-70')
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0] == row


@pytest.mark.parametrize('protocol', [CPT_THEGRAPH, CPT_HARVEST_FINANCE])
def test_mixed_staking_rewards(database: DBHandler, protocol: str) -> None:
    """Only five new units on a 105-unit payout replace the ten sold at a loss."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    asset = A_GRT if protocol == CPT_THEGRAPH else Asset(FARM_TOKEN_ID)
    address = HARVEST_AUTO_STAKE if protocol == CPT_HARVEST_FINANCE else None
    deposit = make_evm_event(
        _at(-80), HistoryEventType.STAKING, '100', HistoryEventSubType.DEPOSIT_ASSET, asset,
        counterparty=protocol, address=address,
    )
    if protocol == CPT_HARVEST_FINANCE:
        deposit.extra_data = {
            'harvest_shares_before': '0', 'harvest_shares_after': str(4 * 10**18),
        }
    prices = {(asset, _at(day)): price for day, price in [(-90, 10), (0, 6), (5, 8), (60, 14)]}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '110', asset=asset),
            deposit,
        ], prices, method=CostBasisMethod.CANADA, auto_create_profit_events=False)
        sale, _, final = run_cost_basis(database, [
            make_evm_event(_at(0), HistoryEventType.SPEND, '10', asset=asset),
            make_evm_event(
                _at(5), HistoryEventType.STAKING, '105', HistoryEventSubType.REMOVE_ASSET, asset,
                counterparty=protocol, address=address,
            ),
            make_evm_event(_at(60), HistoryEventType.SPEND, '105', asset=asset),
        ], prices)
    rows = query_events_cost_basis(database, [sale, final])['entries']
    assert rows[str(sale)][0]['superficial_loss'] == '20'
    assert rows[str(sale)][0]['realized_pnl'] == '-20'
    assert FVal(rows[str(final)][0]['basis_removed']).is_close('1060', max_diff='1e-70')
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert rows == query_events_cost_basis(database, [sale, final])['entries']


@pytest.mark.parametrize('additional_stake', [0, 10])
def test_migrated_stake_rewards(database: DBHandler, additional_stake: int) -> None:
    """A Graph migration moves principal to L2. Only the five rewards are new purchases."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    migration = make_evm_event(
        _at(-100), HistoryEventType.INFORMATIONAL, '1000', asset=A_GRT, counterparty=CPT_THEGRAPH,
    )
    migration.extra_data = {'delegator_l2': TEST_ADDR2}
    events = [
        make_evm_event(_at(-150), HistoryEventType.RECEIVE, '1000', asset=A_GRT),
        make_evm_event(
            _at(-140), HistoryEventType.STAKING, '1000', HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_GRT, counterparty=CPT_THEGRAPH,
        ),
        migration,
        make_evm_event(
            _at(-90), HistoryEventType.RECEIVE, '20', asset=A_GRT_ARB,
            location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
        ),
    ]
    if additional_stake:
        events.append(make_evm_event(
            _at(-88), HistoryEventType.STAKING, str(additional_stake),
            HistoryEventSubType.DEPOSIT_ASSET, asset=A_GRT_ARB, counterparty=CPT_THEGRAPH,
            location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
        ))
    events.append(make_evm_event(
        _at(-5), HistoryEventType.STAKING, str(1005 + additional_stake),
        HistoryEventSubType.REMOVE_ASSET, asset=A_GRT_ARB, counterparty=CPT_THEGRAPH,
        location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
    ))
    prices = {
        (A_GRT, _at(-150)): 10, (A_GRT_ARB, _at(-90)): 10,
        (A_GRT_ARB, _at(-5)): 10, (A_GRT_ARB, _at(0)): 6,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(
            database, events, prices, method=CostBasisMethod.CANADA,
            auto_create_profit_events=False,
        )
        sale, = run_cost_basis(database, [make_evm_event(
            _at(0), HistoryEventType.SPEND, '10', asset=A_GRT_ARB,
            location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
        )], prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['superficial_loss'] == '20'
    assert row['realized_pnl'] == '-20'
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0] == row


@pytest.mark.parametrize('purchase_day', [-5, 5])
def test_blocked_wallet_cannot_replace_sale(database: DBHandler, purchase_day: int) -> None:
    """A receipt skipped after an invalid amount must not suppress another wallet's loss."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, _at(-90)): 10, (A_ETH, _at(purchase_day)): 8, (A_ETH, _at(0)): 6}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '10', location_label=TEST_ADDR2),
            make_evm_event(_at(-12), HistoryEventType.RECEIVE, '-1'),
        ], prices, method=CostBasisMethod.CANADA)
        skipped, sale = run_cost_basis(database, [
            make_evm_event(_at(purchase_day), HistoryEventType.RECEIVE, '5'),
            make_evm_event(_at(0), HistoryEventType.SPEND, '5', location_label=TEST_ADDR2),
        ], prices)
    rows = query_events_cost_basis(database, [skipped, sale])['entries']
    assert str(skipped) not in rows
    assert rows[str(sale)][0]['superficial_loss'] == '0'
    assert rows[str(sale)][0]['realized_pnl'] == '-20'
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [skipped, sale])['entries'] == rows


def test_ignored_basis_transfer_does_not_reduce_closing_balance(database: DBHandler) -> None:
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_DAI)
    tx_ref = make_evm_tx_hash()
    _, sale, _, deposit, _ = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-60), HistoryEventType.RECEIVE, '0.5'),
            make_evm_event(_at(0), HistoryEventType.SPEND, '0.5'),
            make_evm_event(_at(5), HistoryEventType.RECEIVE, '0.125'),
            make_evm_event(
                _at(6), HistoryEventType.DEPOSIT, '0.125',
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED, tx_ref=tx_ref,
            ),
            make_evm_event(
                _at(6), HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_DAI, tx_ref=tx_ref, sequence_index=1,
            ),
        ],
        price_map={(A_ETH, _at(-60)): 100, (A_ETH, _at(0)): 60, (A_ETH, _at(5)): 75},
        method=CostBasisMethod.CANADA,
    )
    entries = query_events_cost_basis(database, [sale, deposit])['entries']
    assert str(deposit) not in entries
    assert entries[str(sale)][0]['superficial_loss'] == '5'
    assert entries[str(sale)][0]['realized_pnl'] == '-15'


@pytest.mark.parametrize(('protocol', 'burn_rule', 'method', 'transfer'), [
    (CPT_WETH, CPT_WETH, CostBasisMethod.CANADA, True),
    (CPT_AAVE_V2, CPT_AAVE_V2, CostBasisMethod.CANADA, True),
    (CPT_WETH, None, CostBasisMethod.CANADA, True),
    (CPT_AAVE_V2, None, CostBasisMethod.CANADA, True),
    (CPT_WETH, CPT_WETH, CostBasisMethod.ACB, False),
    ('custom', 'custom', CostBasisMethod.CANADA, False),
])
def test_canada_protocol_redemption(
        database: DBHandler,
        protocol: str,
        burn_rule: str | None,
        method: CostBasisMethod,
        transfer: bool,
) -> None:
    """Returning principal neither replaces the sold ETH nor revalues the wrapped unit."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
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
        counterparty=burn_rule, taxable=False, count_cost_basis_pnl=False,
    )
    wrapped = (
        Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')
        if protocol == CPT_AAVE_V2 else A_WETH
    )
    wrap, unwrap = make_evm_tx_hash(), make_evm_tx_hash()
    prices = {
        (A_ETH, _at(-90)): 100, (A_ETH, _at(-70)): 100, (wrapped, _at(-70)): 100,
        (A_ETH, _at(0)): 60, (wrapped, _at(3)): 125, (A_ETH, _at(3)): 125,
        (A_ETH, _at(60)): 200,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, _, _, sale = run_cost_basis(database, [
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '2'),
            make_evm_event(
                _at(-70), HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                counterparty=protocol, tx_ref=wrap,
            ), make_evm_event(
                _at(-70), HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=wrapped, counterparty=protocol, tx_ref=wrap, sequence_index=1,
            ),
            make_evm_event(_at(0), HistoryEventType.SPEND),
        ], prices, method=method, main_currency=Asset('CAD').resolve_to_fiat_asset())
        burn, receipt, final = run_cost_basis(database, [
            make_evm_event(
                _at(3), HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
                asset=wrapped, counterparty=protocol, tx_ref=unwrap,
            ), make_evm_event(
                _at(3), HistoryEventType.WITHDRAWAL, '1', HistoryEventSubType.REDEEM_WRAPPED,
                counterparty=protocol, tx_ref=unwrap, sequence_index=1,
            ),
            make_evm_event(_at(60), HistoryEventType.SPEND),
        ], prices)
    rows = query_events_cost_basis(database, [sale, receipt, final])['entries']
    if not transfer:
        assert rows[str(receipt)][0]['basis_source'] == 'price_oracle'
        return

    assert rows[str(sale)][0]['superficial_loss'] == '0'
    assert rows[str(sale)][0]['realized_pnl'] == '-40'
    assert rows[str(receipt)][0]['basis_source'] == 'transfer_in'
    assert rows[str(receipt)][0]['basis_per_unit'] == '100'
    assert rows[str(final)][0]['basis_removed'] == '100'
    assert rows[str(final)][0]['realized_pnl'] == '100'
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
    assert result['total_realized_pnl'] == '60'
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sale, receipt, final])['entries'] == rows

    # An explicit user rule still wins, even with the same flags as the default.
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        counterparty=protocol, taxable=False, count_cost_basis_pnl=False, event_ids=[burn],
    )
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(
        database, [receipt],
    )['entries'][str(receipt)][0]['basis_source'] == 'price_oracle'


def test_canada_ignored_redemption(database: DBHandler) -> None:
    """Default burn/receipt pairs reserved before ordinary transfer matching skip both legs."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        taxable=False, count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_DAI)
    tx_ref = make_evm_tx_hash()
    _, sale, _, burn, receipt, final = run_cost_basis(database, [
        make_evm_event(_at(-90), HistoryEventType.RECEIVE, '10'),
        make_evm_event(_at(0), HistoryEventType.SPEND, '10'),
        make_evm_event(_at(5), HistoryEventType.RECEIVE, '5'),
        make_evm_event(
            _at(6), HistoryEventType.SPEND, '5', HistoryEventSubType.RETURN_WRAPPED,
            counterparty='yearn-v2', tx_ref=tx_ref,
        ),
        make_evm_event(
            _at(6), HistoryEventType.WITHDRAWAL, '5', HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_DAI, counterparty='yearn-v2', tx_ref=tx_ref, sequence_index=1,
        ),
        make_evm_event(_at(60), HistoryEventType.SPEND, '5'),
    ], {
        (A_ETH, _at(-90)): 10, (A_ETH, _at(0)): 6, (A_ETH, _at(5)): 8, (A_ETH, _at(60)): 15,
    }, method=CostBasisMethod.CANADA)
    rows = query_events_cost_basis(database, [sale, burn, receipt, final])['entries']
    assert str(burn) not in rows and str(receipt) not in rows
    assert rows[str(sale)][0]['superficial_loss'] == '20'
    assert rows[str(final)][0]['basis_removed'] == '60'


@pytest.mark.parametrize('capitalized', [True, False])
def test_canadian_swap_fees(database: DBHandler, capitalized: bool) -> None:
    """Only fees included in acquisition cost or net proceeds affect the deferred loss."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    _, _, _, sale, _, _, _, buy, final = run_cost_basis(
        database=database,
        events=[
            *make_swap_events(
                _at(-60), spend=(A_USD, '100'), receive=(A_ETH, '10'), fee=(A_USD, '2'),
            ),
            *make_swap_events(
                _at(0), spend=(A_ETH, '10'), receive=(A_USD, '60'), fee=(A_USD, '4'),
            ),
            *make_swap_events(_at(5), spend=(A_USD, '70'), receive=(A_ETH, '10')),
            make_evm_event(_at(60), HistoryEventType.SPEND, '10'),
        ],
        price_map={(A_ETH, _at(60)): 15},
        method=CostBasisMethod.CANADA,
        include_fees_in_cost_basis=capitalized,
        main_currency=A_USD,
    )
    rows = query_events_cost_basis(database, [sale, buy, final])['entries']
    assert rows[str(sale)][0]['basis_removed'] == ('102' if capitalized else '100')
    assert rows[str(sale)][0]['proceeds'] == ('56' if capitalized else '60')
    assert rows[str(sale)][0]['realized_pnl'] == '0'
    assert rows[str(buy)][0]['superficial_loss'] == ('46' if capitalized else '40')
    assert rows[str(final)][0]['basis_removed'] == ('116' if capitalized else '110')
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
    assert result['total_realized_pnl'] == '34'


def test_expense_and_replacement_income_keep_their_market_value(database: DBHandler) -> None:
    """An expense of 6 plus a 4 capital loss cannot defer the whole 10 spent."""
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.FEE, count_entire_amount_spend=True,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.STAKING, HistoryEventSubType.REWARD)
    _, fee, reward, final = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-60), HistoryEventType.RECEIVE),
            make_evm_event(_at(0), HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE),
            make_evm_event(_at(5), HistoryEventType.STAKING, '1', HistoryEventSubType.REWARD),
            make_evm_event(_at(60), HistoryEventType.SPEND),
        ],
        price_map={(A_ETH, _at(day)): price for day, price in [
            (-60, 10), (0, 6), (5, 8), (60, 13),
        ]},
        method=CostBasisMethod.CANADA,
    )
    rows = query_events_cost_basis(database, [fee, reward, final])['entries']
    assert rows[str(fee)][0]['realized_pnl'] == '-6'
    assert rows[str(fee)][0]['superficial_loss'] == '4'
    assert rows[str(reward)][0]['basis_per_unit'] == '8'
    assert rows[str(reward)][0]['superficial_loss'] == '4'
    assert rows[str(final)][0]['basis_removed'] == '12'
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), group_by=None)
    assert result['total_realized_pnl'] == '3'  # -6 expense + 8 income + 1 gain


@pytest.mark.parametrize('keep_checkpoints', [False, True])
def test_replay_deferred_loss(database: DBHandler, keep_checkpoints: bool) -> None:
    """A retained sale and a checkpoint between sale and repurchase both carry the adjustment."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, _at(day)): price for day, price in [(-60, 10), (0, 6), (1, 8), (60, 15)]}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, sale, _ = run_cost_basis(
            database=database,
            events=[
                make_evm_event(_at(-60), HistoryEventType.RECEIVE, '10'),
                make_evm_event(_at(0), HistoryEventType.SPEND, '10'),
                make_evm_event(_at(1), HistoryEventType.RECEIVE, '10'),
            ],
            price_map=prices,
            method=CostBasisMethod.CANADA,
        )
    with database.user_write() as cursor:
        # Force either replay from the beginning or restoration just before the replacement.
        cursor.execute('DELETE FROM cost_basis_checkpoints WHERE timestamp > ?', (
            _at(1) * 1000 if keep_checkpoints else 0,
        ))
        checkpoint = cursor.execute(
            "SELECT timestamp, json_array_length(state, '$.canada.pending') "
            'FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()
        assert checkpoint == ((_at(1) * 1000, 1) if keep_checkpoints else None)
    final, = run_cost_basis(
        database=database,
        events=[make_evm_event(_at(60), HistoryEventType.SPEND, '10')],
        price_map={(A_ETH, _at(60)): 15},
    )
    rows = query_events_cost_basis(database, [sale, final])['entries']
    assert rows[str(sale)][0]['superficial_loss'] == '40'
    assert rows[str(final)][0]['basis_removed'] == '120'
    assert rows[str(final)][0]['realized_pnl'] == '30'


def test_recalculate_sale_after_late_edit_and_deletion(database: DBHandler) -> None:
    """The 30th day can change a closed report. Day 31 cannot. Include a prior purchase
    restored from an earlier checkpoint in all recalculations.
    """
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, _at(d)): 6 if d == 0 else 10 for d in (-90, -15, 0, 30, 31, 80)}
    writer = DBHistoryEvents(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, _, sale, final = run_cost_basis(
            database=database,
            events=[
                make_evm_event(_at(-90), HistoryEventType.RECEIVE, '10'),
                make_evm_event(_at(-15), HistoryEventType.RECEIVE, '2'),
                make_evm_event(_at(0), HistoryEventType.SPEND, '10'),
                make_evm_event(_at(80), HistoryEventType.SPEND, '2'),
            ],
            price_map=prices,
            method=CostBasisMethod.CANADA,
        )

        def check_loss(expected: str) -> None:
            rows = query_events_cost_basis(database, [sale, final])['entries']
            assert rows[str(sale)][0]['superficial_loss'] == expected
            assert rows[str(sale)][0]['realized_pnl'] == str(FVal(expected) - 40)

        check_loss('8')
        late = make_evm_event(_at(31), HistoryEventType.RECEIVE, '3')
        with database.user_write() as cursor:
            late.identifier = writer.add_history_event(cursor, late)
        assert late.identifier is not None
        assert query_events_cost_basis(database, [sale])['stale'] == []
        run_cost_basis(database, price_map=prices)
        check_loss('8')

        for count, denied in [(3, '20'), (5, '28')]:
            late.amount = FVal(count)
            late.timestamp = TimestampMS(_at(30) * 1000)
            with database.user_write() as cursor:
                writer.edit_history_event(cursor, late, mapping_state=None)
            assert query_events_cost_basis(database, [sale])['stale'] == [sale]
            query = HistoryEventFilterQuery.make(to_ts=_at(0))
            assert query_pnl_report_summary(database, query)['health']['stale'] is True
            run_cost_basis(database, price_map=prices)
            check_loss(denied)

        assert writer.delete_history_events_by_identifier(
            [late.identifier], force_delete=True,
        ) is None
        assert query_events_cost_basis(database, [sale])['stale'] == [sale]
        run_cost_basis(database, price_map=prices)
        check_loss('8')
        assert query_events_cost_basis(database, [final])['entries'][str(final)][0]['basis_removed'] == '28'  # noqa: E501

        # No loss should leak into ordinary ACB. A switch back must restore it from history.
        for method, expected in [(CostBasisMethod.ACB, '-40'), (CostBasisMethod.CANADA, '-32')]:
            with database.user_write() as cursor:
                database.set_settings(cursor, ModifiableDBSettings(cost_basis_method=method))
                assert cursor.execute('SELECT 1 FROM cost_basis_checkpoints').fetchone() is None
                marker = database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS)
                assert marker == '0'
            run_cost_basis(database, price_map=prices)
            rows = query_events_cost_basis(database, [sale])
            assert rows['method'] == method.serialize()
            assert rows['entries'][str(sale)][0]['realized_pnl'] == expected


def test_initial_purchase_alone_is_not_replacement(database: DBHandler) -> None:
    """CRA 2005-0150811E5, second enquiry. A partial sale needs a secondary acquisition.

    https://taxinterpretations.com/cra/severed-letters/2005-0150811e5
    """
    _, sale, final = _run(database, [(-15, 10, 10), (0, -4, 6), (60, -6, 10)])
    assert sale['superficial_loss'] == '0'
    assert sale['realized_pnl'] == '-16'
    assert sale['basis_remaining'] == '60'
    assert final['realized_pnl'] == '0'


def test_cra_pre_sale_replacement(database: DBHandler) -> None:
    """The March 2, 2005 sale in CRA 2005-0150811E5 with dates shifted.

    https://taxinterpretations.com/cra/severed-letters/2005-0150811e5
    """
    _, _, sale, final = _run(database, [
        (-60, 100, 3), (-1, 100, 1), (0, -100, 1), (60, -100, 3),
    ])
    assert sale['basis_removed'] == '200'
    assert sale['superficial_loss'] == '100'
    assert sale['realized_pnl'] == '0'
    assert sale['basis_remaining'] == '300'
    assert final['realized_pnl'] == '0'


@pytest.mark.parametrize(('buy_first', 'denied'), [(True, '20'), (False, '40')])
def test_same_timestamp_sequence(database: DBHandler, buy_first: bool, denied: str) -> None:
    """Intra-day order still matters for the average, even though both trades enter P."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    tx_ref = make_evm_tx_hash()
    _, sale, _, final = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-60), HistoryEventType.RECEIVE, '10'),
            make_evm_event(
                _at(0), HistoryEventType.SPEND, '10', tx_ref=tx_ref, sequence_index=int(buy_first),
            ),
            make_evm_event(
                _at(0), HistoryEventType.RECEIVE, '10', tx_ref=tx_ref,
                sequence_index=int(not buy_first),
            ),
            make_evm_event(_at(60), HistoryEventType.SPEND, '10'),
        ],
        price_map={(A_ETH, _at(-60)): 10, (A_ETH, _at(0)): 6, (A_ETH, _at(60)): 10},
        method=CostBasisMethod.CANADA,
    )
    entries = query_events_cost_basis(database, [sale, final])['entries']
    assert entries[str(sale)][0]['superficial_loss'] == denied
    assert entries[str(sale)][0]['realized_pnl'] == '0'
    assert entries[str(final)][0]['basis_removed'] == '100'


def test_ignored_swap_and_unrelated_purchase(database: DBHandler) -> None:
    """Ignore both sides of a filtered swap and never use a different asset as a replacement."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_USD)
    _, sale, _, _, ignored = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-60), HistoryEventType.RECEIVE, '10'),
            make_evm_event(_at(0), HistoryEventType.SPEND, '5'),
            make_evm_event(_at(1), HistoryEventType.RECEIVE, '5', asset=A_DAI),
            *make_swap_events(_at(5), spend=(A_USD, '40'), receive=(A_ETH, '5')),
        ],
        price_map={(A_ETH, _at(-60)): 10, (A_ETH, _at(0)): 6, (A_DAI, _at(1)): 1},
        method=CostBasisMethod.CANADA,
    )
    entries = query_events_cost_basis(database, [sale, ignored])['entries']
    assert str(ignored) not in entries
    assert entries[str(sale)][0]['superficial_loss'] == '0'
    assert entries[str(sale)][0]['realized_pnl'] == '-20'


def test_late_purchase_and_sale_at_window_end(database: DBHandler) -> None:
    """Adding a late purchase may create a denial, and a later same-day disposal may undo it."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    sale_time = _at(0)
    buy = Timestamp(int(datetime.fromisoformat('2024-05-01T23:59:58-04:00').timestamp()))
    last = Timestamp(buy + 1)
    prices = {(A_ETH, _at(-90)): 10, (A_ETH, sale_time): 6, (A_ETH, buy): 8, (A_ETH, last): 9}
    _, sale = run_cost_basis(
        database=database,
        events=[
            make_evm_event(_at(-90), HistoryEventType.RECEIVE, '10'),
            make_evm_event(sale_time, HistoryEventType.SPEND, '10'),
        ],
        price_map=prices,
        method=CostBasisMethod.CANADA,
    )
    assert query_events_cost_basis(database, [sale])['entries'][str(sale)][0]['realized_pnl'] == '-40'  # noqa: E501
    repurchase, = run_cost_basis(database, [
        make_evm_event(buy, HistoryEventType.RECEIVE, '10'),
    ], price_map=prices)
    rows = query_events_cost_basis(database, [sale, repurchase])['entries']
    assert rows[str(sale)][0]['realized_pnl'] == '0'
    assert rows[str(repurchase)][0]['superficial_loss'] == '40'
    final, = run_cost_basis(database, [
        make_evm_event(last, HistoryEventType.SPEND, '10'),
    ], price_map=prices)
    rows = query_events_cost_basis(database, [sale, repurchase, final])['entries']
    assert rows[str(sale)][0]['realized_pnl'] == '-40'
    assert 'superficial_loss' not in rows[str(repurchase)][0]
    assert rows[str(final)][0]['basis_removed'] == '80'
    assert rows[str(final)][0]['realized_pnl'] == '10'
