import logging
from bisect import bisect_left
from typing import TYPE_CHECKING, Any

from eth_abi import decode as decode_abi
from eth_utils import to_checksum_address

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import TokenEncounterInfo, token_normalized_value
from rotkehlchen.chain.ethereum.airdrops import AIRDROP_IDENTIFIER_KEY
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    BEACON_ETH_STRATEGY,
    BEIGEN_TOKEN_ID,
    CHECKPOINT_CREATED,
    CHECKPOINT_FINALIZED,
    CPT_EIGENLAYER,
    DELAYED_WITHDRAWALS_CLAIMED,
    DELAYED_WITHDRAWALS_CREATED,
    DEPOSIT_TOPIC,
    EIGEN_TOKEN_ID,
    EIGENLAYER_AIRDROP_S1_PHASE1_DISTRIBUTOR,
    EIGENLAYER_AIRDROP_S1_PHASE2_DISTRIBUTOR,
    EIGENLAYER_AIRDROP_S2_DISTRIBUTOR,
    EIGENLAYER_CPT_DETAILS,
    EIGENLAYER_DELEGATION,
    EIGENLAYER_STRATEGY_MANAGER,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
    EIGENPOD_MANAGER,
    EXCHANGE_RATE_EMITTED,
    FULL_WITHDRAWAL_REDEEMED,
    OPERATOR_SHARES_DECREASED,
    OPERATOR_SHARES_INCREASED,
    PARTIAL_WITHDRAWAL_REDEEMED,
    POD_DEPLOYED,
    POD_SHARES_UPDATED,
    RESTAKED_BEACON_CHAIN_ETH_WITHDRAWN,
    REWARDS_CLAIMED,
    REWARDS_COORDINATOR,
    SLASHING_WITHDRAWAL_COMPLETED,
    SLASHING_WITHDRAWAL_QUEUED,
    STRATEGY_ABI,
    STRATEGY_WITHDRAWAL_COMPLETE_TOPIC,
    VALIDATOR_BALANCE_UPDATED,
    WITHDRAWAL_COMPLETED,
    WITHDRAWAL_QUEUED,
    WITHDRAWAL_STRUCT,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.utils import get_eigenpods_to_owners_mapping
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.clique.decoder import CliqueAirdropDecoderInterface
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.interfaces import ReloadableDecoderMixin
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.resolver import ethaddress_to_identifier
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import (
    bytes_to_address,
    from_gwei,
    from_wei,
    pairwise,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.assets.asset import AssetWithSymbol
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class EigenlayerDecoder(CliqueAirdropDecoderInterface, ReloadableDecoderMixin):
    """
    Some info to remember.

    Operators can forcibly undelegate stakers. Any undelegation, whether initiated by a staker
    or their operator, will also queue a withdrawal. That means that if a user was
    forcibly undelegated then we won't see the event since the transaction won't be queried.

    For users like this they would need to add the transaction hash manually and
    associate it with their address to see the queueing event. The eventual completion
    of such a withdrawal is still decoded properly by matching the transfer from the
    completion transaction's own logs (see _match_completion_without_queue_event).

    Eigenlayer folks also said we could get them with loq querying of this event.
    /// @notice Emitted when @param staker undelegates from @param operator.
    event StakerUndelegated(address indexed staker, address indexed operator);

    That event is in DelegationManager.
    """

    def __init__(
            self,
            evm_inquirer: EthereumInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
        )
        self.eigenpod_owner_mapping = get_eigenpods_to_owners_mapping(self.base.database)

    def _decode_deposit(self, context: DecoderContext) -> EvmDecodingOutput:
        depositor = bytes_to_address(context.tx_log.data[0:32])
        token_addr = bytes_to_address(context.tx_log.data[32:64])
        token_identifier = ethaddress_to_identifier(address=token_addr)
        strategy = bytes_to_address(context.tx_log.data[64:96])

        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.asset == token_identifier and
                event.location_label == depositor
            ):
                event.event_type = HistoryEventType.STAKING
                event.event_subtype = HistoryEventSubType.DEPOSIT_ASSET
                asset = event.asset.resolve_to_crypto_asset()
                event.notes = f'Deposit {event.amount} {asset.symbol} in EigenLayer'
                event.extra_data = {'strategy': strategy}
                event.counterparty = CPT_EIGENLAYER

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_withdrawal(self, context: DecoderContext) -> EvmDecodingOutput:
        """
        Decode withdrawal from eigenlayer. The transaction only contains a transfer event
        and the unstake event but the unstake event doesn't have information about the asset
        or the amount unstaked.
        """
        depositor = bytes_to_address(context.tx_log.topics[1])
        withdrawer = bytes_to_address(context.tx_log.topics[2])
        depositor_is_tracked = self.base.is_tracked(depositor)
        withdrawer_is_tracked = self.base.is_tracked(withdrawer)

        if depositor_is_tracked is True and withdrawer_is_tracked is True:
            event_type, event_subtype = HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET
            notes = 'Unstake {amount} {symbol} from EigenLayer'
        elif depositor_is_tracked is False and withdrawer_is_tracked is True:  # it is unstake + transfer  # noqa: E501
            event_type, event_subtype = HistoryEventType.RECEIVE, HistoryEventSubType.NONE
            notes = 'Receive {amount} {symbol} from EigenLayer depositor {depositor} unstaking'
        elif depositor_is_tracked is True and withdrawer_is_tracked is False:  # we withdraw to a different address not tracked  # noqa: E501
            notes = 'Send {amount} {symbol} from EigenLayer to {withdrawer} via unstaking'
            event_type, event_subtype = HistoryEventType.SPEND, HistoryEventSubType.NONE
        else:
            log.error(f'Unexpected eigenlayer withdrawal in {context.transaction.tx_hash!s}. Skipping')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        for event in context.decoded_events:
            if event.event_type == HistoryEventType.RECEIVE:
                event.event_type = event_type
                event.event_subtype = event_subtype
                event.counterparty = CPT_EIGENLAYER
                event.notes = notes.format(amount=event.amount, symbol=event.asset.resolve_to_crypto_asset().symbol)  # noqa: E501
                break
        else:
            log.error(f'Could not match eigenlayer withdrawal event in {context.transaction.tx_hash!s}')  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def decode_event(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] == DEPOSIT_TOPIC:
            return self._decode_deposit(context)
        elif context.tx_log.topics[0] == STRATEGY_WITHDRAWAL_COMPLETE_TOPIC:
            return self._decode_withdrawal(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def decode_airdrop(self, context: DecoderContext, airdrop_identifier: str, note_suffix: str) -> EvmDecodingOutput:  # noqa: E501
        if not (decode_result := self._decode_claim(context)):
            return DEFAULT_EVM_DECODING_OUTPUT

        claiming_address, claimed_amount = decode_result
        notes = f'Claim {claimed_amount} EIGEN from the Eigenlayer airdrop {note_suffix}'
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.RECEIVE and
                event.location_label == claiming_address and
                event.asset.identifier == EIGEN_TOKEN_ID and
                event.amount == claimed_amount
            ):
                event.event_type = HistoryEventType.RECEIVE
                event.event_subtype = HistoryEventSubType.AIRDROP
                event.counterparty = CPT_EIGENLAYER
                event.notes = notes
                event.extra_data = {AIRDROP_IDENTIFIER_KEY: airdrop_identifier}
                break
        else:
            log.error(f'Could not match eigenlayer airdrop receive event in {context.transaction.tx_hash!s}')  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def decode_eigenpod_manager_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if not context.tx_log.topics:
            return DEFAULT_EVM_DECODING_OUTPUT

        if context.tx_log.topics[0] == POD_DEPLOYED:
            return self.decode_eigenpod_creation(context)
        elif context.tx_log.topics[0] == POD_SHARES_UPDATED:
            return self.decode_eigenpod_shares_updated(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def decode_eigenpod_shares_updated(self, context: DecoderContext) -> EvmDecodingOutput:
        if (
            len(context.tx_log.topics) != 2 or len(context.tx_log.topics[1]) != 32 or
            context.tx_log.topics[1][:12] != bytes(12) or len(context.tx_log.data) != 32 or
            not self.base.is_tracked(owner := bytes_to_address(context.tx_log.topics[1]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        if (delta := int.from_bytes(context.tx_log.data, signed=True)) == 0:
            notes = 'No change in restaked ETH'
        else:
            notes = f'{"Restake" if delta > 0 else "Unstake"} {from_wei(abs(delta))} ETH'
        if context.transaction.from_address != owner:
            notes += f' for {owner}'
        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=owner,
            notes=notes,
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def decode_eigenpod_creation(self, context: DecoderContext) -> EvmDecodingOutput:
        if not self.base.is_tracked(owner := bytes_to_address(context.tx_log.topics[2])):
            return DEFAULT_EVM_DECODING_OUTPUT

        eigenpod_address = bytes_to_address(context.tx_log.topics[1])
        suffix = f' with owner {owner}' if context.transaction.from_address != owner else ''
        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.CREATE,
            asset=A_ETH,
            amount=ZERO,
            location_label=owner,
            notes=f'Deploy eigenpod {eigenpod_address}{suffix}',
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
            extra_data={'eigenpod_owner': owner, 'eigenpod_address': eigenpod_address},
        )
        return EvmDecodingOutput(events=[event], reload_decoders={'Eigenlayer'})

    def decode_eigenpod_delayed_withdrawals(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] == DELAYED_WITHDRAWALS_CREATED:
            return self.decode_eigenpod_delayed_withdrawals_created(context)
        elif context.tx_log.topics[0] == DELAYED_WITHDRAWALS_CLAIMED:
            return self.decode_eigenpod_delayed_withdrawals_claimed(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def _redemptions_for_request(
            self,
            context: DecoderContext,
            pod_owner: ChecksumEvmAddress,
            amount: FVal,
    ) -> tuple[int, int]:
        """Match one batch of redemptions to the following router request."""
        pod = next((
            address for address, owner in self.eigenpod_owner_mapping.items() if owner == pod_owner
        ), None)
        emitter = None
        partial = full = partial_gwei = full_gwei = 0
        # Receipt logs are ordered by log index. Skip later batches without scanning them.
        stop = bisect_left(context.all_logs, context.tx_log.log_index, key=lambda x: x.log_index)
        for i in reversed(range(stop)):
            if not (entry := context.all_logs[i]).topics:
                continue
            if (
                entry.address == context.tx_log.address and
                entry.topics[0] == DELAYED_WITHDRAWALS_CREATED
            ):
                break  # Even another owner's request ends the preceding batch.

            if (
                entry.topics[0] not in (PARTIAL_WITHDRAWAL_REDEEMED, FULL_WITHDRAWAL_REDEEMED) or
                len(entry.topics) != 2 or entry.topics[1] != context.tx_log.data[32:64] or
                len(entry.data) != 96 or (gwei := int.from_bytes(entry.data[64:])) == 0 or
                (pod is not None and entry.address != pod) or
                self.eigenpod_owner_mapping.get(entry.address, pod_owner) != pod_owner
            ):
                continue

            if emitter is not None and entry.address != emitter:
                return 0, 0  # No deployment on file and multiple possible pods.

            emitter = entry.address
            if entry.topics[0] == PARTIAL_WITHDRAWAL_REDEEMED:
                partial += 1
                partial_gwei += gwei
            else:
                full += 1
                full_gwei += gwei

        # Partials pay in full, but full exits can queue part of the amount as principal.
        if not from_gwei(partial_gwei) <= amount <= from_gwei(partial_gwei + full_gwei):
            return 0, 0

        return partial, full

    def decode_eigenpod_delayed_withdrawals_created(self, context: DecoderContext) -> EvmDecodingOutput:  # noqa: E501
        if (
            len(context.tx_log.topics) != 1 or len(context.tx_log.data) != 128 or
            context.tx_log.data[:12] != bytes(12) or context.tx_log.data[32:44] != bytes(12) or
            (amount := from_wei(int.from_bytes(context.tx_log.data[64:96]))) == ZERO
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        pod_owner = bytes_to_address(context.tx_log.data[0:32])
        recipient = bytes_to_address(context.tx_log.data[32:64])
        if not self.base.any_tracked([pod_owner, recipient]):
            return DEFAULT_EVM_DECODING_OUTPUT

        notes = f'Start a delayed withdrawal of {amount} ETH from Eigenlayer'
        if pod_owner == recipient:
            partial, full = self._redemptions_for_request(context, pod_owner, amount)
            if partial or full:
                notes += (
                    f' by processing {partial} partial and {full} full beaconchain withdrawals'
                )
        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=pod_owner,
            notes=notes,
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def decode_eigenpod_delayed_withdrawals_claimed(self, context: DecoderContext) -> EvmDecodingOutput:  # noqa: E501
        if not self.base.is_tracked(recipient := bytes_to_address(context.tx_log.data[0:32])):
            return DEFAULT_EVM_DECODING_OUTPUT

        amount = from_wei(int.from_bytes(context.tx_log.data[32:64]))
        for event in context.decoded_events:
            if (
                    event.event_type == HistoryEventType.RECEIVE and
                    event.asset == A_ETH and
                    event.location_label == recipient and
                    event.amount == amount
            ):  # not sure if TRANSFER/NONE is best match here but
                # since withdrawals are already tracked by validator index
                # at this point we need to make it into an event that counts
                # as transfer between accounts to avoid double counting
                event.event_type = HistoryEventType.TRANSFER
                event.event_subtype = HistoryEventSubType.NONE
                event.notes = f'Withdraw {event.amount} ETH from Eigenlayer delayed withdrawals'
                event.counterparty = CPT_EIGENLAYER

        log.error(f'Did not find matching eigenlayer ETH transfer for delayed withdrawal claim in {context.transaction.tx_hash!s}. Skipping')  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    def _decode_withdrawal_completed(self, context: DecoderContext) -> EvmDecodingOutput:
        """Processes a withdrawal completed event.

        What we do is try to find the previous withdrawal queued event and
        get the withdrawal information from it. Then set it as processed
        so that balance detection of in-flight tokens is adjusted.

        There is some events for which a token transfer does not have to happen such as:
        https://etherscan.io/tx/0xb1a78588e1e43a44814a3620c93afea0cf289a17986c377b6d8eaa6675a0a62e
        That is because the user has the choice to either withdraw tokens as tokens
        and into their wallet, or as shares and keep them into eigenlayer to redeposit
        to some other operator.
        """
        db_filter = EvmEventFilterQuery.make(
            counterparties=[CPT_EIGENLAYER],
            location=location_from_chain_id(self.node_inquirer.chain_id),
            to_ts=context.transaction.timestamp,
            event_types=[HistoryEventType.INFORMATIONAL],
            event_subtypes=[HistoryEventSubType.REMOVE_ASSET],
        )
        dbevents = DBHistoryEvents(self.base.database)
        with self.base.database.conn.read_ctx() as cursor:
            events = dbevents.get_history_events_internal(
                cursor=cursor,
                filter_query=db_filter,
            )

        withdrawal_root = '0x' + context.tx_log.data.hex()
        for withdrawal_event in events:  # iterate and find the withdrawal event
            if withdrawal_event.extra_data and withdrawal_event.extra_data.get('withdrawal_root', '') == withdrawal_root and not withdrawal_event.extra_data.get('completed', False):  # noqa: E501
                new_event = self.base.make_event_from_transaction(
                    transaction=context.transaction,
                    tx_log=context.tx_log,
                    event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=withdrawal_event.asset,
                    amount=ZERO,
                    location_label=context.transaction.from_address,
                    notes=f'Complete eigenlayer withdrawal of {withdrawal_event.asset.resolve_to_asset_with_symbol().symbol}',  # noqa: E501
                    counterparty=CPT_EIGENLAYER,
                    address=context.tx_log.address,
                    extra_data={'matched': True},
                )
                with self.base.database.user_write() as write_cursor:
                    dbevents.edit_event_extra_data(  # set withdrawal event as completed
                        write_cursor=write_cursor,
                        event=withdrawal_event,
                        extra_data=withdrawal_event.extra_data | {'completed': True},
                    )

                withdrawal_strategy = withdrawal_event.extra_data.get('strategy')
                matched_transfer = False
                for event in context.decoded_events:  # and now match the transfer
                    if (
                            event.event_type != HistoryEventType.RECEIVE or
                            event.event_subtype != HistoryEventSubType.NONE or
                            event.asset != withdrawal_event.asset
                    ):
                        continue

                    if withdrawal_strategy == BEACON_ETH_STRATEGY:
                        # natively restaked ETH is sent by the user's eigenpod. Since
                        # these withdrawals are already tracked by validator index count
                        # it as a transfer between accounts to avoid double counting
                        event.event_type = HistoryEventType.TRANSFER
                        event.counterparty = CPT_EIGENLAYER
                        event.notes = f'Withdraw {event.amount} ETH from Eigenlayer'
                        matched_transfer = True
                        break

                    if event.address == withdrawal_strategy:  # strategy sends it
                        # not checking amount as it can differ due to rebasing in some assets
                        event.event_type = HistoryEventType.WITHDRAWAL
                        event.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
                        event.counterparty = CPT_EIGENLAYER
                        event.notes = f'Withdraw {event.amount} {event.asset.resolve_to_asset_with_symbol().symbol} from Eigenlayer'  # noqa: E501
                        matched_transfer = True
                        break

                if not matched_transfer:
                    # The post-slashing contracts emit WithdrawalCompleted before the token
                    # transfer, so look ahead in the logs for the strategy's transfer and
                    # transform it via an action item once it gets decoded
                    matched_transfer = self._maybe_transform_upcoming_withdrawal_transfer(
                        context=context,
                        withdrawal_event=withdrawal_event,
                        strategy=withdrawal_strategy,
                    )

                if not matched_transfer:
                    # could not find the transfer, withdrawn as shares and not tokens
                    # https://github.com/Layr-Labs/eigenlayer-contracts/blob/dc3abf5d2a2689a98993c69e962d5d8b299e3fec/docs/core/DelegationManager.md#completequeuedwithdrawal
                    # https://github.com/Layr-Labs/eigenlayer-contracts/tree/dc3abf5d2a2689a98993c69e962d5d8b299e3fec/docs#completing-a-withdrawal-as-tokens
                    new_event.notes += ' as shares'  # type: ignore  # notes is not none

                break  # completed the finding event logic

        else:  # not found. Perhaps transaction and event not pulled or timing issue. Is rechecked from time to time when doing balance queries.  # noqa: E501
            log.debug(f'When decoding eigenlayer WithdrawalCompleted could not find corresponding Withdrawal queued: {context.transaction.tx_hash!s}')  # noqa: E501

            if (matched_asset := self._match_completion_without_queue_event(context)) is not None:
                new_event = self.base.make_event_from_transaction(
                    transaction=context.transaction,
                    tx_log=context.tx_log,
                    event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=matched_asset,
                    amount=ZERO,
                    location_label=context.transaction.from_address,
                    notes=f'Complete eigenlayer withdrawal of {matched_asset.symbol}',
                    counterparty=CPT_EIGENLAYER,
                    address=context.tx_log.address,
                    extra_data={'matched': True},
                )
            else:
                new_event = self.base.make_event_from_transaction(  # so let's just keep minimal info  # noqa: E501
                    transaction=context.transaction,
                    tx_log=context.tx_log,
                    event_type=HistoryEventType.INFORMATIONAL,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ZERO,
                    location_label=context.transaction.from_address,
                    notes=f'Complete eigenlayer withdrawal {withdrawal_root}',
                    counterparty=CPT_EIGENLAYER,
                    address=context.tx_log.address,
                )

        return EvmDecodingOutput(events=[new_event])

    def _maybe_transform_upcoming_withdrawal_transfer(
            self,
            context: DecoderContext,
            withdrawal_event: EvmEvent,
            strategy: str | None,
    ) -> bool:
        """Find a not yet decoded transfer of the withdrawn token sent by the strategy
        in an upcoming log and register an action item to transform it once decoded.
        Returns whether such a transfer was found."""
        if strategy is None or strategy == BEACON_ETH_STRATEGY:
            return False  # ETH internal transfers are always decoded before the logs

        token = withdrawal_event.asset.resolve_to_evm_token()
        for tx_log in context.all_logs:
            if (
                    tx_log.log_index > context.tx_log.log_index and
                    tx_log.address == token.evm_address and
                    tx_log.topics[0] == ERC20_OR_ERC721_TRANSFER and
                    bytes_to_address(tx_log.topics[1]) == strategy
            ):
                amount = token_normalized_value(
                    token_amount=int.from_bytes(tx_log.data[0:32]),
                    token=token,
                )
                context.action_items.append(ActionItem(
                    action='transform',
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    asset=token,
                    amount=amount,
                    to_event_type=HistoryEventType.WITHDRAWAL,
                    to_event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    to_notes=f'Withdraw {amount} {token.symbol} from Eigenlayer',
                    to_counterparty=CPT_EIGENLAYER,
                ))
                return True

        return False

    def _match_completion_without_queue_event(self, context: DecoderContext) -> AssetWithSymbol | None:  # noqa: E501
        """Match a completed withdrawal's transfer when the queueing event is not in the DB.

        This happens when the withdrawal was queued by a transaction not associated with
        any tracked address, for example when the staker got undelegated by the operator,
        which also queues a withdrawal of all their shares.

        Identify the withdrawn funds from the completion transaction's own logs. Natively
        restaked ETH is sent by the user's eigenpod which emits RestakedBeaconChainETHWithdrawn
        while tokens are sent by a strategy, recognized by it emitting ExchangeRateEmitted.

        Returns the withdrawn asset if the transfer was found and transformed, None otherwise.
        """
        for tx_log in context.all_logs:
            if (
                    len(tx_log.topics) == 2 and
                    tx_log.topics[0] == RESTAKED_BEACON_CHAIN_ETH_WITHDRAWN and
                    self.base.is_tracked(recipient := bytes_to_address(tx_log.topics[1]))
            ):
                amount = from_wei(int.from_bytes(tx_log.data[0:32]))
                for event in context.decoded_events:
                    if (
                            event.event_type == HistoryEventType.RECEIVE and
                            event.event_subtype == HistoryEventSubType.NONE and
                            event.asset == A_ETH and
                            event.amount == amount and
                            event.location_label == recipient
                    ):
                        # counted as a transfer between accounts since these withdrawals
                        # are already tracked by validator index
                        event.event_type = HistoryEventType.TRANSFER
                        event.counterparty = CPT_EIGENLAYER
                        event.notes = f'Withdraw {amount} ETH from Eigenlayer'
                        return A_ETH.resolve_to_asset_with_symbol()

        strategies = {tx_log.address for tx_log in context.all_logs if len(tx_log.topics) != 0 and tx_log.topics[0] == EXCHANGE_RATE_EMITTED}  # noqa: E501
        for tx_log in context.all_logs:
            if (
                    len(tx_log.topics) == 3 and
                    tx_log.topics[0] == ERC20_OR_ERC721_TRANSFER and
                    (strategy := bytes_to_address(tx_log.topics[1])) in strategies and
                    self.base.is_tracked(bytes_to_address(tx_log.topics[2]))
            ):
                token = self.base.get_or_create_evm_token(
                    address=tx_log.address,
                    encounter=TokenEncounterInfo(
                        description='Eigenlayer strategy token',
                        should_notify=False,
                    ),
                )
                amount = token_normalized_value(
                    token_amount=int.from_bytes(tx_log.data[0:32]),
                    token=token,
                )
                notes = f'Withdraw {amount} {token.symbol} from Eigenlayer'
                for event in context.decoded_events:  # pre-slashing contracts transfer before emitting the completion event  # noqa: E501
                    if (
                            event.event_type == HistoryEventType.RECEIVE and
                            event.event_subtype == HistoryEventSubType.NONE and
                            event.asset == token and
                            event.amount == amount and
                            event.address == strategy
                    ):
                        event.event_type = HistoryEventType.WITHDRAWAL
                        event.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
                        event.counterparty = CPT_EIGENLAYER
                        event.notes = notes
                        return token

                if (action_item := ActionItem(  # post-slashing contracts transfer after it
                    action='transform',
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    asset=token,
                    amount=amount,
                    to_event_type=HistoryEventType.WITHDRAWAL,
                    to_event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    to_notes=notes,
                    to_counterparty=CPT_EIGENLAYER,
                )) not in context.action_items:  # a second completion in the same transaction should not re-add the same transform  # noqa: E501
                    context.action_items.append(action_item)
                    return token

        return None

    def _decode_withdrawal_queued(self, context: DecoderContext) -> EvmDecodingOutput:
        """Creates and adds a queued withdrawal for each withdrawal in the event"""
        if context.tx_log.topics[0] == SLASHING_WITHDRAWAL_QUEUED:
            # The post-slashing event is not in the delegation manager ABI we ship,
            # so decode it directly. The third argument (sharesToWithdraw) contains
            # the actually withdrawable shares after any slashing is applied
            withdrawal_root, withdrawal, shares_entries = decode_abi(
                types=['bytes32', WITHDRAWAL_STRUCT, 'uint256[]'],
                data=context.tx_log.data,
            )
            staker, withdrawer = to_checksum_address(withdrawal[0]), to_checksum_address(withdrawal[2])  # noqa: E501
            strategies = [to_checksum_address(x) for x in withdrawal[5]]
        else:  # the pre-slashing upgrade (April 2025) WithdrawalQueued event
            contract = self.node_inquirer.contracts.contract(EIGENLAYER_DELEGATION)
            _, log_data = contract.decode_event(tx_log=context.tx_log, event_name='WithdrawalQueued', argument_names=('withdrawalRoot', 'withdrawal'))  # noqa: E501
            withdrawal_root = log_data[0]
            staker, withdrawer = log_data[1][0], log_data[1][2]
            strategies, shares_entries = log_data[1][5], log_data[1][6]

        if not self.base.any_tracked([staker, withdrawer]):
            return DEFAULT_EVM_DECODING_OUTPUT

        location_label = withdrawer if self.base.is_tracked(withdrawer) else staker
        if len(strategies) != len(shares_entries):  # should not happen according to contracts
            log.error(f'When decoding eigenlayer WithdrawalQueued len(strategies) != len(shares) for {context.transaction.tx_hash!s}')  # noqa: E501
            return DEFAULT_EVM_DECODING_OUTPUT

        suffix = f' for {withdrawer}' if withdrawer != context.transaction.from_address else ''
        underlying_tokens, underlying_amounts = self._get_strategy_token_amount(
            strategies=strategies,
            shares_entries=shares_entries,
        )
        for idx, (underlying_token, underlying_amount) in enumerate(zip(underlying_tokens, underlying_amounts, strict=False)):  # noqa: E501
            event = self.base.make_event_from_transaction(
                transaction=context.transaction,
                tx_log=context.tx_log,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.REMOVE_ASSET,
                asset=underlying_token,
                amount=ZERO,
                location_label=location_label,
                notes=f'Queue withdrawal of {underlying_amount} {underlying_token.symbol} from Eigenlayer{suffix}',  # noqa: E501
                counterparty=CPT_EIGENLAYER,
                address=context.tx_log.address,
                extra_data={
                    'amount': str(underlying_amount),
                    'withdrawer': withdrawer,
                    'withdrawal_root': '0x' + withdrawal_root.hex(),
                    'strategy': strategies[idx],
                },
            )
            context.decoded_events.append(event)

        return DEFAULT_EVM_DECODING_OUTPUT

    def _get_strategy_token_amount(
            self,
            strategies: list[ChecksumEvmAddress],
            shares_entries: list[int],
    ) -> tuple[list[AssetWithSymbol], list[FVal]]:
        """Queries the chain for the strategy address to get the undlerlying token
        and how much of the undlerying an amount of shares is.

        The given lists have to be the same size
        """
        underlying_tokens: list[AssetWithSymbol] = []
        underlying_amounts, calls = [], []
        beacon_eth_idx = -1
        encounter = TokenEncounterInfo(
            description='Eigenlayer strategy token',
            should_notify=False,
        )
        for idx, (strategy, shares) in enumerate(zip(strategies, shares_entries, strict=False)):
            if strategy == BEACON_ETH_STRATEGY:  # special address, not a contract:
                beacon_eth_idx = idx
                continue

            contract = EvmContract(
                address=strategy,
                abi=STRATEGY_ABI,
                deployed_block=0,  # does not matter
            )
            calls.extend([
                (contract.address, contract.encode(method_name='underlyingToken')),
                (contract.address, contract.encode(method_name='sharesToUnderlyingView', arguments=[shares])),  # noqa: E501

            ])

        output = self.node_inquirer.multicall(calls=calls) if len(calls) != 0 else []
        for raw_address, raw_amount in pairwise(output):
            underlying_token = self.base.get_or_create_evm_token(
                address=bytes_to_address(raw_address),
                encounter=encounter,
            )
            if underlying_token.identifier == BEIGEN_TOKEN_ID:
                # the EIGEN strategy's underlying token is bEIGEN but deposits and
                # withdrawals are unwrapped 1:1 to EIGEN, so show EIGEN to the user
                underlying_token = Asset(EIGEN_TOKEN_ID).resolve_to_evm_token()
            underlying_tokens.append(underlying_token)
            underlying_amounts.append(token_normalized_value(
                token_amount=int.from_bytes(raw_amount),
                token=underlying_token,
            ))

        if beacon_eth_idx != -1:  # it's just ETH. Insert at same position
            underlying_tokens.insert(beacon_eth_idx + 1, A_ETH.resolve_to_asset_with_symbol())
            underlying_amounts.insert(beacon_eth_idx + 1, from_wei(shares_entries[beacon_eth_idx]))

        return underlying_tokens, underlying_amounts

    def decode_delegation(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode events that delegate shares increase or decrease of an asset to an operator"""
        if context.tx_log.topics[0] == OPERATOR_SHARES_INCREASED:
            verb, preposition = 'Delegate', 'to'
        elif context.tx_log.topics[0] == OPERATOR_SHARES_DECREASED:
            verb, preposition = 'Undelegate', 'from'
        elif context.tx_log.topics[0] in (WITHDRAWAL_QUEUED, SLASHING_WITHDRAWAL_QUEUED):
            return self._decode_withdrawal_queued(context)
        elif context.tx_log.topics[0] in (WITHDRAWAL_COMPLETED, SLASHING_WITHDRAWAL_COMPLETED):
            return self._decode_withdrawal_completed(context)
        else:
            return DEFAULT_EVM_DECODING_OUTPUT

        if not self.base.is_tracked(staker := bytes_to_address(context.tx_log.data[0:32])):
            return DEFAULT_EVM_DECODING_OUTPUT

        underlying_tokens, underlying_amounts = self._get_strategy_token_amount(
            strategies=[bytes_to_address(context.tx_log.data[32:64])],
            shares_entries=[int.from_bytes(context.tx_log.data[64:96])],
        )
        operator = bytes_to_address(context.tx_log.topics[1])

        notes = f'{verb} {underlying_amounts[0]} restaked {underlying_tokens[0].symbol} {preposition} {operator}'  # noqa: E501
        if context.transaction.from_address != staker:
            notes += f' for {staker}'
        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=underlying_tokens[0],
            amount=ZERO,
            location_label=staker,
            notes=notes,
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
            extra_data={'amount': str(underlying_amounts[0])},
        )

        return EvmDecodingOutput(events=[event])

    def _decode_start_checkpoint(self, context: DecoderContext) -> EvmDecodingOutput:
        beacon_blockroot = '0x' + context.tx_log.topics[2].hex()
        validators_num = int.from_bytes(context.tx_log.data)
        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=context.transaction.from_address,
            notes=f'Start an eigenpod checkpoint of {validators_num} validators at beacon blockroot {beacon_blockroot}',  # noqa: E501
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def _decode_finalize_checkpoint(self, context: DecoderContext) -> EvmDecodingOutput:
        if (
            len(context.tx_log.topics) != 2 or len(context.tx_log.topics[1]) != 32 or
            context.tx_log.topics[1][:24] != bytes(24) or len(context.tx_log.data) != 32
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        notes = 'Finalize an eigenpod checkpoint'
        if (delta := from_wei(int.from_bytes(context.tx_log.data, signed=True))) == ZERO:
            notes += ' with no change in restaked ETH'
        else:
            action = f'add {delta} ETH for' if delta > ZERO else f'remove {-delta} ETH from'
            notes += f' and {action} restaking across all validators'

        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=context.transaction.from_address,
            notes=notes,
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def _decode_validator_balance_updated(self, context: DecoderContext) -> EvmDecodingOutput:
        validator_index = int.from_bytes(context.tx_log.data[0:32])
        validator_balance = from_gwei(int.from_bytes(context.tx_log.data[64:96]))

        event = self.base.make_event_from_transaction(
            transaction=context.transaction,
            tx_log=context.tx_log,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=context.transaction.from_address,
            notes=f'Update validator {validator_index} restaking balance to {validator_balance}',
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def decode_eigenpod_events(self, context: DecoderContext) -> EvmDecodingOutput:
        if not context.tx_log.topics:
            return DEFAULT_EVM_DECODING_OUTPUT

        if context.tx_log.topics[0] == CHECKPOINT_CREATED:
            return self._decode_start_checkpoint(context)
        elif context.tx_log.topics[0] == CHECKPOINT_FINALIZED:
            return self._decode_finalize_checkpoint(context)
        elif context.tx_log.topics[0] == VALIDATOR_BALANCE_UPDATED:
            return self._decode_validator_balance_updated(context)

        return DEFAULT_EVM_DECODING_OUTPUT

    def decode_rewards_coordinator(self, context: DecoderContext) -> EvmDecodingOutput:
        if context.tx_log.topics[0] != REWARDS_CLAIMED:
            return DEFAULT_EVM_DECODING_OUTPUT

        earner = bytes_to_address(context.tx_log.topics[1])
        claimer = bytes_to_address(context.tx_log.topics[2])
        recipient = bytes_to_address(context.tx_log.topics[2])
        if not self.base.any_tracked([earner, claimer, recipient]):
            return DEFAULT_EVM_DECODING_OUTPUT

        token_address = bytes_to_address(context.tx_log.data[32:64])
        token = self.base.get_or_create_evm_token(
            address=token_address,
            encounter=TokenEncounterInfo(
                description='Eigenlayer AVS reward claim',
                should_notify=False,
            ),
        )
        amount_raw = int.from_bytes(context.tx_log.data[64:96])
        amount = token_normalized_value(token_amount=amount_raw, token=token)

        for event in context.decoded_events:
            if event.event_type == HistoryEventType.RECEIVE and event.event_subtype == HistoryEventSubType.NONE and event.asset == token and event.amount == amount:  # noqa: E501
                event.event_subtype = HistoryEventSubType.REWARD
                event.counterparty = CPT_EIGENLAYER
                verb = 'Claim' if self.base.is_tracked(claimer) else 'Receive'
                event.notes = f'{verb} {amount} {token.symbol} as AVS restaking reward'
                break

        else:
            log.error(f'During decoding eigenlayer AVS reward claiming for {context.transaction} could not find the token transfer')  # noqa: E501

        return DEFAULT_EVM_DECODING_OUTPUT

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        eigenpod_mappings = dict.fromkeys(self.eigenpod_owner_mapping.keys(), (self.decode_eigenpod_events,))  # noqa: E501
        return eigenpod_mappings | {
            EIGENLAYER_STRATEGY_MANAGER: (self.decode_event,),
            EIGENLAYER_AIRDROP_S1_PHASE1_DISTRIBUTOR: (self.decode_airdrop, 'eigen_s1_phase1', 'season 1 phase 1'),  # noqa: E501
            EIGENLAYER_AIRDROP_S1_PHASE2_DISTRIBUTOR: (self.decode_airdrop, 'eigen_s1_phase2', 'season 1 phase 2'),  # noqa: E501
            EIGENLAYER_AIRDROP_S2_DISTRIBUTOR: (self.decode_airdrop, 'eigen_s2', 'season 2'),
            EIGENPOD_MANAGER: (self.decode_eigenpod_manager_events,),
            EIGENPOD_DELAYED_WITHDRAWAL_ROUTER: (self.decode_eigenpod_delayed_withdrawals,),
            EIGENLAYER_DELEGATION: (self.decode_delegation,),
            REWARDS_COORDINATOR: (self.decode_rewards_coordinator,),
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (EIGENLAYER_CPT_DETAILS,)

    # -- ReloadableDecoderMixin methods

    def reload_data(self) -> Mapping[ChecksumEvmAddress, tuple[Any, ...]] | None:
        """Reload the eigenpod owners mapping and return the new addresses to decoders mapping"""
        self.eigenpod_owner_mapping = get_eigenpods_to_owners_mapping(self.base.database)
        return self.addresses_to_decoders()
