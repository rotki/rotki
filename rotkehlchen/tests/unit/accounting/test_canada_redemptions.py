"""Canadian cost and replacement quantities for WETH and Aave V2 redemptions."""
import csv
import json
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.canada_aave import AAVE_V2_CLAIM
from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis, query_realized_pnl
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import PnlExportFile, query_pnl_report_open_issue_ids
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.aave.v2.constants import ETH_GATEWAYS
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants.assets import A_3CRV, A_DAI, A_ETH, A_USDC, A_WETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EVMTxHash

ADAI: Final = Asset('eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3')
AWETH: Final = Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')
CAD: Final = Asset('CAD')
SALE: Final = Timestamp(1711987200)  # April 1 2024, noon in Toronto
PURCHASE: Final = Timestamp(SALE - 90 * 86400)
SUPPLY: Final = Timestamp(SALE - 70 * 86400)
RETURN: Final = Timestamp(SALE + 3 * 86400)
FINAL: Final = Timestamp(SALE + 60 * 86400)


@pytest.fixture(autouse=True)
def redemption_rules(database: DBHandler) -> None:
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            cost_basis_method=CostBasisMethod.CANADA,
            main_currency=CAD.resolve_to_fiat_asset(),
        ))
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    for protocol in (CPT_AAVE_V2, CPT_WETH, CPT_CURVE):
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
            taxable=False, count_cost_basis_pnl=False,
        )


def _reserve_events(
        timestamp: Timestamp,
        *,
        supply: bool,
        amount: str = '1',
        paired: bool = True,
        second_wallet: bool = False,
        asset: Asset = A_WETH,
        token_asset: Asset = AWETH,
        tx_ref: EVMTxHash | None = None,
        sequence_start: int = 0,
) -> list[EvmEvent]:
    account = TEST_ADDR2 if second_wallet else TEST_ADDR1
    tx = tx_ref or make_evm_tx_hash()
    cash = make_evm_event(
        timestamp, HistoryEventType.DEPOSIT if supply else HistoryEventType.WITHDRAWAL, amount,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if supply else HistoryEventSubType.REDEEM_WRAPPED,
        asset=asset, counterparty=CPT_AAVE_V2, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(paired and not supply),
    )
    if not paired:
        return [cash]

    token = make_evm_event(
        timestamp, HistoryEventType.RECEIVE if supply else HistoryEventType.SPEND, amount,
        HistoryEventSubType.RECEIVE_WRAPPED if supply else HistoryEventSubType.RETURN_WRAPPED,
        asset=token_asset, counterparty=CPT_AAVE_V2, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(supply),
    )
    return [cash, token] if supply else [token, cash]


def _wallet_supplies(second_wallet: bool = True) -> list[EvmEvent]:
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True),
    ]
    if second_wallet:
        events.extend([
            *make_swap_events(
                Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *_reserve_events(Timestamp(SUPPLY + 2), supply=True, second_wallet=True),
        ])
    return events


@pytest.mark.parametrize(('protocol', 'group'), [
    (CPT_WETH, 'debt'), (CPT_WETH, 'debt-only'), (CPT_WETH, 'twice'),
    (CPT_WETH, 'ambiguous'), (CPT_WETH, 'extra-payout'), (CPT_WETH, 'override'),
    (CPT_WETH, 'equal'), (CPT_WETH, 'nonadjacent'),
    (CPT_AAVE_V2, 'equal'), (CPT_AAVE_V2, 'nonadjacent'),
])
def test_canada_grouped_redemptions(database: DBHandler, protocol: str, group: str) -> None:
    """Identify independent principal returns and report ambiguous pairs without repricing."""
    token, cash = (A_WETH, A_ETH) if protocol == CPT_WETH else (AWETH, A_WETH)
    deposit, tx = make_evm_tx_hash(), make_evm_tx_hash()
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '200'), receive=(cash, '2')),
        make_evm_event(
            SUPPLY, HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=cash, counterparty=protocol, tx_ref=deposit,
        ),
        make_evm_event(
            SUPPLY, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
            asset=token, counterparty=protocol, tx_ref=deposit, sequence_index=1,
        ),
    ]
    if group == 'debt':
        events.append(make_evm_event(
            Timestamp(SUPPLY + 1), HistoryEventType.RECEIVE, '1',
            HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ))
    first_index = len(events)
    events.extend(make_swap_events(SALE, spend=(cash, '1'), receive=(CAD, '60')))
    quantities: tuple[str, ...]
    if group in ('debt', 'debt-only'):
        quantities = ('1',)
    elif group in ('equal', 'nonadjacent'):
        quantities = ('0.5', '0.5')
    else:
        quantities = ('0.4', '0.6')
    for idx, amount in enumerate(quantities):
        events.append(make_evm_event(
            RETURN, HistoryEventType.SPEND, amount, HistoryEventSubType.RETURN_WRAPPED,
            asset=token, counterparty=protocol, tx_ref=tx,
            sequence_index=idx if group == 'nonadjacent' else 2 * idx,
        ))
        if group != 'ambiguous' or idx == 1:
            events.append(make_evm_event(
                RETURN, HistoryEventType.WITHDRAWAL, '1' if group == 'ambiguous' else amount,
                HistoryEventSubType.REDEEM_WRAPPED, asset=cash, counterparty=protocol, tx_ref=tx,
                sequence_index=idx + 2 if group == 'nonadjacent' else 2 * idx + 1,
            ))
    if group == 'extra-payout':
        events.append(make_evm_event(
            RETURN, HistoryEventType.WITHDRAWAL, '0.2', HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=CPT_WETH, tx_ref=tx, sequence_index=4,
        ))
    if group in ('debt', 'debt-only'):
        events.append(make_evm_event(
            RETURN, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
            asset=debt, counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=2,
        ))
    if group == 'debt':
        events.append(make_evm_event(
            RETURN, HistoryEventType.SPEND, '1', HistoryEventSubType.PAYBACK_DEBT,
            counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=3,
        ))
    prices = {(cash, Timestamp(SUPPLY + 1)): 100, (cash, RETURN): 125, (token, RETURN): 125}
    ids = run_cost_basis(database, [
        *events, *make_swap_events(FINAL, spend=(cash, '1'), receive=(CAD, '200')),
    ], prices)
    if group == 'override':
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
            taxable=False, count_cost_basis_pnl=False, event_ids=[ids[first_index + 2]],
        )
        run_cost_basis(database, price_map=prices)
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    if group in ('ambiguous', 'extra-payout', 'nonadjacent'):
        assert status['ready'] is False
        assert status['open_issues_by_kind']['incomplete_swap'] == 1
        return

    assert status['ready'] is True
    first, sale = ids[first_index], ids[-2]
    rows = query_events_cost_basis(database, [first, sale])['entries']
    assert rows[str(first)][0]['realized_pnl'] == ('-24' if group == 'override' else '-40')
    sold = rows[str(sale)][0]
    assert sold['basis_removed'] == ('126' if group == 'override' else '100')
    assert sold['realized_pnl'] == ('74' if group == 'override' else '100')


@pytest.mark.parametrize('case', [
    'missing burn', 'other wallet', 'wrong amount', 'wrong asset', 'split payout',
])
def test_canada_unmatched_redemption(database: DBHandler, case: str) -> None:
    """An unmatched WETH payout cannot determine the cost of the returned ETH."""
    tx = make_evm_tx_hash()
    events = []
    if case != 'missing burn':
        events.append(make_evm_event(
            RETURN, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
            asset=A_WETH, counterparty=CPT_WETH, tx_ref=tx,
            location_label=TEST_ADDR2 if case == 'other wallet' else TEST_ADDR1,
        ))
    events.append(make_evm_event(
        RETURN, HistoryEventType.WITHDRAWAL,
        '0.5' if case in ('wrong amount', 'split payout') else '1',
        HistoryEventSubType.REDEEM_WRAPPED, asset=A_DAI if case == 'wrong asset' else A_ETH,
        counterparty=CPT_WETH, tx_ref=tx, sequence_index=1,
    ))
    if case == 'split payout':
        events.append(make_evm_event(
            RETURN, HistoryEventType.WITHDRAWAL, '0.4', HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=CPT_WETH, tx_ref=tx, sequence_index=2,
        ))
    ids = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *events,
    ], {(A_ETH, RETURN): 125})[2:]
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['ready'] is False
    assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
    assert query_events_cost_basis(database, ids)['entries'] == {}


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('first_return', ['0', '0.9', '1'])
@pytest.mark.parametrize('other_wallet', [False, True])
def test_canada_reserve_principal(
        database: DBHandler,
        interval: int,
        first_return: str,
        other_wallet: bool,
) -> None:
    """An exhausted reserve remains known, even while another wallet has principal."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
            *_reserve_events(SUPPLY, supply=True),
        ])
        if other_wallet:
            run_cost_basis(database, [
                *make_swap_events(
                    Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_WETH, '1'),
                    location_label=TEST_ADDR2,
                ),
                *_reserve_events(Timestamp(SUPPLY + 2), supply=True, second_wallet=True),
            ])
        if first_return != '0':
            run_cost_basis(database, _reserve_events(
                Timestamp(RETURN - 1), supply=False, amount=first_return,
            ))

        _, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount=str(FVal('1.2') - FVal(first_return))),
            *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
        ], {(A_WETH, RETURN): 125, (AWETH, FINAL): 200})
    entries = query_events_cost_basis(database, [receipt, sale])['entries']
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    sold = entries[str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('125', max_diff='1e-70')
    assert FVal(sold['realized_pnl']).is_close('115', max_diff='1e-70')
    if other_wallet:
        *_, last, _ = run_cost_basis(database, [
            *_reserve_events(Timestamp(FINAL + 1), supply=False, second_wallet=True),
            *make_swap_events(
                Timestamp(FINAL + 86400), spend=(A_WETH, '1'), receive=(CAD, '200'),
                location_label=TEST_ADDR2,
            ),
        ])
        last_sale = query_events_cost_basis(database, [last])['entries'][str(last)][0]
        assert last_sale['basis_removed'] == '100'
        assert last_sale['realized_pnl'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired_supply', [False, True])
@pytest.mark.parametrize(('paired_return', 'scope'), [
    (False, 'default'), (False, 'event'), (False, 'protocol'),
    (True, 'default'), (True, 'event'), (True, 'protocol'), (True, 'burn'),
])
@pytest.mark.parametrize('interest', [False, True])
def test_canada_reserve_shapes(
        database: DBHandler,
        interval: int,
        paired_supply: bool,
        paired_return: bool,
        scope: str,
        interest: bool,
) -> None:
    """Only 0.2 WETH of interest can replace the sale, denying 0.2 * $40 of loss."""
    amount, proceeds = ('1.2', '240') if interest else ('1', '200')
    prices = {(A_WETH, RETURN): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, first, _ = run_cost_basis(database, [
            *make_swap_events(PURCHASE, spend=(CAD, '200'), receive=(A_WETH, '2')),
            *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
            *make_swap_events(SALE, spend=(A_WETH, '1'), receive=(CAD, '60')),
        ])
        *burns, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, paired=paired_return, amount=amount),
            *make_swap_events(FINAL, spend=(A_WETH, amount), receive=(CAD, proceeds)),
        ], prices)
        if scope != 'default':
            burn = scope == 'burn'
            add_accounting_rule(
                database, HistoryEventType.SPEND if burn else HistoryEventType.WITHDRAWAL,
                HistoryEventSubType.RETURN_WRAPPED if burn else HistoryEventSubType.REDEEM_WRAPPED,
                CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
                event_ids=None if scope == 'protocol' else burns if burn else [receipt],
            )
            run_cost_basis(database, price_map=prices)
    ids = [first, receipt, sale]
    rows = query_events_cost_basis(database, ids)['entries']
    assert rows[str(first)][0]['superficial_loss'] == ('8' if interest else '0')
    assert rows[str(first)][0]['realized_pnl'] == ('-32' if interest else '-40')
    sold = rows[str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('133' if interest else '100', max_diff='1e-70')
    assert FVal(sold['realized_pnl']).is_close('107' if interest else '100', max_diff='1e-70')
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('25' if interest else '0')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    with database.user_write() as cursor:
        assert cursor.execute(
            "SELECT json_extract(state, '$.canada.pools') FROM cost_basis_checkpoints "
            'ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('{}',)
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, ids)['entries'] == rows


@pytest.mark.parametrize('paired', [True, False])
@pytest.mark.parametrize('bought_tokens', ['0', '0.4', '1'])
def test_canada_other_reserve(database: DBHandler, paired: bool, bought_tokens: str) -> None:
    """A missing wallet history must not consume a different wallet's Aave claim."""
    run_cost_basis(database, [
        *make_swap_events(
            PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1'), location_label=TEST_ADDR2,
        ),
        *_reserve_events(SUPPLY, supply=True, second_wallet=True),
    ])
    if bought_tokens != '0':
        run_cost_basis(database, make_swap_events(
            Timestamp(SUPPLY + 1), spend=(CAD, '120'), receive=(AWETH, bought_tokens),
        ))
    burn, *_ = run_cost_basis(database, _reserve_events(RETURN, supply=False, paired=paired))
    missing = not (bought_tokens == '1' and paired)
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['ready'] is (not missing)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT event_identifier FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall() == ([(burn,)] if missing else [])
    run_cost_basis(database, _reserve_events(FINAL, supply=False, second_wallet=True))
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(),
    )) == int(missing)


@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('redeemed', [A_ETH, A_WETH])
def test_canada_aave_separate_claim(
        database: DBHandler,
        paired_supply: bool,
        redeemed: Asset,
) -> None:
    """A missing mint cannot average the locked aWETH claim with a later WETH purchase."""
    run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
        *make_swap_events(Timestamp(SUPPLY + 1), spend=(CAD, '300'), receive=(A_WETH, '1')),
    ])
    sale, _, _, last, _ = run_cost_basis(database, [
        *make_swap_events(SALE, spend=(A_WETH, '1'), receive=(CAD, '250')),
        make_evm_event(
            RETURN, HistoryEventType.WITHDRAWAL, '1', HistoryEventSubType.REDEEM_WRAPPED,
            asset=redeemed, counterparty=CPT_AAVE_V2,
        ),
        *make_swap_events(FINAL, spend=(redeemed, '1'), receive=(CAD, '200')),
    ])
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['basis_removed'] == '300'
    assert rows[str(sale)][0]['realized_pnl'] == '-50'
    assert rows[str(last)][0]['basis_removed'] == '100'
    assert rows[str(last)][0]['realized_pnl'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('paired_return', [True, False])
@pytest.mark.parametrize('credit', ['reward', 'buy', 'buy_first'])
def test_canada_token_credit(
        database: DBHandler,
        interval: int,
        paired_supply: bool,
        paired_return: bool,
        credit: str,
) -> None:
    """A claim credited as a reward or bought separately is never earned again."""
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
    )
    credited = Timestamp(SUPPLY - 1 if credit == 'buy_first' else SUPPLY + 1)
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
    ]
    if credit == 'reward':
        events.append(make_evm_event(
            credited, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    else:
        events.extend(make_swap_events(credited, spend=(CAD, '25'), receive=(AWETH, '0.2')))

    prices = {(AWETH, credited): 125, (A_WETH, RETURN): 125, (AWETH, FINAL): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        *_, returned, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount='1.2', paired=paired_return),
            *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[returned],
    ), None)
    assert income['total_realized_pnl'] == '0'
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('125', max_diff='1e-70')
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert FVal(result['total_realized_pnl']).is_close(
        '140' if credit == 'reward' else '115', max_diff='1e-70',
    )
    assert result['report_readiness']['ready'] is True


@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('paired_return', [True, False])
@pytest.mark.parametrize('missing', [PURCHASE, RETURN])
def test_canada_aave_price_inputs(
        database: DBHandler,
        paired_supply: bool,
        paired_return: bool,
        missing: Timestamp,
) -> None:
    """A filtered sale needs both the original principal quote and the price of interest."""
    add_nontaxable_receive_rule(database)
    prices = {(A_WETH, PURCHASE): 100, (A_WETH, RETURN): 125}
    price = prices.pop((A_WETH, missing))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        buy, *_, receipt, sale, _ = run_cost_basis(database, [
            make_evm_event(PURCHASE, HistoryEventType.RECEIVE, '1', asset=A_WETH),
            *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
            *_reserve_events(RETURN, supply=False, paired=paired_return, amount='1.2'),
            *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
        ], prices)
        scope = HistoryEventFilterQuery.make(identifiers=[sale])
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, scope, price_dependencies=dependencies,
        )) == 1
        assert dependencies.impact(buy if missing == PURCHASE else receipt) == {
            'direct': False, 'affected_event_ids': [sale], 'affected_events_count': 1,
        }
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, TimestampMS(missing * 1000), include_balances=False)
        prices[A_WETH, missing] = price
        run_cost_basis(database, price_map=prices)
    assert query_pnl_report_open_issue_ids(database, scope) == set()
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('125', max_diff='1e-70')


@pytest.mark.parametrize('interest_only', [True, False])
def test_canada_aave_interest_export(
        database: DBHandler,
        tmp_path: Path,
        interest_only: bool,
) -> None:
    """Only principal is transferred. Report the other 0.2 units once as income."""
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True),
    ]
    if interest_only:
        events.extend(_reserve_events(SALE, supply=False))
    *_, burn, receipt = run_cost_basis(database, [
        *events,
        *_reserve_events(RETURN, supply=False, amount='0.2' if interest_only else '1.2'),
    ], {(A_WETH, RETURN): 125})
    result = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files=(PnlExportFile.ACQUISITIONS_AND_TRANSFERS, PnlExportFile.PNL_EVENTS),
        directory_path=tmp_path,
    )
    files = {path.stem: path for path in result.paths}
    with files[PnlExportFile.ACQUISITIONS_AND_TRANSFERS.value].open(encoding='utf-8') as file:
        principal = {
            row['direction']: (row['amount'], row['total_basis_cad'])
            for row in csv.DictReader(file)
            if row['event_id'] in (str(burn), str(receipt))
        }
    assert principal == ({} if interest_only else {
        'spend': ('1', '100'), 'receive': ('1', '100'),
    })
    with files[PnlExportFile.PNL_EVENTS.value].open(encoding='utf-8') as file:
        reward, = csv.DictReader(file)
    assert (reward['amount'], reward['total_pnl_cad']) == ('0.2', '25')


@pytest.mark.parametrize('drained', [False, True])
def test_canada_partial_claim_price(database: DBHandler, drained: bool) -> None:
    """The implicit claim's cost history survives a partial return and clears on a full one."""
    add_nontaxable_receive_rule(database)
    events = [
        make_evm_event(PURCHASE, HistoryEventType.RECEIVE, '1', asset=A_WETH),
        *_reserve_events(SUPPLY, supply=True, paired=False),
        *_reserve_events(
            Timestamp(SUPPLY + 1), supply=False, paired=False, amount='1' if drained else '0.4',
        ),
        *make_swap_events(
            Timestamp(SUPPLY + 2), spend=(A_WETH, '1' if drained else '0.4'), receive=(CAD, '80'),
        ),
    ]
    if drained:
        events.extend([
            *make_swap_events(Timestamp(SALE + 2), spend=(CAD, '60'), receive=(A_WETH, '0.6')),
            *_reserve_events(Timestamp(SALE + 3), supply=True, paired=False, amount='0.6'),
        ])
    first, *_, sale, _ = run_cost_basis(database, [
        *events,
        *_reserve_events(RETURN, supply=False, paired=False, amount='0.6'),
        *make_swap_events(FINAL, spend=(A_WETH, '0.6'), receive=(CAD, '120')),
    ])
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=[sale]),
        price_dependencies=dependencies,
    )) == int(not drained)
    assert dependencies.impact(first) == (None if drained else {
        'direct': False, 'affected_event_ids': [sale], 'affected_events_count': 1,
    })


def test_canada_replay_legacy_reserve(database: DBHandler) -> None:
    """A checkpoint from before wallet claims must replay the original supply."""
    run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True),
    ])
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE cost_basis_checkpoints SET '
            "state=json_remove(state, '$.canada.aave_v2_positions')",
        )
        assert cursor.rowcount > 0
    _, receipt, sale, _ = run_cost_basis(database, [
        *_reserve_events(RETURN, supply=False, amount='1.2'),
        *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
    ], {(A_WETH, RETURN): 125})
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('125', max_diff='1e-70')


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('second_supply', [True, False])
@pytest.mark.parametrize('amount', ['0.4', '1'])
def test_canada_token_transfer(
        database: DBHandler,
        interval: int,
        second_supply: bool,
        amount: str,
) -> None:
    """Transferring aTokens to an owned address also transfers its redeemable balance."""
    events = _wallet_supplies(second_supply)
    events.append(make_evm_event(
        Timestamp(SUPPLY + 3), HistoryEventType.TRANSFER, amount, asset=AWETH,
        address=TEST_ADDR2,
    ))
    quantity = FVal(amount) + int(second_supply) + FVal('0.2')
    prices = {(A_WETH, RETURN): 125, (AWETH, FINAL): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        *_, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount=str(quantity), second_wallet=True),
            *make_swap_events(
                FINAL, spend=(A_WETH, str(quantity)), receive=(CAD, str(quantity * 200)),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close(
        (quantity - FVal('0.2')) * 100 + 25, max_diff='1e-70',
    )
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('other_wallet', [False, True])
@pytest.mark.parametrize('liquidated', [False, True])
@pytest.mark.parametrize('paired_supply', [True, False])
def test_canada_token_debit(
        database: DBHandler,
        interval: int,
        other_wallet: bool,
        liquidated: bool,
        paired_supply: bool,
) -> None:
    """A sale or liquidation of the receipt reduces the principal before interest is inferred."""
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
    ]
    if other_wallet:
        events.extend([
            *make_swap_events(
                Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *_reserve_events(Timestamp(SUPPLY + 2), supply=True, second_wallet=True),
        ])
    disposed = Timestamp(SUPPLY + 3)
    if liquidated:
        events.append(make_evm_event(
            disposed, HistoryEventType.LOSS, '0.5', HistoryEventSubType.LIQUIDATE,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    else:
        events.extend(make_swap_events(disposed, spend=(AWETH, '0.5'), receive=(CAD, '50')))
    prices = {(AWETH, disposed): 100, (A_WETH, RETURN): 125, (AWETH, FINAL): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        _, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount='0.7'),
            *make_swap_events(FINAL, spend=(A_WETH, '0.7'), receive=(CAD, '140')),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close('75', max_diff='1e-70')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('override', ['deposit', 'burn', 'withdrawal'])
def test_canada_reserve_override(database: DBHandler, override: str) -> None:
    """An explicit rule on either leg prevents automatic redemption of the same tokens."""
    prices = {(A_WETH, SUPPLY): 110, (AWETH, SUPPLY): 110, (A_WETH, RETURN): 125}
    _, _, deposit, mint, burn, withdrawal, *_ = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True),
        *_reserve_events(RETURN, supply=False),
        *make_swap_events(FINAL, spend=(A_WETH, '1'), receive=(CAD, '200')),
    ], prices)
    identifier, kind, subtype = {
        'deposit': (deposit, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        'burn': (burn, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
        'withdrawal': (
            withdrawal, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        ),
    }[override]
    add_accounting_rule(
        database, kind, subtype, CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
        event_ids=[identifier],
    )
    run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [mint, withdrawal])['entries']
    received = rows[str(mint if override == 'deposit' else withdrawal)]
    assert len(received) == 1
    assert received[0]['basis_source'] == 'price_oracle'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('join', [True, False])
@pytest.mark.parametrize('exchange', ['curve', 'transfer', 'swap'])
def test_canada_token_exchange(
        database: DBHandler,
        interval: int,
        join: bool,
        exchange: str,
) -> None:
    """A carried exchange for or from aDAI changes the wallet's Aave claim exactly once."""
    supplied = '200' if join else '100'
    returned = '110' if join else '200'
    paid = '220' if join else '300'
    events = make_swap_events(PURCHASE, spend=(CAD, supplied), receive=(A_DAI, supplied))
    events.extend(_reserve_events(
        SUPPLY, supply=True, amount=supplied, asset=A_DAI, token_asset=ADAI,
    ))
    if not join:
        events.extend(make_swap_events(
            Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_3CRV, '100'),
        ))
    events.extend(make_swap_events(
        Timestamp(SUPPLY + 2), spend=(CAD, '10'), receive=(A_DAI, '10'),
    ))
    first = len(events)
    events.extend(make_swap_events(SALE, spend=(A_DAI, '10'), receive=(CAD, '6')))
    source, destination = (ADAI, A_3CRV) if join else (A_3CRV, ADAI)
    if exchange == 'swap':
        events.extend(make_swap_events(
            RETURN, spend=(source, '100'), receive=(destination, '100'),
        ))
    else:
        tx = make_evm_tx_hash()
        counterparty = CPT_CURVE if exchange == 'curve' else 'custom'
        deposit = join or exchange == 'transfer'
        events.extend([
            make_evm_event(
                RETURN, HistoryEventType.DEPOSIT if deposit else HistoryEventType.SPEND, '100',
                (HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                 if deposit else HistoryEventSubType.RETURN_WRAPPED),
                asset=source, tx_ref=tx, counterparty=counterparty,
            ),
            make_evm_event(
                RETURN, HistoryEventType.RECEIVE if deposit else HistoryEventType.WITHDRAWAL,
                '100',
                (HistoryEventSubType.RECEIVE_WRAPPED
                 if deposit else HistoryEventSubType.REDEEM_WRAPPED),
                asset=destination, tx_ref=tx, sequence_index=1, counterparty=counterparty,
            ),
        ])

    redemption = Timestamp(RETURN + 86400)
    prices = {(A_DAI, redemption): 1, (ADAI, RETURN): 1, (A_3CRV, RETURN): 1}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        first_sale = run_cost_basis(database, events, prices)[first]
        _, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(
                redemption, supply=False, amount=returned, asset=A_DAI, token_asset=ADAI,
            ),
            *make_swap_events(FINAL, spend=(A_DAI, returned), receive=(CAD, paid)),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('10' if join else '0')
    rows = query_events_cost_basis(database, [first_sale, sale])['entries']
    assert rows[str(first_sale)][0]['superficial_loss'] == ('4' if join else '0')
    assert rows[str(sale)][0]['basis_removed'] == ('114' if join else '200')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('override', ['burn', 'withdrawal', None])
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('interest_only', [True, False])
def test_canada_override_interest(
        database: DBHandler,
        paired_supply: bool,
        override: str | None,
        interval: int,
        interest_only: bool,
) -> None:
    """A rule changes taxation, never the number of aTokens a wallet can burn."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
            *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
            *make_swap_events(
                Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *_reserve_events(Timestamp(SUPPLY + 2), supply=True, second_wallet=True),
        ], prices)
        if interest_only:
            run_cost_basis(database, _reserve_events(Timestamp(RETURN - 1), supply=False))
        burn, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount='0.2' if interest_only else '1.2'),
            *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
        ], prices)
        if override is not None:
            outgoing = override == 'burn'
            add_accounting_rule(
                database, HistoryEventType.SPEND if outgoing else HistoryEventType.WITHDRAWAL,
                HistoryEventSubType.RETURN_WRAPPED if outgoing else HistoryEventSubType.REDEEM_WRAPPED,  # noqa: E501
                CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
                event_ids=[burn if outgoing else receipt],
            )
            run_cost_basis(database, price_map=prices)
        *_, last, _ = run_cost_basis(database, [
            *_reserve_events(Timestamp(FINAL + 1), supply=False, second_wallet=True),
            *make_swap_events(
                Timestamp(FINAL + 86400), spend=(A_WETH, '1'), receive=(CAD, '200'),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [burn, sale, last])['entries']
    assert (str(burn) not in rows) is interest_only
    assert rows[str(last)][0]['basis_removed'] == '100'
    assert rows[str(last)][0]['realized_pnl'] == '100'
    assert FVal(rows[str(sale)][0]['basis_removed']).is_close(
        '125' if override is None or interest_only else '150', max_diff='1e-70',
    )
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('0' if override == 'withdrawal' else '25')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('withdrawn', ['1', '1.2'])
@pytest.mark.parametrize(('replacement', 'cost', 'denied', 'basis'), [
    ('1', '100', '40', '140'), ('0.5', '50', '20', '70'),
])
def test_canada_taxable_burn(
        database: DBHandler,
        interval: int,
        withdrawn: str,
        replacement: str,
        cost: str,
        denied: str,
        basis: str,
) -> None:
    """Only 1 aWETH is sold. The second wallet keeps its full replacement quantity and cost."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 60}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
            *_reserve_events(SUPPLY, supply=True),
            *make_swap_events(
                SALE, spend=(CAD, cost), receive=(AWETH, replacement), location_label=TEST_ADDR2,
            ),
        ])
        burn, _ = run_cost_basis(database, _reserve_events(
            RETURN, supply=False, amount=withdrawn,
        ), prices)
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
            event_ids=[burn],
        )
        sale, _ = run_cost_basis(database, make_swap_events(
            FINAL, spend=(AWETH, replacement), receive=(CAD, '200'), location_label=TEST_ADDR2,
        ), prices)
    rows = query_events_cost_basis(database, [burn, sale])['entries']
    outgoing = rows[str(burn)][0]
    assert outgoing['basis_removed'] == '100'
    assert outgoing['proceeds'] == '60'
    assert outgoing['superficial_loss'] == denied
    assert outgoing['realized_pnl'] == ('0' if denied == '40' else '-20')
    assert rows[str(sale)][0]['basis_removed'] == basis
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('scope', ['default', 'event', 'protocol', 'burn', 'taxable', 'reprice'])
def test_canada_curve_payout_rules(database: DBHandler, interval: int, scope: str) -> None:
    """Repeating the effective rule on a burn or one payout must preserve the allocation."""
    prices = {(A_DAI, RETURN): 1, (A_USDC, RETURN): 1, (A_3CRV, RETURN): 2}
    tx = make_evm_tx_hash()
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, first, _ = run_cost_basis(database, [
            *make_swap_events(PURCHASE, spend=(CAD, '200'), receive=(A_3CRV, '100')),
            *make_swap_events(SUPPLY, spend=(CAD, '20'), receive=(A_DAI, '10')),
            *make_swap_events(SALE, spend=(A_DAI, '10'), receive=(CAD, '10')),
        ])
        burn, dai, usdc = run_cost_basis(database, [
            make_evm_event(
                RETURN, HistoryEventType.SPEND, '100', HistoryEventSubType.RETURN_WRAPPED,
                asset=A_3CRV, tx_ref=tx, counterparty=CPT_CURVE,
            ),
            *(make_evm_event(
                RETURN, HistoryEventType.WITHDRAWAL, '100', HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, tx_ref=tx, sequence_index=i, counterparty=CPT_CURVE,
            ) for i, asset in enumerate((A_DAI, A_USDC), start=1)),
        ], prices)
        if scope in ('burn', 'taxable'):
            add_accounting_rule(
                database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_CURVE,
                taxable=scope == 'taxable', count_cost_basis_pnl=scope == 'taxable',
                event_ids=[burn],
            )
        elif scope != 'default':
            add_accounting_rule(
                database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                CPT_CURVE, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment=(
                    None if scope == 'reprice' else TxAccountingTreatment.BASIS_TRANSFER
                ),
                event_ids=None if scope == 'protocol' else [usdc],
            )
        sale, _, last, _ = run_cost_basis(database, [
            *make_swap_events(FINAL, spend=(A_DAI, '100'), receive=(CAD, '150')),
            *make_swap_events(Timestamp(FINAL + 1), spend=(A_USDC, '100'), receive=(CAD, '150')),
        ], prices)
    ids = [first, dai, usdc, sale, last]
    rows = query_events_cost_basis(database, ids)['entries']
    carry = scope not in ('taxable', 'reprice')
    for receipt in (dai, usdc):
        assert rows[str(receipt)][0]['basis_source'] == (
            'transfer_in' if carry else 'price_oracle'
        )
    assert rows[str(first)][0]['realized_pnl'] == ('-10' if carry else '0')
    assert rows[str(sale)][0]['basis_removed'] == ('100' if carry else '110')
    assert rows[str(sale)][0]['realized_pnl'] == ('50' if carry else '40')
    assert rows[str(last)][0]['basis_removed'] == '100'
    assert rows[str(last)][0]['realized_pnl'] == '50'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, ids)['entries'] == rows


@pytest.mark.parametrize('scope', ['default', 'event', 'protocol', 'swap'])
@pytest.mark.parametrize('paired_return', [True, False])
@pytest.mark.parametrize('withdrawn', ['1', '1.2'])
@pytest.mark.parametrize('beneficiary', ['self', 'plain', 'wrapped'])
def test_canada_supply_rule_scope(
        database: DBHandler,
        scope: str,
        paired_return: bool,
        withdrawn: str,
        beneficiary: str,
) -> None:
    """An independently priced mint still proves a supply, without a second synthetic claim."""
    prices = {(A_WETH, SUPPLY): 100, (AWETH, SUPPLY): 100, (A_WETH, RETURN): 125}
    out_event, in_event = _reserve_events(SUPPLY, supply=True)
    if beneficiary != 'self':
        in_event.location_label = TEST_ADDR2
        in_event.address = ZERO_ADDRESS
        if beneficiary == 'plain':
            # The decoder labels the depositor's event, leaving the beneficiary a plain mint.
            in_event.counterparty = None
            in_event.event_subtype = HistoryEventSubType.NONE
    _, _, deposit, mint = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        out_event, in_event,
    ], prices)
    if scope != 'default':
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
            event_ids=[deposit] if scope in ('event', 'swap') else None,
            accounting_treatment=TxAccountingTreatment.SWAP if scope == 'swap' else None,
        )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        *_, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(
                RETURN, supply=False, amount=withdrawn, paired=paired_return,
                second_wallet=beneficiary != 'self',
            ),
            *make_swap_events(
                FINAL, spend=(A_WETH, withdrawn), receive=(CAD, '200'),
                location_label=TEST_ADDR1 if beneficiary == 'self' else TEST_ADDR2,
            ),
        ], prices)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [mint, sale])['entries']
    assert rows[str(mint)][0]['basis_source'] == (
        'transfer_in' if scope == 'default' else 'price_oracle'
    )
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('25' if withdrawn == '1.2' else '0')
    assert FVal(rows[str(sale)][0]['basis_removed']).is_close(
        '125' if withdrawn == '1.2' else '100', max_diff='1e-70',
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT json_extract(state, '$.canada.pools') FROM cost_basis_checkpoints "
            'ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('{}',)


def _beneficiary_supplies(timestamp: Timestamp, count: int, mint_first: bool) -> list[EvmEvent]:
    tx = make_evm_tx_hash()
    legs: list[EvmEvent] = []
    for i in range(count):
        deposit, mint = _reserve_events(timestamp, supply=True, tx_ref=tx, sequence_start=2 * i)
        mint.counterparty = None
        mint.event_subtype = HistoryEventSubType.NONE
        mint.address = ZERO_ADDRESS
        mint.location_label = TEST_ADDR2
        if mint_first:
            mint.sequence_index, deposit.sequence_index = 2 * i, 2 * i + 1
        legs.extend((deposit, mint))
    return legs


def _supply_batch(timestamp: Timestamp, layout: str, mint_first: bool) -> list[EvmEvent]:
    """Keep (deposit, mint) pairs in insertion order while varying their on-chain order."""
    count = 2 if layout in ('repeated', 'grouped') else 1
    legs = _beneficiary_supplies(timestamp, count, mint_first)
    if layout == 'separated':
        legs[0 if mint_first else 1].sequence_index = 2
        legs.append(make_evm_event(
            timestamp, HistoryEventType.RECEIVE, '1', asset=A_DAI, tx_ref=legs[0].tx_ref,
            sequence_index=1,
        ))
    elif layout == 'grouped':
        deposits, mints = legs[::2], legs[1::2]
        for i, leg in enumerate(mints + deposits if mint_first else deposits + mints):
            leg.sequence_index = i
    return legs


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('layout', ['single', 'repeated', 'separated', 'grouped'])
@pytest.mark.parametrize('mint_first', [False, True])
def test_canada_supply_order(
        database: DBHandler,
        interval: int,
        layout: str,
        mint_first: bool,
) -> None:
    """Repeated supplies to one beneficiary carry basis once even if the mint logs first."""
    prices = {
        (A_WETH, SUPPLY): 100, (AWETH, SUPPLY): 110, (A_WETH, RETURN): 125, (A_DAI, SUPPLY): 1,
    }
    legs = _supply_batch(SUPPLY, layout, mint_first)
    count = len(legs) // 2

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, *supplies = run_cost_basis(database, [
            *make_swap_events(
                PURCHASE, spend=(CAD, str(100 * count)), receive=(A_WETH, str(count)),
            ),
            *legs,
        ], prices)
        with database.conn.read_ctx() as cursor:
            positions = json.loads(cursor.execute(
                "SELECT json_extract(state, '$.canada.aave_v2_positions') "
                'FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
            ).fetchone()[0])
        assert [(reserve[1], claim[1], amount, supplied) for (
            reserve, claim, amount, supplied,
        ) in positions] == [(TEST_ADDR2, TEST_ADDR2, str(count), True)]
        amount = '1.2' if count == 1 else '2.4'
        _, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount=amount, second_wallet=True),
            *make_swap_events(
                FINAL, spend=(A_WETH, amount), receive=(CAD, str(240 * count)),
                location_label=TEST_ADDR2,
            ),
        ], prices)
        for rebuild in (False, True):
            if rebuild:
                with database.user_write() as cursor:
                    database.wipe_cost_basis(cursor)
                run_cost_basis(database, price_map=prices)
            report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
            assert report['report_readiness']['ready']
            assert FVal(report['total_realized_pnl']).is_close(140 * count, max_diff='1e-70')
            assert query_realized_pnl(database, HistoryEventFilterQuery.make(
                identifiers=[receipt],
            ), None)['total_realized_pnl'] == str(25 * count)
            rows = query_events_cost_basis(database, [*supplies, sale])['entries']
            if layout == 'separated':
                assert rows[str(supplies[-1])][0]['basis_source'] == 'price_oracle'
                assert rows[str(supplies[-1])][0]['basis_per_unit'] == '1'
            with database.conn.read_ctx() as cursor:
                assert dict(cursor.execute(
                    "SELECT event_identifier, json_extract(lots_consumed_json, "
                    "'$[0].basis_transfer_in_event_id') FROM event_cost_basis "
                    "WHERE json_extract(lots_consumed_json, '$[0].basis_transfer_in_event_id') "
                    'IS NOT NULL AND timestamp=?', (SUPPLY * 1000,),
                )) == dict(zip(supplies[:count * 2:2], supplies[1::2], strict=True))
            for mint_id in supplies[1::2]:
                assert rows[str(mint_id)][0]['basis_source'] == 'transfer_in'
                assert rows[str(mint_id)][0]['basis_per_unit'] == '100'
            assert FVal(rows[str(sale)][0]['basis_removed']).is_close(
                125 * count, max_diff='1e-70',
            )


@pytest.mark.parametrize('layout', ['single', 'repeated', 'separated', 'grouped'])
@pytest.mark.parametrize('mint_first', [False, True])
def test_canada_supply_lookahead(database: DBHandler, layout: str, mint_first: bool) -> None:
    """A carried aToken mint after a loss affects holdings without creating a purchase."""
    legs = _supply_batch(RETURN, layout, mint_first)
    count = len(legs) // 2
    _, _, _, _, sale, _, *ids = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(AWETH, '1')),
        *make_swap_events(
            Timestamp(PURCHASE + 1), spend=(CAD, str(100 * count)), receive=(A_WETH, str(count)),
        ),
        *make_swap_events(SALE, spend=(AWETH, '1'), receive=(CAD, '60')),
        *legs,
    ], {(AWETH, RETURN): 110, (A_DAI, RETURN): 1})
    rows = query_events_cost_basis(database, [sale, *ids])['entries']
    assert rows[str(sale)][0]['superficial_loss'] == '0'
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[sale],
    ), None)['total_realized_pnl'] == '-40'
    for mint_id in ids[1::2]:
        assert rows[str(mint_id)][0]['basis_source'] == 'transfer_in'


@pytest.mark.parametrize('mint_first', [False, True])
def test_canada_grouped_reserve_mints(database: DBHandler, mint_first: bool) -> None:
    """Same-size mints in reverse reserve order cannot exchange WETH and DAI costs."""
    first, weth, second, dai = _supply_batch(SUPPLY, 'grouped', mint_first)
    second.asset, dai.asset = A_DAI, ADAI
    dai.counterparty = CPT_AAVE_V2
    dai.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
    dai.location_label = TEST_ADDR1
    weth.sequence_index, dai.sequence_index = dai.sequence_index, weth.sequence_index
    *_, weth_id, _, dai_id = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *make_swap_events(Timestamp(PURCHASE + 1), spend=(CAD, '4'), receive=(A_DAI, '1')),
        first, weth, second, dai,
    ], {(AWETH, SUPPLY): 110, (ADAI, SUPPLY): 2})
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [weth_id, dai_id])['entries']
    assert rows[str(weth_id)][0]['basis_per_unit'] == '100'
    assert rows[str(dai_id)][0]['basis_per_unit'] == '4'


@pytest.mark.parametrize('shape', ['payers', 'recipients', 'unequal', 'ignored'])
@pytest.mark.parametrize('mint_first', [False, True])
def test_canada_ambiguous_supplies(
        database: DBHandler,
        shape: str,
        mint_first: bool,
) -> None:
    """Conflicting plain mints leave the affected legs unresolved and other receipts priced."""
    legs = _supply_batch(SUPPLY, 'grouped', mint_first)
    if shape == 'payers':
        legs[2].location_label = TEST_ADDR2
    elif shape == 'unequal':
        legs.pop()
    else:
        legs[3].location_label = TEST_ADDR1
        if shape == 'ignored':
            with database.user_write() as cursor:
                database.add_to_ignored_assets(cursor, AWETH)
    *ids, other = run_cost_basis(database, [
        *legs,
        make_evm_event(
            SUPPLY, HistoryEventType.RECEIVE, asset=A_DAI, tx_ref=legs[0].tx_ref, sequence_index=4,
        ),
    ], {(AWETH, SUPPLY): 110, (A_DAI, SUPPLY): 1})
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
    with database.conn.read_ctx() as cursor:
        payload, = cursor.execute(
            "SELECT payload_json FROM data_issues WHERE kind='incomplete_swap'",
        ).fetchone()
    issue = json.loads(payload)
    assert issue['event_identifiers'] == sorted(ids)
    assert issue['excluded_assets'] == ([AWETH.identifier] if shape == 'ignored' else [])
    assert {leg['event_identifier'] for leg in issue['present_legs']} == (
        set(ids[::2]) if shape == 'ignored' else set(ids)
    )
    rows = query_events_cost_basis(database, [*ids, other])['entries']
    assert set(rows) == {str(other)}
    assert rows[str(other)][0]['basis_per_unit'] == '1'


@pytest.mark.parametrize('mint_first', [False, True])
def test_canada_supply_debit_order(database: DBHandler, mint_first: bool) -> None:
    """Only WETH already held at the payment contributes to the aToken's basis."""
    legs = _supply_batch(SUPPLY, 'separated', mint_first)
    legs[-1].asset = A_WETH
    _, _, deposit, mint, other = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *legs,
    ], {(A_WETH, SUPPLY): 300, (AWETH, SUPPLY): 110})
    rows = query_events_cost_basis(database, [deposit, mint, other])['entries']
    expected = '200' if mint_first else '100'
    assert rows[str(deposit)][0]['basis_removed'] == expected
    assert rows[str(mint)][0]['basis_per_unit'] == expected
    assert rows[str(other)][0]['basis_per_unit'] == '300'


@pytest.mark.parametrize('action', ['sale', 'transfer', 'burn', 'withdrawal', 'reprice'])
def test_canada_early_mint_crosses_claim(database: DBHandler, action: str) -> None:
    """A later payment cannot establish the pooled basis of an intervening aToken debit."""
    deposit, mint = _beneficiary_supplies(SUPPLY, 1, True)
    deposit.sequence_index = 3
    tx = deposit.tx_ref
    if action == 'transfer':
        between = [make_evm_event(
            SUPPLY, HistoryEventType.TRANSFER, asset=AWETH, address=TEST_ADDR2,
            tx_ref=tx, sequence_index=1,
        )]
    elif action in ('burn', 'withdrawal'):
        between = _reserve_events(
            SUPPLY, supply=False, tx_ref=tx, sequence_start=1, paired=action == 'burn',
        )
    else:
        between = make_swap_events(
            SUPPLY, spend=(AWETH, '1'), receive=(CAD, '150'), tx_ref=tx, sequence_start=1,
        )
    run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '50'), receive=(A_WETH, '1')),
        *_reserve_events(Timestamp(PURCHASE + 1), supply=True),
        *make_swap_events(Timestamp(PURCHASE + 2), spend=(CAD, '100'), receive=(A_WETH, '1')),
        *make_swap_events(Timestamp(PURCHASE + 3), spend=(CAD, '4'), receive=(A_DAI, '1')),
    ])
    prices = {(AWETH, SUPPLY): 110, (A_WETH, SUPPLY): 125, (ADAI, SUPPLY): 2}
    payment, receipt, *debit, _, unaffected = run_cost_basis(database, [
        deposit, mint, *between,
        *_reserve_events(
            SUPPLY, supply=True, asset=A_DAI, token_asset=ADAI, tx_ref=tx, sequence_start=4,
        ),
    ], prices)
    if action == 'reprice':
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False, event_ids=[payment],
        )
        run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [payment, receipt, *debit, unaffected])['entries']
    assert rows[str(unaffected)][0]['basis_per_unit'] == '4'
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    if action == 'reprice':
        assert status['ready']
        assert rows[str(receipt)][0]['basis_per_unit'] == '110'
        assert rows[str(debit[0])][0]['basis_removed'] == '80'
    else:
        assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
        assert str(receipt) not in rows and str(payment) not in rows
        if action == 'sale':
            assert rows[str(debit[0])][0]['basis_removed'] == '50'
        with database.conn.read_ctx() as cursor:
            payload, = cursor.execute(
                "SELECT payload_json FROM data_issues WHERE kind='incomplete_swap'",
            ).fetchone()
        assert json.loads(payload)['event_identifiers'] == sorted([receipt, payment])


@pytest.mark.parametrize('mint_first', [False, True])
@pytest.mark.parametrize('mode', ['ignored-mint', 'ignored-gap', 'swap', 'independent'])
def test_canada_separated_supply_rules(
        database: DBHandler,
        mint_first: bool,
        mode: str,
) -> None:
    """Ignoring or repricing one transfer leaves an intervening DAI receipt independent."""
    if mode.startswith('ignored'):
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, AWETH if mode == 'ignored-mint' else A_DAI)
    else:
        add_accounting_rule(
            database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.SWAP if mode == 'swap' else None,
        )
    _, _, deposit, mint, other = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_supply_batch(SUPPLY, 'separated', mint_first),
    ], {(A_WETH, SUPPLY): 300, (AWETH, SUPPLY): 110, (A_DAI, SUPPLY): 1})
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [deposit, mint, other])['entries']
    if mode == 'ignored-gap':
        assert str(other) not in rows
        assert rows[str(mint)][0]['basis_per_unit'] == '100'
    else:
        assert rows[str(other)][0]['basis_per_unit'] == '1'
        if mode == 'ignored-mint':
            assert set(rows) == {str(other)}
        else:
            assert rows[str(mint)][0]['basis_per_unit'] == ('300' if mode == 'swap' else '110')


@pytest.mark.parametrize('shape', ['transfer', 'reserve', 'amount', 'counterparty'])
def test_canada_unrelated_mint(database: DBHandler, shape: str) -> None:
    """An implicit claim cannot absorb a separate acquisition on the same transaction."""
    deposit, other = _beneficiary_supplies(SUPPLY, 1, False)
    if shape == 'transfer':
        other.address = TEST_ADDR1
    elif shape == 'reserve':
        other.asset = ADAI
    elif shape == 'amount':
        other.amount = FVal('1.1')
    else:
        other.counterparty = CPT_CURVE
    _, _, _, receipt = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        deposit, other,
    ], {(other.asset, SUPPLY): 110})
    row = query_events_cost_basis(database, [receipt])['entries'][str(receipt)][0]
    assert row['basis_source'] == 'price_oracle'
    assert row['basis_per_unit'] == '110'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('shape', ['mint', 'transfer', 'different-amount', 'ambiguous'])
def test_canada_beneficiary_lookahead(database: DBHandler, shape: str) -> None:
    """Only an unambiguous mint to B can make a later return include accrued interest."""
    tx = make_evm_tx_hash()
    prices = {(AWETH, SUPPLY): 100, (A_WETH, RETURN): 125}
    events = [
        *make_swap_events(PURCHASE, spend=(CAD, '200'), receive=(A_WETH, '2')),
        *_reserve_events(SUPPLY, supply=True, paired=False, tx_ref=tx),
        make_evm_event(
            SUPPLY, HistoryEventType.RECEIVE, '1.1' if shape == 'different-amount' else '1',
            asset=AWETH, location_label=TEST_ADDR2, tx_ref=tx, sequence_index=1,
            address=TEST_ADDR1 if shape == 'transfer' else ZERO_ADDRESS,
        ),
    ]
    if shape == 'ambiguous':
        events.append(make_evm_event(
            SUPPLY, HistoryEventType.RECEIVE, '1', asset=AWETH, location_label=TEST_ADDR1,
            address=ZERO_ADDRESS, tx_ref=tx, sequence_index=2,
        ))
    *_, first, _, _, receipt, sale, _ = run_cost_basis(database, [
        *events,
        *make_swap_events(SALE, spend=(A_WETH, '1'), receive=(CAD, '60')),
        *_reserve_events(RETURN, supply=False, amount='1.2', second_wallet=True),
        *make_swap_events(
            FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240'), location_label=TEST_ADDR2,
        ),
    ], prices)
    supplied = shape == 'mint'
    rows = query_events_cost_basis(database, [first, sale])['entries']
    assert rows[str(first)][0]['superficial_loss'] == ('8' if supplied else '0')
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)['total_realized_pnl'] == ('25' if supplied else '0')
    if supplied:
        assert FVal(rows[str(sale)][0]['basis_removed']).is_close('133', max_diff='1e-70')
        assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    else:
        status = query_realized_pnl(
            database, HistoryEventFilterQuery.make(), None,
        )['report_readiness']
        expected = {'missing_cost_basis': 1}
        if shape == 'ambiguous':
            expected['incomplete_swap'] = 1
        assert status['open_issues_by_kind'] == expected


@pytest.mark.parametrize('scope', ['event', 'protocol'])
@pytest.mark.parametrize('taxable', [True, False])
@pytest.mark.parametrize(('withdrawn', 'income'), [('1', '0'), ('1.0001', '0.0125')])
def test_canada_withdrawal_rule_scope(
        database: DBHandler,
        tmp_path: Path,
        scope: str,
        taxable: bool,
        withdrawn: str,
        income: str,
) -> None:
    """A known zero interest split stays zero, and each wallet keeps its own principal."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 125, (A_WETH, FINAL): 100}
    *_, receipt = run_cost_basis(database, [
        *_wallet_supplies(),
        *_reserve_events(RETURN, supply=False, amount=withdrawn),
    ], prices)
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, CPT_AAVE_V2,
        taxable=taxable, count_cost_basis_pnl=False,
        event_ids=[receipt] if scope == 'event' else None,
    )
    sale, _, *_, last, _ = run_cost_basis(database, [
        *make_swap_events(Timestamp(RETURN + 1), spend=(A_WETH, withdrawn), receive=(CAD, '200')),
        *_reserve_events(FINAL, supply=False, second_wallet=True),
        *make_swap_events(
            Timestamp(FINAL + 1), spend=(A_WETH, '1'), receive=(CAD, '200'),
            location_label=TEST_ADDR2,
        ),
    ], prices)
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert result['total_realized_pnl'] == (income if taxable else '0')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [receipt, sale, last])['entries']
    assert rows[str(receipt)][0]['basis_source'] == 'price_oracle'
    assert FVal(rows[str(sale)][0]['basis_removed']) == FVal(withdrawn) * 125
    assert rows[str(last)][0]['basis_removed'] == '100'
    export = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(identifiers=[receipt]),
        files=(PnlExportFile.ACQUISITIONS_AND_TRANSFERS, PnlExportFile.PNL_EVENTS),
        directory_path=tmp_path,
    )
    files = {path.stem: path for path in export.paths}
    split = taxable and withdrawn != '1'
    with files[PnlExportFile.ACQUISITIONS_AND_TRANSFERS.value].open(encoding='utf-8') as file:
        entry, = csv.DictReader(file)
        assert entry['amount'] == ('1' if split else withdrawn)
        assert FVal(entry['total_basis_cad']) == FVal(entry['amount']) * 125
    with files[PnlExportFile.PNL_EVENTS.value].open(encoding='utf-8') as file:
        assert [(row['amount'], row['total_pnl_cad']) for row in csv.DictReader(file)] == (
            [('0.0001', '0.0125')] if split else []
        )


@pytest.mark.parametrize('scope', ['event', 'protocol', 'default'])
@pytest.mark.parametrize('batched', [True, False])
def test_canada_batch_override(database: DBHandler, scope: str, batched: bool) -> None:
    """A rule on one half of a redemption leaves a second unambiguous pair independent."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 125}
    tx = make_evm_tx_hash() if batched else None
    *_, burn, _, _, _ = run_cost_basis(database, [
        *make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(A_WETH, '1')),
        *_reserve_events(SUPPLY, supply=True),
        *_reserve_events(RETURN, supply=False, amount='0.5', tx_ref=tx),
        *_reserve_events(RETURN, supply=False, amount='0.5', tx_ref=tx, sequence_start=2),
    ], prices)
    if scope == 'event':
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
            taxable=False, count_cost_basis_pnl=False, event_ids=[burn],
        )
    elif scope == 'protocol':
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, CPT_AAVE_V2,
            taxable=False, count_cost_basis_pnl=False,
        )
    sale, _ = run_cost_basis(database, make_swap_events(
        FINAL, spend=(A_WETH, '1'), receive=(CAD, '200'),
    ), prices)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['basis_removed'] == {'default': '100', 'event': '112.5', 'protocol': '125'}[scope]


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.SWAP,
])
@pytest.mark.parametrize('interval', [1, 10000])
def test_canada_burn_treatment(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        interval: int,
) -> None:
    """A custom basis transfer or swap on a burn cannot consume the other wallet's aTokens."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, burn, receipt = run_cost_basis(database, [
            *_wallet_supplies(), *_reserve_events(RETURN, supply=False, amount='1.2'),
        ], prices)
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
            taxable=False, count_cost_basis_pnl=False, event_ids=[burn],
            accounting_treatment=treatment,
        )
        sale, _, *_, last, _ = run_cost_basis(database, [
            *make_swap_events(FINAL, spend=(A_WETH, '1.2'), receive=(CAD, '240')),
            *_reserve_events(Timestamp(FINAL + 1), supply=False, second_wallet=True),
            *make_swap_events(
                Timestamp(FINAL + 2), spend=(A_WETH, '1'), receive=(CAD, '200'),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [sale, last])['entries']
    carry = treatment == TxAccountingTreatment.BASIS_TRANSFER
    assert FVal(rows[str(sale)][0]['basis_removed']).is_close(
        '125' if carry else '150', max_diff='1e-70',
    )
    assert rows[str(last)][0]['basis_removed'] == '100'
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('25' if carry else '0')


@pytest.mark.parametrize('disposal', ['sale', 'liquidation', 'deferred', 'curve', 'transfer'])
@pytest.mark.parametrize('explicit_reward', [False, True])
@pytest.mark.parametrize('interval', [1, 10000])
def test_canada_token_sale_excess(
        database: DBHandler,
        disposal: str,
        explicit_reward: bool,
        interval: int,
) -> None:
    """A shortfall belongs to the wallet spending the aTokens, never to the next withdrawal."""
    reward = Timestamp(SALE - 1)
    prices = {(AWETH, reward): 125, (AWETH, SALE): 125, (A_3CRV, SALE): 125}
    events = _wallet_supplies()
    if explicit_reward:
        add_accounting_rule(
            database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
        )
        events.append(make_evm_event(
            reward, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    if disposal == 'liquidation':
        outgoing = [make_evm_event(
            SALE, HistoryEventType.LOSS, '1.2', HistoryEventSubType.LIQUIDATE,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        )]
    elif disposal in ('curve', 'transfer'):
        protocol = CPT_CURVE if disposal == 'curve' else 'custom'
        tx = make_evm_tx_hash()
        outgoing = [
            make_evm_event(
                SALE, HistoryEventType.DEPOSIT, '1.2', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=AWETH, tx_ref=tx, counterparty=protocol,
            ),
            make_evm_event(
                SALE, HistoryEventType.RECEIVE, '1.2', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_3CRV, tx_ref=tx, sequence_index=1, counterparty=protocol,
            ),
        ]
    else:
        if disposal == 'deferred':
            with database.user_write() as cursor:
                database.set_settings(cursor, ModifiableDBSettings(include_crypto2crypto=False))
        outgoing = make_swap_events(
            SALE, spend=(AWETH, '1.2'),
            receive=(CAD, '150') if disposal == 'sale' else (A_3CRV, '1.2'),
        )

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        spent = run_cost_basis(database, outgoing, prices)[0]
        *_, last, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, second_wallet=True),
            *make_swap_events(
                FINAL, spend=(A_WETH, '1'), receive=(CAD, '200'), location_label=TEST_ADDR2,
            ),
        ], prices)
    rows = query_events_cost_basis(database, [spent, last])['entries']
    unit = FVal(225) / FVal('2.2') if explicit_reward else FVal(100)
    assert FVal(rows[str(last)][0]['basis_removed']).is_close(unit, max_diff='1e-70')
    assert FVal(rows[str(spent)][0]['basis_removed']).is_close(
        unit * (FVal('1.2') if explicit_reward else 1), max_diff='1e-70',
    )
    if disposal == 'sale':
        assert rows[str(spent)][0]['proceeds'] == '150'
        assert rows[str(spent)][0]['taxfree_pnl'] == '0'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT event_identifier, json_extract(payload_json, '$.uncovered_amount') "
            "FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall() == ([] if explicit_reward else [(spent, '0.2')])
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [spent, last])['entries'] == rows


@pytest.mark.parametrize('explicit_reward', [False, True])
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('second_supply', [False, True])
def test_canada_token_transfer_excess(
        database: DBHandler,
        tmp_path: Path,
        explicit_reward: bool,
        interval: int,
        second_supply: bool,
) -> None:
    """A transfer of accrued units must leave no aTokens after the destination redeems."""
    events = _wallet_supplies(second_supply)
    prices = {(AWETH, SALE): 125, (A_WETH, RETURN): 125}
    if explicit_reward:
        add_accounting_rule(
            database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
        )
        events.append(make_evm_event(
            SALE, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    events.append(make_evm_event(
        Timestamp(SALE + 1), HistoryEventType.TRANSFER, '1.2', asset=AWETH, address=TEST_ADDR2,
    ))
    quantity = '2.2' if second_supply else '1.2'
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        transfer = run_cost_basis(database, events, prices)[-1]
        _, receipt, sale, _ = run_cost_basis(database, [
            *_reserve_events(RETURN, supply=False, amount=quantity, second_wallet=True),
            *make_swap_events(
                FINAL, spend=(A_WETH, quantity), receive=(CAD, '240'), location_label=TEST_ADDR2,
            ),
        ], prices)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('0' if explicit_reward else '25')
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert FVal(sold['basis_removed']).is_close(
        '225' if second_supply else '125', max_diff='1e-70',
    )
    result = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(identifiers=[transfer]),
        files=(PnlExportFile.ACQUISITIONS_AND_TRANSFERS,),
        directory_path=tmp_path,
    )
    with result.paths[0].open(encoding='utf-8') as file:
        movements = {
            row['direction']: (row['amount'], FVal(row['total_basis_cad']))
            for row in csv.DictReader(file)
        }
    assert set(movements) == {'spend', 'receive'}
    for amount, basis in movements.values():
        assert amount == ('1.2' if explicit_reward else '1')
        expected = FVal(225) * FVal('1.2') / FVal('2.2') if second_supply else FVal(125)
        assert basis.is_close(expected if explicit_reward else FVal(100), max_diff='1e-70')
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT json_extract(state, '$.canada.pools') FROM cost_basis_checkpoints "
            'ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('{}',)


@pytest.mark.parametrize('interval', [1, 10000])
def test_canada_token_sale_excess_lookahead(database: DBHandler, interval: int) -> None:
    """A later shortfall on A must not shrink B's closing replacement balance."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, first, _ = run_cost_basis(database, [
            *_wallet_supplies(),
            *make_swap_events(
                SALE, spend=(AWETH, '1'), receive=(CAD, '60'), location_label=TEST_ADDR2,
            ),
        ])
        spent, _, last, _ = run_cost_basis(database, [
            *make_swap_events(RETURN, spend=(AWETH, '1.2'), receive=(CAD, '150')),
            *make_swap_events(
                FINAL, spend=(AWETH, '1'), receive=(CAD, '200'), location_label=TEST_ADDR2,
            ),
        ])
        run_cost_basis(database, make_swap_events(
            Timestamp(SALE + 86400), spend=(CAD, '100'), receive=(AWETH, '1'),
            location_label=TEST_ADDR2,
        ))
    ids = [first, spent, last]
    rows = query_events_cost_basis(database, ids)['entries']
    assert rows[str(first)][0]['superficial_loss'] == '40'
    assert rows[str(first)][0]['realized_pnl'] == '0'
    assert rows[str(spent)][0]['basis_removed'] == '120'
    assert rows[str(last)][0]['basis_removed'] == '120'
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database)
    assert query_events_cost_basis(database, ids)['entries'] == rows


@pytest.mark.parametrize('paired', [True, False])
def test_canada_unknown_withdrawal_rule(database: DBHandler, paired: bool) -> None:
    """Without an observed claim, an explicit taxable receipt is not a known zero reward."""
    prices = {(A_WETH, RETURN): 125, (AWETH, RETURN): 125}
    *_, receipt = run_cost_basis(database, _reserve_events(
        RETURN, supply=False, paired=paired,
    ), prices)
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, CPT_AAVE_V2,
        taxable=True, count_cost_basis_pnl=False, event_ids=[receipt],
    )
    run_cost_basis(database, price_map=prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '125'


@pytest.mark.parametrize('purchased', [True, False])
@pytest.mark.parametrize('second_supply', [True, False])
def test_canada_transfer_no_supply(
        database: DBHandler,
        purchased: bool,
        second_supply: bool,
) -> None:
    """A purchase is principal but cannot establish that the transferred excess is yield."""
    events = (
        make_swap_events(PURCHASE, spend=(CAD, '100'), receive=(AWETH, '1'))
        if purchased else []
    )
    if second_supply:
        events.extend([
            *make_swap_events(
                Timestamp(SUPPLY + 1), spend=(CAD, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *_reserve_events(Timestamp(SUPPLY + 2), supply=True, second_wallet=True),
        ])
    quantity = '2.2' if second_supply else '1.2'
    *_, transfer, _, receipt, sale, _ = run_cost_basis(database, [
        *events,
        make_evm_event(SALE, HistoryEventType.TRANSFER, '1.2', asset=AWETH, address=TEST_ADDR2),
        *_reserve_events(RETURN, supply=False, amount=quantity, second_wallet=True),
        *make_swap_events(
            FINAL, spend=(A_WETH, quantity), receive=(CAD, '240'), location_label=TEST_ADDR2,
        ),
    ], {(A_WETH, RETURN): 125})
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '0'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT event_identifier, json_extract(payload_json, '$.uncovered_amount') "
            "FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall() == [(transfer, '0.2' if purchased else '1.2')]
        assert cursor.execute(
            "SELECT json_extract(state, '$.canada.pools') FROM cost_basis_checkpoints "
            'ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('{}',)
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    expected_basis = FVal(100) * (int(purchased) + int(second_supply))
    assert FVal(sold['basis_removed']).is_close(expected_basis, max_diff='1e-70')


def test_canada_sale_no_supply(database: DBHandler) -> None:
    """Even a completely unknown selling wallet cannot consume a second wallet's aTokens."""
    *_, sale, _, _, _, last, _ = run_cost_basis(database, [
        *_wallet_supplies(second_wallet=False),
        *make_swap_events(
            SALE, spend=(AWETH, '1'), receive=(CAD, '125'), location_label=TEST_ADDR2,
        ),
        *_reserve_events(RETURN, supply=False),
        *make_swap_events(FINAL, spend=(A_WETH, '1'), receive=(CAD, '200')),
    ])
    rows = query_events_cost_basis(database, [sale, last])['entries']
    assert rows[str(sale)][0]['proceeds'] == '125'
    assert rows[str(sale)][0]['basis_removed'] == '0'
    assert rows[str(last)][0]['basis_removed'] == '100'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT event_identifier FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall() == [(sale,)]


def test_canada_transfer_only_interest(database: DBHandler) -> None:
    """A transfer after the last principal withdrawal can consist entirely of yield."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        *_, transfer = run_cost_basis(database, [
            *_wallet_supplies(second_wallet=False),
            *_reserve_events(SALE, supply=False),
            make_evm_event(
                Timestamp(SALE + 1), HistoryEventType.TRANSFER, '0.2',
                asset=AWETH, address=TEST_ADDR2,
            ),
        ])
        _, receipt = run_cost_basis(database, _reserve_events(
            FINAL, supply=False, amount='0.2', second_wallet=True,
        ), {(A_WETH, FINAL): 125})
    assert query_events_cost_basis(database, [transfer])['entries'] == {}
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('route', [
    'same', 'gateway', 'different', 'other', 'missing',
    'batch', 'equal', 'extra-burn', 'extra-payout',
])
def test_canada_aave_gateway(database: DBHandler, interval: int, route: str) -> None:
    """The gateway can pay B for a burn in A without reducing B's own principal."""
    tx = make_evm_tx_hash()
    receiver = TEST_ADDR1 if route == 'same' else TEST_ADDR2
    gateway = TEST_ADDR1 if route == 'other' else ETH_GATEWAYS[0]
    prices = {(A_ETH, RETURN): 125, (AWETH, RETURN): 125}
    supplies = _wallet_supplies()
    extra: list[EvmEvent] = []
    if route in ('batch', 'equal', 'extra-burn', 'extra-payout'):
        amount = '1.2' if route == 'equal' else '1'
        supplies.extend([
            *make_swap_events(Timestamp(SUPPLY + 3), spend=(CAD, '2'), receive=(A_DAI, amount)),
            *_reserve_events(
                Timestamp(SUPPLY + 4), supply=True, amount=amount, asset=A_DAI, token_asset=ADAI,
            ),
        ])
        extra = _reserve_events(
            RETURN, supply=False, amount=amount, asset=A_DAI, token_asset=ADAI,
            tx_ref=tx, sequence_start=2,
        )
        if route in ('extra-burn', 'extra-payout'):
            burn_leg = route == 'extra-burn'
            extra.append(make_evm_event(
                RETURN, HistoryEventType.SPEND if burn_leg else HistoryEventType.WITHDRAWAL,
                '1.2', HistoryEventSubType.RETURN_WRAPPED if burn_leg else
                HistoryEventSubType.REDEEM_WRAPPED, asset=AWETH if burn_leg else A_ETH,
                counterparty=CPT_AAVE_V2, tx_ref=tx, address=gateway, sequence_index=4,
                location_label=TEST_ADDR1 if burn_leg else TEST_ADDR2,
            ))
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, supplies, prices)
        burn, receipt, *additional = run_cost_basis(database, [
            make_evm_event(
                RETURN, HistoryEventType.SPEND, '1.2', HistoryEventSubType.RETURN_WRAPPED,
                asset=AWETH, counterparty=CPT_AAVE_V2, tx_ref=tx, address=gateway,
            ),
            make_evm_event(
                RETURN, HistoryEventType.WITHDRAWAL, '1.2', HistoryEventSubType.REDEEM_WRAPPED,
                asset=A_ETH, counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=1,
                address=ETH_GATEWAYS[1] if route == 'different' else (
                    None if route == 'missing' else gateway
                ), location_label=receiver,
            ),
            *extra,
        ], prices)
        if additional:
            dai = query_events_cost_basis(database, additional)['entries']
            assert dai[str(additional[0])][0]['basis_removed'] == '2'
        if route not in ('same', 'gateway', 'batch', 'equal'):
            status = query_realized_pnl(
                database, HistoryEventFilterQuery.make(), None,
            )['report_readiness']
            assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
            assert query_events_cost_basis(database, [burn, receipt])['entries'] == {}
            return

        sale, _, *_, last, _ = run_cost_basis(database, [
            *make_swap_events(
                FINAL, spend=(A_ETH, '1.2'), receive=(CAD, '240'), location_label=receiver,
            ),
            *_reserve_events(Timestamp(FINAL + 1), supply=False, second_wallet=True),
            *make_swap_events(
                Timestamp(FINAL + 2), spend=(A_WETH, '1'), receive=(CAD, '200'),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    rows = query_events_cost_basis(database, [burn, receipt, sale, last])['entries']
    assert rows[str(burn)][0]['location_label'] == TEST_ADDR1
    assert rows[str(receipt)][0]['location_label'] == receiver
    assert FVal(rows[str(sale)][0]['basis_removed']).is_close('125', max_diff='1e-70')
    assert rows[str(last)][0]['basis_removed'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('route', ['self', 'reversed', 'separate', 'crossed', 'competing'])
def test_canada_gateway_wallets(database: DBHandler, interval: int, route: str) -> None:
    """A gateway batch needs a unique adjacent pair per wallet or a unique gateway."""
    tx = make_evm_tx_hash()
    prices = {(A_ETH, RETURN): 125, (AWETH, RETURN): 125}
    legs: list[EvmEvent] = []
    for i, receiver in enumerate((TEST_ADDR1, TEST_ADDR2)):
        burn, payout = _reserve_events(
            RETURN, supply=False, amount='1.2', asset=A_ETH, second_wallet=bool(i),
            tx_ref=tx, sequence_start=2 * i,
        )
        burn.address = payout.address = ETH_GATEWAYS[i if route == 'separate' else 0]
        if route in ('crossed', 'separate'):
            payout.location_label = TEST_ADDR1 if i else TEST_ADDR2
        else:
            payout.location_label = TEST_ADDR1 if route == 'competing' else receiver
        if route == 'reversed':
            payout.sequence_index, burn.sequence_index = burn.sequence_index, payout.sequence_index
        legs.extend((burn, payout))

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, _wallet_supplies(), prices)
        ids = run_cost_basis(database, legs, prices)
        if route in ('crossed', 'competing'):
            assert query_events_cost_basis(database, ids)['entries'] == {}
            report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
            assert report['report_readiness']['open_issues_by_kind'] == {'incomplete_swap': 1}
            return

        sales = run_cost_basis(database, [
            *make_swap_events(
                FINAL, spend=(A_ETH, '1.2'), receive=(CAD, '240'), location_label=TEST_ADDR1,
            ),
            *make_swap_events(
                Timestamp(FINAL + 1), spend=(A_ETH, '1.2'), receive=(CAD, '240'),
                location_label=TEST_ADDR2,
            ),
        ], prices)
        for rebuild in (False, True):
            if rebuild:
                with database.user_write() as cursor:
                    database.wipe_cost_basis(cursor)
                run_cost_basis(database, price_map=prices)
            assert query_pnl_report_open_issue_ids(
                database, HistoryEventFilterQuery.make(),
            ) == set()
            rows = query_events_cost_basis(database, sales)['entries']
            for receipt, sale in zip(ids[1::2], sales[::2], strict=True):
                assert query_realized_pnl(database, HistoryEventFilterQuery.make(
                    identifiers=[receipt],
                ), None)['total_realized_pnl'] == '25'
                assert FVal(rows[str(sale)][0]['basis_removed']).is_close('125', max_diff='1e-70')


@pytest.mark.parametrize('tagged', [True, False])
def test_canada_aave_pool_evidence(database: DBHandler, tagged: bool) -> None:
    """Explicit pool operations and ignored legs take priority over reserve matching."""
    from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY

    tx = make_evm_tx_hash()
    burn, first = _reserve_events(RETURN, supply=False, asset=A_ETH, tx_ref=tx)
    second, = _reserve_events(
        RETURN, supply=False, asset=A_ETH, paired=False, tx_ref=tx, sequence_start=2,
    )
    first.amount = second.amount = FVal('0.5')
    if tagged:
        for leg in (burn, first, second):
            leg.extra_data = {LP_OPERATION_EXTRA_DATA_KEY: {
                'operation_id': 'explicit', 'operation_type': 'exit', 'payout_count': 2,
            }}
    else:
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, A_ETH)
    run_cost_basis(database, _wallet_supplies(False))
    ids = run_cost_basis(database, [burn, first, second], {
        (A_ETH, RETURN): 125, (AWETH, RETURN): 125,
    })
    rows = query_events_cost_basis(database, ids)['entries']
    if tagged:
        assert rows[str(ids[0])][0]['basis_removed'] == '100'
        for payout in ids[1:]:
            assert rows[str(payout)][0]['basis_source'] == 'price_oracle'
    else:
        assert rows == {}
        with database.conn.read_ctx() as cursor:
            payload, = cursor.execute(
                "SELECT payload_json FROM data_issues WHERE kind='incomplete_swap'",
            ).fetchone()
        assert json.loads(payload)['excluded_assets'] == [A_ETH.identifier]


@pytest.mark.parametrize('payout', ['0.5', '1.5'])
def test_canada_mismatched_aave_amount(database: DBHandler, payout: str) -> None:
    """An unmatched payout cannot debit principal or create interest for the wallet."""
    burn, receipt = _reserve_events(RETURN, supply=False)
    receipt.amount = FVal(payout)
    *_, burn_id, receipt_id, sale, _ = run_cost_basis(database, [
        *_wallet_supplies(second_wallet=False),
        burn, receipt,
        *make_swap_events(FINAL, spend=(AWETH, '1'), receive=(CAD, '200')),
    ], {(A_WETH, RETURN): 125})
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['ready'] is False
    assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
    rows = query_events_cost_basis(database, [burn_id, receipt_id, sale])['entries']
    assert set(rows) == {str(sale)}
    assert rows[str(sale)][0]['basis_removed'] == '100'


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('override', [True, False])
def test_canada_mismatched_reserve(database: DBHandler, batch: bool, override: bool) -> None:
    """An aWETH burn cannot redeem DAI just because both reserves hold the requested amount."""
    tx = make_evm_tx_hash()
    events = _reserve_events(RETURN, supply=False, asset=A_DAI, token_asset=AWETH, tx_ref=tx)
    if batch:
        events.extend(_reserve_events(
            RETURN, supply=False, asset=A_DAI, token_asset=AWETH, tx_ref=tx, sequence_start=2,
        ))
    run_cost_basis(database, [
        *_wallet_supplies(second_wallet=False),
        *make_swap_events(Timestamp(SUPPLY + 1), spend=(CAD, '2'), receive=(A_DAI, '1')),
        *_reserve_events(Timestamp(SUPPLY + 2), supply=True, asset=A_DAI, token_asset=ADAI),
    ])
    ids = run_cost_basis(database, events)
    if override:
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            CPT_AAVE_V2, taxable=False, count_cost_basis_pnl=False, event_ids=[ids[1]],
        )
    eth_sale, _, dai_sale, _ = run_cost_basis(database, [
        *make_swap_events(FINAL, spend=(AWETH, '1'), receive=(CAD, '200')),
        *make_swap_events(Timestamp(FINAL + 1), spend=(ADAI, '1'), receive=(CAD, '3')),
    ])
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
    assert query_events_cost_basis(database, ids)['entries'] == {}
    rows = query_events_cost_basis(database, [eth_sale, dai_sale])['entries']
    assert rows[str(eth_sale)][0]['basis_removed'] == '100'
    assert rows[str(dai_sale)][0]['basis_removed'] == '2'


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('shape', [
    'adjacent', 'payout-first', 'unequal', 'separate', 'crossed', 'nonadjacent',
    'unknown-first', 'unknown-last',
])
def test_canada_equal_aave_reserves(database: DBHandler, shape: str, interval: int) -> None:
    """Different reserves need independent evidence when wallet and quantity coincide."""
    quantity = '2' if shape == 'unequal' else '1'
    tx = make_evm_tx_hash()
    weth = _reserve_events(
        RETURN, supply=False, tx_ref=tx,
        token_asset=A_USDC if shape == 'unknown-first' else AWETH,
        asset=A_DAI if shape == 'crossed' else A_WETH,
    )
    dai = _reserve_events(
        RETURN, supply=False, amount=quantity, tx_ref=None if shape == 'separate' else tx,
        token_asset=A_USDC if shape == 'unknown-last' else ADAI,
        asset=A_WETH if shape == 'crossed' else A_DAI, sequence_start=2,
    )
    if shape == 'nonadjacent':
        weth[1].sequence_index, dai[0].sequence_index = 2, 1
    elif shape == 'payout-first':
        dai[0].sequence_index, dai[1].sequence_index = 3, 2

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *_wallet_supplies(second_wallet=False),
            *make_swap_events(
                Timestamp(SUPPLY + 1), spend=(CAD, quantity), receive=(A_DAI, quantity),
            ),
            *_reserve_events(
                Timestamp(SUPPLY + 2), supply=True, amount=quantity, asset=A_DAI, token_asset=ADAI,
            ),
        ])
        ids = run_cost_basis(database, [*weth, *dai])
        if shape in ('crossed', 'nonadjacent', 'unknown-first', 'unknown-last'):
            status = query_realized_pnl(
                database, HistoryEventFilterQuery.make(), None,
            )['report_readiness']
            assert status['open_issues_by_kind'] == {'incomplete_swap': 1}
            assert query_events_cost_basis(database, ids)['entries'] == {}
            return

        eth_sale, _, dai_sale, _ = run_cost_basis(database, [
            *make_swap_events(FINAL, spend=(A_WETH, '1'), receive=(CAD, '200')),
            *make_swap_events(
                Timestamp(FINAL + 1), spend=(A_DAI, quantity), receive=(CAD, quantity),
            ),
        ])
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()
    rows = query_events_cost_basis(database, [eth_sale, dai_sale])['entries']
    assert rows[str(eth_sale)][0]['basis_removed'] == '100'
    assert rows[str(dai_sale)][0]['basis_removed'] == quantity
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(), None,
    )['total_realized_pnl'] == '100'


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('acquire', [True, False])
def test_canada_implicit_claim_dependencies(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        paired_supply: bool,
        acquire: bool,
) -> None:
    """The first observed aToken must retain the reserve's earlier missing-price link."""
    add_nontaxable_receive_rule(database)
    prices = {(A_WETH, RETURN): 125, (AWETH, SALE): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        buy, *_ = run_cost_basis(database, [
            make_evm_event(PURCHASE, HistoryEventType.RECEIVE, asset=A_WETH),
            *_reserve_events(SUPPLY, supply=True, paired=paired_supply),
        ], prices)
        if acquire:
            run_cost_basis(database, [
                *make_swap_events(SALE, spend=(CAD, '25'), receive=(AWETH, '0.2')),
                *_reserve_events(RETURN, supply=False, amount='1.2'),
            ], prices)
        sale, _ = run_cost_basis(database, make_swap_events(
            FINAL, spend=(A_WETH, '1.2') if acquire else (AWETH, '1'), receive=(CAD, '200'),
        ), prices)
    scope = HistoryEventFilterQuery.make(identifiers=[sale])
    for corrected in (False, True):
        if corrected:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(PURCHASE * 1000), include_balances=False)
            prices[A_WETH, PURCHASE] = 100
            run_cost_basis(database, price_map=prices)
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, scope, price_dependencies=dependencies,
        )) == int(not corrected)
        assert dependencies.impact(buy) == (None if corrected else {
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
        })
        result = export_pnl_report(
            database=database, filter_query=scope, files=(PnlExportFile.LOT_DISPOSALS,),
            directory_path=tmp_path,
        )
        with result.paths[0].open(encoding='utf-8') as file:
            assert {row['basis_status'] for row in csv.DictReader(file)} == {
                '' if corrected else 'provisional_pool',
            }
        sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
        expected = FVal(100 * int(corrected) + 25 * int(acquire))
        assert FVal(sold['basis_removed']).is_close(expected, max_diff='1e-70')


@pytest.mark.parametrize('legacy', [False, True])
def test_canada_implicit_claim_checkpoint(database: DBHandler, legacy: bool) -> None:
    """Keep reserve price inputs through a partial sale, replaying older checkpoints."""
    add_nontaxable_receive_rule(database)
    buy, deposit = run_cost_basis(database, [
        make_evm_event(PURCHASE, HistoryEventType.RECEIVE, asset=A_WETH),
        *_reserve_events(SUPPLY, supply=True, paired=False),
    ])
    with database.user_write() as cursor:
        timestamp, raw = cursor.execute(
            'SELECT timestamp, state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()
        state = json.loads(raw)
        claim, = (lots for bucket, lots in state['buckets'] if bucket[2] == AAVE_V2_CLAIM)
        assert claim.pop('acb_sources') == [deposit]
        if legacy:
            cursor.execute(
                'UPDATE cost_basis_checkpoints SET state=? WHERE timestamp=?',
                (json.dumps(state), timestamp),
            )
    run_cost_basis(database, make_swap_events(
        SALE, spend=(AWETH, '0.5'), receive=(CAD, '100'),
    ))
    sale, _, _, _, fresh, _ = run_cost_basis(database, [
        *make_swap_events(FINAL, spend=(AWETH, '0.5'), receive=(CAD, '100')),
        *make_swap_events(Timestamp(FINAL + 1), spend=(CAD, '120'), receive=(AWETH, '1')),
        *make_swap_events(Timestamp(FINAL + 2), spend=(AWETH, '1'), receive=(CAD, '150')),
    ])
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=[sale, fresh]),
        price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(buy) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
    }
