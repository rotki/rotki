from typing import TYPE_CHECKING

import pytest

from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.solana.types import SolanaInstruction, SolanaTransaction
from rotkehlchen.constants.assets import A_SOL
from rotkehlchen.constants.misc import ONE
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, TX_DECODED, HistoryMappingState
from rotkehlchen.db.filtering import (
    SolanaTransactionsFilterQuery,
    SolanaTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_SOLANA,
)
from rotkehlchen.tests.utils.factories import make_solana_address, make_solana_signature
from rotkehlchen.types import SolanaAddress, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def create_test_solana_transactions() -> tuple[list[SolanaTransaction], SolanaAddress, SolanaAddress, SolanaAddress]:  # noqa: E501
    """Create test Solana transactions with different properties for testing."""
    sol_address1 = make_solana_address()
    sol_address2 = make_solana_address()
    sol_address3 = make_solana_address()
    program_address = make_solana_address()

    txs = []
    for idx, ts in enumerate([Timestamp(1451606400), Timestamp(1451706400), Timestamp(1452806400)], start=1):  # noqa: E501
        txs.append(SolanaTransaction(
            signature=make_solana_signature(),
            slot=10000 + idx,
            block_time=ts,
            fee=5000 + idx,
            success=idx != 3,
            account_keys=[sol_address1, sol_address2, program_address],
            instructions=[
                SolanaInstruction(
                    execution_index=0,
                    parent_execution_index=None,
                    program_id=program_address,
                    data=b'test_data' + bytes(idx),
                    accounts=[sol_address1, sol_address2],
                ),
            ],
    ))

    return txs, sol_address1, sol_address2, sol_address3


def test_add_get_solana_transactions(database: DBHandler) -> None:
    txs, sol_address1, sol_address2, _ = create_test_solana_transactions()
    with database.conn.write_ctx() as write_cursor:
        # add and retrieve the first 2 tx. All should be fine.
        dbsolanatx = DBSolanaTx(database)
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs[:2],
            relevant_address=sol_address1,
        )

    with database.conn.read_ctx() as cursor:
        # Test basic retrieval
        returned_transactions = dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=(filter_query := SolanaTransactionsFilterQuery.make()),
        )
        assert len(returned_transactions) == 2
        assert returned_transactions[0].signature == txs[0].signature
        assert returned_transactions[1].signature == txs[1].signature

        # Verify account keys and instructions are correctly stored and retrieved
        assert returned_transactions[0].account_keys == [sol_address1, sol_address2, txs[0].instructions[0].program_id]  # noqa: E501
        assert returned_transactions[0].instructions[0].program_id == txs[0].instructions[0].program_id  # noqa: E501
        assert returned_transactions[0].instructions[0].accounts == [sol_address1, sol_address2]

    # Add the third transaction and see that tx2 is ignored since it already exists.
    with database.conn.write_ctx() as write_cursor:
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs[1:],
            relevant_address=sol_address2,
        )

    with database.conn.read_ctx() as cursor:
        returned_transactions = dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=filter_query,
        )
        assert len(returned_transactions) == 3


@pytest.mark.parametrize('cached', [True, False])
@pytest.mark.parametrize('has_existing_mapping', [False, True])
def test_existing_solana_transaction_is_redecoded_for_new_address(
        database: DBHandler,
        has_existing_mapping: bool,
        cached: bool,
) -> None:
    txs, first_address, new_address, _ = create_test_solana_transactions()
    transaction = txs[0]
    dbsolanatx = DBSolanaTx(database)

    def map_transaction() -> None:
        if cached:
            assert dbsolanatx.map_existing_transactions([transaction.signature], new_address) == {
                transaction.signature,
            }
        else:
            dbsolanatx.add_transactions(write_cursor, [transaction], relevant_address=new_address)

    with database.user_write() as write_cursor:
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[transaction],
            relevant_address=first_address if has_existing_mapping else None,
        )
        tx_id = transaction.get_or_query_db_id(write_cursor)
        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_DECODED),
        )
        map_transaction()
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM solana_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == 0
        expected_address_count = 2 if has_existing_mapping else 1
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM solanatx_address_mappings WHERE tx_id=?',
            (tx_id,),
        ).fetchone()[0] == expected_address_count

        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_DECODED),
        )
        map_transaction()
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM solana_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == 1


@pytest.mark.parametrize('cached', [True, False])
@pytest.mark.parametrize('state', [HistoryMappingState.CUSTOMIZED, HistoryMappingState.MATCHED])
def test_new_solana_mapping_preserves_payment(
        database: DBHandler,
        state: HistoryMappingState,
        cached: bool,
) -> None:
    """A second address mapping must not remove an existing match or edit."""
    transactions, first, second, _ = create_test_solana_transactions()
    tx = transactions[0]
    with database.user_write() as cursor:
        (dbtx := DBSolanaTx(database)).add_transactions(cursor, [tx], relevant_address=first)
        cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id := tx.get_or_query_db_id(cursor), TX_DECODED),
        )
        saved = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=SolanaEvent(
                tx_ref=tx.signature,
                sequence_index=0,
                timestamp=TimestampMS(tx.block_time * 1000),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SOL,
                amount=ONE,
                location_label=first,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: state},
        )
        if cached:
            dbtx.map_existing_transactions([tx.signature], second)
        else:
            dbtx.add_transactions(cursor, [tx], relevant_address=second)
        assert set(cursor.execute(
            'SELECT address FROM solanatx_address_mappings WHERE tx_id=?', (tx_id,),
        )) == {(first,), (second,)}
        assert list(cursor.execute(
            'SELECT identifier FROM chain_events_info WHERE tx_ref=?', (tx.signature.to_bytes(),),
        )) == [(saved,)]
        assert list(cursor.execute(
            'SELECT value FROM solana_tx_mappings WHERE tx_id=?', (tx_id,),
        )) == [(TX_DECODED,)]


@pytest.mark.parametrize('cached', [True, False])
def test_first_solana_mapping_keeps_events_already_referencing_address(
        database: DBHandler,
        cached: bool,
) -> None:
    """A by-signature decode for an already tracked address should not be invalidated."""
    transaction = create_test_solana_transactions()[0][0]
    relevant_address = make_solana_address()
    dbsolanatx = DBSolanaTx(database)
    with database.user_write() as write_cursor:
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[transaction],
            relevant_address=None,
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=SolanaEvent(
                tx_ref=transaction.signature,
                sequence_index=0,
                timestamp=TimestampMS(transaction.block_time * 1000),
                location=LOCATION_SOLANA,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SOL,
                amount=ONE,
                location_label=relevant_address,
            ),
        )
        tx_id = transaction.get_or_query_db_id(write_cursor)
        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_DECODED),
        )
        if cached:
            dbsolanatx.map_existing_transactions([transaction.signature], relevant_address)
        else:
            dbsolanatx.add_transactions(write_cursor, [transaction], relevant_address)
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM solana_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == 1
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM chain_events_info WHERE tx_ref=?',
            (transaction.signature.to_bytes(),),
        ).fetchone()[0] == 1


@pytest.mark.parametrize(('shared_token_account', 'token_only'), [
    (False, False), (True, False), (True, True),
])
def test_remove_wallet_with_shared_solana_transaction(
        database: DBHandler,
        shared_token_account: bool,
        token_only: bool,
) -> None:
    """Removing a wallet must clear its cursors even when another wallet keeps the transaction."""
    txs, first, second, ata = create_test_solana_transactions()
    tx = txs[0]
    dbtx = DBSolanaTx(database)
    chain = SupportedBlockchain.SOLANA
    with database.user_write() as cursor:
        database.add_blockchain_accounts(
            write_cursor=cursor,
            account_data=[BlockchainAccountData(chain=chain, address=a) for a in (first, second)],
        )
        cursor.execute(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            (first, ata),
        )
        if shared_token_account:
            cursor.execute(
                'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
                (second, ata),
            )
        database.set_dynamic_cache(
            write_cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
            address=ata, value=(pending := f'{txs[1].signature}:0'),
        )
        dbtx.add_transactions(cursor, [tx], ata)
        if not token_only:
            dbtx.map_existing_transactions([tx.signature], first)
            dbtx.map_existing_transactions([tx.signature], second)
        event_id = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=SolanaEvent(
                tx_ref=tx.signature,
                sequence_index=0,
                timestamp=TimestampMS(tx.block_time * 1000),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SOL,
                amount=ONE,
                location_label=first,
            ),
        )
        assert event_id is not None
        cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx.get_or_query_db_id(cursor), TX_DECODED),
        )
        database.remove_single_blockchain_accounts(cursor, chain, [first])
        expected = set() if token_only else {(second,)}
        if shared_token_account:
            expected.add((ata,))
        assert set(cursor.execute('SELECT address FROM solanatx_address_mappings')) == expected
        assert cursor.execute(
            'SELECT 1 FROM history_events WHERE identifier=?', (event_id,),
        ).fetchone() is None
        assert database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=ata,
        ) == (pending if shared_token_account else None)
        assert dbtx.get_existing_signatures(cursor, [tx.signature]) == {tx.signature}
        assert cursor.execute('SELECT COUNT(*) FROM solana_tx_mappings').fetchone()[0] == 0

        database.remove_single_blockchain_accounts(cursor, chain, [second])
        assert database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=ata,
        ) is None
        assert dbtx.get_existing_signatures(cursor, [tx.signature]) == set()


def test_solana_transactions_filtering(database: DBHandler) -> None:
    """Test filtering solana transactions by various criteria"""
    txs, sol_address1, _, _ = create_test_solana_transactions()
    with database.conn.write_ctx() as write_cursor:
        dbsolanatx = DBSolanaTx(database)
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs,
            relevant_address=sol_address1,
        )

    expected_sigs = [tx.signature for tx in txs]
    with database.conn.read_ctx() as cursor:
        # Test filtering by timestamp range
        result = dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(
                from_ts=Timestamp(1451606400),
                to_ts=Timestamp(1451706400),
            ),
        )
        assert [tx.signature for tx in result] == expected_sigs[:2]

        # Test filtering by success status - only successful transactions
        filter_query = SolanaTransactionsFilterQuery.make(success=True)
        result = dbsolanatx.get_transactions(cursor, filter_query)
        assert all(tx.success for tx in result)
        assert [tx.signature for tx in result] == expected_sigs[:2]

        # Test filtering by success status - only failed transactions
        filter_query = SolanaTransactionsFilterQuery.make(success=False)
        assert len(result := dbsolanatx.get_transactions(cursor, filter_query)) == 1
        assert not result[0].success
        assert result[0].signature == txs[2].signature

        # Test filtering with limit and ordering
        result = dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(
                offset=0,
                limit=2,
                order_by_rules=[('block_time', False)],  # Descending order
            ),
        )
        # Should get the two most recent transactions in descending order
        assert [tx.signature for tx in result] == expected_sigs[-2:][::-1]

        # Test combining multiple filters
        assert len(result := dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(
                from_ts=Timestamp(1451606400),
                to_ts=Timestamp(1452806400),
                success=True,
            ),
        )) == 2
        assert all(tx.success for tx in result)
        assert [tx.signature for tx in result] == expected_sigs[:2]

        # test transaction query by signature
        assert len(result := dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(signature=txs[1].signature),
        )) == 1
        assert result[0].signature == txs[1].signature

        # test query by non-existent signature
        assert len(dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(signature=make_solana_signature()),
        )) == 0


def test_solana_instruction_execution_order(database: DBHandler) -> None:
    """Test that nested instructions are returned in correct execution order"""
    with database.conn.write_ctx() as write_cursor:
        dbsolanatx = DBSolanaTx(database)
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[SolanaTransaction(
                signature=make_solana_signature(),
                slot=10000,
                block_time=Timestamp(1453906400),
                fee=5000,
                success=True,
                account_keys=[
                    (sol_address1 := make_solana_address()),
                    (sol_address2 := make_solana_address()),
                    (sol_address3 := make_solana_address()),
                    (program_address := make_solana_address()),
                    (program_address2 := make_solana_address()),
                ],
                instructions=[SolanaInstruction(  # Top-level instruction 0
                    execution_index=0,
                    parent_execution_index=None,
                    program_id=program_address,
                    data=b'top_level_0',
                    accounts=[sol_address1, sol_address2],
                ), SolanaInstruction(  # Top-level instruction 1
                        execution_index=1,
                        parent_execution_index=None,
                        program_id=program_address,
                        data=b'top_level_1',
                        accounts=[sol_address2, sol_address3],
                ), SolanaInstruction(  # Inner instructions for instruction 1
                    execution_index=0,
                    parent_execution_index=1,
                    program_id=program_address2,
                    data=b'inner_1_0',
                    accounts=[sol_address1],
                ), SolanaInstruction(
                    execution_index=1,
                    parent_execution_index=1,
                    program_id=program_address2,
                    data=b'inner_1_1',
                    accounts=[sol_address3],
                ), SolanaInstruction(  # Top-level instruction 2
                    execution_index=2,
                    parent_execution_index=None,
                    program_id=program_address,
                    data=b'top_level_2',
                    accounts=[sol_address1, sol_address3],
                ), SolanaInstruction(  # Inner instructions for instruction 2
                    execution_index=0,
                    parent_execution_index=2,
                    program_id=program_address2,
                    data=b'inner_2_0',
                    accounts=[sol_address2],
                ), SolanaInstruction(
                    execution_index=1,
                    parent_execution_index=2,
                    program_id=program_address2,
                    data=b'inner_2_1',
                    accounts=[sol_address1, sol_address2],
                )],
            )],  # only add the nested instructions transaction
            relevant_address=sol_address1,
        )

    with database.conn.read_ctx() as cursor:
        assert len(result := dbsolanatx.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(),
        )) == 1
        assert len(instructions := result[0].instructions) == 7  # 3 top-level + 2 inner for instruction 1 + 2 inner for instruction 2  # noqa: E501

        # Verify the correct execution order:
        # 1. Top-level instruction 0 (execution_index=0, parent_execution_index=None)
        # 2. Top-level instruction 1 (execution_index=1, parent_execution_index=None)
        # 3. Inner instruction 0 of instruction 1 (execution_index=0, parent_execution_index=1)
        # 4. Inner instruction 1 of instruction 1 (execution_index=1, parent_execution_index=1)
        # 5. Top-level instruction 2 (execution_index=2, parent_execution_index=None)
        # 6. Inner instruction 0 of instruction 2 (execution_index=0, parent_execution_index=2)
        # 7. Inner instruction 1 of instruction 2 (execution_index=1, parent_execution_index=2)
        expected_order = [
            (0, None, b'top_level_0'),
            (1, None, b'top_level_1'),
            (0, 1, b'inner_1_0'),
            (1, 1, b'inner_1_1'),
            (2, None, b'top_level_2'),
            (0, 2, b'inner_2_0'),
            (1, 2, b'inner_2_1'),
        ]
        for i, (expected_exec_idx, expected_parent_idx, expected_data) in enumerate(expected_order):  # noqa: E501
            assert instructions[i].execution_index == expected_exec_idx
            assert instructions[i].parent_execution_index == expected_parent_idx
            assert instructions[i].data == expected_data


def test_query_txs_not_decoded(database: DBHandler) -> None:
    txs, sol_address1, _, _ = create_test_solana_transactions()
    dbsolanatx = DBSolanaTx(database)
    with database.conn.write_ctx() as write_cursor:
        dbsolanatx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs,
            relevant_address=sol_address1,
        )
        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) '
            'SELECT identifier, ? FROM solana_transactions WHERE signature=?',
            (TX_DECODED + 1, bytes(txs[0].signature)),
        )
        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) '
            'SELECT identifier, ? FROM solana_transactions WHERE signature=?',
            (TX_DECODED + 2, bytes(txs[0].signature)),
        )

    # All txs are not decoded
    not_decoded_filter = SolanaTransactionsNotDecodedFilterQuery.make()
    assert dbsolanatx.get_transaction_hashes_not_decoded(
        filter_query=not_decoded_filter,
    ) == [tx.signature for tx in txs]
    assert dbsolanatx.count_hashes_not_decoded(filter_query=not_decoded_filter) == 3
    assert dbsolanatx.get_transaction_hashes_not_decoded(
        filter_query=SolanaTransactionsNotDecodedFilterQuery.make(limit=2),
    ) == [tx.signature for tx in txs[:2]]

    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT INTO solana_tx_mappings(tx_id, value) '
            'SELECT identifier, ? FROM solana_transactions WHERE signature=?',
            (TX_DECODED, bytes(txs[0].signature)),
        )

    assert dbsolanatx.get_transaction_hashes_not_decoded(
        filter_query=not_decoded_filter,
    ) == [tx.signature for tx in txs[1:]]
    assert dbsolanatx.count_hashes_not_decoded(filter_query=not_decoded_filter) == 2
