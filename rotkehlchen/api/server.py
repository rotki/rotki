import json
import logging
import re
import sys
import time
import traceback
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

import uvicorn
from flask import Blueprint, Flask, Response, abort, g, request
from flask.views import MethodView
from flask_cors import CORS
from webargs.flaskparser import parser
from werkzeug.exceptions import BadRequest, MethodNotAllowed, NotFound

from rotkehlchen.api.asgi import create_asgi_app
from rotkehlchen.api.request_guards import host_is_loopback, origin_is_allowed
from rotkehlchen.api.result import (
    AUTH_REQUIRED,
    FailResult,
    api_response,
    redacted_internal_error,
    request_field_failure,
)
from rotkehlchen.api.session_token import (
    MCP_BACKEND_PROOF_HEADER,
    SESSION_COOKIE_NAME,
    SESSION_IDLE_TTL,
    SessionClaims,
    read_mcp_token,
    read_session_token,
    session_cookie_is_secure,
    set_session_cookie,
    verify_mcp_backend_proof,
)
from rotkehlchen.api.v1.parser import ignore_kwarg_parser, resource_parser
from rotkehlchen.api.v1.resources import (
    AccountingHealthResource,
    AccountingLinkablePropertiesResource,
    AccountingReportDataResource,
    AccountingReportDownloadResource,
    AccountingReportExportResource,
    AccountingReportsResource,
    AccountingRulesConflictsResource,
    AccountingRulesExportResource,
    AccountingRulesImportResource,
    AccountingRulesResetResource,
    AccountingRulesResource,
    AddressbookResource,
    AirdropsMetadataResource,
    AllAssetsResource,
    AllBalancesResource,
    AllEvmChainsResource,
    AllLatestAssetsPriceResource,
    AllNamesResource,
    AnnualCloseExportResource,
    AnnualClosePreviewResource,
    AnnualCloseResource,
    AssetIconsResource,
    AssetsDetailsResource,
    AssetsMappingResource,
    AssetsReplaceResource,
    AssetsTypesResource,
    AssetUpdatesResource,
    AssociatedLocations,
    AsyncTasksResource,
    BankAuthenticationResource,
    BankBalancesResource,
    BanksResource,
    BankSyncResource,
    BinanceAvailableMarkets,
    BinanceHistoryStartTimestampResource,
    BinanceSavingsResource,
    BinanceUserMarkets,
    BlockchainBalancesResource,
    BlockchainsAccountsResource,
    BlockchainTransactionsResource,
    BridgeMatchDiagnosisResource,
    BTCXpubResource,
    BucketTraceResource,
    CalendarRemindersResource,
    CalendarResource,
    ChainTypeAccountResource,
    ClearCacheResource,
    ConfigurationsResource,
    ConnectorAssetMappingsResolveResource,
    ConnectorAssetMappingsResource,
    CounterpartiesResource,
    CounterpartyAssetMappingsResource,
    CsvImportedEventsResource,
    CurrentHistoricalBalanceResource,
    CustomAssetsResource,
    CustomAssetsTypesResource,
    CustomizedEventDuplicatesResource,
    CustomLocationResource,
    DatabaseBackupsResource,
    DatabaseInfoResource,
    DataImportPreflightResource,
    DataImportResource,
    DataIssueDismissResource,
    DataIssueExplanationResource,
    DataIssueReopenResource,
    DataIssueResolveManuallyResource,
    DataIssueResource,
    DataIssueRetryAutoRemediationResource,
    DataIssuesDiagnosisResource,
    DataIssuesResource,
    DBSnapshotsResource,
    DefiMetadataResource,
    DetectTokensResource,
    DetectUniswapV3PositionsResource,
    EnsAvatarsResource,
    ERC20TokenInfo,
    Eth2StakePerformanceResource,
    Eth2StakingEventsResource,
    Eth2ValidatorsResource,
    EthereumAirdropsResource,
    EthereumModuleDataResource,
    EthereumModuleResource,
    EventDetailsResource,
    EventGroupPositionResource,
    EventsAnalysisResource,
    EventsCostBasisResource,
    EventsOnlineQueryResource,
    EvmAccountsResource,
    EvmModuleBalancesResource,
    EvmModuleBalancesWithVersionResource,
    EvmTransactionLookupResource,
    EvmTransactionsStatusResource,
    ExchangeBalancesResource,
    ExchangeEventsQueryResource,
    ExchangeEventsRangeQueryResource,
    ExchangeRatesResource,
    ExchangesDataResource,
    ExchangesResource,
    ExchangeTransferMatchDiagnosisResource,
    ExportHistoryDownloadResource,
    ExportHistoryEventResource,
    ExternalServicesResource,
    FalsePositiveSpamTokenResource,
    FrontendSettingsResource,
    GnosisPayNonceResource,
    GnosisPaySafeAdminsResource,
    GnosisPaySafeMigrationResource,
    GnosisPayTokenResource,
    GoogleCalendarResource,
    HistoricalAssetAmountsResource,
    HistoricalAssetsPriceResource,
    HistoricalBalanceAssetsResource,
    HistoricalBalancesAtEventsResource,
    HistoricalBalanceSeriesResource,
    HistoricalBalancesReconciliationResource,
    HistoricalNetValueResource,
    HistoricalPricesPerAssetResource,
    HistoryActionableItemsResource,
    HistoryEventResource,
    HistoryProcessingDebugResource,
    HistoryProcessingResource,
    HistorySkippedExternalEventResource,
    HistoryStatusResource,
    HistoryStatusSummaryResource,
    HyperliquidStakingSummariesResource,
    IgnoredActionsResource,
    IgnoredAssetsResource,
    InfoResource,
    InternalTxConflictsResource,
    LatestAssetsPriceResource,
    LatestBlockchainTransactionTimestampsResource,
    LidoCsmMetricsResource,
    LidoCsmNodeOperatorResource,
    LiquidityPoolsResource,
    LiquityStabilityPoolResource,
    LiquityStakingResource,
    LiquityTrovesResource,
    LocationAliasesResource,
    LocationImageResource,
    LocationLabelsResource,
    LocationResource,
    LocationsTreeResource,
    LocationUsageResource,
    ManuallyTrackedBalancesResource,
    MatchAssetMovementsResource,
    MatchBridgeTransactionsResource,
    MCPTokenResource,
    MessagesResource,
    ModuleStatsResource,
    MoneriumOAuthResource,
    NamedEthereumModuleDataResource,
    NamedOracleCacheResource,
    NftImagesResource,
    NFTSBalanceResource,
    NFTSPricesResource,
    NFTSResource,
    OnchainBalanceChangesResource,
    OnchainHistoricalBalanceDivergenceResource,
    OnchainHistoricalBalanceResource,
    OraclesResource,
    OwnedAssetsResource,
    PeriodicDataResource,
    PingResource,
    PnlReportExportResource,
    PnlReportSummaryResource,
    PremiumCapabilitiesResource,
    PremiumDevicesResource,
    ProtocolDataRefreshResource,
    QueriedAddressesResource,
    RealizedPnlResource,
    RefetchStakingEventsResource,
    RefetchTransactionsResource,
    RemediationPlanApplyResource,
    RemediationPlanRejectResource,
    RemediationPlanResource,
    RemediationPlansResource,
    RemediationPlanVerificationResource,
    ResolveEnsResource,
    ReverseEnsResource,
    RpcNodesResource,
    SchedulerResource,
    SessionValidateResource,
    SettingsResource,
    SolanaStakeAccountsResource,
    SolanaTokenMigrationResource,
    SpamTokenResource,
    StakingResource,
    StatisticsAddressInteractionsResource,
    StatisticsAssetBalanceResource,
    StatisticsNetvalueResource,
    StatisticsRendererResource,
    StatisticsValueDistributionResource,
    SupportedBanksResource,
    SupportedChainsResource,
    SupportedExchangesResource,
    TagsResource,
    TimestampHistoricalBalanceResource,
    TransactionDiagnosisResource,
    TransactionsDecodingResource,
    TriggerTaskResource,
    TypesMappingsResource,
    UserAssetsExportDownloadResource,
    UserAssetsResource,
    UserAuthenticateResource,
    UserNotesResource,
    UserPasswordChangeResource,
    UserPremiumKeyResource,
    UserPremiumSyncResource,
    UsersByNameResource,
    UsersResource,
    ValuationExcludedAssetsResource,
    WatchersResource,
    create_blueprint,
)
from rotkehlchen.api.v1.wallet_resources import (
    AccountTokenBalanceResource,
    AddressesInteractedResource,
    PrepareNativeTransferResource,
    PrepareTokenTransferResource,
)
from rotkehlchen.concurrency import Task
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RequestFieldRemoteError
from rotkehlchen.logging import REDACTED_JSON_KEY_RE, RotkehlchenLogsAdapter
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    import werkzeug
    from marshmallow import Schema
    from marshmallow.exceptions import ValidationError

    from rotkehlchen.api.rest import RestAPI
    from rotkehlchen.api.websockets.notifier import RotkiNotifier

URLS = list[
    tuple[str, type[MethodView]] | tuple[str, type[MethodView], str]
]


# Endpoints that accept multipart file uploads need no per-path configuration:
# starling's in-process proxy replaced nginx and streams request bodies without
# buffering, so a single global ceiling (`--max-body-mb`, default 50) covers every
# proxied API route instead of nginx's per-`location` list of exceptions.
URLS_V1: URLS = [
    ('/users', UsersResource),
    ('/watchers', WatchersResource),
    ('/users/<string:name>', UsersByNameResource),
    ('/users/<string:name>/authenticate', UserAuthenticateResource),
    ('/mcp/token', MCPTokenResource),
    ('/session/validate', SessionValidateResource),
    ('/users/<string:name>/password', UserPasswordChangeResource),
    ('/premium', UserPremiumKeyResource),
    ('/premium/devices', PremiumDevicesResource),
    ('/premium/capabilities', PremiumCapabilitiesResource),
    ('/premium/sync', UserPremiumSyncResource),
    ('/settings', SettingsResource),
    ('/settings/configuration', ConfigurationsResource),
    ('/settings/frontend', FrontendSettingsResource),
    ('/tasks', AsyncTasksResource),
    ('/tasks/<int:task_id>', AsyncTasksResource, 'specific_async_tasks_resource'),
    ('/tasks/trigger', TriggerTaskResource),
    ('/tasks/scheduler', SchedulerResource),
    ('/exchange_rates', ExchangeRatesResource),
    ('/external_services', ExternalServicesResource),
    ('/oracles', OraclesResource),
    ('/oracles/<string:oracle>/cache', NamedOracleCacheResource),
    ('/banks', BanksResource),
    ('/banks/auth', BankAuthenticationResource),
    ('/banks/supported', SupportedBanksResource),
    ('/exchanges/supported', SupportedExchangesResource),
    ('/banks/sync', BankSyncResource),
    ('/banks/balances', BankBalancesResource),
    ('/banks/balances/<string:connector>', BankBalancesResource, 'named_bank_balances_resource'),
    ('/exchanges', ExchangesResource),
    ('/exchanges/balances', ExchangeBalancesResource),
    (
        '/exchanges/balances/<string:location>',
        ExchangeBalancesResource,
        'named_exchanges_balances_resource',
    ),
    ('/assets/icon/modify', AssetIconsResource),
    ('/assets/connectormappings', ConnectorAssetMappingsResource),
    ('/assets/connectormappings/resolve', ConnectorAssetMappingsResolveResource),
    ('/assets/counterpartymappings', CounterpartyAssetMappingsResource),
    ('/tags', TagsResource),
    ('/exchanges/binance/pairs', BinanceAvailableMarkets),
    ('/exchanges/binance/history-start', BinanceHistoryStartTimestampResource),
    ('/exchanges/<string:location>/savings', BinanceSavingsResource),  # this can only be Binance/BinanceUS  # noqa: E501
    ('/exchanges/binance/pairs/<string:identifier>', BinanceUserMarkets),
    ('/exchanges/data', ExchangesDataResource),
    ('/exchanges/data/<string:location>', ExchangesDataResource, 'named_exchanges_data_resource'),
    ('/balances/blockchains', BlockchainBalancesResource),
    (
        '/balances/blockchains/<string:blockchain>',
        BlockchainBalancesResource,
        'named_blockchain_balances_resource',
    ),
    ('/balances', AllBalancesResource),
    ('/balances/manual', ManuallyTrackedBalancesResource),
    ('/statistics/address_interactions', StatisticsAddressInteractionsResource),
    ('/statistics/netvalue', StatisticsNetvalueResource),
    ('/statistics/balance', StatisticsAssetBalanceResource),
    ('/statistics/value_distribution', StatisticsValueDistributionResource),
    ('/statistics/renderer', StatisticsRendererResource),
    ('/statistics/events', EventsAnalysisResource),
    ('/messages', MessagesResource),
    ('/periodic', PeriodicDataResource),
    ('/history', HistoryProcessingResource),
    ('/history/debug', HistoryProcessingDebugResource),
    ('/history/status', HistoryStatusResource),
    ('/history/skipped_external_events', HistorySkippedExternalEventResource),
    ('/history/events', HistoryEventResource),
    ('/history/events/imported', CsvImportedEventsResource),
    ('/history/events/query', EventsOnlineQueryResource),
    ('/history/events/query/exchange', ExchangeEventsQueryResource),
    ('/history/events/query/exchange/range', ExchangeEventsRangeQueryResource),
    ('/history/events/type_mappings', TypesMappingsResource),
    ('/history/events/counterparties', CounterpartiesResource),
    ('/history/events/details', EventDetailsResource),
    ('/history/events/position', EventGroupPositionResource),
    ('/history/events/pnl', RealizedPnlResource),
    ('/history/events/pnl/summary', PnlReportSummaryResource),
    ('/history/events/pnl/export', PnlReportExportResource),
    ('/history/events/cost_basis', EventsCostBasisResource),
    ('/history/events/export', ExportHistoryEventResource),
    ('/history/events/export/download', ExportHistoryDownloadResource),
    ('/history/events/match/asset_movements', MatchAssetMovementsResource),
    ('/history/events/match/bridges', MatchBridgeTransactionsResource),
    ('/history/events/duplicates/customized', CustomizedEventDuplicatesResource),
    ('/history/actionable_items', HistoryActionableItemsResource),
    ('/annual-close', AnnualCloseResource),
    ('/annual-close/preview', AnnualClosePreviewResource),
    ('/annual-close/<int:identifier>/export', AnnualCloseExportResource),
    ('/reports', AccountingReportsResource),
    (
        '/reports/<int:report_id>',
        AccountingReportsResource,
        'per_report_resource',
    ),
    (
        '/reports/<int:report_id>/data',
        AccountingReportDataResource,
        'per_report_data_resource',
    ),
    ('/reports/<int:report_id>/export', AccountingReportExportResource),
    ('/reports/<int:report_id>/download', AccountingReportDownloadResource),
    ('/accounting/liquidity_pools', LiquidityPoolsResource),
    ('/accounting/rules', AccountingRulesResource),
    ('/accounting/rules/reset', AccountingRulesResetResource),
    ('/accounting/rules/import', AccountingRulesImportResource),
    ('/accounting/rules/export', AccountingRulesExportResource),
    ('/accounting/rules/conflicts', AccountingRulesConflictsResource),
    ('/accounting/rules/info', AccountingLinkablePropertiesResource),
    ('/lido-csm/node-operators', LidoCsmNodeOperatorResource),
    ('/lido-csm/metrics', LidoCsmMetricsResource),
    ('/queried_addresses', QueriedAddressesResource),
    ('/history/status/summary', HistoryStatusSummaryResource),
    ('/blockchains/supported', SupportedChainsResource),
    ('/blockchains/transactions', BlockchainTransactionsResource),
    ('/blockchains/transactions/latest', LatestBlockchainTransactionTimestampsResource),
    ('/blockchains/transactions/decode', TransactionsDecodingResource),
    ('/blockchains/transactions/refetch', RefetchTransactionsResource),
    ('/blockchains/transactions/internal/conflicts', InternalTxConflictsResource),
    ('/blockchains/evm/all', AllEvmChainsResource),
    ('/blockchains/evm/transactions/lookup', EvmTransactionLookupResource),
    ('/blockchains/evm/transactions/status', EvmTransactionsStatusResource),
    ('/blockchains/solana/stake/accounts', SolanaStakeAccountsResource),
    ('/blockchains/hyperliquid/stake/summary', HyperliquidStakingSummariesResource),
    ('/blockchains/eth2/validators', Eth2ValidatorsResource),
    ('/blockchains/eth2/stake/performance', Eth2StakePerformanceResource),
    ('/blockchains/eth2/stake/events', Eth2StakingEventsResource),
    ('/blockchains/eth2/events/refetch', RefetchStakingEventsResource),
    ('/blockchains/eth/airdrops', EthereumAirdropsResource),
    ('/blockchains/evm/erc20details', ERC20TokenInfo),
    ('/blockchains/eth/modules/<string:module_name>/data', NamedEthereumModuleDataResource),
    ('/blockchains/eth/modules/data', EthereumModuleDataResource),
    ('/blockchains/eth/modules', EthereumModuleResource),
    ('/blockchains/eth/modules/liquity/balances', LiquityTrovesResource),
    ('/blockchains/eth/modules/liquity/staking', LiquityStakingResource),
    ('/blockchains/eth/modules/liquity/pool', LiquityStabilityPoolResource),
    ('/blockchains/eth/modules/<string:module>/balances', EvmModuleBalancesResource),
    ('/blockchains/eth/modules/<string:module>/v<string:version>/balances', EvmModuleBalancesWithVersionResource),  # noqa: E501
    ('/blockchains/eth/modules/<string:module>/stats', ModuleStatsResource),
    ('/blockchains/evm/accounts', EvmAccountsResource),
    ('/blockchains/type/<string:chain_type>/accounts', ChainTypeAccountResource),
    ('/blockchains/<string:blockchain>/accounts', BlockchainsAccountsResource),
    ('/services/gnosispay/nonce', GnosisPayNonceResource),
    ('/services/gnosispay/token', GnosisPayTokenResource),
    ('/services/gnosispay/admins', GnosisPaySafeAdminsResource),
    ('/services/gnosispay/migration', GnosisPaySafeMigrationResource),
    ('/blockchains/<string:blockchain>/nodes', RpcNodesResource),
    ('/blockchains/<string:blockchain>/tokens/detect', DetectTokensResource),
    (
        '/blockchains/<string:blockchain>/uniswap/v3/positions/detect',
        DetectUniswapV3PositionsResource,
    ),
    ('/blockchains/<string:blockchain>/xpub', BTCXpubResource),
    ('/assets', OwnedAssetsResource),
    ('/assets/types', AssetsTypesResource),
    ('/assets/replace', AssetsReplaceResource),
    ('/assets/all', AllAssetsResource),
    ('/assets/details', AssetsDetailsResource),
    ('/assets/mappings', AssetsMappingResource),
    ('/assets/prices/latest', LatestAssetsPriceResource),
    ('/assets/prices/latest/all', AllLatestAssetsPriceResource),
    ('/assets/prices/historical', HistoricalAssetsPriceResource),
    ('/assets/ignored', IgnoredAssetsResource),
    ('/assets/ignored/whitelist', FalsePositiveSpamTokenResource),
    ('/assets/valuation_excluded', ValuationExcludedAssetsResource),
    ('/assets/spam', SpamTokenResource),
    ('/assets/updates', AssetUpdatesResource),
    ('/assets/user', UserAssetsResource),
    ('/assets/user/download', UserAssetsExportDownloadResource),
    ('/assets/custom', CustomAssetsResource),
    ('/assets/custom/types', CustomAssetsTypesResource),
    ('/actions/ignored', IgnoredActionsResource),
    ('/info', InfoResource),
    ('/ping', PingResource),
    ('/import', DataImportResource),
    ('/import/preflight', DataImportPreflightResource),
    ('/nfts', NFTSResource),
    ('/nfts/balances', NFTSBalanceResource),
    ('/nfts/prices', NFTSPricesResource),
    ('/database/info', DatabaseInfoResource),
    ('/database/backups', DatabaseBackupsResource),
    ('/locations', LocationsTreeResource),
    ('/locations/aliases', LocationAliasesResource),
    ('/locations/all', LocationResource),
    ('/locations/associated', AssociatedLocations),
    ('/locations/labels', LocationLabelsResource),
    ('/locations/<string:identifier>', CustomLocationResource),
    ('/locations/<string:identifier>/usage', LocationUsageResource),
    ('/locations/<string:identifier>/image', LocationImageResource),
    ('/staking/kraken', StakingResource),
    ('/names', AllNamesResource),
    ('/names/ens/reverse', ReverseEnsResource),
    ('/names/ens/resolve', ResolveEnsResource),
    ('/avatars/ens/<string:ens_name>', EnsAvatarsResource),
    ('/nfts/images/<string:file_name>', NftImagesResource),
    ('/names/addressbook/<string:book_type>', AddressbookResource),
    ('/snapshots', DBSnapshotsResource),
    (
        '/snapshots/<int:timestamp>',
        DBSnapshotsResource,
        'per_timestamp_db_snapshots_resource',
    ),
    ('/notes', UserNotesResource),
    ('/cache/<string:cache_type>/clear', ClearCacheResource),
    ('/protocols/data/refresh', ProtocolDataRefreshResource),
    ('/airdrops/metadata', AirdropsMetadataResource),
    ('/defi/metadata', DefiMetadataResource),
    ('/calendar', CalendarResource),
    ('/calendar/reminders', CalendarRemindersResource),
    ('/calendar/google', GoogleCalendarResource),
    ('/services/monerium', MoneriumOAuthResource),
    ('/data_issues', DataIssuesResource),
    ('/data_issues/<int:issue_id>', DataIssueResource),
    ('/data_issues/<int:issue_id>/dismiss', DataIssueDismissResource),
    ('/data_issues/<int:issue_id>/resolve_manually', DataIssueResolveManuallyResource),
    ('/data_issues/<int:issue_id>/reopen', DataIssueReopenResource),
    ('/data_issues/<int:issue_id>/retry_auto_remediation', DataIssueRetryAutoRemediationResource),
    ('/data_issues/<int:issue_id>/explanation', DataIssueExplanationResource),
    ('/data_issues/diagnostics/health', AccountingHealthResource),
    ('/data_issues/diagnostics/issues', DataIssuesDiagnosisResource),
    ('/data_issues/diagnostics/bucket_trace', BucketTraceResource),
    ('/data_issues/diagnostics/transaction', TransactionDiagnosisResource),
    ('/data_issues/diagnostics/bridge_match', BridgeMatchDiagnosisResource),
    ('/data_issues/diagnostics/exchange_transfer_match', ExchangeTransferMatchDiagnosisResource),
    ('/data_issues/remediation_plans', RemediationPlansResource),
    ('/data_issues/remediation_plans/<string:plan_id>', RemediationPlanResource),
    ('/data_issues/remediation_plans/<string:plan_id>/apply', RemediationPlanApplyResource),
    ('/data_issues/remediation_plans/<string:plan_id>/reject', RemediationPlanRejectResource),
    ('/data_issues/remediation_plans/<string:plan_id>/verification', RemediationPlanVerificationResource),  # noqa: E501
    ('/balances/historical', TimestampHistoricalBalanceResource),
    ('/balances/historical/current', CurrentHistoricalBalanceResource),
    ('/balances/historical/assets', HistoricalBalanceAssetsResource),
    ('/balances/historical/asset/series', HistoricalBalanceSeriesResource),
    ('/balances/historical/events', HistoricalBalancesAtEventsResource),
    ('/balances/historical/reconciliation', HistoricalBalancesReconciliationResource),
    ('/balances/historical/asset', HistoricalAssetAmountsResource),
    ('/balances/historical/asset/prices', HistoricalPricesPerAssetResource),
    ('/balances/historical/netvalue', HistoricalNetValueResource),
    ('/balances/historical/onchain', OnchainHistoricalBalanceResource),
    ('/balances/historical/onchain/changes', OnchainBalanceChangesResource),
    ('/balances/historical/onchain/divergence', OnchainHistoricalBalanceDivergenceResource),
    ('/wallet/transfer/token', PrepareTokenTransferResource),
    ('/wallet/transfer/native', PrepareNativeTransferResource),
    ('/wallet/interacted', AddressesInteractedResource),
    ('/wallet/balance', AccountTokenBalanceResource),
    ('/solana/tokens/migrate', SolanaTokenMigrationResource),
]

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _read_internal_mcp_token(session_key: bytes) -> SessionClaims | None:
    """Read an MCP bearer only when its calling process proves possession of the key."""
    scheme, separator, token = request.headers.get('Authorization', '').partition(' ')
    if (
        separator == '' or
        scheme.lower() != 'bearer' or
        (proof := request.headers.get(MCP_BACKEND_PROOF_HEADER)) is None or
        not verify_mcp_backend_proof(key=session_key, token=token, proof=proof)
    ):
        return None
    return read_mcp_token(key=session_key, token=token)


def setup_urls(
        rest_api: RestAPI,
        blueprint: Blueprint,
        urls: URLS,
) -> None:
    for url_tuple in urls:
        if len(url_tuple) == 2:
            route, resource_cls = url_tuple
            endpoint = resource_cls.__name__.lower()
        elif len(url_tuple) == 3:
            route, resource_cls, endpoint = url_tuple
        else:
            raise ValueError(f'Invalid URL format: {url_tuple!r}')
        blueprint.add_url_rule(
            route,
            view_func=resource_cls.as_view(endpoint, rest_api_object=rest_api),
        )


def endpoint_not_found(e: NotFound) -> Response:
    msg = 'invalid endpoint'
    # The isinstance check is because I am not sure if `e` is always going to
    # be a "NotFound" error here
    if isinstance(e, NotFound):
        msg = e.description
    return api_response(FailResult(msg, HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))


CORS_REGEX_ONLY_CHARS: Final = frozenset('\\^$()+?[]{}|')
CORS_IPV6_HOST_RE: Final = re.compile(r'\[[0-9a-f:.]*\]', re.IGNORECASE)
CORS_ANY_PORT_RE: Final = '(?::[0-9]+)?'


def cors_origin_regex(pattern: str) -> re.Pattern[str]:
    """Compile one `--api-cors` glob into a matcher for a whole `Origin` value.

    Only `*` is a wildcard. A browser `Origin` is `scheme://host[:port]` with no
    path, so anything after the authority (`/*`, `/`) is dropped, and a trailing
    `:*` port wildcard also accepts an origin on the scheme's default port, which
    carries no port at all. The brackets of an IPv6 host such as `[::1]` match
    literally and are not mistaken for regex syntax.
    """
    pattern = pattern.strip()
    if CORS_REGEX_ONLY_CHARS.intersection(CORS_IPV6_HOST_RE.sub('', pattern)):
        log.warning(
            'CORS pattern contains regex syntax, which is not supported. '
            'Only * is a wildcard, every other character matches literally',
            pattern=pattern,
        )
    scheme, separator, rest = pattern.partition('://')
    if separator:
        pattern = f'{scheme}://{rest.split("/", 1)[0]}'
    port = CORS_ANY_PORT_RE if pattern.endswith(':*') else ''
    return re.compile(
        '.*'.join(map(re.escape, pattern.removesuffix(':*').split('*'))) + port + r'\Z',
        re.IGNORECASE,
    )


def cors_origin_patterns(cors_domain_list: list[str]) -> list[re.Pattern[str]]:
    """Compile the `--api-cors` list for flask-cors.

    flask-cors runs any string containing `*` through `re.match`, so a glob such
    as `http://localhost:*/*` would act as an unanchored regex prefix and accept
    `http://localhost.evil.com`. Compiled patterns are used as they are.
    """
    return [cors_origin_regex(pattern) for pattern in cors_domain_list]


@parser.error_handler  # type: ignore
@resource_parser.error_handler
@ignore_kwarg_parser.error_handler
def handle_request_parsing_error(
        err: ValidationError,
        _request: werkzeug.local.LocalProxy,
        _schema: Schema,
        error_status_code: int | None,  # pylint: disable=unused-argument
        error_headers: dict | None,  # pylint: disable=unused-argument
) -> None:
    """ This handles request parsing errors generated for example by schema
    field validation failing."""
    msg = str(err)
    if isinstance(err.messages, dict):
        # first key is just the location. Ignore
        key = next(iter(err.messages.keys()))
        msg = json.dumps(err.messages[key])
    elif isinstance(err.messages, list):
        msg = ','.join(err.messages)

    abort(api_response(FailResult(msg, HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)))


def handle_request_field_remote_error(error: RequestFieldRemoteError) -> Response:
    return api_response(request_field_failure(error))


class APIServer:

    _api_prefix = '/api/1'
    _annual_close_path: Final = re.compile(r'\bannual[-_]?close\b', re.IGNORECASE)

    # Routes reachable without a session cookie in the Docker cookie deployment, keyed
    # by (rule, method): what the SPA needs *before* it can obtain a cookie — the
    # login/create screen and the auth-submit calls. The allowlist is per HTTP verb, so
    # only the specific method is opened: POST on `/users/<name>` (login) is reachable,
    # but PATCH on the same rule (premium-credential change / logout) stays gated — the
    # rule alone shares a route with a state-changing, unauthenticated-dangerous verb.
    # Matched on the routing *rule* (not the raw path), so a concrete id like
    # `/users/foo` can't slip past and prefix tricks (`/ping/../settings`) don't matter.
    # Everything else is deny-by-default once a session key is configured;
    # `test_cookie_gate` asserts each route/method is either listed here or 401s.
    _cookie_less_rules = frozenset({
        (f'{_api_prefix}/ping', 'GET'),
        (f'{_api_prefix}/info', 'GET'),
        (f'{_api_prefix}/users', 'GET'),
        (f'{_api_prefix}/users', 'PUT'),
        (f'{_api_prefix}/users/<string:name>', 'POST'),
        (f'{_api_prefix}/users/<string:name>/authenticate', 'POST'),
    })

    # Guard whole annual ledgers and views whose GET writes to disk or consumes state
    # that only one reader gets (an async task's result, the held backend messages). The origin
    # check below covers non-GET verbs only, and a cross-site page can send a GET or
    # HEAD without CORS (an <img>, a no-cors fetch). The frontend calls these with
    # fetch, which sends an Origin, so a cross-site browser request for them is refused
    # unless that Origin is allowed. Non-browser clients send no Sec-Fetch-Site and are
    # unaffected. Matched on the view class, not the URL rule, so every route that
    # mounts the view is covered.
    _cross_site_guarded_views: Final = frozenset({
        DBSnapshotsResource,
        AccountingReportExportResource,
        AnnualCloseResource,
        AnnualCloseExportResource,
        AsyncTasksResource,
        MessagesResource,
    })

    def __init__(
            self,
            rest_api: RestAPI,
            ws_notifier: RotkiNotifier,
            cors_domain_list: list[str] | None = None,
            loopback_hosts_only: bool = False,
    ) -> None:
        flask_app = Flask(__name__)
        self.cors_origins = cors_origin_patterns(cors_domain_list or [])
        self.loopback_hosts_only = loopback_hosts_only  # set by the desktop app only
        if self.cors_origins:
            CORS(flask_app, origins=self.cors_origins)
        blueprint = create_blueprint(self._api_prefix)
        setup_urls(
            blueprint=blueprint,
            rest_api=rest_api,
            urls=URLS_V1,
        )

        self.rest_api = rest_api
        self.rotki_notifier = ws_notifier
        self.flask_app = flask_app
        self.blueprint = blueprint

        self.uvicorn_server: uvicorn.Server | None = None
        self.uvicorn_task: Task | None = None
        self.flask_app.register_blueprint(self.blueprint)

        self.flask_app.errorhandler(HTTPStatus.NOT_FOUND)(endpoint_not_found)
        self.flask_app.register_error_handler(Exception, self.unhandled_exception)
        self.flask_app.register_error_handler(
            RequestFieldRemoteError,
            handle_request_field_remote_error,
        )
        self.flask_app.before_request(self.before_request_callback)
        self.flask_app.after_request(self.after_request_callback)

    @staticmethod
    def unhandled_exception(exception: Exception) -> Response:
        """ Flask.errorhandler when an exception wasn't correctly handled """
        if getattr(g, 'redact_api_payload', False):
            if isinstance(exception, MethodNotAllowed):
                response = api_response(FailResult(
                    exception.description,
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    FailureCause.INVALID_INPUT,
                ))
                response.headers['Allow'] = ', '.join(sorted(exception.valid_methods or ()))
                return response
            return api_response(redacted_internal_error(exception))

        is_rotki_exception = exception.__class__.__module__.startswith('rotkehlchen.')
        if __debug__:
            logger.exception(exception)  # noqa: LOG004  -- this is an error handler
        log.critical(
            'Unhandled exception when processing endpoint request',
            exc_info=True,  # noqa: LOG014  -- this is an error handler
            exception=str(exception),
            traceback=''.join(traceback.format_exception(exception)) if not is_rotki_exception else None,  # noqa: E501
        )
        return api_response(FailResult(
            str(exception),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            FailureCause.INTERNAL,
        ))

    def before_request_callback(self) -> Response | None:
        """Function that runs before each request.

        Returning a Response short-circuits the request; returning None lets it
        proceed as normal.
        """
        view_class = None
        if (endpoint := request.endpoint) is not None:
            view_class = getattr(self.flask_app.view_functions.get(endpoint), 'view_class', None)
        # Redirects and routing errors have no view. Check the decoded path without
        # relying on an exact prefix, since even an extra slash can prevent a match.
        annual_close = view_class in (
            AnnualCloseResource, AnnualClosePreviewResource, AnnualCloseExportResource,
        )
        g.redact_api_payload = (
            annual_close or
            (request.url_rule is None and self._annual_close_path.search(request.path) is not None)
        )
        if self.loopback_hosts_only and not host_is_loopback(request.host):
            return api_response(FailResult(
                'Requests to this host are not allowed',
                HTTPStatus.FORBIDDEN,
                FailureCause.FORBIDDEN,
            ))

        if (
                request.method not in ('GET', 'HEAD', 'OPTIONS') and
                (origin := request.headers.get('Origin')) is not None and
                not self._is_allowed_origin(origin)
        ):
            return api_response(FailResult(
                'Cross-origin requests are not allowed',
                HTTPStatus.FORBIDDEN,
                FailureCause.FORBIDDEN,
            ))

        if (
                request.method in ('GET', 'HEAD') and
                view_class in self._cross_site_guarded_views and
                not self._is_allowed_browser_get()
        ):
            return api_response(FailResult(
                'Cross-origin requests are not allowed',
                HTTPStatus.FORBIDDEN,
                FailureCause.FORBIDDEN,
            ))

        # Read before the session gate so a delayed body is judged against the user
        # logged in once it has arrived. Annual uploads are decoded after authentication
        # and the feature gate. Other endpoints can interpret missing JSON as delete-all.
        json_data = None
        try:
            if request.is_json:
                if annual_close:
                    request.get_data(cache=True)
                else:
                    json_data = request.get_json()
        except BadRequest:
            return api_response(FailResult(
                'Invalid JSON body',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        # Session-cookie gate (Docker). Inert without a key; otherwise deny-by-default
        # against `_cookie_less_rules`, rejecting with a plain 401 so the frontend
        # routes to login. The cookie's `sid` must be the user's active session, so a
        # newer login kicks old windows out (#3156). `/ws` is gated in the ASGI app.
        session_key = self.rest_api.session_key
        if session_key is not None:
            assert self.rest_api.session_store is not None  # built together with session_key
            rule = request.url_rule.rule if request.url_rule is not None else None
            if (rule, request.method) not in self._cookie_less_rules:
                cookie_claims = read_session_token(
                    session_key,
                    request.cookies.get(SESSION_COOKIE_NAME, ''),
                )
                cookie_is_active = (
                    cookie_claims is not None and
                    self.rest_api.session_store.is_active(
                        cookie_claims.username,
                        cookie_claims.sid,
                    )
                )
                if cookie_is_active:
                    assert cookie_claims is not None  # cookie_is_active guarantees claims
                    claims = cookie_claims
                elif (
                    (
                        internal_claims := _read_internal_mcp_token(session_key=session_key)
                    ) is None or
                    not self.rest_api.session_store.is_mcp_active(
                        internal_claims.username,
                        internal_claims.sid,
                    )
                ):
                    return api_response(AUTH_REQUIRED)
                else:
                    claims = internal_claims

                # A credential is only good for the user it was issued to. Validating it
                # proves the session is live, not that it belongs to the data behind this
                # request: core unlocks one user at a time and scopes nothing by the
                # caller, so without this a credential for one user reads whichever
                # database happens to be unlocked.
                #
                # That is reachable because a user change is not always preceded by a
                # logout. A restart clears `user_is_logged_in` without revoking anything,
                # so the next login can be a different user while the previous one's
                # session row is still live and its bearer still in an MCP client.
                #
                # Only checked while a user is unlocked. With none, the credential can
                # reach no user data anyway, and the checks that run then (session
                # validation for the Docker control endpoint) have to keep working after
                # a restart, which is exactly when nobody is logged in.
                if (
                        self.rest_api.rotkehlchen.user_is_logged_in and
                        claims.username != self.rest_api.rotkehlchen.data.username
                ):
                    return api_response(AUTH_REQUIRED)

                g.rotki_session_user = claims.username
                g.rotki_session_sid = claims.sid
                if cookie_is_active:
                    g.rotki_session_exp = claims.exp

        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                'start rotki api',
                method=request.method,
                path='redacted' if g.redact_api_payload else request.path,
                view_args='redacted' if g.redact_api_payload else request.view_args,
                query_string='redacted' if g.redact_api_payload else request.query_string,
                json_data='redacted' if g.redact_api_payload else json_data,
            )
        return None

    def _is_allowed_browser_get(self) -> bool:
        """Return whether a GET or HEAD may reach a guarded view.

        Same-origin requests and requests without fetch metadata (non-browser clients)
        pass. A cross-site or same-site browser request passes only with an allowed
        Origin, which a plain navigation or an <img> load never sends.
        """
        if request.headers.get('Sec-Fetch-Site') in (None, 'same-origin', 'none'):
            return True
        return (
            (origin := request.headers.get('Origin')) is not None and
            self._is_allowed_origin(origin)
        )

    def _is_allowed_origin(self, origin: str) -> bool:
        """Return whether the current request's origin can access this API."""
        return origin_is_allowed(origin=origin, host=request.host, cors_origins=self.cors_origins)

    def admits_websocket(self, host: str | None, origin: str | None) -> bool:
        """Return whether a /ws handshake may proceed, by the rules the REST hook uses.

        A browser always sends Origin on a websocket handshake and CORS does not apply
        to websockets, so any page could otherwise subscribe to the app's broadcasts.
        A handshake without Origin comes from a non-browser client and passes.
        """
        if self.loopback_hosts_only and not host_is_loopback(host):
            return False
        return origin is None or origin_is_allowed(
            origin=origin,
            host=host,
            cors_origins=self.cors_origins,
        )

    def after_request_callback(self, response: Response) -> Response:
        """Function that runs after each completed request

        Logs the response if required. This is determined by the
        fake header rotki-log-result passed to all responses.
        """
        # Rolling session: re-issue the cookie once it is past half its idle window so an
        # active session never expires mid-use, without a Set-Cookie on every response.
        # Only when the gate validated a cookie this request (g.rotki_session_*); the
        # store re-mints the same sid with a fresh exp capped at the absolute ceiling.
        session_user = getattr(g, 'rotki_session_user', None)
        session_sid = getattr(g, 'rotki_session_sid', None)
        session_exp = getattr(g, 'rotki_session_exp', None)
        if (
            session_user is not None and
            session_sid is not None and
            session_exp is not None and
            self.rest_api.session_store is not None and
            time.time() >= session_exp - SESSION_IDLE_TTL / 2
        ):
            token = self.rest_api.session_store.reissue(session_user, session_sid)
            if token is not None:
                set_session_cookie(
                    response=response,
                    token=token,
                    secure=session_cookie_is_secure(request.headers),
                )

        # Always pop the internal header so it never leaks to the client.
        log_result = response.headers.pop('rotki-log-result', 'True') == 'True'
        if redact_payload := getattr(g, 'redact_api_payload', False):
            response.cache_control.no_store = True
        # Only inspect the response body when debug logging is actually enabled.
        # In packaged builds the backend runs at CRITICAL, and even in DEBUG mode
        # avoid parsing/copying/repr()-formatting JSON payloads that cannot contain
        # any redacted key.
        if log.isEnabledFor(logging.DEBUG):
            if not log_result or redact_payload:
                logged_result: Any = 'redacted'
            elif not response.is_json or response.direct_passthrough:
                logged_result = None
            elif REDACTED_JSON_KEY_RE.search(raw_body := response.get_data()) is None:
                logged_result = raw_body.decode('utf-8', errors='replace')
            else:
                logged_result = response.json
            log.debug(
                'end rotki api',
                method=request.method,
                path='redacted' if redact_payload else request.path,
                view_args='redacted' if redact_payload else request.view_args,
                query_string='redacted' if redact_payload else request.query_string,
                status_code=response.status_code,
                result=logged_result,
            )
        return response

    def run(self, host: str = '127.0.0.1', port: int = 5042, **kwargs: Any) -> None:
        """This is only used for the data faker and not used in production"""
        self.flask_app.run(host=host, port=port, **kwargs)

    def start(
            self,
            host: str = '127.0.0.1',
            rest_port: int = 5042,
            ws_ping_interval: float | None = 60,
            ws_ping_timeout: float | None = 60,
    ) -> None:
        """This is used to start the API server in production

        One uvicorn server on one port serves the REST api (via the WSGI
        bridge) and the /ws websocket route, with its asyncio event loop
        running on a dedicated thread.

        The websocket keepalive ping settings are overridable (None disables)
        because the test harness must turn them off: freezegun patches
        time.monotonic, so tests that jump frozen time fire the ping and
        pong-timeout timers spuriously, killing test websocket connections.
        """
        config = uvicorn.Config(
            app=create_asgi_app(
                flask_app=self.flask_app,
                rotki_notifier=self.rotki_notifier,
                rest_api=self.rest_api,
                admits_websocket=self.admits_websocket,
            ),
            host=host,
            port=rest_port,
            log_config=None,  # inherit rotki's logging configuration
            access_log=False,  # the flask before/after request callbacks already log
            # Shed load instead of queueing without bound: past this many concurrent
            # connections (idle keep-alive and websockets included) uvicorn answers
            # 503 immediately. Far above anything normal use reaches, but it turns a
            # saturated server into fast failures clients can retry instead of a
            # silently growing FIFO behind the WSGI worker pool.
            limit_concurrency=256,
            # The old gevent server never closed idle keep-alive connections; the
            # uvicorn default of 5s races api consumers whose pooled requests
            # sessions reuse a connection just as the server closes it, surfacing
            # as spurious connection resets.
            timeout_keep_alive=300,
            # uvicorn deprecated its `websockets` implementation (the legacy websockets
            # API) and will point `websockets` at this one in a future release
            ws='websockets-sansio',
            # Generous keepalive pings: without them a silently dead TCP peer
            # (crashed frontend, network drop without FIN) is detected only by
            # TCP retransmit timeouts (15-30 min) or never, since send() is an
            # enqueue that cannot fail for a nominally-open connection. The
            # default 60s/60s values are deliberately far above the 20s/20s
            # uvicorn defaults whose late pongs dropped GIL-starved clients in
            # CI-like load, and browsers answer pings in the network stack so
            # even a breakpointed frontend still pongs.
            ws_ping_interval=ws_ping_interval,
            ws_ping_timeout=ws_ping_timeout,
            # bound the graceful shutdown: without it uvicorn waits forever for
            # in-flight requests, and stop()'s join would abandon a still-serving
            # loop thread instead of letting it wind down
            timeout_graceful_shutdown=4,
        )
        self.uvicorn_server = uvicorn.Server(config)
        self.uvicorn_task = Task(name='rotki api server', target=self.uvicorn_server.run).start()
        while not self.uvicorn_server.started:  # wait for the listening socket
            if self.uvicorn_task.dead:  # died at startup (e.g. port already bound)
                raise OSError(
                    f'The rotki API server failed to start at {host}:{rest_port}. '
                    f'Check the logs for more details',
                ) from self.uvicorn_task.exception
            time.sleep(0.01)

        if 'pytest' not in sys.modules:  # do not check
            if __debug__:
                msg = 'rotki is running in __debug__ mode'
                print(msg)
                log.info(msg)
            log.info('Starting rotki %s', get_current_version().our_version)
            msg = f'rotki REST API server is running at: {host}:{rest_port} with loglevel {logging.getLevelName(logging.root.level)}'  # noqa: E501
            print(msg)
            log.info(msg)

    def stop(self, timeout: int = 5) -> None:
        """Stops the API server, giving running handlers a grace period to finish"""
        if self.uvicorn_server is not None:
            self.uvicorn_server.should_exit = True
            if self.uvicorn_task is not None:
                self.uvicorn_task.join(timeout=timeout)
            self.uvicorn_server = None
            self.uvicorn_task = None

        self.rest_api.stop()
