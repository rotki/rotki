from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.utils.misc import bytes_to_address, from_wei

from .constants import CPT_SYNTHETIX, SYNTH_EXCHANGE, SYNTH_IDENTIFIERS, SYNTHETIX_PROXY

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress


class SynthetixDecoder(EvmDecoderInterface):

    def _decode_exchange(self, context: DecoderContext) -> EvmDecodingOutput:
        """SynthExchange reports the actual burn after settlement and the net issuance."""
        log = context.tx_log
        if (
            len(log.topics) != 2 or log.topics[0] != SYNTH_EXCHANGE or
            len(log.data) != 160 or log.topics[1] != log.data[128:] or
            log.topics[1][:12] != bytes(12) or
            not self.base.is_tracked(user := bytes_to_address(log.topics[1]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        if (
            (source := SYNTH_IDENTIFIERS.get(log.data[:32].rstrip(b'\x00'))) is None or
            (target := SYNTH_IDENTIFIERS.get(log.data[64:96].rstrip(b'\x00'))) is None or
            source == target
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        spent = from_wei(int.from_bytes(log.data[32:64]))
        received = from_wei(int.from_bytes(log.data[96:128]))
        spend = receipt = None
        for event in context.decoded_events:
            if (
                event.location_label != user or event.address != ZERO_ADDRESS or
                event.event_subtype != HistoryEventSubType.NONE or event.counterparty is not None
            ):
                continue

            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset.identifier == source and event.amount == spent
            ):
                if spend is not None:
                    return DEFAULT_EVM_DECODING_OUTPUT
                spend = event
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset.identifier == target and event.amount == received
            ):
                if receipt is not None:
                    return DEFAULT_EVM_DECODING_OUTPUT
                receipt = event

        if spend is None or receipt is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        spend.event_type = receipt.event_type = HistoryEventType.TRADE
        spend.event_subtype = HistoryEventSubType.SPEND
        receipt.event_subtype = HistoryEventSubType.RECEIVE
        spend.counterparty = receipt.counterparty = CPT_SYNTHETIX
        spend.address = receipt.address = SYNTHETIX_PROXY
        spend.notes = f'Swap {spent} {spend.asset.resolve_to_asset_with_symbol().symbol} in Synthetix'  # noqa: E501
        receipt.notes = f'Receive {received} {receipt.asset.resolve_to_asset_with_symbol().symbol} from Synthetix swap'  # noqa: E501
        maybe_reshuffle_events([spend, receipt], context.decoded_events)
        return EvmDecodingOutput(process_swaps=True)

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {SYNTHETIX_PROXY: (self._decode_exchange,)}

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_SYNTHETIX,
            label='Synthetix',
            image='synthetix.svg',
        ),)
