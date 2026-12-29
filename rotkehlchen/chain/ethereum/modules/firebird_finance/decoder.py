from rotkehlchen.chain.evm.decoding.firebird_finance.decoder import FirebirdFinanceCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class FirebirdFinanceDecoder(FirebirdFinanceCommonDecoder):
    router_address = string_to_evm_address('0xe0C38b2a8D09aAD53f1C67734B9A95E43d5981c0')
