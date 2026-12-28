from rotkehlchen.chain.evm.decoding.sushiswap.decoder import SushiswapCommonDecoder

from .constants import SUSHI_ROUTE_PROCESSORS


class SushiswapDecoder(SushiswapCommonDecoder):
    route_processors = (*SushiswapCommonDecoder.route_processors, *SUSHI_ROUTE_PROCESSORS)
