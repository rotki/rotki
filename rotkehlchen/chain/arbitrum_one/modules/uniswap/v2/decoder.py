from rotkehlchen.chain.evm.decoding.uniswap.v2.decoder import Uniswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Uniswapv2Decoder(Uniswapv2CommonDecoder):
    router_address = string_to_evm_address('0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24')
    factory_address = string_to_evm_address('0xf1D7CC64Fb4452F05c498126312eBE29f30Fbcf9')
