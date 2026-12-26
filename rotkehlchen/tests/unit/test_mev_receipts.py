import json
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_MEV_SEQUENCE,
    HISTORY_MAPPING_KEY_STATE,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.feature_flags import is_accounting_update_enabled
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.eth2 import EthBlockEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE, LOCATION_ETHEREUM
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import ChainID, EvmInternalTransaction, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def _add_block(
        database: DBHandler,
        relay: bool,
        chain_id: ChainID = ChainID.ETHEREUM,
        same_amount: bool = False,
        block_number: int = 42,
) -> EvmEvent:
    """Add a proposal and return a plain receive ready for persistence."""
    tx = replace(
        make_ethereum_transaction(
            tx_hash=make_evm_tx_hash(),
            timestamp=Timestamp(10**9 + block_number * 12),
        ),
        chain_id=chain_id,
        block_number=block_number,
        to_address=(distributor := make_evm_address()),
        value=(2 if same_amount else 3) * 10**17,
    )
    recipient = make_evm_address()
    with database.user_write() as cursor:
        (dbtx := DBEvmTx(database)).add_transactions(cursor, [tx], relevant_address=recipient)
        dbtx.add_evm_internal_transactions(cursor, [
            EvmInternalTransaction(
                parent_tx_hash=tx.tx_hash,
                chain_id=chain_id,
                trace_id=i,
                from_address=distributor,
                to_address=recipient,
                value=(1 if same_amount else i + 1) * 10**17,
                gas=3000,
                gas_used=1000,
            ) for i in range(2)
        ], relevant_address=recipient)
        DBHistoryEvents(database).add_history_events(cursor, [
            EthBlockEvent(
                validator_index=17,
                timestamp=TimestampMS(tx.timestamp * 1000),
                amount=FVal(tx.value) / 10**18 if is_mev else FVal('0.01'),
                fee_recipient=recipient if is_mev else tx.from_address,
                fee_recipient_tracked=is_mev,
                block_number=tx.block_number,
                is_mev_reward=is_mev,
            ) for is_mev in ([False, True] if relay else [False])
        ])

    return EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(tx.timestamp * 1000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.1'),
        location_label=recipient,
        address=distributor,
    )


@pytest.mark.parametrize('scoped', [True, False])
def test_mev_fallback_per_proposal(database: DBHandler, scoped: bool) -> None:
    """Only fall back on the sender for a proposal with no relay report."""
    with_report = _add_block(database, relay=True)
    without_report = _add_block(database, relay=False, block_number=43)
    with database.user_write() as cursor:
        # The reported fee recipient differs from the recipient of the first payment.
        cursor.execute(
            'UPDATE history_events SET location_label=? WHERE subtype=?',
            (make_evm_address(), HistoryEventSubType.MEV_REWARD.serialize()),
        )
        DBHistoryEvents(database).add_history_events(cursor, [with_report, without_report])

    DBEth2(database).combine_block_with_tx_events(block_numbers=[42, 43] if scoped else None)
    with database.conn.read_ctx() as cursor:
        assert dict(cursor.execute(
            'SELECT C.tx_ref, H.group_identifier FROM chain_events_info C '
            'JOIN history_events H USING(identifier)',
        )) == {
            with_report.tx_ref: with_report.group_identifier,
            without_report.tx_ref: EthBlockEvent.form_group_identifier(43),
        }


@pytest.mark.parametrize('relay', [True, False])
@pytest.mark.parametrize('scoped', [True, False])
@pytest.mark.parametrize('same_amount', [True, False])
def test_mev_receipt_grouping(
        database: DBHandler,
        relay: bool,
        scoped: bool,
        same_amount: bool,
) -> None:
    """Distinct ETH payments can share a transaction hash, recipient and even amount."""
    dbevents, dbeth2 = DBHistoryEvents(database), DBEth2(database)
    first = _add_block(database, relay, same_amount=same_amount)
    first.extra_data = {'memo': 'keep'}
    second = copy(first)
    second.sequence_index = 1
    second.amount = first.amount if same_amount else FVal('0.2')
    with database.user_write() as cursor:
        dbevents.add_history_events(cursor, [first, second])
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name IN (?, ?)',
            (
                DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
            ),
        )

    for _ in range(2):
        dbeth2.combine_block_with_tx_events(block_numbers=[42] if scoped else None)
        with database.conn.read_ctx() as cursor:
            rows = list(cursor.execute(
                'SELECT H.identifier, H.group_identifier, H.sequence_index, H.amount, H.type, '
                'H.subtype, H.extra_data FROM history_events H JOIN chain_events_info C '
                'USING(identifier) WHERE C.tx_ref=? ORDER BY H.identifier',
                (first.tx_ref,),
            ))
            assert len(rows) == 2
            for index, row in enumerate(rows):
                assert row[1:6] == (
                    EthBlockEvent.form_group_identifier(42),
                    index + 1 + int(relay),
                    str((first, second)[index].amount),
                    'staking',
                    'mev reward',
                )
                assert json.loads(row[6]) == {'validator_index': 17, 'memo': 'keep'}
            if is_accounting_update_enabled():
                assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) == str(first.timestamp)  # noqa: E501
                assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == str(first.timestamp)  # noqa: E501

    with database.user_write() as cursor:
        dbevents.add_history_events(cursor, [first, second])
    dbeth2.combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT identifier FROM chain_events_info WHERE tx_ref=? ORDER BY identifier',
            (first.tx_ref,),
        )) == [(row[0],) for row in rows]


@pytest.mark.parametrize('relay', [True, False])
@pytest.mark.parametrize('case', [
    'other_chain', 'other_location', 'ignored', 'protocol', 'customized', 'matched', 'imported',
    'other_transaction', 'ignored_asset', 'ignored_block', 'linked', 'dismissed', 'invalid_data',
    'non_object', 'zero', 'negative', 'bad_amount',
])
def test_unrelated_mev_receipts(database: DBHandler, relay: bool, case: str) -> None:
    """Only unprotected ETH receives on Ethereum may move into the proposer group."""
    event = _add_block(
        database,
        relay,
        ChainID.BASE if case in {'other_transaction', 'other_chain'} else ChainID.ETHEREUM,
    )
    if case in {'other_chain', 'other_location'}:
        event.location = LOCATION_BASE
    if case == 'protocol':
        event.counterparty = 'example'

    states = {
        'customized': HistoryMappingState.CUSTOMIZED,
        'matched': HistoryMappingState.MATCHED,
        'imported': HistoryMappingState.IMPORTED_FROM_CSV,
    }
    with database.user_write() as cursor:
        identifier = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=event,
            mapping_values={HISTORY_MAPPING_KEY_STATE: states[case]} if case in states else None,
        )
        if case == 'ignored':
            cursor.execute('INSERT INTO ignored_actions VALUES (?)', (event.group_identifier,))
        elif case == 'ignored_block':
            cursor.execute(
                'INSERT INTO ignored_actions VALUES (?)',
                (EthBlockEvent.form_group_identifier(42),),
            )
        elif case == 'linked':
            peer = copy(event)
            peer.sequence_index = 1
            peer.event_type = HistoryEventType.SPEND
            cursor.execute(
                'INSERT INTO history_event_links VALUES (?, ?, ?)',
                (
                    DBHistoryEvents(database).add_history_event(cursor, peer),
                    identifier,
                    HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                ),
            )
        elif case == 'dismissed':
            cursor.execute(
                'INSERT INTO history_event_link_ignores VALUES (?, ?)',
                (identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )
        elif case in {'invalid_data', 'non_object'}:
            cursor.execute(
                'UPDATE history_events SET extra_data=? WHERE identifier=?',
                ('{' if case == 'invalid_data' else '[]', identifier),
            )
        elif case == 'ignored_asset':
            cursor.execute('UPDATE history_events SET ignored=1 WHERE identifier=?', (identifier,))
        elif case in {'zero', 'negative', 'bad_amount'}:
            cursor.execute(
                'UPDATE history_events SET amount=? WHERE identifier=?',
                ({'zero': '0', 'negative': '-0.1', 'bad_amount': 'bad'}[case], identifier),
            )
        original = cursor.execute(
            'SELECT * FROM history_events WHERE identifier=?', (identifier,),
        ).fetchone()
        assert original is not None

    DBEth2(database).combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT * FROM history_events WHERE identifier=?', (identifier,),
        ).fetchone() == original


def test_failed_mev_grouping_preserves_receipt(database: DBHandler) -> None:
    """A failed regrouping is not evidence that the payment was a duplicate."""
    event = _add_block(database, relay=True)
    with database.user_write() as cursor:
        identifier = DBHistoryEvents(database).add_history_event(cursor, event)
        cursor.execute(
            'CREATE TEMP TRIGGER fail_reward_move BEFORE UPDATE OF group_identifier '
            'ON history_events '
            "BEGIN SELECT RAISE(ABORT, 'rejected change'); END",
        )

    try:
        DBEth2(database).combine_block_with_tx_events(block_numbers=[42])
    finally:
        with database.user_write() as cursor:
            cursor.execute('DROP TRIGGER fail_reward_move')

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT group_identifier, type FROM history_events WHERE identifier=?', (identifier,),
        ).fetchone() == (event.group_identifier, 'receive')


def test_later_mev_receipt_with_same_amount(database: DBHandler) -> None:
    """A later decode of a second transfer can have the same endpoints and value."""
    first = _add_block(database, relay=True, same_amount=True)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, first)
    (dbeth2 := DBEth2(database)).combine_block_with_tx_events()
    second = copy(first)
    second.sequence_index = 1
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, second)
    dbeth2.combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=? AND type=?',
            (EthBlockEvent.form_group_identifier(42), 'staking'),
        ).fetchone() == (2,)


@pytest.mark.parametrize('saved', [0, 1])
def test_mev_incomplete_transfer_cache(database: DBHandler, saved: int) -> None:
    """A missing trace must not turn a second receipt in the same decode into a duplicate."""
    first = _add_block(database, relay=True, same_amount=True)
    second = copy(first)
    second.sequence_index = 1
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [first, second])
        cursor.execute('DELETE FROM evm_internal_transactions WHERE trace_id >= ?', (saved,))

    DBEth2(database).combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=? AND type=?',
            (EthBlockEvent.form_group_identifier(42), 'staking'),
        ).fetchone() == (2,)


@pytest.mark.parametrize('legacy', [True, False])
def test_partial_mev_group_with_full_redecode(database: DBHandler, legacy: bool) -> None:
    """A previously missed leg can appear again on a complete decode of the transaction."""
    first = _add_block(database, relay=True, same_amount=True)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, first)
    (dbeth2 := DBEth2(database)).combine_block_with_tx_events()
    second = copy(first)
    second.sequence_index = 1
    with database.user_write() as cursor:
        if legacy:
            cursor.execute(
                'DELETE FROM history_events_mappings WHERE name=?',
                (HISTORY_MAPPING_KEY_MEV_SEQUENCE,),
            )
        DBHistoryEvents(database).add_history_events(cursor, [first, second])

    dbeth2.combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=? AND type=?',
            (EthBlockEvent.form_group_identifier(42), 'staking'),
        ).fetchone() == (2,)


def test_customized_receive_is_not_a_replay(database: DBHandler) -> None:
    """A user entry cannot establish that an identical transfer was already decoded."""
    first = _add_block(database, relay=True, same_amount=True)
    with database.user_write() as cursor:
        (dbevents := DBHistoryEvents(database)).add_history_event(cursor, first)
    (dbeth2 := DBEth2(database)).combine_block_with_tx_events()
    second = copy(first)
    second.sequence_index = 1
    with database.user_write() as cursor:
        receipt = dbevents.add_history_event(cursor, second)
        edited = dbevents.add_history_event(
            write_cursor=cursor,
            event=first,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    dbeth2.combine_block_with_tx_events()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT type, group_identifier FROM history_events WHERE identifier=?',
            (receipt,),
        ).fetchone() == ('staking', EthBlockEvent.form_group_identifier(42))
        assert cursor.execute(
            'SELECT type, group_identifier FROM history_events WHERE identifier=?',
            (edited,),
        ).fetchone() == ('receive', first.group_identifier)


@pytest.mark.parametrize('relay', [True, False])
@pytest.mark.parametrize(('cached', 'sequence_index'), [(2, 0), (1, 1), (0, 0)])
def test_partial_mev_replay(
        database: DBHandler,
        relay: bool,
        cached: int,
        sequence_index: int,
) -> None:
    """The same original slot is a replay. One missing trace cannot erase another slot."""
    event = _add_block(database, relay=relay, same_amount=True)
    with database.user_write() as cursor:
        first = (dbevents := DBHistoryEvents(database)).add_history_event(cursor, event)
    (dbeth2 := DBEth2(database)).combine_block_with_tx_events()
    event.sequence_index = sequence_index
    with database.user_write() as cursor:
        second = dbevents.add_history_event(cursor, event)
        cursor.execute('DELETE FROM evm_internal_transactions WHERE trace_id >= ?', (cached,))

    dbeth2.combine_block_with_tx_events(block_numbers=[42])
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT H.identifier, H.amount FROM history_events H JOIN chain_events_info C '
            'USING(identifier) WHERE C.tx_ref=? AND H.group_identifier=? ORDER BY H.identifier',
            (event.tx_ref, EthBlockEvent.form_group_identifier(42)),
        )) == ([(first, '0.1')] if sequence_index == 0 else [(first, '0.1'), (second, '0.1')])
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=?',
            (event.group_identifier,),
        ).fetchone() == (0,)


def test_mev_original_sequence_is_not_a_state(database: DBHandler) -> None:
    """The saved payment position must not multiply a later customization on a location."""
    event = _add_block(database, relay=True)
    with database.user_write() as cursor:
        identifier = (dbevents := DBHistoryEvents(database)).add_history_event(cursor, event)
    DBEth2(database).combine_block_with_tx_events()
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO history_events_mappings VALUES (?, ?, ?)',
            (
                identifier, HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )
    with database.conn.read_ctx() as cursor:
        assert dbevents.get_event_mapping_states(cursor, LOCATION_ETHEREUM) == {
            identifier: [HistoryMappingState.CUSTOMIZED],
        }
