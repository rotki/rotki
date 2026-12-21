import json
from typing import TYPE_CHECKING, Final

import pytest
from eth_utils import to_checksum_address

from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.accounting_rules import DBAccountingRules, query_missing_accounting_rules
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    LP_PROFIT_EXTRA_DATA_KEY,
    LP_PROFIT_STALE_FLAG,
    HistoryMappingState,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.liquidity_pools import DBLiquidityPools
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE
from rotkehlchen.tests.utils.factories import make_ethereum_event, make_evm_address
from rotkehlchen.tests.utils.history_base_entry import store_and_retrieve_events
from rotkehlchen.types import (
    ChainID,
    LiquidityPoolProfitCalculationMethod,
    TimestampMS,
)

if TYPE_CHECKING:
    from rotkehlchen.accounting.accountant import Accountant
    from rotkehlchen.db.dbhandler import DBHandler

POOL: Final = to_checksum_address('0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c')


def test_accounting_treatment_storage() -> None:
    for treatment, char in (
        (TxAccountingTreatment.SWAP, 'A'),
        (TxAccountingTreatment.BASIS_TRANSFER, 'B'),
        (TxAccountingTreatment.LIQUIDITY_POOL, 'L'),
    ):
        assert treatment.serialize_for_db() == char
        assert TxAccountingTreatment.deserialize_from_db(char) == treatment
        assert TxAccountingTreatment.deserialize(treatment.serialize()) == treatment


@pytest.mark.parametrize('accountant_without_rules', [True])
@pytest.mark.parametrize('use_dummy_pot', [True])
def test_lp_rule_does_not_consume_unrelated_event(
        database: DBHandler,
        accountant: Accountant,
) -> None:
    deposit = make_ethereum_event(
        index=0,
        asset=A_ETH,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
        counterparty='test-pool',
    )
    unrelated = make_ethereum_event(
        index=1, tx_ref=deposit.tx_ref, asset=A_ETH, event_type=HistoryEventType.SPEND,
    )
    DBAccountingRules(database).add_accounting_rule(
        event_type=deposit.event_type,
        event_subtype=deposit.event_subtype,
        counterparty=deposit.counterparty,
        rule=BaseEventSettings(
            taxable=False,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.LIQUIDITY_POOL,
        ),
        links={},
    )
    assert query_missing_accounting_rules(
        db=database,
        accountant=accountant,
        pot_factory=lambda: accountant.pots[0],
        events=store_and_retrieve_events([deposit, unrelated], database),
    ) == [EventAccountingRuleStatus.HAS_RULE, EventAccountingRuleStatus.NOT_PROCESSED]


@pytest.fixture(name='pools')
def fixture_pools(database: DBHandler) -> DBLiquidityPools:
    # The fixture's initial accounting rules already invalidated cost basis from zero.
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    return DBLiquidityPools(database)


def test_user_liquidity_pools(database: DBHandler, pools: DBLiquidityPools) -> None:
    lower = string_to_evm_address(str(POOL).lower())
    assert pools.get_pools() == []
    with pytest.raises(InputError, match='Invalid pool address'):
        pools.add_pool(ChainID.ETHEREUM, string_to_evm_address('invalid'))

    eth = pools.add_pool(ChainID.ETHEREUM, lower, 'ETH pool')
    assert eth.address == POOL
    assert eth.label == 'ETH pool'
    with pytest.raises(InputError, match='already exists'):
        pools.add_pool(ChainID.ETHEREUM, POOL)

    base = pools.add_pool(ChainID.BASE, POOL)
    assert base.label is None
    assert pools.get_pools() == [eth, base]
    with database.conn.read_ctx() as cursor:
        assert pools.get_pools(cursor, ChainID.BASE) == [base]
        assert pools.get_pool_addresses(cursor) == {(1, POOL), (8453, POOL)}
        assert pools.is_user_pool(ChainID.ETHEREUM, lower, cursor)

    assert pools.remove_pool(ChainID.ETHEREUM, lower)
    assert not pools.is_user_pool(ChainID.ETHEREUM, POOL)
    assert pools.get_pool_addresses() == {(8453, POOL)}
    with pytest.raises(InputError, match='not found'):
        pools.remove_pool(ChainID.ETHEREUM, POOL)

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) is None
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (LP_PROFIT_STALE_FLAG,),
        ).fetchone() is None


def test_pool_invalidation_by_chain_and_address(
        database: DBHandler,
        pools: DBLiquidityPools,
) -> None:
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for index, timestamp in enumerate((1000, 2000, 5000, 3000)):
            event = make_ethereum_event(
                index=index,
                asset=A_ETH,
                timestamp=TimestampMS(timestamp),
                address=make_evm_address() if index == 0 else POOL,
            )
            if index == 1:
                event.location = LOCATION_BASE
            history.add_history_event(cursor, event, skip_tracking=True)

    for revision in (1, 2):
        if revision == 1:
            pools.add_pool(ChainID.ETHEREUM, POOL)
        else:
            pools.remove_pool(ChainID.ETHEREUM, POOL)

        with database.user_write() as cursor:
            for key in (
                DBCacheStatic.STALE_BALANCES_FROM_TS,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            ):
                assert database.get_static_cache(cursor, key) == '3000'
                cursor.execute('DELETE FROM key_value_cache WHERE name=?', (key.value,))
            assert cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?', (LP_PROFIT_STALE_FLAG,),
            ).fetchone() == (str(revision),)


def test_pool_invalidation_matches_lp_token_asset(
        database: DBHandler,
        pools: DBLiquidityPools,
) -> None:
    """An LP token burn/mint (address=ZERO_ADDRESS) invalidates when its pool is marked."""
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.constants import ZERO_ADDRESS

    history = DBHistoryEvents(database)
    lp_asset = Asset(f'eip155:1/erc20:{POOL}')
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT OR IGNORE INTO assets(identifier) VALUES (?)',
            (lp_asset.identifier,),
        )
        event = make_ethereum_event(
            index=0,
            asset=lp_asset,
            timestamp=TimestampMS(1500),
            address=ZERO_ADDRESS,
        )
        history.add_history_event(cursor, event, skip_tracking=True)

    pools.add_pool(ChainID.ETHEREUM, POOL)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '1500'
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '1500'


def test_pool_with_separate_lp_token_address(
        database: DBHandler,
        pools: DBLiquidityPools,
) -> None:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.constants import ZERO_ADDRESS

    share_address = make_evm_address()
    with pytest.raises(InputError, match='Invalid LP token address'):
        pools.add_pool(
            ChainID.ETHEREUM, POOL, lp_token_address=string_to_evm_address('invalid'),
        )

    history = DBHistoryEvents(database)
    share_asset = Asset(f'eip155:1/erc20:{share_address}')
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT OR IGNORE INTO assets(identifier) VALUES (?)',
            (share_asset.identifier,),
        )
        history.add_history_event(
            cursor,
            make_ethereum_event(
                index=0,
                asset=share_asset,
                timestamp=TimestampMS(2500),
                address=ZERO_ADDRESS,
            ),
            skip_tracking=True,
        )

    pool = pools.add_pool(
        ChainID.ETHEREUM,
        POOL,
        label='Separate share pool',
        lp_token_address=string_to_evm_address(str(share_address).lower()),
    )
    assert pool.lp_token_address == share_address
    assert pool.share_token_address == share_address
    assert pool.lp_token_identifier == share_asset.identifier
    with database.conn.read_ctx() as cursor:
        assert pools.get_pool_share_tokens(cursor) == {(1, POOL): share_address}
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '2500'
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '2500'

    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
            ),
        )
    pools.remove_pool(ChainID.ETHEREUM, POOL)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == '2500'
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '2500'


@pytest.mark.usefixtures('pools')
def test_lp_method_invalidation(database: DBHandler) -> None:
    with database.user_write() as cursor:
        for revision, method in (
            (1, LiquidityPoolProfitCalculationMethod.TOKEN),
            (1, LiquidityPoolProfitCalculationMethod.TOKEN),
            (2, LiquidityPoolProfitCalculationMethod.HYBRID),
        ):
            database.set_settings(
                cursor, ModifiableDBSettings(lp_profit_calculation_method=method),
            )
            assert database.get_settings(cursor).lp_profit_calculation_method == method
            assert cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?', (LP_PROFIT_STALE_FLAG,),
            ).fetchone() == (str(revision),)
            assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '0'
            assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None


def test_edit_preserves_lp_metadata(database: DBHandler) -> None:
    history = DBHistoryEvents(database)
    event = make_ethereum_event(index=1, address=POOL, asset=A_ETH)
    metadata = {'liquidity_pool': True, 'lp_operation': 'deposit', 'lp_profit': {'amount': '1'}}
    event.extra_data = metadata.copy()
    with database.user_write() as cursor:
        event.identifier = history.add_history_event(cursor, event)
        event.extra_data = {'user': 'edited'}
        history.edit_history_event(cursor, event, mapping_state=HistoryMappingState.CUSTOMIZED)
        assert json.loads(cursor.execute(
            'SELECT extra_data FROM history_events WHERE identifier=?', (event.identifier,),
        ).fetchone()[0]) == metadata | {'user': 'edited'}


def test_delete_orphaned_lp_profit_uses_mappings_index(database: DBHandler) -> None:
    """Deleting events must look up orphaned LP adjustments via the mappings index, not a full scan."""  # noqa: E501
    history = DBHistoryEvents(database)
    exit_event = make_ethereum_event(index=0, address=POOL, asset=A_ETH)
    auto_adj = make_ethereum_event(index=1, address=POOL, asset=A_ETH)
    custom_adj = make_ethereum_event(index=2, address=POOL, asset=A_ETH)
    with database.user_write() as cursor:
        exit_id = history.add_history_event(cursor, exit_event)
        assert exit_id is not None
        auto_adj.extra_data = {LP_PROFIT_EXTRA_DATA_KEY: {'exit_event_id': exit_id, 'task_id': 't'}}  # noqa: E501
        custom_adj.extra_data = {LP_PROFIT_EXTRA_DATA_KEY: {'exit_event_id': exit_id, 'task_id': 't'}}  # noqa: E501
        auto_id = history.add_history_event(
            cursor, auto_adj,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.LP_PROFIT_ADJUSTMENT},
        )
        custom_id = history.add_history_event(
            cursor, custom_adj,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.LP_PROFIT_ADJUSTMENT},
        )
        assert auto_id is not None and custom_id is not None
        cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES (?, ?, ?)',
            (
                custom_id, HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )

    with database.conn.read_ctx() as cursor:
        plan = [
            row[3] for row in cursor.execute(
                'EXPLAIN QUERY PLAN '
                'SELECT H.identifier, H.group_identifier, H.entry_type '
                'FROM history_events_mappings M '
                'JOIN history_events H ON H.identifier=M.parent_identifier '
                'WHERE M.name=? AND M.value=? '
                'AND H.extra_data IS NOT NULL AND json_valid(H.extra_data) '
                'AND json_extract(H.extra_data, ?) IN (?) '
                'AND NOT EXISTS ('
                'SELECT 1 FROM history_events_mappings C '
                'WHERE C.parent_identifier=H.identifier AND C.name=? AND C.value=?'
                ')',
                (
                    HISTORY_MAPPING_KEY_STATE,
                    HistoryMappingState.LP_PROFIT_ADJUSTMENT.serialize_for_db(),
                    f'$.{LP_PROFIT_EXTRA_DATA_KEY}.exit_event_id',
                    exit_id,
                    HISTORY_MAPPING_KEY_STATE,
                    HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                ),
            )
        ]
    assert any('idx_history_events_mappings_name_value' in step for step in plan)
    assert not any(step.startswith('SCAN H') for step in plan)

    assert history.delete_history_events_by_identifier([exit_id], force_delete=True) is None
    with database.conn.read_ctx() as cursor:
        remaining = [row[0] for row in cursor.execute('SELECT identifier FROM history_events')]
    assert remaining == [custom_id]
