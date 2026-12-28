from rotkehlchen.chain.ethereum.modules.paraswap.v5.constants import PARASWAP_AUGUSTUS_ROUTER
from rotkehlchen.chain.evm.decoding.paraswap.v5.decoder import Paraswapv5CommonDecoder
from rotkehlchen.chain.polygon_pos.modules.paraswap.v5.constants import PARASWAP_FEE_CLAIMER


class Paraswapv5Decoder(Paraswapv5CommonDecoder):
    router_address = PARASWAP_AUGUSTUS_ROUTER
    fee_receiver_address = PARASWAP_FEE_CLAIMER
