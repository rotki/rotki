import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Barrier, Event, Thread
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.chain.bitcoin.btc.constants import BTC_GROUP_IDENTIFIER_PREFIX
from rotkehlchen.chain.bitcoin.types import BitcoinTx
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.oneinch.constants import CPT_ONEINCH_V6
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_DAI, A_ETH, A_USDC, A_USDT, A_WBTC
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.bitcointx import DBBitcoinTx
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EthDepositEventFilterQuery,
    EthWithdrawalFilterQuery,
    EvmEventFilterQuery,
    EvmTransactionsNotDecodedFilterQuery,
    HistoryEventFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntry,
    HistoryBaseEntryType,
    HistoryEvent,
)
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    BITCOIN_LOCATIONS,
    BTCTxId,
    ChainID,
    EvmTransaction,
    EVMTxHash,
    Location,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import EVM_LOCATIONS_TYPE


class _CommitDuringFetchCursor:
    """Let a pending writer commit after COUNT reads its pre-commit snapshot."""

    def __init__(
            self,
            cursor: DBCursor,
            allow_commit: Event,
            write_committed: Event,
    ) -> None:
        self.cursor = cursor
        self.allow_commit = allow_commit
        self.write_committed = write_committed

    def execute(self, statement: str) -> DBCursor:
        return self.cursor.execute(statement)

    def fetchone(self) -> tuple[Any, ...]:
        result = self.cursor.fetchone()
        self.allow_commit.set()
        assert self.write_committed.wait(timeout=10)
        return result


def _insert_history_event_during_count(
        database: DBHandler,
        write_started: Event,
        allow_commit: Event,
        write_committed: Event,
) -> None:
    # Some production history writers use the low-level write context directly
    # (for example event matching), which does not append a commit timestamp write.
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO history_events('
            'entry_type, group_identifier, sequence_index, timestamp, location, '
            'location_label, asset, amount, notes, type, subtype, extra_data, ignored'
            ') SELECT entry_type, ?, sequence_index, timestamp, location, location_label, '
            'asset, amount, notes, type, subtype, extra_data, ignored '
            'FROM history_events LIMIT 1',
            ('RACING-EVENT',),
        )
        write_started.set()
        assert allow_commit.wait(timeout=10)
    write_committed.set()


def test_get_event_mapping_states(database):
    db = DBHistoryEvents(database)
    with db.db.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=deserialize_evm_tx_hash('0x75ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791'),
                sequence_index=1,
                timestamp=TimestampMS(1),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=ONE,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
        db.add_history_events(
            write_cursor=write_cursor,
            history=[
                HistoryEvent(
                    group_identifier=deserialize_evm_tx_hash('0x15ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791'),
                    sequence_index=1,
                    timestamp=TimestampMS(1),
                    location=Location.OPTIMISM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ), HistoryEvent(
                    group_identifier=deserialize_evm_tx_hash('0x25ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791'),
                    sequence_index=1,
                    timestamp=TimestampMS(2),
                    location=Location.OPTIMISM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(2),
                ),
            ],
        )
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=deserialize_evm_tx_hash('0x35ceef8e258c08fc2724c1286da0426cb6ec8df208a9ec269108430c30262791'),
                sequence_index=1,
                timestamp=TimestampMS(3),
                location=Location.OPTIMISM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=ONE,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with db.db.conn.read_ctx() as cursor:
        assert db.get_event_mapping_states(
            cursor=cursor,
            location=None,
        ) == {1: [HistoryMappingState.CUSTOMIZED], 4: [HistoryMappingState.CUSTOMIZED]}
        assert db.get_event_mapping_states(
            cursor=cursor,
            location=Location.ETHEREUM,
        ) == {1: [HistoryMappingState.CUSTOMIZED]}
        assert db.get_event_mapping_states(
            cursor=cursor,
            location=Location.OPTIMISM,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        ) == [4]


def add_history_events_to_db(db: DBHistoryEvents, data: dict[int, tuple[str, TimestampMS, FVal, dict | None]]) -> None:  # noqa: E501
    """Helper function to create HistoryEvent fixtures"""
    with db.db.user_write() as write_cursor:
        for entry in data.values():
            db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    group_identifier=entry[0],
                    sequence_index=1,
                    timestamp=entry[1],
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=entry[2],
                ),
                mapping_values=entry[3],
            )


def add_evm_events_to_db(db: DBHistoryEvents, data: Mapping[int, tuple[EVMTxHash, TimestampMS, FVal, str, str, dict | None]]) -> None:  # noqa: E501
    """Helper function to create EvmEvent fixtures"""
    with db.db.user_write() as write_cursor:
        for entry in data.values():
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=entry[0],
                    sequence_index=1,
                    timestamp=entry[1],
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=entry[2],
                    counterparty=entry[3],
                    address=string_to_evm_address(entry[4]),
                ),
                mapping_values=entry[5],
            )


def add_eth2_events_to_db(db: DBHistoryEvents, data: dict[int, tuple[EVMTxHash, TimestampMS, FVal, str, dict | None]]) -> None:  # noqa: E501
    """Helper function to create fixtures for various Beacon chain staking events"""
    with db.db.user_write() as write_cursor:
        for entry in data.values():
            db.add_history_event(
                write_cursor=write_cursor,
                event=EthDepositEvent(
                    identifier=1,
                    tx_ref=entry[0],
                    validator_index=42,
                    sequence_index=1,
                    timestamp=entry[1],
                    amount=entry[2],
                    depositor=string_to_evm_address(entry[3]),
                ),
                mapping_values=entry[4],
            )


def add_eth_deposit_events_to_db(
        db: DBHistoryEvents,
        data: dict[int, tuple[EVMTxHash, TimestampMS, FVal, str, int]],
) -> None:
    """Helper function to create fixtures for eth deposit events with custom validators."""
    with db.db.user_write() as write_cursor:
        for entry in data.values():
            db.add_history_event(
                write_cursor=write_cursor,
                event=EthDepositEvent(
                    tx_ref=entry[0],
                    validator_index=entry[4],
                    sequence_index=1,
                    timestamp=entry[1],
                    amount=entry[2],
                    depositor=string_to_evm_address(entry[3]),
                ),
            )


def add_eth_withdrawal_events_to_db(
        db: DBHistoryEvents,
        data: dict[int, tuple[int, TimestampMS, FVal, str, bool]],
) -> None:
    """Helper function to create fixtures for eth withdrawal events with custom validators."""
    with db.db.user_write() as write_cursor:
        for entry in data.values():
            db.add_history_event(
                write_cursor=write_cursor,
                event=EthWithdrawalEvent(
                    validator_index=entry[0],
                    timestamp=entry[1],
                    amount=entry[2],
                    withdrawal_address=string_to_evm_address(entry[3]),
                    is_exit=entry[4],
                ),
            )


def test_read_write_events_from_db(database):
    db = DBHistoryEvents(database)
    history_data = {  # mapping of identifier to unique data
        1: ('TEST1', TimestampMS(1), ONE, None),
        2: ('TEST2', TimestampMS(2), FVal(2), None),
        3: ('TEST3', TimestampMS(3), FVal(3), None),
    }
    evm_data = {  # mapping of identifier to unique data
        4: (make_evm_tx_hash(), TimestampMS(4), FVal(4), 'gas', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        5: (make_evm_tx_hash(), TimestampMS(5), FVal(5), 'liquity', '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        6: (make_evm_tx_hash(), TimestampMS(6), FVal(6), 'aave', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe4', None),  # noqa: E501
        7: (make_evm_tx_hash(), TimestampMS(7), FVal(7), 'compound', '0x19222290DD7278Aa3Ddd389Cc1E1d165CC4BAf34', None),  # noqa: E501
    }

    add_history_events_to_db(db, history_data)
    add_evm_events_to_db(db, evm_data)

    # args for creating filter queries
    filter_query_args = [
        (HistoryEventFilterQuery, None),
        (HistoryEventFilterQuery, IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT])),  # noqa: E501
        (EvmEventFilterQuery, IncludeExcludeFilterData(values=[HistoryBaseEntryType.EVM_EVENT])),
    ]

    with db.db.conn.read_ctx() as cursor:
        for filter_query, entry_types in filter_query_args:
            all_events = db.get_history_events(cursor, filter_query.make(entry_types=entry_types), True, False)  # noqa: E501
            for event in all_events:
                if isinstance(event, HistoryEvent):
                    data_entry = history_data[event.identifier]
                    expected_event = HistoryEvent(
                        identifier=event.identifier,
                        group_identifier=data_entry[0],
                        sequence_index=1,
                        timestamp=data_entry[1],
                        location=Location.ETHEREUM,
                        event_type=HistoryEventType.TRADE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=data_entry[2],
                    )
                else:
                    data_entry = evm_data[event.identifier]
                    expected_event = EvmEvent(
                        identifier=event.identifier,
                        tx_ref=data_entry[0],
                        sequence_index=1,
                        timestamp=data_entry[1],
                        location=Location.ETHEREUM,
                        event_type=HistoryEventType.TRADE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=data_entry[2],
                        counterparty=data_entry[3],
                        address=data_entry[4],
                    )
                    assert event == expected_event


def test_edit_history_event_extra_data_preservation(database: DBHandler) -> None:
    """Test that editing events does not wipe extra_data the edit schemas cannot provide.

    Plain history events keep their whole extra_data when the edited event has none
    (their edit schema has no extra_data field), the system-managed
    matched_asset_movement key survives edits that replace extra_data (the asset
    movement form rebuilds it from its fields), and the normal overwrite semantics
    stay intact for evm events whose form round-trips extra_data."""
    db = DBHistoryEvents(database)
    matched = {'group_identifier': 'whatever', 'exchange': 'kraken'}
    plain_event = HistoryEvent(
        group_identifier='TEST1',
        sequence_index=1,
        timestamp=TimestampMS(1),
        location=Location.BITCOIN,
        event_type=HistoryEventType.EXCHANGE_TRANSFER,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=ONE,
        extra_data={'matched_asset_movement': matched, 'other': 1},
    )
    movement_event = AssetMovement(
        timestamp=TimestampMS(2),
        location=Location.KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=ONE,
        extra_data={'address': 'old_address', 'matched_asset_movement': matched},  # set by the asset movement matching task  # noqa: E501
    )
    evm_event = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=1,
        timestamp=TimestampMS(3),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        extra_data={'airdrop': 'uniswap'},
    )
    with db.db.user_write() as write_cursor:
        for event in (plain_event, movement_event, evm_event):
            event.identifier = db.add_history_event(write_cursor=write_cursor, event=event)

    def edited_extra_data(event: HistoryBaseEntry) -> dict | None:
        with db.db.user_write() as write_cursor:
            db.edit_history_event(write_cursor=write_cursor, event=event, mapping_state=None)
            raw = write_cursor.execute(
                'SELECT extra_data FROM history_events WHERE identifier=?',
                (event.identifier,),
            ).fetchone()[0]
        return json.loads(raw) if raw is not None else None

    plain_event.extra_data = None  # the plain event edit schema produces no extra_data
    assert edited_extra_data(plain_event) == {'matched_asset_movement': matched, 'other': 1}

    movement_event.extra_data = {'address': 'new_address'}  # rebuilt from the form fields
    assert edited_extra_data(movement_event) == {
        'address': 'new_address',
        'matched_asset_movement': matched,
    }

    evm_event.extra_data = None  # deliberate clearing keeps working for evm events
    assert edited_extra_data(evm_event) is None


def test_history_events_count_with_chain_filters(database: DBHandler) -> None:
    """Ensure count queries work with chain fields (counterparty/address) filters."""
    db = DBHistoryEvents(database)
    evm_data = {
        1: (make_evm_tx_hash(), TimestampMS(1), ONE, 'aave', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        2: (make_evm_tx_hash(), TimestampMS(2), ONE, 'aave', '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        3: (make_evm_tx_hash(), TimestampMS(3), ONE, 'liquity', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe4', None),  # noqa: E501
    }
    add_evm_events_to_db(db, evm_data)
    add_history_events_to_db(db, {4: ('BASE1', TimestampMS(4), ONE, None)})

    query = EvmEventFilterQuery.make(
        counterparties=['aave'],
        addresses=[string_to_evm_address(evm_data[1][4])],
    )
    with db.db.conn.read_ctx() as cursor:
        count_without_limit, count_with_limit = db.get_history_events_count(
            cursor=cursor,
            query_filter=query,
            aggregate_by_group_ids=False,
            entries_limit=None,
        )
        assert count_without_limit == 1
        assert count_with_limit == 1

        events = db.get_history_events(
            cursor=cursor,
            filter_query=query,
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(events) == 1
        assert isinstance(events[0], EvmEvent)
        assert events[0].counterparty == 'aave'
        assert events[0].address == string_to_evm_address(evm_data[1][4])


def test_history_events_count_with_eth_deposit_filters(database: DBHandler) -> None:
    """Ensure count queries work with eth deposit tx_ref filters."""
    db = DBHistoryEvents(database)
    tx_hash_1 = make_evm_tx_hash()
    tx_hash_2 = make_evm_tx_hash()
    deposit_data = {
        1: (tx_hash_1, TimestampMS(10), ONE, '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', 42),
        2: (tx_hash_2, TimestampMS(11), ONE, '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', 84),
    }
    add_eth_deposit_events_to_db(db, deposit_data)

    query = EthDepositEventFilterQuery.make(
        tx_hashes=[tx_hash_1],
    )
    with db.db.conn.read_ctx() as cursor:
        count_without_limit, count_with_limit = db.get_history_events_count(
            cursor=cursor,
            query_filter=query,
            aggregate_by_group_ids=False,
            entries_limit=None,
        )
        assert count_without_limit == 1
        assert count_with_limit == 1

        events = db.get_history_events(
            cursor=cursor,
            filter_query=query,
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(events) == 1
        assert isinstance(events[0], EthDepositEvent)
        assert events[0].validator_index == 42
        assert events[0].tx_ref == tx_hash_1


def test_history_events_count_with_eth_withdrawal_filters(database: DBHandler) -> None:
    """Ensure count queries work with eth withdrawal validator filters."""
    db = DBHistoryEvents(database)
    withdrawal_data = {
        1: (7, TimestampMS(20), ONE, '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', True),
        2: (9, TimestampMS(21), ONE, '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', False),
    }
    add_eth_withdrawal_events_to_db(db, withdrawal_data)

    query = EthWithdrawalFilterQuery.make(
        validator_indices=[7],
    )
    with db.db.conn.read_ctx() as cursor:
        count_without_limit, count_with_limit = db.get_history_events_count(
            cursor=cursor,
            query_filter=query,
            aggregate_by_group_ids=False,
            entries_limit=None,
        )
        assert count_without_limit == 1
        assert count_with_limit == 1

        events = db.get_history_events(
            cursor=cursor,
            filter_query=query,
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(events) == 1
        assert isinstance(events[0], EthWithdrawalEvent)
        assert events[0].validator_index == 7


@pytest.mark.parametrize(
    ('entries_limit', 'aggregate_by_group_ids'), [(None, False), (None, True), (FREE_HISTORY_EVENTS_LIMIT, False), (FREE_HISTORY_EVENTS_LIMIT, True)],  # noqa: E501
)
def test_read_write_customized_events_from_db(database: DBHandler, entries_limit: int, aggregate_by_group_ids: bool) -> None:  # noqa: E501
    """Tests filtering for fetching only the customized events"""
    db = DBHistoryEvents(database)
    history_data = {
        1: ('TEST1', TimestampMS(1000), ONE, None),
        2: ('TEST2', TimestampMS(2000), FVal(2), {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}),  # noqa: E501
        3: ('TEST3', TimestampMS(3000), FVal(3), {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}),  # noqa: E501
    }

    tx_hashes = [make_evm_tx_hash() for x in range(5)]
    evm_data = {
        4: (tx_hashes[0], TimestampMS(4), FVal(4), 'gas', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        5: (tx_hashes[1], TimestampMS(5), FVal(5), 'liquity', '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        6: (tx_hashes[2], TimestampMS(6), FVal(6), 'aave', '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe4', {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}),  # noqa: E501
    }
    eth2_data = {
        7: (tx_hashes[3], TimestampMS(7), FVal(6), '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', None),  # noqa: E501
        8: (tx_hashes[4], TimestampMS(8), FVal(8), '0x85222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5', {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}),  # noqa: E501
    }

    add_history_events_to_db(db, history_data)
    add_evm_events_to_db(db, evm_data)
    add_eth2_events_to_db(db, eth2_data)

    filter_query_args: list[
        tuple[
            type[HistoryEventFilterQuery | (EvmEventFilterQuery | EthDepositEventFilterQuery)],
            dict[str, Any],
        ]
    ] = [
        (HistoryEventFilterQuery, {'entry_types': IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT]), 'state_markers': [HistoryMappingState.CUSTOMIZED]}),  # noqa: E501
        (HistoryEventFilterQuery, {'entry_types': IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT]), 'state_markers': [HistoryMappingState.CUSTOMIZED], 'from_ts': Timestamp(3)}),  # noqa: E501
        (EvmEventFilterQuery, {'entry_types': IncludeExcludeFilterData(values=[HistoryBaseEntryType.EVM_EVENT]), 'state_markers': [HistoryMappingState.CUSTOMIZED]}),  # noqa: E501
        (EthDepositEventFilterQuery, {'entry_types': IncludeExcludeFilterData(values=[HistoryBaseEntryType.ETH_DEPOSIT_EVENT]), 'state_markers': [HistoryMappingState.CUSTOMIZED]}),  # noqa: E501
    ]
    expected_identifiers = [
        ['TEST2', 'TEST3'],
        ['TEST3'],
        [tx_hashes[2]],
        [tx_hashes[4]],
    ]

    with db.db.conn.read_ctx() as cursor:
        for (filtering_class, filter_args), expected_ids in zip(filter_query_args, expected_identifiers, strict=True):  # noqa: E501
            events = db.get_history_events(
                cursor=cursor,
                filter_query=filtering_class.make(**filter_args),
                entries_limit=entries_limit,
                aggregate_by_group_ids=aggregate_by_group_ids,
            )
            if aggregate_by_group_ids is False:  # don't check the grouping case. Just make sure no exception is raised  # noqa: E501
                filtered_ids = [x.tx_ref if isinstance(x, EvmEvent) else x.group_identifier for x in events]  # type: ignore  # events are not tuples when aggregate_by_group_ids is False  # noqa: E501
                assert filtered_ids == expected_ids

            db.get_history_events_count(  # don't check result, just check for exception
                cursor=cursor,
                query_filter=filtering_class.make(**filter_args),
                aggregate_by_group_ids=aggregate_by_group_ids,
                entries_limit=entries_limit,
            )


def test_read_write_virtual_events_from_db(database: DBHandler) -> None:
    add_history_events_to_db(DBHistoryEvents(database), {
        1: ('TEST1', TimestampMS(1000), ONE, None),
        2: ('TEST2', TimestampMS(2000), FVal(2), {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.PROFIT_ADJUSTMENT}),  # noqa: E501
        3: ('TEST3', TimestampMS(3000), FVal(3), None),
    })
    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                entry_types=IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT]),
                state_markers=[HistoryMappingState.PROFIT_ADJUSTMENT],
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(events) == 1
        assert events[0].group_identifier == 'TEST2'


def test_delete_last_event(database):
    """
    Test that if last event in a group is being deleted and it's not an EVM event,
    then the deletion is allowed.
    """
    db = DBHistoryEvents(database)
    with db.db.user_write() as write_cursor:
        withdrawal_group_identifier = db.add_history_event(
            write_cursor=write_cursor,
            event=EthWithdrawalEvent(
                validator_index=1000,
                timestamp=TimestampMS(1683115229000),
                amount=ONE,
                withdrawal_address=make_evm_address(),
                is_exit=True,
            ),
        )
        evm_group_identifier = db.add_history_event(
            write_cursor=write_cursor,
            event=make_ethereum_event(index=1),
        )
        bitcoin_identifier = db.add_history_event(
            write_cursor=write_cursor,
            event=BitcoinEvent(
                tx_ref=BTCTxId('a' * 64),
                sequence_index=0,
                timestamp=TimestampMS(1683115229000),
                location=Location.BITCOIN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=ONE,
            ),
        )
    with db.db.conn.read_ctx() as cursor:
        assert len(db.get_history_events_internal(cursor, HistoryEventFilterQuery.make())) == 3

    msg = db.delete_history_events_by_identifier(identifiers=[withdrawal_group_identifier])
    assert msg is None
    with db.db.conn.read_ctx() as cursor:
        assert len(db.get_history_events_internal(cursor, HistoryEventFilterQuery.make())) == 2, 'Only the transaction events should be left'  # noqa: E501

    msg = db.delete_history_events_by_identifier(identifiers=[evm_group_identifier])
    assert 'was the last event of a transaction' in msg

    # a bitcoin event is guarded the same way. Its transaction stays marked as decoded, so
    # deleting the last event of it would leave nothing to find the transaction by.
    msg = db.delete_history_events_by_identifier(identifiers=[bitcoin_identifier])
    assert 'was the last event of a transaction' in msg
    with db.db.conn.read_ctx() as cursor:
        assert len(db.get_history_events_internal(cursor, HistoryEventFilterQuery.make())) == 2, 'the transaction events should be left'  # noqa: E501


def test_get_history_events_free_filter(database: DBHandler):
    """Test that the history events filter works consistently with has_premium=True/False"""
    history_events = DBHistoryEvents(database=database)
    group_identifiers = [str(make_evm_tx_hash()) for _ in range(6)]
    dummy_events = (
        AssetMovement(
            group_identifier=group_identifiers[5],
            timestamp=TimestampMS(1000),
            location=Location.KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=ONE,
        ), HistoryEvent(
            group_identifier=group_identifiers[0],
            sequence_index=0,
            timestamp=TimestampMS(1000),
            location=Location.OPTIMISM,
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        ), HistoryEvent(
            group_identifier=group_identifiers[1],
            sequence_index=0,
            timestamp=TimestampMS(2000),
            location=Location.OPTIMISM,
            event_type=HistoryEventType.TRADE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(2),
        ), HistoryEvent(
            group_identifier=group_identifiers[1],
            sequence_index=1,
            timestamp=TimestampMS(2000),
            location=Location.COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDC,
            amount=FVal(1000),
        ), HistoryEvent(
            group_identifier=group_identifiers[2],
            sequence_index=0,
            timestamp=TimestampMS(3000),
            location=Location.BLOCKCHAIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT,
            amount=FVal(5),
        ), HistoryEvent(
            group_identifier=group_identifiers[2],
            sequence_index=1,
            timestamp=TimestampMS(3000),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT,
            amount=FVal('1.5'),
        ), HistoryEvent(
            group_identifier=group_identifiers[2],
            sequence_index=2,
            timestamp=TimestampMS(3000),
            location=Location.COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT,
            amount=FVal('0.02762431'),
        ), HistoryEvent(
            group_identifier=group_identifiers[3],
            sequence_index=0,
            timestamp=TimestampMS(4000),
            location=Location.COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT,
            amount=FVal('0.000076'),
        ), HistoryEvent(
            group_identifier=group_identifiers[3],
            sequence_index=1,
            timestamp=TimestampMS(4000),
            location=Location.COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
        ), HistoryEvent(
            group_identifier=group_identifiers[3],
            sequence_index=2,
            timestamp=TimestampMS(4000),
            location=Location.COINBASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(1000),
        ), HistoryEvent(
            group_identifier=group_identifiers[4],
            sequence_index=0,
            timestamp=TimestampMS(5000),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDT,
            amount=ONE,
        ),
    )
    with database.conn.write_ctx() as write_cursor:
        history_events.add_history_events(  # add dummy history events
            write_cursor=write_cursor,
            history=dummy_events,
        )
        database.add_to_ignored_assets(
            write_cursor=write_cursor,
            asset=A_USDC,
        )

    with database.conn.read_ctx() as cursor:
        # free and premium results should be same with len(events) < FREE_LIMIT
        for filters in (  # trying different filters with some combinations
            HistoryEventFilterQuery.make(location=Location.OPTIMISM),
            HistoryEventFilterQuery.make(assets=(A_ETH,)),
            HistoryEventFilterQuery.make(assets=(A_ETH,), location=Location.COINBASE),
            HistoryEventFilterQuery.make(from_ts=Timestamp(2)),
            HistoryEventFilterQuery.make(assets=(A_USDT,), to_ts=Timestamp(3)),
            HistoryEventFilterQuery.make(location=Location.KRAKEN),
            HistoryEventFilterQuery.make(exclude_ignored_assets=True),
        ):
            assert history_events.get_history_events(  # when grouping
                cursor=cursor,
                filter_query=filters,
                entries_limit=None,
                aggregate_by_group_ids=True,
            ) == history_events.get_history_events(
                cursor=cursor,
                filter_query=filters,
                entries_limit=None,
                aggregate_by_group_ids=True,
            ) != []
            assert history_events.get_history_events(  # when not grouping
                cursor=cursor,
                filter_query=filters,
                entries_limit=None,
                aggregate_by_group_ids=False,
            ) == history_events.get_history_events(
                cursor=cursor,
                filter_query=filters,
                entries_limit=None,
                aggregate_by_group_ids=False,
            ) != []

        with patch(target='rotkehlchen.tests.db.test_history_events.FREE_HISTORY_EVENTS_LIMIT', new=3):  # noqa: E501
            for filters in (  # trying different filters with some combinations
                HistoryEventFilterQuery.make(event_subtypes=[HistoryEventSubType.NONE]),
                HistoryEventFilterQuery.make(assets=(A_ETH, A_USDT)),
                HistoryEventFilterQuery.make(from_ts=Timestamp(2)),
                HistoryEventFilterQuery.make(assets=(A_ETH, A_USDC, A_USDT)),
                HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            ):
                premium_grouped_result = history_events.get_history_events_internal(  # when grouping  # noqa: E501
                    cursor=cursor,
                    filter_query=filters,
                    aggregate_by_group_ids=True,
                )
                assert len(premium_grouped_result) > 3
                free_grouped_result = history_events.get_history_events(
                    cursor=cursor,
                    filter_query=filters,
                    entries_limit=FREE_HISTORY_EVENTS_LIMIT,
                    aggregate_by_group_ids=True,
                )
                assert len(free_grouped_result) == min(3, len(premium_grouped_result))
                assert free_grouped_result == premium_grouped_result[-3:]
                premium_result = history_events.get_history_events_internal(  # when not grouping
                    cursor=cursor,
                    filter_query=filters,
                    aggregate_by_group_ids=False,
                )
                assert len(premium_result) > 3
                free_result = history_events.get_history_events(
                    cursor=cursor,
                    filter_query=filters,
                    entries_limit=FREE_HISTORY_EVENTS_LIMIT,
                    aggregate_by_group_ids=False,
                )
                for free_event in free_result:
                    assert free_event.identifier is not None
                    assert free_event.identifier > 3, 'Free sub-events should be from the latest 3 event groups'  # noqa: E501


def _make_paginated_filter(limit: int, offset: int) -> HistoryEventFilterQuery:
    return HistoryEventFilterQuery.make(
        order_by_rules=[('timestamp', False), ('sequence_index', True)],
        limit=limit,
        offset=offset,
    )


def test_pagination_with_entries_limit(database: DBHandler) -> None:
    """Test that LIMIT/OFFSET pagination composes correctly with the subscription
    entries limit. The limit restricts the visible universe to the newest N event
    groups and pagination pages within it: pages inside the cap fill normally, the
    boundary page truncates and pages beyond it are empty.

    Regression test for the pagination living in the same SELECT as the ORDER BY
    instead of an outer wrapping query.
    """
    history_events = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        history_events.add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier=f'group_{group}',
                sequence_index=sequence_index,
                timestamp=TimestampMS(group * 1000),
                location=Location.KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ) for group in range(1, 11) for sequence_index in range(2)],
        )

    with database.conn.read_ctx() as cursor:
        # with entries_limit=5 only the 5 newest groups (group_10..group_6) are visible
        assert [(num, event.group_identifier) for num, event in history_events.get_history_events(
            cursor=cursor,
            filter_query=_make_paginated_filter(limit=2, offset=0),
            entries_limit=5,
            aggregate_by_group_ids=True,
        )] == [(2, 'group_10'), (2, 'group_9')]
        assert [(num, event.group_identifier) for num, event in history_events.get_history_events(
            cursor=cursor,
            filter_query=_make_paginated_filter(limit=2, offset=4),  # page straddling the cap
            entries_limit=5,
            aggregate_by_group_ids=True,
        )] == [(2, 'group_6')]
        assert history_events.get_history_events(
            cursor=cursor,
            filter_query=_make_paginated_filter(limit=2, offset=6),  # page beyond the cap
            entries_limit=5,
            aggregate_by_group_ids=True,
        ) == []

        # when not grouping the 5 visible groups contain 10 events
        assert [event.group_identifier for event in history_events.get_history_events(
            cursor=cursor,
            filter_query=_make_paginated_filter(limit=4, offset=8),
            entries_limit=5,
            aggregate_by_group_ids=False,
        )] == ['group_6', 'group_6']
        assert history_events.get_history_events(
            cursor=cursor,
            filter_query=_make_paginated_filter(limit=4, offset=12),
            entries_limit=5,
            aggregate_by_group_ids=False,
        ) == []


def test_history_events_with_ignored_groups_excluding_assets(database: DBHandler) -> None:
    db = DBHistoryEvents(database)
    group_identifier = 'group_with_ignored_asset'
    timestamp = TimestampMS(1)
    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[
                HistoryEvent(
                    group_identifier=group_identifier,
                    sequence_index=1,
                    timestamp=timestamp,
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_ETH,
                    amount=ONE,
                ),
                HistoryEvent(
                    group_identifier=group_identifier,
                    sequence_index=2,
                    timestamp=timestamp,
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_WBTC,
                    amount=ONE,
                ),
            ],
        )
        database.add_to_ignored_assets(write_cursor, A_WBTC)

    with database.conn.read_ctx() as cursor:
        events_result_excluding = db.get_history_events_and_limit_info(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(exclude_ignored_assets=True),
            entries_limit=None,
            match_exact_events=True,
            aggregate_by_group_ids=False,
        )
        events_result_including = db.get_history_events_and_limit_info(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(exclude_ignored_assets=False),
            entries_limit=None,
            match_exact_events=True,
            aggregate_by_group_ids=False,
        )

    events_excluding: list[HistoryBaseEntry] = events_result_excluding.events  # type: ignore[assignment]  # filter uses aggregate_by_group_ids=False.
    assert len(events_excluding) == 1
    assert events_excluding[0].asset == A_ETH
    # With the window function fix, ignored_group_identifiers is detected even when excluding
    assert events_result_excluding.ignored_group_identifiers == {group_identifier}
    assert events_result_including.ignored_group_identifiers == {group_identifier}


@pytest.mark.parametrize('start_with_valid_premium', [True, False])
def test_match_exact_events(database: DBHandler, start_with_valid_premium: bool) -> None:
    """Test that when toggling the match with exact events options
    we receive the expected number of events in both free and premium tiers
    """
    db = DBHistoryEvents(database)
    timestamp, account = TimestampMS(0), make_evm_address()
    entries_limit = None if start_with_valid_premium else FREE_HISTORY_EVENTS_LIMIT
    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=(tx_hash := make_evm_tx_hash()),
                    sequence_index=0,
                    timestamp=timestamp,
                    location=Location.BASE,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.FEE,
                    asset=A_ETH,
                    amount=FVal(gas := '1.6'),
                    location_label=account,
                    notes=f'Burn {gas} ETH for gas',
                    counterparty=CPT_GAS,
                ), EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=2,
                    timestamp=timestamp,
                    location=Location.BASE,
                    event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.APPROVE,
                    asset=A_DAI,
                    amount=ZERO,
                    location_label=account,
                    notes=f'Revoke DAI spending approval of {account} by {CPT_ONEINCH_V6}',
                ), EvmSwapEvent(
                    tx_ref=tx_hash,
                    sequence_index=3,
                    timestamp=timestamp,
                    location=Location.BASE,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_DAI,
                    amount=FVal(swap_amount := FVal(3)),
                    location_label=account,
                    notes=f'Swap {swap_amount} DAI in 1inch-v6',
                    counterparty=CPT_ONEINCH_V6,
                ), EvmSwapEvent(
                    tx_ref=tx_hash,
                    sequence_index=4,
                    timestamp=timestamp,
                    location=Location.BASE,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_ETH,
                    amount=FVal(receive_amount := 5),
                    location_label=account,
                    notes=f'Receive {receive_amount} ETH as a result of a 1inch-v6 swap',
                    counterparty=CPT_ONEINCH_V6,
                ),
            ],
        )

    with database.conn.read_ctx() as cursor:
        result_match = db.get_history_events(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(assets=(A_DAI,)),
            entries_limit=entries_limit,
            aggregate_by_group_ids=False,
            match_exact_events=True,
        )
        result_no_match = db.get_history_events(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(assets=(A_DAI,)),
            entries_limit=entries_limit,
            aggregate_by_group_ids=False,
            match_exact_events=False,
        )

    assert len(result_match) == 2 and len(result_no_match) == 4
    assert all(entry.asset == A_DAI for entry in result_match)

    # also check the case of grouping by id
    with database.conn.read_ctx() as cursor:
        result_match_grouped = db.get_history_events(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(assets=(A_DAI,)),
            entries_limit=entries_limit,
            aggregate_by_group_ids=True,
            match_exact_events=True,
        )
        result_no_match_grouped = db.get_history_events(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(assets=(A_DAI,)),
            entries_limit=entries_limit,
            aggregate_by_group_ids=True,
            match_exact_events=False,
        )
        assert result_match_grouped[0][0] == 2 and result_no_match_grouped[0][0] == 4
        assert result_match_grouped[0][1].asset == A_DAI
        assert result_match_grouped[0][1].asset == A_DAI


@pytest.mark.accounting_update
def test_event_modification_tracks_earliest_timestamp(database: DBHandler) -> None:
    db = DBHistoryEvents(database)
    event_ts_key = DBCacheStatic.STALE_BALANCES_FROM_TS.value
    modification_ts_key = DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone() is None

    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[(eth_event := HistoryEvent(
                group_identifier='TEST1',
                sequence_index=1,
                timestamp=TimestampMS(3000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )), HistoryEvent(
                group_identifier='TEST2',
                sequence_index=1,
                timestamp=(ts_2000 := TimestampMS(2000)),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=ONE,
            )],
        )

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == ts_2000  # global minimum across all assets
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (modification_ts_key,),
        ).fetchone()[0]) > 0

    with database.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='TEST3',
                sequence_index=1,
                timestamp=(ts_1000 := TimestampMS(1000)),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == ts_1000  # updated to earlier timestamp

    # add event at later timestamp 5000 and cache should remain at 1000
    with database.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='TEST4',
                sequence_index=1,
                timestamp=TimestampMS(5000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == ts_1000  # remains at minimum

    # edit notes only and _mark_events_modified should NOT be called
    with (
        patch.object(db, '_mark_events_modified') as mock_mark,
        database.user_write() as write_cursor,
    ):
        eth_event.identifier = 1
        eth_event.notes = 'Updated notes'
        db.edit_history_event(
            write_cursor=write_cursor,
            event=eth_event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
        mock_mark.assert_not_called()

    # edit asset and should update cache
    with database.user_write() as write_cursor:
        eth_event.asset = A_DAI
        db.edit_history_event(
            write_cursor=write_cursor,
            event=eth_event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == ts_1000  # still the global minimum

    # test purge_exchange_data updates cache via delete_events_and_track
    with database.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='KRAKEN1',
                sequence_index=1,
                timestamp=(ts_500 := TimestampMS(500)),
                location=Location.KRAKEN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=ONE,
            ),
        )
        database.purge_exchange_data(write_cursor=write_cursor, location=Location.KRAKEN)

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == ts_500  # updated to deleted event's timestamp


@pytest.mark.accounting_update
def test_modification_ts_updated_on_each_modification(database: DBHandler) -> None:
    db = DBHistoryEvents(database)
    event_ts_key = DBCacheStatic.STALE_BALANCES_FROM_TS.value
    modification_ts_key = DBCacheStatic.STALE_BALANCES_MODIFICATION_TS.value

    with database.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='TEST1',
                sequence_index=1,
                timestamp=TimestampMS(1000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        modification_ts1 = int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (modification_ts_key,),
        ).fetchone()[0])

    time.sleep(0.01)  # ensure different modification_ts between events

    with database.user_write() as write_cursor:
        db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='TEST2',
                sequence_index=1,
                timestamp=TimestampMS(2000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (event_ts_key,),
        ).fetchone()[0]) == 1000
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (modification_ts_key,),
        ).fetchone()[0]) >= modification_ts1


def test_get_history_event_group_position(database: DBHandler) -> None:
    """Test that get_history_event_group_position returns the correct 0-based position
    of a group in the filtered and sorted (timestamp DESC) list of groups.
    """
    db = DBHistoryEvents(database)

    # Create events with different timestamps and group identifiers.
    # Groups sorted by timestamp DESC: GROUP5 (5000), GROUP4 (4000), GROUP3 (3000),
    # GROUP2 (2000), GROUP1 (1000) at positions 0, 1, 2, 3, 4 respectively.
    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='GROUP1',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=ONE,
            ), HistoryEvent(
                group_identifier='GROUP2',
                sequence_index=0,
                timestamp=TimestampMS(2000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                amount=FVal(2),
            ), HistoryEvent(
                group_identifier='GROUP3',
                sequence_index=0,
                timestamp=TimestampMS(3000),
                location=Location.OPTIMISM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal(3),
            ), HistoryEvent(
                group_identifier='GROUP4',
                sequence_index=0,
                timestamp=TimestampMS(4000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                asset=A_USDC,
                amount=FVal(100),
            ), HistoryEvent(
                group_identifier='GROUP5',
                sequence_index=0,
                timestamp=TimestampMS(5000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal(5),
            )],
        )

    # Test positions with no filter (all events)
    filter_query = HistoryEventFilterQuery.make()

    # Most recent group (timestamp 5000) should be at position 0
    assert db.get_history_event_group_position('GROUP5', filter_query) == 0
    # Second most recent (timestamp 4000) should be at position 1
    assert db.get_history_event_group_position('GROUP4', filter_query) == 1
    # Middle group (timestamp 3000) should be at position 2
    assert db.get_history_event_group_position('GROUP3', filter_query) == 2
    # Earlier group (timestamp 2000) should be at position 3
    assert db.get_history_event_group_position('GROUP2', filter_query) == 3
    # Oldest group (timestamp 1000) should be at position 4
    assert db.get_history_event_group_position('GROUP1', filter_query) == 4

    # Test with a non-existent group
    assert db.get_history_event_group_position('NONEXISTENT', filter_query) is None

    # Test with location filter - only Ethereum events
    # Groups: GROUP5, GROUP4, GROUP2, GROUP1 (GROUP3 is on Optimism)
    # Positions: 0, 1, 2, 3
    eth_filter = HistoryEventFilterQuery.make(location=Location.ETHEREUM)
    assert db.get_history_event_group_position('GROUP5', eth_filter) == 0
    assert db.get_history_event_group_position('GROUP4', eth_filter) == 1
    assert db.get_history_event_group_position('GROUP2', eth_filter) == 2
    assert db.get_history_event_group_position('GROUP1', eth_filter) == 3
    # GROUP3 is not in Ethereum, so it should return None
    assert db.get_history_event_group_position('GROUP3', eth_filter) is None

    # Test with asset filter - only ETH events
    # Groups: GROUP5, GROUP3, GROUP1 (only these have ETH)
    # Positions: 0, 1, 2
    eth_asset_filter = HistoryEventFilterQuery.make(assets=(A_ETH,))
    assert db.get_history_event_group_position('GROUP5', eth_asset_filter) == 0
    assert db.get_history_event_group_position('GROUP3', eth_asset_filter) == 1
    assert db.get_history_event_group_position('GROUP1', eth_asset_filter) == 2
    # GROUP2 has BTC, GROUP4 has USDC - should return None
    assert db.get_history_event_group_position('GROUP2', eth_asset_filter) is None
    assert db.get_history_event_group_position('GROUP4', eth_asset_filter) is None


def test_get_history_event_group_position_with_same_timestamp(database: DBHandler) -> None:
    """Test that groups with the same timestamp are ordered by group_identifier as tiebreaker."""
    db = DBHistoryEvents(database)

    # Create events with the same timestamp but different group identifiers.
    # With same timestamp, groups are sorted by group_identifier alphabetically.
    # Alphabetically: GROUP_A, GROUP_B, GROUP_C. Position counts groups before target,
    # so GROUP_A=0, GROUP_B=1, GROUP_C=2.
    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='GROUP_B',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ), HistoryEvent(
                group_identifier='GROUP_A',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ), HistoryEvent(
                group_identifier='GROUP_C',
                sequence_index=0,
                timestamp=TimestampMS(1000),
                location=Location.ETHEREUM,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )],
        )

    filter_query = HistoryEventFilterQuery.make()
    assert db.get_history_event_group_position('GROUP_A', filter_query) == 0
    assert db.get_history_event_group_position('GROUP_B', filter_query) == 1
    assert db.get_history_event_group_position('GROUP_C', filter_query) == 2


def test_matched_filter_returns_canonical_entries(database: DBHandler) -> None:
    """Test that filtering by MATCHED returns only the canonical (movement) side per group.

    When matching, the MATCHED marker is placed on the matched_event (right_event_id in
    history_event_links). The filter should return only the movement side (left_event_id)
    so that process_matched_asset_movements can fetch the linked events in post-processing.
    This prevents page_size=N from returning fewer than N results.

    Setup:
    - Group A: movement (COINBASE, id=1) -> onchain event (ETHEREUM, id=2), MATCHED on id=2
    - Group B: movement (KRAKEN, id=3) -> onchain event (ETHEREUM, id=4), MATCHED on id=4
    - Group C: adjustment event (id=5) with MATCHED marker, no link (standalone)
    - Group D: unrelated event (COINBASE), no marker, no link

    Expected:
    - markers=[MATCHED]: returns movements (1, 3) + standalone adjustment (5), not onchain (2, 4)
    - markers=[MATCHED] + location=COINBASE: returns only movement 1
    - markers=[MATCHED] + limit=2: returns exactly 2 results (not fewer due to dedup)
    - markers=[CUSTOMIZED]: returns nothing
    """
    db = DBHistoryEvents(database)
    link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    matched = HistoryMappingState.MATCHED.serialize_for_db()

    with database.user_write() as write_cursor:
        db.add_history_events(
            write_cursor=write_cursor,
            history=[
                AssetMovement(  # group A movement (left side of link)
                    identifier=(movement_a_id := 1),
                    group_identifier='GROUP_A',
                    timestamp=TimestampMS(1000),
                    location=Location.COINBASE,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_ETH,
                    amount=ONE,
                ), HistoryEvent(  # group A onchain event (right side of link, gets MATCHED)
                    identifier=(onchain_a_id := 2),
                    group_identifier='GROUP_A_ONCHAIN',
                    sequence_index=0,
                    timestamp=TimestampMS(1000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ), AssetMovement(  # group B movement (left side of link)
                    identifier=(movement_b_id := 3),
                    group_identifier='GROUP_B',
                    timestamp=TimestampMS(2000),
                    location=Location.KRAKEN,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    asset=A_ETH,
                    amount=FVal(2),
                ), HistoryEvent(  # group B onchain event (right side of link, gets MATCHED)
                    identifier=(onchain_b_id := 4),
                    group_identifier='GROUP_B_ONCHAIN',
                    sequence_index=0,
                    timestamp=TimestampMS(2000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(2),
                ), HistoryEvent(  # group C: standalone adjustment with MATCHED, no link
                    identifier=(adjustment_id := 5),
                    group_identifier='GROUP_C',
                    sequence_index=0,
                    timestamp=TimestampMS(3000),
                    location=Location.COINBASE,
                    event_type=HistoryEventType.EXCHANGE_ADJUSTMENT,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_ETH,
                    amount=FVal('0.001'),
                ), HistoryEvent(  # group D: unrelated event, no marker, no link
                    group_identifier='GROUP_D',
                    sequence_index=0,
                    timestamp=TimestampMS(4000),
                    location=Location.COINBASE,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(3),
                ),
            ],
        )
        # MATCHED markers on the right (matched) side of each link + standalone adjustment
        write_cursor.executemany(
            'INSERT OR IGNORE INTO history_events_mappings(parent_identifier, name, value) '
            'VALUES(?, ?, ?)',
            [
                (onchain_a_id, HISTORY_MAPPING_KEY_STATE, matched),
                (onchain_b_id, HISTORY_MAPPING_KEY_STATE, matched),
                (adjustment_id, HISTORY_MAPPING_KEY_STATE, matched),
            ],
        )
        # links: movement (left) -> onchain (right)
        write_cursor.executemany(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES(?, ?, ?)',
            [(movement_a_id, onchain_a_id, link_type), (movement_b_id, onchain_b_id, link_type)],
        )

    with database.conn.read_ctx() as cursor:
        # MATCHED filter returns only movements + standalone adjustment (not onchain events)
        all_matched = db.get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                state_markers=[HistoryMappingState.MATCHED],
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert {e.identifier for e in all_matched} == {movement_a_id, movement_b_id, adjustment_id}

        # MATCHED + location=COINBASE returns only coinbase movement + coinbase adjustment
        coinbase_matched = db.get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                state_markers=[HistoryMappingState.MATCHED],
                location=Location.COINBASE,
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert {e.identifier for e in coinbase_matched} == {movement_a_id, adjustment_id}

        # MATCHED + limit=2 returns exactly 2 results (pagination not halved by linked events)
        paginated = db.get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                state_markers=[HistoryMappingState.MATCHED],
                limit=2,
                offset=0,
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(paginated) == 2

        # CUSTOMIZED returns nothing
        customized = db.get_history_events(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                state_markers=[HistoryMappingState.CUSTOMIZED],
            ),
            entries_limit=None,
            aggregate_by_group_ids=False,
        )
        assert len(customized) == 0


def _setup_two_evm_transactions(database: DBHandler) -> tuple[EVMTxHash, EVMTxHash]:
    """Helper to create two EVM transactions in the database and return their hashes."""
    tx_hash_a, tx_hash_b = make_evm_tx_hash(), make_evm_tx_hash()
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=tx_hash_a,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(1000),
                block_number=1,
                from_address=make_evm_address(),
                to_address=make_evm_address(),
                value=0,
                gas=21000,
                gas_price=1000000000,
                gas_used=21000,
                input_data=b'',
                nonce=0,
            ), EvmTransaction(
                tx_hash=tx_hash_b,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(2000),
                block_number=2,
                from_address=make_evm_address(),
                to_address=make_evm_address(),
                value=0,
                gas=21000,
                gas_price=1000000000,
                gas_used=21000,
                input_data=b'',
                nonce=1,
            )],
            relevant_address=None,
        )
    return tx_hash_a, tx_hash_b


def test_delete_location_events_customized_handling(database: DBHandler) -> None:
    """Verifies that delete_location_events handles customized events correctly based on
    the customized_handling parameter.

    With 'preserve_transactions': all events in a transaction with a customized event are kept.
    With default 'preserve_events': only the individual customized event is kept.

    1. Create two EVM transactions (tx_a with 3 events, tx_b with 2 events)
    2. Mark one event in tx_a as customized
    3. Call delete_location_events with customized_handling='preserve_transactions'
    4. Assert all 3 events in tx_a are preserved, all events in tx_b are deleted
    5. Re-insert tx_b's events
    6. Call delete_location_events with default customized_handling
    7. Assert only the customized event is preserved, all siblings are deleted
    """
    tx_hash_a, tx_hash_b = _setup_two_evm_transactions(database)
    db = DBHistoryEvents(database)

    with database.user_write() as write_cursor:
        customized_id = None
        for seq_idx in range(3):
            if (identifier := db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_a,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(1000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
                mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED} if seq_idx == 1 else None,  # noqa: E501
            )) and seq_idx == 1:
                customized_id = identifier
        for seq_idx in range(2):
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_b,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(2000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
            )

        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 5

        # preserve_transactions: all events in tx_a are kept, tx_b's are deleted
        db.delete_location_events(
            write_cursor=write_cursor,
            location=Location.ETHEREUM,
            address=None,
            customized_handling='preserve_transactions',
        )
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 3
        assert len({row[0] for row in write_cursor.execute(
            'SELECT DISTINCT group_identifier FROM history_events',
        ).fetchall()}) == 1  # only tx_a's group_identifier remains

        # default (preserve_events): only the customized event is kept
        db.delete_location_events(
            write_cursor=write_cursor,
            location=Location.ETHEREUM,
            address=None,
        )
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 1
        assert write_cursor.execute(
            'SELECT identifier FROM history_events',
        ).fetchone()[0] == customized_id


def test_delete_events_by_tx_ref_preserves_customized_transaction(database: DBHandler) -> None:
    """Verifies that delete_events_by_tx_ref with customized_handling='preserve_transactions'
    preserves all events in a transaction when any event is customized.

    1. Create two EVM transactions (tx_a with 2 events, tx_b with 2 events)
    2. Mark one event in tx_a as customized
    3. Call delete_events_by_tx_ref for both tx_refs with 'preserve_transactions'
    4. Assert all events in tx_a are preserved, all events in tx_b are deleted
    """
    tx_hash_a, tx_hash_b = _setup_two_evm_transactions(database)
    db = DBHistoryEvents(database)

    with database.user_write() as write_cursor:
        for seq_idx in range(2):
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_a,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(1000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
                mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED} if seq_idx == 0 else None,  # noqa: E501
            )
        for seq_idx in range(2):
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_b,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(2000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
            )

        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 4

        db.delete_events_by_tx_ref(
            write_cursor=write_cursor,
            tx_refs=[tx_hash_a, tx_hash_b],
            location=Location.ETHEREUM,
            customized_handling='preserve_transactions',
        )

        # all events in tx_a are preserved, tx_b's events are deleted
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 2
        group_ids = {row[0] for row in write_cursor.execute(
            'SELECT DISTINCT group_identifier FROM history_events',
        ).fetchall()}
        assert len(group_ids) == 1  # only tx_a's group_identifier remains


def test_delete_events_by_tx_ref_scopes_customized_lookup(database: DBHandler) -> None:
    """Customized exclusions should only consider events from the deleted tx refs."""
    tx_hash_a, tx_hash_b = _setup_two_evm_transactions(database)
    tx_hash_c = make_evm_tx_hash()
    db = DBHistoryEvents(database)
    dbevmtx = DBEvmTx(database)

    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=tx_hash_c,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(3000),
                block_number=3,
                from_address=make_evm_address(),
                to_address=make_evm_address(),
                value=0,
                gas=21000,
                gas_price=1000000000,
                gas_used=21000,
                input_data=b'',
                nonce=2,
            )],
            relevant_address=None,
        )
        for tx_hash, timestamp in (
            (tx_hash_a, 1000000),
            (tx_hash_b, 2000000),
            (tx_hash_c, 3000000),
        ):
            for seq_idx in range(2):
                db.add_history_event(
                    write_cursor=write_cursor,
                    event=EvmEvent(
                        tx_ref=tx_hash,
                        sequence_index=seq_idx,
                        timestamp=TimestampMS(timestamp),
                        location=Location.ETHEREUM,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=ONE,
                    ),
                    mapping_values=(
                        {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                        if tx_hash in (tx_hash_a, tx_hash_c) and seq_idx == 0
                        else None
                    ),
                )

        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 6
        db.delete_events_by_tx_ref(
            write_cursor=write_cursor,
            tx_refs=[tx_hash_b],
            location=Location.ETHEREUM,
            customized_handling='preserve_transactions',
        )
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 4
        remaining_tx_refs = {
            row[0] for row in write_cursor.execute(
                'SELECT DISTINCT tx_ref FROM chain_events_info',
            )
        }
        assert remaining_tx_refs == {tx_hash_a, tx_hash_c}
        db.delete_events_by_tx_ref(
            write_cursor=write_cursor,
            tx_refs=[tx_hash_a],
            location=Location.ETHEREUM,
            customized_handling='preserve_events',
        )
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 3
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM history_events_mappings WHERE value=?',
            (HistoryMappingState.CUSTOMIZED.serialize_for_db(),),
        ).fetchone()[0] == 2


def test_reset_events_for_redecode_preserves_customized_transaction(database: DBHandler) -> None:
    """Verifies that reset_events_for_redecode preserves all events in a transaction when
    any event is customized, and keeps the decoded status for that transaction.

    1. Create two EVM transactions (tx_a with 2 events, tx_b with 2 events)
    2. Mark both as decoded in evm_tx_mappings
    3. Mark one event in tx_a as customized
    4. Call reset_events_for_redecode
    5. Assert all events in tx_a are preserved, all events in tx_b are deleted
    6. Assert tx_a's decoded mapping is preserved, tx_b's is deleted
    """
    tx_hash_a, tx_hash_b = _setup_two_evm_transactions(database)
    db = DBHistoryEvents(database)

    with database.user_write() as write_cursor:
        # mark both transactions as decoded
        for tx_hash in (tx_hash_a, tx_hash_b):
            tx_id = write_cursor.execute(
                'SELECT identifier FROM evm_transactions WHERE tx_hash=?',
                (tx_hash,),
            ).fetchone()[0]
            write_cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx_id, TX_DECODED),
            )

        for seq_idx in range(2):
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_a,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(1000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
                mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED} if seq_idx == 0 else None,  # noqa: E501
            )
        for seq_idx in range(2):
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash_b,
                    sequence_index=seq_idx,
                    timestamp=TimestampMS(2000000),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
            )

        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 4
        assert write_cursor.execute('SELECT COUNT(*) FROM evm_tx_mappings').fetchone()[0] == 2

        db.reset_events_for_redecode(write_cursor=write_cursor, location=Location.ETHEREUM)

        # all events in tx_a are preserved, tx_b's events are deleted
        assert write_cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 2
        group_ids = {row[0] for row in write_cursor.execute(
            'SELECT DISTINCT group_identifier FROM history_events',
        ).fetchall()}
        assert len(group_ids) == 1  # only tx_a's group_identifier remains

        # tx_a's decoded mapping is preserved, tx_b's is deleted
        assert write_cursor.execute('SELECT COUNT(*) FROM evm_tx_mappings').fetchone()[0] == 1
        remaining_tx_id = write_cursor.execute(
            'SELECT tx_id FROM evm_tx_mappings',
        ).fetchone()[0]
        remaining_tx_hash = write_cursor.execute(
            'SELECT tx_hash FROM evm_transactions WHERE identifier=?',
            (remaining_tx_id,),
        ).fetchone()[0]
        assert remaining_tx_hash == bytes(tx_hash_a)


def _add_decoded_evm_tx_with_events(
        write_cursor: DBCursor,
        dbevmtx: DBEvmTx,
        dbevents: DBHistoryEvents,
        location: EVM_LOCATIONS_TYPE,
        tx_hash: EVMTxHash,
        nonce: int,
        event_count: int = 1,
        first_event_state: HistoryMappingState | None = None,
) -> None:
    """Insert a saved EVM transaction, mark it decoded, and attach history events."""
    chain_id = ChainID(location.to_chain_id())
    dbevmtx.add_transactions(
        write_cursor=write_cursor,
        evm_transactions=[EvmTransaction(
            tx_hash=tx_hash,
            chain_id=chain_id,
            timestamp=Timestamp(1000 + nonce),
            block_number=1 + nonce,
            from_address=make_evm_address(),
            to_address=make_evm_address(),
            value=0,
            gas=21000,
            gas_price=1000000000,
            gas_used=21000,
            input_data=b'',
            nonce=nonce,
        )],
        relevant_address=None,
    )
    tx_id = write_cursor.execute(
        'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
        (bytes(tx_hash), chain_id.serialize_for_db()),
    ).fetchone()[0]
    write_cursor.execute(
        'INSERT INTO evmtx_receipts(tx_id, contract_address, status, type) VALUES(?, NULL, 1, 2)',
        (tx_id,),
    )
    write_cursor.execute(
        'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
        (tx_id, TX_DECODED),
    )
    for seq_idx in range(event_count):
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=seq_idx,
                timestamp=TimestampMS(1_000_000 + nonce * 1000 + seq_idx),
                location=location,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
            mapping_values=(
                {HISTORY_MAPPING_KEY_STATE: first_event_state}
                if seq_idx == 0 and first_event_state is not None
                else None
            ),
        )


def _decoded_hashes_for_chain(cursor: DBCursor, chain_id: ChainID) -> set[bytes]:
    return {
        row[0]
        for row in cursor.execute(
            'SELECT T.tx_hash FROM evm_transactions T '
            'INNER JOIN evm_tx_mappings M ON T.identifier = M.tx_id '
            'WHERE T.chain_id=? AND M.value=?',
            (chain_id.serialize_for_db(), TX_DECODED),
        )
    }


@pytest.mark.parametrize(
    'reset_order',
    [
        (Location.OPTIMISM, Location.ARBITRUM_ONE),
        (Location.ARBITRUM_ONE, Location.OPTIMISM),
    ],
)
def test_reset_events_for_redecode_scopes_evm_chains(
        database: DBHandler,
        reset_order: tuple[EVM_LOCATIONS_TYPE, EVM_LOCATIONS_TYPE],
) -> None:
    """Verify resetting one EVM chain only clears events and TX_DECODED markers for that chain.

    Covers:
    - two distinct EVM chains (Optimism and Arbitrum One) in both reset orders
    - a repeated transaction hash present on both chains, customized on one and normal on the other
    - a second repeated hash matched on one chain and normal on the other
    - an uncustomized event on the reset chain whose hash is saved only on the other chain survives
    - untouched chain's mapping count and events stay unchanged
    - a completed redecode batch on the first chain stays complete when the second chain resets
    """
    first_loc, second_loc = reset_order
    first_chain_id = ChainID(first_loc.to_chain_id())
    second_chain_id = ChainID(second_loc.to_chain_id())
    tx_unique_first, tx_unique_second = make_evm_tx_hash(), make_evm_tx_hash()
    tx_shared_custom, tx_shared_matched = make_evm_tx_hash(), make_evm_tx_hash()
    tx_saved_only_on_second = make_evm_tx_hash()
    db, dbevmtx = DBHistoryEvents(database), DBEvmTx(database)

    with database.user_write() as write_cursor:
        _add_decoded_evm_tx_with_events(
            write_cursor, dbevmtx, db, first_loc, tx_unique_first, nonce=1,
        )
        _add_decoded_evm_tx_with_events(
            write_cursor,
            dbevmtx,
            db,
            first_loc,
            tx_shared_custom,
            nonce=2,
            event_count=2,
            first_event_state=HistoryMappingState.CUSTOMIZED,
        )
        _add_decoded_evm_tx_with_events(
            write_cursor, dbevmtx, db, first_loc, tx_shared_matched, nonce=3,
        )

        _add_decoded_evm_tx_with_events(
            write_cursor, dbevmtx, db, second_loc, tx_unique_second, nonce=4,
        )
        _add_decoded_evm_tx_with_events(
            write_cursor, dbevmtx, db, second_loc, tx_shared_custom, nonce=5,
        )
        _add_decoded_evm_tx_with_events(
            write_cursor,
            dbevmtx,
            db,
            second_loc,
            tx_shared_matched,
            nonce=6,
            event_count=2,
            first_event_state=HistoryMappingState.MATCHED,
        )
        _add_decoded_evm_tx_with_events(
            write_cursor, dbevmtx, db, second_loc, tx_saved_only_on_second, nonce=7,
        )
        # Uncustomized event on first_loc whose hash only exists in evm_transactions on second_loc
        db.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=tx_saved_only_on_second,
                sequence_index=0,
                timestamp=TimestampMS(1_007_000),
                location=first_loc,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )

    with database.conn.read_ctx() as cursor:
        second_events_before = db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=second_loc),
        )
        assert len(second_events_before) == 5
        assert len(_decoded_hashes_for_chain(cursor, first_chain_id)) == 3
        assert len(_decoded_hashes_for_chain(cursor, second_chain_id)) == 4

    # Step 1: Reset the first chain and verify the second chain is untouched.
    with database.user_write() as write_cursor:
        db.reset_events_for_redecode(write_cursor=write_cursor, location=first_loc)

    with database.conn.read_ctx() as cursor:
        assert _decoded_hashes_for_chain(cursor, first_chain_id) == {bytes(tx_shared_custom)}
        assert _decoded_hashes_for_chain(cursor, second_chain_id) == {
            bytes(tx_unique_second),
            bytes(tx_shared_custom),
            bytes(tx_shared_matched),
            bytes(tx_saved_only_on_second),
        }
        first_events_after_reset = db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=first_loc),
        )
        assert len(first_events_after_reset) == 3
        assert {
            event.tx_ref
            for event in first_events_after_reset
            if isinstance(event, EvmEvent)
        } == {tx_shared_custom, tx_saved_only_on_second}
        assert db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=second_loc),
        ) == second_events_before

    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=first_chain_id),
    ) == 2
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=second_chain_id),
    ) == 0

    # Step 2: Simulate completing the first chain's redecode batch.
    with database.user_write() as write_cursor:
        for idx, tx_hash in enumerate((tx_unique_first, tx_shared_matched)):
            tx_id = write_cursor.execute(
                'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
                (bytes(tx_hash), first_chain_id.serialize_for_db()),
            ).fetchone()[0]
            write_cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx_id, TX_DECODED),
            )
            db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=0,
                    timestamp=TimestampMS(2_000_000 + idx),
                    location=first_loc,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                ),
            )

    with database.conn.read_ctx() as cursor:
        first_events_completed = db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=first_loc),
        )
        assert len(first_events_completed) == 5
        assert len(_decoded_hashes_for_chain(cursor, first_chain_id)) == 3

    # Step 3: Reset the second chain and verify the first chain's completed batch stays complete.
    with database.user_write() as write_cursor:
        db.reset_events_for_redecode(write_cursor=write_cursor, location=second_loc)

    with database.conn.read_ctx() as cursor:
        assert _decoded_hashes_for_chain(cursor, first_chain_id) == {
            bytes(tx_unique_first),
            bytes(tx_shared_custom),
            bytes(tx_shared_matched),
        }
        assert _decoded_hashes_for_chain(cursor, second_chain_id) == {bytes(tx_shared_matched)}
        assert db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=first_loc),
        ) == first_events_completed
        assert len(db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=second_loc),
        )) == 2

    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=first_chain_id),
    ) == 0
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=second_chain_id),
    ) == 3


def test_reset_events_for_redecode_concurrent_evm_chains(database: DBHandler) -> None:
    """Verify concurrent redecode resets across EVM chains do not invalidate each other's
    completed TX_DECODED markers or events.
    """
    db, dbevmtx = DBHistoryEvents(database), DBEvmTx(database)
    shared_tx_hash = make_evm_tx_hash()
    optimism_txs = [make_evm_tx_hash(), make_evm_tx_hash(), shared_tx_hash]
    arbitrum_txs = [make_evm_tx_hash(), make_evm_tx_hash(), shared_tx_hash]

    with database.user_write() as write_cursor:
        for idx, tx_hash in enumerate(optimism_txs):
            _add_decoded_evm_tx_with_events(
                write_cursor,
                dbevmtx,
                db,
                Location.OPTIMISM,
                tx_hash,
                nonce=idx,
                first_event_state=(
                    HistoryMappingState.CUSTOMIZED if tx_hash == shared_tx_hash else None
                ),
            )
        for idx, tx_hash in enumerate(arbitrum_txs):
            _add_decoded_evm_tx_with_events(
                write_cursor,
                dbevmtx,
                db,
                Location.ARBITRUM_ONE,
                tx_hash,
                nonce=100 + idx,
            )

    barrier = Barrier(2)
    optimism_decoded = Event()

    def _redecode_chain(
            location: EVM_LOCATIONS_TYPE,
            wait_for_other_done: Event | None,
            signal_done: Event | None,
    ) -> None:
        chain_id = ChainID(location.to_chain_id())
        try:
            barrier.wait(timeout=10)
            if wait_for_other_done is not None:
                assert wait_for_other_done.wait(timeout=10)

            with database.user_write() as write_cursor:
                db.reset_events_for_redecode(write_cursor=write_cursor, location=location)

            with database.conn.read_ctx() as cursor:
                undecoded_rows = cursor.execute(
                    'SELECT identifier, tx_hash FROM evm_transactions '
                    'WHERE chain_id=? AND identifier NOT IN '
                    '(SELECT tx_id FROM evm_tx_mappings WHERE value=?)',
                    (chain_id.serialize_for_db(), TX_DECODED),
                ).fetchall()

            with database.user_write() as write_cursor:
                for idx, (tx_id, tx_hash_bytes) in enumerate(undecoded_rows):
                    write_cursor.execute(
                        'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                        (tx_id, TX_DECODED),
                    )
                    db.add_history_event(
                        write_cursor=write_cursor,
                        event=EvmEvent(
                            tx_ref=deserialize_evm_tx_hash(tx_hash_bytes),
                            sequence_index=0,
                            timestamp=TimestampMS(3_000_000 + chain_id.value + idx),
                            location=location,
                            event_type=HistoryEventType.RECEIVE,
                            event_subtype=HistoryEventSubType.NONE,
                            asset=A_ETH,
                            amount=ONE,
                        ),
                    )
        finally:
            if signal_done is not None:
                signal_done.set()

    # Phase 1: Arbitrum starts its reset immediately after Optimism finishes decoding,
    # reproducing the multi-chain "Redecode -> Select All" overlap.
    with ThreadPoolExecutor(max_workers=2) as executor:
        optimism_future = executor.submit(
            _redecode_chain, Location.OPTIMISM, None, optimism_decoded,
        )
        arbitrum_future = executor.submit(
            _redecode_chain, Location.ARBITRUM_ONE, optimism_decoded, None,
        )
        optimism_future.result(timeout=15)
        arbitrum_future.result(timeout=15)

    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.OPTIMISM),
    ) == 0
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ARBITRUM_ONE),
    ) == 0

    # Phase 2: Both chains reset and redecode simultaneously in parallel threads.
    barrier.reset()
    with ThreadPoolExecutor(max_workers=2) as executor:
        optimism_future = executor.submit(_redecode_chain, Location.OPTIMISM, None, None)
        arbitrum_future = executor.submit(_redecode_chain, Location.ARBITRUM_ONE, None, None)
        optimism_future.result(timeout=15)
        arbitrum_future.result(timeout=15)

    with database.conn.read_ctx() as cursor:
        assert _decoded_hashes_for_chain(cursor, ChainID.OPTIMISM) == {
            bytes(h) for h in optimism_txs
        }
        assert _decoded_hashes_for_chain(cursor, ChainID.ARBITRUM_ONE) == {
            bytes(h) for h in arbitrum_txs
        }
        assert len(db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=Location.OPTIMISM),
        )) == 3
        assert len(db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=Location.ARBITRUM_ONE),
        )) == 3

    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.OPTIMISM),
    ) == 0
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ARBITRUM_ONE),
    ) == 0


def test_reset_events_for_redecode_resets_bitcoin_transactions(database: DBHandler) -> None:
    """Test that resetting a bitcoin location clears the decoded state of its saved
    transactions, keeps the ones holding a customized event, and leaves the other bitcoin
    chain alone.

    Deleting the events without clearing the decoded state would leave nothing to show for
    those transactions and no decode run that would ever produce them again. The two chains
    also share the tables and every transaction id from before the fork, so a reset of one
    must not take the other's transactions with it.
    """
    tx_id_a, tx_id_b = BTCTxId('aa' * 32), BTCTxId('bb' * 32)
    db, dbtx = DBHistoryEvents(database), DBBitcoinTx(database)

    def bitcoin_tx(tx_id: BTCTxId) -> BitcoinTx:
        return BitcoinTx(
            tx_id=tx_id,
            timestamp=Timestamp(1700000000),
            block_height=700000,
            fee=ZERO,
            inputs=[],
            outputs=[],
        )

    with database.user_write() as write_cursor:
        for location, tx_ids in zip(
            BITCOIN_LOCATIONS,
            ((tx_id_a, tx_id_b), (tx_id_a,)),  # the same id exists on both chains
            strict=True,
        ):
            dbtx.add_transactions(
                write_cursor=write_cursor,
                transactions=[bitcoin_tx(tx_id) for tx_id in tx_ids],
                location=location,
                relevant_addresses=[],
            )
            dbtx.set_decoded(
                write_cursor=write_cursor,
                location=location,
                tx_ids=list(tx_ids),
            )
            for tx_id in tx_ids:
                db.add_history_event(
                    write_cursor=write_cursor,
                    event=BitcoinEvent(
                        tx_ref=tx_id,
                        sequence_index=0,
                        timestamp=TimestampMS(1700000000000),
                        location=location,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_BTC if location == Location.BITCOIN else A_BCH,
                        amount=ONE,
                    ),
                    # only the first bitcoin transaction is customized
                    mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED} if location == Location.BITCOIN and tx_id == tx_id_a else None,  # noqa: E501
                )

        assert write_cursor.execute('SELECT COUNT(*) FROM bitcoin_tx_mappings').fetchone()[0] == 3
        db.reset_events_for_redecode(write_cursor=write_cursor, location=Location.BITCOIN)

    with database.conn.read_ctx() as cursor:
        # the customized transaction keeps both its event and its decoded state
        assert dbtx.get_transaction_ids(
            cursor=cursor,
            location=Location.BITCOIN,
            undecoded_only=True,
        ) == [tx_id_b]
        assert {x.tx_ref for x in db.get_history_events_internal(  # type: ignore[attr-defined]  # bitcoin events
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=Location.BITCOIN),
        )} == {tx_id_a}
        # and bitcoin cash was not touched, despite sharing the id of the reset transaction
        assert dbtx.get_transaction_ids(
            cursor=cursor,
            location=Location.BITCOIN_CASH,
            undecoded_only=True,
        ) == []
        assert len(db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=Location.BITCOIN_CASH),
        )) == 1


def test_history_events_count_memoization(database: DBHandler) -> None:
    """The unfiltered history_events counts scan the whole table on every history page
    request, so they are memoized until any DB write happens. Check that the cache is
    served while the DB is unchanged, that any write invalidates it, and that a count
    taken inside an open write transaction is never cached (it sees uncommitted rows
    and nothing would invalidate it after the commit -- or worse, after a rollback).
    """
    db = DBHistoryEvents(database)
    add_history_events_to_db(db, {
        1: ('TEST1', TimestampMS(1), ONE, None),
        2: ('TEST2', TimestampMS(2), FVal(2), None),
        3: ('TEST3', TimestampMS(3), FVal(3), None),
    })
    with database.conn.read_ctx() as cursor:
        assert database.get_entries_count(cursor, entries_table='history_events') == 3
        # plant a marker to prove the next identical call is served from the cache
        database._history_events_count_cache[None] = (42, database._history_events_count_cache[None][1])  # noqa: E501
        assert database.get_entries_count(cursor, entries_table='history_events') == 42

    add_history_events_to_db(db, {4: ('TEST4', TimestampMS(4), FVal(4), None)})
    with database.conn.read_ctx() as cursor:  # the write invalidated the cached counts
        assert database.get_entries_count(cursor, entries_table='history_events') == 4
        assert database.get_entries_count(
            cursor,
            entries_table='history_events',
            group_by='group_identifier',
        ) == 4

    with suppress(ValueError), database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM history_events WHERE identifier=?', (4,))
        # the count sees the uncommitted delete but must not get cached
        assert database.get_entries_count(write_cursor, entries_table='history_events') == 3
        raise ValueError('force a rollback')

    with database.conn.read_ctx() as cursor:  # rolled back: the full count is served again
        assert database.get_entries_count(cursor, entries_table='history_events') == 4


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_history_events_count_does_not_cache_precommit_reader_snapshot(
        database: DBHandler,
) -> None:
    """A reader overlapping a commit must not cache its old count at the new change counter."""
    add_history_events_to_db(DBHistoryEvents(database), {
        1: ('TEST1', TimestampMS(1), ONE, None),
        2: ('TEST2', TimestampMS(2), FVal(2), None),
        3: ('TEST3', TimestampMS(3), FVal(3), None),
    })
    write_started, allow_commit, write_committed = Event(), Event(), Event()
    writer = Thread(
        target=_insert_history_event_during_count,
        args=(database, write_started, allow_commit, write_committed),
        daemon=True,
    )
    writer.start()
    assert write_started.wait(timeout=10)

    with database.conn.read_ctx() as cursor:
        count_cursor = _CommitDuringFetchCursor(cursor, allow_commit, write_committed)
        assert database.get_entries_count(
            cursor=count_cursor,  # type: ignore[arg-type]  # deliberately coordinates the race
            entries_table='history_events',
        ) == 3

    writer.join(timeout=10)
    assert writer.is_alive() is False
    with database.conn.read_ctx() as cursor:
        assert database.get_entries_count(cursor, entries_table='history_events') == 4


def test_delete_events_and_track_removes_backups(database: DBHandler) -> None:
    """Deleting events must drop their backup rows too: identifiers (rowids) get
    reused after deletion and save_history_event_backup keeps the earliest row per
    identifier, so a surviving stale backup could later be restored over an
    unrelated event that took over the identifier."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        identifiers = [events_db.add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=group_identifier,
                sequence_index=0,
                timestamp=TimestampMS(1700000000000),
                location=Location.KRAKEN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        ) for group_identifier in ('backup_delete_test_1', 'backup_delete_test_2')]
        for identifier in identifiers:
            events_db.save_history_event_backup(
                write_cursor=write_cursor,
                identifier=identifier,
            )

        events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier=?',
            where_bindings=(identifiers[0],),
        )

    with database.conn.read_ctx() as cursor:
        remaining_backups = [row[0] for row in cursor.execute(
            'SELECT identifier FROM history_events_backup WHERE identifier IN (?, ?)',
            identifiers,
        )]
        assert remaining_backups == [identifiers[1]]  # deleted event's backup is gone
        assert cursor.execute(  # the other event itself is untouched
            'SELECT COUNT(*) FROM history_events WHERE identifier=?',
            (identifiers[1],),
        ).fetchone()[0] == 1


def test_restoring_a_bitcoin_event_keeps_its_counterparty_addresses(
        database: DBHandler,
) -> None:
    """Test that restoring a bitcoin event from its backup does not leave it without the
    counterparty addresses it is found by.

    Only history_events and chain_events_info are backed up. Putting an event back replaces
    its row, which cascades the addresses away, so they have to be derived from the restored
    notes again or the event silently drops out of the per-address balances and filters.
    """
    counterparty = 'bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4'
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        identifier = events_db.add_history_event(
            write_cursor=write_cursor,
            event=(event := BitcoinEvent(
                tx_ref=BTCTxId('cc' * 32),
                sequence_index=0,
                timestamp=TimestampMS(1700000000000),
                location=Location.BITCOIN,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=ONE,
                notes=f'Receive 1 BTC from {counterparty}',
            )),
        )
        assert identifier is not None
        event.identifier = identifier
        event.notes = 'Receive 1 BTC from an address I renamed'
        events_db.edit_history_event(
            write_cursor=write_cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
            save_backup=True,
        )
        assert write_cursor.execute(  # the edited notes name no address any more
            'SELECT COUNT(*) FROM bitcoin_events_addresses WHERE event_identifier=?',
            (identifier,),
        ).fetchone()[0] == 0

        events_db.maybe_restore_history_events_from_backup(
            write_cursor=write_cursor,
            identifiers=[identifier],
        )

    with database.conn.read_ctx() as cursor:
        assert [row[0] for row in cursor.execute(
            'SELECT address FROM bitcoin_events_addresses WHERE event_identifier=?',
            (identifier,),
        )] == [counterparty]


def test_delete_events_by_tx_ref_chunks_bindings(database: DBHandler) -> None:
    """Test that deleting by tx ref chunks its bindings instead of binding one variable
    per transaction. A full history redecode, such as the one following a bitcoin
    transaction query cache reset, passes every transaction of every queried address at
    once and would otherwise risk exhausting the SQL variable limit.
    """
    db_events = DBHistoryEvents(database)
    tx_ids = [BTCTxId(f'{idx:064x}') for idx in range(1, 10)]
    with database.user_write() as write_cursor:
        db_events.add_history_events(
            write_cursor=write_cursor,
            history=[BitcoinEvent(
                tx_ref=tx_id,
                sequence_index=0,
                timestamp=TimestampMS(1631333672000),
                location=Location.BITCOIN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BTC,
                amount=ONE,
                location_label='bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0',
            ) for tx_id in tx_ids],
        )
        # customize one of them so the per chunk exclusion lookup is exercised too
        write_cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) '
            'SELECT identifier, ?, ? FROM history_events WHERE group_identifier=?',
            (
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_ids[4]}',
            ),
        )

        # chunk size of 2 makes the 9 transactions span five chunks
        with patch('rotkehlchen.db.history_events.SQL_VARIABLE_CHUNK_SIZE', 4):
            db_events.delete_events_by_tx_ref(
                write_cursor=write_cursor,
                tx_refs=tx_ids,
                location=Location.BITCOIN,
                customized_handling='preserve_transactions',
            )

        assert write_cursor.execute(
            'SELECT group_identifier FROM history_events WHERE location=?',
            (Location.BITCOIN.serialize_for_db(),),
        ).fetchall() == [(f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_ids[4]}',)]


def test_delete_events_by_tx_ref_is_scoped_to_the_location(database: DBHandler) -> None:
    """Test that deleting the events of a transaction only touches the given location.

    A tx ref is not unique across chains: bitcoin and bitcoin cash share the id of every
    transaction made before the fork, which a user tracking the same legacy address on both
    chains has saved twice, and the same hash can appear on more than one EVM chain. Deleting
    across locations would take the events another chain decoded from its own transaction,
    and those don't come back while that transaction stays marked as decoded.
    """
    db_events, tx_id = DBHistoryEvents(database), BTCTxId('c' * 64)
    with database.user_write() as write_cursor:
        db_events.add_history_events(
            write_cursor=write_cursor,
            history=[BitcoinEvent(
                tx_ref=tx_id,
                sequence_index=0,
                timestamp=TimestampMS(1500000000000),
                location=location,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=asset,
                amount=ONE,
            ) for location, asset in (
                (BITCOIN_LOCATIONS[0], A_BTC),
                (BITCOIN_LOCATIONS[1], A_BCH),
            )],
        )
        db_events.delete_events_by_tx_ref(
            write_cursor=write_cursor,
            tx_refs=[tx_id],
            location=Location.BITCOIN,
        )
        assert write_cursor.execute('SELECT location FROM history_events').fetchall() == [
            (Location.BITCOIN_CASH.serialize_for_db(),),
        ]


def test_get_counterparties_at_location_scopes_by_location_and_entry_type(
        database: DBHandler,
) -> None:
    """Test that the counterparty gate only reports counterparties it can actually stand in for.

    It is used to skip the per-protocol activity queries, which each filter on
    counterparty + location + entry_type, so reporting a counterparty that is only present on
    another chain (or on an entry type those queries never match) would keep a useless query,
    while omitting one that is present would skip a protocol the user really holds.
    """
    db_events = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        db_events.add_history_events(
            write_cursor=write_cursor,
            history=[
                make_ethereum_event(index=1, counterparty=CPT_ONEINCH_V6),
                make_ethereum_event(index=2, counterparty=CPT_GAS),
                make_ethereum_event(index=3, counterparty=None),
                EvmEvent(  # same counterparty, different chain
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1),
                    location=Location.OPTIMISM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_ETH,
                    amount=ONE,
                    counterparty=CPT_ONEINCH_V6,
                ),
                EvmSwapEvent(  # right chain, entry type the activity queries never match
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS(1),
                    location=Location.ETHEREUM,
                    event_type=HistoryEventType.TRADE,
                    event_subtype=HistoryEventSubType.SPEND,
                    asset=A_ETH,
                    amount=ONE,
                    counterparty=CPT_AAVE_V3,
                ),
            ],
        )

    with database.conn.read_ctx() as cursor:
        assert DBHistoryEvents.get_counterparties_at_location(
            cursor=cursor,
            location=Location.ETHEREUM,
            entry_types=(HistoryBaseEntryType.EVM_EVENT,),
        ) == {CPT_ONEINCH_V6, CPT_GAS}
        assert DBHistoryEvents.get_counterparties_at_location(
            cursor=cursor,
            location=Location.OPTIMISM,
            entry_types=(HistoryBaseEntryType.EVM_EVENT,),
        ) == {CPT_ONEINCH_V6}
        assert DBHistoryEvents.get_counterparties_at_location(
            cursor=cursor,
            location=Location.ETHEREUM,
            entry_types=(HistoryBaseEntryType.EVM_EVENT, HistoryBaseEntryType.EVM_SWAP_EVENT),
        ) == {CPT_ONEINCH_V6, CPT_GAS, CPT_AAVE_V3}
        assert DBHistoryEvents.get_counterparties_at_location(
            cursor=cursor,
            location=Location.BASE,
            entry_types=(HistoryBaseEntryType.EVM_EVENT,),
        ) == set()
