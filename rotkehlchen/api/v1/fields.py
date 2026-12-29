import json
import logging
import re
import urllib
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import webargs
from eth_utils import to_checksum_address
from marshmallow import fields
from marshmallow.exceptions import ValidationError
from marshmallow.utils import is_iterable_but_not_string
from werkzeug.datastructures import FileStorage

from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.assets.asset import (
    Asset,
    AssetWithNameAndType,
    AssetWithOracles,
    CryptoAsset,
    CustomAsset,
    EvmToken,
    HyperliquidToken,
    Nft,
    SolanaToken,
)
from rotkehlchen.assets.types import AssetType
from rotkehlchen.chain.bitcoin.hdkey import HDKey
from rotkehlchen.chain.bitcoin.utils import is_valid_derivation_path
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.chain.hyperliquid.validation import is_valid_hyperliquid_token_address
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.chain.solana.validation import is_valid_solana_address
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.misc import NFT_DIRECTIVE
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import XPUBError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.deserialization import deserialize_price
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.inquirer import CurrentPriceOracle
from rotkehlchen.locations.types import LocationIdentifier, deserialize_location_identifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_btc_tx_id,
    deserialize_fval,
    deserialize_hex_color_code,
    deserialize_timestamp,
    deserialize_tx_signature,
)
from rotkehlchen.types import (
    SUPPORTED_CHAIN_IDS,
    ApiKey,
    ApiSecret,
    BTCTxId,
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    HexColorCode,
    HyperliquidTokenAddress,
    Price,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    Timezone,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from enum import Enum, StrEnum

    from rotkehlchen.utils.mixins.enums import (
        DBCharEnumMixIn,
        DBIntEnumMixIn,
        SerializableEnumIntValueMixin,
        SerializableEnumMixin,
        SerializableEnumNameMixin,
    )

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class IncludeExcludeListPayload(TypedDict):
    values: list[str]
    behaviour: NotRequired[Literal['include', 'exclude']]


class IncludeExcludeListField(fields.Field[IncludeExcludeFilterData]):
    """ A field that accepts an object like the following and deserializes it to the proper types.
    {
        "values": [val1, val2, val3],
        "behaviour": "exclude"
    }
    Eventually, this object will be used to create a filter query to the db, to return all the db
    table entries where this field's value is not in [val1, val2, val3]. The behaviour key
    can be either "include" or "exclude" and it defaults to "include" if not present.
    """
    def __init__(
            self,
            values_field: SerializableEnumField,
            *args: Any,
            **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.values_field = values_field

    def _deserialize(
            self,
            value: IncludeExcludeListPayload,
            attr: str | None,
            data: Any,
            **kwargs: Any,
    ) -> IncludeExcludeFilterData:

        if not isinstance(value, dict) or 'values' not in value:
            raise ValidationError(message="'values' key is missing.", field_name='values')

        if 'behaviour' not in value:
            # If for any reason the behaviour key is not given, we use the default behaviour.
            value['behaviour'] = 'include'

        values = value['values']
        behaviour = value['behaviour']

        if not isinstance(behaviour, str) or behaviour not in {'include', 'exclude'}:
            raise ValidationError(
                message="Behaviour must be either 'include' or 'exclude'.",
                field_name='behaviour',
            )

        try:
            deserialized_values = DelimitedOrNormalList(self.values_field).deserialize(values)
        except DeserializationError as e:
            raise ValidationError(message=str(e), field_name='values') from e

        deserialized_behaviour = 'IN' if behaviour == 'include' else 'NOT IN'
        return IncludeExcludeFilterData(
            values=deserialized_values,  # type: ignore[arg-type] #  it should be a history event
            operator=deserialized_behaviour,  # type: ignore[arg-type]
        )


class DelimitedOrNormalList(webargs.fields.DelimitedList):
    """This is equal to DelimitedList in webargs v5.6.0

    Essentially accepting either a delimited string or a list-like object

    We introduce it due to them implementing https://github.com/marshmallow-code/webargs/issues/423

    We also enforce the len(list) != 0 rule here.
    """

    def __init__(
            self,
            cls_or_instance: Any,
            *,
            _delimiter: str | None = None,
            **kwargs: Any,
    ) -> None:
        super().__init__(cls_or_instance, **kwargs)

    def _deserialize(  # type: ignore  # we may get a list in value
            self,
            value: list[str] | str,
            attr: str | None,
            data: dict[str, Any],
            **kwargs: Any,
    ) -> list[Any]:
        """Adjusting code for _deserialize so that it also works for list-like objects

        Adjusting code from
        https://github.com/marshmallow-code/webargs/blob/dev/src/webargs/fields.py#L71
        so that it uses the list-like detection seen in
        https://github.com/marshmallow-code/webargs/blob/f1ae764973b6492e3c69109060c95240b7cc3d41/src/webargs/fields.py#L69
        which was removed as part of https://github.com/marshmallow-code/webargs/issues/423
        """
        try:
            ret = (
                value
                if is_iterable_but_not_string(value)
                else value.split(self.delimiter)  # type: ignore
            )
        except AttributeError as e:
            raise self.make_error('invalid') from e

        if len(value) == 0:
            raise ValidationError('List cant be empty')

        # purposefully skip the superclass here
        return fields.List._deserialize(self, ret, attr, data, **kwargs)  # pylint: disable=bad-super-call


class TimestampField(fields.Field):

    def __init__(self, ts_multiplier: int = 1, **kwargs: Any) -> None:
        self.ts_multiplier = ts_multiplier
        super().__init__(**kwargs)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Timestamp:
        try:
            timestamp = deserialize_timestamp(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return Timestamp(timestamp * self.ts_multiplier)


class TimestampMSField(fields.Field):

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> TimestampMS:
        try:
            timestamp = deserialize_timestamp(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return TimestampMS(timestamp)


class TimestampUntilNowField(TimestampField):

    def _deserialize(
            self,
            value: str,
            attr: str | None,
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> Timestamp:
        timestamp = super()._deserialize(value, attr, data, **kwargs)
        if timestamp > ts_now():
            raise ValidationError('Given date cannot be in the future')

        return Timestamp(timestamp * self.ts_multiplier)


class ColorField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> HexColorCode:
        try:
            color_code = deserialize_hex_color_code(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return color_code


class TaxFreeAfterPeriodField(fields.Field):

    def _deserialize(
            self,
            value: int,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> int:
        try:
            value = int(value)
        except ValueError:
            raise ValidationError(f'{value} is not a valid integer') from None

        if value < -1:
            raise ValidationError(
                'The taxfree_after_period value can not be negative, except for '
                'the value of -1 to disable the setting',
            )
        if value == 0:
            raise ValidationError('The taxfree_after_period value can not be set to zero')

        return value


class AmountField(fields.Field[FVal]):

    @staticmethod
    def _serialize(
            value: FVal | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        # TODO: Check if this function is actually used and if value can actually be missing here
        # See https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=106815946
        return str(value) if value else None

    def _deserialize(
            self,
            value: str | int,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> FVal:
        try:
            amount = deserialize_fval(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return amount


class PositiveAmountField(AmountField):

    def _deserialize(
            self,
            value: str | int,
            attr: str | None,
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> FVal:
        amount = super()._deserialize(value, attr, data, **kwargs)
        if amount <= ZERO:
            raise ValidationError(f'Non-positive amount {value} given. Amount should be > 0')

        return amount


class PriceField(fields.Field[FVal]):

    @staticmethod
    def _serialize(
            value: FVal | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Price:
        try:
            price = deserialize_price(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if not price.num.is_finite():  # pylint: disable=no-member  # Price is an FVal NewType
            raise ValidationError('Price must be finite')
        if price < ZERO:
            raise ValidationError('A negative price is not allowed')

        return price


class FloatingPercentageField(fields.Field[FVal]):

    @staticmethod
    def _serialize(
            value: FVal | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> FVal:
        try:
            percentage = FVal(value)
        except ValueError as e:
            raise ValidationError(str(e)) from e

        if percentage < ZERO:
            raise ValidationError('Percentage field can not be negative')
        if percentage > FVal(100):
            raise ValidationError('Percentage field can not be greater than 100')

        return percentage / FVal(100)


class BlockchainField(fields.Field):

    def __init__(
            self,
            *,
            exclude_types: Sequence[SupportedBlockchain] | None = None,
            allow_only: Sequence[SupportedBlockchain] | None = None,
            **kwargs: Any,
    ) -> None:
        self.exclude_types = exclude_types
        self.allow_only = allow_only
        super().__init__(**kwargs)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> SupportedBlockchain:
        try:
            chain_type = SupportedBlockchain.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.allow_only and chain_type not in self.allow_only:
            raise ValidationError(f'Blockchain name {value!s} is not allowed in this endpoint')
        if self.exclude_types and chain_type in self.exclude_types:
            raise ValidationError(f'Blockchain name {value!s} is not allowed in this endpoint')
        return chain_type


class SerializableEnumField(fields.Field):
    """A field that takes an enum following the SerializableEnumMixin interface"""
    def __init__(
            self,
            enum_class: type[SerializableEnumNameMixin | SerializableEnumIntValueMixin | DBCharEnumMixIn | DBIntEnumMixIn],  # noqa: E501
            exclude_types: Sequence[Enum] | None = None,
            allow_only: Sequence[Enum] | None = None,
            **kwargs: Any,
    ) -> None:
        """We give all possible types as unions instead of just type[SerializableEnumMixin]
        due to this bug https://github.com/python/mypy/issues/4717
        Normally it should have sufficed to give just the former.
        """
        self.exclude_types = exclude_types
        self.allow_only = allow_only
        self.enum_class = enum_class
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: SerializableEnumMixin | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return value.serialize()

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Any:
        try:
            result = self.enum_class.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.allow_only is not None and result not in self.allow_only:
            raise ValidationError(f'{result} is not one of the valid values for this endpoint')

        if self.exclude_types is not None and result in self.exclude_types:
            raise ValidationError(f'{result} is not one of the valid values for this endpoint')

        return result


class StrEnumField(fields.Field):
    """A field that takes a python 3.11+ StrEnum"""
    def __init__(self, enum_class: type[StrEnum], **kwargs: Any) -> None:
        """We give all possible types as unions instead of just type[SerializableEnumMixin]
        due to this bug https://github.com/python/mypy/issues/4717
        Normally it should have sufficed to give just the former.
        """
        self.enum_class = enum_class
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: SerializableEnumMixin | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return value.value

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Any:
        try:
            result = self.enum_class(value)
        except ValueError as e:
            raise ValidationError(f'Illegal value {value} for {self.enum_class}') from e

        return result


class EvmChainNameField(fields.Field):
    """A special case of serializing to an enum. Using the string name of an evm
    chain to serialize to chain id, so the frontend does not have to remember a
    mapping of chain id to evm chain name"""

    def __init__(self, *, limit_to: list[SUPPORTED_CHAIN_IDS] | None = None, **kwargs: Any) -> None:  # noqa: E501
        self.limit_to = limit_to
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: ChainID | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        return value.to_name() if value else None

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> ChainID:
        try:
            chain_id = ChainID.deserialize_from_name(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.limit_to is not None and chain_id not in self.limit_to:
            raise ValidationError(
                f'Given chain_id {value} is not one of '
                f'{",".join([str(x) for x in self.limit_to])} as needed by the endpoint',
            )

        return chain_id


class EvmChainLikeNameField(fields.Field):
    """A special case of serializing to an enum. Using the string name of an evm
    chain to serialize to SupportedBlockchain. Should be superset of EvmChainNameField"""

    def __init__(self, *, limit_to: list[SupportedBlockchain] | None = None, **kwargs: Any) -> None:  # noqa: E501
        self.limit_to = limit_to
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: SupportedBlockchain | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        return value.name.lower() if value else None

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> SupportedBlockchain:
        try:
            chain = SupportedBlockchain.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.limit_to is not None and chain not in self.limit_to:
            raise ValidationError(
                f'Given chain {value} is not one of '
                f'{",".join([str(x) for x in self.limit_to])} as needed by the endpoint',
            )

        return chain


def _deserialize_to_asset(real_value: str) -> Asset:
    if real_value.startswith(NFT_DIRECTIVE):
        return Nft(identifier=real_value)
    return Asset(identifier=real_value).check_existence()


def _deserialize_to_asset_with_name_and_type(real_value: str) -> AssetWithNameAndType:
    return Asset(identifier=real_value).resolve_to_asset_with_name_and_type()


def _deserialize_to_asset_with_oracles(real_value: str) -> AssetWithOracles:
    return Asset(identifier=real_value).resolve_to_asset_with_oracles()


ASSET_DESERIALIZERS: Final[dict[type, Callable[[str], Asset]]] = {
    Asset: _deserialize_to_asset,
    AssetWithNameAndType: _deserialize_to_asset_with_name_and_type,
    AssetWithOracles: _deserialize_to_asset_with_oracles,
    CryptoAsset: CryptoAsset,
    CustomAsset: CustomAsset,
    EvmToken: EvmToken,
    HyperliquidToken: HyperliquidToken,
    SolanaToken: SolanaToken,
}


class AssetField(fields.Field):

    def __init__(
            self,
            *,
            expected_type: type[Asset | (AssetWithNameAndType | (AssetWithOracles | (CryptoAsset | (EvmToken | (SolanaToken | (HyperliquidToken | CustomAsset))))))],  # noqa: E501
            form_with_incomplete_data: bool = False,
            **kwargs: Any,
    ) -> None:
        self.expected_type = expected_type
        self.form_with_incomplete_data = form_with_incomplete_data
        self._asset_deserializer = ASSET_DESERIALIZERS.get(expected_type, expected_type)
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: Asset | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        # Asset can be missing so we need to handle None when serializing from schema
        return value.identifier if value else None

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Asset:
        if isinstance(value, str) is False:
            raise ValidationError(f'Tried to initialize an asset out of a non-string identifier {value}')  # noqa: E501
        # Since the identifier could be url encoded for evm tokens in urls we need to unquote it
        real_value: str = urllib.parse.unquote(value)
        try:
            return self._asset_deserializer(real_value)
        except (DeserializationError, UnknownAsset, WrongAssetType) as e:
            raise ValidationError(str(e)) from e


class UnionAssetField(fields.Field):

    def __init__(self, allowed_types: tuple[type[Asset], ...], **kwargs: Any) -> None:
        self.allowed_types = allowed_types
        self._deserializers = tuple(ASSET_DESERIALIZERS.get(t, t) for t in allowed_types)
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: Asset | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        return value.identifier if value else None

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Asset:
        if isinstance(value, str) is False:
            raise ValidationError(f'Tried to initialize an asset out of a non-string identifier {value}')  # noqa: E501
        real_value: str = urllib.parse.unquote(value)
        for deser in self._deserializers:
            with suppress(DeserializationError, UnknownAsset, WrongAssetType):
                return deser(real_value)
        type_names = ', '.join(t.__name__ for t in self.allowed_types)
        raise ValidationError(f'Asset {real_value} is not one of {type_names}')


class MaybeAssetField(fields.Field):

    def __init__(
            self,
            *,
            expected_type: type[AssetWithOracles],  # the only possible type now
            form_with_incomplete_data: bool = False,
            **kwargs: Any,
    ) -> None:
        self.form_with_incomplete_data = form_with_incomplete_data
        self.expected_type = expected_type
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: Asset | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str | None:
        # Asset can be missing so we need to handle None when serializing from schema
        return str(value.identifier) if value else None

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Asset | None:
        try:
            asset = Asset(identifier=value).resolve_to_asset_with_oracles()
        except DeserializationError as e:
            raise ValidationError(str(e)) from e
        except (UnknownAsset, WrongAssetType):
            log.error(f'Failed to deserialize asset {value}')
            return None

        return asset


class EvmAddressField(fields.Field):

    @staticmethod
    def _serialize(
            value: ChecksumEvmAddress | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> ChecksumEvmAddress:
        # Make sure that given value is an ethereum address
        try:
            address = to_checksum_address(value)
        except (ValueError, TypeError) as e:
            raise ValidationError(
                f'Given value {value} is not an ethereum address',
                field_name='address',
            ) from e

        return address


class SolanaAddressField(fields.Field):

    @staticmethod
    def _serialize(
            value: SolanaAddress | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> SolanaAddress:
        if not is_valid_solana_address(value):
            raise ValidationError(
                f'Given value {value} is not a solana address',
                field_name='address',
            )

        return SolanaAddress(value)


class HyperliquidTokenAddressField(fields.Field):

    @staticmethod
    def _serialize(
            value: HyperliquidTokenAddress | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> HyperliquidTokenAddress:
        if is_valid_hyperliquid_token_address(value) is False:
            raise ValidationError(
                f'Given value {value} is not a Hyperliquid Core token address',
                field_name='address',
            )

        return HyperliquidTokenAddress(value.lower())


class BaseTransactionHashField[T_TxHash: EVMTxHash | Signature | BTCTxId](fields.Field, ABC):

    @staticmethod
    @abstractmethod
    def deserialize_string_value(value: str) -> T_TxHash:
        ...

    @staticmethod
    def _serialize(
            value: T_TxHash | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> T_TxHash:
        if not isinstance(value, str):
            raise ValidationError('Transaction hash should be a string')

        return self.deserialize_string_value(value)


class EVMTransactionHashField(BaseTransactionHashField[EVMTxHash]):

    @staticmethod
    def deserialize_string_value(value: str) -> EVMTxHash:
        """Ensure that the given value is a valid evm transaction hash and deserialize it.
        May raise ValidationError or DeserializationError.
        """
        try:
            txhash = bytes.fromhex(value.removeprefix('0x'))
        except ValueError as e:
            raise ValidationError(f'Could not turn transaction hash {value} to bytes') from e

        if (length := len(txhash)) != 32:
            raise ValidationError(f'EVM transaction hashes should be 32 bytes in length. Given {length=}')  # noqa: E501

        return deserialize_evm_tx_hash(txhash)


class SolanaSignatureField(BaseTransactionHashField[Signature]):

    @staticmethod
    def deserialize_string_value(value: str) -> Signature:
        return deserialize_tx_signature(value)


class BitcoinTxIdField(BaseTransactionHashField[BTCTxId]):

    @staticmethod
    def deserialize_string_value(value: str) -> BTCTxId:
        """Ensure the given value is a valid bitcoin transaction id and deserialize it.

        Deserializing through the common function normalizes the case, which matters since
        the id is what the group identifier of the event is built from and what the saved
        transaction is looked up by. An uppercase id would create a second group for a
        transaction that already has one.

        May raise ValidationError.
        """
        try:
            return deserialize_btc_tx_id(value)
        except DeserializationError as e:
            raise ValidationError(f'Invalid bitcoin transaction id {value}. {e!s}') from e


class AssetTypeField(fields.Field):

    def __init__(self, *, exclude_types: Sequence[AssetType] | None = None, **kwargs: Any) -> None:
        self.exclude_types = exclude_types
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: AssetType | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> AssetType:
        try:
            asset_type = AssetType.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.exclude_types and asset_type in self.exclude_types:
            raise ValidationError(f'Asset type {asset_type!s} is not allowed in this endpoint')

        return asset_type


class LocationField(fields.Field):

    def __init__(self, *, limit_to: tuple[LocationIdentifier, ...] | None = None, **kwargs: Any) -> None:  # noqa: E501
        self.limit_to = limit_to
        super().__init__(**kwargs)

    @staticmethod
    def _serialize(
            value: LocationIdentifier | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value)

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> LocationIdentifier:
        try:
            location = deserialize_location_identifier(value)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        if self.limit_to is not None and location not in self.limit_to:
            raise ValidationError(
                f'Given location {value} is not one of '
                f'{",".join([str(x) for x in self.limit_to])} as needed by the endpoint',
            )

        return location


class LocationMappingsField(fields.Field):
    """Location values of an imported file mapped to the locations they stand for. A
    multipart form upload carries the mapping as a JSON string."""

    def _deserialize(
            self,
            value: Any,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> dict[str, LocationIdentifier]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as e:
                raise ValidationError(f'Location mappings are not valid JSON: {e!s}') from e
        if not isinstance(value, dict):
            raise ValidationError('Location mappings must map values to location identifiers')

        mappings = {}
        for raw_value, raw_location in value.items():
            if not isinstance(raw_value, str):
                raise ValidationError(f'Invalid mapped location value {raw_value!r}')
            try:
                mappings[raw_value.strip()] = deserialize_location_identifier(raw_location)
            except DeserializationError as e:
                raise ValidationError(str(e)) from e
        return mappings


LOCATION_ICON_RE: Final = re.compile(r'lu-[a-z0-9-]+')


class LocationIconField(fields.String):
    """The name of an icon of the frontend icon library"""

    def _deserialize(
            self,
            value: str,
            attr: str | None,
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> str:
        icon = super()._deserialize(value, attr, data, **kwargs)
        if LOCATION_ICON_RE.fullmatch(icon) is None:
            raise ValidationError(f'{icon} is not an icon name such as lu-landmark')
        return icon


class ApiKeyField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> ApiKey:
        if not isinstance(value, str):
            raise ValidationError('Given API Key should be a string')
        return ApiKey(value)


class ApiSecretField(fields.Field):

    @staticmethod
    def _serialize(
            value: ApiSecret | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> str:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        return str(value.decode())

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> ApiSecret:
        if not isinstance(value, str):
            raise ValidationError('Given API Secret should be a string')
        return ApiSecret(value.encode())


class DirectoryField(fields.Field):

    def _deserialize(
            self,
            value: Any,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Path:
        if not isinstance(value, str):
            raise ValidationError('Directory path must be a string')
        if value == '' or '\x00' in value:
            raise ValidationError(f'Given path {value!r} is not a valid directory path')

        path = Path(value)
        if not path.exists():
            raise ValidationError(f'Given path {value} does not exist')

        if not path.is_dir():
            raise ValidationError(f'Given path {value} is not a directory')

        return path


class AssetConflictsField(fields.Field):

    @staticmethod
    def _serialize(
            value: dict[str, Any] | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> dict[str, Any]:
        assert value, 'should never be called with None'  # type kept due to Liskov principle
        # TODO: If this ever gets used we probably need to change
        # the dict keys to identifiers from assets
        return value

    def _deserialize(
            self,
            value: dict[str, str],
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> dict[Asset, Literal['remote', 'local']]:
        if not isinstance(value, dict):
            raise ValidationError('A dict object should be given for the conflictss')

        if len(value) == 0:
            raise ValidationError('An empty dict object should not be given. Provide null instead')

        deserialized_dict = {}
        for asset_id, choice in value.items():
            try:
                asset = Asset(asset_id).check_existence()
            except UnknownAsset as e:
                raise ValidationError(f'Unknown asset identifier {asset_id}') from e

            if choice not in {'remote', 'local'}:
                raise ValidationError(
                    f'Unknown asset update choice: {choice}. Valid values '
                    f'are "remote" or "local"',
                )

            deserialized_dict[asset] = choice

        return deserialized_dict  # type: ignore


class FileField(fields.Field):

    def __init__(self, *, allowed_extensions: Sequence[str] | None = None, **kwargs: Any) -> None:
        self.allowed_extensions = allowed_extensions
        super().__init__(**kwargs)

    def _deserialize(
            self,
            value: str | FileStorage,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> Path | FileStorage:
        if isinstance(value, FileStorage):
            if self.allowed_extensions is not None and value.filename and not any(value.filename.endswith(x) for x in self.allowed_extensions):  # noqa: E501
                raise ValidationError(
                    f'Given file {value.filename} does not end in any of '
                    f'{",".join(self.allowed_extensions)}',
                )

            return value

        if not isinstance(value, str):
            raise ValidationError('Provided non string or file type for file')

        path = Path(value)
        if not path.exists():
            raise ValidationError(f'Given path {value} does not exist')

        if not path.is_file():
            raise ValidationError(f'Given path {value} is not a file')

        if self.allowed_extensions is not None and not any(path.suffix == x for x in self.allowed_extensions):  # noqa: E501
            raise ValidationError(
                f'Given file {path} does not end in any of '
                f'{",".join(self.allowed_extensions)}',
            )

        return path


class XpubField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> HDKey:
        if not isinstance(value, str):
            raise ValidationError('Xpub should be a string')

        try:
            hdkey = HDKey.from_xpub(value, path='m')
        except XPUBError as e:
            raise ValidationError(str(e)) from e

        return hdkey


class DerivationPathField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> str:
        valid, msg = is_valid_derivation_path(value)
        if not valid:
            raise ValidationError(msg)

        return value


class CurrentPriceOracleField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> CurrentPriceOracle:
        try:
            current_price_oracle = CurrentPriceOracle.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(f'Invalid current price oracle: {value}') from e

        return current_price_oracle


class HistoricalPriceOracleField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> HistoricalPriceOracle:
        try:
            historical_price_oracle = HistoricalPriceOracle.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(f'Invalid historical price oracle: {value}') from e

        return historical_price_oracle


class EvmIndexerField(fields.Field):

    def _deserialize(
            self,
            value: str,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> EvmIndexer:
        try:
            return EvmIndexer.deserialize(value)
        except DeserializationError as e:
            raise ValidationError(f'Invalid EVM indexer: {value}') from e


class NonEmptyList(fields.List):

    def _deserialize(
            self,
            value: Any,
            attr: str | None,
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> list[Any]:
        result = super()._deserialize(value=value, attr=attr, data=data, **kwargs)
        if len(result) == 0:
            raise ValidationError('List cant be empty')

        return result


class EmptyAsNoneStringField(fields.String):
    """A string field that converts empty strings to None"""
    def _deserialize(self, value: Any, attr: str | None, data: Mapping[str, Any] | None, **kwargs: Any) -> str | None:  # type: ignore[override]  # noqa: E501
        # First call parent's deserialize to handle type conversion and validation
        result = super()._deserialize(value=value, attr=attr, data=data, **kwargs)
        if result == '':  # Convert empty strings to None
            return None

        return result


class NonEmptyStringField(fields.String):
    """String that raises a validation error for empty strings"""

    def _deserialize(self, value: Any, attr: str | None, data: Mapping[str, Any] | None, **kwargs: Any) -> str:  # noqa: E501
        # First call parent's deserialize to handle type conversion and validation
        result = super()._deserialize(value=value, attr=attr, data=data, **kwargs)
        if result == '':  # Raise error if empty string
            raise ValidationError('Field cannot be an empty string')

        return result


class TimezoneField(EmptyAsNoneStringField):
    """A string field that validates and deserializes IANA timezone names."""

    def _deserialize(self, value: Any, attr: str | None, data: Mapping[str, Any] | None, **kwargs: Any) -> Timezone | None:  # type: ignore[override]  # noqa: E501
        result = super()._deserialize(value=value, attr=attr, data=data, **kwargs)
        if result is None:
            return None

        try:
            ZoneInfo(result)
        except ZoneInfoNotFoundError as e:
            raise ValidationError(
                f'Invalid timezone "{result}". Please use an IANA timezone such as "Europe/Madrid".',  # noqa: E501
            ) from e

        return Timezone(result)


class EvmCounterpartyField(fields.Field):
    """
    Checks if the value provided is among a set of valid counterparties provided.
    The set of valid options can be dynamically populated by calling set_counterparties
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.counterparties: set[str] | None = None
        super().__init__(*args, **kwargs)

    def set_counterparties(self, counterparties: set[str]) -> None:
        self.counterparties = counterparties

    def _deserialize(
            self,
            value: str | None,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **_kwargs: Any,
    ) -> str | None:
        assert self.counterparties is not None, 'Set of counterparties not provided in EvmCounterpartyField'  # noqa: E501
        if value is not None and value not in self.counterparties:
            raise ValidationError(f'Unknown counterparty {value} provided')

        return value
