from rotkehlchen.chain.evm.decoding.uniswap.v2.decoder import Uniswapv2CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class Uniswapv2Decoder(Uniswapv2CommonDecoder):
    router_address = string_to_evm_address('0xedf6066a2b290C185783862C7F4776A2C8077AD1')
    factory_address = string_to_evm_address('0x9e5A52f57b3038F1B8EeE45F28b3C1967e22799C')
