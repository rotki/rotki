from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.decoding.uniswap.v4.constants import UNISWAP_V4_POSITION_MANAGERS
from rotkehlchen.chain.evm.decoding.uniswap.v4.decoder import Uniswapv4CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from rotkehlchen.chain.base.node_inquirer import BaseInquirer
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.user_messages import MessagesAggregator


class Uniswapv4Decoder(Uniswapv4CommonDecoder):

    def __init__(
            self,
            base_inquirer: BaseInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(
            evm_inquirer=base_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            pool_manager=string_to_evm_address('0x498581fF718922c3f8e6A244956aF099B2652b2b'),
            position_manager=UNISWAP_V4_POSITION_MANAGERS[ChainID.BASE],
            universal_routers={
                string_to_evm_address('0x6fF5693b99212Da76ad316178A184AB56D299b43'),  # v2.0
                string_to_evm_address('0xd6145b2D3F379919E8CdEda7B97e37c4b2Ca9c40'),  # v2.1.2
            },
        )
