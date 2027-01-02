import logging
from bisect import bisect_left
from functools import cache, lru_cache
from pathlib import Path
from typing import Final

from rotkehlchen.logging import RotkehlchenLogsAdapter

GNOSIS_ERC20_PREFIX: Final = 'eip155:100/erc20:0x'
_ADDRESS_SIZE: Final = 20
CIRCLES_INDEX_PATH: Final = Path(__file__).resolve().parents[2] / 'data' / 'circles-wrappers.bin'
log = RotkehlchenLogsAdapter(logging.getLogger(__name__))


@cache
def _wrapper_addresses() -> bytes:
    """Sorted ERC20Lift CREATE addresses. Keep the packed index in memory."""
    try:
        index = CIRCLES_INDEX_PATH.read_bytes()
    except OSError as e:
        log.error('Could not load Circles wrapper addresses from %s: %s', CIRCLES_INDEX_PATH, e)
        return b''

    if len(index) % _ADDRESS_SIZE != 0:
        log.error('Invalid Circles wrapper address index at %s', CIRCLES_INDEX_PATH)
        return b''

    return index


@lru_cache(maxsize=4096)
def is_circles_wrapper(identifier: str) -> bool:
    """Match both static and demurraging wrappers independently of token metadata."""
    if not identifier.startswith(GNOSIS_ERC20_PREFIX):
        return False

    try:
        address = bytes.fromhex(identifier[len(GNOSIS_ERC20_PREFIX):])
    except ValueError:
        return False

    if len(address) != _ADDRESS_SIZE:
        return False

    index = _wrapper_addresses()
    offsets = range(0, len(index), _ADDRESS_SIZE)
    pos = bisect_left(offsets, address, key=lambda offset: index[offset:offset + _ADDRESS_SIZE])
    start = pos * _ADDRESS_SIZE
    return index[start:start + _ADDRESS_SIZE] == address
