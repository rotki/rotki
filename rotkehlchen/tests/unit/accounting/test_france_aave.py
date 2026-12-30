"""French cost basis for Aave V2 rewards, gateways and wallet claims."""
import csv
import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis, query_realized_pnl
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
)
from rotkehlchen.chain.ethereum.modules.aave.v2.constants import ETH_GATEWAYS
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_EUR, A_USDC, A_WETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.fixtures.france import (
    A3CRV,
    AUGUST,
    FEBRUARY,
    JANUARY,
    MARCH,
    NEXT_YEAR,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.tests.utils.wrapped import ADAI, AWETH, reserve_events
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = pytest.mark.usefixtures('french_accounting')


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('override', [
    'burn', 'withdrawal', 'withdrawal_rule', 'burn_transfer', 'burn_swap', None,
])
@pytest.mark.parametrize('interval', [1, 10000])
def test_french_override_interest(
        database: DBHandler,
        paired_supply: bool,
        override: str | None,
        interval: int,
) -> None:
    """A rule changes taxation, never the number of aTokens a wallet can burn."""
    prices = {
        (A_WETH, MARCH): 125, (AWETH, AUGUST): 200,
        (A_WETH, Timestamp(AUGUST + 1)): 200, (A_WETH, NEXT_YEAR): 200,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
        ], prices)
        burn, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount='1.2'),
            *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
        ], prices)
        if override is not None:
            outgoing = override.startswith('burn')
            add_accounting_rule(
                database, HistoryEventType.SPEND if outgoing else HistoryEventType.WITHDRAWAL,
                HistoryEventSubType.RETURN_WRAPPED if outgoing else
                HistoryEventSubType.REDEEM_WRAPPED,
                CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment={
                    'burn_transfer': TxAccountingTreatment.BASIS_TRANSFER,
                    'burn_swap': TxAccountingTreatment.SWAP,
                }.get(override),
                event_ids=(
                    None if override == 'withdrawal_rule' else [burn if outgoing else receipt]
                ),
            )
            run_cost_basis(database, price_map=prices)
        *_, last, _ = run_cost_basis(database, [
            *reserve_events(Timestamp(AUGUST + 1), supply=False, second_wallet=True),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '440'
    assert rows[str(last)][0]['portfolio_value'] == '200'
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == (
        '0' if override in ('withdrawal', 'withdrawal_rule') else '25'
    )
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('burned', 'amount', 'income'), [
    ('1', '1', '0'), ('1.0001', '1.0001', '0.0125'), ('1', '1.0001', '0.0125'),
])
def test_french_taxable_return(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        burned: str,
        amount: str,
        income: str,
) -> None:
    """A taxable receipt recognizes only the reward, including an exact return of principal."""
    prices = {(AWETH, AUGUST): 200}
    if income != '0':
        prices[A_WETH, MARCH] = 125
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
        ], prices)
        redemption = reserve_events(MARCH, supply=False, amount=amount)
        redemption[0].amount = FVal(burned)
        _, receipt, sale, _ = run_cost_basis(database, [
            *redemption,
            *make_swap_events(AUGUST, spend=(A_WETH, amount), receive=(A_EUR, '200')),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            CPT_AAVE_V2, taxable=True, count_cost_basis_pnl=False, event_ids=[receipt],
        )
        run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [receipt, sale])['entries']
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    if burned != amount:
        assert str(receipt) not in rows
        assert 'incomplete_swap' in report['report_readiness']['open_issues_by_kind']
        assert rows[str(sale)][0]['portfolio_value'] == '400'
        assert rows[str(sale)][0]['basis_removed'] == '50'
    else:
        assert query_realized_pnl(database, HistoryEventFilterQuery.make(
            identifiers=[receipt],
        ), None)['total_realized_pnl'] == income
        assert FVal(rows[str(sale)][0]['basis_removed']) == 100 + FVal(income)
        assert FVal(rows[str(sale)][0]['realized_pnl']) == 100 - FVal(income)
        assert report['total_realized_pnl'] == '100'
        assert report['report_readiness']['ready'] is True
    export = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files=(PnlExportFile.PNL_EVENTS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS),
        directory_path=tmp_path,
    )
    assert len(export.paths) == 2
    for path in export.paths:
        with path.open(encoding='utf-8') as file:
            amounts = [
                row['amount'] for row in csv.DictReader(file) if row['event_id'] == str(receipt)
            ]
        if burned != amount:
            assert amounts == []
        elif path.name.startswith('pnl_events'):
            assert amounts == ([] if amount == '1' else ['0.0001'])
        else:
            assert amounts == ['1']


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('by_id', [False, True])
@pytest.mark.parametrize(('amount', 'income'), [('1', '0'), ('1.2', '25')])
def test_french_supply_rule(
        database: DBHandler,
        interval: int,
        by_id: bool,
        amount: str,
        income: str,
) -> None:
    """A supply and its decoded mint create exactly one claim regardless of rule scope."""
    prices = {
        (A_WETH, FEBRUARY): 110, (AWETH, FEBRUARY): 110,
        (A_WETH, MARCH): 125, (AWETH, AUGUST): 200,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, deposit, mint = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
            event_ids=[deposit] if by_id else None,
        )
        run_cost_basis(database, price_map=prices)
        _, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount=amount),
            *make_swap_events(AUGUST, spend=(A_WETH, amount), receive=(A_EUR, '200')),
        ], prices)
    rows = query_events_cost_basis(database, [mint, sale])['entries']
    assert rows[str(mint)][0]['basis_source'] == 'price_oracle'
    assert rows[str(sale)][0]['portfolio_value'] == '200'
    assert FVal(rows[str(sale)][0]['basis_removed']) == 100 + FVal(income)
    assert rows[str(sale)][0]['basis_remaining'] == '0'
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == income
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired', [True, False])
@pytest.mark.parametrize('credited', [True, False])
@pytest.mark.parametrize('action', ['sale', 'liquidation', 'swap', 'pool'])
def test_french_unrecorded_accrual(
        database: DBHandler,
        interval: int,
        paired: bool,
        credited: bool,
        action: str,
) -> None:
    """Missing units on A's debit cannot consume B's physical claim or change its backing."""
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True, paired=paired),
        *make_swap_events(
            Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
            location_label=TEST_ADDR2,
        ),
        *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
    ]
    accrued = Timestamp(MARCH - 1)
    if credited:
        add_accounting_rule(
            database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
        )
        events.append(make_evm_event(
            accrued, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))

    if action == 'liquidation':
        debit = [make_evm_event(
            MARCH, HistoryEventType.LOSS, '1.2', HistoryEventSubType.LIQUIDATE,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        )]
    elif action == 'pool':
        tx = make_evm_tx_hash()
        debit = [
            make_evm_event(
                MARCH, HistoryEventType.DEPOSIT, '1.2', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=AWETH, counterparty=CPT_CURVE, tx_ref=tx,
            ),
            make_evm_event(
                MARCH, HistoryEventType.RECEIVE, '150', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A3CRV, counterparty=CPT_CURVE, tx_ref=tx, sequence_index=1,
            ),
        ]
    else:
        debit = make_swap_events(
            MARCH, spend=(AWETH, '1.2'), receive=(A_EUR if action == 'sale' else A_DAI, '150'),
        )
    prices = {
        (AWETH, accrued): 125, (AWETH, MARCH): 125, (A_WETH, MARCH): 125,
        (A_WETH, AUGUST): 200, (A_DAI, NEXT_YEAR): 1, (A3CRV, NEXT_YEAR): 1,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        first, *_ = run_cost_basis(database, debit, prices)
        burn, _, last, _ = run_cost_basis(database, [
            *reserve_events(AUGUST, supply=False, second_wallet=True),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ], prices)
    entries = query_events_cost_basis(database, [first, burn, last])['entries']
    if action == 'sale':
        assert entries[str(first)][0]['portfolio_value'] == '275'
        assert entries[str(first)][0]['proceeds'] == '150'
    assert entries[str(last)][0]['portfolio_value'] == (
        '350' if action in ('swap', 'pool') else '200'
    )
    with database.conn.read_ctx() as cursor:
        issues = list(cursor.execute(
            "SELECT id, event_identifier FROM data_issues WHERE kind='missing_cost_basis'",
        ))
    assert [event_id for _, event_id in issues] == ([] if credited else [first])
    assert query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=AUGUST, to_ts=AUGUST),
    ) == {issue_id for issue_id, _ in issues}


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('transfer', [False, True])
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('purchased', ['0', '0.4'])
def test_french_partial_wallet(
        database: DBHandler,
        purchased: str,
        transfer: bool,
        interval: int,
) -> None:
    """An unrelated supply cannot cover a sale or owned transfer with missing history."""
    prices = {(AWETH, MARCH): 125, (A_WETH, AUGUST): 200, (AWETH, NEXT_YEAR): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(
                JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1'), location_label=TEST_ADDR2,
            ),
            *reserve_events(FEBRUARY, supply=True, second_wallet=True),
        ], prices)
        if purchased != '0':
            run_cost_basis(database, make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '40'), receive=(AWETH, purchased),
            ), prices)
        first, *_ = run_cost_basis(database, [make_evm_event(
            MARCH, HistoryEventType.TRANSFER, '1', asset=AWETH, address=TEST_ADDR2,
        )] if transfer else make_swap_events(
            MARCH, spend=(AWETH, '1'), receive=(A_EUR, '125'),
        ), prices)
        quantity = '2' if transfer else '1'
        _, receipt, last, _ = run_cost_basis(database, [
            *reserve_events(AUGUST, supply=False, second_wallet=True, amount=quantity),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, quantity), receive=(A_EUR, '400' if transfer else '200'),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            "SELECT event_identifier FROM data_issues WHERE kind='missing_cost_basis'",
        )) == [(first,)]
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == '0'
    sale = query_events_cost_basis(database, [last])['entries'][str(last)][0]
    assert sale['portfolio_value'] == sale['proceeds']


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('by_id', [True, False])
@pytest.mark.parametrize('taxable', [True, False])
@pytest.mark.parametrize(('amount', 'income'), [('1', '0'), ('1.2', '25')])
def test_french_implicit_supply_rules(
        database: DBHandler,
        interval: int,
        by_id: bool,
        taxable: bool,
        amount: str,
        income: str,
) -> None:
    """Neither override scope should discard a reserve when only cash legs are decoded."""
    prices = {(A_WETH, FEBRUARY): 100, (A_WETH, MARCH): 125, (A_WETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, deposit = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=False),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
            event_ids=[deposit] if by_id else None,
        )
        run_cost_basis(database, price_map=prices)
        receipt, = run_cost_basis(database, reserve_events(
            MARCH, supply=False, amount=amount, paired=False,
        ), prices)
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            CPT_AAVE_V2, taxable=taxable, count_cost_basis_pnl=False,
            event_ids=[receipt] if by_id else None,
        )
        run_cost_basis(database, price_map=prices)
        sale, _ = run_cost_basis(database, make_swap_events(
            AUGUST, spend=(A_WETH, amount), receive=(A_EUR, '240'),
        ), prices)
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == (income if taxable else '0')
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == '240'
    assert sold['basis_remaining'] == '0'
    assert FVal(sold['basis_removed']) == 100 + FVal(income)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('paired', [True, False])
def test_french_return_unknown_supply(database: DBHandler, paired: bool) -> None:
    """A missing opening balance is not evidence that a taxable receipt is pure principal."""
    prices = {(A_WETH, MARCH): 125}
    *_, receipt = run_cost_basis(database, reserve_events(
        MARCH, supply=False, paired=paired,
    ), prices)
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        CPT_AAVE_V2, taxable=True, count_cost_basis_pnl=False, event_ids=[receipt],
    )
    run_cost_basis(database, price_map=prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert income['total_realized_pnl'] == '125'
    assert income['report_readiness']['open_issues_by_kind'] == {'missing_cost_basis': 1}


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('other_wallet', [False, True])
@pytest.mark.parametrize('override', ['burn', 'withdrawal', None])
@pytest.mark.parametrize('paired_supply', [True, False])
def test_french_gateway_return(
        database: DBHandler,
        paired_supply: bool,
        other_wallet: bool,
        override: str | None,
        interval: int,
) -> None:
    """The gateway can pay native ETH to a different wallet from the one returning aWETH."""
    prices = {
        (A_ETH, MARCH): 125, (AWETH, AUGUST): 200,
        (A_WETH, AUGUST): 200, (AWETH, NEXT_YEAR): 200,
    }
    recipient = TEST_ADDR2 if other_wallet else TEST_ADDR1
    tx = make_evm_tx_hash()
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
        ], prices)
        burn, receipt, sale, _ = run_cost_basis(database, [
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '1.2', HistoryEventSubType.RETURN_WRAPPED,
                asset=AWETH, tx_ref=tx, counterparty=CPT_AAVE_V2, address=ETH_GATEWAYS[0],
            ),
            make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, '1.2', HistoryEventSubType.REDEEM_WRAPPED,
                asset=A_ETH, tx_ref=tx, sequence_index=1, counterparty=CPT_AAVE_V2,
                address=ETH_GATEWAYS[0], location_label=recipient,
            ),
            *make_swap_events(
                AUGUST, spend=(A_ETH, '1.2'), receive=(A_EUR, '240'), location_label=recipient,
            ),
        ], prices)
        if override is not None:
            outgoing = override == 'burn'
            add_accounting_rule(
                database, HistoryEventType.SPEND if outgoing else HistoryEventType.WITHDRAWAL,
                HistoryEventSubType.RETURN_WRAPPED if outgoing else
                HistoryEventSubType.REDEEM_WRAPPED,
                CPT_AAVE_V2, taxable=not outgoing, count_cost_basis_pnl=False,
                event_ids=[burn if outgoing else receipt],
            )
            run_cost_basis(database, price_map=prices)
        *_, last, _ = run_cost_basis(database, [
            *reserve_events(Timestamp(AUGUST + 1), supply=False, second_wallet=True),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '440'
    assert rows[str(last)][0]['portfolio_value'] == '200'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('override', [False, True])
@pytest.mark.parametrize('conflict', ['reserve', 'address', 'other_wallet'])
def test_french_conflicting_return(
        database: DBHandler,
        conflict: str,
        override: bool,
        interval: int,
) -> None:
    """A partial decode must never remove another reserve's or another wallet's principal."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *make_swap_events(Timestamp(FEBRUARY + 1), spend=(A_EUR, '2'), receive=(A_DAI, '1')),
            *reserve_events(
                Timestamp(FEBRUARY + 2), supply=True, asset=A_DAI, token_asset=ADAI,
            ),
        ])
        legs = reserve_events(
            MARCH, supply=False, asset=A_DAI if conflict == 'reserve' else A_ETH,
        )
        if conflict != 'reserve':
            legs[1].location_label = TEST_ADDR2
        if conflict == 'address':
            legs[0].address, legs[1].address = ETH_GATEWAYS
        burn, receipt = run_cost_basis(database, legs)
        if override:
            add_accounting_rule(
                database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
                CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False, event_ids=[burn],
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
            )
            run_cost_basis(database)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['open_issues_by_kind'] == {'incomplete_swap': 1}
    rows = query_events_cost_basis(database, [burn, receipt])['entries']
    assert not rows.get(str(burn)) and not rows.get(str(receipt))
    run_cost_basis(database, [
        *reserve_events(AUGUST, supply=False),
        *reserve_events(NEXT_YEAR, supply=False, asset=A_DAI, token_asset=ADAI),
    ])
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['open_issues_by_kind'] == {'incomplete_swap': 1}


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('by_id', [True, False])
@pytest.mark.parametrize('paired', [True, False])
@pytest.mark.parametrize('first', ['0.9999', '1'])
def test_french_nontaxable_interest(
        database: DBHandler,
        first: str,
        paired: bool,
        by_id: bool,
        interval: int,
) -> None:
    """A reward has the same value whether or not its withdrawal includes principal."""
    prices = {(A_WETH, MARCH): 125, (A_WETH, Timestamp(MARCH + 1)): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *reserve_events(MARCH, supply=False, amount=first),
        ], prices)
        *_, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(
                Timestamp(MARCH + 1), supply=False, amount=str(FVal('1.2') - FVal(first)),
                paired=paired,
            ),
            *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
            event_ids=[receipt] if by_id else None,
        )
        run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [receipt, sale])['entries']
    assert rows[str(sale)][0]['basis_removed'] == '125'
    assert rows[str(sale)][0]['realized_pnl'] == '115'
    if first != '1':
        assert rows[str(receipt)][-1]['portfolio_cost_added'] == '25'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['total_realized_pnl'] == '115'
    assert report['report_readiness']['ready'] is True


@pytest.mark.usefixtures('french_redemption_rules')
def test_french_taxable_burn_needs_reacquisition_price(database: DBHandler) -> None:
    """A taxable burn realizes the principal before the same quantity is bought back."""
    prices = {(AWETH, MARCH): 125}
    *_, burn, receipt = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True),
        *reserve_events(MARCH, supply=False),
    ], prices)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        taxable=True, count_cost_basis_pnl=True, event_ids=[burn],
    )
    run_cost_basis(database, price_map=prices)
    ready = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert ready['open_issues_by_kind'] == {'missing_price': 1}
    row = query_events_cost_basis(database, [receipt])['entries'][str(receipt)][0]
    assert row['portfolio_cost_added'] is None


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('first', ['0', '0.5', '1'])
@pytest.mark.parametrize('paired_supply', [True, False])
def test_french_taxable_burn(
        database: DBHandler,
        tmp_path: Path,
        first: str,
        interval: int,
        paired_supply: bool,
) -> None:
    """A taxable burn disposes of principal only. The interest is a separate income row."""
    prices = {(A_WETH, MARCH): 125, (AWETH, MARCH): 125, (AWETH, AUGUST): 200}
    principal = ONE - FVal(first)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
        ], prices)
        if first != '0':
            run_cost_basis(database, reserve_events(
                Timestamp(MARCH - 1), supply=False, amount=first,
            ), prices)
        burn, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount=str(FVal('1.2') - FVal(first))),
            *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
            taxable=True, count_cost_basis_pnl=True, event_ids=[burn],
        )
        run_cost_basis(database, price_map=prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    export = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files=(PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
        directory_path=tmp_path,
    )
    assert len(export.paths) == 2
    for path in export.paths:
        positions = path.name.startswith('lot_disposals')
        identifier = 'disposal_event_id' if positions else 'event_id'
        with path.open(encoding='utf-8') as file:
            rows = [r for r in csv.DictReader(file) if r[identifier] == str(burn)]
        if first == '1':
            assert rows == []
            continue

        row, = rows
        assert FVal(row['amount_disposed' if positions else 'amount']) == principal
        assert FVal(row['proceeds_eur']) == 125 * principal
        assert FVal(row['cost_basis_eur']) == 100 * principal
        if positions:
            assert row['acquired_event_id'] != 'missing_lot'
            assert row['basis_status'] == ''
    sale_row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sale_row['basis_removed']) == 125 + 25 * principal
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['total_realized_pnl'] == '140'
    assert report['report_readiness']['ready'] is True


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('amounts', [('1.2',), ('1', '0.2')])
def test_french_interest_transfer(
        database: DBHandler,
        amounts: tuple[str, ...],
        interval: int,
) -> None:
    """An owned transfer can include only interest. Its receipt still has a unit basis."""
    prices = {(A_WETH, MARCH): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
        ], prices)
        transfers = run_cost_basis(database, [
            make_evm_event(
                Timestamp(FEBRUARY + i), HistoryEventType.TRANSFER, amount,
                asset=AWETH, address=TEST_ADDR2,
            ) for i, amount in enumerate(amounts, start=1)
        ], prices)
        _, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, second_wallet=True, amount='1.2'),
            *make_swap_events(
                AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240'), location_label=TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [*transfers, sale])['entries']
    for i, (identifier, amount) in enumerate(zip(transfers, amounts, strict=True)):
        outgoing, incoming = rows[str(identifier)]
        assert outgoing['basis_removed'] == ('100' if i == 0 else '0')
        assert FVal(incoming['basis_per_unit']) == FVal(outgoing['basis_removed']) / FVal(amount)
    assert rows[str(sale)][0]['basis_removed'] == '125'
    assert rows[str(sale)][0]['portfolio_value'] == '240'
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == '25'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('layout', ['adjacent', 'mixed', 'crossed', 'unknown'])
def test_french_distinct_reserves(
        database: DBHandler,
        layout: str,
        reverse: bool,
        interval: int,
) -> None:
    """Equal amounts cannot disambiguate reserves. Each adjacent pair needs its own proof."""
    burn, cash = reserve_events(MARCH, supply=False)
    other, dai = reserve_events(
        MARCH, supply=False, asset=A_DAI, token_asset=A_USDC if layout == 'unknown' else ADAI,
    )
    if layout == 'crossed':
        cash, dai = dai, cash
    legs = [burn, other, cash, dai] if layout == 'mixed' else [burn, cash, other, dai]
    if reverse:
        legs.reverse()
    for i, leg in enumerate(legs):
        leg.sequence_index = i
        leg.group_identifier, leg.tx_ref = burn.group_identifier, burn.tx_ref

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *make_swap_events(Timestamp(FEBRUARY + 1), spend=(A_EUR, '1'), receive=(A_DAI, '1')),
            *reserve_events(
                Timestamp(FEBRUARY + 2), supply=True, asset=A_DAI, token_asset=ADAI,
            ),
        ])
        run_cost_basis(database, legs)
        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
        status = report['report_readiness']
        if layout != 'adjacent':
            assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
            return

        assert status['ready'] is True
        sale, _, last, _ = run_cost_basis(database, [
            *make_swap_events(AUGUST, spend=(A_WETH, '1'), receive=(A_EUR, '200')),
            *make_swap_events(NEXT_YEAR, spend=(A_DAI, '1'), receive=(A_EUR, '1')),
        ], {(A_DAI, AUGUST): 1, (AWETH, AUGUST): 200, (ADAI, AUGUST): 1})
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '201'
    assert rows[str(last)][0]['basis_remaining'] == '0'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('split', [False, True])
@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.parametrize('paired', [False, True])
def test_french_transferred_interest_valuation(
        database: DBHandler,
        interval: int,
        split: bool,
        repeat: bool,
        paired: bool,
) -> None:
    """Observed accrual stays in the portfolio until returned, even across several wallets."""
    prices = {
        (AWETH, MARCH): 125, (A_WETH, AUGUST): 125, (AWETH, NEXT_YEAR): 200,
    }
    transfers = [
        make_evm_event(
            Timestamp(FEBRUARY + i), HistoryEventType.TRANSFER,
            amount, asset=AWETH, address=TEST_ADDR2,
        ) for i, amount in enumerate(('1', '0.2') if split else ('1.2',), start=1)
    ]
    if repeat:
        transfers.append(make_evm_event(
            Timestamp(FEBRUARY + 3), HistoryEventType.TRANSFER, '1.2', asset=AWETH,
            location_label=TEST_ADDR2, address=TEST_ADDR1,
        ))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *make_swap_events(Timestamp(JANUARY + 1), spend=(A_EUR, '100'), receive=(A_BTC, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=paired),
            *transfers,
        ], prices)
        sale, _ = run_cost_basis(database, make_swap_events(
            MARCH, spend=(A_BTC, '1'), receive=(A_EUR, '150'),
        ), prices)
        *_, receipt, last, _ = run_cost_basis(database, [
            *reserve_events(
                AUGUST, supply=False, amount='1.2', second_wallet=not repeat, paired=paired,
            ),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1.2'), receive=(A_EUR, '240'),
                location_label=TEST_ADDR1 if repeat else TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '300'
    assert rows[str(sale)][0]['basis_removed'] == '100'
    assert rows[str(last)][0]['portfolio_value'] == '240'
    assert rows[str(last)][0]['basis_removed'] == '125'
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == '25'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('scope', ['default', 'event', 'protocol'])
@pytest.mark.parametrize('beneficiary', [True, False])
@pytest.mark.parametrize('amount', ['1', '1.2'])
@pytest.mark.parametrize('paired', [True, False])
def test_french_beneficiary_principal(
        database: DBHandler,
        interval: int,
        scope: str,
        beneficiary: bool,
        amount: str,
        paired: bool,
) -> None:
    """A plain mint to the beneficiary of an Aave supply still carries the principal."""
    deposit, mint = reserve_events(FEBRUARY, supply=True)
    if beneficiary:
        mint.location_label = TEST_ADDR2
        mint.counterparty = None
        mint.address = ZERO_ADDRESS
        mint.event_subtype = HistoryEventSubType.NONE
    prices = {(A_WETH, MARCH): 125 if amount != '1' else None, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, _, minted = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            deposit, mint,
        ], prices)
        *_, returned, sale, _ = run_cost_basis(database, [
            *reserve_events(
                MARCH, supply=False, second_wallet=beneficiary, amount=amount, paired=paired,
            ),
            *make_swap_events(
                AUGUST, spend=(A_WETH, amount), receive=(A_EUR, '240'),
                location_label=TEST_ADDR2 if beneficiary else TEST_ADDR1,
            ),
        ], prices)
        if scope != 'default':
            add_accounting_rule(
                database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
                event_ids=[returned] if scope == 'event' else None,
            )
            run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [minted, returned, sale])['entries']
    assert rows[str(minted)][0]['basis_per_unit'] == '100'
    assert rows[str(sale)][0]['portfolio_value'] == '240'
    if amount == '1':
        assert rows[str(returned)][-1]['basis_source'] == 'transfer_in'
    else:
        assert query_realized_pnl(database, HistoryEventFilterQuery.make(
            identifiers=[returned],
        ), None)['total_realized_pnl'] == '25'
    assert rows[str(sale)][0]['basis_removed'] == ('100' if amount == '1' else '125')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('order', ['gateway', 'receipt_first', 'competing'])
@pytest.mark.parametrize('other_amount', ['1', '1.2'])
def test_french_gateway_batch(
        database: DBHandler,
        order: str,
        interval: int,
        other_amount: str,
) -> None:
    """Another reserve in the same transaction cannot split a unique native gateway pair."""
    burn, cash = reserve_events(MARCH, supply=False, amount='1.2')
    burn.address = cash.address = ETH_GATEWAYS[0]
    cash.asset, cash.location_label = A_ETH, TEST_ADDR2
    other, dai = reserve_events(
        MARCH, supply=False, asset=A_DAI, token_asset=ADAI, amount=other_amount,
    )
    legs = [cash, burn] if order == 'receipt_first' else [burn, cash]
    if order == 'competing':
        duplicate = reserve_events(MARCH, supply=False, amount='1.2')[0]
        duplicate.location_label, duplicate.address = TEST_ADDR2, burn.address
        legs.append(duplicate)
    legs.extend([other, dai])
    for i, leg in enumerate(legs):
        leg.sequence_index = i
        leg.group_identifier, leg.tx_ref = burn.group_identifier, burn.tx_ref

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, other_amount),
                receive=(A_DAI, other_amount),
            ),
            *reserve_events(
                Timestamp(FEBRUARY + 2), supply=True, asset=A_DAI, token_asset=ADAI,
                amount=other_amount,
            ),
        ])
        run_cost_basis(database, legs, {(A_ETH, MARCH): 125})
        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
        if order == 'competing':
            assert report['report_readiness']['open_issues_by_kind'] == {'incomplete_swap': 1}
            return

        assert report['report_readiness']['ready'] is True
        assert report['total_realized_pnl'] == '25'
        sale, _ = run_cost_basis(database, make_swap_events(
            AUGUST, spend=(A_ETH, '1.2'), receive=(A_EUR, '240'), location_label=TEST_ADDR2,
        ), {(A_DAI, AUGUST): 1, (A_ETH, MARCH): 125})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(row['portfolio_value']) == 240 + FVal(other_amount)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('layout', [
    'earlier', 'interleaved', 'ambiguous', 'transfer', 'intervening', 'payers', 'recipients',
])
def test_french_supply_order(
        database: DBHandler,
        interval: int,
        layout: str,
) -> None:
    """Only a unique actual mint can carry a deposit across the two accounts."""
    deposit, mint = reserve_events(FEBRUARY, supply=True)
    mint.location_label, mint.counterparty = TEST_ADDR2, None
    mint.address = TEST_ADDR1 if layout == 'transfer' else ZERO_ADDRESS
    mint.event_subtype = HistoryEventSubType.NONE
    legs = [mint, deposit] if layout == 'earlier' else [deposit, mint]
    if layout in ('payers', 'recipients'):
        other, credit = reserve_events(FEBRUARY, supply=True, second_wallet=layout == 'payers')
        credit.counterparty, credit.address, credit.event_subtype = (
            None, ZERO_ADDRESS, HistoryEventSubType.NONE,
        )
        for leg in (other, credit):
            leg.tx_ref, leg.group_identifier = deposit.tx_ref, deposit.group_identifier
        legs.extend((other, credit))
    if layout in ('interleaved', 'ambiguous', 'intervening'):
        if layout == 'intervening':
            legs.reverse()
        legs.insert(1, make_evm_event(
            FEBRUARY, HistoryEventType.RECEIVE, '1', HistoryEventSubType.NONE,
            asset=AWETH if layout == 'ambiguous' else A_DAI, tx_ref=deposit.tx_ref,
            address=ZERO_ADDRESS,
        ))
    for i, leg in enumerate(legs):
        leg.sequence_index = i
    prices = {(A_DAI, FEBRUARY): 1, (AWETH, FEBRUARY): 111, (A_WETH, MARCH): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *legs,
        ], prices)
        if layout == 'intervening':
            unrelated = ids[3]
            row = query_events_cost_basis(database, [unrelated])['entries'][str(unrelated)][0]
            assert row['basis_per_unit'] == '1'
        if layout in ('ambiguous', 'payers', 'recipients'):
            _assert_french_unresolved(database, ids[2:])
            return
        minted = ids[2 + legs.index(mint)]
        _, payout = run_cost_basis(database, reserve_events(
            MARCH, supply=False, second_wallet=True, amount='1.2',
        ), prices)
    row = query_events_cost_basis(database, [minted])['entries'][str(minted)][0]
    matched = layout in ('earlier', 'interleaved', 'intervening')
    assert row['basis_per_unit'] == ('100' if matched else '111')
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[payout],
    ), None)
    assert income['total_realized_pnl'] == ('25' if matched else '0')


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('layout', 'separate'), [
    ('payment_first', True), ('mint_first', True),
    ('payment_first', False), ('mint_first', False), ('payments_then_mints', False),
])
def test_french_repeated_supplies(
        database: DBHandler,
        layout: str,
        separate: bool,
        interval: int,
) -> None:
    """Two equal supplies to one beneficiary represent two claims in that wallet alone."""
    first, a = reserve_events(FEBRUARY, supply=True)
    second, b = reserve_events(Timestamp(FEBRUARY + int(separate)), supply=True)
    for mint in (a, b):
        mint.location_label, mint.counterparty = TEST_ADDR2, None
        mint.address, mint.event_subtype = ZERO_ADDRESS, HistoryEventSubType.NONE
    legs = [first, a, second, b]
    if layout == 'mint_first':
        legs = [a, first, b, second]
    elif layout == 'payments_then_mints' and not separate:
        legs = [first, second, a, b]
    for i, leg in enumerate(legs):
        if not separate:
            leg.tx_ref, leg.group_identifier = first.tx_ref, first.group_identifier
        leg.sequence_index = i

    prices = {
        (AWETH, FEBRUARY): 110, (AWETH, Timestamp(FEBRUARY + 1)): 110,
        (A_WETH, MARCH): 125, (AWETH, AUGUST): 200, (A_WETH, AUGUST): 200,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_WETH, '2')),
            *legs,
        ], prices)
        _, payout, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, second_wallet=True, amount='2.4'),
            *make_swap_events(
                AUGUST, spend=(A_WETH, '2.4'), receive=(A_EUR, '480'), location_label=TEST_ADDR2,
            ),
        ], prices)
        income = query_realized_pnl(database, HistoryEventFilterQuery.make(
            identifiers=[payout],
        ), None)
        assert income['total_realized_pnl'] == '50'
        rows = query_events_cost_basis(database, [payout, sale])['entries']
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, [payout, sale])['entries'] == rows
    sold = rows[str(sale)][0]
    assert sold['portfolio_value'] == '480'
    assert sold['basis_removed'] == '250'
    assert sold['realized_pnl'] == '230'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('layout', [
    'adjacent', 'payout_first', 'burns_first', 'competing', 'crossed', 'distinct_gateways',
])
def test_french_equal_gateway_pairs(
        database: DBHandler,
        layout: str,
        interval: int,
) -> None:
    """A shared gateway and amount must preserve each wallet's unique principal."""
    a, first = reserve_events(MARCH, supply=False, amount='1.2')
    b, second = reserve_events(MARCH, supply=False, second_wallet=True, amount='1.2')
    first.asset = second.asset = A_ETH
    legs = [a, first, b, second]
    if layout == 'payout_first':
        legs = [first, a, second, b]
    elif layout == 'burns_first':
        legs = [a, b, first, second]
    elif layout == 'competing':
        second.location_label = first.location_label
    elif layout in ('crossed', 'distinct_gateways'):
        second.location_label, first.location_label = first.location_label, second.location_label
    for i, leg in enumerate(legs):
        leg.sequence_index, leg.address = i, ETH_GATEWAYS[0]
        leg.tx_ref, leg.group_identifier = a.tx_ref, a.group_identifier
    if layout == 'distinct_gateways':
        b.address = second.address = ETH_GATEWAYS[1]
    prices = {(A_ETH, MARCH): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
        ], prices)
        ids = run_cost_basis(database, legs, prices)
        if layout in ('competing', 'crossed', 'burns_first'):
            _assert_french_unresolved(database, ids)
            return

        report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
        assert report['report_readiness']['ready'] is True
        assert report['total_realized_pnl'] == '50'
        sale, _, last, _ = run_cost_basis(database, [
            *make_swap_events(AUGUST, spend=(A_ETH, '1.2'), receive=(A_EUR, '240')),
            *make_swap_events(
                NEXT_YEAR, spend=(A_ETH, '1.2'), receive=(A_EUR, '240'), location_label=TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '480'
    assert rows[str(sale)][0]['basis_removed'] == rows[str(last)][0]['basis_removed'] == '125'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def _assert_french_unresolved(database: DBHandler, ids: list[int]) -> None:
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['open_issues_by_kind'] == {'incomplete_swap': 1}
    assert query_events_cost_basis(database, ids)['entries'] == {}
    with database.conn.read_ctx() as cursor:
        assert [
            json.loads(payload)['event_identifiers']
            for payload, in cursor.execute(
                "SELECT payload_json FROM data_issues WHERE kind='incomplete_swap'",
            )
        ] == [sorted(ids)]


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('ignored', [False, True])
def test_french_aave_pool_precedence(database: DBHandler, ignored: bool) -> None:
    """A manual pool tag or an ignored leg takes priority over wallet matching."""
    burn, cash = reserve_events(MARCH, supply=False, asset=A_ETH)
    cash.amount = FVal('0.5')
    legs = [
        burn, cash, make_evm_event(
            MARCH, HistoryEventType.WITHDRAWAL, '0.5', HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_ETH, counterparty=CPT_AAVE_V2, tx_ref=burn.tx_ref, sequence_index=2,
        ),
    ]
    if ignored:
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, A_ETH)
    else:
        for leg in legs:
            leg.extra_data = {LP_OPERATION_EXTRA_DATA_KEY: {
                'operation_id': 'aave-pool', 'operation_type': 'exit',
                'lp_token': AWETH.identifier, 'payout_count': 2,
            }}
    run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True),
    ])
    prices = {(A_ETH, MARCH): 125}
    ids = run_cost_basis(database, legs, prices)
    if ignored:
        with database.conn.read_ctx() as cursor:
            issue = json.loads(cursor.execute(
                "SELECT payload_json FROM data_issues WHERE kind='incomplete_swap'",
            ).fetchone()[0])
        assert issue['excluded_assets'] == [A_ETH.identifier]
        return

    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        taxable=False, count_cost_basis_pnl=False, event_ids=ids[:1],
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, ids)['entries']
    for payout in ids[1:]:
        assert rows[str(payout)][0]['basis_source'] == 'transfer_in'
        assert rows[str(payout)][0]['basis_per_unit'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('beneficiary', [True, False])
@pytest.mark.parametrize('quoted', [True, False])
def test_french_mint_under_supply_override(
        database: DBHandler,
        beneficiary: bool,
        quoted: bool,
) -> None:
    """A verified mint carries principal even if the decoder left it as a plain transfer."""
    deposit, mint = reserve_events(FEBRUARY, supply=True)
    if beneficiary:
        mint.location_label = TEST_ADDR2
        mint.counterparty = None
        mint.address = ZERO_ADDRESS
        mint.event_subtype = HistoryEventSubType.NONE
    add_accounting_rule(
        database, deposit.event_type, deposit.event_subtype, CPT_AAVE_V2,
        taxable=False, count_cost_basis_pnl=False,
    )
    _, _, _, minted, _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        deposit, mint,
        *reserve_events(MARCH, supply=False, second_wallet=beneficiary),
        *make_swap_events(
            AUGUST, spend=(A_WETH, '1'), receive=(A_EUR, '200'),
            location_label=TEST_ADDR2 if beneficiary else TEST_ADDR1,
        ),
    ], {(AWETH, FEBRUARY): 125} if quoted else {})
    rows = query_events_cost_basis(database, [minted, sale])['entries']
    assert rows[str(minted)][0]['portfolio_cost_added'] == '0'
    assert rows[str(sale)][0]['basis_removed'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
