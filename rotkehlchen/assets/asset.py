import abc
import logging
from dataclasses import InitVar, dataclass, field
from functools import total_ordering
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from eth_utils import to_checksum_address

from rotkehlchen.assets.case_diagnostics import is_case_diagnostics_enabled, report_case_mismatch
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.aave.v3.constants import DEBT_TOKEN_SYMBOL_REGEX
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.constants.misc import NFT_DIRECTIVE, ONE, ZERO
from rotkehlchen.constants.resolver import (
    ChainID,
    evm_address_to_identifier,
    hyperliquid_token_address_to_identifier,
    solana_address_to_identifier,
    tokenid_to_collectible_id,
)
from rotkehlchen.errors.asset import UnknownAsset, UnsupportedAsset, WrongAssetType
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    EVM_NFT_KINDS,
    EVM_TOKEN_KINDS_TYPE,
    SOLANA_TOKEN_KINDS_TYPE,
    ChecksumEvmAddress,
    HyperliquidTokenAddress,
    SolanaAddress,
    Timestamp,
    TokenKind,
)

from .types import ASSETS_WITH_NO_CRYPTO_ORACLES, NON_CRYPTO_ASSETS, AssetType

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Read once at import so that Asset.__eq__'s miss path only pays a global lookup for it.
# Patched by the test suite, which turns the diagnostics into hard failures.
ASSET_CASE_DIAGNOSTICS: Final = is_case_diagnostics_enabled()

UnderlyingTokenDBTuple = tuple[str, str, str]


class UnderlyingToken(NamedTuple):
    """Represents an underlying token of a token

    Is used for pool tokens, tokensets etc.
    """
    address: ChecksumEvmAddress
    token_kind: EVM_TOKEN_KINDS_TYPE
    weight: FVal  # Floating percentage from 0 to 1

    def serialize(self) -> dict[str, Any]:
        return {
            'address': self.address,
            'token_kind': self.token_kind.serialize(),
            'weight': str(self.weight * 100),
        }

    @classmethod
    def deserialize_from_db(cls, entry: UnderlyingTokenDBTuple) -> UnderlyingToken:
        return UnderlyingToken(
            address=entry[0],  # type: ignore
            token_kind=TokenKind.deserialize_evm_from_db(entry[1]),
            weight=FVal(entry[2]),
        )

    def get_identifier(self, parent_chain: ChainID) -> str:
        return evm_address_to_identifier(
            address=str(self.address),
            chain_id=parent_chain,
            token_type=self.token_kind,
        )


def normalize_underlying_token_weights(
        underlying_tokens: Sequence[UnderlyingToken],
) -> list[UnderlyingToken]:
    """Normalize underlying token weights to sum to exactly 100%"""
    normalized_tokens = []
    weight_sum = ZERO
    last_idx = len(underlying_tokens) - 1
    for idx, token in enumerate(underlying_tokens):
        normalized_tokens.append(UnderlyingToken(
            address=token.address,
            token_kind=token.token_kind,
            weight=ONE - weight_sum if idx == last_idx else token.weight,
        ))
        weight_sum += token.weight

    return normalized_tokens


def _serialize_underlying_tokens(
        underlying_tokens: Sequence[UnderlyingToken],
) -> list[dict[str, Any]]:
    """Serialize underlying tokens while ensuring exported weights sum to exactly 100%."""
    return [x.serialize() for x in normalize_underlying_token_weights(underlying_tokens)]


def token_name_and_symbol_from_db_data(
        identifier: str,
        name: str | None,
        symbol: str | None,
) -> tuple[str, str]:
    """Return the name and symbol a token loaded from the DB is given.

    The DB stores NULL for the name, symbol and decimals of a token whose information could
    not be queried. A loaded token takes its identifier as name, which is also how a token with
    missing information is recognized so it can be queried again, and an empty symbol. Decimals
    are kept as None and are read through get_decimals().
    """
    return (identifier if name is None else name), ('' if symbol is None else symbol)


@total_ordering
@dataclass(init=True, repr=False, eq=True, order=False, unsafe_hash=False, frozen=True, slots=True)
class Asset:
    """Base class for all assets"""
    identifier: str
    direct_field_initialization: InitVar[bool] = field(default=False)

    def _set_attributes(self, **kwargs: Any) -> None:
        """Helper method to set multiple attributes on frozen dataclass using object.__setattr__"""
        for field_name, value in kwargs.items():
            object.__setattr__(self, field_name, value)

    def __post_init__(self, direct_field_initialization: bool) -> None:  # pylint: disable=unused-argument
        if not isinstance(self.identifier, str):
            raise DeserializationError(
                'Tried to initialize an asset out of a non-string identifier',
            )

    def to_dict(self) -> dict[str, Any]:
        return {'identifier': self.identifier}

    def serialize(self) -> str:
        return self.identifier

    def get_asset_type(self) -> AssetType:
        """Returns type of the asset. Prefers to use the asset_type field if it exists"""
        if isinstance(self, AssetWithNameAndType):
            return self.asset_type

        return AssetResolver.get_asset_type(self.identifier)

    def exists(self, query_packaged_db: bool = True) -> bool:
        """Returns True if this asset exists. False otherwise

        If True, the asset's identifier also gets normalized if needed.
        """
        try:
            self.check_existence(query_packaged_db=query_packaged_db)
        except UnknownAsset:
            return False

        return True

    def check_existence(self, query_packaged_db: bool = True) -> Asset:
        """
        If this asset exists, returns the instance with normalized identifier set.
        If it doesn't, throws an UnknownAsset error.
        When the `query_packaged_db` is set to True and the checked asset is in the list
        of constant assets we try to copy it from the packaged global db.

        May raise:
        - UnknownAsset
        """
        normalized_id = AssetResolver.check_existence(self.identifier, query_packaged_db=query_packaged_db)  # noqa: E501
        object.__setattr__(self, 'identifier', normalized_id)
        return self

    def is_nft(self) -> bool:
        return self.identifier.startswith(NFT_DIRECTIVE)

    def is_fiat(self) -> bool:
        return self.get_asset_type() == AssetType.FIAT

    def is_asset_with_oracles(self) -> bool:
        return self.get_asset_type() not in ASSETS_WITH_NO_CRYPTO_ORACLES

    def is_evm_token(self) -> bool:
        return self.get_asset_type() == AssetType.EVM_TOKEN

    def is_solana_token(self) -> bool:
        return self.get_asset_type() == AssetType.SOLANA_TOKEN

    def is_hyperliquid_token(self) -> bool:
        return self.get_asset_type() == AssetType.HYPERLIQUID_TOKEN

    def is_crypto(self) -> bool:
        return self.get_asset_type() not in NON_CRYPTO_ASSETS

    def resolve(self) -> AssetWithNameAndType:
        """
        Returns the final representation for the current asset identifier. For example if we do
        dai = Asset('eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F').resolve()
        we will get in the variable dai the `EvmToken` representation of DAI. Same for other
        subclasses of Asset.

        May raise:
        - UnknownAsset
        """
        if self.identifier.startswith(NFT_DIRECTIVE):
            return Nft.initialize(
                identifier=self.identifier,
                chain_id=ChainID.ETHEREUM,
            )

        return AssetResolver.resolve_asset(identifier=self.identifier)

    def resolve_to_asset_with_name_and_type(self) -> AssetWithNameAndType:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=AssetWithNameAndType,
        )

    def resolve_to_asset_with_symbol(self) -> AssetWithSymbol:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=AssetWithSymbol,
        )

    def resolve_to_crypto_asset(self) -> CryptoAsset:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=CryptoAsset,
        )

    def resolve_to_evm_token(self) -> EvmToken:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=EvmToken,
        )

    def resolve_to_solana_token(self) -> SolanaToken:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=SolanaToken,
        )

    def resolve_to_hyperliquid_token(self) -> HyperliquidToken:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=HyperliquidToken,
        )

    def resolve_to_asset_with_oracles(self) -> AssetWithOracles:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=AssetWithOracles,
        )

    def resolve_to_fiat_asset(self) -> FiatAsset:
        return AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=FiatAsset,
        )

    def resolve_swapped_for(self) -> Asset:
        """Follow successive token upgrades to the current asset for balance tracking."""
        resolved = self.resolve()
        if not isinstance(resolved, CryptoAsset) or (target := resolved.swapped_for) is None:
            return self

        seen = {self.identifier}
        while target.identifier not in seen:
            seen.add(target.identifier)
            # An edit can invalidate the target without evicting its cached predecessors.
            current = target.resolve_to_crypto_asset()
            if (target := current.swapped_for) is None:
                return current

        return self  # No unique replacement for a cycle.

    def symbol_or_name(self) -> str:
        """
        If it is an asset with symbol, returns symbol. If it's not, returns name.
        May raise:
        - UnknownAsset if identifier is not in the db
        """
        resolved = AssetResolver.resolve_asset(identifier=self.identifier)
        if isinstance(resolved, AssetWithSymbol):
            return resolved.symbol
        if (
            AssetResolver.is_constant_asset(resolved.identifier) or
            AssetResolver.is_constant_asset(self.identifier)
        ):
            try:
                return self.resolve_to_asset_with_symbol().symbol
            except WrongAssetType:
                pass
        return resolved.name

    def __hash__(self) -> int:
        return hash(self.identifier)

    def __repr__(self) -> str:
        return f'<Asset identifier:{self.identifier}>'

    def __eq__(self, other: object) -> bool:
        """Compare identifiers exactly.

        Casing is tolerated at the boundaries (the globaldb is COLLATE NOCASE and the
        resolver returns the canonical identifier), so an identifier that differs only in
        casing here means a boundary failed to normalize it. Comparing exactly keeps this
        consistent with __hash__ and __lt__, which are both case sensitive.
        """
        if other is None:
            return False

        if isinstance(other, Asset):
            if self.identifier == other.identifier:
                return True

            if ASSET_CASE_DIAGNOSTICS:
                report_case_mismatch(self.identifier, other.identifier)

            return False
        if isinstance(other, str):
            if self.identifier == other:
                return True

            if ASSET_CASE_DIAGNOSTICS:
                report_case_mismatch(self.identifier, other)

            return False

        return False

    def __lt__(self, other: Asset | str) -> bool:
        if isinstance(other, Asset):
            return self.identifier < other.identifier
        if isinstance(other, str):
            return self.identifier < other
        # else (but should never happen due to type checking)
        raise NotImplementedError(f'Invalid comparison of asset with {type(other)}')

    def __str__(self) -> str:
        return self.identifier


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class AssetWithNameAndType(Asset, abc.ABC):
    asset_type: AssetType = field(init=False)
    name: str = field(init=False)

    def to_dict(self) -> dict[str, Any]:
        return super(AssetWithNameAndType, self).to_dict() | {
            'name': self.name,
            'asset_type': str(self.asset_type),
        }

    def __repr__(self) -> str:
        return f'<Asset identifier:{self.identifier} name:{self.name}>'

    def __str__(self) -> str:
        return f'{self.identifier}({self.name})'


@dataclass(init=False, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class AssetWithSymbol(AssetWithNameAndType, abc.ABC):
    symbol: str = field(init=False)

    def to_dict(self) -> dict[str, Any]:
        return super(AssetWithSymbol, self).to_dict() | {'symbol': self.symbol}

    def __repr__(self) -> str:
        return f'<Asset identifier:{self.identifier} name:{self.name} symbol:{self.symbol}>'


@dataclass(init=False, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class AssetWithOracles(AssetWithSymbol, abc.ABC):
    # None means no special mapping. '' means not supported
    cryptocompare: str | None = field(init=False)
    coingecko: str | None = field(init=False)

    def to_cryptocompare(self) -> str:
        """
        Returns the symbol with which to query cryptocompare for the asset
        May raise:
            - UnsupportedAsset if the asset is not supported by cryptocompare
        """
        # There is an asset which should not be queried in cryptocompare
        if self.cryptocompare is None or self.cryptocompare == '':
            raise UnsupportedAsset(f'{self.identifier} is not supported by cryptocompare')

        # Seems cryptocompare capitalizes everything. So cDAI -> CDAI
        return self.cryptocompare.upper()  # pylint: disable=no-member

    def to_coingecko(self) -> str:
        """
        Returns the symbol with which to query coingecko for the asset
        May raise:
            - UnsupportedAsset if the asset is not supported by coingecko
        """
        coingecko_str = '' if self.coingecko is None else self.coingecko
        # This asset has no coingecko mapping
        if coingecko_str == '':
            raise UnsupportedAsset(f'{self.identifier} is not supported by coingecko')
        return coingecko_str

    def has_coingecko(self) -> bool:
        return self.coingecko is not None and self.coingecko != ''

    def to_dict(self) -> dict[str, Any]:
        return super(AssetWithOracles, self).to_dict() | {
            'cryptocompare': self.cryptocompare,
            'coingecko': self.coingecko,
        }


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class FiatAsset(AssetWithOracles):

    def __post_init__(self, direct_field_initialization: bool) -> None:
        super(FiatAsset, self).__post_init__(direct_field_initialization)
        if direct_field_initialization is True:
            return

        resolved = AssetResolver.resolve_asset_to_class(self.identifier, FiatAsset)
        self._set_attributes(
            identifier=resolved.identifier,
            asset_type=resolved.asset_type,
            name=resolved.name,
            symbol=resolved.symbol,
            cryptocompare=resolved.cryptocompare,
            coingecko=resolved.coingecko,
        )

    @classmethod
    def initialize(
            cls: type[FiatAsset],
            identifier: str,
            name: str | None = None,
            symbol: str | None = None,
            coingecko: str | None = None,
            cryptocompare: str | None = '',
    ) -> FiatAsset:
        asset = FiatAsset(identifier=identifier, direct_field_initialization=True)
        asset._set_attributes(
            asset_type=AssetType.FIAT,
            name=name,
            symbol=symbol,
            cryptocompare=cryptocompare,
            coingecko=coingecko,
        )
        return asset


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class CryptoAsset(AssetWithOracles):
    started: Timestamp | None = field(init=False)
    forked: CryptoAsset | None = field(init=False)
    swapped_for: CryptoAsset | None = field(init=False)

    def __post_init__(self, direct_field_initialization: bool) -> None:
        super(CryptoAsset, self).__post_init__(direct_field_initialization)
        if direct_field_initialization is True:
            return

        resolved = AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=CryptoAsset,
        )
        self._set_attributes(
            identifier=resolved.identifier,
            asset_type=resolved.asset_type,
            name=resolved.name,
            symbol=resolved.symbol,
            cryptocompare=resolved.cryptocompare,
            coingecko=resolved.coingecko,
            started=resolved.started,
            forked=resolved.forked,
            swapped_for=resolved.swapped_for,
        )

    @classmethod
    def initialize(
            cls: type[CryptoAsset],
            identifier: str,
            asset_type: AssetType,
            name: str | None = None,
            symbol: str | None = None,
            coingecko: str | None = None,
            cryptocompare: str | None = '',
            started: Timestamp | None = None,
            forked: CryptoAsset | None = None,
            swapped_for: CryptoAsset | None = None,
    ) -> CryptoAsset:
        asset = CryptoAsset(identifier=identifier, direct_field_initialization=True)
        asset._set_attributes(
            asset_type=asset_type,
            name=name,
            symbol=symbol,
            cryptocompare=cryptocompare,
            coingecko=coingecko,
            started=started,
            forked=forked,
            swapped_for=swapped_for,
        )
        return asset

    def to_dict(self) -> dict[str, Any]:
        forked, swapped_for = None, None
        if self.forked is not None:
            forked = self.forked.identifier
        if self.swapped_for is not None:
            swapped_for = self.swapped_for.identifier

        return super(CryptoAsset, self).to_dict() | {
            'name': self.name,
            'symbol': self.symbol,
            'asset_type': str(self.asset_type),
            'started': self.started,
            'forked': forked,
            'swapped_for': swapped_for,
            'cryptocompare': self.cryptocompare,
            'coingecko': self.coingecko,
        }


class CustomAsset(AssetWithNameAndType):
    __slots__ = ('custom_asset_type', 'notes')
    notes: str | None
    custom_asset_type: str

    @classmethod
    def initialize(
            cls: type[CustomAsset],
            identifier: str,
            name: str,
            custom_asset_type: str,
            notes: str | None = None,
    ) -> CustomAsset:
        asset = CustomAsset(identifier=identifier)
        asset._set_attributes(
            asset_type=AssetType.CUSTOM_ASSET,
            name=name,
            custom_asset_type=custom_asset_type,
            notes=notes,
        )
        return asset

    @classmethod
    def deserialize_from_db(
            cls: type[CustomAsset],
            entry: tuple[str, str, str, str | None],
    ) -> CustomAsset:
        """
        Takes a `custom_asset` entry from DB and turns it into a `CustomAsset` instance.
        May raise:
        - DeserializationError if the identifier is not a string
        """
        return cls.initialize(
            identifier=entry[0],
            name=entry[1],
            custom_asset_type=entry[2],
            notes=entry[3],
        )

    def serialize_for_db(self) -> tuple[str, str, str | None]:
        return (
            self.identifier,
            self.custom_asset_type,
            self.notes,
        )

    def to_dict(self, export_with_type: bool = True) -> dict[str, Any]:
        result = super().to_dict() | {
            'identifier': self.identifier,
            'custom_asset_type': self.custom_asset_type,
            'notes': self.notes,
        }
        if export_with_type is False:
            result.pop('asset_type')

        return result


EthereumTokenDBTuple = tuple[
    str,                  # identifier
    str,                  # address
    str,                  # chain id
    str,                  # token type
    int | None,        # decimals
    str | None,        # name
    str | None,        # symbol
    int | None,        # started
    str | None,        # swapped_for
    str | None,        # coingecko
    str | None,        # cryptocompare
    str | None,        # protocol
]

SolanaTokenDBTuple = tuple[
    str,                  # identifier
    str,                  # address
    str,                  # token type
    int | None,        # decimals
    str | None,        # name
    str | None,        # symbol
    int | None,        # started
    str | None,        # swapped_for
    str | None,        # coingecko
    str | None,        # cryptocompare
    str | None,        # protocol
]

HyperliquidTokenDBTuple = tuple[
    str,                  # identifier
    str,                  # address
    int | None,           # decimals
    str | None,           # name
    str | None,           # symbol
    int | None,           # started
    str | None,           # swapped_for
    str | None,           # coingecko
    str | None,           # cryptocompare
]


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class EvmToken(CryptoAsset):
    evm_address: ChecksumEvmAddress = field(init=False)
    chain_id: ChainID = field(init=False)
    token_kind: EVM_TOKEN_KINDS_TYPE = field(init=False)
    decimals: int | None = field(init=False)
    protocol: str | None = field(init=False)
    underlying_tokens: tuple[UnderlyingToken, ...] = field(init=False)

    def __post_init__(self, direct_field_initialization: bool) -> None:
        super(EvmToken, self).__post_init__(direct_field_initialization=True)
        if direct_field_initialization is True:
            return

        resolved = AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=EvmToken,
        )
        self._set_attributes(
            identifier=resolved.identifier,
            asset_type=AssetType.EVM_TOKEN,
            name=resolved.name,
            symbol=resolved.symbol,
            cryptocompare=resolved.cryptocompare,
            coingecko=resolved.coingecko,
            started=resolved.started,
            forked=resolved.forked,
            swapped_for=resolved.swapped_for,
            evm_address=resolved.evm_address,
            chain_id=resolved.chain_id,
            token_kind=resolved.token_kind,
            decimals=resolved.decimals,
            protocol=resolved.protocol,
            underlying_tokens=resolved.underlying_tokens,
        )

    @classmethod
    def initialize(  # type: ignore  # signature is incompatible with super type
            cls: type[EvmToken],
            address: ChecksumEvmAddress,
            chain_id: ChainID,
            token_kind: EVM_TOKEN_KINDS_TYPE,
            name: str | None = None,
            symbol: str | None = None,
            started: Timestamp | None = None,
            forked: CryptoAsset | None = None,
            swapped_for: CryptoAsset | None = None,
            coingecko: str | None = None,
            cryptocompare: str | None = '',
            decimals: int | None = None,
            protocol: str | None = None,
            underlying_tokens: Sequence[UnderlyingToken] = (),
            collectible_id: str | None = None,
    ) -> EvmToken:
        identifier = evm_address_to_identifier(
            address=address,
            chain_id=chain_id,
            token_type=token_kind,
            collectible_id=collectible_id,
        )
        asset = EvmToken(identifier=identifier, direct_field_initialization=True)
        asset._set_attributes(
            asset_type=AssetType.EVM_TOKEN,
            name=name,
            symbol=symbol,
            cryptocompare=cryptocompare,
            coingecko=coingecko,
            started=started,
            forked=forked,
            swapped_for=swapped_for,
            evm_address=address,
            chain_id=chain_id,
            token_kind=token_kind,
            decimals=decimals,
            protocol=protocol,
            underlying_tokens=tuple(underlying_tokens),
        )
        return asset

    @classmethod
    def deserialize_from_db(
            cls: type[EvmToken],
            entry: EthereumTokenDBTuple,
            underlying_tokens: Sequence[UnderlyingToken] = (),
    ) -> EvmToken:
        """May raise UnknownAsset if the swapped for asset can't be recognized
        That error would be bad because it would mean somehow an unknown id made it into the DB
        """
        swapped_for = CryptoAsset(entry[8]) if entry[8] is not None else None
        name, symbol = token_name_and_symbol_from_db_data(
            entry[0],
            name=entry[5],
            symbol=entry[6],
        )
        return EvmToken.initialize(
            address=entry[1],  # type: ignore
            chain_id=ChainID(entry[2]),
            token_kind=TokenKind.deserialize_evm_from_db(entry[3]),
            decimals=entry[4],
            name=name,
            symbol=symbol,
            started=Timestamp(entry[7]),  # type: ignore
            swapped_for=swapped_for,
            coingecko=entry[9],
            cryptocompare=entry[10],
            protocol=entry[11],
            underlying_tokens=underlying_tokens,
            collectible_id=tokenid_to_collectible_id(entry[0]),
        )

    def to_dict(self) -> dict[str, Any]:
        result = super(EvmToken, self).to_dict() | {
            'address': self.evm_address,
            'evm_chain': self.chain_id.to_name(),
            'token_kind': self.token_kind.serialize(),
            'decimals': self.decimals,
            'protocol': self.protocol,
            'underlying_tokens': (  # None for none since the API rejects an empty list
                _serialize_underlying_tokens(self.underlying_tokens)
                if len(self.underlying_tokens) != 0 else None
            ),
        }
        if self.token_kind in EVM_NFT_KINDS:  # the only ones with a collectible_id
            result['collectible_id'] = tokenid_to_collectible_id(self.identifier)

        return result

    def get_decimals(self) -> int:
        return 18 if self.decimals is None else self.decimals

    @property
    def db_table(self) -> str:
        return 'evm_tokens'

    def is_liability(self) -> bool:
        """Returns True if the token is a liability token, False if it's an asset token"""
        return (
            self.protocol in (CPT_AAVE_V3, CPT_SPARK) and
            DEBT_TOKEN_SYMBOL_REGEX.match(self.symbol) is not None
        )


class Nft(EvmToken):
    __slots__ = ()

    def __post_init__(self, direct_field_initialization: bool) -> None:
        if direct_field_initialization is True:
            return

        identifier_parts = self.identifier[len(NFT_DIRECTIVE):].split('_')
        if len(identifier_parts) == 0 or len(identifier_parts[0]) == 0:
            raise UnknownAsset(self.identifier)
        address = to_checksum_address(identifier_parts[0])
        self._set_attributes(
            asset_type=AssetType.EVM_TOKEN,
            name=f'nft with id {self.identifier}',
            symbol=self.identifier[len(NFT_DIRECTIVE):],
            cryptocompare=None,
            coingecko=None,
            started=None,
            forked=None,
            swapped_for=None,
            evm_address=address,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC721,
            decimals=0,
            protocol=None,
            underlying_tokens=(),
        )

    @classmethod
    def initialize(  # type: ignore  # signature is incompatible with super type
            cls: type[EvmToken],
            identifier: str,
            chain_id: ChainID,
            name: str | None = None,
            symbol: str | None = None,
    ) -> Nft:
        # TODO: This needs to change once we correctly track NFTs
        asset = Nft(identifier=identifier, direct_field_initialization=True)
        identifier_parts = identifier[len(NFT_DIRECTIVE):].split('_')
        if len(identifier_parts) == 0 or len(identifier_parts[0]) == 0:
            raise UnknownAsset(identifier)
        address = identifier_parts[0]

        nft_name = f'nft with id {identifier}' if name is None else name
        nft_symbol = identifier[len(NFT_DIRECTIVE):] if symbol is None else symbol
        asset._set_attributes(
            asset_type=AssetType.EVM_TOKEN,
            name=nft_name,
            symbol=nft_symbol,
            cryptocompare=None,
            coingecko=None,
            started=None,
            forked=None,
            swapped_for=None,
            evm_address=address,
            chain_id=chain_id,
            token_kind=TokenKind.ERC721,
            decimals=0,
            protocol=None,
            underlying_tokens=(),
        )
        return asset

    def to_token_identifier(self) -> str | None:
        """Return the identifier of the ERC721 or ERC1155 token for this NFT.

        The identifier of an ERC1155 NFT also has its owner (`_nft_<contract>_<id>_<owner>`),
        which is not part of the token. Returns None if there is no token id.
        """
        if (parts_num := len(identifier_parts := self.identifier[len(NFT_DIRECTIVE):].split('_'))) not in {2, 3}:  # noqa: E501
            return None

        return evm_address_to_identifier(
            address=self.evm_address,
            chain_id=self.chain_id,
            token_type=TokenKind.ERC721 if parts_num == 2 else TokenKind.ERC1155,
            collectible_id=identifier_parts[1],
        )


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class SolanaToken(CryptoAsset):
    mint_address: SolanaAddress = field(init=False)
    token_kind: SOLANA_TOKEN_KINDS_TYPE = field(init=False)
    decimals: int | None = field(init=False)
    protocol: str | None = field(init=False)

    def __post_init__(self, direct_field_initialization: bool) -> None:
        super(SolanaToken, self).__post_init__(direct_field_initialization=True)
        if direct_field_initialization is True:
            return

        resolved = AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=SolanaToken,
        )
        self._set_attributes(
            identifier=resolved.identifier,
            asset_type=AssetType.SOLANA_TOKEN,
            name=resolved.name,
            symbol=resolved.symbol,
            cryptocompare=resolved.cryptocompare,
            coingecko=resolved.coingecko,
            started=resolved.started,
            forked=resolved.forked,
            swapped_for=resolved.swapped_for,
            mint_address=resolved.mint_address,
            token_kind=resolved.token_kind,
            decimals=resolved.decimals,
            protocol=resolved.protocol,
        )

    @classmethod
    def initialize(  # type: ignore  # signature is incompatible with super type
            cls: type[SolanaToken],
            address: SolanaAddress,
            token_kind: SOLANA_TOKEN_KINDS_TYPE,
            name: str | None = None,
            symbol: str | None = None,
            started: Timestamp | None = None,
            forked: CryptoAsset | None = None,
            swapped_for: CryptoAsset | None = None,
            coingecko: str | None = None,
            cryptocompare: str | None = '',
            decimals: int | None = None,
            protocol: str | None = None,
    ) -> SolanaToken:
        identifier = solana_address_to_identifier(
            address=address,
            token_type=token_kind,
        )
        asset = SolanaToken(identifier=identifier, direct_field_initialization=True)
        asset._set_attributes(
            asset_type=AssetType.SOLANA_TOKEN,
            name=name,
            symbol=symbol,
            cryptocompare=cryptocompare,
            coingecko=coingecko,
            started=started,
            forked=forked,
            swapped_for=swapped_for,
            mint_address=address,
            token_kind=token_kind,
            decimals=decimals,
            protocol=protocol,
        )
        return asset

    @classmethod
    def deserialize_from_db(
            cls: type[SolanaToken],
            entry: SolanaTokenDBTuple,
    ) -> SolanaToken:
        """May raise:
        - UnknownAsset if the swapped for asset can't be recognized

        That error would be bad because it would mean somehow an unknown id made it into the DB
        """
        swapped_for = CryptoAsset(entry[7]) if entry[7] is not None else None
        name, symbol = token_name_and_symbol_from_db_data(
            entry[0],
            name=entry[4],
            symbol=entry[5],
        )
        return SolanaToken.initialize(
            address=SolanaAddress(entry[1]),
            token_kind=TokenKind.deserialize_solana_from_db(entry[2]),
            decimals=entry[3],
            name=name,
            symbol=symbol,
            started=Timestamp(entry[6]),  # type: ignore
            swapped_for=swapped_for,
            coingecko=entry[8],
            cryptocompare=entry[9],
            protocol=entry[10],
        )

    @property
    def db_table(self) -> str:
        return 'solana_tokens'

    def to_dict(self) -> dict[str, Any]:
        return super(SolanaToken, self).to_dict() | {
            'address': self.mint_address,
            'token_kind': self.token_kind.serialize(),
            'decimals': self.decimals,
            'protocol': self.protocol,
        }


@dataclass(init=True, repr=False, eq=False, order=False, unsafe_hash=False, frozen=True, slots=True)  # noqa: E501
class HyperliquidToken(CryptoAsset):
    address: HyperliquidTokenAddress = field(init=False)
    decimals: int | None = field(init=False)

    def __post_init__(self, direct_field_initialization: bool) -> None:
        super(HyperliquidToken, self).__post_init__(direct_field_initialization=True)
        if direct_field_initialization is True:
            return

        resolved = AssetResolver.resolve_asset_to_class(
            identifier=self.identifier,
            expected_type=HyperliquidToken,
        )
        self._set_attributes(
            identifier=resolved.identifier,
            asset_type=AssetType.HYPERLIQUID_TOKEN,
            name=resolved.name,
            symbol=resolved.symbol,
            cryptocompare=resolved.cryptocompare,
            coingecko=resolved.coingecko,
            started=resolved.started,
            forked=resolved.forked,
            swapped_for=resolved.swapped_for,
            address=resolved.address,
            decimals=resolved.decimals,
        )

    @classmethod
    def initialize(  # type: ignore  # signature is incompatible with super type
            cls: type[HyperliquidToken],
            address: HyperliquidTokenAddress,
            name: str | None = None,
            symbol: str | None = None,
            started: Timestamp | None = None,
            forked: CryptoAsset | None = None,
            swapped_for: CryptoAsset | None = None,
            coingecko: str | None = None,
            cryptocompare: str | None = '',
            decimals: int | None = None,
    ) -> HyperliquidToken:
        normalized_address = HyperliquidTokenAddress(address.lower())
        asset = HyperliquidToken(
            identifier=hyperliquid_token_address_to_identifier(normalized_address),
            direct_field_initialization=True,
        )
        asset._set_attributes(
            asset_type=AssetType.HYPERLIQUID_TOKEN,
            name=name,
            symbol=symbol,
            cryptocompare=cryptocompare,
            coingecko=coingecko,
            started=started,
            forked=forked,
            swapped_for=swapped_for,
            address=normalized_address,
            decimals=decimals,
        )
        return asset

    @classmethod
    def deserialize_from_db(
            cls: type[HyperliquidToken],
            entry: HyperliquidTokenDBTuple,
    ) -> HyperliquidToken:
        name, symbol = token_name_and_symbol_from_db_data(
            entry[0],
            name=entry[3],
            symbol=entry[4],
        )
        return HyperliquidToken.initialize(
            address=HyperliquidTokenAddress(entry[1]),
            decimals=entry[2],
            name=name,
            symbol=symbol,
            started=Timestamp(entry[5]),  # type: ignore
            swapped_for=CryptoAsset(entry[6]) if entry[6] is not None else None,
            coingecko=entry[7],
            cryptocompare=entry[8],
        )

    @property
    def db_table(self) -> str:
        return 'hyperliquid_tokens'

    def to_dict(self) -> dict[str, Any]:
        return super(HyperliquidToken, self).to_dict() | {
            'address': self.address,
            'decimals': self.decimals,
        }
