import logging
from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.asset import UnderlyingToken
from rotkehlchen.assets.utils import get_or_create_evm_token, token_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.utils import should_update_protocol_cache
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER, REWARD_CLAIMED
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface, ReloadableDecoderMixin
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.decoding.utils import get_address_to_address_dict_from_cache
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.chain.evm.decoding.weth.decoder import WETH_WITHDRAW_TOPIC
from rotkehlchen.chain.evm.token_query_failures import (
    has_malformed_token_query,
    is_token_query_deferring,
    record_malformed_token_query,
    record_token_query_failure,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.timing import ETH_PROTOCOLS_CACHE_REFRESH
from rotkehlchen.errors.cause import TRANSIENT_FAILURE_CAUSES, FailureCause
from rotkehlchen.errors.misc import NotERC20Conformant, NotERC721Conformant, RemoteError
from rotkehlchen.globaldb.cache import globaldb_get_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, ChecksumEvmAddress, EvmTransaction, TokenKind
from rotkehlchen.utils.misc import address_to_bytes32, bytes_to_address, ts_now

from .constants import ACCRUE_INTEREST_V1, ACCRUE_INTEREST_V2, CPT_MORPHO
from .utils import query_morpho_reward_distributors, query_morpho_vault_asset

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _accrual_is_v2(tx_log: EvmTxReceiptLog) -> bool | None:
    """Return the vault generation flag, or None for a non-Morpho log shape."""
    if len(tx_log.topics) == 1:
        if tx_log.topics[0] == ACCRUE_INTEREST_V1 and len(tx_log.data) == 64:
            return False
        if tx_log.topics[0] == ACCRUE_INTEREST_V2 and len(tx_log.data) == 128:
            return True

    return None


class MorphoCommonDecoder(EvmDecoderInterface, ReloadableDecoderMixin):

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
            bundlers: set[ChecksumEvmAddress],
            adapters: set[ChecksumEvmAddress],
    ) -> None:
        """Initialize the Morpho common decoder.
        For bundler and adapter addresses on each chain see
        https://docs.morpho.org/developers/contracts/addresses/
        """
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        self.cached_vaults: dict[ChecksumEvmAddress, ChecksumEvmAddress] = {}
        self.vault_checks: dict[ChecksumEvmAddress, ChecksumEvmAddress] = {}
        # A negative result only rules out the factories of the checked generation.
        self.rejected_vaults: set[tuple[ChecksumEvmAddress, bool]] = set()
        self.bundlers = bundlers
        self.adapters = adapters
        self.rewards_distributors: list[ChecksumEvmAddress] | None = None
        self.empty_rewards_until = 0

    def reload_data(self) -> Mapping[ChecksumEvmAddress, tuple[Any, ...]] | None:
        """Refresh reward distributors and preserve vaults cached before GraphQL retirement."""
        if ts_now() < self.empty_rewards_until:
            return None

        updated = should_update_protocol_cache(
            userdb=self.base.database,
            cache_key=CacheType.MORPHO_REWARD_DISTRIBUTORS,
            args=(str(self.node_inquirer.chain_id),),
        ) and query_morpho_reward_distributors(chain_id=self.node_inquirer.chain_id)
        if self.rewards_distributors is None:
            self.cached_vaults = get_address_to_address_dict_from_cache(
                cache_type=CacheType.MORPHO_VAULTS,
                chain_id=self.node_inquirer.chain_id,
                description='Morpho vault',
            )
        elif not updated:
            return None

        with GlobalDBHandler().conn.read_ctx() as cursor:
            self.rewards_distributors = [
                string_to_evm_address(address) for address in globaldb_get_general_cache_values(
                    cursor=cursor,
                    key_parts=(
                        CacheType.MORPHO_REWARD_DISTRIBUTORS,
                        str(self.node_inquirer.chain_id),
                    ),
                )
            ]

        if updated and len(self.rewards_distributors) == 0:
            # An empty general cache has no row to carry its refresh timestamp.
            self.empty_rewards_until = ts_now() + ETH_PROTOCOLS_CACHE_REFRESH

        return self.addresses_to_decoders()

    def _get_vault_event_tokens_and_amounts(
            self,
            context: DecoderContext,
    ) -> tuple[EvmToken, EvmToken, FVal, FVal] | None:
        """Get the vault token, underlying token, and the corresponding amounts.
        Returns the tokens and amounts in a tuple or None on error."""
        try:
            vault_token = self.base.get_or_create_evm_token(address=context.tx_log.address)
            if len(vault_token.underlying_tokens) == 0:
                return None

            underlying_token = self.base.get_or_create_evm_token(
                address=vault_token.underlying_tokens[0].address,
            )
        except (NotERC20Conformant, NotERC721Conformant) as e:
            log.error(f'Failed to get tokens for Morpho vault {context.tx_log.address} due to {e!s}')  # noqa: E501
            return None

        assets_amount = token_normalized_value(
            token_amount=int.from_bytes(context.tx_log.data[0:32]),
            token=underlying_token,
        )
        shares_amount = token_normalized_value(
            token_amount=int.from_bytes(context.tx_log.data[32:64]),
            token=vault_token,
        )

        return vault_token, underlying_token, shares_amount, assets_amount

    def _decode_deposit(
            self,
            context: DecoderContext,
            sender: ChecksumEvmAddress | None,
            owner: ChecksumEvmAddress,
    ) -> tuple[list[EvmEvent], EvmEvent | None]:
        """Decode events associated with a deposit.
        Returns out_events and in_event in a tuple to be used for reordering."""
        if (tokens_and_amounts := self._get_vault_event_tokens_and_amounts(context)) is None:
            log.error(f'Failed to find tokens and amounts for Morpho vault deposit transaction {context.transaction}')  # noqa: E501
            return [], None

        vault_token, underlying_token, shares_amount, assets_amount = tokens_and_amounts
        spend_events: list[EvmEvent] = []
        spent_amount, receive_event = ZERO, None
        target = bytes_to_address(context.tx_log.topics[1])
        if target == sender:
            target = context.tx_log.address
        mixed = sender is None and underlying_token == self.node_inquirer.wrapped_native_token
        # The transfer closest to the mint funds it. A native bundle may combine ETH and WETH.
        for event in (context.decoded_events if mixed else reversed(context.decoded_events)):
            if (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.location_label == (sender or owner) and
                (event.address == target or (mixed and event.address in self.bundlers)) and
                (
                    (mixed and event.asset in (underlying_token, self.node_inquirer.native_token))
                    or (
                        len(spend_events) == 0 and event.asset == underlying_token and
                        event.amount == assets_amount
                    )
                )
            ):
                event.event_type = HistoryEventType.DEPOSIT
                event.event_subtype = HistoryEventSubType.DEPOSIT_FOR_WRAPPED
                event.notes = f'Deposit {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} in a Morpho vault'  # noqa: E501
                event.counterparty = CPT_MORPHO
                event.extra_data = {'vault': vault_token.evm_address}  # Used when querying balances  # noqa: E501
                spend_events.append(event)
                spent_amount += event.amount
            elif (
                receive_event is None and
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.address == ZERO_ADDRESS and
                event.location_label == owner and
                event.asset == vault_token and
                event.amount == shares_amount
            ):
                event.event_subtype = HistoryEventSubType.RECEIVE_WRAPPED
                event.notes = f'Receive {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} after deposit in a Morpho vault'  # noqa: E501
                event.counterparty = CPT_MORPHO
                receive_event = event

            if not mixed and len(spend_events) != 0 and receive_event is not None:
                return spend_events, receive_event

        if (
            sender is None and receive_event is not None and
            (len(spend_events) == 0 or (mixed and spent_amount < assets_amount))
        ):  # Create a deposit event for funds moved from another vault if the spend events don't cover the deposited amount.  # noqa: E501
            if (
                len(spend_events) == 0 and
                mixed and
                any(
                    event.event_type == HistoryEventType.DEPOSIT and
                    event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED and
                    event.counterparty == CPT_MORPHO and
                    event.location_label == receive_event.location_label
                    for event in context.decoded_events
                )
            ):
                return [], receive_event

            deposit_event = self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=underlying_token,
                amount=(amount := assets_amount - spent_amount),
                location_label=receive_event.location_label,
                notes=f'Deposit {amount} {underlying_token.symbol} in a Morpho vault',
                counterparty=CPT_MORPHO,
                address=vault_token.evm_address,
                extra_data={'vault': vault_token.evm_address},  # Used when querying balances
            )
            context.decoded_events.append(deposit_event)
            spend_events.append(deposit_event)

        return spend_events, receive_event

    def _decode_withdraw(
            self,
            context: DecoderContext,
            receiver: ChecksumEvmAddress | None,
            owner: ChecksumEvmAddress,
    ) -> tuple[EvmEvent | None, EvmEvent | None]:
        """Decode events associated with a withdrawal.
        Returns out_event and in_event in a tuple to be used for reordering."""
        if (tokens_and_amounts := self._get_vault_event_tokens_and_amounts(context)) is None:
            log.error(f'Failed to find tokens and amounts for Morpho vault withdrawal transaction {context.transaction}')  # noqa: E501
            return None, None

        vault_token, underlying_token, shares_amount, assets_amount = tokens_and_amounts
        spend_event, receive_event = None, None
        target = bytes_to_address(context.tx_log.topics[2])
        for event in reversed(context.decoded_events):
            if (
                spend_event is None and
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype == HistoryEventSubType.NONE and
                event.address == ZERO_ADDRESS and
                event.location_label == owner and
                event.asset == vault_token and
                event.amount == shares_amount
            ):
                event.event_subtype = HistoryEventSubType.RETURN_WRAPPED
                event.notes = f'Return {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} to a Morpho vault'  # noqa: E501
                event.counterparty = CPT_MORPHO
                spend_event = event
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                receive_event is None and
                event.location_label == (receiver or owner) and (
                    (receiver is None and event.address == target) or
                    (receiver == target and event.address == context.tx_log.address)
                ) and
                (
                    event.asset == underlying_token or (
                        event.asset == self.node_inquirer.native_token and
                        underlying_token == self.node_inquirer.wrapped_native_token
                    )  # wrapped native vaults can have a native token send event
                ) and
                event.amount == assets_amount
            ):
                event.event_type = HistoryEventType.WITHDRAWAL
                event.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
                event.notes = f'Withdraw {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} from a Morpho vault'  # noqa: E501
                event.counterparty = CPT_MORPHO
                receive_event = event

            if spend_event is not None and receive_event is not None:
                return spend_event, receive_event

        if receiver is None and spend_event is not None and receive_event is None:
            receive_event = self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                asset=underlying_token,
                amount=assets_amount,
                location_label=spend_event.location_label,
                notes=f'Withdraw {assets_amount} {underlying_token.symbol} from a Morpho vault',
                counterparty=CPT_MORPHO,
                address=vault_token.evm_address,
            )
            context.decoded_events.append(receive_event)

        return spend_event, receive_event

    def _set_vault_underlying(
            self,
            address: ChecksumEvmAddress,
            underlying: ChecksumEvmAddress,
    ) -> None:
        get_or_create_evm_token(
            userdb=self.base.database,
            evm_address=address,
            chain_id=self.node_inquirer.chain_id,
            evm_inquirer=self.node_inquirer,
            protocol=CPT_MORPHO,
            underlying_tokens=[UnderlyingToken(
                address=self.base.get_or_create_evm_token(address=underlying).evm_address,
                token_kind=TokenKind.ERC20,
                weight=ONE,
            )],
        )

    def _discover_vault(
            self,
            address: ChecksumEvmAddress,
            is_v2: bool,
            transaction: EvmTransaction,
            strict: bool,
    ) -> None:
        """Reuse verified underlying addresses to recover missing metadata after token edits."""
        if (token := self.base.get_evm_token(address)) is not None and token.protocol is not None:
            if token.protocol != CPT_MORPHO:
                self.vault_checks.pop(address, None)
                return
            if len(token.underlying_tokens) == 1:
                self.vault_checks[address] = token.underlying_tokens[0].address
                return

        if (underlying := self.vault_checks.get(address)) is not None:
            self._set_vault_underlying(address, underlying)
            return

        if is_token_query_deferring() or has_malformed_token_query(address):
            return

        if self.node_inquirer.is_token_query_on_cooldown(address):
            record_token_query_failure(address)
            return

        try:
            underlying = query_morpho_vault_asset(self.node_inquirer, address, is_v2)
        except RemoteError as e:
            log.error(
                'Failed to identify Morpho vault', address=address, tx_hash=transaction.tx_hash,
                chain=self.node_inquirer.chain_name, error=str(e),
            )
            if e.cause in TRANSIENT_FAILURE_CAUSES:
                self.node_inquirer.token_query_failures.add(address, ts_now())
                record_token_query_failure(address)
            elif e.cause == FailureCause.BAD_DATA:
                # Strict previews always surface the failure. Persisted decoding gives
                # each vault one retry before retaining the unclassified transfers.
                record_malformed_token_query(
                    address,
                    retry=strict or not self.base.database.pending_txs_tracker.was_deferred_for_malformed_query(  # noqa: E501
                        self.node_inquirer.blockchain, transaction.tx_hash, address,
                    ),
                )
            return

        self.node_inquirer.forget_token_query_failures(address)
        if underlying is None:
            self.rejected_vaults.add((address, is_v2))
            return

        self._set_vault_underlying(address, underlying)
        self.vault_checks[address] = underlying

    def _is_tracked_vault_operation(self, tx_log: EvmTxReceiptLog) -> bool:
        """The share owner is the last indexed argument of both ERC-4626 events."""
        return len(tx_log.data) == 64 and (
            (len(tx_log.topics) == 3 and tx_log.topics[0] == DEPOSIT_TOPIC) or
            (len(tx_log.topics) == 4 and tx_log.topics[0] == WITHDRAW_TOPIC_V3)
        ) and self.base.is_tracked(bytes_to_address(tx_log.topics[-1]))

    def _decode_uncached_vault(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,
    ) -> EvmDecodingOutput:
        """Morpho accrues interest before minting or burning shares. Verify the emitter
        before the ERC-4626 event so other vault decoders can skip the identified token.
        """
        if (is_v2 := _accrual_is_v2(tx_log)) is not None:
            if (
                tx_log.address in self.cached_vaults or
                (tx_log.address, is_v2) in self.rejected_vaults
            ):
                return DEFAULT_EVM_DECODING_OUTPUT

            if tx_log.address in self.vault_checks or any(
                other.address == tx_log.address and other.log_index > tx_log.log_index and
                self._is_tracked_vault_operation(other)
                for other in all_logs
            ):
                self._discover_vault(tx_log.address, is_v2, transaction, strict)
        elif (
            tx_log.address in self.vault_checks and
            self._is_tracked_vault_operation(tx_log)
        ):
            return self._decode_vault_operation(DecoderContext(
                tx_log=tx_log,
                transaction=transaction,
                decoded_events=decoded_events,
                action_items=action_items,
                all_logs=all_logs,
            ))

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_vault_events(self, context: DecoderContext) -> EvmDecodingOutput:
        """Also tag standalone share transfers for vaults in the existing address cache."""
        self._set_vault_underlying(
            address=context.tx_log.address,
            underlying=self.cached_vaults[context.tx_log.address],
        )
        if not self._is_tracked_vault_operation(context.tx_log):
            return DEFAULT_EVM_DECODING_OUTPUT

        return self._decode_vault_operation(context)

    def _vault_payment(
            self,
            context: DecoderContext,
            deposit: bool,
    ) -> tuple[ChecksumEvmAddress | None, int | None]:
        """Return the wallet and any later payout log. Internal migrations and mixed
        funding have no single wallet transfer.
        """
        operation = context.tx_log
        # Deposit(sender, owner) and Withdraw(sender, receiver, owner).
        account = bytes_to_address(router := operation.topics[-2])
        if account not in self.bundlers and account not in self.adapters:
            return account, None

        underlying = (
            self.cached_vaults.get(operation.address) or self.vault_checks[operation.address]
        )
        # Deposits use the last two transfers through the router before the mint.
        # Withdrawals pay the router before the event and the recipient afterwards.
        incoming = outgoing = None
        for entry in context.all_logs:
            if deposit and entry.log_index >= operation.log_index:
                break

            if (
                entry.address == underlying and len(entry.topics) == 3 and
                entry.topics[0] == ERC20_OR_ERC721_TRANSFER and router in entry.topics[1:]
            ):
                incoming, outgoing = outgoing, entry
                if entry.log_index > operation.log_index:
                    break

        if (
            incoming is None or outgoing is None or
            incoming.topics[2] != router or outgoing.topics[1] != router or
            incoming.data != outgoing.data or incoming.data != operation.data[:32]
        ):
            return None, None

        vault = address_to_bytes32(operation.address)
        if deposit:
            if outgoing.topics[2] != vault:
                return None, None

            wallet = bytes_to_address(incoming.topics[1])
        else:
            if incoming.topics[1] != vault or outgoing.log_index <= operation.log_index:
                return None, None

            wallet = bytes_to_address(outgoing.topics[2])

        # An equal amount can go straight from a withdrawal into a second vault.
        if any(
            entry.address == wallet and len(entry.topics) >= 3 and
            entry.topics[0] == (WITHDRAW_TOPIC_V3 if deposit else DEPOSIT_TOPIC) and
            entry.topics[-2] == router and entry.data[:32] == incoming.data
            for entry in context.all_logs
        ):
            return None, None

        return wallet, None if deposit else outgoing.log_index

    def _decode_vault_operation(self, context: DecoderContext) -> EvmDecodingOutput:
        owner = bytes_to_address(context.tx_log.topics[-1])
        deposit = context.tx_log.topics[0] == DEPOSIT_TOPIC
        wallet, payout_index = self._vault_payment(context, deposit)
        if wallet is not None and not self.base.is_tracked(wallet):
            return DEFAULT_EVM_DECODING_OUTPUT

        if deposit:
            out_events, in_event = self._decode_deposit(
                context=context, sender=wallet, owner=owner,
            )
        else:
            out_event, in_event = self._decode_withdraw(
                context=context, receiver=wallet, owner=owner,
            )
            if payout_index is not None and out_event is not None:
                return EvmDecodingOutput(action_items=[ActionItem(
                    action='transform',
                    match_log_index=payout_index,
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    location_label=wallet,
                    to_event_type=HistoryEventType.WITHDRAWAL,
                    to_event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
                    to_counterparty=CPT_MORPHO,
                    to_notes='Withdraw {amount} {symbol} from a Morpho vault',
                    paired_events_data=((out_event,), True),
                )])
            out_events = [out_event] if out_event is not None else []

        if in_event is None:
            log.error(f'Failed to find both out and in events for Morpho vault transaction {context.transaction}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT
        if len(out_events) == 0:
            return DEFAULT_EVM_DECODING_OUTPUT

        maybe_reshuffle_events(
            ordered_events=out_events + [in_event],
            events_list=context.decoded_events,
        )
        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_reward_claim(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode Morpho vault reward claim event."""
        if context.tx_log.topics[0] != REWARD_CLAIMED:
            return DEFAULT_EVM_DECODING_OUTPUT

        claimed_asset = self.base.get_or_create_evm_asset(
            address=bytes_to_address(context.tx_log.topics[2]),
        )
        for event in context.decoded_events:
            if (
                    event.event_type == HistoryEventType.RECEIVE and
                    event.event_subtype == HistoryEventSubType.NONE and
                    event.address == context.tx_log.address and
                    event.asset == claimed_asset
            ):
                event.event_subtype = HistoryEventSubType.REWARD
                event.counterparty = CPT_MORPHO
                event.notes = f'Claim {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} from Morpho'  # noqa: E501
                break
        else:
            log.error(f'Failed to find Morpho reward claim event in {context.transaction}')

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_bundler_unwrap(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> None:
        """A bundle can unwrap the net WETH left after several vault operations.
        The native payout then matches no individual withdrawal. Keep it only when the
        vault balance, the bundler's WETH withdrawal and the user's receipt agree.
        """
        if (
            transaction.value != 0 or
            transaction.to_address not in self.bundlers or
            self.node_inquirer.native_token != A_ETH
        ):
            return

        weth = self.node_inquirer.wrapped_native_token
        remaining, payout = ZERO, None
        for event in decoded_events:
            if event.location_label != transaction.from_address:
                continue

            if (
                event.asset == weth and
                event.counterparty == CPT_WETH and
                event.event_subtype == HistoryEventSubType.RETURN_WRAPPED
            ):
                return  # The wrapper decoder already accounted for an unwrap.

            if event.asset == weth and event.counterparty == CPT_MORPHO:
                if event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED:
                    remaining += event.amount
                elif event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED:
                    remaining -= event.amount
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.asset == A_ETH and
                event.address == transaction.to_address
            ):
                if payout is not None:
                    return  # Multiple native payouts cannot be attributed unambiguously.
                payout = event

        if payout is None or remaining <= ZERO or remaining != payout.amount:
            return

        topics = [WETH_WITHDRAW_TOPIC, address_to_bytes32(transaction.to_address)]
        withdrawals = [
            tx_log for tx_log in all_logs
            if tx_log.address == weth.evm_address and tx_log.topics == topics
        ]
        if (
            len(withdrawals) != 1 or
            len(withdrawals[0].data) != 32 or
            token_normalized_value(int.from_bytes(withdrawals[0].data), weth) != remaining
        ):
            return

        payout.event_type = HistoryEventType.WITHDRAWAL
        payout.event_subtype = HistoryEventSubType.REDEEM_WRAPPED
        payout.counterparty = CPT_WETH
        payout.notes = f'Receive {remaining} ETH'
        decoded_events.append(out_event := self.base.make_event_from_transaction(
            transaction=transaction,
            tx_log=withdrawals[0],
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=weth,
            amount=remaining,
            location_label=transaction.from_address,
            counterparty=CPT_WETH,
            address=weth.evm_address,
            notes=f'Unwrap {remaining} WETH',
        ))
        maybe_reshuffle_events(ordered_events=[out_event, payout], events_list=decoded_events)

    def _remove_unneeded_bundler_events(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Remove bundler transfers already covered by vault operations."""
        unresolved = set()
        for entry in all_logs:
            if (
                (is_v2 := _accrual_is_v2(entry)) is not None and
                entry.address not in self.cached_vaults and
                entry.address not in self.vault_checks and
                (entry.address, is_v2) not in self.rejected_vaults
            ):
                unresolved.add(entry.address)
            elif entry.address in unresolved and self._is_tracked_vault_operation(entry):
                return decoded_events  # This operation may still need the bundler transfers.

        self._decode_bundler_unwrap(transaction, decoded_events, all_logs)
        covered = {
            (event.location_label, event.asset) for event in decoded_events
            if event.counterparty == CPT_MORPHO and event.event_subtype in (
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.REDEEM_WRAPPED,
            )
        }
        if len(covered) == 0:
            return decoded_events

        return [
            event for event in decoded_events if not (
                event.event_type in {HistoryEventType.SPEND, HistoryEventType.RECEIVE} and
                event.event_subtype == HistoryEventSubType.NONE and (
                    event.asset == self.node_inquirer.native_token or
                    (event.location_label, event.asset) in covered
                ) and (
                    (event.address in self.bundlers and event.address == transaction.to_address) or
                    event.address in self.adapters
                )
            )
        ]

    # -- DecoderInterface methods

    def decoding_rules(self) -> list[Callable]:
        return [self._decode_uncached_vault]

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return dict.fromkeys(self.rewards_distributors or (), (self._decode_reward_claim,)) | dict.fromkeys(self.cached_vaults, (self._decode_vault_events,))  # noqa: E501

    def addresses_to_counterparties(self) -> dict[ChecksumEvmAddress, str]:
        return dict.fromkeys(self.bundlers, CPT_MORPHO)

    def post_decoding_rules(self) -> dict[str, list[tuple[int, Callable]]]:
        return {
            CPT_MORPHO: [(0, self._remove_unneeded_bundler_events)],
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(identifier=CPT_MORPHO, label='Morpho', image='morpho.svg'),)
