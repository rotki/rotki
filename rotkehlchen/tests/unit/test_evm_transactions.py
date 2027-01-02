import time
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.api.result import FailResult
from rotkehlchen.api.services.transactions import TransactionsService
from rotkehlchen.api.websockets.typedefs import TransactionStatusStep, WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.accounts import BlockchainAccountData, OptionalBlockchainAccount
from rotkehlchen.chain.ethereum.constants import EVM_INDEXERS_NODE
from rotkehlchen.chain.evm.node_inquirer import DEGRADED_INDEXERS, QueryEnd
from rotkehlchen.chain.evm.transactions import (
    CHAIN_TOP_LAG,
    MIN_SPLITTABLE_QUERY_RANGE,
    RECEIPTS_QUERY_BATCH_SIZE,
    RangeQueryOutcome,
)
from rotkehlchen.chain.evm.types import (
    EvmAccount,
    EvmIndexer,
    NodeName,
    SerializableChainIndexerOrder,
    WeightedNode,
    string_to_evm_address,
)
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.concurrency import exception_of, spawn, wait
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ONE
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    HistoryMappingState,
    InternalTxSource,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmEventFilterQuery, EvmTransactionsFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    DataIntegrityError,
    IncompleteTransactionsQuery,
    RemoteError,
    RequestTooLargeError,
    cause_of,
)
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.internal_tx_conflicts import _repull_internal_tx_data
from rotkehlchen.tests.fixtures.messages import MockRotkiNotifier
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.tests.utils.ethereum import (
    INFURA_ETH_NODE,
    get_decoded_events_of_transaction,
    wait_until_all_nodes_connected,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    EVM_TX_RANGE_TYPES,
    ChainID,
    EvmInternalTransaction,
    EvmTransaction,
    EvmTransactionAuthorization,
    EVMTxHash,
    EvmTxRangeType,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.data_structures import LRUCacheWithRemove
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.chain.arbitrum_one.transactions import ArbitrumOneTransactions
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.ethereum.transactions import EthereumTransactions
    from rotkehlchen.chain.gnosis.node_inquirer import GnosisInquirer
    from rotkehlchen.chain.optimism.manager import OptimismManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.etherscan_like import TokenTransferAction
    from rotkehlchen.types import ChecksumEvmAddress


ADDR_1, ADDR_2, ADDR_3 = make_evm_address(), make_evm_address(), make_evm_address()
YAB_ADDRESS = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')


def _make_receipt_data(tx_hash: EVMTxHash) -> dict[str, Any]:
    return {
        'transactionHash': str(tx_hash),
        'contractAddress': None,
        'status': 1,
        'gasUsed': 1,
        'type': '0x0',
        'logs': [],
    }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[YAB_ADDRESS]])
@pytest.mark.parametrize('gnosis_accounts', [[YAB_ADDRESS]])
def test_delete_transactions_by_chain(
        database: DBHandler,
        gnosis_accounts,
        ethereum_inquirer,
        gnosis_inquirer,
        allow_gnosis_etherscan: None,
) -> None:
    """
    Test that deleting transactions by chain doesn't delete events
    for the same address in other chains.s
    """
    get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=deserialize_evm_tx_hash('0xac02ba9db26eee16f72a4b155fd07517ead140a539b1c41b67ba5a52b85d9dcb'),
        relevant_address=gnosis_accounts[0],
    )
    get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=deserialize_evm_tx_hash('0xafce539bd7fb898c5f03fdccf4c34e2c5c9ca321d612142953a7baf2849caafd'),
        relevant_address=gnosis_accounts[0],
    )
    ethereum_events, gnosis_events = 3, 2
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=write_cursor,
            filter_query=EvmEventFilterQuery.make(),
                        aggregate_by_group_ids=False,
        )
        assert len(events) == ethereum_events + gnosis_events

    with database.conn.write_ctx() as write_cursor:
        dbevmtx.delete_transactions(
            write_cursor=write_cursor,
            address=gnosis_accounts[0],
            chain=SupportedBlockchain.GNOSIS,
        )

    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(),
                        aggregate_by_group_ids=False,
        )
        assert len(events) == ethereum_events
        assert all(event.location == LOCATION_ETHEREUM for event in events)


def test_erc20_transfers_range_not_updated_on_remote_error(database: DBHandler, ethereum_manager: EthereumManager) -> None:  # noqa: E501
    address = make_evm_address()
    with database.conn.read_ctx() as cursor:  # verify no range is initially stored
        assert database.get_used_query_range(
            cursor=cursor,
            name=(location_string := f'{ethereum_manager.node_inquirer.blockchain.to_range_prefix("tokentxs")}_{address}'),  # noqa: E501
        ) is None

    with ExitStack() as stack:
        for indexer in (
            ethereum_manager.node_inquirer.etherscan,
            ethereum_manager.node_inquirer.blockscout,
            ethereum_manager.node_inquirer.routescan,
        ):
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_token_transaction_data',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK)),
            )

        assert ethereum_manager.transactions._get_token_transfers_for_ranges(
            address=address,
            start_ts=Timestamp(0),
            end_ts=Timestamp(1762453737),
        ) is RangeQueryOutcome.FAILED

    with database.conn.read_ctx() as cursor:  # ensure the range was not marked as pulled
        assert database.get_used_query_range(cursor=cursor, name=location_string) is None


def test_query_and_save_transactions_returns_only_new_hashes(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[existing_tx := make_ethereum_transaction()],
            relevant_address=(address := make_evm_address()),
        )

    with patch.object(
            ethereum_manager.node_inquirer,
            'get_transactions',
            return_value=iter([[existing_tx, new_tx := make_ethereum_transaction()]]),
    ):
        queried_hashes = ethereum_manager.transactions._query_and_save_transactions_for_range(
            address=address,
            period=TimestampOrBlockRange(range_type='blocks', from_value=0, to_value=1),
            return_queried_hashes=True,
        )

    assert queried_hashes == [new_tx.tx_hash]
    with database.conn.read_ctx() as cursor:
        txs = dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(chain_id=ChainID.ETHEREUM),
        )

    assert {tx.tx_hash for tx in txs} == {existing_tx.tx_hash, new_tx.tx_hash}


@pytest.mark.parametrize('customized', [False, True])
@pytest.mark.parametrize('has_existing_mapping', [False, True])
def test_existing_decoded_transaction_is_redecoded_for_new_address(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        customized: bool,
        has_existing_mapping: bool,
) -> None:
    """A newly discovered address invalidates stale decoded events."""
    dbevmtx = DBEvmTx(database)
    dbevents = DBHistoryEvents(database)
    transaction = make_ethereum_transaction()
    first_address, new_address = make_evm_address(), make_evm_address()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=first_address if has_existing_mapping else None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(transaction.tx_hash),
        )
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=transaction.tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(transaction.timestamp * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=first_address,
            ),
            mapping_values=(
                {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                if customized else None
            ),
        )
        tx_id = write_cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (transaction.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_DECODED),
        )
        if customized is False:
            database.add_to_ignored_action_ids(
                write_cursor=write_cursor,
                identifiers=[transaction.identifier],
            )

    database.pending_txs_tracker.mark_decoding_clean(
        SupportedBlockchain.ETHEREUM,
        Timestamp(1000),
    )
    timestamps, newly_inserted = ethereum_manager.transactions._batch_ensure_evm_txns_in_db(
        tx_hashes=[transaction.tx_hash],
        relevant_address=new_address,
    )

    assert timestamps == {transaction.tx_hash: transaction.timestamp}
    assert newly_inserted == []
    should_redecode = customized is False
    expected_remaining_entries = 0 if should_redecode else 1
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == expected_remaining_entries
        assert cursor.execute(
            'SELECT COUNT(*) FROM chain_events_info WHERE tx_ref=?',
            (transaction.tx_hash,),
        ).fetchone()[0] == expected_remaining_entries
        assert cursor.execute(
            'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=? AND address=?',
            (tx_id, new_address),
        ).fetchone()[0] == 1
        ignored_ids = database.get_ignored_action_ids(cursor)
        if customized:
            assert transaction.identifier not in ignored_ids
        else:
            # Auto-ignored zero-event transactions remain ignored because they cannot be
            # distinguished from transactions the user explicitly ignored.
            assert transaction.identifier in ignored_ids

    assert database.pending_txs_tracker.should_scan_decoding(
        blockchain=SupportedBlockchain.ETHEREUM,
        now=Timestamp(1000),
    ) is should_redecode
    if should_redecode:
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx_id, TX_DECODED),
            )
        ethereum_manager.transactions._batch_ensure_evm_txns_in_db(
            tx_hashes=[transaction.tx_hash],
            relevant_address=new_address,
        )
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id=? AND value=?',
                (tx_id, TX_DECODED),
            ).fetchone()[0] == 1
            assert cursor.execute(
                'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=? AND address=?',
                (tx_id, new_address),
            ).fetchone()[0] == 1


def test_first_evm_mapping_keeps_events_already_referencing_address(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """A by-hash decode for an already tracked address should not be invalidated."""
    dbevmtx = DBEvmTx(database)
    transaction = make_ethereum_transaction()
    relevant_address = make_evm_address()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(transaction.tx_hash),
        )
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=transaction.tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(transaction.timestamp * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=relevant_address,
            ),
        )
        tx_id = write_cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (transaction.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_DECODED),
        )

    ethereum_manager.transactions._batch_ensure_evm_txns_in_db(
        tx_hashes=[transaction.tx_hash],
        relevant_address=relevant_address,
    )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) FROM chain_events_info WHERE tx_ref=?',
            (transaction.tx_hash,),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=? AND address=?',
            (tx_id, relevant_address),
        ).fetchone()[0] == 1


def test_sync_batches_only_missing_receipts(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    txs = [
        make_ethereum_transaction(timestamp=Timestamp(i))
        for i in range(RECEIPTS_QUERY_BATCH_SIZE + 1)
    ]
    hashes = [tx.tx_hash for tx in txs]
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, txs, relevant_address=address)

    with (
        patch.object(inquirer, 'get_transactions_by_hash', side_effect=AssertionError),
        patch.object(inquirer, 'get_transaction_receipts', side_effect=lambda tx_hashes: [
            _make_receipt_data(h) for h in tx_hashes
        ]) as receipts,
    ):
        for _ in range(2):
            assert transactions._batch_ensure_evm_txns_in_db(
                tx_hashes=[*hashes, hashes[0]],
                relevant_address=address,
            ) == ({tx.tx_hash: tx.timestamp for tx in txs}, [])

    assert [query.kwargs['tx_hashes'] for query in receipts.call_args_list] == [
        hashes[:-1], hashes[-1:],
    ]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evmtx_receipts').fetchone() == (len(txs),)


def test_sync_mixed_parent_states(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    complete, pending, missing = txs = [make_ethereum_transaction() for _ in range(3)]
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [complete, pending], relevant_address=None)
        transactions.dbevmtx.add_or_ignore_receipt_data(
            cursor, ChainID.ETHEREUM, _make_receipt_data(complete.tx_hash),
        )

    with (
        patch.object(inquirer, 'get_transactions_by_hash', return_value=[
            (missing, _make_receipt_data(missing.tx_hash)),
        ]) as full,
        patch.object(inquirer, 'get_transaction_receipts', return_value=None) as batch,
        patch.object(inquirer, 'get_transaction_receipt', return_value=_make_receipt_data(
            pending.tx_hash,
        )) as single,
    ):
        timestamps, inserted = transactions._batch_ensure_evm_txns_in_db(
            tx_hashes=[tx.tx_hash for tx in txs],
            relevant_address=address,
        )

    full.assert_called_once_with(tx_hashes=[missing.tx_hash])
    batch.assert_called_once_with(tx_hashes=[pending.tx_hash])
    single.assert_called_once_with(tx_hash=pending.tx_hash)
    assert timestamps == {tx.tx_hash: tx.timestamp for tx in txs}
    assert inserted == [missing.tx_hash]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM evmtx_address_mappings m JOIN evmtx_receipts r '
            'ON m.tx_id=r.tx_id WHERE m.address=?', (address,),
        ).fetchone() == (3,)


@pytest.mark.parametrize(('gas_used', 'price', 'actual_used', 'actual_price'), [
    (263316, 37000000000, 279040, 36873562580),
    (147791, 0, 147791, 4862300),
    (47688, 1500000000, 81016, None),
])
def test_sync_reconciles_indexer_gas_with_receipt(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        gas_used: int,
        price: int,
        actual_used: int,
        actual_price: int | None,
) -> None:
    transactions = ethereum_manager.transactions
    tx = replace(make_ethereum_transaction(), gas=310000, gas_used=gas_used, gas_price=price)
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [tx], relevant_address=None)

    receipt = _make_receipt_data(tx.tx_hash) | {
        'from': tx.from_address.lower(), 'to': tx.to_address,
        'blockNumber': tx.block_number, 'gasUsed': actual_used,
    }
    if actual_price is not None:
        receipt['effectiveGasPrice'] = hex(actual_price)
    with (
        patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', side_effect=AssertionError),  # noqa: E501
        patch.object(ethereum_manager.node_inquirer, 'get_transaction_receipts', return_value=[receipt]),  # noqa: E501
    ):
        transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)

    with database.conn.read_ctx() as cursor:
        stored = transactions.dbevmtx.get_transactions_with_receipts(
            cursor, tx.chain_id, [tx.tx_hash],
        )[tx.tx_hash].transaction
    assert stored.gas_used == actual_used
    assert stored.gas_price == (price if actual_price is None else actual_price)


@pytest.mark.parametrize('prefix', ['tokentxs', 'internaltxs'])
def test_sync_retry_starts_after_last_listed_timestamp(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        prefix: EvmTxRangeType,
) -> None:
    """A stale parent timestamp must not move progress past the next unprocessed page."""
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    parent = replace(make_ethereum_transaction(make_evm_tx_hash(), Timestamp(555)), block_number=1)
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [parent], relevant_address=address)

    entry = {
        'hash': str(parent.tx_hash), 'timeStamp': '500', 'blockNumber': '1',
        'from': parent.from_address, 'to': address, 'value': '1', 'traceId': '1',
        'gas': '1', 'gasUsed': '1',
    }
    next_entry = entry | {'hash': str(make_evm_tx_hash()), 'timeStamp': '501', 'blockNumber': '2'}
    query = (
        transactions._get_token_transfers_for_ranges if prefix == 'tokentxs' else
        transactions._get_internal_transactions_for_ranges
    )
    with (
        patch('rotkehlchen.externalapis.etherscan_like.TRANSACTIONS_BATCH_NUM', 1),
        patch.object(inquirer, '_resolve_timestamp_range', return_value=(1, 2, frozenset())),
        patch.object(inquirer, '_get_indexers_in_order', return_value=[(EvmIndexer.ETHERSCAN, inquirer.etherscan)]),  # noqa: E501
        patch.object(inquirer.etherscan, '_maybe_paginate', return_value={'page': 2}),
        patch.object(inquirer.etherscan, '_query', side_effect=[
            [entry, next_entry], RemoteError('Second page failed', cause=FailureCause.NETWORK),
        ]) as pages,
        patch.object(inquirer, 'get_transactions_by_hash', side_effect=AssertionError),
        patch.object(inquirer, 'get_transaction_receipts', return_value=[_make_receipt_data(parent.tx_hash)]) as receipts,  # noqa: E501
    ):
        assert query(address, Timestamp(400), Timestamp(600)) == RangeQueryOutcome.FAILED

    assert pages.call_count == 2
    receipts.assert_called_once_with(tx_hashes=[parent.tx_hash])
    with database.conn.read_ctx() as cursor:
        assert transactions.dbranges.get_location_query_ranges(
            cursor=cursor,
            location_string=f'{inquirer.blockchain.to_range_prefix(prefix)}_{address}',
            start_ts=Timestamp(400),
            end_ts=Timestamp(600),
        ) == [(501, 600)]


def test_sync_nitro_requires_paid_gas_price(
        database: DBHandler,
        arbitrum_one_transactions: ArbitrumOneTransactions,
) -> None:
    transactions = arbitrum_one_transactions
    tx = replace(make_ethereum_transaction(), chain_id=ChainID.ARBITRUM_ONE, gas_price=10)
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [tx], relevant_address=None)

    receipt = _make_receipt_data(tx.tx_hash)
    with patch.object(
            transactions.evm_inquirer, 'get_transaction_receipts', return_value=[receipt],
    ):
        with pytest.raises(RemoteError, match='effectiveGasPrice'):
            transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)

        receipt['effectiveGasPrice'] = '0x8'
        transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)

    with database.conn.read_ctx() as cursor:
        assert transactions.dbevmtx.get_transactions_with_receipts(
            cursor, tx.chain_id, [tx.tx_hash],
        )[tx.tx_hash].transaction.gas_price == 8


@pytest.mark.parametrize('failure', [
    'unavailable', 'wrong_hash', 'wrong_block', 'wrong_sender', 'wrong_recipient', 'invalid_gas',
    'missing_authorization', 'missing_gas', 'boolean_gas', 'boolean_price',
])
def test_sync_incomplete_receipts_leave_range_open(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        failure: str,
) -> None:
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    address = make_evm_address()
    first, second = make_ethereum_transaction(), replace(make_ethereum_transaction(), gas_price=10)
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [first, second], relevant_address=address)

    failed_receipt = {
        'unavailable': RemoteError('Unavailable receipt', cause=FailureCause.NETWORK),
        'wrong_hash': _make_receipt_data(first.tx_hash),
        'wrong_block': _make_receipt_data(second.tx_hash) | {'blockNumber': 123},
        'wrong_sender': _make_receipt_data(second.tx_hash) | {'from': make_evm_address()},
        'wrong_recipient': _make_receipt_data(second.tx_hash) | {'to': None},
        'invalid_gas': _make_receipt_data(second.tx_hash) | {'gasUsed': -1},
        'missing_gas': {k: v for k, v in _make_receipt_data(second.tx_hash).items() if k != 'gasUsed'},  # noqa: E501
        'boolean_gas': _make_receipt_data(second.tx_hash) | {'gasUsed': False},
        'boolean_price': _make_receipt_data(second.tx_hash) | {'effectiveGasPrice': True},
        'missing_authorization': _make_receipt_data(second.tx_hash) | {'type': 4},
    }[failure]
    with (
        patch.object(inquirer, '_resolve_timestamp_range', return_value=(1, 2, frozenset())),
        patch.object(inquirer, 'get_token_transaction_data', return_value=[
            [(first.tx_hash, Timestamp(1), 1), (second.tx_hash, Timestamp(2), 2)],
        ]),
        patch.object(inquirer, 'get_transactions_by_hash', return_value=[
            (second, failed_receipt),
        ]) as full,
        patch.object(inquirer, 'get_transaction_receipts', return_value=None),
        patch.object(inquirer, 'get_transaction_receipt', side_effect=[
            _make_receipt_data(first.tx_hash), failed_receipt,
        ]),
    ):
        assert transactions._get_token_transfers_for_ranges(
            address, Timestamp(0), Timestamp(1000),
        ) is RangeQueryOutcome.FAILED

    if failure == 'missing_authorization':
        full.assert_called_once_with(tx_hashes=[second.tx_hash])
    else:
        full.assert_not_called()
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(
            cursor, name=f'{inquirer.blockchain.to_range_prefix("tokentxs")}_{address}',
        ) is None
        assert cursor.execute('SELECT COUNT(*) FROM evmtx_receipts').fetchone() == (0,)
        stored, receipt = transactions.dbevmtx.get_transactions_with_receipt_headers(
            cursor, second.chain_id, [second.tx_hash],
        )[second.tx_hash]
        assert receipt is None
        assert (stored.gas_used, stored.gas_price) == (second.gas_used, second.gas_price)


@pytest.mark.parametrize(('gas_used', 'gas_price'), [('False', '1'), ('1', 'True')])
def test_sync_repairs_malformed_stored_gas(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        gas_used: str,
        gas_price: str,
) -> None:
    transactions = ethereum_manager.transactions
    tx = make_ethereum_transaction()
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [tx], relevant_address=None)
        cursor.execute(
            'UPDATE evm_transactions SET gas_used=?, gas_price=? WHERE tx_hash=?',
            (gas_used, gas_price, tx.tx_hash),
        )

    receipt = _make_receipt_data(tx.tx_hash)
    with patch.object(ethereum_manager.node_inquirer, 'get_transaction_receipts', return_value=[receipt]):  # noqa: E501
        if gas_price == 'True':
            with pytest.raises(RemoteError):
                transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)
            receipt['effectiveGasPrice'] = '0x1'
        transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)

    with database.conn.read_ctx() as cursor:
        stored = transactions.dbevmtx.get_transactions_with_receipts(
            cursor, tx.chain_id, [tx.tx_hash],
        )[tx.tx_hash].transaction
        assert (stored.gas_used, stored.gas_price) == (1, 1)


@pytest.mark.parametrize('replace_parent', [True, False])
def test_sync_parent_replaced_during_receipt_lookup(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        replace_parent: bool,
) -> None:
    transactions = ethereum_manager.transactions
    address = make_evm_address()
    tx = replace(make_ethereum_transaction(), to_address=None)
    other = replace(make_ethereum_transaction(), to_address=None)
    with database.user_write() as cursor:
        # Keep a later row so the replacement cannot reuse the original identifier.
        transactions.dbevmtx.add_transactions(cursor, [tx, other], None)

    rotki = MagicMock()
    rotki.data.db = database
    rotki.chains_aggregator.get_chain_manager.return_value = ethereum_manager
    inquirer = ethereum_manager.node_inquirer
    target = tx if replace_parent else other

    def repull(tx_hashes: list[EVMTxHash]) -> list[dict[str, Any]]:
        TransactionsService(rotki)._decode_given_evm_tx(
            SupportedBlockchain.ETHEREUM, target.tx_hash, delete_custom=False,
        )
        return [_make_receipt_data(tx.tx_hash) | {'gasUsed': 2}]

    with (
        patch.object(inquirer, 'get_transaction_receipts', side_effect=repull) as fetch,
        patch.object(
            inquirer, 'get_transaction_by_hash',
            return_value=(target, _make_receipt_data(target.tx_hash)),
        ),
        patch.object(TransactionsService, '_services_without_credentials', return_value=set()),
        patch.object(ethereum_manager.transactions_decoder, 'decode_and_get_transaction_hashes', return_value=[]),  # noqa: E501
    ):
        if replace_parent:
            with pytest.raises(RemoteError) as error:
                transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], address)
            assert error.value.cause == FailureCause.CONFLICT
        transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], address)
        fetch.assert_called_once_with(tx_hashes=[tx.tx_hash])

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT t.gas_used FROM evm_transactions t JOIN evmtx_address_mappings m '
            'ON t.identifier=m.tx_id WHERE t.tx_hash=? AND m.address=?', (tx.tx_hash, address),
        ).fetchone() == (('1',) if replace_parent else ('2',))


def test_sync_parent_purged_during_receipt_lookup(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    transactions = ethereum_manager.transactions
    tx = make_ethereum_transaction()
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [tx], relevant_address=None)

    def purge_parent(tx_hashes: list[EVMTxHash]) -> list[dict[str, Any]]:
        with database.user_write() as cursor:
            transactions.dbevmtx.delete_evm_transaction_data(
                cursor, SupportedBlockchain.ETHEREUM, tx.tx_hash,
            )
        return [_make_receipt_data(h) for h in tx_hashes]

    with (
        patch.object(ethereum_manager.node_inquirer, 'get_transaction_receipts', purge_parent),
        pytest.raises(RemoteError, match='Transactions purged'),
    ):
        transactions._batch_ensure_evm_txns_in_db([tx.tx_hash], relevant_address=None)


@pytest.mark.parametrize('replacement_type', [None, '0x2'])
def test_sync_conflicting_authorization_receipt(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        replacement_type: str | None,
) -> None:
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    parent = make_ethereum_transaction()
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [parent], relevant_address=None)

    authorized = replace(parent, authorization_list=[EvmTransactionAuthorization(
        nonce=1, delegated_address=make_evm_address(),
    )])
    initial = _make_receipt_data(parent.tx_hash) | {'type': '0x4'}
    replacement = initial.copy()
    if replacement_type is None:
        del replacement['type']
    else:
        replacement['type'] = replacement_type
    with (
        patch.object(inquirer, 'get_transaction_receipts', return_value=[initial]),
        patch.object(
            inquirer, 'get_transactions_by_hash', return_value=[(authorized, replacement)],
        ),
        pytest.raises(RemoteError, match='EIP-7702'),
    ):
        transactions._batch_ensure_evm_txns_in_db([parent.tx_hash], relevant_address=None)

    with database.conn.read_ctx() as cursor:
        stored, receipt = transactions.dbevmtx.get_transactions_with_receipt_headers(
            cursor, parent.chain_id, [parent.tx_hash],
        )[parent.tx_hash]
        assert stored.authorization_list is None and receipt is None


def test_sync_refreshes_missing_and_stale_authorizations(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    transactions = ethereum_manager.transactions
    inquirer = ethereum_manager.node_inquirer
    auth = EvmTransactionAuthorization(nonce=1, delegated_address=make_evm_address())
    stale = EvmTransactionAuthorization(nonce=0, delegated_address=make_evm_address())
    stored = replace(make_ethereum_transaction(), authorization_list=[stale])
    incomplete = make_ethereum_transaction()
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [stored, incomplete], relevant_address=None)

    hashes = [stored.tx_hash, incomplete.tx_hash]
    receipts = [_make_receipt_data(h) | {'type': '0x4'} for h in hashes]
    with (
        patch.object(inquirer, 'get_transaction_receipts', return_value=receipts),
        patch.object(inquirer, 'get_transactions_by_hash', return_value=[
            (replace(stored, authorization_list=[stale, auth]), receipts[0]),
            (replace(incomplete, authorization_list=[auth]), receipts[1]),
        ]) as full,
    ):
        _, inserted = transactions._batch_ensure_evm_txns_in_db(hashes, relevant_address=None)

    full.assert_called_once_with(tx_hashes=hashes)
    assert inserted == []
    with database.conn.read_ctx() as cursor:
        contexts = transactions.dbevmtx.get_transactions_with_receipts(
            cursor, ChainID.ETHEREUM, hashes,
        )
        for tx_hash in hashes:
            assert contexts[tx_hash].transaction.authorization_list == [auth]


@pytest.mark.vcr(match_on=['uri', 'method', 'rpc_body_matcher'])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
def test_missing_transactions_are_fetched_in_batches(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        ethereum_manager_connect_at_start: list[WeightedNode],
) -> None:
    """Transactions missing from the DB are fetched with batched requests and come out
    identical to the ones of the per transaction query."""
    wait_until_all_nodes_connected(
        connect_at_start=ethereum_manager_connect_at_start,
        evm_inquirer=(inquirer := ethereum_manager.node_inquirer),
    )
    tx_hashes = [deserialize_evm_tx_hash(x) for x in (
        '0x5b180e3dcc19cd29c918b98c876f19393e07b74c07fd728102eb6241db3c2d5c',
        '0xa2fa5c6ce02f4206b80a07565c2c2ba0282638d5cec553f56e03f98ca113d4f8',
        '0x76dbd4fd8769af995b3597733ff6bf5daca619cb55a9d7347d8e3ab949ac5984',
    )]
    expected = {tx_hash: inquirer.get_transaction_by_hash(tx_hash) for tx_hash in tx_hashes}
    inquirer.block_to_timestamp_cache.clear()  # so that the blocks are queried in the batch
    # without a connected rpc node the caller has to fall back to per transaction queries
    assert inquirer.get_transactions_by_hash(
        tx_hashes=tx_hashes,
        call_order=[EVM_INDEXERS_NODE],
    ) is None

    with patch.object(inquirer, 'get_transaction_by_hash', wraps=inquirer.get_transaction_by_hash) as per_tx_query:  # noqa: E501
        timestamps, newly_inserted = ethereum_manager.transactions._batch_ensure_evm_txns_in_db(
            tx_hashes=tx_hashes,
            relevant_address=None,
        )

    assert per_tx_query.call_count == 0
    assert timestamps == {tx_hash: expected[tx_hash][0].timestamp for tx_hash in tx_hashes}
    assert set(newly_inserted) == set(tx_hashes)
    dbevmtx = DBEvmTx(database)
    with database.conn.read_ctx() as cursor:
        for tx_hash in tx_hashes:
            assert dbevmtx.get_transactions(
                cursor=cursor,
                filter_=EvmTransactionsFilterQuery.make(tx_hash=tx_hash),
            ) == [expected[tx_hash][0]]
            assert dbevmtx.get_receipt(
                cursor=cursor,
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
            ) is not None


def test_existing_transactions_are_batched_for_redecoding(database: DBHandler) -> None:
    dbevmtx = DBEvmTx(database)
    dbevents = DBHistoryEvents(database)
    transactions = [make_ethereum_transaction() for _ in range(3)]
    tx_ids: list[int] = []
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=transactions,
            relevant_address=make_evm_address(),
        )
        for transaction in transactions:
            tx_ids.append(tx_id := transaction.get_or_query_db_id(write_cursor))
            write_cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx_id, TX_DECODED),
            )
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=transactions[0].tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(transactions[0].timestamp * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with (
        patch.object(
            DBHistoryEvents,
            'delete_events_by_tx_ref',
            wraps=dbevents.delete_events_by_tx_ref,
        ) as delete_events_mock,
        patch.object(
            database.pending_txs_tracker,
            'mark_decoding_dirty',
            wraps=database.pending_txs_tracker.mark_decoding_dirty,
        ) as mark_decoding_dirty_mock,
        database.user_write() as write_cursor,
    ):
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=transactions,
            relevant_address=make_evm_address(),
        )

    assert delete_events_mock.call_count == 1
    assert set(delete_events_mock.call_args.kwargs['tx_refs']) == {
        transaction.tx_hash for transaction in transactions[1:]
    }
    mark_decoding_dirty_mock.assert_called_once_with(SupportedBlockchain.ETHEREUM)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            f'SELECT COUNT(*) FROM evm_tx_mappings WHERE value=? AND tx_id IN '
            f'({",".join(["?"] * len(tx_ids))})',
            (TX_DECODED, *tx_ids),
        ).fetchone()[0] == 1
        assert cursor.execute(
            f'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id IN '
            f'({",".join(["?"] * len(tx_ids))})',
            tx_ids,
        ).fetchone()[0] == len(tx_ids) * 2


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [[
    '0xBD6F210A624a792e7d30A2F7591Dc7Abce2F3C48',
]])
def test_shared_transaction_is_redecoded_for_new_address(
        database: DBHandler,
        gnosis_inquirer: GnosisInquirer,
        gnosis_accounts: list[ChecksumEvmAddress],
        allow_gnosis_etherscan: None,
) -> None:
    first_address = gnosis_accounts[0]
    new_address = string_to_evm_address('0xCDF16E42b6740D906858f37e9be495A59DAadE9E')
    tx_hash = deserialize_evm_tx_hash('0x69b568b97434807430a2f9eb5cbbbeaab701a32df76746a4e357386e5c431bab')  # noqa: E501
    initial_events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=tx_hash,
        relevant_address=first_address,
    )
    assert len(initial_events) == 3
    assert all(event.location_label != new_address for event in initial_events)

    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.GNOSIS,
                address=new_address,
            )],
        )
        transaction = dbevmtx.get_transactions(
            cursor=write_cursor,
            filter_=EvmTransactionsFilterQuery.make(
                tx_hash=tx_hash,
                chain_id=ChainID.GNOSIS,
            ),
        )[0]
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=new_address,
        )
        tx_id = transaction.get_or_query_db_id(write_cursor)
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=?',
            (tx_id,),
        ).fetchone()[0] == 2
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id=? AND value=?',
            (tx_id, TX_DECODED),
        ).fetchone()[0] == 0
        assert write_cursor.execute(
            'SELECT COUNT(*) FROM chain_events_info WHERE tx_ref=?',
            (tx_hash,),
        ).fetchone()[0] == 0

    with patch_decoder_reload_data():
        decoder.get_and_decode_undecoded_transactions(limit=None)

    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[tx_hash]),
        )

    assert len(events) == 4
    assert len(new_address_events := [
        event for event in events if event.location_label == new_address
    ]) == 1
    assert new_address_events[0].asset == Asset(
        'eip155:100/erc20:0x420CA0f9B9b604cE0fd9C18EF134C705e5Fa3430',
    )
    assert new_address_events[0].amount == FVal('4292.336430016873387617')


@pytest.mark.parametrize('discovery_type', ['erc20', 'internal'])
def test_cached_transaction_is_mapped_to_discovering_address(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        discovery_type: str,
) -> None:
    """Cached transactions should remain associated with every tracked address."""
    dbevmtx = DBEvmTx(database)
    transaction = make_ethereum_transaction()
    first_address, second_address, unrelated_address = (
        make_evm_address(),
        make_evm_address(),
        make_evm_address(),
    )
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=first_address,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(transaction.tx_hash),
        )

    if discovery_type == 'erc20':
        with (
            patch.object(
                ethereum_manager.node_inquirer,
                'get_blocknumber_by_time',
                side_effect=[0, 1, 0, 1],
            ),
            patch.object(
                ethereum_manager.node_inquirer,
                'get_token_transaction_data',
                return_value=[[(transaction.tx_hash, transaction.timestamp, transaction.block_number)]],  # noqa: E501
            ),
        ):
            for _ in range(2):
                ethereum_manager.transactions._query_and_save_token_transfers_for_range(
                    address=second_address,
                    period=TimestampOrBlockRange(
                        range_type='timestamps',
                        from_value=Timestamp(0),
                        to_value=Timestamp(1),
                    ),
                    location_string=f'eth_tokentxs_{second_address}',
                    update_ranges=False,
                )
    else:
        internal_transaction = EvmInternalTransaction(
            parent_tx_hash=transaction.tx_hash,
            chain_id=ChainID.ETHEREUM,
            trace_id=1,
            from_address=first_address,
            to_address=second_address,
            value=1,
            gas=1,
            gas_used=1,
        )
        with patch.object(
            ethereum_manager.node_inquirer,
            'get_transactions_with_source',
            side_effect=[
                (iter([[internal_transaction]]), EvmIndexer.ETHERSCAN),
                (iter([[internal_transaction]]), EvmIndexer.ETHERSCAN),
            ],
        ):
            for _ in range(2):
                ethereum_manager.transactions._query_and_save_internal_transactions_for_range(
                    address=second_address,
                    period=TimestampOrBlockRange(
                        range_type='blocks',
                        from_value=0,
                        to_value=1,
                    ),
                )

    with database.user_write() as write_cursor:
        tx_id = transaction.get_or_query_db_id(write_cursor)
        assert write_cursor.execute(
            'SELECT address FROM evmtx_address_mappings WHERE tx_id=? ORDER BY address',
            (tx_id,),
        ).fetchall() == sorted([(first_address,), (second_address,)])
        assert dbevmtx.get_transactions(
            cursor=write_cursor,
            filter_=EvmTransactionsFilterQuery.make(
                accounts=[EvmAccount(address=second_address, chain_id=ChainID.ETHEREUM)],
                chain_id=ChainID.ETHEREUM,
            ),
        ) == [transaction]
        assert dbevmtx.get_transactions(
            cursor=write_cursor,
            filter_=EvmTransactionsFilterQuery.make(
                accounts=[EvmAccount(address=unrelated_address, chain_id=ChainID.ETHEREUM)],
                chain_id=ChainID.ETHEREUM,
            ),
        ) == []
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=transaction.tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(transaction.timestamp * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=second_address,
            ),
        )
        dbevmtx.delete_transactions(
            write_cursor=write_cursor,
            address=first_address,
            chain=SupportedBlockchain.ETHEREUM,
        )

    with database.conn.read_ctx() as cursor:
        assert dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(
                accounts=[EvmAccount(address=second_address, chain_id=ChainID.ETHEREUM)],
                chain_id=ChainID.ETHEREUM,
            ),
        ) == [transaction]
        assert len(DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[transaction.tx_hash]),
        )) == 1


def test_query_and_save_internal_transactions_returns_only_new_hashes(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    existing_parent_tx, new_parent_tx = make_ethereum_transaction(), make_ethereum_transaction()
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[existing_parent_tx],
            relevant_address=(address := make_evm_address()),
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(existing_parent_tx.tx_hash),
        )

    def _mock_get_transaction_by_hash(
            tx_hash: EVMTxHash,
            call_order=None,
    ) -> tuple[EvmTransaction, dict[str, Any]]:
        if tx_hash == new_parent_tx.tx_hash:
            return new_parent_tx, _make_receipt_data(new_parent_tx.tx_hash)
        raise AssertionError(f'Unexpected tx hash {tx_hash!s}')

    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_with_source',
        return_value=(iter([[EvmInternalTransaction(
            parent_tx_hash=existing_parent_tx.tx_hash,
            chain_id=ChainID.ETHEREUM,
            trace_id=1,
            from_address=make_evm_address(),
            to_address=make_evm_address(),
            value=1,
            gas=1,
            gas_used=1,
        ), EvmInternalTransaction(
            parent_tx_hash=new_parent_tx.tx_hash,
            chain_id=ChainID.ETHEREUM,
            trace_id=2,
            from_address=make_evm_address(),
            to_address=make_evm_address(),
            value=1,
            gas=1,
            gas_used=1,
        ),
    ]]), EvmIndexer.ETHERSCAN)), patch.object(
        ethereum_manager.node_inquirer,
        'get_transaction_by_hash',
        side_effect=_mock_get_transaction_by_hash,
    ):
        queried_hashes = ethereum_manager.transactions._query_and_save_internal_transactions_for_range(  # noqa: E501
            address=address,
            period=TimestampOrBlockRange(range_type='blocks', from_value=0, to_value=1),
            return_queried_hashes=True,
        )

    assert queried_hashes == [new_parent_tx.tx_hash]


@pytest.mark.parametrize('case', [
    'fresh', 'legacy', 'call', 'empty', 'wrong hash', 'wrong trace', 'missing trace',
    'wrong gas', 'wrong recipient', 'wrong value', 'duplicate', 'both call types',
    'partial', 'complete', 'customized', 'matched', 'malformed', 'partial gas', 'account query',
    'zero delegate', 'zero collision', 'missing call ID', 'duplicate calls', 'wrong call hash',
    'broken call', 'unexplained omission', 'partial account query', 'gas correction',
    'missing timestamp', 'non-record', 'malformed gas', 'invalid trace', 'reindexed call',
    'one of two', 'trace overflow', 'accounting rule',
])
def test_refresh_filtered_delegatecalls(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        case: str,
) -> None:
    """Only explicit evidence for every removed row can invalidate previously decoded history."""
    parent = make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(50))
    dbevmtx = DBEvmTx(database)
    proxy, implementation, recipient = make_evm_address(), make_evm_address(), make_evm_address()
    cached = EvmInternalTransaction(
        parent_tx_hash=parent.tx_hash, chain_id=ChainID.ETHEREUM, trace_id=1,
        from_address=proxy, to_address=implementation, value=10 ** 18, gas=50000, gas_used=4000,
    )
    if case == 'one of two':
        recipient = implementation
    ordinary = cached._replace(trace_id=2, to_address=recipient)
    mapping = {
        'customized': HistoryMappingState.CUSTOMIZED, 'matched': HistoryMappingState.MATCHED,
    }
    two_cached = case in (
        'complete', 'partial', 'unexplained omission', 'partial account query', 'one of two',
    )
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [parent], relevant_address=proxy)
        dbevmtx.add_or_ignore_receipt_data(cursor, ChainID.ETHEREUM, _make_receipt_data(parent.tx_hash))  # noqa: E501
        parent_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=?', (parent.tx_hash,),
        ).fetchone()[0]
        if case != 'fresh':
            dbevmtx.add_evm_internal_transactions(
                cursor, [cached, ordinary] if two_cached else [cached],
                relevant_address=None,
            )
            event_id = DBHistoryEvents(database).add_history_event(
                write_cursor=cursor,
                event=EvmEvent(
                    tx_ref=parent.tx_hash, sequence_index=1,
                    timestamp=TimestampMS(parent.timestamp * 1000), location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH, amount=ONE, location_label=proxy, address=implementation,
                ),
                mapping_values=(
                    {HISTORY_MAPPING_KEY_STATE: mapping[case]} if case in mapping else None
                ),
            )
            cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)', (parent_id, TX_DECODED),
            )

    if case == 'accounting rule':
        assert event_id is not None
        rule_id = add_accounting_rule(
            database, HistoryEventType.SPEND, taxable=False, event_ids=[event_id],
        )
    if case != 'fresh':
        with database.user_write() as cursor:
            cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?)',
                (DBCacheStatic.STALE_BALANCES_FROM_TS.value, DBCacheStatic.STALE_COST_BASIS_FROM_TS.value),  # noqa: E501
            )

    raw = {
        'callType': 'delegatecall', 'traceId': '1', 'timeStamp': str(parent.timestamp),
        'hash': str(parent.tx_hash), 'blockNumber': '1', 'from': proxy, 'to': implementation,
        'value': str(cached.value), 'gas': str(cached.gas), 'gasUsed': str(cached.gas_used),
    }
    overrides: dict[str, dict[str, str]] = {
        'call': {'callType': 'call'}, 'wrong hash': {'hash': str(make_evm_tx_hash())},
        'wrong trace': {'traceId': '9'}, 'wrong gas': {'gasUsed': '3999'},
        'wrong recipient': {'to': recipient}, 'wrong value': {'value': '1'},
        'malformed': {'from': 'invalid'}, 'partial gas': {'gasUsed': '0'},
    }
    raw.update(overrides.get(case, {}))
    if case == 'missing trace':
        del raw['traceId']
    response: list[Any] = [] if case == 'empty' else [raw]
    if case == 'missing timestamp':
        del raw['timeStamp']
    elif case == 'reindexed call':
        response = [raw | {'callType': 'call', 'traceId': '2'}]
    elif case == 'one of two':
        response = [raw | {'callType': 'call'}]
    elif case == 'trace overflow':
        response.append(raw | {'callType': 'call', 'traceId': str(2 ** 63)})
    elif case == 'non-record':
        response.append(None)
    elif case in ('malformed gas', 'invalid trace'):
        call = raw | {'callType': 'call', 'traceId': '2', 'to': recipient}
        call['gas' if case == 'malformed gas' else 'traceId'] = 'bad'
        response.append(call)
    elif case == 'duplicate':
        response.append(raw.copy())
    elif case == 'zero delegate':
        response.append(raw | {'traceId': '2', 'value': '0'})
    elif case == 'zero collision':
        response.append(raw | {'callType': 'call', 'value': '0'})
    elif case == 'gas correction':
        response = [
            raw | {'callType': 'call', 'gasUsed': '4200'},
            raw | {'traceId': '2', 'to': recipient},
        ]
    elif case in (
        'both call types', 'partial', 'complete', 'missing call ID', 'duplicate calls',
        'wrong call hash', 'broken call', 'unexplained omission', 'partial account query',
    ):
        call = raw | {'callType': 'call', 'traceId': '2', 'to': recipient}
        if case == 'both call types':
            call['traceId'] = '1'
        elif case == 'partial':
            call['traceId'] = '3'
        elif case == 'missing call ID':
            del call['traceId']
        elif case == 'duplicate calls':
            response.append(call | {'to': make_evm_address()})
        elif case == 'wrong call hash':
            call['transactionHash'] = str(make_evm_tx_hash())
        elif case == 'broken call':
            del call['to']
        elif case == 'unexplained omission':
            response.clear()
        response.append(call)

    repair = case in ('legacy', 'complete', 'zero delegate')
    reject = not repair and case not in ('fresh', 'call', 'gas correction', 'reindexed call')
    inquirer = ethereum_manager.node_inquirer
    with (
        patch.object(inquirer.etherscan, '_query', return_value=response),
        patch.object(inquirer, '_try_indexers_with_name', side_effect=lambda func: (
            func(inquirer.etherscan), EvmIndexer.ETHERSCAN,
        )),
        pytest.raises(DataIntegrityError) if reject else nullcontext(),
    ):
        ethereum_manager.transactions._query_and_save_internal_transactions_for_parent_hash(
            parent_tx_hash=parent.tx_hash,
            address=proxy if case in ('account query', 'partial account query') else None,
        )

    with database.conn.read_ctx() as cursor:
        stored = cursor.execute(
            'SELECT trace_id, to_address FROM evm_internal_transactions '
            'WHERE parent_tx=? ORDER BY trace_id', (parent_id,),
        ).fetchall()
        retained_id = 2 if case == 'reindexed call' else 1
        assert stored == (
            ([] if repair or case == 'fresh' else [(retained_id, implementation)]) +
            ([(2, recipient)] if two_cached else [])
        )
        if case == 'fresh':
            return
        assert cursor.execute(
            'SELECT gas_used FROM evm_internal_transactions WHERE parent_tx=? AND trace_id=?',
            (parent_id, retained_id),
        ).fetchone() == (None if repair else ('4200' if case == 'gas correction' else '4000',))
        assert (cursor.execute(
            'SELECT 1 FROM history_events WHERE identifier=?', (event_id,),
        ).fetchone() is None) is repair
        assert (cursor.execute(
            'SELECT 1 FROM evm_tx_mappings WHERE tx_id=? AND value=?', (parent_id, TX_DECODED),
        ).fetchone() is None) is repair
        if case == 'accounting rule':
            assert cursor.execute(
                'SELECT event_id FROM accounting_rule_events WHERE rule_id=?', (rule_id,),
            ).fetchone() == (event_id,)
        for key in (DBCacheStatic.STALE_BALANCES_FROM_TS, DBCacheStatic.STALE_COST_BASIS_FROM_TS):
            assert database.get_static_cache(cursor, key) == (
                str(parent.timestamp * 1000) if repair else None
            )


@pytest.mark.parametrize('flow', ['conflict', 'api'])
@pytest.mark.parametrize('response', ['complete', 'different trace', 'missing delegatecall'])
def test_refresh_parent_with_filtered_traces(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        flow: str,
        response: str,
) -> None:
    """Check all rows before replacing the parent. A real forwarding call can look identical."""
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    assert tx.to_address is not None
    original = EvmInternalTransaction(
        parent_tx_hash=tx.tx_hash, chain_id=ChainID.ETHEREUM, trace_id=1,
        from_address=tx.to_address, to_address=make_evm_address(),
        value=tx.value, gas=50000, gas_used=45000,
    )
    other = original._replace(trace_id=2, to_address=make_evm_address())
    dbevmtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [tx], relevant_address=tx.from_address)
        dbevmtx.add_or_ignore_receipt_data(
            cursor, ChainID.ETHEREUM, _make_receipt_data(tx.tx_hash),
        )
        dbevmtx.add_evm_internal_transactions(cursor, [original, other], relevant_address=None)

    with database.conn.read_ctx() as cursor:
        assert [row[2] for row in cursor.execute((
            Path(__file__).resolve().parents[3] / 'tools/scripts/find_possible_delegatecalls.sql'
        ).read_text(encoding='utf8'))] == [1, 2]

    raw = {
        'callType': 'delegatecall', 'traceId': '1', 'timeStamp': str(tx.timestamp),
        'blockNumber': '1', 'from': tx.to_address, 'to': original.to_address,
        'value': str(tx.value), 'gas': '50000', 'gasUsed': '45000',
    }
    call = raw | {
        'callType': 'call', 'traceId': '3' if response == 'different trace' else '2',
        'to': other.to_address,
    }
    partial = response != 'complete'
    rotki = MagicMock()
    rotki.data.db = database
    rotki.chains_aggregator.get_chain_manager.return_value = ethereum_manager
    inquirer = ethereum_manager.node_inquirer
    with (
        patch.object(
            inquirer.etherscan, '_query',
            return_value=[call] if response == 'missing delegatecall' else [raw, call],
        ),
        patch.object(inquirer, '_try_indexers_with_name', side_effect=lambda func: (
            func(inquirer.etherscan), EvmIndexer.ETHERSCAN,
        )),
        patch.object(
            inquirer, 'get_transaction_by_hash', return_value=(tx, _make_receipt_data(tx.tx_hash)),
        ),
        patch.object(TransactionsService, '_services_without_credentials', return_value=set()),
        pytest.raises(DataIntegrityError) if partial else nullcontext(),
        patch.object(
            ethereum_manager.transactions_decoder, 'decode_and_get_transaction_hashes',
            return_value=[],
        ) as decode,
    ):
        if flow == 'conflict':
            assert _repull_internal_tx_data(
                database, rotki.chains_aggregator, ChainID.ETHEREUM, tx.tx_hash,
            ) is False
        else:
            TransactionsService(rotki)._decode_given_evm_tx(
                SupportedBlockchain.ETHEREUM, tx.tx_hash, delete_custom=False,
            )

    assert decode.call_count == int(flow == 'api' and not partial)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT trace_id FROM evm_internal_transactions ORDER BY trace_id',
        ).fetchall() == ([(1,), (2,)] if partial else [(2,)])


def test_empty_repull_blocked_when_db_has_internals(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Case A: empty re-pull + DB has existing internals => raises RemoteError, DB unchanged."""
    dbevmtx = DBEvmTx(database)
    parent_tx = make_ethereum_transaction()
    sender, receiver = make_evm_address(), make_evm_address()
    existing_internal_tx = EvmInternalTransaction(
        parent_tx_hash=parent_tx.tx_hash,
        chain_id=ChainID.ETHEREUM,
        trace_id=1,
        from_address=sender,
        to_address=receiver,
        value=100,
        gas=0,
        gas_used=0,
    )
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[parent_tx],
            relevant_address=None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(parent_tx.tx_hash),
        )
        dbevmtx.add_evm_internal_transactions(
            write_cursor=write_cursor,
            transactions=[existing_internal_tx],
            relevant_address=None,
        )

    # Indexer returns empty list (simulating Blockscout indexing issue)
    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_with_source',
        return_value=(iter([[]]), EvmIndexer.BLOCKSCOUT),
    ), pytest.raises(DataIntegrityError, match='empty result'):
        ethereum_manager.transactions._query_and_save_internal_transactions_for_parent_hash(
            parent_tx_hash=parent_tx.tx_hash,
        )

    # DB must remain untouched
    with database.conn.read_ctx() as cursor:
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (parent_tx.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    stored = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=parent_tx.tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert stored == [existing_internal_tx]


def test_empty_repull_allowed_when_db_has_no_internals(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Case B: empty re-pull + DB has no internals => no error, normal empty handling."""
    dbevmtx = DBEvmTx(database)
    parent_tx = make_ethereum_transaction()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[parent_tx],
            relevant_address=None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(parent_tx.tx_hash),
        )

    # Indexer returns empty list and DB has no existing internals — should be a no-op
    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_with_source',
        return_value=(iter([[]]), EvmIndexer.BLOCKSCOUT),
    ):
        ethereum_manager.transactions._query_and_save_internal_transactions_for_parent_hash(
            parent_tx_hash=parent_tx.tx_hash,
        )

    with database.conn.read_ctx() as cursor:
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (parent_tx.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    stored = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=parent_tx.tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert stored == []


def test_nonempty_repull_replaces_existing_internals(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Case C: non-empty re-pull + DB has existing internals => replacement succeeds."""
    dbevmtx = DBEvmTx(database)
    parent_tx = make_ethereum_transaction()
    sender, receiver = make_evm_address(), make_evm_address()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[parent_tx],
            relevant_address=None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(parent_tx.tx_hash),
        )
        dbevmtx.add_evm_internal_transactions(
            write_cursor=write_cursor,
            transactions=[EvmInternalTransaction(
                parent_tx_hash=parent_tx.tx_hash,
                chain_id=ChainID.ETHEREUM,
                trace_id=1,
                from_address=sender,
                to_address=receiver,
                value=50,
                gas=0,
                gas_used=0,
            )],
            relevant_address=None,
        )

    updated_internal_tx = EvmInternalTransaction(
        parent_tx_hash=parent_tx.tx_hash,
        chain_id=ChainID.ETHEREUM,
        trace_id=1,
        from_address=sender,
        to_address=receiver,
        value=50,
        gas=21000,  # updated gas
        gas_used=0,
    )
    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_with_source',
        return_value=(iter([[updated_internal_tx]]), EvmIndexer.ROUTESCAN),
    ):
        ethereum_manager.transactions._query_and_save_internal_transactions_for_parent_hash(
            parent_tx_hash=parent_tx.tx_hash,
        )

    with database.conn.read_ctx() as cursor:
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (parent_tx.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    stored = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=parent_tx.tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert stored == [updated_internal_tx]
    assert stored[0].source == InternalTxSource.ROUTESCAN
    # equality only checks identity, so assert every stored field of the replaced row
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT trace_id, from_address, to_address, value, gas, gas_used, source '
            'FROM evm_internal_transactions WHERE parent_tx=?',
            (parent_tx_id,),
        ).fetchall() == [(
            1, sender, receiver, '50', '21000', '0', InternalTxSource.ROUTESCAN.serialize_for_db(),
        )]


def test_query_range_replaces_internal_transactions_for_address(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Range refetch should replace stale internals for the queried address only."""
    dbevmtx = DBEvmTx(database)
    parent_tx = make_ethereum_transaction()
    queried_address, receiver = make_evm_address(), make_evm_address()
    unrelated_sender, unrelated_receiver = make_evm_address(), make_evm_address()
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[parent_tx],
            relevant_address=None,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(parent_tx.tx_hash),
        )
        dbevmtx.add_evm_internal_transactions(
            write_cursor=write_cursor,
            transactions=[EvmInternalTransaction(
                parent_tx_hash=parent_tx.tx_hash,
                chain_id=ChainID.ETHEREUM,
                trace_id=1,
                from_address=queried_address,
                to_address=receiver,
                value=100,
                gas=0,
                gas_used=0,
            ), EvmInternalTransaction(
                parent_tx_hash=parent_tx.tx_hash,
                chain_id=ChainID.ETHEREUM,
                trace_id=2,
                from_address=unrelated_sender,
                to_address=unrelated_receiver,
                value=111,
                gas=123,
                gas_used=0,
            )],
            relevant_address=None,
        )

    with database.conn.read_ctx() as cursor:
        tx_identifier = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (parent_tx.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
        rows_before = cursor.execute(
            'SELECT trace_id, from_address, to_address, value, gas, gas_used '
            'FROM evm_internal_transactions WHERE parent_tx=? ORDER BY trace_id ASC',
            (tx_identifier,),
        ).fetchall()
    assert rows_before == [
        (1, queried_address, receiver, '100', '0', '0'),
        (2, unrelated_sender, unrelated_receiver, '111', '123', '0'),
    ]

    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_with_source',
        return_value=(iter([[EvmInternalTransaction(
            parent_tx_hash=parent_tx.tx_hash,
            chain_id=ChainID.ETHEREUM,
            trace_id=1,
            from_address=queried_address,
            to_address=receiver,
            value=100,
            gas=30945,
            gas_used=0,
        )]]), EvmIndexer.ETHERSCAN),
    ):
        ethereum_manager.transactions._query_and_save_internal_transactions_for_range(
            address=queried_address,
            period=TimestampOrBlockRange(range_type='blocks', from_value=0, to_value=1),
        )

    with database.conn.read_ctx() as cursor:
        tx_identifier = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (parent_tx.tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
        rows = cursor.execute(
            'SELECT trace_id, from_address, to_address, value, gas, gas_used, source '
            'FROM evm_internal_transactions WHERE parent_tx=? ORDER BY trace_id ASC',
            (tx_identifier,),
        ).fetchall()

    # the refetched row (trace_id 1) gets the real indexer source ('etherscan'); the
    # untouched unrelated row (trace_id 2) keeps its legacy source from the initial insert
    assert rows == [
        (1, queried_address, receiver, '100', '30945', '0', InternalTxSource.ETHERSCAN.serialize_for_db()),  # noqa: E501
        (2, unrelated_sender, unrelated_receiver, '111', '123', '0', InternalTxSource.LEGACY.serialize_for_db()),  # noqa: E501
    ]


def test_query_and_save_erc20_transfers_returns_only_new_hashes(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    address = make_evm_address()
    existing_tx = make_ethereum_transaction()
    new_tx = make_ethereum_transaction()
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[existing_tx],
            relevant_address=address,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=_make_receipt_data(existing_tx.tx_hash),
        )

    period = TimestampOrBlockRange(
        range_type='timestamps',
        from_value=Timestamp(0),
        to_value=Timestamp(1),
    )
    location_string = (
        f'{ethereum_manager.node_inquirer.blockchain.to_range_prefix("tokentxs")}_{address}'
    )

    def _mock_get_transaction_by_hash(
            tx_hash: EVMTxHash,
            call_order=None,
    ) -> tuple[EvmTransaction, dict[str, Any]]:
        if tx_hash == new_tx.tx_hash:
            return new_tx, _make_receipt_data(new_tx.tx_hash)
        raise AssertionError(f'Unexpected tx hash {tx_hash!s}')

    with patch.object(
            ethereum_manager.node_inquirer,
            'get_blocknumber_by_time',
            side_effect=[0, 1],
    ), patch.object(
            ethereum_manager.node_inquirer,
            'get_token_transaction_data',
            return_value=[[(tx.tx_hash, tx.timestamp, tx.block_number) for tx in (existing_tx, new_tx)]],  # noqa: E501
    ), patch.object(
            ethereum_manager.node_inquirer,
            'get_transaction_by_hash',
            side_effect=_mock_get_transaction_by_hash,
    ):
        queried_hashes = ethereum_manager.transactions._query_and_save_token_transfers_for_range(
            address=address,
            period=period,
            location_string=location_string,
            return_queried_hashes=True,
        )

    assert queried_hashes == [new_tx.tx_hash]


@pytest.mark.parametrize(('action', 'range_type'), [
    ('tokennfttx', 'nfttxs'),
    ('token1155tx', 'erc1155txs'),
])
def test_nft_transfers_have_their_own_range(
        database: DBHandler,
        ethereum_manager: EthereumManager,
        action: TokenTransferAction,
        range_type: EvmTxRangeType,
) -> None:
    """ERC721 and ERC1155 transfers are each listed with their own action and tracked in their
    own range only.

    Indexers list NFT transfers apart from ERC20 ones, so NFTs arriving in transactions
    the account did not send were never fetched. Their own range lets accounts whose ERC20
    transfers are already synced backfill them, and it is cleared with the account's other
    transaction ranges.
    """
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer
    address, tx_hash = make_evm_address(), make_evm_tx_hash()
    actions: list[str] = []

    def get_token_transaction_data(
            account: ChecksumEvmAddress,
            from_block: int,
            to_block: int,
            action: str,
    ) -> Iterator[list[tuple[EVMTxHash, Timestamp, int]]]:
        actions.append(action)
        yield [(tx_hash, Timestamp(1500), 1)]

    with (
        patch.object(inquirer, '_resolve_timestamp_range', side_effect=lambda from_ts, to_ts, query_end: (from_ts, to_ts, frozenset())),  # noqa: E501
        patch.object(inquirer, 'get_token_transaction_data', side_effect=get_token_transaction_data),  # noqa: E501
        patch.object(transactions, '_batch_ensure_evm_txns_in_db', return_value=({tx_hash: Timestamp(1500)}, [tx_hash])) as ensure_in_db,  # noqa: E501
    ):
        assert transactions._get_token_transfers_for_ranges(
            address=address,
            start_ts=Timestamp(1000),
            end_ts=Timestamp(2000),
            action=action,
        ) == RangeQueryOutcome.QUERIED

    assert actions == [action]
    ensure_in_db.assert_called_once_with(tx_hashes=[tx_hash], relevant_address=address)
    names = {
        prefix: f'{inquirer.blockchain.to_range_prefix(prefix)}_{address}'
        for prefix in EVM_TX_RANGE_TYPES
    }
    with database.conn.read_ctx() as cursor:
        ranges = {
            prefix: database.get_used_query_range(cursor=cursor, name=name)
            for prefix, name in names.items()
        }
    assert {prefix: x for prefix, x in ranges.items() if x is not None} == {range_type: (1000, 2000)}  # noqa: E501

    with database.user_write() as write_cursor:
        DBEvmTx(database).delete_transactions(
            write_cursor=write_cursor,
            address=address,
            chain=SupportedBlockchain.ETHEREUM,
        )
        assert database.get_used_query_range(cursor=write_cursor, name=names[range_type]) is None


@pytest.mark.parametrize('failing_action', ['tokennfttx', 'token1155tx'])
def test_failed_nft_query_does_not_fail_the_address(
        ethereum_manager: EthereumManager,
        failing_action: TokenTransferAction,
) -> None:
    """An NFT transfer query that fails must not report the address's history as failed.

    NFT discovery only adds transfers on top of the normal, internal and ERC20 transactions.
    Its range stays unrecorded, so the next sync retries it.
    """
    transactions = ethereum_manager.transactions
    queried_actions: list[str] = []

    def get_token_transfers(action: str, **kwargs: Any) -> RangeQueryOutcome:
        queried_actions.append(action)
        return RangeQueryOutcome.FAILED if action == failing_action else RangeQueryOutcome.QUERIED

    end_ts = ts_now()
    with (
        patch.object(transactions, '_get_transactions_for_range', return_value=RangeQueryOutcome.QUERIED),  # noqa: E501
        patch.object(transactions, '_get_internal_transactions_for_ranges', return_value=RangeQueryOutcome.QUERIED),  # noqa: E501
        patch.object(transactions, '_get_token_transfers_for_ranges', side_effect=get_token_transfers),  # noqa: E501
    ):
        assert transactions.single_address_query_transactions(
            address=make_evm_address(),
            start_ts=Timestamp(0),
            end_ts=end_ts,
            query_end=QueryEnd(timestamp=end_ts, block=100, failed=frozenset()),
        ) is True

    assert queried_actions == ['tokentx', 'tokennfttx', 'token1155tx']


@pytest.mark.parametrize('failed', ['txs', 'internaltxs', 'tokentxs'])
def test_erc1155_transfers_wait_for_the_transactions(
        ethereum_manager: EthereumManager,
        failed: Literal['txs', 'internaltxs', 'tokentxs'],
) -> None:
    """The ERC1155 spam filter keeps mass mints the address made by its stored transactions. If
    any failed to be queried its own mints would be skipped, and their range saved for good. A
    smart account's own transactions only come from the internal and token transfer queries."""
    transactions = ethereum_manager.transactions
    queried_actions: list[str] = []

    def get_token_transfers(action: str, **kwargs: Any) -> RangeQueryOutcome:
        queried_actions.append(action)
        if action == 'tokentx' and failed == 'tokentxs':
            return RangeQueryOutcome.FAILED
        return RangeQueryOutcome.QUERIED

    def outcome(range_type: str) -> RangeQueryOutcome:
        return RangeQueryOutcome.FAILED if range_type == failed else RangeQueryOutcome.QUERIED

    end_ts = ts_now()
    with (
        patch.object(transactions, '_get_transactions_for_range', return_value=outcome('txs')),
        patch.object(transactions, '_get_internal_transactions_for_ranges', return_value=outcome('internaltxs')),  # noqa: E501
        patch.object(transactions, '_get_token_transfers_for_ranges', side_effect=get_token_transfers),  # noqa: E501
    ):
        assert transactions.single_address_query_transactions(
            address=make_evm_address(),
            start_ts=Timestamp(0),
            end_ts=end_ts,
            query_end=QueryEnd(timestamp=end_ts, block=100, failed=frozenset()),
        ) is False

    assert queried_actions == ['tokentx', 'tokennfttx']


@pytest.mark.parametrize('chain', [SupportedBlockchain.ETHEREUM, None])
def test_chain_purge_clears_nft_ranges(
        database: DBHandler,
        chain: Literal[SupportedBlockchain.ETHEREUM] | None,
) -> None:
    """Purging the transactions of one or all chains clears their NFT transfer ranges with the
    others.
    """
    address = make_evm_address()
    names = [
        f'{SupportedBlockchain.ETHEREUM.to_range_prefix(range_type)}_{address}'
        for range_type in EVM_TX_RANGE_TYPES
    ]
    with database.user_write() as write_cursor:
        for name in names:
            DBQueryRanges(database).update_used_query_range(
                write_cursor=write_cursor,
                location_string=name,
                queried_ranges=[(Timestamp(0), Timestamp(100))],
            )
        DBEvmTx(database).delete_evm_transaction_data(
            write_cursor=write_cursor,
            chain=chain,
        )
        assert all(database.get_used_query_range(cursor=write_cursor, name=name) is None for name in names)  # noqa: E501


@pytest.mark.vcr(match_on=['etherscan_matcher', 'rpc_body_matcher'])
@pytest.mark.usefixtures('individual_receipt_queries')
@pytest.mark.parametrize('db_settings', [{'evm_indexers_order': SerializableChainIndexerOrder(
    order={ChainID.OPTIMISM: [EvmIndexer.ETHERSCAN, EvmIndexer.BLOCKSCOUT, EvmIndexer.ROUTESCAN]},
)}])
@pytest.mark.parametrize('optimism_manager_connect_at_start', [(WeightedNode(node_info=NodeName(name='mainnet-optimism', endpoint='https://mainnet.optimism.io', owned=True, blockchain=SupportedBlockchain.OPTIMISM), active=True, weight=ONE),)])  # noqa: E501
@pytest.mark.parametrize('optimism_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
@pytest.mark.parametrize('tested_indexer', ['blockscout', 'routescan'])
def test_indexers_fall_back_properly(
        database: DBHandler,
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
        tested_indexer: str,
        allow_optimism_routescan: None,
) -> None:
    """Test that queries such as txlist, txlistinteral, etc which rely on indexers such as
    etherscan, blockscout, and routescan properly fall back to the next indexer on failure.
    """
    assert optimism_manager.node_inquirer.blockscout is not None
    txs_mocks, hashes_mocks, unused_mocks, have_reached_tested_indexer = [], [], [], False
    degraded_mocks: list[Any] = []
    notifier = MockRotkiNotifier()
    with ExitStack() as stack:
        stack.enter_context(patch.object(
            target=optimism_manager.transactions.msg_aggregator,
            attribute='rotki_notifier',
            new=notifier,
        ))
        for indexer, name in (
            (optimism_manager.node_inquirer.etherscan, 'etherscan'),
            (optimism_manager.node_inquirer.blockscout, 'blockscout'),
            (optimism_manager.node_inquirer.routescan, 'routescan'),
        ):
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_blocknumber_by_time',
                wraps=indexer.get_blocknumber_by_time,
            ) if name == tested_indexer else patch.object(
                target=indexer,
                attribute='get_blocknumber_by_time',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
            ))
            txs_mock = stack.enter_context(patch.object(
                target=indexer,
                attribute='get_transactions',
                wraps=indexer.get_transactions,
            ) if name == tested_indexer else patch.object(
                target=indexer,
                attribute='get_transactions',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
            ))
            hashes_mock = stack.enter_context(patch.object(
                target=indexer,
                attribute='get_token_transaction_data',
                wraps=indexer.get_token_transaction_data,
            ) if name == tested_indexer else patch.object(
                target=indexer,
                attribute='get_token_transaction_data',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
            ))

            if have_reached_tested_indexer:
                unused_mocks.extend([txs_mock, hashes_mock])
            elif name == tested_indexer:
                txs_mocks.append(txs_mock)
                hashes_mocks.append(hashes_mock)
            else:  # failed to resolve the block range, so must not be asked for its data
                degraded_mocks.extend([txs_mock, hashes_mock])

            if name == tested_indexer:
                have_reached_tested_indexer = True

        optimism_manager.transactions.single_address_query_transactions(
            address=optimism_accounts[0],
            start_ts=Timestamp(1729116000),
            end_ts=Timestamp(1729117000),
        )  # Query a small range that returns only two txs

    # An indexer that could not resolve the block range has shown its index does not cover
    # it, so it must not be asked for the transactions of that same range. Its empty answer
    # would look like the address had no activity and would get the range marked as queried.
    assert all(degraded_mock.call_count == 0 for degraded_mock in degraded_mocks)

    # Check the txlist and txlistinternal actions were called for all used indexers
    assert all(txs_mock.call_count == 2 for txs_mock in txs_mocks)
    assert all(
        {x.kwargs['action'] for x in txs_mock.call_args_list} == {'txlist', 'txlistinternal'}
        for txs_mock in txs_mocks
    )
    # Check that the token transfer queries happened once per kind for all used indexers
    assert all(hashes_mock.call_count == 3 for hashes_mock in hashes_mocks)
    assert all(
        [x.kwargs['action'] for x in hashes_mock.call_args_list] == ['tokentx', 'tokennfttx', 'token1155tx']  # noqa: E501
        for hashes_mock in hashes_mocks
    )
    assert all(hashes_mock.call_args_list == hashes_mocks[0].call_args_list for hashes_mock in hashes_mocks)  # noqa: E501
    # Check that all unused indexers were not called
    assert all(unused_mock.call_count == 0 for unused_mock in unused_mocks)
    # The indexers that failed before the tested one do not make the address fail
    assert [
        msg.data['status'] for msg in notifier.messages  # type: ignore[call-overload]
        if msg.message_type == WSMessageType.TRANSACTION_STATUS
    ][-1] == str(TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED)

    # Check that the actual tx data is present in the DB
    dbevmtx = DBEvmTx(database)
    with database.conn.read_ctx() as cursor:
        txs = dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(),
        )
        assert len(txs) == 2
        assert {x.tx_hash for x in txs} == {
            (tx_hash1 := deserialize_evm_tx_hash('0x24cf6c88c9645cb5e92596488206319c39a0a1c4e2829a83c690df8f11cb80b6')),  # noqa: E501
            deserialize_evm_tx_hash('0x6d11b151d37310d148ca9177b436bad7f5caea7bb41591acf7b2d11466088d80'),
        }

        # Check that an internal tx (always queried via an indexer) was properly retrieved.
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash1, ChainID.OPTIMISM.serialize_for_db()),
        ).fetchone()[0]
        internal_txs = dbevmtx.get_evm_internal_transactions(
            parent_tx_hash=tx_hash1,
            blockchain=SupportedBlockchain.OPTIMISM,
            parent_tx_id=parent_tx_id,
        )
        assert len(internal_txs) == 1  # tx has two internal txs but only one involves the tracked address.  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
def test_all_indexers_get_same_tx_results(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that all indexers return the same results for the same tx queries."""
    txlist_results: list[list[EvmTransaction]] = []
    txlistinteral_results: list[list[EvmInternalTransaction]] = []
    period = TimestampOrBlockRange(
        range_type='timestamps',
        from_value=Timestamp(1720000000),
        to_value=Timestamp(1735000000),
    )
    for indexer in (
        ethereum_inquirer.etherscan,
        ethereum_inquirer.blockscout,
        ethereum_inquirer.routescan,
    ):
        # get_transactions returns an iterator of lists. Consume the iterator, check that only
        # one list was returned, and append that list to the result lists.
        assert len(txlist_result := cast('list[list[EvmTransaction]]', list(indexer.get_transactions(  # noqa: E501
            chain_id=ethereum_inquirer.chain_id,
            account=ethereum_accounts[0],
            action='txlist',
            period_or_hash=period,
        )))) == 1
        txlist_results.append(txlist_result[0])

        assert len(txlistinternal_result := cast(
            'list[list[EvmInternalTransaction]]',
            list(indexer.get_transactions(
            chain_id=ethereum_inquirer.chain_id,
            account=ethereum_accounts[0],
            action='txlistinternal',
            period_or_hash=period,
            )),
        )) == 1
        txlistinteral_results.append(txlistinternal_result[0])

    # Check that there are 6 txs and 1 internal tx for the requested range and that the results
    # from each indexer all match. trace_id is excluded since it varies between indexers.
    assert len(txlist_results[0]) == 6
    assert all(x == txlist_results[0] for x in txlist_results[1:])
    assert len(txlistinteral_results[0]) == 1
    for idx, internal_tx_list in enumerate(txlistinteral_results):
        txlistinteral_results[idx] = [x._replace(trace_id=0) for x in internal_tx_list]
    assert all(x == txlistinteral_results[0] for x in txlistinteral_results[1:])


def test_wait_until_no_query_for_releases_locks_on_error(
        eth_transactions: EthereumTransactions,
) -> None:
    """Test that the address tx locks are released when the caller's body raises.

    Regression test for account removal failing while holding the locks
    (remove_single_blockchain_accounts enters the context manager via ExitStack,
    which throws the body's exception into the generator at the yield point),
    leaking the locks forever and permanently blocking all transaction querying
    for those addresses - and with it the periodic tx query task - until restart.
    """
    addresses = [make_evm_address(), make_evm_address()]

    def removal_that_fails() -> None:
        with ExitStack() as stack:
            stack.enter_context(eth_transactions.wait_until_no_query_for(addresses))
            raise ValueError('simulated error during account removal')

    with pytest.raises(ValueError, match='simulated'):
        removal_that_fails()

    for address in addresses:
        assert eth_transactions.address_tx_locks[address].locked() is False


def test_too_large_range_is_split_and_retried(ethereum_manager: EthereumManager) -> None:
    """A range an indexer refuses to serve must be halved and retried, not abandoned.

    Etherscan answers an oversized range by asking for a smaller dataset instead of
    returning data, and rotki's first query for an address covers the whole chain history.
    """
    served: list[tuple[Timestamp, Timestamp]] = []

    def query(chunk_start: Timestamp, chunk_end: Timestamp, progress_start: Timestamp) -> None:
        assert progress_start == 0, 'progress of every chunk must start at the outer range start'
        served.append((chunk_start, chunk_end))
        if chunk_end - chunk_start > 20000:
            raise RequestTooLargeError('Query Timeout occurred')

    ethereum_manager.transactions._query_range_in_splittable_chunks(
        query=query,
        start_ts=Timestamp(0),
        end_ts=Timestamp(80000),
    )
    # the chunks that were actually served must tile the range, oldest first, without gaps
    assert [x for x in served if x[1] - x[0] <= 20000] == [
        (0, 20000), (20001, 40000), (40001, 60000), (60001, 80000),
    ]


def test_too_large_range_stops_splitting_at_the_floor(ethereum_manager: EthereumManager) -> None:
    """Halving forever would spin, so below the floor the error surfaces to the caller."""
    attempts = 0

    def query(chunk_start: Timestamp, chunk_end: Timestamp, progress_start: Timestamp) -> None:
        nonlocal attempts
        attempts += 1
        raise RequestTooLargeError('Query Timeout occurred')

    with pytest.raises(RequestTooLargeError):
        ethereum_manager.transactions._query_range_in_splittable_chunks(
            query=query,
            start_ts=Timestamp(0),
            end_ts=Timestamp(MIN_SPLITTABLE_QUERY_RANGE),
        )

    assert attempts == 1, 'a range already at the floor must not be split'


@pytest.mark.parametrize('prefix', EVM_TX_RANGE_TYPES)
def test_split_range_keeps_progress_of_later_chunks(
        ethereum_manager: EthereumManager,
        prefix: EvmTxRangeType,
) -> None:
    """Chunks after the first one of a split range must save their progress too.

    Each chunk only records progress up to its last returned item, so a later chunk saving
    from its own start left a gap that the saved query range rejected. Its progress was
    then lost if the query stopped before the whole range completed.
    """
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer

    def serve(from_value: int, to_value: int) -> Timestamp:
        """Split the outer range and its newer half, then fail the newest chunk"""
        if (from_value, to_value) in {(1_000_000, 101_000_000), (51_000_001, 101_000_000)}:
            raise RequestTooLargeError('Query Timeout occurred')
        if from_value == 76_000_001:
            raise RemoteError('rate limited', cause=FailureCause.NETWORK)
        return Timestamp(from_value + 1000)

    def get_token_transaction_data(
            account: ChecksumEvmAddress,
            from_block: int,
            to_block: int,
            action: str,
    ) -> Iterator[list[tuple[EVMTxHash, Timestamp, int]]]:
        yield [(make_evm_tx_hash(), serve(from_block, to_block), from_block)]

    with (
        patch.object(inquirer, '_resolve_timestamp_range', side_effect=lambda from_ts, to_ts, query_end: (from_ts, to_ts, frozenset())),  # noqa: E501
        patch.object(inquirer, 'get_transactions', side_effect=lambda account, action, period_or_hash: iter([[SimpleNamespace(timestamp=serve(period_or_hash.from_value, period_or_hash.to_value))]])),  # noqa: E501
        patch.object(transactions.dbevmtx, 'add_transactions', return_value=[]),
        patch.object(inquirer, 'get_transactions_with_source', side_effect=lambda account, period_or_hash, action: (iter([[serve(period_or_hash.from_value, period_or_hash.to_value)]]), EvmIndexer.ETHERSCAN)),  # noqa: E501
        patch.object(transactions, '_process_internal_transactions_batch', side_effect=lambda new_internal_txs, **kwargs: [(SimpleNamespace(parent_tx_hash=make_evm_tx_hash()), new_internal_txs[0])]),  # noqa: E501
        patch.object(transactions.dbevmtx, 'add_evm_internal_transactions'),
        patch.object(inquirer, 'get_token_transaction_data', side_effect=get_token_transaction_data),  # noqa: E501
        patch.object(transactions, '_batch_ensure_evm_txns_in_db', return_value=({}, [])),
    ):
        getattr(transactions, {
            'txs': '_get_transactions_for_range',
            'internaltxs': '_get_internal_transactions_for_ranges',
            'tokentxs': '_get_token_transfers_for_ranges',
            'nfttxs': '_get_token_transfers_for_ranges',
            'erc1155txs': '_get_token_transfers_for_ranges',
        }[prefix])(
            address=(address := make_evm_address()),
            start_ts=Timestamp(1_000_000),
            end_ts=Timestamp(101_000_000),
            **({'action': action} if (action := {'nfttxs': 'tokennfttx', 'erc1155txs': 'token1155tx'}.get(prefix)) else {}),  # noqa: E501
        )

    with (database := transactions.database).conn.read_ctx() as cursor:
        assert database.get_used_query_range(
            cursor=cursor,
            name=f'{inquirer.blockchain.to_range_prefix(prefix)}_{address}',
        ) == (1_000_000, 51_001_001)


def test_inverted_block_range_is_rejected(ethereum_inquirer: EthereumInquirer) -> None:
    """An inverted window must raise instead of being handed to the indexers.

    Indexers answer a range whose start is past its end with an empty result and no error,
    which is indistinguishable from the address having no history in that period, so the
    range would be recorded as queried and the activity in it lost.
    """
    with patch.object(
        target=ethereum_inquirer,
        attribute='_try_indexers_reporting_failures',
        # a lagging indexer resolving the end of the window behind its start
        return_value=((500, 100), EvmIndexer.ETHERSCAN, frozenset()),
    ), pytest.raises(RemoteError, match='inverted'):
        ethereum_inquirer.timestamp_range_to_block_range(
            from_ts=Timestamp(1000),
            to_ts=Timestamp(2000),
        )


def test_block_range_ends_come_from_one_indexer(ethereum_inquirer: EthereumInquirer) -> None:
    """Both ends must be resolved by the same indexer in a single fallback attempt."""
    resolved_by: list[str] = []

    def mock_blocknumber_by_time(chain_id, ts, closest='before'):
        resolved_by.append(ethereum_inquirer.etherscan.name)
        return ts // 10

    with patch.object(
        target=ethereum_inquirer.etherscan,
        attribute='get_blocknumber_by_time',
        side_effect=mock_blocknumber_by_time,
    ):
        assert ethereum_inquirer.timestamp_range_to_block_range(
            from_ts=Timestamp(1000),
            to_ts=Timestamp(2000),
        ) == (100, 200)

    assert resolved_by == [ethereum_inquirer.etherscan.name] * 2


def test_stale_indexer_is_not_asked_for_the_range_it_failed(
        ethereum_manager: EthereumManager,
) -> None:
    """An indexer that cannot resolve a range must not be asked for its transactions.

    This is the shape of the production incident: etherscan could not answer
    getblocknobytime for a gnosis range because its index was behind, blockscout resolved it
    instead, and etherscan was then asked for that same range's transactions anyway. It
    answered "no transactions found" rather than erroring, which reads as the address having
    been idle, so the range was recorded as queried and a day of history was lost.
    """
    inquirer = ethereum_manager.node_inquirer
    inquirer.timestamp_to_block_cache[inquirer.chain_id].remove(key=Timestamp(2000))
    period = TimestampOrBlockRange(
        range_type='timestamps',
        from_value=Timestamp(1000),
        to_value=Timestamp(2000),
    )

    with ExitStack() as stack:
        stack.enter_context(patch.object(
            target=inquirer.etherscan,
            attribute='get_blocknumber_by_time',
            side_effect=RemoteError('Could not read blocknumber', cause=FailureCause.NETWORK),
        ))
        stack.enter_context(patch.object(
            target=inquirer.blockscout,
            attribute='get_blocknumber_by_time',
            side_effect=lambda chain_id, ts, closest='before': ts // 10,
        ))
        etherscan_txs = stack.enter_context(patch.object(
            target=inquirer.etherscan,
            attribute='get_transactions',
            return_value=iter([[]]),
        ))
        blockscout_txs = stack.enter_context(patch.object(
            target=inquirer.blockscout,
            attribute='get_transactions',
            return_value=iter([[]]),
        ))

        with inquirer.block_range_skipping_stale_indexers(period) as period_as_blocks:
            assert period_as_blocks.from_value == 100
            assert period_as_blocks.to_value == 200
            list(inquirer.get_transactions(
                account=make_evm_address(),
                action='txlist',
                period_or_hash=period_as_blocks,
            ))

    assert etherscan_txs.call_count == 0, 'the stale indexer must not serve this range'
    assert blockscout_txs.call_count == 1

    # outside the scope the demotion is lifted, since being behind is a property of the
    # range that was asked for rather than of the indexer itself
    assert len(DEGRADED_INDEXERS.get()) == 0


def test_query_range_is_clamped_to_what_was_covered(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Recording a range must stop where the indexers actually stopped.

    The upper bound of a range resolves to a block with closest='before', so an indexer
    whose view of the chain lags resolves it to a block hours or days behind. Everything
    after that block was never looked at, and recording the range up to the requested end
    would skip it for good, since the range never comes up for querying again.
    """
    now = ts_now()
    with patch.object(
        target=ethereum_manager.node_inquirer,
        attribute='get_blocknumber_by_time',
        return_value=500,
    ), patch.object(
        target=ethereum_manager.node_inquirer,
        attribute='get_block_timestamp',
        return_value=Timestamp(now - HOUR_IN_SECONDS),  # the indexer is an hour behind
    ):
        ethereum_manager.transactions._mark_range_as_queried(
            location_string=(location_string := 'txs_clamped'),
            start_ts=Timestamp(now - DAY_IN_SECONDS),
            end_ts=Timestamp(now),
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor=cursor, name=location_string) == (
            now - DAY_IN_SECONDS,
            now - HOUR_IN_SECONDS,
        )


def test_historical_query_range_needs_no_coverage_check(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """An index only lags at the head, so an old range is recorded without a block lookup."""
    end_ts = Timestamp(ts_now() - 30 * DAY_IN_SECONDS)
    with patch.object(
        target=ethereum_manager.node_inquirer,
        attribute='get_blocknumber_by_time',
    ) as block_number_mock:
        ethereum_manager.transactions._mark_range_as_queried(
            location_string=(location_string := 'txs_historical'),
            start_ts=(start_ts := Timestamp(end_ts - DAY_IN_SECONDS)),
            end_ts=end_ts,
        )

    assert block_number_mock.call_count == 0, 'an old range must not cost a block lookup'
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(
            cursor=cursor,
            name=location_string,
        ) == (start_ts, end_ts)


def test_query_range_unrecorded_when_coverage_is_unknown(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """If we cannot tell how far the indexers reached, the range must be retried later."""
    with patch.object(
        target=ethereum_manager.node_inquirer,
        attribute='get_blocknumber_by_time',
        side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
    ):
        ethereum_manager.transactions._mark_range_as_queried(
            location_string=(location_string := 'txs_unknown'),
            start_ts=Timestamp((now := ts_now()) - DAY_IN_SECONDS),
            end_ts=Timestamp(now),
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor=cursor, name=location_string) is None


def test_nothing_queried_when_query_end_is_unknown(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """If we cannot tell how far the indexers reach, nothing is queried nor recorded."""
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer
    with ExitStack() as stack:
        blocknumber_lookups = [stack.enter_context(patch.object(
            target=indexer,
            attribute='get_blocknumber_by_time',
            side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
        )) for _, indexer in inquirer._get_indexers_in_order()]
        get_transactions = stack.enter_context(patch.object(inquirer, 'get_transactions'))
        get_token_hashes = stack.enter_context(patch.object(
            target=inquirer,
            attribute='get_token_transaction_data',
        ))
        transactions.single_address_query_transactions(
            address=(address := make_evm_address()),
            start_ts=Timestamp(0),
            end_ts=ts_now(),
        )

    # only the end is looked up. Each query kind would otherwise try its own range again.
    assert [x.call_count for x in blocknumber_lookups] == [1] * len(blocknumber_lookups)
    assert get_transactions.call_count == 0
    assert get_token_hashes.call_count == 0
    with database.conn.read_ctx() as cursor:
        assert all(database.get_used_query_range(
            cursor=cursor,
            name=f'{inquirer.blockchain.to_range_prefix(prefix)}_{address}',
        ) is None for prefix in EVM_TX_RANGE_TYPES)


def test_sync_resolves_its_end_once(
        database: DBHandler,
        ethereum_manager: EthereumManager,
) -> None:
    """Every address and query kind of a sync must stop at one block, resolved once.

    The end is kept CHAIN_TOP_LAG seconds behind now, since the newest blocks may not be
    indexed yet. An indexer that could not resolve it must not serve any range ending there.

    The chain head moves on while the sync runs, so every lookup of the end timestamp
    returns a later block, and nothing stays cached, as if the end had been evicted by
    the lookups of other ranges. Looking the end up again anywhere in the sync then shows
    as a different end block.
    """
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer
    resolved_ts: list[Timestamp] = []
    end_blocks: list[int] = []
    failing_indexer, *_ = indexers = inquirer._get_indexers_in_order()
    sync_end_ts = Timestamp((now := ts_now()) - CHAIN_TOP_LAG)
    head_blocks = count(end_block := sync_end_ts // 10)
    assert len(indexers) >= 2, 'need an indexer to fall back to'

    def blocknumber_by_time(chain_id: ChainID, ts: Timestamp, closest: str = 'before') -> int:
        resolved_ts.append(ts)
        return next(head_blocks) if ts == sync_end_ts else ts // 10

    def lagging_blocknumber_by_time(
            chain_id: ChainID,
            ts: Timestamp,
            closest: str = 'before',
    ) -> int:
        """Resolves the start of the range fine, only its index does not reach the end"""
        if ts == sync_end_ts:
            raise RemoteError('FAIL', cause=FailureCause.NETWORK)
        return ts // 10

    def get_transactions(
            account: ChecksumEvmAddress,
            action: str,
            period_or_hash: TimestampOrBlockRange,
    ) -> Iterator[list[Any]]:
        end_blocks.append(period_or_hash.to_value)
        assert DEGRADED_INDEXERS.get() == {failing_indexer[0]}
        yield []

    def get_token_transaction_data(
            account: ChecksumEvmAddress,
            from_block: int,
            to_block: int,
            action: str,
    ) -> Iterator[list[tuple[EVMTxHash, Timestamp, int]]]:
        end_blocks.append(to_block)
        assert DEGRADED_INDEXERS.get() == {failing_indexer[0]}
        yield []

    with ExitStack() as stack:
        for name, indexer in indexers:
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_blocknumber_by_time',
                side_effect=lagging_blocknumber_by_time if name == failing_indexer[0] else blocknumber_by_time,  # noqa: E501
            ))
        stack.enter_context(patch.dict(
            in_dict=inquirer.timestamp_to_block_cache,
            values={inquirer.chain_id: LRUCacheWithRemove(maxsize=0)},
        ))
        block_timestamp = stack.enter_context(patch.object(
            target=inquirer,
            attribute='get_block_timestamp',
            return_value=(end_ts := Timestamp(sync_end_ts - 2)),
        ))
        stack.enter_context(patch('rotkehlchen.chain.evm.transactions.ts_now', return_value=now))
        stack.enter_context(patch.object(inquirer, 'get_transactions', side_effect=get_transactions))  # noqa: E501
        stack.enter_context(patch.object(
            target=inquirer,
            attribute='get_transactions_with_source',
            side_effect=lambda account, period_or_hash, action: (get_transactions(account, action, period_or_hash), EvmIndexer.BLOCKSCOUT),  # noqa: E501
        ))
        stack.enter_context(patch.object(
            target=inquirer,
            attribute='get_token_transaction_data',
            side_effect=get_token_transaction_data,
        ))
        transactions.query_chain(
            from_timestamp=(start_ts := Timestamp(now - DAY_IN_SECONDS)),
            to_timestamp=now,
            addresses=(addresses := [make_evm_address(), make_evm_address()]),
        )

    assert resolved_ts.count(sync_end_ts) == 1, 'the end of the sync must be resolved once'
    assert end_blocks == [end_block] * 10, 'two addresses x five query kinds'
    # recording the ranges clamps them to how far the indexers reach, read off the same block
    assert [x.kwargs['block_number'] for x in block_timestamp.call_args_list] == [end_block] * 10
    with database.conn.read_ctx() as cursor:
        for address in addresses:
            for prefix in EVM_TX_RANGE_TYPES:
                assert database.get_used_query_range(
                    cursor=cursor,
                    name=f'{inquirer.blockchain.to_range_prefix(prefix)}_{address}',
                ) == (start_ts, end_ts)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('plain_error', [False, True])
def test_multichain_sync_requires_every_chain_to_recover(reverse: bool, plain_error: bool) -> None:
    rotki = MagicMock()
    managers = {}
    accounts = []
    for chain, cause in (
            (SupportedBlockchain.ETHEREUM, FailureCause.NETWORK),
            (SupportedBlockchain.OPTIMISM, FailureCause.AUTH),
    ):
        managers[chain] = MagicMock()
        managers[chain].query_transactions.side_effect = (
            RemoteError('private URL', cause=cause)
            if plain_error and chain == SupportedBlockchain.ETHEREUM else
            IncompleteTransactionsQuery(f'Incomplete {chain} history.', cause=cause)
        )
        accounts.append(OptionalBlockchainAccount(chain, make_evm_address()))

    rotki.chains_aggregator.get_chain_manager.side_effect = lambda blockchain: managers[blockchain]
    result = TransactionsService(rotki).refresh_transactions(
        from_timestamp=Timestamp(0),
        to_timestamp=Timestamp(100),
        accounts=accounts[::-1] if reverse else accounts,
    )
    assert isinstance(result, FailResult)
    assert result.status == (502 if plain_error and not reverse else 503)
    assert result.cause == FailureCause.AUTH
    assert 'private URL' not in result.message
    for chain in managers:
        assert str(chain) in result.message


@pytest.mark.parametrize(('internal_cause', 'extra', 'expected'), [
    (FailureCause.RATE_LIMITED, None, FailureCause.RATE_LIMITED),
    (FailureCause.AUTH, None, FailureCause.AUTH),
    (FailureCause.AUTH, RemoteError('private URL', cause=FailureCause.NETWORK), FailureCause.AUTH),
])
def test_incomplete_sync_preserves_required_causes(
        ethereum_manager: EthereumManager,
        internal_cause: FailureCause,
        extra: RemoteError | None,
        expected: FailureCause,
) -> None:
    """Optional NFT failures must not change whether the failed account can recover."""
    transactions = ethereum_manager.transactions
    with (
        patch.object(transactions, '_resolve_query_end', return_value=QueryEnd(
            timestamp=(end_ts := Timestamp(100)), block=10, failed=frozenset(),
        )),
        patch.object(transactions, '_query_range_in_splittable_chunks', side_effect=[
            RemoteError('private URL', cause=cause)
            for cause in (
                FailureCause.NETWORK, internal_cause, FailureCause.NETWORK, FailureCause.BAD_DATA,
            )
        ]),
        patch.object(transactions, 'get_chain_specific_multiaddress_data', side_effect=extra),
        pytest.raises(IncompleteTransactionsQuery) as error,
    ):
        transactions.query_chain(Timestamp(0), end_ts, [make_evm_address()])

    assert error.value.cause == expected
    assert 'private URL' not in str(error.value)


def test_sync_settles_every_address_when_query_end_is_unknown(
        ethereum_manager: EthereumManager,
) -> None:
    """A sync whose end block cannot be resolved must settle each of its addresses as failed.

    The frontend seeds every address of a sync as pending and only moves it on when the
    address reports the end of its query or the sync task fails. query_chain used to swallow
    the failed end lookup and return without querying any address, so neither happened and
    the addresses stayed pending forever. This is what the history page showed for base once
    every indexer refused the chain. Reporting them as finished instead would render
    addresses nothing was queried for as complete.

    The messages of an address are sent under its query lock, so they cannot interleave with
    those of another query of that address that is already running. Once every address is
    settled the sync raises, so its task does not claim their history as loaded, and the
    error it raises does not carry the indexer's own, which can include API keys.
    """
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer
    notifier = MockRotkiNotifier()

    def status_messages() -> list[dict[str, Any] | list[Any]]:
        return [
            msg.data for msg in notifier.messages
            if msg.message_type == WSMessageType.TRANSACTION_STATUS
        ]

    with ExitStack() as stack:
        for _, indexer in inquirer._get_indexers_in_order():
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_blocknumber_by_time',
                side_effect=RemoteError(
                    'https://indexer.example/api?apikey=SECRET',
                    cause=FailureCause.RATE_LIMITED,
                ),
            ))
        get_transactions = stack.enter_context(patch.object(inquirer, 'get_transactions'))
        stack.enter_context(patch.object(transactions.msg_aggregator, 'rotki_notifier', notifier))
        addresses = [make_evm_address(), make_evm_address()]
        with transactions.address_tx_locks[addresses[0]]:  # as if a query of it is running
            task = spawn(
                transactions.query_chain,
                from_timestamp=(start_ts := Timestamp(0)),
                to_timestamp=(end_ts := ts_now()),
                addresses=addresses,
            )
            time.sleep(0.5)
            assert status_messages() == []

        wait([task], timeout=10)

    assert isinstance(error := exception_of(task), IncompleteTransactionsQuery)
    assert cause_of(error, FailureCause.INTERNAL) == FailureCause.RATE_LIMITED
    assert all(address in str(error) for address in addresses)
    assert 'SECRET' not in str(error)
    assert get_transactions.call_count == 0
    assert status_messages() == [{
        'address': address,
        'chain': inquirer.blockchain.value,
        'subtype': 'evm',
        'period': [start_ts, end_ts],
        'status': str(status),
    } for address in addresses for status in (
        TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED,
        TransactionStatusStep.QUERYING_TRANSACTIONS_FAILED,
    )]


def test_sync_raises_after_querying_every_address_when_one_fails(
        ethereum_manager: EthereumManager,
) -> None:
    """A sync where the query of one address fails must still query and settle the others.

    The failure is raised only once every address is queried and reported, and the chain
    data of the addresses is still queried, so it fails the sync task without cutting the
    sync short. Only the address that failed is named in the error.
    """
    transactions = ethereum_manager.transactions
    notifier = MockRotkiNotifier()
    failing_address, *addresses = [make_evm_address() for _ in range(3)]
    with ExitStack() as stack:
        stack.enter_context(patch.object(
            target=transactions,
            attribute='_resolve_query_end',
            return_value=QueryEnd(timestamp=(end_ts := ts_now()), block=100, failed=frozenset()),
        ))
        stack.enter_context(patch.object(
            target=transactions,
            attribute='_get_transactions_for_range',
            side_effect=lambda address, **kwargs: RangeQueryOutcome.FAILED if address == failing_address else RangeQueryOutcome.QUERIED,  # noqa: E501
        ))
        for attribute in ('_get_internal_transactions_for_ranges', '_get_token_transfers_for_ranges'):  # noqa: E501
            stack.enter_context(patch.object(transactions, attribute, return_value=RangeQueryOutcome.QUERIED))  # noqa: E501
        multiaddress_data = stack.enter_context(patch.object(
            target=transactions,
            attribute='get_chain_specific_multiaddress_data',
        ))
        stack.enter_context(patch.object(transactions.msg_aggregator, 'rotki_notifier', notifier))
        with pytest.raises(IncompleteTransactionsQuery) as error:
            transactions.query_chain(
                from_timestamp=(start_ts := Timestamp(0)),
                to_timestamp=end_ts,
                addresses=(all_addresses := [addresses[0], failing_address, addresses[1]]),
            )

    assert failing_address in str(error.value)
    assert all(address not in str(error.value) for address in addresses)
    multiaddress_data.assert_called_once_with(
        all_addresses,
        query_end=QueryEnd(timestamp=end_ts, block=100, failed=frozenset()),
    )
    assert [
        msg.data for msg in notifier.messages
        if msg.message_type == WSMessageType.TRANSACTION_STATUS
    ] == [{
        'address': address,
        'chain': transactions.evm_inquirer.blockchain.value,
        'subtype': 'evm',
        'period': [start_ts, end_ts],
        'status': str(status),
    } for address in all_addresses for status in (
        TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED,
        TransactionStatusStep.QUERYING_TRANSACTIONS_FAILED
        if address == failing_address else
        TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED,
    )]


def test_address_fails_when_every_indexer_fails_its_query(
        ethereum_manager: EthereumManager,
) -> None:
    """An address whose transactions no indexer could serve must be reported as failed.

    The query does not raise, since the ranges left unqueried are retried by the next sync,
    but the frontend has to show the address as failed rather than complete. It is only
    reported once every indexer was tried for the query.
    """
    inquirer = (transactions := ethereum_manager.transactions).evm_inquirer
    notifier = MockRotkiNotifier()
    with ExitStack() as stack:
        indexers_get_transactions = []
        for _, indexer in inquirer._get_indexers_in_order():
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_blocknumber_by_time',
                return_value=100,
            ))
            indexers_get_transactions.append(stack.enter_context(patch.object(
                target=indexer,
                attribute='get_transactions',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
            )))
            stack.enter_context(patch.object(
                target=indexer,
                attribute='get_token_transaction_data',
                side_effect=RemoteError('FAIL', cause=FailureCause.NETWORK),
            ))
        stack.enter_context(patch.object(transactions.msg_aggregator, 'rotki_notifier', notifier))
        transactions.single_address_query_transactions(
            address=make_evm_address(),
            start_ts=Timestamp(0),
            end_ts=(end_ts := Timestamp(1700000000)),
            query_end=QueryEnd(timestamp=end_ts, block=100, failed=frozenset()),
        )

    assert len(indexers_get_transactions) > 1
    assert all(mock.call_count != 0 for mock in indexers_get_transactions)
    assert [
        msg.data['status'] for msg in notifier.messages  # type: ignore[call-overload]
        if msg.message_type == WSMessageType.TRANSACTION_STATUS
    ] == [
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED),
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_FAILED),
    ]
