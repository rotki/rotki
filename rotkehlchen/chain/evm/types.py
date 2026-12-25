import re
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from eth_typing import HexAddress, HexStr

from rotkehlchen.db.constants import InternalTxSource
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.types import (
    CHAINS_WITH_NODES_TYPE,
    SUPPORTED_CHAIN_IDS,
    ChainID,
    ChecksumEvmAddress,
    SupportedBlockchain,
)
from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin
from rotkehlchen.utils.redaction import redact_url

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from web3 import Web3

    from rotkehlchen.errors.cause import FailureCause


def string_to_evm_address(value: str) -> ChecksumEvmAddress:
    """This is a conversion without any checks of a string to ethereum address

    Is only used for typing.
    """
    return ChecksumEvmAddress(HexAddress(HexStr(value)))


class NodeName(NamedTuple):
    """Various node types

    Some open nodes taken from here: https://ethereumnodes.com/
    Related issue: https://github.com/rotki/rotki/issues/1716
    """

    name: str
    endpoint: str
    owned: bool
    blockchain: CHAINS_WITH_NODES_TYPE

    def __repr__(self) -> str:
        """Nodes are logged and shown in errors, and the endpoint can carry an api key"""
        return (
            f'NodeName(name={self.name!r}, endpoint={redact_url(self.endpoint)!r}, '
            f'owned={self.owned!r}, blockchain={self.blockchain!r})'
        )

    def serialize(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'endpoint': self.endpoint,
            'owned': self.owned,
            'blockchain': self.blockchain.serialize(),
        }


@dataclass
class ReceiptScan:
    """Failures local to one address scan. Batch rejection still allows individual requests."""
    failed_endpoints: dict[str, FailureCause] = field(default_factory=dict)
    # Zero for nodes that reject all batches. A size rejection only rules out that size and up.
    max_batch_sizes: dict[Web3, int] = field(default_factory=dict)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=True)
class WeightedNode:
    node_info: NodeName
    active: bool
    weight: FVal
    identifier: int = 0

    def __str__(self) -> str:
        return self.node_info.name

    def serialize(self) -> dict[str, Any]:
        return {
            'identifier': self.identifier,
            'name': self.node_info.name,
            'endpoint': self.node_info.endpoint,
            'weight': self.weight.to_percentage(precision=2, with_perc_sign=False),
            'owned': self.node_info.owned,
            'active': self.active,
            'blockchain': self.node_info.blockchain.serialize(),
        }

    def serialize_for_db(self) -> tuple[str, str, bool, bool, str, str]:
        return (
            self.node_info.name,
            self.node_info.endpoint,
            self.node_info.owned,
            self.active,
            str(self.weight),
            self.node_info.blockchain.value,
        )

    @classmethod
    def deserialize(
            cls: type[WeightedNode],
            data: dict[str, str],
    ) -> WeightedNode:
        return WeightedNode(
            identifier=int(data['identifier']),
            node_info=NodeName(
                name=data['node'],
                endpoint=data['endpoint'],
                owned=bool(data['owned']),
                blockchain=SupportedBlockchain(data['blockchain']),  # type: ignore
            ),
            weight=FVal(data['weight']) / 100,
            active=bool(data['active']),
        )


class EvmAccount(NamedTuple):
    address: ChecksumEvmAddress
    chain_id: SUPPORTED_CHAIN_IDS | None = None


ASSET_ID_RE = re.compile(r'eip155:(.*?)/(.*?):(.*)')


def asset_id_is_evm_token(asset_id: str) -> tuple[ChainID, ChecksumEvmAddress] | None:
    """Takes an asset identifier and checks if it's an evm token.

    If it is, returns chain ID and token address. If not it returns None

    **Note**: The address is not deserialized properly here. If it's an invalid address
    this function won't catch it. The caller has to make sure addresses are valid and
    checksummed in the identifier (which they should be).The reason for this is
    to have a "lightweight" function that does not need to convert to checksummed address.
    """
    match = ASSET_ID_RE.search(asset_id)
    if match is None:
        return None

    try:
        chain_id = ChainID.deserialize_from_db(int(match.group(1)))
    except DeserializationError:
        return None

    address = string_to_evm_address(match.group(3))
    return chain_id, address


class RemoteDataQueryStatus(Enum):
    FAILED = auto()
    NEW_DATA = auto()
    NO_UPDATE = auto()


class EvmIndexer(SerializableEnumNameMixin):
    ETHERSCAN = auto()
    BLOCKSCOUT = auto()
    ROUTESCAN = auto()

    def to_internal_tx_source(self) -> InternalTxSource:
        """Map the indexer to the source enum persisted for its internal tx rows."""
        return EVM_INDEXER_TO_INTERNAL_TX_SOURCE[self]


EVM_INDEXER_TO_INTERNAL_TX_SOURCE: Final[dict[EvmIndexer, InternalTxSource]] = {
    EvmIndexer.ETHERSCAN: InternalTxSource.ETHERSCAN,
    EvmIndexer.BLOCKSCOUT: InternalTxSource.BLOCKSCOUT,
    EvmIndexer.ROUTESCAN: InternalTxSource.ROUTESCAN,
}


class SerializableChainIndexerOrder(NamedTuple):
    order: Mapping[ChainID, Sequence[EvmIndexer]]

    def get(
            self,
            key: ChainID,
            default: Sequence[EvmIndexer],
    ) -> Sequence[EvmIndexer]:
        return self.order.get(key, default)

    def serialize(self) -> dict[str, list[str]]:
        return {
            chain.to_name(): [indexer.serialize() for indexer in indexers]
            for chain, indexers in self.order.items()
        }


DEFAULT_EVM_INDEXER_ORDER: Final = (
    EvmIndexer.ETHERSCAN,
    EvmIndexer.BLOCKSCOUT,
    EvmIndexer.ROUTESCAN,
)
# Special order for chains that Etherscan doesn't currently support in the free tier
# https://info.etherscan.com/whats-changing-in-the-free-api-tier-coverage-and-why/
BLOCKSCOUT_PRIORITY_ORDER: Final = (
    EvmIndexer.BLOCKSCOUT,
    EvmIndexer.ETHERSCAN,
)
# Chains that etherscan serves only to paid api keys. Their default order puts other indexers
# first so that free keys are not wasted on refused queries, but a paid key makes etherscan the
# most reliable source and it is then tried first.
ETHERSCAN_PAID_TIER_ONLY_CHAINS: Final = frozenset({
    ChainID.BASE,
    ChainID.OPTIMISM,
    ChainID.GNOSIS,
})
DEFAULT_INDEXERS_ORDER: Final = SerializableChainIndexerOrder(
    order={
        ChainID.BASE: BLOCKSCOUT_PRIORITY_ORDER,
        ChainID.OPTIMISM: BLOCKSCOUT_PRIORITY_ORDER,
        ChainID.BINANCE_SC: (EvmIndexer.ETHERSCAN,),  # Blockscout and Routescan do not support BSC (will only work with premium etherscan)  # noqa: E501
        ChainID.HYPERLIQUID: (EvmIndexer.ETHERSCAN,),  # Blockscout (hyperscan) and Routescan do not support Hyperliquid  # noqa: E501
        ChainID.SCROLL: (EvmIndexer.BLOCKSCOUT,),  # Etherscan removed scroll support. Routescan does not support it  # noqa: E501
        ChainID.GNOSIS: (
            EvmIndexer.BLOCKSCOUT,
            EvmIndexer.ETHERSCAN,
        ),  # Etherscan only serves gnosis to paid api keys now, so blockscout goes first and etherscan stays as a fallback. Routescan does not support gnosis  # noqa: E501
        ChainID.MONAD: (EvmIndexer.ETHERSCAN,),  # Only etherscan (monadscan) is available for Monad  # noqa: E501
        ChainID.SONIC: (EvmIndexer.ETHERSCAN,),  # Only etherscan (sonicscan) is available for Sonic  # noqa: E501
        ChainID.ROBINHOOD: (
            EvmIndexer.ETHERSCAN,
            EvmIndexer.BLOCKSCOUT,
        ),  # Routescan does not support Robinhood chain
        ChainID.INK: (EvmIndexer.BLOCKSCOUT,),
    },
)
