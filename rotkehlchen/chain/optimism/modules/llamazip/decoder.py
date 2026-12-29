from typing import Final

from rotkehlchen.chain.evm.decoding.llamazip.decoder import LlamazipCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address

ROUTER_ADDRESSES: Final = (
    string_to_evm_address('0x6f9d14Cf4A06Dd9C70766Bd161cf8d4387683E1b'),
)


class LlamazipDecoder(LlamazipCommonDecoder):
    router_addresses = ROUTER_ADDRESSES
