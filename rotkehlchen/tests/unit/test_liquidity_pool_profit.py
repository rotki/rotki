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
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools, mark_lp_profit_stale
from rotkehlchen.db.settings import ModifiableDBSettings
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
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.tasks.manager import TaskManager

pytestmark = pytest.mark.accounting_update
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
    historian.query_historical_price.side_effect = [ZERO] if missing == 'entry' else [ONE, None]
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


def test_concurrent_invalidation(database: DBHandler, historian: Mock) -> None:
    _store(database, _round_trip())
    with (
        patch('rotkehlchen.tasks.liquidity_pool_profit.checkpoint') as checkpoint,
        database.user_write() as cursor,
    ):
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
        assert kwargs['method'] is process_liquidity_pool_profits
        assert kwargs['protocol'] == CPT_CURVE
        assert kwargs['database'] is task_manager.database
        assert task_manager.trigger_liquidity_pool_profit_processing(
            chain_id=ChainID.GNOSIS, pool_address=POOL,
        )
        assert spawn.call_args.kwargs['pool_address'] == POOL
        assert spawn.call_args.kwargs['chain_id'] == ChainID.GNOSIS
        with task_manager.database.user_write() as cursor:
            mark_lp_profit_stale(cursor)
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
    _store(task_manager.database, _round_trip())
    with patch('rotkehlchen.tasks.manager.PriceHistorian', return_value=historian):
        tasks = task_manager._maybe_process_liquidity_pool_profits()
        assert tasks is not None
        task, = tasks
        task.join(timeout=10)
        assert task.dead
        assert task.get().generated_events == _generated(task_manager.database)
        assert task_manager._maybe_process_liquidity_pool_profits() is None
    event, = _generated(task_manager.database)
    assert event.amount == 10


@pytest.mark.parametrize(('treatment', 'taxable', 'expected_pnl'), [
    (TxAccountingTreatment.SWAP, True, '10'),
    (TxAccountingTreatment.BASIS_TRANSFER, False, '10'),
    (TxAccountingTreatment.LIQUIDITY_POOL, False, '10'),
])
def test_end_to_end_lp_profit_cost_basis_and_wallet_invariance(
        database: DBHandler,
        historian: Mock,
        treatment: TxAccountingTreatment,
        taxable: bool,
        expected_pnl: str,
) -> None:
    """Generated LP profit events integrate with historical balances and cost basis without
    double-counting gains or altering wallet token balances across setting changes."""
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

    # Cost basis + PnL summary must book the EUR 10 gain ONCE, never twice.
    price_map = {
        (A_DAI, Timestamp((DECEMBER - 1000) // 1000)): FVal(1),
        (A_DAI, Timestamp(DECEMBER // 1000)): FVal(1),
        (A_DAI, Timestamp(APRIL // 1000)): FVal(1),
    }
    run_cost_basis(
        database=database,
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=taxable,
        taxfree_after_period=-1,
        price_map=price_map,
    )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == expected_pnl
