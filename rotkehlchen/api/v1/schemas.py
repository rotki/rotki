import json
import logging
import operator
import re
import tempfile
import typing
from contextvars import ContextVar
from datetime import UTC, date, datetime
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast, get_args
from urllib.parse import unquote

import marshmallow
import webargs
from eth_utils import is_checksum_address, is_hexstr, to_checksum_address
from marshmallow import INCLUDE, Schema, fields, post_load, pre_load, validate, validates_schema
from marshmallow.exceptions import ValidationError
from werkzeug.datastructures import FileStorage

from rotkehlchen.accounting.annual.types import OVERRIDE_TREATMENTS, TREATMENTS
from rotkehlchen.accounting.cost_basis.pnl import RealizedPnlGroupBy
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    PnlExportFile,
    is_valid_csv_delimiter,
)
from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.assets.asset import (
    Asset,
    AssetWithNameAndType,
    AssetWithOracles,
    CryptoAsset,
    EvmToken,
    SolanaToken,
)
from rotkehlchen.assets.ignored_assets_handling import IgnoredAssetsHandling
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.banks.manifest import BankConnectorType
from rotkehlchen.chain.accounts import OptionalBlockchainAccount
from rotkehlchen.chain.bitcoin.bch.utils import (
    is_valid_bitcoin_cash_address,
    validate_bch_address_input,
)
from rotkehlchen.chain.bitcoin.hdkey import HDKey, XpubType
from rotkehlchen.chain.bitcoin.utils import (
    is_valid_bitcoin_address,
    is_valid_btc_address,
    scriptpubkey_to_btc_address,
)
from rotkehlchen.chain.constants import NON_BITCOIN_CHAINS
from rotkehlchen.chain.dogecoin.validation import is_valid_dogecoin_address
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2
from rotkehlchen.chain.ethereum.modules.eth2.structures import PerformanceStatusFilter
from rotkehlchen.chain.ethereum.modules.lido_csm.constants import LidoCsmStakingModule
from rotkehlchen.chain.ethereum.modules.nft.structures import NftLpHandling
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.ens.utils import is_valid_ens_name
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.chain.evm.names import maybe_resolve_name
from rotkehlchen.chain.evm.nft_metadata import STORED_IMAGE_RE
from rotkehlchen.chain.evm.types import EvmIndexer, SerializableChainIndexerOrder
from rotkehlchen.chain.solana.validation import is_valid_solana_address
from rotkehlchen.chain.substrate.types import SubstrateAddress, SubstratePublicKey
from rotkehlchen.chain.substrate.utils import (
    get_substrate_address_from_public_key,
    is_valid_substrate_address,
)
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_ETH, A_ETH2
from rotkehlchen.constants.location_details import get_formatted_location_name
from rotkehlchen.constants.misc import ONE, VALID_LOGLEVELS, ZERO
from rotkehlchen.constants.resolver import EVM_CHAIN_DIRECTIVE
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.data_import.manager import DataImportSource
from rotkehlchen.db.cache import IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX
from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, ReminderEntry
from rotkehlchen.db.constants import (
    LINKABLE_ACCOUNTING_PROPERTIES,
    LINKABLE_ACCOUNTING_SETTINGS_NAME,
    HistoryMappingState,
)
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.filtering import (
    INTERNAL_TX_CONFLICTS_COLUMN_MAP,
    AccountingRulesFilterQuery,
    AddressbookFilterQuery,
    ConnectorAssetMappingsFilterQuery,
    CounterpartyAssetMappingsFilterQuery,
    CustomAssetsFilterQuery,
    DataIssuesFilterQuery,
    EthStakingEventFilterQuery,
    EvmEventFilterQuery,
    HistoricalBalancesFilterQuery,
    HistoryEventFilterQuery,
    HistoryEventWithCounterpartyFilterQuery,
    HistoryEventWithTxRefFilterQuery,
    InternalTxConflictsFilterQuery,
    NFTFilterQuery,
    PaginatedFilterQuery,
    SolanaEventFilterQuery,
    UserNotesFilterQuery,
    is_valid_order_by_attribute,
    make_location_label_with_chain_address_filter,
)
from rotkehlchen.db.settings import (
    NFT_MEDIA_DOMAIN_RE,
    NFT_MEDIA_POLICIES,
    DBSettings,
    ModifiableDBSettings,
)
from rotkehlchen.db.utils import DBAssetBalance, LocationData, get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import (
    AddressNotSupported,
    InputError,
    RemoteError,
    RequestFieldRemoteError,
    XPUBError,
)
from rotkehlchen.errors.serialization import DeserializationError, EncodingError
from rotkehlchen.exchanges.constants import (
    ALL_SUPPORTED_EXCHANGES,
    EXCHANGES_WITH_PASSPHRASE,
    EXCHANGES_WITHOUT_API_SECRET,
    SUPPORTED_EXCHANGES,
)
from rotkehlchen.exchanges.kraken import KrakenAccountType
from rotkehlchen.exchanges.regions import (
    GateRegion,
    OkxRegion,
    RawExchangeRegion,
    resolve_exchange_region,
)
from rotkehlchen.externalapis.ipfs import normalize_ipfs_gateway_url
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_checks import BucketStatus
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind, IssueState
from rotkehlchen.history.data_issues.diagnostics import (
    DEFAULT_TRACE_PAGE_SIZE,
    MAX_TRACE_PAGE_SIZE,
)
from rotkehlchen.history.data_issues.manager import MANUAL_RESOLVE_DISPOSITIONS
from rotkehlchen.history.data_issues.reconciliation import (
    DEFAULT_PAGE_SIZE as DEFAULT_RECONCILIATION_PAGE_SIZE,
    MAX_PAGE_SIZE as MAX_RECONCILIATION_PAGE_SIZE,
)
from rotkehlchen.history.data_issues.remediation.plans import APPROVAL_METHODS, PlanKind
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    AssetMovementExtraData,
    create_asset_movement_with_fee,
)
from rotkehlchen.history.events.structures.bank_transaction import BankTransactionEvent
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.solana_swap import SolanaSwapEvent
from rotkehlchen.history.events.structures.swap import (
    SwapEventExtraData,
    create_swap_events_multi_fee,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import (
    create_group_identifier_from_swap,
)
from rotkehlchen.history.types import NOT_EXPOSED_SOURCES, HistoricalPriceOracle
from rotkehlchen.icons import ALLOWED_ICON_EXTENSIONS
from rotkehlchen.locations.chains import (
    BITCOIN_LOCATIONS,
    BLOCKCHAIN_LOCATIONS,
    EVM_EVMLIKE_LOCATIONS,
)
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BINANCEUS,
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_COINBASE,
    LOCATION_COINBASEPRIME,
    LOCATION_COINBASEPRO,
    LOCATION_KRAKEN,
    LOCATION_SOLANA,
)
from rotkehlchen.locations.types import LocationIdentifier, LocationScope
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.oracles.structures import SETTABLE_CURRENT_PRICE_ORACLES
from rotkehlchen.serialization.deserialize import (
    deserialize_btc_tx_id,
    deserialize_evm_address,
    deserialize_solana_address,
)
from rotkehlchen.types import (
    AVAILABLE_MODULES_MAP,
    CHAINS_WITH_PENDING_TX_DECODING,
    CHAINS_WITH_TRANSACTION_DECODERS,
    CHAINS_WITH_TRANSACTIONS,
    CHAINS_WITH_TX_DECODING,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    EVM_CHAINS_WITH_TRANSACTIONS,
    NON_EVM_CHAINS,
    SUPPORTED_SUBSTRATE_CHAINS_TYPE,
    AddressbookEntry,
    AddressbookType,
    AddressNameSource,
    AssetAmount,
    BlockchainAddress,
    BTCAddress,
    ChainID,
    ChainType,
    ChecksumEvmAddress,
    ConnectorAssetMappingDeleteEntry,
    ConnectorAssetMappingUpdateEntry,
    CostBasisMethod,
    CounterpartyAssetMappingDeleteEntry,
    CounterpartyAssetMappingUpdateEntry,
    ExchangePurgeType,
    ExternalService,
    ExternalServiceApiCredentials,
    HistoryEventQueryType,
    LiquidityPoolProfitCalculationMethod,
    ModuleName,
    OnlyPurgeableModuleName,
    OptionalBlockchainAddress,
    OptionalChainAddress,
    ProtocolsWithCache,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
    UserNote,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import create_order_by_rules_list, ts_now

from .fields import (
    AmountField,
    ApiKeyField,
    ApiSecretField,
    AssetConflictsField,
    AssetField,
    BitcoinTxIdField,
    BlockchainField,
    ColorField,
    CurrentPriceOracleField,
    DelimitedOrNormalList,
    DerivationPathField,
    DirectoryField,
    EmptyAsNoneStringField,
    EvmAddressField,
    EvmChainLikeNameField,
    EvmChainNameField,
    EvmCounterpartyField,
    EvmIndexerField,
    EVMTransactionHashField,
    FileField,
    FloatingPercentageField,
    HistoricalPriceOracleField,
    IncludeExcludeListField,
    LocationField,
    LocationIconField,
    LocationMappingsField,
    MaybeAssetField,
    NonEmptyList,
    NonEmptyStringField,
    PositiveAmountField,
    PriceField,
    SerializableEnumField,
    SolanaAddressField,
    SolanaSignatureField,
    StrEnumField,
    TaxFreeAfterPeriodField,
    TimestampField,
    TimestampMSField,
    TimestampUntilNowField,
    TimezoneField,
    UnionAssetField,
    XpubField,
)
from .types import IncludeExcludeFilterData, ModuleWithBalances, ModuleWithStats, TaskName

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from decimal import Decimal

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.inquirer import CurrentPriceOracle

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
# Frontend settings keys become json paths, where '.', '[' or a quote would change what is selected
FRONTEND_SETTINGS_KEY_RE: Final = r'^[A-Za-z_][A-Za-z0-9_]*$'


def validate_predicate(
        func: Callable[[Any], bool],
) -> Callable[[Any], None]:
    """Needed to turn a boolean validation function to a marshammlow >4 validator

    Essentially if there is an error raise ValidationError
    """
    def inner_validate(value: Any) -> None:
        if func(value) is False:
            raise ValidationError('Invalid value.')

    return inner_validate


class ValueThresholdSchema(Schema):
    value_threshold = AmountField(load_default=None)


class AsyncQueryArgumentSchema(Schema):
    """A schema for getters that only have one argument enabling async query"""
    async_query = fields.Boolean(load_default=False)


class AsyncIgnoreCacheQueryArgumentSchema(AsyncQueryArgumentSchema):
    ignore_cache = fields.Boolean(load_default=False)


class TimestampRangeSchema(Schema):
    from_timestamp = TimestampField(load_default=Timestamp(0))
    to_timestamp = TimestampField(load_default=ts_now)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['from_timestamp'] > data['to_timestamp']:
            raise ValidationError(
                message='from_timestamp must be less than or equal to to_timestamp',
                field_name='to_timestamp',
            )


class AsyncTaskSchema(Schema):
    task_id = fields.Integer(strict=True, load_default=None)

    def __init__(self, is_required: bool = False) -> None:
        super().__init__()
        self.is_required = is_required

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if self.is_required and data['task_id'] is None:
            raise ValidationError(
                message='task_id is required for this endpoint',
                field_name='task_id',
            )


class OnlyCacheQuerySchema(Schema):
    only_cache = fields.Boolean(load_default=False)


class DBPaginationSchema(Schema):
    limit = fields.Integer(load_default=None)
    offset = fields.Integer(load_default=None)


class DBOrderBySchema(Schema):
    order_by_attributes = DelimitedOrNormalList(EmptyAsNoneStringField(), load_default=None)
    ascending = DelimitedOrNormalList(fields.Boolean(), load_default=None)  # most recent first by default  # noqa: E501

    @validates_schema
    def validate_order_by_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (data['order_by_attributes'] is None) ^ (data['ascending'] is None):
            raise ValidationError(
                message='order_by_attributes and ascending have to be both null or have a value',
                field_name='order_by_attributes',
            )
        if data['order_by_attributes'] is None:
            return
        if len(data['order_by_attributes']) != len(data['ascending']):
            raise ValidationError(
                message="order_by_attributes and ascending don't have the same length",
                field_name='order_by_attributes',
            )
        for attribute in data['order_by_attributes']:
            if not is_valid_order_by_attribute(attribute):
                raise ValidationError(
                    message=f'Unsupported value {attribute} for order_by_attributes',
                    field_name='order_by_attributes',
                )


class RequiredAddressOptionalChainSchema(Schema):
    address = fields.String(required=True)
    blockchain = BlockchainField(
        required=False,
        load_default=None,
        validate=validate.OneOf(
            choices=CHAINS_WITH_TRANSACTIONS,
            error='rotki does not support transactions for {input}',
        ),
    )

    @post_load
    def validate_and_transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> OptionalBlockchainAccount:
        if ((account := OptionalBlockchainAccount(
            address=data['address'],
            chain=data['blockchain'],
        )).chain is not None and (
            (account.chain.is_evm_or_evmlike() and not is_checksum_address(account.address)) or
            (account.chain.is_substrate() and not is_valid_substrate_address(
                chain=account.chain,  # type: ignore[arg-type]  # just checked `is_substrate()`
                value=account.address,
            )) or
            (account.chain == SupportedBlockchain.SOLANA and not is_valid_solana_address(address=account.address)) or  # noqa: E501
            (not is_valid_bitcoin_address(chain=account.chain, value=account.address))
        )):
            raise ValidationError(
                message=f'The address {account.address} is not a valid {account.chain} address.',
                field_name='address',
            )

        return account


class BlockchainTransactionDeletionSchema(Schema):
    chain = BlockchainField(
        allow_only=typing.get_args(CHAINS_WITH_TRANSACTIONS),
        required=False,
        load_default=None,
    )
    tx_ref = NonEmptyStringField(required=False, load_default=None)

    @post_load
    def validate_and_transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        """Validate that tx_ref is only specified with a chain and deserialize it into the
        type the chain uses, which is what the deletion turns into DB bindings.
        """
        if (tx_ref := data['tx_ref']) is not None:
            if (chain := data['chain']) is None:
                raise ValidationError(
                    message='Deleting a specific transaction needs both tx_ref and chain',
                    field_name='tx_ref',
                )
            if chain.is_evm_or_evmlike():
                data['tx_ref'] = EVMTransactionHashField.deserialize_string_value(tx_ref)
            elif chain == SupportedBlockchain.SOLANA:
                data['tx_ref'] = SolanaSignatureField.deserialize_string_value(tx_ref)
            elif chain.is_bitcoin():
                data['tx_ref'] = BitcoinTxIdField.deserialize_string_value(tx_ref)

        return data


class TransactionQuerySchema(
        AsyncQueryArgumentSchema,
        TimestampRangeSchema,
):
    accounts = fields.List(
        fields.Nested(RequiredAddressOptionalChainSchema),
        load_default=None,
        validate=webargs.validate.Length(min=1),
    )

    def __init__(self, database: DBHandler) -> None:
        super().__init__()
        self.database = database

    @validates_schema
    def validate_query_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (accounts := data['accounts']) is None:
            return

        with self.database.conn.read_ctx() as cursor:
            tracked_accounts = self.database.get_blockchain_accounts(cursor)

        tracked_addresses = [
            address
            for blockchain in CHAINS_WITH_TRANSACTIONS
            for address in tracked_accounts.get(blockchain)
        ]
        for account in accounts:
            tracked, msg = (
                (tracked_addresses, 'is not tracked on any chain')
                if account.chain is None else
                (tracked_accounts.get(account.chain), f'on {account.chain} is not tracked')
            )
            if account.address not in tracked:
                raise ValidationError(
                    message=f'The address {account.address} {msg} in rotki',
                    field_name='accounts.address',
                )


class EventsOnlineQuerySchema(AsyncQueryArgumentSchema):
    query_type = SerializableEnumField(enum_class=HistoryEventQueryType, required=True)


class TransactionDecodingSchema(AsyncQueryArgumentSchema):
    chain = BlockchainField(required=True, allow_only=CHAINS_WITH_TX_DECODING)
    tx_refs = fields.List(
        NonEmptyStringField(required=True),
        required=True,
        validate=webargs.validate.Length(min=1),
    )
    delete_custom = fields.Boolean(load_default=False)
    custom_indexers_order = fields.List(
        EvmIndexerField(),
        load_default=None,
        allow_none=True,
        validate=webargs.validate.Length(min=1),
    )

    @validates_schema
    def validate_tx_refs(self, data: dict[str, Any], **kwargs: Any) -> None:
        """Validate and transform all tx_refs based on chain"""
        tx_ref_field = EVMTransactionHashField if data['chain'].is_evm_or_evmlike() else SolanaSignatureField  # noqa: E501
        data['tx_refs'] = [
            tx_ref_field.deserialize_string_value(tx_ref)
            for tx_ref in data['tx_refs']
        ]
        if (custom_indexers_order := data.get('custom_indexers_order')) is not None:
            if not data['chain'].is_evm():
                serialized = ', '.join(indexer.serialize() for indexer in custom_indexers_order)
                raise ValidationError(
                    f'Custom indexers [{serialized}] can only be used for EVM chains',
                    field_name='custom_indexers_order',
                )

            _validate_indexers_list(custom_indexers_order)


class PendingTransactionDecodingSchema(AsyncIgnoreCacheQueryArgumentSchema):
    chain = BlockchainField(required=True, allow_only=CHAINS_WITH_PENDING_TX_DECODING)


class BaseStakingQuerySchema(
        AsyncQueryArgumentSchema,
        TimestampRangeSchema,
        OnlyCacheQuerySchema,
        DBPaginationSchema,
        DBOrderBySchema,
):
    asset = AssetField(expected_type=AssetWithOracles, load_default=None)

    def _get_assets_list(
            self,
            data: dict[str, Any],
    ) -> tuple[AssetWithOracles, ...] | None:
        return (data['asset'],) if data['asset'] is not None else None

    def _make_query(
            self,
            location: LocationIdentifier,
            data: dict[str, Any],
            event_types: list[HistoryEventType],
            value_event_subtypes: list[HistoryEventSubType],
            query_event_subtypes: list[HistoryEventSubType] | None = None,
            exclude_event_subtypes: list[HistoryEventSubType] | None = None,
    ) -> dict[str, Any]:
        if data['order_by_attributes'] is not None:
            attributes = []
            for order_by_attribute in data['order_by_attributes']:
                if order_by_attribute == 'event_type':
                    attributes.append('subtype')
                else:
                    attributes.append(order_by_attribute)
            data['order_by_attributes'] = attributes

        asset_list = self._get_assets_list(data)
        query_filter = HistoryEventFilterQuery.make(
            order_by_rules=create_order_by_rules_list(
                data=data,
                default_order_by_fields=['timestamp'],
                default_ascending=[False],
            ),
            limit=data['limit'],
            offset=data['offset'],
            from_ts=data['from_timestamp'],
            to_ts=data['to_timestamp'],
            location=location,
            event_types=event_types,
            event_subtypes=query_event_subtypes,
            exclude_subtypes=exclude_event_subtypes,
            assets=asset_list,
            entry_types=IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT]),
        )

        value_filter = HistoryEventFilterQuery.make(
            limit=data['limit'],
            offset=data['offset'],
            from_ts=data['from_timestamp'],
            to_ts=data['to_timestamp'],
            location=location,
            event_types=event_types,
            event_subtypes=value_event_subtypes,
            order_by_rules=None,
            assets=asset_list,
            entry_types=IncludeExcludeFilterData(values=[HistoryBaseEntryType.HISTORY_EVENT]),
        )

        return {
            'async_query': data['async_query'],
            'only_cache': data['only_cache'],
            'query_filter': query_filter,
            'value_filter': value_filter,
        }


class StakingQuerySchema(BaseStakingQuerySchema):
    event_subtypes = fields.List(
        SerializableEnumField(enum_class=HistoryEventSubType),
        load_default=None,
    )

    def __init__(
            self,
            treat_eth2_as_eth: bool,
    ) -> None:
        super().__init__()
        self.treat_eth2_as_eth = treat_eth2_as_eth

    def _get_assets_list(
            self,
            data: dict[str, Any],
    ) -> tuple[AssetWithOracles, ...] | None:
        asset_list = super()._get_assets_list(data)
        if self.treat_eth2_as_eth is True and data['asset'] == A_ETH:
            asset_list = (
                A_ETH.resolve_to_asset_with_oracles(),
                A_ETH2.resolve_to_asset_with_oracles(),
            )
        return asset_list

    @post_load
    def make_staking_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        return self._make_query(
            data=data,
            location=LOCATION_KRAKEN,
            event_types=[HistoryEventType.STAKING],
            query_event_subtypes=data['event_subtypes'],
            value_event_subtypes=[HistoryEventSubType.REWARD],
            exclude_event_subtypes=[
                HistoryEventSubType.RECEIVE_WRAPPED,
                HistoryEventSubType.RETURN_WRAPPED,
            ],
        )


class TypesAndCounterpatiesFiltersSchema(Schema):
    event_types = DelimitedOrNormalList(
        SerializableEnumField(enum_class=HistoryEventType),
        load_default=None,
    )
    event_subtypes = DelimitedOrNormalList(
        SerializableEnumField(enum_class=HistoryEventSubType),
        load_default=None,
    )
    counterparties = DelimitedOrNormalList(
        EmptyAsNoneStringField(load_default=None),
        load_default=None,
    )


def _validate_ms_timestamp_bounds(
        data: dict[str, Any],
        inclusive_end_second: bool,
        prefix: str = '',
) -> None:
    """Keep scaled SQLite bindings in signed 64-bit range, including the exclusive end."""
    max_seconds = ((1 << 63) - 1) // 1000
    for field, limit in (
        (f'{prefix}from_timestamp', max_seconds),
        (f'{prefix}to_timestamp', max_seconds - int(inclusive_end_second)),
    ):
        if (value := data.get(field)) is not None and value > limit:
            raise ValidationError(
                message=f'{field} must be less than or equal to {limit}',
                field_name=field,
            )


class HistoryEventFilterSchema(
    TypesAndCounterpatiesFiltersSchema,
    TimestampRangeSchema,
):
    """Base schema for filtering history events. Contains common filter fields and methods."""
    # Withdrawals to an untracked address are not the user's, so they are kept out of every
    # user facing query. Deletion turns this off so such events remain deletable.
    EXCLUDE_UNTRACKED_WITHDRAWALS: ClassVar[bool] = True
    # PnL schemas enable whole-second upper bounds unconditionally; History Events read/export/
    # position/deletion schemas preserve `<= to_ts * 1000` by default and accept an explicit
    # `inclusive_end_second` opt-in for PnL drill-downs.
    INCLUSIVE_END_SECOND: ClassVar[bool] = False
    exclude_ignored_assets = fields.Boolean(load_default=True)
    group_identifiers = DelimitedOrNormalList(EmptyAsNoneStringField(), load_default=None)
    location = LocationField(load_default=None)
    location_scope = StrEnumField(enum_class=LocationScope, load_default=LocationScope.EXACT)
    location_labels = DelimitedOrNormalList(EmptyAsNoneStringField(), load_default=None)
    asset = AssetField(expected_type=Asset, load_default=None)
    entry_types = IncludeExcludeListField(
        SerializableEnumField(enum_class=HistoryBaseEntryType),
        load_default=None,
    )
    state_markers = DelimitedOrNormalList(
        SerializableEnumField(enum_class=HistoryMappingState),
        load_default=None,
    )
    identifiers = DelimitedOrNormalList(fields.Integer(
        validate=webargs.validate.Range(
                min=0,
                error='Identifier must be an integer >= 0',
            ),
        ),
        load_default=None,
    )
    notes_substring = fields.String(load_default=None)
    min_amount = AmountField(load_default=None)
    max_amount = AmountField(load_default=None)

    # Evm, Solana, or BTC/BCH
    tx_refs = DelimitedOrNormalList(NonEmptyStringField(), load_default=None)

    # EVM or Solana
    addresses = DelimitedOrNormalList(NonEmptyStringField(), load_default=None)

    # EthStakingEvent only
    validator_indices = DelimitedOrNormalList(fields.Integer(), load_default=None)

    def _uses_inclusive_end_second(self, data: dict[str, Any]) -> bool:
        return self.INCLUSIVE_END_SECOND or bool(data.get('inclusive_end_second'))

    @validates_schema
    def validate_timestamp_bounds(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        _validate_ms_timestamp_bounds(data, self._uses_inclusive_end_second(data))

    @validates_schema
    def validate_amount_range(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (
                data['min_amount'] is not None and
                data['max_amount'] is not None and
                data['min_amount'] > data['max_amount']
        ):
            raise ValidationError(
                message='min_amount must be smaller than or equal to max_amount',
                field_name='min_amount',
            )

    @post_load
    def make_history_event_filter(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        should_query_eth_staking_event = data['validator_indices'] is not None
        location_labels = data['location_labels']
        addresses = data['addresses']
        counterparties = data['counterparties']
        entry_types = data['entry_types']
        if counterparties is not None and CPT_ETH2 in counterparties:
            if len(counterparties) != 1:
                raise ValidationError(
                    message='Filtering by counterparty ETH2 does not work in combination with other counterparties',  # noqa: E501
                    field_name='counterparties',
                )
            if entry_types is not None:
                raise ValidationError(
                    message='Filtering by counterparty ETH2 does not work in combination with entry type',  # noqa: E501
                    field_name='counterparties',
                )
            for x in ('tx_refs', 'addresses'):
                if data[x] is not None:
                    raise ValidationError(
                        message=f'Filtering by counterparty ETH2 does not work in combination with filtering by {x}',  # noqa: E501
                        field_name='counterparties',
                    )

            counterparties = None
            entry_type_values = [
                HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
                HistoryBaseEntryType.ETH_BLOCK_EVENT,
                HistoryBaseEntryType.ETH_DEPOSIT_EVENT,
            ]
            entry_types = IncludeExcludeFilterData(
                values=entry_type_values,
                operator='IN',
            )
            should_query_eth_staking_event = True

        common_arguments = self.make_extra_filtering_arguments(data) | {
            'entry_types': entry_types,
            'from_ts': data['from_timestamp'],
            'to_ts': data['to_timestamp'],
            'exclude_ignored_assets': data['exclude_ignored_assets'],
            'exclude_untracked_withdrawals': self.EXCLUDE_UNTRACKED_WITHDRAWALS,
            'group_identifiers': data['group_identifiers'],
            'location_labels': location_labels,
            'assets': [data['asset']] if data['asset'] is not None else None,
            'event_types': data['event_types'],
            'event_subtypes': data['event_subtypes'],
            'location': data['location'],
            'location_scope': data['location_scope'],
            'state_markers': data['state_markers'],
            'identifiers': data['identifiers'],
            'notes_substring': data['notes_substring'],
            'min_amount': data['min_amount'],
            'max_amount': data['max_amount'],
        }

        tx_ref_types = set()
        tx_refs: list | None = None
        if (raw_tx_refs := data['tx_refs']) is not None:
            tx_refs = []
            for tx_ref in raw_tx_refs:
                for i_type, deserializer in (
                    (ChainType.BITCOIN, deserialize_btc_tx_id),
                    (ChainType.EVM, EVMTransactionHashField.deserialize_string_value),
                    (ChainType.SOLANA, SolanaSignatureField.deserialize_string_value),
                ):
                    try:
                        tx_refs.append(deserializer(tx_ref))
                        tx_ref_types.add(i_type)
                        break
                    except (ValidationError, DeserializationError):
                        continue
                else:
                    raise ValidationError(
                        message=f'Invalid transaction reference {tx_ref}',
                        field_name='tx_refs',
                    )

        multi_chain_query = all_addrs_are_evm = all_addrs_are_solana = False
        if addresses is not None:
            evm_addresses = {x for x in addresses if is_checksum_address(x)}
            solana_addresses = {x for x in addresses if is_valid_solana_address(x)}
            btc_addresses = {
                x for x in addresses
                if is_valid_btc_address(x) or is_valid_bitcoin_cash_address(x)
            }
            if len(solana_addresses) + len(evm_addresses) + len(btc_addresses) != (address_count := len(addresses)):  # noqa: E501
                raise ValidationError(
                    message='some addresses are not valid EVM, Solana, BTC, or BCH addresses',
                    field_name='addresses',
                )

            all_addrs_are_evm = len(evm_addresses) == address_count
            all_addrs_are_solana = len(solana_addresses) == address_count
            all_addrs_are_btc = len(btc_addresses) == address_count
            multi_chain_query = (
                not (all_addrs_are_evm or all_addrs_are_solana or all_addrs_are_btc) or  # addresses from multiple chain types  # noqa: E501
                len(tx_ref_types) > 1 or  # multiple types of tx refs
                (len(tx_ref_types) == 1 and (
                    (ref_type := next(iter(tx_ref_types))) == ChainType.BITCOIN or
                    (ref_type == ChainType.EVM and not all_addrs_are_evm) or
                    (ref_type == ChainType.SOLANA and not all_addrs_are_solana)
                ))  # single tx ref type but doesn't match addresses type
            )

        filter_query: HistoryEventFilterQuery | HistoryEventWithTxRefFilterQuery | HistoryEventWithCounterpartyFilterQuery | SolanaEventFilterQuery | (EvmEventFilterQuery | EthStakingEventFilterQuery)  # noqa: E501
        if (not should_query_eth_staking_event and not multi_chain_query and (
            tx_ref_types == {ChainType.EVM} or
            (addresses is not None and all_addrs_are_evm)
        )):
            filter_query = EvmEventFilterQuery.make(
                **common_arguments,
                tx_hashes=tx_refs,
                addresses=addresses,
                counterparties=counterparties,
            )
        elif (not multi_chain_query and (
            tx_ref_types == {ChainType.SOLANA} or
            (addresses is not None and all_addrs_are_solana)
        )):
            filter_query = SolanaEventFilterQuery.make(
                **common_arguments,
                signatures=tx_refs,
                counterparties=counterparties,
                addresses=addresses,
            )
        elif (
            (counterparties is not None and len(counterparties) != 0) or
            (addresses is not None and len(addresses) != 0)
        ):
            filter_query = HistoryEventWithCounterpartyFilterQuery.make(
                tx_refs=tx_refs,
                counterparties=counterparties,
                addresses=addresses,
                **common_arguments,
            )
        elif tx_refs is not None and len(tx_refs) > 0:
            filter_query = HistoryEventWithTxRefFilterQuery.make(
                tx_refs=tx_refs,
                **common_arguments,
            )
        elif should_query_eth_staking_event:
            filter_query = EthStakingEventFilterQuery.make(
                **common_arguments,
                validator_indices=data['validator_indices'],
            )
        elif location_labels is not None:
            filter_query = HistoryEventFilterQuery.make(**(common_arguments | {'location_labels': None}))  # noqa: E501
            filter_query.filters.append(make_location_label_with_chain_address_filter(location_labels))
        else:
            filter_query = HistoryEventFilterQuery.make(**common_arguments)

        if self._uses_inclusive_end_second(data):
            filter_query.timestamp_filter.inclusive_end_second = True

        return self.generate_fields_post_validation(data) | {
            'filter_query': filter_query,
        }

    def make_extra_filtering_arguments(self, data: dict[str, Any]) -> dict[str, Any]:  # pylint: disable=unused-argument
        """Generates the extra fields to be included in the filter_query dictionary"""
        return {}

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:  # pylint: disable=unused-argument
        """Generates extra fields that will be returned after validation"""
        return {}


class EventGroupPositionSchema(HistoryEventFilterSchema):
    """Schema for finding the position of a group in the filtered event list."""
    group_identifier = fields.String(required=True)
    inclusive_end_second = fields.Boolean(load_default=False)

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        return {'group_identifier': data['group_identifier']}


_ANNUAL_CLOSE_ID: Final = validate.Range(min=1, max=2**63 - 1)
_ANNUAL_CLOSE_DECIMAL: Final = validate.Regexp(
    r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)\Z',
    error='Expected a non-negative decimal string.',
)
_ANNUAL_CLOSE_KEY: Final = validate_predicate(lambda value: value != '' and value == value.strip())
_ANNUAL_CLOSE_NONBLANK: Final = validate_predicate(lambda value: bool(value.strip()))
_ANNUAL_CLOSE_BOOL: Final = validate_predicate(lambda value: isinstance(value, bool))
_ANNUAL_CLOSE_PREVIEW_TEXT: Final = validate.Regexp(
    r'[^\ud800-\udfff]*\Z', error='Expected valid Unicode text.',
)
_ANNUAL_CLOSE_HASH: Final = re.compile(r'0x[0-9a-f]{64}')
_ANNUAL_CLOSE_KUSAMA_INDEX: Final = re.compile(
    r'(?:0|[1-9][0-9]{0,19})-(?:0|[1-9][0-9]{0,19})\Z',
)


def _validate_annual_quantity(value: str) -> None:
    _ANNUAL_CLOSE_DECIMAL(value)
    if FVal(value) <= ZERO:
        raise ValidationError('Expected a positive quantity.')


def _validate_settlement_date(value: str) -> None:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return
    except ValueError:
        pass  # Both malformed dates and alternate ISO formats need the same field error.
    raise ValidationError('Expected a valid calendar date in YYYY-MM-DD format.')


class AnnualCloseQuerySchema(Schema):
    identifier = fields.Integer(validate=_ANNUAL_CLOSE_ID)


class AnnualCloseIdentifierSchema(Schema):
    identifier = fields.Integer(required=True, strict=True, validate=_ANNUAL_CLOSE_ID)


class AnnualCloseMappingSchema(Schema):
    asset = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    pool = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)

    @validates_schema
    def validate_pool(self, data: dict[str, Any], **_kwargs: Any) -> None:
        pool = Asset(data['pool'])
        if not pool.exists(query_packaged_db=False) or pool.identifier != data['pool']:
            raise ValidationError('Expected a canonical asset identifier.', field_name='pool')


class AnnualClosePriceSchema(Schema):
    asset = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    timestamp = fields.Integer(required=True, strict=True)
    price = fields.String(required=True, validate=_ANNUAL_CLOSE_DECIMAL)
    reason = fields.String(required=True, validate=_ANNUAL_CLOSE_NONBLANK)


class AnnualCloseOverrideSchema(Schema):
    ref = fields.String(required=True, validate=_ANNUAL_CLOSE_NONBLANK)
    treatment = fields.String(required=True, validate=validate.OneOf(OVERRIDE_TREATMENTS))
    reason = fields.String(required=True, validate=_ANNUAL_CLOSE_NONBLANK)


class AnnualCloseRuleSchema(Schema):
    category = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    contains = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    treatment = fields.String(required=True, validate=validate.OneOf(TREATMENTS))
    reason = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)


class AnnualCloseSettlementSchema(Schema):
    ref = fields.String(required=True, validate=_ANNUAL_CLOSE_NONBLANK)
    invoice = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    date = fields.String(required=True, validate=_validate_settlement_date)
    currency = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    amount = fields.String(required=True, validate=_ANNUAL_CLOSE_DECIMAL)
    booked_eur = fields.String(required=True, validate=_ANNUAL_CLOSE_DECIMAL)
    allocated_eur = fields.String(validate=_ANNUAL_CLOSE_DECIMAL)
    fee_booked = fields.Raw(required=True, validate=_ANNUAL_CLOSE_BOOL)
    review_reason = fields.String(validate=_ANNUAL_CLOSE_KEY)


class _AnnualCloseInputSchema(Schema):
    @pre_load
    def check_known_fields(self, data: Any, **_kwargs: Any) -> Any:
        # Marshmallow otherwise returns unknown keys verbatim, including private CSV text.
        if isinstance(data, dict) and not data.keys() <= self.fields.keys():
            raise ValidationError('Unknown annual close field.')
        return data


class _AnnualCloseYearSchema(_AnnualCloseInputSchema):
    year = fields.Integer(required=True, strict=True, validate=validate.Range(min=1970, max=2099))
    principal_protocols = fields.List(fields.String(
        validate=(_ANNUAL_CLOSE_KEY, _ANNUAL_CLOSE_PREVIEW_TEXT),
    ))

    @validates_schema
    def validate_protocols(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if len(protocols := data.get('principal_protocols', [])) != len(set(protocols)):
            raise ValidationError('Duplicate protocol.', field_name='principal_protocols')


class AnnualCloseKusamaFileSchema(_AnnualCloseInputSchema):
    kind = fields.String(required=True, validate=validate.OneOf((
        'relay', 'asset_hub', 'extrinsics', 'transfers',
    )))
    csv = fields.String(
        required=True, validate=(_ANNUAL_CLOSE_NONBLANK, _ANNUAL_CLOSE_PREVIEW_TEXT),
    )


class AnnualClosePreviewSchema(_AnnualCloseYearSchema):
    payments_csv = fields.String(validate=(_ANNUAL_CLOSE_NONBLANK, _ANNUAL_CLOSE_PREVIEW_TEXT))
    payment_column = fields.String(validate=(_ANNUAL_CLOSE_KEY, _ANNUAL_CLOSE_PREVIEW_TEXT))
    kusama_files = fields.List(
        fields.Nested(AnnualCloseKusamaFileSchema), validate=validate.Length(min=1),
    )
    kusama_address = fields.String(validate=(_ANNUAL_CLOSE_KEY, _ANNUAL_CLOSE_PREVIEW_TEXT))

    @post_load
    def select_source(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        if ('payments_csv' in data) == ('kusama_files' in data):
            raise ValidationError('Provide exactly one of payments_csv and kusama_files.')
        if 'payments_csv' in data:
            if 'kusama_address' in data:
                raise ValidationError('kusama_address requires kusama_files.')
            data.setdefault('payment_column', 'External ID')
        elif 'payment_column' in data:
            raise ValidationError('payment_column requires payments_csv.')
        return data


class AnnualClosePaymentSchema(_AnnualCloseInputSchema):
    source_digest = fields.String(validate=validate.Regexp(r'^[0-9a-f]{64}$'))
    location = fields.String(required=True, validate=validate.OneOf(BLOCKCHAIN_LOCATIONS))
    tx_hash = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    ref = fields.String(required=True, validate=_ANNUAL_CLOSE_NONBLANK)
    asset = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    amount = fields.String(required=True, validate=_validate_annual_quantity)
    address = fields.String(required=True)
    timestamp = fields.Integer(required=True, strict=True)

    @validates_schema
    def validate_transaction(self, data: dict[str, Any], **_kwargs: Any) -> None:
        tx_hash = data['tx_hash']
        if data['location'] == LOCATION_SOLANA:
            if tx_hash.isascii() and 64 <= len(tx_hash) <= 88:
                try:
                    SolanaSignatureField.deserialize_string_value(tx_hash)
                except DeserializationError:
                    pass  # The deserialization error can include the submitted signature.
                else:
                    return
        elif data['location'] in BITCOIN_LOCATIONS:
            if re.fullmatch(r'[0-9a-f]{64}', tx_hash):
                return
        elif _ANNUAL_CLOSE_HASH.fullmatch(tx_hash):
            return
        raise ValidationError(
            'Invalid transaction reference for this location.', field_name='tx_hash',
        )


class AnnualCloseKusamaSchema(_AnnualCloseInputSchema):
    network = fields.String(required=True, validate=validate.OneOf(('relay', 'asset_hub')))
    kind = fields.String(required=True, validate=validate.OneOf((
        'reward', 'fee', 'grant', 'receipt', 'send',
    )))
    address = fields.String(required=True, validate=validate_predicate(
        lambda value: len(value) <= 48 and is_valid_substrate_address(
            chain=SupportedBlockchain.KUSAMA, value=value,
        ),
    ))
    reference = fields.String(required=True, validate=_ANNUAL_CLOSE_KEY)
    extrinsic_index = fields.String(validate=validate.Regexp(
        _ANNUAL_CLOSE_KUSAMA_INDEX,
        error='Expected a canonical block-extrinsic index such as 120-3.',
    ))
    timestamp = fields.Integer(required=True, strict=True)
    amount = fields.String(required=True, validate=_validate_annual_quantity)

    @validates_schema
    def validate_reference(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['kind'] == 'reward':
            if 'extrinsic_index' in data:
                raise ValidationError(
                    'Omit extrinsic_index for rewards.', field_name='extrinsic_index',
                )
            index, _, event = data['reference'].partition('?event=')
            if (
                    not _ANNUAL_CLOSE_KUSAMA_INDEX.fullmatch(index) or
                    not _ANNUAL_CLOSE_KUSAMA_INDEX.fullmatch(event) or
                    index.partition('-')[0] != event.partition('-')[0]
            ):
                raise ValidationError('Invalid Kusama reward reference.', field_name='reference')
        elif data['network'] != 'relay':
            raise ValidationError('Asset Hub records must be rewards.', field_name='network')
        elif not _ANNUAL_CLOSE_HASH.fullmatch(data['reference']):
            raise ValidationError('Invalid Kusama extrinsic hash.', field_name='reference')
        elif 'extrinsic_index' not in data:
            raise ValidationError(
                'Missing Kusama extrinsic index.', field_name='extrinsic_index',
            )


class AnnualCloseCalculateSchema(_AnnualCloseYearSchema):
    """Keep the original decimal strings and omitted fields in the saved inputs."""
    parent_id = fields.Integer(strict=True, validate=_ANNUAL_CLOSE_ID)
    compare_to = fields.Integer(strict=True, validate=_ANNUAL_CLOSE_ID)
    positions_csv = fields.String()
    costs_csv = fields.String()
    opening_change_reason = fields.String(validate=(
        _ANNUAL_CLOSE_NONBLANK, validate.Length(max=2000),
    ))
    allow_opening_rounding = fields.Raw(validate=_ANNUAL_CLOSE_BOOL)
    adjustments_csv = fields.String()
    policy = fields.String(validate=validate.OneOf(('cost', 'lower_of_cost', 'annual_reset')))
    pool_custody = fields.Raw(validate=_ANNUAL_CLOSE_BOOL)
    same_pool_swap = fields.String(validate=validate.OneOf(('carry', 'market')))
    threshold = fields.String(validate=_ANNUAL_CLOSE_DECIMAL)
    mappings = fields.List(fields.Nested(AnnualCloseMappingSchema))
    prices = fields.List(fields.Nested(AnnualClosePriceSchema))
    prices_csv = fields.String()
    payments = fields.List(fields.Nested(AnnualClosePaymentSchema))
    kusama = fields.List(fields.Nested(AnnualCloseKusamaSchema))
    overrides = fields.List(fields.Nested(AnnualCloseOverrideSchema))
    overrides_csv = fields.String()
    rules = fields.List(fields.Nested(AnnualCloseRuleSchema))
    settlements = fields.List(fields.Nested(AnnualCloseSettlementSchema))
    notes = fields.String()
    async_query = fields.Raw(load_default=False, validate=_ANNUAL_CLOSE_BOOL)

    @validates_schema
    def validate_schema(self, data: dict[str, Any], **_kwargs: Any) -> None:
        has_positions = bool(data.get('positions_csv', '').strip())
        if (
                ('positions_csv' in data) != ('costs_csv' in data) or
                has_positions != bool(data.get('costs_csv', '').strip())
        ):
            raise ValidationError('Provide positions_csv and costs_csv together.')
        if 'opening_change_reason' in data:
            if 'parent_id' not in data or not has_positions:
                raise ValidationError(
                    'An opening correction requires parent_id and both non-empty opening CSVs.',
                    field_name='opening_change_reason',
                )
        elif 'parent_id' in data and 'positions_csv' in data:
            raise ValidationError(
                'Provide a reason to combine parent_id with opening CSVs.',
                field_name='opening_change_reason',
            )
        if 'allow_opening_rounding' in data and not has_positions:
            raise ValidationError(
                'Rounding is only available for CSV openings.',
                field_name='allow_opening_rounding',
            )
        if 'threshold' in data and FVal(data['threshold']) > ONE:
            raise ValidationError('Expected a fraction between 0 and 1.', field_name='threshold')
        for field, key in (
                ('mappings', operator.itemgetter('asset')),
                ('prices', operator.itemgetter('asset', 'timestamp')),
                ('overrides', operator.itemgetter('ref')),
                ('settlements', operator.itemgetter('ref')),
                ('payments', operator.itemgetter('ref')),
                ('payments', operator.itemgetter('location', 'tx_hash')),
        ):
            if len(entries := data.get(field, [])) != len({key(entry) for entry in entries}):
                raise ValidationError('Duplicate entry.', field_name=field)

        if data.get('payments'):
            selected = {entry['ref'] for entry in data['payments']}
            if any(
                    entry['ref'] in selected
                    for field in ('overrides', 'settlements') for entry in data.get(field, [])
            ):
                raise ValidationError(
                    'A payment cannot also have an override or settlement.', field_name='payments',
                )

        if data.get('prices') or data.get('payments') or data.get('kusama'):
            start = datetime(data['year'], 1, 1, tzinfo=UTC).timestamp()
            end = datetime(data['year'] + 1, 1, 1, tzinfo=UTC).timestamp()
            for field in ('payments', 'kusama'):
                if any(not start <= row['timestamp'] < end for row in data.get(field, [])):
                    raise ValidationError(
                        'Use a timestamp in Unix seconds within the selected UTC year.',
                        field_name=field,
                    )
            if any(not start <= entry['timestamp'] <= end for entry in data.get('prices', [])):
                raise ValidationError(
                    'Use Unix seconds within the year or at the next January 1 midnight UTC.',
                    field_name='prices',
                )

    @validates_schema
    def validate_kusama(self, data: dict[str, Any], **_kwargs: Any) -> None:
        seen: set[tuple[str, str, str]] = set()
        extrinsics: dict[str, tuple[str, int, str]] = {}
        hashes: dict[str, str] = {}
        for row in data.get('kusama', []):
            if row['kind'] == 'reward':
                reference = row['reference'].partition('?event=')[2]
            else:
                reference = row['reference']
                identity = (row['address'], row['timestamp'], row['extrinsic_index'])
                if (
                        extrinsics.setdefault(reference, identity) != identity or
                        hashes.setdefault(row['extrinsic_index'], reference) != reference
                ):
                    raise ValidationError('Conflicting Kusama extrinsic.', field_name='kusama')
            if (key := (row['network'], row['kind'], reference)) in seen:
                raise ValidationError('Duplicate entry.', field_name='kusama')
            seen.add(key)


class PnlFilterSchema(HistoryEventFilterSchema):
    """The transaction query paths do not apply validator indices."""
    INCLUSIVE_END_SECOND: ClassVar[bool] = True

    validator_indices = DelimitedOrNormalList(
        fields.Integer(validate=validate.Range(min=0, max=2**63 - 1)),
        load_default=None,
    )

    @validates_schema
    def validate_validator_filters(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['validator_indices'] and (
            data['addresses'] or data['tx_refs'] or
            (data['counterparties'] and data['counterparties'] != [CPT_ETH2])
        ):
            raise ValidationError(
                message=(
                    'Validator indices cannot be combined with addresses, transaction hashes '
                    'or protocols other than ETH2.'
                ),
                field_name='validator_indices',
            )


class RealizedPnlSchema(PnlFilterSchema):
    """Schema for querying what the history events matching a filter realized."""
    group_by = StrEnumField(enum_class=RealizedPnlGroupBy, load_default=None)

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        return {'group_by': data['group_by']}


class PnlReportSummarySchema(PnlFilterSchema):
    """Schema for querying the history-based PnL report summary."""


class PnlReportExportSchema(PnlFilterSchema):
    """Schema for exporting normalized CSV/ZIP files for the history-based PnL report."""
    from_timestamp = TimestampField(load_default=None)
    to_timestamp = TimestampField(load_default=None)
    files = fields.List(
        StrEnumField(enum_class=PnlExportFile),
        load_default=lambda: list(DEFAULT_PNL_EXPORT_FILES),
        validate=validate.Length(min=1),
    )
    directory_path = DirectoryField(load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (
            data['from_timestamp'] is not None and
            data['to_timestamp'] is not None and
            data['from_timestamp'] > data['to_timestamp']
        ):
            raise ValidationError(
                message='from_timestamp must be less than or equal to to_timestamp',
                field_name='to_timestamp',
            )

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        return {
            'files': set(data['files']),
            'directory_path': data['directory_path'],
        }


class EventsCostBasisSchema(Schema):
    """Schema for querying the cost basis materialized for a page of history events."""
    event_identifiers = fields.List(
        fields.Integer(strict=True, validate=validate.Range(min=1)),
        required=True,
        validate=validate.Length(min=1, max=500),
    )


class HistoryEventSchema(
    HistoryEventFilterSchema,
    DBPaginationSchema,
    DBOrderBySchema,
):
    """Schema for querying history events"""
    aggregate_by_group_ids = fields.Boolean(load_default=False)
    inclusive_end_second = fields.Boolean(load_default=False)

    @validates_schema
    def validate_history_event_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        valid_ordering_attr = {None, 'timestamp'}
        if (
            data['order_by_attributes'] is not None and
            not set(data['order_by_attributes']).issubset(valid_ordering_attr)
        ):
            error_msg = (
                f'order_by_attributes for history event data can not be '
                f'{",".join(set(data["order_by_attributes"]) - valid_ordering_attr)}'
            )
            raise ValidationError(
                message=error_msg,
                field_name='order_by_attributes',
            )

    def make_extra_filtering_arguments(self, data: dict[str, Any]) -> dict[str, Any]:
        order_by_rules = create_order_by_rules_list(
            data=data,
            default_order_by_fields=['timestamp', 'group_identifier', 'sequence_index'],
            default_ascending=[False, True, True],
        )
        if (
            order_by_rules is not None and
            not any(field == 'group_identifier' for field, _ in order_by_rules)
        ):
            # Keep events within a group_identifier contiguous and ordered by sequence_index
            order_by_rules = [
                *order_by_rules,
                ('group_identifier', True),
                ('sequence_index', True),
            ]

        return {
            'limit': data['limit'],
            'offset': data['offset'],
            'order_by_rules': order_by_rules,
        }

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        """Generates extra fields that will be returned after validation"""
        return {'aggregate_by_group_ids': data['aggregate_by_group_ids']}


class AssetAmountSchema(Schema):
    asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
    amount = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))


class CreateHistoryEventSchema(Schema):
    """Schema used when adding a new event in the EVM transactions view"""
    include_identifier: bool = False
    entry_type = SerializableEnumField(enum_class=HistoryBaseEntryType, required=True)
    history_event_context: ContextVar = ContextVar('history_event_context')

    def __init__(self, dbhandler: DBHandler) -> None:
        super().__init__()
        self.database = dbhandler

    class BaseSchema(Schema):
        timestamp = TimestampMSField(required=True)
        amount = AmountField(required=True)
        identifier = fields.Integer(required=True)

    class BaseEventSchema(BaseSchema):
        event_type = SerializableEnumField(enum_class=HistoryEventType, required=True)
        event_subtype = SerializableEnumField(
            enum_class=HistoryEventSubType,
            required=True,
        )
        asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
        user_notes = EmptyAsNoneStringField(load_default=None)
        sequence_index = fields.Integer(required=True)
        location_label = EmptyAsNoneStringField(load_default=None)

    class BaseEvmEventSchema(Schema):
        """Base schema for EVM events. Used for EvmEvents and EvmSwapEvents."""
        tx_ref = EVMTransactionHashField(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        counterparty = EmptyAsNoneStringField(load_default=None)
        address = EvmAddressField(load_default=None)
        extra_data = fields.Dict(load_default=None)
        location = LocationField(required=True, limit_to=EVM_EVMLIKE_LOCATIONS)

    class BaseSolanaEventSchema(Schema):
        """Base schema for Solana events. Used for SolanaEvents and SolanaSwapEvents."""
        tx_ref = SolanaSignatureField(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        counterparty = EmptyAsNoneStringField(load_default=None)
        address = SolanaAddressField(load_default=None)
        extra_data = fields.Dict(load_default=None)

    class BaseOnchainSwapEventSchema(Schema):
        """Base schema for onchain swap events. Contains common swap logic."""

        class OnchainSwapSubEventSchema(Schema):
            identifier = fields.Integer(required=False, load_default=None)
            amount = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))  # noqa: E501
            asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
            user_notes = EmptyAsNoneStringField(required=False, load_default=None)
            location_label = EmptyAsNoneStringField(required=False, load_default=None)

        identifiers = fields.List(fields.Integer(), required=True)
        sequence_index = fields.Integer(required=True)
        timestamp = TimestampMSField(required=True)
        spend = fields.List(fields.Nested(OnchainSwapSubEventSchema), required=True, validate=validate.Length(min=1))  # noqa: E501
        receive = fields.List(fields.Nested(OnchainSwapSubEventSchema), required=True, validate=validate.Length(min=1))  # noqa: E501
        fee = fields.List(fields.Nested(OnchainSwapSubEventSchema), required=False, load_default=[])  # noqa: E501

        def create_swap_event(self, data: dict[str, Any], **kwargs: Any) -> SolanaSwapEvent | EvmSwapEvent:  # noqa: E501
            """Abstract method to be implemented by subclasses"""
            raise NotImplementedError('Subclasses must implement create_swap_event')

        @post_load
        def make_history_base_entry(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            sequence_index = data['sequence_index']
            timestamp = data['timestamp']
            group_identifier = data['group_identifier']
            counterparty = data['counterparty']
            extra_data = data['extra_data']
            # Use .get() here since identifiers may have been excluded from the schema in the
            # post load of CreateHistoryEventSchema.
            identifiers = data.get('identifiers')

            events, is_multi = [], False
            for subtype in (
                HistoryEventSubType.SPEND,
                HistoryEventSubType.RECEIVE,
                HistoryEventSubType.FEE,
            ):
                if len(subtype_data_list := data[subtype.serialize()]) > 1:
                    is_multi = True

                for idx, subtype_data in enumerate(subtype_data_list):
                    event = self.create_swap_event(
                        data=data,
                        identifier=subtype_data['identifier'],
                        sequence_index=sequence_index,
                        timestamp=timestamp,
                        event_type=HistoryEventType.TRADE,
                        event_subtype=subtype,
                        asset=subtype_data['asset'],
                        amount=subtype_data['amount'],
                        location_label=subtype_data['location_label'],
                        notes=subtype_data['user_notes'],
                        group_identifier=group_identifier,
                        extra_data=extra_data if subtype == HistoryEventSubType.SPEND and idx == 0 else None,  # Only set extra_data on first spend event  # noqa: E501
                        counterparty=counterparty,
                    )
                    events.append(event)
                    sequence_index += 1

            if is_multi:
                for event in events:
                    event.event_type = HistoryEventType.MULTI_TRADE

            return (
                {'events': events}
                if identifiers is None else
                {'events': events, 'identifiers': identifiers}
            )

    class CreateBaseHistoryEventSchema(BaseEventSchema):
        group_identifier = NonEmptyStringField(required=True)
        location = LocationField(required=True)

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            if (
                ((location := data['location']) == LOCATION_BITCOIN and data['asset'] != A_BTC) or
                (location == LOCATION_BITCOIN_CASH and data['asset'] != A_BCH)
            ):
                expected_asset = 'BTC' if location == LOCATION_BITCOIN else 'BCH'
                raise ValidationError(
                    message=f'{location} events must use {expected_asset} as the asset',
                    field_name='asset',
                )

            data['notes'] = data.pop('user_notes')
            return {'events': [HistoryEvent(**data)]}

    class CreateBankTransactionEventSchema(CreateBaseHistoryEventSchema):
        """A bank transaction edits like a plain history event and keeps its entry type"""
        extra_data = fields.Dict(load_default=None)

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            data['notes'] = data.pop('user_notes')
            return {'events': [BankTransactionEvent(**data)]}

    class CreateEvmEventSchema(BaseEventSchema, BaseEvmEventSchema):
        """Schema used when adding a new event in the EVM transactions view"""

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            data['notes'] = data.pop('user_notes')
            return {'events': [EvmEvent(**data)]}

    class CreateSolanaEventSchema(BaseEventSchema, BaseSolanaEventSchema):

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            data['notes'] = data.pop('user_notes')
            return {'events': [SolanaEvent(**data)]}

    class CreateBitcoinEventSchema(BaseEventSchema):
        """Schema for bitcoin and bitcoin cash events.

        The counterparty addresses are not taken from the user. They are re-derived from the
        notes when the event is saved, which is what keeps them in sync with an edit.
        """
        tx_ref = BitcoinTxIdField(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        counterparty = EmptyAsNoneStringField(load_default=None)
        extra_data = fields.Dict(load_default=None)
        location = LocationField(required=True, limit_to=BITCOIN_LOCATIONS)

        @validates_schema
        def validate_asset(self, data: dict[str, Any], **_kwargs: Any) -> None:
            """A bitcoin transaction only ever moves the chain's own asset, so that is the
            only one accepted here. Same rule as the plain history events of these locations
            (see CreateBaseHistoryEventSchema).
            """
            if data['asset'] != (
                    expected_asset := A_BTC if data['location'] == LOCATION_BITCOIN else A_BCH
            ):
                raise ValidationError(
                    message=f'{data["location"]!s} events must use {expected_asset.identifier} as the asset',  # noqa: E501
                    field_name='asset',
                )

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            data['notes'] = data.pop('user_notes')
            return {'events': [BitcoinEvent(**data)]}

    class CreateEthBlockEventEventSchema(BaseSchema):
        is_mev_reward = fields.Boolean(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        fee_recipient = EvmAddressField(required=True)
        block_number = fields.Integer(
            required=True,
            validate=webargs.validate.Range(
                min=0,
                error='Block number must be an integer >= 0',
            ),
        )
        validator_index = fields.Integer(
            required=True,
            validate=webargs.validate.Range(
                min=0,
                error='Validator index must be an integer >= 0',
            ),
        )

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            database = CreateHistoryEventSchema.history_event_context.get()['schema'].database
            with database.conn.read_ctx() as cursor:
                tracked_accounts = database.get_blockchain_accounts(cursor)
            data['fee_recipient_tracked'] = data['fee_recipient'] in tracked_accounts.get(SupportedBlockchain.ETHEREUM)  # noqa: E501
            return {'events': [EthBlockEvent(**data)]}

    class CreateEthDepositEventEventSchema(BaseSchema):
        tx_ref = EVMTransactionHashField(required=True)
        depositor = EvmAddressField(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        sequence_index = fields.Integer(required=True)
        validator_index = fields.Integer(
            required=True,
            validate=webargs.validate.Range(
                min=0,
                error='Validator index must be an integer >= 0',
            ),
        )
        extra_data = fields.Dict(load_default=None)

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            return {'events': [EthDepositEvent(**data)]}

    class CreateEthWithdrawalEventEventSchema(BaseSchema):
        is_exit = fields.Boolean(required=True)
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        withdrawal_address = EvmAddressField(required=True)
        validator_index = fields.Integer(
            required=True,
            validate=webargs.validate.Range(
                min=0,
                error='Validator index must be an integer >= 0',
            ),
        )

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            return {'events': [EthWithdrawalEvent(**data)]}

    class CreateAssetMovementEventSchema(BaseSchema):
        event_subtype = SerializableEnumField(
            enum_class=HistoryEventSubType,
            allow_only=[HistoryEventSubType.RECEIVE, HistoryEventSubType.SPEND],
            required=True,
        )
        fee = AmountField(load_default=None, validate=validate.Range(min=ZERO, min_inclusive=False))  # noqa: E501
        location = LocationField(required=True)
        location_label = EmptyAsNoneStringField(load_default=None)
        blockchain = EmptyAsNoneStringField(load_default=None)
        unique_id = EmptyAsNoneStringField(required=False, load_default=None)
        address = EmptyAsNoneStringField(required=False, load_default=None)  # It can be an address for any chain not only the supported ones so we validate it as string.  # noqa: E501
        transaction_id = EmptyAsNoneStringField(required=False, load_default=None)  # It can be a transaction from any chain. We don't do any special validation on it.  # noqa: E501
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)
        asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
        fee_asset = AssetField(load_default=None, required=False, expected_type=Asset, form_with_incomplete_data=True)  # noqa: E501
        user_notes = fields.List(EmptyAsNoneStringField(), required=False, validate=validate.Length(min=1, max=2))  # noqa: E501

        @post_load
        def make_history_base_entry(
                self,
                data: dict[str, Any],
                **_kwargs: Any,
        ) -> dict[str, Any]:
            if (notes := data.get('user_notes')) is None:
                movement_notes, fee_notes = None, None
            elif len(notes) == 1:
                movement_notes, fee_notes = notes[0], None
            else:  # len == 2, enforced by validate.Length above
                movement_notes, fee_notes = notes

            if ((fee := data['fee']) is None) ^ (data['fee_asset'] is None):
                raise ValidationError(
                    message='fee and fee_asset must be provided together',
                    field_name='fee',
                )
            elif fee is None and fee_notes is not None:
                raise ValidationError(
                    message='fee_notes may only be provided when fee_amount is present',
                    field_name='fee_notes',
                )
            extra_data: AssetMovementExtraData = {}
            if (address := data['address']) is not None:
                extra_data['address'] = address

            if (tx_id := data['transaction_id']) is not None:
                extra_data['transaction_id'] = tx_id

            if (blockchain := data['blockchain']) is not None:
                extra_data['blockchain'] = blockchain

            if (unique_id := data['unique_id']) is not None:
                extra_data['reference'] = unique_id

            events = create_asset_movement_with_fee(
                fee=AssetAmount(asset=data['fee_asset'], amount=fee),
                asset=data['asset'],
                location=data['location'],
                unique_id=unique_id,
                timestamp=data['timestamp'],
                event_subtype=data['event_subtype'],
                identifier=data.get('identifier'),
                group_identifier=data['group_identifier'],
                amount=data['amount'],
                extra_data=extra_data,
                fee_identifier=CreateHistoryEventSchema.history_event_context.get()['schema'].get_grouped_event_identifier(
                    data=data,
                    subtype=HistoryEventSubType.FEE,
                    sequence_index_offset=1,
                ),
                location_label=data['location_label'],
                movement_notes=movement_notes,
                fee_notes=fee_notes,
            ) if fee is not None else [AssetMovement(
                asset=data['asset'],
                amount=data['amount'],
                location=data['location'],
                unique_id=unique_id,
                timestamp=data['timestamp'],
                identifier=data.get('identifier'),
                event_subtype=data['event_subtype'],
                extra_data=extra_data,
                group_identifier=data['group_identifier'],
                location_label=data['location_label'],
                notes=movement_notes,
            )]

            return {'events': events}

    class CreateSwapEventSchema(Schema):
        identifiers = fields.List(fields.Integer(), required=True)
        timestamp = TimestampMSField(required=True)
        location = LocationField(required=True)
        spend_amount = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))  # noqa: E501
        spend_asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)  # noqa: E501
        receive_amount = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))  # noqa: E501
        receive_asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)  # noqa: E501
        fees = fields.List(fields.Nested(AssetAmountSchema), required=False, load_default=[])
        location_label = EmptyAsNoneStringField(required=False, load_default=None)
        unique_id = EmptyAsNoneStringField(required=False, load_default=None)
        user_notes = fields.List(EmptyAsNoneStringField(), required=False, load_default=[], validate=validate.Length(min=2))  # noqa: E501
        group_identifier = EmptyAsNoneStringField(required=False, load_default=None)

        @post_load
        def make_history_base_entry(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            spend_notes, receive_notes, fee_notes = None, None, []
            if len(notes := data['user_notes']) != 0:
                if len(notes) == 2:
                    spend_notes, receive_notes = notes
                else:  # len > 2, enforced by validate.Length above
                    spend_notes, receive_notes = notes[:2]
                    fee_notes = notes[2:]

            if (fee_count := len(fees := data['fees'])) < len(fee_notes):
                raise ValidationError(
                    message='Too many user notes were provided',
                    field_name='user_notes',
                )

            extra_data: SwapEventExtraData = {}
            if (unique_id := data['unique_id']) is not None:
                extra_data['reference'] = unique_id

            spend = AssetAmount(asset=data['spend_asset'], amount=data['spend_amount'])
            receive = AssetAmount(asset=data['receive_asset'], amount=data['receive_amount'])
            if (group_identifier := data['group_identifier']) is None:
                group_identifier = create_group_identifier_from_swap(
                    location=data['location'],
                    timestamp=data['timestamp'],
                    spend=spend,
                    receive=receive,
                    unique_id=unique_id,
                )
                if unique_id is not None:
                    extra_data['reference'] = unique_id

            # Use .get() here since identifiers may have been excluded from the schema in the
            # post load of CreateHistoryEventSchema.
            if (
                (identifiers := data.get('identifiers')) is not None and
                (id_count := len(identifiers)) > 0
            ):
                spend_identifier = identifiers[0]
                receive_identifier = identifiers[1] if id_count > 1 else None
                fee_identifiers = identifiers[2:] if id_count > 2 else []
            else:
                spend_identifier, receive_identifier, fee_identifiers = None, None, []

            events = create_swap_events_multi_fee(
                timestamp=data['timestamp'],
                location=data['location'],
                spend=spend,
                receive=receive,
                fees=None if fee_count == 0 else [(
                    AssetAmount(asset=fee_entry['asset'], amount=fee_entry['amount']),  # type: ignore[index]  # fee_entry will not be None since fees is checked above to be longer than fee_notes
                    notes,
                    fee_identifiers[idx] if idx < len(fee_identifiers) else None,
                ) for idx, (fee_entry, notes) in enumerate(zip_longest(fees, fee_notes, fillvalue=None))],  # noqa: E501
                location_label=data['location_label'],
                spend_notes=spend_notes,
                receive_notes=receive_notes,
                identifier=spend_identifier,
                group_identifier=group_identifier,
                receive_identifier=receive_identifier,
                extra_data=extra_data,
            )
            return (
                {'events': events}
                if identifiers is None else
                {'events': events, 'identifiers': identifiers}
            )

    class CreateEvmSwapEventSchema(BaseOnchainSwapEventSchema, BaseEvmEventSchema):

        location = LocationField(required=True, limit_to=EVM_EVMLIKE_LOCATIONS)

        def create_swap_event(self, data: dict[str, Any], **kwargs: Any) -> EvmSwapEvent:
            """Create an EvmSwapEvent with EVM-specific fields"""
            return EvmSwapEvent(
                tx_ref=data['tx_ref'],
                address=data['address'],
                location=data['location'],
                **kwargs,
            )

    class CreateSolanaSwapEventSchema(BaseOnchainSwapEventSchema, BaseSolanaEventSchema):

        def create_swap_event(self, data: dict[str, Any], **kwargs: Any) -> SolanaSwapEvent:
            """Create a SolanaSwapEvent with Solana-specific fields"""
            return SolanaSwapEvent(
                tx_ref=data['tx_ref'],
                address=data['address'],
                **kwargs,
            )

    ENTRY_TO_SCHEMA: Final[dict[HistoryBaseEntryType, type[Schema]]] = {
        HistoryBaseEntryType.HISTORY_EVENT: CreateBaseHistoryEventSchema,
        HistoryBaseEntryType.ETH_BLOCK_EVENT: CreateEthBlockEventEventSchema,
        HistoryBaseEntryType.ETH_DEPOSIT_EVENT: CreateEthDepositEventEventSchema,
        HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT: CreateEthWithdrawalEventEventSchema,
        HistoryBaseEntryType.EVM_EVENT: CreateEvmEventSchema,
        HistoryBaseEntryType.SOLANA_EVENT: CreateSolanaEventSchema,
        HistoryBaseEntryType.BITCOIN_EVENT: CreateBitcoinEventSchema,
        HistoryBaseEntryType.BANK_TRANSACTION_EVENT: CreateBankTransactionEventSchema,
        HistoryBaseEntryType.ASSET_MOVEMENT_EVENT: CreateAssetMovementEventSchema,
        HistoryBaseEntryType.SWAP_EVENT: CreateSwapEventSchema,
        HistoryBaseEntryType.EVM_SWAP_EVENT: CreateEvmSwapEventSchema,
        HistoryBaseEntryType.SOLANA_SWAP_EVENT: CreateSolanaSwapEventSchema,
    }

    def get_grouped_event_identifier(
            self,
            data: dict[str, Any],
            subtype: Literal[HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE],
            sequence_index_offset: int,
    ) -> int | None:
        """Retrieve grouped identifier, returns None for create."""
        return None

    @post_load
    def make_history_base_entry(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        entry_type = data.pop('entry_type')  # already used to decide schema
        # Exclude the identifier field unless `include_identifier` is True. Most event types
        # have the same field name of `identifier` but for swap events it is plural since
        # this field is a list containing multiple identifiers in that case.
        exclude = () if self.include_identifier else (
            ('identifiers',)
            if entry_type in (HistoryBaseEntryType.EVM_SWAP_EVENT, HistoryBaseEntryType.SOLANA_SWAP_EVENT, HistoryBaseEntryType.SWAP_EVENT) else  # noqa: E501
            ('identifier',)
        )
        self.history_event_context.set({'schema': self})
        return self.ENTRY_TO_SCHEMA[entry_type](exclude=exclude).load(data)

    class Meta:  # need it to validate extra fields in make_history_base_entry
        unknown = INCLUDE


class EditHistoryEventSchema(CreateHistoryEventSchema):
    """Schema used when editing an existing event in the EVM transactions view"""
    include_identifier = True

    def get_grouped_event_identifier(
            self,
            data: dict[str, Any],
            subtype: Literal[HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE],
            sequence_index_offset: int,
    ) -> int | None:
        """Retrieve grouped event's identifier, returns None for create.
        Since there may be multiple groups with the same group_identifier, only select an event
        that has the correct offset after the main event of this group. This works since grouped
        event indexes increment consecutively from the main event's index.
        """
        with self.database.conn.read_ctx() as cursor:
            result = cursor.execute(
                'SELECT h2.identifier, h2.sequence_index FROM history_events h1 '
                'JOIN history_events h2 ON h2.group_identifier = h1.group_identifier AND '
                f'h2.sequence_index = h1.sequence_index + {sequence_index_offset} AND '
                'h2.subtype = ? WHERE h1.identifier = ?',
                (subtype.serialize(), data['identifier']),
            ).fetchone()

            return result[0] if result else None


class IntegerIdentifierSchema(Schema):
    identifier = fields.Integer(required=True)


class StringIdentifierSchema(Schema):
    identifier = NonEmptyStringField(required=True)


class TagsSettingSchema(Schema):
    tags = fields.List(NonEmptyStringField(), load_default=None)

    @validates_schema
    def validate_tags(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if isinstance(data['tags'], list) and len(data['tags']) == 0:
            raise ValidationError(
                message='Provided empty list for tags. Use null.',
                field_name='tags',
            )


class ManuallyTrackedBalanceAddSchema(TagsSettingSchema):
    asset = AssetField(expected_type=Asset, required=True)
    label = NonEmptyStringField(required=True)
    amount = PositiveAmountField(required=True)
    location = LocationField(required=True)
    balance_type = SerializableEnumField(enum_class=BalanceType, load_default=BalanceType.ASSET)

    @post_load
    def make_manually_tracked_balances(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> ManuallyTrackedBalance:
        data['identifier'] = -1  # can be any value because id will be set automatically
        return ManuallyTrackedBalance(**data)


class ManuallyTrackedBalanceEditSchema(ManuallyTrackedBalanceAddSchema):
    identifier = fields.Integer(required=True)

    @post_load
    def make_manually_tracked_balances(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> ManuallyTrackedBalance:
        return ManuallyTrackedBalance(**data)


class ManuallyTrackedBalancesAddSchema(AsyncQueryArgumentSchema):
    balances = fields.List(fields.Nested(ManuallyTrackedBalanceAddSchema), required=True)


class ManuallyTrackedBalancesEditSchema(AsyncQueryArgumentSchema):
    balances = fields.List(fields.Nested(ManuallyTrackedBalanceEditSchema), required=True)


class ManuallyTrackedBalancesDeleteSchema(AsyncQueryArgumentSchema):
    ids = fields.List(fields.Integer(required=True), required=True)


class TagSchema(Schema):
    name = NonEmptyStringField(required=True)
    new_name = NonEmptyStringField(load_default=None)
    description = EmptyAsNoneStringField(load_default=None)
    background_color = ColorField(required=False, load_default=None)
    foreground_color = ColorField(required=False, load_default=None)

    def __init__(self, color_required: bool):
        super().__init__()
        self.color_required = color_required

    @validates_schema
    def validate_tag_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if self.color_required is True and None in (data['background_color'], data['foreground_color']):  # noqa: E501
            raise ValidationError(
                message='Background and foreground color should be given for the tag',
                field_name='background_color',
            )


class NameDeleteSchema(Schema):
    name = NonEmptyStringField(required=True)


def _settings_list_is_valid(lst: Sequence[Any]) -> bool:
    """Validate that a list of elements for settings is correct.
    Checks that the length is not zero and entries are unique.
    """
    return len(lst) > 0 and len(lst) == len(set(lst))


def _raise_if_invalid_enum_list(lst: Sequence[Any], error_message: str) -> None:
    if not _settings_list_is_valid(lst):
        raise ValidationError(error_message)


def _validate_current_price_oracles(
        current_price_oracles: list[CurrentPriceOracle],
) -> None:
    """Prevents repeated oracle names, empty list and illegal values"""
    _raise_if_invalid_enum_list(
        current_price_oracles,
        'Current price oracles list should not be empty and should have no repeated entries',
    )

    if (invalid_oracles := set(current_price_oracles) - SETTABLE_CURRENT_PRICE_ORACLES) != set():
        raise ValidationError(
            f'Invalid current price oracles given: {", ".join([str(x) for x in invalid_oracles])}. ',  # noqa: E501

        )


def _validate_historical_price_oracles(
        historical_price_oracles: list[HistoricalPriceOracle],
) -> None:
    """Only configurable oracles can appear in the user's query order."""
    if (
        not _settings_list_is_valid(historical_price_oracles) or
        any(oracle in NOT_EXPOSED_SOURCES for oracle in historical_price_oracles)
    ):
        oracle_names = [str(oracle) for oracle in historical_price_oracles]
        supported_oracle_names = [
            str(oracle) for oracle in HistoricalPriceOracle if oracle not in NOT_EXPOSED_SOURCES
        ]
        raise ValidationError(
            f'Invalid historical price oracles in: {", ".join(oracle_names)}. '
            f'Supported oracles are: {", ".join(supported_oracle_names)}. '
            f'Check there are no repeated ones.',
        )


def _validate_indexers_list(indexers: list[EvmIndexer]) -> None:
    _raise_if_invalid_enum_list(
        indexers,
        'List of indexers has to contain unique elements and be non empty',
    )


def _validate_ipfs_gateway(gateway: str) -> None:
    if gateway == '':  # empty means unset
        return

    try:
        normalize_ipfs_gateway_url(gateway)
    except ValueError as e:
        raise ValidationError(str(e)) from e


def _validate_nft_media_domain(domain: str) -> None:
    if NFT_MEDIA_DOMAIN_RE.fullmatch(domain) is None:
        raise ValidationError(f'{domain} is not a lower case domain name')


MAX_NEGATIVE_BALANCE_DUST_THRESHOLD: Final = 1
MAX_NEGATIVE_BALANCE_DUST_THRESHOLD_DECIMAL_PLACES: Final = 78


def _validate_negative_balance_dust_threshold_precision(value: Decimal) -> None:
    """Reject dust thresholds exceeding FVal's 78-digit Decimal precision without normalizing."""
    if value.is_zero():
        return

    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValidationError('Must be a finite decimal number.')

    trailing_zeros = 0
    for digit in reversed(digits):
        if digit != 0:
            break
        trailing_zeros += 1

    if -(exponent + trailing_zeros) > MAX_NEGATIVE_BALANCE_DUST_THRESHOLD_DECIMAL_PLACES:
        raise ValidationError(
            f'Must have at most {MAX_NEGATIVE_BALANCE_DUST_THRESHOLD_DECIMAL_PLACES} decimal places.',  # noqa: E501
        )


class EvmIndexerOrderField(fields.Field):
    @staticmethod
    def _serialize(
            value: dict[ChainID, list[EvmIndexer]] | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> dict[str, list[str]] | None:
        if value is None:
            return None

        return {
            chain.to_name(): [indexer.serialize() for indexer in order]
            for chain, order in value.items()
        }

    def _deserialize(
            self,
            value: Any,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> SerializableChainIndexerOrder:
        if not isinstance(value, dict):
            raise ValidationError('EVM indexers order must be a mapping per chain')

        try:
            deserialized_map = {
                ChainID.deserialize_from_name(chain): [EvmIndexer.deserialize(indexer) for indexer in order]  # noqa: E501
                for chain, order in value.items()
            }

            for chain, order in deserialized_map.items():
                _validate_indexers_list(order)
                if chain not in EVM_CHAIN_IDS_WITH_TRANSACTIONS:
                    raise ValidationError(f'{chain} does not use indexers to query transactions')

        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return SerializableChainIndexerOrder(order=deserialized_map)


class DisabledChainQueriesField(fields.Field):
    """Maps a {chain_name: [address, ...]} dict to {SupportedBlockchain: frozenset[str]}.

    Empty list value => entire chain disabled.
    Non-empty list  => listed addresses disabled for that chain.
    """

    @staticmethod
    def _serialize(
            value: dict[SupportedBlockchain, frozenset[str]] | None,
            attr: str | None,  # pylint: disable=unused-argument
            obj: Any,
            **_kwargs: Any,
    ) -> dict[str, list[str]] | None:
        if value is None:
            return None
        return {chain.serialize(): sorted(addrs) for chain, addrs in value.items()}

    def _deserialize(
            self,
            value: Any,
            attr: str | None,  # pylint: disable=unused-argument
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> dict[SupportedBlockchain, frozenset[str]]:
        if not isinstance(value, dict):
            raise ValidationError(
                'disabled_chain_queries must be a mapping of chain name to address list',
            )

        try:
            deserialized: dict[SupportedBlockchain, frozenset[str]] = {}
            for chain, addrs in value.items():
                if not isinstance(addrs, list):
                    raise ValidationError(
                        f'Addresses for chain {chain} must be a list, got {type(addrs).__name__}',
                    )
                if not all(isinstance(a, str) for a in addrs):
                    raise ValidationError(
                        f'Addresses for chain {chain} must all be strings',
                    )
                deserialized[SupportedBlockchain.deserialize(chain)] = frozenset(addrs)
        except DeserializationError as e:
            raise ValidationError(str(e)) from e

        return deserialized


def _validate_csv_export_delimiter(value: str | None) -> None:
    if value is not None and not is_valid_csv_delimiter(value):
        raise ValidationError(
            'CSV export delimiter must be a single character (not a quote or newline)',
        )


class ModifiableSettingsSchema(Schema):
    """This is the Schema for the settings that can be modified via the API"""
    premium_should_sync = fields.Bool(load_default=None)
    include_crypto2crypto = fields.Bool(load_default=None)
    submit_usage_analytics = fields.Bool(load_default=None)
    treat_eth2_as_eth = fields.Bool(load_default=None)
    ui_floating_precision = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=0,
            max=8,
            error='Floating numbers precision in the UI must be between 0 and 8',
        ),
        load_default=None,
    )
    taxfree_after_period = TaxFreeAfterPeriodField(load_default=None)
    holding_period_enabled = fields.Boolean(load_default=None)
    holding_period_length = fields.Integer(
        strict=True, load_default=None, validate=validate.Range(min=1, max=36500),
    )
    holding_period_unit = fields.String(
        load_default=None, validate=validate.OneOf(('days', 'months', 'years')),
    )
    balance_save_frequency = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=1,
            error='The number of hours after which balances should be saved should be >= 1',
        ),
        load_default=None,
    )
    include_gas_costs = fields.Bool(load_default=None)
    # TODO: Add some validation to this field
    # even though it gets validated since we try to connect to it
    # empty string in the endpoint fields means to unset them.
    # Should go away with https://github.com/orgs/rotki/projects/11?pane=issue&itemId=52425560
    ksm_rpc_endpoint = fields.String(load_default=None)
    dot_rpc_endpoint = fields.String(load_default=None)
    beacon_rpc_endpoint = fields.String(load_default=None)
    btc_mempool_api = fields.String(load_default=None)
    main_currency = AssetField(expected_type=AssetWithOracles, load_default=None)
    # TODO: Add some validation to this field
    date_display_format = EmptyAsNoneStringField(load_default=None)
    active_modules = fields.List(NonEmptyStringField(), load_default=None)
    # frontend_settings is written only through PATCH /settings/frontend
    btc_derivation_gap_limit = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=1,
            error='The bitcoin address derivation gap limit should be >= 1',
        ),
        load_default=None,
    )
    display_date_in_localtime = fields.Bool(load_default=None)
    current_price_oracles = fields.List(
        CurrentPriceOracleField,
        validate=_validate_current_price_oracles,
        load_default=None,
    )
    historical_price_oracles = fields.List(
        HistoricalPriceOracleField,
        validate=_validate_historical_price_oracles,
        load_default=None,
    )
    evm_indexers_order = EvmIndexerOrderField(load_default=None)
    default_evm_indexer_order = fields.List(
        EvmIndexerField,
        validate=_validate_indexers_list,
        load_default=None,
    )
    ssf_graph_multiplier = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=0,
            error='The snapshot saving frequency zero graph multiplier should be >= 0',
        ),
        load_default=None,
    )
    non_syncing_exchanges = fields.List(
        NonEmptyStringField(),
        load_default=None,
        # Check that all values are unique
        validate=validate_predicate(lambda data: len(data) == len(set(data))),
    )
    evmchains_to_skip_detection = fields.List(
        EvmChainLikeNameField,
        load_default=None,
        # Check that all values are unique
        validate=validate_predicate(lambda data: len(data) == len(set(data))),
    )
    disabled_chain_queries = DisabledChainQueriesField(load_default=None)
    cost_basis_method = SerializableEnumField(enum_class=CostBasisMethod, load_default=None)
    lp_profit_calculation_method = SerializableEnumField(
        enum_class=LiquidityPoolProfitCalculationMethod,
        load_default=None,
    )
    eth_staking_taxable_after_withdrawal_enabled = fields.Boolean(load_default=None)
    address_name_priority = fields.List(fields.String(
        # validate against all sources and not the defaults, since some sources
        # (e.g. gns_names) are valid but not part of the default priority list
        validate=webargs.validate.OneOf(choices=get_args(AddressNameSource)),
    ), load_default=None, allow_none=False)
    include_fees_in_cost_basis = fields.Boolean(load_default=None)
    infer_zero_timed_balances = fields.Boolean(load_default=None)
    query_retry_limit = fields.Integer(
        validate=webargs.validate.Range(
            min=1,
            error='The query retry limit should be > 0 retries',
        ),
        load_default=None,
    )
    connect_timeout = fields.Integer(
        validate=webargs.validate.Range(
            min=1,
            error='The connect timeout should be > 0 seconds',
        ),
        load_default=None,
    )
    read_timeout = fields.Integer(
        validate=webargs.validate.Range(
            min=1,
            error='The read timeout should be > 0 seconds',
        ),
        load_default=None,
    )
    oracle_penalty_threshold_count = fields.Integer(
        load_default=None,
        validate=webargs.validate.Range(
            min=1,
            error='The count should be >= 1',
        ),
    )
    oracle_penalty_duration = fields.Integer(
        load_default=None,
        validate=webargs.validate.Range(
            min=1,
            error='The penalty should be >= 1 seconds',
        ),
    )
    auto_delete_calendar_entries = fields.Boolean(load_default=None)
    auto_create_calendar_reminders = fields.Boolean(load_default=None)
    auto_create_profit_events = fields.Boolean(load_default=None)
    wallet_based_cost_tracking = fields.Boolean(load_default=None)
    annual_close_enabled = fields.Boolean(load_default=None)
    ask_user_upon_size_discrepancy = fields.Boolean(load_default=None)
    auto_detect_tokens = fields.Boolean(load_default=None)
    csv_export_delimiter = EmptyAsNoneStringField(
        load_default=None,
        validate=_validate_csv_export_delimiter,
    )
    asset_movement_amount_tolerance = fields.Decimal(
        load_default=None,
        as_string=True,
        validate=validate.Range(min=0, max=1, min_inclusive=False, max_inclusive=False),
    )
    asset_movement_time_range = fields.Integer(
        required=False,
        load_default=None,
        validate=validate.Range(min=0, min_inclusive=False),
    )
    bridge_match_amount_tolerance = fields.Decimal(
        load_default=None,
        as_string=True,
        validate=validate.Range(min=0, max=1, min_inclusive=False, max_inclusive=False),
    )
    bridge_match_time_range = fields.Integer(
        required=False,
        load_default=None,
        validate=validate.Range(min=0, min_inclusive=False),
    )
    negative_balance_dust_threshold = fields.Decimal(
        load_default=None,
        as_string=True,
        validate=validate.And(
            validate.Range(
                min=0,
                max=MAX_NEGATIVE_BALANCE_DUST_THRESHOLD,
                min_inclusive=True,
                max_inclusive=True,
            ),
            _validate_negative_balance_dust_threshold_precision,
        ),
    )
    suppress_missing_key_msg_services = fields.List(
        SerializableEnumField(enum_class=ExternalService, required=True),
        required=False,
        load_default=None,
    )
    internal_txs_to_repull = fields.Integer(
        required=False,
        load_default=None,
        validate=validate.Range(min=1),
    )
    internal_tx_conflict_repull_frequency = fields.Integer(  # in seconds
        required=False,
        load_default=None,
        validate=validate.Range(min=30),  # every 30 seconds is minimum
    )
    mcp_privacy_mode = fields.String(
        load_default=None,
        validate=validate.OneOf(choices=('balanced', 'strict', 'raw')),
    )
    # empty string unsets the custom gateway
    ipfs_gateway = fields.String(load_default=None, validate=_validate_ipfs_gateway)
    nft_media_policy = fields.String(
        load_default=None,
        validate=validate.OneOf(choices=NFT_MEDIA_POLICIES),
    )
    nft_media_whitelist = fields.List(
        fields.String(validate=_validate_nft_media_domain),
        load_default=None,
    )

    @validates_schema
    def validate_settings_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['active_modules'] is not None:
            for module in data['active_modules']:
                if module not in AVAILABLE_MODULES_MAP:
                    raise ValidationError(
                        message=f'{module} is not a valid module',
                        field_name='active_modules',
                    )

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        return ModifiableDBSettings(
            premium_should_sync=data['premium_should_sync'],
            include_crypto2crypto=data['include_crypto2crypto'],
            ui_floating_precision=data['ui_floating_precision'],
            taxfree_after_period=data['taxfree_after_period'],
            holding_period_enabled=data['holding_period_enabled'],
            holding_period_length=data['holding_period_length'],
            holding_period_unit=data['holding_period_unit'],
            balance_save_frequency=data['balance_save_frequency'],
            include_gas_costs=data['include_gas_costs'],
            ksm_rpc_endpoint=data['ksm_rpc_endpoint'],
            dot_rpc_endpoint=data['dot_rpc_endpoint'],
            beacon_rpc_endpoint=data['beacon_rpc_endpoint'],
            btc_mempool_api=data['btc_mempool_api'],
            main_currency=data['main_currency'],
            date_display_format=data['date_display_format'],
            submit_usage_analytics=data['submit_usage_analytics'],
            active_modules=data['active_modules'],
            btc_derivation_gap_limit=data['btc_derivation_gap_limit'],
            display_date_in_localtime=data['display_date_in_localtime'],
            historical_price_oracles=data['historical_price_oracles'],
            evm_indexers_order=data['evm_indexers_order'],
            default_evm_indexer_order=data['default_evm_indexer_order'],
            current_price_oracles=data['current_price_oracles'],
            ssf_graph_multiplier=data['ssf_graph_multiplier'],
            non_syncing_exchanges=data['non_syncing_exchanges'],
            evmchains_to_skip_detection=data['evmchains_to_skip_detection'],
            disabled_chain_queries=data['disabled_chain_queries'],
            cost_basis_method=data['cost_basis_method'],
            lp_profit_calculation_method=data['lp_profit_calculation_method'],
            treat_eth2_as_eth=data['treat_eth2_as_eth'],
            eth_staking_taxable_after_withdrawal_enabled=data['eth_staking_taxable_after_withdrawal_enabled'],
            address_name_priority=data['address_name_priority'],
            include_fees_in_cost_basis=data['include_fees_in_cost_basis'],
            infer_zero_timed_balances=data['infer_zero_timed_balances'],
            query_retry_limit=data['query_retry_limit'],
            connect_timeout=data['connect_timeout'],
            read_timeout=data['read_timeout'],
            oracle_penalty_threshold_count=data['oracle_penalty_threshold_count'],
            oracle_penalty_duration=data['oracle_penalty_duration'],
            auto_delete_calendar_entries=data['auto_delete_calendar_entries'],
            auto_create_calendar_reminders=data['auto_create_calendar_reminders'],
            ask_user_upon_size_discrepancy=data['ask_user_upon_size_discrepancy'],
            auto_detect_tokens=data['auto_detect_tokens'],
            csv_export_delimiter=data['csv_export_delimiter'],
            asset_movement_amount_tolerance=FVal(data['asset_movement_amount_tolerance']) if data['asset_movement_amount_tolerance'] is not None else None,  # noqa: E501
            asset_movement_time_range=data['asset_movement_time_range'],
            bridge_match_amount_tolerance=FVal(data['bridge_match_amount_tolerance']) if data['bridge_match_amount_tolerance'] is not None else None,  # noqa: E501
            bridge_match_time_range=data['bridge_match_time_range'],
            negative_balance_dust_threshold=FVal(data['negative_balance_dust_threshold']) if data['negative_balance_dust_threshold'] is not None else None,  # noqa: E501
            suppress_missing_key_msg_services=data['suppress_missing_key_msg_services'],
            auto_create_profit_events=data['auto_create_profit_events'],
            wallet_based_cost_tracking=data['wallet_based_cost_tracking'],
            annual_close_enabled=data['annual_close_enabled'],
            internal_txs_to_repull=data['internal_txs_to_repull'],
            internal_tx_conflict_repull_frequency=data['internal_tx_conflict_repull_frequency'],
            mcp_privacy_mode=data['mcp_privacy_mode'],
            ipfs_gateway=data['ipfs_gateway'],
            nft_media_policy=data['nft_media_policy'],
            nft_media_whitelist=data['nft_media_whitelist'],
        )


class EditSettingsSchema(Schema):
    settings = fields.Nested(ModifiableSettingsSchema, required=True)


class PatchFrontendSettingsSchema(Schema):
    """Partial update of the frontend_settings blob"""
    patch = fields.Dict(
        keys=fields.String(validate=webargs.validate.Regexp(FRONTEND_SETTINGS_KEY_RE)),
        values=fields.Raw(allow_none=True),
        load_default=dict,
    )
    remove = fields.List(
        fields.String(validate=webargs.validate.Regexp(FRONTEND_SETTINGS_KEY_RE)),
        load_default=list,
    )


class BaseUserSchema(Schema):
    name = NonEmptyStringField(required=True)
    password = NonEmptyStringField(required=True)


class UserActionSchema(Schema):
    name = NonEmptyStringField(required=True)
    action = fields.String(
        validate=webargs.validate.Equal('logout'),
        load_default=None,
    )
    premium_api_key = fields.String(load_default='')
    premium_api_secret = fields.String(load_default='')

    @validates_schema
    def validate_user_action_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['action'] is None and (data['premium_api_key'] == '' or data['premium_api_secret'] == ''):  # noqa: E501
            raise ValidationError(
                'Without an action premium api key and secret must be provided',
            )


class UserActionLoginSchema(AsyncQueryArgumentSchema):
    name = NonEmptyStringField(required=True)
    password = NonEmptyStringField(required=True)
    sync_approval = fields.String(
        load_default='unknown',
        validate=webargs.validate.OneOf(choices=('unknown', 'yes', 'no')),
    )
    resume_from_backup = fields.Boolean(load_default=False)


class UserAuthenticateSchema(Schema):
    name = NonEmptyStringField(required=True)
    password = NonEmptyStringField(required=True)


class UserPasswordChangeSchema(Schema):
    name = NonEmptyStringField(required=True)
    current_password = NonEmptyStringField(required=True)
    new_password = NonEmptyStringField(required=True)


class UserPremiumSyncSchema(AsyncQueryArgumentSchema):
    action = fields.String(
        validate=webargs.validate.OneOf(choices=('upload', 'download')),
        required=True,
    )


class DeleteRemoteBackupSchema(AsyncQueryArgumentSchema):
    # The hash of the remote backup the user confirmed deleting, from the GET response. It
    # may be empty: the server stores an empty hash for an upload that sent none.
    data_hash = fields.String(required=True)
    disable_sync = fields.Boolean(load_default=True)


class NewUserSchema(BaseUserSchema, AsyncQueryArgumentSchema):
    premium_api_key = fields.String(load_default='')
    premium_api_secret = fields.String(load_default='')
    sync_database = fields.Boolean(load_default=True)
    initial_settings = fields.Nested(ModifiableSettingsSchema, load_default=None)

    @validates_schema
    def validate_holding_period(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if (settings := data.get('initial_settings')) is not None:
            try:
                settings.validate_holding_periods(DBSettings())
            except InputError as e:
                raise ValidationError(str(e)) from e


class AllBalancesQuerySchema(AsyncQueryArgumentSchema):
    save_data = fields.Boolean(load_default=False)
    ignore_errors = fields.Boolean(load_default=False)
    ignore_cache = fields.Boolean(load_default=False)


class ManualBalanceQuerySchema(AsyncQueryArgumentSchema, ValueThresholdSchema):
    """Schema for querying manual balances with optional value threshold filtering"""


class ExternalServiceSchema(Schema):
    name = SerializableEnumField(enum_class=ExternalService, required=True)
    api_key = EmptyAsNoneStringField(required=False)
    username = EmptyAsNoneStringField(required=False)
    password = EmptyAsNoneStringField(required=False)

    @validates_schema
    def validate_external_service(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data.get('api_key') is None:
            raise ValidationError(
                message=f'an api key is needed for {data["name"].name.lower()}',
                field_name='api_key',
            )

    @post_load
    def make_external_service(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> ExternalServiceApiCredentials:
        """Used when encoding an external resource given in via the API"""
        api_key = data.get('api_key')
        return ExternalServiceApiCredentials(
            service=data['name'],
            api_key=api_key if api_key is not None else data['username'],
            api_secret=data.get('password'),
        )


class ExternalServicesResourceAddSchema(Schema):
    services = fields.List(fields.Nested(ExternalServiceSchema), required=True)


class ExternalServicesResourceDeleteSchema(Schema):
    services = fields.List(SerializableEnumField(enum_class=ExternalService), required=True)


class MoneriumOAuthCredentialsSchema(Schema):
    access_token = NonEmptyStringField(required=True)  # used to authenticate requests to the API
    refresh_token = NonEmptyStringField(required=True)  # get a new token once the previous one has expired  # noqa: E501
    expires_in = fields.Integer(required=True, validate=validate.Range(min=1))  # number of seconds since the token creation left before the access token expires  # noqa: E501


class GnosisPaySiweChallengeSchema(AsyncQueryArgumentSchema):
    message = NonEmptyStringField(required=True)
    signature = NonEmptyStringField(required=True)


class BinanceMarketsSchemaMixin(Schema):
    """Additional logic for adding/editing Binance exchanges credentials"""
    binance_markets = fields.List(NonEmptyStringField, load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """Setting up a Binance connection needs markets. An edit that gives them may not
        remove them all."""
        if (
            data.get('connector') in (LOCATION_BINANCE, LOCATION_BINANCEUS) and
            data['binance_markets'] is None
        ) or (data['binance_markets'] is not None and len(data['binance_markets']) == 0):
            raise ValidationError(
                message='Binance API key requires at least one market pair to be selected. '
                'Please choose the trading pairs you want to monitor before adding the API key.',
                field_name='binance_markets',
            )
        if hasattr(super(), 'validate_schema'):
            super().validate_schema(data, **_kwargs)  # type: ignore[misc]


class KrakenFutureKeysSchemaMixin(Schema):
    """Additional logic for adding/editing Kraken Futures credentials"""
    kraken_futures_api_key = ApiKeyField(load_default=None)
    kraken_futures_api_secret = ApiSecretField(load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        kraken_futures_api_key = data['kraken_futures_api_key']
        kraken_futures_api_secret = data['kraken_futures_api_secret']
        if (kraken_futures_api_key is None) ^ (kraken_futures_api_secret is None):
            raise ValidationError(
                'Both the Kraken Futures API Key and Secret must be provided.',
            )


class ExchangeRegionSchemaMixin(Schema):
    """Region of an exchange served by different API endpoints per regional entity"""
    region = NonEmptyStringField(load_default=None)
    gate_location = SerializableEnumField(enum_class=GateRegion, load_default=None)
    okx_location = SerializableEnumField(enum_class=OkxRegion, load_default=None)

    @post_load
    def deserialize_region(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        gate_region = data.pop('gate_location')
        okx_region = data.pop('okx_location')
        region = data['region']
        if (connector := data.get('connector')) is None:
            # Edit requests identify the connection by identifier, so the connector is looked up
            # in ExchangesService before validating the region.
            if any(x is not None for x in (region, gate_region, okx_region)):
                data['region'] = RawExchangeRegion(
                    region=region,
                    gate_region=gate_region,
                    okx_region=okx_region,
                )
            return data

        try:
            data['region'] = resolve_exchange_region(
                connector=connector,
                region=region,
                gate_region=gate_region,
                okx_region=okx_region,
            )
        except InputError as e:
            raise ValidationError(str(e), field_name='region') from e

        return data


class ExchangesResourceEditSchema(
        BinanceMarketsSchemaMixin,
        KrakenFutureKeysSchemaMixin,
        ExchangeRegionSchemaMixin,
):
    identifier = NonEmptyStringField(required=True)
    new_name = EmptyAsNoneStringField(load_default=None)
    api_key = ApiKeyField(load_default=None)
    api_secret = ApiSecretField(load_default=None)
    passphrase = EmptyAsNoneStringField(load_default=None)
    kraken_account_type = SerializableEnumField(enum_class=KrakenAccountType, load_default=None)


class ExchangesResourceAddSchema(
        BinanceMarketsSchemaMixin,
        KrakenFutureKeysSchemaMixin,
        ExchangeRegionSchemaMixin,
):
    name = NonEmptyStringField(required=True)
    connector = NonEmptyStringField(
        required=True,
        validate=webargs.validate.OneOf(SUPPORTED_EXCHANGES, error='{input} is not a supported exchange'),  # noqa: E501
    )
    api_key = ApiKeyField(required=True)
    api_secret = ApiSecretField(load_default=None)
    passphrase = EmptyAsNoneStringField(load_default=None)
    kraken_account_type = SerializableEnumField(enum_class=KrakenAccountType, load_default=None)
    binance_history_start_ts = TimestampField(load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        super().validate_schema(data)
        location = data['connector']
        if (
            (binance_history_start_ts := data['binance_history_start_ts']) is not None and
            (
                location not in (LOCATION_BINANCE, LOCATION_BINANCEUS) or
                binance_history_start_ts > ts_now()
            )
        ):
            raise ValidationError(
                'The Binance history start timestamp must not be in the future and is only '
                'valid for Binance or Binance US.',
                field_name='binance_history_start_ts',
            )

        if data['api_secret'] is None and location not in EXCHANGES_WITHOUT_API_SECRET:
            raise ValidationError(
                f'{get_formatted_location_name(location)} requires an API secret',
                field_name='api_secret',
            )

        if location in EXCHANGES_WITH_PASSPHRASE and not data.get('passphrase'):
            raise ValidationError(
                f'{get_formatted_location_name(location)} requires a passphrase',
                field_name='passphrase',
            )


class ExchangesDataResourceSchema(Schema):
    location = LocationField(limit_to=ALL_SUPPORTED_EXCHANGES, load_default=None)
    data_type = SerializableEnumField(
        enum_class=ExchangePurgeType,
        load_default=ExchangePurgeType.ALL,
    )


class ExchangeEventsQuerySchema(AsyncQueryArgumentSchema):
    """One exchange connection, or every connection of an exchange"""
    identifier = EmptyAsNoneStringField(load_default=None)
    location = LocationField(limit_to=SUPPORTED_EXCHANGES, load_default=None)

    @validates_schema
    def validate_schema(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if (data['identifier'] is None) == (data['location'] is None):
            raise ValidationError('Either a connection identifier or an exchange location is needed')  # noqa: E501


class ConnectionIdentifierSchema(Schema):
    identifier = NonEmptyStringField(required=True)


class BankCredentialsField(fields.Dict):
    """The credentials of a bank connection: one string per manifest secret slot.
    Which slots a bank needs is validated by the bank manager against its manifest."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(keys=fields.String(), values=fields.String(), **kwargs)


class BanksResourceAddSchema(Schema):
    name = NonEmptyStringField(required=True)
    connector = SerializableEnumField(enum_class=BankConnectorType, required=True)
    credentials = BankCredentialsField(required=True)


class BanksResourceEditSchema(ConnectionIdentifierSchema):
    new_name = EmptyAsNoneStringField(load_default=None)
    credentials = BankCredentialsField(load_default=dict)


class BankAuthenticationSchema(ConnectionIdentifierSchema):
    response = EmptyAsNoneStringField(load_default=None)


class BankSyncSchema(AsyncQueryArgumentSchema):
    """One connection, every connection of a connector, or everything"""
    connector = SerializableEnumField(enum_class=BankConnectorType, load_default=None)
    identifier = EmptyAsNoneStringField(load_default=None)


class BankBalanceQuerySchema(AsyncQueryArgumentSchema, ValueThresholdSchema):
    connector = SerializableEnumField(enum_class=BankConnectorType, load_default=None)
    identifier = EmptyAsNoneStringField(load_default=None)
    ignore_cache = fields.Boolean(load_default=False)


class ExchangeEventsRangeQuerySchema(
    AsyncQueryArgumentSchema,
    TimestampRangeSchema,
    ConnectionIdentifierSchema,
):
    ...


class ExchangeBalanceQuerySchema(AsyncQueryArgumentSchema, ValueThresholdSchema):
    location = LocationField(limit_to=SUPPORTED_EXCHANGES, load_default=None)
    ignore_cache = fields.Boolean(load_default=False)


class BlockchainBalanceBaseSchema(AsyncQueryArgumentSchema):
    blockchain = BlockchainField(load_default=None)
    addresses = DelimitedOrNormalList(NonEmptyStringField(), load_default=None)

    @validates_schema
    def validate_addresses_for_blockchain(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """Validate that addresses are valid for the specified blockchain"""
        if (blockchain := data['blockchain']) is not None and (addresses := data['addresses']) is not None:  # noqa: E501
            for address in addresses:
                _validate_address_with_blockchain(
                    address=address,
                    blockchain=blockchain,
                )


class BlockchainBalanceRefreshSchema(BlockchainBalanceBaseSchema, ValueThresholdSchema):
    ...


class BlockchainBalanceQuerySchema(
        BlockchainBalanceBaseSchema,
        ValueThresholdSchema,
        OnlyCacheQuerySchema,
):
    ...


class StatisticsAssetBalanceSchema(TimestampRangeSchema):
    asset = AssetField(expected_type=Asset, load_default=None)
    collection_id = fields.Integer(load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        asset = data.get('asset')
        collection_id = data.get('collection_id')

        if asset is None and collection_id is None:
            raise ValidationError(
                message='Need to either provide an asset or a collection_id',
                field_name='asset',
            )

        if asset is not None and collection_id is not None:
            raise ValidationError(
                message="Can't provide both an asset and a collection_id",
                field_name='collection_id',
            )


class StatisticsValueDistributionSchema(Schema):
    distribution_by = fields.String(
        required=True,
        validate=webargs.validate.OneOf(choices=('location', 'asset')),
    )


class HistoryProcessingSchema(AsyncQueryArgumentSchema, TimestampRangeSchema):
    """Schema for history processing"""


class ModuleBalanceProcessingSchema(AsyncQueryArgumentSchema):
    module = SerializableEnumField(enum_class=ModuleWithBalances, required=True)


class ModuleBalanceWithVersionProcessingSchema(ModuleBalanceProcessingSchema):
    version = fields.Integer()


class ModuleHistoryProcessingSchema(HistoryProcessingSchema):
    module = SerializableEnumField(enum_class=ModuleWithStats, required=True)


class AsyncDirectoryPathSchema(AsyncQueryArgumentSchema):
    directory_path = DirectoryField(load_default=None)


class AsyncFilePathSchema(AsyncQueryArgumentSchema):
    filepath = FileField(required=True, allowed_extensions=['.json'])

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        """
        Change multipart/form-data to a file object if it's in that form,
        so that it can be read with the same code
        """
        if isinstance(data['filepath'], FileStorage):
            # TODO cleanup: https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=65410141
            _, tmpfilepath = tempfile.mkstemp()
            data['filepath'].save(tmpfilepath)
            data['filepath'] = Path(tmpfilepath)

        return data


class BlockchainAccountDataSchema(TagsSettingSchema):
    address = NonEmptyStringField(required=True)
    label = EmptyAsNoneStringField(load_default=None)


class BaseXpubSchema(AsyncQueryArgumentSchema):
    xpub = XpubField(required=True)
    blockchain = BlockchainField(
        required=True,
        exclude_types=NON_BITCOIN_CHAINS,
    )
    derivation_path = DerivationPathField(load_default=None)


class XpubBalancesSchema(BaseXpubSchema):
    ignore_cache = fields.Boolean(load_default=False)


class XpubAddSchema(AsyncQueryArgumentSchema, TagsSettingSchema):
    xpub = NonEmptyStringField(required=True)
    derivation_path = DerivationPathField(load_default=None)
    label = EmptyAsNoneStringField(load_default=None)
    blockchain = BlockchainField(
        required=True,
        exclude_types=NON_BITCOIN_CHAINS,
    )
    xpub_type = SerializableEnumField(XpubType, load_default=None)

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        xpub_type = data.pop('xpub_type', None)
        try:
            derivation_path = 'm' if data['derivation_path'] is None else data['derivation_path']
            xpub_hdkey = HDKey.from_xpub(data['xpub'], xpub_type=xpub_type, path=derivation_path)
        except XPUBError as e:
            raise ValidationError(
                f'Failed to initialize an xpub due to {e!s}',
                field_name='xpub',
            ) from e

        data['xpub'] = xpub_hdkey
        return data


class XpubPatchSchema(TagsSettingSchema):
    xpub = XpubField(required=True)
    derivation_path = DerivationPathField(load_default=None)
    label = EmptyAsNoneStringField(load_default=None)
    blockchain = BlockchainField(
        required=True,
        exclude_types=NON_BITCOIN_CHAINS,
    )


class BlockchainAccountsGetSchema(Schema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501


def _validate_blockchain_account_schemas(
        data: dict[str, Any],
        address_getter: Callable,
        for_removal: bool = False,
) -> None:
    """Validates schema input for the PUT/PATCH/DELETE on blockchain account data.

    With `for_removal` a substrate address is not checked for its form, since a stored
    account may use an SS58 form new input no longer accepts. Removing an address that is
    not tracked still fails later, as an unknown account.
    """
    # Make sure no duplicates addresses are given
    given_addresses = set()
    chain = data['blockchain']
    # Make sure EVM based addresses are checksummed
    if chain.is_evm():
        for account_data in data['accounts']:
            address_string = address_getter(account_data)
            if not is_valid_ens_name(address_string):
                # Make sure that given value is an ethereum address
                try:
                    address = to_checksum_address(address_string)
                except (ValueError, TypeError) as e:
                    raise ValidationError(
                        f'Given value {address_string} is not an evm address',
                        field_name='address',
                    ) from e
            else:
                # else it's ENS name and will be checked in the transformation step and not here
                address = address_string

            if address in given_addresses:
                raise ValidationError(
                    f'Address {address} appears multiple times in the request data',
                    field_name='address',
                )
            given_addresses.add(address)

    # Make sure bitcoin addresses are valid
    elif chain == SupportedBlockchain.BITCOIN:
        for account_data in data['accounts']:
            address = address_getter(account_data)
            # ENS domain will be checked in the transformation step
            if not (
                is_valid_ens_name(address) or
                is_valid_btc_address(address)
            ):
                raise ValidationError(
                    f'Given value {address} is not a valid bitcoin address',
                    field_name='address',
                )
            if address in given_addresses:
                raise ValidationError(
                    f'Address {address} appears multiple times in the request data',
                    field_name='address',
                )
            given_addresses.add(address)

    # Make sure bitcoin cash addresses are valid
    elif chain == SupportedBlockchain.BITCOIN_CASH:
        for account_data in data['accounts']:
            address = address_getter(account_data)
            validate_bch_address_input(address, given_addresses)
            given_addresses.add(address)

    elif chain == SupportedBlockchain.SOLANA:
        for account_data in data['accounts']:
            address = address_getter(account_data)
            if not is_valid_solana_address(address):
                raise ValidationError(
                    f'Given value {address} is not a valid solana address',
                    field_name='address',
                )
            if address in given_addresses:
                raise ValidationError(
                    f'Address {address} appears multiple times in the request data',
                    field_name='address',
                )
            given_addresses.add(address)

    elif chain == SupportedBlockchain.DOGECOIN:
        for account_data in data['accounts']:
            address = address_getter(account_data)
            if not is_valid_dogecoin_address(address):
                raise ValidationError(
                    f'Given value {address} is not a valid dogecoin address',
                    field_name='address',
                )
            if address in given_addresses:
                raise ValidationError(
                    f'Address {address} appears multiple times in the request data',
                    field_name='address',
                )
            given_addresses.add(address)

    # Make sure substrate addresses are valid (either ss58 format or ENS domain)
    elif chain.is_substrate():
        for account_data in data['accounts']:
            address = address_getter(account_data)
            # ENS domain will be checked in the transformation step
            if (
                not for_removal and
                not is_valid_ens_name(address) and
                not is_valid_substrate_address(chain, address)
            ):
                raise ValidationError(
                    f'Given value {address} is not a valid {chain} address',
                    field_name='address',
                )
            if address in given_addresses:
                raise ValidationError(
                    f'Address {address} appears multiple times in the request data',
                    field_name='address',
                )
            given_addresses.add(address)


def _transform_btc_or_bch_address(
        ethereum_inquirer: EthereumInquirer,
        given_address: str,
        blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
) -> BTCAddress:
    """Returns a SegWit/P2PKH/P2SH address (if existing) given an ENS domain.

    NB: ENS domains for BTC store the scriptpubkey. Check EIP-2304.
    """
    if not is_valid_ens_name(given_address):
        return BTCAddress(given_address)

    try:
        resolved_address = ethereum_inquirer.ens_lookup(
            given_address,
            blockchain=blockchain,
        )
    except (RemoteError, InputError) as e:
        message = (
            f'Given ENS address {given_address} could not be resolved '
            f'for {blockchain!s} due to: {e!s}'
        )
        if isinstance(e, RemoteError):
            raise RequestFieldRemoteError('address', message, cause=e.cause) from None
        raise ValidationError(message, field_name='address') from None

    if resolved_address is None:
        raise ValidationError(
            f'Given ENS address {given_address} could not be resolved for {blockchain.value}',
            field_name='address',
        ) from None

    try:
        address = scriptpubkey_to_btc_address(bytes.fromhex(resolved_address))
    except EncodingError as e:
        raise ValidationError(
            f'Given ENS address {given_address} does not contain a valid {blockchain!s} '
            f"scriptpubkey: {resolved_address}. {blockchain!s} address can't be obtained.",
            field_name='address',
        ) from e

    log.debug(f'Resolved {blockchain!s} ENS {given_address} to {address}')

    return address


def _resolve_evm_name(
        ethereum_inquirer: EthereumInquirer,
        name: str,
        field_name: str,
) -> ChecksumEvmAddress:
    try:
        resolved_address = maybe_resolve_name(
            ethereum_inquirer=ethereum_inquirer,
            name=name,
            ignore_cache=True,  # account mutations must not use a potentially stale name mapping
        )
    except RemoteError as e:
        raise RequestFieldRemoteError(
            field_name,
            f'Given name {name} could not be resolved for Ethereum due to: {e!s}',
            cause=e.cause,
        ) from None

    if resolved_address is None:
        raise ValidationError(
            f'Given name {name} could not be resolved for Ethereum',
            field_name=field_name,
        ) from None

    log.info(
        'Resolved name %s to %s',
        name,
        address := to_checksum_address(resolved_address),
    )
    return address


def _transform_evm_address(
        ethereum_inquirer: EthereumInquirer,
        given_address: str,
) -> ChecksumEvmAddress:
    try:
        address = to_checksum_address(given_address)
    except ValueError:
        # Validation allows Ethereum naming systems here. Resolve according to the suffix.
        address = _resolve_evm_name(
            ethereum_inquirer=ethereum_inquirer,
            name=given_address,
            field_name='address',
        )

    return address


def _transform_substrate_address(
        ethereum_inquirer: EthereumInquirer,
        given_address: str,
        chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
) -> SubstrateAddress:
    """Returns a DOT or KSM address (if exists) given an ENS domain. At this point any
    given address has been already validated either as an ENS name or as a
    valid Substrate address (ss58 format).

    NB: ENS domains for Substrate chains (e.g. KSM, DOT) store the Substrate
    public key. It requires to encode it with a specific ss58 format for
    obtaining the specific chain address.

    Polkadot/Polkadot ENS domain accounts:
    https://guide.kusama.network/docs/en/mirror-ens

    ENS domain substrate public key encoding:
    https://github.com/ensdomains/address-encoder/blob/master/src/index.ts
    """
    if not is_valid_ens_name(given_address):
        return SubstrateAddress(given_address)

    try:
        resolved_address = ethereum_inquirer.ens_lookup(
            given_address,
            blockchain=chain,
        )
    except (RemoteError, InputError) as e:
        message = (
            f'Given ENS address {given_address} could not be resolved '
            f'for {chain} due to: {e!s}'
        )
        if isinstance(e, RemoteError):
            raise RequestFieldRemoteError('address', message, cause=e.cause) from None
        raise ValidationError(message, field_name='address') from None

    if resolved_address is None:
        raise ValidationError(
            f'Given ENS address {given_address} could not be resolved for {chain}',
            field_name='address',
        ) from None

    try:
        address = get_substrate_address_from_public_key(
            chain=chain,
            public_key=SubstratePublicKey(resolved_address),
        )
    except (TypeError, ValueError) as e:
        raise ValidationError(
            f'Given ENS address {given_address} does not contain a valid '
            f'Substrate public key: {resolved_address}. {chain} address cannot be obtained.',
            field_name='address',
        ) from e
    else:
        log.debug(f'Resolved {chain} ENS {given_address} to {address}')
        return address


def _transform_evm_addresses(data: dict[str, Any], ethereum_inquirer: EthereumInquirer) -> None:
    for idx, account in enumerate(data['accounts']):
        data['accounts'][idx]['address'] = _transform_evm_address(
            ethereum_inquirer=ethereum_inquirer,
            given_address=account['address'],
        )


class ChainTypeSchema(AsyncQueryArgumentSchema):
    chain_type = SerializableEnumField(
        enum_class=ChainType,
        required=True,
        exclude_types=(ChainType.EVMLIKE,),
    )


class BlockchainAccountListSchema(Schema):
    accounts = fields.List(fields.Nested(BlockchainAccountDataSchema), required=True)


class ChainTypeAccountSchema(ChainTypeSchema, BlockchainAccountListSchema):
    ...


class EvmAccountsPutSchema(BlockchainAccountListSchema, AsyncQueryArgumentSchema):
    def __init__(self, ethereum_inquirer: EthereumInquirer):
        super().__init__()
        self.ethereum_inquirer = ethereum_inquirer

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        data['blockchain'] = SupportedBlockchain.ETHEREUM  # any evm chain
        _validate_blockchain_account_schemas(data, operator.itemgetter('address'))
        data.pop('blockchain')

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        _transform_evm_addresses(data=data, ethereum_inquirer=self.ethereum_inquirer)
        return data


class BlockchainAccountsPatchSchema(AsyncQueryArgumentSchema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501
    accounts = fields.List(fields.Nested(BlockchainAccountDataSchema), required=True)

    def __init__(self, ethereum_inquirer: EthereumInquirer):
        super().__init__()
        self.ethereum_inquirer = ethereum_inquirer

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        _validate_blockchain_account_schemas(data, operator.itemgetter('address'))

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        if data['blockchain'].is_bitcoin():
            for idx, account in enumerate(data['accounts']):
                data['accounts'][idx]['address'] = _transform_btc_or_bch_address(
                    ethereum_inquirer=self.ethereum_inquirer,
                    given_address=account['address'],
                    blockchain=data['blockchain'],
                )
        elif data['blockchain'].is_evm_or_evmlike():
            _transform_evm_addresses(data=data, ethereum_inquirer=self.ethereum_inquirer)
        elif data['blockchain'].is_substrate():
            for idx, account in enumerate(data['accounts']):
                data['accounts'][idx]['address'] = _transform_substrate_address(
                    ethereum_inquirer=self.ethereum_inquirer,
                    given_address=account['address'],
                    chain=data['blockchain'],
                )

        return data


class BlockchainAccountsPutSchema(BlockchainAccountsPatchSchema):
    ...


class StringAccountSchema(Schema):
    accounts = NonEmptyList(NonEmptyStringField(), required=True)


class BlockchainTypeAccountsDeleteSchema(ChainTypeSchema, StringAccountSchema):
    """Used to manage accounts in different chains filtering by chain type"""


class BlockchainAccountsDeleteSchema(StringAccountSchema, AsyncQueryArgumentSchema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501

    def __init__(self, ethereum_inquirer: EthereumInquirer):
        super().__init__()
        self.ethereum_inquirer = ethereum_inquirer

    @validates_schema
    def validate_blockchain_accounts_delete_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        _validate_blockchain_account_schemas(data, lambda x: x, for_removal=True)

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        if data['blockchain'].is_bitcoin():
            data['accounts'] = [
                _transform_btc_or_bch_address(self.ethereum_inquirer, x, data['blockchain'])
                for x in data['accounts']
            ]
        if data['blockchain'].is_evm_or_evmlike():
            data['accounts'] = [
                _transform_evm_address(self.ethereum_inquirer, x) for x in data['accounts']
            ]
        if data['blockchain'].is_substrate():
            data['accounts'] = [
                _transform_substrate_address(
                    self.ethereum_inquirer, x, data['blockchain']) for x in data['accounts']
            ]

        return data


class IgnoredAssetsSchema(Schema):
    assets = fields.List(AssetField(expected_type=Asset), required=True)


class ValuationExcludedAssetsSchema(Schema):
    assets = fields.List(AssetField(expected_type=Asset), required=True)

    @validates_schema
    def validate_schema(self, data: dict[str, Any], **_kwargs: Any) -> None:
        """Fiat assets price every other asset, so they can't be excluded from valuation"""
        if len(fiat := [asset.identifier for asset in data['assets'] if asset.is_fiat()]) != 0:
            raise ValidationError(
                message=f'Fiat assets can not be excluded from current valuation: {", ".join(fiat)}',  # noqa: E501
                field_name='assets',
            )


class ValuationExcludedAssetsRemoveSchema(Schema):
    """Plain identifiers, so that an exclusion outliving its deleted asset can still be removed"""
    assets = fields.List(NonEmptyStringField(), required=True)


class IgnoredActionsModifySchema(Schema):
    data = DelimitedOrNormalList(NonEmptyStringField(required=True), required=True)


class AssetsMappingSchema(Schema):
    identifiers = DelimitedOrNormalList(NonEmptyStringField(required=True), required=True)


class AssetsReplaceSchema(Schema):
    source_identifier = NonEmptyStringField(required=True)
    target_asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['source_identifier'].startswith(EVM_CHAIN_DIRECTIVE):
            raise ValidationError(
                message="Can't replace an evm token",
                field_name='source_identifier',
            )

        if data['source_identifier'].lower() == data['target_asset'].identifier.lower():
            raise ValidationError(
                message="Can't merge the same asset to itself",
                field_name='source_identifier',
            )


class QueriedAddressesSchema(Schema):
    module = fields.String(
        required=True,
        validate=webargs.validate.OneOf(choices=list(AVAILABLE_MODULES_MAP.keys())),
    )
    address = EvmAddressField(required=True)


class LidoCsmNodeOperatorSchema(Schema):
    address = EvmAddressField(required=True)
    node_operator_id = fields.Integer(required=True, validate=validate.Range(min=0))
    staking_module = fields.Integer(
        data_key='staking_module_id',
        load_default=LidoCsmStakingModule.CSM.value,
        validate=validate.OneOf([staking_module.value for staking_module in LidoCsmStakingModule]),
    )

    @post_load
    def transform_data(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        data['staking_module'] = LidoCsmStakingModule(data['staking_module'])
        return data


class EvmTransactionsImportSchema(AsyncQueryArgumentSchema):
    evm_chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))
    address = EvmAddressField(required=True)
    files = fields.List(
        FileField(allowed_extensions=('.csv', '.CSV')),
        required=True,
        validate=validate.Length(min=1),
    )


class DataImportPreflightSchema(Schema):
    source = SerializableEnumField(enum_class=DataImportSource, required=True)
    file = FileField(required=True, allowed_extensions=('.csv',))
    location_mappings = LocationMappingsField(load_default=None)


class DataImportSchema(AsyncQueryArgumentSchema):
    source = SerializableEnumField(enum_class=DataImportSource, required=True)
    file = FileField(required=True, allowed_extensions=('.csv',))
    timestamp_format = EmptyAsNoneStringField(load_default=None)
    timezone = TimezoneField(load_default=None)
    location_mappings = LocationMappingsField(load_default=None)

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        if data['timestamp_format'] is None:
            # We need to pop it in order to use default parameters further down the line
            data.pop('timestamp_format')
        if data['timezone'] is None:
            data.pop('timezone')
        if data['location_mappings'] is None:
            data.pop('location_mappings')
        return data


class AssetIconUploadSchema(Schema):
    asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
    file = FileField(required=True, allowed_extensions=ALLOWED_ICON_EXTENSIONS)


class ConnectorAssetMappingsBaseSchema(Schema):
    # exchange connectors are named like the location of their data
    connector = LocationField(limit_to=ALL_SUPPORTED_EXCHANGES, allow_none=True)


class ConnectorAssetMappingsPostSchema(DBPaginationSchema, ConnectorAssetMappingsBaseSchema):
    connector_symbol = EmptyAsNoneStringField(load_default=None)

    @post_load
    def make_connector_asset_mappings_post_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        """Make and return ConnectorAssetMappingsFilterQuery instance. `limit` and `offset` are
        used for pagination, and optional `connector` to filter by connector. If `connector` is
        explicitly passed with `null` value (parsed as None here) then that is used to filter the
        common mappings."""
        filter_query = ConnectorAssetMappingsFilterQuery.make(
            connector='common' if 'connector' in data and data['connector'] is None else data.get('connector'),  # noqa: E501
            limit=data['limit'],
            connector_symbol=data['connector_symbol'],
            offset=data['offset'],
        )
        return {'filter_query': filter_query}


class ConnectorAssetMappingUpdateEntrySchema(ConnectorAssetMappingsBaseSchema):
    asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
    connector_symbol = NonEmptyStringField(required=True)

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> ConnectorAssetMappingUpdateEntry:
        try:
            entry = ConnectorAssetMappingUpdateEntry.deserialize(data)
        except DeserializationError as e:
            raise ValidationError(f'Could not deserialize data: {e!s}') from e

        if entry.connector in (LOCATION_COINBASEPRIME, LOCATION_BINANCEUS, LOCATION_COINBASEPRO):
            replacement = LOCATION_BINANCE if entry.connector == LOCATION_BINANCEUS else LOCATION_COINBASE  # noqa: E501
            raise ValidationError(
                message=f'Mappings for {entry.connector} should use the {replacement} connector.',
                field_name='connector',
            )

        return entry


class ConnectorAssetMappingDeleteEntrySchema(ConnectorAssetMappingsBaseSchema):
    connector_symbol = NonEmptyStringField(required=True)

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> ConnectorAssetMappingDeleteEntry:
        try:
            return ConnectorAssetMappingDeleteEntry.deserialize(data)
        except DeserializationError as e:
            raise ValidationError(f'Could not deserialize data: {e!s}') from e


class ConnectorAssetMappingsUpdateSchema(Schema):
    entries = NonEmptyList(fields.Nested(ConnectorAssetMappingUpdateEntrySchema), required=True)


class ConnectorAssetMappingsDeleteSchema(Schema):
    entries = NonEmptyList(fields.Nested(ConnectorAssetMappingDeleteEntrySchema), required=True)


class ConnectorSymbolEntrySchema(Schema):
    """A connector symbol to resolve. The connector is a plain string since the entry may
    name a connector rotki no longer supports, which must not fail the other entries."""
    connector = NonEmptyStringField(required=True)
    connector_symbol = NonEmptyStringField(required=True)


class ConnectorSymbolsResolveSchema(Schema):
    entries = NonEmptyList(fields.Nested(ConnectorSymbolEntrySchema), required=True)

    @post_load
    def make_entries(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return {'entries': [
            (LocationIdentifier(entry['connector']), entry['connector_symbol'])
            for entry in data['entries']
        ]}


class CounterpartyAssetMappingsBaseSchema(Schema):
    counterparty = EvmCounterpartyField(required=True)

    def __init__(self, chain_aggregator: ChainsAggregator) -> None:
        super().__init__()
        self.declared_fields['counterparty'].set_counterparties(  # type: ignore
            counterparties={x.identifier for x in chain_aggregator.get_all_counterparties()},
        )


class CounterpartyAssetMappingUpdateEntrySchema(CounterpartyAssetMappingsBaseSchema):
    asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)
    counterparty_symbol = NonEmptyStringField(required=True)

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> CounterpartyAssetMappingUpdateEntry:
        try:
            return CounterpartyAssetMappingUpdateEntry.deserialize(data)
        except DeserializationError as e:
            raise ValidationError(f'Could not deserialize data: {e!s}') from e


class CounterpartyAssetMappingsPostSchema(DBPaginationSchema, CounterpartyAssetMappingsBaseSchema):
    counterparty = EvmCounterpartyField(load_default=None)
    counterparty_symbol = EmptyAsNoneStringField(load_default=None)

    @post_load
    def make_counterparty_asset_mappings_post_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = CounterpartyAssetMappingsFilterQuery.make(
            limit=data['limit'],
            offset=data['offset'],
            counterparty=data['counterparty'],
            counterparty_symbol=data['counterparty_symbol'],
        )
        return {'filter_query': filter_query}


class CounterpartyAssetMappingDeleteEntrySchema(CounterpartyAssetMappingsBaseSchema):
    counterparty_symbol = NonEmptyStringField(required=True)

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> CounterpartyAssetMappingDeleteEntry:
        try:
            return CounterpartyAssetMappingDeleteEntry.deserialize(data)
        except DeserializationError as e:
            raise ValidationError(f'Could not deserialize data: {e!s}') from e


def create_counterparty_asset_mappings_schema(
        entry_schema_class: type[CounterpartyAssetMappingDeleteEntrySchema | CounterpartyAssetMappingUpdateEntrySchema],  # noqa: E501
        chain_aggregator: ChainsAggregator,
) -> Any:
    class DynamicCounterpartyAssetMappingsSchema(Schema):
        entries = NonEmptyList(
            fields.Nested(entry_schema_class(chain_aggregator=chain_aggregator)),
            required=True,
        )

    return DynamicCounterpartyAssetMappingsSchema()


class EthStakingCommonFilterSchema(Schema):
    """Schema for querying ethereum staking common filters"""
    addresses = DelimitedOrNormalList(EvmAddressField, load_default=None)
    validator_indices = DelimitedOrNormalList(fields.Integer(), load_default=None)
    status = StrEnumField(
        enum_class=PerformanceStatusFilter,
        load_default=PerformanceStatusFilter.ALL,
    )

    def __init__(self, dbhandler: DBHandler) -> None:
        super().__init__()
        self.database = dbhandler

    def get_filtered_indices(
            self,
            addresses: list[ChecksumEvmAddress] | None,
            given_indices: list[int] | None,
            status: PerformanceStatusFilter,
    ) -> set[int] | None:
        """Filter the indices of the validators to forward only validator indices
        further in the code. This is used only by validators endpoint and daily stats endpoint.

        The performance endpoint does not call this and does this logic inside the
        performance calculation since it's needed for the cache.

        What's more it's important to note that status Pending would only count from
        the moment they are seen by the beacon chain as that's when a validator index exists.
        """
        with self.database.conn.read_ctx() as cursor:
            all_validators = {x[0] for x in cursor.execute('SELECT validator_index FROM eth2_validators')}  # noqa: E501

        validator_indices, associated_indices, status_indices = all_validators, all_validators, all_validators  # noqa: E501
        no_filter = True
        if given_indices:
            validator_indices = set(given_indices)
            no_filter = False

        dbeth2 = DBEth2(self.database)
        if addresses:
            with self.database.conn.read_ctx() as cursor:
                associated_indices = dbeth2.get_associated_with_addresses_validator_indices(
                    cursor=cursor,
                    addresses=addresses,
                )
            no_filter = False

        if status != PerformanceStatusFilter.ALL:
            with self.database.conn.read_ctx() as cursor:
                if status == PerformanceStatusFilter.ACTIVE:
                    status_indices = dbeth2.get_active_validator_indices(cursor)
                elif status == PerformanceStatusFilter.CONSOLIDATED:
                    status_indices = set(dbeth2.get_consolidated_validators(cursor))
                else:  # can only be EXITED
                    status_indices = dbeth2.get_exited_validator_indices(
                        cursor=cursor,
                        validator_indices=validator_indices,
                    )

            no_filter = False

        return None if no_filter else validator_indices & associated_indices & status_indices


class ExchangeRatesSchema(AsyncQueryArgumentSchema):
    currencies = DelimitedOrNormalList(
        MaybeAssetField(expected_type=AssetWithOracles),
        required=True,
    )


class WatcherSchema(Schema):
    type = NonEmptyStringField(required=True)
    args = fields.Dict(required=True)


class WatchersAddSchema(Schema):
    """The schema for adding a watcher.

    No validation here since it happens server side and no need to duplicate code
    TODO: When we have common libraries perhaps do validation here too to
    avoid potential server roundtrip for nothing
    """
    watchers = fields.List(fields.Nested(WatcherSchema), required=True)


class WatcherForEditingSchema(WatcherSchema):
    identifier = NonEmptyStringField(required=True)


class WatchersEditSchema(WatchersAddSchema):
    """The schema for editing a watcher.

    No validation here since it happens server side and no need to duplicate code
    TODO: When we have common libraries perhaps do validation here too to
    avoid potential server roundtrip for nothing
    """
    watchers = fields.List(fields.Nested(WatcherForEditingSchema), required=True)


class WatchersDeleteSchema(Schema):
    """The schema for deleting watchers.

    No validation here since it happens server side and no need to duplicate code
    TODO: When we have common libraries perhaps do validation here too to
    avoid potential server roundtrip for nothing
    """
    watchers = fields.List(NonEmptyStringField(required=True), required=True)


class SingleAssetIdentifierSchema(Schema):
    asset = AssetField(required=True, expected_type=Asset, form_with_incomplete_data=True)


class SingleAssetWithOraclesIdentifierSchema(Schema):
    asset = AssetField(
        required=True,
        expected_type=AssetWithOracles,
        form_with_incomplete_data=True,
    )


class CurrentAssetsPriceSchema(AsyncQueryArgumentSchema):
    assets = DelimitedOrNormalList(
        AssetField(expected_type=AssetWithNameAndType, required=True),
        required=True,
        validate=webargs.validate.Length(min=1),
    )
    target_asset = AssetField(expected_type=Asset, required=True)
    ignore_cache = fields.Boolean(load_default=False)


class HistoricalAssetsPriceSchema(AsyncQueryArgumentSchema):
    assets_timestamp = fields.List(
        fields.Tuple(
            tuple_fields=(
                fields.String(required=True),
                TimestampUntilNowField(required=True),
            ),
            required=True,
        ),
        required=True,
        validate=webargs.validate.Length(min=1),
    )
    only_cache_period = fields.Integer(
        load_default=None,
        validate=webargs.validate.Range(min=1, error='Cache period must be a positive integer'),
    )
    same_day = fields.Boolean(load_default=False)
    target_asset = AssetField(expected_type=Asset, required=True)

    @post_load
    def resolve_assets(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        """Daily cache reads may include assets removed since the balances were recorded."""
        pairs = data['assets_timestamp']
        if data['only_cache_period'] is not None and data['same_day']:
            identifiers = {identifier: unquote(identifier) for identifier, _ in pairs}
            normalized, _ = AssetResolver.bulk_check_existence(set(identifiers.values()))
            assets = {
                identifier: Asset(asset_id)
                for identifier, raw in identifiers.items()
                if (asset_id := normalized.get(raw)) is not None
            }
        else:
            field = AssetField(expected_type=Asset)
            try:
                assets = {identifier: field.deserialize(identifier) for identifier, _ in pairs}
            except ValidationError as e:
                raise ValidationError(e.messages, field_name='assets_timestamp') from e

        data['assets_timestamp'] = [
            (assets[identifier], ts) for identifier, ts in pairs if identifier in assets
        ]
        return data


class AssetUpdatesRequestSchema(AsyncQueryArgumentSchema):
    up_to_version = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=0,
            error='Asset update target version should be >= 0',
        ),
        load_default=None,
    )
    conflicts = AssetConflictsField(load_default=None)


class AssetResetRequestSchema(AsyncQueryArgumentSchema):
    reset = NonEmptyStringField(required=True)
    ignore_warnings = fields.Boolean(load_default=False)


class NamedEthereumModuleDataSchema(Schema):
    module_name = fields.String(
        validate=webargs.validate.OneOf(choices=list(typing.get_args(ModuleName) + typing.get_args(OnlyPurgeableModuleName))),  # noqa: E501
    )


class NamedOracleCacheSchema(Schema):
    oracle = HistoricalPriceOracleField(required=True)
    from_asset = AssetField(expected_type=AssetWithOracles, required=True)
    to_asset = AssetField(expected_type=AssetWithOracles, required=True)


class NamedOracleCacheCreateSchema(AsyncQueryArgumentSchema, NamedOracleCacheSchema):
    purge_old = fields.Boolean(load_default=False)


class NamedOracleCacheGetSchema(AsyncQueryArgumentSchema):
    oracle = HistoricalPriceOracleField(required=True)


class ERC20InfoSchema(AsyncQueryArgumentSchema):
    address = EvmAddressField(required=True)
    evm_chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))


class ManualPriceSchema(Schema):
    from_asset = AssetField(expected_type=Asset, required=True)
    to_asset = AssetField(expected_type=Asset, required=True)
    price = PriceField(required=True)

    @validates_schema
    def validate_manual_price_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['from_asset'] == data['to_asset']:
            raise ValidationError(
                message='The from and to assets must be different',
                field_name='from_asset',
            )


class TimedManualPriceSchema(ManualPriceSchema):
    timestamp = TimestampUntilNowField(required=True)


class TimedHistoricalPriceSchema(TimedManualPriceSchema):
    source_type = HistoricalPriceOracleField(required=True)


class SnapshotTimestampQuerySchema(Schema):
    timestamp = TimestampField(required=True)


class ManualPriceRegisteredSchema(Schema):
    from_asset = AssetField(expected_type=Asset, load_default=None)
    to_asset = AssetField(expected_type=Asset, load_default=None)


class ManualPriceDeleteSchema(Schema):
    from_asset = AssetField(expected_type=Asset, required=True)
    to_asset = AssetField(expected_type=Asset, required=True)
    timestamp = TimestampField(required=True)


class HistoricalPriceDeleteSchema(ManualPriceDeleteSchema):
    source_type = HistoricalPriceOracleField(required=True)


class SingleFileSchema(Schema):
    file = FileField(required=True)


class FileListSchema(Schema):
    files = fields.List(FileField(), required=True)


class Eth2ValidatorSchema(Schema):
    validator_index = fields.Integer(
        load_default=None,
        validate=webargs.validate.Range(
            min=0,
            error='Validator index must be an integer >= 0',
        ),
    )
    public_key = EmptyAsNoneStringField(load_default=None)
    ownership_percentage = FloatingPercentageField(load_default=ONE)

    @validates_schema
    def validate_eth2_validator_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        validator_index = data.get('validator_index')
        public_key = data.get('public_key')
        if validator_index is None and public_key is None:
            raise ValidationError(
                'Need to provide either a validator index or a public key for an eth2 validator',
            )

        if public_key is not None:
            try:
                pubkey_bytes = hexstring_to_bytes(public_key)
            except DeserializationError as e:
                raise ValidationError(f'The given eth2 public key {public_key} is not valid hex') from e  # noqa: E501

            bytes_length = len(pubkey_bytes)
            if bytes_length != 48:
                raise ValidationError(
                    f'The given eth2 public key {public_key} has {bytes_length} '
                    f'bytes. Expected 48.',
                )

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        public_key = data.get('public_key')
        if public_key is not None and not public_key.startswith('0x'):
            # since we started storing eth2 pubkey with '0x' in eth2_deposits let's keep the format
            data['public_key'] = '0x' + public_key

        return data


class Eth2ValidatorPutSchema(AsyncQueryArgumentSchema, Eth2ValidatorSchema):
    ...


class Eth2ValidatorDeleteSchema(Schema):
    validators = DelimitedOrNormalList(fields.Integer(
        strict=True,
        validate=webargs.validate.Range(
            min=0,
            error='Validator index must be an integer >= 0',
        ),
    ), required=True)


class Eth2ValidatorPatchSchema(Schema):
    validator_index = fields.Integer(
        validate=webargs.validate.Range(
            min=0,
            error='Validator index must be an integer >= 0',
        ),
        required=True,
    )
    ownership_percentage = FloatingPercentageField(required=True)


class Eth2ValidatorsGetSchema(EthStakingCommonFilterSchema, AsyncIgnoreCacheQueryArgumentSchema):

    @post_load
    def make_eth_validators_get_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        validator_indices = self.get_filtered_indices(
            addresses=data['addresses'],
            given_indices=data['validator_indices'],
            status=data['status'],
        )
        return {
            'async_query': data['async_query'],
            'ignore_cache': data['ignore_cache'],
            'validator_indices': validator_indices,
        }


class Eth2StakingEventsDecodingSchema(AsyncQueryArgumentSchema):

    def __init__(self, database: DBHandler) -> None:
        super().__init__()
        self.database = database

    block_numbers = fields.List(
        fields.Integer(),
        validate=validate.Length(min=1),
        load_default=None,
    )

    @validates_schema
    def validate_schema(self, data: dict[str, Any], **_kwargs: Any) -> None:
        """Ensure the specified block numbers exist."""
        if len(block_numbers := data.get('block_numbers', [])) > 0:
            with self.database.conn.read_ctx() as cursor:
                if (block_count := len(block_numbers)) != cursor.execute(
                    'SELECT COUNT(DISTINCT is_exit_or_blocknumber) FROM eth_staking_events_info '
                    f"WHERE is_exit_or_blocknumber IN ({','.join(['?'] * block_count)});",
                    block_numbers,
                ).fetchone()[0]:
                    raise ValidationError(
                        message='Some of the specified block numbers do not exist in the db',
                        field_name='block_numbers',
                    )


class StatisticsNetValueSchema(Schema):
    include_nfts = fields.Boolean(load_default=True)


class BinanceMarketsSchema(Schema):
    location = LocationField(
        limit_to=(LOCATION_BINANCEUS, LOCATION_BINANCE),
        load_default=LOCATION_BINANCE,
    )


class AppInfoSchema(Schema):
    check_for_updates = fields.Boolean(load_default=False)


class HistoryEventsDeletionSchema(HistoryEventFilterSchema):
    """Schema for deleting history events.

    Uses the same filter parameters as HistoryEventFilterSchema (including identifiers).
    All provided filters are combined (intersection) to determine which events to delete.
    At least one filter parameter must be provided to prevent accidental mass deletion.
    """
    EXCLUDE_UNTRACKED_WITHDRAWALS: ClassVar[bool] = False  # we should be able to delete withdrawals of untracked addresses  # noqa: E501
    force_delete = fields.Boolean(load_default=False)
    exclude_ignored_assets = fields.Boolean(load_default=False)  # we should be able to delete events with ignored assets  # noqa: E501
    inclusive_end_second = fields.Boolean(load_default=False)

    # Fields that are not considered filters for deletion validation
    _NON_FILTER_FIELDS: Final = frozenset((
        'force_delete',  # deletion flag, not a filter
        'exclude_ignored_assets',  # display preference, not a filter
        'inclusive_end_second',  # only widens to_timestamp, not a filter by itself
        'location_scope',  # only widens the location filter, not a filter by itself
    ))

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        return {
            'force_delete': data['force_delete'],
            'requested_identifiers': data['identifiers'],
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._explicitly_provided_fields: set[str] = set()

    @pre_load
    def save_input_fields_for_validation(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        self._explicitly_provided_fields = set(data)
        return data

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """Override parent's timestamp validation since timestamps are optional for deletion."""
        if data['from_timestamp'] is not None and data['to_timestamp'] is not None:
            super().validate_schema(data, **_kwargs)

    @validates_schema
    def validate_deletion_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if not any(
            field_name not in self._NON_FILTER_FIELDS
            for field_name in self._explicitly_provided_fields
        ):
            raise ValidationError(
                message='Either identifiers or filter parameters must be provided',
                field_name='identifiers',
            )


class CsvImportedEventsSchema(Schema):
    location = LocationField(load_default=None)


class AssetsExportingSchema(AsyncQueryArgumentSchema):
    destination = DirectoryField(load_default=None)


class AssetsImportingFromFormSchema(AsyncQueryArgumentSchema):
    file = FileField(allowed_extensions=['.zip', '.json'], required=True)


class ReverseEnsSchema(AsyncIgnoreCacheQueryArgumentSchema):
    ethereum_addresses = NonEmptyList(EvmAddressField(), required=True)


class ResolveEnsSchema(AsyncIgnoreCacheQueryArgumentSchema):
    name = NonEmptyStringField(required=True, validate=validate_predicate(is_valid_ens_name))


class OptionalAddressesListSchema(Schema):
    addresses = fields.List(EvmAddressField(required=True), load_default=None)


class AddressWithOptionalBlockchainSchema(Schema):
    address = NonEmptyStringField(required=True)
    blockchain = BlockchainField(load_default=None)

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> OptionalChainAddress:
        if (
            data['blockchain'] is not None and
            cast('SupportedBlockchain', data['blockchain']).get_chain_type() == ChainType.EVM
        ):
            try:
                address = deserialize_evm_address(data['address'])
            except DeserializationError as e:
                raise ValidationError(
                    f'Given value {data["address"]} is not a valid {data["blockchain"]} address',
                    field_name='address',
                ) from e
        elif data['blockchain'] is None and is_hexstr(data['address']):
            try:  # if the address looks like an EVM address try to checksum it
                address = deserialize_evm_address(data['address'])
            except DeserializationError:
                address = data['address']
        else:
            address = data['address']

        try:
            AddressbookEntry.check_chain_ecosystem(address)
        except AddressNotSupported as e:
            raise ValidationError(
                'Given address is from an unsupported ecosystem',
                field_name='address',
            ) from e

        return OptionalChainAddress(
            address=address,
            blockchain=data['blockchain'],
        )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """
        Check that bitcoin and polkadot addresses are correct when the blockchain
        param is provided. EVM chains are checked in the post_load logic where we checksum
        the address if it is not.
        """
        if data['blockchain'] is None:
            return

        blockchain = cast('SupportedBlockchain', data['blockchain'])
        if (
            is_valid_bitcoin_address(chain=blockchain, value=data['address']) is False
        ) or (
            blockchain.get_chain_type() == ChainType.SUBSTRATE and
            is_valid_substrate_address(chain=blockchain, value=data['address']) is False  # type: ignore  # expects polkadot or kusama
        ):
            raise ValidationError(
                f'Given value {data["address"]} is not a {blockchain} address',
                field_name='address',
            )


class OptionalAddressesWithBlockchainsListSchema(Schema):
    addresses = fields.List(fields.Nested(AddressWithOptionalBlockchainSchema), load_default=None)


class BaseAddressbookSchema(Schema):
    book_type = SerializableEnumField(enum_class=AddressbookType, required=True)


class AddressbookAddressesSchema(
    BaseAddressbookSchema,
):
    addresses = NonEmptyList(fields.Nested(AddressWithOptionalBlockchainSchema), required=True)


class QueryAddressbookSchema(
    BaseAddressbookSchema,
    OptionalAddressesWithBlockchainsListSchema,
    DBPaginationSchema,
    DBOrderBySchema,
):
    """Schema for querying addressbook entries"""
    name_substring = EmptyAsNoneStringField(load_default=None)
    blockchain = BlockchainField(load_default=None)
    strict_blockchain = fields.Boolean(load_default=True)

    @post_load
    def make_get_addressbook_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            'filter_query': AddressbookFilterQuery.make(
                limit=data['limit'],
                offset=data['offset'],
                blockchain=data['blockchain'],
                strict_blockchain=data['strict_blockchain'],
                substring_search=data['name_substring'],
                optional_chain_addresses=data['addresses'],
                order_by_rules=create_order_by_rules_list(data=data),
            ),
            'book_type': data['book_type'],
        }


class AddressbookEntrySchema(AddressWithOptionalBlockchainSchema):
    name = fields.String(required=True)  # empty string triggers the logic to delete the entry

    @post_load()
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> Any:
        optional_chain_addresses = super().transform_data(data)
        return AddressbookEntry(
            address=optional_chain_addresses.address,
            name=data['name'],
            blockchain=optional_chain_addresses.blockchain,
        )


class AddressbookUpdateSchema(BaseAddressbookSchema):
    entries = NonEmptyList(fields.Nested(AddressbookEntrySchema), required=True)


class AddressbookInsertSchema(AddressbookUpdateSchema):
    update_existing = fields.Boolean(load_default=False)


class SnapshotImportingSchema(Schema):
    balances_snapshot_file = FileField(allowed_extensions=['.csv'], required=True)
    location_data_snapshot_file = FileField(allowed_extensions=['.csv'], required=True)


class SnapshotQuerySchema(SnapshotTimestampQuerySchema):
    action = fields.String(
        validate=webargs.validate.OneOf(choices=('export', 'download')),
        load_default=None,
    )
    path = DirectoryField(load_default=None)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        path = data.get('path')
        action = data.get('action')
        if action == 'export' and path is None:
            raise ValidationError(
                message='A path has to be provided when action is export',
                field_name='action',
            )


class BalanceSnapshotSchema(Schema):
    timestamp = TimestampField(required=True)
    category = SerializableEnumField(enum_class=BalanceType, required=True)
    asset_identifier = AssetField(
        expected_type=Asset,
        required=True,
        form_with_incomplete_data=True,
    )
    amount = AmountField(required=True)
    usd_value = AmountField(required=True)

    @post_load
    def make_balance(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> DBAssetBalance:
        return DBAssetBalance(
            category=data['category'],
            time=data['timestamp'],
            asset=data['asset_identifier'],
            amount=data['amount'],
            usd_value=data['usd_value'],
        )


class LocationCreateSchema(Schema):
    name = NonEmptyStringField(required=True)
    parent_identifier = LocationField(required=True)
    icon = LocationIconField(load_default=None)


class LocationIdentifierSchema(Schema):
    identifier = LocationField(required=True)


class LocationEditSchema(LocationIdentifierSchema):
    name = NonEmptyStringField(load_default=None)
    parent_identifier = LocationField(load_default=None)
    # absent keeps the icon, null removes it
    icon = LocationIconField(load_default=..., allow_none=True)
    is_active = fields.Boolean(load_default=None)
    dry_run = fields.Boolean(load_default=False)


class LocationAliasDeleteSchema(Schema):
    alias = NonEmptyStringField(required=True)


class LocationAliasSchema(LocationAliasDeleteSchema):
    location_identifier = LocationField(required=True)


class LocationImageUploadSchema(LocationIdentifierSchema):
    file = FileField(required=True, allowed_extensions=ALLOWED_ICON_EXTENSIONS)


class LocationDataSnapshotSchema(Schema):
    timestamp = TimestampField(required=True)
    location = LocationField(required=True)
    usd_value = AmountField(required=True)

    @post_load
    def make_location_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> LocationData:
        return LocationData(
            time=data['timestamp'],
            location=data['location'],
            usd_value=str(data['usd_value']),
        )


class SnapshotEditingSchema(Schema):
    timestamp = TimestampField(required=True)
    balances_snapshot = fields.List(
        fields.Nested(BalanceSnapshotSchema),
        required=True,
        validate=webargs.validate.Length(min=1),
    )
    location_data_snapshot = fields.List(
        fields.Nested(LocationDataSnapshotSchema),
        required=True,
        validate=webargs.validate.Length(min=1),
    )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if not data['timestamp'] == data['balances_snapshot'][0].time == data['location_data_snapshot'][0].time:  # noqa: E501
            raise ValidationError(
                f'timestamp provided {data["timestamp"]} is not the same as the '
                f'one for the entries provided.',
            )


class RpcNodeSchema(Schema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501


class ConnectToRPCNodes(RpcNodeSchema):
    identifier = fields.Integer(load_default=None)


class RpcAddNodeSchema(Schema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501
    name = fields.String(
        required=True,
        validate=webargs.validate.Length(
            min=1,
            error="Name can't be empty",
        ),
    )
    endpoint = NonEmptyStringField(required=True)
    owned = fields.Boolean(load_default=False)
    weight = FloatingPercentageField(required=True)
    active = fields.Boolean(load_default=False)


class RpcNodeEditSchema(RpcAddNodeSchema):
    def __init__(self, dbhandler: DBHandler) -> None:
        super().__init__()
        self.dbhandler = dbhandler

    name = fields.String(
        required=True,
        validate=webargs.validate.Length(
            min=1,
            error="Name can't be empty",
        ),
    )
    identifier = fields.Integer(required=True)


class RpcNodeListDeleteSchema(Schema):
    blockchain = BlockchainField(required=True, exclude_types=(SupportedBlockchain.ETHEREUM_BEACONCHAIN,))  # noqa: E501
    identifier = fields.Integer(required=True)

    def __init__(self, dbhandler: DBHandler) -> None:
        super().__init__()
        self.dbhandler = dbhandler


class DetectUniswapV3PositionsSchema(AsyncQueryArgumentSchema):
    address = EvmAddressField(required=True)
    blockchain = BlockchainField(
        required=True,
        allow_only=[chain.to_blockchain() for chain in UNISWAP_V3_NFT_MANAGER_ADDRESSES],
    )


class DetectTokensSchema(
    AsyncQueryArgumentSchema,
    OnlyCacheQuerySchema,
    OptionalAddressesListSchema,
):
    blockchain = BlockchainField(required=True, exclude_types=list(NON_EVM_CHAINS))


class UserNotesPutSchema(Schema):
    title = NonEmptyStringField(required=True)
    content = NonEmptyStringField(required=True)  # frontend requires a non empty description
    location = fields.String(required=True)
    is_pinned = fields.Boolean(required=True)


class UserNotesPatchSchema(UserNotesPutSchema, IntegerIdentifierSchema):
    last_update_timestamp = TimestampField(required=True)

    @post_load
    def make_user_note(self, data: dict[str, Any], **_kwargs: Any) -> dict[str, UserNote]:
        return {'user_note': UserNote.deserialize(data)}


class UserNotesGetSchema(TimestampRangeSchema, DBPaginationSchema, DBOrderBySchema):
    title_substring = EmptyAsNoneStringField(load_default=None)
    location = EmptyAsNoneStringField(load_default=None)

    @post_load
    def make_user_notes_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = UserNotesFilterQuery.make(
            order_by_rules=create_order_by_rules_list(
                data,
                default_order_by_fields=['last_update_timestamp'],
                default_ascending=[False],
            ),
            limit=data['limit'],
            offset=data['offset'],
            from_ts=data['from_timestamp'],
            to_ts=data['to_timestamp'],
            location=data['location'],
            substring_search=data['title_substring'],
        )
        return {
            'filter_query': filter_query,
        }


class CustomAssetsQuerySchema(DBPaginationSchema, DBOrderBySchema):
    name = EmptyAsNoneStringField(load_default=None)
    identifier = EmptyAsNoneStringField(load_default=None)
    custom_asset_type = EmptyAsNoneStringField(load_default=None)

    @post_load
    def make_custom_assets_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = CustomAssetsFilterQuery.make(
            limit=data['limit'],
            offset=data['offset'],
            order_by_rules=create_order_by_rules_list(
                data=data,
                default_order_by_fields=['name'],
                is_ascending_by_default=True,
            ),
            name=data['name'],
            identifier=data['identifier'],
            custom_asset_type=data['custom_asset_type'],
        )
        return {'filter_query': filter_query}


class NFTMetadataRetrySchema(AsyncQueryArgumentSchema, StringIdentifierSchema):
    pass


class NFTLpFilterSchema(Schema):
    lps_handling = SerializableEnumField(
        enum_class=NftLpHandling,
        load_default=NftLpHandling.ALL_NFTS,
    )


class NFTFilterQuerySchema(
        NFTLpFilterSchema,
        AsyncIgnoreCacheQueryArgumentSchema,
        DBPaginationSchema,
        DBOrderBySchema,
):
    owner_addresses = fields.List(EvmAddressField(required=True), load_default=None)
    name = EmptyAsNoneStringField(load_default=None)
    collection_name = EmptyAsNoneStringField(load_default=None)
    ignored_assets_handling = SerializableEnumField(enum_class=IgnoredAssetsHandling, load_default=IgnoredAssetsHandling.NONE)  # noqa: E501

    def __init__(self, chains_aggregator: ChainsAggregator) -> None:
        super().__init__()
        self.chains_aggregator = chains_aggregator
        self.db = chains_aggregator.database

    @post_load
    def make_nft_filter_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        owner_addresses = self.chains_aggregator.queried_addresses_for_module('nfts') if data['owner_addresses'] is None else data['owner_addresses']  # noqa: E501
        # frontend sorts by 'price' (main currency value returned in api response) but db column is 'usd_price'  # noqa: E501
        if (order_by_rules := create_order_by_rules_list(
            data=data,
            default_order_by_fields=['name'],
        )) is not None:
            order_by_rules = [(column if column != 'price' else 'usd_price', order) for column, order in order_by_rules]  # noqa: E501

        filter_query = NFTFilterQuery.make(
            order_by_rules=order_by_rules,
            limit=data['limit'],
            offset=data['offset'],
            owner_addresses=owner_addresses,
            name=data['name'],
            collection_name=data['collection_name'],
            ignored_assets_handling=data['ignored_assets_handling'],
            lps_handling=data['lps_handling'],
        )
        return {
            'async_query': data['async_query'],
            'ignore_cache': data['ignore_cache'],
            'filter_query': filter_query,
        }


class EventDetailsQuerySchema(Schema):
    identifier = fields.Integer(required=True)


class EvmTransactionLookupSchema(AsyncQueryArgumentSchema):
    tx_hash = EVMTransactionHashField(required=True)
    evm_chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))
    related_address = EvmAddressField(required=True)

    def __init__(self, db: DBHandler) -> None:
        super().__init__()
        self.db = db

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        with self.db.conn.read_ctx() as cursor:
            tracked_addresses = self.db.get_single_blockchain_addresses(
                cursor=cursor,
                blockchain=data['evm_chain'].to_blockchain(),
            )

        if (related_address := data['related_address']) not in tracked_addresses:
            raise ValidationError(
                message=f'The address {related_address} is not tracked on {data["evm_chain"].to_name()} in rotki',  # noqa: E501
                field_name='related_address',
            )


class TransactionReferenceAdditionSchema(AsyncQueryArgumentSchema):
    blockchain = BlockchainField(
        required=True,
        validate=validate.OneOf(
            choices=CHAINS_WITH_TRANSACTION_DECODERS,
            error='rotki does not support transactions for {input}',
        ),
    )
    tx_ref = NonEmptyStringField(required=True)
    associated_address = NonEmptyStringField(required=True)

    def __init__(self, db: DBHandler) -> None:
        super().__init__()
        self.db = db

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """This validation does the following:
        - Checks that the `tx_ref` is not present in the db for the specified `blockchain`.
        - Checks that the `associated_address` is tracked by rotki.
        """
        blockchain = data['blockchain']
        with self.db.conn.read_ctx() as cursor:
            if blockchain in EVM_CHAINS_WITH_TRANSACTIONS:
                data['tx_ref'] = EVMTransactionHashField.deserialize_string_value(data['tx_ref'])
                data['associated_address'] = deserialize_evm_address(data['associated_address'])
                tx_count = cursor.execute(
                    'SELECT COUNT(*) FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
                    (data['tx_ref'], blockchain.to_chain_id().serialize_for_db()),
                ).fetchone()[0]
            else:  # can only be solana due to schema validation
                data['tx_ref'] = SolanaSignatureField.deserialize_string_value(data['tx_ref'])
                data['associated_address'] = deserialize_solana_address(data['associated_address'])
                tx_count = cursor.execute(
                    'SELECT COUNT(*) FROM solana_transactions WHERE signature=?',
                    (data['tx_ref'].to_bytes(),),
                ).fetchone()[0]

            if tx_count > 0:
                raise ValidationError(
                    message=f'tx_ref {data["tx_ref"]} for {blockchain.serialize()} already present in the database',  # noqa: E501
                    field_name='tx_ref',
                )

            if not self.db.is_blockchain_account_tracked(
                cursor=cursor,
                blockchain=blockchain,
                account=(associated_address := data['associated_address']),
            ):
                raise ValidationError(
                    message=f'address {associated_address} provided is not tracked by rotki for {blockchain.serialize()}',  # noqa: E501
                    field_name='associated_address',
                )


class BinanceSavingsSchema(BaseStakingQuerySchema):
    location = LocationField(
        required=True,
        limit_to=(LOCATION_BINANCE, LOCATION_BINANCEUS),
    )

    @post_load
    def make_binance_savings_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        location = data['location']
        query_dict = self._make_query(
            location=location,
            data=data,
            event_types=[HistoryEventType.RECEIVE],
            query_event_subtypes=[HistoryEventSubType.REWARD],
            value_event_subtypes=[HistoryEventSubType.REWARD],
            exclude_event_subtypes=None,
        )
        query_dict.update({'location': location})
        return query_dict


class EnsAvatarsSchema(Schema):
    ens_name = NonEmptyStringField(required=True, validate=validate_predicate(is_valid_ens_name))


class NftImagesSchema(Schema):
    file_name = NonEmptyStringField(required=True, validate=validate_predicate(
        lambda x: STORED_IMAGE_RE.fullmatch(x) is not None,
    ))


class ClearCacheSchema(Schema):
    cache_type = fields.String(
        required=True,
        validate=[validate.OneOf({'icons', 'avatars'})],
    )

    class Meta:
        # this is to allow further validation depending on cache_type
        unknown = marshmallow.EXCLUDE


class ClearIconsCacheSchema(Schema):
    entries = fields.List(
        AssetField(
            required=True,
            expected_type=Asset,
            form_with_incomplete_data=True,
        ),
        load_default=None,
    )


class ClearAvatarsCacheSchema(Schema):
    entries = fields.List(
        NonEmptyStringField(required=True, validate=validate_predicate(is_valid_ens_name)),
        load_default=None,
    )


class Eth2StakePerformanceSchema(
        EthStakingCommonFilterSchema,
        TimestampRangeSchema,
        AsyncIgnoreCacheQueryArgumentSchema,
        DBPaginationSchema,
):
    """Schema for querying ethereum staking performance"""

    @post_load
    def make_staking_performance_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        """Just give defaults for limit and offset. Other api calls don't give defaults
        as they are checked inside the filters and skip filter creation. In this API
        call we do pagination outside the DB so this is needed."""
        if data['limit'] is None:
            data['limit'] = 10
        if data['offset'] is None:
            data['offset'] = 0

        if data['validator_indices'] is not None:
            data['validator_indices'] = set(data['validator_indices'])

        return data


class SkippedExternalEventsExportSchema(Schema):
    directory_path = DirectoryField(load_default=None)


class ExportHistoryEventSchema(HistoryEventSchema, AsyncQueryArgumentSchema):
    """Schema for querying history events"""
    directory_path = DirectoryField(required=True)
    match_exact_events = fields.Boolean(load_default=False)

    def generate_fields_post_validation(self, data: dict[str, Any]) -> dict[str, Any]:
        extra_fields = {'match_exact_events': data['match_exact_events']}
        if (directory_path := data.get('directory_path')) is not None:
            extra_fields['directory_path'] = directory_path
        if (async_query := data.get('async_query')) is not None:
            extra_fields['async_query'] = async_query

        return extra_fields


class ExportHistoryDownloadSchema(Schema):
    """Schema for downloading history events CSVs."""
    file_path = NonEmptyStringField(required=True)


class UserAssetsExportDownloadSchema(Schema):
    """Schema for downloading exported user assets."""
    file_path = NonEmptyStringField(required=True)


class ChainIDField(fields.Field):
    """Numeric chain ID for an EVM chain with transaction history."""
    _chains: ClassVar = {str(chain.value): chain for chain in EVM_CHAIN_IDS_WITH_TRANSACTIONS}

    def _deserialize(
            self,
            value: Any,
            attr: str | None,
            data: Mapping[str, Any] | None,
            **kwargs: Any,
    ) -> ChainID:
        if not isinstance(value, str | int) or (chain := self._chains.get(str(value))) is None:
            raise ValidationError('Unsupported EVM chain ID')

        return chain


class LiquidityPoolsQuerySchema(Schema):
    chain_id = ChainIDField(load_default=None)


class LiquidityPoolSchema(Schema):
    chain_id = ChainIDField(required=True)
    address = EvmAddressField(required=True)


class AddLiquidityPoolSchema(LiquidityPoolSchema):
    label = fields.String(load_default=None)
    lp_token_address = EvmAddressField(load_default=None)


class AccountingRuleIdSchema(Schema):
    event_type = SerializableEnumField(enum_class=HistoryEventType, required=True)
    event_subtype = SerializableEnumField(enum_class=HistoryEventSubType, required=True)
    counterparty = EmptyAsNoneStringField(required=False, load_default=None)
    event_ids = DelimitedOrNormalList(fields.Integer(
        required=False,
        load_default=None,
        strict=True,
        validate=webargs.validate.Range(min=0),
    ), load_default=None)

    def __init__(self, database: DBHandler) -> None:
        super().__init__()
        self.database = database

    @validates_schema
    def validate_event_fields(self, data: dict[str, Any], **kwargs: Any) -> None:  # pylint: disable=unused-argument
        """Validate that event_id exist in database and have matching event type and subtype.
        May raise:
            - ValidationError if event doesn't exist or has mismatching type/subtype.
        """
        if (event_ids := data['event_ids']) is None:
            return

        event_type = data['event_type'].serialize()
        event_subtype = data['event_subtype'].serialize()

        with self.database.conn.read_ctx() as cursor:
            found_ids: set[int] = set()
            for chunk, placeholders in get_query_chunks(event_ids):
                result = cursor.execute(
                    f'SELECT identifier FROM history_events WHERE identifier IN ({placeholders}) AND type = ? AND subtype = ?',  # noqa: E501
                    (*chunk, event_type, event_subtype),
                ).fetchall()
                found_ids.update(row[0] for row in result)

            if len(found_ids) != len(event_ids):
                invalid_ids = set(event_ids) - found_ids
                raise ValidationError(
                    f'Event identifiers {invalid_ids} are nonexistent or do '
                    f'not match the specified event type/subtype combination.',
                )


class LinkedAccountingSetting(Schema):
    """
    For some accounting rules properties we allow to link its value to an accounting settings.
    Value will be the value (true or false) given to the property by default and linked_setting
    if provided will be the name of the setting from which the rule's property will take its value
    """
    value = fields.Boolean(required=True)
    linked_setting = fields.String(
        validate=webargs.validate.OneOf(choices=get_args(LINKABLE_ACCOUNTING_SETTINGS_NAME)),
        load_default=None,
    )


class CreateAccountingRuleSchema(AccountingRuleIdSchema):
    taxable = fields.Nested(LinkedAccountingSetting)
    count_entire_amount_spend = fields.Nested(LinkedAccountingSetting)
    count_cost_basis_pnl = fields.Nested(LinkedAccountingSetting)
    accounting_treatment = SerializableEnumField(enum_class=TxAccountingTreatment, required=False, load_default=None)  # noqa: E501

    def _create_settings(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        rule = BaseEventSettings(
            taxable=data['taxable']['value'],
            count_entire_amount_spend=data['count_entire_amount_spend']['value'],
            count_cost_basis_pnl=data['count_cost_basis_pnl']['value'],
            accounting_treatment=data['accounting_treatment'],
        )
        links = {
            key: data[key]['linked_setting']
            for key in get_args(LINKABLE_ACCOUNTING_PROPERTIES)
            if data[key]['linked_setting'] is not None
        }
        return {
            'rule': rule,
            'event_ids': data['event_ids'],
            'event_type': data['event_type'],
            'event_subtype': data['event_subtype'],
            'counterparty': data['counterparty'],
            'links': links,
        }

    @post_load
    def prepare_rule_info(
            self,
            data: dict[str, Any],
            **kwargs: Any,
    ) -> dict[str, Any]:
        return self._create_settings(data, **kwargs)


class EditAccountingRuleSchema(CreateAccountingRuleSchema):
    identifier = fields.Integer(required=True)

    @post_load
    def prepare_rule_info(
            self,
            data: dict[str, Any],
            **kwargs: Any,
    ) -> dict[str, Any]:
        return {'identifier': data['identifier'], **self._create_settings(data, **kwargs)}


class AccountingRulesQuerySchema(
        TypesAndCounterpatiesFiltersSchema,
        DBPaginationSchema,
        DBOrderBySchema,
):
    identifiers = DelimitedOrNormalList(
        fields.Integer(load_default=None, strict=True),
        load_default=None,
    )
    custom_rule_handling = NonEmptyStringField(
        load_default='all',
        validate=validate.OneOf(['all', 'only', 'exclude']),
    )
    event_ids = DelimitedOrNormalList(
        fields.Integer(load_default=None, strict=True),
        load_default=None,
    )

    @validates_schema
    def validate_mutual_exclusion(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['custom_rule_handling'] != 'all' and data['event_ids'] is not None:
            raise ValidationError('Cannot use both custom_rule_handling and event_ids parameters together')  # noqa: E501

    @post_load
    def make_rules_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = AccountingRulesFilterQuery.make(
            order_by_rules=create_order_by_rules_list(
                data=data,
                default_order_by_fields=['accounting_rules.identifier', 'type', 'subtype', 'counterparty'],  # noqa: E501
                default_ascending=[False, True, True, True],
            ),
            limit=data['limit'],
            offset=data['offset'],
            event_types=data['event_types'],
            event_subtypes=data['event_subtypes'],
            counterparties=data['counterparties'],
            identifiers=data['identifiers'],
            custom_rule_handling=data['custom_rule_handling'],
            event_ids=data['event_ids'],
        )
        return {
            'filter_query': filter_query,
        }


class AccountingRuleConflictResolutionSchema(Schema):
    local_id = fields.Integer(required=True, validate=webargs.validate.Range(
        min=0,
        error='local_id must be an integer >= 0',
    ))
    solve_using = fields.String(
        validate=webargs.validate.OneOf(choices=('local', 'remote')),
        required=True,
    )


class MultipleAccountingRuleConflictsResolutionSchema(Schema):
    conflicts = fields.List(
        fields.Nested(AccountingRuleConflictResolutionSchema),
        required=False,
        load_default=None,
    )
    solve_all_using = fields.String(
        validate=webargs.validate.OneOf(choices=('local', 'remote')),
        required=False,
        load_default=None,
    )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """Check that the endpoint receives either conflicts or solve_all_using"""
        if (
            (data['conflicts'] is None and data['solve_all_using'] is None) or
            (data['conflicts'] is not None and data['solve_all_using'] is not None)
        ):
            raise ValidationError(
                message='Conflict resolution can either choose to solve all or a subset but not both or none',  # noqa: E501
                field_name='conflicts',
            )

    @post_load
    def extract_conflicts(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        processed_entries = [
            (conflict['local_id'], conflict['solve_using'])
            for conflict in data['conflicts']
        ] if data['conflicts'] is not None else []
        return {'conflicts': processed_entries, 'solve_all_using': data['solve_all_using']}


class AccountingRuleConflictsPagination(DBPaginationSchema):
    @post_load
    def make_rules_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = PaginatedFilterQuery.make(
            limit=data['limit'],
            offset=data['offset'],
            order_by_rules=[('accounting_rules.identifier', False)],
        )
        return {'filter_query': filter_query}


class SingleTokenSchema(Schema):
    token = UnionAssetField(allowed_types=(EvmToken, SolanaToken), required=True)


class SpamTokenListSchema(Schema):
    tokens = fields.List(UnionAssetField(allowed_types=(EvmToken, SolanaToken)), required=True)


def _is_valid_btc(address: str, chain: SupportedBlockchain) -> bool:
    return is_valid_bitcoin_address(chain=chain, value=address)


def _is_valid_substrate(address: str, chain: SupportedBlockchain) -> bool:
    return is_valid_substrate_address(chain=chain, value=address)  # type: ignore  # expects polkadot or kusama


def _is_valid_evm(address: str, _chain: SupportedBlockchain) -> bool:
    return to_checksum_address(address) == address


def _is_valid_solana(address: str, _chain: SupportedBlockchain) -> bool:
    return is_valid_solana_address(address)


def _is_valid_dogecoin(address: str, _chain: SupportedBlockchain) -> bool:
    return is_valid_dogecoin_address(address)


ADDRESS_VALIDATORS: Final[dict[ChainType, Callable[[str, SupportedBlockchain], bool]]] = {
    ChainType.BITCOIN: _is_valid_btc,
    ChainType.SUBSTRATE: _is_valid_substrate,
    ChainType.EVM: _is_valid_evm,
    ChainType.EVMLIKE: _is_valid_evm,
    ChainType.SOLANA: _is_valid_solana,
    ChainType.DOGECOIN: _is_valid_dogecoin,
}


def _validate_address_with_blockchain(
        address: BlockchainAddress,
        blockchain: SupportedBlockchain,
) -> None:
    """Validate the provided address using the format in the given blockchain"""
    if (
        (validator := ADDRESS_VALIDATORS.get(blockchain.get_chain_type())) is None
        or not validator(address, blockchain)
    ):
        raise ValidationError(
            f'Given value {address} is not a {blockchain} address',
            field_name='address',
        )


class AnyBlockchainAddress(Schema):
    """
    Schema for two fields, one being the address field and the other the
    blockchain where it belongs. The address can belong to any of the chains that we currently
    support and it will check if the format is correct for the blockchain.
    """
    address = EmptyAsNoneStringField(load_default=None)
    blockchain = BlockchainField(load_default=None)

    def __init__(
            self,
            *args: Any,
            allow_nullable_blockchain: bool = False,
            **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        # When allow_nullable_blockchain is True then the blockchain field is not required
        # if the address field has a non None value
        self.allow_nullable_blockchain = allow_nullable_blockchain

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        """Check that the combination of address and blockchain are correct"""
        if (data['address'] is None) ^ (data['blockchain'] is None):
            if self.allow_nullable_blockchain is True:
                return

            raise ValidationError(
                'If any of address or blockchain is provided both need to be provided',
            )

        if data['blockchain'] is None:
            return

        _validate_address_with_blockchain(
            address=data['address'],
            blockchain=data['blockchain'],
        )


class CalendarCommonEntrySchema(AnyBlockchainAddress):
    name = NonEmptyStringField(required=True)
    description = EmptyAsNoneStringField(load_default=None)
    counterparty = EvmCounterpartyField(load_default=None)
    color = ColorField(load_default=None)
    auto_delete = fields.Boolean(required=True)

    def __init__(self, chain_aggregator: ChainsAggregator) -> None:
        super().__init__()
        self.declared_fields['counterparty'].set_counterparties(  # type: ignore
            counterparties={x.identifier for x in chain_aggregator.get_all_counterparties()},
        )


class NewCalendarEntrySchema(CalendarCommonEntrySchema):
    timestamp = TimestampField(required=True)

    @post_load
    def make_calendar_entry(self, data: dict[str, Any], **_kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: E501
        return {
            'calendar': CalendarEntry(
                identifier=data.get('identifier', 0),  # not present here but used in UpdateCalendarSchema  # noqa: E501
                name=data['name'],
                timestamp=data['timestamp'],
                description=data['description'],
                counterparty=data['counterparty'],
                address=data['address'],
                blockchain=data['blockchain'],
                color=data['color'],
                auto_delete=data['auto_delete'],
            ),
        }


class UpdateCalendarSchema(NewCalendarEntrySchema, IntegerIdentifierSchema):
    ...


class QueryCalendarSchema(
        DBPaginationSchema,
        TimestampRangeSchema,
        DBOrderBySchema,
):
    name = EmptyAsNoneStringField(load_default=None)
    description = EmptyAsNoneStringField(load_default=None)
    counterparty = EvmCounterpartyField(load_default=None)
    accounts = fields.List(
        fields.Nested(AnyBlockchainAddress(allow_nullable_blockchain=True)),
        load_default=None,
    )
    identifiers = fields.List(fields.Integer, load_default=None)
    to_timestamp = TimestampField(load_default=None)

    def __init__(self, chain_aggregator: ChainsAggregator) -> None:
        super().__init__()
        self.declared_fields['counterparty'].set_counterparties(  # type: ignore
            counterparties={x.identifier for x in chain_aggregator.get_all_counterparties()},
        )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['to_timestamp'] is None:
            return None

        return super().validate_schema(data, **_kwargs)

    @post_load
    def make_calendar_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        accounts = None
        if data['accounts'] is not None:
            accounts = [
                OptionalBlockchainAddress(
                    address=account['address'],
                    blockchain=account['blockchain'],
                ) for account in data['accounts']
            ]

        filter_query = CalendarFilterQuery.make(
            order_by_rules=create_order_by_rules_list(
                data,
                default_order_by_fields=['timestamp'],
                default_ascending=[False],
            ),
            limit=data['limit'],
            offset=data['offset'],
            from_ts=data['from_timestamp'],
            to_ts=data['to_timestamp'],
            name=data['name'],
            description=data['description'],
            counterparty=data['counterparty'],
            addresses=accounts,
            identifiers=data['identifiers'],
        )
        return {'filter_query': filter_query}


class CalendarReminderCommonEntrySchema(Schema):
    event_id = fields.Integer(required=True)
    secs_before = fields.Integer(
        required=True,
        validate=webargs.validate.Range(min=0, error='secs_before has to be >= 0'),
    )
    acknowledged = fields.Boolean(required=False, load_default=False)


class NewCalendarReminderSchema(CalendarReminderCommonEntrySchema):

    @staticmethod
    def _process_reminder(data: dict[str, Any]) -> ReminderEntry:
        return ReminderEntry(
            identifier=data.get('identifier', 0),  # not present when creating a new reminder but used in UpdateCalendarReminderSchema. Using default 0 since it is ignored when doing the creation  # noqa: E501
            secs_before=data['secs_before'],
            event_id=data['event_id'],
            acknowledged=data['acknowledged'],
        )

    @post_load
    def make_calendar_entry(self, data: dict[str, Any], **_kwargs: dict[str, Any]) -> ReminderEntry:  # noqa: E501
        return self._process_reminder(data)


class NewCalendarReminderListSchema(Schema):
    reminders = fields.List(fields.Nested(NewCalendarReminderSchema))


class UpdateCalendarReminderSchema(NewCalendarReminderSchema, IntegerIdentifierSchema):
    @post_load
    def make_calendar_entry(self, data: dict[str, Any], **_kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: E501
        return {'reminder': self._process_reminder(data)}


class DataIssuesFilterSchema(DBPaginationSchema):
    from_timestamp = TimestampField(load_default=None)
    to_timestamp = TimestampField(load_default=None)
    pnl_report_scope = fields.Boolean(load_default=False)
    pnl_event_filters = fields.String(load_default=None)
    pnl_from_timestamp = TimestampField(load_default=None)
    pnl_to_timestamp = TimestampField(load_default=None)
    state = DelimitedOrNormalList(
        StrEnumField(enum_class=IssueState),
        load_default=lambda: list(OPEN_ISSUE_STATES),
    )
    kind = DelimitedOrNormalList(StrEnumField(enum_class=IssueKind), load_default=None)
    location = LocationField(load_default=None)
    location_scope = StrEnumField(enum_class=LocationScope, load_default=LocationScope.EXACT)
    location_label = EmptyAsNoneStringField(load_default=None)
    asset = AssetField(expected_type=Asset, load_default=None)
    manual_only = fields.Boolean(load_default=False)
    event_identifiers = DelimitedOrNormalList(
        fields.Integer(validate=validate.Range(min=1)),
        load_default=None,
        validate=validate.Length(min=1, max=500),
    )

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        _validate_ms_timestamp_bounds(data, inclusive_end_second=True)
        _validate_ms_timestamp_bounds(data, inclusive_end_second=True, prefix='pnl_')
        if (
                data['from_timestamp'] is not None and
                data['to_timestamp'] is not None and
                data['from_timestamp'] > data['to_timestamp']
        ):
            raise ValidationError(
                message='from_timestamp must be less than or equal to to_timestamp',
                field_name='to_timestamp',
            )
        if (
                not data['pnl_report_scope'] and (
                    data['pnl_from_timestamp'] is not None or
                    data['pnl_to_timestamp'] is not None
                )
        ):
            raise ValidationError(
                message='pnl_from_timestamp and pnl_to_timestamp require pnl_report_scope=true',
                field_name='pnl_report_scope',
            )
        if (
                data['pnl_from_timestamp'] is not None and
                data['pnl_to_timestamp'] is not None and
                data['pnl_from_timestamp'] > data['pnl_to_timestamp']
        ):
            raise ValidationError(
                message='pnl_from_timestamp must be less than or equal to pnl_to_timestamp',
                field_name='pnl_to_timestamp',
            )

    @post_load
    def make_data_issues_filter_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        pnl_report_filter = None
        report_filters: dict[str, Any] = {}
        if (encoded := data['pnl_event_filters']) is not None:
            if not data['pnl_report_scope']:
                raise ValidationError(
                    'pnl_event_filters requires pnl_report_scope=true',
                    field_name='pnl_event_filters',
                )
            try:
                report_filters = json.loads(encoded)
            except (json.JSONDecodeError, RecursionError) as e:
                raise ValidationError(
                    'Expected a JSON object of PnL event filters',
                    field_name='pnl_event_filters',
                ) from e
            if not isinstance(report_filters, dict) or (
                'from_timestamp' in report_filters or 'to_timestamp' in report_filters
            ):
                raise ValidationError(
                    'Expected a JSON object of PnL event filters without timestamp bounds',
                    field_name='pnl_event_filters',
                )

        if data['pnl_report_scope']:
            # Apply filters to contributing events, before tracing older lot dependencies.
            pnl_report_filter = PnlReportSummarySchema().load(report_filters | {
                key: value for key in ('from_timestamp', 'to_timestamp')
                if (value := data[f'pnl_{key}']) is not None
            })['filter_query']
        return {
            'filter_query': DataIssuesFilterQuery.make(
                limit=data['limit'],
                offset=data['offset'],
                from_ts=data['from_timestamp'],
                to_ts=data['to_timestamp'],
                states=data['state'],
                kinds=data['kind'],
                location=data['location'],
                location_scope=data['location_scope'],
                location_label=data['location_label'],
                asset=data['asset'],
                manual_only=data['manual_only'],
                event_identifiers=data['event_identifiers'],
            ),
            'pnl_report_filter': pnl_report_filter,
        }


class DataIssueManualResolveSchema(Schema):
    note = EmptyAsNoneStringField(load_default=None)
    disposition = fields.String(
        load_default=None,
        allow_none=True,
        validate=validate.OneOf(sorted(MANUAL_RESOLVE_DISPOSITIONS)),
    )

    @pre_load
    def normalize_empty_disposition(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        if isinstance(data, dict) and data.get('disposition') == '':
            return {**data, 'disposition': None}
        return data


class BucketTraceSchema(Schema):
    location = LocationField(required=True)
    location_label = EmptyAsNoneStringField(load_default=None)
    protocol = EmptyAsNoneStringField(load_default=None)
    asset = NonEmptyStringField(required=True)
    from_timestamp = TimestampMSField(load_default=None)
    limit = fields.Integer(load_default=DEFAULT_TRACE_PAGE_SIZE, validate=validate.Range(min=1, max=MAX_TRACE_PAGE_SIZE))  # noqa: E501
    offset = fields.Integer(load_default=None, validate=validate.Range(min=0))


class TransactionDiagnosisSchema(Schema):
    group_identifier = NonEmptyStringField(required=True)


class BridgeMatchDiagnosisSchema(Schema):
    event_identifier = fields.Integer(required=True, validate=validate.Range(min=1))


class ExchangeTransferMatchDiagnosisSchema(Schema):
    event_identifier = fields.Integer(required=True, validate=validate.Range(min=1))


class RemediationPlanCreateSchema(AsyncQueryArgumentSchema):
    kind = StrEnumField(enum_class=PlanKind, required=True)
    group_identifiers = fields.List(NonEmptyStringField(), load_default=None)
    replace_customized = fields.Boolean(load_default=False)
    bridge_event_identifier = fields.Integer(load_default=None, validate=validate.Range(min=1))
    matched_event_identifier = fields.Integer(load_default=None, validate=validate.Range(min=1))

    @validates_schema
    def validate_kind_arguments(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['kind'] == PlanKind.REDECODE and not data['group_identifiers']:
            raise ValidationError(
                message='A redecode plan needs group_identifiers',
                field_name='group_identifiers',
            )
        if data['kind'] == PlanKind.BRIDGE_LINK and (
            data['bridge_event_identifier'] is None or data['matched_event_identifier'] is None
        ):
            raise ValidationError(
                message='A bridge link plan needs bridge_event_identifier and matched_event_identifier',  # noqa: E501
                field_name='bridge_event_identifier',
            )


class RemediationPlanApplySchema(AsyncQueryArgumentSchema):
    approval_method = fields.String(required=True, validate=validate.OneOf(APPROVAL_METHODS))
    approved_at = TimestampField(required=True)


class RemediationPlanRejectSchema(Schema):
    reason = NonEmptyStringField(load_default='declined')


class HistoricalBalanceReconciliationSchema(DBPaginationSchema):
    """Filters for the reconciliation report.

    location/location_label scope the accounts; both together also return that account's bucket
    rows. asset filters buckets (and summary accounts) by identifier, symbol, or name.
    status filters scoped rows only, never the summary totals or the per-account counts.
    """
    location = LocationField(load_default=None)
    # Unlike the other filters this one keeps an empty string: it is the explicit scope of the
    # account whose label is missing, not an absent filter.
    location_label = fields.String(load_default=None, allow_none=True)
    asset = EmptyAsNoneStringField(load_default=None, allow_none=True)
    status = DelimitedOrNormalList(
        StrEnumField(enum_class=BucketStatus),
        load_default=None,
    )
    limit = fields.Integer(load_default=DEFAULT_RECONCILIATION_PAGE_SIZE, validate=validate.Range(min=1, max=MAX_RECONCILIATION_PAGE_SIZE))  # noqa: E501
    offset = fields.Integer(load_default=0, validate=validate.Range(min=0))


def _validate_known_location_label(db: DBHandler, location_label: str | None) -> None:
    with db.conn.read_ctx() as cursor:
        if cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE location_label = ?',
            (location_label,),
        ).fetchone()[0] == 0:
            raise ValidationError(
                message=f'Unknown location label "{location_label}" provided',
                field_name='location_label',
            )


class HistoricalBalanceFilterValidationSchemaMixin(Schema):
    def __init__(self, db: DBHandler, known_counterparties: set[str]) -> None:
        super().__init__()
        self.db = db
        self.known_counterparties = known_counterparties

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (
                (protocol := data['protocol']) is not None and
                protocol not in self.known_counterparties
        ):
            raise ValidationError(
                message=f'Unknown protocol "{protocol}" provided',
                field_name='protocol',
            )

        if (location_label := data['location_label']) is not None:
            _validate_known_location_label(db=self.db, location_label=location_label)


class HistoricalPerAssetBalanceSchema(
        HistoricalBalanceFilterValidationSchemaMixin,
        SnapshotTimestampQuerySchema,
        AsyncQueryArgumentSchema,
):
    asset = AssetField(expected_type=Asset, load_default=None)
    location = LocationField(load_default=None)
    location_scope = StrEnumField(enum_class=LocationScope, load_default=LocationScope.EXACT)
    location_label = EmptyAsNoneStringField(load_default=None)
    protocol = EmptyAsNoneStringField(load_default=None)
    group_by_account = fields.Boolean(load_default=False)

    @post_load
    def make_historical_balance_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = HistoricalBalancesFilterQuery.make(
            timestamp=data['timestamp'],
            asset=data['asset'],
            location=data['location'],
            location_scope=data['location_scope'],
            location_label=data['location_label'],
            protocol=data['protocol'],
        )
        return {
            'async_query': data['async_query'],
            'filter_query': filter_query,
            'group_by_account': data['group_by_account'],
        }


class CurrentHistoricalBalanceSchema(
        HistoricalBalanceFilterValidationSchemaMixin,
        AsyncQueryArgumentSchema,
):
    asset = AssetField(expected_type=Asset, load_default=None)
    location = LocationField(load_default=None)
    location_scope = StrEnumField(enum_class=LocationScope, load_default=LocationScope.EXACT)
    location_label = EmptyAsNoneStringField(load_default=None)
    protocol = EmptyAsNoneStringField(load_default=None)

    @post_load
    def make_historical_balance_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = HistoricalBalancesFilterQuery.make(
            timestamp=ts_now(),
            asset=data['asset'],
            location=data['location'],
            location_scope=data['location_scope'],
            location_label=data['location_label'],
            protocol=data['protocol'],
        )
        return {
            'async_query': data['async_query'],
            'filter_query': filter_query,
            'group_by_account': True,
        }


class HistoricalBalancesAtEventsSchema(AsyncQueryArgumentSchema):
    event_identifiers = fields.List(
        fields.Integer(strict=True, validate=validate.Range(min=1)),
        required=True,
        validate=validate.Length(min=1, max=500),
    )


class HistoricalBalanceSeriesSchema(TimestampRangeSchema, AsyncQueryArgumentSchema):
    asset = AssetField(expected_type=Asset, required=True)
    location_label = EmptyAsNoneStringField(required=True)
    location = LocationField(load_default=None)
    location_scope = StrEnumField(enum_class=LocationScope, load_default=LocationScope.EXACT)
    protocol = EmptyAsNoneStringField(load_default=None)

    def __init__(self, db: DBHandler, known_counterparties: set[str]) -> None:
        super().__init__()
        self.db = db
        self.known_counterparties = known_counterparties

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        super().validate_schema(data=data, **_kwargs)
        if (
                (protocol := data['protocol']) is not None and
                protocol not in self.known_counterparties
        ):
            raise ValidationError(
                message=f'Unknown protocol "{protocol}" provided',
                field_name='protocol',
            )

        _validate_known_location_label(db=self.db, location_label=data['location_label'])

    @post_load
    def make_historical_balance_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            'async_query': data['async_query'],
            'filter_query': HistoricalBalancesFilterQuery.make(
                timestamp=data['to_timestamp'],
                from_timestamp=data['from_timestamp'],
                asset=data['asset'],
                location=data['location'],
                location_scope=data['location_scope'],
                location_label=data['location_label'],
                protocol=data['protocol'],
            ),
        }


class HistoricalBalanceAssetsSchema(Schema):
    location_label = EmptyAsNoneStringField(required=True)
    location = LocationField(load_default=None)
    include_ignored = fields.Boolean(load_default=False)

    def __init__(self, db: DBHandler) -> None:
        super().__init__()
        self.db = db

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        _validate_known_location_label(db=self.db, location_label=data['location_label'])

    @post_load
    def make_historical_balance_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            'filter_query': HistoricalBalancesFilterQuery.make(
                location=data['location'],
                location_label=data['location_label'],
            ),
            'include_ignored': data['include_ignored'],
        }


class HistoricalNetValueSchema(TimestampRangeSchema):
    changes_only = fields.Boolean(load_default=False)

    @validates_schema
    def validate_timestamp_bounds(self, data: dict[str, Any], **_kwargs: Any) -> None:
        _validate_ms_timestamp_bounds(data, inclusive_end_second=True)


class HistoricalPricesPerAssetSchema(AsyncQueryArgumentSchema, TimestampRangeSchema):
    interval = fields.Integer(
        strict=True,
        required=True,
        validate=webargs.validate.Range(min=0, error='interval has to be a positive integer'),
    )
    only_cache_period = fields.Integer(
        load_default=None,
        validate=webargs.validate.Range(min=1, error='Cache period must be a positive integer'),
    )
    same_day = fields.Boolean(load_default=False)
    exclude_timestamps = fields.List(TimestampField(), load_default=list)
    asset = AssetField(expected_type=Asset, required=True)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['to_timestamp'] <= data['from_timestamp']:
            raise ValidationError(
                message='from_timestamp must be smaller than to_timestamp',
                field_name='from_timestamp',
            )

    @post_load
    def transform_data(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        """Align timestamps to interval boundaries.

        - Rounds down `from_timestamp` to nearest multiple of interval
        - Daily backfills need the exact closing cutoff for the last day. Other queries
          round up to the next interval. Both are capped at the current time.
        """
        interval = data['interval']
        data['exclude_timestamps'] = set(data['exclude_timestamps'])
        data['from_timestamp'] = (data['from_timestamp'] // interval) * interval
        if not (data['same_day'] and interval == DAY_IN_SECONDS):
            data['to_timestamp'] = ((data['to_timestamp'] + interval - 1) // interval) * interval
        data['to_timestamp'] = min(data['to_timestamp'], ts_now())
        return data


class OnchainHistoricalBalanceSchema(AsyncQueryArgumentSchema):
    timestamp = TimestampField(required=True)
    evm_chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))
    address = EvmAddressField(required=True)
    asset = AssetField(expected_type=Asset, required=True)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['timestamp'] > ts_now():
            raise ValidationError(
                message='Timestamp cannot be in the future',
                field_name='timestamp',
            )

        if (chain_id := data['evm_chain']).to_blockchain().get_native_token_id() == (asset := data['asset']).identifier:  # noqa: E501
            return

        try:
            token = asset.resolve_to_evm_token()
        except (WrongAssetType, UnknownAsset):
            raise ValidationError(
                message=f'{asset.identifier} is not a valid EVM token',
                field_name='asset',
            ) from None

        if token.chain_id != chain_id:
            raise ValidationError(
                message=f'{asset.identifier} is not on the {chain_id.to_name()}',
                field_name='asset',
            )

        if token.started is not None and data['timestamp'] < token.started:
            raise ValidationError(
                message=f'{asset.identifier} did not exist at timestamp {data["timestamp"]}. Token started at {token.started}',  # noqa: E501
                field_name='timestamp',
            )


class OnchainWalletSchema(AsyncQueryArgumentSchema):
    evm_chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))
    address = EvmAddressField(required=True)
    asset = AssetField(expected_type=Asset, required=True)

    @validates_schema
    def validate_wallet(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if (chain_id := data['evm_chain']).to_blockchain().get_native_token_id() == (asset := data['asset']).identifier:  # noqa: E501
            return

        try:
            token = asset.resolve_to_evm_token()
        except (WrongAssetType, UnknownAsset):
            raise ValidationError(
                message=f'{asset.identifier} is not a valid EVM token',
                field_name='asset',
            ) from None

        if token.chain_id != chain_id:
            raise ValidationError(
                message=f'{asset.identifier} is not on the {chain_id.to_name()}',
                field_name='asset',
            )
        if token.token_kind == TokenKind.ERC721:
            raise ValidationError(
                'ERC721 balanceOf counts the collection, not an individual token',
                field_name='asset',
            )
        if 'block_number' in data and token.token_kind != TokenKind.ERC20:
            raise ValidationError('Expected an ERC20 or native asset', field_name='asset')


class OnchainHistoricalBalanceDivergenceSchema(OnchainWalletSchema):
    issue_id = fields.Integer(load_default=None, strict=True, validate=validate.Range(min=1))
    tolerance = AmountField(load_default=ZERO)
    from_timestamp = TimestampField(load_default=None, allow_none=True)
    to_timestamp = TimestampField(load_default=None, allow_none=True)

    @validates_schema
    def validate_schema(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['tolerance'] < ZERO:
            raise ValidationError(
                message='Tolerance must be non-negative',
                field_name='tolerance',
            )
        if (
            data['from_timestamp'] is not None
            and data['to_timestamp'] is not None
            and data['from_timestamp'] > data['to_timestamp']
        ):
            raise ValidationError(
                message='from_timestamp must not be after to_timestamp',
                field_name='from_timestamp',
            )


class OnchainBalanceChangesSchema(OnchainWalletSchema):
    block_number = fields.Integer(
        required=True, strict=True, validate=validate.Range(min=1, max=2**63 - 1),
    )


class RefreshProtocolDataSchema(AsyncQueryArgumentSchema):
    cache_protocol = SerializableEnumField(
        enum_class=ProtocolsWithCache,
        required=True,
    )


class RefetchStatusSchema(TimestampRangeSchema):
    address = EvmAddressField(required=True)
    chain = BlockchainField(required=True, allow_only=EVM_CHAINS_WITH_TRANSACTIONS)


class RefetchTransactionsSchema(AsyncQueryArgumentSchema, TimestampRangeSchema):
    address = EmptyAsNoneStringField(load_default=None)
    chain = BlockchainField(
        required=False,
        load_default=None,
        allow_only=CHAINS_WITH_TRANSACTION_DECODERS,
    )

    def __init__(self, db: DBHandler) -> None:
        super().__init__()
        self.db = db

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['to_timestamp'] <= data['from_timestamp']:
            raise ValidationError(
                message='from_timestamp must be smaller than to_timestamp',
                field_name='from_timestamp',
            )

        if (address := data['address']) is not None:
            for deserialize_fn in (deserialize_evm_address, deserialize_solana_address):
                try:
                    data['address'] = deserialize_fn(address)
                    break
                except DeserializationError:
                    continue
            else:
                raise ValidationError(
                    message=f'Given value {address} is not a valid EVM or Solana address',
                    field_name='address',
                )

            # Only validate address belongs to chain if chain is specified
            if (chain := data['chain']) is not None:
                with self.db.conn.read_ctx() as cursor:
                    if not self.db.is_blockchain_account_tracked(
                        cursor=cursor,
                        blockchain=chain,
                        account=address,
                    ):
                        raise ValidationError(
                            message=f'Account {address} with chain {chain.name.lower()} is not tracked by rotki',  # noqa: E501
                            field_name='address',
                        )


class InternalTxConflictsSchema(
        AsyncQueryArgumentSchema,
        TimestampRangeSchema,
        DBPaginationSchema,
        DBOrderBySchema,
):
    tx_hash = EVMTransactionHashField(load_default=None)
    chain = EvmChainNameField(load_default=None)
    fixed = fields.Boolean(load_default=False)
    failed = fields.Boolean(load_default=False)

    @validates_schema
    def validate_order_by_attributes(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data.get('order_by_attributes') is not None:
            for attr in data['order_by_attributes']:
                if attr is not None and attr not in INTERNAL_TX_CONFLICTS_COLUMN_MAP:
                    raise ValidationError(
                        message=f'Invalid order_by attribute {attr}. '
                        f'Valid values: {", ".join(INTERNAL_TX_CONFLICTS_COLUMN_MAP)}',
                        field_name='order_by_attributes',
                    )

    @post_load
    def make_internal_tx_conflicts_query(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> dict[str, Any]:
        filter_query = InternalTxConflictsFilterQuery.make(
            from_ts=data['from_timestamp'],
            to_ts=data['to_timestamp'],
            tx_hash=data.get('tx_hash'),
            chain_id=data.get('chain'),
            fixed=data['fixed'],
            failed=data['failed'],
            limit=data.get('limit'),
            offset=data.get('offset'),
            order_by_rules=create_order_by_rules_list(
                data=data,
                default_order_by_fields=['chain', 'tx_hash'],
                is_ascending_by_default=True,
            ),
        )
        return {
            'async_query': data['async_query'],
            'filter_query': filter_query,
        }


class AddressesInteraction(Schema):
    from_address = EvmAddressField(required=True)
    to_address = EvmAddressField(required=True)


class AssetTransferSchema(AddressesInteraction):
    amount = PositiveAmountField(required=True)


class TokenTransfer(AssetTransferSchema):
    token = AssetField(required=True, expected_type=EvmToken)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if (token := data['token'].resolve_to_evm_token()).token_kind == TokenKind.ERC1155:
            raise ValidationError(  # the transfer method of ERC1155 also needs the token id
                message=f'Sending ERC1155 tokens is not supported: {token.identifier}',
                field_name='token',
            )


class NativeAssetTransfer(AssetTransferSchema):
    chain = EvmChainNameField(required=True, limit_to=list(EVM_CHAIN_IDS_WITH_TRANSACTIONS))


class AccountTokenBalanceSchema(ERC20InfoSchema):
    asset = AssetField(required=True, expected_type=CryptoAsset, form_with_incomplete_data=True)


class Eth2StakingEventsResetSchema(Schema):
    entry_type = SerializableEnumField(
        enum_class=HistoryBaseEntryType,
        allow_only=(HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT),  # noqa: E501
        required=True,
    )


class RefetchStakingEventsSchema(AsyncQueryArgumentSchema, TimestampRangeSchema):
    entry_type = SerializableEnumField(
        enum_class=HistoryEventQueryType,
        allow_only=(HistoryEventQueryType.BLOCK_PRODUCTIONS, HistoryEventQueryType.ETH_WITHDRAWALS),  # noqa: E501
        required=True,
    )
    validator_indices = fields.List(
        fields.Integer(strict=True, validate=webargs.validate.Range(min=0)),
        load_default=None,
    )
    addresses = fields.List(EvmAddressField(), load_default=None)

    def __init__(self, database: DBHandler, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.db = database

    @validates_schema
    def validate_refetch_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        validator_indices, addresses = data['validator_indices'], data['addresses']
        if validator_indices and addresses:
            raise ValidationError(
                message="Can't specify both validator_indices and addresses in the same query",
                field_name='validator_indices',
            )

        with self.db.conn.read_ctx() as cursor:
            query, bindings = 'SELECT validator_index, withdrawal_address FROM eth2_validators', ()
            if addresses:
                query = f'SELECT DISTINCT validator_index, withdrawal_address FROM eth2_validators WHERE withdrawal_address IN ({",".join("?" * len(addresses))})'  # noqa: E501
                bindings = addresses
            elif validator_indices:
                query += f' WHERE validator_index IN ({",".join("?" * len(validator_indices))})'
                bindings = validator_indices

            found_indices, found_addresses = list[int](), set[ChecksumEvmAddress]()
            for row in cursor.execute(query, bindings):
                found_indices.append(row[0])
                if row[1] is not None:
                    found_addresses.add(row[1])

            if addresses and len(found_addresses) != len(addresses):
                raise ValidationError(
                    message='Some addresses have no associated validators tracked by rotki',
                    field_name='addresses',
                )
            elif validator_indices and len(found_indices) != len(validator_indices):
                raise ValidationError(
                    message='Some validator indices are not tracked by rotki',
                    field_name='validator_indices',
                )
            elif len(found_indices) == 0:  # neither provided and no tracked validators
                raise ValidationError(
                    message='No tracked validators found in rotki',
                    field_name='validator_indices',
                )

            data['validator_indices'] = found_indices
            data['addresses'] = list(found_addresses)

        data['entry_type'] = (
            HistoryBaseEntryType.ETH_BLOCK_EVENT
            if data['entry_type'] == HistoryEventQueryType.BLOCK_PRODUCTIONS
            else HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT
        )


class SolanaTokenMigrationSchema(AsyncQueryArgumentSchema):
    old_asset = AssetField(required=True, expected_type=CryptoAsset, form_with_incomplete_data=True)  # noqa: E501
    address = SolanaAddressField(required=True)
    decimals = fields.Integer(
        strict=True,
        validate=webargs.validate.Range(min=0),
        required=True,
    )
    token_kind = SerializableEnumField(
        enum_class=TokenKind,
        required=True,
        allow_only=[TokenKind.SPL_TOKEN, TokenKind.SPL_NFT],
    )


class DeletePremiumDeviceSchema(Schema):
    device_identifier = NonEmptyStringField(required=True)


class EditPremiumDeviceSchema(Schema):
    device_identifier = NonEmptyStringField(required=True)
    device_name = NonEmptyStringField(required=True)


class ConfigurationUpdateSchema(Schema):
    loglevel = fields.String(
        required=True,
        validate=validate.OneOf(
            choices=VALID_LOGLEVELS,
            error=f'Invalid log level. Must be one of {VALID_LOGLEVELS}',
        ),
    )


class GetUnmatchedAssetMovementsSchema(Schema):
    only_ignored = fields.Boolean(required=False, load_default=False)


class MatchAssetMovementsSchema(Schema):
    asset_movement = fields.Integer(required=True)
    matched_events = fields.List(fields.Integer(required=True), required=False, load_default=list)
    external = fields.Boolean(required=False, load_default=False)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        if data['external'] and len(data['matched_events']) != 0:
            raise ValidationError(
                message='external cannot be combined with matched_events',
                field_name='external',
            )


class FindPossibleMatchesSchema(Schema):
    asset_movement = fields.String(required=True)
    time_range = fields.Integer(required=True, validate=validate.Range(min=0, min_inclusive=False))
    only_expected_assets = fields.Boolean(required=False, load_default=True)
    tolerance = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))


class MatchBridgeTransactionsSchema(Schema):
    bridge_event = fields.Integer(required=True)
    matched_events = fields.List(fields.Integer(required=True), required=False, load_default=list)
    external = fields.Boolean(required=False, load_default=False)
    create_counterpart = fields.Boolean(required=False, load_default=False)

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        for resolution in ('external', 'create_counterpart'):
            if data[resolution] and len(data['matched_events']) != 0:
                raise ValidationError(
                    message=f'{resolution} cannot be combined with matched_events',
                    field_name=resolution,
                )
        if data['external'] and data['create_counterpart']:
            raise ValidationError(
                message='external cannot be combined with create_counterpart',
                field_name='create_counterpart',
            )


class FindPossibleBridgeMatchesSchema(Schema):
    bridge_event = fields.Integer(required=True)
    time_range = fields.Integer(required=True, validate=validate.Range(min=0, min_inclusive=False))
    only_expected_assets = fields.Boolean(required=False, load_default=True)
    tolerance = AmountField(required=True, validate=validate.Range(min=ZERO, min_inclusive=False))


class TriggerTaskSchema(AsyncQueryArgumentSchema):
    task = SerializableEnumField(enum_class=TaskName, required=True)
    protocol = fields.String(load_default=None)
    chain_id = ChainIDField(load_default=None)
    pool_address = EvmAddressField(load_default=None)

    @validates_schema
    def validate_pool_filters(self, data: dict[str, Any], **_kwargs: Any) -> None:
        if data['task'] != TaskName.LIQUIDITY_POOL_PROFIT_PROCESSING and any(
            data[key] is not None for key in ('protocol', 'chain_id', 'pool_address')
        ):
            raise ValidationError('Pool filters require liquidity pool profit processing')


class SchedulerSchema(Schema):
    enabled = fields.Boolean(required=True)


class CustomizedEventDuplicatesFixSchema(AsyncQueryArgumentSchema):
    group_identifiers = fields.List(NonEmptyStringField(), load_default=None)


class CustomizedEventDuplicatesIgnoreSchema(AsyncQueryArgumentSchema):
    group_identifiers = fields.List(
        cls_or_instance=NonEmptyStringField(),
        required=True,
        validate=validate.Length(min=1),
    )

    def __init__(self, db: DBHandler, action: Literal['ignore', 'unignore']) -> None:
        super().__init__()
        self.db = db
        self.action = action

    @validates_schema
    def validate_schema(
            self,
            data: dict[str, Any],
            **_kwargs: Any,
    ) -> None:
        prefix_len = len(IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX)
        with self.db.conn.read_ctx() as cursor:
            ignored = {
                row[0][prefix_len:]
                for row in cursor.execute(
                    'SELECT name FROM key_value_cache WHERE name LIKE ?',
                    (f'{IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX}%',),
                )
            }

        given = set(data['group_identifiers'])
        if self.action == 'ignore' and (already := given & ignored):
            raise ValidationError(
                message=f'Group identifiers {", ".join(sorted(already))} are already ignored',
                field_name='group_identifiers',
            )
        if self.action == 'unignore' and (not_ignored := given - ignored):
            raise ValidationError(
                message=f'Group identifiers {", ".join(sorted(not_ignored))} are not ignored',
                field_name='group_identifiers',
            )
