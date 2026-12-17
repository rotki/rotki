import logging
from abc import ABC
from typing import TYPE_CHECKING

from rotkehlchen.assets.asset import CryptoAsset, EvmToken
from rotkehlchen.assets.utils import asset_normalized_value, token_normalized_value_decimals
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import ETH_SPECIAL_ADDRESS, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.transactions import EvmTransactions
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.errors.misc import DataIntegrityError, RemoteError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import bytes_to_address

from .constants import CPT_PARASWAP

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class ParaswapCommonDecoder(EvmDecoderInterface, ABC):

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            router_address: ChecksumEvmAddress,
            fee_receiver_address: ChecksumEvmAddress,
    ) -> None:
        super().__init__(evm_inquirer, base_tools, msg_aggregator)
        self.evm_txns = EvmTransactions(self.node_inquirer, self.base.database)
        self.router_address = router_address
        self.fee_receiver_address = fee_receiver_address

    def _swap_token_identifier(self, address: ChecksumEvmAddress) -> str:
        """Identifier of a token named in a swap log, without querying or creating the token"""
        if address in (ZERO_ADDRESS, ETH_SPECIAL_ADDRESS):
            return self.node_inquirer.native_token.identifier
        return evm_address_to_identifier(address=address, chain_id=self.node_inquirer.chain_id)

    def _decode_swap(
            self,
            context: DecoderContext,
            sender: ChecksumEvmAddress,
            receiver: ChecksumEvmAddress | None = None,
            candidate_events: tuple[EvmEvent, EvmEvent] | None = None,
            spend_token: ChecksumEvmAddress | None = None,
            receive_token: ChecksumEvmAddress | None = None,
            raw_received_amount: int | None = None,
    ) -> EvmDecodingOutput:
        """This function is used to decode the swap done by paraswap.
        The spend is taken from the sender and the receive from the sender or the receiver,
        since the bought asset can be sent to a different address than the one that paid.
        In v6 swaps, receiver is unavailable and is ignored,
        since sender should always be a tracked address.
        If the caller already matched the swap legs, only inspect those events.
        If the swap log names the sold and bought tokens, the spend and the receive must be
        of those tokens and the receive must be a router payout to the receiver. The tokens
        are only compared with the existing events, never queried or created.
        """
        if not self.base.any_tracked((sender,) if receiver is None else (sender, receiver)):
            return DEFAULT_EVM_DECODING_OUTPUT

        spend_identifier = None if spend_token is None else self._swap_token_identifier(spend_token)  # noqa: E501
        receive_identifier = None if receive_token is None else self._swap_token_identifier(receive_token)  # noqa: E501
        out_event: EvmEvent | None = None
        in_event: EvmEvent | None
        receive_events: list[EvmEvent] = []
        fee_event: EvmEvent | None = None
        fee_asset: CryptoAsset | None = None
        receivers = {sender} if receiver is None else {sender, receiver}
        for event in context.decoded_events if candidate_events is None else candidate_events:
            if event.location_label == sender and spend_identifier in (None, event.asset.identifier) and (  # noqa: E501
                (event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.SPEND) or  # noqa: E501
                (event.event_type == HistoryEventType.SPEND and event.event_subtype == HistoryEventSubType.NONE)  # noqa: E501
            ):  # find the send event
                out_event = event
            elif event.location_label in receivers and (
                (event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.RECEIVE) or  # noqa: E501
                (event.event_type == HistoryEventType.RECEIVE and event.event_subtype == HistoryEventSubType.NONE)  # noqa: E501
            ):  # collect receive candidates; classified below once the spent asset is known
                receive_events.append(event)

        if out_event is None:
            log.error(
                'Could not find the corresponding events when decoding %s paraswap swap %s',
                self.node_inquirer.chain_name,
                context.transaction.tx_hash,
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        if receive_identifier is not None:  # the swap log names the bought asset and who got it
            payout_owner = sender if receiver is None else receiver
            payouts = [event for event in receive_events if (
                event.asset.identifier == receive_identifier and
                event.location_label == payout_owner and
                event.address == self.router_address and
                event.event_type == HistoryEventType.RECEIVE
            )]
            if len(payouts) == 1:  # the reported amount can include fees withheld by the router
                in_event = payouts[0]
            elif len(payouts) > 1 and raw_received_amount is not None:
                payout_asset = payouts[0].asset.resolve_to_crypto_asset()
                received_amount = token_normalized_value_decimals(
                    token_amount=raw_received_amount,
                    token_decimals=payout_asset.decimals if isinstance(payout_asset, EvmToken) else 18,  # noqa: E501
                )
                matching_payouts = [event for event in payouts if event.amount == received_amount]
                in_event = matching_payouts[0] if len(matching_payouts) == 1 else None
            else:
                in_event = None
        else:  # the bought asset is the first received asset that differs from the spent one
            in_event = next((x for x in receive_events if x.asset != out_event.asset), None)
        if in_event is None:
            log.error(
                'Could not identify the payout when decoding %s paraswap swap %s',
                self.node_inquirer.chain_name,
                context.transaction.tx_hash,
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        for event in receive_events:
            if (
                event is in_event or
                event.asset != out_event.asset or
                event.location_label != sender or
                event.amount >= out_event.amount  # not a partial refund
            ):
                continue
            if receive_identifier is not None and (
                event.event_type != HistoryEventType.RECEIVE or
                event.address != self.router_address or
                (spend_token not in (ZERO_ADDRESS, ETH_SPECIAL_ADDRESS) and
                 event.sequence_index <= out_event.sequence_index)
            ):  # ERC-20 refunds follow the spend. Native transfers are decoded before the logs.
                continue
            out_event.amount -= event.amount
            context.decoded_events.remove(event)

        out_event.counterparty = CPT_PARASWAP
        out_event.event_type = HistoryEventType.TRADE
        out_event.event_subtype = HistoryEventSubType.SPEND
        out_event.address = self.router_address
        out_event.notes = f'Swap {out_event.amount} {out_event.asset.resolve_to_asset_with_symbol().symbol} in paraswap'  # noqa: E501

        in_event.event_type = HistoryEventType.TRADE
        in_event.event_subtype = HistoryEventSubType.RECEIVE
        in_event.notes = f'Receive {in_event.amount} {in_event.asset.resolve_to_asset_with_symbol().symbol} as the result of a swap in paraswap'  # noqa: E501

        fee_raw: int | None = None
        # assets can be native currency, so resolve them to CryptoAsset instead of EvmToken
        out_asset = out_event.asset.resolve_to_crypto_asset()
        in_asset = in_event.asset.resolve_to_crypto_asset()
        for log_event in context.all_logs:  # extract the fee info
            if (
                log_event.topics[0] == ERC20_OR_ERC721_TRANSFER and
                bytes_to_address(log_event.topics[1]) == self.router_address and
                bytes_to_address(log_event.topics[2]) == self.fee_receiver_address
            ):
                if isinstance(in_asset, EvmToken) and in_asset.evm_address == log_event.address:
                    fee_asset = in_asset
                elif isinstance(out_asset, EvmToken) and out_asset.evm_address == log_event.address:  # noqa: E501
                    fee_asset = out_asset
                fee_raw = int.from_bytes(log_event.data)
                break
        else:  # if no fee is found yet, check if fee is paid through internal transactions in the native token  # noqa: E501
            try:
                internal_fee_txs = self.evm_txns.get_and_ensure_internal_txns_of_parent_in_db(
                    tx_hash=context.transaction.tx_hash,
                    chain_id=self.base.evm_inquirer.chain_id,
                    tx_timestamp=context.transaction.timestamp,
                    from_address=self.router_address,
                    to_address=self.fee_receiver_address,
                    user_address=sender,
                )
            except (RemoteError, DataIntegrityError) as e:
                log.error(f'Failed to get internal transactions for paraswap {self.node_inquirer.chain_name} swap {context.transaction.tx_hash!s} due to {e!s}')  # noqa: E501
            else:
                if len(internal_fee_txs) > 0:
                    fee_raw = internal_fee_txs[0].value  # assuming only one tx from router to fee claimer  # noqa: E501
                    fee_asset = self.base.evm_inquirer.native_token

        if fee_raw is not None and fee_asset is not None:
            fee_amount = asset_normalized_value(amount=fee_raw, asset=fee_asset)
            fee_owner = out_event.location_label
            if fee_asset == in_asset:
                # update the in_event to adjust its balance since the amount used in fees
                # was also received as part of the swap, so the receiver paid the fee
                in_event.amount += fee_amount
                in_event.notes = f'Receive {in_event.amount} {fee_asset.symbol} as the result of a swap in paraswap'  # noqa: E501
                fee_owner = in_event.location_label

            # And now create a new event for the fee
            fee_event = self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.FEE,
                asset=fee_asset,
                amount=fee_amount,
                location_label=fee_owner,
                notes=f'Spend {fee_amount} {fee_asset.symbol} as a paraswap fee',
            )
            context.decoded_events.append(fee_event)

        maybe_reshuffle_events(
            ordered_events=[out_event, in_event, fee_event],
            events_list=context.decoded_events,
        )
        return EvmDecodingOutput(process_swaps=True)

    # -- DecoderInterface methods

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_PARASWAP,
            label='Paraswap',
            image='paraswap.svg',
        ),)
