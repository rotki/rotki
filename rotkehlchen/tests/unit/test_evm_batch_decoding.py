from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.chain.arbitrum_one.types import ArbitrumOneTransaction
from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    CONSOLIDATION_REQUEST_CONTRACT,
    WITHDRAWAL_REQUEST_CONTRACT,
)
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.decoder import (
    TRANSACTION_READ_BATCH_SIZE,
    EVMTransactionDecoder,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.db.constants import TX_DECODED, HistoryMappingState
from rotkehlchen.db.drivers.sqlite import DBCursor
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.tests.utils.ethereum import txreceipt_to_data
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import ChainID, EvmTransactionAuthorization, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.decoding.decoder import ArbitrumOneTransactionDecoder
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.optimism.decoding.decoder import OptimismTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction


def _store(database: DBHandler, txs: list[EvmTransaction]) -> None:
    db = DBEvmTx(database)
    with database.user_write() as cursor:
        db.add_transactions(cursor, txs, relevant_address=None)
        for tx in txs:
            db.add_or_ignore_receipt_data(cursor, tx.chain_id, {
                'transactionHash': str(tx.tx_hash),
                'contractAddress': None,
                'type': 2,
                'logs': [],
            })


def test_batch_contexts(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Compare every field, including ones ignored by EvmTransaction.__eq__."""
    decoder = ethereum_transaction_decoder
    tx = replace(
        make_ethereum_transaction(),
        authorization_list=[
            EvmTransactionAuthorization(nonce=0, delegated_address=make_evm_address()),
        ],
    )
    empty = make_ethereum_transaction()
    _store(database, [empty, replace(tx, chain_id=ChainID.BASE)])
    ordered_logs = [
        EvmTxReceiptLog(2, b'first', WITHDRAWAL_REQUEST_CONTRACT),
        EvmTxReceiptLog(7, b'second', make_evm_address(), [b'b', b'a', b'c']),
        EvmTxReceiptLog(9, b'third', CONSOLIDATION_REQUEST_CONTRACT),
    ]
    receipt = EvmTxReceipt(tx.tx_hash, tx.chain_id, make_evm_address(), False, 4, [
        *reversed(ordered_logs), EvmTxReceiptLog(3, b'anonymous', make_evm_address()),
    ])
    db = DBEvmTx(database)
    with database.user_write() as cursor:
        db.add_transactions(cursor, [tx], relevant_address=None)
        db.add_or_ignore_receipt_data(cursor, tx.chain_id, txreceipt_to_data(receipt))

    hashes = [tx.tx_hash, empty.tx_hash, tx.tx_hash]
    actual = list(decoder._transaction_contexts(hashes))
    with database.conn.read_ctx() as cursor:
        expected = [decoder._load_transaction_context(cursor, h) for h in hashes]
    for context, single in zip(actual, expected, strict=True):
        assert vars(context.transaction) == vars(single.transaction)
        assert context.receipt == single.receipt
    assert actual[0].transaction.authorization_list == tx.authorization_list
    assert actual[0].receipt == replace(receipt, logs=ordered_logs)
    assert actual[1].receipt.logs == []
    assert actual[0].receipt.logs is not actual[2].receipt.logs


def test_fresh_delegation_revocation(
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """The last authorization determines the event both on the RPC miss and on redecode."""
    decoder = ethereum_transaction_decoder
    tx = replace(
        make_ethereum_transaction(),
        from_address=(account := ethereum_accounts[0]),
        to_address=account,
        value=0,
        authorization_list=[
            EvmTransactionAuthorization(nonce=1, delegated_address=make_evm_address()),
            EvmTransactionAuthorization(nonce=2, delegated_address=ZERO_ADDRESS),
        ],
    )
    receipt: dict[str, Any] = {
        'transactionHash': str(tx.tx_hash),
        'contractAddress': None,
        'type': 4,
        'logs': [],
    }
    with (
        patch.object(
            decoder.evm_inquirer, 'get_transaction_by_hash', return_value=(tx, receipt),
        ) as rpc,
        patch.object(
            decoder, '_get_or_decode_transaction_events',
            wraps=decoder._get_or_decode_transaction_events,
        ) as decode,
    ):
        for _ in range(2):
            events = decoder.decode_and_get_transaction_hashes(
                ignore_cache=True, tx_hashes=[tx.tx_hash],
            )
            assert events[-1].notes == f'Revoke account delegation for {account}'
            assert events[-1].address == ZERO_ADDRESS

    rpc.assert_called_once_with(tx.tx_hash)
    fresh_tx = decode.call_args_list[0].kwargs['transaction']
    assert fresh_tx.authorization_list == tx.authorization_list


def test_batch_read_count(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    txs = [make_ethereum_transaction() for _ in range(2 * TRANSACTION_READ_BATCH_SIZE + 3)]
    _store(database, txs)
    hashes = [tx.tx_hash for tx in reversed(txs)]
    hashes[1] = hashes[0]
    with patch.object(DBCursor, 'execute', autospec=True, side_effect=DBCursor.execute) as execute:
        contexts = ethereum_transaction_decoder._transaction_contexts(hashes)
        assert [ctx.transaction.tx_hash for ctx in contexts] == hashes
    assert sum(call.args[1].startswith('SELECT') for call in execute.call_args_list) == 2 * 3


def test_cancel_before_next_batch(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Progress and cancellation remain per transaction, before advancing the reader."""
    decoder = ethereum_transaction_decoder
    db = decoder.transactions.dbevmtx
    txs = [make_ethereum_transaction() for _ in range(TRANSACTION_READ_BATCH_SIZE + 1)]
    _store(database, txs)
    with (
        patch(
            'rotkehlchen.chain.decoding.decoder.checkpoint',
            side_effect=[None] * TRANSACTION_READ_BATCH_SIZE + [TaskCancelledError('stop')],
        ),
        patch.object(
            db, 'get_transactions_with_receipts', wraps=db.get_transactions_with_receipts,
        ) as read_batch,
        patch.object(
            decoder, '_decode_transaction_from_context', return_value=([], False, None),
        ) as decode,
        patch.object(decoder.msg_aggregator, 'add_message') as progress,
        pytest.raises(TaskCancelledError, match='stop'),
    ):
        decoder.decode_transaction_hashes(
            ignore_cache=False,
            tx_hashes=[tx.tx_hash for tx in txs],
            send_ws_notifications=True,
        )

    read_batch.assert_called_once()
    assert decode.call_count == TRANSACTION_READ_BATCH_SIZE
    assert [call.kwargs['data']['processed'] for call in progress.call_args_list] == list(
        range(0, TRANSACTION_READ_BATCH_SIZE, 10),
    )


def test_batch_changes_between_reads(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """A repull during decoding invalidates the remainder, including a reused row id."""
    first, second = make_ethereum_transaction(), make_ethereum_transaction()
    _store(database, [first, second])
    contexts = ethereum_transaction_decoder._transaction_contexts([first.tx_hash, second.tx_hash])
    assert next(contexts).transaction.tx_hash == first.tx_hash
    with database.user_write() as cursor:
        DBEvmTx(database).delete_evm_transaction_data(cursor, tx_hash=second.tx_hash)
    _store(database, [replace(second, value=42)])
    assert next(contexts).transaction.value == 42


def test_batch_fallback_order(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    decoder = ethereum_transaction_decoder
    local, missing = make_ethereum_transaction(), make_ethereum_transaction()
    _store(database, [local, replace(local, tx_hash=GENESIS_HASH)])
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [missing], relevant_address=None)

    def fetch(tx_hash: bytes) -> tuple[EvmTransaction, dict[str, Any]]:
        assert getattr(database.conn._borrowed_reader, 'reader', None) is None
        if tx_hash != missing.tx_hash:
            raise RemoteError('unknown hash', cause=FailureCause.NETWORK)

        return missing, {'transactionHash': str(tx_hash), 'contractAddress': None, 'logs': []}

    with (
        patch.object(decoder.evm_inquirer, 'get_transaction_by_hash', side_effect=fetch) as remote,
        patch.object(decoder.transactions, 'ensure_genesis_tx_data_exists') as genesis,
    ):
        contexts = decoder._transaction_contexts([
            local.tx_hash, GENESIS_HASH, missing.tx_hash, make_evm_tx_hash(),
        ])
        first = next(contexts)
        assert first.transaction.tx_hash == local.tx_hash
        genesis.assert_not_called()
        genesis.return_value = (replace(local, tx_hash=GENESIS_HASH), first.receipt)
        assert next(contexts).transaction.tx_hash == GENESIS_HASH
        genesis.assert_called_once_with()
        remote.assert_not_called()
        assert next(contexts).transaction.tx_hash == missing.tx_hash
        remote.assert_called_once_with(missing.tx_hash)
        with pytest.raises(InputError, match=r'transaction\. unknown hash'):
            next(contexts)


def test_batch_chain_specific_data(
        database: DBHandler,
        optimism_transaction_decoder: OptimismTransactionDecoder,
        arbitrum_one_transaction_decoder: ArbitrumOneTransactionDecoder,
) -> None:
    txs = [make_ethereum_transaction(), make_ethereum_transaction()]
    for chain in (ChainID.OPTIMISM, ChainID.ARBITRUM_ONE):
        _store(database, [replace(tx, chain_id=chain) for tx in txs])
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO optimism_transactions(tx_id, l1_fee) SELECT identifier, ? '
            'FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            ('0', txs[0].tx_hash, ChainID.OPTIMISM.serialize_for_db()),
        )
    hashes = [tx.tx_hash for tx in txs]
    with patch.object(
        optimism_transaction_decoder.evm_inquirer, 'maybe_get_l1_fees', return_value=123,
    ) as fees:
        first, second = optimism_transaction_decoder._transaction_contexts(hashes)
    fees.assert_called_once_with(account=txs[1].from_address, tx_hash=hashes[1], block_number=0)
    for context, expected_fee in ((first, 0), (second, 123)):
        assert isinstance(context.transaction, L2WithL1FeesTransaction)
        assert context.transaction.tx_type == 2
        assert context.transaction.l1_fee == expected_fee
    for context in arbitrum_one_transaction_decoder._transaction_contexts(hashes):
        assert isinstance(context.transaction, ArbitrumOneTransaction)
        assert context.transaction.tx_type == 2


def test_batch_redecode(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Compare returned events and persisted state with the original per-hash loop."""
    decoder = ethereum_transaction_decoder
    txs = [
        replace(
            make_ethereum_transaction(timestamp=Timestamp(i + 1)),
            from_address=ethereum_accounts[0],
        )
        for i in range(TRANSACTION_READ_BATCH_SIZE + 1)
    ]
    txs.append(make_ethereum_transaction())  # untracked, no events
    _store(database, txs)
    hashes = [tx.tx_hash for tx in reversed(txs)]
    events = decoder.decode_and_get_transaction_hashes(ignore_cache=True, tx_hashes=hashes)
    assert [event.tx_ref for event in events] == [h for h in hashes[1:] for _ in range(2)]
    with database.conn.read_ctx() as cursor:
        fee = decoder.dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[hashes[1]]),
        )[0]
    fee.notes = 'edited fee'
    with database.user_write() as cursor:
        decoder.dbevents.edit_history_event(
            write_cursor=cursor,
            event=fee,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    def redecode() -> tuple:
        decoded = decoder.decode_and_get_transaction_hashes(ignore_cache=True, tx_hashes=hashes)
        with database.conn.read_ctx() as cursor:
            saved = decoder.dbevents.get_history_events_internal(
                cursor=cursor,
                filter_query=EvmEventFilterQuery.make(tx_hashes=hashes),
            )
            mappings = cursor.execute(
                'SELECT tx_id, value FROM evm_tx_mappings ORDER BY tx_id',
            ).fetchall()
            ignored = cursor.execute('SELECT identifier FROM ignored_actions').fetchall()
        assert [event.notes for event in saved].count('edited fee') == 1
        assert mappings == [(i + 1, TX_DECODED) for i in range(len(txs))]
        assert ignored == [(txs[-1].identifier,)]
        return (
            [event.serialize_for_db() for event in decoded],
            [event.serialize_for_db() for event in saved],
            mappings,
            ignored,
        )

    single_reads = super(EVMTransactionDecoder, decoder)._transaction_contexts
    with patch.object(decoder, '_transaction_contexts', single_reads):
        expected = redecode()
    assert redecode() == expected


def test_writer_during_rpc(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Use the committed transaction and receipt together after a concurrent import."""
    decoder = ethereum_transaction_decoder
    local, missing, later = [make_ethereum_transaction() for _ in range(3)]
    _store(database, [local, later])

    def import_transactions() -> None:
        with database.user_write() as cursor:
            DBEvmTx(database).delete_evm_transaction_data(cursor, tx_hash=later.tx_hash)
        _store(database, [replace(missing, block_number=777), replace(later, block_number=778)])

    def fetch(tx_hash: bytes) -> tuple[EvmTransaction, dict[str, Any]]:
        assert getattr(database.conn._borrowed_reader, 'reader', None) is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(import_transactions).result(timeout=5)
        return missing, {
            'transactionHash': str(tx_hash),
            'type': 1,
            'contractAddress': None,
            'logs': [],
        }

    with patch.object(
        decoder.evm_inquirer, 'get_transaction_by_hash', side_effect=fetch,
    ) as remote:
        first, middle, last = decoder._transaction_contexts([
            local.tx_hash, missing.tx_hash, later.tx_hash,
        ])

    remote.assert_called_once_with(missing.tx_hash)
    assert first.transaction.tx_hash == local.tx_hash
    assert (middle.transaction.block_number, middle.receipt.tx_type) == (777, 2)
    assert last.transaction.block_number == 778


def test_reused_id_during_fee_lookup(
        database: DBHandler,
        optimism_transaction_decoder: OptimismTransactionDecoder,
) -> None:
    """A fee fetched for a deleted transaction must never attach to its replacement."""
    decoder = optimism_transaction_decoder
    original, other = [
        replace(make_ethereum_transaction(), chain_id=ChainID.OPTIMISM) for _ in range(2)
    ]
    _store(database, [original])

    def replace_transaction() -> None:
        with database.user_write() as cursor:
            DBEvmTx(database).delete_evm_transaction_data(cursor, tx_hash=original.tx_hash)
        _store(database, [other])

    def fetch(**_kwargs: Any) -> int:
        assert getattr(database.conn._borrowed_reader, 'reader', None) is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(replace_transaction).result(timeout=5)
        return 111

    with (
        patch.object(decoder.evm_inquirer, 'maybe_get_l1_fees', side_effect=fetch),
        pytest.raises(InputError, match='changed during L1 fee lookup'),
    ):
        next(decoder._transaction_contexts([original.tx_hash, other.tx_hash]))

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT tx_hash FROM evm_transactions').fetchall() == [
            (other.tx_hash,),
        ]
        assert cursor.execute('SELECT * FROM optimism_transactions').fetchall() == []


def test_partial_import_during_rpc(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """A transaction imported without a receipt may already be in another block."""
    decoder = ethereum_transaction_decoder
    tx = make_ethereum_transaction()
    imported = replace(tx, block_number=tx.block_number + 1)

    def import_transaction() -> None:
        with database.user_write() as cursor:
            DBEvmTx(database).add_transactions(cursor, [imported], relevant_address=None)

    def fetch(tx_hash: bytes) -> tuple[EvmTransaction, dict[str, Any]]:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(import_transaction).result(timeout=5)
        return tx, {'transactionHash': str(tx_hash), 'contractAddress': None, 'logs': []}

    with (
        patch.object(decoder.evm_inquirer, 'get_transaction_by_hash', side_effect=fetch),
        pytest.raises(InputError, match='changed during receipt lookup'),
    ):
        next(decoder._transaction_contexts([tx.tx_hash, tx.tx_hash]))

    with database.conn.read_ctx() as cursor:
        assert DBEvmTx(database).get_receipt(cursor, tx.tx_hash, tx.chain_id) is None


@pytest.mark.parametrize('with_receipt', [True, False])
@pytest.mark.parametrize(('stored_fee', 'rpc_fee', 'rpc_block', 'expected_fee'), [
    (None, 123, 42, 123),
    (None, 0, 42, 0),
    (0, 123, 42, 0),
    (456, 123, 42, 456),
    (None, 123, 43, None),
])
def test_concurrent_l1_fee_import(
        database: DBHandler,
        optimism_transaction_decoder: OptimismTransactionDecoder,
        with_receipt: bool,
        stored_fee: int | None,
        rpc_fee: int,
        rpc_block: int,
        expected_fee: int | None,
) -> None:
    """Only fill a missing fee when the concurrent import is for the same block."""
    decoder = optimism_transaction_decoder
    db = decoder.transactions.dbevmtx
    tx = replace(make_ethereum_transaction(), chain_id=ChainID.OPTIMISM, block_number=42)
    receipt: dict[str, Any] = {
        'transactionHash': str(tx.tx_hash),
        'contractAddress': None,
        'type': 2,
        'logs': [],
    }

    def import_transaction() -> None:
        with database.user_write() as cursor:
            db.add_transactions(
                cursor, [L2WithL1FeesTransaction(**vars(tx), l1_fee=stored_fee)], None,
            )
            if with_receipt:
                db.add_or_ignore_receipt_data(cursor, tx.chain_id, receipt)

    def fetch(tx_hash: bytes) -> tuple[EvmTransaction, dict[str, Any]]:
        assert tx_hash == tx.tx_hash
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(import_transaction).result(timeout=5)
        return (
            L2WithL1FeesTransaction(**vars(replace(tx, block_number=rpc_block)), l1_fee=rpc_fee),
            dict(receipt, blockNumber=hex(rpc_block), l1Fee=rpc_fee),
        )

    with (
        patch.object(decoder.evm_inquirer, 'get_transaction_by_hash', side_effect=fetch),
        patch.object(decoder.evm_inquirer, 'maybe_get_l1_fees') as indexer,
    ):
        if not with_receipt and rpc_block != tx.block_number:
            with pytest.raises(InputError, match='changed during receipt lookup'):
                next(decoder._transaction_contexts([tx.tx_hash]))
            with database.conn.read_ctx() as cursor:
                assert db.get_receipt(cursor, tx.tx_hash, tx.chain_id) is None
            return

        context = next(decoder._transaction_contexts([tx.tx_hash]))

    indexer.assert_not_called()
    assert context.receipt.tx_hash == tx.tx_hash
    assert isinstance(context.transaction, L2WithL1FeesTransaction)
    assert context.transaction.block_number == 42
    assert context.transaction.l1_fee == expected_fee
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT l1_fee FROM optimism_transactions').fetchall() == [
            (None if expected_fee is None else str(expected_fee),),
        ]


def test_conflicting_rpc_receipt(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """A reorg between the transaction and receipt requests must not save a mixed pair."""
    decoder = ethereum_transaction_decoder
    tx = replace(make_ethereum_transaction(), block_number=123)
    receipt: dict[str, Any] = {
        'transactionHash': str(tx.tx_hash),
        'blockNumber': '0x7c',
        'contractAddress': None,
        'logs': [],
    }
    with (
        patch.object(decoder.evm_inquirer, 'get_transaction_by_hash', return_value=(tx, receipt)),
        pytest.raises(InputError, match='changed during receipt lookup'),
    ):
        next(decoder._transaction_contexts([tx.tx_hash]))

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone() == (0,)
