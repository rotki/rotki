from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.types import ChainID, TokenKind

GNOSIS_POAP: Final = string_to_evm_address('0x22C1f6050E56d2876009903609a2cC3fEf83B415')
CIRCLES_HUB: Final = string_to_evm_address('0xc12C1E50ABB450d6205Ea2C3Fa861b3B834d13e8')

_MANUAL_PRICE_PREFIXES: Final = (
    evm_address_to_identifier(GNOSIS_POAP, ChainID.GNOSIS, TokenKind.ERC721, ''),
    evm_address_to_identifier(CIRCLES_HUB, ChainID.GNOSIS, TokenKind.ERC1155, ''),
)


def is_manual_price_nft(identifier: str) -> bool:
    """Attendance badges and personal currencies have no common market quote."""
    return identifier.startswith(_MANUAL_PRICE_PREFIXES)
