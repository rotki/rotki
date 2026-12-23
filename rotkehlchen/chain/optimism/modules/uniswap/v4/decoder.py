from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.decoding.uniswap.v4.constants import UNISWAP_V4_POSITION_MANAGERS
from rotkehlchen.chain.evm.decoding.uniswap.v4.decoder import Uniswapv4CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.chain.optimism.node_inquirer import OptimismInquirer
    from rotkehlchen.user_messages import MessagesAggregator


class Uniswapv4Decoder(Uniswapv4CommonDecoder):

    def __init__(
            self,
            optimism_inquirer: OptimismInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(
            evm_inquirer=optimism_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            pool_manager=string_to_evm_address('0x9a13F98Cb987694C9F086b1F5eB990EeA8264Ec3'),
            position_manager=UNISWAP_V4_POSITION_MANAGERS[ChainID.OPTIMISM],
            universal_routers={
                string_to_evm_address('0x851116D9223fabED8E56C0E6b8Ad0c31d98B3507'),  # v2.0
                string_to_evm_address('0xC09255D86DB563cBc11C2fCf4a0C512e160111B4'),  # v2.1.2
            },
        )
