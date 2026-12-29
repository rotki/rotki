from rotkehlchen.chain.evm.decoding.summer_fi.decoder import SummerFiCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class SummerFiDecoder(SummerFiCommonDecoder):
    account_factory = string_to_evm_address('0x881CD31218f45a75F8ad543A3e1Af087f3986Ae0')
