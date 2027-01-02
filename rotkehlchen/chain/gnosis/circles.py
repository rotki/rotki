from functools import cache
from threading import Lock
from typing import Final

import rlp
from eth_utils import keccak

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.utils.hexbytes import hexstring_to_bytes

ERC20_LIFT: Final = string_to_evm_address('0x5F99a795dD2743C36D63511f0D4bc667e6d3cDB5')
GNOSIS_ERC20_PREFIX: Final = 'eip155:100/erc20:0x'
# ERC20Lift deploys wrappers with CREATE, starting at nonce 1. Its next nonce was
# 15354 at block 50090192. Leave room for new wrappers without requiring a network query.
_WRAPPER_LIMIT: Final = 32768
# The inbox requests several state counts concurrently. functools.cache alone can
# compute the full address set on each thread before the first result is stored.
_WRAPPER_LOCK: Final = Lock()


@cache
def _wrapper_addresses() -> frozenset[str]:
    """Derive the factory's addresses once, only for profiles with Gnosis price gaps."""
    factory = hexstring_to_bytes(ERC20_LIFT)
    return frozenset(
        keccak(rlp.encode([factory, nonce]))[-20:].hex()
        for nonce in range(1, _WRAPPER_LIMIT + 1)
    )


def is_circles_wrapper(identifier: str) -> bool:
    """Match both static and demurraging wrappers independently of token metadata."""
    if not identifier.startswith(GNOSIS_ERC20_PREFIX):
        return False

    with _WRAPPER_LOCK:
        return identifier[len(GNOSIS_ERC20_PREFIX):].lower() in _wrapper_addresses()
