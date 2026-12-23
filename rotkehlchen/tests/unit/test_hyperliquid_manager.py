import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Lock
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, MagicMock, patch

import pytest

from rotkehlchen.api.services.transactions import TransactionsService
from rotkehlchen.chain.evm.constants import ZERO_32_BYTES_HEX
from rotkehlchen.chain.evm.manager import EvmManager
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.hyperliquid.manager import (
    HYPERLIQUID_CORE_HISTORY_RANGE_PREFIX,
    HYPERLIQUID_CORE_STAKING_RANGE_PREFIX,
    HyperliquidManager,
)
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, RemoteError
from rotkehlchen.externalapis.hyperliquid import HyperliquidAPI, create_weight_limiter
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntry, HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import LOCATION_HYPERLIQUID
from rotkehlchen.tests.utils.data_migrations import run_single_migration
from rotkehlchen.types import SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler

ADDRESS = string_to_evm_address('0x000000000000000000000000000000000000dEaD')


@contextmanager
def _dummy_ctx():
    yield object()


def _event(group_identifier: str) -> HistoryEvent:
    return HistoryEvent(
        group_identifier=group_identifier,
        sequence_index=0,
        timestamp=TimestampMS(5000),
        location=LOCATION_HYPERLIQUID,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        location_label=ADDRESS,
    )


def _batch_query(
        *batches: list[HistoryBaseEntry],
        error: RemoteError | None = None,
) -> MagicMock:
    """Mock a batch query that yields the given batches and then raises the error, if any."""
    def query(**kwargs: Any) -> Iterator[list[HistoryBaseEntry]]:
        yield from batches
        if error is not None:
            raise error

    return MagicMock(side_effect=query)


def _bare_manager() -> HyperliquidManager:
    """A manager without the EVM machinery, but with the shared Core API resources"""
    manager = HyperliquidManager.__new__(HyperliquidManager)
    manager._http_session = MagicMock()
    manager._rate_limiter = create_weight_limiter()
    manager._listing_lock = Lock()
    return manager


def _manager_with_db(database: DBHandler) -> tuple[HyperliquidManager, MagicMock]:
    """Return a manager on the given database and its mocked `add_error`."""
    manager = _bare_manager()
    manager.node_inquirer = MagicMock(database=database)
    manager.transactions = MagicMock(msg_aggregator=MagicMock(add_error=(add_error := MagicMock())))  # noqa: E501
    return manager, add_error


def _stored_group_identifiers(database: DBHandler) -> list[str]:
    with database.conn.read_ctx() as cursor:
        return [row[0] for row in cursor.execute(
            'SELECT group_identifier FROM history_events ORDER BY group_identifier',
        )]


def _queried_range(
        database: DBHandler,
        range_prefix: str = HYPERLIQUID_CORE_HISTORY_RANGE_PREFIX,
) -> tuple[Timestamp, Timestamp] | None:
    with database.conn.read_ctx() as cursor:
        return database.get_used_query_range(cursor=cursor, name=f'{range_prefix}_{ADDRESS}')


def test_query_proprietary_history_failure_midway_keeps_saved_pages_but_not_the_range(
        database: DBHandler,
) -> None:
    """A failure after some pages keeps the pages saved so far, but leaves the range
    unqueried so that the next sync queries all of it again."""
    manager, add_error = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [_event('page1')],
        error=RemoteError('boom', cause=FailureCause.NETWORK),
    )
    hyperliquid.iter_staking_history_event_batches = _batch_query([_event('staking')])
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(0), to_timestamp=Timestamp(10))  # noqa: E501

    assert _stored_group_identifiers(database) == ['page1', 'staking']
    assert _queried_range(database) is None
    assert _queried_range(database, HYPERLIQUID_CORE_STAKING_RANGE_PREFIX) == (0, 10)
    assert add_error.call_args.args[0] == (
        f'Failed to query Hyperliquid history for {ADDRESS}. Will retry in a future sync.'
    )

    hyperliquid.iter_history_event_batches = _batch_query([_event('page1')], [_event('page2')])
    hyperliquid.iter_staking_history_event_batches = _batch_query()
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(0), to_timestamp=Timestamp(10))  # noqa: E501

    hyperliquid.iter_history_event_batches.assert_called_once_with(
        address=ADDRESS,
        start_ts=Timestamp(0),
        end_ts=Timestamp(10),
        tracked_addresses=ANY,
    )
    hyperliquid.iter_staking_history_event_batches.assert_not_called()
    assert _stored_group_identifiers(database) == ['page1', 'page2', 'staking']
    assert _queried_range(database) == (0, 10)
    add_error.assert_called_once()


def test_query_proprietary_history_staking_failure_names_staking_and_keeps_core_range(
        database: DBHandler,
) -> None:
    manager, add_error = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [_event('page1')],
        [_event('page2')],
    )
    hyperliquid.iter_staking_history_event_batches = _batch_query(error=RemoteError(
        'boom',
        cause=FailureCause.NETWORK,
    ))

    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(0), to_timestamp=Timestamp(10))  # noqa: E501

    assert _stored_group_identifiers(database) == ['page1', 'page2']
    assert _queried_range(database) == (0, 10)
    assert _queried_range(database, HYPERLIQUID_CORE_STAKING_RANGE_PREFIX) is None
    add_error.assert_called_once()
    assert add_error.call_args.args[0] == (
        f'Failed to query Hyperliquid staking history for {ADDRESS}. Will retry in a future sync.'
    )


def test_query_proprietary_history_only_queries_the_missing_ranges(database: DBHandler) -> None:
    manager, _ = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query()
    hyperliquid.iter_staking_history_event_batches = _batch_query()
    with database.user_write() as write_cursor:
        database.update_used_query_range(
            write_cursor=write_cursor,
            name=f'{HYPERLIQUID_CORE_HISTORY_RANGE_PREFIX}_{ADDRESS}',
            start_ts=Timestamp(0),
            end_ts=Timestamp(10),
        )

    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(5), to_timestamp=Timestamp(20))  # noqa: E501

    hyperliquid.iter_history_event_batches.assert_called_once_with(
        address=ADDRESS,
        start_ts=Timestamp(11),
        end_ts=Timestamp(20),
        tracked_addresses=ANY,
    )
    hyperliquid.iter_staking_history_event_batches.assert_called_once_with(
        address=ADDRESS,
        start_ts=Timestamp(5),
        end_ts=Timestamp(20),
    )
    assert _queried_range(database) == (0, 20)
    assert _queried_range(database, HYPERLIQUID_CORE_STAKING_RANGE_PREFIX) == (5, 20)


def test_refetch_proprietary_history_ignores_query_ranges(database: DBHandler) -> None:
    manager, _ = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [_event('page1'), _event('page1b')],
        [_event('page2')],
    )
    hyperliquid.iter_staking_history_event_batches = _batch_query([_event('staking')])
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        assert manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(0),
            end_ts=Timestamp(100),
        ) == 4

    hyperliquid.iter_history_event_batches.assert_called_once_with(
        address=ADDRESS,
        start_ts=Timestamp(0),
        end_ts=Timestamp(100),
        tracked_addresses=ANY,
    )
    hyperliquid.iter_staking_history_event_batches.assert_called_once_with(
        address=ADDRESS,
        start_ts=Timestamp(0),
        end_ts=Timestamp(100),
    )
    assert _queried_range(database) is None
    assert _queried_range(database, HYPERLIQUID_CORE_STAKING_RANGE_PREFIX) is None


def test_refetch_proprietary_history_failure_keeps_the_refetched_pages(
        database: DBHandler,
) -> None:
    manager, _ = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [_event('page1')],
        error=RemoteError('boom', cause=FailureCause.NETWORK),
    )
    with (
        patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid),
        pytest.raises(RemoteError),
    ):
        manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(0),
            end_ts=Timestamp(100),
        )

    assert _stored_group_identifiers(database) == ['page1']


def test_refetch_proprietary_history_staking_failure_keeps_refetched_core_history(
        database: DBHandler,
) -> None:
    manager, _ = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query([_event('page1')])
    hyperliquid.iter_staking_history_event_batches = _batch_query(error=RemoteError(
        'boom',
        cause=FailureCause.NETWORK,
    ))

    with (
        patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid),
        pytest.raises(RemoteError),
    ):
        manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(0),
            end_ts=Timestamp(100),
        )

    assert _stored_group_identifiers(database) == ['page1']


def test_force_refetch_transactions_also_refetches_hyperliquid_core_history(
        database: DBHandler,
) -> None:
    rotki = MagicMock()
    rotki.data.db = database
    service = TransactionsService(rotkehlchen=rotki)
    address = string_to_evm_address('0x000000000000000000000000000000000000dEaD')

    with (
        patch.object(
            TransactionsService,
            '_query_txs_for_range',
            return_value=set(),
        ) as refetch_evm,
        patch.object(
            TransactionsService,
            '_refetch_hyperliquid_core_history',
            return_value=1,
        ) as refetch_core,
    ):
        result = service.force_refetch_transactions(
            chain=SupportedBlockchain.HYPERLIQUID,
            address=address,
            from_timestamp=Timestamp(0),
            to_timestamp=Timestamp(100),
        )

    refetch_evm.assert_called_once()
    refetch_core.assert_called_once_with(
        targeted=True,
        from_timestamp=Timestamp(0),
        to_timestamp=Timestamp(100),
        address=address,
    )
    assert result.result == {
        'new_transactions': {},
        'new_transactions_count': 0,
        'new_history_events_count': 1,
    }


def test_query_transactions_also_queries_proprietary_history() -> None:
    manager = _bare_manager()
    addresses = [string_to_evm_address('0x000000000000000000000000000000000000dEaD')]

    with (
        patch.object(EvmManager, 'query_transactions') as query_evm_transactions,
        patch.object(HyperliquidManager, 'query_proprietary_history') as query_proprietary_history,
    ):
        manager.query_transactions(
            addresses=addresses,
            from_timestamp=Timestamp(1),
            to_timestamp=Timestamp(2),
        )

    query_evm_transactions.assert_called_once_with(
        addresses=addresses,
        from_timestamp=Timestamp(1),
        to_timestamp=Timestamp(2),
    )
    query_proprietary_history.assert_called_once_with(
        addresses=addresses,
        from_timestamp=Timestamp(1),
        to_timestamp=Timestamp(2),
    )


def test_incomplete_evm_query_wins_over_failed_proprietary_history() -> None:
    """An incomplete EVM query must reach the task even if the core history fails too.

    The core history is still queried, and its RemoteError is reported to the user by
    query_proprietary_history rather than replacing the incomplete query error, which the
    frontend uses to mark the addresses failed.
    """
    manager = _bare_manager()
    db = MagicMock()
    db.conn.read_ctx.side_effect = _dummy_ctx
    manager.node_inquirer = MagicMock(database=db)
    manager.transactions = MagicMock()
    (ranges := MagicMock()).get_location_query_ranges.return_value = [(Timestamp(1), Timestamp(2))]
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(error=RemoteError(
        'core history down',
        cause=FailureCause.NETWORK,
    ))
    hyperliquid.iter_staking_history_event_batches = _batch_query()
    with (
        patch.object(EvmManager, 'query_transactions', side_effect=IncompleteTransactionsQuery('incomplete')),  # noqa: E501
        patch('rotkehlchen.chain.hyperliquid.manager.DBQueryRanges', return_value=ranges),
        patch('rotkehlchen.chain.hyperliquid.manager.DBHistoryEvents'),
        patch.object(HyperliquidManager, '_query_legacy_funding_events', return_value=Counter()),
        patch.object(HyperliquidManager, '_backfill_legacy_transfer_metadata'),
        patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid),
        pytest.raises(IncompleteTransactionsQuery),
    ):
        manager.query_transactions(
            addresses=[string_to_evm_address('0x000000000000000000000000000000000000dEaD')],
            from_timestamp=Timestamp(1),
            to_timestamp=Timestamp(2),
        )

    hyperliquid.iter_history_event_batches.assert_called_once()
    manager.transactions.msg_aggregator.add_error.assert_called_once()


def test_query_proprietary_history_saves_events_of_an_asset_missing_from_the_user_db(
        database: DBHandler,
) -> None:
    """An event whose asset is in the global DB but not in the user DB must still be saved
    and the range committed, instead of being skipped with its range marked as queried."""
    manager, add_error = _manager_with_db(database)
    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query([_event('a')])
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM assets WHERE identifier=?', (A_ETH.identifier,))

    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(0), to_timestamp=Timestamp(10))  # noqa: E501

    assert _stored_group_identifiers(database) == ['a']
    assert _queried_range(database) == (0, 10)
    add_error.assert_not_called()


def test_refetch_does_not_duplicate_a_customized_legacy_funding_event(
        database: DBHandler,
) -> None:
    """Migration 29 keeps a customized funding event under the zero hash group. It may have
    any field edited, so querying the history again skips one payment with its timestamp and
    address instead of saving it a second time. Other payments are still saved."""
    manager, _ = _manager_with_db(database)
    legacy_group = create_group_identifier_from_unique_id(
        location=LOCATION_HYPERLIQUID,
        unique_id=ZERO_32_BYTES_HEX,
    )

    def funding(group_identifier: str, timestamp: int, amount: FVal) -> HistoryEvent:
        event = _event(group_identifier)
        event.timestamp = TimestampMS(timestamp)
        event.amount = amount
        event.notes = 'Hyperliquid funding payment'
        return event

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=funding(legacy_group, 5000, FVal('7')),  # amount edited by the user
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [funding('btc', 5000, FVal('2')), funding('eth', 5000, FVal('3')), funding('later', 6000, ONE)],  # noqa: E501
    )
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        assert manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(0),
            end_ts=Timestamp(10),
        ) == 2

    assert _stored_group_identifiers(database) == sorted([legacy_group, 'eth', 'later'])


@pytest.mark.parametrize('data_migration_version', [28])
def test_sync_after_migration_29_does_not_duplicate_the_customized_funding_event(
        database: DBHandler,
) -> None:
    """The full flow after the upgrade: migration 29 drops the query ranges and the legacy
    zero hash funding events that were not customized, and the next sync queries the history
    again. The customized legacy event is kept, so the same payment in the refetched history
    must not be saved a second time, while the removed one is saved under its own group."""
    manager, add_error = _manager_with_db(database)
    legacy_group = create_group_identifier_from_unique_id(
        location=LOCATION_HYPERLIQUID,
        unique_id=ZERO_32_BYTES_HEX,
    )

    def funding(group_identifier: str, timestamp: int, sequence_index: int = 0) -> HistoryEvent:
        event = _event(group_identifier)
        event.timestamp = TimestampMS(timestamp)
        event.sequence_index = sequence_index
        event.notes = 'Hyperliquid funding payment'
        return event

    with database.user_write() as write_cursor:
        history_db = DBHistoryEvents(database)
        history_db.add_history_event(
            write_cursor=write_cursor,
            event=funding(legacy_group, 5000),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
        history_db.add_history_event(write_cursor=write_cursor, event=funding(legacy_group, 6000, 1))  # noqa: E501
        write_cursor.execute(
            'INSERT INTO used_query_ranges(name, start_ts, end_ts) VALUES(?, 0, 10)',
            (f'{HYPERLIQUID_CORE_HISTORY_RANGE_PREFIX}_{ADDRESS}',),
        )

    run_single_migration(database=database, migration=29)
    assert _queried_range(database) is None
    assert _stored_group_identifiers(database) == [legacy_group]

    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query(
        [funding('btc', 5000), funding('eth', 6000)],
    )
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        manager.query_proprietary_history(addresses=[ADDRESS], from_timestamp=Timestamp(0), to_timestamp=Timestamp(10))  # noqa: E501

    assert _stored_group_identifiers(database) == sorted([legacy_group, 'eth'])
    assert _queried_range(database) == (0, 10)
    add_error.assert_not_called()


@pytest.mark.parametrize('edited_field', ['timestamp', 'location_label'])
def test_refetch_keeps_both_if_the_legacy_event_identity_was_edited(
        database: DBHandler,
        edited_field: str,
) -> None:
    """If the user edited the timestamp or the address of the customized legacy funding
    event its original payment can't be recognized anymore. The refetched payment is then
    saved next to it, since a duplicate can be deleted while a dropped payment is lost."""
    manager, _ = _manager_with_db(database)
    legacy_group = create_group_identifier_from_unique_id(
        location=LOCATION_HYPERLIQUID,
        unique_id=ZERO_32_BYTES_HEX,
    )

    def funding(group_identifier: str) -> HistoryEvent:
        event = _event(group_identifier)
        event.timestamp = TimestampMS(5000)
        event.notes = 'Hyperliquid funding payment'
        return event

    setattr(
        legacy := funding(legacy_group),
        edited_field,
        TimestampMS(9000) if edited_field == 'timestamp' else 'edited label',
    )
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=legacy,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    (hyperliquid := MagicMock()).iter_history_event_batches = _batch_query([funding('btc')])
    with patch('rotkehlchen.chain.hyperliquid.manager.HyperliquidAPI', return_value=hyperliquid):
        assert manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(0),
            end_ts=Timestamp(10),
        ) == 1

    assert _stored_group_identifiers(database) == sorted([legacy_group, 'btc'])


def test_refetch_saves_distinct_entries_without_ids_at_the_same_time(database: DBHandler) -> None:
    """Two distinct zero hash ledger entries of the same address and time, which have no
    identifier of their own, must both be saved and not collide on the group identifier."""
    manager, _ = _manager_with_db(database)
    entries = [{
        'time': 1762300800000,
        'hash': ZERO_32_BYTES_HEX,
        'delta': {'type': 'deposit', 'usdc': amount},
    } for amount in ('1', '2')]

    def query_list(self: HyperliquidAPI, payload: dict[str, Any], **kwargs: Any) -> list[dict[str, Any]]:  # noqa: E501
        return entries if payload['type'] == 'userNonFundingLedgerUpdates' and payload['startTime'] <= 1762300800000 else []  # noqa: E501

    with patch.object(HyperliquidAPI, '_query_list', query_list):
        assert manager.refetch_proprietary_history(
            address=ADDRESS,
            start_ts=Timestamp(1762300000),
            end_ts=Timestamp(1762301000),
        ) == 2

    assert len(set(_stored_group_identifiers(database))) == 2


def test_concurrent_first_use_shares_the_session_limiter_and_lock(
        blockchain: ChainsAggregator,
) -> None:
    """Clients requested concurrently by history, balances and detection must all share one
    session, weight limiter and listing lock. Otherwise the aggregate request weight is not
    accounted for and the list queries are not serialized."""
    def slow(factory: Any) -> Any:
        def create() -> Any:
            time.sleep(0.05)  # widen the window in which a lazy initialization could race
            return factory()
        return create

    with (
        patch('rotkehlchen.chain.hyperliquid.manager.create_session', slow(MagicMock)),
        patch('rotkehlchen.chain.hyperliquid.manager.create_weight_limiter', slow(create_weight_limiter)),  # noqa: E501
    ):
        manager = HyperliquidManager(node_inquirer=blockchain.hyperliquid.node_inquirer)
        with ThreadPoolExecutor(max_workers=10) as executor:
            apis = list(executor.map(lambda _: manager.api, range(10)))

    assert len({id(api.session) for api in apis}) == 1
    assert len({id(api.rate_limiter) for api in apis}) == 1
    assert len({id(api.listing_lock) for api in apis}) == 1


def test_backfill_legacy_hypercore_internal_transfers(database: DBHandler) -> None:
    """Legacy HyperCore `subAccountTransfer` / `internalTransfer` rows persisted with
    `notes='Hyperliquid internal transfer'` and no `transfer_direction` are backfilled
    automatically on `query_proprietary_history` even when the time range is already queried.
    """
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.cache import DBCacheStatic
    from rotkehlchen.db.ranges import DBQueryRanges
    from rotkehlchen.history.events.structures.asset_movement import AssetMovement
    from rotkehlchen.tasks.historical_balances import (
        HYPERCORE_BUCKET_PROTOCOL,
        process_historical_balances,
    )
    from rotkehlchen.types import EventMetricKey
    from rotkehlchen.user_messages import MessagesAggregator

    manager, _ = _manager_with_db(database)
    hl_usdc = Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831')
    sub_account = '0x' + '22' * 20
    tx_hash = '0x' + 'aa' * 32
    sub_transfer_entry: dict[str, Any] = {
        'time': 1762300800000,
        'hash': tx_hash,
        'delta': {
            'type': 'subAccountTransfer',
            'usdc': '30.0',
            'user': str(ADDRESS).lower(),
            'destination': sub_account,
        },
    }

    def query_list(self: HyperliquidAPI, payload: dict[str, Any], **kwargs: Any) -> list[dict[str, Any]]:  # noqa: E501
        return [sub_transfer_entry] if payload['type'] == 'userNonFundingLedgerUpdates' else []

    with patch.object(HyperliquidAPI, '_query_list', query_list):
        fresh_events = [
            ev
            for batch in manager.api.iter_ledger_event_batches(
                address=ADDRESS,
                start_ts=Timestamp(1762300000),
                end_ts=Timestamp(1762301000),
            )
            for ev in batch
        ]
    assert len(fresh_events) == 1
    legacy_event = HistoryEvent(
        group_identifier=fresh_events[0].group_identifier,
        sequence_index=fresh_events[0].sequence_index,
        timestamp=fresh_events[0].timestamp,
        location=LOCATION_HYPERLIQUID,
        event_type=HistoryEventType.TRANSFER,
        event_subtype=HistoryEventSubType.NONE,
        asset=hl_usdc,
        amount=FVal('30'),
        location_label=ADDRESS,
        notes='Hyperliquid internal transfer',
        extra_data=None,
    )
    with database.user_write() as write_cursor:
        database.add_asset_identifiers(write_cursor=write_cursor, asset_identifiers=[hl_usdc.identifier])  # noqa: E501
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(
                    location=LOCATION_HYPERLIQUID,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    timestamp=TimestampMS(1762300000000),
                    asset=hl_usdc,
                    amount=FVal('100'),
                    unique_id='hl-backfill-deposit',
                    location_label=ADDRESS,
                ),
                legacy_event,
            ],
        )
        # Mark the full range as already queried so normal sync would skip it
        DBQueryRanges(database).update_used_query_range(
            write_cursor=write_cursor,
            location_string=f'{HYPERLIQUID_CORE_HISTORY_RANGE_PREFIX}_{ADDRESS}',
            queried_ranges=[(Timestamp(0), Timestamp(1762400000))],
        )

    with patch.object(HyperliquidAPI, '_query_list', query_list):
        manager.query_proprietary_history(
            addresses=[ADDRESS],
            from_timestamp=Timestamp(0),
            to_timestamp=Timestamp(1762400000),
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is not None

    process_historical_balances(database, MessagesAggregator())
    with database.conn.read_ctx() as cursor:
        balances = cursor.execute(
            'SELECT protocol, metric_value FROM event_metrics '
            'WHERE metric_key = ? AND location = ? AND location_label = ? AND asset = ? '
            'ORDER BY timestamp',
            (
                EventMetricKey.BALANCE.serialize(),
                LOCATION_HYPERLIQUID,
                ADDRESS,
                hl_usdc.identifier,
            ),
        ).fetchall()
    assert balances == [
        (HYPERCORE_BUCKET_PROTOCOL, '100'),
        (HYPERCORE_BUCKET_PROTOCOL, '70'),
    ]
