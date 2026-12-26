from typing import TYPE_CHECKING

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.constants import MINT_TOPIC_V2, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.constants.assets import A_WETH_BASE
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.utils.misc import address_to_bytes32, from_wei

from .constants import CPT_ORIGIN, SUPER_OETH, SUPER_OETH_VAULT

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction


class OriginDecoder(EvmDecoderInterface):

    def _decode_mint(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """The vault emits Mint and issues superOETHb before collecting the caller's WETH."""
        if (
            transaction.to_address != SUPER_OETH_VAULT or
            not self.base.is_tracked(user := transaction.from_address)
        ):
            return decoded_events

        data = transaction.input_data
        if data[:4] == b'\xa0q-h' and len(data) == 36:  # mint(uint256)
            raw_amount = data[4:]
        elif data[:4] == b'\x15n)\xf6' and len(data) == 100:  # mint(address,uint256,uint256)
            raw_amount = data[36:68]
        else:
            return decoded_events

        # A strategy may mint in the same transaction. Match both non-indexed fields.
        mint_data = address_to_bytes32(user) + raw_amount
        if not any(
            log.address == SUPER_OETH_VAULT and
            log.topics == [MINT_TOPIC_V2] and
            log.data == mint_data
            for log in all_logs
        ):
            return decoded_events

        amount = from_wei(int.from_bytes(raw_amount))
        deposit = receipt = None
        for event in decoded_events:
            if (
                event.location_label != user or event.amount != amount or
                event.event_subtype != HistoryEventSubType.NONE or event.counterparty is not None
            ):
                continue

            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == A_WETH_BASE and event.address == SUPER_OETH_VAULT
            ):
                if deposit is not None:
                    return decoded_events
                deposit = event
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset.identifier == SUPER_OETH and event.address == ZERO_ADDRESS
            ):
                if receipt is not None:
                    return decoded_events
                receipt = event

        if deposit is not None and receipt is not None:
            deposit.event_type = HistoryEventType.DEPOSIT
            deposit.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            deposit.counterparty = receipt.counterparty = CPT_ORIGIN
            deposit.notes = f'Deposit {amount} WETH into the Origin Super OETH vault'
            receipt.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
            receipt.notes = f'Receive {amount} superOETHb from the Origin Super OETH vault'
            # Keep the original slots. Re-decoding protects customized entries by index.
            if deposit.sequence_index > receipt.sequence_index:
                deposit.sequence_index, receipt.sequence_index = (
                    receipt.sequence_index, deposit.sequence_index,
                )

        return decoded_events

    def addresses_to_counterparties(self) -> dict[ChecksumEvmAddress, str]:
        return {SUPER_OETH_VAULT: CPT_ORIGIN}

    def post_decoding_rules(self) -> dict[str, list[tuple[int, Callable]]]:
        return {CPT_ORIGIN: [(0, self._decode_mint)]}

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_ORIGIN,
            label='Origin Protocol',
            image='origin.png',
        ),)
