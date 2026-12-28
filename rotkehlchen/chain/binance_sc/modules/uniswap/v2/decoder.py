from rotkehlchen.chain.evm.decoding.uniswap.v2.decoder import Uniswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Uniswapv2Decoder(Uniswapv2CommonDecoder):
    router_address = string_to_evm_address('0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24')
    factory_address = string_to_evm_address('0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6')
