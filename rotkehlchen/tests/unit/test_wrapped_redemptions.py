from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.lockedgno.constants import CPT_LOCKEDGNO
from rotkehlchen.chain.ethereum.modules.yearn.constants import CPT_YEARN_V1, CPT_YEARN_V2
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.pendle.constants import CPT_PENDLE
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_EUR, A_USDC
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.unit.test_cost_basis_materialization import (
    BASE_TS,
    _add_rule,
    _checkpoint_timestamps,
    _event,
    _rows,
    _rows_by_id,
    _spend_row,
    _ts,
    _ts_ms,
)
from rotkehlchen.tests.utils.cost_basis_report import run_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import ChainID, CostBasisMethod, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent


def _default_rules(database: DBHandler, protocol: str) -> None:
    """Synthetic defaults. WETH and Aave V2 also publish protocol-specific burns."""
    for kind, subtype, treatment in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, True),
        (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, False),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, False),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, True),
    ):
        if treatment:
            counterparty = protocol if protocol in (
                CPT_LOCKEDGNO, CPT_YEARN_V1, CPT_YEARN_V2,
            ) else None
        else:
            counterparty = CPT_CURVE if protocol == CPT_CURVE else None
        _add_rule(
            database, kind, subtype,
            counterparty=counterparty,
            taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER if treatment else None,
        )
    _add_rule(database, HistoryEventType.SPEND)


def _round_trip(protocol: str) -> list[EvmEvent]:
    return [
        _event(1, '10', HistoryEventType.RECEIVE),
        _event(
            2, '10', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            counterparty=protocol, tx_ref=(join := make_evm_tx_hash()),
        ), _event(
            2, '20', HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
            counterparty=protocol, asset=A_DAI, tx_ref=join, sequence_index=1,
        ), _event(
            20, '20', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            counterparty=protocol, asset=A_DAI, tx_ref=(exit_tx := make_evm_tx_hash()),
            sequence_index=116 if protocol == CPT_LOCKEDGNO else 0,
        ), _event(
            20, '10', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=protocol, tx_ref=exit_tx,
            sequence_index=115 if protocol == CPT_LOCKEDGNO else 2,
        ), _event(21, '10', HistoryEventType.SPEND),
    ]


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.CANADA])
@pytest.mark.parametrize('case', [
    'quoted', 'unquoted', 'override', 'reward', 'second payout', 'YT', 'LP', 'SY', 'unverified',
])
def test_pendle_principal_return(database: DBHandler, case: str, method: CostBasisMethod) -> None:
    """Replay test_return_pt's Ethereum exit between a simulated acquisition and disposal."""
    _default_rules(database, CPT_PENDLE)  # Generic return (v2) and redemption (v10).
    symbol = {
        'YT': 'YT-pufETH-26SEP2024', 'LP': 'PENDLE-LPT', 'SY': 'SY-pufETH',
    }.get(case, 'PT-pufETH-26SEP2024')
    token = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.ETHEREUM,
        evm_address=string_to_evm_address('0xd4e75971eAF78a8d93D96df530f1FFf5f9F53288'),
        symbol=symbol, name=symbol, decimals=18,
        protocol=None if case == 'unverified' else CPT_PENDLE,
    )
    wallet = string_to_evm_address('0xFd83CCCecef02a334e6A86e7eA8D0aa0F61f1Faf')
    tx = deserialize_evm_tx_hash('0xcdd9f5254bf8d451a924f350e325eae55d4fadba52d277e47d1218ce08108c5b')  # noqa: E501
    at = 1722695627 - BASE_TS
    payout = '1.454109932546059185'
    events = [
        _event(at - 20, '1.5', HistoryEventType.RECEIVE, location_label=wallet, asset=token),
        _event(
            at, '0.001992209924447032', HistoryEventType.SPEND, HistoryEventSubType.FEE,
            location_label=wallet, tx_ref=tx, counterparty=CPT_GAS,
        ), _event(
            at, '0.015', HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
            location_label=wallet, asset=token, tx_ref=tx, sequence_index=215,
        ), _event(
            at, '1.5', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            location_label=wallet, asset=token, tx_ref=tx, sequence_index=216,
            counterparty=CPT_PENDLE,
        ), _event(
            at, payout, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            location_label=wallet, tx_ref=tx, sequence_index=217, counterparty=CPT_PENDLE,
        ),
    ]
    if case in ('reward', 'second payout'):
        events.append(_event(
            at, '1', HistoryEventType.RECEIVE,
            HistoryEventSubType.REWARD if case == 'reward' else HistoryEventSubType.NONE,
            location_label=wallet, asset=A_USDC, tx_ref=tx, sequence_index=218,
            counterparty=CPT_PENDLE,
        ))
    events.append(_event(at + 1, payout, HistoryEventType.SPEND, location_label=wallet))
    prices = {
        (token, _ts(at - 20)): 2000, (A_ETH, _ts(at + 1)): 3000,
        (A_ETH, _ts(at)): None if case == 'unquoted' else 2500,
    }
    ids = run_cost_basis(
        database, events, price_map=prices, main_currency=A_EUR, taxfree_after_period=10,
        auto_create_profit_events=False, method=method,
    )
    if case == 'override':
        _add_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            counterparty=CPT_PENDLE, taxable=False, count_cost_basis_pnl=True,
            event_ids=[ids[3]],
        )
        run_cost_basis(database, price_map=prices)

    rows = _rows_by_id(database, 'basis_source, basis_per_unit, taxfree_pnl')
    if case not in ('quoted', 'unquoted'):
        assert rows[ids[4]][:2] == ('price_oracle', '2500')
        return

    assert rows[ids[4]][0] == 'transfer_in'
    assert _spend_row(database, str(ids[3]))[1:] == (0, 3000, 0)
    lots, pnl, removed, remaining = _spend_row(database, str(ids[-1]))
    assert remaining == 0
    assert removed.is_close(3000)
    gain = FVal(payout) * 3000 - 3000
    if method == CostBasisMethod.CANADA:
        assert pnl.is_close(gain)
        assert FVal(rows[ids[-1]][2]) == 0
    else:
        assert lots == [(str(ids[0]), FVal(payout))]
        assert pnl == 0
        assert FVal(rows[ids[-1]][2]).is_close(gain)


@pytest.mark.parametrize('protocol', [
    'example-vault', CPT_CURVE, CPT_YEARN_V1, CPT_YEARN_V2, CPT_LOCKEDGNO,
])
@pytest.mark.parametrize('quote', [3, None])
@pytest.mark.parametrize('wallet_based', [True, False])
def test_principal_return(
        database: DBHandler,
        protocol: str,
        quote: int | None,
        wallet_based: bool,
) -> None:
    """The sale keeps both the original cost and the original holding period."""
    _default_rules(database, protocol)
    prices = {(A_ETH, _ts(1)): 2, (A_ETH, _ts(20)): quote, (A_ETH, _ts(21)): 4}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        ids = run_cost_basis(
            database, _round_trip(protocol), price_map=prices, main_currency=A_EUR,
            auto_create_profit_events=False, taxfree_after_period=10,
            wallet_based_cost_tracking=wallet_based,
        )
        rows = _rows_by_id(database, 'lot_created_id, basis_source, realized_pnl, taxfree_pnl')
        assert _spend_row(database, str(ids[5])) == ([(str(ids[0]), FVal(10))], 0, 20, 0)
        assert rows[ids[2]][:2] == (str(ids[0]), 'transfer_in')
        assert rows[ids[4]][:2] == (str(ids[0]), 'transfer_in')
        assert _spend_row(database, str(ids[3]))[2:] == (20, 0)
        assert rows[ids[5]][3] == '20'
        assert _ts_ms(2) in _checkpoint_timestamps(database)
        expected = _rows(database)
        for earliest in (_ts_ms(20), 0):
            with database.user_write() as cursor:
                cursor.execute(
                    'DELETE FROM cost_basis_checkpoints WHERE timestamp>?', (_ts_ms(2),),
                )
                mark_stale_from_ts(cursor, from_ts=earliest, include_balances=False)
            run_cost_basis(database, price_map=prices)
            assert _rows(database) == expected
        run_cost_basis(database, price_map=prices)
        assert _rows(database) == expected


@pytest.mark.parametrize('protocol', ['example-vault', CPT_CURVE])
@pytest.mark.parametrize('subtype', [HistoryEventSubType.NONE, HistoryEventSubType.REWARD])
def test_partial_redemptions(
        database: DBHandler,
        protocol: str,
        subtype: HistoryEventSubType,
) -> None:
    """Neither an unrelated credit nor a reward between the two legs receives principal."""
    _default_rules(database, protocol)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = _round_trip(protocol)
    events[3].amount, events[4].amount = FVal(10), FVal(5)
    events[4:4] = [_event(
        20, '1', HistoryEventType.RECEIVE, subtype, tx_ref=events[3].tx_ref, sequence_index=1,
        asset=A_USDC, counterparty='another-service',
    )]
    events[6:6] = [
        _event(
            21, '10', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            counterparty=protocol, asset=A_DAI, tx_ref=(exit_tx := make_evm_tx_hash()),
        ), _event(
            21, '5', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=protocol, tx_ref=exit_tx, sequence_index=1,
        ),
    ]
    events[-1].timestamp = _ts_ms(22)
    ids = run_cost_basis(
        database, events, main_currency=A_EUR, auto_create_profit_events=False,
        taxfree_after_period=-1, price_map={
            (A_ETH, _ts(1)): 2, (A_USDC, _ts(20)): 1, (A_ETH, _ts(20)): 3,
            (A_ETH, _ts(21)): 3, (A_ETH, _ts(22)): 4,
        },
    )
    rows = _rows_by_id(database, 'basis_source, basis_per_unit, realized_pnl')
    assert rows[ids[4]][:2] == ('price_oracle', '1')
    if subtype == HistoryEventSubType.REWARD:
        assert rows[ids[4]][2] == '1'
    assert _spend_row(database, str(ids[3]))[2:] == (10, 10)
    assert _spend_row(database, str(ids[6]))[2:] == (10, 0)
    assert rows[ids[5]][:2] == rows[ids[7]][:2] == ('transfer_in', '2')
    assert _spend_row(database, str(ids[-1]))[1:] == (20, 20, 0)


@pytest.mark.parametrize('protocol', ['example-vault', CPT_CURVE, CPT_YEARN_V2, CPT_LOCKEDGNO])
@pytest.mark.parametrize('change', [
    'outgoing override', 'incoming override', 'linked flag', 'changed flag', 'taxable swap',
])
def test_redemption_rule_precedence(database: DBHandler, protocol: str, change: str) -> None:
    _default_rules(database, protocol)
    prices = {
        (A_ETH, _ts(1)): '2', (A_ETH, _ts(20)): '3', (A_DAI, _ts(20)): '1.5',
        (A_ETH, _ts(21)): '4',
    }
    ids = run_cost_basis(
        database, _round_trip(protocol), price_map=prices, main_currency=A_EUR,
        auto_create_profit_events=False, include_crypto2crypto=change == 'taxable swap',
    )
    if change == 'incoming override':
        _add_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=protocol, taxable=False, count_cost_basis_pnl=False, event_ids=[ids[4]],
        )
    else:
        DBAccountingRules(database).add_accounting_rule(
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            counterparty=CPT_CURVE if protocol == CPT_CURVE else None,
            rule=BaseEventSettings(
                taxable=change == 'taxable swap',
                count_entire_amount_spend=False,
                count_cost_basis_pnl=change in (
                    'changed flag', 'outgoing override', 'taxable swap',
                ),
                accounting_treatment=(
                    TxAccountingTreatment.SWAP if change == 'taxable swap' else None
                ),
            ),
            event_ids=[ids[3]] if change == 'outgoing override' else None,
            links={'count_cost_basis_pnl': 'include_crypto2crypto'} if change == 'linked flag' else {},  # noqa: E501
            force_update=True,
        )
    run_cost_basis(database, price_map=prices)
    assert _spend_row(database, str(ids[-1]))[1:] == (10, 30, 0)
    if change == 'taxable swap':
        assert _spend_row(database, str(ids[3]))[1] == 10


@pytest.mark.parametrize('protocol', ['example-vault', CPT_CURVE])
@pytest.mark.parametrize('change', [
    'account', 'protocol', 'transaction', 'plain receive', 'two outputs', 'ignored', 'time',
    'pendle', 'unknown protocol', 'duplicate burn',
])
def test_unmatched_redemption(database: DBHandler, protocol: str, change: str) -> None:
    _default_rules(database, protocol)
    events = _round_trip(protocol)
    receipt = events[4]
    if change == 'account':
        receipt.location_label = TEST_ADDR2
    elif change == 'protocol':
        receipt.counterparty = 'another-service'
    elif change == 'transaction':
        events[4] = _event(
            20, '10', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=protocol,
        )
    elif change == 'plain receive':
        receipt.event_type = HistoryEventType.RECEIVE
        receipt.event_subtype = HistoryEventSubType.NONE
    elif change == 'two outputs':
        events.insert(4, _event(
            20, '1', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_USDC, counterparty=protocol, tx_ref=receipt.tx_ref, sequence_index=1,
        ))
    elif change == 'time':
        receipt.timestamp = _ts_ms(21)
    elif change == 'pendle':
        events[3].counterparty = receipt.counterparty = CPT_PENDLE
    elif change == 'unknown protocol':
        events[3].counterparty = receipt.counterparty = None
    elif change == 'duplicate burn':
        events.insert(4, _event(
            20, '1', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            asset=A_USDC, counterparty=protocol, tx_ref=receipt.tx_ref, sequence_index=1,
        ))
    else:
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, A_DAI)

    ids = run_cost_basis(
        database, events, main_currency=A_EUR, auto_create_profit_events=False,
        price_map={(A_ETH, _ts(at)): 3 for at in (1, 20, 21)},
    )
    rows = _rows_by_id(database, 'basis_source, basis_per_unit')
    if change == 'ignored':
        assert ids[3] not in rows and ids[4] not in rows
    elif change == 'two outputs' and protocol == CPT_CURVE:
        # A complete Curve exit transfers basis, but needs both prices for the allocation.
        assert ids[4] not in rows and ids[5] not in rows
    else:
        assert rows[ids[-2]] == ('price_oracle', '3')


@pytest.mark.parametrize('capitalized', [True, False])
def test_curve_return_adjustment(database: DBHandler, capitalized: bool) -> None:
    """A profit adjustment must not recognize the same appreciation a second time."""
    _default_rules(database, CPT_CURVE)
    _add_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    events = _round_trip(CPT_CURVE)
    events.insert(4, _event(
        20, '1', HistoryEventType.SPEND, HistoryEventSubType.FEE, asset=A_USDC,
        counterparty=CPT_CURVE, tx_ref=events[3].tx_ref, sequence_index=1,
    ))
    prices = {
        (A_ETH, _ts(1)): 2, (A_ETH, _ts(20)): 3, (A_ETH, _ts(21)): 4,
        (A_USDC, _ts(0)): 1, (A_USDC, _ts(20)): 1,
    }
    _, *ids = run_cost_basis(
        database, [_event(0, '1', HistoryEventType.RECEIVE, asset=A_USDC), *events],
        main_currency=A_EUR, taxfree_after_period=-1, price_map=prices,
        include_fees_in_cost_basis=capitalized,
    )
    adjustment = _event(
        20, '10', HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, asset=A_USDC,
        counterparty=CPT_CURVE, tx_ref=events[3].tx_ref, sequence_index=3,
    )
    adjustment.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': ids[3]}}
    profit, = run_cost_basis(database, [adjustment], price_map=prices)
    assert profit not in _rows_by_id(database, 'realized_pnl')
    assert _spend_row(database, str(ids[-1]))[1:] == (
        20 - int(capitalized), 20 + int(capitalized), 0,
    )


@pytest.mark.parametrize('other_protocol', ['second-vault', 'example-vault', None, CPT_PENDLE])
@pytest.mark.parametrize('interleaved', [False, True])
def test_distinct_redemptions_in_transaction(
        database: DBHandler,
        other_protocol: str | None,
        interleaved: bool,
) -> None:
    """Use the protocol to match two returns even if both burns precede both receipts."""
    _default_rules(database, 'example-vault')
    events = _round_trip('example-vault')
    events.insert(1, _event(1, '5', HistoryEventType.RECEIVE, asset=A_USDC))
    events[6:6] = [
        _event(
            20, '5', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
            counterparty=other_protocol, asset=A_USDC, tx_ref=events[4].tx_ref,
            sequence_index=1 if interleaved else 3,
        ), _event(
            20, '5', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
            counterparty=other_protocol, asset=A_DAI, tx_ref=events[4].tx_ref, sequence_index=4,
        ),
    ]
    ids = run_cost_basis(
        database, events, main_currency=A_EUR, auto_create_profit_events=False,
        taxfree_after_period=-1, price_map={
            (A_ETH, _ts(1)): 2, (A_ETH, _ts(20)): 3, (A_ETH, _ts(21)): 4,
            (A_USDC, _ts(1)): 1, (A_DAI, _ts(20)): 2,
        },
    )
    rows = _rows_by_id(database, 'basis_source, basis_per_unit, lot_created_id')
    if other_protocol == 'example-vault':
        assert rows[ids[5]][:2] == ('price_oracle', '3')
        assert _spend_row(database, str(ids[-1]))[1:] == (10, 30, 0)
    else:
        assert rows[ids[5]] == ('transfer_in', '2', str(ids[0]))
        assert _spend_row(database, str(ids[-1]))[1:] == (20, 20, 0)
    if other_protocol == 'second-vault':
        assert rows[ids[7]] == ('transfer_in', '1', str(ids[1]))
    else:
        assert rows[ids[7]][:2] == ('price_oracle', '2')
