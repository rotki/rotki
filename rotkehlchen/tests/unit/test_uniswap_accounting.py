"""Uniswap position accounting with deterministic EUR prices."""
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V2,
)
from rotkehlchen.constants.assets import A_DAI, A_EUR, A_USDC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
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
    POOL,
    _generated,
    _method,
    _operation,
    _store,
)
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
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
