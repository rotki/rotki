from typing import TYPE_CHECKING, Any, Final, Literal
from uuid import uuid4

import webargs
from marshmallow import Schema, ValidationError, fields, post_load, validates_schema
from marshmallow.exceptions import SCHEMA

from rotkehlchen.api.v1.fields import (
    AssetField,
    AssetTypeField,
    DelimitedOrNormalList,
    EmptyAsNoneStringField,
    EvmAddressField,
    EvmChainNameField,
    FloatingPercentageField,
    HyperliquidTokenAddressField,
    NonEmptyStringField,
    SerializableEnumField,
    SolanaAddressField,
    TimestampField,
)
from rotkehlchen.assets.asset import (
    AssetWithNameAndType,
    CryptoAsset,
    CustomAsset,
    EvmToken,
    FiatAsset,
    HyperliquidToken,
    SolanaToken,
    UnderlyingToken,
)
from rotkehlchen.assets.types import AssetType
from rotkehlchen.chain.evm.decoding.constants import ERC1155_DECIMALS
from rotkehlchen.constants import ONE
from rotkehlchen.errors.misc import RemoteError, RequestFieldRemoteError
from rotkehlchen.types import EVM_NFT_KINDS, EVM_TOKEN_KINDS, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.externalapis.coingecko import Coingecko
    from rotkehlchen.externalapis.cryptocompare import Cryptocompare
    from rotkehlchen.interfaces import HistoricalPriceOracleWithCoinListInterface


MAX_COLLECTIBLE_ID: Final = 2 ** 256 - 1  # token ids are uint256 in both ERC721 and ERC1155
MAX_COLLECTIBLE_ID_DIGITS: Final = len(str(MAX_COLLECTIBLE_ID))


def _validate_single_oracle_id(
        data: dict[str, Any],
        oracle_name: Literal['coingecko', 'cryptocompare'],
        oracle_obj: HistoricalPriceOracleWithCoinListInterface,
) -> None:
    coin_key = data.get(oracle_name)
    if coin_key is None or len(coin_key) == 0:
        return

    try:
        all_coins = oracle_obj.all_coins()
    except RemoteError as e:
        raise RequestFieldRemoteError(
            SCHEMA,
            f'Could not validate {oracle_name} identifier {coin_key} due to '
            f'problem communicating with {oracle_name}: {e!s}',
            cause=e.cause,
        ) from e

    if coin_key not in all_coins:
        raise ValidationError(
            f'Given {oracle_name} identifier {coin_key} is not valid. Make sure the '
            f'identifier is correct and in the list of valid {oracle_name} identifiers',
            field_name=oracle_name,
        )


class UnderlyingTokenInfoSchema(Schema):
    address = EvmAddressField(required=True)
    token_kind = SerializableEnumField(
        enum_class=TokenKind,
        required=True,
        allow_only=[TokenKind.ERC20, TokenKind.ERC721],
    )
    weight = FloatingPercentageField(required=True)


class BaseAssetSchema(Schema):
    name = NonEmptyStringField(required=True)


class AssetWithOraclesSchema(BaseAssetSchema):
    identifier = EmptyAsNoneStringField(required=False, load_default=None)
    symbol = EmptyAsNoneStringField(load_default=None)
    coingecko = EmptyAsNoneStringField(load_default=None)
    cryptocompare = EmptyAsNoneStringField(load_default=None)

    def __init__(
            self,
            identifier_required: bool,
            coingecko: Coingecko | None = None,
            cryptocompare: Cryptocompare | None = None,
    ) -> None:
        super().__init__()
        self.identifier_required = identifier_required
        self.coingecko_obj = coingecko
        self.cryptocompare_obj = cryptocompare

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if self.identifier_required is True and data['identifier'] is None:
            raise ValidationError(message='Asset identifier should be given', field_name='identifier')  # noqa: E501
        if self.coingecko_obj is not None:
            _validate_single_oracle_id(data, 'coingecko', self.coingecko_obj)
        if self.cryptocompare_obj is not None and self.cryptocompare_obj.has_api_key() is True:
            _validate_single_oracle_id(data, 'cryptocompare', self.cryptocompare_obj)


class FiatAssetSchema(AssetWithOraclesSchema):
    @post_load
    def transform_data(self, data: dict[str, Any], **_kwargs: Any) -> FiatAsset:
        return FiatAsset.initialize(
            # asset id needs to be unique but no combination of asset data is guaranteed to be
            # unique. And especially with the ability to edit assets we need an external uuid.
            # TODO: Asset uuid is generated only for crypto and fiat assets, but we should figure
            # out a way to generate the identifier out of the asset fields, same as we do for
            # evm tokens.
            identifier=data['identifier'] if data['identifier'] is not None else str(uuid4()),
            name=data['name'],
            symbol=data['symbol'],
            coingecko=data['coingecko'],
            cryptocompare=data['cryptocompare'],
        )


class CryptoAssetFieldsSchema(AssetWithOraclesSchema):
    """
    Adds fields specific to crypto assets.
    We keep it separately from CryptoAssetSchema because CryptoAssetSchema has extra logic for
    checking identifier and asset_type, which is not needed for evm tokens.
    """
    started = TimestampField(load_default=None)
    swapped_for = AssetField(expected_type=CryptoAsset, load_default=None)
    forked = AssetField(expected_type=CryptoAsset, load_default=None)


class CryptoAssetSchema(CryptoAssetFieldsSchema):
    asset_type = AssetTypeField(load_default=None)

    def __init__(
            self,
            identifier_required: bool,
            coingecko: Coingecko | None = None,
            cryptocompare: Cryptocompare | None = None,
            expected_asset_type: AssetType | None = None,
    ) -> None:
        super().__init__(
            identifier_required=identifier_required,
            coingecko=coingecko,
            cryptocompare=cryptocompare,
        )
        self.expected_asset_type = expected_asset_type

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **kwargs: Any,
    ) -> None:
        super().validate_schema(data, **kwargs)
        if self.expected_asset_type is None and data['asset_type'] is None:
            raise ValidationError(message='asset_type should be given', field_name='asset_type')
        if self.expected_asset_type is not None and data['asset_type'] is not None and data['asset_type'] != self.expected_asset_type:  # noqa: E501
            raise ValidationError(message=f'asset_type should be {self.expected_asset_type}', field_name='asset_type')  # noqa: E501

    @post_load
    def transform_data(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, CryptoAsset]:
        crypto_asset = CryptoAsset.initialize(
            # asset id needs to be unique but no combination of asset data is guaranteed to be
            # unique. And especially with the ability to edit assets we need an external uuid.
            # TODO: Asset uuid is generated only for crypto and fiat assets, but we should figure
            # out a way to generate the identifier out of the asset fields, same as we do for
            # evm tokens.
            identifier=data['identifier'] if data['identifier'] is not None else str(uuid4()),
            name=data['name'],
            symbol=data['symbol'],
            asset_type=self.expected_asset_type if self.expected_asset_type is not None else data['asset_type'],  # noqa: E501
            started=data['started'],
            swapped_for=data['swapped_for'],
            forked=data['forked'],
            coingecko=data['coingecko'],
            cryptocompare=data['cryptocompare'],
        )
        return {'crypto_asset': crypto_asset}


class TokenFieldsSchema(CryptoAssetFieldsSchema):
    """Fields shared by all token types.

    Name, symbol and decimals are nullable since the DB stores NULL for them when the token
    information could not be queried. Adding, editing and importing a token all accept them.
    """
    name = NonEmptyStringField(required=True, allow_none=True)
    decimals = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=0,
            error='Token decimals should be greater than or equal to 0',
        ),
        required=True,
        allow_none=True,
    )

    def __init__(
            self,
            coingecko: Coingecko | None = None,
            cryptocompare: Cryptocompare | None = None,
    ) -> None:
        super().__init__(
            identifier_required=False,  # for tokens is always computed from the address and token specific fields  # noqa: E501
            coingecko=coingecko,
            cryptocompare=cryptocompare,
        )


class TokenWithDecimalAndProtocolSchema(TokenFieldsSchema):
    protocol = EmptyAsNoneStringField(load_default=None)


class EvmTokenSchema(TokenWithDecimalAndProtocolSchema):
    address = EvmAddressField(required=True)
    evm_chain = EvmChainNameField(required=True)
    token_kind = SerializableEnumField(
        enum_class=TokenKind,
        required=True,
        allow_only=EVM_TOKEN_KINDS,
    )
    collectible_id = EmptyAsNoneStringField(load_default=None)
    underlying_tokens = DelimitedOrNormalList(
        fields.Nested(UnderlyingTokenInfoSchema),
        load_default=None,
    )

    def __init__(
            self,
            is_new_token: bool,
            coingecko: Coingecko | None = None,
            cryptocompare: Cryptocompare | None = None,
    ) -> None:
        """If is_new_token is False, so for an edit or an import, the ERC721 ids that rotki
        accepted in the past are still valid, such as 007. The id is kept as is, since it is part
        of the identifier of the existing token.
        """
        super().__init__(coingecko=coingecko, cryptocompare=cryptocompare)
        self.is_new_token = is_new_token

    def _is_valid_collectible_id(self, collectible_id: str, token_kind: TokenKind) -> bool:
        if not collectible_id.isdigit():
            return False
        if not self.is_new_token and token_kind == TokenKind.ERC721:
            return True

        return (  # only the canonical form, since any other makes an id that matches no token
            len(collectible_id) <= MAX_COLLECTIBLE_ID_DIGITS and
            collectible_id.isascii() and
            str(id_number := int(collectible_id)) == collectible_id and
            id_number <= MAX_COLLECTIBLE_ID
        )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **kwargs: Any,
    ) -> None:
        super().validate_schema(data, **kwargs)
        if (given_underlying_tokens := data.get('underlying_tokens')) is not None:
            weight_sum = sum(x['weight'] for x in given_underlying_tokens)
            if weight_sum > ONE:
                raise ValidationError(
                    f'The sum of underlying token weights for {data["address"]} '
                    f'is {weight_sum * 100} and exceeds 100%',
                )
            if weight_sum < ONE:
                raise ValidationError(
                    f'The sum of underlying token weights for {data["address"]} '
                    f'is {weight_sum * 100} and does not add up to 100%',
                )

        if data['token_kind'] in EVM_NFT_KINDS:
            if (collectible_id := data['collectible_id']) is None:
                raise ValidationError(
                    message='collectible_id is required for ERC721 and ERC1155 tokens',
                    field_name='collectible_id',
                )
            if not self._is_valid_collectible_id(collectible_id, data['token_kind']):
                raise ValidationError(
                    message='collectible_id must be a valid positive integer',
                    field_name='collectible_id',
                )
        elif data['collectible_id'] is not None:
            raise ValidationError(
                message='collectible_id can only be specified for ERC721 and ERC1155 tokens',
                field_name='collectible_id',
            )

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> EvmToken:
        if data['token_kind'] == TokenKind.ERC1155:
            decimals = ERC1155_DECIMALS.get((data['evm_chain'], data['address']), 0)
        elif data['token_kind'] == TokenKind.ERC721:
            decimals = 0
        else:
            decimals = data['decimals']

        return EvmToken.initialize(
            address=data['address'],
            chain_id=data['evm_chain'],
            token_kind=data['token_kind'],
            name=data['name'],
            symbol=data['symbol'],
            started=data['started'],
            forked=data['forked'],
            swapped_for=data['swapped_for'],
            coingecko=data['coingecko'],
            cryptocompare=data['cryptocompare'],
            decimals=decimals,
            protocol=data['protocol'],
            underlying_tokens=tuple(UnderlyingToken(
                address=entry['address'],
                token_kind=entry['token_kind'],
                weight=entry['weight'],
            ) for entry in data['underlying_tokens'] or ()),
            collectible_id=data['collectible_id'],
        )


class SolanaTokenSchema(TokenWithDecimalAndProtocolSchema):
    address = SolanaAddressField(required=True)
    token_kind = SerializableEnumField(
        enum_class=TokenKind,
        required=True,
        allow_only=[TokenKind.SPL_TOKEN, TokenKind.SPL_NFT],
    )

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> SolanaToken:
        return SolanaToken.initialize(
            address=data['address'],
            token_kind=data['token_kind'],
            name=data['name'],
            symbol=data['symbol'],
            started=data['started'],
            forked=data['forked'],
            swapped_for=data['swapped_for'],
            coingecko=data['coingecko'],
            cryptocompare=data['cryptocompare'],
            decimals=data['decimals'],
            protocol=data['protocol'],
        )


class HyperliquidTokenSchema(TokenFieldsSchema):
    address = HyperliquidTokenAddressField(required=True)

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> HyperliquidToken:
        return HyperliquidToken.initialize(
            address=data['address'],
            name=data['name'],
            symbol=data['symbol'],
            started=data['started'],
            forked=data['forked'],
            swapped_for=data['swapped_for'],
            coingecko=data['coingecko'],
            cryptocompare=data['cryptocompare'],
            decimals=data['decimals'],
        )


class BaseCustomAssetSchema(BaseAssetSchema):
    notes = EmptyAsNoneStringField(load_default=None)
    custom_asset_type = NonEmptyStringField(required=True)

    @post_load
    def make_custom_asset(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, CustomAsset]:
        custom_asset = CustomAsset.initialize(
            identifier=str(uuid4()),
            name=data['name'],
            notes=data['notes'],
            custom_asset_type=data['custom_asset_type'],
        )
        return {'custom_asset': custom_asset}


class CustomAssetWithIdentifierSchema(BaseCustomAssetSchema):
    identifier = fields.UUID(required=True)

    @post_load
    def make_custom_asset(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, CustomAsset]:
        custom_asset = CustomAsset.initialize(
            identifier=str(data['identifier']),
            name=data['name'],
            notes=data['notes'],
            custom_asset_type=data['custom_asset_type'],
        )
        return {'custom_asset': custom_asset}


class AssetSchema(Schema):
    asset_type = AssetTypeField(required=True)
    is_rebasing = fields.Boolean(load_default=None, allow_none=True)

    class Meta:
        # Set unknown = 'INCLUDE' to allow extra parameters
        unknown = 'include'

    def __init__(
            self,
            identifier_required: bool,
            disallowed_asset_types: list[AssetType] | None = None,
            coingecko: Coingecko | None = None,
            cryptocompare: Cryptocompare | None = None,
            **kwargs: Any,
    ) -> None:
        """
        Initializes an asset schema depending on the given asset type.

        If identifier_required is True then the identifier field is required. This is the case
        for edits and imports, where the asset may have been created by an older version.
        Provided asset_type must not be in disallowed_asset_types list.
        If coingecko is not None then the coingecko identifier has to be valid.
        If cryptocompare has an API key then the cryptocompare identifier has to be valid.
        """
        super().__init__(**kwargs)
        self.identifier_required = identifier_required
        self.disallowed_asset_types = disallowed_asset_types
        self.coingecko_obj = coingecko
        self.cryptocompare_obj = cryptocompare

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, AssetWithNameAndType | bool | None]:
        """Returns a deserialized asset based on the given asset type"""
        asset_type = data.pop('asset_type')
        is_rebasing = data.pop('is_rebasing')
        if self.disallowed_asset_types is not None and asset_type in self.disallowed_asset_types:
            raise ValidationError(
                field_name='asset_type',
                message=f'Asset type {asset_type} is not allowed in this context',
            )

        if asset_type == AssetType.CUSTOM_ASSET:
            asset = CustomAssetWithIdentifierSchema().load(data)['custom_asset']
        elif asset_type == AssetType.FIAT:
            asset = FiatAssetSchema(
                identifier_required=self.identifier_required,
                coingecko=self.coingecko_obj,
                cryptocompare=self.cryptocompare_obj,
            ).load(data)
        elif asset_type == AssetType.EVM_TOKEN:
            asset = EvmTokenSchema(
                is_new_token=not self.identifier_required,
                coingecko=self.coingecko_obj,
                cryptocompare=self.cryptocompare_obj,
            ).load(data)
        elif asset_type == AssetType.SOLANA_TOKEN:
            asset = SolanaTokenSchema(
                coingecko=self.coingecko_obj,
                cryptocompare=self.cryptocompare_obj,
            ).load(data)
        elif asset_type == AssetType.HYPERLIQUID_TOKEN:
            asset = HyperliquidTokenSchema(
                coingecko=self.coingecko_obj,
                cryptocompare=self.cryptocompare_obj,
            ).load(data)
        else:  # only other case is generic crypto asset
            asset = CryptoAssetSchema(
                expected_asset_type=asset_type,
                identifier_required=self.identifier_required,
                coingecko=self.coingecko_obj,
                cryptocompare=self.cryptocompare_obj,
            ).load(data)['crypto_asset']

        return {'asset': asset, 'is_rebasing': is_rebasing}


class ExportedAssetsSchema(Schema):
    version = NonEmptyStringField(required=True)
    assets = fields.List(fields.Nested(AssetSchema(identifier_required=True)), load_default=None)
