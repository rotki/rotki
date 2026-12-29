from rotkehlchen.chain.evm.decoding.quickswap.v2.decoder import Quickswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Quickswapv2Decoder(Quickswapv2CommonDecoder):
    router_address = string_to_evm_address('0xa5E0829CaCEd8fFDD4De3c43696c57F7D7A678ff')
    factory_address = string_to_evm_address('0x5757371414417b8C6CAad45bAeF941aBc7d3Ab32')
