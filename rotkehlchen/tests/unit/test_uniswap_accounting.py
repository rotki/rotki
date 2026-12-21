"""Uniswap position accounting with deterministic EUR prices."""
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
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
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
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
from rotkehlchen.types import ChainID, Timestamp, TokenKind

pytestmark = pytest.mark.accounting_update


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
            "SELECT basis_removed FROM event_cost_basis WHERE asset=? AND direction='spend'",
            (join[-1].asset.identifier,),
        ).fetchone() == ('105',)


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
