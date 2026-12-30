"""French cost basis for wrapped assets, redemptions and pool exits."""
import csv
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis, query_realized_pnl
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
)
from rotkehlchen.assets.asset import Asset, UnderlyingToken
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_CDAI, A_DAI, A_ETH, A_EUR, A_USDC, A_WETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.fval import FVal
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
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.wrapped import ADAI, AWETH, reserve_events
from rotkehlchen.types import ChainID, Timestamp, TokenKind

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = pytest.mark.usefixtures('french_accounting')


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize(('protocol', 'burned', 'returned'), [
    (CPT_WETH, '1', '1'),
    (CPT_AAVE_V2, '1', '1'),
    (CPT_AAVE_V2, '1', '1.2'),
    (CPT_AAVE_V2, '1.2', '1.2'),
])
@pytest.mark.parametrize('quote', [125, None])
def test_french_paired_redemption(
        database: DBHandler,
        protocol: str,
        burned: str,
        returned: str,
        quote: int | None,
) -> None:
    """The published burn rules are protocol-specific. Only Aave interest adds cost."""
    underlying, wrapped = (A_ETH, A_WETH) if protocol == CPT_WETH else (A_WETH, AWETH)
    deposit, redeem = make_evm_tx_hash(), make_evm_tx_hash()
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(underlying, '1')),
            make_evm_event(
                FEBRUARY, HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=underlying, counterparty=protocol, tx_ref=deposit,
            ),
            make_evm_event(
                FEBRUARY, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=wrapped, counterparty=protocol, tx_ref=deposit, sequence_index=1,
            ),
        ])
        _, receipt, sale, _ = run_cost_basis(database, [
            make_evm_event(
                MARCH, HistoryEventType.SPEND, burned, HistoryEventSubType.RETURN_WRAPPED,
                asset=wrapped, counterparty=protocol, tx_ref=redeem,
            ),
            make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, returned, HistoryEventSubType.REDEEM_WRAPPED,
                asset=underlying, counterparty=protocol, tx_ref=redeem, sequence_index=1,
            ),
            *make_swap_events(AUGUST, spend=(underlying, returned), receive=(A_EUR, '200')),
        ], {(underlying, MARCH): quote})
    rows = query_events_cost_basis(database, [receipt, sale])['entries']
    if burned != returned:
        assert str(receipt) not in rows
        assert rows[str(sale)][0]['basis_removed'] is None
        assert 'incomplete_swap' in query_realized_pnl(
            database, HistoryEventFilterQuery.make(), None,
        )['report_readiness']['open_issues_by_kind']
        return
    disposal = rows[str(sale)][0]
    earned = returned != '1'
    unpriced = earned and quote is None
    assert disposal['basis_removed'] == (None if unpriced else '125' if earned else '100')
    assert disposal['realized_pnl'] == (None if unpriced else '75' if earned else '100')
    if earned:
        assert rows[str(receipt)][0]['portfolio_cost_added'] == (None if unpriced else '25')
    else:
        assert rows[str(receipt)][0]['basis_source'] == 'transfer_in'
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(),
    )) == int(unpriced)
    if earned and not unpriced:
        income = query_realized_pnl(database, HistoryEventFilterQuery.make(
            identifiers=[receipt],
        ), None)
        assert income['total_realized_pnl'] == '25'


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('first_return', ['0', '0.9', '1'])
@pytest.mark.parametrize('other_wallet', [False, True])
def test_french_reserve_principal(
        database: DBHandler,
        interval: int,
        first_return: str,
        other_wallet: bool,
) -> None:
    """An exhausted reserve remains known, even while another wallet has principal."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
        ])
        if other_wallet:
            run_cost_basis(database, [
                *make_swap_events(
                    Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                    location_label=TEST_ADDR2,
                ),
                *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
            ])
        if first_return != '0':
            run_cost_basis(database, reserve_events(
                Timestamp(MARCH - 1), supply=False, amount=first_return,
            ))

        _, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount=str(FVal('1.2') - FVal(first_return))),
            *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
        ], {(A_WETH, MARCH): 125, (AWETH, AUGUST): 200})
    entries = query_events_cost_basis(database, [receipt, sale])['entries']
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    sold = entries[str(sale)][0]
    assert sold['portfolio_value'] == ('440' if other_wallet else '240')
    assert FVal(sold['basis_removed']) == (FVal(225) * 240 / 440 if other_wallet else 125)
    if other_wallet:
        *_, last, _ = run_cost_basis(database, [
            *reserve_events(Timestamp(AUGUST + 1), supply=False, second_wallet=True),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ])
        last_sale = query_events_cost_basis(database, [last])['entries'][str(last)][0]
        assert last_sale['portfolio_value'] == '200'
        assert FVal(last_sale['basis_removed']) + FVal(sold['basis_removed']) == 225
    else:
        assert sold['realized_pnl'] == '115'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired_supply', [False, True])
@pytest.mark.parametrize('paired_return', [False, True])
def test_french_reserve_shapes(
        database: DBHandler,
        interval: int,
        paired_supply: bool,
        paired_return: bool,
) -> None:
    """The reserve survives an incomplete decode on either side of the deposit."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
        ])
        *_, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, paired=paired_return),
            *make_swap_events(AUGUST, spend=(A_WETH, '1'), receive=(A_EUR, '200')),
        ], {(A_WETH, MARCH): 125, (AWETH, AUGUST): 200})
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == '200'
    assert sold['basis_removed'] == sold['realized_pnl'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('group', ['debt', 'twice', 'ambiguous', 'extra-payout'])
def test_french_grouped_redemptions(database: DBHandler, group: str) -> None:
    """Independent returns in one transaction must not manufacture a purchase."""
    deposit, tx = make_evm_tx_hash(), make_evm_tx_hash()
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        make_evm_event(
            FEBRUARY, HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            counterparty=CPT_WETH, tx_ref=deposit,
        ),
        make_evm_event(
            FEBRUARY, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_WETH, counterparty=CPT_WETH, tx_ref=deposit, sequence_index=1,
        ),
    ]
    if group == 'debt':
        events.append(make_evm_event(
            Timestamp(FEBRUARY + 1), HistoryEventType.RECEIVE, '1',
            HistoryEventSubType.GENERATE_DEBT, counterparty=CPT_AAVE_V2,
        ))
    for idx, amount in enumerate(('1',) if group == 'debt' else ('0.4', '0.6')):
        events.append(make_evm_event(
            MARCH, HistoryEventType.SPEND, amount, HistoryEventSubType.RETURN_WRAPPED,
            asset=A_WETH, counterparty=CPT_WETH, tx_ref=tx, sequence_index=2 * idx,
        ))
        if group != 'ambiguous' or idx == 1:
            events.append(make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, '1' if group == 'ambiguous' else amount,
                HistoryEventSubType.REDEEM_WRAPPED, counterparty=CPT_WETH, tx_ref=tx,
                sequence_index=2 * idx + 1,
            ))
    if group == 'extra-payout':
        events.append(make_evm_event(
            MARCH, HistoryEventType.WITHDRAWAL, '0.2', HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=CPT_WETH, tx_ref=tx, sequence_index=4,
        ))
    if group == 'debt':
        events.extend((
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
                asset=debt, counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=2,
            ),
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '1', HistoryEventSubType.PAYBACK_DEBT,
                counterparty=CPT_AAVE_V2, tx_ref=tx, sequence_index=3,
            ),
        ))
    *_, sale, _ = run_cost_basis(database, [
        *events, *make_swap_events(AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '200')),
    ], {(A_ETH, MARCH): 125, (A_WETH, MARCH): 125})
    issues = query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make())
    if group in ('ambiguous', 'extra-payout'):
        status = query_realized_pnl(
            database, HistoryEventFilterQuery.make(), None,
        )['report_readiness']
        assert status['ready'] is False
        assert status['open_issues_by_kind']['incomplete_swap'] == 1
        return
    assert issues == set()
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['realized_pnl'] == sold['basis_removed'] == '100'


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('paired', [False, True])
def test_french_unknown_reserve(database: DBHandler, paired: bool) -> None:
    """An opening balance with no known supply cannot be treated as pure interest."""
    run_cost_basis(database, reserve_events(MARCH, supply=False, paired=paired), {
        (A_WETH, MARCH): 125,
    })
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert result['total_realized_pnl'] == '0'
    assert result['report_readiness']['open_issues_by_kind'] == {'missing_cost_basis': 1}


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('separate_reward', [False, True])
@pytest.mark.parametrize('paired', [False, True])
def test_french_explicit_reserve_reward(
        database: DBHandler,
        separate_reward: bool,
        paired: bool,
) -> None:
    """Separately booked aToken interest must not be added again when it is redeemed."""
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
    )
    reward_time = Timestamp(FEBRUARY + 1)
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True),
    ]
    if separate_reward:
        events.append(make_evm_event(
            reward_time, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    run_cost_basis(database, events, {(AWETH, reward_time): 125})
    *_, sale, _ = run_cost_basis(database, [
        *reserve_events(MARCH, supply=False, amount='1.2', paired=paired),
        *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
    ], {(A_WETH, MARCH): 125, (AWETH, AUGUST): 200})
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == '240'
    assert sold['basis_removed'] == '125'
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert result['total_realized_pnl'] == '140'
    assert result['report_readiness']['ready'] is True


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('paired', [True, False])
@pytest.mark.parametrize('bought_tokens', ['0', '0.4', '1'])
def test_french_other_reserve(database: DBHandler, paired: bool, bought_tokens: str) -> None:
    """A missing wallet history must not consume a different wallet's Aave claim."""
    run_cost_basis(database, [
        *make_swap_events(
            JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1'), location_label=TEST_ADDR2,
        ),
        *reserve_events(FEBRUARY, supply=True, second_wallet=True),
    ])
    if bought_tokens != '0':
        run_cost_basis(database, make_swap_events(
            Timestamp(FEBRUARY + 1), spend=(A_EUR, '120'), receive=(AWETH, bought_tokens),
        ))
    burn, *_ = run_cost_basis(database, reserve_events(MARCH, supply=False, paired=paired))
    missing = not (bought_tokens == '1' and paired)
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['ready'] is (not missing)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT event_identifier FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall() == ([(burn,)] if missing else [])
    run_cost_basis(database, reserve_events(AUGUST, supply=False, second_wallet=True))
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(),
    )) == int(missing)


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('override', ['deposit', 'burn', 'withdrawal'])
@pytest.mark.parametrize('protocol', [CPT_AAVE_V2, CPT_WETH])
def test_french_reserve_override(
        database: DBHandler,
        override: str,
        protocol: str,
        tmp_path: Path,
) -> None:
    """Changing a non-taxable rule cannot add the returned principal a second time."""
    cash, token = (A_ETH, A_WETH) if protocol == CPT_WETH else (A_WETH, AWETH)
    prices = {(cash, FEBRUARY): 110, (token, FEBRUARY): 110, (cash, MARCH): 125}
    legs = [
        *reserve_events(FEBRUARY, supply=True, asset=cash, token_asset=token),
        *reserve_events(MARCH, supply=False, asset=cash, token_asset=token),
    ]
    for leg in legs:
        leg.counterparty = protocol
    _, _, deposit, mint, burn, withdrawal, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(cash, '1')),
        *legs,
        *make_swap_events(AUGUST, spend=(cash, '1'), receive=(A_EUR, '200')),
    ], prices)
    identifier, kind, subtype = {
        'deposit': (deposit, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        'burn': (burn, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
        'withdrawal': (
            withdrawal, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
        ),
    }[override]
    add_accounting_rule(
        database, kind, subtype, protocol, taxable=False, count_cost_basis_pnl=False,
        event_ids=[identifier],
    )
    run_cost_basis(database, price_map=prices)
    rows = query_events_cost_basis(database, [mint, withdrawal, sale])['entries']
    sold = rows[str(sale)][0]
    assert sold['basis_removed'] == sold['realized_pnl'] == '100'
    received = rows[str(mint if override == 'deposit' else withdrawal)]
    assert len(received) == 1
    if protocol == CPT_WETH or override == 'burn':
        assert received[0]['basis_source'] == 'transfer_in'
    else:
        assert received[0]['basis_source'] == 'price_oracle'
        assert received[0]['portfolio_cost_added'] == '0'
    export = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files=(PnlExportFile.ACQUISITIONS_AND_TRANSFERS,),
        directory_path=tmp_path,
    )
    with export.paths[0].open(encoding='utf-8') as file:
        leg_id = mint if override == 'deposit' else withdrawal
        row, = (r for r in csv.DictReader(file) if r['event_id'] == str(leg_id))
    if protocol == CPT_WETH or override == 'burn':
        assert row['total_basis_eur'] == row['basis_per_unit_eur'] == '100'
    else:
        assert row['total_basis_eur'] == '0'
        assert row['basis_per_unit_eur'] == ('110' if override == 'deposit' else '125')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('paired_supply', [True, False])
@pytest.mark.parametrize('paired_return', [True, False])
@pytest.mark.parametrize('credit', ['reward', 'buy', 'buy_first'])
def test_french_token_credit(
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
    credited = Timestamp(FEBRUARY - 1 if credit == 'buy_first' else FEBRUARY + 1)
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
    ]
    if credit == 'reward':
        events.append(make_evm_event(
            credited, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    else:
        events.extend(make_swap_events(credited, spend=(A_EUR, '25'), receive=(AWETH, '0.2')))

    prices = {(AWETH, credited): 125, (A_WETH, MARCH): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        *_, returned, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount='1.2', paired=paired_return),
            *make_swap_events(AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '240')),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[returned],
    ), None)
    assert income['total_realized_pnl'] == '0'
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == '240'
    assert sold['basis_removed'] == '125'
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert result['total_realized_pnl'] == ('140' if credit == 'reward' else '115')
    assert result['report_readiness']['ready'] is True


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('second_supply', [True, False])
@pytest.mark.parametrize('amount', ['0.4', '1', '1.2'])
@pytest.mark.parametrize('paired_supply', [True, False])
def test_french_token_transfer(
        database: DBHandler,
        interval: int,
        paired_supply: bool,
        second_supply: bool,
        amount: str,
) -> None:
    """Transferring aTokens to an owned address also transfers its redeemable balance."""
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
    ]
    if second_supply:
        events.extend([
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
        ])
    events.append(make_evm_event(
        Timestamp(FEBRUARY + 3), HistoryEventType.TRANSFER, amount, asset=AWETH,
        address=TEST_ADDR2,
    ))
    quantity = FVal(amount) + int(second_supply)
    prices = {(A_WETH, MARCH): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        *_, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount=str(quantity), second_wallet=True),
            *make_swap_events(
                AUGUST, spend=(A_WETH, str(quantity)), receive=(A_EUR, str(quantity * 200)),
                location_label=TEST_ADDR2,
            ),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    accrued = amount == '1.2'
    assert income['total_realized_pnl'] == ('25' if accrued else '0')
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    expected_value = 400 if second_supply else 200
    assert FVal(sold['portfolio_value']) == expected_value + (40 if accrued else 0)
    assert FVal(sold['basis_removed']) == quantity * 100 + (5 if accrued else 0)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('other_wallet', [False, True])
@pytest.mark.parametrize('liquidated', [False, True])
@pytest.mark.parametrize('paired_supply', [True, False])
def test_french_token_debit(
        database: DBHandler,
        interval: int,
        paired_supply: bool,
        other_wallet: bool,
        liquidated: bool,
) -> None:
    """A sale or liquidation of the receipt reduces the principal before interest is inferred."""
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(FEBRUARY, supply=True, paired=paired_supply),
    ]
    if other_wallet:
        events.extend([
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(FEBRUARY + 2), supply=True, second_wallet=True),
        ])
    disposed = Timestamp(FEBRUARY + 3)
    if liquidated:
        events.append(make_evm_event(
            disposed, HistoryEventType.LOSS, '0.5', HistoryEventSubType.LIQUIDATE,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    else:
        events.extend(make_swap_events(disposed, spend=(AWETH, '0.5'), receive=(A_EUR, '50')))
    prices = {(AWETH, disposed): 100, (A_WETH, MARCH): 125, (AWETH, AUGUST): 200}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        _, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, amount='0.7'),
            *make_swap_events(AUGUST, spend=(A_WETH, '0.7'), receive=(A_EUR, '140')),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == '25'
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == ('340' if other_wallet else '140')
    if other_wallet:
        *_, last, _ = run_cost_basis(database, [
            *reserve_events(Timestamp(AUGUST + 1), supply=False, second_wallet=True),
            *make_swap_events(
                NEXT_YEAR, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ], prices)
        assert query_events_cost_basis(database, [last])['entries'][str(last)][0][
            'portfolio_value'
        ] == '200'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize(('protocol', 'token', 'cash', 'shares'), [
    (CPT_WETH, A_WETH, A_ETH, '1'),
    (CPT_AAVE_V2, AWETH, A_WETH, '1'),
    (CPT_AAVE_V3, Asset('eip155:1/erc20:0x018008bfb33d285247A21d44E50697654f754e63'), A_DAI, '1'),
    (CPT_COMPOUND, A_CDAI, A_DAI, '50'),
])
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('adjacent', [False, True])
@pytest.mark.parametrize('override', [False, True])
def test_french_equal_redemptions(
        database: DBHandler,
        protocol: str,
        token: Asset,
        cash: Asset,
        shares: str,
        interval: int,
        adjacent: bool,
        override: bool,
) -> None:
    """Two equal, adjacent burn/receipt pairs can be settled without guessing an allocation."""
    deposit, tx = make_evm_tx_hash(), make_evm_tx_hash()
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(cash, '1')),
            make_evm_event(
                FEBRUARY, HistoryEventType.DEPOSIT, '1', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=cash, counterparty=protocol, tx_ref=deposit,
            ),
            make_evm_event(
                FEBRUARY, HistoryEventType.RECEIVE, shares, HistoryEventSubType.RECEIVE_WRAPPED,
                asset=token, counterparty=protocol, tx_ref=deposit, sequence_index=1,
            ),
        ])
        legs = []
        for i in range(2):
            legs.extend([
                make_evm_event(
                    MARCH, HistoryEventType.SPEND, str(FVal(shares) / 2),
                    HistoryEventSubType.RETURN_WRAPPED,
                    asset=token, counterparty=protocol, tx_ref=tx,
                    sequence_index=i * 2 if adjacent else i,
                ),
                make_evm_event(
                    MARCH, HistoryEventType.WITHDRAWAL, '0.5',
                    HistoryEventSubType.REDEEM_WRAPPED, asset=cash, counterparty=protocol,
                    tx_ref=tx, sequence_index=i * 2 + 1 if adjacent else i + 2,
                ),
            ])
        prices = {(cash, MARCH): 125, (token, AUGUST): 200}
        first, *_, sale, _ = run_cost_basis(database, [
            *legs, *make_swap_events(AUGUST, spend=(cash, '1'), receive=(A_EUR, '200')),
        ], prices)
        if override:
            add_accounting_rule(
                database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
                taxable=False, count_cost_basis_pnl=False, event_ids=[first],
            )
            run_cost_basis(database, price_map=prices)
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    if not adjacent:
        assert status['open_issues_by_kind']['incomplete_swap'] == 1
        return
    assert status['ready'] is True
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['basis_removed'] == '100'
    assert sold['realized_pnl'] == '100'


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
def test_french_token_resale(database: DBHandler, interval: int) -> None:
    """A completed sale releases its claim even if another wallet later buys the same token."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
            *make_swap_events(Timestamp(FEBRUARY + 1), spend=(AWETH, '1'), receive=(A_EUR, '125')),
            *make_swap_events(
                Timestamp(FEBRUARY + 2), spend=(A_EUR, '125'), receive=(AWETH, '1'),
                location_label=TEST_ADDR2,
            ),
        ])
        _, _, sale, _ = run_cost_basis(database, [
            *reserve_events(MARCH, supply=False, second_wallet=True),
            *make_swap_events(
                AUGUST, spend=(A_WETH, '1'), receive=(A_EUR, '200'), location_label=TEST_ADDR2,
            ),
        ], {(AWETH, AUGUST): 200})
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == '200'
    assert sold['basis_removed'] == '125'
    assert sold['realized_pnl'] == '75'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('override', [
    None, 'burn', 'first', 'second', 'protocol', 'first_plain', 'second_plain', 'protocol_plain',
])
@pytest.mark.parametrize('priced', [True, False])
@pytest.mark.parametrize('interval', [1, 10000])
def test_french_curve_payouts(
        database: DBHandler,
        priced: bool,
        interval: int,
        override: str | None,
) -> None:
    """The published Curve burn has no treatment. Neither payout is a new contribution."""
    tx = make_evm_tx_hash()
    prices = {
        (A_USDC, AUGUST): '1.5',
        (A_DAI, MARCH): '1' if priced else None,
        (A_USDC, MARCH): '1' if priced else None,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        _, _, burn, first, second = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A3CRV, '100')),
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '100', HistoryEventSubType.RETURN_WRAPPED,
                asset=A3CRV, tx_ref=tx, counterparty=CPT_CURVE,
            ),
            *(make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, '100', HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, tx_ref=tx, sequence_index=i, counterparty=CPT_CURVE,
            ) for i, asset in enumerate((A_DAI, A_USDC), start=1)),
        ], prices)
        if override is not None:
            outgoing = override == 'burn'
            add_accounting_rule(
                database, HistoryEventType.SPEND if outgoing else HistoryEventType.WITHDRAWAL,
                HistoryEventSubType.RETURN_WRAPPED if outgoing else
                HistoryEventSubType.REDEEM_WRAPPED,
                CPT_CURVE, taxable=False, count_cost_basis_pnl=False,
                accounting_treatment=(
                    None if outgoing or override.endswith('_plain') else
                    TxAccountingTreatment.BASIS_TRANSFER
                ),
                event_ids=None if override.startswith('protocol') else [
                    {'first': first, 'second': second, 'burn': burn}[
                        override.removesuffix('_plain')
                    ],
                ],
            )
            run_cost_basis(database, price_map=prices)
        sale, _, last, _ = run_cost_basis(database, [
            *make_swap_events(AUGUST, spend=(A_DAI, '100'), receive=(A_EUR, '150')),
            *make_swap_events(NEXT_YEAR, spend=(A_USDC, '100'), receive=(A_EUR, '150')),
        ], prices)
        ids = [first, second, sale, last]
        rows = query_events_cost_basis(database, ids)['entries']
        with database.user_write() as cursor:
            mark_stale_from_ts(cursor, 0)
        run_cost_basis(database, price_map=prices)
        assert query_events_cost_basis(database, ids)['entries'] == rows
    assert rows[str(last)][0]['realized_pnl'] == '50'
    sold = rows[str(sale)][0]
    assert sold['portfolio_value'] == '300'
    assert sold['basis_removed'] == sold['basis_remaining'] == '100'
    assert sold['realized_pnl'] == '50'
    for receipt in (first, second):
        assert rows[str(receipt)][0]['basis_source'] == 'transfer_in'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('join', [True, False])
@pytest.mark.parametrize('pool', [True, False])
def test_french_token_exchange(
        database: DBHandler,
        interval: int,
        join: bool,
        pool: bool,
) -> None:
    """A carried exchange for or from aDAI changes the wallet's Aave claim exactly once."""
    supplied = '200' if join else '100'
    returned = '110' if join else '200'
    paid = '220' if join else '300'
    events = make_swap_events(JANUARY, spend=(A_EUR, supplied), receive=(A_DAI, supplied))
    events.extend(reserve_events(
        FEBRUARY, supply=True, amount=supplied, asset=A_DAI, token_asset=ADAI,
    ))
    if not join:
        events.extend(make_swap_events(
            Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A3CRV, '100'),
        ))
    source, destination = (ADAI, A3CRV) if join else (A3CRV, ADAI)
    if pool:
        tx = make_evm_tx_hash()
        events.extend([
            make_evm_event(
                MARCH, HistoryEventType.DEPOSIT if join else HistoryEventType.SPEND, '100',
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED if join else
                HistoryEventSubType.RETURN_WRAPPED,
                asset=source, tx_ref=tx, counterparty=CPT_CURVE,
            ),
            make_evm_event(
                MARCH, HistoryEventType.RECEIVE if join else HistoryEventType.WITHDRAWAL, '100',
                HistoryEventSubType.RECEIVE_WRAPPED if join else
                HistoryEventSubType.REDEEM_WRAPPED,
                asset=destination, tx_ref=tx, sequence_index=1, counterparty=CPT_CURVE,
            ),
        ])
    else:
        events.extend(make_swap_events(MARCH, spend=(source, '100'), receive=(destination, '100')))

    prices = {(A_DAI, AUGUST): 1, (ADAI, NEXT_YEAR): 2, (A3CRV, NEXT_YEAR): 2}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, events, prices)
        _, receipt, sale, _ = run_cost_basis(database, [
            *reserve_events(
                AUGUST, supply=False, amount=returned, asset=A_DAI, token_asset=ADAI,
            ),
            *make_swap_events(NEXT_YEAR, spend=(A_DAI, returned), receive=(A_EUR, paid)),
        ], prices)
    income = query_realized_pnl(database, HistoryEventFilterQuery.make(
        identifiers=[receipt],
    ), None)
    assert income['total_realized_pnl'] == ('10' if join else '0')
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['portfolio_value'] == ('420' if join else '300')
    assert sold['basis_removed'] == ('110' if join else '200')
    assert sold['basis_remaining'] == ('100' if join else '0')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize(('protocol', 'shares'), [
    (CPT_AAVE_V2, '1'), (CPT_AAVE_V3, '1'), (CPT_SPARK, '1'),
    (CPT_COMPOUND, '50'), (CPT_COMPOUND_V3, '1'), (CPT_MORPHO, '0.95'),
])
@pytest.mark.parametrize('override', ['none', 'defaults', 'deposit', 'withdrawal', 'cash_only'])
@pytest.mark.parametrize('quoted', [True, False])
def test_french_lending_principal(
        database: DBHandler,
        protocol: str,
        shares: str,
        override: str,
        quoted: bool,
) -> None:
    """A non-taxable rule without a treatment cannot make receipt tokens new capital."""
    cash = A_USDC if protocol == CPT_COMPOUND_V3 else A_DAI
    if protocol in (CPT_MORPHO, CPT_SPARK):
        token: Asset = get_or_create_evm_token(
            userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
            symbol='vDAI', name='Test DAI vault', decimals=18, protocol=protocol,
            underlying_tokens=[UnderlyingToken(
                address=cash.resolve_to_evm_token().evm_address,
                token_kind=TokenKind.ERC20, weight=ONE,
            )],
        )
    else:
        token = {
            CPT_AAVE_V2: ADAI,
            CPT_AAVE_V3: Asset('eip155:1/erc20:0x018008bfb33d285247A21d44E50697654f754e63'),
            CPT_COMPOUND: A_CDAI,
            CPT_COMPOUND_V3: Asset('eip155:1/erc20:0xc3d688B66703497DAA19211EEdff47f25384cdc3'),
        }[protocol]
    deposit, mint = reserve_events(FEBRUARY, supply=True, asset=cash, token_asset=token)
    burn, payout = reserve_events(MARCH, supply=False, asset=cash, token_asset=token)
    if protocol == CPT_MORPHO:
        deposit.extra_data = payout.extra_data = {
            'vault': token.resolve_to_evm_token().evm_address,
        }
    mint.amount = burn.amount = FVal(shares)
    for leg in (deposit, mint, burn, payout):
        leg.counterparty = protocol
    if override != 'none':
        for leg in (deposit, payout):
            add_accounting_rule(
                database, leg.event_type, leg.event_subtype, taxable=False,
                count_cost_basis_pnl=False,
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
            )
    if override not in ('none', 'cash_only'):
        for leg in (burn, mint):
            add_accounting_rule(
                database, leg.event_type, leg.event_subtype,
                taxable=False, count_cost_basis_pnl=False,
            )
    if override in ('deposit', 'withdrawal'):
        leg = deposit if override == 'deposit' else payout
        add_accounting_rule(
            database, leg.event_type, leg.event_subtype, protocol,
            taxable=False, count_cost_basis_pnl=False,
        )
    prices: dict[tuple[Asset, Timestamp], int | FVal] = {
        (token, FEBRUARY): FVal(125) / mint.amount, (cash, FEBRUARY): 125,
        (token, MARCH): FVal(150) / burn.amount, (cash, MARCH): 150,
    } if quoted else {}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(cash, '1')),
            deposit, mint,
        ], prices)
        _, _, sale, _ = run_cost_basis(database, [
            burn, payout,
            *make_swap_events(AUGUST, spend=(cash, '1'), receive=(A_EUR, '200')),
        ], prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['basis_removed'] == row['realized_pnl'] == '100'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('conflict', ['reserve', 'vault', 'wallet'])
def test_french_conflicting_supply(database: DBHandler, conflict: str) -> None:
    """Transaction proximity cannot replace evidence about the asset or recipient."""
    deposit, mint = reserve_events(
        FEBRUARY, supply=True, asset=A_USDC if conflict == 'reserve' else A_DAI,
        token_asset=Asset('eip155:1/erc20:0x018008bfb33d285247A21d44E50697654f754e63'),
    )
    deposit.counterparty = mint.counterparty = CPT_MORPHO if conflict == 'vault' else CPT_AAVE_V3
    if conflict == 'wallet':
        mint.location_label = TEST_ADDR2
    elif conflict == 'vault':
        deposit.extra_data = {'vault': make_evm_address()}
    add_accounting_rule(
        database, deposit.event_type, deposit.event_subtype, deposit.counterparty,
        taxable=False, count_cost_basis_pnl=False,
    )
    run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(deposit.asset, '1')),
        deposit, mint,
    ], {(mint.asset, FEBRUARY): 125})
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['open_issues_by_kind']['incomplete_swap'] == 1
