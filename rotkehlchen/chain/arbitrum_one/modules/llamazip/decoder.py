from typing import Final

from rotkehlchen.chain.evm.decoding.llamazip.decoder import LlamazipCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address

ROUTER_ADDRESSES: Final = (
    string_to_evm_address('0x5279EBC4e5BA9eA09F19ADE49F2Bc98339aeA4d7'),
    string_to_evm_address('0x973bf562407766e77f885c1cd1a8060e5303C745'),
)


class LlamazipDecoder(LlamazipCommonDecoder):
    router_addresses = ROUTER_ADDRESSES
