from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.solana.decoding.constants import (
    NATIVE_TRANSFER_DISCRIMINATOR,
    SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_PROGRAM,
    SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR,
    SPL_TOKEN_TRANSFER_DISCRIMINATOR,
    SYSTEM_PROGRAM,
    TOKEN_2022_PROGRAM,
)
from rotkehlchen.chain.solana.decoding.decoder import SolanaTransactionDecoder
from rotkehlchen.chain.solana.decoding.tools import SolanaDecoderTools
from rotkehlchen.chain.solana.transactions import SolanaTransactions
from rotkehlchen.chain.solana.types import SolanaInstruction, SolanaTransaction
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_WSOL
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.serialization.deserialize import (
    deserialize_solana_pubkey,
    deserialize_tx_signature,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.constants import A_SOL
from rotkehlchen.tests.utils.solana import get_decoded_events_of_solana_tx
from rotkehlchen.types import EventMetricKey, SolanaAddress, Timestamp, TimestampMS
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['54r6W445JsjDf5UGzmVtcczsPpgg3B3J16USuNcu1EY']])
def test_spl_token_transfer(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    events = get_decoded_events_of_solana_tx(
        solana_inquirer=solana_inquirer,
        signature=(signature := deserialize_tx_signature('28f8jFzCX3D1dJ5sZSABgVmrziAQu3hPeERjRoKMJwvQGrahxDfSRARpgX4rBeGcYvGSMu77QPoEqYdyYTzx9TY7')),  # noqa: E501
    )
    assert events == [SolanaEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1735930769000)),
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_SOL,
        amount=FVal('0.000015'),
        location_label=(user := solana_accounts[0]),
        counterparty=CPT_GAS,
    ), SolanaEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=Asset('solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'),
        amount=FVal(spend_amount := '29.69787'),
        location_label=user,
        notes=f'Send {spend_amount} USDC to GabwTHe1P9wLKCqqBNBnAPgD71K8j8Dp4Uk4L6EyFUnK',
        address=SolanaAddress('GabwTHe1P9wLKCqqBNBnAPgD71K8j8Dp4Uk4L6EyFUnK'),
    )]
    with solana_inquirer.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT * FROM key_value_cache WHERE name LIKE "solana%"').fetchall() == [  # noqa: E501
            ('solana_token_account_BKHLvZxmSGUJRMX9WPPLFTQvRTktctpL6At2yWnxbLtV', 'GabwTHe1P9wLKCqqBNBnAPgD71K8j8Dp4Uk4L6EyFUnK,EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'),  # noqa: E501
            ('solana_token_account_EHF3dReNcLKmop3j2EhZuABtq7hnEzyS6VFBqsTsz5Mt', '54r6W445JsjDf5UGzmVtcczsPpgg3B3J16USuNcu1EY,EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'),  # noqa: E501
        ]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['5Sp1e78jLb9b4B8FMFEGobzQCc9kW23tydFNaeGsNJSt']])
def test_token2022_transfer(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    events = get_decoded_events_of_solana_tx(
        solana_inquirer=solana_inquirer,
        signature=(signature := deserialize_tx_signature('3oR9ryME5VTS2qWZ25AhAwKWYLsYMLigCcFKRh6DiyFGtC7m7e17mBihB84XzL1EptM6mCjjyRp6uovHfHgcZrMA')),  # noqa: E501
    )
    assert events == [SolanaEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=TimestampMS(1759754588000),
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=Asset('solana/token:7atgF8KQo4wJrD5ATGX7t1V2zVvykPJbFfNeVf1icFv1'),
        amount=FVal(receive_amount := '3840000'),
        location_label=solana_accounts[0],
        notes=f'Receive {receive_amount} CWIF from 6HbSn7QQraiNXW5p4M7Sp48qdcxvCSsqwuJvrNNTMayF',
        address=SolanaAddress('6HbSn7QQraiNXW5p4M7Sp48qdcxvCSsqwuJvrNNTMayF'),
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['9rJ4QzDLYm5VARnuWcMFMzB4Nr1hKprGQWb8LTfsU6Q2']])
def test_nft_transfer(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    events = get_decoded_events_of_solana_tx(
        solana_inquirer=solana_inquirer,
        signature=(signature := deserialize_tx_signature('5ChR6nE7SssBX6FrMJCXMb3Z93uQFWtET15RLhxCg1GCWbgaQMAXPH4C6SqrannjvsCeeR7Kq9qNPas3Ehsh76Pm')),  # noqa: E501
    )
    assert events == [SolanaEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1759756642000)),
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_SOL,
        amount=FVal('0.000080001'),
        location_label=(user := solana_accounts[0]),
        counterparty=CPT_GAS,
    ), SolanaEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=Asset('solana/nft:HFQ4rcivJ4PnY5EWDFJigoDACNEEUfFP2eexTKCJ4VzF'),
        amount=(spend_amount := ONE),
        location_label=user,
        notes=f'Send {spend_amount} ReGuLaTeD to 54r6W445JsjDf5UGzmVtcczsPpgg3B3J16USuNcu1EY',
        address=SolanaAddress('54r6W445JsjDf5UGzmVtcczsPpgg3B3J16USuNcu1EY'),
    )]


def test_maybe_get_token_account_initialization(
        solana_inquirer: SolanaInquirer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify decoding of InitializeAccount, InitializeAccount2, and InitializeAccount3."""
    decoder = SolanaTransactionDecoder(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
        transactions=SolanaTransactions(
            node_inquirer=solana_inquirer,
            database=solana_inquirer.database,
            helius=solana_inquirer.helius,
        ),
        base_tools=SolanaDecoderTools(
            database=solana_inquirer.database,
            node_inquirer=solana_inquirer,
        ),
    )
    token_account = SolanaAddress('79nk75aGZAWWKSYGvhyMvHxoa3yrb6hoVQ7VpZRGTK1E')
    mint = SolanaAddress('So11111111111111111111111111111111111111112')
    owner = SolanaAddress('5aS8CKfB5XUhFH2e59ukh63Ykt6hv4TTDS5dvAuUgPjs')
    owner_bytes = bytes(deserialize_solana_pubkey(owner))
    tx = SolanaTransaction(
        fee=5000,
        slot=1,
        success=True,
        signature=deserialize_tx_signature(
            '28f8jFzCX3D1dJ5sZSABgVmrziAQu3hPeERjRoKMJwvQGrahxDfSRARpgX4rBeGcYvGSMu77QPoEqYdyYTzx9TY7',
        ),
        block_time=Timestamp(1735930769),
        account_keys=[owner],
        instructions=[],
    )

    for program_id in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        assert decoder._maybe_get_token_account_initialization(
            transaction=tx,
            instruction=SolanaInstruction(
                execution_index=0,
                parent_execution_index=None,
                program_id=program_id,
                data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
                accounts=[token_account, mint, owner],
            ),
        ) == (token_account, owner, mint)

        for disc in (
            SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
            SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
        ):
            assert decoder._maybe_get_token_account_initialization(
                transaction=tx,
                instruction=SolanaInstruction(
                    execution_index=0,
                    parent_execution_index=None,
                    program_id=program_id,
                    data=disc + owner_bytes,
                    accounts=[token_account, mint],
                ),
            ) == (token_account, owner, mint)

    # Non-token program and unknown discriminator return None without errors
    assert decoder._maybe_get_token_account_initialization(
        transaction=tx,
        instruction=SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=SYSTEM_PROGRAM,
            data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
            accounts=[token_account, mint, owner],
        ),
    ) is None
    assert decoder._maybe_get_token_account_initialization(
        transaction=tx,
        instruction=SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=SPL_TOKEN_PROGRAM,
            data=b'\xff',
            accounts=[token_account, mint, owner],
        ),
    ) is None

    # Insufficient accounts / truncated data log errors and return None
    caplog.clear()
    assert decoder._maybe_get_token_account_initialization(
        transaction=tx,
        instruction=SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=SPL_TOKEN_PROGRAM,
            data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
            accounts=[token_account, mint],
        ),
    ) is None
    assert decoder._maybe_get_token_account_initialization(
        transaction=tx,
        instruction=SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=TOKEN_2022_PROGRAM,
            data=SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR + owner_bytes[:10],
            accounts=[token_account, mint],
        ),
    ) is None
    assert len(caplog.records) == 2
    assert all(record.levelname == 'ERROR' for record in caplog.records)


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_wsol_wrap_swap_does_not_double_deduct_sol_and_wsol(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """An undecoded DEX swap that wraps SOL into a temporary WSOL ATA via SyncNative and
    CloseAccount must collapse the wrap+spend into a single native SOL spend without
    double-deducting SOL and WSOL or producing negative balances.
    """
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    pool_ata = SolanaAddress('9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin')
    pool_owner = SolanaAddress('ARu4n5mFdZogZAravu7CcizaojWnS6oqka37gdLT5SZn')
    wsol_mint = SolanaAddress('So11111111111111111111111111111111111111112')
    signature = deserialize_tx_signature(
        '584RVbKjgNZ5dKvWBk59MdLjvK5oR2k5fBx9QaEz8yZdEBCqnHE6nnnnXYM5ryWPzTguBRKNvfHi7SJqPCZ8pH6T',
    )
    tx = SolanaTransaction(
        signature=signature,
        slot=300_000_000,
        fee=5_000,
        success=True,
        block_time=Timestamp(1735930800),
        account_keys=[user, wsol_ata, pool_ata, pool_owner, wsol_mint, SPL_TOKEN_PROGRAM, SYSTEM_PROGRAM],  # noqa: E501
        instructions=[
            SolanaInstruction(  # Initialize WSOL ATA
                execution_index=0,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
                accounts=[wsol_ata, wsol_mint, user],
            ),
            SolanaInstruction(  # Fund WSOL ATA with 5.851705569 SOL (swap + rent/extra)
                execution_index=1,
                parent_execution_index=None,
                program_id=SYSTEM_PROGRAM,
                data=NATIVE_TRANSFER_DISCRIMINATOR + (5_851_705_569).to_bytes(8, 'little'),
                accounts=[user, wsol_ata],
            ),
            SolanaInstruction(  # SyncNative on WSOL ATA
                execution_index=2,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR,
                accounts=[wsol_ata],
            ),
            SolanaInstruction(  # Spend 5.84985 WSOL from WSOL ATA to DEX pool
                execution_index=3,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (5_849_850_000).to_bytes(8, 'little'),
                accounts=[wsol_ata, pool_ata, user],
            ),
            SolanaInstruction(  # Close WSOL ATA back to user
                execution_index=4,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
                accounts=[wsol_ata, user, user],
            ),
        ],
    )
    with solana_inquirer.database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
            (
                DBCacheDynamic.SOLANA_TOKEN_ACCOUNT.get_db_key(address=pool_ata),
                f'{pool_owner},{wsol_mint}',
            ),
        )
        DBSolanaTx(solana_inquirer.database).add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[tx],
            relevant_address=user,
        )
        DBHistoryEvents(solana_inquirer.database).add_history_events(
            write_cursor=write_cursor,
            history=[SolanaEvent(
                tx_ref=deserialize_tx_signature(
                    '28f8jFzCX3D1dJ5sZSABgVmrziAQu3hPeERjRoKMJwvQGrahxDfSRARpgX4rBeGcYvGSMu77QPoEqYdyYTzx9TY7',
                ),
                sequence_index=0,
                timestamp=TimestampMS(1735930700000),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SOL,
                amount=FVal('10'),
                location_label=user,
            )],
        )

    decoder = SolanaTransactionDecoder(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
        transactions=SolanaTransactions(
            node_inquirer=solana_inquirer,
            database=solana_inquirer.database,
            helius=solana_inquirer.helius,
        ),
        base_tools=SolanaDecoderTools(
            database=solana_inquirer.database,
            node_inquirer=solana_inquirer,
        ),
    )
    events, _, _ = decoder._decode_transaction(transaction=tx)

    assert len(events) == 2
    assert events[0].event_subtype == HistoryEventSubType.FEE
    assert events[0].asset == A_SOL
    assert events[1].event_type == HistoryEventType.SPEND
    assert events[1].event_subtype == HistoryEventSubType.NONE
    assert events[1].asset == A_SOL
    assert events[1].amount == FVal('5.84985')
    assert events[1].address == pool_owner
    assert events[1].notes == f'Send 5.84985 SOL to {pool_owner}'

    process_historical_balances(solana_inquirer.database, MessagesAggregator())
    assert DataIssuesManager(solana_inquirer.database).list_issues() == []
    with solana_inquirer.database.conn.read_ctx() as cursor:
        sol_balances = cursor.execute(
            'SELECT metric_value FROM event_metrics '
            'WHERE metric_key = ? AND asset = ? AND location_label = ? '
            'ORDER BY timestamp, sequence_index',
            (EventMetricKey.BALANCE.serialize(), A_SOL.identifier, user),
        ).fetchall()
    # 10 - 0.000005 (fee) - 5.84985 (swap) = 4.150145 SOL
    assert sol_balances[-1] == ('4.150145',)


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_wsol_standalone_wrap_and_close_unwrap(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A standalone SyncNative wrap emits DEPOSIT_FOR_WRAPPED/RECEIVE_WRAPPED, and a WSOL
    receive followed by CloseAccount rewrites the receive to native SOL.
    """
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    pool_ata = SolanaAddress('9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin')
    pool_owner = SolanaAddress('ARu4n5mFdZogZAravu7CcizaojWnS6oqka37gdLT5SZn')
    wsol_mint = SolanaAddress('So11111111111111111111111111111111111111112')
    wrap_sig = deserialize_tx_signature(
        '3JjSVqPqP5RLwnZaNsZzGkrcrRJGuBRuL58PTaEc6h2JRif7rmduimBVfuBbQVoZc1KuTexVpySXKCM25GXeZbGJ',
    )
    unwrap_sig = deserialize_tx_signature(
        '5ChR6nE7SssBX6FrMJCXMb3Z93uQFWtET15RLhxCg1GCWbgaQMAXPH4C6SqrannjvsCeeR7Kq9qNPas3Ehsh76Pm',
    )
    wrap_tx = SolanaTransaction(
        signature=wrap_sig,
        slot=300_000_001,
        fee=0,
        success=True,
        block_time=Timestamp(1735930810),
        account_keys=[user, wsol_ata, wsol_mint, SPL_TOKEN_PROGRAM, SYSTEM_PROGRAM],
        instructions=[
            SolanaInstruction(
                execution_index=0,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
                accounts=[wsol_ata, wsol_mint, user],
            ),
            SolanaInstruction(
                execution_index=1,
                parent_execution_index=None,
                program_id=SYSTEM_PROGRAM,
                data=NATIVE_TRANSFER_DISCRIMINATOR + (2_000_000_000).to_bytes(8, 'little'),
                accounts=[user, wsol_ata],
            ),
            SolanaInstruction(
                execution_index=2,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR,
                accounts=[wsol_ata],
            ),
        ],
    )
    unwrap_tx = SolanaTransaction(
        signature=unwrap_sig,
        slot=300_000_002,
        fee=0,
        success=True,
        block_time=Timestamp(1735930820),
        account_keys=[user, wsol_ata, pool_ata, pool_owner, wsol_mint, SPL_TOKEN_PROGRAM, SYSTEM_PROGRAM],  # noqa: E501
        instructions=[
            SolanaInstruction(
                execution_index=0,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
                accounts=[wsol_ata, wsol_mint, user],
            ),
            SolanaInstruction(
                execution_index=1,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (1_500_000_000).to_bytes(8, 'little'),
                accounts=[pool_ata, wsol_ata, pool_owner],
            ),
            SolanaInstruction(
                execution_index=2,
                parent_execution_index=None,
                program_id=SPL_TOKEN_PROGRAM,
                data=SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
                accounts=[wsol_ata, user, user],
            ),
        ],
    )
    with solana_inquirer.database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
            (
                DBCacheDynamic.SOLANA_TOKEN_ACCOUNT.get_db_key(address=pool_ata),
                f'{pool_owner},{wsol_mint}',
            ),
        )
        DBSolanaTx(solana_inquirer.database).add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[wrap_tx, unwrap_tx],
            relevant_address=user,
        )

    decoder = SolanaTransactionDecoder(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
        transactions=SolanaTransactions(
            node_inquirer=solana_inquirer,
            database=solana_inquirer.database,
            helius=solana_inquirer.helius,
        ),
        base_tools=SolanaDecoderTools(
            database=solana_inquirer.database,
            node_inquirer=solana_inquirer,
        ),
    )

    wrap_events, _, _ = decoder._decode_transaction(transaction=wrap_tx)
    assert [
        (e.event_type, e.event_subtype, e.asset, e.amount)
        for e in wrap_events
    ] == [
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_SOL, FVal('2')),
        (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WSOL, FVal('2')),
    ]

    unwrap_events, _, _ = decoder._decode_transaction(transaction=unwrap_tx)
    assert [
        (e.event_type, e.event_subtype, e.asset, e.amount)
        for e in unwrap_events
    ] == [
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_SOL, FVal('1.5')),
    ]
