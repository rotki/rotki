from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.decoding.cowswap.constants import CPT_COWSWAP
from rotkehlchen.chain.solana.decoding.constants import (
    SPL_TOKEN_PROGRAM,
    SPL_TOKEN_TRANSFER_DISCRIMINATOR,
    TOKEN_2022_PROGRAM,
)
from rotkehlchen.chain.solana.decoding.structures import (
    DEFAULT_SOLANA_DECODING_OUTPUT,
    SolanaDecoderContext,
    SolanaDecodingOutput,
)
from rotkehlchen.chain.solana.decoding.tools import SolanaDecoderTools
from rotkehlchen.chain.solana.modules.cowswap.constants import (
    BEGIN_SETTLE_DISCRIMINATOR,
    COWSWAP_SETTLEMENT_PROGRAM,
    FINALIZE_SETTLE_DISCRIMINATOR,
)
from rotkehlchen.chain.solana.modules.cowswap.decoder import CowswapDecoder
from rotkehlchen.chain.solana.types import SolanaInstruction, SolanaTransaction
from rotkehlchen.constants.assets import A_SOL, A_WSOL
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.solana_swap import SolanaSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.tests.utils.solana import get_decoded_events_of_solana_tx
from rotkehlchen.types import SolanaAddress, Timestamp, TimestampMS
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.history.events.structures.solana_event import SolanaEvent

A_USDC_SOL = Asset('solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')


def _build_begin_settle_data(
        finalize_ix_index: int,
        transfer_counts: list[int],
        amounts: list[int],
        auction_id: int = 1,
) -> bytes:
    return (
        bytes([BEGIN_SETTLE_DISCRIMINATOR]) +
        finalize_ix_index.to_bytes(2, byteorder='little') +
        auction_id.to_bytes(8, byteorder='little', signed=True) +
        bytes([len(transfer_counts)]) +
        bytes(transfer_counts) +
        b''.join(amount.to_bytes(8, byteorder='little') for amount in amounts)
    )


def _build_finalize_settle_data(
        begin_ix_index: int,
        amounts: list[int],
) -> bytes:
    return (
        bytes([FINALIZE_SETTLE_DISCRIMINATOR]) +
        begin_ix_index.to_bytes(2, byteorder='little') +
        bytes([255] * len(amounts)) +
        b''.join(amount.to_bytes(8, byteorder='little') for amount in amounts)
    )


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['3PPxisGs3z1vPkyD5SrE3KiZ5Xnzcc8TcPFS2nAaye8U']])
def test_cowswap_spl_to_spl(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """SPL-to-SPL CoW Swap settlement (wSOL -> pSOL)."""
    signature = deserialize_tx_signature('dLVCjxfaqTiaUrcD5J34yHEqHPjGUt7jZhFzoJd6pnxfGTunf4XRkPtL6EG6D4EQvwv85NXmEt1oo199LAa9DMb')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    assert events == [SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1797002766000)),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_WSOL,
        amount=(spend_amount := FVal('1')),
        location_label=(user_address := solana_accounts[0]),
        notes=f'Swap {spend_amount} WSOL in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    ), SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('solana/token:pSo1f9nQXWgXibFtKf7NWYxb5enAM4qfP6UJSiXRQfL'),
        amount=(receive_amount := FVal('0.900749229')),
        location_label=user_address,
        notes=f'Receive {receive_amount} PSOL as the result of a swap in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['FohqxhdRZJ1ax8LspNFmedA67tT52cgf88cWzzHT1tbQ']])
def test_cowswap_spl_to_native_sol(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """SPL-to-native-SOL CoW Swap settlement (USDC -> SOL via native SOL buffer payout)."""
    signature = deserialize_tx_signature('21hSt1Za76EL8rM28K3bLd1FPaiETwsppy9BrpSeSHagJxDRur1wMBvAqakvZnoFGfhvhCyZz83fsV78z7N9opWA')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    assert events == [SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1797001911000)),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC_SOL,
        amount=(spend_amount := FVal('45')),
        location_label=(user_address := solana_accounts[0]),
        notes=f'Swap {spend_amount} USDC in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    ), SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_SOL,
        amount=(receive_amount := FVal('0.800051928')),
        location_label=user_address,
        notes=f'Receive {receive_amount} SOL as the result of a swap in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['294j6TShRLhY75V1kfuvtUqxKwq2AEP7PwC2UziQZ6xa']])
def test_cowswap_token_2022_to_token_2022(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Token-2022 to Token-2022 CoW Swap settlement using TransferChecked on both legs."""
    signature = deserialize_tx_signature('3RapWKgnjFGouahAoRSgSfLdwFdBwzazkrqXwS8efuKXD4TbfhxYjMAeQgGto9YnYRFXLcoGKb1hxaaSb9Kxa5WH')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    assert events == [SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1797001720000)),
        event_subtype=HistoryEventSubType.SPEND,
        asset=Asset('solana/token:2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH'),
        amount=(spend_amount := FVal('3.735611')),
        location_label=(user_address := solana_accounts[0]),
        notes=f'Swap {spend_amount} USDG in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    ), SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('solana/token:Xs3oZwbHvqis4NYcf4YKWmEia2eC84wSiVrcYcTqpH8'),
        amount=(receive_amount := FVal('0.02677693')),
        location_label=user_address,
        notes=f'Receive {receive_amount} SPCXX as the result of a swap in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['EzLsHR2QiGKNh2rjGWpWQMX9WqXspHBzcmJKMDkqDho7']])
def test_cowswap_token_2022_to_spl(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Token-2022 to SPL CoW Swap settlement (TransferChecked pull + Transfer push)."""
    signature = deserialize_tx_signature('yVsQdaqF4A6n3SMZC1GCDdeERN6R4YCHMbRTe99oG1nBxNinb8WNW8hmvz3b91meMVEKHyZmyGVDWBmH42nbyCn')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    assert events == [SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1797000683000)),
        event_subtype=HistoryEventSubType.SPEND,
        asset=Asset('solana/token:CASHx9KJUStyftLFWGvEVf59SGeG9sh5FfcnZMVPCASH'),
        amount=(spend_amount := FVal('100')),
        location_label=(user_address := solana_accounts[0]),
        notes=f'Swap {spend_amount} CASH in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    ), SolanaSwapEvent(
        tx_ref=signature,
        sequence_index=1,
        timestamp=timestamp,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('solana/token:A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS'),
        amount=(receive_amount := FVal('0.14200872')),
        location_label=user_address,
        notes=f'Receive {receive_amount} ZEC as the result of a swap in Cowswap',
        counterparty=CPT_COWSWAP,
        address=COWSWAP_SETTLEMENT_PROGRAM,
    )]


@pytest.mark.parametrize('solana_accounts', [['3PPxisGs3z1vPkyD5SrE3KiZ5Xnzcc8TcPFS2nAaye8U']])
def test_cowswap_multi_order_batch_and_multiple_pulls(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Batch settlement with an untracked order and a tracked order split across two pulls."""
    user = solana_accounts[0]
    signature = deserialize_tx_signature('dLVCjxfaqTiaUrcD5J34yHEqHPjGUt7jZhFzoJd6pnxfGTunf4XRkPtL6EG6D4EQvwv85NXmEt1oo199LAa9DMb')  # noqa: E501
    timestamp = Timestamp(1797002766)
    base_tools = SolanaDecoderTools(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
    )
    decoder = CowswapDecoder(
        node_inquirer=solana_inquirer,
        base_tools=base_tools,
        msg_aggregator=MessagesAggregator(),
    )

    solver = SolanaAddress('5GmuFPWYbVYD3jijMhtq5aGbhHi24ANqGcbFAirr284M')
    sysvar = SolanaAddress('Sysvar1nstructions1111111111111111111111111')
    state_pda = SolanaAddress('943UYo6pSao4ogyeWtj8evhPUu1skvDP3ukp5iS5L4Yo')
    untracked_sell_ata = SolanaAddress('2AfbP47s7tXGgoSjhEo3zXxJ71yLkdXRBHM55oGhKuEc')
    untracked_dst = SolanaAddress('Hzf9jFX4vedtc8Zw3KbY5xKiB96etnzLHoNnrZ9RUtQc')
    tracked_sell_ata = SolanaAddress('EYK57gSchGpCExRHsh12hiRekZaf1cVkPbvHgaczkxaU')
    tracked_dst_1 = SolanaAddress('8EtKihDk3oQVnzz3v4MyWFV81riqsZmpwHCYWJXcpTzr')
    tracked_dst_2 = SolanaAddress('47rBjiAHSFaq8DBnf4FHbzuXzVN553damdvboHzdRZn1')
    untracked_buy_buf = SolanaAddress('CRriUkL7ixxzacgQKVRgv93YaHbfrgYRC6YrvJi74xWK')
    untracked_buy_ata = SolanaAddress('9xMhxqCzQpsDPYVe5u6QY4R3cHPpeqfpenuGyikc2agZ')
    native_sol_buf = SolanaAddress('ESnpC8iNkuUzbLRm2dG6VezaGBi86QPdYh6TzvSXn2Pz')

    begin_ix = SolanaInstruction(
        execution_index=0,
        parent_execution_index=None,
        program_id=COWSWAP_SETTLEMENT_PROGRAM,
        data=_build_begin_settle_data(
            finalize_ix_index=1,
            transfer_counts=[1, 2],
            amounts=[500_000, 400_000_000, 600_000_000],
        ),
        accounts=[
            solver, sysvar, state_pda, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM,
            # Order 0 (untracked, 1 pull)
            SolanaAddress('Cbd59xWMmyod6jc3ubvqghu1Kc9V1XiMpUJvMzwcWQyu'),
            untracked_sell_ata, sysvar, untracked_dst,
            # Order 1 (tracked, 2 pulls)
            SolanaAddress('248xdesrSr14e6ibKyi8VUD3cP3uj8e37UBwg66sWPm8'),
            tracked_sell_ata, sysvar, tracked_dst_1, tracked_dst_2,
        ],
    )
    pull_0 = SolanaInstruction(
        execution_index=1,
        parent_execution_index=0,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (500_000).to_bytes(8, 'little'),
        accounts=[untracked_sell_ata, untracked_dst, state_pda],
    )
    pull_1a = SolanaInstruction(
        execution_index=2,
        parent_execution_index=0,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (400_000_000).to_bytes(8, 'little'),
        accounts=[tracked_sell_ata, tracked_dst_1, state_pda],
    )
    pull_1b = SolanaInstruction(
        execution_index=3,
        parent_execution_index=0,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (600_000_000).to_bytes(8, 'little'),
        accounts=[tracked_sell_ata, tracked_dst_2, state_pda],
    )
    finalize_ix = SolanaInstruction(
        execution_index=4,
        parent_execution_index=None,
        program_id=COWSWAP_SETTLEMENT_PROGRAM,
        data=_build_finalize_settle_data(
            begin_ix_index=0,
            amounts=[1_000_000, 500_000_000],
        ),
        accounts=[
            sysvar, state_pda, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM,
            # Push 0 (untracked SPL)
            untracked_buy_buf, untracked_buy_ata, sysvar,
            # Push 1 (tracked native SOL)
            native_sol_buf, user, sysvar,
        ],
    )
    push_0 = SolanaInstruction(
        execution_index=5,
        parent_execution_index=4,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (1_000_000).to_bytes(8, 'little'),
        accounts=[untracked_buy_buf, untracked_buy_ata, state_pda],
    )

    tx = SolanaTransaction(
        fee=5000,
        slot=1,
        success=True,
        signature=signature,
        block_time=timestamp,
        account_keys=[solver, user],
        instructions=[begin_ix, pull_0, pull_1a, pull_1b, finalize_ix, push_0],
    )
    base_tools.reset_sequence_counter(tx_data=tx)
    spend_1 = base_tools.make_event_from_instruction(
        instruction=pull_1a,
        tx_ref=signature,
        timestamp=timestamp,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WSOL,
        amount=FVal('0.4'),
        location_label=user,
    )
    spend_2 = base_tools.make_event_from_instruction(
        instruction=pull_1b,
        tx_ref=signature,
        timestamp=timestamp,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WSOL,
        amount=FVal('0.6'),
        location_label=user,
    )
    decoded_events = [spend_1, spend_2]
    context = SolanaDecoderContext(
        instruction=begin_ix,
        transaction=tx,
        decoded_events=decoded_events,
        ata_data={},
    )

    output = decoder.decode_settlement(context)
    assert output == SolanaDecodingOutput(process_swaps=True)
    assert len(decoded_events) == 2
    assert decoded_events[0].event_type == HistoryEventType.TRADE
    assert decoded_events[0].event_subtype == HistoryEventSubType.SPEND
    assert decoded_events[0].asset == A_WSOL
    assert decoded_events[0].amount == FVal('1')
    assert decoded_events[0].counterparty == CPT_COWSWAP
    assert decoded_events[0].address == COWSWAP_SETTLEMENT_PROGRAM
    assert decoded_events[0].notes == 'Swap 1 WSOL in Cowswap'
    assert decoded_events[1].event_type == HistoryEventType.TRADE
    assert decoded_events[1].event_subtype == HistoryEventSubType.RECEIVE
    assert decoded_events[1].asset == A_SOL
    assert decoded_events[1].amount == FVal('0.5')
    assert decoded_events[1].location_label == user
    assert decoded_events[1].counterparty == CPT_COWSWAP
    assert decoded_events[1].address == COWSWAP_SETTLEMENT_PROGRAM
    assert decoded_events[1].notes == 'Receive 0.5 SOL as the result of a swap in Cowswap'


@pytest.mark.parametrize('solana_accounts', [['3PPxisGs3z1vPkyD5SrE3KiZ5Xnzcc8TcPFS2nAaye8U']])
def test_cowswap_one_sided_tracked_orders(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Orders where only the seller or only the receiver is tracked stay SPEND/RECEIVE."""
    user = solana_accounts[0]
    untracked_user = SolanaAddress('FohqxhdRZJ1ax8LspNFmedA67tT52cgf88cWzzHT1tbQ')
    signature = deserialize_tx_signature('dLVCjxfaqTiaUrcD5J34yHEqHPjGUt7jZhFzoJd6pnxfGTunf4XRkPtL6EG6D4EQvwv85NXmEt1oo199LAa9DMb')  # noqa: E501
    timestamp = Timestamp(1797002766)
    base_tools = SolanaDecoderTools(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
    )
    decoder = CowswapDecoder(
        node_inquirer=solana_inquirer,
        base_tools=base_tools,
        msg_aggregator=MessagesAggregator(),
    )

    solver = SolanaAddress('5GmuFPWYbVYD3jijMhtq5aGbhHi24ANqGcbFAirr284M')
    sysvar = SolanaAddress('Sysvar1nstructions1111111111111111111111111')
    state_pda = SolanaAddress('943UYo6pSao4ogyeWtj8evhPUu1skvDP3ukp5iS5L4Yo')
    tracked_sell_ata = SolanaAddress('EYK57gSchGpCExRHsh12hiRekZaf1cVkPbvHgaczkxaU')
    untracked_sell_ata = SolanaAddress('2AfbP47s7tXGgoSjhEo3zXxJ71yLkdXRBHM55oGhKuEc')
    dst = SolanaAddress('Hzf9jFX4vedtc8Zw3KbY5xKiB96etnzLHoNnrZ9RUtQc')
    native_sol_buf = SolanaAddress('ESnpC8iNkuUzbLRm2dG6VezaGBi86QPdYh6TzvSXn2Pz')

    begin_ix = SolanaInstruction(
        execution_index=0,
        parent_execution_index=None,
        program_id=COWSWAP_SETTLEMENT_PROGRAM,
        data=_build_begin_settle_data(
            finalize_ix_index=1,
            transfer_counts=[1, 1],
            amounts=[1_000_000_000, 500_000_000],
        ),
        accounts=[
            solver, sysvar, state_pda, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM,
            SolanaAddress('Cbd59xWMmyod6jc3ubvqghu1Kc9V1XiMpUJvMzwcWQyu'),
            tracked_sell_ata, sysvar, dst,
            SolanaAddress('248xdesrSr14e6ibKyi8VUD3cP3uj8e37UBwg66sWPm8'),
            untracked_sell_ata, sysvar, dst,
        ],
    )
    pull_0 = SolanaInstruction(
        execution_index=1,
        parent_execution_index=0,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (1_000_000_000).to_bytes(8, 'little'),
        accounts=[tracked_sell_ata, dst, state_pda],
    )
    pull_1 = SolanaInstruction(
        execution_index=2,
        parent_execution_index=0,
        program_id=SPL_TOKEN_PROGRAM,
        data=SPL_TOKEN_TRANSFER_DISCRIMINATOR + (500_000_000).to_bytes(8, 'little'),
        accounts=[untracked_sell_ata, dst, state_pda],
    )
    finalize_ix = SolanaInstruction(
        execution_index=3,
        parent_execution_index=None,
        program_id=COWSWAP_SETTLEMENT_PROGRAM,
        data=_build_finalize_settle_data(
            begin_ix_index=0,
            amounts=[250_000_000, 300_000_000],
        ),
        accounts=[
            sysvar, state_pda, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM,
            native_sol_buf, untracked_user, sysvar,
            native_sol_buf, user, sysvar,
        ],
    )

    tx = SolanaTransaction(
        fee=5000,
        slot=1,
        success=True,
        signature=signature,
        block_time=timestamp,
        account_keys=[solver, user],
        instructions=[begin_ix, pull_0, pull_1, finalize_ix],
    )
    base_tools.reset_sequence_counter(tx_data=tx)
    spend_event = base_tools.make_event_from_instruction(
        instruction=pull_0,
        tx_ref=signature,
        timestamp=timestamp,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_WSOL,
        amount=FVal('1'),
        location_label=user,
    )
    decoded_events = [spend_event]
    context = SolanaDecoderContext(
        instruction=begin_ix,
        transaction=tx,
        decoded_events=decoded_events,
        ata_data={},
    )

    output = decoder.decode_settlement(context)
    assert output == DEFAULT_SOLANA_DECODING_OUTPUT
    assert len(decoded_events) == 2
    assert decoded_events[0].event_type == HistoryEventType.SPEND
    assert decoded_events[0].counterparty == CPT_COWSWAP
    assert decoded_events[0].notes == 'Spend 1 WSOL in Cowswap'
    assert decoded_events[1].event_type == HistoryEventType.RECEIVE
    assert decoded_events[1].asset == A_SOL
    assert decoded_events[1].amount == FVal('0.3')
    assert decoded_events[1].counterparty == CPT_COWSWAP
    assert decoded_events[1].notes == 'Receive 0.3 SOL from Cowswap'


def test_cowswap_ignores_invalid_instructions(solana_inquirer: SolanaInquirer) -> None:
    """Malformed, non-BeginSettle, CPI, or unpaired instructions are safely ignored."""
    signature = deserialize_tx_signature('dLVCjxfaqTiaUrcD5J34yHEqHPjGUt7jZhFzoJd6pnxfGTunf4XRkPtL6EG6D4EQvwv85NXmEt1oo199LAa9DMb')  # noqa: E501
    base_tools = SolanaDecoderTools(
        database=solana_inquirer.database,
        node_inquirer=solana_inquirer,
    )
    decoder = CowswapDecoder(
        node_inquirer=solana_inquirer,
        base_tools=base_tools,
        msg_aggregator=MessagesAggregator(),
    )

    for ix in (
        # CPI call (non-None parent_execution_index)
        SolanaInstruction(
            execution_index=1,
            parent_execution_index=0,
            program_id=COWSWAP_SETTLEMENT_PROGRAM,
            data=_build_begin_settle_data(finalize_ix_index=1, transfer_counts=[1], amounts=[1]),
            accounts=[],
        ),
        # Non-BeginSettle instruction (FinalizeSettle discriminator)
        SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=COWSWAP_SETTLEMENT_PROGRAM,
            data=_build_finalize_settle_data(begin_ix_index=0, amounts=[1]),
            accounts=[],
        ),
        # Out-of-bounds finalize_ix_index
        SolanaInstruction(
            execution_index=0,
            parent_execution_index=None,
            program_id=COWSWAP_SETTLEMENT_PROGRAM,
            data=_build_begin_settle_data(finalize_ix_index=9, transfer_counts=[1], amounts=[1]),
            accounts=[],
        ),
    ):
        tx = SolanaTransaction(
            fee=0,
            slot=1,
            success=True,
            signature=signature,
            block_time=Timestamp(1797002766),
            account_keys=[],
            instructions=[ix],
        )
        events: list[SolanaEvent] = []
        assert decoder.decode_settlement(SolanaDecoderContext(
            instruction=ix,
            transaction=tx,
            decoded_events=events,
            ata_data={},
        )) == DEFAULT_SOLANA_DECODING_OUTPUT
        assert events == []
