import logging
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.constants import BURN_TOPIC, MINT_TOPIC
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    ActionItem,
    DecoderContext,
    EvmDecodingOutput,
)
from rotkehlchen.chain.evm.decoding.sushiswap.constants import REDSNWAP_ROUTE_PROCESSOR_TOPIC
from rotkehlchen.chain.evm.decoding.sushiswap.decoder import SushiswapCommonDecoder
from rotkehlchen.chain.evm.decoding.uniswap.v2.constants import UNISWAP_V2_SWAP_SIGNATURE
from rotkehlchen.chain.evm.decoding.uniswap.v2.utils import (
    decode_uniswap_like_deposit_and_withdrawals,
    decode_uniswap_v2_like_swap,
)
from rotkehlchen.chain.evm.types import ChecksumEvmAddress, string_to_evm_address
from rotkehlchen.logging import RotkehlchenLogsAdapter

from .constants import CPT_SUSHISWAP, CPT_SUSHISWAP_V2

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EvmTransaction

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

SUSHISWAP_ROUTER: Final = string_to_evm_address('0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F')
SUSHISWAP_REDSNWAP_ROUTE_PROCESSORS: Final = (  # https://docs.sushi.com/aggregator/introduction
    string_to_evm_address('0x3B0AA7d38Bf3C103bf02d1De2E37568cBED3D6e8'),
    string_to_evm_address('0xd2b37aDE14708bf18904047b1E31F8166d39612b'),
    string_to_evm_address('0x3Ced11c610556e5292fBC2e75D68c3899098C14C'),
    string_to_evm_address('0x2905d7e4D048d29954F81b02171DD313F457a4a4'),
)
SUSHISWAP_V2_FACTORY: Final = string_to_evm_address('0xC0AEe478e3658e2610c5F7A4A2E1777cE9e4f2Ac')
SUSHISWAP_V2_INIT_CODE_HASH: Final = '0xe18a34eb0e04b04f7a0ac29a6e80748dca96319b42c54d679cb821dca90c6303'  # noqa: E501


class SushiswapDecoder(SushiswapCommonDecoder):
    route_processors = SUSHISWAP_REDSNWAP_ROUTE_PROCESSORS

    def _maybe_decode_v2_swap(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],  # pylint: disable=unused-argument
            all_logs: list[EvmTxReceiptLog],  # pylint: disable=unused-argument
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        if tx_log.topics[0] == UNISWAP_V2_SWAP_SIGNATURE and transaction.to_address == SUSHISWAP_ROUTER:  # noqa: E501
            return decode_uniswap_v2_like_swap(
                tx_log=tx_log,
                decoded_events=decoded_events,
                transaction=transaction,
                counterparty=CPT_SUSHISWAP_V2,
                router_address=SUSHISWAP_ROUTER,
                database=self.node_inquirer.database,
                evm_inquirer=self.node_inquirer,
                notify_user=self.notify_user,
            )
        return DEFAULT_EVM_DECODING_OUTPUT

    def _maybe_decode_v2_liquidity_addition_and_removal(
            self,
            token: EvmToken | None,  # pylint: disable=unused-argument
            tx_log: EvmTxReceiptLog,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            action_items: list[ActionItem],  # pylint: disable=unused-argument
            all_logs: list[EvmTxReceiptLog],
            strict: bool = False,  # pylint: disable=unused-argument
    ) -> EvmDecodingOutput:
        if (topic := tx_log.topics[0]) not in (MINT_TOPIC, BURN_TOPIC):
            return DEFAULT_EVM_DECODING_OUTPUT

        return decode_uniswap_like_deposit_and_withdrawals(
            tx_log=tx_log,
            decoded_events=decoded_events,
            all_logs=all_logs,
            is_deposit=topic == MINT_TOPIC,
            counterparty=CPT_SUSHISWAP_V2,
            database=self.node_inquirer.database,
            evm_inquirer=self.node_inquirer,
            factory_address=SUSHISWAP_V2_FACTORY,
            init_code_hash=SUSHISWAP_V2_INIT_CODE_HASH,
            tx_hash=transaction.tx_hash,
        )

    def _decode_redsnwap_event(self, context: DecoderContext) -> EvmDecodingOutput:
        """Identify Sushiswap RedSnwap swap events for post-processing."""
        if context.tx_log.topics[0] != REDSNWAP_ROUTE_PROCESSOR_TOPIC:
            return DEFAULT_EVM_DECODING_OUTPUT

        return EvmDecodingOutput(matched_counterparty=CPT_SUSHISWAP)

    def _handle_post_decoding(
            self,
            transaction: EvmTransaction,
            decoded_events: list[EvmEvent],
            all_logs: list[EvmTxReceiptLog],
    ) -> list[EvmEvent]:
        """Process RedSnwap swap events to create proper trade events and fees.
        See: https://docs.sushi.com/contracts/red-snwapper
        """
        for tx_log in all_logs:
            if len(tx_log.topics) != 0 and tx_log.topics[0] == REDSNWAP_ROUTE_PROCESSOR_TOPIC:
                return self._handle_redsnwap_post_decoding(
                    tx_log=tx_log,
                    transaction=transaction,
                    decoded_events=decoded_events,
                    all_logs=all_logs,
                )

        log.error(
            'Failed to find REDSNWAP_ROUTE_PROCESSOR_TOPIC in transaction %s. '
            'This should not happen',
            transaction,
        )
        return decoded_events

    # -- DecoderInterface methods

    def decoding_rules(self) -> list[Callable]:
        return [
            self._maybe_decode_v2_swap,
            self._maybe_decode_v2_liquidity_addition_and_removal,
        ]

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return dict.fromkeys(self.route_processors, (self._decode_redsnwap_event,))

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_SUSHISWAP_V2,
            label='Sushiswap',
            image='sushiswap.svg',
        ), CounterpartyDetails(
            identifier=CPT_SUSHISWAP,
            label='Sushiswap',
            image='sushiswap.svg',
        ))
