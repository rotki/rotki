from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.utils import token_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import CPT_HARVEST_FINANCE
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.types import ChainID
from rotkehlchen.utils.misc import bytes_to_address

from .constants import HARVEST_MOONWELL_VAULTS

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress


class HarvestFinanceDecoder(EvmDecoderInterface):

    def _decode_vault(
            self,
            context: DecoderContext,
            underlying_id: str,
    ) -> EvmDecodingOutput:
        """Only pair a direct deposit or redemption by and for the same tracked user."""
        log = context.tx_log
        if not (topics := log.topics) or topics[0] not in (DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3):
            return DEFAULT_EVM_DECODING_OUTPUT

        deposit = topics[0] == DEPOSIT_TOPIC
        if (
            len(topics) != (3 if deposit else 4) or
            len(topics[1]) != 32 or topics[1][:12] != bytes(12) or
            any(topic != topics[1] for topic in topics[2:]) or
            len(log.data) != 64 or
            (assets_raw := int.from_bytes(log.data[:32])) == 0 or
            (shares_raw := int.from_bytes(log.data[32:])) == 0 or
            not self.base.is_tracked(user := bytes_to_address(topics[1]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        share_id = evm_address_to_identifier(address=log.address, chain_id=ChainID.BASE)
        asset_direction = HistoryEventType.SPEND if deposit else HistoryEventType.RECEIVE
        share_direction = HistoryEventType.RECEIVE if deposit else HistoryEventType.SPEND
        payment = shares = None
        for event in context.decoded_events:
            if (
                event.location_label != user or
                event.counterparty is not None or
                event.event_subtype != HistoryEventSubType.NONE
            ):
                continue

            if (
                event.address == log.address and
                event.event_type == asset_direction and
                event.asset.identifier == underlying_id and
                (token := event.asset.resolve_to_evm_token()).decimals is not None and
                event.amount == token_normalized_value(assets_raw, token)
            ):
                if payment is not None:
                    return DEFAULT_EVM_DECODING_OUTPUT

                payment = event
            elif (
                event.address == ZERO_ADDRESS and
                event.event_type == share_direction and
                event.asset.identifier == share_id and
                (token := event.asset.resolve_to_evm_token()).decimals is not None and
                event.amount == token_normalized_value(shares_raw, token)
            ):
                if shares is not None:
                    return DEFAULT_EVM_DECODING_OUTPUT

                shares = event

        if payment is None or shares is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        payment.counterparty = shares.counterparty = CPT_HARVEST_FINANCE
        assets_text = f'{payment.amount} {payment.asset.symbol_or_name()}'
        shares_text = f'{shares.amount} {shares.asset.symbol_or_name()}'
        if deposit:
            payment.event_type = HistoryEventType.DEPOSIT
            payment.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            payment.notes = f'Deposit {assets_text} in Harvest Finance'
            shares.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
            shares.notes = f'Receive {shares_text} from Harvest Finance'
        else:
            shares.event_subtype = HistoryEventSubType.RETURN_WRAPPED
            shares.notes = f'Return {shares_text} to Harvest Finance'
            payment.event_type = HistoryEventType.WITHDRAWAL
            payment.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
            payment.notes = f'Withdraw {assets_text} from Harvest Finance'

        # Keep the original slots used to identify edits when re-decoding.
        outgoing, incoming = (payment, shares) if deposit else (shares, payment)
        if outgoing.sequence_index > incoming.sequence_index:
            outgoing.sequence_index, incoming.sequence_index = (
                incoming.sequence_index, outgoing.sequence_index,
            )
        return DEFAULT_EVM_DECODING_OUTPUT

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            vault: (self._decode_vault, underlying_id)
            for vault, underlying_id in HARVEST_MOONWELL_VAULTS.items()
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_HARVEST_FINANCE,
            label='Harvest Finance',
            image='harvest.svg',
        ),)
