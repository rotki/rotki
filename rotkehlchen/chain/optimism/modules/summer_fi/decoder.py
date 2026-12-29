from rotkehlchen.chain.evm.decoding.summer_fi.decoder import SummerFiCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class SummerFiDecoder(SummerFiCommonDecoder):
    account_factory = string_to_evm_address('0xaaf64927BaFe68E389DE3627AA6b52D81bdA2323')
