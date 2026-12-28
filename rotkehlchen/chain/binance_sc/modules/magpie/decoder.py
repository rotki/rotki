from rotkehlchen.chain.evm.decoding.magpie.decoder import MagpieCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class MagpieDecoder(MagpieCommonDecoder):
    router_addresses = (
        string_to_evm_address('0x29Ed0a2F22a92Ff84A7F196785Ca6b0D21AEeC62'),  # v3.1
    )
