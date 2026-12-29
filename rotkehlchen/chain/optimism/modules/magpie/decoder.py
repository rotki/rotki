from rotkehlchen.chain.evm.decoding.magpie.decoder import MagpieCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class MagpieDecoder(MagpieCommonDecoder):
    router_addresses = (
        string_to_evm_address('0xA6E941eaB67569ca4522f70d343714fF51d571c4'),  # v3.1
    )
