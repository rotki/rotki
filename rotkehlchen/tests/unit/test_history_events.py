from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
from typing import TYPE_CHECKING, Literal
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.constants import EVENT_CATEGORY_MAPPINGS
from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.api.services.accounting import AccountingService
from rotkehlchen.api.services.history import HistoryService
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.liquity.constants import CPT_LIQUITY
from rotkehlchen.chain.evm.accounting.structures import (
    BaseEventSettings,
    TxAccountingTreatment,
)
from rotkehlchen.constants.assets import A_BAT, A_BTC, A_DAI, A_ETH, A_USDT
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.accounting_rules import (
    DBAccountingRules,
    query_missing_accounting_rules,
)
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import HistoryEventLinkType, HistoryMappingState
from rotkehlchen.db.filtering import DBEqualsFilter, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import (
    HistoryEvent,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import BTCAddress, BTCTxId, SupportedBlockchain, Timestamp, TimestampMS
from rotkehlchen.utils.data_structures import LRUCacheWithRemove

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.rotkehlchen import Rotkehlchen


def test_serialize_with_invalid_type_subtype():
    """Test that serialize an event with invalid type/subtype does not raise exception"""
    event_type = HistoryEventType.TRANSFER
    event_subtype = HistoryEventSubType.SPEND
    assert event_subtype not in EVENT_CATEGORY_MAPPINGS[event_type]
    event = HistoryEvent(
        group_identifier='1',
        sequence_index=1,
        timestamp=TimestampMS(1),
        location=LOCATION_KRAKEN,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
    )
    event.event_subtype = event_subtype  # do here cause ctor will raise for invalid subtype
    assert event.serialize_for_api(
        mapping_states={},
        ignored_ids=set(),
        hidden_event_ids=set(),
        event_accounting_rule_status=EventAccountingRuleStatus.NOT_PROCESSED,  # needed to recreate the error this tests for  # noqa: E501
        grouped_events_num=None,
    ) == {
        'entry': {
            'asset': 'ETH',
            'amount': '1',
            'entry_type': 'history event',
            'group_identifier': '1',
            'event_subtype': 'spend',
            'event_type': 'transfer',
            'extra_data': None,
            'identifier': None,
            'location': 'kraken',
            'location_label': None,
            'sequence_index': 1,
            'timestamp': 1,
        },
        'event_accounting_rule_status': 'not processed',
    }


def test_hash_does_not_collide_on_digit_boundary():
    """Regression: __hash__ must not collide for pairs like (gid='0xabc', seq=12)
    and (gid='0xabc1', seq=2) which would share the same hash under naive
    str(group_identifier) + str(sequence_index) concatenation."""
    def make(gid: str, seq: int) -> HistoryEvent:
        return HistoryEvent(
            group_identifier=gid,
            sequence_index=seq,
            timestamp=TimestampMS(1),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        )

    assert hash(make('0xabc', 12)) != hash(make('0xabc1', 2))


def test_edited_event_caches_original_position(database: DBHandler) -> None:
    """Test that editing an onchain event caches its original position.

    Verifies:
    - first edit caches (group_id, seq_idx) with event id as value
    - subsequent edits don't cache intermediate positions
    - user can still add events at cached positions (cache only blocks redecoding)
    - deleting the event clears the cache entry
    """
    events_db = DBHistoryEvents(database)
    tx_hash = make_evm_tx_hash()

    with database.user_write() as write_cursor:
        assert (event_id := events_db.add_history_event(
            write_cursor=write_cursor,
            event=(event := EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )),
        )) is not None
        event.identifier = event_id
        cache_key = DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
            group_identifier=event.group_identifier,
            sequence_index=0,
        )

        # first edit stores original position with event identifier as value
        event.sequence_index = 5
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
        cache_entry = write_cursor.execute(
            'SELECT value FROM key_value_cache WHERE name = ?', (cache_key,),
        ).fetchone()
        assert cache_entry is not None
        cached_identifier = int(cache_entry[0])

        # second edit does not create new cache entry for intermediate position
        event.sequence_index = 10
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
        assert write_cursor.execute(
            'SELECT 1 FROM key_value_cache WHERE name = ?',
            (DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
                group_identifier=event.group_identifier,
                sequence_index=5,
            ),),
        ).fetchone() is None

        # user-added event at cached position succeeds (cache only blocks redecoding)
        assert events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        ) is not None

    # deleting the event removes the cache entry
    assert events_db.delete_history_events_by_identifier(
        identifiers=[cached_identifier],
        force_delete=True,
    ) is None
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM key_value_cache WHERE name = ?', (cache_key,),
        ).fetchone() is None


def test_non_onchain_edits_skip_cache(database: DBHandler) -> None:
    """Test that editing non-onchain events (HistoryEvent) does not create cache entries."""
    events_db = DBHistoryEvents(database)

    with database.user_write() as write_cursor:
        group_id = 'test_group_123'
        assert (event_id := events_db.add_history_event(
            write_cursor=write_cursor,
            event=(event := HistoryEvent(
                group_identifier=group_id,
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=ONE,
            )),
        )) is not None
        event.identifier = event_id
        event.sequence_index = 5
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

        assert write_cursor.execute(
            'SELECT 1 FROM key_value_cache WHERE name = ?',
            (DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
                group_identifier=group_id,
                sequence_index=0,
            ),),
        ).fetchone() is None


def test_edit_bitcoin_event_updates_counterparty_mappings(database: DBHandler) -> None:
    events_db = DBHistoryEvents(database)
    first_counterparty = BTCAddress('1G3MiaKdccQmiTr4gYSKmrCVDaLQ5nvBRp')
    second_counterparty = BTCAddress('1BoatSLRHtKNngkdXEeobR76b53LETtpyT')

    with database.user_write() as write_cursor:
        event = BitcoinEvent(
            tx_ref=BTCTxId('a' * 64),
            sequence_index=0,
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=ONE,
            notes='Send 1 BTC to test address',
            counterparty_addresses=[first_counterparty],
        )
        assert (event_id := events_db.add_history_event(
            write_cursor=write_cursor,
            event=event,
        )) is not None
        event.identifier = event_id
        assert write_cursor.execute(
            'SELECT address FROM bitcoin_events_addresses WHERE event_identifier=?',
            (event_id,),
        ).fetchall() == [(first_counterparty,)]

        event.counterparty_addresses = [second_counterparty]
        events_db.edit_history_event(write_cursor=write_cursor, event=event, mapping_state=None)
        assert write_cursor.execute(
            'SELECT address FROM bitcoin_events_addresses WHERE event_identifier=?',
            (event_id,),
        ).fetchall() == [(second_counterparty,)]

        event.location = LOCATION_KRAKEN
        event.event_type = HistoryEventType.TRADE
        event.event_subtype = HistoryEventSubType.SPEND
        events_db.edit_history_event(write_cursor=write_cursor, event=event, mapping_state=None)
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM bitcoin_events_addresses WHERE event_identifier=?',
            (event_id,),
        ).fetchone()[0] == 0


def test_add_history_events_returns_only_inserted_count(database: DBHandler) -> None:
    events_db = DBHistoryEvents(database)
    event = HistoryEvent(
        group_identifier='duplicate_batch_insert_test',
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
    )

    with database.user_write() as write_cursor:
        assert events_db.add_history_events(write_cursor=write_cursor, history=[event]) == 1
        assert events_db.add_history_events(write_cursor=write_cursor, history=[event]) == 0
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=?',
            ('duplicate_batch_insert_test',),
        ).fetchone()[0] == 1


def test_add_history_events_sets_ignored_flag(database: DBHandler) -> None:
    """Batch insert must set the `ignored` flag from the precomputed ignored-asset set: 1 for
    events whose asset is ignored, 0 (the column default) otherwise. Regression test for the
    optimization that replaced the per-event correlated subquery with a once-per-batch lookup.
    """
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)

    def make_event(group_identifier: str, asset: Asset) -> HistoryEvent:
        return HistoryEvent(
            group_identifier=group_identifier,
            sequence_index=0,
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=ONE,
        )

    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_event('ignored_flag_test_btc', A_BTC),  # ignored asset -> ignored=1
            make_event('ignored_flag_test_eth', A_ETH),  # not ignored -> stays 0
        ])
        ignored_by_asset = dict(write_cursor.execute(
            'SELECT asset, ignored FROM history_events WHERE group_identifier IN (?, ?)',
            ('ignored_flag_test_btc', 'ignored_flag_test_eth'),
        ).fetchall())

    assert ignored_by_asset[A_BTC.identifier] == 1
    assert ignored_by_asset[A_ETH.identifier] == 0


def test_get_history_events_internal_skips_ignored_group_lookup(database: DBHandler) -> None:
    """get_history_events_internal discards ignored_group_identifiers, so it must not run the
    per-group `... IN (...) AND ignored=1` lookup.

    On an unpaginated full-history fetch that lookup would otherwise
    build a single IN(...) over every group the user has, exceeding SQLite's 32766 variable
    limit - and its result is thrown away anyway.
    """
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[HistoryEvent(
            group_identifier=(gid := 'internal_skip_test'),
            sequence_index=0,
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        )])

    with database.conn.read_ctx() as cursor:
        executed: list[str] = []
        real_execute = cursor.execute

        def _spy(statement, *args, **kwargs):
            executed.append(statement)
            return real_execute(statement, *args, **kwargs)

        with patch.object(cursor, 'execute', side_effect=_spy):
            events = events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),
                aggregate_by_group_ids=False,
            )

    assert {event.group_identifier for event in events} == {gid}
    assert not any('ignored=1' in statement for statement in executed), \
        'internal full-history fetch must not run the per-group ignored lookup'


def test_ignored_group_lookup_detects_across_chunks(database: DBHandler) -> None:
    """The path that consumes ignored_group_identifiers must still flag ignored groups, and
    must do so across the chunk boundaries of the (now chunked) IN(...) lookup."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)

    def make_event(group_identifier: str, asset: Asset) -> HistoryEvent:
        return HistoryEvent(
            group_identifier=group_identifier,
            sequence_index=0,
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=ONE,
        )

    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_event('ignored_grp_btc', A_BTC),  # ignored asset -> ignored=1
            make_event('normal_grp_eth', A_ETH),
        ])

    # force a chunk size of 1 so the two groups span multiple chunks
    with (
        patch(
            'rotkehlchen.db.history_events.get_query_chunks',
            side_effect=lambda data, chunk_size=1: get_query_chunks(data, chunk_size=1),
        ),
        database.conn.read_ctx() as cursor,
    ):
        result = events_db._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
        )

    assert result.ignored_group_identifiers == {'ignored_grp_btc'}


def test_ignored_zero_filter_avoids_ignored_index_poisoning(database: DBHandler) -> None:
    """exclude_ignored_assets=True uses +ignored=? so SQLite picks selective indexes or
    timestamp order, while explicit ignored=1 keeps using idx_history_events_ignored."""
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        limited_q, limited_b = events_db._create_history_events_query(
            filter_query=HistoryEventFilterQuery.make(
                exclude_ignored_assets=True,
                order_by_rules=[('timestamp', False), ('sequence_index', True)],
            ),
            entries_limit=150,
            aggregate_by_group_ids=False,
        )
        limited_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {limited_q} LIMIT 50', limited_b)
        ]
        assert any('sqlite_autoindex_history_events_1' in line for line in limited_plan), limited_plan  # noqa: E501
        assert not any('idx_history_events_ignored' in line for line in limited_plan), limited_plan

        loc_q, loc_b = events_db._create_history_events_query(
            filter_query=HistoryEventFilterQuery.make(
                location=LOCATION_KRAKEN,
                exclude_ignored_assets=True,
                order_by_rules=[('timestamp', False), ('sequence_index', True)],
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        loc_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {loc_q} LIMIT 50', loc_b)
        ]
        assert any('idx_history_events_location' in line for line in loc_plan), loc_plan
        assert not any('idx_history_events_ignored' in line for line in loc_plan), loc_plan

        flat_q, flat_b = events_db._create_history_events_query(
            filter_query=HistoryEventFilterQuery.make(
                exclude_ignored_assets=True,
                order_by_rules=[('timestamp', False), ('sequence_index', True)],
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        flat_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {flat_q} LIMIT 50', flat_b)
        ]
        assert any('idx_history_events_timestamp' in line for line in flat_plan), flat_plan
        assert not any('idx_history_events_ignored' in line for line in flat_plan), flat_plan

        ignored_one_filter = DBEqualsFilter(and_op=True, column='ignored', value=1)
        conds, bindings = ignored_one_filter.prepare()
        assert conds == ['ignored=?']
        one_plan = [
            row[3] for row in cursor.execute(
                f'EXPLAIN QUERY PLAN SELECT identifier FROM history_events WHERE {conds[0]}',
                bindings,
            )
        ]
        assert any('idx_history_events_ignored' in line for line in one_plan), one_plan


def test_unfiltered_history_events_count_cache_and_invalidation(database: DBHandler) -> None:
    """Unfiltered flat/grouped counts cache on total_changes, stay exact across ignored assets
    and matched movement links, and never serve stale data during or after writes."""
    events_db = DBHistoryEvents(database)

    def make_event(gid: str, seq: int, asset: Asset) -> HistoryEvent:
        return HistoryEvent(
            group_identifier=gid,
            sequence_index=seq,
            timestamp=TimestampMS(1710000000000 + seq),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=ONE,
        )

    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_event('g1', 0, A_ETH),
            make_event('g1', 1, A_DAI),
            make_event('g2', 0, A_ETH),
        ])

    for aggregate in (False, True):
        for exclude_ignored in (False, True):
            query_filter = HistoryEventFilterQuery.make(exclude_ignored_assets=exclude_ignored)
            expected = 2 if aggregate else 3
            with database.conn.read_ctx() as cursor:
                assert events_db.get_history_events_count(
                    cursor=cursor,
                    query_filter=query_filter,
                    aggregate_by_group_ids=aggregate,
                    entries_limit=None,
                    need_count_without_limit=True,
                ) == (expected, expected)
                # Second call must hit cache without running any SQL
                executed: list[str] = []
                real_execute = cursor.execute

                def _spy(
                        statement,
                        *args,
                        _executed=executed,
                        _real_execute=real_execute,
                        **kwargs,
                ):
                    _executed.append(statement)
                    return _real_execute(statement, *args, **kwargs)

                with patch.object(cursor, 'execute', side_effect=_spy):
                    assert events_db.get_history_events_count(
                        cursor=cursor,
                        query_filter=query_filter,
                        aggregate_by_group_ids=aggregate,
                        entries_limit=None,
                        need_count_without_limit=False,
                    ) == (0, expected)
                assert executed == []

    # Add an ignored asset and an event for it -> cache must invalidate
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_event('g_ignored', 0, A_BTC),
        ])

    with database.conn.read_ctx() as cursor:
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            aggregate_by_group_ids=False,
            entries_limit=None,
        ) == (3, 3)
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=False),
            aggregate_by_group_ids=False,
            entries_limit=None,
        ) == (4, 4)
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (2, 2)
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=False),
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (3, 3)

    # Uncommitted write inside user_write() must see live count and must not poison cache
    try:
        with database.user_write() as write_cursor:
            events_db.add_history_events(write_cursor=write_cursor, history=[
                make_event('g_rolled_back', 0, A_ETH),
            ])
            assert events_db.get_history_events_count(
                cursor=write_cursor,
                query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
                aggregate_by_group_ids=True,
                entries_limit=None,
            ) == (3, 3)
            raise RuntimeError('force rollback')
    except RuntimeError:
        pass

    with database.conn.read_ctx() as cursor:
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (2, 2)

    # Default page flags (exclude_ignored_assets + exclude_untracked_withdrawals +
    # exclude_ignored_actions) must match exact SQL semantics and invalidate on writes.
    tracked_addr = make_evm_address()
    untracked_addr = make_evm_address()
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=tracked_addr,
            )],
        )
        events_db.add_history_events(write_cursor=write_cursor, history=[
            EthWithdrawalEvent(
                validator_index=1,
                timestamp=TimestampMS(1710000010000),
                amount=ONE,
                withdrawal_address=tracked_addr,
                is_exit=False,
            ),
            EthWithdrawalEvent(
                validator_index=2,
                timestamp=TimestampMS(1710000011000),
                amount=ONE,
                withdrawal_address=untracked_addr,
                is_exit=False,
            ),
        ])
        database.add_to_ignored_action_ids(write_cursor=write_cursor, identifiers=['g2'])

    for aggregate in (False, True):
        for exc_ignored in (False, True):
            for exc_untracked_wd in (False, True):
                for exc_ignored_act in (False, True):
                    flt = HistoryEventFilterQuery.make(
                        exclude_ignored_assets=exc_ignored,
                        exclude_untracked_withdrawals=exc_untracked_wd,
                        exclude_ignored_actions=exc_ignored_act,
                    )
                    with database.conn.read_ctx() as cursor:
                        fast_count = events_db.get_history_events_count(
                            cursor=cursor,
                            query_filter=flt,
                            aggregate_by_group_ids=aggregate,
                            entries_limit=None,
                        )
                        sql, bindings = events_db._create_history_events_count_query(
                            filter_query=flt,
                            entries_limit=None,
                            aggregate_by_group_ids=aggregate,
                        )
                        exact_count = cursor.execute(
                            f'SELECT COUNT(*) FROM ({sql})',
                            bindings,
                        ).fetchone()[0]
                    assert fast_count == (exact_count, exact_count), (
                        aggregate, exc_ignored, exc_untracked_wd, exc_ignored_act,
                    )

    # Full-table timestamp bounds (e.g. from_ts=0, to_ts=now) hit the unfiltered cache,
    # while narrow timestamp bounds fall back to exact SQL counting.
    full_range_filter = HistoryEventFilterQuery.make(
        from_ts=Timestamp(0),
        to_ts=Timestamp(1800000000),
        exclude_ignored_assets=True,
        exclude_untracked_withdrawals=True,
    )
    partial_range_filter = HistoryEventFilterQuery.make(
        from_ts=Timestamp(1710000005),
        to_ts=Timestamp(1800000000),
        exclude_ignored_assets=True,
        exclude_untracked_withdrawals=True,
    )
    with database.conn.read_ctx() as cursor:
        full_count = events_db.get_history_events_count(
            cursor=cursor,
            query_filter=full_range_filter,
            aggregate_by_group_ids=True,
            entries_limit=None,
        )
        # Repeat with a later to_ts that still covers [min_ts, max_ts]: must hit cache (0 SQL)
        executed_full: list[str] = []
        real_exec = cursor.execute

        def _spy_full(statement, *args, **kwargs):
            executed_full.append(statement)
            return real_exec(statement, *args, **kwargs)

        with patch.object(cursor, 'execute', side_effect=_spy_full):
            later_full_count = events_db.get_history_events_count(
                cursor=cursor,
                query_filter=HistoryEventFilterQuery.make(
                    from_ts=Timestamp(0),
                    to_ts=Timestamp(1800000099),
                    exclude_ignored_assets=True,
                    exclude_untracked_withdrawals=True,
                ),
                aggregate_by_group_ids=True,
                entries_limit=None,
            )
        assert later_full_count == full_count
        assert executed_full == []

        partial_count = events_db.get_history_events_count(
            cursor=cursor,
            query_filter=partial_range_filter,
            aggregate_by_group_ids=True,
            entries_limit=None,
        )
        assert partial_count == (1, 1)  # only the tracked EthWithdrawalEvent at 1710000010000


def test_event_links_emptiness_cache_short_circuits_queries(database: DBHandler) -> None:
    """When history_event_links has no rows for a link_type, grouped queries omit the
    matched-movement exclusion CTE and process_matched_asset_movements skips its CTEs,
    invalidating immediately once a link is added."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        move_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=AssetMovement(
                group_identifier='move_grp',
                timestamp=TimestampMS(1710000001000),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=ONE,
            ),
        )
        tx_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        # Warm link emptiness cache
        result = events_db._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
            aggregate_by_group_ids=True,
        )
        assert len(result.events) == 2

        executed: list[str] = []
        real_execute = cursor.execute

        def _spy(statement, *args, **kwargs):
            executed.append(statement)
            return real_execute(statement, *args, **kwargs)

        with patch.object(cursor, 'execute', side_effect=_spy):
            events_db._get_history_events_with_ignored_groups(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),
                entries_limit=None,
                aggregate_by_group_ids=True,
            )
            events_db.process_matched_asset_movements(
                cursor=cursor,
                aggregate_by_group_ids=True,
                events_result=result.events,
                entries_found=2,
                entries_with_limit=2,
                ignored_group_identifiers=set(),
            )
        assert not any('history_event_links' in stmt for stmt in executed), executed

    # Inserting a link invalidates the cache so exclusion & matching take effect
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (move_id, tx_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )

    with database.conn.read_ctx() as cursor:
        result_after = events_db._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
            aggregate_by_group_ids=True,
        )
        assert len(result_after.events) == 1
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(),
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (1, 1)


@pytest.mark.parametrize('treatment', [
    TxAccountingTreatment.SWAP, TxAccountingTreatment.BASIS_TRANSFER,
])
@pytest.mark.parametrize('approval', [True, False])
def test_query_missing_accounting_rules_pairing(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        approval: bool,
) -> None:
    """Only valid pairs consume a receive leg across approvals, and only swaps consume fees."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBAccountingRules(database).add_accounting_rule(
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            counterparty=None,
            rule=BaseEventSettings(
                taxable=True,
                count_entire_amount_spend=False,
                count_cost_basis_pnl=True,
                accounting_treatment=treatment,
            ),
            links={},
            write_cursor=cursor,
        )
        legs = [
            (HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH),
            (HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_BAT)
            if approval else (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_BAT),
            (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI),
            (HistoryEventType.TRADE, HistoryEventSubType.FEE, A_ETH),
        ]
        events_db.add_history_events(write_cursor=cursor, history=[
            HistoryEvent(
                group_identifier='pair',
                sequence_index=idx,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_KRAKEN,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=asset,
                amount=ONE,
            ) for idx, (event_type, event_subtype, asset) in enumerate(legs)
        ])
        events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[('sequence_index', True)]),
        )

    processed = EventAccountingRuleStatus.PROCESSED
    missing = EventAccountingRuleStatus.NOT_PROCESSED
    fee_status = processed if treatment == TxAccountingTreatment.SWAP else missing
    expected = [
        EventAccountingRuleStatus.HAS_RULE,
        processed if approval else missing,
        processed if approval else missing,
        fee_status if approval else missing,
    ]
    assert query_missing_accounting_rules(db=database, events=events) == expected
    # A cached outgoing leg must still be considered if its counterpart was evicted.
    database.processable_events_cache.clear()
    assert events[0].identifier is not None
    with database.conn.read_ctx() as cursor:
        database.processable_events_cache.add(
            (events_db.rule_status_revision(cursor), events[0].identifier),
            EventAccountingRuleStatus.HAS_RULE,
        )
    assert query_missing_accounting_rules(db=database, events=events[1:]) == expected[1:]

    if not approval:  # Ignoring the unrelated spend makes the receive leg reachable.
        with database.user_write() as cursor:
            database.add_to_ignored_assets(cursor, A_BAT)
        assert query_missing_accounting_rules(db=database, events=events[2:]) == [
            processed, fee_status,
        ]


@pytest.mark.parametrize('insert', [False, True])
def test_history_rule_status_after_editing_swap_group(
        rotkehlchen_instance: Rotkehlchen,
        insert: bool,
) -> None:
    """Editing or inserting a spend outside the page breaks the cached swap pairing."""
    db = rotkehlchen_instance.data.db
    events_db = DBHistoryEvents(db)
    service = HistoryService(rotkehlchen_instance)
    tx_hash = make_evm_tx_hash()
    legs = [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=idx,
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_ETHEREUM,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=asset,
            amount=ONE,
        ) for idx, (event_type, event_subtype, asset) in enumerate((
            (HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH),
            (HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_BAT),
            (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI),
            (HistoryEventType.TRADE, HistoryEventSubType.FEE, A_ETH),
        ))
    ]
    add_accounting_rule(
        database=db,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    with db.user_write() as cursor:
        for leg in legs:
            if insert and leg.sequence_index == 1:
                continue
            leg.identifier = events_db.add_history_event(write_cursor=cursor, event=leg)

    def statuses() -> list[str]:
        response = service.get_history_events(
            filter_query=HistoryEventFilterQuery.make(
                group_identifiers=[legs[0].group_identifier],
                event_subtypes=[HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE],
                order_by_rules=[('sequence_index', True)],
            ),
            aggregate_by_group_ids=False,
        )
        assert response.result is not None
        return [row['event_accounting_rule_status'] for row in response.result['entries']]

    assert statuses() == ['processed', 'processed']
    with db.user_write() as cursor:
        legs[1].event_type = HistoryEventType.SPEND
        legs[1].event_subtype = HistoryEventSubType.NONE
        if insert:
            assert events_db.add_history_event(write_cursor=cursor, event=legs[1]) is not None
        else:
            events_db.edit_history_event(cursor, legs[1], mapping_state=HistoryMappingState.CUSTOMIZED)  # noqa: E501

    assert statuses() == ['not processed', 'not processed']


def test_rule_removed_during_status_lookup(rotkehlchen_instance: Rotkehlchen) -> None:
    """A late result cannot restore a status after the underlying rule was removed."""
    db = rotkehlchen_instance.data.db
    event = make_ethereum_event(index=0, asset=A_ETH, event_type=HistoryEventType.SPEND)
    with db.user_write() as cursor:
        event.identifier = DBHistoryEvents(db).add_history_event(cursor, event)
    rule_id = add_accounting_rule(db, event.event_type)
    publish = db.processable_events_cache.add

    def remove_before_publish(key: tuple, value: EventAccountingRuleStatus) -> None:
        response = AccountingService(rotkehlchen_instance).delete_accounting_rule(rule_id)
        assert response.result is True
        publish(key, value)

    with patch.object(db.processable_events_cache, 'add', side_effect=remove_before_publish):
        assert query_missing_accounting_rules(db, [event]) == [EventAccountingRuleStatus.HAS_RULE]
    assert query_missing_accounting_rules(db, [event]) == [EventAccountingRuleStatus.NOT_PROCESSED]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_rule_status_after_profit_conversion(rotkehlchen_instance: Rotkehlchen) -> None:
    """A withdrawal converted in place to a reward no longer has the withdrawal rule."""
    db = rotkehlchen_instance.data.db
    event = make_ethereum_event(
        index=0,
        asset=A_ETH,
        timestamp=TimestampMS(1000),
        location_label=make_evm_address(),
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        counterparty=CPT_LIQUITY,
    )
    with db.user_write() as cursor:
        DBHistoryEvents(db).add_history_event(cursor, event)
    add_accounting_rule(db, event.event_type, event.event_subtype, counterparty=CPT_LIQUITY)

    def status() -> tuple[str, str]:
        result = HistoryService(rotkehlchen_instance).get_history_events(
            filter_query=HistoryEventFilterQuery.make(group_identifiers=[event.group_identifier]),
            aggregate_by_group_ids=False,
        ).result
        assert result is not None
        entry, = result['entries']
        return entry['entry']['event_subtype'], entry['event_accounting_rule_status']

    assert status() == ('withdraw from protocol', 'has rule')
    process_historical_balances(db, db.msg_aggregator)
    assert status() == ('reward', 'not processed')


def test_query_missing_accounting_rules_skips_complete_and_cached_groups(
        database: DBHandler,
) -> None:
    """query_missing_accounting_rules uses a single read_ctx, skips already-cached and
    complete groups without calling get_history_events_internal, and still fetches
    incomplete multi-event groups so paired treatments (e.g. SWAP) resolve accurately."""
    events_db = DBHistoryEvents(database)
    rules_db = DBAccountingRules(database)
    with database.user_write() as write_cursor:
        rules_db.add_accounting_rule(
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.SPEND,
            counterparty=None,
            rule=BaseEventSettings(
                taxable=True,
                count_entire_amount_spend=False,
                count_cost_basis_pnl=True,
                accounting_treatment=TxAccountingTreatment.SWAP,
            ),
            links={},
            write_cursor=write_cursor,
        )
        events_db.add_history_events(write_cursor=write_cursor, history=[
            HistoryEvent(  # single-event group
                group_identifier='single_grp',
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
            HistoryEvent(  # 2-event swap group: only sequence_index=1 will be on page
                group_identifier='swap_grp',
                sequence_index=0,
                timestamp=TimestampMS(1710000001000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=ONE,
            ),
            HistoryEvent(
                group_identifier='swap_grp',
                sequence_index=1,
                timestamp=TimestampMS(1710000001000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                amount=ONE,
            ),
            HistoryEvent(  # informational event -> trivially PROCESSED
                group_identifier='info_grp',
                sequence_index=0,
                timestamp=TimestampMS(1710000002000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        ])

    with database.conn.read_ctx() as cursor:
        all_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('group_identifier', True), ('sequence_index', True)],
            ),
        )
    by_key = {(e.group_identifier, e.sequence_index): e for e in all_events}

    database.processable_events_cache = LRUCacheWithRemove(maxsize=100)
    with database.conn.read_ctx() as cursor:
        revision = events_db.rule_status_revision(cursor)

    read_ctx_calls = 0
    original_read_ctx = database.conn.read_ctx

    @contextmanager
    def counting_read_ctx():
        nonlocal read_ctx_calls
        read_ctx_calls += 1
        with original_read_ctx() as cursor:
            yield cursor

    with patch.object(database.conn, 'read_ctx', counting_read_ctx):
        statuses = query_missing_accounting_rules(
            db=database,
            events=[by_key['info_grp', 0]],
            revision=revision,
        )
    assert statuses == [EventAccountingRuleStatus.PROCESSED]
    assert read_ctx_calls == 0

    # 2. Complete single-event + incomplete swap group: 1 read_ctx, only swap_grp fetched
    fetched_groups: list[list[str]] = []
    real_get_internal = DBHistoryEvents.get_history_events_internal

    def _spy_get_internal(self, cursor, filter_query, *args, **kwargs):
        fetched_groups.extend(
            list(fil.values)
            for fil in filter_query.filters
            if getattr(fil, 'column', None) == 'group_identifier'
        )
        return real_get_internal(self, cursor, filter_query, *args, **kwargs)

    with (
        patch.object(database.conn, 'read_ctx', counting_read_ctx),
        patch.object(DBHistoryEvents, 'get_history_events_internal', _spy_get_internal),
    ):
        statuses = query_missing_accounting_rules(
            db=database,
            events=[by_key['single_grp', 0], by_key['swap_grp', 1]],
            revision=revision,
        )
    assert read_ctx_calls == 1
    assert fetched_groups == [['swap_grp']]
    assert statuses == [
        EventAccountingRuleStatus.NOT_PROCESSED,
        EventAccountingRuleStatus.PROCESSED,  # consumed by swap_grp sequence_index=0
    ]


def test_history_service_skips_hidden_query_and_prefetches_assets(
        rotkehlchen_instance: Rotkehlchen,
) -> None:
    """HistoryService skips get_hidden_event_ids when no EthStakingEvent with seq=1 is on
    the page, and bulk-prefetches uncached assets via retrieve_assets_optimized."""
    db = rotkehlchen_instance.data.db
    events_db = DBHistoryEvents(db)
    with db.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000001000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_DAI,
                amount=ONE,
            ),
            EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000002000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDT,
                amount=ONE,
            ),
            EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000003000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=ONE,
            ),
            EthWithdrawalEvent(  # EthStakingEvent with sequence_index=0 -> NOT hidden candidate
                validator_index=42,
                timestamp=TimestampMS(1710000004000),
                amount=ONE,
                withdrawal_address=make_evm_address(),
                is_exit=False,
            ),
        ])

    service = HistoryService(rotkehlchen_instance)
    AssetResolver.clean_memory_cache()
    with (
        patch.object(
            DBHistoryEvents,
            'get_hidden_event_ids',
            wraps=DBHistoryEvents.get_hidden_event_ids,
        ) as spy_hidden,
        patch.object(
            GlobalDBHandler,
            'retrieve_assets_optimized',
            wraps=GlobalDBHandler.retrieve_assets_optimized,
        ) as spy_bulk,
        patch.object(
            GlobalDBHandler,
            'resolve_asset',
            wraps=GlobalDBHandler.resolve_asset,
        ) as spy_single,
    ):
        response = service.get_history_events(
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('timestamp', False), ('sequence_index', True)],
            ),
            aggregate_by_group_ids=False,
        )

    assert response.result is not None
    assert spy_hidden.call_count == 0
    assert spy_bulk.call_count == 1
    single_resolved_ids = {
        call.kwargs.get('identifier', call.args[0] if call.args else None)
        for call in spy_single.call_args_list
    }
    assert single_resolved_ids.isdisjoint({
        A_DAI.identifier,
        A_USDT.identifier,
        A_BAT.identifier,
        A_ETH.identifier,
    }), single_resolved_ids

    # Adding an EthBlockEvent with sequence_index=1 (is_mev_reward=True) triggers targeted probe
    with db.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            EthBlockEvent(
                validator_index=42,
                timestamp=TimestampMS(1710000005000),
                amount=ONE,
                fee_recipient=make_evm_address(),
                fee_recipient_tracked=True,
                block_number=19000000,
                is_mev_reward=True,
            ),
        ])

    with patch.object(
        DBHistoryEvents,
        'get_hidden_event_ids',
        autospec=True,
        side_effect=DBHistoryEvents.get_hidden_event_ids,
    ) as spy_hidden_with_candidate:
        response = service.get_history_events(
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('timestamp', False), ('sequence_index', True)],
            ),
            aggregate_by_group_ids=False,
        )

    assert response.result is not None
    assert spy_hidden_with_candidate.call_count == 1
    assert len(spy_hidden_with_candidate.call_args.kwargs['entry_identifiers']) == 1


def test_query_missing_accounting_rules_preserves_page_statuses_on_lru_eviction(
        database: DBHandler,
) -> None:
    """Resolving a group larger than processable_events_cache maxsize must not lose
    earlier cache hits or always-processed statuses for events on the current page."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            HistoryEvent(
                group_identifier='info_grp',
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
            HistoryEvent(
                group_identifier='precached_grp',
                sequence_index=0,
                timestamp=TimestampMS(1710000000500),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
            *[
                HistoryEvent(
                    group_identifier='large_grp',
                    sequence_index=idx,
                    timestamp=TimestampMS(1710000001000 + idx),
                    location=LOCATION_KRAKEN,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                )
                for idx in range(5)
            ],
        ])

    with database.conn.read_ctx() as cursor:
        all_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('group_identifier', True), ('sequence_index', True)],
            ),
        )
    by_key = {(e.group_identifier, e.sequence_index): e for e in all_events}

    # Smaller than large_grp (5 events) so resolving large_grp evicts earlier page entries.
    database.processable_events_cache = LRUCacheWithRemove(maxsize=3)
    precached_event = by_key['precached_grp', 0]
    assert precached_event.identifier is not None
    with database.conn.read_ctx() as cursor:
        database.processable_events_cache.add(
            (events_db.rule_status_revision(cursor), precached_event.identifier),
            EventAccountingRuleStatus.PROCESSED,
        )

    statuses = query_missing_accounting_rules(
        db=database,
        events=[by_key['info_grp', 0], precached_event, by_key['large_grp', 0]],
    )
    assert statuses == [
        EventAccountingRuleStatus.PROCESSED,
        EventAccountingRuleStatus.PROCESSED,
        EventAccountingRuleStatus.NOT_PROCESSED,
    ]


def test_prefetch_assets_aborts_installation_on_interleaved_invalidation(
        globaldb: GlobalDBHandler,  # initializes AssetResolver
) -> None:
    """An asset invalidation mid-prefetch loop must prevent stale subsequent entries
    from being installed into AssetResolver.assets_cache."""
    AssetResolver.clean_memory_cache()
    real_add = AssetResolver.assets_cache.add
    add_calls = 0

    def _interleaved_add(key: str, value) -> None:
        nonlocal add_calls
        add_calls += 1
        real_add(key, value)
        if add_calls == 1:
            # Simulate a concurrent edit committing and invalidating the second asset
            # right after the first asset is installed.
            AssetResolver.clean_memory_cache(A_USDT.identifier)

    with patch.object(AssetResolver.assets_cache, 'add', side_effect=_interleaved_add):
        AssetResolver.prefetch_assets([A_DAI.identifier, A_USDT.identifier])

    assert add_calls == 1
    assert AssetResolver.assets_cache.get(A_USDT.identifier) is None


def _commit_before_count(
        writer: ExitStack,
        execute: Callable[..., DBCursor],
        statement: str,
        *bindings: Sequence,
) -> DBCursor:
    if statement.startswith('SELECT COUNT'):
        writer.close()
    return execute(statement, *bindings)


def test_unfiltered_count_falls_back_with_open_write_and_no_ts_bounds(database: DBHandler) -> None:
    """A commit between the ignored-event probe and count must not inflate the result."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[make_ethereum_event(index=i, asset=A_ETH) for i in range(1, 4)],
        )

    # Borrow a pooled reader before opening the write so it sees only committed events.
    with database.conn.read_ctx() as cursor, ExitStack() as writer:
        events_db.add_history_events(
            write_cursor=writer.enter_context(database.user_write()),
            history=[make_ethereum_event(index=4, asset=A_BTC)],
        )
        with patch.object(
            cursor, 'execute', side_effect=partial(_commit_before_count, writer, cursor.execute),
        ) as execute_spy:
            assert events_db.get_history_events_count(
                cursor=cursor,
                query_filter=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            ) == (3, 3)
            execute_spy.assert_called_once()


def test_unfiltered_count_falls_back_when_write_intervenes_after_ts_bounds(
        database: DBHandler,
) -> None:
    """If a writer commits a row beyond to_ts after timestamp bounds are validated,
    the unfiltered count shortcut must fall back to the exact filtered query."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            HistoryEvent(
                group_identifier='g_in_range',
                sequence_index=0,
                timestamp=TimestampMS(1_000_000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        ])

    real_bounds = events_db._get_history_events_timestamp_bounds
    injected = False

    def _bounds_then_concurrent_write(cursor):
        nonlocal injected
        result = real_bounds(cursor=cursor)
        if not injected:
            injected = True
            with database.user_write() as write_cursor:
                events_db.add_history_events(write_cursor=write_cursor, history=[
                    HistoryEvent(
                        group_identifier='g_out_of_range',
                        sequence_index=0,
                        timestamp=TimestampMS(3_000_000),
                        location=LOCATION_KRAKEN,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=ONE,
                    ),
                ])
        return result

    query_filter = HistoryEventFilterQuery.make(to_ts=Timestamp(2000))
    with (
        patch.object(
            events_db,
            '_get_history_events_timestamp_bounds',
            side_effect=_bounds_then_concurrent_write,
        ),
        database.conn.read_ctx() as cursor,
    ):
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=query_filter,
            aggregate_by_group_ids=False,
            entries_limit=None,
        ) == (1, 1)


def test_unfiltered_count_falls_back_when_link_committed_after_probe(
        database: DBHandler,
) -> None:
    """If a writer commits the first ASSET_MOVEMENT_MATCH link right after _has_event_links
    returns False, the grouped count shortcut must fall back and must not cache a stale count."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        move_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=AssetMovement(
                group_identifier='move_grp',
                timestamp=TimestampMS(1710000001000),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=ONE,
            ),
        )
        tx_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    real_has_event_links = events_db._has_event_links
    injected = False

    def _probe_then_commit_link(cursor, link_type):
        nonlocal injected
        result = real_has_event_links(cursor=cursor, link_type=link_type)
        if not injected:
            injected = True
            with database.user_write() as write_cursor:
                write_cursor.execute(
                    'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                    'VALUES (?, ?, ?)',
                    (move_id, tx_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
                )
        return result

    query_filter = HistoryEventFilterQuery.make()
    with (
        patch.object(events_db, '_has_event_links', side_effect=_probe_then_commit_link),
        database.conn.read_ctx() as cursor,
    ):
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=query_filter,
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (1, 1)

    # A second call with no further writes must also see 1 (cache was not poisoned with 2).
    with database.conn.read_ctx() as cursor:
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=query_filter,
            aggregate_by_group_ids=True,
            entries_limit=None,
        ) == (1, 1)


def test_event_serialize_swap_sequence_and_eq() -> None:
    """Verify in-place serialize dicts, hoisted SwapEvent sequence defaults, and __eq__ paths."""
    tx_hash = make_evm_tx_hash()
    addr = make_evm_address()
    evm_event = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        location_label=addr,
        counterparty='uniswap',
        address=addr,
    )
    serialized_evm = evm_event.serialize()
    assert serialized_evm['tx_ref'] == str(tx_hash)
    assert serialized_evm['counterparty'] == 'uniswap'
    assert serialized_evm['address'] == addr

    withdrawal = EthWithdrawalEvent(
        validator_index=42,
        timestamp=TimestampMS(1710000000000),
        amount=ONE,
        withdrawal_address=addr,
        is_exit=True,
    )
    ser_w = withdrawal.serialize()
    assert ser_w['validator_index'] == 42
    assert ser_w['is_exit'] is True

    block = EthBlockEvent(
        validator_index=42,
        timestamp=TimestampMS(1710000000000),
        amount=ONE,
        fee_recipient=addr,
        fee_recipient_tracked=True,
        block_number=19_000_000,
        is_mev_reward=False,
    )
    ser_b = block.serialize()
    assert ser_b['validator_index'] == 42
    assert ser_b['block_number'] == 19_000_000

    deposit = EthDepositEvent(
        tx_ref=tx_hash,
        validator_index=42,
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        amount=ONE,
        depositor=addr,
    )
    ser_d = deposit.serialize()
    assert ser_d['validator_index'] == 42
    assert ser_d['tx_ref'] == str(tx_hash)

    # SwapEvent default sequence_index mapping
    swap_cases: tuple[
        tuple[Literal[
            HistoryEventSubType.SPEND,
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.FEE,
        ], int],
        ...,
    ] = (
        (HistoryEventSubType.SPEND, 0),
        (HistoryEventSubType.RECEIVE, 1),
        (HistoryEventSubType.FEE, 2),
    )
    for subtype, expected_seq in swap_cases:
        swap = SwapEvent(
            timestamp=TimestampMS(1710000000000),
            location=LOCATION_KRAKEN,
            event_subtype=subtype,
            asset=A_ETH,
            amount=ONE,
            group_identifier='swap_gid',
        )
        assert swap.sequence_index == expected_seq

    # HistoryBaseEntry.__eq__ identity, equal copy, and field mismatch
    ev1 = HistoryEvent(
        group_identifier='eq_gid',
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        identifier=7,
    )
    ev2 = HistoryEvent(
        group_identifier='eq_gid',
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        identifier=7,
    )
    ev_diff_id = HistoryEvent(
        group_identifier='eq_gid',
        sequence_index=0,
        timestamp=TimestampMS(1710000000000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        identifier=8,
    )
    same_ev = ev1
    assert ev1 == same_ev
    assert ev1 == ev2
    assert ev1 != ev_diff_id
    assert ev1 != evm_event


def _add_movement_and_matched_event(database: DBHandler) -> tuple[int, int, str]:
    """Add an asset movement and an EVM event it can be matched with, without a link.

    Returns the movement's id, the EVM event's id and the EVM event's group identifier.
    """
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        move_id = events_db.add_history_event(write_cursor=write_cursor, event=AssetMovement(
            group_identifier='move_grp',
            timestamp=TimestampMS(1710000001000),
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=ONE,
        ))
        tx_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=(evm_event := EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1710000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )),
        )

    assert move_id is not None and tx_id is not None
    return move_id, tx_id, evm_event.group_identifier


def test_grouped_queries_rerun_when_first_link_committed_after_probe(
        database: DBHandler,
) -> None:
    """If the first ASSET_MOVEMENT_MATCH link is committed right after the links probe
    returned False, the grouped page and group position must still apply the matched
    movement exclusion instead of showing both sides of the new pair."""
    events_db = DBHistoryEvents(database)
    move_id, tx_id, evm_group = _add_movement_and_matched_event(database)
    real_has_event_links = events_db._has_event_links
    link_pending = True

    def _probe_then_commit_link_once(cursor: DBCursor, link_type: HistoryEventLinkType) -> bool:
        nonlocal link_pending
        result = real_has_event_links(cursor=cursor, link_type=link_type)
        if link_pending:
            link_pending = False
            with database.user_write() as write_cursor:
                write_cursor.execute(
                    'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                    'VALUES (?, ?, ?)',
                    (move_id, tx_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
                )
        return result

    with (
        patch.object(events_db, '_has_event_links', side_effect=_probe_then_commit_link_once),
        database.conn.read_ctx() as cursor,
    ):
        assert len(events_db._get_history_events_with_ignored_groups(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            entries_limit=None,
            aggregate_by_group_ids=True,
        ).events) == 1  # only the movement group; its matched group is hidden behind it

    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM history_event_links')

    link_pending = True
    with patch.object(events_db, '_has_event_links', side_effect=_probe_then_commit_link_once):
        assert events_db.get_history_event_group_position(
            group_identifier=evm_group,
            filter_query=HistoryEventFilterQuery.make(),
        ) is None  # the matched side is hidden behind its movement


@pytest.mark.parametrize('limited', [False, True], ids=['filtered', 'limited'])
def test_grouped_counts_rerun_when_first_link_committed_after_probe(
        database: DBHandler,
        limited: bool,
) -> None:
    """Both filtered and limited grouped counts recheck the first matched movement link."""
    events_db = DBHistoryEvents(database)
    move_id, tx_id, _ = _add_movement_and_matched_event(database)
    real_has_event_links = events_db._has_event_links
    link_pending = True

    def probe_then_commit_link_once(cursor: DBCursor, link_type: HistoryEventLinkType) -> bool:
        nonlocal link_pending
        result = real_has_event_links(cursor=cursor, link_type=link_type)
        if link_pending:
            link_pending = False
            with database.user_write() as write_cursor:
                write_cursor.execute(
                    'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                    'VALUES (?, ?, ?)',
                    (move_id, tx_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
                )
        return result

    with (
        patch.object(events_db, '_has_event_links', side_effect=probe_then_commit_link_once),
        database.conn.read_ctx() as cursor,
    ):
        assert events_db.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(assets=None if limited else (A_ETH,)),
            aggregate_by_group_ids=True,
            entries_limit=10 if limited else None,
            need_count_without_limit=not limited,
        ) == (0 if limited else 1, 1)


@pytest.mark.parametrize('warm_caches', [False, True], ids=['cold', 'warm'])
def test_total_changes_caches_bypassed_in_pooled_snapshot(
        database: DBHandler,
        warm_caches: bool,
) -> None:
    """Reads through a pooled snapshot that started before a commit must neither fill nor
    be served the caches validated against total_changes, since the commit already moved
    total_changes past the snapshot."""
    events_db = DBHistoryEvents(database)

    def add_event(timestamp: int) -> int:
        with database.user_write() as write_cursor:
            identifier = events_db.add_history_event(write_cursor=write_cursor, event=HistoryEvent(
                group_identifier=f'grp_{timestamp}',
                sequence_index=0,
                timestamp=TimestampMS(timestamp),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ))
        assert identifier is not None
        return identifier

    def assert_current_values() -> None:
        with database.conn.read_ctx() as cursor:
            assert cursor.in_pooled_snapshot is False
            assert database.get_entries_count(cursor=cursor, entries_table='history_events') == 2
            assert events_db.get_history_events_count(
                cursor=cursor,
                query_filter=HistoryEventFilterQuery.make(),
            ) == (2, 2)
            assert events_db._get_history_events_timestamp_bounds(cursor=cursor) == (1_000, 2_000)
            assert events_db._has_event_links(
                cursor=cursor,
                link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
            ) is True
            assert events_db.get_matched_joined_group_reduction(cursor=cursor) == 1

    first_id = add_event(1_000)
    with database.conn.read_snapshot_ctx() as snapshot:
        assert snapshot.in_pooled_snapshot is True
        assert snapshot.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 1
        second_id = add_event(2_000)  # committed after the snapshot started
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (
                    first_id, second_id,
                    HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                ),
            )
        if warm_caches:
            # A same-thread read_ctx would reuse the snapshot's borrowed reader.
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(assert_current_values).result(timeout=10)

        assert database.get_entries_count(cursor=snapshot, entries_table='history_events') == 1
        assert events_db.get_history_events_count(
            cursor=snapshot,
            query_filter=HistoryEventFilterQuery.make(),
        ) == (1, 1)
        assert events_db._get_history_events_timestamp_bounds(cursor=snapshot) == (1_000, 1_000)
        assert events_db._has_event_links(
            cursor=snapshot,
            link_type=HistoryEventLinkType.ASSET_MOVEMENT_MATCH,
        ) is False
        assert events_db.get_matched_joined_group_reduction(cursor=snapshot) == 0

    assert_current_values()


def test_export_prefetches_assets_per_window(
        rotkehlchen_instance: Rotkehlchen,
        tmp_path: Path,
) -> None:
    """The CSV export prefetches assets per window of events, so an export with more
    distinct assets than assets_cache holds still serializes every event from the cache."""
    db = rotkehlchen_instance.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(db).add_history_events(write_cursor=write_cursor, history=[
            make_ethereum_event(index=idx, asset=asset, timestamp=TimestampMS(1710000000000 + idx))
            for idx, asset in enumerate((A_DAI, A_USDT, A_BAT, A_BTC))
        ])

    AssetResolver.clean_memory_cache()
    event_asset_ids = {A_DAI.identifier, A_USDT.identifier, A_BAT.identifier, A_BTC.identifier}
    with (
        patch('rotkehlchen.api.services.history.EXPORT_ASSET_PREFETCH_WINDOW', 2),
        patch.object(AssetResolver.assets_cache, 'maxsize', 2),
        patch('rotkehlchen.api.services.history.PriceHistorian.query_multiple_prices', return_value={}),  # noqa: E501
        patch.object(
            GlobalDBHandler,
            'resolve_asset',
            wraps=GlobalDBHandler.resolve_asset,
        ) as spy_single,
    ):
        result = HistoryService(rotkehlchen_instance).export_history_events(
            filter_query=HistoryEventFilterQuery.make(),
            directory_path=tmp_path,
            match_exact_events=True,
        )

    assert result.result is True
    assert len(list(tmp_path.glob('*.csv'))) == 1
    assert [
        identifier for call in spy_single.call_args_list
        if (identifier := call.kwargs.get('identifier')) in event_asset_ids
    ] == []
