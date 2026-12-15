from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.utils import token_normalized_value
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
from rotkehlchen.utils.misc import bytes_to_address, from_wei

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction


# https://github.com/Uniswap/v1-contracts/blob/c10c08d81d6114f694baa8bd32f555a40f6264da/contracts/uniswap_exchange.vy#L13
TOKEN_PURCHASE: Final = b'\xcd`\xaau\xde\xa3\x07/\xbc\x07\xaem}\x85k]\xc5\xf4\xee\xe8\x88T\xf5\xb4\xab\xf7\xb6\x80\xef\x8b\xc5\x0f'  # noqa: E501
# https://github.com/Uniswap/v1-contracts/blob/c10c08d81d6114f694baa8bd32f555a40f6264da/contracts/uniswap_exchange.vy#L14
ETH_PURCHASE: Final = b'\x7f@\x91\xb4l3\xe9\x18\xa0\xf3\xaaB0vA\xd1{\xb6p)BzSi\xe5K59\x84#\x87\x05'


@dataclass(frozen=True)
class _SwapLeg:
    pool: ChecksumEvmAddress
    raw_amount: int
    is_eth: bool = False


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

    def _swaps(
            self,
            logs: list[EvmTxReceiptLog],
    ) -> Iterator[tuple[ChecksumEvmAddress, _SwapLeg, _SwapLeg]]:
        """Join routed purchases by the sending pool and exact intermediate wei amount."""
        token_buys: dict[tuple[ChecksumEvmAddress, int], deque[_SwapLeg]] = defaultdict(deque)
        token_sales: list[tuple[ChecksumEvmAddress, _SwapLeg, int]] = []
        for log in logs:
            if len(log.topics) != 4 or log.topics[0] not in (ETH_PURCHASE, TOKEN_PURCHASE):
                continue

            buyer = bytes_to_address(log.topics[1])
            sold, bought = int.from_bytes(log.topics[2]), int.from_bytes(log.topics[3])
            if log.topics[0] == TOKEN_PURCHASE:
                token_buys[buyer, sold].append(_SwapLeg(log.address, bought))
            else:
                token_sales.append((buyer, _SwapLeg(log.address, sold), bought))

        for buyer, spend, wei in token_sales:
            # Even an untracked sale consumes its corresponding pool-to-pool purchase.
            routed = token_buys.get((spend.pool, wei))
            receive = routed.popleft() if routed else _SwapLeg(spend.pool, wei, is_eth=True)
            if self.base.is_tracked(buyer):
                yield buyer, spend, receive

        for (buyer, wei), purchases in token_buys.items():
            if self.base.is_tracked(buyer):
                for receive in purchases:
                    yield buyer, _SwapLeg(receive.pool, wei, is_eth=True), receive

    def _find_transfer(
            self,
            events: list[EvmEvent],
            event_type: HistoryEventType,
            leg: _SwapLeg,
            participant: ChecksumEvmAddress | None,
    ) -> EvmEvent | None:
        """A missing participant allows a custom tracked recipient after exact matches."""
        for event in events:
            if (
                event.event_type != event_type or
                event.event_subtype != HistoryEventSubType.NONE or
                event.address != leg.pool or (event.asset == A_ETH) != leg.is_eth or
                event.location_label is None
            ):
                continue
            if participant is None:
                if not self.base.is_tracked(string_to_evm_address(event.location_label)):
                    continue
            elif event.location_label != participant:
                continue

            if leg.is_eth:
                amount = from_wei(leg.raw_amount)
            else:
                try:
                    token = event.asset.resolve_to_evm_token()
                except (UnknownAsset, WrongAssetType):
                    self.notify_user(event=event, counterparty=CPT_UNISWAP_V1)
                    continue
                amount = token_normalized_value(leg.raw_amount, token)

            if event.amount == amount:
                return event

        return None

    @staticmethod
    def _refunded_spend(
            events: list[EvmEvent],
            buyer: ChecksumEvmAddress,
            leg: _SwapLeg,
    ) -> EvmEvent | None:
        """Net an exact-output ETH purchase only when the pool returned the excess to its buyer."""
        net = from_wei(leg.raw_amount)
        spends: list[EvmEvent] = []
        refunds: dict[FVal, list[EvmEvent]] = defaultdict(list)
        for event in events:
            if (
                event.asset != A_ETH or event.address != leg.pool or
                event.location_label != buyer or event.event_subtype != HistoryEventSubType.NONE
            ):
                continue
            if event.event_type == HistoryEventType.SPEND and event.amount > net:
                spends.append(event)
            elif event.event_type == HistoryEventType.RECEIVE:
                refunds[event.amount].append(event)

        matches = (
            (spend, refund) for spend in spends for refund in refunds.get(spend.amount - net, ())
        )
        if (match := next(matches, None)) is None or next(matches, None) is not None:
            return None

        spend, refund = match
        events.remove(refund)
        spend.amount = net
        return spend

    def _post_decoding(
            self,
            transaction: EvmTransaction,  # pylint: disable=unused-argument
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Match complete swaps before changing either leg. TRADE events cannot match twice."""
        swaps = list(self._swaps(all_logs))
        for custom_recipient in (False, True):
            pending = []
            for buyer, sold, bought in swaps:
                receive = self._find_transfer(
                    decoded_events, HistoryEventType.RECEIVE, bought,
                    None if custom_recipient else buyer,
                )
                if receive is None:
                    pending.append((buyer, sold, bought))
                    continue

                spend = self._find_transfer(decoded_events, HistoryEventType.SPEND, sold, buyer)
                if spend is None and sold.is_eth:
                    spend = self._refunded_spend(decoded_events, buyer, sold)
                if spend is None:
                    continue

                spend.event_type = receive.event_type = HistoryEventType.TRADE
                spend.event_subtype = HistoryEventSubType.SPEND
                receive.event_subtype = HistoryEventSubType.RECEIVE
                spend.counterparty = receive.counterparty = CPT_UNISWAP_V1
                spend.notes = f'Swap {spend.amount} {spend.asset.symbol_or_name()} in uniswap-v1 from {buyer}'  # noqa: E501
                receive.notes = f'Receive {receive.amount} {receive.asset.symbol_or_name()} from uniswap-v1 swap in {receive.location_label}'  # noqa: E501
                maybe_reshuffle_events(ordered_events=[spend, receive], events_list=decoded_events)

            swaps = pending

        return decoded_events

    # -- DecoderInterface methods

    def decoding_rules(self) -> list[Callable]:
        return [self._maybe_decode_swap]

    def post_decoding_rules(self) -> dict[str, list[tuple[int, Callable]]]:
        return {CPT_UNISWAP_V1: [(0, self._post_decoding)]}

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails.from_versioned_counterparty(
            counterparty=CPT_UNISWAP_V1,
            image=UNISWAP_ICON,
        ),)
