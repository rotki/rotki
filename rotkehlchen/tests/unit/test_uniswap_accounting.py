"""Uniswap position accounting with deterministic EUR prices."""
from unittest.mock import Mock

import pytest

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V2,
)
from rotkehlchen.constants.assets import A_DAI, A_USDC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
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
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.types import ChainID, TokenKind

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
