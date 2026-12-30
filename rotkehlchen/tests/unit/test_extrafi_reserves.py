import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI, EXTRAFI_POOL_CONTRACT
from rotkehlchen.constants.assets import A_ETH, A_WETH_BASE, A_WETH_OPT
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE, LOCATION_OPTIMISM
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    assert_preloaded_parity,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import CostBasisMethod, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress


def _at(offset: int) -> Timestamp:
    return Timestamp(1_750_000_000 + offset)


def _lend(
        at: int,
        asset: Asset,
        amount: str,
        reserve: int,
        *,
        withdraw: bool = False,
        location: LocationIdentifier = LOCATION_OPTIMISM,
        wallet: ChecksumEvmAddress = TEST_ADDR1,
) -> EvmEvent:
    event = make_evm_event(
        timestamp=_at(at),
        event_type=HistoryEventType.WITHDRAWAL if withdraw else HistoryEventType.DEPOSIT,
        event_subtype=(
            HistoryEventSubType.WITHDRAW_FROM_PROTOCOL if withdraw else
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL
        ),
        amount=amount,
        asset=asset,
        location=location,
        location_label=wallet,
        counterparty=CPT_EXTRAFI,
        address=EXTRAFI_POOL_CONTRACT if asset == A_ETH else make_evm_address(),
    )
    event.extra_data = {'reserve_index': reserve}
    if not withdraw:
        event.extra_data['reserve_owner'] = wallet
    return event


def _apply(database: DBHandler, events: list[EvmEvent], *, incremental: bool = False) -> None:
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=events)
    assert process_historical_balances(
        database=database,
        msg_aggregator=database.msg_aggregator,
        from_ts=events[0].timestamp if incremental else None,
    )


def _withdrawals(database: DBHandler) -> list[tuple[int, str, str, FVal]]:
    with database.conn.read_ctx() as cursor:
        return [
            (timestamp // 1000 - _at(0), asset, subtype, FVal(amount))
            for timestamp, asset, subtype, amount in cursor.execute(
                'SELECT h.timestamp, h.asset, h.subtype, h.amount FROM history_events h '
                'JOIN chain_events_info c ON h.identifier=c.identifier '
                'WHERE c.counterparty=? AND h.type IN (?, ?) '
                'ORDER BY h.timestamp, h.sequence_index',
                (CPT_EXTRAFI, 'withdrawal', 'receive'),
            )
        ]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize(('location', 'deposited', 'withdrawn'), [
    (LOCATION_OPTIMISM, A_ETH, A_WETH_OPT),
    (LOCATION_OPTIMISM, A_WETH_OPT, A_ETH),
    (LOCATION_BASE, A_ETH, A_WETH_BASE),
    (LOCATION_BASE, A_WETH_BASE, A_ETH),
    (LOCATION_OPTIMISM, A_WETH_OPT, A_WETH_OPT),
    (LOCATION_BASE, A_ETH, A_ETH),
])
@pytest.mark.parametrize('incremental', [False, True])
def test_extrafi_native_profit(
        database: DBHandler,
        location: LocationIdentifier,
        deposited: Asset,
        withdrawn: Asset,
        incremental: bool,
) -> None:
    """The reserve owes principal in either denomination, including after a partial return."""
    deposits = [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '8', asset=deposited, location=location),
        _lend(2, deposited, '8', 9, location=location),
        _lend(3, withdrawn, '3', 9, location=location, withdraw=True),
    ]
    last = _lend(4, withdrawn, '5.25', 9, location=location, withdraw=True)
    if incremental:
        _apply(database, deposits)
        _apply(database, [last], incremental=True)
    else:
        _apply(database, [*deposits, last])

    assert _withdrawals(database) == (expected := [
        (3, withdrawn.identifier, 'withdraw from protocol', FVal(3)),
        (4, withdrawn.identifier, 'reward', FVal('0.25')),
        (4, withdrawn.identifier, 'withdraw from protocol', FVal(5)),
    ])
    assert process_historical_balances(database, database.msg_aggregator)
    assert _withdrawals(database) == expected
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT DISTINCT location_label, protocol, asset FROM event_metrics '
            'WHERE protocol IS NOT NULL',
        ).fetchall() == [(
            TEST_ADDR1, CPT_EXTRAFI,
            A_WETH_OPT.identifier if location == LOCATION_OPTIMISM else A_WETH_BASE.identifier,
        )]


@pytest.mark.parametrize(('db_settings', 'first_payout'), [
    ({'auto_create_profit_events': True}, '1.000000000000000001'),
    ({
        'auto_create_profit_events': True, 'negative_balance_dust_threshold': FVal('1e-8'),
    }, '1.00000001'),
])
@pytest.mark.parametrize('incremental', [False, True])
def test_extrafi_principal_after_dust(
        database: DBHandler,
        first_payout: str,
        incremental: bool,
) -> None:
    """A shortfall within the dust threshold must not hide a later reward in that reserve."""
    opening = [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '5', location=LOCATION_OPTIMISM),
        _lend(2, A_ETH, '1', 9),
        _lend(3, A_ETH, first_payout, 9, withdraw=True),
        _lend(4, A_ETH, '4', 9),
    ]
    payout = _lend(5, A_WETH_OPT, '4.25', 9, withdraw=True)
    if incremental:
        _apply(database, opening)
        _apply(database, [payout], incremental=True)
    else:
        _apply(database, [*opening, payout])

    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_EXTRAFI,
    )
    run_cost_basis(database, price_map={(A_ETH, _at(1)): 1000, (A_WETH_OPT, _at(5)): 2000})
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make(from_ts=_at(5)))
    assert summary['totals']['taxable_pnl'] == '500'
    assert _withdrawals(database) == [
        (3, A_ETH.identifier, 'withdraw from protocol', FVal(first_payout)),
        (5, A_WETH_OPT.identifier, 'reward', FVal('0.25')),
        (5, A_WETH_OPT.identifier, 'withdraw from protocol', FVal(4)),
    ]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('incremental', [False, True])
def test_extrafi_separate_principal(database: DBHandler, incremental: bool) -> None:
    """Two reserves in the same wallet cannot supply each other's principal."""
    deposits = [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '12', location=LOCATION_OPTIMISM),
        _lend(2, A_ETH, '8', 9),
        _lend(3, A_ETH, '4', 10),
    ]
    withdrawals = [
        _lend(4, A_WETH_OPT, '4.5', 10, withdraw=True),
        _lend(5, A_ETH, '8.25', 9, withdraw=True),
    ]
    if incremental:
        _apply(database, deposits)
        _apply(database, withdrawals, incremental=True)
    else:
        _apply(database, [*deposits, *withdrawals])

    assert _withdrawals(database) == [
        (4, A_WETH_OPT.identifier, 'reward', FVal('0.5')),
        (4, A_WETH_OPT.identifier, 'withdraw from protocol', FVal(4)),
        (5, A_ETH.identifier, 'reward', FVal('0.25')),
        (5, A_ETH.identifier, 'withdraw from protocol', FVal(8)),
    ]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('case', [
    'old_deposit', 'old_withdrawal', 'malformed', 'beneficiary', 'wallet', 'reserve', 'farm',
])
def test_extrafi_missing_principal(database: DBHandler, case: str) -> None:
    """Without a matching principal, leave the original withdrawal for review."""
    deposit = _lend(2, A_ETH, '8', 9)
    withdrawal = _lend(3, A_WETH_OPT, '8.25', 9, withdraw=True)
    if case == 'old_deposit':
        deposit.extra_data = {'reserve_index': 9}
    elif case == 'old_withdrawal':
        withdrawal.extra_data = None
    elif case == 'malformed':
        withdrawal.extra_data = {'reserve_index': True}
    elif case == 'beneficiary':
        deposit.extra_data = {'reserve_index': 9, 'reserve_owner': TEST_ADDR2}
    elif case == 'wallet':
        withdrawal.location_label = TEST_ADDR2
    elif case == 'reserve':
        withdrawal.extra_data = {'reserve_index': 10}
    elif case == 'farm':
        deposit.extra_data = {'vault_id': 9, 'vault_position': 1}

    _apply(database, [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '8', location=LOCATION_OPTIMISM),
        deposit, withdrawal,
    ])
    assert _withdrawals(database) == [
        (3, A_WETH_OPT.identifier, 'withdraw from protocol', FVal('8.25')),
    ]


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('incremental', [False, True])
def test_extrafi_reserve_lots(
        database: DBHandler,
        method: CostBasisMethod,
        incremental: bool,
) -> None:
    """Withdrawing the second reserve first must return its own acquisition and price."""
    deposits = [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '8', location=LOCATION_OPTIMISM),
        _lend(2, A_ETH, '8', 9),
        make_evm_event(_at(3), HistoryEventType.RECEIVE, '4', location=LOCATION_OPTIMISM),
        _lend(4, A_ETH, '4', 10),
    ]
    withdrawals = [
        _lend(5, A_WETH_OPT, '4', 10, withdraw=True),
        make_evm_event(
            _at(6), HistoryEventType.SPEND, '4', asset=A_WETH_OPT, location=LOCATION_OPTIMISM,
        ),
        _lend(7, A_ETH, '8', 9, withdraw=True),
    ]
    prices = {(A_ETH, _at(1)): 100, (A_ETH, _at(3)): 250, (A_WETH_OPT, _at(6)): 300}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        if incremental:
            ids = run_cost_basis(database, deposits, price_map=prices, method=method)
            ids.extend(run_cost_basis(database, withdrawals, price_map=prices))
        else:
            ids = run_cost_basis(
                database, [*deposits, *withdrawals], price_map=prices, method=method,
            )

    with database.conn.read_ctx() as cursor:
        for index, src, rate, remaining in ((4, 2, 250, 800), (6, 0, 100, 0)):
            # The public protocol bucket still holds the other reserve after the first exit.
            assert FVal(cursor.execute(
                "SELECT post_spend_basis_remaining FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='spend' AND protocol=?",
                (ids[index], CPT_EXTRAFI),
            ).fetchone()[0]) == FVal(remaining)
            assert cursor.execute(
                "SELECT lot_created_id, basis_per_unit FROM event_cost_basis "
                "WHERE event_identifier=? AND direction='receive' AND protocol IS NULL",
                (ids[index],),
            ).fetchone() == (str(ids[src]), str(rate))
        lots, basis = cursor.execute(
            "SELECT lots_consumed_json, basis_removed FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='spend'",
            (ids[5],),
        ).fetchone()
        assert FVal(basis) == FVal(1000)
        assert json.loads(lots)[0]['acquired_at'] == _at(3)
    assert Bucket.from_event(withdrawals[0])[0][0].asset == A_WETH_OPT.identifier


@pytest.mark.parametrize('incremental', [False, True])
@pytest.mark.parametrize('unpriced_reserve', [9, 10])
@pytest.mark.parametrize('include_withdrawal', [False, True])
@pytest.mark.parametrize('method', [
    CostBasisMethod.ACB, CostBasisMethod.CANADA, CostBasisMethod.UK,
])
def test_extrafi_acb_price_impact(
        database: DBHandler,
        incremental: bool,
        unpriced_reserve: int,
        include_withdrawal: bool,
        method: CostBasisMethod,
) -> None:
    """A missing quote in a separate reserve must not contaminate the sale's basis."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    deposits = [
        make_evm_event(_at(1), HistoryEventType.RECEIVE, '8', location=LOCATION_OPTIMISM),
        _lend(2, A_ETH, '8', 9),
        make_evm_event(_at(3), HistoryEventType.RECEIVE, '4', location=LOCATION_OPTIMISM),
        _lend(4, A_ETH, '4', 10),
    ]
    returns = [
        _lend(5, A_WETH_OPT, '3', 10, withdraw=True),
        make_evm_event(
            _at(6), HistoryEventType.SPEND, '3', asset=A_WETH_OPT, location=LOCATION_OPTIMISM,
        ),
    ]
    prices = {(A_ETH, _at(1 if unpriced_reserve == 10 else 3)): 100, (A_WETH_OPT, _at(6)): 250}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        if incremental:
            ids = run_cost_basis(database, deposits, price_map=prices, method=method)
            ids.extend(run_cost_basis(database, returns, price_map=prices))
        else:
            ids = run_cost_basis(
                database, [*deposits, *returns], price_map=prices, method=method,
            )

    filters = HistoryEventFilterQuery.make(from_ts=_at(5 if include_withdrawal else 6))
    summary = query_pnl_report_summary(database, filters)
    assert_preloaded_parity(database, filters, summary)
    dependencies = PnlPriceDependencies()
    issues = query_pnl_report_open_issue_ids(database, filters, price_dependencies=dependencies)
    if unpriced_reserve == 10:
        assert len(issues) == 1
        assert dependencies.impact(ids[2]) == {
            'direct': False, 'affected_event_ids': [ids[5]], 'affected_events_count': 1,
        }
    else:
        assert len(issues) == 0
        assert dependencies.impact(ids[0]) is None
    with database.conn.read_ctx() as cursor:
        consumed, = cursor.execute(
            "SELECT lots_consumed_json FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='spend'",
            (ids[4],),
        ).fetchone()
        assert 'acb_pool_depleted' not in json.loads(consumed)[0]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('incremental', [False, True])
@pytest.mark.parametrize('case', ['unfunded', 'untagged', 'farm', 'other wallet', 'other chain'])
def test_extrafi_incomplete_opening(
        database: DBHandler,
        incremental: bool,
        case: str,
) -> None:
    """An unexplained earlier debit cannot turn the next deposit into a smaller principal."""
    earlier = _lend(1, A_WETH_OPT, '2', 9, withdraw=True)
    if case == 'untagged':
        earlier.extra_data = None
    elif case == 'farm':
        earlier = _lend(1, A_ETH, '2', 9)
        earlier.extra_data = {'vault_id': 9, 'vault_position': 1}
    elif case == 'other wallet':
        earlier.location_label = TEST_ADDR2
    elif case == 'other chain':
        earlier = _lend(1, A_WETH_BASE, '2', 9, withdraw=True, location=LOCATION_BASE)
    deposits = [
        make_evm_event(_at(-1), HistoryEventType.RECEIVE, '4', location=LOCATION_OPTIMISM),
        _lend(0, A_ETH, '4', 10),
        earlier,
        make_evm_event(_at(2), HistoryEventType.RECEIVE, '8', location=LOCATION_OPTIMISM),
        _lend(3, A_ETH, '8', 9),
    ]
    withdrawal = _lend(4, A_WETH_OPT, '8.25', 9, withdraw=True)
    if incremental:
        _apply(database, deposits)
        _apply(database, [withdrawal], incremental=True)
    else:
        _apply(database, [*deposits, withdrawal])

    actual = [row for row in _withdrawals(database) if row[0] == 4]
    if case in ('unfunded', 'untagged'):
        assert actual == [(4, A_WETH_OPT.identifier, 'withdraw from protocol', FVal('8.25'))]
    else:
        assert actual == [
            (4, A_WETH_OPT.identifier, 'reward', FVal('0.25')),
            (4, A_WETH_OPT.identifier, 'withdraw from protocol', FVal(8)),
        ]
