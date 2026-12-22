from enum import auto
from typing import TYPE_CHECKING, Any, NamedTuple

from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress


class NftLpHandling(SerializableEnumNameMixin):
    ALL_NFTS = auto()
    ONLY_LPS = auto()
    EXCLUDE_LPS = auto()


class GalleryNft(NamedTuple):
    token_identifier: str
    name: str | None
    image_url: str | None
    permalink: str | None
    collection_name: str | None
    price_in_asset: FVal
    price_asset: Asset
    price: FVal  # of a single unit, in the main currency
    is_floor_price: bool  # the floor price of its collection, from CoinGecko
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
            'is_floor_price': self.is_floor_price,
            'collection': {
                'name': self.collection_name,
                'banner_image': None,
                'description': None,
                'large_image': None,
            } if self.collection_name is not None else None,
            'blocked_domain': self.blocked_domain,
        }


class NFTResult(NamedTuple):
    addresses: dict[ChecksumEvmAddress, list[GalleryNft]]
    entries_found: int
    entries_limit: int

    def serialize(self) -> dict[str, Any]:
        return {
            'addresses': {address: [x.serialize() for x in nfts] for address, nfts in self.addresses.items()},  # noqa: E501
            'entries_found': self.entries_found,
            'entries_limit': self.entries_limit,
        }
