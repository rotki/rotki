from enum import auto
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress


# Where a price that the user did not set comes from: OpenSea, or the floor of the collection on
# CoinGecko. None for a manual price or no price.
NftPriceSource = Literal['opensea', 'opensea_last_sale', 'opensea_floor', 'floor']


class NftLpHandling(SerializableEnumNameMixin):
    ALL_NFTS = auto()
    ONLY_LPS = auto()
    EXCLUDE_LPS = auto()


class GalleryNft(NamedTuple):
    token_identifier: str
    name: str | None
    image_url: str | None
    permalink: str | None
    collection_address: ChecksumEvmAddress  # the contract, which is what makes a collection
    collection_name: str | None
    price_in_asset: FVal
    price_asset: Asset
    price: FVal  # of a single unit, in the main currency
    price_source: NftPriceSource | None
    amount: FVal  # more than one only for ERC1155 tokens
    metadata_status: str | None
    blocked_domain: str | None  # has the metadata, but the user doesn't allow to contact it

    def serialize(self) -> dict[str, Any]:
        return {
            'token_identifier': self.token_identifier,
            'background_color': None,
            'image_url': self.image_url,
            'name': self.name,
            'external_link': None,  # the creator of the NFT chooses it, so it can lead to a scam
            'permalink': self.permalink,
            'price_asset': self.price_asset.identifier,
            'price_in_asset': str(self.price_in_asset),
            'price': str(self.price),
            'price_source': self.price_source,
            'amount': str(self.amount),
            'collection': {'address': self.collection_address, 'name': self.collection_name},
            'metadata_status': self.metadata_status,
            'blocked_domain': self.blocked_domain,
        }


class NftCollectionHolding(NamedTuple):
    """What one account holds of a collection, counting the NFTs that the plan doesn't show"""
    address: ChecksumEvmAddress  # of the contract
    name: str | None
    owner: ChecksumEvmAddress
    nfts: int
    shown: int  # how many of the nfts are in the result
    value: FVal  # the price times the amount of all its nfts, in the main currency

    def serialize(self) -> dict[str, Any]:
        return {
            'address': self.address,
            'name': self.name,
            'owner': self.owner,
            'nfts': self.nfts,
            'shown': self.shown,
            'value': str(self.value),
        }


class NFTResult(NamedTuple):
    addresses: dict[ChecksumEvmAddress, list[GalleryNft]]
    collections: list[NftCollectionHolding]
    entries_found: int
    entries_limit: int

    def serialize(self) -> dict[str, Any]:
        return {
            'addresses': {address: [x.serialize() for x in nfts] for address, nfts in self.addresses.items()},  # noqa: E501
            'collections': [x.serialize() for x in self.collections],
            'entries_found': self.entries_found,
            'entries_limit': self.entries_limit,
        }
