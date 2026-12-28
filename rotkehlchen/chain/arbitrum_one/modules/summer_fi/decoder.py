from rotkehlchen.chain.evm.decoding.summer_fi.decoder import SummerFiCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class SummerFiDecoder(SummerFiCommonDecoder):
    account_factory = string_to_evm_address('0xCcB155E5B2A3201d5e10EdAa6e9F908871d1722B')
