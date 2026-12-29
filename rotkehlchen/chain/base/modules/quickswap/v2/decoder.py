from rotkehlchen.chain.evm.decoding.quickswap.v2.decoder import Quickswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Quickswapv2Decoder(Quickswapv2CommonDecoder):
    router_address = string_to_evm_address('0x4a012af2b05616Fb390ED32452641C3F04633bb5')
    factory_address = string_to_evm_address('0xEC6540261aaaE13F236A032d454dc9287E52e56A')
