from typing import Final

from rotkehlchen.chain.base.modules.quickswap.v4.constants import QUICKSWAP_V4_NFT_MANAGER
from rotkehlchen.chain.ethereum.modules.uniswap.positions import POSITION_MANAGERS
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.decoding.uniswap.v4.constants import UNISWAP_V4_POSITION_MANAGERS
from rotkehlchen.chain.evm.decoding.velodrome.constants import SLIPSTREAM_NFPM_ADDRESSES
from rotkehlchen.chain.monad.modules.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER
from rotkehlchen.chain.polygon_pos.modules.quickswap.v3.constants import QUICKSWAP_V3_NFT_MANAGER
from rotkehlchen.constants.misc import NFT_DIRECTIVE
from rotkehlchen.types import ChainID

# Snapshots and legacy NFT rows have identifiers but no protocol metadata.
POSITION_CONTRACTS: Final = {
    f'eip155:{chain.value}/erc721:{manager}'
    for chain, manager in (
        *UNISWAP_V3_NFT_MANAGER_ADDRESSES.items(),
        *UNISWAP_V4_POSITION_MANAGERS.items(),
        *SLIPSTREAM_NFPM_ADDRESSES.items(),
        (ChainID.MONAD, UNISWAP_V3_NFT_MANAGER),
        (ChainID.POLYGON_POS, QUICKSWAP_V3_NFT_MANAGER),
        (ChainID.BASE, QUICKSWAP_V4_NFT_MANAGER),
    )
}
POSITION_PREFIXES: Final = (
    *(f'{contract}/' for contract in POSITION_CONTRACTS),
    *(f'{NFT_DIRECTIVE}{manager}_' for manager in POSITION_MANAGERS),
)
_LOWER_PREFIXES: Final = tuple(prefix.lower() for prefix in POSITION_PREFIXES)


def is_liquidity_position(identifier: str) -> bool:
    return (
        ('/erc721:' in identifier or identifier.startswith(NFT_DIRECTIVE)) and
        identifier.lower().startswith(_LOWER_PREFIXES)
    )
