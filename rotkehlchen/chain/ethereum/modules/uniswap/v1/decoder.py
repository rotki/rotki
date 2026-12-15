import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.utils import asset_normalized_value
from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.evm.decoding.interfaces import EvmDecoderInterface
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V1, UNISWAP_ICON
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# https://github.com/Uniswap/v1-contracts/blob/c10c08d81d6114f694baa8bd32f555a40f6264da/contracts/uniswap_exchange.vy#L13
TOKEN_PURCHASE: Final = b'\xcd`\xaau\xde\xa3\x07/\xbc\x07\xaem}\x85k]\xc5\xf4\xee\xe8\x88T\xf5\xb4\xab\xf7\xb6\x80\xef\x8b\xc5\x0f'  # noqa: E501
# https://github.com/Uniswap/v1-contracts/blob/c10c08d81d6114f694baa8bd32f555a40f6264da/contracts/uniswap_exchange.vy#L14
ETH_PURCHASE: Final = b'\x7f@\x91\xb4l3\xe9\x18\xa0\xf3\xaaB0vA\xd1{\xb6p)BzSi\xe5K59\x84#\x87\x05'


@dataclass(frozen=True)
class _UniswapV1Log:
    pool: ChecksumEvmAddress
    buyer: ChecksumEvmAddress
    eth_amount: FVal
    raw_token_amount: int


class Uniswapv1Decoder(EvmDecoderInterface):

    def _maybe_decode_swap(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,  # pylint: disable=unused-argument
            decoded_events: list[EvmEvent],  # pylint: disable=unused-argument
            action_items: list[ActionItem],  # pylint: disable=unused-argument
            all_logs: list[EvmTxReceiptLog],  # pylint: disable=unused-argument
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        """Detect Uniswap V1 swap logs and defer leg correlation to post-decoding so both
        log orders (transfer before or after EthPurchase/TokenPurchase) are handled uniformly."""
        if tx_log.topics[0] in (TOKEN_PURCHASE, ETH_PURCHASE):
            return EvmDecodingOutput(matched_counterparty=CPT_UNISWAP_V1, process_swaps=True)
        return DEFAULT_EVM_DECODING_OUTPUT

    def _find_token_event(
            self,
            decoded_events: list[EvmEvent],
            consumed_event_ids: set[int],
            event_type: HistoryEventType,
            pool: ChecksumEvmAddress,
            raw_token_amount: int,
            participant: ChecksumEvmAddress,
            *,
            allow_other_tracked_recipient: bool = False,
    ) -> tuple[EvmEvent, str] | None:
        """Find an unconsumed plain ERC20 transfer event matching pool, participant, and amount."""
        fallback: tuple[EvmEvent, str] | None = None
        for event in decoded_events:
            if (
                id(event) in consumed_event_ids or
                event.event_type != event_type or
                event.event_subtype != HistoryEventSubType.NONE or
                event.address != pool or
                event.asset == A_ETH
            ):
                continue

            if event.location_label != participant:
                if not allow_other_tracked_recipient or fallback is not None:
                    continue
                if event.location_label is None or not self.base.is_tracked(string_to_evm_address(event.location_label)):  # noqa: E501
                    continue

            try:
                crypto_asset = event.asset.resolve_to_crypto_asset()
            except (UnknownAsset, WrongAssetType):
                self.notify_user(event=event, counterparty=CPT_UNISWAP_V1)
                continue

            if asset_normalized_value(amount=raw_token_amount, asset=crypto_asset) != event.amount:
                continue

            if event.location_label == participant:
                return event, crypto_asset.symbol
            fallback = (event, crypto_asset.symbol)

        return fallback

    def _find_eth_event(
            self,
            decoded_events: list[EvmEvent],
            consumed_event_ids: set[int],
            event_type: HistoryEventType,
            pool: ChecksumEvmAddress,
            eth_amount: FVal,
            participant: ChecksumEvmAddress,
            *,
            allow_other_tracked_recipient: bool = False,
    ) -> EvmEvent | None:
        """Find an unconsumed plain ETH transfer event matching pool, participant, and amount."""
        fallback: EvmEvent | None = None
        for event in decoded_events:
            if (
                id(event) in consumed_event_ids or
                event.event_type != event_type or
                event.event_subtype != HistoryEventSubType.NONE or
                event.address != pool or
                event.asset != A_ETH or
                event.amount != eth_amount
            ):
                continue

            if event.location_label == participant:
                return event
            if (
                allow_other_tracked_recipient and
                fallback is None and
                event.location_label is not None and
                self.base.is_tracked(string_to_evm_address(event.location_label))
            ):
                fallback = event

        return fallback

    @staticmethod
    def _mark_spend_and_receive(
            out_event: EvmEvent,
            out_symbol: str,
            in_event: EvmEvent,
            in_symbol: str,
            decoded_events: list[EvmEvent],
            consumed_event_ids: set[int],
    ) -> None:
        out_event.event_type = HistoryEventType.TRADE
        out_event.event_subtype = HistoryEventSubType.SPEND
        out_event.counterparty = CPT_UNISWAP_V1
        out_event.notes = f'Swap {out_event.amount} {out_symbol} in uniswap-v1 from {out_event.location_label}'  # noqa: E501

        in_event.event_type = HistoryEventType.TRADE
        in_event.event_subtype = HistoryEventSubType.RECEIVE
        in_event.counterparty = CPT_UNISWAP_V1
        in_event.notes = f'Receive {in_event.amount} {in_symbol} from uniswap-v1 swap in {in_event.location_label}'  # noqa: E501

        consumed_event_ids.add(id(out_event))
        consumed_event_ids.add(id(in_event))
        maybe_reshuffle_events(ordered_events=[out_event, in_event], events_list=decoded_events)

    def _post_decoding(
            self,
            transaction: EvmTransaction,  # pylint: disable=unused-argument
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Correlate Uniswap V1 `EthPurchase` and `TokenPurchase` logs with plain transfer events.

        Handles all three Uniswap V1 swap flows regardless of log order:
        1. Token -> Token (`EthPurchase` on pool A paired with `TokenPurchase` on pool B where
           `token_purchase.buyer == pool_a` and `eth_bought == eth_sold`).
        2. Token -> ETH (`EthPurchase` alone).
        3. ETH -> Token (`TokenPurchase` alone).
        """
        eth_asset = A_ETH.resolve_to_crypto_asset()
        eth_purchases: list[_UniswapV1Log] = []
        token_purchases: list[_UniswapV1Log] = []
        for tx_log in all_logs:
            if len(tx_log.topics) < 4:
                continue
            if tx_log.topics[0] == ETH_PURCHASE:
                eth_purchases.append(_UniswapV1Log(
                    pool=tx_log.address,
                    buyer=bytes_to_address(tx_log.topics[1]),
                    raw_token_amount=int.from_bytes(tx_log.topics[2]),
                    eth_amount=asset_normalized_value(
                        amount=int.from_bytes(tx_log.topics[3]),
                        asset=eth_asset,
                    ),
                ))
            elif tx_log.topics[0] == TOKEN_PURCHASE:
                token_purchases.append(_UniswapV1Log(
                    pool=tx_log.address,
                    buyer=bytes_to_address(tx_log.topics[1]),
                    eth_amount=asset_normalized_value(
                        amount=int.from_bytes(tx_log.topics[2]),
                        asset=eth_asset,
                    ),
                    raw_token_amount=int.from_bytes(tx_log.topics[3]),
                ))

        consumed_event_ids: set[int] = set()
        paired_eth_indices: set[int] = set()
        paired_token_indices: set[int] = set()

        # 1. Token -> Token swaps: pool A emits EthPurchase(buyer=user, eth_bought=E) and calls
        #    pool B which emits TokenPurchase(buyer=pool_a, eth_sold=E).
        for ep_idx, ep in enumerate(eth_purchases):
            if not self.base.is_tracked(ep.buyer):
                continue
            for tp_idx, tp in enumerate(token_purchases):
                if (
                    tp_idx in paired_token_indices or
                    tp.buyer != ep.pool or
                    tp.eth_amount != ep.eth_amount
                ):
                    continue
                out_match = self._find_token_event(
                    decoded_events=decoded_events,
                    consumed_event_ids=consumed_event_ids,
                    event_type=HistoryEventType.SPEND,
                    pool=ep.pool,
                    raw_token_amount=ep.raw_token_amount,
                    participant=ep.buyer,
                )
                in_match = self._find_token_event(
                    decoded_events=decoded_events,
                    consumed_event_ids=consumed_event_ids,
                    event_type=HistoryEventType.RECEIVE,
                    pool=tp.pool,
                    raw_token_amount=tp.raw_token_amount,
                    participant=ep.buyer,
                    allow_other_tracked_recipient=True,
                )
                if out_match is not None and in_match is not None:
                    self._mark_spend_and_receive(
                        out_event=out_match[0],
                        out_symbol=out_match[1],
                        in_event=in_match[0],
                        in_symbol=in_match[1],
                        decoded_events=decoded_events,
                        consumed_event_ids=consumed_event_ids,
                    )
                    paired_eth_indices.add(ep_idx)
                    paired_token_indices.add(tp_idx)
                    break

        # 2. Token -> ETH swaps (`EthPurchase`).
        for ep_idx, ep in enumerate(eth_purchases):
            if ep_idx in paired_eth_indices or not self.base.is_tracked(ep.buyer):
                continue
            out_match = self._find_token_event(
                decoded_events=decoded_events,
                consumed_event_ids=consumed_event_ids,
                event_type=HistoryEventType.SPEND,
                pool=ep.pool,
                raw_token_amount=ep.raw_token_amount,
                participant=ep.buyer,
            )
            in_event = self._find_eth_event(
                decoded_events=decoded_events,
                consumed_event_ids=consumed_event_ids,
                event_type=HistoryEventType.RECEIVE,
                pool=ep.pool,
                eth_amount=ep.eth_amount,
                participant=ep.buyer,
                allow_other_tracked_recipient=True,
            )
            if out_match is not None and in_event is not None:
                self._mark_spend_and_receive(
                    out_event=out_match[0],
                    out_symbol=out_match[1],
                    in_event=in_event,
                    in_symbol=eth_asset.symbol,
                    decoded_events=decoded_events,
                    consumed_event_ids=consumed_event_ids,
                )

        # 3. ETH -> Token swaps (`TokenPurchase`).
        for tp_idx, tp in enumerate(token_purchases):
            if tp_idx in paired_token_indices or not self.base.is_tracked(tp.buyer):
                continue
            out_event = self._find_eth_event(
                decoded_events=decoded_events,
                consumed_event_ids=consumed_event_ids,
                event_type=HistoryEventType.SPEND,
                pool=tp.pool,
                eth_amount=tp.eth_amount,
                participant=tp.buyer,
            )
            in_match = self._find_token_event(
                decoded_events=decoded_events,
                consumed_event_ids=consumed_event_ids,
                event_type=HistoryEventType.RECEIVE,
                pool=tp.pool,
                raw_token_amount=tp.raw_token_amount,
                participant=tp.buyer,
                allow_other_tracked_recipient=True,
            )
            if out_event is not None and in_match is not None:
                self._mark_spend_and_receive(
                    out_event=out_event,
                    out_symbol=eth_asset.symbol,
                    in_event=in_match[0],
                    in_symbol=in_match[1],
                    decoded_events=decoded_events,
                    consumed_event_ids=consumed_event_ids,
                )

        return decoded_events

    # -- DecoderInterface methods

    def decoding_rules(self) -> list[Callable]:
        return [
            self._maybe_decode_swap,
        ]

    def post_decoding_rules(self) -> dict[str, list[tuple[int, Callable]]]:
        return {CPT_UNISWAP_V1: [(0, self._post_decoding)]}

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails.from_versioned_counterparty(
            counterparty=CPT_UNISWAP_V1,
            image=UNISWAP_ICON,
        ),)
