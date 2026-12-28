from rotkehlchen.chain.evm.decoding.magpie.decoder import MagpieCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class MagpieDecoder(MagpieCommonDecoder):
    router_addresses = (
        string_to_evm_address('0x9eE06954418687C6fb3a9966F7c46E0A245F0183'),  # v3.1
    )
