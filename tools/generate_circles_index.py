"""Regenerate the Gnosis wrapper index with uv run python -m tools.generate_circles_index."""
from typing import Final

import rlp
from eth_utils import keccak

from rotkehlchen.chain.gnosis.circles import CIRCLES_INDEX_PATH
from rotkehlchen.utils.hexbytes import hexstring_to_bytes

# ERC20Lift creates only wrappers. Its next nonce was 15354 at block 50090192.
# Include future deployments so new wrappers work offline between releases.
ERC20_LIFT: Final = hexstring_to_bytes('0x5F99a795dD2743C36D63511f0D4bc667e6d3cDB5')
WRAPPER_LIMIT: Final = 32768


def generate_index() -> bytes:
    return b''.join(sorted(
        keccak(rlp.encode([ERC20_LIFT, nonce]))[-20:]
        for nonce in range(1, WRAPPER_LIMIT + 1)
    ))


if __name__ == '__main__':
    CIRCLES_INDEX_PATH.write_bytes(generate_index())
