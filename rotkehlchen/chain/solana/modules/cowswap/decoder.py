import logging
from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.decoding.cowswap.constants import (
    COWSWAP_CPT_DETAILS,
    CPT_COWSWAP,
)
from rotkehlchen.chain.solana.decoding.constants import (
    SPL_TOKEN_PROGRAM,
    SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATORS,
    SPL_TOKEN_TRANSFER_DISCRIMINATOR,
    TOKEN_2022_PROGRAM,
)
from rotkehlchen.chain.solana.decoding.interfaces import SolanaDecoderInterface
from rotkehlchen.chain.solana.decoding.structures import (
    DEFAULT_SOLANA_DECODING_OUTPUT,
    SolanaDecoderContext,
    SolanaDecodingOutput,
)
from rotkehlchen.chain.solana.utils import lamports_to_sol
from rotkehlchen.constants.assets import A_SOL
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter

from .constants import (
    BEGIN_SETTLE_DISCRIMINATOR,
    BEGIN_SETTLE_FIXED_ACCOUNTS,
    BEGIN_SETTLE_HEADER_LEN,
    BEGIN_SETTLE_ORDER_FIXED_ACCOUNTS,
    COWSWAP_SETTLEMENT_PROGRAM,
    FINALIZE_SETTLE_DISCRIMINATOR,
    FINALIZE_SETTLE_FIXED_ACCOUNTS,
    FINALIZE_SETTLE_HEADER_LEN,
    FINALIZE_SETTLE_PUSH_ACCOUNTS,
    FINALIZE_SETTLE_PUSH_DATA_LEN,
)

if TYPE_CHECKING:
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.solana.types import SolanaInstruction
    from rotkehlchen.history.events.structures.solana_event import SolanaEvent
    from rotkehlchen.types import SolanaAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _extract_spl_transfer_accounts(
        instruction: SolanaInstruction,
) -> tuple[SolanaAddress, SolanaAddress] | None:
    """Return `(source, destination)` for an SPL or Token-2022 transfer instruction."""
    if instruction.program_id not in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        return None

    discriminator = instruction.data[:1]
    if discriminator == SPL_TOKEN_TRANSFER_DISCRIMINATOR and len(instruction.accounts) >= 2:
        return instruction.accounts[0], instruction.accounts[1]
    if (
        discriminator in SPL_TOKEN_TRANSFER_CHECKED_DISCRIMINATORS and
        len(instruction.accounts) >= 3
    ):
        return instruction.accounts[0], instruction.accounts[2]
    return None


class CowswapDecoder(SolanaDecoderInterface):
    """Decode CoW Protocol batch settlements on Solana."""

    def _find_finalize_instruction(
            self,
            context: SolanaDecoderContext,
    ) -> SolanaInstruction | None:
        """Locate and validate the `FinalizeSettle` instruction paired with `BeginSettle`."""
        top_level_instructions = [
            ix for ix in context.transaction.instructions
            if ix.parent_execution_index is None
        ]
        try:
            begin_top_level_idx = top_level_instructions.index(context.instruction)
        except ValueError:
            return None

        finalize_ix_index = int.from_bytes(context.instruction.data[1:3], byteorder='little')
        if finalize_ix_index >= len(top_level_instructions):
            log.warning(
                'CoW Swap BeginSettle finalize_ix_index %s out of bounds in transaction %s',
                finalize_ix_index,
                context.transaction.signature,
            )
            return None

        finalize_ix = top_level_instructions[finalize_ix_index]
        if (
            finalize_ix.program_id != context.instruction.program_id or
            len(finalize_ix.data) < FINALIZE_SETTLE_HEADER_LEN or
            finalize_ix.data[0] != FINALIZE_SETTLE_DISCRIMINATOR or
            int.from_bytes(finalize_ix.data[1:3], byteorder='little') != begin_top_level_idx
        ):
            log.warning(
                'CoW Swap BeginSettle at index %s does not pair with FinalizeSettle at index %s '
                'in transaction %s',
                begin_top_level_idx,
                finalize_ix_index,
                context.transaction.signature,
            )
            return None

        return finalize_ix

    @staticmethod
    def _parse_begin_settle_transfer_counts(
            instruction: SolanaInstruction,
    ) -> list[int] | None:
        """Parse per-order pull transfer counts from a `BeginSettle` instruction."""
        data = instruction.data
        order_count = data[11]
        if order_count == 0 or len(data) < BEGIN_SETTLE_HEADER_LEN + order_count:
            return None

        transfer_counts = list(data[BEGIN_SETTLE_HEADER_LEN:BEGIN_SETTLE_HEADER_LEN + order_count])
        total_pulls = sum(transfer_counts)
        if len(data) != BEGIN_SETTLE_HEADER_LEN + order_count + 8 * total_pulls:
            return None

        expected_accounts = (
            BEGIN_SETTLE_FIXED_ACCOUNTS +
            BEGIN_SETTLE_ORDER_FIXED_ACCOUNTS * order_count +
            total_pulls
        )
        if len(instruction.accounts) < expected_accounts:
            return None

        return transfer_counts

    @staticmethod
    def _parse_finalize_settle_pushes(
            instruction: SolanaInstruction,
            expected_count: int,
    ) -> list[tuple[SolanaAddress, SolanaAddress, int]] | None:
        """Parse `(source_buffer, destination, raw_amount)` tuples from `FinalizeSettle`."""
        data = instruction.data
        body = data[FINALIZE_SETTLE_HEADER_LEN:]
        if (
            len(body) % FINALIZE_SETTLE_PUSH_DATA_LEN != 0 or
            (push_count := len(body) // FINALIZE_SETTLE_PUSH_DATA_LEN) != expected_count or
            len(instruction.accounts) < (
                FINALIZE_SETTLE_FIXED_ACCOUNTS + FINALIZE_SETTLE_PUSH_ACCOUNTS * push_count
            )
        ):
            return None

        pushes: list[tuple[SolanaAddress, SolanaAddress, int]] = []
        amounts_offset = FINALIZE_SETTLE_HEADER_LEN + push_count
        for idx in range(push_count):
            acc_offset = FINALIZE_SETTLE_FIXED_ACCOUNTS + FINALIZE_SETTLE_PUSH_ACCOUNTS * idx
            amount_pos = amounts_offset + 8 * idx
            pushes.append((
                instruction.accounts[acc_offset],
                instruction.accounts[acc_offset + 1],
                int.from_bytes(data[amount_pos:amount_pos + 8], byteorder='little'),
            ))
        return pushes

    def decode_settlement(self, context: SolanaDecoderContext) -> SolanaDecodingOutput:
        """Decode a CoW Swap batch settlement from its `BeginSettle`/`FinalizeSettle` pair."""
        begin_ix = context.instruction
        if (
            begin_ix.parent_execution_index is not None or
            len(begin_ix.data) < BEGIN_SETTLE_HEADER_LEN or
            begin_ix.data[0] != BEGIN_SETTLE_DISCRIMINATOR
        ):
            return DEFAULT_SOLANA_DECODING_OUTPUT

        if (finalize_ix := self._find_finalize_instruction(context=context)) is None:
            return DEFAULT_SOLANA_DECODING_OUTPUT

        if (transfer_counts := self._parse_begin_settle_transfer_counts(begin_ix)) is None:
            log.warning(
                'Failed to parse CoW Swap BeginSettle instruction in transaction %s',
                context.transaction.signature,
            )
            return DEFAULT_SOLANA_DECODING_OUTPUT

        if (pushes := self._parse_finalize_settle_pushes(
            instruction=finalize_ix,
            expected_count=len(transfer_counts),
        )) is None:
            log.warning(
                'Failed to parse CoW Swap FinalizeSettle instruction in transaction %s',
                context.transaction.signature,
            )
            return DEFAULT_SOLANA_DECODING_OUTPUT

        begin_inner_transfers: list[SolanaInstruction] = []
        finalize_inner_transfers: list[tuple[SolanaInstruction, SolanaAddress, SolanaAddress]] = []
        for ix in context.transaction.instructions:
            if (
                ix.parent_execution_index == begin_ix.execution_index and
                _extract_spl_transfer_accounts(ix) is not None
            ):
                begin_inner_transfers.append(ix)
            elif (
                ix.parent_execution_index == finalize_ix.execution_index and
                (accounts := _extract_spl_transfer_accounts(ix)) is not None
            ):
                finalize_inner_transfers.append((ix, accounts[0], accounts[1]))

        if len(begin_inner_transfers) != sum(transfer_counts):
            log.warning(
                'CoW Swap BeginSettle inner transfer count mismatch (%s != %s) in transaction %s',
                len(begin_inner_transfers),
                sum(transfer_counts),
                context.transaction.signature,
            )
            return DEFAULT_SOLANA_DECODING_OUTPUT

        instruction_to_events: dict[int, list[SolanaEvent]] = {}
        for event in context.decoded_events:
            if (event_ix := self.base.event_instructions.get(event)) is not None:
                instruction_to_events.setdefault(event_ix.execution_index, []).append(event)

        process_swaps = False
        events_to_remove: list[SolanaEvent] = []
        pull_offset = 0
        finalize_spl_idx = 0

        for pull_count, (source_buffer, destination, raw_buy_amount) in zip(
            transfer_counts,
            pushes,
            strict=True,
        ):
            order_pull_ixs = begin_inner_transfers[pull_offset:pull_offset + pull_count]
            pull_offset += pull_count

            spend_events = [
                event
                for pull_ix in order_pull_ixs
                for event in instruction_to_events.get(pull_ix.execution_index, ())
                if (
                    event.event_type == HistoryEventType.SPEND and
                    event.event_subtype == HistoryEventSubType.NONE
                )
            ]
            spend_event: SolanaEvent | None = None
            if len(spend_events) > 0:
                spend_event = spend_events[0]
                for extra_spend in spend_events[1:]:
                    spend_event.amount += extra_spend.amount
                    events_to_remove.append(extra_spend)

            receive_event: SolanaEvent | None = None
            if (
                finalize_spl_idx < len(finalize_inner_transfers) and
                finalize_inner_transfers[finalize_spl_idx][1] == source_buffer and
                finalize_inner_transfers[finalize_spl_idx][2] == destination
            ):
                push_ix = finalize_inner_transfers[finalize_spl_idx][0]
                finalize_spl_idx += 1
                for event in instruction_to_events.get(push_ix.execution_index, ()):
                    if (
                        event.event_type == HistoryEventType.RECEIVE and
                        event.event_subtype == HistoryEventSubType.NONE
                    ):
                        receive_event = event
                        break
            elif self.base.is_tracked(destination) and raw_buy_amount > 0:
                # Native SOL payouts move lamports directly from the native SOL buffer PDA
                # without a System Program CPI, so basic transfer decoding does not see them.
                receive_event = self.base.make_event_from_instruction(
                    instruction=finalize_ix,
                    tx_ref=context.transaction.signature,
                    timestamp=context.transaction.block_time,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_SOL,
                    amount=lamports_to_sol(raw_buy_amount),
                    location_label=destination,
                    counterparty=CPT_COWSWAP,
                    address=begin_ix.program_id,
                )
                context.decoded_events.append(receive_event)

            if spend_event is not None and receive_event is not None:
                spend_event.event_type = HistoryEventType.TRADE
                spend_event.event_subtype = HistoryEventSubType.SPEND
                spend_event.counterparty = CPT_COWSWAP
                spend_event.address = begin_ix.program_id
                spend_event.notes = f'Swap {spend_event.amount} {spend_event.asset.symbol_or_name()} in Cowswap'  # noqa: E501

                receive_event.event_type = HistoryEventType.TRADE
                receive_event.event_subtype = HistoryEventSubType.RECEIVE
                receive_event.counterparty = CPT_COWSWAP
                receive_event.address = begin_ix.program_id
                receive_event.notes = (
                    f'Receive {receive_event.amount} {receive_event.asset.symbol_or_name()} '
                    f'as the result of a swap in Cowswap'
                )
                maybe_reshuffle_events(
                    ordered_events=[spend_event, receive_event],
                    events_list=context.decoded_events,
                )
                process_swaps = True
            elif spend_event is not None:
                spend_event.counterparty = CPT_COWSWAP
                spend_event.address = begin_ix.program_id
                spend_event.notes = f'Spend {spend_event.amount} {spend_event.asset.symbol_or_name()} in Cowswap'  # noqa: E501
            elif receive_event is not None:
                receive_event.counterparty = CPT_COWSWAP
                receive_event.address = begin_ix.program_id
                receive_event.notes = f'Receive {receive_event.amount} {receive_event.asset.symbol_or_name()} from Cowswap'  # noqa: E501

        for event in events_to_remove:
            context.decoded_events.remove(event)

        return SolanaDecodingOutput(process_swaps=process_swaps)

    def addresses_to_decoders(self) -> dict[SolanaAddress, tuple[Any, ...]]:
        return {
            COWSWAP_SETTLEMENT_PROGRAM: (self.decode_settlement,),
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (COWSWAP_CPT_DETAILS,)
