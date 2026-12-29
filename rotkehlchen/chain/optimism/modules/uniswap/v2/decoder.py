from rotkehlchen.chain.evm.decoding.uniswap.v2.decoder import Uniswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Uniswapv2Decoder(Uniswapv2CommonDecoder):
    router_address = string_to_evm_address('0x4A7b5Da61326A6379179b40d00F57E5bbDC962c2')
    factory_address = string_to_evm_address('0x0c3c1c532F1e39EdF36BE9Fe0bE1410313E074Bf')
