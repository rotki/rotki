import json
import sys
from abc import ABC, abstractmethod
from functools import wraps
from http import HTTPStatus
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal

from flask import Blueprint, Request, Response, g, request as flask_request
from marshmallow import RAISE, Schema, ValidationError, fields
from marshmallow.utils import missing
from webargs.flaskparser import parser, use_kwargs
from webargs.multidictproxy import MultiDictProxy
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from rotkehlchen.api.result import (
    AUTH_REQUIRED,
    NOT_LOGGED_IN,
    ApiResult,
    FailResult,
    OkResult,
    api_response,
    request_field_failure,
)
from rotkehlchen.api.v1.common_resources import BaseMethodView
from rotkehlchen.api.v1.parser import ignore_kwarg_parser, resource_parser
from rotkehlchen.api.v1.schemas import (
    AccountingReportDataSchema,
    AccountingReportExportSchema,
    AccountingReportsSchema,
    AccountingRuleConflictsPagination,
    AccountingRulesQuerySchema,
    AddLiquidityPoolSchema,
    AddressbookAddressesSchema,
    AddressbookInsertSchema,
    AddressbookUpdateSchema,
    AllBalancesQuerySchema,
    AnnualCloseCalculateSchema,
    AnnualCloseIdentifierSchema,
    AnnualClosePreviewSchema,
    AnnualCloseQuerySchema,
    AppInfoSchema,
    AssetIconUploadSchema,
    AssetResetRequestSchema,
    AssetsExportingSchema,
    AssetsImportingFromFormSchema,
    AssetsMappingSchema,
    AssetsReplaceSchema,
    AssetUpdatesRequestSchema,
    AsyncDirectoryPathSchema,
    AsyncFilePathSchema,
    AsyncIgnoreCacheQueryArgumentSchema,
    AsyncQueryArgumentSchema,
    AsyncTaskSchema,
    BankAuthenticationSchema,
    BankBalanceQuerySchema,
    BanksResourceAddSchema,
    BanksResourceEditSchema,
    BankSyncSchema,
    BaseXpubSchema,
    BinanceMarketsSchema,
    BinanceSavingsSchema,
    BlockchainAccountsDeleteSchema,
    BlockchainAccountsGetSchema,
    BlockchainAccountsPatchSchema,
    BlockchainAccountsPutSchema,
    BlockchainBalanceQuerySchema,
    BlockchainBalanceRefreshSchema,
    BlockchainTransactionDeletionSchema,
    BlockchainTypeAccountsDeleteSchema,
    BridgeMatchDiagnosisSchema,
    BucketTraceSchema,
    ChainTypeAccountSchema,
    ClearAvatarsCacheSchema,
    ClearCacheSchema,
    ClearIconsCacheSchema,
    ConfigurationUpdateSchema,
    ConnectionIdentifierSchema,
    ConnectorAssetMappingsDeleteSchema,
    ConnectorAssetMappingsPostSchema,
    ConnectorAssetMappingsUpdateSchema,
    ConnectorSymbolsResolveSchema,
    ConnectToRPCNodes,
    CounterpartyAssetMappingDeleteEntrySchema,
    CounterpartyAssetMappingsPostSchema,
    CounterpartyAssetMappingUpdateEntrySchema,
    CreateAccountingRuleSchema,
    CreateHistoryEventSchema,
    CsvImportedEventsSchema,
    CurrentAssetsPriceSchema,
    CurrentHistoricalBalanceSchema,
    CustomAssetsQuerySchema,
    CustomizedEventDuplicatesFixSchema,
    CustomizedEventDuplicatesIgnoreSchema,
    DataImportPreflightSchema,
    DataImportSchema,
    DataIssueManualResolveSchema,
    DataIssuesFilterSchema,
    DeletePremiumDeviceSchema,
    DeleteRemoteBackupSchema,
    DetectTokensSchema,
    DetectUniswapV3PositionsSchema,
    EditAccountingRuleSchema,
    EditHistoryEventSchema,
    EditPremiumDeviceSchema,
    EditSettingsSchema,
    EnsAvatarsSchema,
    ERC20InfoSchema,
    Eth2StakePerformanceSchema,
    Eth2StakingEventsDecodingSchema,
    Eth2StakingEventsResetSchema,
    Eth2ValidatorDeleteSchema,
    Eth2ValidatorPatchSchema,
    Eth2ValidatorPutSchema,
    Eth2ValidatorsGetSchema,
    EventDetailsQuerySchema,
    EventGroupPositionSchema,
    EventsCostBasisSchema,
    EventsOnlineQuerySchema,
    EvmAccountsPutSchema,
    EvmTransactionLookupSchema,
    ExchangeBalanceQuerySchema,
    ExchangeEventsQuerySchema,
    ExchangeEventsRangeQuerySchema,
    ExchangeRatesSchema,
    ExchangesDataResourceSchema,
    ExchangesResourceAddSchema,
    ExchangesResourceEditSchema,
    ExchangeTransferMatchDiagnosisSchema,
    ExportHistoryDownloadSchema,
    ExportHistoryEventSchema,
    ExternalServicesResourceAddSchema,
    ExternalServicesResourceDeleteSchema,
    FileListSchema,
    FindPossibleBridgeMatchesSchema,
    FindPossibleMatchesSchema,
    GetUnmatchedAssetMovementsSchema,
    GnosisPaySiweChallengeSchema,
    HistoricalAssetsPriceSchema,
    HistoricalBalanceAssetsSchema,
    HistoricalBalanceReconciliationSchema,
    HistoricalBalancesAtEventsSchema,
    HistoricalBalanceSeriesSchema,
    HistoricalPerAssetBalanceSchema,
    HistoricalPriceDeleteSchema,
    HistoricalPricesPerAssetSchema,
    HistoryEventSchema,
    HistoryEventsDeletionSchema,
    HistoryProcessingExportSchema,
    HistoryProcessingSchema,
    IgnoredActionsModifySchema,
    IgnoredAssetsSchema,
    IntegerIdentifierSchema,
    InternalTxConflictsSchema,
    LidoCsmNodeOperatorSchema,
    LiquidityPoolSchema,
    LiquidityPoolsQuerySchema,
    LocationAliasDeleteSchema,
    LocationAliasSchema,
    LocationCreateSchema,
    LocationEditSchema,
    LocationIdentifierSchema,
    LocationImageUploadSchema,
    ManualBalanceQuerySchema,
    ManuallyTrackedBalancesAddSchema,
    ManuallyTrackedBalancesDeleteSchema,
    ManuallyTrackedBalancesEditSchema,
    ManualPriceRegisteredSchema,
    ManualPriceSchema,
    MatchAssetMovementsSchema,
    MatchBridgeTransactionsSchema,
    ModuleBalanceProcessingSchema,
    ModuleBalanceWithVersionProcessingSchema,
    ModuleHistoryProcessingSchema,
    MoneriumOAuthCredentialsSchema,
    MultipleAccountingRuleConflictsResolutionSchema,
    NameDeleteSchema,
    NamedEthereumModuleDataSchema,
    NamedOracleCacheCreateSchema,
    NamedOracleCacheGetSchema,
    NamedOracleCacheSchema,
    NewCalendarEntrySchema,
    NewCalendarReminderListSchema,
    NewUserSchema,
    NFTFilterQuerySchema,
    NftImagesSchema,
    NFTLpFilterSchema,
    OnchainBalanceChangesSchema,
    OnchainHistoricalBalanceDivergenceSchema,
    OnchainHistoricalBalanceSchema,
    OptionalAddressesWithBlockchainsListSchema,
    PatchFrontendSettingsSchema,
    PendingTransactionDecodingSchema,
    PnlReportExportSchema,
    PnlReportSummarySchema,
    QueriedAddressesSchema,
    QueryAddressbookSchema,
    QueryCalendarSchema,
    RealizedPnlSchema,
    RefetchStakingEventsSchema,
    RefetchStatusSchema,
    RefetchTransactionsSchema,
    RefreshProtocolDataSchema,
    RemediationPlanApplySchema,
    RemediationPlanCreateSchema,
    RemediationPlanRejectSchema,
    ResolveEnsSchema,
    ReverseEnsSchema,
    RpcAddNodeSchema,
    RpcNodeEditSchema,
    RpcNodeListDeleteSchema,
    RpcNodeSchema,
    SchedulerSchema,
    SingleAssetIdentifierSchema,
    SingleAssetWithOraclesIdentifierSchema,
    SingleFileSchema,
    SingleTokenSchema,
    SkippedExternalEventsExportSchema,
    SnapshotEditingSchema,
    SnapshotImportingSchema,
    SnapshotQuerySchema,
    SnapshotTimestampQuerySchema,
    SolanaTokenMigrationSchema,
    SpamTokenListSchema,
    StakingQuerySchema,
    StatisticsAssetBalanceSchema,
    StatisticsNetValueSchema,
    StatisticsValueDistributionSchema,
    StringIdentifierSchema,
    TagSchema,
    TimedHistoricalPriceSchema,
    TimestampRangeSchema,
    TransactionDecodingSchema,
    TransactionDiagnosisSchema,
    TransactionQuerySchema,
    TransactionReferenceAdditionSchema,
    TriggerTaskSchema,
    UpdateCalendarReminderSchema,
    UpdateCalendarSchema,
    UserActionLoginSchema,
    UserActionSchema,
    UserAssetsExportDownloadSchema,
    UserAuthenticateSchema,
    UserNotesGetSchema,
    UserNotesPatchSchema,
    UserNotesPutSchema,
    UserPasswordChangeSchema,
    UserPremiumSyncSchema,
    ValuationExcludedAssetsRemoveSchema,
    ValuationExcludedAssetsSchema,
    WatchersAddSchema,
    WatchersDeleteSchema,
    WatchersEditSchema,
    XpubAddSchema,
    XpubBalancesSchema,
    XpubPatchSchema,
    create_counterparty_asset_mappings_schema,
)
from rotkehlchen.assets.types import AssetType
from rotkehlchen.chain.accounts import OptionalBlockchainAccount, SingleBlockchainAccountData
from rotkehlchen.chain.bitcoin.xpub import XpubData
from rotkehlchen.chain.evm.types import EvmIndexer, NodeName, WeightedNode
from rotkehlchen.constants.location_details import LOCATION_DETAILS
from rotkehlchen.db.drivers.sqlite import REDACT_SQL_BINDINGS
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RequestFieldRemoteError
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.premium.premium import (
    GNOSIS_PAY_CAPABILITY,
    MONERIUM_CAPABILITY,
    has_premium_capability,
)
from rotkehlchen.serialization.schemas import (
    AssetSchema,
    BaseCustomAssetSchema,
    CustomAssetWithIdentifierSchema,
)
from rotkehlchen.types import (
    CHAINS_WITH_PENDING_TX_DECODING_TYPE,
    CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
    CHAINS_WITH_TRANSACTIONS_TYPE,
    CHAINS_WITH_TX_DECODING_TYPE,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
    SOLANA_TOKEN_KINDS_TYPE,
    SUPPORTED_CHAIN_IDS,
    SUPPORTED_EVM_CHAINS_TYPE,
    AddressbookEntry,
    AddressbookType,
    ApiKey,
    ApiSecret,
    BTCTxId,
    ChainID,
    ChainType,
    ChecksumEvmAddress,
    ConnectorAssetMappingDeleteEntry,
    ConnectorAssetMappingUpdateEntry,
    CounterpartyAssetMappingDeleteEntry,
    CounterpartyAssetMappingUpdateEntry,
    Eth2PubKey,
    EVMTxHash,
    ExchangePurgeType,
    ExternalService,
    ExternalServiceApiCredentials,
    HexColorCode,
    HistoryEventQueryType,
    ListOfBlockchainAddresses,
    ModuleName,
    OptionalChainAddress,
    Price,
    ProtocolsWithCache,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    UserNote,
)
from rotkehlchen.utils.icon_validation import ICON_SIZE_ERROR, MAX_ICON_BYTES

from .types import ModuleWithBalances, ModuleWithStats, TaskName

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from types import EllipsisType

    from flask.typing import ResponseReturnValue
    from werkzeug.datastructures import FileStorage

    from rotkehlchen.accounting.cost_basis.pnl import RealizedPnlGroupBy
    from rotkehlchen.accounting.cost_basis.report import PnlExportFile
    from rotkehlchen.api.rest import RestAPI
    from rotkehlchen.assets.asset import (
        Asset,
        AssetWithNameAndType,
        AssetWithOracles,
        CryptoAsset,
        CustomAsset,
        EvmToken,
        SolanaToken,
    )
    from rotkehlchen.balances.manual import ManuallyTrackedBalance
    from rotkehlchen.banks.manifest import BankConnectorType
    from rotkehlchen.chain.bitcoin.hdkey import HDKey
    from rotkehlchen.chain.ethereum.modules.eth2.structures import PerformanceStatusFilter
    from rotkehlchen.chain.ethereum.modules.lido_csm.constants import LidoCsmStakingModule
    from rotkehlchen.chain.ethereum.modules.nft.structures import NftLpHandling
    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.data_import.manager import DataImportSource
    from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, ReminderEntry
    from rotkehlchen.db.constants import (
        LINKABLE_ACCOUNTING_PROPERTIES,
        LINKABLE_ACCOUNTING_SETTINGS_NAME,
    )
    from rotkehlchen.db.filtering import (
        AccountingRulesFilterQuery,
        AddressbookFilterQuery,
        ConnectorAssetMappingsFilterQuery,
        CounterpartyAssetMappingsFilterQuery,
        CustomAssetsFilterQuery,
        DataIssuesFilterQuery,
        DBFilterQuery,
        HistoricalBalancesFilterQuery,
        HistoryBaseEntryFilterQuery,
        HistoryEventFilterQuery,
        InternalTxConflictsFilterQuery,
        NFTFilterQuery,
        ReportDataFilterQuery,
        UserNotesFilterQuery,
    )
    from rotkehlchen.db.settings import ModifiableDBSettings
    from rotkehlchen.db.utils import DBAssetBalance, LocationData
    from rotkehlchen.exchanges.kraken import KrakenAccountType
    from rotkehlchen.exchanges.regions import ExchangeRegion, RawExchangeRegion
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.data_issues.bucket_checks import BucketStatus
    from rotkehlchen.history.data_issues.remediation.plans import PlanKind
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry, HistoryBaseEntryType
    from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
    from rotkehlchen.history.types import HistoricalPriceOracle
    from rotkehlchen.locations.types import LocationIdentifier


def _combine_parser_data(
        data_1: MultiDictProxy,
        data_2: MultiDictProxy,
        schema: Schema,
) -> MultiDictProxy:
    if data_2 is not missing:
        if data_1 == {}:
            data_1 = MultiDictProxy(data_2, schema)
        else:
            all_data = data_1.to_dict() if isinstance(data_1, MultiDictProxy) else data_1
            for key, value in data_2.items():
                all_data[key] = value
            data_1 = MultiDictProxy(all_data, schema)
    return data_1


@parser.location_loader('json_and_view_args')
def load_json_viewargs_data(request: Request, schema: Schema) -> dict[str, Any]:
    """Load data from a request accepting either json or view_args encoded data"""
    view_args = parser.load_view_args(request, schema)
    data = parser.load_json(request, schema)
    if data is missing:
        data = {}

    return _combine_parser_data(data, view_args, schema)  # type: ignore  # MultiDictproxy is dict


@parser.location_loader('json_and_query')
def load_json_query_data(request: Request, schema: Schema) -> dict[str, Any]:
    """Load data from a request accepting either json or query encoded data"""
    data = parser.load_json(request, schema)
    if data is not missing:
        return data
    return parser.load_querystring(request, schema)


@parser.location_loader('json_and_query_and_view_args')
def load_json_query_viewargs_data(request: Request, schema: Schema) -> dict[str, Any]:
    """Load data from a request accepting either json or querystring or view_args encoded data"""
    view_args = parser.load_view_args(request, schema)
    # Get data either from json or from querystring
    data = parser.load_json(request, schema)
    if data is missing:
        # load_querystring always returns a MultiDictProxy, even for an empty query string.
        data = parser.load_querystring(request, schema)

    return _combine_parser_data(data, view_args, schema)  # type: ignore  # MultiDictproxy is dict


@parser.location_loader('form_and_file')
def load_form_file_data(request: Request, schema: Schema) -> MultiDictProxy:
    """Load data from a request accepting form and file encoded data"""
    form_data = parser.load_form(request, schema)
    file_data = parser.load_files(request, schema)
    return _combine_parser_data(form_data, file_data, schema)


@parser.location_loader('icon_upload')
def load_icon_upload(request: Request, schema: Schema) -> MultiDictProxy:
    """Bound multipart parsing while allowing 64 KiB for form fields and headers."""
    multipart_limit = MAX_ICON_BYTES + 64 * 1024
    if request.max_content_length is None or request.max_content_length > multipart_limit:
        request.max_content_length = multipart_limit

    try:
        return load_form_file_data(request, schema)
    except RequestEntityTooLarge as e:
        message = 'Request exceeds the server upload limit'
        if request.max_content_length == multipart_limit:
            message = ICON_SIZE_ERROR
        raise ValidationError({'file': [message]}) from e


@parser.location_loader('view_args_and_file')
def load_view_args_file_data(request: Request, schema: Schema) -> MultiDictProxy:
    """Load data from a request accepting view_args and file encoded data"""
    view_args_data = parser.load_view_args(request, schema)
    file_data = parser.load_files(request, schema)
    return _combine_parser_data(view_args_data, file_data, schema)


def allow_async_validation() -> Callable:
    """
    Decorator to be used when validation should happen as an async task.

    This decorator should be used after resource_parser.use_args using the argument
    allow_async_validation=True. The validation and any possible error will be handled inside
    the spawned task and if validation succeeds then the endpoint logic will be executed in the
    same gevent task.
    """
    def _do_async_validation(
            rotki: RestAPI,  # pylint: disable=unused-argument
            view: BaseMethodView,
            method: Callable,
            schema: Schema,
            raw_data: dict[str, Any],
            *args: Any,
            **kwargs: Any,
    ) -> ApiResult:
        """Do the validation and return error if it fails, otherwise execute the endpoint logic"""
        try:
            data = schema.load(raw_data)
            kwargs.update(data)
        except ValidationError as e:
            return FailResult(
                json.dumps(e.normalized_messages()),  # type: ignore[no-untyped-call]  # marshmallow doesn't have types for this function
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            )
        except RequestFieldRemoteError as e:
            return request_field_failure(e)
        except Exception as e:  # pylint: disable=broad-exception-caught
            return FailResult(str(e), HTTPStatus.INTERNAL_SERVER_ERROR, FailureCause.INTERNAL)
        kwargs.pop('async_query')  # async query has already been handled so it can be removed
        return method(view, *args, **kwargs)

    def _allow_async_validation(f: Callable) -> Callable:
        """Determine if the validation logic needs to be executed in a sync or async way"""
        @wraps(f)
        def wrapper(view: BaseMethodView, *args: Any, **kwargs: Any) -> Any:
            if (async_validation := kwargs.pop('do_async_validation', None)) is None:
                kwargs.pop('async_query', None)  # we already know that it won't be async
                output = f(view, *args, **kwargs)
                return api_response(output)

            schema = async_validation['schema']
            raw_data = async_validation['data']
            return view.rest_api._query_async(
                command=_do_async_validation,
                view=view,
                method=f,
                schema=schema,
                raw_data=raw_data,
                **kwargs,
            )

        return wrapper
    return _allow_async_validation


def _session_refusal(rest_api: RestAPI, session_usable: bool) -> Response | None:
    """The response for a request that may not use the logged-in session, or None if it may.

    No usable session means nobody is logged in. A credential the gate accepted for another
    user, or one revoked since, is refused as unauthenticated so the client logs in again.
    """
    if session_usable is False:
        return api_response(NOT_LOGGED_IN)
    if rest_api.session_is_for_another_user():
        return api_response(AUTH_REQUIRED)
    return None


def require_loggedin_user() -> Callable:
    """ This is a decorator for the RestAPI class's methods requiring a logged in user.

    The request is registered as using the session for its whole duration, so a
    concurrent logout waits for it instead of closing the DB under it.
    """
    def _require_loggedin_user(f: Callable) -> Callable:
        @wraps(f)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            # grab the `rest_api` attribute from the view class.
            view_class = args[0]
            rest_api = view_class.rest_api
            with rest_api.session_usage() as session_usable:
                if (refusal := _session_refusal(rest_api, session_usable)) is not None:
                    return refusal
                return f(*args, **kwargs)

        return wrapper
    return _require_loggedin_user


def require_premium_user(active_check: bool) -> Callable:
    """
    Decorator only for premium

    This is a decorator for the RestAPI class's methods requiring a logged in
    user to have premium subscription.

    If active_check is true there is also an API call to the rotkehlchen server
    to check that the saved key is also valid.
    """
    def _require_premium_user(f: Callable) -> Callable:
        @wraps(f)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            # grab the `rest_api` attribute from the view class.
            view_class = args[0]
            rest_api = view_class.rest_api
            with rest_api.session_usage() as session_usable:
                if (refusal := _session_refusal(rest_api, session_usable)) is not None:
                    return refusal

                msg = (
                    f'Currently logged in user {rest_api.rotkehlchen.data.username} '
                    f'does not have a premium subscription'
                )
                if (premium := rest_api.rotkehlchen.premium) is None or (
                    active_check and premium.is_active() is False
                ):
                    return api_response(
                        FailResult(msg, HTTPStatus.FORBIDDEN, FailureCause.FORBIDDEN),
                    )

                return f(*args, **kwargs)

        return wrapper
    return _require_premium_user


def require_premium_capability(capability_name: str, pretty_name: str) -> Callable:
    """Decorator for endpoints gated by a premium capability."""
    def _require_premium_capability(f: Callable) -> Callable:
        @wraps(f)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            view_class = args[0]
            rest_api = view_class.rest_api
            with rest_api.session_usage() as session_usable:
                if (refusal := _session_refusal(rest_api, session_usable)) is not None:
                    return refusal

                if has_premium_capability(rest_api.rotkehlchen.premium, capability_name):
                    return f(*args, **kwargs)

                return api_response(FailResult(
                    f'{pretty_name} is not available for your current subscription tier',
                    HTTPStatus.FORBIDDEN,
                    FailureCause.FORBIDDEN,
                ))

        return wrapper
    return _require_premium_capability


def create_blueprint(url_prefix: str) -> Blueprint:
    # Take a look at this SO question on hints how to organize versioned
    # API with flask:
    # http://stackoverflow.com/questions/28795561/support-multiple-api-versions-in-flask#28797512
    return Blueprint('v1_resources', __name__, url_prefix=url_prefix)


def get_match_header() -> str | None:
    """
    Process the if-match and if-none-match headers to get final header so that comparison with
    etag can be done.
    """
    match_header = flask_request.headers.get('If-Match', None)
    if not match_header:
        match_header = flask_request.headers.get('If-None-Match', None)
    if match_header:
        match_header = match_header[1:-1]  # remove enclosing quotes

    return match_header


class SettingsResource(BaseMethodView):

    put_schema = EditSettingsSchema()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            settings: ModifiableDBSettings,
    ) -> Response:
        return self.rest_api.set_settings(settings=settings)

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_settings()


class FrontendSettingsResource(BaseMethodView):

    patch_schema = PatchFrontendSettingsSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_frontend_settings()

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, patch: dict[str, Any], remove: list[str]) -> Response:
        return self.rest_api.patch_frontend_settings(patch=patch, remove=remove)


class AsyncTasksResource(BaseMethodView):

    get_schema = AsyncTaskSchema(is_required=False)
    delete_schema = AsyncTaskSchema(is_required=True)

    @use_kwargs(get_schema, location='view_args')
    def get(self, task_id: int | None) -> Response:
        return self.rest_api.query_tasks_outcome(task_id=task_id)

    @use_kwargs(delete_schema, location='view_args')
    def delete(self, task_id: int) -> Response:
        return self.rest_api.delete_async_task(task_id=task_id)


class ExchangeRatesResource(BaseMethodView):

    get_schema = ExchangeRatesSchema()

    @use_kwargs(get_schema, location='json_and_query')
    def get(self, currencies: list[AssetWithOracles | None], async_query: bool) -> Response:
        valid_currencies = [currency for currency in currencies if currency is not None]
        return self.rest_api.get_exchange_rates(given_currencies=valid_currencies, async_query=async_query)  # noqa: E501


class ExchangesResource(BaseMethodView):

    put_schema = ExchangesResourceAddSchema()
    patch_schema = ExchangesResourceEditSchema()
    delete_schema = ConnectionIdentifierSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_exchanges()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            name: str,
            connector: str,
            api_key: ApiKey,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_markets: list[str] | None,
            binance_history_start_ts: Timestamp | None,
            region: ExchangeRegion | None,
    ) -> Response:
        return self.rest_api.setup_exchange(
            name=name,
            connector=connector,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            kraken_account_type=kraken_account_type,
            kraken_futures_api_key=kraken_futures_api_key,
            kraken_futures_api_secret=kraken_futures_api_secret,
            binance_markets=binance_markets,
            binance_history_start_ts=binance_history_start_ts,
            region=region,
        )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            identifier: str,
            new_name: str | None,
            api_key: ApiKey | None,
            api_secret: ApiSecret | None,
            passphrase: str | None,
            kraken_account_type: KrakenAccountType | None,
            kraken_futures_api_key: ApiKey | None,
            kraken_futures_api_secret: ApiSecret | None,
            binance_markets: list[str] | None,
            region: ExchangeRegion | RawExchangeRegion | None,
    ) -> Response:
        return self.rest_api.edit_exchange(
            identifier=identifier,
            new_name=new_name,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            kraken_account_type=kraken_account_type,
            kraken_futures_api_key=kraken_futures_api_key,
            kraken_futures_api_secret=kraken_futures_api_secret,
            binance_markets=binance_markets,
            region=region,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: str) -> Response:
        return self.rest_api.remove_exchange(identifier=identifier)


class ExchangesDataResource(BaseMethodView):

    delete_schema = ExchangesDataResourceSchema()

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query_and_view_args')
    def delete(self, location: LocationIdentifier | None, data_type: ExchangePurgeType) -> Response:  # noqa: E501
        return self.rest_api.purge_exchange_data(location=location, data_type=data_type)


class AssociatedLocations(BaseMethodView):
    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_associated_locations()


class LocationsTreeResource(BaseMethodView):
    post_schema = LocationCreateSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_locations()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            name: str,
            parent_identifier: LocationIdentifier,
            icon: str | None,
    ) -> Response:
        return self.rest_api.add_location(
            name=name,
            parent_identifier=parent_identifier,
            icon=icon,
        )


class LocationAliasesResource(BaseMethodView):
    put_schema = LocationAliasSchema()
    delete_schema = LocationAliasDeleteSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_location_aliases()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, alias: str, location_identifier: LocationIdentifier) -> Response:
        return self.rest_api.set_location_alias(alias=alias, identifier=location_identifier)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, alias: str) -> Response:
        return self.rest_api.delete_location_alias(alias=alias)


class CustomLocationResource(BaseMethodView):
    patch_schema = LocationEditSchema()
    delete_schema = LocationIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json_and_view_args')
    def patch(
            self,
            identifier: LocationIdentifier,
            name: str | None,
            parent_identifier: LocationIdentifier | None,
            icon: str | EllipsisType | None,
            is_active: bool | None,
            dry_run: bool,
    ) -> Response:
        return self.rest_api.edit_location(
            identifier=identifier,
            name=name,
            parent_identifier=parent_identifier,
            icon=icon,
            is_active=is_active,
            dry_run=dry_run,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='view_args')
    def delete(self, identifier: LocationIdentifier) -> Response:
        return self.rest_api.delete_location(identifier=identifier)


class LocationUsageResource(BaseMethodView):
    get_schema = LocationIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, identifier: LocationIdentifier) -> Response:
        return self.rest_api.get_location_usage(identifier=identifier)


class LocationImageResource(BaseMethodView):
    identifier_schema = LocationIdentifierSchema()
    upload_schema = LocationImageUploadSchema()

    @require_loggedin_user()
    @use_kwargs(identifier_schema, location='view_args')
    def get(self, identifier: LocationIdentifier) -> Response:
        return self.rest_api.get_location_image(
            identifier=identifier,
            match_header=get_match_header(),
        )

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='view_args_and_file')
    def post(self, identifier: LocationIdentifier, file: FileStorage) -> Response:
        """Only multipart uploads are accepted, never a path on the backend's filesystem"""
        with TemporaryDirectory() as temp_directory:
            filepath = Path(temp_directory) / f'image{Path(file.filename or "image.png").suffix}'
            file.save(str(filepath))
            return self.rest_api.upload_location_image(identifier=identifier, filepath=filepath)

    @require_loggedin_user()
    @use_kwargs(identifier_schema, location='view_args')
    def delete(self, identifier: LocationIdentifier) -> Response:
        return self.rest_api.delete_location_image(identifier=identifier)


class LocationLabelsResource(BaseMethodView):
    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_location_labels()


class AsyncQueryResource(BaseMethodView, ABC):
    """A logged-in GET endpoint whose only argument is `async_query`.

    Subclasses implement `query` by calling the matching RestAPI method.
    """

    get_schema = AsyncQueryArgumentSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.query(async_query=async_query)

    @abstractmethod
    def query(self, async_query: bool) -> Response:
        ...


class BlockchainTransactionsResource(BaseMethodView):
    delete_schema = BlockchainTransactionDeletionSchema()

    def make_put_schema(self) -> TransactionReferenceAdditionSchema:
        return TransactionReferenceAdditionSchema(
            db=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_put_schema, location='json')
    def put(
            self,
            async_query: bool,
            blockchain: CHAINS_WITH_TRANSACTIONS_TYPE,
            tx_ref: EVMTxHash | Signature,
            associated_address: ChecksumEvmAddress | SolanaAddress,
    ) -> Response:
        return self.rest_api.add_transaction_by_reference(
            async_query=async_query,
            blockchain=blockchain,
            tx_ref=tx_ref,
            associated_address=associated_address,
        )

    def make_post_schema(self) -> TransactionQuerySchema:
        return TransactionQuerySchema(
            database=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_post_schema, location='json_and_query')
    def post(
            self,
            async_query: bool,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            accounts: list[OptionalBlockchainAccount] | None,
    ) -> Response:
        return self.rest_api.refresh_transactions(
            async_query=async_query,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            accounts=accounts,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(
            self,
            chain: CHAINS_WITH_TRANSACTIONS_TYPE | None,
            tx_ref: EVMTxHash | Signature | BTCTxId | None,
    ) -> Response:
        return self.rest_api.delete_blockchain_transaction_data(chain=chain, tx_ref=tx_ref)  # type: ignore[arg-type] # schema ensures chain is included when tx_ref is present.


class EvmTransactionsStatusResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_evm_transactions_status(async_query=async_query)


class LatestBlockchainTransactionTimestampsResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_latest_transaction_timestamps(async_query=async_query)


class EvmTransactionLookupResource(BaseMethodView):
    def make_get_schema(self) -> EvmTransactionLookupSchema:
        return EvmTransactionLookupSchema(
            db=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_get_schema, location='json_and_query')
    def get(
            self,
            async_query: bool,
            tx_hash: EVMTxHash,
            evm_chain: ChainID,
            related_address: ChecksumEvmAddress,
    ) -> Response:
        return self.rest_api.lookup_evm_transaction(
            async_query=async_query,
            tx_hash=tx_hash,
            evm_chain=evm_chain,
            related_address=related_address,
        )


class HistoryStatusSummaryResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_history_status_summary(async_query=async_query)


class TransactionsDecodingResource(BaseMethodView):
    post_schema = PendingTransactionDecodingSchema()
    put_schema = TransactionDecodingSchema()
    get_schema = AsyncQueryArgumentSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(
            self,
            async_query: bool,
            ignore_cache: bool,
            chain: CHAINS_WITH_PENDING_TX_DECODING_TYPE,
    ) -> Response:
        return self.rest_api.decode_transactions(
            async_query=async_query,
            chain=chain,
            force_redecode=ignore_cache,
        )

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json_and_query')
    def put(
            self,
            async_query: bool,
            chain: CHAINS_WITH_TX_DECODING_TYPE,
            tx_refs: list[EVMTxHash | Signature],
            delete_custom: bool,
            custom_indexers_order: list[EvmIndexer] | None = None,
    ) -> Response:
        return self.rest_api.decode_given_transactions(
            async_query=async_query,
            chain=chain,
            tx_refs=tx_refs,
            delete_custom=delete_custom,
            custom_indexers_order=custom_indexers_order,
        )

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_count_transactions_not_decoded(async_query=async_query)


class EthereumAirdropsResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_airdrops(async_query=async_query)


class RpcNodesResource(BaseMethodView):

    get_schema = RpcNodeSchema()
    put_schema = RpcAddNodeSchema()
    post_schema = ConnectToRPCNodes()

    def make_patch_schema(self) -> RpcNodeEditSchema:
        return RpcNodeEditSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    def make_delete_schema(self) -> RpcNodeListDeleteSchema:
        return RpcNodeListDeleteSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, blockchain: SupportedBlockchain) -> Response:
        return self.rest_api.get_rpc_nodes(blockchain=blockchain)

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json_and_query_and_view_args')
    def put(
            self,
            blockchain: SupportedBlockchain,
            name: str,
            endpoint: str,
            owned: bool,
            weight: FVal,
            active: bool,
    ) -> Response:
        node = WeightedNode(
            node_info=NodeName(
                name=name,
                endpoint=endpoint,
                owned=owned,
                blockchain=blockchain,  # type: ignore
            ),
            weight=weight,
            active=active,
        )
        return self.rest_api.add_rpc_node(node=node)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_patch_schema, location='json_and_query_and_view_args')
    def patch(
            self,
            blockchain: SupportedBlockchain,
            identifier: int,
            name: str,
            endpoint: str,
            owned: bool,
            weight: FVal,
            active: bool,
    ) -> Response:
        node = WeightedNode(
            identifier=identifier,
            node_info=NodeName(
                name=name,
                endpoint=endpoint,
                owned=owned,
                blockchain=blockchain,  # type: ignore
            ),
            weight=weight,
            active=active,
        )
        return self.rest_api.update_and_connect_rpc_node(node=node)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_delete_schema, location='json_and_query_and_view_args')
    def delete(
            self,
            blockchain: SupportedBlockchain,
            identifier: int,
    ) -> Response:
        return self.rest_api.delete_rpc_node(identifier=identifier, blockchain=blockchain)

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query_and_view_args')
    def post(self, identifier: int | None, blockchain: SupportedBlockchain) -> Response:
        return self.rest_api.connect_rpc_node(identifier=identifier, blockchain=blockchain)


class ExternalServicesResource(BaseMethodView):

    put_schema = ExternalServicesResourceAddSchema()
    delete_schema = ExternalServicesResourceDeleteSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_external_services()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            services: list[ExternalServiceApiCredentials],
    ) -> Response:
        return self.rest_api.add_external_services(services=services)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, services: list[ExternalService]) -> Response:
        return self.rest_api.delete_external_services(services=services)


class AllBalancesResource(BaseMethodView):

    get_schema = AllBalancesQuerySchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            save_data: bool,
            ignore_errors: bool,
            async_query: bool,
            ignore_cache: bool,
    ) -> Response:
        return self.rest_api.query_all_balances(
            save_data=save_data,
            ignore_errors=ignore_errors,
            async_query=async_query,
            ignore_cache=ignore_cache,
        )


class BanksResource(BaseMethodView):
    """The user's bank connections. Setup takes the credentials a bank's manifest
    declares (see the supported banks endpoint), keyed by slot."""

    put_schema = BanksResourceAddSchema()
    patch_schema = BanksResourceEditSchema()
    delete_schema = ConnectionIdentifierSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_banks()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            name: str,
            connector: BankConnectorType,
            credentials: dict[str, str],
    ) -> Response:
        return self.rest_api.setup_bank(name=name, connector=connector, credentials=credentials)

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            identifier: str,
            new_name: str | None,
            credentials: dict[str, str],
    ) -> Response:
        return self.rest_api.edit_bank(
            identifier=identifier,
            new_name=new_name,
            credentials=credentials,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: str) -> Response:
        return self.rest_api.remove_bank(identifier=identifier)


class SupportedBanksResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_supported_banks()


class SupportedExchangesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_supported_exchanges()


class BankAuthenticationResource(BaseMethodView):
    """Continue a TAN, challenge, or decoupled app-approval request."""

    post_schema = BankAuthenticationSchema()
    delete_schema = ConnectionIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, identifier: str, response: str | None) -> Response:
        return self.rest_api.answer_bank_authentication(identifier, response)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: str) -> Response:
        """Drop the pending challenge, so the next query asks the bank for a fresh one."""
        return self.rest_api.cancel_bank_authentication(identifier)


class BankSyncResource(BaseMethodView):
    """Pull new transactions of one connection, of a bank, or of every bank"""

    post_schema = BankSyncSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(
            self,
            connector: BankConnectorType | None,
            identifier: str | None,
            async_query: bool,
    ) -> Response:
        return self.rest_api.sync_banks(
            connector=connector,
            identifier=identifier,
            async_query=async_query,
        )


class BankBalancesResource(BaseMethodView):

    get_schema = BankBalanceQuerySchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            connector: BankConnectorType | None,
            identifier: str | None,
            async_query: bool,
            ignore_cache: bool,
            value_threshold: FVal | None,
    ) -> Response:
        return self.rest_api.query_bank_balances(
            connector=connector,
            identifier=identifier,
            async_query=async_query,
            ignore_cache=ignore_cache,
            value_threshold=value_threshold,
        )


class ExchangeBalancesResource(BaseMethodView):

    get_schema = ExchangeBalanceQuerySchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            location: LocationIdentifier | None,
            async_query: bool,
            ignore_cache: bool,
            value_threshold: FVal | None,
    ) -> Response:
        return self.rest_api.query_exchange_balances(
            location=location,
            async_query=async_query,
            ignore_cache=ignore_cache,
            value_threshold=value_threshold,
        )


class OwnedAssetsResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.query_owned_assets()


class DatabaseInfoResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_database_info()


class DatabaseBackupsResource(BaseMethodView):

    delete_schema = FileListSchema()
    get_schema = SingleFileSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, file: Path) -> Response:
        return self.rest_api.download_database_backup(filepath=file)

    @require_loggedin_user()
    def put(self) -> Response:
        return self.rest_api.create_database_backup()

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, files: list[Path]) -> Response:
        return self.rest_api.delete_database_backups(files=files)


class AllAssetsResource(BaseMethodView):
    """
    Supports querying of all assets and modification of fiat assets / crypto assets / evm tokens.
    """

    delete_schema = StringIdentifierSchema()

    def make_add_schema(self) -> AssetSchema:
        return AssetSchema(
            identifier_required=False,
            disallowed_asset_types=[AssetType.CUSTOM_ASSET],  # custom assets are handled on a separate endpoint  # noqa: E501
            coingecko=self.rest_api.rotkehlchen.coingecko,
            cryptocompare=self.rest_api.rotkehlchen.cryptocompare,
        )

    def make_edit_schema(self) -> AssetSchema:
        return AssetSchema(
            identifier_required=True,
            disallowed_asset_types=[AssetType.CUSTOM_ASSET],  # custom assets are handled on a separate endpoint  # noqa: E501
            coingecko=self.rest_api.rotkehlchen.coingecko,
            cryptocompare=self.rest_api.rotkehlchen.cryptocompare,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_add_schema, location='json')
    def put(self, asset: AssetWithOracles, is_rebasing: bool | None) -> Response:  # is asset with oracles since we disallow custom assets  # noqa: E501
        return self.rest_api.add_user_asset(asset, is_rebasing)

    @resource_parser.use_kwargs(make_edit_schema, location='json')
    def patch(self, asset: AssetWithOracles, is_rebasing: bool | None) -> Response:  # is asset with oracles since we disallow custom assets  # noqa: E501
        return self.rest_api.edit_user_asset(asset, is_rebasing)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: str) -> Response:
        return self.rest_api.delete_asset(identifier=identifier)


class AssetsDetailsResource(BaseMethodView):
    """Minimal endpoint made only for the MCP server to retrieve asset details by exact id."""

    post_schema = AssetsMappingSchema()

    @use_kwargs(post_schema, location='json')
    def post(self, identifiers: list[str]) -> Response:
        return self.rest_api.get_assets_details(identifiers=identifiers)


class AssetsMappingResource(BaseMethodView):
    post_schema = AssetsMappingSchema()

    @require_loggedin_user()  # since it uses the user DB too
    @use_kwargs(post_schema, location='json')
    def post(self, identifiers: list[str]) -> Response:
        return self.rest_api.get_assets_mappings(identifiers=identifiers)


class AssetsTypesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_asset_types()


class AssetsReplaceResource(BaseMethodView):

    put_schema = AssetsReplaceSchema()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, source_identifier: str, target_asset: Asset) -> Response:
        return self.rest_api.replace_asset(
            source_identifier=source_identifier,
            target_asset=target_asset,
        )


class AssetUpdatesResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()
    post_schema = AssetUpdatesRequestSchema()
    delete_schema = AssetResetRequestSchema()

    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_assets_updates(async_query=async_query)

    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            up_to_version: int | None,
            conflicts: dict[Asset, Literal['remote', 'local']] | None,
    ) -> Response:
        return self.rest_api.perform_assets_updates(
            async_query=async_query,
            up_to_version=up_to_version,
            conflicts=conflicts,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query')
    def delete(
            self,
            async_query: bool,
            reset: Literal['soft', 'hard'],
            ignore_warnings: bool,
    ) -> Response:
        return self.rest_api.rebuild_assets_information(
            async_query=async_query,
            reset=reset,
            ignore_warnings=ignore_warnings,
        )


class SupportedChainsResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_supported_chains()


class BlockchainBalancesResource(BaseMethodView):

    get_schema = BlockchainBalanceQuerySchema()
    post_schema = BlockchainBalanceRefreshSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            blockchain: SupportedBlockchain | None,
            async_query: bool,
            only_cache: bool,
            value_threshold: FVal | None,
            addresses: ListOfBlockchainAddresses | None,
    ) -> Response:
        return self.rest_api.query_blockchain_balances(
            blockchain=blockchain,
            async_query=async_query,
            only_cache=only_cache,
            value_threshold=value_threshold,
            addresses=addresses,
        )

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query_and_view_args')
    def post(
            self,
            blockchain: SupportedBlockchain | None,
            async_query: bool,
            addresses: ListOfBlockchainAddresses | None,
            value_threshold: FVal | None,
    ) -> Response:
        return self.rest_api.refresh_blockchain_balances(
            blockchain=blockchain,
            async_query=async_query,
            addresses=addresses,
            value_threshold=value_threshold,
        )


class ManuallyTrackedBalancesResource(BaseMethodView):

    get_schema = ManualBalanceQuerySchema()
    put_schema = ManuallyTrackedBalancesAddSchema()
    patch_schema = ManuallyTrackedBalancesEditSchema()
    delete_schema = ManuallyTrackedBalancesDeleteSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool, value_threshold: FVal | None) -> Response:
        return self.rest_api.get_manually_tracked_balances(
            async_query=async_query,
            value_threshold=value_threshold,
        )

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, async_query: bool, balances: list[ManuallyTrackedBalance]) -> Response:
        return self.rest_api.add_manually_tracked_balances(async_query=async_query, data=balances)

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, async_query: bool, balances: list[ManuallyTrackedBalance]) -> Response:
        return self.rest_api.edit_manually_tracked_balances(async_query=async_query, data=balances)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, async_query: bool, ids: list[int]) -> Response:
        return self.rest_api.remove_manually_tracked_balances(
            async_query=async_query,
            ids=ids,
        )


class TagsResource(BaseMethodView):

    put_schema = TagSchema(color_required=True)
    patch_schema = TagSchema(color_required=False)
    delete_schema = NameDeleteSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_tags()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            name: str,
            new_name: str | None,
            description: str | None,
            background_color: HexColorCode,
            foreground_color: HexColorCode,
    ) -> Response:
        _ = new_name
        return self.rest_api.add_tag(
            name=name,
            description=description,
            background_color=background_color,
            foreground_color=foreground_color,
        )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            name: str,
            new_name: str | None,
            description: str | None,
            background_color: HexColorCode | None,
            foreground_color: HexColorCode | None,
    ) -> Response:
        return self.rest_api.edit_tag(
            name=name,
            new_name=new_name,
            description=description,
            background_color=background_color,
            foreground_color=foreground_color,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, name: str) -> Response:
        return self.rest_api.delete_tag(name=name)


class EventsOnlineQueryResource(BaseMethodView):

    post_schema = EventsOnlineQuerySchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, async_query: bool, query_type: HistoryEventQueryType) -> Response:
        return self.rest_api.query_online_events(
            async_query=async_query,
            query_type=query_type,
        )


class ExchangeEventsQueryResource(BaseMethodView):

    post_schema = ExchangeEventsQuerySchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            location: LocationIdentifier | None,
            identifier: str | None,
            async_query: bool,
    ) -> Response:
        return self.rest_api.query_exchange_history_events(
            location=location,
            identifier=identifier,
            async_query=async_query,
        )


class ExchangeEventsRangeQueryResource(BaseMethodView):

    post_schema = ExchangeEventsRangeQuerySchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            identifier: str,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            async_query: bool,
    ) -> Response:
        return self.rest_api.query_exchange_history_events_in_range(
            identifier=identifier,
            start_ts=from_timestamp,
            end_ts=to_timestamp,
            async_query=async_query,
        )


class HistorySkippedExternalEventResource(BaseMethodView):

    put_schema = SkippedExternalEventsExportSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_skipped_external_events_summary()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, directory_path: Path) -> Response:
        return self.rest_api.export_skipped_external_events(directory_path=directory_path)

    @require_loggedin_user()
    def patch(self) -> Response:
        return self.rest_api.export_skipped_external_events(directory_path=None)

    @require_loggedin_user()
    def post(self) -> Response:
        return self.rest_api.reprocess_skipped_external_events()


class HistoryEventResource(BaseMethodView):

    post_schema = HistoryEventSchema()
    delete_schema = HistoryEventsDeletionSchema()

    def make_put_schema(self) -> CreateHistoryEventSchema:
        return CreateHistoryEventSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    def make_patch_schema(self) -> EditHistoryEventSchema:
        return EditHistoryEventSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, filter_query: HistoryBaseEntryFilterQuery, aggregate_by_group_ids: bool) -> Response:  # noqa: E501
        return self.rest_api.get_history_events(filter_query=filter_query, aggregate_by_group_ids=aggregate_by_group_ids)  # noqa: E501

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_put_schema, location='json')
    def put(self, events: list[HistoryBaseEntry]) -> Response:
        return self.rest_api.add_history_events(events)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_patch_schema, location='json')
    def patch(self, events: list[HistoryBaseEntry], identifiers: list[int] | None = None) -> Response:  # noqa: E501
        return self.rest_api.edit_history_events(events, identifiers)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            force_delete: bool,
            requested_identifiers: list[int] | None,
    ) -> Response:
        return self.rest_api.delete_history_events(
            filter_query=filter_query,
            force_delete=force_delete,
            requested_identifiers=requested_identifiers,
        )


class CsvImportedEventsResource(BaseMethodView):
    schema = CsvImportedEventsSchema()

    @require_loggedin_user()
    @use_kwargs(schema, location='query')
    def get(self, location: LocationIdentifier | None) -> Response:
        return self.rest_api.get_csv_imported_events_summary(location=location)

    @require_loggedin_user()
    @use_kwargs(schema, location='json')
    def delete(self, location: LocationIdentifier | None) -> Response:
        return self.rest_api.purge_csv_imported_events(location=location)


class UsersResource(BaseMethodView):

    put_schema = NewUserSchema()

    def get(self) -> Response:
        return self.rest_api.get_users()

    @use_kwargs(put_schema, location='json')
    def put(
            self,
            async_query: bool,
            name: str,
            password: str,
            premium_api_key: str,
            premium_api_secret: str,
            sync_database: bool,
            initial_settings: ModifiableDBSettings | None,
    ) -> Response:
        return self.rest_api.create_new_user(
            async_query=async_query,
            name=name,
            password=password,
            premium_api_key=premium_api_key,
            premium_api_secret=premium_api_secret,
            sync_database=sync_database,
            initial_settings=initial_settings,
        )


class UsersByNameResource(BaseMethodView):
    patch_schema = UserActionSchema()
    post_schema = UserActionLoginSchema()

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json_and_view_args')
    def patch(
            self,
            name: str,
            action: str | None,
            premium_api_key: str,
            premium_api_secret: str,
    ) -> Response:
        if action == 'logout':
            return self.rest_api.user_logout(name=name)

        return self.rest_api.user_set_premium_credentials(
            name=name,
            api_key=premium_api_key,
            api_secret=premium_api_secret,
        )

    @use_kwargs(post_schema, location='json_and_view_args')
    def post(
            self,
            async_query: bool,
            name: str,
            password: str,
            sync_approval: Literal['yes', 'no', 'unknown'],
            resume_from_backup: bool,
    ) -> Response:
        return self.rest_api.user_login(
            async_query=async_query,
            name=name,
            password=password,
            sync_approval=sync_approval,
            resume_from_backup=resume_from_backup,
        )


class UserAuthenticateResource(BaseMethodView):
    post_schema = UserAuthenticateSchema()

    @use_kwargs(post_schema, location='json_and_view_args')
    def post(self, name: str, password: str) -> Response:
        return self.rest_api.authenticate_user(name=name, password=password)


class MCPTokenResource(BaseMethodView):
    def post(self) -> Response:
        return self.rest_api.issue_mcp_token()


class SessionValidateResource(BaseMethodView):
    def get(self) -> Response:
        return self.rest_api.validate_session()


class UserPasswordChangeResource(BaseMethodView):
    patch_schema = UserPasswordChangeSchema

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            name: str,
            current_password: str,
            new_password: str,
    ) -> Response:
        return self.rest_api.user_change_password(
            name=name,
            current_password=current_password,
            new_password=new_password,
        )


class UserPremiumKeyResource(BaseMethodView):

    @require_premium_user(active_check=False)
    def delete(self) -> Response:
        return self.rest_api.user_premium_key_remove()


class UserPremiumSyncResource(BaseMethodView):
    get_schema = AsyncQueryArgumentSchema()
    put_schema = UserPremiumSyncSchema()
    delete_schema = DeleteRemoteBackupSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.query_remote_backup(async_query=async_query)

    @use_kwargs(put_schema, location='json_and_view_args')
    def put(self, async_query: bool, action: Literal['upload', 'download']) -> Response:
        return self.rest_api.sync_data(
            async_query=async_query,
            action=action,
        )

    @require_premium_user(active_check=False)
    @use_kwargs(delete_schema, location='json')
    def delete(self, async_query: bool, data_hash: str, disable_sync: bool) -> Response:
        return self.rest_api.delete_remote_backup(
            async_query=async_query,
            data_hash=data_hash,
            disable_sync=disable_sync,
        )


class StatisticsAddressInteractionsResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.query_address_interactions()


class StatisticsNetvalueResource(BaseMethodView):

    get_schema = StatisticsNetValueSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, include_nfts: bool) -> Response:
        return self.rest_api.query_netvalue_data(include_nfts=include_nfts)


class StatisticsAssetBalanceResource(BaseMethodView):

    post_schema = StatisticsAssetBalanceSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            asset: Asset | None,
            collection_id: int | None,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        return self.rest_api.query_timed_balances_data(
            asset=asset,  # note that from marshmallow asset and collection_id are guaranteed to exist and be mutually exclusive  # noqa: E501
            collection_id=collection_id,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )


class StatisticsValueDistributionResource(BaseMethodView):

    get_schema = StatisticsValueDistributionSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, distribution_by: str) -> Response:
        return self.rest_api.query_value_distribution_data(
            distribution_by=distribution_by,
        )


class StatisticsRendererResource(BaseMethodView):

    @require_premium_user(active_check=False)
    def get(self) -> Response:
        return self.rest_api.query_premium_components()


class MessagesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_messages()


class HistoryStatusResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_history_status()


class HistoryProcessingResource(BaseMethodView):

    get_schema = HistoryProcessingSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            async_query: bool,
    ) -> Response:
        return self.rest_api.process_history(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            async_query=async_query,
        )


class HistoryProcessingDebugResource(BaseMethodView):
    post_schema = HistoryProcessingExportSchema()
    upload_schema = AsyncFilePathSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            directory_path: Path | None,
            async_query: bool,
    ) -> Response:
        return self.rest_api.get_history_debug(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            directory_path=directory_path,
            async_query=async_query,
        )

    if getattr(sys, 'frozen', False) is False:
        @require_loggedin_user()
        @use_kwargs(upload_schema, location='json')
        def put(self, async_query: bool, filepath: Path) -> Response:
            return self.rest_api.import_history_debug(
                async_query=async_query,
                filepath=filepath,
            )

        @require_loggedin_user()
        @use_kwargs(upload_schema, location='form_and_file')
        def patch(self, async_query: bool, filepath: Path) -> Response:
            return self.rest_api.import_history_debug(
                async_query=async_query,
                filepath=filepath,
            )


class AccountingRulesImportResource(BaseMethodView):
    upload_schema = AsyncFilePathSchema()

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='json')
    def put(self, async_query: bool, filepath: Path) -> Response:
        return self.rest_api.import_accounting_rules(
            async_query=async_query,
            filepath=filepath,
        )

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='form_and_file')
    def patch(self, async_query: bool, filepath: Path) -> Response:
        return self.rest_api.import_accounting_rules(
            async_query=async_query,
            filepath=filepath,
        )


class AccountingRulesExportResource(BaseMethodView):
    post_schema = AsyncDirectoryPathSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, async_query: bool, directory_path: Path | None) -> Response:
        return self.rest_api.export_accounting_rules(
            async_query=async_query,
            directory_path=directory_path,
        )


class HistoryActionableItemsResource(BaseMethodView):
    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_history_actionable_items()


class AccountingReportsResource(BaseMethodView):

    get_schema = AccountingReportsSchema(required_report_id=False)
    delete_schema = AccountingReportsSchema(required_report_id=True)

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, report_id: int | None) -> Response:
        return self.rest_api.get_pnl_reports(report_id=report_id)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='view_args')
    def delete(self, report_id: int) -> Response:
        return self.rest_api.purge_pnl_report_data(report_id=report_id)


class AccountingReportDataResource(BaseMethodView):

    post_schema = AccountingReportDataSchema()

    @require_loggedin_user()
    @ignore_kwarg_parser.use_kwargs(post_schema, location='json_and_query_and_view_args')
    def post(self, filter_query: ReportDataFilterQuery) -> Response:
        return self.rest_api.get_report_data(filter_query=filter_query)


class AccountingReportExportResource(BaseMethodView):

    get_schema = AccountingReportExportSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(self, report_id: int, directory_path: Path) -> Response:
        return api_response(
            self.rest_api.history_service.export_pnl_report_csv(
                report_id=report_id,
                directory_path=directory_path,
            ),
        )


class AccountingReportDownloadResource(BaseMethodView):

    get_schema = AccountingReportsSchema(required_report_id=True)

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, report_id: int) -> Response:
        response = self.rest_api.history_service.download_pnl_report_csv(report_id=report_id)
        if isinstance(response, Response):
            return response
        return api_response(response)


class PeriodicDataResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.query_periodic_data()


class EvmAccountsResource(BaseMethodView):

    post_schema = AsyncQueryArgumentSchema()

    def make_put_schema(self) -> EvmAccountsPutSchema:
        return EvmAccountsPutSchema(
            self.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
        )

    @require_loggedin_user()
    @resource_parser.use_args(
        make_put_schema,
        location='json_and_query',
        allow_async_validation=True,
        as_kwargs=True,
    )
    @allow_async_validation()
    def put(self, accounts: list[dict[str, Any]]) -> ApiResult:
        account_data = [
            SingleBlockchainAccountData[ChecksumEvmAddress](
                address=entry['address'],
                label=entry['label'],
                tags=entry['tags'],
            ) for entry in accounts
        ]
        return self.rest_api.add_evm_accounts(account_data=account_data)

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, async_query: bool) -> Response:
        return self.rest_api.refresh_evm_accounts(async_query=async_query)


class BlockchainsAccountsResource(BaseMethodView):

    get_schema = BlockchainAccountsGetSchema()

    def make_put_schema(self) -> BlockchainAccountsPutSchema:
        return BlockchainAccountsPutSchema(
            self.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
        )

    def make_patch_schema(self) -> BlockchainAccountsPatchSchema:
        return BlockchainAccountsPatchSchema(
            self.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
        )

    def make_delete_schema(self) -> BlockchainAccountsDeleteSchema:
        return BlockchainAccountsDeleteSchema(
            self.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
        )

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, blockchain: SupportedBlockchain) -> Response:
        return self.rest_api.get_blockchain_accounts(blockchain=blockchain)

    @require_loggedin_user()
    @resource_parser.use_args(make_put_schema, location='json_and_view_args', allow_async_validation=True, as_kwargs=True)  # noqa: E501
    @allow_async_validation()
    def put(
            self,
            blockchain: SupportedBlockchain,
            accounts: list[dict[str, Any]],
    ) -> ApiResult:
        account_data = [
            SingleBlockchainAccountData(
                address=entry['address'],
                label=entry['label'],
                tags=entry['tags'],
            ) for entry in accounts
        ]
        return self.rest_api.add_single_blockchain_accounts(
            chain=blockchain,
            account_data=account_data,
        )

    @require_loggedin_user()
    @resource_parser.use_args(make_patch_schema, location='json_and_view_args', allow_async_validation=True, as_kwargs=True)  # noqa: E501
    @allow_async_validation()
    def patch(
            self,
            accounts: list[dict[str, Any]],
            blockchain: SupportedBlockchain,
    ) -> ApiResult:
        account_data = [
            SingleBlockchainAccountData(
                address=entry['address'],
                label=entry['label'],
                tags=entry['tags'],
            ) for entry in accounts
        ]
        return self.rest_api.edit_single_blockchain_accounts(
            blockchain=blockchain,
            account_data=account_data,
        )

    @require_loggedin_user()
    @resource_parser.use_args(make_delete_schema, location='json_and_view_args', allow_async_validation=True, as_kwargs=True)  # noqa: E501
    @allow_async_validation()
    def delete(
            self,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
    ) -> ApiResult:
        return self.rest_api.remove_single_blockchain_accounts(
            blockchain=blockchain,
            accounts=accounts,
        )


class GnosisPayNonceResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @require_premium_capability(capability_name=GNOSIS_PAY_CAPABILITY, pretty_name='Gnosis Pay')
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.fetch_gnosis_pay_nonce(async_query=async_query)


class GnosisPayTokenResource(BaseMethodView):

    post_schema = GnosisPaySiweChallengeSchema()

    @require_premium_capability(capability_name=GNOSIS_PAY_CAPABILITY, pretty_name='Gnosis Pay')
    @use_kwargs(post_schema, location='json')
    def post(self, message: str, signature: str, async_query: bool) -> Response:
        return self.rest_api.verify_gnosis_pay_siwe_signature(
            message=message,
            signature=signature,
            async_query=async_query,
        )


class GnosisPaySafeAdminsResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @require_premium_capability(capability_name=GNOSIS_PAY_CAPABILITY, pretty_name='Gnosis Pay')
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_gnosis_pay_safe_admin_addresses(async_query=async_query)


class GnosisPaySafeMigrationResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @require_premium_capability(capability_name=GNOSIS_PAY_CAPABILITY, pretty_name='Gnosis Pay')
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_gnosis_pay_safe_migration(async_query=async_query)


class ChainTypeAccountResource(BaseMethodView):

    @require_loggedin_user()
    @use_kwargs(ChainTypeAccountSchema(), location='json_and_view_args')
    def patch(
            self,
            chain_type: ChainType,  # pylint: disable=unused-argument
            accounts: list[dict[str, Any]],
            async_query: bool,
    ) -> Response:
        account_data = [
            SingleBlockchainAccountData(
                address=entry['address'],
                label=entry['label'],
                tags=entry['tags'],
            ) for entry in accounts
        ]
        return self.rest_api.edit_chain_type_accounts_labels(
            async_query=async_query,
            accounts=account_data,
        )

    @require_loggedin_user()
    @use_kwargs(BlockchainTypeAccountsDeleteSchema(), location='json_and_view_args')
    def delete(
            self,
            chain_type: ChainType,
            accounts: ListOfBlockchainAddresses,
            async_query: bool,
    ) -> Response:
        return self.rest_api.remove_chain_type_accounts(
            async_query=async_query,
            chain_type=chain_type,
            accounts=accounts,
        )


class BTCXpubResource(BaseMethodView):

    get_schema = XpubBalancesSchema()
    put_schema = XpubAddSchema()
    delete_schema = BaseXpubSchema()
    patch_schema = XpubPatchSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            xpub: HDKey,
            derivation_path: str | None,
            async_query: bool,
            ignore_cache: bool,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> Response:
        return self.rest_api.get_xpub_balances(
            xpub_data=XpubData(
                xpub=xpub,
                blockchain=blockchain,
                derivation_path=derivation_path,
                label=None,
                tags=None,
            ),
            async_query=async_query,
            ignore_cache=ignore_cache,
        )

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json_and_view_args')
    def put(
            self,
            xpub: HDKey,
            derivation_path: str | None,
            label: str | None,
            tags: list[str] | None,
            async_query: bool,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> Response:
        return self.rest_api.add_xpub(
            xpub_data=XpubData(
                xpub=xpub,
                blockchain=blockchain,
                derivation_path=derivation_path,
                label=label,
                tags=tags,
            ),
            async_query=async_query,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_view_args')
    def delete(
            self,
            xpub: HDKey,
            derivation_path: str | None,
            async_query: bool,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> Response:
        return self.rest_api.delete_xpub(
            xpub_data=XpubData(
                xpub=xpub,
                blockchain=blockchain,
                derivation_path=derivation_path,
                label=None,
                tags=None,
            ),
            async_query=async_query,
        )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json_and_view_args')
    def patch(
            self,
            xpub: HDKey,
            derivation_path: str | None,
            label: str | None,
            tags: list[str] | None,
            blockchain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
    ) -> Response:
        return self.rest_api.edit_xpub(
            xpub_data=XpubData(
                xpub=xpub,
                blockchain=blockchain,
                derivation_path=derivation_path,
                label=label,
                tags=tags,
            ),
        )


class IgnoredAssetsResource(BaseMethodView):

    modify_schema = IgnoredAssetsSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_ignored_assets()

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def put(self, assets: list[Asset]) -> Response:
        return self.rest_api.add_ignored_assets(assets_to_ignore=assets)

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def delete(self, assets: list[Asset]) -> Response:
        return self.rest_api.remove_ignored_assets(assets=assets)


class ValuationExcludedAssetsResource(BaseMethodView):

    put_schema = ValuationExcludedAssetsSchema()
    delete_schema = ValuationExcludedAssetsRemoveSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_valuation_excluded_assets()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, assets: list[Asset]) -> Response:
        return self.rest_api.modify_valuation_excluded_assets(
            asset_ids=[asset.identifier for asset in assets],
            exclude=True,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, assets: list[str]) -> Response:
        return self.rest_api.modify_valuation_excluded_assets(asset_ids=assets, exclude=False)


class IgnoredActionsResource(BaseMethodView):

    modify_schema = IgnoredActionsModifySchema()

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def put(self, data: list[str]) -> Response:
        return self.rest_api.add_ignored_action_ids(action_ids=data)

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def delete(self, data: list[str]) -> Response:
        return self.rest_api.remove_ignored_action_ids(action_ids=data)


class QueriedAddressesResource(BaseMethodView):

    modify_schema = QueriedAddressesSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_queried_addresses_per_module()

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def put(self, module: ModuleName, address: ChecksumEvmAddress) -> Response:
        return self.rest_api.add_queried_address_per_module(module=module, address=address)

    @require_loggedin_user()
    @use_kwargs(modify_schema, location='json')
    def delete(self, module: ModuleName, address: ChecksumEvmAddress) -> Response:
        return self.rest_api.remove_queried_address_per_module(module=module, address=address)


class LidoCsmNodeOperatorResource(BaseMethodView):

    def get_schema(self) -> LidoCsmNodeOperatorSchema:
        return LidoCsmNodeOperatorSchema()

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_lido_csm_node_operators()

    @require_loggedin_user()
    @resource_parser.use_kwargs(get_schema, location='json')
    def put(
            self,
            address: ChecksumEvmAddress,
            node_operator_id: int,
            staking_module: LidoCsmStakingModule,
    ) -> Response:
        return self.rest_api.add_lido_csm_node_operator(
            address=address,
            node_operator_id=node_operator_id,
            staking_module=staking_module,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(get_schema, location='json')
    def delete(
            self,
            address: ChecksumEvmAddress,
            node_operator_id: int,
            staking_module: LidoCsmStakingModule,
    ) -> Response:
        return self.rest_api.remove_lido_csm_node_operator(
            address=address,
            node_operator_id=node_operator_id,
            staking_module=staking_module,
        )


class LidoCsmMetricsResource(BaseMethodView):

    @require_loggedin_user()
    def post(self) -> Response:
        """Refresh metrics for all tracked node operators.

        This endpoint ignores the request body and triggers a refresh for all
        node operators. Returns the refreshed operator objects.
        """
        return self.rest_api.refresh_lido_csm_metrics()


class InfoResource(BaseMethodView):

    get_schema = AppInfoSchema()

    @use_kwargs(get_schema, location='json_and_query')
    def get(self, check_for_updates: bool) -> Response:
        return self.rest_api.get_info(check_for_updates=check_for_updates)


class PingResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.ping()


class DataImportPreflightResource(BaseMethodView):
    """How the location values of a file resolve, so unknown ones can be mapped first"""
    upload_schema = DataImportPreflightSchema()

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='json')
    def put(
            self,
            source: DataImportSource,
            file: Path,
            location_mappings: dict[str, LocationIdentifier] | None,
    ) -> Response:
        return self.rest_api.import_preflight(
            source=source,
            filepath=file,
            location_mappings=location_mappings,
        )

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='form_and_file')
    def post(
            self,
            source: DataImportSource,
            file: FileStorage,
            location_mappings: dict[str, LocationIdentifier] | None,
    ) -> Response:
        return self.rest_api.import_preflight(
            source=source,
            filepath=file,
            location_mappings=location_mappings,
        )


class DataImportResource(BaseMethodView):

    upload_schema = DataImportSchema()

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='json')
    def put(
            self,
            async_query: bool,
            source: DataImportSource,
            file: Path,
            **kwargs: Any,
    ) -> Response:
        return self.rest_api.import_data(
            source=source,
            filepath=file,
            async_query=async_query,
            **kwargs,
        )

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='form_and_file')
    def post(
            self,
            async_query: bool,
            source: DataImportSource,
            file: FileStorage,
            **kwargs: Any,
    ) -> Response:
        return self.rest_api.import_data(
            source=source,
            filepath=file,
            async_query=async_query,
            **kwargs,
        )


class SolanaStakeAccountsResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_solana_stake_accounts(async_query=async_query)


class HyperliquidStakingSummariesResource(AsyncQueryResource):

    def query(self, async_query: bool) -> Response:
        return self.rest_api.get_hyperliquid_staking_summaries(async_query=async_query)


class Eth2ValidatorsResource(BaseMethodView):

    patch_schema = Eth2ValidatorPatchSchema()
    put_schema = Eth2ValidatorPutSchema()
    delete_schema = Eth2ValidatorDeleteSchema()

    def make_get_schema(self) -> Eth2ValidatorsGetSchema:
        return Eth2ValidatorsGetSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_get_schema, location='json_and_query')
    def get(
            self,
            async_query: bool,
            ignore_cache: bool,
            validator_indices: set[int] | None,
    ) -> Response:
        return self.rest_api.get_eth2_validators(
            async_query=async_query,
            ignore_cache=ignore_cache,
            validator_indices=validator_indices,
        )

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            validator_index: int | None,
            public_key: Eth2PubKey | None,
            ownership_percentage: FVal,
            async_query: bool,
    ) -> Response:
        return self.rest_api.add_eth2_validator(
            validator_index=validator_index,
            public_key=public_key,
            ownership_proportion=ownership_percentage,
            async_query=async_query,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, validators: list[int]) -> Response:
        return self.rest_api.delete_eth2_validator(validators=validators)

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, validator_index: int, ownership_percentage: FVal) -> Response:
        return self.rest_api.edit_eth2_validator(
            validator_index=validator_index,
            ownership_proportion=ownership_percentage,
        )


class Eth2StakePerformanceResource(BaseMethodView):

    def make_put_schema(self) -> Eth2StakePerformanceSchema:
        return Eth2StakePerformanceSchema(
            dbhandler=self.rest_api.rotkehlchen.data.db,
        )

    @require_premium_user(active_check=False)
    @resource_parser.use_kwargs(make_put_schema, location='json_and_query')
    def put(
            self,
            async_query: bool,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            limit: int,
            offset: int,
            ignore_cache: bool,
            addresses: list[ChecksumEvmAddress] | None,
            validator_indices: list[int] | None,
            status: PerformanceStatusFilter,
    ) -> Response:
        return self.rest_api.get_eth2_staking_performance(
            async_query=async_query,
            from_ts=from_timestamp,
            to_ts=to_timestamp,
            limit=limit,
            offset=offset,
            ignore_cache=ignore_cache,
            addresses=addresses,
            validator_indices=validator_indices,
            status=status,
        )


class Eth2StakingEventsResource(BaseMethodView):
    delete_schema = Eth2StakingEventsResetSchema()

    def make_put_schema(self) -> Eth2StakingEventsDecodingSchema:
        return Eth2StakingEventsDecodingSchema(
            database=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, entry_type: Literal[HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT]) -> Response:  # noqa: E501
        return self.rest_api.reset_eth_staking_data(entry_type=entry_type)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_put_schema, location='json')
    def put(self, async_query: bool, block_numbers: list[int] | None) -> Response:
        return self.rest_api.redecode_eth2_block_events(
            async_query=async_query,
            block_numbers=block_numbers,
        )


class RefetchStakingEventsResource(BaseMethodView):

    def make_post_schema(self) -> RefetchStakingEventsSchema:
        return RefetchStakingEventsSchema(database=self.rest_api.rotkehlchen.data.db)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(
            self,
            async_query: bool,
            entry_type: Literal[HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT],  # noqa: E501
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            validator_indices: list[int],
            addresses: list[ChecksumEvmAddress],
    ) -> Response:
        return self.rest_api.refetch_staking_events(
            async_query=async_query,
            entry_type=entry_type,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            validator_indices=validator_indices,
            addresses=addresses,
        )


class NamedEthereumModuleDataResource(BaseMethodView):
    delete_schema = NamedEthereumModuleDataSchema()

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='view_args')
    def delete(self, module_name: ModuleName) -> Response:
        return self.rest_api.purge_module_data(module_name=module_name)


class EthereumModuleDataResource(BaseMethodView):

    def delete(self) -> Response:
        return self.rest_api.purge_module_data(module_name=None)


class EthereumModuleResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.supported_modules()


class LiquityTrovesResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_liquity_troves(async_query=async_query)


class LiquityStakingResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_liquity_staked(async_query=async_query)


class EvmModuleBalancesResource(BaseMethodView):

    get_schema = ModuleBalanceProcessingSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            module: ModuleWithBalances,
            async_query: bool,
    ) -> Response:
        if module in (
            ModuleWithBalances.SUSHISWAP,
            ModuleWithBalances.BALANCER,
        ):
            return self.rest_api.get_amm_platform_balances(
                async_query=async_query,
                module=module.serialize(),
            )

        # this shouldn't happen since we have validation in marshmallow
        return api_response(FailResult(
            'unknown module provided for balances',
            HTTPStatus.BAD_REQUEST,
            FailureCause.INVALID_INPUT,
        ))


class EvmModuleBalancesWithVersionResource(BaseMethodView):

    get_schema = ModuleBalanceWithVersionProcessingSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            module: ModuleWithBalances,
            version: int,
            async_query: bool,
    ) -> Response:
        if module != ModuleWithBalances.UNISWAP:
            return api_response(FailResult(
                'unknown module provided for balances',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        if version == 2:
            return self.rest_api.get_amm_platform_balances(
                async_query=async_query,
                module=module.serialize(),
            )

        # this shouldn't happen since we have validation in marshmallow
        return api_response(FailResult(
            'unknown module provided for balances',
            HTTPStatus.BAD_REQUEST,
            FailureCause.INVALID_INPUT,
        ))


class ModuleStatsResource(BaseMethodView):

    get_schema = ModuleHistoryProcessingSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            module: ModuleWithStats,
            async_query: bool,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        if module == ModuleWithStats.LIQUITY:
            return self.rest_api.get_liquity_stats(async_query=async_query)

        # this shouldn't happen since we have validation in marshmallow
        return api_response(FailResult(
            'unknown module provided for balances',
            HTTPStatus.BAD_REQUEST,
            FailureCause.INVALID_INPUT,
        ))


class LiquityStabilityPoolResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_liquity_stability_pool_positions(async_query=async_query)


class WatchersResource(BaseMethodView):

    put_schema = WatchersAddSchema
    patch_schema = WatchersEditSchema
    delete_schema = WatchersDeleteSchema

    @require_premium_user(active_check=False)
    def get(self) -> Response:
        return self.rest_api.get_watchers()

    @require_premium_user(active_check=False)
    @use_kwargs(put_schema, location='json')
    def put(self, watchers: list[dict[str, Any]]) -> Response:
        return self.rest_api.add_watchers(watchers=watchers)

    @require_premium_user(active_check=False)
    @use_kwargs(patch_schema, location='json')
    def patch(self, watchers: list[dict[str, Any]]) -> Response:
        return self.rest_api.edit_watchers(watchers=watchers)

    @require_premium_user(active_check=False)
    @use_kwargs(delete_schema, location='json')
    def delete(self, watchers: list[str]) -> Response:
        return self.rest_api.delete_watchers(watchers=watchers)


def upload_suffix(file: FileStorage, default: str) -> str:
    """The extension of an uploaded file, the only part of its client-supplied name
    that is used. The rest is untrusted: an absolute path or a `..` joined onto a
    directory would put the saved file anywhere on disk."""
    return Path(file.filename or '').suffix or default


class AssetIconsResource(BaseMethodView):

    patch_schema = SingleAssetWithOraclesIdentifierSchema()
    upload_schema = AssetIconUploadSchema()

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='json')
    def put(self, asset: Asset, file: Path) -> Response:
        return self.rest_api.upload_asset_icon(asset=asset, filepath=file)

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='icon_upload')
    def post(self, asset: Asset, file: FileStorage) -> Response:
        with TemporaryDirectory() as temp_directory:
            filepath = Path(temp_directory) / f'icon{upload_suffix(file, ".png")}'
            file.save(str(filepath))
            return self.rest_api.upload_asset_icon(asset=asset, filepath=filepath)

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, asset: AssetWithOracles) -> Response:
        return self.rest_api.refresh_asset_icon(asset=asset)


class ConnectorAssetMappingsResource(BaseMethodView):
    post_schema = ConnectorAssetMappingsPostSchema()
    put_and_patch_schema = ConnectorAssetMappingsUpdateSchema()
    delete_schema = ConnectorAssetMappingsDeleteSchema()

    @use_kwargs(post_schema, location='json')
    def post(self, filter_query: ConnectorAssetMappingsFilterQuery) -> Response:
        return self.rest_api.query_asset_mappings_by_type(
            mapping_type='connector',
            filter_query=filter_query,
            dict_keys=('asset', 'connector', 'connector_symbol'),
            query_columns='local_id, connector, exchange_symbol',
            connector_or_counterparty_reader_callback=lambda entry: entry,
        )

    @use_kwargs(put_and_patch_schema, location='json')
    def put(
            self,
            entries: list[ConnectorAssetMappingUpdateEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.add_connector_asset_mappings,
            entries=entries,
        )

    @use_kwargs(put_and_patch_schema, location='json')
    def patch(
            self,
            entries: list[ConnectorAssetMappingUpdateEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.update_connector_asset_mappings,
            entries=entries,
        )

    @use_kwargs(delete_schema, location='json')
    def delete(
            self,
            entries: list[ConnectorAssetMappingDeleteEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.delete_connector_asset_mappings,
            entries=entries,
        )


class ConnectorAssetMappingsResolveResource(BaseMethodView):
    post_schema = ConnectorSymbolsResolveSchema()

    @use_kwargs(post_schema, location='json')
    def post(self, entries: list[tuple[LocationIdentifier, str]]) -> Response:
        return self.rest_api.resolve_connector_symbols(entries=entries)


class CounterpartyAssetMappingsResource(BaseMethodView):
    def make_delete_schema(self) -> Any:
        return create_counterparty_asset_mappings_schema(
            entry_schema_class=CounterpartyAssetMappingDeleteEntrySchema,
            chain_aggregator=self.rest_api.rotkehlchen.chains_aggregator,
        )

    def make_put_patch_schema(self) -> Any:
        return create_counterparty_asset_mappings_schema(
            entry_schema_class=CounterpartyAssetMappingUpdateEntrySchema,
            chain_aggregator=self.rest_api.rotkehlchen.chains_aggregator,
        )

    def make_post_schema(self) -> CounterpartyAssetMappingsPostSchema:
        return CounterpartyAssetMappingsPostSchema(
            chain_aggregator=self.rest_api.rotkehlchen.chains_aggregator,
        )

    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(self, filter_query: CounterpartyAssetMappingsFilterQuery) -> Response:
        return self.rest_api.query_asset_mappings_by_type(
            filter_query=filter_query,
            mapping_type='counterparty',
            query_columns='local_id, counterparty, symbol',
            connector_or_counterparty_reader_callback=lambda x: x,
            dict_keys=('asset', 'counterparty', 'counterparty_symbol'),
        )

    @resource_parser.use_kwargs(make_put_patch_schema, location='json')
    def put(
            self,
            entries: list[CounterpartyAssetMappingUpdateEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.add_counterparty_asset_mappings,
            entries=entries,
        )

    @resource_parser.use_kwargs(make_put_patch_schema, location='json')
    def patch(
            self,
            entries: list[CounterpartyAssetMappingUpdateEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.update_counterparty_asset_mappings,
            entries=entries,
        )

    @resource_parser.use_kwargs(make_delete_schema, location='json')
    def delete(
            self,
            entries: list[CounterpartyAssetMappingDeleteEntry],
    ) -> Response:
        return self.rest_api.perform_asset_mapping_operation(
            mapping_fn=GlobalDBHandler.delete_counterparty_asset_mappings,
            entries=entries,
        )


class AllLatestAssetsPriceResource(BaseMethodView):

    post_schema = ManualPriceRegisteredSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, from_asset: Asset | None, to_asset: Asset | None) -> Response:
        return self.rest_api.get_manual_latest_prices(from_asset=from_asset, to_asset=to_asset)


class LatestAssetsPriceResource(BaseMethodView):

    put_schema = ManualPriceSchema()
    post_schema = CurrentAssetsPriceSchema()
    delete_schema = SingleAssetIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
    ) -> Response:
        return self.rest_api.add_manual_latest_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
        )

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            assets: list[AssetWithNameAndType],
            target_asset: Asset,
            ignore_cache: bool,
            async_query: bool,
    ) -> Response:
        return self.rest_api.get_current_assets_price(
            assets=assets,
            target_asset=target_asset,
            ignore_cache=ignore_cache,
            async_query=async_query,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, asset: Asset) -> Response:
        return self.rest_api.delete_manual_latest_price(asset=asset)


class HistoricalAssetsPriceResource(BaseMethodView):

    post_schema = HistoricalAssetsPriceSchema()
    put_schema = TimedHistoricalPriceSchema()
    patch_schema = TimedHistoricalPriceSchema()
    get_schema = ManualPriceRegisteredSchema()
    delete_schema = HistoricalPriceDeleteSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            async_query: bool,
            only_cache_period: int | None = None,
    ) -> Response:
        return self.rest_api.get_historical_assets_price(
            only_cache_period=only_cache_period,
            assets_timestamp=assets_timestamp,
            target_asset=target_asset,
            async_query=async_query,
        )

    @use_kwargs(put_schema, location='json')
    def put(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        return self.rest_api.add_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
            timestamp=timestamp,
            source_type=source_type,
        )

    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        return self.rest_api.edit_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
            timestamp=timestamp,
            source_type=source_type,
        )

    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(self, from_asset: Asset | None, to_asset: Asset | None) -> Response:
        return self.rest_api.get_manual_prices(from_asset=from_asset, to_asset=to_asset)

    @use_kwargs(delete_schema)
    def delete(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        return self.rest_api.delete_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
            source_type=source_type,
        )


class NamedOracleCacheResource(BaseMethodView):

    post_schema = NamedOracleCacheCreateSchema()
    delete_schema = NamedOracleCacheSchema()
    get_schema = NamedOracleCacheGetSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(self, oracle: HistoricalPriceOracle, async_query: bool) -> Response:
        return self.rest_api.get_oracle_cache(oracle=oracle, async_query=async_query)

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_view_args')
    def post(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
            purge_old: bool,
            async_query: bool,
    ) -> Response:
        return self.rest_api.create_oracle_cache(
            oracle=oracle,
            from_asset=from_asset,
            to_asset=to_asset,
            purge_old=purge_old,
            async_query=async_query,
        )

    @use_kwargs(delete_schema, location='json_and_view_args')
    def delete(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: Asset,
            to_asset: Asset,
    ) -> Response:
        return self.rest_api.delete_oracle_cache(
            oracle=oracle,
            from_asset=from_asset,
            to_asset=to_asset,
        )


class OraclesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_supported_oracles()


class ERC20TokenInfo(BaseMethodView):

    get_schema = ERC20InfoSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            address: ChecksumEvmAddress,
            evm_chain: SUPPORTED_CHAIN_IDS,
            async_query: bool,
    ) -> Response:
        return self.rest_api.get_token_info(async_query=async_query, address=address, chain_id=evm_chain)  # noqa: E501


class BinanceAvailableMarkets(BaseMethodView):

    get_schema = BinanceMarketsSchema()

    @use_kwargs(get_schema, location='json_and_query')
    def get(self, location: LocationIdentifier) -> Response:
        return self.rest_api.get_all_binance_pairs(location=location)


class BinanceHistoryStartTimestampResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_binance_history_start_timestamp()


class BinanceUserMarkets(BaseMethodView):

    get_schema = ConnectionIdentifierSchema()

    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(self, identifier: str) -> Response:
        return self.rest_api.get_user_binance_pairs(identifier=identifier)


class BinanceSavingsResource(BaseMethodView):

    post_schema = BinanceSavingsSchema()

    @use_kwargs(post_schema, location='json_and_query_and_view_args')
    def post(
            self,
            async_query: bool,
            only_cache: bool,
            location: LocationIdentifier,
            query_filter: HistoryEventFilterQuery,
            value_filter: HistoryEventFilterQuery,
    ) -> Response:
        return self.rest_api.get_binance_savings_history(
            async_query=async_query,
            location=location,
            only_cache=only_cache,
            query_filter=query_filter,
            value_filter=value_filter,
        )


class NFTSResource(BaseMethodView):
    get_schema = AsyncIgnoreCacheQueryArgumentSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool, ignore_cache: bool) -> Response:
        return self.rest_api.get_nfts(async_query=async_query, ignore_cache=ignore_cache)


class NFTSBalanceResource(BaseMethodView):
    def make_get_schema(self) -> NFTFilterQuerySchema:
        return NFTFilterQuerySchema(chains_aggregator=self.rest_api.rotkehlchen.chains_aggregator)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_get_schema, location='json_and_query')
    def get(self, async_query: bool, ignore_cache: bool, filter_query: NFTFilterQuery) -> Response:
        return self.rest_api.get_nfts_balances(
            async_query=async_query,
            ignore_cache=ignore_cache,
            filter_query=filter_query,
        )


class NFTSPricesResource(BaseMethodView):
    post_schema = NFTLpFilterSchema

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, lps_handling: NftLpHandling) -> Response:
        return self.rest_api.get_nfts_with_price(lps_handling=lps_handling)


class StakingResource(BaseMethodView):

    def make_get_schema(self) -> StakingQuerySchema:
        with self.rest_api.rotkehlchen.data.db.conn.read_ctx() as cursor:
            settings = self.rest_api.rotkehlchen.data.db.get_settings(cursor)
        return StakingQuerySchema(
            treat_eth2_as_eth=settings.treat_eth2_as_eth,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_get_schema, location='json_and_query')
    def post(
            self,
            async_query: bool,
            only_cache: bool,
            query_filter: HistoryEventFilterQuery,
            value_filter: HistoryEventFilterQuery,
    ) -> Response:
        return self.rest_api.query_kraken_staking_events(
            async_query=async_query,
            only_cache=only_cache,
            query_filter=query_filter,
            value_filter=value_filter,
        )


class UserAssetsResource(BaseMethodView):
    exporting_schema = AssetsExportingSchema
    import_from_form = AssetsImportingFromFormSchema

    @require_loggedin_user()
    @use_kwargs(exporting_schema, location='json')
    def put(
            self,
            async_query: bool,
            destination: Path | None,
    ) -> ApiResult | Response:
        return self.rest_api.export_user_assets(async_query=async_query, path=destination)

    @require_loggedin_user()
    @use_kwargs(import_from_form, location='form_and_file')
    def post(self, async_query: bool, file: FileStorage) -> Response:
        with NamedTemporaryFile(
            delete=False,  # don't delete it on close
            suffix=upload_suffix(file, '.zip'),
        ) as temp_file:
            file.save(temp_file.name)
            return self.rest_api.import_user_assets(
                async_query=async_query,
                path=Path(temp_file.name),
            )


class UserAssetsExportDownloadResource(BaseMethodView):
    get_schema = UserAssetsExportDownloadSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, file_path: str) -> Response:
        return self.rest_api.download_user_assets(file_path=file_path)


class DBSnapshotsResource(BaseMethodView):
    get_schema = SnapshotQuerySchema()
    upload_schema = SnapshotImportingSchema()
    patch_schema = SnapshotEditingSchema()
    delete_schema = SnapshotTimestampQuerySchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query_and_view_args')
    def get(
            self,
            action: Literal['export', 'download'] | None,
            timestamp: Timestamp,
            path: Path | None,
    ) -> Response:
        """The behaviour of this method is as a result of the exhaustion of HTTP verbs
        for this resource.

        - GET with `?action=download` is for downloading a snapshot(Docker).
        - GET with `?action=export&path=/home/xyz` is for exporting a snapshot(Electron).
        - GET without action query parameter is for returning the snapshot as JSON
        for editing the snapshot.
        """
        if action == 'export':
            if path is None or not path.is_absolute() or '..' in path.parts:
                return api_response(FailResult(
                    'Snapshot export requires an absolute directory without parent references',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.INVALID_INPUT,
                ))

            try:
                directory = path.resolve(strict=True)
            except OSError:
                return api_response(FailResult(
                    'Could not resolve the snapshot export directory',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.INVALID_INPUT,
                ))

            return self.rest_api.export_user_db_snapshot(timestamp=timestamp, path=directory)
        if action == 'download':
            return self.rest_api.download_user_db_snapshot(timestamp=timestamp)

        return self.rest_api.get_user_db_snapshot(timestamp=timestamp)

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='json')
    def put(self, balances_snapshot_file: Path, location_data_snapshot_file: Path) -> Response:
        return self.rest_api.import_user_snapshot(
            balances_snapshot_file=balances_snapshot_file,
            location_data_snapshot_file=location_data_snapshot_file,
        )

    @require_loggedin_user()
    @use_kwargs(upload_schema, location='form_and_file')
    def post(
            self,
            balances_snapshot_file: FileStorage,
            location_data_snapshot_file: FileStorage,
    ) -> Response:
        with TemporaryDirectory() as temp_directory:
            balance_snapshot_filepath = Path(temp_directory) / 'balances_snapshot_import.csv'
            location_data_snapshot_filepath = Path(temp_directory) / 'location_data_snapshot.csv'
            balances_snapshot_file.save(balance_snapshot_filepath)
            location_data_snapshot_file.save(location_data_snapshot_filepath)
            return self.rest_api.import_user_snapshot(
                balances_snapshot_file=balance_snapshot_filepath,
                location_data_snapshot_file=location_data_snapshot_filepath,
            )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json_and_view_args')
    def patch(
            self,
            timestamp: Timestamp,
            balances_snapshot: list[DBAssetBalance],
            location_data_snapshot: list[LocationData],
    ) -> Response:
        return self.rest_api.edit_user_db_snapshot(
            timestamp=timestamp,
            balances_snapshot=balances_snapshot,
            location_data_snapshot=location_data_snapshot,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, timestamp: Timestamp) -> Response:
        return self.rest_api.delete_user_db_snapshot(timestamp=timestamp)


class ReverseEnsResource(BaseMethodView):
    post_schema = ReverseEnsSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            ethereum_addresses: list[ChecksumEvmAddress],
            ignore_cache: bool,
            async_query: bool,
    ) -> Response:
        return self.rest_api.get_ens_mappings(
            addresses=ethereum_addresses,
            ignore_cache=ignore_cache,
            async_query=async_query,
        )


class ResolveEnsResource(BaseMethodView):
    post_schema = ResolveEnsSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            name: str,
            ignore_cache: bool,
            async_query: bool,
    ) -> Response:
        return self.rest_api.resolve_ens_name(
            name=name,
            ignore_cache=ignore_cache,
            async_query=async_query,
        )


class AddressbookResource(BaseMethodView):
    delete_schema = AddressbookAddressesSchema()
    post_schema = QueryAddressbookSchema()
    update_schema = AddressbookUpdateSchema()
    insert_schema = AddressbookInsertSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_view_args')
    def post(
            self,
            filter_query: AddressbookFilterQuery,
            book_type: AddressbookType,
    ) -> Response:
        return self.rest_api.get_addressbook_entries(
            book_type=book_type,
            filter_query=filter_query,
        )

    @require_loggedin_user()
    @use_kwargs(insert_schema, location='json_and_view_args')
    def put(
            self,
            book_type: AddressbookType,
            entries: list[AddressbookEntry],
            update_existing: bool,
    ) -> Response:
        return self.rest_api.add_addressbook_entries(
            book_type=book_type,
            entries=entries,
            update_existing=update_existing,
        )

    @require_loggedin_user()
    @use_kwargs(update_schema, location='json_and_view_args')
    def patch(
            self,
            book_type: AddressbookType,
            entries: list[AddressbookEntry],
    ) -> Response:
        return self.rest_api.update_addressbook_entries(book_type=book_type, entries=entries)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_view_args')
    def delete(
            self,
            book_type: AddressbookType,
            addresses: list[OptionalChainAddress],
    ) -> Response:
        return self.rest_api.delete_addressbook_entries(
            book_type=book_type,
            chain_addresses=addresses,
        )


class AllNamesResource(BaseMethodView):
    post_schema = OptionalAddressesWithBlockchainsListSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            addresses: list[OptionalChainAddress],
    ) -> Response:
        return self.rest_api.search_for_names_everywhere(chain_addresses=addresses)


class DetectUniswapV3PositionsResource(BaseMethodView):
    @require_loggedin_user()
    @use_kwargs(DetectUniswapV3PositionsSchema(), location='json_and_view_args')
    def post(
            self,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            address: ChecksumEvmAddress,
            async_query: bool,
    ) -> Response:
        return self.rest_api.detect_uniswap_v3_positions(
            blockchain=blockchain,
            address=address,
            async_query=async_query,
        )


class DetectTokensResource(BaseMethodView):
    post_schema = DetectTokensSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_view_args')
    def post(
            self,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            async_query: bool,
            only_cache: bool,
            addresses: Sequence[ChecksumEvmAddress] | None,
    ) -> Response:
        return self.rest_api.detect_evm_tokens(
            async_query=async_query,
            only_cache=only_cache,
            addresses=addresses,
            blockchain=blockchain,
        )


class ConfigurationsResource(BaseMethodView):
    put_schema = ConfigurationUpdateSchema()

    def get(self) -> Response:
        return self.rest_api.get_config_arguments()

    @use_kwargs(put_schema, location='json')
    def put(self, loglevel: str) -> Response:
        return self.rest_api.update_log_level(loglevel=loglevel)


class UserNotesResource(BaseMethodView):
    get_schema = UserNotesGetSchema()
    put_schema = UserNotesPutSchema()
    patch_schema = UserNotesPatchSchema()
    delete_schema = IntegerIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json')
    def post(self, filter_query: UserNotesFilterQuery) -> Response:
        return self.rest_api.get_user_notes(filter_query=filter_query)

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, title: str, content: str, location: str, is_pinned: bool) -> Response:
        return self.rest_api.add_user_note(
            title=title,
            content=content,
            location=location,
            is_pinned=is_pinned,
        )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, user_note: UserNote) -> Response:
        return self.rest_api.edit_user_note(user_note=user_note)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.delete_user_note(identifier=identifier)


class CustomAssetsResource(BaseMethodView):
    post_schema = CustomAssetsQuerySchema()
    put_schema = BaseCustomAssetSchema()
    patch_schema = CustomAssetWithIdentifierSchema()
    delete_schema = StringIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, filter_query: CustomAssetsFilterQuery) -> Response:
        return self.rest_api.get_custom_assets(filter_query=filter_query)

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, custom_asset: CustomAsset) -> Response:
        return self.rest_api.add_custom_asset(custom_asset=custom_asset)

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, custom_asset: CustomAsset) -> Response:
        return self.rest_api.edit_custom_asset(custom_asset=custom_asset)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: str) -> Response:
        return self.rest_api.delete_asset(identifier=identifier)


class CustomAssetsTypesResource(BaseMethodView):
    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_custom_asset_types()


class EventDetailsResource(BaseMethodView):
    get_schema = EventDetailsQuerySchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, identifier: int) -> Response:
        return self.rest_api.get_event_details(identifier=identifier)


class EventGroupPositionResource(BaseMethodView):
    post_schema = EventGroupPositionSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, group_identifier: str, filter_query: HistoryBaseEntryFilterQuery) -> Response:
        return self.rest_api.get_history_event_group_position(
            group_identifier=group_identifier,
            filter_query=filter_query,
        )


class _AnnualCloseResource(BaseMethodView):
    """Apply the access checks and SQL privacy scope before any annual schema runs."""

    @require_loggedin_user()
    def dispatch_request(self, **kwargs: Any) -> ResponseReturnValue:
        with REDACT_SQL_BINDINGS.set(True):
            g.annual_close_access = self.rest_api.rotkehlchen.data.db.annual_close_access
            if (error := self.rest_api.check_annual_close_access()) is not None:
                return api_response(error)
            if flask_request.is_json:
                try:
                    flask_request.get_json()
                except BadRequest:
                    return api_response(FailResult(
                        'Invalid JSON body', HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT,
                    ))
            response = super().dispatch_request(**kwargs)
            if (error := self.rest_api.check_annual_close_access(
                    g.annual_close_access,
            )) is not None:
                return api_response(error)
            return response


class AnnualCloseResource(_AnnualCloseResource):
    get_schema = AnnualCloseQuerySchema()
    put_schema = AnnualCloseCalculateSchema()
    post_schema = AnnualCloseIdentifierSchema()

    @use_kwargs(get_schema, location='query', unknown=RAISE)
    def get(self, identifier: int | None = None) -> Response:
        return self.rest_api.get_annual_close(identifier=identifier)

    @parser.use_args(put_schema, location='json')
    def put(self, inputs: dict[str, Any]) -> Response:
        return self.rest_api.calculate_annual_close(
            async_query=inputs.pop('async_query'),
            inputs=inputs,
            annual_close_access=g.annual_close_access,
        )

    @use_kwargs(post_schema, location='json')
    def post(self, identifier: int) -> Response:
        return self.rest_api.approve_annual_close(
            identifier=identifier, annual_close_access=g.annual_close_access,
        )


class AnnualClosePreviewResource(_AnnualCloseResource):
    post_schema = AnnualClosePreviewSchema()

    @parser.use_args(post_schema, location='json')
    def post(self, inputs: dict[str, Any]) -> Response:
        return self.rest_api.preview_annual_close(inputs=inputs)


class AnnualCloseExportResource(_AnnualCloseResource):
    get_schema = AnnualCloseIdentifierSchema()

    @use_kwargs(get_schema, location='view_args')
    @use_kwargs({'wide': fields.Boolean(load_default=False)}, location='query', unknown=RAISE)
    def get(self, identifier: int, wide: bool) -> Response:
        return self.rest_api.export_annual_close(identifier=identifier, wide=wide)


class RealizedPnlResource(BaseMethodView):
    post_schema = RealizedPnlSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            group_by: RealizedPnlGroupBy | None,
    ) -> Response:
        return self.rest_api.get_realized_pnl(filter_query=filter_query, group_by=group_by)


class PnlReportSummaryResource(BaseMethodView):
    post_schema = PnlReportSummarySchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, filter_query: HistoryBaseEntryFilterQuery) -> Response:
        return self.rest_api.get_pnl_report_summary(filter_query=filter_query)


class PnlReportExportResource(BaseMethodView):
    post_schema = PnlReportExportSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            files: set[PnlExportFile],
            directory_path: Path | None,
    ) -> Response:
        return self.rest_api.export_pnl_report(
            filter_query=filter_query,
            files=files,
            directory_path=directory_path,
        )


class EventsCostBasisResource(BaseMethodView):
    post_schema = EventsCostBasisSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, event_identifiers: list[int]) -> Response:
        return self.rest_api.get_events_cost_basis(event_identifiers=event_identifiers)


class AllEvmChainsResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_all_evm_chains()


class EnsAvatarsResource(BaseMethodView):
    get_schema = EnsAvatarsSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, ens_name: str) -> Response:
        return self.rest_api.get_ens_avatar(ens_name=ens_name, match_header=get_match_header())


class NftImagesResource(BaseMethodView):
    get_schema = NftImagesSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='view_args')
    def get(self, file_name: str) -> Response:
        return self.rest_api.get_nft_image(file_name=file_name, match_header=get_match_header())


class ClearCacheResource(BaseMethodView):
    post_schema = ClearCacheSchema()
    icons_schema = ClearIconsCacheSchema()
    avatars_schema = ClearAvatarsCacheSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='view_args')
    def post(self, cache_type: Literal['icons', 'avatars']) -> Response:
        req_body = flask_request.get_json(force=True, silent=True)
        if req_body is None:
            if flask_request.get_data().strip():
                return api_response(FailResult(
                    'Invalid JSON body',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.INVALID_INPUT,
                ))
            req_body = {}
        if cache_type == 'icons':
            data = self.icons_schema.load(req_body)
            return self.rest_api.clear_icons_cache(data['entries'])

        # can only be avatars
        data = self.avatars_schema.load(req_body)
        return self.rest_api.clear_avatars_cache(data['entries'])


class TypesMappingsResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_types_mappings()


class CounterpartiesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_counterparties_details()


class LocationResource(BaseMethodView):

    def get(self) -> Response:
        return api_response(OkResult({'locations': LOCATION_DETAILS}))


class ProtocolDataRefreshResource(BaseMethodView):
    post_schema = RefreshProtocolDataSchema()

    @use_kwargs(post_schema, location='json_and_query')
    def post(self, async_query: bool, cache_protocol: ProtocolsWithCache) -> Response:
        return self.rest_api.refresh_protocol_data(
            async_query=async_query,
            cache_protocol=cache_protocol,
        )

    def get(self) -> Response:
        return api_response(OkResult([protocol.serialize() for protocol in ProtocolsWithCache]))


class AirdropsMetadataResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_airdrops_metadata()


class DefiMetadataResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.get_defi_metadata()


class ExportHistoryEventResource(BaseMethodView):

    post_schema = ExportHistoryEventSchema()
    put_schema = ExportHistoryEventSchema(exclude=('directory_path',))

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(
            self,
            async_query: bool,
            filter_query: HistoryBaseEntryFilterQuery,
            directory_path: Path,
            match_exact_events: bool,
    ) -> ApiResult:
        return self.rest_api.export_history_events(
            filter_query=filter_query,
            directory_path=directory_path,
            async_query=async_query,
            match_exact_events=match_exact_events,
        )

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json_and_query')
    def put(self, async_query: bool, filter_query: HistoryBaseEntryFilterQuery, match_exact_events: bool) -> ApiResult | Response:  # noqa: E501
        return self.rest_api.export_history_events(
            filter_query=filter_query,
            directory_path=None,
            async_query=async_query,
            match_exact_events=match_exact_events,
        )


class ExportHistoryDownloadResource(BaseMethodView):

    get_schema = ExportHistoryDownloadSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, file_path: str) -> Response:
        return self.rest_api.download_history_events_csv(file_path=file_path)


class LiquidityPoolsResource(BaseMethodView):
    get_schema = LiquidityPoolsQuerySchema()
    put_schema = AddLiquidityPoolSchema()
    delete_schema = LiquidityPoolSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, chain_id: ChainID | None) -> Response:
        return self.rest_api.get_liquidity_pools(chain_id=chain_id)

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
            label: str | None,
            lp_token_address: ChecksumEvmAddress | None,
    ) -> Response:
        return self.rest_api.add_liquidity_pool(
            chain_id=chain_id,
            address=address,
            label=label,
            lp_token_address=lp_token_address,
        )

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json')
    def delete(self, chain_id: ChainID, address: ChecksumEvmAddress) -> Response:
        return self.rest_api.remove_liquidity_pool(chain_id=chain_id, address=address)


class AccountingRulesResource(BaseMethodView):

    delete_schema = IntegerIdentifierSchema()
    post_schema = AccountingRulesQuerySchema()

    def make_put_schema(self) -> CreateAccountingRuleSchema:
        return CreateAccountingRuleSchema(
            database=self.rest_api.rotkehlchen.data.db,
        )

    def make_patch_schema(self) -> EditAccountingRuleSchema:
        return EditAccountingRuleSchema(
            database=self.rest_api.rotkehlchen.data.db,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_put_schema, location='json_and_query')
    def put(
            self,
            event_ids: list[int] | None,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
    ) -> Response:
        return self.rest_api.add_accounting_rule(
            event_ids=event_ids,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=counterparty,
            rule=rule,
            links=links,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_patch_schema, location='json_and_query')
    def patch(
            self,
            event_ids: list[int] | None,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
            identifier: int,
    ) -> Response:
        return self.rest_api.update_accounting_rule(
            event_ids=event_ids,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=counterparty,
            rule=rule,
            identifier=identifier,
            links=links,
        )

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, filter_query: AccountingRulesFilterQuery) -> Response:
        return self.rest_api.query_accounting_rules(filter_query)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.delete_accounting_rule(rule_id=identifier)


class AccountingRulesResetResource(BaseMethodView):

    put_schema = AsyncQueryArgumentSchema()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json_and_query')
    def put(self, async_query: bool) -> Response:
        return self.rest_api.reset_accounting_rules(async_query=async_query)


class AccountingLinkablePropertiesResource(BaseMethodView):

    def get(self) -> Response:
        return self.rest_api.linkable_accounting_properties()


class AccountingRulesConflictsResource(BaseMethodView):

    post_schema = AccountingRuleConflictsPagination()
    patch_schema = MultipleAccountingRuleConflictsResolutionSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, filter_query: DBFilterQuery) -> Response:
        return self.rest_api.list_accounting_rules_conflicts(
            filter_query=filter_query,
        )

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json_and_query')
    def patch(
            self,
            conflicts: list[tuple[int, Literal['remote', 'local']]],
            solve_all_using: Literal['remote', 'local'] | None,
    ) -> Response:
        return self.rest_api.solve_multiple_accounting_rule_conflicts(
            conflicts=conflicts,
            solve_all_using=solve_all_using,
        )


class FalsePositiveSpamTokenResource(BaseMethodView):

    post_delete_schema = SingleTokenSchema()

    @require_loggedin_user()
    @use_kwargs(post_delete_schema, location='json_and_query')
    def post(self, token: EvmToken | SolanaToken) -> Response:
        return self.rest_api.add_to_spam_assets_false_positive(token=token)

    @require_loggedin_user()
    @use_kwargs(post_delete_schema, location='json_and_query')
    def delete(self, token: EvmToken | SolanaToken) -> Response:
        return self.rest_api.remove_from_spam_assets_false_positives(token=token)

    def get(self) -> Response:
        return self.rest_api.get_spam_assets_false_positives()


class SpamTokenResource(BaseMethodView):

    delete_schema = SingleTokenSchema()
    post_schema = SpamTokenListSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, tokens: list[EvmToken | SolanaToken]) -> Response:
        return self.rest_api.add_tokens_to_spam(tokens)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query')
    def delete(self, token: EvmToken | SolanaToken) -> Response:
        return self.rest_api.remove_token_from_spam(token=token)


class CalendarResource(BaseMethodView):

    def make_create_schema(self) -> NewCalendarEntrySchema:
        return NewCalendarEntrySchema(
            self.rest_api.rotkehlchen.chains_aggregator,
        )

    def make_update_schema(self) -> UpdateCalendarSchema:
        return UpdateCalendarSchema(
            self.rest_api.rotkehlchen.chains_aggregator,
        )

    def make_query_schema(self) -> QueryCalendarSchema:
        return QueryCalendarSchema(
            self.rest_api.rotkehlchen.chains_aggregator,
        )

    delete_schema = IntegerIdentifierSchema()

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_create_schema, location='json_and_query')
    def put(self, calendar: CalendarEntry) -> Response:
        return self.rest_api.create_calendar_entry(calendar=calendar)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.delete_calendar_entry(identifier=identifier)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_update_schema, location='json_and_query')
    def patch(self, calendar: CalendarEntry) -> Response:
        return self.rest_api.update_calendar_entry(calendar)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_query_schema, location='json_and_query')
    def post(self, filter_query: CalendarFilterQuery) -> Response:
        return self.rest_api.query_calendar(filter_query=filter_query)


class CalendarRemindersResource(BaseMethodView):

    create_schema = NewCalendarReminderListSchema()
    update_schema = UpdateCalendarReminderSchema()
    delete_schema = IntegerIdentifierSchema()
    query_schema = IntegerIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(create_schema, location='json_and_query')
    def put(self, reminders: list[ReminderEntry]) -> Response:
        return self.rest_api.create_calendar_reminder(reminders=reminders)

    @require_loggedin_user()
    @use_kwargs(delete_schema, location='json_and_query')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.delete_reminder_entry(identifier=identifier)

    @require_loggedin_user()
    @use_kwargs(update_schema, location='json_and_query')
    def patch(self, reminder: ReminderEntry) -> Response:
        return self.rest_api.update_reminder_entry(reminder)

    @require_loggedin_user()
    @use_kwargs(query_schema, location='json_and_query')
    def post(self, identifier: int) -> Response:
        return self.rest_api.query_reminders(event_id=identifier)


class GoogleCalendarResource(BaseMethodView):
    """Endpoint for Google Calendar integration."""

    put_schema = Schema.from_dict({
        'access_token': fields.String(required=True),
        'refresh_token': fields.String(required=True),
    })

    @require_loggedin_user()
    def get(self) -> Response:
        """Get Google Calendar authentication status."""
        return self.rest_api.get_google_calendar_status()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, access_token: str, refresh_token: str) -> Response:
        """Complete OAuth2 flow with access token from external flow."""
        return self.rest_api.complete_google_calendar_oauth(access_token, refresh_token)

    @require_loggedin_user()
    def post(self) -> Response:
        """Manually sync rotki calendar events to Google Calendar."""
        return self.rest_api.sync_google_calendar()

    @require_loggedin_user()
    def delete(self) -> Response:
        """Disconnect Google Calendar integration."""
        return self.rest_api.disconnect_google_calendar()


class MoneriumOAuthResource(BaseMethodView):
    """Endpoints for managing Monerium OAuth credentials."""

    put_schema = MoneriumOAuthCredentialsSchema()

    @require_premium_capability(capability_name=MONERIUM_CAPABILITY, pretty_name='Monerium')
    def get(self) -> Response:
        return self.rest_api.get_monerium_status()

    @require_premium_capability(capability_name=MONERIUM_CAPABILITY, pretty_name='Monerium')
    @use_kwargs(put_schema, location='json')
    def put(self, access_token: str, refresh_token: str, expires_in: int) -> Response:
        return self.rest_api.complete_monerium_oauth(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
        )

    @require_premium_capability(capability_name=MONERIUM_CAPABILITY, pretty_name='Monerium')
    def delete(self) -> Response:
        return self.rest_api.disconnect_monerium()


class EventsAnalysisResource(BaseMethodView):
    """Endpoint for the wrap stats. It is temporary and will be removed."""

    query_schema = TimestampRangeSchema()

    @require_loggedin_user()
    @use_kwargs(query_schema, location='json_and_query')
    def post(self, from_timestamp: Timestamp, to_timestamp: Timestamp) -> Response:
        return self.rest_api.query_wrap_stats(
            from_ts=from_timestamp,
            to_ts=to_timestamp,
        )


class DataIssuesResource(BaseMethodView):

    get_schema = DataIssuesFilterSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            filter_query: DataIssuesFilterQuery,
            pnl_report_filter: HistoryEventFilterQuery | None = None,
    ) -> Response:
        return self.rest_api.get_data_issues(
            filter_query=filter_query,
            pnl_report_filter=pnl_report_filter,
        )


class DataIssueResource(BaseMethodView):

    @require_loggedin_user()
    def get(self, issue_id: int) -> Response:
        return self.rest_api.get_data_issue(issue_id=issue_id)


class DataIssueDismissResource(BaseMethodView):

    @require_loggedin_user()
    def patch(self, issue_id: int) -> Response:
        return self.rest_api.dismiss_data_issue(issue_id=issue_id)


class DataIssueResolveManuallyResource(BaseMethodView):

    patch_schema = DataIssueManualResolveSchema()

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(
            self,
            issue_id: int,
            note: str | None,
            disposition: str | None,
    ) -> Response:
        return self.rest_api.resolve_data_issue_manually(
            issue_id=issue_id,
            note=note,
            disposition=disposition,
        )


class DataIssueReopenResource(BaseMethodView):

    @require_loggedin_user()
    def patch(self, issue_id: int) -> Response:
        return self.rest_api.reopen_data_issue(issue_id=issue_id)


class DataIssueRetryAutoRemediationResource(BaseMethodView):

    @require_loggedin_user()
    def post(self, issue_id: int) -> Response:
        return self.rest_api.retry_data_issue_auto_remediation(issue_id=issue_id)


class AccountingHealthResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_accounting_health()


class DataIssuesDiagnosisResource(BaseMethodView):

    get_schema = DataIssuesFilterSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            filter_query: DataIssuesFilterQuery,
            pnl_report_filter: HistoryEventFilterQuery | None = None,
    ) -> Response:
        return self.rest_api.get_data_issues_diagnosis(
            filter_query=filter_query,
            pnl_report_filter=pnl_report_filter,
        )


class DataIssueExplanationResource(BaseMethodView):

    @require_loggedin_user()
    def get(self, issue_id: int) -> Response:
        return self.rest_api.explain_data_issue(issue_id=issue_id)


class BucketTraceResource(BaseMethodView):

    post_schema = BucketTraceSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            location: LocationIdentifier,
            location_label: str | None,
            protocol: str | None,
            asset: str,
            from_timestamp: TimestampMS | None,
            limit: int,
            offset: int | None,
    ) -> Response:
        return self.rest_api.trace_bucket(
            location=location,
            location_label=location_label,
            protocol=protocol,
            asset=asset,
            from_ts=from_timestamp,
            limit=limit,
            offset=offset,
        )


class TransactionDiagnosisResource(BaseMethodView):

    post_schema = TransactionDiagnosisSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, group_identifier: str) -> Response:
        return self.rest_api.inspect_transaction(group_identifier=group_identifier)


class BridgeMatchDiagnosisResource(BaseMethodView):

    post_schema = BridgeMatchDiagnosisSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, event_identifier: int) -> Response:
        return self.rest_api.explain_bridge_match(event_identifier=event_identifier)


class ExchangeTransferMatchDiagnosisResource(BaseMethodView):

    post_schema = ExchangeTransferMatchDiagnosisSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(self, event_identifier: int) -> Response:
        return self.rest_api.explain_exchange_transfer_match(event_identifier=event_identifier)


class RemediationPlansResource(BaseMethodView):

    post_schema = RemediationPlanCreateSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            kind: PlanKind,
            group_identifiers: list[str] | None,
            replace_customized: bool,
            bridge_event_identifier: int | None,
            matched_event_identifier: int | None,
    ) -> Response:
        return self.rest_api.create_remediation_plan(
            async_query=async_query,
            kind=kind,
            group_identifiers=group_identifiers,
            replace_customized=replace_customized,
            bridge_event_identifier=bridge_event_identifier,
            matched_event_identifier=matched_event_identifier,
        )


class RemediationPlanResource(BaseMethodView):

    @require_loggedin_user()
    def get(self, plan_id: str) -> Response:
        return self.rest_api.get_remediation_plan(plan_id=plan_id)


class RemediationPlanApplyResource(BaseMethodView):

    post_schema = RemediationPlanApplySchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            plan_id: str,
            async_query: bool,
            approval_method: str,
            approved_at: Timestamp,
    ) -> Response:
        return self.rest_api.apply_remediation_plan(
            async_query=async_query,
            plan_id=plan_id,
            approval_method=approval_method,
            approved_at=approved_at,
        )


class RemediationPlanRejectResource(BaseMethodView):

    patch_schema = RemediationPlanRejectSchema()

    @require_loggedin_user()
    @use_kwargs(patch_schema, location='json')
    def patch(self, plan_id: str, reason: str) -> Response:
        return self.rest_api.reject_remediation_plan(plan_id=plan_id, reason=reason)


class RemediationPlanVerificationResource(BaseMethodView):

    @require_loggedin_user()
    def get(self, plan_id: str) -> Response:
        return self.rest_api.verify_remediation_plan(plan_id=plan_id)


class HistoricalBalancesReconciliationResource(BaseMethodView):
    get_schema = HistoricalBalanceReconciliationSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            location: LocationIdentifier | None,
            location_label: str | None,
            asset: str | None,
            status: list[BucketStatus] | None,
            limit: int,
            offset: int,
    ) -> Response:
        return self.rest_api.get_historical_balance_reconciliation(
            location=location,
            location_label=location_label,
            asset=asset,
            statuses=status,
            limit=limit,
            offset=offset,
        )


class TimestampHistoricalBalanceResource(BaseMethodView):

    def make_post_schema(self) -> HistoricalPerAssetBalanceSchema:
        return HistoricalPerAssetBalanceSchema(
            db=self.rest_api.rotkehlchen.data.db,
            known_counterparties={cpt.identifier for cpt in self.rest_api.rotkehlchen.chains_aggregator.get_all_counterparties()},  # noqa: E501
        )

    @require_premium_user(active_check=False)
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(
            self,
            async_query: bool,
            filter_query: HistoricalBalancesFilterQuery,
            group_by_account: bool,
    ) -> Response:
        return self.rest_api.get_historical_balance(
            filter_query=filter_query,
            group_by_account=group_by_account,
            async_query=async_query,
        )


class CurrentHistoricalBalanceResource(BaseMethodView):

    def make_post_schema(self) -> CurrentHistoricalBalanceSchema:
        return CurrentHistoricalBalanceSchema(
            db=self.rest_api.rotkehlchen.data.db,
            known_counterparties={cpt.identifier for cpt in self.rest_api.rotkehlchen.chains_aggregator.get_all_counterparties()},  # noqa: E501
        )

    @require_premium_user(active_check=False)
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(
            self,
            async_query: bool,
            filter_query: HistoricalBalancesFilterQuery,
            group_by_account: bool,
    ) -> Response:
        return self.rest_api.get_historical_balance(
            filter_query=filter_query,
            group_by_account=group_by_account,
            async_query=async_query,
        )


class HistoricalBalancesAtEventsResource(BaseMethodView):
    post_schema = HistoricalBalancesAtEventsSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(self, async_query: bool, event_identifiers: list[int]) -> Response:
        return self.rest_api.get_historical_balances_at_events(
            event_identifiers=event_identifiers,
            async_query=async_query,
        )


class HistoricalBalanceSeriesResource(BaseMethodView):

    def make_post_schema(self) -> HistoricalBalanceSeriesSchema:
        return HistoricalBalanceSeriesSchema(
            db=self.rest_api.rotkehlchen.data.db,
            known_counterparties={cpt.identifier for cpt in self.rest_api.rotkehlchen.chains_aggregator.get_all_counterparties()},  # noqa: E501
        )

    @require_premium_user(active_check=False)
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(
            self,
            async_query: bool,
            filter_query: HistoricalBalancesFilterQuery,
    ) -> Response:
        return self.rest_api.get_historical_balance_series(
            filter_query=filter_query,
            async_query=async_query,
        )


class HistoricalBalanceAssetsResource(BaseMethodView):

    def make_post_schema(self) -> HistoricalBalanceAssetsSchema:
        return HistoricalBalanceAssetsSchema(db=self.rest_api.rotkehlchen.data.db)

    @require_premium_user(active_check=False)
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(self, filter_query: HistoricalBalancesFilterQuery, include_ignored: bool) -> Response:
        return self.rest_api.get_historical_balance_assets(
            filter_query=filter_query,
            include_ignored=include_ignored,
        )


class HistoricalAssetAmountsResource(BaseMethodView):

    post_schema = StatisticsAssetBalanceSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            asset: Asset | None,
            collection_id: int | None,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        return self.rest_api.get_historical_asset_amounts(
            asset=asset,  # note that from marshmallow asset and collection_id are guaranteed to exist and be mutually exclusive  # noqa: E501
            collection_id=collection_id,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )


class HistoricalNetValueResource(BaseMethodView):

    post_schema = TimestampRangeSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(self, from_timestamp: Timestamp, to_timestamp: Timestamp) -> Response:
        return self.rest_api.get_historical_netvalue(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )


class OnchainHistoricalBalanceResource(BaseMethodView):

    post_schema = OnchainHistoricalBalanceSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            timestamp: Timestamp,
    ) -> Response:
        return self.rest_api.get_onchain_historical_balance(
            async_query=async_query,
            evm_chain=evm_chain,
            address=address,
            asset=asset,
            timestamp=timestamp,
        )


class OnchainBalanceChangesResource(BaseMethodView):

    post_schema = OnchainBalanceChangesSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            block_number: int,
    ) -> Response:
        return self.rest_api.compare_onchain_balance_changes(
            async_query=async_query,
            evm_chain=evm_chain,
            address=address,
            asset=asset,
            block_number=block_number,
        )


class OnchainHistoricalBalanceDivergenceResource(BaseMethodView):

    post_schema = OnchainHistoricalBalanceDivergenceSchema()

    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            issue_id: int | None,
            tolerance: FVal,
            from_timestamp: Timestamp | None,
            to_timestamp: Timestamp | None,
    ) -> Response:
        return self.rest_api.find_onchain_historical_balance_divergence(
            async_query=async_query,
            evm_chain=evm_chain,
            address=address,
            asset=asset,
            issue_id=issue_id,
            tolerance=tolerance,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )


class TriggerTaskResource(BaseMethodView):

    post_schema = TriggerTaskSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            task: TaskName,
            protocol: str | None,
            chain_id: ChainID | None,
            pool_address: ChecksumEvmAddress | None,
    ) -> Response:
        return self.rest_api.trigger_task(
            async_query=async_query,
            task=task,
            protocol=protocol,
            chain_id=chain_id,
            pool_address=pool_address,
        )


class SchedulerResource(BaseMethodView):

    put_schema = SchedulerSchema()

    @require_loggedin_user()
    @use_kwargs(put_schema, location='json')
    def put(self, enabled: bool) -> Response:
        return self.rest_api.set_scheduler_state(enabled=enabled)


class HistoricalPricesPerAssetResource(BaseMethodView):

    post_schema = HistoricalPricesPerAssetSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            asset: Asset,
            interval: int,
            async_query: bool,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            exclude_timestamps: set[Timestamp],
            only_cache_period: int | None = None,
    ) -> Response:
        return self.rest_api.get_historical_prices_per_asset(
            asset=asset,
            interval=interval,
            async_query=async_query,
            to_timestamp=to_timestamp,
            from_timestamp=from_timestamp,
            only_cache_period=only_cache_period,
            exclude_timestamps=exclude_timestamps,
        )


class RefetchTransactionsResource(BaseMethodView):

    @require_loggedin_user()
    @use_kwargs(RefetchStatusSchema(), location='json_and_query')
    def get(
            self,
            chain: SupportedBlockchain,
            address: ChecksumEvmAddress,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        return self.rest_api.get_refetch_status(
            chain=chain,
            address=address,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )

    def make_post_schema(self) -> RefetchTransactionsSchema:
        return RefetchTransactionsSchema(db=self.rest_api.rotkehlchen.data.db)

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_post_schema, location='json')
    def post(
            self,
            async_query: bool,
            to_timestamp: Timestamp,
            from_timestamp: Timestamp,
            chain: CHAINS_WITH_TRANSACTION_DECODERS_TYPE | None = None,
            address: ChecksumEvmAddress | SolanaAddress | None = None,
    ) -> Response:
        return self.rest_api.force_refetch_transactions(
            address=address,
            chain=chain,
            async_query=async_query,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )


class InternalTxConflictsResource(BaseMethodView):
    get_schema = InternalTxConflictsSchema()
    post_schema = AsyncQueryArgumentSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(
            self,
            async_query: bool,
            filter_query: InternalTxConflictsFilterQuery,
    ) -> Response:
        return self.rest_api.get_pending_internal_tx_repull_conflicts(
            async_query=async_query,
            filter_query=filter_query,
        )

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
    ) -> Response:
        return self.rest_api.get_pending_internal_tx_repull_conflicts_count(
            async_query=async_query,
        )


class SolanaTokenMigrationResource(BaseMethodView):
    """This is a temporary endpoint to correct custom user
    input solana tokens input before release 1.40.
    """
    post_schema = SolanaTokenMigrationSchema()

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            async_query: bool,
            old_asset: CryptoAsset,
            address: SolanaAddress,
            decimals: int,
            token_kind: SOLANA_TOKEN_KINDS_TYPE,
    ) -> Response:
        return self.rest_api.migrate_solana_token(
            old_asset=old_asset,
            address=address,
            decimals=decimals,
            token_kind=token_kind,
        )


class PremiumDevicesResource(BaseMethodView):

    edit_schema = EditPremiumDeviceSchema()
    delete_schema = DeletePremiumDeviceSchema()

    @require_premium_user(active_check=False)
    def get(self) -> Response:
        return self.rest_api.get_premium_registered_devices()

    @require_premium_user(active_check=False)
    @use_kwargs(edit_schema, location='json')
    def patch(self, device_identifier: str, device_name: str) -> Response:
        return self.rest_api.edit_premium_registered_device(
            device_identifier=device_identifier,
            device_name=device_name,
        )

    @require_premium_user(active_check=False)
    @use_kwargs(delete_schema, location='json')
    def delete(self, device_identifier: str) -> Response:
        return self.rest_api.delete_premium_registered_device(device_identifier=device_identifier)


class PremiumCapabilitiesResource(BaseMethodView):

    @require_loggedin_user()
    def get(self) -> Response:
        return self.rest_api.get_premium_capabilities()


class MatchAssetMovementsResource(BaseMethodView):

    get_schema = GetUnmatchedAssetMovementsSchema()
    put_schema = MatchAssetMovementsSchema()
    post_schema = FindPossibleMatchesSchema()
    delete_schema = IntegerIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, only_ignored: bool) -> Response:
        return self.rest_api.get_unmatched_asset_movements(only_ignored=only_ignored)

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(put_schema, location='json')
    def put(self, asset_movement: int, matched_events: list[int], external: bool) -> Response:
        return self.rest_api.match_asset_movements(
            asset_movement_identifier=asset_movement,
            matched_event_identifiers=matched_events,
            external=external,
        )

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            asset_movement: str,
            time_range: int,
            only_expected_assets: bool,
            tolerance: FVal,
    ) -> Response:
        return self.rest_api.get_matches_for_asset_movement(
            asset_movement_group_identifier=asset_movement,
            time_range=time_range,
            only_expected_assets=only_expected_assets,
            tolerance=tolerance,
        )

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.unlink_matched_asset_movements(identifier=identifier)


class MatchBridgeTransactionsResource(BaseMethodView):

    get_schema = GetUnmatchedAssetMovementsSchema()
    put_schema = MatchBridgeTransactionsSchema()
    post_schema = FindPossibleBridgeMatchesSchema()
    delete_schema = IntegerIdentifierSchema()

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, only_ignored: bool) -> Response:
        return self.rest_api.get_unmatched_bridge_transactions(only_ignored=only_ignored)

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(put_schema, location='json')
    def put(
            self,
            bridge_event: int,
            matched_events: list[int],
            external: bool,
            create_counterpart: bool,
    ) -> Response:
        return self.rest_api.match_bridge_transactions(
            bridge_event_identifier=bridge_event,
            matched_event_identifiers=matched_events,
            external=external,
            create_counterpart=create_counterpart,
        )

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(post_schema, location='json')
    def post(
            self,
            bridge_event: int,
            time_range: int,
            only_expected_assets: bool,
            tolerance: FVal,
    ) -> Response:
        return self.rest_api.get_matches_for_bridge_transaction(
            bridge_event_identifier=bridge_event,
            time_range=time_range,
            only_expected_assets=only_expected_assets,
            tolerance=tolerance,
        )

    @require_loggedin_user()
    @require_premium_user(active_check=False)
    @use_kwargs(delete_schema, location='json')
    def delete(self, identifier: int) -> Response:
        return self.rest_api.unlink_matched_bridge_transactions(identifier=identifier)


class CustomizedEventDuplicatesResource(BaseMethodView):

    get_schema = AsyncQueryArgumentSchema()
    post_schema = CustomizedEventDuplicatesFixSchema()

    def make_put_schema(self) -> CustomizedEventDuplicatesIgnoreSchema:
        return CustomizedEventDuplicatesIgnoreSchema(
            db=self.rest_api.rotkehlchen.data.db,
            action='ignore',
        )

    def make_delete_schema(self) -> CustomizedEventDuplicatesIgnoreSchema:
        return CustomizedEventDuplicatesIgnoreSchema(
            db=self.rest_api.rotkehlchen.data.db,
            action='unignore',
        )

    @require_loggedin_user()
    @use_kwargs(get_schema, location='json_and_query')
    def get(self, async_query: bool) -> Response:
        return self.rest_api.get_customized_event_duplicates(async_query=async_query)

    @require_loggedin_user()
    @use_kwargs(post_schema, location='json_and_query')
    def post(self, group_identifiers: list[str] | None, async_query: bool) -> Response:
        return self.rest_api.fix_customized_event_duplicates(
            async_query=async_query,
            group_identifiers=group_identifiers,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_put_schema, location='json')
    def put(self, group_identifiers: list[str], async_query: bool) -> Response:
        return self.rest_api.ignore_customized_event_duplicates(
            async_query=async_query,
            group_identifiers=group_identifiers,
        )

    @require_loggedin_user()
    @resource_parser.use_kwargs(make_delete_schema, location='json')
    def delete(self, group_identifiers: list[str], async_query: bool) -> Response:
        return self.rest_api.unignore_customized_event_duplicates(
            async_query=async_query,
            group_identifiers=group_identifiers,
        )
