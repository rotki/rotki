from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.solana.decoding.constants import (
    NATIVE_TRANSFER_DISCRIMINATOR,
    SPL_TOKEN_ACCOUNT_RENT_RESERVE_LAMPORTS,
    SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT2_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR,
    SPL_TOKEN_INITIALIZE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_PROGRAM,
    SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR,
    SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATOR,
    SPL_TOKEN_TRANSFER_DISCRIMINATOR,
    SYSTEM_CREATE_ACCOUNT_DISCRIMINATOR,
    SYSTEM_PROGRAM,
    TOKEN_2022_PROGRAM,
)
from rotkehlchen.chain.solana.decoding.decoder import SolanaTransactionDecoder
from rotkehlchen.chain.solana.decoding.tools import SolanaDecoderTools
from rotkehlchen.chain.solana.modules.okx.constants import CPT_OKX
from rotkehlchen.chain.solana.transactions import SolanaTransactions
from rotkehlchen.chain.solana.types import SolanaInstruction, SolanaTransaction
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_WSOL
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import TX_DECODED
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.solana_swap import SolanaSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.serialization.deserialize import (
    deserialize_solana_pubkey,
    deserialize_tx_signature,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.constants import A_SOL
from rotkehlchen.tests.utils.solana import get_decoded_events_of_solana_tx
from rotkehlchen.types import SolanaAddress, Timestamp, TimestampMS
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


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['EtUx5PbosPwxZdVMkJWk4vSkXQQX1NXzK5YW4DFUjrQU']])
def test_wsol_wrap_swap_does_not_double_deduct_sol_and_wsol(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """An undecoded DEX swap wrapping SOL into a temporary WSOL ATA via SyncNative and
    CloseAccount emits DEPOSIT_FOR_WRAPPED (SOL) + RECEIVE_WRAPPED (WSOL) before the WSOL
    spend, so SOL is debited once and WSOL nets to 0.
    """
    events = get_decoded_events_of_solana_tx(
        solana_inquirer=solana_inquirer,
        signature=deserialize_tx_signature('4LtixtTzuAgi4WBFm6WTZbJ42mSUDDCXeDiC9h9GZWbXGkEWjAGfbx1CRuGGq6dz2Bw6GBFAkCCabXyMNsia5JiJ'),
    )
    user = solana_accounts[0]
    wsol_wrap_in = [
        e for e in events
        if e.location_label == user and e.asset == A_WSOL and
        e.event_type == HistoryEventType.RECEIVE and e.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED  # noqa: E501
    ]
    wsol_spend = [
        e for e in events
        if e.location_label == user and e.asset == A_WSOL and
        e.event_type == HistoryEventType.SPEND and e.event_subtype == HistoryEventSubType.NONE
    ]
    sol_wrap_out = [
        e for e in events
        if e.location_label == user and e.asset == A_SOL and
        e.event_type == HistoryEventType.DEPOSIT and e.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED  # noqa: E501
    ]
    wsol_unwrap_out = [
        e for e in events
        if e.location_label == user and e.asset == A_WSOL and
        e.event_type == HistoryEventType.SPEND and e.event_subtype == HistoryEventSubType.RETURN_WRAPPED  # noqa: E501
    ]
    sol_unwrap_in = [
        e for e in events
        if e.location_label == user and e.asset == A_SOL and
        e.event_type == HistoryEventType.WITHDRAWAL and e.event_subtype == HistoryEventSubType.REDEEM_WRAPPED  # noqa: E501
    ]
    assert len(sol_wrap_out) == 1
    assert len(wsol_wrap_in) == 1
    assert len(wsol_spend) == 1
    assert len(wsol_unwrap_out) == 1
    assert len(sol_unwrap_in) == 1
    assert sol_wrap_out[0].amount == wsol_wrap_in[0].amount == FVal('1.102472783')
    assert wsol_spend[0].amount == FVal('1.05358155')
    assert wsol_unwrap_out[0].amount == sol_unwrap_in[0].amount == (
        sol_wrap_out[0].amount - wsol_spend[0].amount
    )
    assert (
        sol_wrap_out[0].sequence_index <
        wsol_wrap_in[0].sequence_index <
        wsol_spend[0].sequence_index <
        wsol_unwrap_out[0].sequence_index <
        sol_unwrap_in[0].sequence_index
    )


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['9JR7fVDU1UVFqwGjiKpw16Kh3JgehVLfpbNiXV3G9tP6']])
def test_wsol_receive_and_close_unwrap(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """An undecoded DEX swap receiving WSOL into a temporary WSOL ATA and closing it back
    to the owner keeps the WSOL receive and appends RETURN_WRAPPED (WSOL) + REDEEM_WRAPPED (SOL).
    """
    events = get_decoded_events_of_solana_tx(
        solana_inquirer=solana_inquirer,
        signature=deserialize_tx_signature('4CHK9r3R9nGKeev8iGAKQFu8QZsPTjuz1Ust4szaJnjeVquSbChDYdLAYq14NMkPN6prKAzfsApL6mE6njDXgauX'),
    )
    user = solana_accounts[0]
    wsol_receive = [
        e for e in events
        if e.location_label == user and e.asset == A_WSOL and
        e.event_type == HistoryEventType.RECEIVE and e.event_subtype == HistoryEventSubType.NONE
    ]
    wsol_unwrap_out = [
        e for e in events
        if e.location_label == user and e.asset == A_WSOL and
        e.event_type == HistoryEventType.SPEND and e.event_subtype == HistoryEventSubType.RETURN_WRAPPED  # noqa: E501
    ]
    sol_unwrap_in = [
        e for e in events
        if e.location_label == user and e.asset == A_SOL and
        e.event_type == HistoryEventType.WITHDRAWAL and e.event_subtype == HistoryEventSubType.REDEEM_WRAPPED  # noqa: E501
    ]
    assert len(wsol_receive) == 1
    assert len(wsol_unwrap_out) == 1
    assert len(sol_unwrap_in) == 1
    assert wsol_receive[0].amount == wsol_unwrap_out[0].amount == sol_unwrap_in[0].amount
    assert wsol_receive[0].sequence_index < wsol_unwrap_out[0].sequence_index < sol_unwrap_in[0].sequence_index  # noqa: E501


@pytest.mark.parametrize('solana_accounts', [
    ['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu'],
    [
        '399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu',
        '33xTmS8ZSEkNH4oXZZapDwJUGd4YU8bHkELaRGLyekvk',
    ],
])
@pytest.mark.parametrize('checked', [False, True])
@pytest.mark.parametrize('close_order', [(0,), (1,), (0, 1), (1, 0)])
@pytest.mark.parametrize('extra_spend', [False, True])
def test_wsol_transfer_before_close(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
        close_order: tuple[int, ...],
        checked: bool,
        extra_spend: bool,
) -> None:
    """Unwrap each account's remainder in the order of its CloseAccount instruction."""
    sender, recipient = solana_accounts[0], solana_accounts[-1]
    source = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    target = SolanaAddress('9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin')
    mint = SolanaAddress('So11111111111111111111111111111111111111112')
    pool = SolanaAddress('3fe6jZ7rXiNcu5qicSg4kcrQLrtgQ23DDjZTBpHDKTar')
    pool_owner = SolanaAddress('7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU')
    accounts = [(source, sender, 1 if extra_spend else 2), (target, recipient, 5)]
    closes = [accounts[index] for index in close_order]
    amount = (3_000_000_000).to_bytes(8, 'little')
    instructions = [SolanaInstruction(
        0, None, SPL_TOKEN_PROGRAM,
        SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATOR + amount + b'\x09' if checked
        else SPL_TOKEN_TRANSFER_DISCRIMINATOR + amount,
        [source, mint, target, sender] if checked else [source, target, sender],
    )]
    if extra_spend:
        instructions.append(SolanaInstruction(
            1, None, SPL_TOKEN_PROGRAM,
            SPL_TOKEN_TRANSFER_DISCRIMINATOR + (1_000_000_000).to_bytes(8, 'little'),
            [source, pool, sender],
        ))

    for closed, owner, _ in closes:
        instructions.append(SolanaInstruction(
            len(instructions), None, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
            [closed, owner, owner],
        ))

    tx = SolanaTransaction(
        signature=deserialize_tx_signature(bytes([42] * 64)),
        slot=300_000_000,
        fee=0,
        success=True,
        block_time=Timestamp(1735931000),
        account_keys=[*solana_accounts, source, target, pool, mint, SPL_TOKEN_PROGRAM],
        instructions=instructions,
        pre_wsol_balances={source: 5_000_000_000, target: 2_000_000_000},
    )
    db = solana_inquirer.database
    with db.user_write() as cursor:
        dbtx = DBSolanaTx(db)
        dbtx.add_token_account_mappings(cursor, {
            source: (sender, mint), target: (recipient, mint), pool: (pool_owner, mint),
        })
        dbtx.add_transactions(cursor, [tx], sender)

    events = get_decoded_events_of_solana_tx(solana_inquirer, tx.signature)
    expected = [(HistoryEventSubType.NONE, A_WSOL, FVal(3), sender)]
    if extra_spend:
        expected.append((HistoryEventSubType.NONE, A_WSOL, FVal(1), sender))
    for _, owner, remainder in closes:
        expected.extend((
            (HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal(remainder), owner),
            (HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal(remainder), owner),
        ))
    assert [(e.event_subtype, e.asset, e.amount, e.location_label) for e in events] == expected
    assert events[0].event_type == HistoryEventType.TRANSFER
    if extra_spend:
        assert events[1].event_type == HistoryEventType.SPEND


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_wsol_reconcile_edge_cases(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Verify WSOL wrap/unwrap edge cases:
    1. Standalone wrap into an already-initialized WSOL ATA (no InitializeAccount in tx).
    2. Spending pre-existing WSOL + CloseAccount (no SyncNative) stays WSOL.
    3. SyncNative + partial WSOL spend without CloseAccount credits RECEIVE_WRAPPED before SPEND.
    4. CloseAccount to a non-owner destination does not unwrap WSOL to owner's SOL.
    5. SyncNative + spend > funded (using pre-existing WSOL) + CloseAccount wraps only funded SOL.
    6. SyncNative + CloseAccount to owner with no WSOL spend wraps and unwraps the full amount.
    7. Mixed receive 5 WSOL + spend 3 WSOL + CloseAccount to owner (0 opening) unwraps 2 WSOL.
    8. Opening 10 WSOL + receive 5 WSOL + spend 3 WSOL + CloseAccount to owner unwraps 12 WSOL.
    9. Close-only tx with opening 10 WSOL + CloseAccount to owner unwraps 10 WSOL.
    """
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    pool_ata = SolanaAddress('9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin')
    pool_owner = SolanaAddress('ARu4n5mFdZogZAravu7CcizaojWnS6oqka37gdLT5SZn')
    other_dest = SolanaAddress('7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU')
    wsol_mint = SolanaAddress('So11111111111111111111111111111111111111112')
    all_keys = [user, wsol_ata, pool_ata, pool_owner, other_dest, wsol_mint, SPL_TOKEN_PROGRAM, SYSTEM_PROGRAM]  # noqa: E501

    def _ix(idx: int, prog: SolanaAddress, data: bytes, accounts: list[SolanaAddress]) -> SolanaInstruction:  # noqa: E501
        return SolanaInstruction(idx, None, prog, data, accounts)

    def _tx(
            seed: int,
            instructions: list[SolanaInstruction],
            pre_wsol_balances: dict[SolanaAddress, int] | None = None,
    ) -> SolanaTransaction:
        return SolanaTransaction(
            signature=deserialize_tx_signature(bytes([seed] * 64)),
            slot=300_000_000 + seed,
            fee=0,
            success=True,
            block_time=Timestamp(1735931000 + seed * 100),
            account_keys=all_keys,
            instructions=instructions,
            pre_wsol_balances={} if pre_wsol_balances is None else pre_wsol_balances,
        )

    fund_5 = _ix(0, SYSTEM_PROGRAM, NATIVE_TRANSFER_DISCRIMINATOR + (5_000_000_000).to_bytes(8, 'little'), [user, wsol_ata])  # noqa: E501
    sync_1 = _ix(1, SPL_TOKEN_PROGRAM, SPL_TOKEN_SYNC_NATIVE_DISCRIMINATOR, [wsol_ata])
    txs = [
        _tx(1, [fund_5, sync_1]),
        _tx(2, [
            _ix(0, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (5_000_000_000).to_bytes(8, 'little'), [wsol_ata, pool_ata, user]),  # noqa: E501
            _ix(1, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
        ]),
        _tx(3, [
            fund_5,
            sync_1,
            _ix(2, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (3_000_000_000).to_bytes(8, 'little'), [wsol_ata, pool_ata, user]),  # noqa: E501
        ]),
        _tx(4, [
            _ix(0, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (2_000_000_000).to_bytes(8, 'little'), [pool_ata, wsol_ata, pool_owner]),  # noqa: E501
            _ix(1, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, other_dest, user]),  # noqa: E501
        ]),
        _tx(5, [
            fund_5,
            sync_1,
            _ix(2, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (15_000_000_000).to_bytes(8, 'little'), [wsol_ata, pool_ata, user]),  # noqa: E501
            _ix(3, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
        ]),
        _tx(6, [
            fund_5,
            sync_1,
            _ix(2, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
        ]),
        _tx(7, [
            _ix(0, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (5_000_000_000).to_bytes(8, 'little'), [pool_ata, wsol_ata, pool_owner]),  # noqa: E501
            _ix(1, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (3_000_000_000).to_bytes(8, 'little'), [wsol_ata, pool_ata, user]),  # noqa: E501
            _ix(2, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
        ]),
        _tx(
            8,
            [
                _ix(0, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (5_000_000_000).to_bytes(8, 'little'), [pool_ata, wsol_ata, pool_owner]),  # noqa: E501
                _ix(1, SPL_TOKEN_PROGRAM, SPL_TOKEN_TRANSFER_DISCRIMINATOR + (3_000_000_000).to_bytes(8, 'little'), [wsol_ata, pool_ata, user]),  # noqa: E501
                _ix(2, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
            ],
            pre_wsol_balances={wsol_ata: 10_000_000_000},
        ),
        _tx(
            9,
            [
                _ix(0, SPL_TOKEN_PROGRAM, SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [wsol_ata, user, user]),  # noqa: E501
            ],
            pre_wsol_balances={wsol_ata: 10_000_000_000},
        ),
    ]
    with solana_inquirer.database.conn.write_ctx() as write_cursor:
        for ata, owner in ((wsol_ata, user), (pool_ata, pool_owner)):
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
                (DBCacheDynamic.SOLANA_TOKEN_ACCOUNT.get_db_key(address=ata), f'{owner},{wsol_mint}'),  # noqa: E501
            )
        DBSolanaTx(solana_inquirer.database).add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs,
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
    decoded = [
        [(e.event_type, e.event_subtype, e.asset, e.amount) for e in decoder._decode_transaction(tx)[0]]  # noqa: E501
        for tx in txs
    ]
    assert decoded == [
        [
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_SOL, FVal('5')),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WSOL, FVal('5')),
        ],
        [(HistoryEventType.SPEND, HistoryEventSubType.NONE, A_WSOL, FVal('5'))],
        [
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_SOL, FVal('5')),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WSOL, FVal('5')),
            (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_WSOL, FVal('3')),
        ],
        [(HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_WSOL, FVal('2'))],
        [
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_SOL, FVal('5')),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WSOL, FVal('5')),
            (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_WSOL, FVal('15')),
        ],
        [
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_SOL, FVal('5')),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WSOL, FVal('5')),
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal('5')),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal('5')),
        ],
        [
            (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_WSOL, FVal('5')),
            (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_WSOL, FVal('3')),
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal('2')),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal('2')),
        ],
        [
            (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_WSOL, FVal('5')),
            (HistoryEventType.SPEND, HistoryEventSubType.NONE, A_WSOL, FVal('3')),
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal('12')),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal('12')),
        ],
        [
            (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal('10')),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal('10')),
        ],
    ]

    # Verify chronological sequence_index ordering on tx #3 (RECEIVE_WRAPPED before SPEND) and
    # that all 6 decoded transactions process cleanly in historical balances with zero issues.
    tx3_events = decoder._decode_transaction(txs[2])[0]
    assert [e.sequence_index for e in tx3_events] == [0, 1, 2]
    with solana_inquirer.database.user_write() as write_cursor:
        DBHistoryEvents(solana_inquirer.database).add_history_events(
            write_cursor=write_cursor,
            history=[
                SolanaEvent(
                    tx_ref=deserialize_tx_signature(bytes([99] * 64)),
                    sequence_index=0,
                    timestamp=TimestampMS(1735931000000),
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_SOL,
                    amount=FVal('20'),
                    location_label=user,
                ),
                SolanaEvent(
                    tx_ref=deserialize_tx_signature(bytes([98] * 64)),
                    sequence_index=0,
                    timestamp=TimestampMS(1735931000000),
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_WSOL,
                    amount=FVal('30'),
                    location_label=user,
                ),
            ],
        )
    process_historical_balances(solana_inquirer.database, MessagesAggregator())
    assert DataIssuesManager(solana_inquirer.database).list_issues() == []


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_wsol_close_pre_balance_rpc_failure_leaves_tx_pending_and_retries(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """When pre-tx WSOL balances must be fetched from RPC for a legacy DB transaction and the
    RPC call fails, decoding must propagate the error without marking the tx decoded so a
    subsequent retry succeeds with the real opening balance.
    """
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    wsol_mint = SolanaAddress('So11111111111111111111111111111111111111112')
    sig = deserialize_tx_signature(bytes([42] * 64))
    tx = SolanaTransaction(
        signature=sig,
        slot=300_000_042,
        fee=0,
        success=True,
        block_time=Timestamp(1735935000),
        account_keys=[user, wsol_ata, wsol_mint, SPL_TOKEN_PROGRAM],
        instructions=[
            SolanaInstruction(
                0,
                None,
                SPL_TOKEN_PROGRAM,
                SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
                [wsol_ata, user, user],
            ),
        ],
        pre_wsol_balances=None,
    )
    fetched_tx = SolanaTransaction(
        signature=sig,
        slot=tx.slot,
        fee=0,
        success=True,
        block_time=tx.block_time,
        account_keys=tx.account_keys,
        instructions=tx.instructions,
        pre_wsol_balances={wsol_ata: 10_000_000_000},
    )
    dbtx = DBSolanaTx(solana_inquirer.database)
    with solana_inquirer.database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
            (DBCacheDynamic.SOLANA_TOKEN_ACCOUNT.get_db_key(address=wsol_ata), f'{user},{wsol_mint}'),  # noqa: E501
        )
        dbtx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[tx],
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

    with (
        patch.object(
            solana_inquirer,
            'get_transaction_for_signature',
            side_effect=RemoteError('temporary rpc error', cause=FailureCause.NETWORK),
        ),
        pytest.raises(RemoteError, match='temporary rpc error'),
    ):
        decoder._decode_transaction(tx)

    # Transaction must remain undecoded with no persisted events
    with solana_inquirer.database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM solana_tx_mappings WHERE tx_id=?',
            (tx.get_or_query_db_id(cursor),),
        ).fetchall() == []
        assert DBHistoryEvents(solana_inquirer.database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        ) == []

    # Retry succeeds and unwraps the full 10 WSOL opening balance
    with patch.object(
        solana_inquirer,
        'get_transaction_for_signature',
        return_value=(fetched_tx, {}),
    ) as mock_fetch:
        events, _, _ = decoder._decode_transaction(tx)
    mock_fetch.assert_called_once_with(sig)
    assert [(e.event_type, e.event_subtype, e.asset, e.amount) for e in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_WSOL, FVal('10')),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_SOL, FVal('10')),
    ]
    with solana_inquirer.database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM solana_tx_mappings WHERE tx_id=?',
            (tx.get_or_query_db_id(cursor),),
        ).fetchall() == [(TX_DECODED,)]
        assert solana_inquirer.database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.SOLANA_TX_PRE_WSOL_BALANCES,
            signature=str(sig),
        ) == {wsol_ata: 10_000_000_000}


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
@pytest.mark.parametrize('close_first', [True, False])
def test_wsol_wrap_and_close_order(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
        close_first: bool,
) -> None:
    """The SOL returned on close may fund a new token account in the same transaction."""
    user = solana_accounts[0]
    source = SolanaAddress('ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a')
    target = SolanaAddress('3fe6jZ7rXiNcu5qicSg4kcrQLrtgQ23DDjZTBpHDKTar')
    mint = SolanaAddress('So11111111111111111111111111111111111111112')
    close = SolanaInstruction(
        0 if close_first else 2, None, SPL_TOKEN_PROGRAM,
        SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR, [source, user, user],
    )
    wrap = [
        SolanaInstruction(
            int(close_first), None, SYSTEM_PROGRAM,
            SYSTEM_CREATE_ACCOUNT_DISCRIMINATOR +
            (3_000_000_000 + SPL_TOKEN_ACCOUNT_RENT_RESERVE_LAMPORTS).to_bytes(8, 'little') +
            (165).to_bytes(8, 'little') + bytes(deserialize_solana_pubkey(SPL_TOKEN_PROGRAM)),
            [user, target],
        ),
        SolanaInstruction(
            int(close_first) + 1, None, SPL_TOKEN_PROGRAM,
            SPL_TOKEN_INITIALIZE_ACCOUNT3_DISCRIMINATOR + bytes(deserialize_solana_pubkey(user)),
            [target, mint],
        ),
    ]
    tx = SolanaTransaction(
        signature=deserialize_tx_signature(bytes([52] * 64)),
        slot=300_000_000,
        fee=0,
        success=True,
        block_time=Timestamp(1735931000),
        account_keys=[user, source, target, mint, SPL_TOKEN_PROGRAM, SYSTEM_PROGRAM],
        instructions=[close, *wrap] if close_first else [*wrap, close],
        pre_wsol_balances={source: 5_000_000_000},
    )
    db = solana_inquirer.database
    with db.user_write() as cursor:
        dbtx = DBSolanaTx(db)
        dbtx.add_token_account_mappings(cursor, {source: (user, mint)})
        dbtx.add_transactions(cursor, [tx], user)
    events = get_decoded_events_of_solana_tx(solana_inquirer, tx.signature)
    unwrap = [HistoryEventSubType.RETURN_WRAPPED, HistoryEventSubType.REDEEM_WRAPPED]
    deposit = [HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED]
    assert [event.event_subtype for event in events] == (
        unwrap + deposit if close_first else deposit + unwrap
    )


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['33xTmS8ZSEkNH4oXZZapDwJUGd4YU8bHkELaRGLyekvk']])
def test_wsol_pre_funded_init3_without_sync_native_partial_spend_and_close(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """An undecoded PumpSwap swap that pre-funds a temporary WSOL account with SystemProgram
    Transfer, initializes it via InitializeAccount3 (without SyncNative), spends WSOL via
    TransferChecked, and closes it back to the owner wraps SOL before the WSOL spends and
    unwraps the leftover WSOL on close with exact net SOL and zero net WSOL.
    """
    signature = deserialize_tx_signature('45zHSBEmuhkobhuNDLaWZyyutwjpneVUpA6y14K8F5eVdndxiQgwBXkJCa5BKVUSjfhqBj1w67poaeTyX74p4LCR')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('BbngQuLEbdWgAFR1Z8omeZi82RPPP7zXZSzaS9j4Tjhc')
    timestamp = TimestampMS(1797416735000)
    achi_asset = Asset('solana/token:7vyEg5W8vQhk9fnu6TzXvTfmSncfdiWKjVWFxB4Fpump')
    assert events == [
        SolanaEvent(
            tx_ref=signature,
            sequence_index=0,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=FVal('0.00038'),
            location_label=user,
            counterparty=CPT_GAS,
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=1,
            timestamp=timestamp,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_SOL,
            amount=(wrap_amount := FVal('2.023715194')),
            location_label=user,
            address=wsol_ata,
            notes=f'Wrap {wrap_amount} SOL into WSOL',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=2,
            timestamp=timestamp,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_WSOL,
            amount=wrap_amount,
            location_label=user,
            address=wsol_ata,
            notes=f'Receive {wrap_amount} WSOL from wrapping SOL',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=3,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=(ata_rent := FVal('0.000754475')),
            location_label=user,
            address=(token_ata := SolanaAddress('3jZfv3CqCDnFbApBCLEFQRhFKLLkpsSYZBNQ27PRRy3S')),
            notes=f'Send {ata_rent} SOL to {token_ata}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=4,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=(tip_amount := FVal('0.0002')),
            location_label=user,
            address=(tip_addr := SolanaAddress('2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD')),
            notes=f'Send {tip_amount} SOL to {tip_addr}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=5,
            timestamp=timestamp,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=achi_asset,
            amount=(achi_amount := FVal('216095.604553')),
            location_label=user,
            address=(pool_authority := SolanaAddress('FXKT46S6or8Y9UgFoEBCHNfRZZH5rqGzFcWmgcMEwthw')),  # noqa: E501
            notes=f'Receive {achi_amount} Achi from {pool_authority}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=6,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WSOL,
            amount=(swap_wsol := FVal('2.000125233')),
            location_label=user,
            address=pool_authority,
            notes=f'Send {swap_wsol} WSOL to {pool_authority}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=7,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WSOL,
            amount=(fee_wsol := FVal('0.000495203')),
            location_label=user,
            address=(fee_recipient := SolanaAddress('A7hAgCzFw14fejgCp387JUJRMNyz4j89JKnhtKU8piqW')),  # noqa: E501
            notes=f'Send {fee_wsol} WSOL to {fee_recipient}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=8,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=A_WSOL,
            amount=(unwrap_amount := FVal('0.023094758')),
            location_label=user,
            address=wsol_ata,
            notes=f'Unwrap {unwrap_amount} WSOL into SOL',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=9,
            timestamp=timestamp,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_SOL,
            amount=unwrap_amount,
            location_label=user,
            address=wsol_ata,
            notes=f'Receive {unwrap_amount} SOL from unwrapping WSOL',
        ),
    ]

    with solana_inquirer.database.user_write() as write_cursor:
        DBHistoryEvents(solana_inquirer.database).add_history_events(
            write_cursor=write_cursor,
            history=[
                SolanaEvent(
                    tx_ref=deserialize_tx_signature(bytes([1] * 64)),
                    sequence_index=0,
                    timestamp=TimestampMS(1797416000000),
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_SOL,
                    amount=FVal('5'),
                    location_label=user,
                ),
            ],
        )
    process_historical_balances(solana_inquirer.database, MessagesAggregator())
    assert DataIssuesManager(solana_inquirer.database).list_issues() == []
    processing_required, balances_by_asset = HistoricalBalancesManager(
        solana_inquirer.database,
    ).get_balances(
        filter_query=HistoricalBalancesFilterQuery.make(timestamp=Timestamp(1797416800)),
    )
    assert processing_required is False
    assert isinstance(balances_by_asset, dict)
    # 5 - 2.001954911 (exact on-chain SOL balance delta)
    assert balances_by_asset[A_SOL] == FVal('2.998045089')
    assert balances_by_asset.get(A_WSOL, FVal('0')) == FVal('0')
    assert balances_by_asset[achi_asset] == achi_amount


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['B14hA9c1AT89q9467mQw95mCWMjWBx7a849CSb9WEh6J']])
def test_wsol_create_account_with_seed_init_without_sync_native(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """An undecoded Raydium CPMM swap that funds a temporary WSOL account via
    CreateAccountWithSeed + InitializeAccount (without SyncNative), spends the full WSOL
    amount via TransferChecked, and closes it back to the owner synthesizes the SOL -> WSOL
    wrap pair strictly before the WSOL spend with zero unwrap and exact on-chain SOL delta.
    """
    signature = deserialize_tx_signature('2NtNqLPZxTenxg1ibwhN1xB8C5S1wyQ5wP934Wm4bhkhChDkF2pj4RrdAvQqieBRwgT5vHyjBcj1uatPqBpzfkW9')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    user = solana_accounts[0]
    wsol_ata = SolanaAddress('3fe6jZ7rXiNcu5qicSg4kcrQLrtgQ23DDjZTBpHDKTar')
    timestamp = TimestampMS(1797416734000)
    fcod_asset = Asset('solana/token:9NiHcbT8EohKJid1RdU3232tATmM1CvYemTeCP5iwro')
    pool_authority = SolanaAddress('GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL')
    assert events == [
        SolanaEvent(
            tx_ref=signature,
            sequence_index=0,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=FVal('0.00000875'),
            location_label=user,
            counterparty=CPT_GAS,
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=1,
            timestamp=timestamp,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_SOL,
            amount=(wrap_amount := FVal('0.005')),
            location_label=user,
            address=wsol_ata,
            notes=f'Wrap {wrap_amount} SOL into WSOL',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=2,
            timestamp=timestamp,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_WSOL,
            amount=wrap_amount,
            location_label=user,
            address=wsol_ata,
            notes=f'Receive {wrap_amount} WSOL from wrapping SOL',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=3,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WSOL,
            amount=wrap_amount,
            location_label=user,
            address=pool_authority,
            notes=f'Send {wrap_amount} WSOL to {pool_authority}',
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=4,
            timestamp=timestamp,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=fcod_asset,
            amount=(fcod_amount := FVal('2894.859278')),
            location_label=user,
            address=pool_authority,
            notes=f'Receive {fcod_amount} FCOD from {pool_authority}',
        ),
    ]

    with solana_inquirer.database.user_write() as write_cursor:
        DBHistoryEvents(solana_inquirer.database).add_history_events(
            write_cursor=write_cursor,
            history=[
                SolanaEvent(
                    tx_ref=deserialize_tx_signature(bytes([2] * 64)),
                    sequence_index=0,
                    timestamp=TimestampMS(1797416000000),
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_SOL,
                    amount=FVal('1'),
                    location_label=user,
                ),
            ],
        )
    process_historical_balances(solana_inquirer.database, MessagesAggregator())
    assert DataIssuesManager(solana_inquirer.database).list_issues() == []
    processing_required, balances_by_asset = HistoricalBalancesManager(
        solana_inquirer.database,
    ).get_balances(
        filter_query=HistoricalBalancesFilterQuery.make(timestamp=Timestamp(1797416800)),
    )
    assert processing_required is False
    assert isinstance(balances_by_asset, dict)
    # 1 - 0.00500875 (exact on-chain SOL balance delta)
    assert balances_by_asset[A_SOL] == FVal('0.99499125')
    assert balances_by_asset.get(A_WSOL, FVal('0')) == FVal('0')
    assert balances_by_asset[fcod_asset] == fcod_amount


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_wsol_pre_funded_init3_okx_swap_no_duplicate_wrap(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A real OKX swap that pre-funds a temporary WSOL account with Transfer + inner
    InitializeAccount3 (without SyncNative) + CloseAccount is collapsed into native SOL by
    OkxDecoder, so _reconcile_wsol_wrapping must not emit duplicate wrap or unwrap legs.
    """
    signature = deserialize_tx_signature('3JjSVqPqP5RLwnZaNsZzGkrcrRJGuBRuL58PTaEc6h2JRif7rmduimBVfuBbQVoZc1KuTexVpySXKCM25GXeZbGJ')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    user = solana_accounts[0]
    timestamp = TimestampMS(1794413273000)
    okx_authority = SolanaAddress('ARu4n5mFdZogZAravu7CcizaojWnS6oqka37gdLT5SZn')
    assert events == [
        SolanaEvent(
            tx_ref=signature,
            sequence_index=0,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=FVal('0.000264218'),
            location_label=user,
            counterparty=CPT_GAS,
        ),
        SolanaEvent(
            tx_ref=signature,
            sequence_index=3,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=(tip_amount := FVal('0.000015')),
            location_label=user,
            address=(tip_addr := SolanaAddress('6HRgJMRmjaj2svP9GpRbUU5TPzLAHnBW3sHgYVbirWYE')),
            notes=f'Send {tip_amount} SOL to {tip_addr}',
        ),
        SolanaSwapEvent(
            tx_ref=signature,
            sequence_index=4,
            timestamp=timestamp,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_SOL,
            amount=(spend_amount := FVal('1.983')),
            location_label=user,
            notes=f'Swap {spend_amount} SOL in OKX',
            counterparty=CPT_OKX,
            address=okx_authority,
        ),
        SolanaSwapEvent(
            tx_ref=signature,
            sequence_index=5,
            timestamp=timestamp,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('solana/token:HGHJCdysTaaYDJKwwQ3UmcodCw9xjpfFDvcShVVBpump'),
            amount=(receive_amount := FVal('9955198.065225')),
            location_label=user,
            notes=f'Receive {receive_amount} sexcoin as the result of a swap in OKX',
            counterparty=CPT_OKX,
            address=okx_authority,
        ),
        SolanaSwapEvent(
            tx_ref=signature,
            sequence_index=6,
            timestamp=timestamp,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=(fee_amount := FVal('0.017')),
            location_label=user,
            notes=f'Spend {fee_amount} SOL as OKX swap fee',
            counterparty=CPT_OKX,
            address=okx_authority,
        ),
    ]
