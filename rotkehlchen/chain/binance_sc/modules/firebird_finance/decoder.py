from rotkehlchen.chain.evm.decoding.firebird_finance.decoder import FirebirdFinanceCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class FirebirdFinanceDecoder(FirebirdFinanceCommonDecoder):
    router_address = string_to_evm_address('0x92e4F29Be975C1B1eB72E77De24Dccf11432a5bd')
