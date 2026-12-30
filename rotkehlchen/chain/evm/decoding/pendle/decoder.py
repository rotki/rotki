import logging
from typing import TYPE_CHECKING, Any, Literal

from rotkehlchen.assets.utils import (
    asset_normalized_value,
    asset_raw_value,
    token_normalized_value,
)
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.utils import should_update_protocol_cache
from rotkehlchen.chain.evm.constants import (
    SWAPPED_TOPIC,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.interfaces import (
    EvmDecoderInterface,
    ReloadableDecoderMixin,
)
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.globaldb.cache import globaldb_get_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler, GlobalDBState
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, ChecksumEvmAddress
from rotkehlchen.utils.misc import bytes_to_address

from .constants import (
    ADD_LIQUIDITY_KEEP_YT_TOPIC,
    ADD_LIQUIDITY_TOPIC,
    CPT_PENDLE,
    EXIT_POST_EXP_TO_TOKEN_TOPIC,
    MINT_PT_YT_FROM_TOKEN_TOPIC,
    MINT_SY_FROM_TOKEN_TOPIC,
    ODOS_SWAP_TOPIC,
    OKX_ORDER_RECORD_TOPIC,
    PENDLE_ROUTER_ABI,
    PENDLE_ROUTER_ADDRESSES,
    PENDLE_SWAP_ADDRESS,
    REDEEM_INTEREST_TOPIC,
    REDEEM_PT_YT_TO_TOKEN_TOPIC,
    REDEEM_REWARDS_TOPIC,
    REDEEM_SY_TO_TOKEN_TOPIC,
    REDEEM_TOPIC,
    REMOVE_LIQUIDITY_TOPIC,
    SWAP_SINGLE_TOPIC,
    SWAP_TOKEN_FOR_PT_TOPIC,
    SWAP_TOKEN_FOR_YT_TOPIC,
)
from .utils import query_pendle_markets

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from rotkehlchen.assets.asset import CryptoAsset, EvmToken
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EvmTransaction
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class PendleCommonDecoder(EvmDecoderInterface, ReloadableDecoderMixin):
    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        self.pools: set[ChecksumEvmAddress] = set()
        self.sy_tokens: set[ChecksumEvmAddress] = set()
        self._loaded_globaldb_state: GlobalDBState | None = None

    def _decode_pendle_events(self, context: DecoderContext) -> EvmDecodingOutput:
        """This method decodes the following pendle events:
        1. Swapping tokens for Principal Tokens (PT) or Yield Tokens (YT), and vice versa.
            - PT: Represents the principal portion of a yield-bearing asset.
            - YT: Represents the future yield of the asset, decoupled from the principal.
        2. Minting or redeeming Standardized Yield Tokens(SY), PT, or YT tokens from/to an underlying token.
           - SY tokens wrap yield-bearing assets into a standardized ERC-20 format used within Pendle ecosystem.
        3. Adding or removing liquidity from a Pendle liquidity pool.
        4. Exiting a Pendle pool post-expiration, redeeming expired positions into the underlying asset.
        """  # noqa: E501
        if context.tx_log.topics[0] in (SWAP_TOKEN_FOR_PT_TOPIC, SWAP_TOKEN_FOR_YT_TOPIC):
            return self._decode_pt_yt_events(context)
        elif context.tx_log.topics[0] == ADD_LIQUIDITY_TOPIC:
            return self._decode_add_liquidity_event(context)
        elif context.tx_log.topics[0] == ADD_LIQUIDITY_KEEP_YT_TOPIC:
            return self._decode_add_liquidity_keep_yt_event(context)
        elif context.tx_log.topics[0] == REMOVE_LIQUIDITY_TOPIC:
            return self._decode_remove_liquidity_event(context)
        elif context.tx_log.topics[0] in (MINT_PT_YT_FROM_TOKEN_TOPIC, MINT_SY_FROM_TOKEN_TOPIC):
            return self._decode_mint_sy_pt_yt_from_token(context)
        elif context.tx_log.topics[0] in (REDEEM_PT_YT_TO_TOKEN_TOPIC, REDEEM_SY_TO_TOKEN_TOPIC):
            return self._decode_redeem_sy_pt_yt_to_token(context)
        elif context.tx_log.topics[0] == EXIT_POST_EXP_TO_TOKEN_TOPIC:
            return self._decode_exit_post_exp_to_token(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def _get_add_remove_liquidity_tokens(
            self,
            context: DecoderContext,
    ) -> tuple[CryptoAsset | EvmToken, EvmToken]:
        """Ensure the asset and LP token for a given add/remove liquidity event exist in the DB
        and that the LP token has the correct protocol.
        Returns a tuple of (asset, lp_token).
        """
        return (
            self.base.get_token_or_native(bytes_to_address(context.tx_log.topics[3])),
            self.base.get_or_create_evm_token(
                address=bytes_to_address(context.tx_log.topics[2]),
                protocol=CPT_PENDLE,
            ),
        )

    def _decode_add_liquidity_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """This method decodes adding liquidity to a Pendle LP"""
        deposited_token, lp_token = self._get_add_remove_liquidity_tokens(context)
        deposited_amount = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[32:64]),
            asset=deposited_token,
        )
        received_amount = token_normalized_value(
            token_amount=int.from_bytes(context.tx_log.data[64:96]),
            token=lp_token,
        )
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == deposited_token and
                event.amount == deposited_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.DEPOSIT
                event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                event.notes = f'Deposit {event.amount} {deposited_token.symbol} in a Pendle pool'

            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset == lp_token and
                event.amount == received_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.RECEIVE
                event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.notes = f'Receive {received_amount} {lp_token.symbol} for depositing in a Pendle pool'  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_add_liquidity_keep_yt_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode add liquidity with single token while keeping YT."""
        deposited_token, lp_token = self._get_add_remove_liquidity_tokens(context)
        deposited_amount = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[32:64]),
            asset=deposited_token,
        )
        received_lp_amount = token_normalized_value(
            token_amount=int.from_bytes(context.tx_log.data[64:96]),
            token=lp_token,
        )
        _, _, yt_token_address = self.node_inquirer.call_contract(
            contract_address=bytes_to_address(context.tx_log.topics[2]),
            abi=PENDLE_ROUTER_ABI,
            method_name='readTokens',
        )
        yt_token = self.base.get_or_create_evm_token(
            address=yt_token_address,
            protocol=CPT_PENDLE,
        )
        GlobalDBHandler.set_tokens_protocol_if_missing(
            tokens=[yt_token.resolve_to_evm_token()],
            new_protocol=CPT_PENDLE,
        )
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == deposited_token and
                event.amount == deposited_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.DEPOSIT
                event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                event.notes = f'Deposit {event.amount} {deposited_token.symbol} in a Pendle pool'

            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset == lp_token and
                event.amount == received_lp_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.RECEIVE
                event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.notes = f'Receive {received_lp_amount} {lp_token.symbol} for depositing in a Pendle pool'  # noqa: E501

            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == yt_token
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.RECEIVE
                event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.notes = f'Receive {event.amount} {yt_token.symbol} from depositing into Pendle'  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_remove_liquidity_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """This method decodes removing liquidity from a Pendle LP"""
        received_token, lp_token = self._get_add_remove_liquidity_tokens(context)
        received_amount = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[64:96]),
            asset=received_token,
        )
        returned_amount = token_normalized_value(
            token_amount=int.from_bytes(context.tx_log.data[32:64]),
            token=lp_token,
        )
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == lp_token and
                event.amount == returned_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.SPEND
                event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
                event.notes = f'Return {event.amount} {lp_token.symbol} to Pendle'

            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.asset == received_token and
                event.amount == received_amount
            ):
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.WITHDRAWAL
                event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
                event.notes = f'Withdraw {event.amount} {received_token.symbol} from a Pendle pool'

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_pt_yt_events(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode Pendle market events for buying or selling PT/YT.

        This method handles two primary scenarios:
        - Buying PT/YT: token_0 is spent, token_1 is received
        - Selling PT/YT: token_0 is received, token_1 is spent
        """
        market = bytes_to_address(context.tx_log.topics[2])
        _, principal_token, yield_token = self.node_inquirer.call_contract(
            contract_address=market,
            abi=PENDLE_ROUTER_ABI,
            method_name='readTokens',
        )
        amount_0 = asset_normalized_value(
            amount=abs(int.from_bytes(context.tx_log.data[64:96], signed=True)),
            asset=(token_0 := self.base.get_token_or_native(bytes_to_address(context.tx_log.topics[3]))),  # noqa: E501
        )
        token_1 = self.base.get_or_create_evm_token(
            address=principal_token if context.tx_log.topics[0] == SWAP_TOKEN_FOR_PT_TOPIC else yield_token,  # noqa: E501
            protocol=CPT_PENDLE,
        )
        out_event, in_events = None, []
        for event in context.decoded_events:
            if event.asset == token_0 and event.amount == amount_0:
                # When zapping into PT/YT, a swap event is followed by a deposit event.
                # This logic ensures we correctly map those sequences depending on direction.
                if (
                        event.event_type in (HistoryEventType.SPEND, HistoryEventType.TRADE) and
                        event.event_subtype in (HistoryEventSubType.NONE, HistoryEventSubType.SPEND)  # noqa: E501
                ):
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.DEPOSIT
                    event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                    event.extra_data = {'market': market}
                    event.notes = f'Deposit {event.amount} {token_0.symbol} to Pendle'
                    out_event = event
                elif event.event_type == HistoryEventType.RECEIVE and event.event_subtype == HistoryEventSubType.NONE:  # noqa: E501
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.WITHDRAWAL
                    event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
                    event.notes = f'Withdraw {event.amount} {token_0.symbol} from Pendle'
                    in_events.append(event)

            elif event.asset == token_1:  # the receive can be broken into multiple events so we check only the token  # noqa: E501
                if event.event_type == HistoryEventType.RECEIVE and event.event_subtype == HistoryEventSubType.NONE:  # noqa: E501
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.RECEIVE
                    event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                    event.notes = f'Receive {event.amount} {token_1.symbol} from depositing into Pendle'  # noqa: E501
                    in_events.append(event)
                elif event.event_type == HistoryEventType.SPEND and event.event_subtype == HistoryEventSubType.NONE:  # noqa: E501
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.SPEND
                    event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
                    event.notes = f'Return {event.amount} {token_1.symbol} to Pendle'
                    out_event = event

        maybe_reshuffle_events(
            ordered_events=[out_event, *in_events],
            events_list=context.decoded_events,
        )
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_pendle_swap(self, context: DecoderContext) -> EvmDecodingOutput:
        """This decodes swap events that use the PendleSwap contract.

        Below are aggregators used by PendleSwap with their indexes:
        Kyberswap -> 1
        Odos -> 2
        Okx -> 4
        1inch -> 5

        Data is gotten from:
        https://github.com/pendle-finance/pendle-core-v2-public/blob/761033bcc36ecfdb3c523458d7f66aeabb01c3ab/contracts/router/swap-aggregator/IPSwapAggregator.sol#L18
        """
        if context.tx_log.topics[0] != SWAP_SINGLE_TOPIC:
            return DEFAULT_EVM_DECODING_OUTPUT

        # Determine swap type and retrieve received token details.
        # Pendle only emits an event for the token being swapped,
        # so we must check transaction logs to find the received token
        amount_out = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[:32]),
            asset=(token_out := self.base.get_token_or_native(bytes_to_address(context.tx_log.topics[2]))),  # noqa: E501
        )
        if (swap_type := int.from_bytes(context.tx_log.topics[1])) == 1:
            expected_log_topic = SWAPPED_TOPIC
        elif swap_type == 2:
            expected_log_topic = ODOS_SWAP_TOPIC
        elif swap_type == 4:
            expected_log_topic = OKX_ORDER_RECORD_TOPIC
        else:
            log.debug(f'Found an unsupported swap type {swap_type} in transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        for tx_log in context.all_logs:
            if tx_log.topics[0] != expected_log_topic:
                continue

            if bytes_to_address(tx_log.data[96:128]) in PENDLE_ROUTER_ADDRESSES:  # kyberswap
                amount_in = asset_normalized_value(
                    amount=int.from_bytes(tx_log.data[160:192]),
                    asset=(token_in := self.base.get_token_or_native(bytes_to_address(tx_log.data[64:96]))),  # noqa: E501
                )
                break

            elif bytes_to_address(tx_log.data[:32]) == PENDLE_SWAP_ADDRESS:  # odos
                amount_in = asset_normalized_value(
                    amount=int.from_bytes(tx_log.data[96:128]),
                    asset=(token_in := self.base.get_token_or_native(bytes_to_address(tx_log.data[128:160]))),  # noqa: E501
                )
                break

            else:  # okx
                amount_in = asset_normalized_value(
                    amount=int.from_bytes(tx_log.data[128:160]),
                    asset=(token_in := self.base.get_token_or_native(bytes_to_address(tx_log.data[32:64]))),  # noqa: E501
                )
                break
        else:
            log.error(f'Could not retrieve swap details for {swap_type=} in transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        in_event, out_event = None, None
        for event in context.decoded_events:
            if (
                    event.asset == token_out and
                    event.amount == amount_out and
                    event.address in PENDLE_ROUTER_ADDRESSES and
                    event.event_type in (HistoryEventType.SPEND, HistoryEventType.TRADE) and
                    event.event_subtype in (HistoryEventSubType.NONE, HistoryEventSubType.SPEND)
            ):
                out_event = event
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.TRADE
                event.event_subtype = HistoryEventSubType.SPEND
                event.notes = f'Swap {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} in Pendle'  # noqa: E501

            elif (
                    event.asset == token_in and
                    event.amount == amount_in and
                    event.address in PENDLE_ROUTER_ADDRESSES and
                    event.event_type == HistoryEventType.RECEIVE and
                    event.event_subtype == HistoryEventSubType.NONE
            ):
                in_event = event
                event.counterparty = CPT_PENDLE
                event.event_type = HistoryEventType.TRADE
                event.event_subtype = HistoryEventSubType.RECEIVE
                event.notes = f'Receive {event.amount} {token_in.symbol} from Pendle swap'

        if in_event is None and out_event is None:
            log.error(f'Could not retrieve both in & out events for pendle swap transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        # If the received token isn't the native token, we use an action item to match it later,
        # since the receive event occurs after the swap event.
        action_items = []
        if in_event is None and out_event is not None:
            action_items.append(ActionItem(
                action='transform',
                from_event_type=HistoryEventType.RECEIVE,
                from_event_subtype=HistoryEventSubType.NONE,
                to_event_type=HistoryEventType.TRADE,
                to_event_subtype=HistoryEventSubType.RECEIVE,
                amount=amount_in,
                asset=token_in,
                paired_events_data=([out_event], True),
                to_notes=f'Receive {amount_in} {token_in.symbol} from Pendle swap',
                to_counterparty=CPT_PENDLE,
            ))

        maybe_reshuffle_events(
            ordered_events=[out_event, in_event],
            events_list=context.decoded_events,
        )
        return EvmDecodingOutput(action_items=action_items, process_swaps=True)

    def _decode_sy_pt_yt_events(
            self,
            context: DecoderContext,
            input_token_log_idx: int,
            output_token_log_idx: int,
            direction: Literal['mint', 'redeem', 'exit'],
    ) -> EvmDecodingOutput:
        """Decodes Pendle SY/PT/YT mint, redeem, or post-expiry exit events"""
        amount_in = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[64:96]),
            asset=(token_in := self.base.get_token_or_native(bytes_to_address(context.tx_log.topics[input_token_log_idx]))),  # noqa: E501
        )
        amount_out = asset_normalized_value(
            amount=int.from_bytes(context.tx_log.data[32:64]),
            asset=(token_out := self.base.get_token_or_native(token_out_address := bytes_to_address(context.tx_log.topics[output_token_log_idx]))),  # noqa: E501
        )
        GlobalDBHandler.set_tokens_protocol_if_missing(
            tokens=[(token_in if direction == 'mint' else token_out).resolve_to_evm_token()],
            new_protocol=CPT_PENDLE,
        )
        out_events, in_events = [], []
        for event in context.decoded_events:
            if (
                    # Pendle emits one SPEND per output token (SY, PT, YT),
                    # each with the same amount.
                    event.amount == amount_out and
                    (event.address == token_out_address or event.asset == token_out) and
                    event.event_type in (HistoryEventType.SPEND, HistoryEventType.TRADE) and
                    event.event_subtype in (HistoryEventSubType.NONE, HistoryEventSubType.SPEND)
            ):
                out_events.append(event)
                event.counterparty = CPT_PENDLE
                if direction == 'mint':
                    event.event_type = HistoryEventType.DEPOSIT
                    event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                    event.notes = f'Deposit {event.amount} {token_out.symbol} to Pendle'
                else:
                    event.event_type = HistoryEventType.SPEND
                    event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
                    event.notes = f'Return {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} to Pendle'  # noqa: E501

            elif (
                    # Pendle emits one RECEIVE per output token (SY, PT, YT),
                    # each with the same amount.
                    event.amount == amount_in and
                    (event.address == ZERO_ADDRESS or event.asset == token_in) and
                    event.event_type in (HistoryEventType.RECEIVE, HistoryEventType.TRADE) and
                    event.event_subtype in (HistoryEventSubType.NONE, HistoryEventSubType.RECEIVE)
            ):
                in_events.append(event)
                event.counterparty = CPT_PENDLE
                if direction == 'mint':
                    event.event_type = HistoryEventType.RECEIVE
                    event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                    event.notes = f'Receive {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} from depositing into Pendle'  # noqa: E501
                else:
                    event.event_type = HistoryEventType.WITHDRAWAL
                    event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
                    if direction == 'exit':
                        event.notes = f'Withdraw {event.amount} {token_in.symbol} from a Pendle pool'  # noqa: E501
                    else:
                        event.notes = f'Withdraw {event.amount} {token_in.symbol} from Pendle'

        if len(in_events) == 0 or len(out_events) == 0:
            log.error(f'Could not retrieve either out events or in events in pendle {direction} transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        # RedeemPyToToken indexes the YT. At maturity the wallet returns only PT,
        # which the YT contract burns even if the wallet acquired it outside Pendle.
        if (
            context.tx_log.topics[0] == REDEEM_PT_YT_TO_TOKEN_TOPIC and
            len(out_events) == len(in_events) == 1 and
            (spend := out_events[0]).address == token_out_address and
            spend.asset != token_out and spend.asset.is_evm_token() and
            (pt := spend.asset.resolve_to_evm_token()).protocol is None and
            pt.symbol.startswith('PT-') and any(
                entry.address == pt.evm_address and
                entry.log_index < context.tx_log.log_index and
                entry.topics == [ERC20_OR_ERC721_TRANSFER, context.tx_log.topics[3], bytes(32)] and
                entry.data == context.tx_log.data[32:64]
                for entry in context.all_logs
            )
        ):
            GlobalDBHandler.set_tokens_protocol_if_missing(tokens=[pt], new_protocol=CPT_PENDLE)

        maybe_reshuffle_events(
            ordered_events=out_events + in_events,
            events_list=context.decoded_events,
        )
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_mint_sy_pt_yt_from_token(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decodes Pendle deposits where an underlying token is converted into SY, PT, or YT."""
        return self._decode_sy_pt_yt_events(
            context=context,
            direction='mint',
            input_token_log_idx=3,
            output_token_log_idx=2,
        )

    def _decode_redeem_sy_pt_yt_to_token(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decodes Pendle redemptions where SY, PT, or YT are converted back to the underlying token."""  # noqa: E501
        return self._decode_sy_pt_yt_events(
            context=context,
            direction='redeem',
            input_token_log_idx=2,
            output_token_log_idx=3,
        )

    def _decode_exit_post_exp_to_token(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decodes Pendle pool exits after maturity are redeemed for the underlying asset."""
        return self._decode_sy_pt_yt_events(
            context=context,
            direction='exit',
            input_token_log_idx=3,
            output_token_log_idx=2,
        )

    def _decode_claim_rewards(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] != REDEEM_REWARDS_TOPIC:
            return DEFAULT_EVM_DECODING_OUTPUT

        matched_transfer_events = [
            event for event in context.decoded_events if (
                event.address == context.tx_log.address and
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE
            )
        ]
        raw_rewards_amounts: list[int] = []
        rewards_data_offset = int.from_bytes(context.tx_log.data[:32])
        if rewards_data_offset + 32 <= len(context.tx_log.data):
            rewards_length = int.from_bytes(
                context.tx_log.data[rewards_data_offset:rewards_data_offset + 32],
            )
            raw_rewards_amounts = [
                int.from_bytes(context.tx_log.data[start:start + 32])
                for idx in range(rewards_length)
                if (start := rewards_data_offset + 32 + idx * 32) + 32 <= len(context.tx_log.data)
            ]

        matched_event_indices: set[int] = set()
        unmatched_amounts = raw_rewards_amounts.copy()
        for raw_reward_amount in raw_rewards_amounts:
            for idx, event in enumerate(context.decoded_events):
                if idx in matched_event_indices:
                    continue

                if (
                        event.address == context.tx_log.address and
                        event.event_type == HistoryEventType.RECEIVE and
                        event.event_subtype == HistoryEventSubType.NONE and
                        asset_raw_value(
                            asset=(crypto_asset := event.asset.resolve_to_crypto_asset()),
                            amount=event.amount,
                        ) == raw_reward_amount
                ):
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.RECEIVE
                    event.event_subtype = HistoryEventSubType.REWARD
                    event.notes = f'Claim {event.amount} {crypto_asset.symbol} reward from Pendle'
                    matched_event_indices.add(idx)
                    unmatched_amounts.remove(raw_reward_amount)
                    break

        pending_transforms = len(unmatched_amounts)
        if len(raw_rewards_amounts) == 0 and len(matched_transfer_events) == 0:
            pending_transforms = 1

        for _ in range(pending_transforms):
            context.action_items.append(ActionItem(
                action='transform',
                from_event_type=HistoryEventType.RECEIVE,
                from_event_subtype=HistoryEventSubType.NONE,
                location_label=context.transaction.from_address,
                to_event_type=HistoryEventType.RECEIVE,
                to_event_subtype=HistoryEventSubType.REWARD,
                to_notes='Claim {amount} {symbol} reward from Pendle',
                to_counterparty=CPT_PENDLE,
                to_address=context.tx_log.address,
            ))

        # Some pendle markets emit empty reward arrays while still transferring rewards.
        # In that case, classify plain receives from the emitting pool as rewards.
        if len(raw_rewards_amounts) == 0 and len(matched_transfer_events) != 0:
            for event in context.decoded_events:
                if (
                        event.address == context.tx_log.address and
                        event.event_type == HistoryEventType.RECEIVE and
                        event.event_subtype == HistoryEventSubType.NONE
                ):
                    crypto_asset = event.asset.resolve_to_crypto_asset()
                    event.counterparty = CPT_PENDLE
                    event.event_type = HistoryEventType.RECEIVE
                    event.event_subtype = HistoryEventSubType.REWARD
                    event.notes = f'Claim {event.amount} {crypto_asset.symbol} reward from Pendle'

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_claim_rewards_by_topic(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        if tx_log.address in self.pools:
            return DEFAULT_EVM_DECODING_OUTPUT  # already handled via addresses_to_decoders

        return self._decode_claim_rewards(DecoderContext(
            tx_log=tx_log,
            transaction=transaction,
            decoded_events=decoded_events,
            action_items=action_items,
            all_logs=all_logs,
        ))

    def _decode_redeem_interests(self, context: DecoderContext) -> EvmDecodingOutput:
        """Collapse a matching pair of SY transfers only when redeeming interest."""
        if (
                len(context.tx_log.topics) != 4 or
                context.tx_log.topics[0] != REDEEM_TOPIC or
                len(context.tx_log.topics[2]) != 32 or
                len(context.tx_log.topics[3]) != 32 or
                len(context.tx_log.data) != 64
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        receiver = bytes_to_address(context.tx_log.topics[2])
        sy_amount = asset_normalized_value(
            asset=(sy_token := self.base.get_or_create_evm_token(
                address=context.tx_log.address,
                protocol=CPT_PENDLE,
            )),
            amount=int.from_bytes(context.tx_log.data[:32]),
        )
        amount_out = asset_normalized_value(
            asset=(token_out := self.base.get_token_or_native(bytes_to_address(context.tx_log.topics[3]))),  # noqa: E501
            amount=int.from_bytes(context.tx_log.data[32:]),
        )
        sy_in, sy_out, payouts = [], [], []
        for event in context.decoded_events:
            if event.location_label != receiver or event.event_subtype != HistoryEventSubType.NONE:
                continue

            if event.asset == sy_token and event.amount == sy_amount:
                if event.event_type == HistoryEventType.RECEIVE:
                    sy_in.append(event)
                elif event.event_type == HistoryEventType.SPEND:
                    sy_out.append(event)
            elif (
                    event.asset == token_out and
                    event.amount == amount_out and
                    event.event_type == HistoryEventType.RECEIVE
            ):
                payouts.append(event)

        # Router exits also emit Redeem. Leave their transfers intact for the later router log.
        if len(sy_in) != 1 or len(sy_out) != 1 or len(payouts) != 1:
            return DEFAULT_EVM_DECODING_OUTPUT

        # A same-size SY receipt can precede an ordinary router exit. The yield token
        # paying the interest must also emit the matching claim before this redemption.
        if (
            sy_out[0].address not in (sy_token.evm_address, ZERO_ADDRESS) and
            sy_out[0].address not in PENDLE_ROUTER_ADDRESSES
        ) or not any(
            log_entry.address == sy_in[0].address and
            log_entry.log_index < context.tx_log.log_index and
            log_entry.topics == [REDEEM_INTEREST_TOPIC, context.tx_log.topics[2]] and
            log_entry.data == context.tx_log.data[:32]
            for log_entry in context.all_logs
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        context.decoded_events.remove(sy_in[0])
        context.decoded_events.remove(sy_out[0])
        payout = payouts[0]
        payout.counterparty = CPT_PENDLE
        payout.event_type = HistoryEventType.WITHDRAWAL
        payout.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        payout.notes = f'Withdraw {payout.amount} {token_out.symbol} from Pendle'
        return DEFAULT_EVM_DECODING_OUTPUT

    def reload_data(self) -> Mapping[ChecksumEvmAddress, tuple[Any, ...]] | None:
        chain_id_str = str(self.node_inquirer.chain_id.serialize())
        if should_update_protocol_cache(
                userdb=self.base.database,
                cache_key=CacheType.PENDLE_POOLS,
                args=(chain_id_str,),
        ) or should_update_protocol_cache(
            userdb=self.base.database,
            cache_key=CacheType.PENDLE_SY_TOKENS,
            args=(chain_id_str,),
        ):
            query_pendle_markets(self.node_inquirer.chain_id)
        elif (
            len(self.pools) != 0 and
            len(self.sy_tokens) != 0 and
            (current_state := GlobalDBHandler().get_change_state()) is not None and
            self._loaded_globaldb_state == current_state
        ):
            return None  # we didn't update the globaldb cache, and we have the data already

        pre_read_state = GlobalDBHandler().get_change_state()
        with GlobalDBHandler().conn.read_ctx() as cursor:
            self.pools = set(globaldb_get_general_cache_values(  # type: ignore[arg-type]  # addresses are always checksummed
                cursor=cursor,
                key_parts=(CacheType.PENDLE_POOLS, chain_id_str),
            ))
            self.sy_tokens = set(globaldb_get_general_cache_values(  # type: ignore[arg-type]  # addresses are always checksummed
                cursor=cursor,
                key_parts=(CacheType.PENDLE_SY_TOKENS, chain_id_str),
            ))

        self._loaded_globaldb_state = (
            pre_read_state if pre_read_state == GlobalDBHandler().get_change_state() else None
        )
        return self.addresses_to_decoders()

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return ({
            **dict.fromkeys(PENDLE_ROUTER_ADDRESSES, (self._decode_pendle_events,)),
            PENDLE_SWAP_ADDRESS: (self._decode_pendle_swap,),
        } | dict.fromkeys(self.pools, (self._decode_claim_rewards,))
        | dict.fromkeys(self.sy_tokens, (self._decode_redeem_interests,)))

    def decoding_rules(self) -> list[Callable]:
        # Some old/expired pendle markets are missing from our cached pool mappings
        # (api does not return them)
        # Keep reward decoding resilient by also checking RedeemRewards by topic.
        return [self._decode_claim_rewards_by_topic]

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_PENDLE,
            label='Pendle Finance',
            image='pendle_light.svg',
            darkmode_image='pendle_dark.svg',
        ),)
