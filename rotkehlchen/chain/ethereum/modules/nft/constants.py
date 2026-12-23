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


def is_protocol_receipt(identifier: str) -> bool:
    """Match an Ethereum marketplace contract address or a legacy NFT module identifier."""
    return identifier.removeprefix(NFT_DIRECTIVE).partition('_')[0].lower() in _RECEIPT_CONTRACTS
