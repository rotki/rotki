from typing import Final

from rotkehlchen.chain.ethereum.modules.lido.constants import WITHDRAWAL_QUEUE
from rotkehlchen.chain.ethereum.modules.uniswap.positions import POSITION_MANAGERS
from rotkehlchen.chain.evm.decoding.fluid.constants import FLUID_VAULT_FACTORY
from rotkehlchen.constants.misc import NFT_DIRECTIVE

FREE_NFT_LIMIT: Final = 10
# These contracts issue receipts for positions valued independently of the NFT module.
_RECEIPT_CONTRACTS: Final = frozenset(
    str(address).lower() for address in (WITHDRAWAL_QUEUE, FLUID_VAULT_FACTORY, *POSITION_MANAGERS)
)
_RECEIPT_PREFIXES: Final = tuple(
    prefix for address in _RECEIPT_CONTRACTS for prefix in (
        f'{NFT_DIRECTIVE}{address}_',
        f'eip155:1/erc721:{address}/',
    )
)


def is_protocol_receipt(identifier: str) -> bool:
    """Match a marketplace address, legacy NFT id or Ethereum ERC721 token id."""
    identifier = identifier.lower()
    return identifier in _RECEIPT_CONTRACTS or identifier.startswith(_RECEIPT_PREFIXES)
