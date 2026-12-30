"""Uniswap position accounting with deterministic EUR prices."""
import csv
import json
from dataclasses import replace
from decimal import localcontext
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.uniswap import _nft_transfers
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V2,
    CPT_UNISWAP_V3,
    CPT_UNISWAP_V4,
)
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import (
    COLLECT_LIQUIDITY_SIGNATURE,
    DECREASE_LIQUIDITY_SIGNATURE,
    INCREASE_LIQUIDITY_SIGNATURE,
)
from rotkehlchen.chain.evm.decoding.uniswap.v4.constants import MODIFY_LIQUIDITY
from rotkehlchen.constants.assets import A_DAI, A_EUR, A_USDC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.liquidity_pool_profit import process_liquidity_pool_profits
from rotkehlchen.tests.unit.test_liquidity_pool_profit import (
    APRIL,
    DECEMBER,
    JANUARY,
    POOL,
    _generated,
    _method,
    _operation,
    _share_transfer,
    _store,
)
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import (
    ChainID,
    CostBasisMethod,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
)


@pytest.fixture(name='historian')
def fixture_historian():
    historian = Mock()
    historian.query_historical_price.return_value = ONE
    return historian


def _legs(database, protocol=CPT_UNISWAP_V2, address=POOL, tx=None):
    nft = protocol != CPT_UNISWAP_V2
    lp = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.GNOSIS, evm_address=address,
        symbol='LP', name='LP', decimals=0 if nft else 18,
        token_kind=TokenKind.ERC721 if nft else TokenKind.ERC20,
        collectible_id='123' if nft else None,
    )
    join = _operation(
        DECEMBER, [(A_DAI, '50'), (A_USDC, '50')], '1', protocol=protocol, lp=lp,
    )
    burn = _operation(
        APRIL, [(A_DAI, '55'), (A_USDC, '55')], '1', protocol=protocol, lp=lp,
        exit_pool=True, tx=tx,
    )
    burn = [burn[-1], *burn[:-1]]
    for i, event in enumerate(burn):
        event.sequence_index = i
    for event in [*join, *burn]:
        event.address = address
        if event.asset != lp:
            event.extra_data = {'liquidity_pool': True} if nft else {'pool_address': address}
    return join, burn


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V2, CPT_UNISWAP_V3, CPT_UNISWAP_V4])
def test_profit_coverage(database, historian, protocol):
    _method(database, 'value')
    join, burn = _legs(database, protocol)
    _store(database, [*join, *burn])
    result = process_liquidity_pool_profits(database, historian, protocol=protocol)
    assert result.gaps == []
    assert [e.amount for e in result.generated_events] == [FVal(10)]


def test_v2_missing_receipt(database, historian):
    _method(database, 'value')
    join, burn = _legs(database)
    _store(database, [*join, *burn])
    result = process_liquidity_pool_profits(database, historian)
    assert result.generated_events[0].amount == 10
    with database.conn.read_ctx() as cursor:
        identifier, = cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND sequence_index=2',
            (burn[0].group_identifier,),
        ).fetchone()
    assert DBHistoryEvents(database).delete_history_events_by_identifier([identifier]) is None
    result = process_liquidity_pool_profits(database, historian)
    assert result.generated_events == _generated(database) == []
    assert [gap.reason for gap in result.gaps] == ['incomplete_operation']


def test_v2_two_pools(database, historian):
    _method(database, 'value')
    join, burn = _legs(database)
    join2, burn2 = _legs(database, address=TEST_ADDR2, tx=str(burn[0].tx_ref))
    for event in burn2:
        event.sequence_index += len(burn)
    assert group_liquidity_pool_operations(burn, set())[0].is_complete
    assert group_liquidity_pool_operations(burn2, set())[0].is_complete
    _store(database, [*join, *join2, *burn, *burn2])
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == []
    assert [e.amount for e in result.generated_events] == [FVal(10), FVal(10)]


@pytest.mark.parametrize('change', ['delete_mint', 'edit_deposit'])
def test_stale_income(database, historian, change):
    _method(database, 'value')
    join, burn = _legs(database)
    _store(database, [*join, *burn])
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    reward, = process_liquidity_pool_profits(database, historian).generated_events
    prices = {
        (a, Timestamp(t // 1000)): 1 for a in (A_EUR, A_DAI, A_USDC) for t in (DECEMBER, APRIL)
    }
    run_cost_basis(database, price_map=prices)
    with database.conn.read_ctx() as cursor:
        assert not database.get_settings(cursor).auto_create_profit_events
        assert cursor.execute(
            'SELECT is_taxable, realized_pnl FROM event_cost_basis WHERE event_identifier=?',
            (reward.identifier,),
        ).fetchone() == (1, '10')
        mint_id, = cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND sequence_index=2',
            (join[0].group_identifier,),
        ).fetchone()
    if change == 'delete_mint':
        assert DBHistoryEvents(database).delete_history_events_by_identifier([mint_id]) is None
    else:
        with database.user_write() as cursor:
            join[0].identifier, = cursor.execute(
                'SELECT identifier FROM history_events '
                'WHERE group_identifier=? AND sequence_index=0',
                (join[0].group_identifier,),
            ).fetchone()
            join[0].amount = FVal(60)
            DBHistoryEvents(database).edit_history_event(cursor, join[0], mapping_state=None)
    run_cost_basis(database, price_map=prices)
    with database.conn.read_ctx() as cursor:
        stale = cursor.execute(
            'SELECT is_taxable, realized_pnl FROM event_cost_basis WHERE event_identifier=?',
            (reward.identifier,),
        ).fetchone()
    assert _generated(database) == []
    assert stale is None


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize('increase', [False, True])
def test_nft_basis(database, protocol, increase):
    join, burn = _legs(database, protocol)
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, protocol, taxable=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        protocol, taxable=False, accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    events = []
    for index, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '70' if increase else '50')
        seed.timestamp = DECEMBER - 1000 - index
        seed.asset = asset
        events.append(seed)
    events.extend(join)
    if increase:
        events.extend(_update(protocol, JANUARY, '20', deposit=True))
        burn[1].amount = burn[2].amount = FVal(75)
    prices = {
        (a, Timestamp(t // 1000)): 1 for a in (A_USDC, A_DAI)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY, APRIL)
    }
    sales = []
    for index, leg in enumerate(burn[1:], start=1):
        sale = _share_transfer(HistoryEventType.SPEND, str(leg.amount))
        sale.timestamp = APRIL + 1000 * index
        sale.asset = leg.asset
        prices[sale.asset, Timestamp(sale.timestamp // 1000)] = 1
        sales.append(sale)
    ids = run_cost_basis(
        database, [*events, *burn, *sales], price_map=prices, main_currency=A_EUR,
        taxfree_after_period=-1,
    )
    with database.conn.read_ctx() as cursor:
        basis = cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE event_identifier=?',
            (ids[-5],),
        ).fetchone()
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '10'
    assert basis == (('140' if increase else '100'),)


def _record_change(database, protocol, event, block, units, *, deferred=False):
    """Use public receipt storage for the two different position manager layouts."""
    evmtx = DBEvmTx(database)
    tx = replace(
        make_ethereum_transaction(event.tx_ref, Timestamp(event.timestamp // 1000)),
        chain_id=ChainID.GNOSIS, block_number=block, from_address=TEST_ADDR1,
    )
    token_id = (123).to_bytes(32)
    if protocol == CPT_UNISWAP_V3:
        amounts = (10**18).to_bytes(32) + (10**6).to_bytes(32)
        logs = []
        if units != 0:
            topic = INCREASE_LIQUIDITY_SIGNATURE if units > 0 else DECREASE_LIQUIDITY_SIGNATURE
            logs.append((POOL, [topic, token_id], abs(units).to_bytes(32) + amounts))
        if units <= 0 and not deferred:
            logs.append((POOL, [COLLECT_LIQUIDITY_SIGNATURE, token_id], bytes(32) + amounts))
    else:
        logs = [(
            TEST_ADDR2,
            [MODIFY_LIQUIDITY, bytes(32), bytes.fromhex(POOL[2:]).rjust(32, bytes(1))],
            bytes(64) + units.to_bytes(32, signed=True) + token_id,
        )]

    with database.user_write() as cursor:
        evmtx.add_transactions(cursor, [tx], relevant_address=TEST_ADDR1)
        evmtx.add_or_ignore_receipt_data(cursor, ChainID.GNOSIS, {
            'transactionHash': str(tx.tx_hash), 'contractAddress': None,
            'logs': [{
                'logIndex': index, 'data': '0x' + data.hex(), 'address': address,
                'topics': ['0x' + topic.hex() for topic in topics],
            } for index, (address, topics, data) in enumerate(logs)],
        })


def _update(protocol, ts, amount, deposit=False):
    events = _operation(
        ts, [(A_DAI, amount), (A_USDC, amount)], '1', protocol=protocol, exit_pool=not deposit,
    )[:-1]
    for event in events:
        event.event_subtype = (
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL if deposit
            else HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        )
        event.extra_data = {'liquidity_pool': True}
    return events


@pytest.mark.parametrize('change', ['retain', 'increase', 'release', 'burn'])
def test_fractional_position_preserves_tiny_lots(database, change):
    """The NFT and its payouts retain the basis of every positive contribution."""
    join, burn = _legs(database, CPT_UNISWAP_V4)
    for event_type, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, event_type, subtype, CPT_UNISWAP_V4, taxable=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )

    join[0].amount = FVal(3) if change == 'increase' else FVal('3.0000001')
    join[1].amount = ONE
    seeds = []
    prices = {
        (asset, Timestamp(t // 1000)): 1
        for t in (DECEMBER, JANUARY, APRIL)
        for asset in (A_DAI, A_USDC)
    }

    def fund(asset, amount, price):
        receipt = _share_transfer(HistoryEventType.RECEIVE, amount)
        receipt.timestamp = TimestampMS(DECEMBER - 5000 + 1000 * len(seeds))
        receipt.asset = asset
        prices[asset, Timestamp(receipt.timestamp // 1000)] = price
        seeds.append(receipt)

    fund(A_DAI, '3', 1)
    fund(A_USDC, '2' if change in ('retain', 'burn') else '1', 24)
    if change == 'increase':
        fund(A_DAI, '3', 1)
        fund(A_USDC, '1', FVal('1e-8'))
    else:
        fund(A_DAI, '1e-7', 30_000_000)

    if change == 'release':
        update = _update(CPT_UNISWAP_V4, JANUARY, '1')
        initial, delta, expected = 10, -1, 27
    else:
        update = _update(CPT_UNISWAP_V4, JANUARY, '1', deposit=True)
        if change == 'increase':
            update[0].amount = FVal(3)
            initial, delta, expected = 1, 1, 30
        else:
            update = update[1:]
            initial, delta, expected = 1, 49 if change == 'burn' else 1, 54
    for block, (events, units) in enumerate((
        (join, initial), (update, delta), (burn, -initial - delta),
    ), start=1):
        _record_change(database, CPT_UNISWAP_V4, events[0], block, units)

    with localcontext(prec=8):
        ids = run_cost_basis(
            database, [*seeds, *join, *update, *burn],
            price_map=prices, main_currency=A_EUR, taxfree_after_period=-1,
        )
        with database.conn.read_ctx() as cursor:
            removed, remaining, consumed = cursor.execute(
                'SELECT basis_removed, post_spend_basis_remaining, lots_consumed_json '
                "FROM event_cost_basis WHERE event_identifier=? AND direction='spend'",
                (ids[-3],),
            ).fetchone()
        assert FVal(removed) == expected
        assert FVal(remaining) == 0
        assert {lot['lot_id'] for lot in json.loads(consumed)} == set(map(str, ids[:len(seeds)]))


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize('method', ['value', 'token', 'hybrid'])
def test_partial_withdrawal_and_fees(database, historian, protocol, method):
    """An increase, a fee collection and two redemptions use the actual liquidity fractions."""
    _method(database, method)
    join, burn = _legs(database, protocol)
    topup = _update(protocol, JANUARY, '20', deposit=True)
    fees = _update(protocol, JANUARY + 1000, '1')
    partial = _update(protocol, JANUARY + 3000, '20')
    # 100 + 40 deposited. A quarter exits for 40, the remaining 105 returns 110.
    for index, (events, units) in enumerate(((join, 70), (topup, 30), (fees, 0)), start=1):
        _record_change(database, protocol, events[0], index, units)
    if protocol == CPT_UNISWAP_V3:
        # A separate DecreaseLiquidity produces no wallet event until Collect.
        removal = _share_transfer(HistoryEventType.SPEND, '1')
        removal.timestamp = JANUARY + 2000
        _record_change(database, protocol, removal, 4, -25, deferred=True)
    _record_change(database, protocol, partial[0], 5, 0 if protocol == CPT_UNISWAP_V3 else -25)
    _record_change(database, protocol, burn[0], 6, -75)
    _store(database, [*join, *topup, *fees, *partial, *burn])
    result = process_liquidity_pool_profits(database, historian, protocol=protocol)
    assert result.gaps == [] and result.unmatched_exposures == {}
    assert all(event.event_subtype == HistoryEventSubType.REWARD for event in _generated(database))
    expected = [1, 1] if method == 'token' else [2]
    assert [event.amount for event in _generated(database)] == (
        expected + ([5, 5] if method == 'value' else [FVal('2.5')] * 4)
    )
    if method == 'token':
        historian.query_historical_price.assert_not_called()
    original = _generated(database)
    process_liquidity_pool_profits(database, historian)
    assert _generated(database) == original


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.SWAP,
])
def test_position_basis_after_checkpoint(database, historian, protocol, treatment):
    """The NFT stays in the wallet after a partial collection and carries only residual basis."""
    _method(database, 'value')
    join, burn = _legs(database, protocol)
    increase = _update(protocol, JANUARY, '20', deposit=True)
    fees = _update(protocol, JANUARY + 1000, '1')
    partial = _update(protocol, JANUARY + 2000, '20')
    for index, (events, units) in enumerate((
        (join, 70), (increase, 30), (fees, 0), (partial, -25), (burn, -75),
    ), start=1):
        _record_change(database, protocol, events[0], index, units)

    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, protocol,
            taxable=treatment == TxAccountingTreatment.SWAP, accounting_treatment=treatment,
        )
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    seeds, sales = [], []
    for index, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '70')
        seed.timestamp, seed.asset = DECEMBER - 1000 - index, asset
        seeds.append(seed)
        sale = _share_transfer(HistoryEventType.SPEND, '76')
        sale.timestamp, sale.asset = APRIL + 1000 + index, asset
        sales.append(sale)
    prices = {
        (a, Timestamp(t // 1000)): 1 for a in (A_USDC, A_DAI)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY, JANUARY + 1000,
                  JANUARY + 2000, APRIL, APRIL + 1000)
    }
    run_cost_basis(
        database, [*seeds, *join], price_map=prices, main_currency=A_EUR,
        include_crypto2crypto=True, taxfree_after_period=-1,
    )
    run_cost_basis(database, increase, price_map=prices)
    _store(database, [*fees, *partial, *burn, *sales])
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == []
    assert [event.amount for event in result.generated_events] == [2, 5, 5]
    run_cost_basis(database, price_map=prices)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '12'
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
    run_cost_basis(database, price_map=prices)
    replayed = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert replayed['totals'] == summary['totals']
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed FROM event_cost_basis WHERE asset=? AND direction='spend' "
            'ORDER BY timestamp',
            (join[-1].asset.identifier,),
        ).fetchall() == [('35',), ('105',)]


def test_manual_refresh_scope_and_oracle_recovery(database, historian):
    """Retry a corrected entry price without changing the user's selection of exits."""
    _method(database, 'value')
    join, burn = _legs(database)
    _store(database, [*join, *burn])
    reward, = process_liquidity_pool_profits(database, historian).generated_events
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
        event_ids=[reward.identifier],
    )
    other_join, other_burn = _legs(database, address=TEST_ADDR2)
    _store(database, [*other_join, *other_burn])
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=DECEMBER, include_balances=False)
    historian.query_historical_price.side_effect = RemoteError(cause=FailureCause.NETWORK)
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian', return_value=historian):
        assert process_cost_basis(database, database.msg_aggregator) is False
    assert _generated(database) == [reward]
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) is not None
        assert database.get_static_cache(
            cursor, DBCacheStatic.COST_BASIS_STALLED_REASON,
        ) == FailureCause.NETWORK.value

    prices = {
        (a, Timestamp(t // 1000)): 1 for a in (A_EUR, A_DAI, A_USDC) for t in (DECEMBER, APRIL)
    }
    prices[A_DAI, Timestamp(DECEMBER // 1000)] = FVal('1.1')
    run_cost_basis(database, price_map=prices)
    updated, = _generated(database)
    assert updated.identifier == reward.identifier and updated.amount == 5
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT is_taxable, realized_pnl FROM event_cost_basis WHERE event_identifier=?',
            (reward.identifier,),
        ).fetchone() == (1, '5')


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
def test_unresolved_position_change_blocks_later_adjustment(database, historian, protocol):
    """A missing liquidity fraction cannot become a loss on the next withdrawal."""
    _method(database, 'value')
    join, burn = _legs(database, protocol)
    partial = _update(protocol, JANUARY, '30')
    burn[1].amount = burn[2].amount = FVal(25)
    _store(database, [*join, *partial, *burn])
    result = process_liquidity_pool_profits(database, historian)
    assert result.generated_events == []
    assert {gap.group_identifier for gap in result.gaps} == {
        partial[0].group_identifier, burn[0].group_identifier,
    }


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
def test_ambiguous_pair_increase(database, historian, protocol):
    """Two active NFTs hold the same pair. An unlinked addition cannot be assigned by amount."""
    _method(database, 'value')
    join, burn = _legs(database, protocol)
    join2, burn2 = _legs(database, protocol, address=TEST_ADDR2)
    for event in [*join2, *burn2]:
        event.timestamp += 1000
    topup = _update(protocol, JANUARY, '20', deposit=True)
    _store(database, [*join, *join2, *topup, *burn, *burn2])
    result = process_liquidity_pool_profits(database, historian)
    assert result.generated_events == []
    assert {gap.group_identifier for gap in result.gaps} == {
        topup[0].group_identifier, burn[0].group_identifier, burn2[0].group_identifier,
    }


def test_unpriced_partial_exit_consumes_basis(database):
    """Missing relative payout prices cannot leave removed basis available to the last exit."""
    join, burn = _legs(database, CPT_UNISWAP_V3)
    partial = _update(CPT_UNISWAP_V3, JANUARY, '15')
    for index, (events, units) in enumerate(((join, 100), (partial, -25), (burn, -75)), start=1):
        _record_change(database, CPT_UNISWAP_V3, events[0], index, units)
    seeds = []
    for index, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '50')
        seed.timestamp, seed.asset = DECEMBER - 1000 - index, asset
        seeds.append(seed)
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, CPT_UNISWAP_V3,
            taxable=False, accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    prices = {
        (a, Timestamp(t // 1000)): 1 for a in (A_USDC, A_DAI)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, APRIL)
    }
    ids = run_cost_basis(database, [*seeds, *join, *partial, *burn], price_map=prices)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE event_identifier=?',
            (ids[-3],),
        ).fetchone() == ('75',)


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize(('withdraw_amt', 'taxfree_period', 'expected_taxable', 'expected_taxfree', 'expected_status'), [  # noqa: E501
    ('30', -1, '10', '0', 'taxable'),
    ('20', -1, '-10', '0', 'taxable'),
    ('30', 3600, '0', '10', 'tax_free'),
])
def test_partial_swap_withdrawal_pnl_summary_and_export(
        database,
        tmp_path,
        protocol,
        withdraw_amt,
        taxfree_period,
        expected_taxable,
        expected_taxfree,
        expected_status,
):
    """Taxable V3/V4 partial withdrawals report as disposals in PnL summary and CSV export."""
    join, _burn = _legs(database, protocol)
    partial = _update(protocol, JANUARY, withdraw_amt)
    _record_change(database, protocol, join[0], 1, 100)
    _record_change(database, protocol, partial[0], 2, -50)

    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, protocol,
            taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
        )
    seeds = []
    for idx, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '50')
        seed.timestamp = DECEMBER - 1000 - idx
        seed.asset = asset
        seeds.append(seed)

    prices = {
        (a, Timestamp(t // 1000)): 1
        for a in (A_DAI, A_USDC)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY)
    }
    run_cost_basis(
        database, [*seeds, *join, *partial], price_map=prices,
        main_currency=A_EUR, include_crypto2crypto=True,
        taxfree_after_period=taxfree_period,
    )
    expected_proceeds = str(FVal(withdraw_amt) * 2)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['income_taxable_pnl'] == '0'
    assert summary['totals']['disposals_taxable_pnl'] == expected_taxable
    assert summary['totals']['taxfree_pnl'] == expected_taxfree
    assert summary['totals']['proceeds'] == str(FVal(100) + FVal(expected_proceeds))
    assert summary['totals']['basis_removed'] == '150'
    assert [row['key'] for row in summary['breakdowns']['by_category']] == ['disposal']

    export_res = export_pnl_report(
        database=database,
        directory_path=tmp_path,
        filter_query=HistoryEventFilterQuery.make(),
    )
    events_path = next(p for p in export_res.paths if 'events' in p.name)
    disposals_path = next(p for p in export_res.paths if 'disposal' in p.name)
    with events_path.open(newline='', encoding='utf-8') as f:
        event_rows = list(csv.DictReader(f))
    with disposals_path.open(newline='', encoding='utf-8') as f:
        disposal_rows = list(csv.DictReader(f))

    nft_id = join[-1].asset.identifier
    nft_events = [row for row in event_rows if row['asset_id'] == nft_id]
    assert len(nft_events) == 1
    assert nft_events[0]['category'] == 'disposal'
    assert nft_events[0]['direction'] == 'spend'
    assert nft_events[0]['amount'] == '0.5'
    assert nft_events[0]['proceeds_eur'] == expected_proceeds
    assert nft_events[0]['cost_basis_eur'] == '50'
    assert nft_events[0]['taxable_pnl_eur'] == expected_taxable
    assert nft_events[0]['taxfree_pnl_eur'] == expected_taxfree
    assert nft_events[0]['tax_status'] == expected_status
    assert nft_events[0]['rule_applied'] == f'spend/return wrapped ({protocol})'

    nft_disposals = [row for row in disposal_rows if row['asset_id'] == nft_id]
    assert len(nft_disposals) == 1
    assert nft_disposals[0]['amount_disposed'] == '0.5'
    assert nft_disposals[0]['cost_basis_eur'] == '50'
    assert nft_disposals[0]['proceeds_eur'] == expected_proceeds


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
def test_partial_withdrawal_rule_change(database, protocol):
    """Collecting part of the position uses the exit rule without burning the NFT."""
    join, _ = _legs(database, protocol)
    partial = _update(protocol, JANUARY, '20')
    _record_change(database, protocol, join[0], 1, 100)
    _record_change(database, protocol, partial[0], 2, -25)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, protocol,
        taxable=False, accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    seeds = []
    for idx, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '50')
        seed.timestamp, seed.asset = DECEMBER - 1000 - idx, asset
        seeds.append(seed)

    prices = {
        (a, Timestamp(t // 1000)): 1
        for a in (A_DAI, A_USDC)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY)
    }
    run_cost_basis(
        database, [*seeds, *join, *partial], price_map=prices, main_currency=A_EUR,
        include_crypto2crypto=True, taxfree_after_period=-1, auto_create_profit_events=False,
    )
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
        taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    run_cost_basis(database, price_map=prices)
    updated = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=0, include_balances=False)
    run_cost_basis(database, price_map=prices)
    replayed = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert replayed['totals']['total_pnl'] == '15'
    assert updated['totals']['total_pnl'] == replayed['totals']['total_pnl']


def test_incremental_replay_non_stale_swap_increase(database):
    """Non-stale V3 SWAP increases restore persisted proceeds without live price queries."""
    join, burn = _legs(database, CPT_UNISWAP_V3)
    increase = _update(CPT_UNISWAP_V3, JANUARY, '20', deposit=True)
    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 70)
    _record_change(database, CPT_UNISWAP_V3, increase[0], 2, 30)
    _record_change(database, CPT_UNISWAP_V3, burn[0], 3, -100)

    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, CPT_UNISWAP_V3,
            taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
        )
    seeds = []
    for idx, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '70')
        seed.timestamp = DECEMBER - 1000 - idx
        seed.asset = asset
        seeds.append(seed)

    prices_full = {
        (a, Timestamp(t // 1000)): 1
        for a in (A_DAI, A_USDC)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY, APRIL)
    }
    run_cost_basis(
        database, [*seeds, *join, *increase, *burn], price_map=prices_full,
        main_currency=A_EUR, include_crypto2crypto=True, taxfree_after_period=-1,
    )
    with database.conn.read_ctx() as cursor:
        cold_burn = cursor.execute(
            "SELECT basis_removed, realized_pnl FROM event_cost_basis WHERE asset=? AND direction='spend'",  # noqa: E501
            (join[-1].asset.identifier,),
        ).fetchone()
    assert cold_burn == ('140', '-30')

    # Force incremental replay starting from 0 with from_ts=APRIL (JANUARY is non-stale).
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM cost_basis_checkpoints')
        mark_stale_from_ts(cursor, from_ts=TimestampMS(APRIL), include_balances=False)

    prices_without_jan = {
        k: v for k, v in prices_full.items() if k[1] != Timestamp(JANUARY // 1000)
    }
    run_cost_basis(
        database, [], price_map=prices_without_jan,
        main_currency=A_EUR, include_crypto2crypto=True, taxfree_after_period=-1,
    )
    with database.conn.read_ctx() as cursor:
        inc_burn = cursor.execute(
            "SELECT basis_removed, realized_pnl FROM event_cost_basis WHERE asset=? AND direction='spend'",  # noqa: E501
            (join[-1].asset.identifier,),
        ).fetchone()
        issues = cursor.execute('SELECT kind, ts_start FROM data_issues').fetchall()
    assert inc_burn == cold_burn
    assert issues == []


@pytest.mark.parametrize('interleave_increase', [False, True])
def test_v3_decrease_then_increase_before_collect(database, interleave_increase):
    """Interleaving IncreaseLiquidity between DecreaseLiquidity and Collect flags incomplete."""
    _method(database, 'value')
    join, _burn = _legs(database, CPT_UNISWAP_V3)
    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 100)

    dec_tx = _share_transfer(HistoryEventType.SPEND, '1')
    dec_tx.timestamp = JANUARY
    _record_change(database, CPT_UNISWAP_V3, dec_tx, 2, -50, deferred=True)

    if not interleave_increase:
        collect = _update(CPT_UNISWAP_V3, JANUARY + 1000, '25')
        _record_change(database, CPT_UNISWAP_V3, collect[0], 3, 0)
        inc = _update(CPT_UNISWAP_V3, JANUARY + 2000, '50', deposit=True)
        _record_change(database, CPT_UNISWAP_V3, inc[0], 4, 50)
        _store(database, [*join, *collect, *inc])
    else:
        inc = _update(CPT_UNISWAP_V3, JANUARY + 1000, '50', deposit=True)
        _record_change(database, CPT_UNISWAP_V3, inc[0], 3, 50)
        collect = _update(CPT_UNISWAP_V3, JANUARY + 2000, '25')
        _record_change(database, CPT_UNISWAP_V3, collect[0], 4, 0)
        _store(database, [*join, *inc, *collect])

    historian = Mock()
    historian.query_historical_price.side_effect = (
        lambda from_asset, to_asset, timestamp: (
            ONE if timestamp == Timestamp(DECEMBER // 1000) else FVal(2)
        )
    )
    result = process_liquidity_pool_profits(database, historian, protocol=CPT_UNISWAP_V3)
    if not interleave_increase:
        assert result.gaps == []
        assert [event.amount for event in result.generated_events] == [FVal(50)]
    else:
        assert result.generated_events == []
        assert {gap.group_identifier for gap in result.gaps} == {
            inc[0].group_identifier, collect[0].group_identifier,
        }
        assert all(gap.reason == 'incomplete_operation' for gap in result.gaps)


@pytest.mark.parametrize('internal', [True, False])
def test_v3_nft_transfer_updates_position_ownership(database, historian, internal):
    """Internal NFT transfer carries V3 position history to the recipient; external spend retires it."""  # noqa: E501
    _method(database, 'value')
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
            (SupportedBlockchain.GNOSIS.value, TEST_ADDR1),
        )
        if internal:
            cursor.execute(
                'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
                (SupportedBlockchain.GNOSIS.value, TEST_ADDR2),
            )
    join, _burn = _legs(database, CPT_UNISWAP_V3)
    nft_asset = join[-1].asset
    xfer = EvmEvent(
        tx_ref=b'\x77' * 32,
        group_identifier='1000x' + '77' * 32,
        sequence_index=0,
        location='gnosis',
        location_label=TEST_ADDR1,
        timestamp=TimestampMS(JANUARY),
        event_type=HistoryEventType.TRANSFER if internal else HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=nft_asset,
        amount=ONE,
        address=TEST_ADDR2,
    )
    partial = _update(CPT_UNISWAP_V3, JANUARY + 2000, '30')
    for event in partial:
        event.location_label = TEST_ADDR2 if internal else TEST_ADDR1
    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 100)
    _record_change(database, CPT_UNISWAP_V3, partial[0], 2, -50)
    _store(database, [*join, xfer, *partial])

    result = process_liquidity_pool_profits(database, historian, protocol=CPT_UNISWAP_V3)
    if internal:
        assert result.gaps == []
        assert [event.amount for event in result.generated_events] == [FVal(10)]
    else:
        assert result.generated_events == []
        assert [gap.reason for gap in result.gaps] == ['incomplete_operation']


@pytest.mark.parametrize('full_decrease_first', [True, False])
def test_v3_empty_nft_burn_after_full_decrease(database, historian, full_decrease_first):
    """Burning an empty NFT after 100% liquidity removal is valid; burning with remaining liquidity flags incomplete."""  # noqa: E501
    _method(database, 'value')
    join, burn = _legs(database, CPT_UNISWAP_V3)
    empty_burn = [burn[0]]
    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 100)
    events = [*join]
    if full_decrease_first:
        full_dec = _update(CPT_UNISWAP_V3, JANUARY, '55')
        _record_change(database, CPT_UNISWAP_V3, full_dec[0], 2, -100)
        events.extend(full_dec)
    events.extend(empty_burn)
    _store(database, events)

    result = process_liquidity_pool_profits(database, historian, protocol=CPT_UNISWAP_V3)
    prices = {
        (a, Timestamp(t // 1000)): 1
        for a in (A_DAI, A_USDC)
        for t in (DECEMBER, JANUARY, APRIL)
    }
    run_cost_basis(database, [], price_map=prices, main_currency=A_EUR)
    with database.conn.read_ctx() as cursor:
        incomplete_issues = cursor.execute(
            "SELECT kind FROM data_issues WHERE kind='incomplete_swap'",
        ).fetchall()

    if full_decrease_first:
        assert result.gaps == []
        assert [event.amount for event in result.generated_events] == [FVal(10)]
        assert incomplete_issues == []
    else:
        assert result.generated_events == []
        assert [gap.reason for gap in result.gaps] == ['incomplete_operation']
        assert incomplete_issues == [('incomplete_swap',)]


@pytest.mark.parametrize('price_usdc', [True, False])
def test_swap_exit_missing_price_suppresses_token_lp_profit(database, historian, price_usdc):
    """A taxable SWAP exit with a missing payout price still suppresses token-mode LP rewards."""
    _method(database, 'token')
    join, burn = _legs(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD)
    _store(database, [*join, *burn])

    result = process_liquidity_pool_profits(database, historian)
    assert len(result.generated_events) == 2
    prices = {
        (A_DAI, Timestamp(DECEMBER // 1000)): 1,
        (A_USDC, Timestamp(DECEMBER // 1000)): 1,
        (A_DAI, Timestamp(APRIL // 1000)): 1,
    }
    if price_usdc:
        prices[A_USDC, Timestamp(APRIL // 1000)] = 1
    run_cost_basis(
        database, [], price_map=prices, main_currency=A_EUR,
        include_crypto2crypto=True, taxfree_after_period=-1,
    )
    with database.conn.read_ctx() as cursor:
        reward_rows = cursor.execute(
            'SELECT event_identifier, is_taxable, realized_pnl '
            'FROM event_cost_basis WHERE event_identifier IN (?, ?)',
            (result.generated_events[0].identifier, result.generated_events[1].identifier),
        ).fetchall()
    assert reward_rows == []


@pytest.mark.parametrize(
    'treatment',
    [TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.LIQUIDITY_POOL],
)
def test_v3_fee_only_collect_incremental_replay_carry(database, treatment):
    """Non-stale replay restores fee-only collected token lots under carry treatments."""
    join, _ = _legs(database, CPT_UNISWAP_V3)
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, CPT_UNISWAP_V3, taxable=False,
            accounting_treatment=treatment,
        )
    add_accounting_rule(database, HistoryEventType.SPEND)

    seeds = []
    for idx, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '50')
        seed.timestamp = TimestampMS(DECEMBER - 1000 - idx)
        seed.asset = asset
        seeds.append(seed)

    collect = _update(CPT_UNISWAP_V3, JANUARY, '10', deposit=False)
    sale_dai = _share_transfer(HistoryEventType.SPEND, '10')
    sale_dai.timestamp = TimestampMS(APRIL)
    sale_dai.asset = A_DAI

    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 1000)
    _record_change(database, CPT_UNISWAP_V3, collect[0], 2, 0)

    prices = {
        (A_DAI, Timestamp((DECEMBER - 1000) // 1000)): 1,
        (A_USDC, Timestamp((DECEMBER - 1001) // 1000)): 1,
        (A_DAI, Timestamp(DECEMBER // 1000)): 1,
        (A_USDC, Timestamp(DECEMBER // 1000)): 1,
        (A_DAI, Timestamp(JANUARY // 1000)): 1,
        (A_USDC, Timestamp(JANUARY // 1000)): 1,
        (A_DAI, Timestamp(APRIL // 1000)): 2,
    }
    ids = run_cost_basis(
        database, [*seeds, *join, *collect, sale_dai],
        price_map=prices, main_currency=A_EUR, taxfree_after_period=-1,
    )
    sale_id = ids[-1]
    with database.conn.read_ctx() as cursor:
        cold_row = cursor.execute(
            'SELECT proceeds, realized_pnl, basis_removed '
            'FROM event_cost_basis WHERE event_identifier=?',
            (sale_id,),
        ).fetchone()
        cold_issues = cursor.execute(
            "SELECT kind, asset FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall()

    assert cold_row == ('20', '10', '10')
    assert cold_issues == []

    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=APRIL, include_balances=False)
    run_cost_basis(database, price_map=prices, main_currency=A_EUR, taxfree_after_period=-1)
    with database.conn.read_ctx() as cursor:
        inc_row = cursor.execute(
            'SELECT proceeds, realized_pnl, basis_removed '
            'FROM event_cost_basis WHERE event_identifier=?',
            (sale_id,),
        ).fetchone()
        inc_issues = cursor.execute(
            "SELECT kind, asset FROM data_issues WHERE kind='missing_cost_basis'",
        ).fetchall()

    assert inc_row == cold_row
    assert inc_issues == []


def test_v3_multilot_repeating_fraction_carry_no_spurious_zero_cost_lot(database):
    """A fully covered multi-lot V3 partial withdrawal with a repeating fraction creates no ZERO_COST lot."""  # noqa: E501
    join, _ = _legs(database, CPT_UNISWAP_V3)
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, CPT_UNISWAP_V3, taxable=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    seeds = []
    for idx, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '500')
        seed.timestamp = TimestampMS(DECEMBER - 1000 - idx)
        seed.asset = asset
        seeds.append(seed)

    inc1 = _update(CPT_UNISWAP_V3, TimestampMS(JANUARY), '50', deposit=True)
    inc2 = _update(CPT_UNISWAP_V3, TimestampMS(JANUARY + 1000), '50', deposit=True)
    partial = _update(CPT_UNISWAP_V3, TimestampMS(APRIL), '20', deposit=False)

    _record_change(database, CPT_UNISWAP_V3, join[0], 1, 700)
    _record_change(database, CPT_UNISWAP_V3, inc1[0], 2, 700)
    _record_change(database, CPT_UNISWAP_V3, inc2[0], 3, 700)
    _record_change(database, CPT_UNISWAP_V3, partial[0], 4, -300)

    prices = {
        (a, Timestamp(t // 1000)): 1
        for a in (A_DAI, A_USDC)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER, JANUARY, JANUARY + 1000, APRIL)
    }
    ids = run_cost_basis(
        database, [*seeds, *join, *inc1, *inc2, *partial],
        price_map=prices, main_currency=A_EUR, taxfree_after_period=-1,
    )
    partial_ids = ids[-2:]
    with database.conn.read_ctx() as cursor:
        rows = cursor.execute(
            'SELECT event_identifier, lot_created_id '
            "FROM event_cost_basis WHERE direction='receive' AND event_identifier IN (?, ?)",
            tuple(partial_ids),
        ).fetchall()

    assert len(rows) == 2
    for event_id, lot_created_id in rows:
        lot_ids = (lot_created_id or '').split(',')
        assert str(event_id) not in lot_ids


def test_nft_transfers_query_plan_uses_asset_index(database):
    """_nft_transfers uses idx_history_events_asset rather than scanning idx_history_events_ignored."""  # noqa: E501
    plans: list[str] = []

    class _ExplainCursor:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql: str, params=()):
            if 'FROM history_events he' in sql:
                plans.extend(
                    str(row) for row in self._inner.execute('EXPLAIN QUERY PLAN ' + sql, params)
                )
            return self._inner.execute(sql, params)

    with database.conn.read_ctx() as cursor:
        _nft_transfers(
            cast('Any', _ExplainCursor(cursor)),
            {f'eip155:1/erc721:{POOL}/123', f'eip155:1/erc721:{POOL}/456'},
        )

    assert any('idx_history_events_asset' in line for line in plans), plans
    assert not any('idx_history_events_ignored' in line for line in plans), plans


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.LIQUIDITY_POOL,
])
def test_canada_fee_collection_replaces_loss(database, protocol, treatment):
    """Fee-only collections add new units even when position principal carries its basis."""
    join, _ = _legs(database, protocol)
    fees = _update(protocol, JANUARY, '1')
    _record_change(database, protocol, join[0], 1, 70)
    _record_change(database, protocol, fees[0], 2, 0)
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, etype, subtype, protocol, taxable=False, accounting_treatment=treatment,
        )
    add_accounting_rule(database, HistoryEventType.SPEND)
    seeds = []
    prices = {}
    for asset, quantity in ((A_DAI, '60'), (A_USDC, '50')):
        seed = _share_transfer(HistoryEventType.RECEIVE, quantity)
        seed.timestamp, seed.asset = TimestampMS(DECEMBER - 90 * 86400000), asset
        seeds.append(seed)
        for timestamp in (seed.timestamp, DECEMBER, JANUARY):
            prices[asset, Timestamp(timestamp // 1000)] = 10

    sale = _share_transfer(HistoryEventType.SPEND, '5')
    sale.timestamp, sale.asset = TimestampMS(JANUARY + 2 * 86400000), A_DAI
    prices[A_DAI, Timestamp(sale.timestamp // 1000)] = 6
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(
            database, [*seeds, *join, *fees], prices, method=CostBasisMethod.CANADA,
            main_currency=A_EUR,
        )
        sale_id, = run_cost_basis(database, [sale], prices)
    row = query_events_cost_basis(database, [sale_id])['entries'][str(sale_id)][0]
    assert row['superficial_loss'] == '4'
    assert row['realized_pnl'] == '-16'
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert query_events_cost_basis(database, [sale_id])['entries'][str(sale_id)][0] == row


@pytest.mark.parametrize('protocol', [CPT_UNISWAP_V3, CPT_UNISWAP_V4])
@pytest.mark.parametrize('change', [-50, 0], ids=['partial', 'fees'])
def test_uk_unpriced_position_payout(database, protocol, change):
    """A missing sibling quote delays the purchase that would match an earlier DAI sale."""
    join, _ = _legs(database, protocol)
    collect = _update(protocol, APRIL, '10')
    _record_change(database, protocol, join[0], 1, 100)
    _record_change(database, protocol, collect[0], 2, change)
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, protocol,
            taxable=True, accounting_treatment=TxAccountingTreatment.SWAP,
        )
    add_accounting_rule(database, HistoryEventType.SPEND)
    seeds = []
    for index, asset in enumerate((A_DAI, A_USDC)):
        seed = _share_transfer(HistoryEventType.RECEIVE, '60')
        seed.timestamp, seed.asset = TimestampMS(DECEMBER - 1000 - index), asset
        seeds.append(seed)
    sale = _share_transfer(HistoryEventType.SPEND, '10')
    sale.timestamp, sale.asset = TimestampMS(APRIL - 10 * DAY_IN_MILLISECONDS), A_DAI
    prices = {
        (asset, Timestamp(t // 1000)): 1 for asset in (A_DAI, A_USDC)
        for t in (DECEMBER - 1001, DECEMBER - 1000, DECEMBER)
    }
    prices[A_DAI, Timestamp(sale.timestamp // 1000)] = 3
    prices[A_DAI, Timestamp(APRIL // 1000)] = 2
    *_, sold, _, usdc = run_cost_basis(
        database, [*seeds, *join, sale, *collect], prices, method=CostBasisMethod.UK,
        main_currency=A_EUR, include_crypto2crypto=True,
    )
    query = HistoryEventFilterQuery.make(identifiers=[sold])
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, query, price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(usdc) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
    }
    rows = query_events_cost_basis(database, [sold])['entries']
    assert rows[str(sold)][0]['basis_removed'] == '10'
    prices[A_USDC, Timestamp(APRIL // 1000)] = 1
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(APRIL))
    run_cost_basis(database, price_map=prices)
    assert not query_pnl_report_open_issue_ids(database, query)
    rows = query_events_cost_basis(database, [sold])['entries']
    assert rows[str(sold)][0]['basis_removed'] == '20'
