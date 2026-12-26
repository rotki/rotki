from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from rotkehlchen.api.result import FailResult, OkResult
from rotkehlchen.api.services.transactions import TransactionsService
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import GENESIS_HASH
from rotkehlchen.chain.evm.structures import EvmTxReceipt
from rotkehlchen.chain.solana.decoding.constants import SYSTEM_PROGRAM
from rotkehlchen.chain.solana.types import SolanaInstruction, SolanaTransaction
from rotkehlchen.constants.assets import A_ETH, A_SOL
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, TX_DECODED, HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmEventFilterQuery, SolanaEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE, LOCATION_ETHEREUM
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
    make_solana_address,
    make_solana_signature,
)
from rotkehlchen.types import ChainID, EvmTransaction, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.solana.manager import SolanaManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress, SolanaAddress


@pytest.mark.parametrize(('ignore_cache', 'delete_customized', 'edited_index', 'state'), [
    (True, False, 0, HistoryMappingState.CUSTOMIZED),
    (True, False, 8, HistoryMappingState.CUSTOMIZED),
    (True, False, 8, HistoryMappingState.MATCHED),
    (True, False, None, None),
    (True, True, 8, HistoryMappingState.CUSTOMIZED),
    (True, True, 8, HistoryMappingState.MATCHED),
    (False, False, 8, HistoryMappingState.CUSTOMIZED),
    (False, False, 0, HistoryMappingState.MATCHED),
])
@pytest.mark.parametrize('buffered', [False, True])
def test_redecode_saved_transfer(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        ignore_cache: bool,
        delete_customized: bool,
        edited_index: int | None,
        state: HistoryMappingState | None,
        buffered: bool,
) -> None:
    """An earlier decode stored the payment at 8. A new decode would put it at 1."""
    decoder = ethereum_transaction_decoder
    transaction = EvmTransaction(
        tx_hash=(tx_hash := make_evm_tx_hash()),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1_750_000_000),
        block_number=22_000_000,
        from_address=(user := ethereum_accounts[0]),
        to_address=make_evm_address(),
        value=2 * 10**18,
        gas=21_000,
        gas_price=10**9,
        gas_used=21_000,
        input_data=b'',
        nonce=0,
    )
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=user)
        tx_id = transaction.get_or_query_db_id(cursor)
        if ignore_cache:  # Pending transactions can have a new ID with no decoded marker.
            cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)', (tx_id, TX_DECODED),
            )
        # A transaction with the same hash on another chain has its own saved state.
        history.add_history_event(
            write_cursor=cursor,
            event=EvmEvent(
                tx_ref=tx_hash,
                sequence_index=2,
                timestamp=TimestampMS(transaction.timestamp * 1000),
                location=LOCATION_BASE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=FVal(5),
                asset=A_ETH,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )
        for index in (0, 8):
            history.add_history_event(
                write_cursor=cursor,
                event=EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=index,
                    timestamp=TimestampMS(transaction.timestamp * 1000),
                    location=LOCATION_ETHEREUM,
                    location_label=user,
                    event_type=HistoryEventType.SPEND,
                    event_subtype=HistoryEventSubType.FEE if index == 0 else HistoryEventSubType.NONE,  # noqa: E501
                    amount=FVal(21) / 10**6 if index == 0 else FVal(2),
                    asset=A_ETH,
                    counterparty=CPT_GAS if index == 0 else None,
                    address=None if index == 0 else transaction.to_address,
                    notes=f'Saved item {index}',
                ),
                mapping_values=(
                    {HISTORY_MAPPING_KEY_STATE: state}
                    if index == edited_index and state is not None
                    else None
                ),
            )

    with database.conn.read_ctx() as cursor:
        decoder.reload_data(cursor)
        before = history.get_history_events_internal(
            cursor=cursor,
            filter_query=(query := EvmEventFilterQuery.make(
                tx_hashes=[tx_hash],
                location=LOCATION_ETHEREUM,
            )),
        )

    write_buffer: list[tuple[list[EvmEvent], str, int]] = []
    events, _, _ = decoder._get_or_decode_transaction_events(
        transaction=transaction,
        tx_receipt=EvmTxReceipt(
            tx_hash=tx_hash,
            chain_id=ChainID.ETHEREUM,
            contract_address=None,
            status=True,
            tx_type=2,
        ),
        ignore_cache=ignore_cache,
        delete_customized=delete_customized,
        write_buffer=write_buffer if buffered else None,
    )
    protected = state == HistoryMappingState.MATCHED or (state is not None and not delete_customized)  # noqa: E501
    if protected:
        assert write_buffer == []
    decoder._flush_buffered_tx_event_writes(write_buffer)
    with database.conn.read_ctx() as cursor:
        after = history.get_history_events_internal(cursor=cursor, filter_query=query)
        assert cursor.execute(
            'SELECT count(*) FROM history_events WHERE location=?',
            (LOCATION_BASE,),
        ).fetchone() == (1,)
        assert cursor.execute(
            'SELECT value FROM evm_tx_mappings WHERE tx_id=?',
            (tx_id,),
        ).fetchall() == [(TX_DECODED,)]

    if protected:
        assert after == before == events
    else:
        assert [(event.sequence_index, event.amount) for event in after] == [
            (0, FVal(21) / 10**6), (1, FVal(2)),
        ]


@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
@pytest.mark.parametrize(('ignore_cache', 'delete_customized'), [
    (True, False), (True, True), (False, False),
])
def test_redecode_saved_solana_fee(
        database: DBHandler,
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
        ignore_cache: bool,
        delete_customized: bool,
) -> None:
    """Refetching a failed transaction can replace its database ID and decoded marker."""
    decoder = solana_manager.transactions_decoder
    transaction = SolanaTransaction(
        signature=(signature := make_solana_signature()),
        slot=320_000_000,
        fee=5000,
        success=False,
        block_time=Timestamp(1_750_000_000),
        account_keys=[
            user := solana_accounts[0], recipient := make_solana_address(), SYSTEM_PROGRAM,
        ],
        instructions=[SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=SYSTEM_PROGRAM,
            data=(2).to_bytes(4, 'little') + (10**9).to_bytes(8, 'little'),
            accounts=[user, recipient],
        )],
    )
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBSolanaTx(database).add_transactions(
            write_cursor=cursor,
            solana_transactions=[transaction],
            relevant_address=user,
        )
        history.add_history_event(
            write_cursor=cursor,
            event=SolanaEvent(
                tx_ref=signature,
                sequence_index=7,
                timestamp=TimestampMS(transaction.block_time * 1000),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_SOL,
                amount=FVal(5) / 10**6,
                location_label=user,
                counterparty=CPT_GAS,
                notes='Saved fee',
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    with database.conn.read_ctx() as cursor:
        decoder.reload_data(cursor)
    events, _, _ = decoder._decode_transaction_from_context(
        context=transaction,
        ignore_cache=ignore_cache,
        delete_customized=delete_customized,
    )
    with database.conn.read_ctx() as cursor:
        saved = history.get_history_events_internal(
            cursor=cursor,
            filter_query=SolanaEventFilterQuery.make(signatures=[signature]),
        )
        assert cursor.execute(
            'SELECT value FROM solana_tx_mappings WHERE tx_id=?',
            (transaction.get_or_query_db_id(cursor),),
        ).fetchall() == [(TX_DECODED,)]

    assert len(saved) == len(events) == 1
    assert saved[0].sequence_index == events[0].sequence_index == (0 if delete_customized else 7)
    assert (saved[0].notes == 'Saved fee') is not delete_customized


def test_pending_genesis_allocation(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Different addresses share the genesis hash. A new allocation still needs decoding."""
    tx = make_ethereum_transaction(tx_hash=GENESIS_HASH)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [tx], relevant_address=tx.from_address)
        DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=EvmEvent(
                tx_ref=GENESIS_HASH,
                sequence_index=1,
                timestamp=TimestampMS(tx.timestamp * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                amount=FVal(2),
                asset=A_ETH,
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    assert ethereum_transaction_decoder._maybe_load_or_purge_events_from_db(
        transaction=tx,
        tx_ref=GENESIS_HASH,
        location=LOCATION_ETHEREUM,
        ignore_cache=False,
        delete_customized=False,
    ) is None


@pytest.mark.parametrize(('state', 'delete_custom'), [
    (HistoryMappingState.CUSTOMIZED, False),
    (HistoryMappingState.CUSTOMIZED, True),
    (HistoryMappingState.MATCHED, False),
    (HistoryMappingState.MATCHED, True),
])
def test_preflight_solana_redecode(
        database: DBHandler,
        state: HistoryMappingState,
        delete_custom: bool,
) -> None:
    """A protected signature later in the request must stop the whole batch before refetch."""
    rotki = MagicMock()
    rotki.data.db = database
    decode = rotki.chains_aggregator.solana.transactions_decoder.decode_and_get_transaction_hashes
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=SolanaEvent(
                tx_ref=(signature := make_solana_signature()),
                sequence_index=7,
                timestamp=TimestampMS(1_750_000_000_000),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SOL,
                amount=FVal(2),
                location_label=make_solana_address(),
            ),
            mapping_values={HISTORY_MAPPING_KEY_STATE: state},
        )

    result = TransactionsService(rotki).decode_given_transactions(
        chain=SupportedBlockchain.SOLANA,
        tx_refs=[make_solana_signature(), signature],
        delete_custom=delete_custom,
    )
    if state == HistoryMappingState.CUSTOMIZED and delete_custom:
        assert result == OkResult(True)
        assert decode.call_count == 2
    else:
        assert isinstance(result, FailResult)
        assert result.status == HTTPStatus.CONFLICT
        assert result.cause == FailureCause.INVALID_INPUT
        assert str(signature) in result.message and 'matched' in result.message
        decode.assert_not_called()
