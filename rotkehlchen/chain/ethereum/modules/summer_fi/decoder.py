from rotkehlchen.chain.evm.decoding.summer_fi.decoder import SummerFiCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class SummerFiDecoder(SummerFiCommonDecoder):
    account_factory = string_to_evm_address('0xF7B75183A2829843dB06266c114297dfbFaeE2b6')
