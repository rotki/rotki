import logging
from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC1155_TRANSFER_SINGLE
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import TokenKind
from rotkehlchen.utils.misc import bytes_to_address, from_wei

from .constants import CPT_ZORA, ZORA_TIMED_SALE_REWARDS, ZORA_TIMED_SALE_STRATEGY

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class ZoraCommonDecoder(EvmDecoderInterface):

    def _decode_timed_sale_mint(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode the mint of an ERC1155 token that is paid in the native token.

        The log has neither the buyer nor the receiver, which can be different. The receiver is
        in the transfer that Zora makes right before it. The buyer is found by the price, which
        the rewards add up to and the contract requires to be sent exactly.
        """
        if context.tx_log.topics[0] != ZORA_TIMED_SALE_REWARDS:
            return DEFAULT_EVM_DECODING_OUTPUT

        price = from_wei(sum(  # the data is 5 pairs of a recipient and its reward
            int.from_bytes(context.tx_log.data[i:i + 32]) for i in range(32, 320, 64)
        ))
        token_id = int.from_bytes(context.tx_log.topics[2])
        collection = bytes_to_address(context.tx_log.topics[1])
        for tx_log in reversed(context.all_logs):  # find the last transfer before the rewards
            if (
                tx_log.log_index < context.tx_log.log_index and
                tx_log.address == collection and
                len(tx_log.topics) == 4 and
                tx_log.topics[0] == ERC1155_TRANSFER_SINGLE and
                bytes_to_address(tx_log.topics[1]) == ZORA_TIMED_SALE_STRATEGY and
                int.from_bytes(tx_log.data[:32]) == token_id
            ):
                receiver = bytes_to_address(tx_log.topics[3])
                amount = int.from_bytes(tx_log.data[32:64])
                break
        else:
            log.error('Could not find the transfer of a Zora mint in %s', context.transaction)
            return DEFAULT_EVM_DECODING_OUTPUT

        token_identifier = evm_address_to_identifier(
            address=collection,
            chain_id=self.node_inquirer.chain_id,
            token_type=TokenKind.ERC1155,
            collectible_id=str(token_id),
        )
        receive_event, payments = None, []
        for event in context.decoded_events:
            if event.event_subtype != HistoryEventSubType.NONE or event.counterparty is not None:
                continue

            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == self.node_inquirer.native_token and
                event.address == ZORA_TIMED_SALE_STRATEGY and
                event.amount == price
            ):
                payments.append(event)
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset.identifier == token_identifier and
                event.address == ZERO_ADDRESS and
                event.location_label == receiver and
                event.amount == amount
            ):
                receive_event = event

        # Accounts that mint in the same bundle pay the same price, so prefer the payment of the
        # receiver. Another account's is only taken if there is no other mint it could be for.
        spend_event = next((x for x in payments if x.location_label == receiver), None)
        if (
            spend_event is None and
            len(payments) != 0 and
            sum(
                x.address == ZORA_TIMED_SALE_STRATEGY and x.topics[0] == ZORA_TIMED_SALE_REWARDS
                for x in context.all_logs if len(x.topics) != 0
            ) == 1
        ):
            spend_event = payments[0]

        native_symbol = self.node_inquirer.native_token.symbol
        if spend_event is not None:
            spend_event.counterparty = CPT_ZORA
            spend_event.notes = f'Spend {spend_event.amount} {native_symbol} to mint an NFT with id {token_id} on Zora'  # noqa: E501
        if receive_event is not None:
            receive_event.counterparty = CPT_ZORA
            receive_event.notes = f'Mint {receive_event.amount} {receive_event.asset.resolve_to_asset_with_name_and_type().name} with id {token_id} on Zora'  # noqa: E501

        if (
            spend_event is None or
            receive_event is None or
            spend_event.location_label != receiver
        ):  # minted for, or by, another account
            if receive_event is not None:
                receive_event.event_type = HistoryEventType.MINT
                receive_event.event_subtype = HistoryEventSubType.NFT
            return DEFAULT_EVM_DECODING_OUTPUT

        # a swap, so that the token gets the price paid as its cost
        spend_event.event_type = HistoryEventType.TRADE
        spend_event.event_subtype = HistoryEventSubType.SPEND
        receive_event.event_type = HistoryEventType.TRADE
        receive_event.event_subtype = HistoryEventSubType.RECEIVE
        maybe_reshuffle_events(
            ordered_events=[spend_event, receive_event],
            events_list=context.decoded_events,
        )
        return EvmDecodingOutput(process_swaps=True)

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {ZORA_TIMED_SALE_STRATEGY: (self._decode_timed_sale_mint,)}

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(identifier=CPT_ZORA, label='Zora', image='zora.svg'),)
