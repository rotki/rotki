from itertools import permutations
from typing import TYPE_CHECKING, Final
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_EUR, A_USDC, A_WETH
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools, mark_lp_profit_stale
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.locations.constants import LOCATION_GNOSIS
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tasks.liquidity_pool_profit import (
    LP_PROFIT_TASK_ID,
    is_token_mode_comparable,
    lp_profit_processing_due,
    process_liquidity_pool_profits,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    LiquidityPoolProfitCalculationMethod,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tasks.manager import TaskManager

POOL: Final = string_to_evm_address('0x14875ba4DD25d985876074C5ca6F9DcbCa20C80e')
DECEMBER: Final = 1735516800000
JANUARY: Final = 1738022400000
APRIL: Final = 1745193600000


@pytest.fixture(name='historian')
def fixture_historian() -> Mock:
    historian = Mock(spec=PriceHistorian)
    historian.query_historical_price.return_value = ONE
    return historian


def _method(database: DBHandler, method: str) -> None:
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_EUR.resolve_to_asset_with_oracles(),
            lp_profit_calculation_method=LiquidityPoolProfitCalculationMethod.deserialize(method),
        ))


def _operation(
        timestamp: int,
        tokens: list[tuple[Asset, str]],
        shares: str,
        *,
        exit_pool: bool = False,
        protocol: str | None = CPT_CURVE,
        lp: Asset = A_WETH,
        tx: str | None = None,
        log: int | None = None,
) -> list[EvmEvent]:
    tx_ref = make_evm_tx_hash() if tx is None else deserialize_evm_tx_hash(tx)
    events = []
    for index, (asset, amount) in enumerate([*tokens, (lp, shares)]):
        if index == len(tokens):
            event_type, subtype = (
                (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED) if exit_pool else
                (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED)
            )
        else:
            event_type, subtype = (
                (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED) if exit_pool else
                (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED)
            )
        if protocol is None:
            event_type = (
                HistoryEventType.SPEND if exit_pool == (asset == lp) else HistoryEventType.RECEIVE
            )
            subtype = HistoryEventSubType.NONE
        events.append(EvmEvent(
            tx_ref=tx_ref,
            sequence_index=index,
            timestamp=TimestampMS(timestamp),
            location=LOCATION_GNOSIS,
            location_label=TEST_ADDR1,
            asset=asset,
            amount=FVal(amount),
            event_type=event_type,
            event_subtype=subtype,
            address=None if asset == lp else POOL,
            counterparty=protocol,
            extra_data=None if log is None else {'lp_operation': {
                'operation_type': 'exit' if exit_pool else 'join',
                'operation_id': f'log:{log}',
                'lp_token': lp.identifier,
                'pool_address': POOL,
            }},
        ))
    return events


def _store(database: DBHandler, events: list[EvmEvent]) -> None:
    with database.user_write() as cursor:
        assert DBHistoryEvents(database).add_history_events(cursor, events) == len(events)


def _generated(database: DBHandler) -> list[EvmEvent]:
    with database.conn.read_ctx() as cursor:
        return DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(
                state_markers=[HistoryMappingState.LP_PROFIT_ADJUSTMENT],
            ),
        )


@pytest.mark.parametrize('method', ['value', 'hybrid', 'token'])
def test_curve_three_pool(database: DBHandler, historian: Mock, method: str) -> None:
    _method(database, method)
    wxdai, usdc, crvusd, lp = [
        get_or_create_evm_token(
            userdb=database, chain_id=ChainID.GNOSIS, evm_address=string_to_evm_address(address),
            name=symbol, symbol=symbol, decimals=6 if symbol == 'USDC' else 18,
        ) for symbol, address in (
            ('WXDAI', '0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),
            ('USDC', '0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83'),
            ('crvUSD', '0xaBEf652195F98A91E490f047A5006B71c85f058d'),
            ('crv3pool', POOL),
        )
    ]
    _store(database, [
        *_operation(
            DECEMBER, [(wxdai, '100'), (usdc, '100'), (crvusd, '100')], '300', lp=lp, log=9,
            tx='0x330dd5c21dea6dafa2a68c8762f1d1ecc3832c55bf9fa2f1fa7b31f0aaef8c22',
        ),
        *_operation(
            JANUARY, [(usdc, '0.026235')], '0.026346456492463417', lp=lp, log=14,
            tx='0xdcb86f45657a270b6241f13f46d88356b2858ad03cc349bfb31791a878826d43',
        ),
        *_operation(
            APRIL, [(wxdai, '60.465287202498825578'), (usdc, '59.795436'),
                    (crvusd, '179.965609014044623103')],
            '300.026346456492463417', exit_pool=True, lp=lp, log=8,
            tx='0x1922940434f202b9eb9921ef6456d158798cbbfe6bd29ab52b9f758777b46c37',
        ),
    ])
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == []
    events = _generated(database)
    assert events == result.generated_events
    assert all(Bucket.from_event(event) == [] for event in events)
    if method == 'token':
        assert {e.asset.identifier: e.amount for e in events} == {
            wxdai.identifier: FVal('39.534712797501174422'),
            usdc.identifier: FVal('40.230799'),
            crvusd.identifier: FVal('79.965609014044623103'),
        }
        assert {e.asset.identifier for e in events if e.event_type == HistoryEventType.LOSS} == {
            wxdai.identifier, usdc.identifier,
        }
    else:
        event, = events
        assert (event.asset, event.amount, event.event_type, event.event_subtype) == (
            A_EUR, FVal('0.200097216543448681'),
            HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
        )
    with database.conn.read_ctx() as cursor:
        burn_id, = cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=? AND sequence_index=3',
            (events[0].group_identifier,),
        ).fetchone()
    for index, event in enumerate(events, start=4):
        assert event.sequence_index == index
        assert event.extra_data == {'lp_profit': {
            'protocol': CPT_CURVE, 'pool_id': lp.identifier, 'operation_id': 'log:8',
            'exit_event_id': burn_id,
            'method': method, 'resolved_mode': 'token' if method == 'token' else 'value',
            'task_id': LP_PROFIT_TASK_ID, 'unmatched_assets': {},
        }}
    before = database.conn.total_changes
    assert process_liquidity_pool_profits(database, historian).generated_events == events
    assert database.conn.total_changes == before


@pytest.mark.parametrize('method', ['value', 'hybrid', 'token'])
def test_partial_exits_across_years(database: DBHandler, historian: Mock, method: str) -> None:
    _method(database, method)
    _store(database, [
        *_operation(DECEMBER, [(A_DAI, '100')], '10'),
        *_operation(DECEMBER + 1000, [(A_DAI, '48')], '5', exit_pool=True),
        *_operation(JANUARY, [(A_DAI, '53')], '5', exit_pool=True),
    ])
    historian.query_historical_price.return_value = FVal(2)
    assert not process_liquidity_pool_profits(database, historian).gaps
    loss, profit = _generated(database)
    assert (loss.event_type, loss.event_subtype) == (
        HistoryEventType.LOSS, HistoryEventSubType.LIQUIDITY_PROVISION_LOSS,
    )
    assert loss.asset == profit.asset == (A_EUR if method == 'value' else A_DAI)
    assert (loss.amount, profit.amount) == ((4, 6) if method == 'value' else (2, 3))


@pytest.mark.parametrize('method', ['token', 'hybrid'])
@pytest.mark.parametrize('other', [True, False])
def test_unmatched_assets(database: DBHandler, historian: Mock, method: str, other: bool) -> None:
    _method(database, method)
    _store(database, [
        *_operation(DECEMBER, [(A_DAI, '40'), (A_USDC, '60')], '10'),
        *_operation(
            APRIL, [(A_DAI, '91')] + ([(A_ETH, '10')] if other else []), '10', exit_pool=True,
        ),
    ])
    result = process_liquidity_pool_profits(database, historian)
    event, = _generated(database)
    assert event.extra_data is not None
    data = event.extra_data['lp_profit']
    if method == 'token':
        assert (event.asset, event.amount) == (A_DAI, 51)
        expected = {A_USDC.identifier: FVal(-60)}
        if other:
            expected[A_ETH.identifier] = FVal(10)
        assert result.unmatched_exposures == {data['exit_event_id']: expected}
        assert data['unmatched_assets'] == {a: str(q) for a, q in expected.items()}
    else:
        assert (event.asset, event.amount) == (A_EUR, 1 if other else 9)
        assert data['resolved_mode'] == 'value'
        assert not result.unmatched_exposures


def _round_trip(protocol: str | None = CPT_CURVE, lp: Asset = A_WETH) -> list[EvmEvent]:
    return [
        *_operation(DECEMBER, [(A_DAI, '100')], '10', protocol=protocol, lp=lp),
        *_operation(APRIL, [(A_DAI, '110')], '10', exit_pool=True, protocol=protocol, lp=lp),
    ]


@pytest.mark.parametrize(('exit_price', 'amount', 'event_type'), [
    (FVal(2), 120, HistoryEventType.RECEIVE),
    (FVal('0.5'), 45, HistoryEventType.LOSS),
])
def test_price_correction_preserves_event_rule(
        database: DBHandler,
        historian: Mock,
        exit_price: FVal,
        amount: int,
        event_type: HistoryEventType,
) -> None:
    from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule

    _method(database, 'value')
    _store(database, _round_trip())
    original, = process_liquidity_pool_profits(database, historian).generated_events
    assert original.identifier is not None
    assert original.amount == 10
    rule_id = add_accounting_rule(
        database, original.event_type, original.event_subtype, original.counterparty,
        taxable=False, event_ids=[original.identifier],
    )
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=APRIL, include_balances=False)
        assert lp_profit_processing_due(cursor)

    historian.query_historical_price.side_effect = [ONE, exit_price]
    updated, = process_liquidity_pool_profits(database, historian).generated_events
    assert (updated.amount, updated.event_type) == (amount, event_type)
    assert (updated.identifier, updated.sequence_index) == (
        original.identifier, original.sequence_index,
    )
    assert _generated(database) == [updated]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT rule_id FROM accounting_rule_events WHERE event_id=?', (updated.identifier,),
        ).fetchone() == (rule_id,)
        assert not lp_profit_processing_due(cursor)

    before = database.conn.total_changes
    historian.query_historical_price.side_effect = [ONE, exit_price]
    assert process_liquidity_pool_profits(database, historian).generated_events == [updated]
    assert database.conn.total_changes == before


def test_cost_only_invalidation(database: DBHandler, historian: Mock) -> None:
    _store(database, _round_trip())
    event, = process_liquidity_pool_profits(database, historian).generated_events
    with database.user_write() as cursor:
        assert not lp_profit_processing_due(cursor)
        mark_stale_from_ts(cursor, from_ts=DECEMBER, include_balances=False)
        assert lp_profit_processing_due(cursor)
    process_liquidity_pool_profits(database, historian)
    with database.user_write() as cursor:
        assert not lp_profit_processing_due(cursor)
        database.add_to_ignored_action_ids(cursor, [event.group_identifier])
        assert lp_profit_processing_due(cursor)
    process_liquidity_pool_profits(database, historian)
    assert _generated(database) == []
    with database.conn.read_ctx() as cursor:
        assert not lp_profit_processing_due(cursor)
    before = database.conn.total_changes
    process_liquidity_pool_profits(database, historian)
    assert database.conn.total_changes == before


def test_revision_tracks_ignored_actions_and_pools(database: DBHandler, historian: Mock) -> None:
    # Without matching history these edits do not advance a stale timestamp.
    process_liquidity_pool_profits(database, historian)
    with database.user_write() as cursor:
        assert not lp_profit_processing_due(cursor)
        database.add_to_ignored_action_ids(cursor, ['missing-group'])
        assert lp_profit_processing_due(cursor)
    process_liquidity_pool_profits(database, historian)
    with database.conn.read_ctx() as cursor:
        assert not lp_profit_processing_due(cursor)
    DBLiquidityPools(database).add_pool(ChainID.GNOSIS, POOL)
    with database.conn.read_ctx() as cursor:
        assert lp_profit_processing_due(cursor)


@pytest.mark.parametrize('error', [
    RemoteError(cause=FailureCause.NETWORK),
    NoPriceForGivenTimestamp(A_DAI, A_EUR, Timestamp(APRIL // 1000), rate_limited=True),
    NoPriceForGivenTimestamp(A_DAI, A_EUR, Timestamp(APRIL // 1000), remote_error=True),
])
def test_transient_price_failure(database: DBHandler, historian: Mock, error: Exception) -> None:
    _method(database, 'value')
    _store(database, _round_trip())
    original, = process_liquidity_pool_profits(database, historian).generated_events
    with database.user_write() as cursor:
        mark_lp_profit_stale(cursor)
    before = database.conn.total_changes
    historian.query_historical_price.side_effect = [ONE, error]
    result = process_liquidity_pool_profits(database, historian)
    gap, = result.gaps
    assert gap.reason == 'transient_price_failure'
    assert gap.group_identifier == original.group_identifier
    assert not result.generated_events
    assert _generated(database) == [original]
    assert database.conn.total_changes == before
    with database.conn.read_ctx() as cursor:
        assert lp_profit_processing_due(cursor)


def _share_transfer(event_type: HistoryEventType, amount: str) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(), sequence_index=0, timestamp=TimestampMS(DECEMBER + 1000),
        location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=TEST_ADDR2,
        asset=A_WETH, amount=FVal(amount), event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
    )


@pytest.mark.parametrize('user_pool', [False, True])
def test_transferred_shares_leave_inventory(
        database: DBHandler, historian: Mock, user_pool: bool,
) -> None:
    _method(database, 'value')
    transfer = _share_transfer(HistoryEventType.SPEND, '10')
    if user_pool:
        DBLiquidityPools(database).add_pool(ChainID.GNOSIS, POOL)
        transfer.asset = get_or_create_evm_token(
            userdb=database, chain_id=ChainID.GNOSIS, evm_address=POOL, symbol='LP',
            name='crv3pool', decimals=18,
        )
    lp, protocol = transfer.asset, None if user_pool else CPT_CURVE
    _store(database, [
        *_operation(DECEMBER, [(A_DAI, '100')], '10', lp=lp, protocol=protocol),
        transfer,
        *_operation(JANUARY, [(A_DAI, '300')], '10', lp=lp, protocol=protocol),
        *_operation(APRIL, [(A_DAI, '310')], '10', lp=lp, protocol=protocol, exit_pool=True),
    ])
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == []
    event, = _generated(database)
    assert (event.asset, event.amount, event.event_type) == (A_EUR, 10, HistoryEventType.RECEIVE)


def test_ignored_share_transfer(database: DBHandler, historian: Mock) -> None:
    transfer = _share_transfer(HistoryEventType.SPEND, '10')
    _store(database, [*_round_trip(), transfer])
    with database.user_write() as cursor:
        database.add_to_ignored_action_ids(cursor, [transfer.group_identifier])
    result = process_liquidity_pool_profits(database, historian)
    assert not result.gaps
    event, = _generated(database)
    assert event.amount == 10


@pytest.mark.parametrize('method', ['value', 'token'])
@pytest.mark.parametrize('event_type', [HistoryEventType.TRANSFER, HistoryEventType.SPEND])
def test_internal_share_transfer(
        database: DBHandler, historian: Mock, method: str, event_type: HistoryEventType,
) -> None:
    _method(database, method)
    with database.user_write() as cursor:
        cursor.executemany('INSERT OR IGNORE INTO blockchain_accounts VALUES (?, ?)', [
            (SupportedBlockchain.GNOSIS.value, address) for address in (TEST_ADDR1, TEST_ADDR2)
        ])
    recipient_exit = _operation(APRIL, [(A_DAI, '45')], '4', exit_pool=True)
    for leg in recipient_exit:
        leg.location_label = TEST_ADDR2
    transfer = _share_transfer(event_type, '4')
    events = [*_operation(DECEMBER, [(A_DAI, '100')], '10'), transfer]
    if event_type == HistoryEventType.SPEND:
        receive = _share_transfer(HistoryEventType.RECEIVE, '4')
        receive.tx_ref, receive.group_identifier = transfer.tx_ref, transfer.group_identifier
        receive.location_label, receive.address = TEST_ADDR2, TEST_ADDR1
        receive.sequence_index = 1
        events.append(receive)
    _store(database, [
        *events, *_operation(JANUARY, [(A_DAI, '62')], '6', exit_pool=True), *recipient_exit,
    ])
    historian.query_historical_price.return_value = FVal(2)
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == []
    sender, recipient = _generated(database)
    assert (sender.location_label, recipient.location_label) == (TEST_ADDR1, TEST_ADDR2)
    assert (sender.amount, recipient.amount) == ((4, 10) if method == 'value' else (2, 5))


def test_value_receipt_permutations(database: DBHandler, historian: Mock) -> None:
    _method(database, 'value')
    historian.query_historical_price.return_value = FVal(1) / 3
    for index, tokens in enumerate(permutations([(A_ETH, '1'), (A_DAI, '2'), (A_USDC, '3')])):
        _store(database, [
            *_operation(DECEMBER + index * 2000, [(A_EUR, '1')], '10'),
            *_operation(DECEMBER + index * 2000 + 1000, list(tokens), '10', exit_pool=True),
        ])
    result = process_liquidity_pool_profits(database, historian)
    assert not result.gaps
    assert len(result.generated_events) == 6
    assert len({event.amount.num.as_tuple() for event in result.generated_events}) == 1


def test_unmatched_warning_without_adjustment(database: DBHandler, historian: Mock) -> None:
    _method(database, 'token')
    _store(database, [
        *_operation(DECEMBER, [(A_DAI, '100')], '10'),
        *_operation(APRIL, [(A_USDC, '105')], '10', exit_pool=True),
    ])
    with patch.object(database.msg_aggregator, 'add_warning') as warn:
        result = process_liquidity_pool_profits(
            database, historian, msg_aggregator=database.msg_aggregator,
        )
    assert not result.generated_events
    warn.assert_called_once()
    message = warn.call_args.args[0]
    assert f'-100 {A_DAI.identifier}' in message
    assert f'+105 {A_USDC.identifier}' in message


def test_scoped_replacement(database: DBHandler, historian: Mock) -> None:
    _method(database, 'value')
    manual = _round_trip()[0]
    manual.event_type, manual.event_subtype = HistoryEventType.RECEIVE, HistoryEventSubType.REWARD
    manual.extra_data = {'lp_profit': {'protocol': CPT_CURVE}}
    _store(database, [
        *_round_trip(), *_round_trip(CPT_BALANCER_V2), manual,
        *_operation(JANUARY, [(A_ETH, '5')], '5', lp=A_USDC),
        *_operation(APRIL, [(A_ETH, '6')], '5', lp=A_USDC, exit_pool=True),
    ])
    process_liquidity_pool_profits(database, historian)
    original = _generated(database)
    assert len(original) == 3
    customized, = [e for e in original if e.amount == 1]
    balancer, = [e for e in original if e.counterparty == CPT_BALANCER_V2]
    _method(database, 'token')
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES(?, ?, ?)',
            (customized.identifier, HISTORY_MAPPING_KEY_STATE,
             HistoryMappingState.CUSTOMIZED.serialize_for_db()),
        )
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?, ?)',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
             DBCacheStatic.STALE_BALANCES_FROM_TS.value,
             DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value),
        )
    result = process_liquidity_pool_profits(database, historian, protocol=CPT_CURVE)
    changed, = result.generated_events
    assert (changed.asset, changed.amount) == (A_DAI, 10)
    assert changed.extra_data is not None
    assert changed.extra_data['lp_profit']['method'] == 'token'
    assert sorted(_generated(database), key=lambda e: e.identifier or 0) == sorted(
        [changed, customized, balancer], key=lambda e: e.identifier or 0,
    )
    with database.conn.read_ctx() as cursor:
        assert lp_profit_processing_due(cursor)
        assert database.get_static_caches(cursor, (
            DBCacheStatic.STALE_BALANCES_FROM_TS, DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
            DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        )) == (None, None, str(APRIL))
        assert cursor.execute(
            'SELECT amount FROM history_events WHERE group_identifier=?',
            (manual.group_identifier,),
        ).fetchone() == ('100',)


def test_user_pool(database: DBHandler, historian: Mock) -> None:
    lp = get_or_create_evm_token(
        userdb=database, chain_id=ChainID.GNOSIS, evm_address=POOL, symbol='LP',
        name='crv3pool', decimals=18,
    )
    _store(database, [*_round_trip(None, lp), *_round_trip()])
    curve, = process_liquidity_pool_profits(database, historian).generated_events
    pools = DBLiquidityPools(database)
    pools.add_pool(ChainID.GNOSIS, POOL)
    result = process_liquidity_pool_profits(
        database, historian, chain_id=ChainID.GNOSIS, pool_address=POOL,
    )
    event, = result.generated_events
    assert event.amount == 10
    assert event.extra_data is not None
    assert event.extra_data['lp_profit']['protocol'] == f'user_pool:100:{POOL}'
    with database.conn.read_ctx() as cursor:
        assert lp_profit_processing_due(cursor)
    assert curve in _generated(database)
    pools.remove_pool(ChainID.GNOSIS, POOL)
    process_liquidity_pool_profits(database, historian)
    assert _generated(database) == [curve]


@pytest.mark.parametrize('missing', ['entry', 'exit'])
def test_missing_price(database: DBHandler, historian: Mock, missing: str) -> None:
    _store(database, _round_trip())
    historian.query_historical_price.side_effect = (
        [ZERO] if missing == 'entry'
        else [ONE, NoPriceForGivenTimestamp(A_DAI, A_EUR, Timestamp(APRIL // 1000))]
    )
    result = process_liquidity_pool_profits(database, historian)
    assert [gap.reason for gap in result.gaps] == ['missing_price']
    assert _generated(database) == []


@pytest.mark.parametrize('shares', [0, 5])
def test_unmatched_shares(database: DBHandler, historian: Mock, shares: int) -> None:
    events = _operation(APRIL, [(A_DAI, '110')], '10', exit_pool=True)
    if shares:
        events.extend(_operation(DECEMBER, [(A_DAI, '50')], str(shares)))
    _store(database, events)
    result = process_liquidity_pool_profits(database, historian)
    gap, = result.gaps
    assert (gap.reason, gap.unmatched_shares) == ('unmatched_shares', 10 - shares)
    assert [e.amount for e in _generated(database)] == ([5] if shares else [])


def test_virtual_curve_gauge(database: DBHandler, historian: Mock) -> None:
    deposit, _, withdrawal, _ = _round_trip()
    deposit.event_subtype = HistoryEventSubType.DEPOSIT_TO_PROTOCOL
    withdrawal.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
    _store(database, [deposit, withdrawal])
    DBLiquidityPools(database).add_pool(ChainID.GNOSIS, POOL)
    result = process_liquidity_pool_profits(database, historian)
    assert result.gaps == [] and _generated(database) == []
    historian.query_historical_price.assert_not_called()


def test_proportional_hybrid_and_operation_isolation(database: DBHandler, historian: Mock) -> None:
    _method(database, 'hybrid')
    events = []
    for timestamp, exiting in ((DECEMBER, False), (APRIL, True)):
        tx = str(make_evm_tx_hash())
        first = _operation(
            timestamp, [(A_DAI, '55' if exiting else '50'), (A_DAI, '55' if exiting else '50'),
                        (A_USDC, '22' if exiting else '20')],
            '10', exit_pool=exiting, tx=tx, log=4,
        )
        second = _operation(
            timestamp, [(A_DAI, '9' if exiting else '10')], '1',
            exit_pool=exiting, lp=A_ETH, tx=tx, log=6,
        )
        for leg in second:
            leg.sequence_index += len(first)
        events.extend([*first, *second])
    _store(database, events)
    result = process_liquidity_pool_profits(database, historian)
    assert not result.gaps
    actual = set()
    for event in _generated(database):
        assert event.extra_data is not None
        data = event.extra_data['lp_profit']
        assert data['resolved_mode'] == 'token'
        actual.add((data['operation_id'], event.asset.identifier, event.amount))
    assert actual == {
        ('log:4', A_DAI.identifier, FVal(10)), ('log:4', A_USDC.identifier, FVal(2)),
        ('log:6', A_DAI.identifier, ONE),
    }


def test_hybrid_tolerance() -> None:
    deposited = {'a': ONE, 'b': FVal(1000)}
    assert is_token_mode_comparable(deposited, {'a': ONE, 'b': FVal(950)}, frozenset())
    assert not is_token_mode_comparable(deposited, {'a': ONE, 'b': FVal(949)}, frozenset())
    assert not is_token_mode_comparable(deposited, deposited, frozenset({'b'}))
    assert not is_token_mode_comparable({}, {}, frozenset())


def test_ignored_exit_and_other_owner(database: DBHandler, historian: Mock) -> None:
    events = _round_trip()
    other = _operation(JANUARY, [(A_DAI, '100')], '2', exit_pool=True)
    for event in other:
        event.location_label = TEST_ADDR2
    _store(database, [*events, *other])
    with database.user_write() as cursor:
        database.add_to_ignored_action_ids(cursor, [events[-1].group_identifier])
    result = process_liquidity_pool_profits(database, historian)
    assert [gap.group_identifier for gap in result.gaps] == [other[0].group_identifier]
    assert not _generated(database)


@pytest.mark.parametrize('cost_only', [True, False])
def test_concurrent_invalidation(database: DBHandler, historian: Mock, cost_only: bool) -> None:
    _store(database, _round_trip())
    with (
        patch('rotkehlchen.tasks.liquidity_pool_profit.checkpoint') as checkpoint,
        database.user_write() as cursor,
    ):
        if cost_only:
            checkpoint.side_effect = lambda: mark_stale_from_ts(
                cursor, from_ts=DECEMBER, include_balances=False,
            )
        else:
            checkpoint.side_effect = lambda: mark_lp_profit_stale(cursor)
        result = process_liquidity_pool_profits(database, historian)
        assert lp_profit_processing_due(cursor)
    assert [gap.reason for gap in result.gaps] == ['concurrent_invalidation']
    assert _generated(database) == []


def test_lp_task_manager(task_manager: TaskManager, historian: Mock) -> None:
    with (
        patch('rotkehlchen.tasks.manager.PriceHistorian', return_value=historian),
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as spawn,
    ):
        assert task_manager.trigger_liquidity_pool_profit_processing(protocol=CPT_CURVE)
        kwargs = spawn.call_args.kwargs
        assert kwargs['method'] == task_manager._run_liquidity_pool_profits
        assert kwargs['protocol'] == CPT_CURVE
        assert task_manager.trigger_liquidity_pool_profit_processing(
            chain_id=ChainID.GNOSIS, pool_address=POOL,
        )
        assert spawn.call_args.kwargs['pool_address'] == POOL
        assert spawn.call_args.kwargs['chain_id'] == ChainID.GNOSIS
        with task_manager.database.user_write() as cursor:
            mark_lp_profit_stale(cursor)
            task_manager.database.set_settings(cursor, ModifiableDBSettings(
                auto_create_profit_events=True,
            ))
        assert task_manager._maybe_process_liquidity_pool_profits() == [spawn.return_value]
        assert spawn.call_args.kwargs['protocol'] is None
        process_liquidity_pool_profits(task_manager.database, historian)
        assert task_manager._maybe_process_liquidity_pool_profits() is None


def test_method_change_and_mixed_decoder_history(database: DBHandler, historian: Mock) -> None:
    joining = _operation(
        DECEMBER, [(A_DAI, '100'), (A_USDC, '200')], '10', protocol=CPT_BALANCER_V2,
    )
    exiting = _operation(
        APRIL, [(A_DAI, '110'), (A_USDC, '220')], '10',
        protocol=CPT_BALANCER_V2, exit_pool=True, log=5,
    )
    for event in exiting:
        assert event.extra_data is not None
        event.extra_data['lp_operation']['pool_id'] = 'balancer-pool'
    _store(database, [*joining, *exiting])
    for method, expected in (
        ('value', {A_EUR.identifier: 30}),
        ('token', {A_DAI.identifier: 10, A_USDC.identifier: 20}),
        ('hybrid', {A_DAI.identifier: 10, A_USDC.identifier: 20}),
        ('value', {A_EUR.identifier: 30}),
    ):
        _method(database, method)
        result = process_liquidity_pool_profits(database, historian)
        assert not result.gaps
        events = _generated(database)
        assert len(events) == len(expected)
        assert {event.asset.identifier: event.amount for event in events} == expected
        for event in events:
            assert Bucket.from_event(event) == []
            assert event.extra_data is not None
            assert event.extra_data['lp_profit']['pool_id'] == 'balancer-pool'
            assert event.extra_data['lp_profit']['method'] == method
        before = database.conn.total_changes
        process_liquidity_pool_profits(database, historian)
        assert database.conn.total_changes == before


@pytest.mark.parametrize('method', ['token', 'hybrid'])
def test_rebasing_underlying(database: DBHandler, historian: Mock, method: str) -> None:
    _method(database, method)
    _store(database, _round_trip())
    with patch(
        'rotkehlchen.tasks.liquidity_pool_profit.GlobalDBHandler.get_asset_ids_with_flag',
        return_value=frozenset({A_DAI.identifier}),
    ):
        result = process_liquidity_pool_profits(database, historian)
    if method == 'token':
        assert not _generated(database)
        assert list(result.unmatched_exposures.values()) == [{A_DAI.identifier: 10}]
    else:
        event, = _generated(database)
        assert (event.asset, event.amount) == (A_EUR, 10)


def test_periodic_lp_task_runs(task_manager: TaskManager, historian: Mock) -> None:
    database = task_manager.database
    _store(database, _round_trip())
    with (
        patch('rotkehlchen.tasks.manager.PriceHistorian', return_value=historian),
        patch.object(task_manager, '_spawn_historical_balance_processing') as balances,
    ):
        with database.conn.read_ctx() as cursor:
            assert not database.get_settings(cursor).auto_create_profit_events
            assert lp_profit_processing_due(cursor)
        assert task_manager._maybe_process_liquidity_pool_profits() is None
        assert task_manager._maybe_process_historical_balances() is balances.return_value
        assert task_manager.trigger_liquidity_pool_profit_processing()
        for manual in task_manager.task_supervisor.running_tasks(LP_PROFIT_TASK_ID):
            manual.join(timeout=10)
            assert manual.dead
        assert len(_generated(database)) == 1
        with database.user_write() as cursor:
            database.set_settings(cursor, ModifiableDBSettings(
                auto_create_profit_events=True,
                lp_profit_calculation_method=LiquidityPoolProfitCalculationMethod.TOKEN,
            ))
            assert lp_profit_processing_due(cursor)
        balances.reset_mock()
        assert task_manager._maybe_process_historical_balances() is None
        balances.assert_not_called()
        tasks = task_manager._maybe_process_liquidity_pool_profits()
        assert tasks is not None
        task, = tasks
        task.join(timeout=10)
        assert task.dead
        assert task.get().generated_events == _generated(task_manager.database)
        assert task_manager._maybe_process_liquidity_pool_profits() is None
        with database.conn.read_ctx() as cursor:
            assert not lp_profit_processing_due(cursor)
        with patch.object(
            task_manager.task_supervisor, 'has_task',
            side_effect=lambda name: name == LP_PROFIT_TASK_ID,
        ):
            assert task_manager._maybe_process_historical_balances() is None
            balances.assert_not_called()
        assert task_manager._maybe_process_historical_balances() is balances.return_value
    event, = _generated(database)
    assert (event.asset, event.amount) == (A_DAI, 10)


@pytest.mark.parametrize(('treatment', 'taxable', 'exit_pnl', 'total_after_sale_pnl'), [
    (TxAccountingTreatment.SWAP, True, '10', '10'),
    (TxAccountingTreatment.BASIS_TRANSFER, False, '0', '10'),
    (TxAccountingTreatment.LIQUIDITY_POOL, False, '0', '10'),
    (None, False, '10', '10'),
])
def test_end_to_end_lp_profit_cost_basis_and_wallet_invariance(
        database: DBHandler,
        historian: Mock,
        treatment: TxAccountingTreatment | None,
        taxable: bool,
        exit_pnl: str,
        total_after_sale_pnl: str,
) -> None:
    """Generated LP profit events integrate with historical balances and cost basis without
    double-counting gains (at exit OR on subsequent sale) or altering wallet balances."""
    from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
    from rotkehlchen.balances.historical import HistoricalBalancesManager
    from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery, HistoryEventFilterQuery
    from rotkehlchen.tasks.historical_balances import process_historical_balances
    from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
    from rotkehlchen.types import CostBasisMethod

    for etype, esubtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database=database,
            event_type=etype,
            event_subtype=esubtype,
            counterparty=CPT_CURVE,
            taxable=taxable,
            accounting_treatment=treatment,
        )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        taxable=True,
    )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=False,
    )

    seed = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(DECEMBER - 1000),
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_DAI,
        amount=FVal(100),
        location_label=TEST_ADDR1,
    )
    _store(database, [seed, *_round_trip()])

    wallet_snapshots = []
    hb = HistoricalBalancesManager(database)
    for method in ('value', 'token', 'hybrid'):
        _method(database, method)
        result = process_liquidity_pool_profits(database, historian)
        assert not result.gaps
        assert len(_generated(database)) == 1
        assert process_historical_balances(database, database.msg_aggregator) is True
        processing_required, balances = hb.get_balances(
            filter_query=HistoricalBalancesFilterQuery.make(
                timestamp=Timestamp(APRIL // 1000 + 60),
            ),
        )
        assert processing_required is False
        wallet_snapshots.append(balances)

    # Wallet token quantities must be completely invariant to lp_profit_calculation_method!
    assert wallet_snapshots[0] == wallet_snapshots[1] == wallet_snapshots[2]

    sale_ts_ms = TimestampMS(APRIL + 60_000)
    price_map = {
        (A_DAI, Timestamp((DECEMBER - 1000) // 1000)): FVal(1),
        (A_DAI, Timestamp(DECEMBER // 1000)): FVal(1),
        (A_DAI, Timestamp(APRIL // 1000)): FVal(1),
        (A_DAI, Timestamp(sale_ts_ms // 1000)): FVal(1),
    }
    run_cost_basis(
        database=database,
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=taxable,
        taxfree_after_period=-1,
        price_map=price_map,
    )
    summary_before_sale = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary_before_sale['totals']['total_pnl'] == exit_pnl

    # Selling all 110 redeemed DAI for EUR 110 must yield EUR 10 total realized PnL across
    # exit + sale under EVERY treatment (zero double taxation, zero vanishing gain).
    sale = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=sale_ts_ms,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_DAI,
        amount=FVal(110),
        location_label=TEST_ADDR1,
    )
    run_cost_basis(
        database=database,
        events=[sale],
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=taxable,
        taxfree_after_period=-1,
        price_map=price_map,
    )
    summary_after_sale = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary_after_sale['totals']['total_pnl'] == total_after_sale_pnl


def test_incomplete_exit_withholds_adjustment_and_consumes_shares(
        database: DBHandler,
        historian: Mock,
) -> None:
    """Incomplete Balancer exits must not fabricate losses or leave burned shares reusable."""
    _method(database, 'value')
    join = _operation(DECEMBER, [(A_DAI, '100')], '10', log=1)
    incomplete_exit = _operation(APRIL, [(A_DAI, '60')], '10', exit_pool=True, log=2)
    for leg in incomplete_exit:
        assert leg.extra_data is not None
        leg.extra_data['lp_operation']['incomplete'] = True
    _store(database, [*join, *incomplete_exit])
    result = process_liquidity_pool_profits(database, historian)
    assert [(gap.reason, gap.operation_id) for gap in result.gaps] == [
        ('incomplete_operation', 'log:2'),
    ]
    assert result.generated_events == []
    assert _generated(database) == []


def test_partial_incomplete_burn_followed_by_complete_exit(
        database: DBHandler,
        historian: Mock,
) -> None:
    """A partial incomplete burn consumes its shares so subsequent exits cannot reuse them."""
    _method(database, 'value')
    join = _operation(DECEMBER, [(A_DAI, '100')], '10', log=1)
    partial_incomplete = _operation(APRIL, [(A_DAI, '20')], '4', exit_pool=True, log=2)
    for leg in partial_incomplete:
        assert leg.extra_data is not None
        leg.extra_data['lp_operation']['incomplete'] = True
    complete_exit = _operation(APRIL + 1000, [(A_DAI, '75')], '6', exit_pool=True, log=3)
    over_burn = _operation(APRIL + 2000, [(A_DAI, '20')], '2', exit_pool=True, log=4)
    _store(database, [*join, *partial_incomplete, *complete_exit, *over_burn])
    result = process_liquidity_pool_profits(database, historian)
    assert [(gap.reason, gap.operation_id, gap.unmatched_shares) for gap in result.gaps] == [
        ('incomplete_operation', 'log:2', ZERO),
        ('unmatched_shares', 'log:4', FVal(2)),
    ]
    event, = result.generated_events
    assert event.event_type == HistoryEventType.RECEIVE
    assert event.amount == FVal(15)
    assert event.extra_data is not None
    assert event.extra_data['lp_profit']['operation_id'] == 'log:3'


def test_token_mode_skips_price_queries_during_oracle_outage(
        task_manager: TaskManager,
        historian: Mock,
) -> None:
    """Token mode must not query entry prices or stall scheduling during an oracle outage."""
    database = task_manager.database
    _store(database, _round_trip())
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            auto_create_profit_events=True,
            lp_profit_calculation_method=LiquidityPoolProfitCalculationMethod.TOKEN,
        ))
    historian.query_historical_price.side_effect = RemoteError(cause=FailureCause.NETWORK)
    with (
        patch('rotkehlchen.tasks.manager.PriceHistorian', return_value=historian),
        patch.object(task_manager, '_spawn_historical_balance_processing') as balances,
    ):
        tasks = task_manager._maybe_process_liquidity_pool_profits()
        assert tasks is not None
        task, = tasks
        task.join(timeout=10)
        assert task.dead
        result = task.get()
        assert not result.gaps
        assert len(result.generated_events) == 1
        assert (result.generated_events[0].asset, result.generated_events[0].amount) == (A_DAI, 10)
        historian.query_historical_price.assert_not_called()
        assert task_manager._maybe_process_historical_balances() is balances.return_value


def test_value_mode_price_outage_backs_off_and_unblocks_balances(
        task_manager: TaskManager,
        historian: Mock,
) -> None:
    """Value-mode price outages preserve adjustments, back off retries, and unblock balances."""
    database = task_manager.database
    _store(database, _round_trip())
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            auto_create_profit_events=True,
            lp_profit_calculation_method=LiquidityPoolProfitCalculationMethod.VALUE,
        ))
    original, = process_liquidity_pool_profits(database, historian).generated_events
    with database.user_write() as cursor:
        mark_lp_profit_stale(cursor)

    now = Timestamp(1_750_000_000)
    historian.query_historical_price.side_effect = RemoteError(cause=FailureCause.NETWORK)
    with (
        patch('rotkehlchen.tasks.manager.PriceHistorian', return_value=historian),
        patch('rotkehlchen.tasks.manager.ts_now', side_effect=lambda: now),
        patch.object(task_manager, '_spawn_historical_balance_processing') as balances,
    ):
        tasks = task_manager._maybe_process_liquidity_pool_profits()
        assert tasks is not None
        task, = tasks
        task.join(timeout=10)
        assert task.dead
        result = task.get()
        assert [gap.reason for gap in result.gaps] == ['transient_price_failure']
        assert _generated(database) == [original]

        # Backed off: periodic LP retries wait out the cooldown, and balances are NOT blocked.
        assert task_manager._maybe_process_liquidity_pool_profits() is None
        assert task_manager._maybe_process_historical_balances() is balances.return_value

        # After cooldown expires and oracle recovers, retry runs and clears backoff.
        now = Timestamp(now + 10_000)
        historian.query_historical_price.side_effect = None
        historian.query_historical_price.return_value = ONE
        retry_tasks = task_manager._maybe_process_liquidity_pool_profits()
        assert retry_tasks is not None
        retry_task, = retry_tasks
        retry_task.join(timeout=10)
        assert retry_task.dead
        assert not retry_task.get().gaps
        with database.conn.read_ctx() as cursor:
            assert not lp_profit_processing_due(cursor)


def test_user_pool_with_separate_share_contract(
        database: DBHandler,
        historian: Mock,
) -> None:
    """A user-marked pool with a separate share token contract produces normal LP profit."""
    from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
    from rotkehlchen.tests.utils.factories import make_evm_address

    share_address = make_evm_address()
    share_token = get_or_create_evm_token(
        userdb=database,
        chain_id=ChainID.GNOSIS,
        evm_address=share_address,
        symbol='SHARES',
        name='Separate Share Token',
        decimals=18,
    )
    join_tx, exit_tx = make_evm_tx_hash(), make_evm_tx_hash()
    _store(database, [
        EvmEvent(
            tx_ref=join_tx, sequence_index=0, timestamp=TimestampMS(DECEMBER),
            location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=POOL,
            asset=A_DAI, amount=FVal(100),
            event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.NONE,
        ),
        EvmEvent(
            tx_ref=join_tx, sequence_index=1, timestamp=TimestampMS(DECEMBER),
            location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=ZERO_ADDRESS,
            asset=share_token, amount=FVal(10),
            event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.NONE,
        ),
        EvmEvent(
            tx_ref=exit_tx, sequence_index=0, timestamp=TimestampMS(APRIL),
            location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=ZERO_ADDRESS,
            asset=share_token, amount=FVal(10),
            event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.NONE,
        ),
        EvmEvent(
            tx_ref=exit_tx, sequence_index=1, timestamp=TimestampMS(APRIL),
            location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=POOL,
            asset=A_DAI, amount=FVal(110),
            event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.NONE,
        ),
    ])
    DBLiquidityPools(database).add_pool(
        ChainID.GNOSIS, POOL, lp_token_address=share_address,
    )
    result = process_liquidity_pool_profits(database, historian)
    assert not result.gaps
    event, = result.generated_events
    assert event.event_type == HistoryEventType.RECEIVE
    assert event.amount == FVal(10)
    assert event.extra_data is not None
    assert event.extra_data['lp_profit']['protocol'] == f'user_pool:100:{POOL}'


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('sold', [4, 10])
def test_sold_and_repurchased_shares(
        database: DBHandler, historian: Mock, multi: bool, sold: int,
) -> None:
    """Buying shares back does not restore the entry history of a previous deposit."""
    from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent

    _method(database, 'token')
    _store(database, [
        *_round_trip(),
        *[EvmSwapEvent(
            tx_ref=make_evm_tx_hash(), sequence_index=0, timestamp=TimestampMS(JANUARY + index),
            location=LOCATION_GNOSIS, location_label=TEST_ADDR1, address=TEST_ADDR2,
            asset=A_WETH, amount=FVal(sold),
            event_type=HistoryEventType.MULTI_TRADE if multi else HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.RECEIVE if index else HistoryEventSubType.SPEND,
        ) for index in (0, 1)],
    ])
    result = process_liquidity_pool_profits(database, historian)
    assert [(gap.reason, gap.unmatched_shares) for gap in result.gaps] == [
        ('unmatched_shares', FVal(sold)),
    ]
    assert [(event.asset, event.amount) for event in _generated(database)] == (
        [] if sold == 10 else [(A_DAI, FVal(6))]
    )


@pytest.mark.parametrize('reverse_hashes', [False, True])
@pytest.mark.parametrize('ordering', [
    'blocks', 'logs', 'nonce', 'unknown', 'edited', 'placeholder',
])
def test_same_block_lp_order(
        database: DBHandler, historian: Mock, reverse_hashes: bool, ordering: str,
) -> None:
    """The burn consumes the minted lot even when its hash sorts first."""
    from dataclasses import replace

    from rotkehlchen.db.evmtx import DBEvmTx
    from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
    from rotkehlchen.tests.utils.factories import make_ethereum_transaction

    _method(database, 'token')
    low, high = '0x' + '11' * 32, '0x' + 'ff' * 32
    join_tx, exit_tx = (high, low) if reverse_hashes else (low, high)
    join = _operation(JANUARY, [(A_DAI, '100')], '10', tx=join_tx)
    exit_legs = _operation(JANUARY, [(A_DAI, '110')], '10', tx=exit_tx, exit_pool=True)
    seed = _share_transfer(HistoryEventType.RECEIVE, '100')
    seed.asset = A_DAI
    _store(database, [seed, *exit_legs, *join])
    if ordering != 'unknown':
        evmtx = DBEvmTx(database)
        with database.user_write() as cursor:
            for index, event in enumerate((join[0], exit_legs[0])):
                tx = replace(
                    make_ethereum_transaction(
                        event.tx_ref,
                        Timestamp(JANUARY // 1000 + (index if ordering == 'edited' else 0)),
                    ),
                    chain_id=ChainID.GNOSIS,
                    block_number=(
                        index if ordering == 'placeholder' else
                        123 + (index if ordering in ('blocks', 'edited') else 0)
                    ),
                    from_address=TEST_ADDR1 if ordering == 'nonce' or index == 0 else TEST_ADDR2,
                    nonce=index if ordering == 'nonce' else 0,
                )
                evmtx.add_transactions(cursor, [tx], relevant_address=TEST_ADDR1)
                if ordering == 'logs':
                    evmtx.add_or_ignore_receipt_data(cursor, ChainID.GNOSIS, {
                        'transactionHash': str(tx.tx_hash), 'contractAddress': None,
                        'logs': [{
                            'logIndex': index * 5, 'data': '0x', 'topics': [], 'address': POOL,
                        }],
                    })

    result = process_liquidity_pool_profits(database, historian)
    if ordering in ('unknown', 'edited', 'placeholder'):
        assert [(event.asset, event.amount) for event in _generated(database)] == []
        assert {gap.reason for gap in result.gaps} == {'ambiguous_transaction_order'}
        with patch.object(database.msg_aggregator, 'add_warning') as warn:
            run_cost_basis(database, price_map={(A_DAI, Timestamp(seed.timestamp // 1000)): 1})
        assert 'Could not verify the transaction order' in warn.call_args.args[0]
        assert join_tx in warn.call_args.args[0] and exit_tx in warn.call_args.args[0]
        return

    assert not result.gaps
    assert [(event.asset, event.amount) for event in _generated(database)] == [(A_DAI, FVal(10))]
    for etype, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database=database, event_type=etype, event_subtype=subtype, counterparty=CPT_CURVE,
            taxable=False, accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    run_cost_basis(database, price_map={(A_DAI, Timestamp(seed.timestamp // 1000)): 1})
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed FROM event_cost_basis WHERE asset=? AND direction='spend'",
            (A_WETH.identifier,),
        ).fetchone() == ('100',)
