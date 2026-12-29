from rotkehlchen.chain.evm.decoding.firebird_finance.decoder import FirebirdFinanceCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class FirebirdFinanceDecoder(FirebirdFinanceCommonDecoder):
    router_address = string_to_evm_address('0xb31D1B1eA48cE4Bf10ed697d44B747287E785Ad4')
