from typing import Final

from rotkehlchen.chain.ethereum.modules.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.misc import NFT_DIRECTIVE

UNISWAP_V4_POSITION_MANAGER: Final = string_to_evm_address(
    '0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e',
)
POSITION_MANAGERS: Final = (UNISWAP_V3_NFT_MANAGER, UNISWAP_V4_POSITION_MANAGER)
_POSITION_PREFIXES: Final = tuple(
    prefix.lower() for manager in POSITION_MANAGERS for prefix in (
        f'{NFT_DIRECTIVE}{manager}_',
        f'eip155:1/erc721:{manager}/',
    )
)


def is_uniswap_position(identifier: str) -> bool:
    """Match Ethereum positions and legacy NFT ids, including old lowercase rows."""
    return identifier.lower().startswith(_POSITION_PREFIXES)
