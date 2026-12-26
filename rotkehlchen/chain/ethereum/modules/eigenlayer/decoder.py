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
from rotkehlchen.chain.ethereum.modules.eigenlayer.utils import (
    get_eigenpods_to_owners_mapping,
    is_valid_eigenpod_address_topic,
)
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
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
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
    completion transaction's own logs (see _match_withdrawal_payout).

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
        if (
            len(context.tx_log.topics) != 3 or len(context.tx_log.data) != 0 or
            not is_valid_eigenpod_address_topic(context.tx_log.topics[1]) or
            not is_valid_eigenpod_address_topic(context.tx_log.topics[2]) or
            not self.base.is_tracked(owner := bytes_to_address(context.tx_log.topics[2]))
        ):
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
        if not context.tx_log.topics:
            return DEFAULT_EVM_DECODING_OUTPUT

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
            amount=amount,
            location_label=pod_owner,
            extra_data={
                'recipient': recipient,
                'delayed_withdrawal_index': int.from_bytes(context.tx_log.data[96:]),
            },
            notes=notes,
            counterparty=CPT_EIGENLAYER,
            address=context.tx_log.address,
        )
        return EvmDecodingOutput(events=[event])

    def decode_eigenpod_delayed_withdrawals_claimed(self, context: DecoderContext) -> EvmDecodingOutput:  # noqa: E501
        if (
            len(context.tx_log.topics) != 1 or
            len(context.tx_log.data) != 96 or
            context.tx_log.data[:12] != bytes(12) or
            not self.base.is_tracked(recipient := bytes_to_address(context.tx_log.data[:32])) or
            (amount := from_wei(int.from_bytes(context.tx_log.data[32:64]))) == ZERO
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        if not self._match_native_payout(
            context, context.tx_log.address, recipient, amount,
            delayed_withdrawals_completed=int.from_bytes(context.tx_log.data[64:]),
        ):
            log.error(
                'Did not find matching EigenLayer ETH transfer for delayed withdrawal claim in %s',
                context.transaction.tx_hash,
            )

        return DEFAULT_EVM_DECODING_OUTPUT

    @staticmethod
    def _match_native_payout(
            context: DecoderContext,
            payer: ChecksumEvmAddress,
            recipient: ChecksumEvmAddress,
            amount: FVal,
            *,
            delayed_withdrawals_completed: int | None = None,
    ) -> bool:
        """Reclassify one payout to avoid counting the same validator withdrawal twice."""
        for event in context.decoded_events:
            if (
                event.event_type == HistoryEventType.RECEIVE and
                event.event_subtype == HistoryEventSubType.NONE and
                event.counterparty is None and
                event.asset == A_ETH and
                event.address == payer and
                event.location_label == recipient and
                event.amount == amount
            ):
                event.event_type = HistoryEventType.TRANSFER
                event.counterparty = CPT_EIGENLAYER
                event.notes = f'Withdraw {amount} ETH from Eigenlayer'
                if delayed_withdrawals_completed is not None:
                    event.notes += ' delayed withdrawals'
                    # The count is cumulative per recipient and one claim can pay many requests.
                    event.extra_data = (event.extra_data or {}) | {
                        'delayed_withdrawals_completed': delayed_withdrawals_completed,
                    }
                return True

        return False

    @staticmethod
    def _completion_logs(context: DecoderContext) -> list[EvmTxReceiptLog]:
        """Transfers precede legacy completions and follow slashing-era completions.
        Another completion ends the search, even if it belongs to a different staker.
        """
        logs = context.all_logs
        position = bisect_left(logs, context.tx_log.log_index, key=lambda x: x.log_index)
        forward = context.tx_log.topics[0] == SLASHING_WITHDRAWAL_COMPLETED
        result = []
        for i in range(position + 1, len(logs)) if forward else range(position - 1, -1, -1):
            if not (entry := logs[i]).topics:
                continue
            if (
                entry.address == EIGENLAYER_DELEGATION and
                entry.topics[0] in (WITHDRAWAL_COMPLETED, SLASHING_WITHDRAWAL_COMPLETED)
            ):
                break

            result.append(entry)

        if not forward:
            result.reverse()
        return result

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
        logs = self._completion_logs(context)
        paid = False
        completions: list[EvmEvent] = []
        updates: list[tuple[EvmEvent, dict[str, Any]]] = []
        for withdrawal_event in events:
            if (
                withdrawal_event.extra_data is not None and
                withdrawal_event.extra_data.get('withdrawal_root') == withdrawal_root
            ):
                new_event = self.base.make_event(
                    tx_ref=context.transaction.tx_hash,
                    timestamp=context.transaction.timestamp,
                    sequence_index=(
                        self.base.get_sequence_index(context.tx_log) if len(completions) == 0
                        else self.base.get_additional_sequence_index(context.tx_log)
                    ),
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
                # The root is single-use. Re-decoding needs the full queue even if a
                # previous pass marked only its first strategy as completed.
                if not withdrawal_event.extra_data.get('completed', False):
                    updates.append((
                        withdrawal_event, withdrawal_event.extra_data | {'completed': True},
                    ))

                if self._match_withdrawal_payout(context, logs, withdrawal_event) is not None:
                    paid = True

                completions.append(new_event)

        # The contract takes one receiveAsTokens flag for the entire root. A fully
        # slashed strategy can have no payout even when another strategy pays tokens.
        if not paid:
            for completion in completions:
                assert completion.notes is not None
                completion.notes += ' as shares'

        if len(updates) != 0:
            with self.base.database.user_write() as write_cursor:
                for event, extra_data in updates:
                    dbevents.edit_event_extra_data(
                        write_cursor=write_cursor,
                        event=event,
                        extra_data=extra_data,
                    )

        if len(completions) == 0:
            log.debug(f'When decoding eigenlayer WithdrawalCompleted could not find corresponding Withdrawal queued: {context.transaction.tx_hash!s}')  # noqa: E501

            if (matched_asset := self._match_withdrawal_payout(context, logs)) is not None:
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

            completions.append(new_event)

        return EvmDecodingOutput(events=completions)

    def _match_beacon_payout(
            self,
            context: DecoderContext,
            logs: list[EvmTxReceiptLog],
            withdrawer: str | None,
            *,
            known: bool,
    ) -> bool:
        forward = context.tx_log.topics[0] == SLASHING_WITHDRAWAL_COMPLETED
        for i, entry in enumerate(logs):
            if (
                entry.topics[0] != RESTAKED_BEACON_CHAIN_ETH_WITHDRAWN or
                len(entry.topics) != 2 or len(entry.topics[1]) != 32 or
                entry.topics[1][:12] != bytes(12) or len(entry.data) != 32
            ):
                continue

            recipient = bytes_to_address(entry.topics[1])
            if withdrawer is not None and recipient != withdrawer:
                continue

            # The slashing-era manager withdraws to the staker from their own pod.
            if (
                forward and
                self.eigenpod_owner_mapping.get(entry.address, recipient) != recipient
            ):
                continue

            matched = self.base.is_tracked(recipient) and self._match_native_payout(
                context, entry.address, recipient, from_wei(int.from_bytes(entry.data)),
            )
            if matched or known:
                logs.pop(i)  # A known payout is valid even without its internal transfer.
                return True

        return False

    def _match_withdrawal_payout(
            self,
            context: DecoderContext,
            logs: list[EvmTxReceiptLog],
            withdrawal: EvmEvent | None = None,
    ) -> AssetWithSymbol | None:
        """Consume at most one payment per queue entry, using the amount actually paid.
        Without a local queue, identify strategies by their ExchangeRateEmitted event.
        """
        forward = context.tx_log.topics[0] == SLASHING_WITHDRAWAL_COMPLETED
        strategy = withdrawer = None
        if withdrawal is not None:
            assert withdrawal.extra_data is not None
            if not isinstance(strategy := withdrawal.extra_data.get('strategy'), str):
                return None

            withdrawer = withdrawal.extra_data.get('withdrawer')

        if strategy is None or strategy == BEACON_ETH_STRATEGY:
            if self._match_beacon_payout(context, logs, withdrawer, known=withdrawal is not None):
                return A_ETH.resolve_to_asset_with_symbol()
            if strategy is not None:
                return None

        if withdrawal is not None and not withdrawal.asset.is_evm_token():
            return None

        strategies = {strategy} if strategy is not None else {
            entry.address for entry in logs if entry.topics[0] == EXCHANGE_RATE_EMITTED
        }
        token = withdrawal.asset.resolve_to_evm_token() if withdrawal is not None else None
        for i, entry in enumerate(logs):
            if (
                entry.topics[0] != ERC20_OR_ERC721_TRANSFER or
                len(entry.topics) != 3 or len(entry.data) != 32 or
                (token is not None and entry.address != token.evm_address) or
                any(len(word) != 32 or word[:12] != bytes(12) for word in entry.topics[1:]) or
                (payer := bytes_to_address(entry.topics[1])) not in strategies or
                (raw_amount := int.from_bytes(entry.data)) == 0
            ):
                continue

            recipient = bytes_to_address(entry.topics[2])
            if withdrawer is not None and recipient != withdrawer:
                continue

            if not self.base.is_tracked(recipient):
                if token is not None and withdrawer is not None:
                    logs.pop(i)  # The staker is tracked but the withdrawer is not.
                    return token
                continue

            asset = token or self.base.get_or_create_evm_token(
                address=entry.address,
                encounter=TokenEncounterInfo(
                    description='Eigenlayer strategy token',
                    should_notify=False,
                ),
            )
            amount = token_normalized_value(token_amount=raw_amount, token=asset)
            notes = f'Withdraw {amount} {asset.symbol} from Eigenlayer'
            if forward:
                context.action_items.append(ActionItem(
                    action='transform',
                    from_event_type=HistoryEventType.RECEIVE,
                    from_event_subtype=HistoryEventSubType.NONE,
                    match_log_index=entry.log_index,
                    location_label=recipient,
                    asset=asset,
                    amount=amount,
                    to_event_type=HistoryEventType.WITHDRAWAL,
                    to_event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                    to_notes=notes,
                    to_counterparty=CPT_EIGENLAYER,
                ))
            else:
                for event in reversed(context.decoded_events):
                    if (
                        event.event_type == HistoryEventType.RECEIVE and
                        event.event_subtype == HistoryEventSubType.NONE and
                        event.counterparty is None and event.asset == asset and
                        event.address == payer and event.location_label == recipient and
                        event.amount == amount
                    ):
                        event.event_type = HistoryEventType.WITHDRAWAL
                        event.event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
                        event.counterparty = CPT_EIGENLAYER
                        event.notes = notes
                        break
                else:
                    continue

            logs.pop(i)
            return asset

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
            event = self.base.make_event(
                tx_ref=context.transaction.tx_hash,
                timestamp=context.transaction.timestamp,
                sequence_index=(
                    self.base.get_sequence_index(context.tx_log) if idx == 0
                    else self.base.get_additional_sequence_index(context.tx_log)
                ),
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
        """Resolve equally sized lists of strategies and shares in queue order."""
        underlying_tokens: list[AssetWithSymbol] = []
        underlying_amounts, calls = [], []
        beacon_indices = []
        encounter = TokenEncounterInfo(
            description='Eigenlayer strategy token',
            should_notify=False,
        )
        for idx, (strategy, shares) in enumerate(zip(strategies, shares_entries, strict=False)):
            if strategy == BEACON_ETH_STRATEGY:  # special address, not a contract:
                beacon_indices.append(idx)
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

        for idx in beacon_indices:
            underlying_tokens.insert(idx, A_ETH.resolve_to_asset_with_symbol())
            underlying_amounts.insert(idx, from_wei(shares_entries[idx]))

        return underlying_tokens, underlying_amounts

    def decode_delegation(self, context: DecoderContext) -> EvmDecodingOutput:
        """Decode events that delegate shares increase or decrease of an asset to an operator"""
        if not context.tx_log.topics:
            return DEFAULT_EVM_DECODING_OUTPUT

        if context.tx_log.topics[0] == OPERATOR_SHARES_INCREASED:
            verb, preposition = 'Delegate', 'to'
        elif context.tx_log.topics[0] == OPERATOR_SHARES_DECREASED:
            verb, preposition = 'Undelegate', 'from'
        elif context.tx_log.topics[0] in (WITHDRAWAL_QUEUED, SLASHING_WITHDRAWAL_QUEUED):
            return self._decode_withdrawal_queued(context)
        elif (
            context.tx_log.topics[0] in (WITHDRAWAL_COMPLETED, SLASHING_WITHDRAWAL_COMPLETED) and
            len(context.tx_log.topics) == 1 and len(context.tx_log.data) == 32
        ):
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
