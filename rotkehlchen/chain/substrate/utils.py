from typing import Final

from rotkehlchen.types import SUPPORTED_SUBSTRATE_CHAINS_TYPE, SupportedBlockchain

from .ss58 import is_valid_ss58_address, ss58_encode
from .types import KusamaNodeName, PolkadotNodeName, SubstrateAddress, SubstratePublicKey

POLKADOT_SS58_FORMAT: Final = 0
KUSAMA_SS58_FORMAT: Final = 2

KUSAMA_NODES_TO_CONNECT_AT_START = (
    KusamaNodeName.OWN,
    KusamaNodeName.DWELLIR,
    KusamaNodeName.STAKEWORLD,
    KusamaNodeName.ONFINALITY,
)

POLKADOT_NODES_TO_CONNECT_AT_START = (
    PolkadotNodeName.OWN,
    PolkadotNodeName.DWELLIR,
    PolkadotNodeName.STAKEWORLD,
    PolkadotNodeName.ONFINALITY,
)

# This is a timeout in gevent, so should be generous as it's not only for
# the single connection, but for all other greenlets that can be context
# switched in the meantime
SUBSTRATE_NODE_CONNECTION_TIMEOUT = 60


def get_ss58_format(chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE) -> int:
    return KUSAMA_SS58_FORMAT if chain == SupportedBlockchain.KUSAMA else POLKADOT_SS58_FORMAT


def is_valid_substrate_address(chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE, value: str) -> bool:
    return is_valid_ss58_address(value=value, ss58_format=get_ss58_format(chain))


def get_substrate_address_from_public_key(
        chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
        public_key: SubstratePublicKey,
) -> SubstrateAddress:
    """Return a valid address for the given Substrate chain and public key.

    Public key: 32 byte hex string, leading '0x' is optional.

    May raise:
    - ValueError: if public key is not a 32 byte hex string.
    """
    return SubstrateAddress(ss58_encode(
        account_id=bytes.fromhex(public_key.removeprefix('0x')),
        ss58_format=get_ss58_format(chain),
    ))
