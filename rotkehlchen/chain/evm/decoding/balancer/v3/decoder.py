import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from eth_abi import decode as decode_abi

from rotkehlchen.assets.utils import asset_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.constants import (
    DEPOSIT_TOPIC,
    DEPOSIT_TOPIC_V2,
    WITHDRAW_TOPIC_V2,
    WITHDRAW_TOPIC_V3,
    ZERO_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import (
    read_balancer_pools_and_gauges_from_cache,
)
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    BALANCER_CACHE_TYPE_MAPPING,
    BALANCER_LABEL,
    BALANCER_VERSION_MAPPING,
    CPT_BALANCER_V3,
    ERC4626_CONVERT_ABI,
    BalancerCounterparty,
)
from rotkehlchen.chain.evm.decoding.balancer.decoder import BalancerCommonDecoder
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    FAILED_ENRICHMENT_OUTPUT,
    ActionItem,
    DecoderContext,
    EnricherContext,
    EvmDecodingOutput,
    TransferEnrichmentOutput,
)
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.utils.misc import address_to_bytes32, bytes_to_address

from .constants import (
    BALANCER_V3_POOL_ABI,
    BUFFER_UNWRAP_TOPIC,
    BUFFER_WRAP_TOPIC,
    CPT_BALANCER_SWAP_V3,
    LIQUIDITY_ADDED_TOPIC,
    LIQUIDITY_AMOUNT_TOLERANCE,
    LIQUIDITY_REMOVED_TOPIC,
    SWAP_TOPIC,
    VAULT_ADDRESS,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class Balancerv3CommonDecoder(BalancerCommonDecoder):

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            counterparty: BalancerCounterparty = CPT_BALANCER_V3,
            swap_counterparty: str = CPT_BALANCER_SWAP_V3,
    ) -> None:
        self.swap_counterparty = swap_counterparty
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            counterparty=counterparty,
            read_fn=lambda chain_id: read_balancer_pools_and_gauges_from_cache(
                version=BALANCER_VERSION_MAPPING[counterparty],
                chain_id=chain_id,
                cache_type=BALANCER_CACHE_TYPE_MAPPING[counterparty],
            ),
        )

    def _decode_pool_events(self, context: DecoderContext) -> EvmDecodingOutput:
        # no-op implementation of abstract method from ReloadablePoolsAndGaugesDecoderMixin.
        # balancer v3 pool deposits and withdrawals are handled by _decode_liquidity_event.
        return DEFAULT_EVM_DECODING_OUTPUT

    def _maybe_enrich_gauge_claim_reward(
            self,
            context: EnricherContext,
    ) -> TransferEnrichmentOutput:
        if (
            context.event.address not in self.gauges or
            context.event.event_type != HistoryEventType.RECEIVE or
            context.event.event_subtype != HistoryEventSubType.NONE
        ):
            return FAILED_ENRICHMENT_OUTPUT

        for tx_log in context.all_logs:
            if (
                tx_log.address in self.gauges and
                tx_log.topics[0] in (DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2)
            ):
                return FAILED_ENRICHMENT_OUTPUT

            if (
                tx_log.address == VAULT_ADDRESS and
                tx_log.topics[0] in (LIQUIDITY_ADDED_TOPIC, LIQUIDITY_REMOVED_TOPIC, SWAP_TOPIC)
            ):
                return FAILED_ENRICHMENT_OUTPUT

        context.event.event_subtype = HistoryEventSubType.REWARD
        context.event.counterparty = self.counterparty
        context.event.notes = (
            f'Claim {context.event.amount} {context.token.symbol} from a {self.counterparty} gauge'
        )
        return TransferEnrichmentOutput(matched_counterparty=self.counterparty)

    def _liquidity_transfer(
            self,
            context: DecoderContext,
            wrapper: ChecksumEvmAddress,
            shares: int,
            owner: str | None,
    ) -> tuple[ChecksumEvmAddress, int] | None:
        """Return the direct pool payment or the provider's actual buffer transfer.
        A matching conversion without a verifiable payment leaves the operation incomplete.
        """
        if (
            len(context.tx_log.topics) < 3 or len(context.tx_log.topics[2]) != 32 or
            bytes_to_address(context.tx_log.topics[2]) != owner
        ):
            return wrapper, shares

        joining = context.tx_log.topics[0] == LIQUIDITY_ADDED_TOPIC
        topic = BUFFER_WRAP_TOPIC if joining else BUFFER_UNWRAP_TOPIC
        conversion = None
        for entry in reversed(context.all_logs) if joining else context.all_logs:
            if (
                entry.address != VAULT_ADDRESS or not entry.topics or
                (entry.log_index >= context.tx_log.log_index if joining else
                 entry.log_index <= context.tx_log.log_index)
            ):
                continue
            if entry.topics[0] in (LIQUIDITY_ADDED_TOPIC, LIQUIDITY_REMOVED_TOPIC):
                break  # Other liquidity operations can have identical share amounts.
            if (
                entry.topics[0] != topic or len(entry.topics) != 2 or
                len(entry.topics[1]) != 32 or len(entry.data) != 96 or
                bytes_to_address(entry.topics[1]) != wrapper
            ):
                continue

            raw_in, raw_out = int.from_bytes(entry.data[:32]), int.from_bytes(entry.data[32:64])
            if (raw_out if joining else raw_in) != shares:
                continue
            if conversion is not None:
                return None  # Two conversions can supply the same number of shares.
            conversion = (raw_in if joining else raw_out, entry)

        if conversion is None:
            return wrapper, shares
        if conversion[0] == 0:
            return None

        amount, conversion_log = conversion
        conversion_index = conversion_log.log_index

        vault = address_to_bytes32(VAULT_ADDRESS)
        wrapper_topics = (
            [DEPOSIT_TOPIC, vault, vault] if joining else
            [WITHDRAW_TOPIC_V3, vault, vault, vault]
        )
        # The vault calls the wrapper before emitting Wrap or Unwrap. A conversion
        # funded entirely by the buffer has no corresponding wrapper event.
        previous = max((
            entry.log_index for entry in context.all_logs if
            entry.log_index < conversion_index and entry.address == VAULT_ADDRESS and
            entry.topics and entry.topics[0] in (
                BUFFER_WRAP_TOPIC, BUFFER_UNWRAP_TOPIC, LIQUIDITY_ADDED_TOPIC,
                LIQUIDITY_REMOVED_TOPIC, SWAP_TOPIC,
            )
        ), default=-1)
        movements = [
            entry.data[:32] for entry in context.all_logs if
            previous < entry.log_index < conversion_index and
            entry.address == wrapper and entry.topics == wrapper_topics and len(entry.data) == 64
        ]
        if len(movements) > 1 or (movements and movements[0] == bytes(32)):
            return None

        transfers = [
            entry for entry in context.all_logs if
            len(entry.topics) == 3 and entry.topics[0] == ERC20_OR_ERC721_TRANSFER and
            len(entry.data) == 32
        ]
        if movements:
            # A lending market can pay the vault directly on an ERC4626 withdrawal.
            underlying = {
                entry.address for entry in transfers if
                previous < entry.log_index < conversion_index and entry.data == movements[0] and (
                    entry.topics[1:] == [vault, address_to_bytes32(wrapper)] if joining else
                    entry.topics[2] == vault and entry.topics[1] != context.tx_log.topics[2]
                )
            }
            if len(underlying) != 1:
                return None

            token = underlying.pop()
        else:
            # PackedTokenBalance stores wrapped shares above the underlying balance.
            # A buffer-only exchange retains the full input on the corresponding side.
            balances = conversion_log.data[64:]
            if int.from_bytes(balances[16:] if joining else balances[:16]) < (
                amount if joining else shares
            ):
                return None

            token = deserialize_evm_address(self.node_inquirer.call_contract(
                contract_address=wrapper, abi=ERC4626_CONVERT_ABI, method_name='asset',
            ))

        # An action item cannot distinguish two wallet transfers of the same token and amount.
        matches = [
            entry for entry in transfers if
            entry.address == token and int.from_bytes(entry.data) == amount and
            entry.topics[1 if joining else 2] == context.tx_log.topics[2]
        ]
        if len(matches) != 1 or matches[0].topics[2 if joining else 1] != vault:
            return None

        # A router can settle a join either before or after LiquidityAdded. The
        # transfer must still belong to this operation.
        start, end = sorted((context.tx_log.log_index, matches[0].log_index))
        if (not joining and matches[0].log_index <= conversion_index) or any(
            start < entry.log_index < end and entry.address == VAULT_ADDRESS and entry.topics and
            entry.topics[0] in (LIQUIDITY_ADDED_TOPIC, LIQUIDITY_REMOVED_TOPIC)
            for entry in context.all_logs
        ):
            return None

        return token, amount

    def _decode_liquidity_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode liquidity events (inflow & outflow) for Balancer V3 pools."""
        if context.tx_log.topics[0] not in (LIQUIDITY_ADDED_TOPIC, LIQUIDITY_REMOVED_TOPIC):
            return DEFAULT_EVM_DECODING_OUTPUT

        if context.tx_log.topics[0] == LIQUIDITY_ADDED_TOPIC:
            pool_token_event_type = HistoryEventType.RECEIVE
            pool_token_event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
            pool_token_notes_template = f'Receive {{amount}} {{symbol}} from a {self.protocol_label} pool'  # noqa: E501
            from_event_type = HistoryEventType.SPEND
            to_event_type = HistoryEventType.DEPOSIT
            to_event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            to_notes_template = f'Deposit {{amount}} {{symbol}} to a {self.protocol_label} pool'
        else:  # LIQUIDITY_REMOVED_TOPIC
            pool_token_event_type = HistoryEventType.SPEND
            pool_token_event_subtype = HistoryEventSubType.RETURN_WRAPPED
            pool_token_notes_template = f'Return {{amount}} {{symbol}} to a {self.protocol_label} pool'  # noqa: E501
            from_event_type = HistoryEventType.RECEIVE
            to_event_type = HistoryEventType.WITHDRAWAL
            to_event_subtype = HistoryEventSubType.REDEEM_WRAPPED
            to_notes_template = f'Withdraw {{amount}} {{symbol}} from a {self.protocol_label} pool'

        pool_tokens = self.node_inquirer.call_contract(
            contract_address=(lp_token_address := bytes_to_address(context.tx_log.topics[1])),
            method_name='getTokens',
            abi=BALANCER_V3_POOL_ABI,
        )
        lp_token_identifier = evm_address_to_identifier(
            address=lp_token_address,
            chain_id=self.node_inquirer.chain_id,
        )
        # The vault mints or burns immediately before the liquidity log. An earlier
        # unclassified receipt may belong to a different operation in the same batch.
        for pool_event in reversed(context.decoded_events):
            if (
                pool_event.event_type == pool_token_event_type and
                pool_event.event_subtype == HistoryEventSubType.NONE and
                pool_event.address == ZERO_ADDRESS and
                pool_event.asset == lp_token_identifier
            ):
                break
        else:
            log.error(f'Failed to find balancer v3 pool token event in transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        # Resolve all payments before editing events. A failed asset query on a later
        # leg must not leave the receipt paired with only part of the deposit.
        owner = pool_event.location_label
        incomplete = False
        payments = []
        amounts = decode_abi(  # totalSupply, amounts, swapFeeAmountsRaw
            types=['uint256', 'uint256[]', 'uint256[]'],
            data=context.tx_log.data,
        )[1]
        for token_address, pool_amount in zip(pool_tokens, amounts, strict=False):
            if pool_amount == 0:
                continue

            # Discover the registered pool asset even if the wallet transfers its underlying.
            token = self.base.get_or_create_evm_asset(address := deserialize_evm_address(token_address))  # noqa: E501
            if (payment := self._liquidity_transfer(
                context, address, pool_amount, owner,
            )) is None:
                incomplete = True
                continue

            if (is_buffered := payment[0] != address):
                token = self.base.get_or_create_evm_asset(payment[0])
            payments.append((token, asset_normalized_value(payment[1], token), is_buffered))

        pool_event.event_subtype = pool_token_event_subtype
        pool_event.counterparty = self.counterparty
        pool_event.notes = pool_token_notes_template.format(
            amount=pool_event.amount,
            symbol=pool_event.asset.resolve_to_asset_with_symbol().symbol,
        )
        if incomplete:
            pool_event.extra_data = (pool_event.extra_data or {}) | {
                LP_OPERATION_EXTRA_DATA_KEY: {'incomplete': True},
            }

        action_items = []
        for token, amount, is_buffered in payments:
            # The deposit/withdrawal transfer may have been decoded before the
            # liquidity event (e.g. joins through the BatchRouter emit the token
            # transfer first). Transform it in place if already present, otherwise
            # queue an ActionItem for the transfer decoder.
            transformed = False
            for event in context.decoded_events:
                if (
                    event.event_type == from_event_type and
                    event.event_subtype == HistoryEventSubType.NONE and
                    (not is_buffered or (
                        event.address == VAULT_ADDRESS and
                        event.location_label == owner and
                        event.amount == amount
                    )) and
                    # pool exit fees may leave the received transfer a few wei short
                    abs(event.amount - amount) < LIQUIDITY_AMOUNT_TOLERANCE and
                    (
                        event.asset == token or
                        (token == self.node_inquirer.wrapped_native_token and event.asset == self.node_inquirer.native_token)  # noqa: E501
                    )
                ):
                    event.event_type = to_event_type
                    event.counterparty = self.counterparty
                    event.event_subtype = to_event_subtype
                    event.notes = to_notes_template.format(
                        amount=event.amount,
                        symbol=event.asset.resolve_to_asset_with_symbol().symbol,
                    )
                    transformed = True
                    break

            if transformed is True:
                continue

            action_items.append(ActionItem(
                action='transform',
                from_event_type=from_event_type,
                from_event_subtype=HistoryEventSubType.NONE,
                amount=amount,
                asset=token,
                location_label=owner if is_buffered else None,
                to_event_type=to_event_type,
                to_event_subtype=to_event_subtype,
                to_notes=to_notes_template.format(amount=amount, symbol=token.symbol),
                to_counterparty=self.counterparty,
            ))

        return EvmDecodingOutput(action_items=action_items, matched_counterparty=self.counterparty)

    def _decode_swap_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Identifies swap events and marks them for later processing."""
        return EvmDecodingOutput(matched_counterparty=self.swap_counterparty)

    def _order_lp_events(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Order liquidity provision events for proper display."""
        deposit_events, receive_events, return_events, withdrawal_events = [], [], [], []
        for event in decoded_events:
            if event.counterparty != self.counterparty:
                continue

            if event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED:
                deposit_events.append(event)
            elif event.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED:
                receive_events.append(event)
            elif event.event_subtype == HistoryEventSubType.RETURN_WRAPPED:
                return_events.append(event)
            elif event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED:
                withdrawal_events.append(event)

        # For LP addition: deposit events first, then receive wrapped
        # For LP removal: return wrapped first, then withdrawal events
        maybe_reshuffle_events(
            ordered_events=deposit_events + receive_events + return_events + withdrawal_events,
            events_list=decoded_events,
        )
        return decoded_events

    def _process_swap_events(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Process Balancer v3 swap events into consolidated trade events."""
        in_assets, out_assets = set(), set()
        for tx_log in all_logs:
            if tx_log.topics[0] != SWAP_TOPIC:
                continue

            # Track assets, not per-log amounts, to account for wrapping/unwrapping around swaps.
            if (token_out := self.base.get_or_create_evm_asset(bytes_to_address(tx_log.topics[2]))) == self.node_inquirer.wrapped_native_token:  # noqa: E501
                out_assets.add(self.node_inquirer.native_token)
            if (token_in := self.base.get_or_create_evm_asset(bytes_to_address(tx_log.topics[3]))) == self.node_inquirer.wrapped_native_token:  # noqa: E501
                in_assets.add(self.node_inquirer.native_token)

            in_assets.add(token_in)
            out_assets.add(token_out)

        # collect amounts, find events to transform, and identify duplicates
        out_amounts: defaultdict[Asset, FVal] = defaultdict(lambda: ZERO)
        in_amounts: defaultdict[Asset, FVal] = defaultdict(lambda: ZERO)
        processed_tokens, in_event, out_event, events_to_remove = set(), None, None, []
        for event in decoded_events:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset in out_assets
            ):  # accumulate amounts and keep one event to transform
                out_amounts[event.asset] += event.amount
                if event.asset in processed_tokens:
                    events_to_remove.append(event)
                else:
                    out_event = event
                    processed_tokens.add(event.asset)

            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset in in_assets
            ):  # accumulate amounts and keep one event to transform
                in_amounts[event.asset] += event.amount
                if event.asset in processed_tokens:
                    events_to_remove.append(event)
                else:
                    in_event = event
                    processed_tokens.add(event.asset)

        if not (in_event and out_event):
            # A router can settle outside the Vault, so check only after matching both assets.
            if any(self._is_vault_transfer(event, VAULT_ADDRESS) for event in decoded_events):
                log.error(
                    'Failed to find in/out event for balancer v3 swap in transaction %s',
                    transaction,
                )
            return decoded_events

        out_event.amount = out_amounts[out_event.asset]
        in_event.amount = in_amounts[in_event.asset]
        for event in events_to_remove:
            decoded_events.remove(event)

        self._finalize_swap_events(
            decoded_events=decoded_events,
            spend_event=out_event,
            receive_event=in_event,
        )
        return decoded_events

    def _decode_vault_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] in (LIQUIDITY_ADDED_TOPIC, LIQUIDITY_REMOVED_TOPIC):
            return self._decode_liquidity_event(context)
        elif context.tx_log.topics[0] == SWAP_TOPIC:
            return self._decode_swap_event(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return super().addresses_to_decoders() | {
            VAULT_ADDRESS: (self._decode_vault_events,),
        }

    def enricher_rules(self) -> list[Callable]:
        return [self._maybe_enrich_gauge_claim_reward]

    def post_decoding_rules(self) -> dict[str, list[tuple[int, Callable]]]:
        return {
            self.counterparty: [(0, self._order_lp_events)],
            self.swap_counterparty: [(0, self._process_swap_events)],
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_BALANCER_V3,
            label=BALANCER_LABEL,
            image='balancer.svg',
        ),)
