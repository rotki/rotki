import logging
from bisect import bisect_right
from typing import TYPE_CHECKING, Any

from rotkehlchen.assets.utils import token_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.constants import REWARD_PAID_TOPIC_V2
from rotkehlchen.chain.evm.decoding.constants import STAKED, WITHDRAWN
from rotkehlchen.chain.evm.decoding.interfaces import MerkleClaimDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import bytes_to_address

from .constants import (
    CPT_HARVEST_FINANCE,
    FARM_STAKED,
    FARM_TOKEN_ID,
    GRAIN_TOKEN_ID,
    HARVEST_AUTO_STAKE,
    HARVEST_GRAIN_CLAIM,
    HARVEST_MIGRATED,
    HARVEST_REWARD_POOLS,
)

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class HarvestFinanceDecoder(MerkleClaimDecoderInterface):

    def _decode_staking_pool(
            self,
            context: DecoderContext,
            share_id: str,
    ) -> EvmDecodingOutput:
        log_entry = context.tx_log
        if (
            len(log_entry.topics) != 2 or
            len(log_entry.topics[1]) != 32 or
            log_entry.topics[1][:12] != bytes(12)
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        topic, data = log_entry.topics[0], log_entry.data
        share_data = None
        if log_entry.address == HARVEST_AUTO_STAKE:
            if topic == FARM_STAKED and len(data) == 160:
                # The transfer pays FARM. The shares are internal to AutoStake.
                if (
                    (rate := int.from_bytes(data[64:96])) == 0 or
                    (shares := int.from_bytes(data[32:64])) == 0 or
                    int.from_bytes(data[:32]) * 10**18 // rate != shares or
                    (new_rate := int.from_bytes(data[96:128])) == 0
                ):
                    return DEFAULT_EVM_DECODING_OUTPUT

                # balanceOf = floor(total shares * new rate / 1e18). Recover
                # the unique integer share count, including earlier deposits.
                balance = int.from_bytes(data[128:])
                total = (balance * 10**18 + new_rate - 1) // new_rate
                if (
                    total < shares or total * new_rate // 10**18 != balance or
                    (total + 1) * new_rate // 10**18 == balance
                ):
                    return DEFAULT_EVM_DECODING_OUTPUT

                share_data = {
                    'harvest_shares_before': str(total - shares),
                    'harvest_shares_after': str(total),
                }
                topic = STAKED
            elif topic != WITHDRAWN or len(data) != 32:
                return DEFAULT_EVM_DECODING_OUTPUT
        elif topic not in (STAKED, WITHDRAWN, REWARD_PAID_TOPIC_V2) or len(data) != 32:
            return DEFAULT_EVM_DECODING_OUTPUT

        if (
            (raw_amount := int.from_bytes(data[:32])) == 0 or
            not self.base.is_tracked(user := bytes_to_address(log_entry.topics[1]))
        ):
            return DEFAULT_EVM_DECODING_OUTPUT

        if log_entry.topics[0] == STAKED:
            # migrateStakeFor emits Staked for shares the pool already holds. The
            # same contract emits Migrated immediately after it with the new amount.
            idx = bisect_right(
                context.all_logs, log_entry.log_index, key=lambda x: x.log_index,
            )
            if (
                idx < len(context.all_logs) and
                (entry := context.all_logs[idx]).address == log_entry.address and
                entry.topics == [HARVEST_MIGRATED, log_entry.topics[1]] and
                entry.data[32:] == log_entry.data
            ):
                return DEFAULT_EVM_DECODING_OUTPUT

        asset_id = FARM_TOKEN_ID if topic == REWARD_PAID_TOPIC_V2 else share_id
        direction = HistoryEventType.SPEND if topic == STAKED else HistoryEventType.RECEIVE
        matched = None
        for event in context.decoded_events:
            if (
                event.event_type == direction and
                event.event_subtype == HistoryEventSubType.NONE and
                event.counterparty is None and
                event.address == log_entry.address and
                event.location_label == user and
                event.asset.identifier == asset_id and
                event.amount == token_normalized_value(raw_amount, event.asset.resolve_to_evm_token())  # noqa: E501
            ):
                if matched is not None:
                    return DEFAULT_EVM_DECODING_OUTPUT  # ambiguous payment

                matched = event

        if matched is None:
            return DEFAULT_EVM_DECODING_OUTPUT

        matched.counterparty = CPT_HARVEST_FINANCE
        if share_data is not None:
            matched.extra_data = (matched.extra_data or {}) | share_data
        if topic == REWARD_PAID_TOPIC_V2:
            matched.event_subtype = HistoryEventSubType.REWARD
            matched.notes = f'Claim {matched.amount} FARM from Harvest Finance'
        else:
            matched.event_type = HistoryEventType.STAKING
            symbol = matched.asset.resolve_to_asset_with_symbol().symbol
            if topic == STAKED:
                matched.event_subtype = HistoryEventSubType.DEPOSIT_ASSET
                matched.notes = f'Stake {matched.amount} {symbol} in Harvest Finance'
            else:
                matched.event_subtype = HistoryEventSubType.REMOVE_ASSET
                matched.notes = f'Unstake {matched.amount} {symbol} from Harvest Finance'

        return DEFAULT_EVM_DECODING_OUTPUT

    # -- DecoderInterface methods

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            HARVEST_AUTO_STAKE: (self._decode_staking_pool, FARM_TOKEN_ID),
            HARVEST_GRAIN_CLAIM: (
                self._decode_merkle_claim,
                CPT_HARVEST_FINANCE,  # counterparty
                GRAIN_TOKEN_ID,  # token id
                18,  # token decimals
                'GRAIN from the harvest finance hack compensation airdrop',  # notes suffix
                'grain',
            ),
            **{
                address: (self._decode_staking_pool, share_id)
                for address, share_id in HARVEST_REWARD_POOLS.items()
            },
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_HARVEST_FINANCE,
            label='Harvest Finance',
            image='harvest.svg',
        ),)
