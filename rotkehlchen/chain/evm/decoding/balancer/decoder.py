import logging
from abc import ABC
from typing import TYPE_CHECKING, Literal

from rotkehlchen.assets.utils import asset_normalized_value
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2
from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import query_balancer_data
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    BALANCER_CACHE_TYPE_MAPPING,
    BALANCER_VERSION_MAPPING,
    BalancerCounterparty,
)
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.interfaces import (
    EvmDecoderInterface,
    ReloadablePoolsAndGaugesDecoderMixin,
)
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.types import RemoteDataQueryStatus
from rotkehlchen.history.events.structures.evm_event import (
    LP_OPERATION_EXTRA_DATA_KEY,
    LiquidityPoolOperationExtraData,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ChainID
from rotkehlchen.utils.misc import address_to_bytes32, bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class BalancerCommonDecoder(EvmDecoderInterface, ReloadablePoolsAndGaugesDecoderMixin, ABC):
    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            counterparty: BalancerCounterparty,
            read_fn: Callable[[ChainID], tuple[set[ChecksumEvmAddress], set[ChecksumEvmAddress]]],
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        ReloadablePoolsAndGaugesDecoderMixin.__init__(
            self,
            evm_inquirer=evm_inquirer,
            cache_type_to_check_for_freshness=BALANCER_CACHE_TYPE_MAPPING[counterparty],
            query_data_method=query_balancer_data,
            read_data_from_cache_method=read_fn,
            chain_id=evm_inquirer.chain_id,
        )
        self.counterparty: BalancerCounterparty = counterparty
        self.implementation_version: Literal[1, 2, 3] = BALANCER_VERSION_MAPPING[counterparty]
        protocol = 'Balancer' if counterparty.startswith('balancer') else 'Beets'
        self.protocol_label: str = f'{protocol} v{counterparty[-1:]}'

    def ensure_cache_is_fresh(self) -> RemoteDataQueryStatus:
        if self.evm_inquirer.chain_id == ChainID.SONIC:
            return super().ensure_cache_is_fresh()

        return RemoteDataQueryStatus.NO_UPDATE

    @property
    def pools(self) -> set[ChecksumEvmAddress]:
        if (pools := self.cached_container(0)) is None:
            return set()  # no pools known until the cache is loaded

        assert isinstance(pools, set), f'{self.counterparty} Decoder cache_data[0] is not a set'
        return pools

    def _decode_gauge_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if (
            len(context.tx_log.topics) != 2 or
            context.tx_log.topics[0] not in (DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2) or
            len(context.tx_log.data) != 32 or context.tx_log.data == bytes(32)
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        deposit = context.tx_log.topics[0] == DEPOSIT_TOPIC_V2
        provider = bytes_to_address(context.tx_log.topics[1])
        gauge = address_to_bytes32(context.tx_log.address)
        # Match the BPT transfer into or out of this gauge before its Deposit or Withdraw.
        for transfer in reversed(context.all_logs):
            if transfer.log_index >= context.tx_log.log_index or not transfer.topics:
                continue
            if transfer.address == context.tx_log.address and transfer.topics[0] in (
                DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2,
            ):
                return DEFAULT_EVM_DECODING_OUTPUT

            if (
                len(transfer.topics) == 3 and transfer.topics[0] == ERC20_OR_ERC721_TRANSFER and
                transfer.data == context.tx_log.data and transfer.address in self.pools and
                (transfer.topics[2] == gauge if deposit else
                 transfer.topics[1:] == [gauge, context.tx_log.topics[1]])
            ):
                break
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        gauge_asset = self.base.get_or_create_evm_token(context.tx_log.address)
        amount = asset_normalized_value(int.from_bytes(context.tx_log.data), gauge_asset)
        gauge_data = {LP_OPERATION_EXTRA_DATA_KEY: LiquidityPoolOperationExtraData(
            operation_id=f'log:{context.tx_log.log_index}',
            operation_type='join' if deposit else 'exit',
            lp_token=gauge_asset.identifier,
        )}
        if not deposit and not self.base.is_tracked(provider):
            return self._decode_relayed_gauge_withdrawal(
                context=context, gauge_asset=gauge_asset, amount=amount,
                pool_address=transfer.address, gauge_data=gauge_data,
            )

        wallet, counterparty = provider, context.tx_log.address
        if deposit and (payer := bytes_to_address(transfer.topics[1])) != provider:
            if self.base.is_tracked(payer):
                wallet = payer
            else:  # The provider sent BPT to a relayer that deposited on their behalf.
                counterparty = payer

        direction = HistoryEventType.SPEND if deposit else HistoryEventType.RECEIVE
        for event in reversed(context.decoded_events):
            if (
                event.event_type == direction and event.amount == amount and
                event.event_subtype == HistoryEventSubType.NONE and
                event.address == counterparty and event.location_label == wallet and
                event.asset.is_evm_token() and
                (pool := event.asset.resolve_to_evm_token()).evm_address == transfer.address
            ):
                break
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        event.counterparty = self.counterparty
        event.extra_data = (event.extra_data or {}) | gauge_data
        if deposit:
            event.event_type = HistoryEventType.DEPOSIT
            event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            event.notes = f'Deposit {amount} {pool.symbol} into {self.counterparty} gauge'
            gauge_type = HistoryEventType.RECEIVE
            gauge_subtype = HistoryEventSubType.RECEIVE_WRAPPED
            notes = f'Receive {amount} {gauge_asset.symbol} after depositing in {self.counterparty} gauge'  # noqa: E501
        else:
            event.event_type = HistoryEventType.WITHDRAWAL
            event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
            event.notes = f'Withdraw {amount} {pool.symbol} from {self.counterparty} gauge'
            gauge_type = HistoryEventType.SPEND
            gauge_subtype = HistoryEventSubType.RETURN_WRAPPED
            notes = f'Return {amount} {gauge_asset.symbol} to withdraw from {self.counterparty} gauge'  # noqa: E501

        return EvmDecodingOutput(action_items=[ActionItem(
            action='transform',
            from_event_type=gauge_type,
            from_event_subtype=HistoryEventSubType.NONE,
            asset=gauge_asset,
            amount=amount,
            location_label=provider,
            to_counterparty=self.counterparty,
            to_notes=notes,
            extra_data=gauge_data,
            paired_events_data=([event], deposit),
            to_event_type=gauge_type,
            to_event_subtype=gauge_subtype,
        )])

    def _decode_relayed_gauge_withdrawal(
            self,
            context: DecoderContext,
            gauge_asset: EvmToken,
            amount: FVal,
            pool_address: ChecksumEvmAddress,
            gauge_data: dict[str, LiquidityPoolOperationExtraData],
    ) -> EvmDecodingOutput:
        """Match a user's gauge payment to the relayer's subsequent BPT payout."""
        provider = bytes_to_address(context.tx_log.topics[1])
        for event in reversed(context.decoded_events):
            if (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == gauge_asset and event.amount == amount and
                event.address == provider
            ):
                break
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        for payout in context.all_logs:
            if (
                payout.log_index > context.tx_log.log_index and payout.address == pool_address and
                len(payout.topics) == 3 and payout.topics[0] == ERC20_OR_ERC721_TRANSFER and
                payout.topics[1] == context.tx_log.topics[1] and
                bytes_to_address(payout.topics[2]) == event.location_label and
                payout.data == context.tx_log.data and
                all(item.match_log_index != payout.log_index for item in context.action_items)
            ):
                break
        else:
            log.debug(
                'No matching %s relayer payout in %s',
                self.counterparty,
                context.transaction.tx_hash,
            )
            return DEFAULT_EVM_DECODING_OUTPUT

        pool_token = self.base.get_or_create_evm_token(pool_address)
        event.counterparty = self.counterparty
        event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
        event.notes = f'Return {amount} {gauge_asset.symbol} to withdraw from {self.counterparty} gauge'  # noqa: E501
        event.extra_data = (event.extra_data or {}) | gauge_data
        return EvmDecodingOutput(action_items=[ActionItem(
            action='transform',
            from_event_type=HistoryEventType.RECEIVE,
            from_event_subtype=HistoryEventSubType.NONE,
            asset=pool_token,
            amount=amount,
            location_label=event.location_label,
            match_log_index=payout.log_index,
            to_event_type=HistoryEventType.WITHDRAWAL,
            to_event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            to_counterparty=self.counterparty,
            to_notes=f'Withdraw {amount} {pool_token.symbol} from {self.counterparty} gauge',
            extra_data=gauge_data,
            # The spend already precedes the payout. Compacting the pair earlier can
            # take the next transfer's sequence index.
            paired_events_data=([event], True) if payout is context.all_logs[-1] else None,
        )])

    def _check_deposits_withdrawals(
            self,
            transaction: EvmTransaction,  # pylint: disable=unused-argument
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],  # pylint: disable=unused-argument
            operation_id: str | None = None,
    ) -> list[EvmEvent]:
        """Order Balancer pool events for accurate accounting.

        OUT events precede IN events:
        - Deposits: asset(s) deposit -> LP token receipt
        - Withdrawals: LP token return -> asset(s) receipt
        """
        operations: dict[str, list[EvmEvent]] = {}
        related_events: list[EvmEvent] = []
        related_events_map: dict[EvmEvent, list[EvmEvent]] = {}
        # last event is only tracked in the case of exiting a pool
        # and contains the event sending the BPT token
        last_event = None
        for event in decoded_events:
            if event.counterparty != self.counterparty:
                continue

            event_operation_id = (event.extra_data or {}).get(
                LP_OPERATION_EXTRA_DATA_KEY, {},
            ).get('operation_id')
            if operation_id is not None and event_operation_id != operation_id:
                continue  # Leave earlier operations at their original sequence indexes.
            if event_operation_id is not None:
                operations.setdefault(event_operation_id, []).append(event)
                continue

            # Legacy events without an operation ID are paired by transfer order.
            if (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
            ):  # For V1, we map the deposit events to the pool token event
                if len(related_events) != 0 and self.implementation_version == 1:
                    related_events_map[event] = related_events
                    related_events = []
                    last_event = None
                # For V2, we start tracking events after receiving the pool token
                elif self.implementation_version == 2:
                    related_events = []
                    last_event = event

            elif (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.RETURN_WRAPPED
            ):
                related_events = []
                last_event = event

            elif ((
                event.event_type == HistoryEventType.DEPOSIT and
                event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            ) or (
                event.event_type == HistoryEventType.WITHDRAWAL and
                event.event_subtype == HistoryEventSubType.REFUND
            )):  # Handle direction change from spending to receiving assets
                if last_event is not None and last_event.event_type == HistoryEventType.SPEND:
                    # save the exit event and reset the related events
                    related_events_map[last_event] = related_events
                    last_event = None
                    related_events = []

                related_events.append(event)

                if (  # For V2 joins, map deposit events to the preceding pool token event
                    self.implementation_version == 2 and
                    last_event is not None and
                    last_event.event_type == HistoryEventType.RECEIVE
                ):
                    related_events_map[last_event] = related_events

            elif (
                event.event_type == HistoryEventType.WITHDRAWAL and
                event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
            ):
                related_events.append(event)

        # Handle any remaining return BPT token operations
        if last_event is not None and last_event.event_type == HistoryEventType.SPEND:
            related_events_map[last_event] = related_events

        for legs in operations.values():
            legs.sort(key=lambda leg: leg.event_type in (
                HistoryEventType.RECEIVE, HistoryEventType.WITHDRAWAL,
            ))
            maybe_reshuffle_events(ordered_events=legs, events_list=decoded_events)

        for pool_token_event, token_related_events in related_events_map.items():
            if pool_token_event.event_type == HistoryEventType.RECEIVE:
                ordered_events = token_related_events + [pool_token_event]
            else:
                ordered_events = [pool_token_event] + token_related_events

            # Sort events: wrapped token first, then related events
            maybe_reshuffle_events(
                ordered_events=ordered_events,
                events_list=decoded_events,
            )

        return decoded_events

    @staticmethod
    def _is_vault_transfer(event: EvmEvent, vault_address: ChecksumEvmAddress) -> bool:
        """A swap log may belong to a router without a tracked transfer to or from the Vault."""
        return (
            event.address == vault_address and
            event.event_subtype == HistoryEventSubType.NONE and
            event.event_type in (HistoryEventType.SPEND, HistoryEventType.RECEIVE)
        )

    def _finalize_swap_events(
            self,
            decoded_events: list[EvmEvent],
            spend_event: EvmEvent,
            receive_event: EvmEvent,
    ) -> None:
        spend_event.event_type, receive_event.event_type = (
            HistoryEventType.TRADE, HistoryEventType.TRADE,
        )
        spend_event.event_subtype, receive_event.event_subtype = (
            HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE,
        )
        spend_event.counterparty = receive_event.counterparty = self.counterparty
        spend_event.notes = (
            f'Swap {spend_event.amount} '
            f'{spend_event.asset.resolve_to_asset_with_symbol().symbol} '
            f'in {(balancer_label := self.protocol_label)}'
        )
        receive_event.notes = (
            f'Receive {receive_event.amount} '
            f'{receive_event.asset.resolve_to_asset_with_symbol().symbol} '
            f'as the result of a swap in {balancer_label}'
        )
        maybe_reshuffle_events(
            ordered_events=[spend_event, receive_event],
            events_list=decoded_events,
        )
