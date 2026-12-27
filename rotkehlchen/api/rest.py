import datetime
import hmac
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from collections import defaultdict
from contextlib import contextmanager, nullcontext, suppress
from functools import wraps
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, overload

import machineid
from flask import Response, g, request, send_file
from sqlcipher3 import dbapi2 as sqlcipher
from web3.exceptions import BadFunctionCallOutput
from werkzeug.datastructures import FileStorage

from rotkehlchen.accounting.annual.types import ANNUAL_CLOSE_DISABLED
from rotkehlchen.accounting.cost_basis.export import (
    StaleCostBasisError,
    export_pnl_report as run_pnl_report_export,
)
from rotkehlchen.accounting.cost_basis.pnl import (
    RealizedPnlGroupBy,
    query_events_cost_basis,
    query_realized_pnl,
)
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.export.csv import (
    FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV,
    CSVWriteError,
)
from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet, BalanceType
from rotkehlchen.accounting.structures.processed_event import AccountingEventExportType
from rotkehlchen.api.rest_helpers.downloads import (
    close_stream_before_last_chunk,
    discard_pending_downloads,
    register_post_download_cleanup,
)
from rotkehlchen.api.rest_helpers.wrap import calculate_wrap_score
from rotkehlchen.api.result import (
    AUTH_REQUIRED,
    ApiResult,
    FailResult,
    OkResult,
    api_response,
    redacted_internal_error,
    serialize_result,
)
from rotkehlchen.api.services.accounting import AccountingService
from rotkehlchen.api.services.accounts import AccountsService
from rotkehlchen.api.services.assets import AssetsService
from rotkehlchen.api.services.balances import BalancesService
from rotkehlchen.api.services.banks import BanksService
from rotkehlchen.api.services.exchanges import ExchangesService
from rotkehlchen.api.services.external_services import ExternalServicesService
from rotkehlchen.api.services.history import HistoryService
from rotkehlchen.api.services.history_events import HistoryEventsService
from rotkehlchen.api.services.integrations import IntegrationsService
from rotkehlchen.api.services.locations import LocationsService
from rotkehlchen.api.services.settings import SettingsService, serialize_settings
from rotkehlchen.api.services.transactions import TransactionsService
from rotkehlchen.api.services.user_data import UserDataService
from rotkehlchen.api.session_store import SESSION_DB_NAME, SessionStore
from rotkehlchen.api.session_token import (
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    read_mcp_token,
    read_session_token,
    session_cookie_is_secure,
    set_session_cookie,
)
from rotkehlchen.api.v1.types import IncludeExcludeFilterData, TaskName
from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.assets.asset import (
    Asset,
    AssetWithNameAndType,
    AssetWithOracles,
    CustomAsset,
    EvmToken,
    SolanaToken,
)
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.balances.historical import (
    HistoricalBalanceEntry,
    HistoricalBalancesManager,
)
from rotkehlchen.chain.ethereum.airdrops import check_airdrops
from rotkehlchen.chain.ethereum.modules.lido_csm.constants import LidoCsmStakingModule
from rotkehlchen.chain.ethereum.modules.lido_csm.metrics import LidoCsmMetricsFetcher
from rotkehlchen.chain.ethereum.modules.lido_csm.utils import follow_stored_node_operators
from rotkehlchen.chain.ethereum.modules.liquity.statistics import get_stats as get_liquity_stats
from rotkehlchen.chain.evm.types import (
    ChainID,
    EvmIndexer,
    WeightedNode,
)
from rotkehlchen.chain.solana.utils import lamports_to_sol
from rotkehlchen.concurrency import (
    DEFAULT_CANCEL_GRACE_SECONDS,
    CancellationToken,
    Task,
    TaskCancelledError,
    current_token,
    exception_of,
    join_forwarding_cancellation,
    result_of,
    wait,
)
from rotkehlchen.connections.types import ConnectionIdentifier
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.misc import (
    AIRDROPS_TOLERANCE,
    DEFAULT_LOGLEVEL,
    DEFAULT_MAX_LOG_BACKUP_FILES,
    DEFAULT_MAX_LOG_SIZE_IN_MB,
    DEFAULT_SQL_VM_INSTRUCTIONS_CB,
    GLOBALDIR_NAME,
    HTTP_STATUS_INTERNAL_DB_ERROR,
)
from rotkehlchen.db.cache import (
    IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX,
    DBCacheStatic,
    mark_stale_from_ts,
)
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    LINKABLE_ACCOUNTING_PROPERTIES,
    LINKABLE_ACCOUNTING_SETTINGS_NAME,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.drivers.sqlite import REDACT_SQL_BINDINGS
from rotkehlchen.db.eth2 import DBEth2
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
    TimestampProximityOrder,
    UserNotesFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.lido_csm import DBLidoCsm, LidoCsmNodeOperator
from rotkehlchen.db.liquidity_pools import DBLiquidityPools
from rotkehlchen.db.locations import DBLocations
from rotkehlchen.db.reports import DBAccountingReports
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.api import (
    AuthenticationError,
    IncorrectApiKeyFormat,
    PremiumApiError,
    PremiumAuthenticationError,
    PremiumPermissionError,
    RotkehlchenPermissionError,
)
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    BackupTooLargeError,
    DBSchemaError,
    DBUpgradeError,
    EthSyncError,
    InputError,
    ModuleInactive,
    NotFoundError,
    RemoteBackupError,
    RemoteError,
    SystemPermissionError,
    cause_of,
    combined_cause,
)
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.constants import (
    ALL_SUPPORTED_EXCHANGES,
    SUPPORTED_EXCHANGES,
    serialize_exchange_connectors,
)
from rotkehlchen.exchanges.utils import query_binance_exchange_pairs
from rotkehlchen.externalapis.github import Github
from rotkehlchen.feature_flags import is_accounting_update_enabled
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.asset_updates.manager import ASSETS_VERSION_KEY
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.actions import build_suggested_actions
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind, IssueState
from rotkehlchen.history.data_issues.cost_basis_context import (
    get_missing_cost_basis_contexts_for_issues,
    get_missing_cost_basis_summary,
)
from rotkehlchen.history.data_issues.diagnostics import (
    explain_data_issue,
    get_accounting_health,
    list_data_issues as list_data_issues_diagnosis,
    make_bucket,
    trace_bucket,
)
from rotkehlchen.history.data_issues.manager import (
    DataIssuesManager,
    make_auto_remediation_attempt,
)
from rotkehlchen.history.data_issues.reconciliation import (
    ReconciliationBucket,
    ReconciliationReport,
    get_reconciliation_report,
)
from rotkehlchen.history.data_issues.remediation.plans import (
    PlanKind,
    RemediationError,
    apply_plan as apply_remediation_plan,
    get_plan as get_remediation_plan,
    preview_bridge_link,
    preview_redecode,
    reject_plan as reject_remediation_plan,
    verify_plan as verify_remediation_plan,
)
from rotkehlchen.history.data_issues.transaction_diagnostics import (
    compare_onchain_balance_changes,
    explain_bridge_match,
    explain_exchange_transfer_match,
    inspect_transaction,
)
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntryType,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.skipped import (
    export_skipped_external_events,
    get_skipped_external_events_summary,
    reprocess_skipped_external_events,
)
from rotkehlchen.locations.types import LocationIdentifier, LocationResolutionStatus
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.premium.premium import (
    ASSET_MOVEMENT_MATCHING_CAPABILITY,
    PremiumCredentials,
    UserLimitType,
    get_free_capabilities,
    get_user_limit,
    has_premium_capability,
)
from rotkehlchen.premium.sync import NO_REMOTE_BACKUP_MSG
from rotkehlchen.serialization.serialize import (
    PreSerializedDict,
    PreSerializedList,
    process_result,
)
from rotkehlchen.tasks.bridges import (
    ENTRY_TYPES_TO_EXCLUDE_FROM_BRIDGE_MATCHING,
    create_bridge_counterpart_event,
    find_bridge_transaction_exact_matches,
    find_bridge_transaction_matches,
    get_bridge_match_assets_in_collection,
    get_unmatched_bridge_events,
    process_bridge_transactions,
    resolve_bridge_event_external,
    update_bridge_matched_event,
)
from rotkehlchen.tasks.events import (
    ENTRY_TYPES_TO_EXCLUDE_FROM_MATCHING,
    find_asset_movement_matches,
    find_customized_event_duplicate_groups,
    get_already_matched_event_ids,
    get_unmatched_asset_movements,
    process_asset_movements,
    resolve_asset_movement_external,
    should_exclude_possible_match,
    update_asset_movement_matched_event,
)
from rotkehlchen.types import (
    AVAILABLE_MODULES_MAP,
    CHAINS_WITH_PENDING_TX_DECODING_TYPE,
    CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
    CHAINS_WITH_TRANSACTIONS_TYPE,
    CHAINS_WITH_TX_DECODING_TYPE,
    EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
    EVM_EVMLIKE_CHAINS_WITH_TRANSACTIONS_TYPE,
    SOLANA_TOKEN_KINDS_TYPE,
    SUPPORTED_BITCOIN_CHAINS_TYPE,
    SUPPORTED_CHAIN_IDS,
    SUPPORTED_EVM_CHAINS_TYPE,
    SUPPORTED_SUBSTRATE_CHAINS_TYPE,
    AddressbookEntry,
    AddressbookType,
    ApiKey,
    ApiSecret,
    BlockchainAddress,
    BTCAddress,
    BTCTxId,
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
    PurgeableModuleName,
    SolanaAddress,
    SubstrateAddress,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    UserNote,
)
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now, ts_sec_to_ms
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence
    from types import EllipsisType

    from rotkehlchen.accounting.cost_basis.price_impact import MissingPriceImpact
    from rotkehlchen.assets.asset import CryptoAsset
    from rotkehlchen.balances.manual import ManuallyTrackedBalance
    from rotkehlchen.banks.manifest import BankConnectorType
    from rotkehlchen.chain.accounts import OptionalBlockchainAccount, SingleBlockchainAccountData
    from rotkehlchen.chain.balances import BlockchainBalancesUpdate
    from rotkehlchen.chain.bitcoin.xpub import XpubData
    from rotkehlchen.chain.ethereum.modules.eth2.structures import PerformanceStatusFilter
    from rotkehlchen.chain.ethereum.modules.nft.structures import NftLpHandling
    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.data_import.manager import DataImportSource
    from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, ReminderEntry
    from rotkehlchen.db.settings import ModifiableDBSettings
    from rotkehlchen.db.utils import DBAssetBalance, LocationData
    from rotkehlchen.exchanges.kraken import KrakenAccountType
    from rotkehlchen.exchanges.regions import ExchangeRegion, RawExchangeRegion
    from rotkehlchen.history.data_issues.bucket_checks import BucketStatus
    from rotkehlchen.history.data_issues.types import (
        DataIssue,
        MissingCostBasisContext,
        MissingCostBasisSummary,
    )
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.history.types import HistoricalPriceOracle
    from rotkehlchen.rotkehlchen import Rotkehlchen


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# How long a logout waits for in-flight session-using sync requests to finish
# before proceeding with the teardown anyway (same abandon policy as api tasks
# that ignore their cancellation)
LOGOUT_DRAIN_TIMEOUT_SECONDS: Final = 10

# Sent by each frontend so it only sees and consumes the async tasks it spawned.
# Several browsers or devices can use one backend session at the same time, and
# without it each would collect the others' results. Not an authorization
# boundary: the session gate is.
CLIENT_ID_HEADER: Final = 'X-Rotki-Client-Id'

# How long a completed task result waits for its client before it is dropped. Only
# the spawning client can read it, so a client that went away for good would
# otherwise leave it in memory until logout. A live client reads it within seconds.
UNREAD_TASK_RESULT_TTL_SECONDS: Final = 1800

_ANNUAL_CLOSE_DISABLED: Final = FailResult(
    ANNUAL_CLOSE_DISABLED, HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND,
)


def _request_client_id() -> str | None:
    """The calling client's id, or None for a client that sends none"""
    return request.headers.get(CLIENT_ID_HEADER) or None


def _wrap_remote_query[T](
        query: Callable[[], T],
        serialize: Callable[[T], Any],
) -> ApiResult:
    """Run a query against an external service and wrap its serialized result.

    A RemoteError is returned as a bad gateway failure result.
    """
    try:
        result = query()
    except RemoteError as e:
        return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

    return OkResult(serialize(result))


def _remote_backup_failure(error: RemoteError | PremiumAuthenticationError) -> FailResult:
    """A request about the remote backup the rotki server failed or refused. Always a bad
    gateway with the cause saying why: a rejected premium key is not a 401, which the
    frontend takes for its own session ending."""
    return FailResult(str(error), HTTPStatus.BAD_GATEWAY, cause_of(error, FailureCause.AUTH))


def _premium_failure_cause(error: Exception) -> FailureCause:
    """The cause of a failed premium verification. PremiumAuthenticationErrors wrap what
    stopped the verification, so only one with no such original rejected the credentials."""
    original = error.__cause__
    while isinstance(original, PremiumAuthenticationError):
        original = original.__cause__
    if isinstance(original, RemoteError):
        return original.cause
    if isinstance(original, PremiumPermissionError):
        return FailureCause.FORBIDDEN
    if isinstance(original, RemoteBackupError):
        return FailureCause.REMOTE_REJECTED
    if isinstance(original, machineid.MachineIdNotFound):
        return FailureCause.INTERNAL  # no other key would work
    return FailureCause.AUTH


def _serialize_task_outcome(task_result: ApiResult) -> PreSerializedDict:
    """The `completed` entry of a finished task, with the status the request would have
    answered with had it run synchronously. Already serialized, so the task status
    response that carries it does not walk it again."""
    return PreSerializedDict({
        'status': 'completed',
        'outcome': serialize_result(task_result),
        'status_code': task_result.status,
    })


def async_api_call(session_token: bool = False) -> Callable:
    """
    This is a decorator that should be used with endpoints that can be called asynchronously.
    It reads `async_query` argument from the wrapped function to determine whether to call
    asynchronously or not. Defaults to synchronous mode.

    Endpoints that it wraps must return an ApiResult, or a Response for a file download.
    This decorator reads the dictionary and transforms it to a Response object.

    `session_token=True` (account creation) opens a new session for the `name` kwarg
    and ships its signed `rotki_session` HttpOnly cookie on the response — the
    immediate `{task_id}` ack in async mode, or the result Response in sync mode. A
    new account's credentials are self-validating, so unlike login it needs no
    separate `authenticate` step; setting the cookie up front means create's gated
    `/tasks` poll already carries it. Inert when no session key is configured (the
    Electron app and dev/standalone, which don't use the cookie).

    The mint is guarded so a create that cannot succeed never touches the session
    store: it is skipped when a user is already logged in (the create will 409, and
    minting would clobber that user's active session — kicking their live window via
    the network-reachable, cookie-less create endpoint), and when an account with that
    name already exists (the create will fail, and until it did the cookie would be a
    live session for that account). If the create still fails afterwards (bad premium
    key, unlock error, an unexpected exception) the just-minted session is revoked so a
    failed create leaves no live session behind for a user that was never created.
    """
    def wrapper(func: Callable[..., ApiResult | Response]) -> Callable[..., Response]:
        def inner(rest_api: RestAPI, async_query: bool = False, **kwargs: Any) -> Response:
            token: str | None = None
            # only mint for account creation, and only when it can actually proceed
            mint_session = (
                session_token and
                rest_api.session_store is not None and
                not rest_api.rotkehlchen.user_is_logged_in and
                kwargs['name'] not in rest_api.rotkehlchen.data.get_users()
            )
            if mint_session:
                name = kwargs['name']
                token = rest_api.session_store.login(name)  # type: ignore[union-attr]  # store is not None when mint_session
                command = _revoke_session_on_failed_create(func, name)
            else:
                command = func

            if async_query is True:
                response = rest_api._query_async(command=command, **kwargs)
            else:
                result = command(rest_api, **kwargs)
                if isinstance(result, Response):  # returning a file in an async response
                    return result
                if mint_session and isinstance(result, FailResult):
                    token = None  # revoke ran inside command; don't ship a dead cookie
                response = api_response(result)

            if token is not None:
                set_session_cookie(
                    response=response,
                    token=token,
                    secure=session_cookie_is_secure(request.headers),
                )
            return response

        return inner
    return wrapper


def _revoke_session_on_failed_create(
        func: Callable[..., ApiResult | Response],
        name: str,
) -> Callable[..., ApiResult | Response]:
    """Wrap an account-creation command so the session minted for `name` on the ack is
    revoked when the create itself fails: reported as a FailResult or raised. Runs in the
    async task worker, so revocation happens once the outcome is known."""
    def wrapped(rest_api: RestAPI, **kwargs: Any) -> ApiResult | Response:
        try:
            result = func(rest_api, **kwargs)
        except BaseException:
            if rest_api.session_store is not None:
                rest_api.session_store.revoke(name)
            raise
        if isinstance(result, FailResult) and rest_api.session_store is not None:
            rest_api.session_store.revoke(name)
        return result
    return wrapped


def login_lock() -> Callable:
    """
    This is a decorator that uses the login lock at RestAPI to avoid a race condition between
    async tasks using the user unlock logic.

    It has to be applied below async_api_call so that the lock is held while the wrapped
    function actually runs in the spawned task, and not just while it is dispatched.
    """
    def wrapper(func: Callable[..., Response]) -> Callable[..., Response]:
        def inner(rest_api: RestAPI, **kwargs: Any) -> Response:
            with rest_api.login_lock:
                return func(rest_api, **kwargs)
        return inner
    return wrapper


def accounting_update_required(message: str, response: bool = False) -> Callable:
    """Require the accounting update feature flag for an API endpoint."""
    def wrapper(func: Callable) -> Callable:
        @wraps(func)
        def inner(*args: Any, **kwargs: Any) -> ApiResult | Response:
            if is_accounting_update_enabled() is False:
                fail_result = FailResult(message, HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
                if response is True:
                    return api_response(fail_result)
                return fail_result

            return func(*args, **kwargs)
        return inner
    return wrapper


class RestAPI:
    """ The Object holding the logic that runs inside all the API calls"""
    def __init__(self, rotkehlchen: Rotkehlchen) -> None:
        self.rotkehlchen = rotkehlchen
        self.accounts_service = AccountsService(rotkehlchen)
        self.accounting_service = AccountingService(rotkehlchen)
        self.assets_service = AssetsService(rotkehlchen)
        self.balances_service = BalancesService(rotkehlchen)
        self.exchanges_service = ExchangesService(rotkehlchen)
        self.banks_service = BanksService(rotkehlchen)
        self.external_services_service = ExternalServicesService(rotkehlchen)
        self.history_events_service = HistoryEventsService(rotkehlchen)
        self.history_service = HistoryService(rotkehlchen)
        self.integrations_service = IntegrationsService(rotkehlchen)
        self.locations_service = LocationsService(rotkehlchen)
        self.settings_service = SettingsService(rotkehlchen)
        self.transactions_service = TransactionsService(rotkehlchen)
        self.user_data_service = UserDataService(rotkehlchen)
        self.stop_event = threading.Event()
        self.main_loop_task = self.rotkehlchen.start()
        self.main_loop_task.add_done_callback(self._handle_task_death)
        self.task_lock = threading.Semaphore()
        self.login_lock = threading.Lock()  # a Lock and not a Semaphore since .locked() is needed
        self.migration_lock = threading.Semaphore()
        self.task_id = 0
        self.task_results: dict[int, ApiResult] = {}
        # Guarded by task_lock. Non-None while api tasks are being cancelled at
        # logout/shutdown and until the teardown finishes: a task spawned in that
        # window is cancelled on the spot, so it dies at its first checkpoint as an
        # expected death instead of escaping cancellation and running (uncancelled)
        # against the session being torn down.
        self.api_tasks_stop_reason: str | None = None
        # Coordination between sync request handlers using the logged-in session and
        # user_logout: handlers register via session_usage() and logout waits for
        # them to drain before tearing down the DB, else a handler that passed the
        # logged-in check crashes on the connection being closed under it.
        self._session_usage_cond = threading.Condition()
        self._inflight_session_requests = 0  # guarded by _session_usage_cond
        self._session_teardown = False  # guarded by _session_usage_cond
        self._thread_session_requests = threading.local()  # how many slots THIS thread holds
        # Session-token signing key, injected by the operator as `ROTKI_SESSION_KEY`
        # (UTF-8 bytes) only when the Docker cookie gate is on. core signs tokens
        # with it on `authenticate`/create; the gate, the WS and colibri validate.
        # None ⇒ feature off, so no token is ever minted (Electron/dev unaffected).
        session_key = os.environ.get('ROTKI_SESSION_KEY') or None
        self.session_key: bytes | None = session_key.encode('utf-8') if session_key else None
        # Authority for the active session (Docker cookie). Per-user single-active,
        # mirrored to session.db (next to global.db) so sessions survive a restart. A
        # new login for a user kicks that user's previous session ⇒ its cookie 401s at
        # the gate/WS (#3156). None ⇒ feature off (Electron/dev, no cookie).
        self.session_store: SessionStore | None = (
            SessionStore(
                db_path=self.rotkehlchen.data_dir / GLOBALDIR_NAME / SESSION_DB_NAME,
                session_key=self.session_key,
            ) if self.session_key is not None else None
        )
        if self.session_store is not None:
            # The /ws gate only runs at the handshake, so a socket accepted under a
            # session that is later revoked or displaced would keep receiving
            # broadcasts. Sweeping on every store change covers logout, same-user
            # takeover and displacement by another user in one place.
            self.session_store.on_sessions_changed = self._disconnect_revoked_websockets

    def _disconnect_revoked_websockets(self) -> None:
        """Drop every websocket whose session is no longer the live one for its user.

        A connection carries the username/sid its handshake was accepted under; None
        for both means the cookie gate was off when it connected, so there is nothing
        to revoke it against.
        """
        def is_authorized(username: str | None, sid: str | None) -> bool:
            if username is None or sid is None:
                return True
            return self.session_store is not None and self.session_store.is_active(username, sid)

        self.rotkehlchen.rotki_notifier.disconnect_deauthorized(is_authorized)

    def session_is_for_another_user(self) -> bool:
        """Whether the credential the session gate accepted for this request is no longer
        good for the user unlocked now.

        The gate only ties a credential to the unlocked user while one is logged in. It runs
        after the JSON body has been read, so a request whose body is held back is judged
        against the user logged in once the body has arrived. The gate still runs before the
        handler, and a login or a revocation can land in between, and a non-JSON body is
        only read by the handler itself. Handlers that touch user data therefore call this
        once a session is usable, so the binding is checked again against the user who is
        logged in at that moment.
        """
        if self.session_store is None:
            return False

        username = getattr(g, 'rotki_session_user', None)
        sid = getattr(g, 'rotki_session_sid', None)
        if username is None or sid is None:  # a cookie-less route, never gated
            return False

        return username != self.rotkehlchen.data.username or not (
            self.session_store.is_active(username, sid) or
            self.session_store.is_mcp_active(username, sid)
        )

    @contextmanager
    def session_usage(self) -> Generator[bool]:
        """Register the calling request as using the logged-in session for its
        duration, so that a concurrent logout waits for it before tearing the DB
        down. Yields False when there is no usable session -- either no user is
        logged in or a logout is already in progress -- in which case the caller
        must not touch any session state and reply accordingly.
        """
        with self._session_usage_cond:
            if self.rotkehlchen.user_is_logged_in is False or self._session_teardown:
                usable = False
            else:
                usable = True
                self._inflight_session_requests += 1
                self._thread_session_requests.count = getattr(self._thread_session_requests, 'count', 0) + 1  # noqa: E501
        try:
            yield usable
        finally:
            if usable:
                with self._session_usage_cond:
                    self._inflight_session_requests -= 1
                    self._thread_session_requests.count -= 1
                    self._session_usage_cond.notify_all()

    def _drain_session_requests(self) -> None:
        """Wait until no sync request except the ones held by this thread (the
        logout request itself) is using the session anymore. Bounded: after
        LOGOUT_DRAIN_TIMEOUT_SECONDS the teardown proceeds anyway and any still
        running request may fail, which is logged."""
        own_slots = getattr(self._thread_session_requests, 'count', 0)
        deadline = time.monotonic() + LOGOUT_DRAIN_TIMEOUT_SECONDS
        with self._session_usage_cond:
            while self._inflight_session_requests > own_slots:
                if (remaining := deadline - time.monotonic()) <= 0:
                    log.warning(
                        'Proceeding with logout teardown while sync requests are still running',
                        inflight=self._inflight_session_requests - own_slots,
                    )
                    break
                self._session_usage_cond.wait(timeout=remaining)

    # - Private functions not exposed to the API
    def _new_task_id(self) -> int:
        with self.task_lock:
            task_id = self.task_id
            self.task_id += 1
        return task_id

    def _write_task_result(self, task_id: int, result: ApiResult) -> None:
        with self.task_lock:
            for task in self.rotkehlchen.api_tasks:
                if task.task_id == task_id:
                    task.completed_at = ts_now()
                    self.task_results[task_id] = result
                    return

        # An abandoned task of a torn-down session finishing late: its entry was
        # cleared from api_tasks at logout/shutdown (a live task stays in the list
        # until its outcome is fetched), so the result would be unreachable through
        # the API and only pin the previous user's data in memory until the next logout.
        log.debug('Discarding the result of task %s which is no longer tracked', task_id)

    def _drop_unread_task_results(self) -> None:
        """Drop the tasks whose result waited longer than UNREAD_TASK_RESULT_TTL_SECONDS
        for its client. Must be called holding the task lock."""
        cutoff = ts_now() - UNREAD_TASK_RESULT_TTL_SECONDS
        kept: list[Task] = []
        expired_ids: list[int | None] = []
        for task in self.rotkehlchen.api_tasks:
            if task.completed_at is not None and task.completed_at < cutoff:
                self.task_results.pop(task.task_id, None)  # type: ignore[arg-type]  # api tasks always have an id
                expired_ids.append(task.task_id)
            else:
                kept.append(task)

        if len(expired_ids) != 0:
            self.rotkehlchen.api_tasks[:] = kept
            log.debug('Dropped the results of tasks nobody read in time', task_ids=expired_ids)

    def _handle_task_death(self, task: Task) -> None:
        """Done-callback of the main loop and the async-query tasks. Successful
        async-query tasks have already written their result in _do_query_async."""
        if task.exception is None:
            return

        task_id = task.task_id
        task_str = f'Task {task_id}' if task_id is not None else 'The main loop task'
        if (
                isinstance(task.exception, TaskCancelledError) or
                # died at an arbitrary point after cancellation, e.g. on the
                # closed DB of a logged-out user -- expected, not an error
                ((token := task.cancellation_token) is not None and token.cancelled)
        ):
            log.debug(
                '%s was cancelled. %s',
                task_str,
                '' if task.redact_api_payload else task.exception,
            )
            if task_id is not None:
                self._write_task_result(
                    task_id,
                    FailResult('', HTTPStatus.OK, FailureCause.CANCELLED),
                )
            return

        if task.redact_api_payload and task_id is not None:
            self._write_task_result(task_id, redacted_internal_error(task.exception))
            return

        log.error(
            '%s dies with exception: %s.\nException Name: %s\nException Info: %s\n'
            'Traceback:\n %s',
            task_str,
            task.exception,
            task.exc_info[0],  # type: ignore[index]  # exc_info is set whenever exception is
            task.exc_info[1],  # type: ignore[index]
            ''.join(traceback.format_tb(task.exc_info[2])),  # type: ignore[index]
        )
        # also write an error for the task result if it's not the main loop
        if task_id is not None:
            self._write_task_result(task_id, FailResult(
                f'The backend query task died unexpectedly: {task.exception!s}',
                HTTPStatus.INTERNAL_SERVER_ERROR,
                FailureCause.INTERNAL,
            ))

    def _do_query_async(self, command: Callable, task_id: int, **kwargs: Any) -> None:
        log.debug(f'Async task with task id {task_id} started')
        result = command(self, **kwargs)
        self._write_task_result(task_id, result)

    def _query_async(self, command: Callable, **kwargs: Any) -> Response:
        task_id = self._new_task_id()
        task = Task(
            name=f'API task {task_id}',
            target=self._do_query_async,
            args=(command, task_id),
            kwargs=kwargs,
            token=CancellationToken(),
        )
        task.task_id = task_id
        task.client_id = _request_client_id()
        task.redact_api_payload = getattr(g, 'redact_api_payload', False)
        task.api_command = command  # inspected by maybe_cancel_running_tx_query_tasks
        task.add_done_callback(self._handle_task_death)
        with self.task_lock:
            self.rotkehlchen.api_tasks.append(task)
            if self.api_tasks_stop_reason is not None:
                # logout/shutdown is tearing the session down: die at the first
                # checkpoint (before the command runs) as an expected death
                task.request_cancellation(self.api_tasks_stop_reason)
        task.start()
        return api_response(OkResult({'task_id': task_id}))

    def _cancel_api_tasks(self, reason: str) -> None:
        """Cancel all api tasks and give them a short grace period to exit at
        their next checkpoint. Tasks cannot be killed since phase 5 of the
        gevent removal migration: a task that does not make it (e.g. stuck in
        a remote query) is abandoned and dies at its next checkpoint, with its
        death logged without alerting the user since its token shows the
        cancellation was deliberate."""
        # A premium download replaces the open user DB. Let that critical section and its
        # failure cleanup finish before cancellation can reach a database checkpoint. The
        # manager does not exist yet on API servers without an initialized user session.
        premium_sync_manager = getattr(self.rotkehlchen, 'premium_sync_manager', None)
        with (
            nullcontext() if premium_sync_manager is None
            else premium_sync_manager.database_restore_lock
        ):
            with self.task_lock:
                # From here on newly spawned tasks are cancelled at spawn (see
                # _query_async), so a task slipping in during the grace period below
                # cannot escape cancellation. Reset by user_logout and session takeover
                # once their teardown is done; deliberately never reset on shutdown.
                self.api_tasks_stop_reason = reason
                pending = [x for x in self.rotkehlchen.api_tasks if x.dead is False]
            if len(pending) != 0:
                for task in pending:
                    task.request_cancellation(reason)
                wait(pending, timeout=DEFAULT_CANCEL_GRACE_SECONDS)
                if len(survivors := [x.task_id for x in pending if x.dead is False]) != 0:
                    log.warning(
                        'Abandoning cancelled api tasks that did not exit within the grace period',
                        task_ids=survivors,
                    )
            with self.task_lock:
                self.rotkehlchen.api_tasks.clear()

    # - Public functions not exposed via the rest api
    def stop(self) -> None:
        # Stop API workers before the backend's final per-session analytics flush.
        self._cancel_api_tasks(reason='Cancelled due to shutdown')
        self.rotkehlchen.shutdown()
        log.debug('Waiting for the main loop to finish')
        self.main_loop_task.join()
        log.debug('Waited for the main loop')
        log.debug('Cleaning up global DB')
        GlobalDBHandler().cleanup()
        self.rotkehlchen.wait_for_indexer_stats_close()
        log.debug('Shutdown completed')
        logging.shutdown()
        self.stop_event.set()

    # - Public functions exposed via the rest api
    def set_settings(self, settings: ModifiableDBSettings) -> Response:
        try:
            success, message, new_settings = self.settings_service.set_settings(settings)
        except RemoteError as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, e.cause))
        if not success:
            return api_response(FailResult(message, HTTPStatus.CONFLICT, FailureCause.CONFLICT))

        return api_response(OkResult(new_settings))

    def get_frontend_settings(self) -> Response:
        return api_response(OkResult(self.settings_service.get_frontend_settings()))

    def patch_frontend_settings(self, patch: dict[str, Any], remove: list[str]) -> Response:
        self.settings_service.patch_frontend_settings(patch=patch, remove=remove)
        return api_response(OkResult(True))

    def get_settings(self) -> Response:
        settings = self.settings_service.get_settings()
        return api_response(OkResult(settings))

    def query_tasks_outcome(self, task_id: int | None) -> Response:
        """A client only sees the tasks it spawned: another client's task is
        reported as not found, so it can never consume that task's result"""
        client_id = _request_client_id()
        if task_id is None:
            # If no task id is given return list of all pending and completed tasks
            completed = []
            pending = []
            with self.task_lock:
                self._drop_unread_task_results()
                for task in self.rotkehlchen.api_tasks:
                    if task.client_id != client_id:
                        continue
                    task_id = task.task_id
                    if task_id in self.task_results:
                        completed.append(task_id)
                    else:
                        pending.append(task_id)

            return api_response(OkResult({'pending': pending, 'completed': completed}))

        task_result: ApiResult | None = None
        annual_close_access: object | None = None
        with self.task_lock:
            for idx, task in enumerate(self.rotkehlchen.api_tasks):
                if task.task_id == task_id and task.client_id == client_id:
                    if task_id not in self.task_results:
                        return api_response(OkResult(
                            {'status': 'pending', 'outcome': None},
                            message=f'The task with id {task_id} is still pending',
                        ))

                    task_result = self.task_results.pop(int(task_id))
                    if 'annual_close_access' in task.kwargs:
                        annual_close_access = task.kwargs['annual_close_access']
                    if task.redact_api_payload or annual_close_access is not None:
                        g.redact_api_payload = True
                    self.rotkehlchen.api_tasks.pop(idx)
                    break

        if task_result is not None:  # serialized outside the lock that every task waits on
            if annual_close_access is not None:
                return self._annual_close_task_response(annual_close_access, task_result)
            return api_response(OkResult(_serialize_task_outcome(task_result)))

        # The task has not been found
        return api_response(FailResult(
            f'No task with id {task_id} found',
            HTTPStatus.NOT_FOUND,
            FailureCause.NOT_FOUND,
            result={'status': 'not-found', 'outcome': None},
        ))

    def delete_async_task(self, task_id: int) -> Response:
        """Tries to find and cancel the async task with the given task id, if the
        calling client spawned it"""
        client_id = _request_client_id()
        with self.task_lock:
            for idx, task in enumerate(self.rotkehlchen.api_tasks):  # noqa: B007 # var used right after loop
                if task.task_id != task_id or task.client_id != client_id:
                    continue
                if task.api_commit_started:
                    return api_response(FailResult(
                        'Task is already committing its result. Continue polling the task.',
                        HTTPStatus.CONFLICT,
                        FailureCause.CONFLICT,
                    ))
                if task.dead is False:
                    log.debug('Cancelling api task with task_id=%s', task_id)
                    task.request_cancellation('Cancelled due to api request')
                    break
            else:  # task not found
                return api_response(FailResult(
                    f'Did not cancel task with id {task_id} because it could not be found',
                    HTTPStatus.NOT_FOUND,
                    FailureCause.NOT_FOUND,
                ))

            # pop while still holding the lock: a concurrent pop would shift the index
            self.rotkehlchen.api_tasks.pop(idx)  # also pop from the api tasks

        return api_response(OkResult(True))

    @async_api_call()
    def get_exchange_rates(self, given_currencies: list[AssetWithOracles]) -> ApiResult:
        result = self.balances_service.get_exchange_rates(given_currencies)
        return OkResult(result)

    @async_api_call()
    def query_all_balances(
            self,
            save_data: bool,
            ignore_errors: bool,
            ignore_cache: bool,
    ) -> ApiResult:
        return self.balances_service.query_all_balances(
            save_data=save_data,
            ignore_errors=ignore_errors,
            ignore_cache=ignore_cache,
        )

    def get_external_services(self) -> Response:
        response_dict = self.external_services_service.get_services()
        return api_response(OkResult(response_dict))

    def add_external_services(self, services: list[ExternalServiceApiCredentials]) -> Response:
        return api_response(self.external_services_service.add_services(services))

    def delete_external_services(self, services: list[ExternalService]) -> Response:
        response_dict = self.external_services_service.delete_services(services)
        return api_response(OkResult(response_dict))

    def get_supported_banks(self) -> Response:
        return api_response(OkResult(self.banks_service.get_supported_banks()))

    def get_banks(self) -> Response:
        return api_response(OkResult(self.banks_service.get_banks()))

    def setup_bank(
            self,
            name: str,
            connector: BankConnectorType,
            credentials: dict[str, str],
    ) -> Response:
        return api_response(self.banks_service.setup_bank(
            name=name,
            connector=connector,
            credentials=credentials,
        ))

    def edit_bank(
            self,
            identifier: str,
            new_name: str | None,
            credentials: dict[str, str],
    ) -> Response:
        return api_response(self.banks_service.edit_bank(
            identifier=ConnectionIdentifier(identifier),
            new_name=new_name,
            credentials=credentials,
        ))

    def remove_bank(self, identifier: str) -> Response:
        return api_response(self.banks_service.remove_bank(ConnectionIdentifier(identifier)))

    def answer_bank_authentication(self, identifier: str, response: str | None) -> Response:
        return api_response(self.banks_service.answer_authentication(
            identifier=ConnectionIdentifier(identifier),
            response=response,
        ))

    def cancel_bank_authentication(self, identifier: str) -> Response:
        return api_response(self.banks_service.cancel_authentication(
            ConnectionIdentifier(identifier),
        ))

    @async_api_call()
    def sync_banks(
            self,
            connector: BankConnectorType | None,
            identifier: str | None,
    ) -> ApiResult:
        return self.banks_service.sync_banks(connector=connector, identifier=identifier)

    @async_api_call()
    def query_bank_balances(
            self,
            connector: BankConnectorType | None,
            identifier: str | None,
            ignore_cache: bool,
            value_threshold: FVal | None = None,
    ) -> ApiResult:
        return self.banks_service.query_bank_balances(
            connector=connector,
            identifier=identifier,
            ignore_cache=ignore_cache,
            value_threshold=value_threshold,
        )

    @staticmethod
    def get_supported_exchanges() -> Response:
        return api_response(OkResult(serialize_exchange_connectors()))

    def get_exchanges(self) -> Response:
        exchanges = self.exchanges_service.get_exchanges()
        return api_response(OkResult(exchanges))

    def setup_exchange(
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
        return api_response(self.exchanges_service.setup_exchange(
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
        ))

    def get_binance_history_start_timestamp(self) -> Response:
        return api_response(OkResult(self.exchanges_service.get_binance_history_start_timestamp()))

    def edit_exchange(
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
        return api_response(self.exchanges_service.edit_exchange(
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
        ))

    def remove_exchange(self, identifier: str) -> Response:
        return api_response(self.exchanges_service.remove_exchange(identifier))

    @async_api_call()
    def query_exchange_history_events(
            self,
            location: LocationIdentifier | None,
            identifier: str | None,
    ) -> ApiResult:
        """Queries new history events of one exchange connection, or of every connection of
        an exchange, and saves them in the database."""
        return self.exchanges_service.query_exchange_history_events(
            location=location,
            identifier=identifier,
        )

    @async_api_call()
    def query_exchange_history_events_in_range(
            self,
            identifier: str,
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> ApiResult:
        return self.exchanges_service.query_exchange_history_events_in_range(
            identifier=identifier,
            start_ts=start_ts,
            end_ts=end_ts,
        )

    @async_api_call()
    def query_exchange_balances(
            self,
            location: LocationIdentifier | None,
            ignore_cache: bool,
            value_threshold: FVal | None = None,
    ) -> ApiResult:
        return self.exchanges_service.query_exchange_balances(
            location=location,
            ignore_cache=ignore_cache,
            value_threshold=value_threshold,
        )

    def get_supported_chains(self) -> Response:
        result = []
        for blockchain in SupportedBlockchain:
            data = {
                'id': blockchain.serialize(),
                'name': str(blockchain),
                'type': blockchain.get_chain_type().serialize(),
                'native_token': blockchain.get_native_token_id(),
                'image': blockchain.get_image_name(),
            }
            if blockchain.is_evm() is True:
                data['evm_chain_name'] = blockchain.to_chain_id().to_name()
            result.append(data)

        return api_response(OkResult(result))

    @async_api_call()
    def query_blockchain_balances(
            self,
            blockchain: SupportedBlockchain | None,
            only_cache: bool = False,
            value_threshold: FVal | None = None,
            addresses: ListOfBlockchainAddresses | None = None,
    ) -> ApiResult:
        msg = ''
        try:
            balances = self.rotkehlchen.chains_aggregator.get_balances_update(
                chain=blockchain,
                from_cache=True,
                addresses=addresses,
                only_cache=only_cache,
            )
            if only_cache is False and self._should_refresh_blockchain_balances(
                blockchain=blockchain,
                balances=balances,
                last_refresh_ts=self.rotkehlchen.chains_aggregator.get_blockchain_balances_last_query_ts(blockchain),
                addresses=addresses,
            ):
                balances = self.rotkehlchen.chains_aggregator.query_balances(
                    blockchain=blockchain,
                    ignore_cache=True,
                    addresses=addresses,
                )
                msg = balances.failed_chains_message()
            result = self._serialize_blockchain_balances(
                balances=balances,
                blockchain=blockchain,
                value_threshold=value_threshold,
            )
        except EthSyncError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.NETWORK)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        return OkResult(result, message=msg)

    @async_api_call()
    def refresh_blockchain_balances(
            self,
            blockchain: SupportedBlockchain | None,
            addresses: ListOfBlockchainAddresses | None = None,
            value_threshold: FVal | None = None,
    ) -> ApiResult:
        try:
            balances = self.rotkehlchen.chains_aggregator.query_balances(
                blockchain=blockchain,
                ignore_cache=True,
                addresses=addresses,
            )
            msg = balances.failed_chains_message()
            result = self._serialize_blockchain_balances(
                balances=balances,
                blockchain=blockchain,
                value_threshold=value_threshold,
            )
        except EthSyncError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.NETWORK)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        return OkResult(result, message=msg)

    def _should_refresh_blockchain_balances(
            self,
            blockchain: SupportedBlockchain | None,
            balances: BlockchainBalancesUpdate,
            last_refresh_ts: Mapping[str, Timestamp],
            addresses: ListOfBlockchainAddresses | None,
    ) -> bool:
        if all(len(chain_balances) == 0 for _, chain_balances in balances.per_account):
            return True

        chains = SupportedBlockchain if blockchain is None else (blockchain,)
        for supported_chain in chains:
            if addresses is not None and blockchain is not None:
                has_accounts = len(addresses) != 0
            elif supported_chain == SupportedBlockchain.ETHEREUM_BEACONCHAIN:
                has_accounts = len(self.rotkehlchen.chains_aggregator.queried_addresses_for_module('eth2')) != 0  # noqa: E501
                if has_accounts and (disabled := CachedSettings().get_settings().disabled_chain_queries.get(supported_chain)) is not None:  # noqa: E501
                    with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                        has_accounts = not self.rotkehlchen.data.db.is_chain_fully_disabled(
                            cursor=cursor,
                            chain=supported_chain,
                            disabled_addresses=disabled,
                        )
            else:
                has_accounts = len(self.rotkehlchen.chains_aggregator.get_active_addresses(supported_chain)) != 0  # noqa: E501

            if has_accounts is True and supported_chain.serialize() not in last_refresh_ts:
                return True

        return False

    def _serialize_blockchain_balances(
            self,
            balances: BlockchainBalancesUpdate,
            blockchain: SupportedBlockchain | None,
            value_threshold: FVal | None,
    ) -> dict[str, Any]:
        if value_threshold is not None:
            for _, chain_balances in balances.per_account:
                filtered_balances: dict[BlockchainAddress, BalanceSheet | Balance] = {}
                for account, account_data in chain_balances.items():
                    if isinstance(account_data, BalanceSheet):
                        filtered_assets: defaultdict[Asset, defaultdict[str, Balance]] = defaultdict(lambda: defaultdict(Balance))  # noqa: E501
                        filtered_liabilities: defaultdict[Asset, defaultdict[str, Balance]] = defaultdict(lambda: defaultdict(Balance))  # noqa: E501

                        for asset, asset_balances in account_data.assets.items():
                            for key, balance in asset_balances.items():
                                if balance.value > value_threshold:
                                    filtered_assets[asset][key] = balance

                        for asset, asset_balances in account_data.liabilities.items():
                            for key, balance in asset_balances.items():
                                if balance.value > value_threshold:
                                    filtered_liabilities[asset][key] = balance

                        if len(filtered_assets) != 0 or len(filtered_liabilities) != 0:
                            filtered_balances[account] = BalanceSheet(
                                assets=filtered_assets,
                                liabilities=filtered_liabilities,
                            )
                    elif account_data.value > value_threshold:
                        filtered_balances[account] = account_data

                chain_balances.clear()
                chain_balances.update(filtered_balances)

        result = PreSerializedDict(balances.serialize())
        if (last_refresh_ts := self.rotkehlchen.chains_aggregator.get_blockchain_balances_last_query_ts(blockchain)) != {}:  # noqa: E501
            result['last_refresh_ts'] = last_refresh_ts

        return result

    @async_api_call()
    def get_xpub_balances(
            self,
            xpub_data: XpubData,
            ignore_cache: bool = False,
    ) -> ApiResult:
        return self.accounts_service.get_xpub_balances(
            xpub_data=xpub_data,
            ignore_cache=ignore_cache,
        )

    def add_history_events(self, events: list[HistoryBaseEntry]) -> Response:
        """Add list of history events to DB. Returns identifier of first event.
        The first event is the main event, subsequent events are related (e.g. fees).
        """
        response_data = self.history_events_service.add_history_events(events)
        return api_response(response_data)

    def edit_history_events(
            self,
            events: list[HistoryBaseEntry],
            identifiers: list[int] | None,
    ) -> Response:
        response_data = self.history_events_service.edit_history_events(
            events=events,
            identifiers=identifiers,
        )
        return api_response(response_data)

    def delete_history_events(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            force_delete: bool,
            requested_identifiers: list[int] | None = None,
    ) -> Response:
        response_data = self.history_events_service.delete_history_events(
            filter_query=filter_query,
            force_delete=force_delete,
            requested_identifiers=requested_identifiers,
        )
        return api_response(response_data)

    def get_csv_imported_events_summary(
            self,
            location: LocationIdentifier | None,
    ) -> Response:
        return api_response(OkResult(DBHistoryEvents(
            self.rotkehlchen.data.db,
        ).get_csv_imported_events_summary(location=location)))

    def purge_csv_imported_events(self, location: LocationIdentifier | None) -> Response:
        DBHistoryEvents(self.rotkehlchen.data.db).purge_csv_imported_events(location=location)
        return api_response(OkResult(True))

    def get_tags(self) -> Response:
        response_data = self.user_data_service.get_tags()
        return api_response(response_data)

    def add_tag(
            self,
            name: str,
            description: str | None,
            background_color: HexColorCode,
            foreground_color: HexColorCode,
    ) -> Response:
        response_data = self.user_data_service.add_tag(
            name=name,
            description=description,
            background_color=background_color,
            foreground_color=foreground_color,
        )
        return api_response(response_data)

    def edit_tag(
            self,
            name: str,
            new_name: str | None,
            description: str | None,
            background_color: HexColorCode | None,
            foreground_color: HexColorCode | None,
    ) -> Response:
        response_data = self.user_data_service.edit_tag(
            name=name,
            new_name=new_name,
            description=description,
            background_color=background_color,
            foreground_color=foreground_color,
        )
        return api_response(response_data)

    def delete_tag(self, name: str) -> Response:
        response_data = self.user_data_service.delete_tag(name)
        return api_response(response_data)

    def get_users(self) -> Response:
        result = self.rotkehlchen.data.get_users()
        return api_response(OkResult(result))

    def authenticate_user(self, name: str, password: str) -> Response:
        """Authenticate-first (Docker cookie): prove the password and ship the
        signed `rotki_session` cookie *before* the heavy async unlock, so the
        cookie is already present on the unlock POST, the `/tasks` poll, and the
        WebSocket handshake that follow.

        The password is *always* proven — there is no password-less path (that
        endpoint is allowlisted and network-reachable in Docker). Proof is either:

        - a valid current cookie (signature + `exp` + `sid == active` + `u == name`)
          riding the request — the session is already proven, so re-issue with the
          *same* sid (a same-browser reload/new-tab; don't kick the user's own tabs);
        - otherwise the password itself: against the in-memory `db.password` when the
          user is already unlocked (no second sqlcipher connection), or via the cheap
          `check_password` when not. This path *rotates* the sid (a takeover from a
          new browser/location) so the previous window's cookie 401s → login (#3156),
          and cancels that previous session's in-flight tasks.

        When no session key is injected the feature is off: return success without
        opening the DB or setting a cookie, so the Electron app and dev/standalone
        behave exactly as before — the call is a no-op.
        """
        if self.session_key is None:
            return api_response(OkResult({}))
        assert self.session_store is not None  # built together with session_key

        claims = read_session_token(
            self.session_key,
            request.cookies.get(SESSION_COOKIE_NAME, ''),
        )
        cookie_active = (
            claims is not None and
            claims.username == name and
            self.session_store.is_active(name, claims.sid)
        )

        if self.rotkehlchen.user_is_logged_in:
            if name != self.rotkehlchen.data.username:
                return api_response(FailResult(
                    f'User {self.rotkehlchen.data.username} is already logged in. Log out first.',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                ))
            # already unlocked: verify against the in-memory password (as
            # user_change_password does), never a second sqlcipher connection.
            if not cookie_active and not hmac.compare_digest(
                password,
                self.rotkehlchen.data.db.password,
            ):
                return api_response(FailResult(
                    'Wrong username/password combination',
                    HTTPStatus.UNAUTHORIZED,
                    FailureCause.AUTH,
                ))
        elif not self.rotkehlchen.data.check_password(name, password):
            return api_response(FailResult(
                'Wrong username/password combination',
                HTTPStatus.UNAUTHORIZED,
                FailureCause.AUTH,
            ))

        if cookie_active:  # same-browser reload/tab: keep the session, re-issue
            assert claims is not None  # cookie_active ⇒ claims present
            token = self.session_store.reissue(name, claims.sid)
            assert token is not None  # is_active ⇒ the session exists to re-issue
        else:  # takeover: rotate the sid so the previous window's cookie 401s
            taking_over_unlocked_user = self.rotkehlchen.user_is_logged_in
            if taking_over_unlocked_user:
                # cancel the previous session's tasks (as logout does), keep unlocked
                self._cancel_api_tasks(reason='Cancelled due to session takeover')
                with self.task_lock:
                    self.task_results = {}
                # the previous session's exports go with its tasks and results, and
                # an abandoned export task that finishes later can't register its file
                discard_pending_downloads()
            token = self.session_store.login(name)
            if taking_over_unlocked_user:
                with self.task_lock:
                    # The old sid is now inactive, so only the taking-over session can
                    # pass the gate and spawn new api tasks.
                    self.api_tasks_stop_reason = None

        response = api_response(OkResult({}))
        set_session_cookie(
            response=response,
            token=token,
            secure=session_cookie_is_secure(request.headers),
        )
        return response

    def issue_mcp_token(self) -> Response:
        """Return a bearer token for the cookie-authenticated active session."""
        if (
            self.session_store is None or
            getattr(g, 'rotki_session_exp', None) is None or
            (username := getattr(g, 'rotki_session_user', None)) is None or
            (sid := getattr(g, 'rotki_session_sid', None)) is None or
            (token := self.session_store.issue_mcp_token(username=username, sid=sid)) is None
        ):
            return api_response(AUTH_REQUIRED)

        assert self.session_key is not None  # built together with session_store
        claims = read_mcp_token(self.session_key, token)
        assert claims is not None  # the SessionStore minted it with the same key
        response = api_response(OkResult({
            'access_token': token,
            'expires_at': claims.exp,
            'token_type': 'Bearer',
        }), log_result=False)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Pragma'] = 'no-cache'
        return response

    @staticmethod
    def validate_session() -> Response:
        """Answer whether the caller holds a valid, currently active session cookie.

        This is the authorization subrequest behind starling's `/_control`: the proxy
        forwards the caller's cookie here and only dispatches the control RPC on a 200.
        Core is asked rather than starling deciding for itself because only core knows
        `active_session_id` — a signature check could prove "signed and unexpired" but
        not that a newer login has since kicked this session (#3156).

        The cookie gate in `APIServer.before_request_callback` has already run (this
        rule is deliberately absent from `_cookie_less_rules`), so reaching the handler
        means *some* credential passed. `rotki_session_exp` narrows that to the cookie
        path specifically: it is set only when a cookie authenticated the request, never
        on the internal MCP-bearer path. An MCP client must not be able to restart the
        backend just because it may read data.
        """
        if getattr(g, 'rotki_session_exp', None) is None:
            return api_response(AUTH_REQUIRED)

        response = api_response(OkResult(True))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @async_api_call(session_token=True)
    @login_lock()
    def create_new_user(
            self,
            name: str,
            password: str,
            premium_api_key: str,
            premium_api_secret: str,
            sync_database: bool,
            initial_settings: ModifiableDBSettings | None,
    ) -> ApiResult:
        if self.rotkehlchen.user_is_logged_in:
            message = (
                f'Can not create a new user because user '
                f'{self.rotkehlchen.data.username} is already logged in. '
                f'Log out of that user first'
            )
            return FailResult(message, HTTPStatus.CONFLICT, FailureCause.CONFLICT)

        if (
                (premium_api_key != '' and premium_api_secret == '') or
                (premium_api_secret != '' and premium_api_key == '')
        ):
            return FailResult(
                'Must provide both or neither of api key/secret',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            )

        premium_credentials = None
        if premium_api_key != '' and premium_api_secret != '':
            try:
                premium_credentials = PremiumCredentials(
                    given_api_key=premium_api_key,
                    given_api_secret=premium_api_secret,
                )
            except IncorrectApiKeyFormat:
                return FailResult(
                    'Provided API/Key secret format is invalid',
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.INVALID_INPUT,
                )

        try:
            self.rotkehlchen.unlock_user(
                user=name,
                password=password,
                create_new=True,
                # For new accounts the value of sync approval does not matter.
                # Will always get the latest data from the server since locally we got nothing
                sync_approval='yes',
                premium_credentials=premium_credentials,
                initial_settings=initial_settings,
                sync_database=sync_database,
                resume_from_backup=False,
            )
        # not catching RotkehlchenPermissionError here as for new account with premium
        # syncing there is no way that permission needs to be asked by the user
        except (
            AuthenticationError,
            PremiumAuthenticationError,
            SystemPermissionError,
            DBSchemaError,
        ) as e:
            self.rotkehlchen.reset_after_failed_account_creation_or_login()
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.LOCAL_DB if isinstance(e, (SystemPermissionError, DBSchemaError))
                    else _premium_failure_cause(e)
                ),
            )

        # Success!
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            result = {
                'exchanges': self.rotkehlchen.exchange_manager.get_connected_exchanges_info(),
                'settings': serialize_settings(self.rotkehlchen.get_settings(cursor)) |
                self.rotkehlchen.data.db.get_cache_for_api(cursor),
            }
        return OkResult(result)

    @async_api_call()
    @login_lock()
    def user_login(
            self,
            name: str,
            password: str,
            sync_approval: Literal['yes', 'no', 'unknown'],
            resume_from_backup: bool,
    ) -> ApiResult:
        if self.rotkehlchen.user_is_logged_in:
            return FailResult(
                f'Can not login to user {name} because user '
                    f'{self.rotkehlchen.data.username} is already logged in. '
                    f'Log out of that user first',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )

        try:
            self.rotkehlchen.unlock_user(
                user=name,
                password=password,
                create_new=False,
                sync_approval=sync_approval,
                premium_credentials=None,
                resume_from_backup=resume_from_backup,
            )
        # We are not catching PremiumAuthenticationError here since it should not bubble
        # up until here. Even with non valid keys in the DB login should work fine
        except AuthenticationError as e:
            self.rotkehlchen.reset_after_failed_account_creation_or_login()
            return FailResult(str(e), HTTPStatus.UNAUTHORIZED, FailureCause.AUTH)
        except RotkehlchenPermissionError as e:
            self.rotkehlchen.reset_after_failed_account_creation_or_login()
            return FailResult(
                e.error_message,
                HTTPStatus.MULTIPLE_CHOICES,
                FailureCause.CONFLICT,
                result=e.message_payload,
            )
        except (DBUpgradeError, SystemPermissionError, DBSchemaError) as e:
            self.rotkehlchen.reset_after_failed_account_creation_or_login()
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.LOCAL_DB)
        except sqlcipher.OperationalError as e:  # pylint: disable=no-member
            self.rotkehlchen.reset_after_failed_account_creation_or_login()
            return FailResult(
                f'Unexpected database error: {e!s}',
                HTTP_STATUS_INTERNAL_DB_ERROR,  # type: ignore  # Is a custom status code, not a member of HTTPStatus
                FailureCause.LOCAL_DB,
            )

        # Success!
        exchanges = self.rotkehlchen.exchange_manager.get_connected_exchanges_info()
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            settings = serialize_settings(self.rotkehlchen.get_settings(cursor))
            settings |= self.rotkehlchen.data.db.get_cache_for_api(cursor)

        return OkResult({
            'exchanges': exchanges,
            'settings': settings,
        })

    def user_logout(self, name: str) -> Response:
        if name != self.rotkehlchen.data.username:
            return api_response(FailResult(
                f'Provided user {name} is not the logged in user',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            ))

        # Serialize with in-flight login/create tasks, which hold login_lock for their
        # whole task body. Without it a logout arriving mid-login reported success
        # while the login kept going and finished against the logged-out state.
        with self.login_lock:
            with self._session_usage_cond:
                # From here on new session-using sync requests are turned away at
                # session_usage() instead of racing the teardown below
                self._session_teardown = True
            try:
                # Cancel all queries apart from the main loop instead of waiting for
                # them: that could take a lot of time for no reason since all results
                # would be discarded anyway as we are logging out.
                self._cancel_api_tasks(reason='Cancelled due to logout')
                with self.task_lock:
                    self.task_results = {}
                # and wait for in-flight sync requests to finish before the DB goes away
                self._drain_session_requests()
                self.rotkehlchen.logout()
                with self.task_lock:  # teardown done: let new api tasks (e.g. the next login) run
                    self.api_tasks_stop_reason = None
            finally:
                with self._session_usage_cond:
                    self._session_teardown = False

        response = api_response(OkResult(True))
        # In cookie mode, end the session: revoke this user's active session so its
        # cookie now fails the gate/WS (revocation) and clear the cookie so the browser
        # stops sending it. Inert when the feature is off (no spurious Set-Cookie on the
        # Electron/dev logout response).
        if self.session_store is not None:
            self.session_store.revoke(name)
            clear_session_cookie(
                response=response,
                secure=session_cookie_is_secure(request.headers),
            )
        return response

    def user_set_premium_credentials(
            self,
            name: str,
            api_key: str,
            api_secret: str,
    ) -> Response:
        if name != self.rotkehlchen.data.username:
            return api_response(FailResult(
                f'Provided user {name} is not the logged in user',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            ))

        try:
            credentials = PremiumCredentials(
                given_api_key=api_key,
                given_api_secret=api_secret,
            )
        except IncorrectApiKeyFormat:
            return api_response(FailResult(
                'Given API Key/Secret pair format is invalid',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        try:
            self.rotkehlchen.set_premium_credentials(credentials)
        except PremiumAuthenticationError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.FORBIDDEN,
                _premium_failure_cause(e),
            ))

        return api_response(OkResult(True))

    def user_change_password(
            self,
            name: str,
            current_password: str,
            new_password: str,
    ) -> Response:
        if name != self.rotkehlchen.data.username:
            return api_response(FailResult(
                f'Provided user "{name}" is not the logged in user',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        if current_password != self.rotkehlchen.data.db.password:
            return api_response(FailResult(
                'Provided current password is not correct',
                HTTPStatus.UNAUTHORIZED,
                FailureCause.AUTH,
            ))

        success: bool
        try:
            success = self.rotkehlchen.data.db.change_password(new_password=new_password)
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        if success is False:
            return api_response(FailResult(
                'The database rejected the password change for unknown reasons',
                HTTPStatus.CONFLICT,
                FailureCause.LOCAL_DB,
            ))
        # else
        # the backup on the server can only be opened with the old password, so replace it
        # at the next scheduled upload instead of waiting for the hour since the last attempt
        self.rotkehlchen.premium_sync_manager.last_upload_attempt_ts = Timestamp(0)
        return api_response(OkResult(True))

    def user_premium_key_remove(self) -> Response:
        """Returns successful result if API keys are successfully removed"""
        success, msg = self.rotkehlchen.delete_premium_credentials()
        if success is False:
            return api_response(FailResult(msg, HTTPStatus.CONFLICT, FailureCause.CONFLICT))
        # else
        return api_response(OkResult(True))

    def get_assets_details(self, identifiers: list[str]) -> Response:
        """Minimal endpoint made only for the MCP server to retrieve asset details by id."""
        response_data = self.assets_service.get_assets_details(identifiers)
        return api_response(response_data)

    def get_assets_mappings(self, identifiers: list[str]) -> Response:
        response_data = self.assets_service.get_assets_mappings(identifiers)
        return api_response(response_data)

    @staticmethod
    def supported_modules() -> Response:
        """Returns all supported modules"""
        data = [{'id': x, 'name': y} for x, y in AVAILABLE_MODULES_MAP.items()]
        return api_response(OkResult(data), log_result=False)

    def query_owned_assets(self) -> Response:
        response_data = self.assets_service.query_owned_assets()
        return api_response(response_data)

    def get_asset_types(self) -> Response:
        response_data = self.assets_service.get_asset_types()
        return api_response(response_data)

    def add_user_asset(self, asset: AssetWithOracles, is_rebasing: bool | None) -> Response:
        response_data = self.assets_service.add_user_asset(asset, is_rebasing)
        return api_response(response_data)

    def edit_user_asset(self, asset: AssetWithOracles, is_rebasing: bool | None) -> Response:
        response_data = self.assets_service.edit_user_asset(asset, is_rebasing)
        return api_response(response_data)

    def delete_asset(self, identifier: str) -> Response:
        response_data = self.assets_service.delete_asset(identifier)
        return api_response(response_data)

    def replace_asset(self, source_identifier: str, target_asset: Asset) -> Response:
        response_data = self.assets_service.replace_asset(source_identifier, target_asset)
        return api_response(response_data)

    @async_api_call()
    def rebuild_assets_information(
            self,
            reset: Literal['soft', 'hard'],
            ignore_warnings: bool,
    ) -> ApiResult:
        msg = 'Invalid value for reset'
        if reset == 'soft':
            success, msg = GlobalDBHandler().soft_reset_assets_list()
        elif reset == 'hard':
            success, msg = GlobalDBHandler().hard_reset_assets_list(
                user_db=self.rotkehlchen.data.db,
                force=ignore_warnings,
            )

        if success:
            AssetResolver.clean_memory_cache()  # clean the cache after deleting any possible asset
            return OkResult(True)
        return FailResult(msg, HTTPStatus.CONFLICT, FailureCause.CONFLICT)

    def query_address_interactions(self) -> Response:
        return api_response(OkResult(
            DBHistoryEvents(self.rotkehlchen.data.db).get_address_interactions(),
        ))

    def query_netvalue_data(self, include_nfts: bool) -> Response:
        from_ts = Timestamp(0)
        premium = self.rotkehlchen.premium

        if premium is None or not premium.is_active():
            today = datetime.datetime.now(tz=datetime.UTC)
            start_of_day_today = datetime.datetime(today.year, today.month, today.day, tzinfo=datetime.UTC)  # noqa: E501
            from_ts = Timestamp(int((start_of_day_today - datetime.timedelta(days=14)).timestamp()))  # noqa: E501

        data = self.rotkehlchen.data.db.get_netvalue_data(from_ts, include_nfts)
        return api_response(OkResult({'times': data[0], 'data': data[1]}), log_result=False)

    def query_timed_balances_data(
            self,
            asset: Asset | None,
            collection_id: int | None,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            if asset is not None:
                data = []
                for balance_type in (BalanceType.ASSET, BalanceType.LIABILITY):
                    for entry in self.rotkehlchen.data.db.query_timed_balances(
                        cursor=cursor,
                        from_ts=from_timestamp,
                        to_ts=to_timestamp,
                        asset=asset,
                        balance_type=balance_type,
                    ):
                        # inferred zero entries take their category from the whole timeline, so
                        # the queried type is the reliable one. Liabilities plot below the axis.
                        entry.category = balance_type
                        if balance_type == BalanceType.LIABILITY:
                            entry.amount, entry.usd_value = -entry.amount, -entry.usd_value
                        data.append(entry)
                data.sort(key=lambda x: x.time)
            else:  # marshmallow check guarantees collection_id exists
                data = self.rotkehlchen.data.db.query_collection_timed_balances(
                    cursor=cursor,
                    collection_id=collection_id,  # type: ignore  # collection_id exists here
                    from_ts=from_timestamp,
                    to_ts=to_timestamp,
                )

        return api_response(OkResult(data), log_result=False)

    def query_value_distribution_data(self, distribution_by: str) -> Response:
        data: list[DBAssetBalance] | list[LocationData]
        if distribution_by == 'location':
            data = self.rotkehlchen.data.db.get_latest_location_value_distribution()
        else:
            # Can only be 'asset'. Checked by the marshmallow encoding
            data = self.rotkehlchen.data.db.get_latest_asset_value_distribution()

        return api_response(OkResult(data), log_result=False)

    def query_premium_components(self) -> Response:
        assert self.rotkehlchen.premium is not None, 'Should not be None since we use @require_premium_user() decorator'  # noqa: E501
        try:
            result: ApiResult = OkResult(self.rotkehlchen.premium.query_premium_components())
        except RemoteError as e:
            result = FailResult(str(e), HTTPStatus.CONFLICT, e.cause)
        except PremiumAuthenticationError as e:
            result = FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.AUTH)

        return api_response(result, log_result=False)

    def get_messages(self) -> Response:
        messages, dropped = self.rotkehlchen.msg_aggregator.consume_held()
        result = {'messages': messages, 'dropped': dropped}
        return api_response(OkResult(result))

    @async_api_call()
    def process_history(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> ApiResult:
        return self.history_service.process_history(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        )

    @async_api_call()
    def get_history_debug(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            directory_path: Path | None,
    ) -> ApiResult:
        """This method exports all history events for a timestamp range.
        It also exports the user settings & ignored action identifiers for PnL debugging.
        """
        return self.history_service.get_history_debug(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            directory_path=directory_path,
        )

    if getattr(sys, 'frozen', False) is False:
        @async_api_call()
        def import_history_debug(self, filepath: Path) -> ApiResult:
            """Imports the PnL debug data for processing and report generation"""
            return self.history_service.import_history_debug(filepath=filepath)

    @async_api_call()
    def export_accounting_rules(self, directory_path: Path | None) -> ApiResult:
        """Exports all the accounting rules and linked properties into a json file
        in the given directory."""
        return self.accounting_service.export_accounting_rules(directory_path)

    @async_api_call()
    def import_accounting_rules(self, filepath: Path) -> ApiResult:
        """Imports the accounting rules from the given json file and stores them in the DB."""
        return self.accounting_service.import_accounting_rules(filepath)

    @async_api_call()
    def reset_accounting_rules(self) -> ApiResult:
        """Resets all accounting rules to rotki's current defaults from the data repo."""
        return self.accounting_service.reset_accounting_rules()

    def get_history_actionable_items(self) -> Response:
        response_data = self.history_service.get_history_actionable_items()
        return api_response(response_data)

    def get_history_status(self) -> Response:
        response_data = self.history_service.get_history_status()
        return api_response(response_data)

    def query_periodic_data(self) -> Response:
        data = self.rotkehlchen.query_periodic_data()
        return api_response(OkResult(data))

    @async_api_call()
    def add_xpub(
            self,
            xpub_data: XpubData,
    ) -> ApiResult:
        return self.accounts_service.add_xpub(xpub_data)

    @async_api_call()
    def delete_xpub(
            self,
            xpub_data: XpubData,
    ) -> ApiResult:
        return self.accounts_service.delete_xpub(xpub_data)

    def edit_xpub(
            self,
            xpub_data: XpubData,
    ) -> Response:
        response_data = self.accounts_service.edit_xpub(xpub_data)
        return api_response(response_data)

    def add_evm_accounts(
            self,
            account_data: list[SingleBlockchainAccountData[ChecksumEvmAddress]],
    ) -> ApiResult:
        return self.accounts_service.add_evm_accounts(account_data)

    @async_api_call()
    def refresh_evm_accounts(self) -> ApiResult:
        return self.accounts_service.refresh_evm_accounts()

    def get_blockchain_accounts(self, blockchain: SupportedBlockchain) -> Response:
        response_data = self.accounts_service.get_blockchain_accounts(blockchain)
        return api_response(response_data)

    @overload
    def add_single_blockchain_accounts(
            self,
            chain: SUPPORTED_EVM_CHAINS_TYPE,
            account_data: list[SingleBlockchainAccountData[ChecksumEvmAddress]],
    ) -> ApiResult:
        ...

    @overload
    def add_single_blockchain_accounts(
            self,
            chain: SUPPORTED_SUBSTRATE_CHAINS_TYPE,
            account_data: list[SingleBlockchainAccountData[SubstrateAddress]],
    ) -> ApiResult:
        ...

    @overload
    def add_single_blockchain_accounts(
            self,
            chain: SUPPORTED_BITCOIN_CHAINS_TYPE,
            account_data: list[SingleBlockchainAccountData[BTCAddress]],
    ) -> ApiResult:
        ...

    @overload
    def add_single_blockchain_accounts(
            self,
            chain: SupportedBlockchain,
            account_data: list[SingleBlockchainAccountData],
    ) -> ApiResult:
        ...

    def add_single_blockchain_accounts(
            self,
            chain: SupportedBlockchain,
            account_data: list[SingleBlockchainAccountData],
    ) -> ApiResult:
        return self.accounts_service.add_single_blockchain_accounts(
            chain=chain,
            account_data=account_data,
        )

    def edit_single_blockchain_accounts(
            self,
            blockchain: SupportedBlockchain,
            account_data: list[SingleBlockchainAccountData],
    ) -> ApiResult:
        return self.accounts_service.edit_single_blockchain_accounts(
            blockchain=blockchain,
            account_data=account_data,
        )

    @async_api_call()
    def edit_chain_type_accounts_labels(
            self,
            accounts: list[SingleBlockchainAccountData],
    ) -> ApiResult:
        return self.accounts_service.edit_chain_type_accounts_labels(accounts)

    def remove_single_blockchain_accounts(
            self,
            blockchain: SupportedBlockchain,
            accounts: ListOfBlockchainAddresses,
    ) -> ApiResult:
        return self.accounts_service.remove_single_blockchain_accounts(
            blockchain=blockchain,
            accounts=accounts,
        )

    @async_api_call()
    def remove_chain_type_accounts(
            self,
            chain_type: ChainType,
            accounts: ListOfBlockchainAddresses,
    ) -> ApiResult:
        return self.accounts_service.remove_chain_type_accounts(
            chain_type=chain_type,
            accounts=accounts,
        )

    @async_api_call()
    def get_manually_tracked_balances(self, value_threshold: FVal | None) -> ApiResult:
        return self.accounts_service.get_manually_tracked_balances(value_threshold=value_threshold)

    @async_api_call()
    def add_manually_tracked_balances(
            self,
            data: list[ManuallyTrackedBalance],
    ) -> ApiResult:
        return self.accounts_service.add_manually_tracked_balances(data=data)

    @async_api_call()
    def edit_manually_tracked_balances(
            self,
            data: list[ManuallyTrackedBalance],
    ) -> ApiResult:
        return self.accounts_service.edit_manually_tracked_balances(data=data)

    @async_api_call()
    def remove_manually_tracked_balances(
            self,
            ids: list[int],
    ) -> ApiResult:
        return self.accounts_service.remove_manually_tracked_balances(ids=ids)

    def get_ignored_assets(self) -> Response:
        response_data = self.accounts_service.get_ignored_assets()
        return api_response(response_data)

    def add_ignored_assets(self, assets_to_ignore: list[Asset]) -> Response:
        response_data = self.accounts_service.add_ignored_assets(assets_to_ignore)
        return api_response(response_data)

    def remove_ignored_assets(self, assets: list[Asset]) -> Response:
        response_data = self.accounts_service.remove_ignored_assets(assets)
        return api_response(response_data)

    def get_valuation_excluded_assets(self) -> Response:
        return api_response(self.accounts_service.get_valuation_excluded_assets())

    def modify_valuation_excluded_assets(self, asset_ids: list[str], exclude: bool) -> Response:
        return api_response(self.accounts_service.modify_valuation_excluded_assets(
            asset_ids=asset_ids,
            exclude=exclude,
        ))

    def add_ignored_action_ids(self, action_ids: list[str]) -> Response:
        response_data = self.user_data_service.add_ignored_action_ids(action_ids)
        return api_response(response_data)

    def remove_ignored_action_ids(
            self,
            action_ids: list[str],
    ) -> Response:
        response_data = self.user_data_service.remove_ignored_action_ids(action_ids)
        return api_response(response_data)

    def get_queried_addresses_per_module(self) -> Response:
        response_data = self.user_data_service.get_queried_addresses_per_module()
        return api_response(response_data)

    def add_queried_address_per_module(
            self,
            module: ModuleName,
            address: ChecksumEvmAddress,
    ) -> Response:
        response_data = self.user_data_service.add_queried_address_per_module(
            module=module,
            address=address,
        )
        return api_response(response_data)

    def remove_queried_address_per_module(
            self,
            module: ModuleName,
            address: ChecksumEvmAddress,
    ) -> Response:
        response_data = self.user_data_service.remove_queried_address_per_module(
            module=module,
            address=address,
        )
        return api_response(response_data)

    def get_lido_csm_node_operators(self) -> Response:
        return api_response(OkResult(self._serialize_lido_csm_node_operators()))

    def _serialize_lido_csm_node_operators(self) -> list[dict[str, Any]]:
        """Serialize the tracked Lido node operators as returned by the API."""
        entries = DBLidoCsm(self.rotkehlchen.data.db).get_node_operators()
        return [
            {
                'address': entry.address,
                'node_operator_id': entry.node_operator_id,
                'staking_module_id': entry.staking_module.value,
                'metrics': entry.metrics.serialize() if entry.metrics else None,
            }
            for entry in entries
        ]

    def add_lido_csm_node_operator(
            self,
            address: ChecksumEvmAddress,
            node_operator_id: int,
            staking_module: LidoCsmStakingModule,
    ) -> Response:
        try:
            DBLidoCsm(self.rotkehlchen.data.db).add_node_operator(
                address=address,
                node_operator_id=node_operator_id,
                staking_module=staking_module,
            )
        except (InputError, NotFoundError) as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.NOT_FOUND if isinstance(e, NotFoundError)
                    else FailureCause.INVALID_INPUT
                ),
            ))

        metrics_fetcher = LidoCsmMetricsFetcher(
            evm_inquirer=self.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
            staking_module=staking_module,
        )
        follow_stored_node_operators(
            evm_inquirer=self.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
            database=self.rotkehlchen.data.db,
            metrics_fetchers={staking_module: metrics_fetcher},
            node_operators=[LidoCsmNodeOperator(
                address=address,
                node_operator_id=node_operator_id,
                staking_module=staking_module,
            )],
        )
        # Compute and persist metrics for the newly added operator. If it fails
        # we still return the list but metrics will be empty until refreshed.
        try:
            metrics = metrics_fetcher.get_operator_stats(
                node_operator_id=node_operator_id,
                rewards_tree=metrics_fetcher.get_rewards_tree_or_none(),
            )
            DBLidoCsm(self.rotkehlchen.data.db).set_metrics(
                node_operator_id=node_operator_id,
                metrics=metrics,
                staking_module=staking_module,
            )
        except RemoteError as e:
            log.error(
                'Failed to fetch Lido CSM metrics for new operator %s: %s',
                node_operator_id,
                e,
            )
            return api_response(FailResult(
                f'Failed to fetch metrics for node operator '
                f'{staking_module.name} #{node_operator_id}',
                HTTPStatus.BAD_GATEWAY,
                e.cause,
                result=self._serialize_lido_csm_node_operators(),
            ))

        if metrics.rewards_steth is None:
            return api_response(FailResult(
                f'Could not fetch the pending rewards of node operator '
                f'{staking_module.name} #{node_operator_id} from any IPFS gateway. '
                f'You can set your own IPFS gateway in the settings.',
                HTTPStatus.BAD_GATEWAY,
                FailureCause.NETWORK,
                result=self._serialize_lido_csm_node_operators(),
            ))

        return api_response(OkResult(self._serialize_lido_csm_node_operators()))

    def remove_lido_csm_node_operator(
            self,
            address: ChecksumEvmAddress,
            node_operator_id: int,
            staking_module: LidoCsmStakingModule,
    ) -> Response:
        try:
            DBLidoCsm(self.rotkehlchen.data.db).remove_node_operator(
                address=address,
                node_operator_id=node_operator_id,
                staking_module=staking_module,
            )
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))

        return api_response(OkResult(self._serialize_lido_csm_node_operators()))

    def refresh_lido_csm_metrics(self) -> Response:
        """Recompute and store the metrics of all tracked node operators.

        The IPFS rewards tree of a staking module holds the rewards of all its operators,
        so it is fetched once per module and shared, instead of once per operator.
        """
        metrics_fetchers = {
            staking_module: LidoCsmMetricsFetcher(
                evm_inquirer=self.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
                staking_module=staking_module,
            ) for staking_module in LidoCsmStakingModule
        }
        rewards_trees: dict[LidoCsmStakingModule, dict[int, int] | RemoteError | None] = {}
        result = []
        failed_ids: list[str] = []
        unknown_rewards_ids: list[str] = []
        failure_causes: set[FailureCause] = set()
        follow_stored_node_operators(
            evm_inquirer=self.rotkehlchen.chains_aggregator.ethereum.node_inquirer,
            database=self.rotkehlchen.data.db,
            metrics_fetchers=metrics_fetchers,
            node_operators=DBLidoCsm(self.rotkehlchen.data.db).get_node_operators(),
        )
        for entry in DBLidoCsm(self.rotkehlchen.data.db).get_node_operators():
            metrics_fetcher = metrics_fetchers[entry.staking_module]
            operator_label = f'{entry.staking_module.name} #{entry.node_operator_id}'
            if entry.staking_module not in rewards_trees:
                try:
                    tree = metrics_fetcher.get_rewards_tree_or_none()
                except RemoteError as e:  # the on-chain cid query failed, not IPFS
                    log.error(
                        'Failed to query the Lido CSM rewards tree cid of %s: %s',
                        entry.staking_module.name,
                        e,
                    )
                    rewards_trees[entry.staking_module] = e
                else:
                    rewards_trees[entry.staking_module] = tree

            metrics_payload = None
            if isinstance(rewards_tree := rewards_trees[entry.staking_module], RemoteError):
                failed_ids.append(operator_label)
                failure_causes.add(rewards_tree.cause)
            else:
                try:
                    metrics = metrics_fetcher.get_operator_stats(
                        node_operator_id=entry.node_operator_id,
                        rewards_tree=rewards_tree,
                    )
                except RemoteError as e:
                    log.error('Failed to refresh Lido CSM metrics for %s: %s', entry, e)
                    failed_ids.append(operator_label)
                    failure_causes.add(e.cause)
                else:
                    metrics_payload = metrics.serialize()
                    if metrics.rewards_steth is None:
                        unknown_rewards_ids.append(operator_label)
                        failure_causes.add(FailureCause.NETWORK)
                        # report the stored value, which set_metrics keeps, and not null
                        if entry.metrics is not None and entry.metrics.rewards_steth is not None:
                            metrics_payload['rewards']['pending'] = str(
                                entry.metrics.rewards_steth,
                            )
                    DBLidoCsm(self.rotkehlchen.data.db).set_metrics(
                        node_operator_id=entry.node_operator_id,
                        metrics=metrics,
                        staking_module=entry.staking_module,
                    )

            result.append({
                'address': entry.address,
                'node_operator_id': entry.node_operator_id,
                'staking_module_id': entry.staking_module.value,
                'metrics': metrics_payload,
            })

        messages: list[str] = []
        if failed_ids:
            messages.append(
                f"Failed to refresh metrics for node operators: {', '.join(failed_ids)}",
            )
        if unknown_rewards_ids:
            messages.append(
                'Could not fetch the pending rewards from any IPFS gateway for node operators: '
                f"{', '.join(unknown_rewards_ids)}. The last known values are kept. "
                'You can set your own IPFS gateway in the settings.',
            )
        if messages:
            return api_response(FailResult(
                '. '.join(messages),
                HTTPStatus.BAD_GATEWAY,
                combined_cause(failure_causes),
                result=result,
            ))
        return api_response(OkResult(result))

    def get_info(self, check_for_updates: bool) -> Response:
        github = None
        if check_for_updates is True:
            github = Github()
        version = get_current_version(github)
        result = {
            'version': process_result(version),
            'data_directory': str(self.rotkehlchen.data_dir),
            'log_level': logging.getLevelName(logging.getLogger().getEffectiveLevel()),
            # Deliberately not the retired ROTKI_ACCEPT_DOCKER_RISK: that one acknowledged a
            # vague "you run in docker" warning, so honouring it here would silently grandfather
            # every operator who set it out of ever hearing about session authentication.
            'accept_unauthenticated_api': 'ROTKI_ACCEPT_UNAUTHENTICATED_API' in os.environ,
            # Whether the deployment is behind session-cookie auth. Distinct from
            # accept_unauthenticated_api: that one says the operator acknowledged the exposed
            # API, this one says there is no exposure to acknowledge. The frontend
            # skips the docker warning when either is true.
            'session_auth': self.session_key is not None,
            'backend_default_arguments': {
                'max_logfiles_num': DEFAULT_MAX_LOG_BACKUP_FILES,
                'max_size_in_mb_all_logs': DEFAULT_MAX_LOG_SIZE_IN_MB,
                'sqlite_instructions': DEFAULT_SQL_VM_INSTRUCTIONS_CB,
            },
        }
        return api_response(OkResult(result))

    @staticmethod
    def ping() -> Response:
        return api_response(OkResult(True))

    def _unresolved_import_locations(
            self,
            source: DataImportSource,
            filepath: Path,
            location_mappings: dict[str, LocationIdentifier] | None,
    ) -> FailResult | None:
        """The failure response of an import whose location values are not all resolved"""
        try:
            resolutions = self.rotkehlchen.data_importer.resolve_locations(
                source=source,
                filepath=filepath,
                location_mappings=location_mappings,
            )
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)
        if all(x.status == LocationResolutionStatus.RESOLVED for x in resolutions):
            return None
        return FailResult(
            'Some locations of the file are unknown or ambiguous. Map them first',
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result={'locations': [x.serialize() for x in resolutions]},
        )

    def import_preflight(
            self,
            source: DataImportSource,
            filepath: FileStorage | Path,
            location_mappings: dict[str, LocationIdentifier] | None,
    ) -> Response:
        """How the location values of a file resolve before importing it"""
        with tempfile.TemporaryDirectory() as temp_directory:
            if isinstance(filepath, FileStorage):
                filepath.save(temp_path := Path(temp_directory) / 'import.csv')
                filepath = temp_path
            try:
                resolutions = self.rotkehlchen.data_importer.resolve_locations(
                    source=source,
                    filepath=filepath,
                    location_mappings=location_mappings,
                )
            except InputError as e:
                return api_response(FailResult(
                    str(e),
                    HTTPStatus.BAD_REQUEST,
                    FailureCause.INVALID_INPUT,
                ))

        return api_response(OkResult({'locations': [x.serialize() for x in resolutions]}))

    @async_api_call()
    def _import_data(
            self,
            source: DataImportSource,
            filepath: Path,
            **kwargs: Any,
    ) -> ApiResult:
        if (unresolved := self._unresolved_import_locations(
            source=source,
            filepath=filepath,
            location_mappings=kwargs.get('location_mappings'),
        )) is not None:
            return unresolved

        success, msg = self.rotkehlchen.data_importer.import_csv(
            source=source,
            filepath=filepath,
            **kwargs,
        )
        if success is False:
            return FailResult(
                f'Invalid CSV format: {msg}',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            )

        return OkResult(True)

    def import_data(
            self,
            async_query: bool,
            source: DataImportSource,
            filepath: FileStorage | Path,
            **kwargs: Any,
    ) -> Response:
        if isinstance(filepath, FileStorage):
            _, tmpfilepath = tempfile.mkstemp()
            filepath.save(tmpfilepath)
            filepath = Path(tmpfilepath)

        return self._import_data(
            async_query=async_query,
            source=source,
            filepath=filepath,
            **kwargs,
        )

    @async_api_call()
    def get_eth2_staking_performance(
            self,
            from_ts: Timestamp,
            to_ts: Timestamp,
            limit: int,
            offset: int,
            ignore_cache: bool,
            addresses: list[ChecksumEvmAddress] | None,
            validator_indices: list[int] | None,
            status: PerformanceStatusFilter,
    ) -> ApiResult:
        eth2 = self.rotkehlchen.chains_aggregator.get_module('eth2')
        if eth2 is None:
            return FailResult(
                'Cant query eth2 staking performance since eth2 module is not active',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )

        try:
            result = eth2.get_performance(
                from_ts=from_ts,
                to_ts=to_ts,
                limit=limit,
                offset=offset,
                ignore_cache=ignore_cache,
                addresses=addresses,
                validator_indices=validator_indices,
                status=status,
            )
        except PremiumPermissionError as e:
            return FailResult(str(e), HTTPStatus.FORBIDDEN, FailureCause.FORBIDDEN)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        return OkResult(result)

    @async_api_call()
    def get_solana_stake_accounts(self) -> ApiResult:
        """Return the stake accounts of every tracked solana address, grouped by owner."""
        return _wrap_remote_query(
            query=lambda: self.rotkehlchen.chains_aggregator.solana.get_stake_accounts_by_owner(
                accounts=self.rotkehlchen.chains_aggregator.accounts.solana,
            ),
            serialize=lambda queried: {
                'accounts': {
                    owner: [{
                        'address': stake_account.address,
                        'amount': lamports_to_sol(stake_account.lamports),
                        'validator': stake_account.voter,
                    } for stake_account in owner_stake_accounts]
                    for owner, owner_stake_accounts in queried[0].items()
                },
                'failed': queried[1],
            },
        )

    @async_api_call()
    def get_hyperliquid_staking_summaries(self) -> ApiResult:
        """Return the core staking account of every tracked hyperliquid address by state."""
        return _wrap_remote_query(
            query=lambda: self.rotkehlchen.chains_aggregator.hyperliquid.query_staking_summaries(
                addresses=self.rotkehlchen.chains_aggregator.accounts.hyperliquid,
            ),
            serialize=lambda queried: {
                'accounts': {
                    address: {
                        'delegated': summary.delegated,
                        'undelegated': summary.undelegated,
                        'pending_withdrawal': summary.pending_withdrawal,
                    } for address, summary in queried[0].items()
                },
                'failed': queried[1],
            },
        )

    @async_api_call()
    def get_eth2_validators(
            self,
            ignore_cache: bool,
            validator_indices: set[int] | None,
    ) -> ApiResult:
        try:
            validators = self.rotkehlchen.chains_aggregator.get_eth2_validators(
                ignore_cache=ignore_cache,
                validator_indices=validator_indices,
            )
        except ModuleInactive as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)

        entries_found = len(validators)

        return OkResult({
            'entries': [x.serialize() for x in validators],
            'entries_found': entries_found,
            'entries_limit': -1,
        })

    @async_api_call()
    def add_eth2_validator(
            self,
            validator_index: int | None,
            public_key: Eth2PubKey | None,
            ownership_proportion: FVal,
    ) -> ApiResult:
        try:
            self.rotkehlchen.chains_aggregator.add_eth2_validator(
                validator_index=validator_index,
                public_key=public_key,
                ownership_proportion=ownership_proportion,
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except PremiumPermissionError as e:
            return FailResult(str(e), HTTPStatus.FORBIDDEN, FailureCause.FORBIDDEN)
        except (InputError, ModuleInactive) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.CONFLICT if isinstance(e, ModuleInactive)
                    else FailureCause.INVALID_INPUT
                ),
            )

        return OkResult(True)

    def edit_eth2_validator(self, validator_index: int, ownership_proportion: FVal) -> Response:
        try:
            self.rotkehlchen.chains_aggregator.edit_eth2_validator(
                validator_index=validator_index,
                ownership_proportion=ownership_proportion,
            )
        except PremiumPermissionError as e:
            return api_response(FailResult(str(e), HTTPStatus.FORBIDDEN, FailureCause.FORBIDDEN))
        except (InputError, ModuleInactive) as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.CONFLICT if isinstance(e, ModuleInactive)
                    else FailureCause.INVALID_INPUT
                ),
            ))
        else:
            return api_response(OkResult(True))

    def delete_eth2_validator(
            self,
            validators: list[int],
    ) -> Response:
        try:
            self.rotkehlchen.chains_aggregator.delete_eth2_validators(validators)
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))
        except ModuleInactive as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT))

        return api_response(OkResult(True))

    @async_api_call()
    def redecode_eth2_block_events(
            self,
            block_numbers: list[int] | None,
    ) -> ApiResult:
        DBEth2(self.rotkehlchen.data.db).redecode_block_production_events(block_numbers)
        return OkResult(True)

    @async_api_call()
    def get_airdrops(self) -> ApiResult:
        try:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                data = check_airdrops(
                    addresses=self.rotkehlchen.data.db.get_evm_accounts(cursor),
                    database=self.rotkehlchen.data.db,
                    tolerance_for_amount_check=AIRDROPS_TOLERANCE,
                )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except OSError as e:
            return FailResult(str(e), HTTPStatus.INSUFFICIENT_STORAGE, FailureCause.LOCAL_DB)

        return OkResult(data)

    def get_rpc_nodes(self, blockchain: SupportedBlockchain) -> Response:
        response_data = self.transactions_service.get_rpc_nodes(blockchain)
        return api_response(response_data)

    def add_rpc_node(self, node: WeightedNode) -> Response:
        response_data = self.transactions_service.add_rpc_node(node)
        return api_response(response_data)

    def update_and_connect_rpc_node(self, node: WeightedNode) -> Response:
        response_data = self.transactions_service.update_and_connect_rpc_node(node)
        return api_response(response_data)

    def delete_rpc_node(self, identifier: int, blockchain: SupportedBlockchain) -> Response:
        response_data = self.transactions_service.delete_rpc_node(
            identifier=identifier,
            blockchain=blockchain,
        )
        return api_response(response_data)

    @async_api_call()
    def connect_rpc_node(
            self,
            identifier: int | None,
            blockchain: SupportedBlockchain,
    ) -> ApiResult:
        return self.transactions_service.connect_rpc_node(
            identifier=identifier,
            blockchain=blockchain,
        )

    def purge_module_data(self, module_name: PurgeableModuleName | None) -> Response:
        self.rotkehlchen.data.db.purge_module_data(module_name)
        return api_response(OkResult(True))

    def _eth_module_query(
            self,
            module_name: ModuleName,
            method: str,
            query_specific_balances_before: list[str] | None,
            **kwargs: Any,
    ) -> ApiResult:
        """A function abstracting away calls to ethereum modules

        Can optionally specify if eth balances should be queried before the
        actual intended eth module query.
        """
        if query_specific_balances_before and 'defi' in query_specific_balances_before:

            # Make sure ethereum balances are queried (this is protected by lock and by time cache)
            # so most of the times it should have already ran
            try:
                self.rotkehlchen.chains_aggregator.query_balances(
                    blockchain=SupportedBlockchain.ETHEREUM,
                )
            except (RemoteError, EthSyncError) as e:
                return FailResult(
                    str(e),
                    HTTPStatus.BAD_GATEWAY,
                    cause_of(e, FailureCause.NETWORK),
                )

        module_obj = self.rotkehlchen.chains_aggregator.get_module(module_name)
        if module_obj is None:
            return FailResult(
                f'{module_name} module is not activated',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            )

        try:
            result = getattr(module_obj, method)(**kwargs)
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(result)

    @async_api_call()
    def get_amm_platform_balances(
            self,
            module: Literal['uniswap', 'sushiswap'],
            method: str = 'get_balances',
    ) -> ApiResult:
        return self._eth_module_query(
            module_name=module,
            method=method,
            query_specific_balances_before=None,
            addresses=self.rotkehlchen.chains_aggregator.queried_addresses_for_module(module),
        )

    @async_api_call()
    def get_liquity_troves(self) -> ApiResult:
        return self._eth_module_query(
            module_name='liquity',
            method='get_positions',
            query_specific_balances_before=None,
            given_addresses=self.rotkehlchen.chains_aggregator.queried_addresses_for_module('liquity'),
        )

    @async_api_call()
    def get_liquity_staked(self) -> ApiResult:
        return self._eth_module_query(
            module_name='liquity',
            method='liquity_staking_balances',
            query_specific_balances_before=None,
            addresses=self.rotkehlchen.chains_aggregator.queried_addresses_for_module('liquity'),
        )

    @async_api_call()
    def get_liquity_stability_pool_positions(self) -> ApiResult:
        return self._eth_module_query(
            module_name='liquity',
            method='get_stability_pool_balances',
            query_specific_balances_before=None,
            addresses=self.rotkehlchen.chains_aggregator.queried_addresses_for_module('liquity'),
        )

    @async_api_call()
    def get_liquity_stats(self) -> ApiResult:
        liquity_addresses = self.rotkehlchen.chains_aggregator.queried_addresses_for_module('liquity')  # noqa: E501
        # make sure that all the entries that need it have the usd value queried
        stats = get_liquity_stats(
            database=self.rotkehlchen.data.db,
            addresses=liquity_addresses,
        )
        return OkResult(stats)

    def get_watchers(self) -> Response:
        response_data = self.transactions_service.get_watchers()
        return api_response(response_data)

    def add_watchers(self, watchers: list[dict[str, Any]]) -> Response:
        response_data = self.transactions_service.add_watchers(watchers)
        return api_response(response_data)

    def edit_watchers(self, watchers: list[dict[str, Any]]) -> Response:
        response_data = self.transactions_service.edit_watchers(watchers)
        return api_response(response_data)

    def delete_watchers(self, watchers: list[str]) -> Response:
        response_data = self.transactions_service.delete_watchers(watchers)
        return api_response(response_data)

    def purge_exchange_data(
            self,
            location: LocationIdentifier | None,
            data_type: ExchangePurgeType,
    ) -> Response:
        with self.rotkehlchen.data.db.user_write() as cursor:
            if location:
                self.rotkehlchen.data.db.purge_exchange_data(
                    write_cursor=cursor,
                    location=location,
                    data_type=data_type,
                )
            else:
                for exchange_location in ALL_SUPPORTED_EXCHANGES:
                    self.rotkehlchen.data.db.purge_exchange_data(
                        write_cursor=cursor,
                        location=exchange_location,
                        data_type=data_type,
                    )

        return api_response(OkResult(True))

    def reset_eth_staking_data(
            self,
            entry_type: Literal[HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT],  # noqa: E501
    ) -> Response:
        DBHistoryEvents(self.rotkehlchen.data.db).reset_eth_staking_data(entry_type=entry_type)
        return api_response(OkResult(True))

    @async_api_call()
    def refetch_staking_events(
            self,
            entry_type: Literal[HistoryBaseEntryType.ETH_BLOCK_EVENT, HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT],  # noqa: E501
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            validator_indices: list[int],
            addresses: list[ChecksumEvmAddress],
    ) -> ApiResult:
        return self.history_service.refetch_staking_events(
            entry_type=entry_type,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            validator_indices=validator_indices,
            addresses=addresses,
        )

    @overload
    def delete_blockchain_transaction_data(
            self,
            chain: CHAINS_WITH_TRANSACTIONS_TYPE | None,
            tx_ref: None,
    ) -> Response:
        ...

    @overload
    def delete_blockchain_transaction_data(
            self,
            chain: EVM_EVMLIKE_CHAINS_WITH_TRANSACTIONS_TYPE,
            tx_ref: EVMTxHash,
    ) -> Response:
        ...

    @overload
    def delete_blockchain_transaction_data(
            self,
            chain: Literal[SupportedBlockchain.BITCOIN, SupportedBlockchain.BITCOIN_CASH],
            tx_ref: BTCTxId,
    ) -> Response:
        ...

    @overload
    def delete_blockchain_transaction_data(
            self,
            chain: Literal[SupportedBlockchain.SOLANA],
            tx_ref: Signature,
    ) -> Response:
        ...

    def delete_blockchain_transaction_data(
            self,
            chain: CHAINS_WITH_TRANSACTIONS_TYPE | None,
            tx_ref: EVMTxHash | Signature | BTCTxId | None,
    ) -> Response:
        response_data = self.transactions_service.delete_blockchain_transaction_data(
            chain=chain,
            tx_ref=tx_ref,
        )
        return api_response(response_data)

    @async_api_call()
    def refresh_transactions(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            accounts: list[OptionalBlockchainAccount] | None,
    ) -> ApiResult:
        return self.transactions_service.refresh_transactions(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            accounts=accounts,
        )

    @async_api_call()
    def decode_given_transactions(
            self,
            chain: CHAINS_WITH_TX_DECODING_TYPE,
            tx_refs: list[EVMTxHash | Signature],
            delete_custom: bool,
            custom_indexers_order: list[EvmIndexer] | None = None,
    ) -> ApiResult:
        return self.transactions_service.decode_given_transactions(
            chain=chain,
            tx_refs=tx_refs,
            delete_custom=delete_custom,
            custom_indexers_order=custom_indexers_order,
        )

    @async_api_call()
    def decode_transactions(
            self,
            chain: CHAINS_WITH_PENDING_TX_DECODING_TYPE,
            force_redecode: bool,
    ) -> ApiResult:
        return self.transactions_service.decode_transactions(
            chain=chain,
            force_redecode=force_redecode,
        )

    @async_api_call()
    def get_history_status_summary(self) -> ApiResult:
        """Get the last timestamp when evm transactions and exchanges were queried and how many
        transactions are waiting to be decoded.
        """
        return self.history_service.get_history_status_summary()

    @async_api_call()
    def get_evm_transactions_status(self) -> ApiResult:
        return self.transactions_service.get_evm_transactions_status()

    @async_api_call()
    def get_latest_transaction_timestamps(self) -> ApiResult:
        return self.transactions_service.get_latest_transaction_timestamps()

    @async_api_call()
    def lookup_evm_transaction(
            self,
            tx_hash: EVMTxHash,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            related_address: ChecksumEvmAddress,
    ) -> ApiResult:
        return self.transactions_service.lookup_evm_transaction(
            tx_hash=tx_hash,
            evm_chain=evm_chain,
            related_address=related_address,
        )

    @async_api_call()
    def get_count_transactions_not_decoded(self) -> ApiResult:
        return self.transactions_service.get_count_transactions_not_decoded()

    def upload_asset_icon(self, asset: Asset, filepath: Path) -> Response:
        response_data = self.assets_service.upload_asset_icon(asset=asset, filepath=filepath)
        return api_response(response_data)

    def refresh_asset_icon(self, asset: AssetWithOracles) -> Response:
        response_data = self.assets_service.refresh_asset_icon(asset)
        return api_response(response_data)

    @async_api_call()
    def get_current_assets_price(
            self,
            assets: list[AssetWithNameAndType],
            target_asset: Asset,
            ignore_cache: bool,
    ) -> ApiResult:
        return self.assets_service.get_current_assets_price(
            assets=assets,
            target_asset=target_asset,
            ignore_cache=ignore_cache,
        )

    def query_asset_mappings_by_type(
            self,
            dict_keys: tuple[str, str, str],
            mapping_type: Literal['connector', 'counterparty'],
            connector_or_counterparty_reader_callback: Callable,
            filter_query: ConnectorAssetMappingsFilterQuery | CounterpartyAssetMappingsFilterQuery,
            query_columns: Literal['local_id, connector, exchange_symbol', 'local_id, counterparty, symbol'],  # noqa: E501
    ) -> Response:
        response_data = self.assets_service.query_asset_mappings_by_type(
            dict_keys=dict_keys,
            mapping_type=mapping_type,
            connector_or_counterparty_reader_callback=connector_or_counterparty_reader_callback,
            filter_query=filter_query,
            query_columns=query_columns,
        )
        return api_response(response_data)

    def perform_asset_mapping_operation(
            self,
            mapping_fn: Callable,
            entries: Sequence[ConnectorAssetMappingUpdateEntry | ConnectorAssetMappingDeleteEntry | CounterpartyAssetMappingUpdateEntry | CounterpartyAssetMappingDeleteEntry],  # noqa: E501
    ) -> Response:
        response_data = self.assets_service.perform_asset_mapping_operation(
            mapping_fn=mapping_fn,
            entries=entries,
        )
        return api_response(response_data)

    def resolve_connector_symbols(
            self,
            entries: list[tuple[LocationIdentifier, str]],
    ) -> Response:
        return api_response(self.assets_service.resolve_connector_symbols(entries=entries))

    @async_api_call()
    def get_historical_assets_price(
            self,
            assets_timestamp: list[tuple[Asset, Timestamp]],
            target_asset: Asset,
            only_cache_period: int | None = None,
    ) -> ApiResult:
        return self.assets_service.get_historical_assets_price(
            assets_timestamp=assets_timestamp,
            target_asset=target_asset,
            only_cache_period=only_cache_period,
        )

    @async_api_call()
    def sync_data(self, action: Literal['upload', 'download']) -> ApiResult:
        try:
            success, msg, restored_backup_ts = self.rotkehlchen.premium_sync_manager.sync_data(
                action=action,
                perform_migrations=True,  # we can do it now since all is initialized
            )
        except RemoteError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause)
        except PremiumApiError as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, FailureCause.REMOTE_REJECTED)
        except PremiumAuthenticationError as e:
            return FailResult(str(e), HTTPStatus.UNAUTHORIZED, FailureCause.AUTH)
        except (RemoteBackupError, BackupTooLargeError) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                (
                    FailureCause.FORBIDDEN if isinstance(e, BackupTooLargeError)
                    else FailureCause.REMOTE_REJECTED
                ),
            )
        else:
            if not success:  # every failed sync carries its reason in msg
                if msg == NO_REMOTE_BACKUP_MSG:
                    return FailResult(msg, HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
                return FailResult(msg, HTTPStatus.BAD_GATEWAY, FailureCause.REMOTE_REJECTED)
            if action == 'download':
                # A forced pull skips the "remote is newer" check, so the authenticated
                # timestamp is the only way the user can tell which backup they restored
                return OkResult({'last_modify_ts': restored_backup_ts}, message=msg)
            return OkResult(True, message=msg)

    @async_api_call()
    def query_remote_backup(self) -> ApiResult:
        """The backup stored on the rotki server, as None if there is none"""
        try:
            metadata = self.rotkehlchen.premium_sync_manager.query_remote_backup()
        except (RemoteError, PremiumAuthenticationError) as e:
            return _remote_backup_failure(e)

        return OkResult({'backup': None if metadata is None else metadata._asdict()})

    @async_api_call()
    def delete_remote_backup(self, data_hash: str, disable_sync: bool) -> ApiResult:
        try:
            should_sync = self.rotkehlchen.premium_sync_manager.delete_remote_backup(
                data_hash=data_hash,
                disable_sync=disable_sync,
            )
        except (RemoteError, PremiumAuthenticationError) as e:
            return _remote_backup_failure(e)

        return OkResult({'premium_should_sync': should_sync})

    @async_api_call()
    def create_oracle_cache(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
            purge_old: bool,
    ) -> ApiResult:
        return self.assets_service.create_oracle_cache(
            oracle=oracle,
            from_asset=from_asset,
            to_asset=to_asset,
            purge_old=purge_old,
        )

    def delete_oracle_cache(
            self,
            oracle: HistoricalPriceOracle,
            from_asset: Asset,
            to_asset: Asset,
    ) -> Response:
        response_data = self.assets_service.delete_oracle_cache(
            oracle=oracle,
            from_asset=from_asset,
            to_asset=to_asset,
        )
        return api_response(response_data)

    @async_api_call()
    def get_oracle_cache(self, oracle: HistoricalPriceOracle) -> ApiResult:
        return self.assets_service.get_oracle_cache(oracle)

    def get_supported_oracles(self) -> Response:
        response_data = self.assets_service.get_supported_oracles()
        return api_response(response_data)

    @async_api_call()
    def get_token_info(self, address: ChecksumEvmAddress, chain_id: SUPPORTED_CHAIN_IDS) -> ApiResult:  # noqa: E501
        return self.assets_service.get_token_info(address=address, chain_id=chain_id)

    @async_api_call()
    def get_assets_updates(self) -> ApiResult:
        return self.assets_service.get_assets_updates()

    @async_api_call()
    def perform_assets_updates(
            self,
            up_to_version: int | None,
            conflicts: dict[Asset, Literal['remote', 'local']] | None,
    ) -> ApiResult:
        return self.assets_service.perform_assets_updates(
            up_to_version=up_to_version,
            conflicts=conflicts,
        )

    def get_all_binance_pairs(self, location: LocationIdentifier) -> Response:
        try:
            pairs = list(query_binance_exchange_pairs(location=location).keys())
        except InputError as e:
            return api_response(FailResult(
                f'Failed to handle binance markets internally. {e!s}',
                HTTPStatus.BAD_GATEWAY,
                FailureCause.INVALID_INPUT,
            ))
        if len(pairs) == 0:
            return api_response(FailResult(
                'Failed to query binance pairs both from database and the binance API.',
                HTTPStatus.BAD_GATEWAY,
                FailureCause.NETWORK,
            ))
        return api_response(OkResult(list(pairs)))

    def get_user_binance_pairs(self, identifier: str) -> Response:
        return api_response(OkResult(
            self.rotkehlchen.exchange_manager.get_user_binance_pairs(identifier),
        ))

    def add_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        response_data = self.assets_service.add_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
            timestamp=timestamp,
            source_type=source_type,
        )
        return api_response(response_data)

    def edit_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        response_data = self.assets_service.edit_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
            timestamp=timestamp,
            source_type=source_type,
        )
        return api_response(response_data)

    def get_manual_prices(
            self,
            from_asset: Asset | None,
            to_asset: Asset | None,
    ) -> Response:
        response_data = self.assets_service.get_manual_prices(
            from_asset=from_asset,
            to_asset=to_asset,
        )
        return api_response(response_data)

    def delete_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            source_type: HistoricalPriceOracle,
    ) -> Response:
        response_data = self.assets_service.delete_historical_price(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
            source_type=source_type,
        )
        return api_response(response_data)

    @async_api_call()
    def get_nfts(self, ignore_cache: bool) -> ApiResult:
        return self.assets_service.get_nfts(ignore_cache=ignore_cache)

    @async_api_call()
    def get_nfts_balances(
            self,
            filter_query: NFTFilterQuery,
            ignore_cache: bool,
    ) -> ApiResult:
        return self.assets_service.get_nfts_balances(
            filter_query=filter_query,
            ignore_cache=ignore_cache,
        )

    def get_manual_latest_prices(
            self,
            from_asset: Asset | None,
            to_asset: Asset | None,
    ) -> Response:
        response_data = self.assets_service.get_manual_latest_prices(
            from_asset=from_asset,
            to_asset=to_asset,
        )
        return api_response(response_data)

    @async_api_call()
    def get_nfts_with_price(self, lps_handling: NftLpHandling) -> ApiResult:
        return self.assets_service.get_nfts_with_price(lps_handling=lps_handling)

    def add_manual_latest_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            price: Price,
    ) -> Response:
        response_data = self.assets_service.add_manual_latest_price(
            from_asset=from_asset,
            to_asset=to_asset,
            price=price,
        )
        return api_response(response_data)

    def delete_manual_latest_price(
            self,
            asset: Asset,
    ) -> Response:
        response_data = self.assets_service.delete_manual_latest_price(asset=asset)
        return api_response(response_data)

    def get_database_info(self) -> Response:
        globaldb_schema_version = GlobalDBHandler.get_schema_version()
        globaldb_assets_version = GlobalDBHandler.get_setting_value(ASSETS_VERSION_KEY, 0)
        result_dict = {
            'globaldb': {
                'globaldb_schema_version': globaldb_schema_version,
                'globaldb_assets_version': globaldb_assets_version,
            },
            'userdb': {},
        }
        if self.rotkehlchen.user_is_logged_in:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                result_dict['userdb']['info'] = self.rotkehlchen.data.db.get_db_info(cursor)  # type: ignore
            result_dict['userdb']['backups'] = self.rotkehlchen.data.db.get_backups()  # type: ignore

        return api_response(OkResult(result_dict))

    def create_database_backup(self) -> Response:
        try:
            db_backup_path = self.rotkehlchen.data.db.create_db_backup()
        except OSError as e:
            error_msg = f'Failed to create a DB backup due to {e!s}'
            return api_response(FailResult(error_msg, HTTPStatus.CONFLICT, FailureCause.LOCAL_DB))

        return api_response(OkResult(str(db_backup_path)))

    def download_database_backup(self, filepath: Path) -> Response:
        if filepath.parent != self.rotkehlchen.data.db.user_data_dir:
            error_msg = f'DB backup file {filepath} is not in the user directory'
            return api_response(FailResult(error_msg, HTTPStatus.CONFLICT, FailureCause.CONFLICT))

        response = send_file(
            path_or_file=filepath,
            mimetype='application/octet-stream',
            as_attachment=True,
            download_name=filepath.name,
        )
        return close_stream_before_last_chunk(response)

    def delete_database_backups(self, files: list[Path]) -> Response:
        for filepath in files:
            if filepath.parent != self.rotkehlchen.data.db.user_data_dir:
                error_msg = f'DB backup file {filepath} is not in the user directory'
                return api_response(FailResult(
                    error_msg,
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                ))
        for filepath in files:
            try:
                filepath.unlink()
            except OSError as e:
                return api_response(FailResult(
                    f'Could not delete DB backup {filepath}: {e!s}',
                    HTTPStatus.CONFLICT,
                    FailureCause.LOCAL_DB,
                ))
        return api_response(OkResult(True))

    def purge_pnl_report_data(self, report_id: int) -> Response:
        dbreports = DBAccountingReports(self.rotkehlchen.data.db)
        try:
            dbreports.purge_report_data(report_id=report_id)
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        return api_response(OkResult(True))

    def get_pnl_reports(
            self,
            report_id: int | None,
    ) -> Response:
        entries_limit, _ = get_user_limit(
            premium=self.rotkehlchen.premium,
            limit_type=UserLimitType.PNL_REPORTS_LOOKUP,
        )

        dbreports = DBAccountingReports(self.rotkehlchen.data.db)
        reports, entries_found = dbreports.get_reports(
            report_id=report_id,
            limit=entries_limit,
        )

        # success
        return api_response(OkResult({
            'entries': reports,
            'entries_found': entries_found,
            'entries_limit': entries_limit,
        }))

    def get_report_data(self, filter_query: ReportDataFilterQuery) -> Response:
        entries_limit, _ = get_user_limit(
            premium=self.rotkehlchen.premium,
            limit_type=UserLimitType.PNL_EVENTS,
        )

        dbreports = DBAccountingReports(self.rotkehlchen.data.db)
        try:
            report_data, entries_found, entries_total = dbreports.get_report_data(
                filter_=filter_query,
                limit=entries_limit,
            )
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        result = {
            'entries': PreSerializedList(x.to_exported_dict(
                ts_converter=self.rotkehlchen.accountant.pots[0].timestamp_to_date,
                export_type=AccountingEventExportType.API,
            ) for x in report_data),
            'entries_found': entries_found,
            'entries_total': entries_total,
            'entries_limit': entries_limit,
        }
        return api_response(OkResult(result))

    def get_associated_locations(self) -> Response:
        locations = self.rotkehlchen.data.db.get_associated_locations()
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            ancestors = DBLocations.ancestor_identifiers(cursor, locations)
        return api_response(OkResult({
            'locations': sorted(locations),
            'ancestors': sorted(ancestors - locations),
        }))

    def get_locations(self) -> Response:
        return api_response(self.locations_service.get_locations())

    def get_location_aliases(self) -> Response:
        return api_response(self.locations_service.get_location_aliases())

    def set_location_alias(self, alias: str, identifier: LocationIdentifier) -> Response:
        return api_response(self.locations_service.set_location_alias(alias, identifier))

    def delete_location_alias(self, alias: str) -> Response:
        return api_response(self.locations_service.delete_location_alias(alias))

    def add_location(
            self,
            name: str,
            parent_identifier: LocationIdentifier,
            icon: str | None,
    ) -> Response:
        return api_response(self.locations_service.add_location(
            name=name,
            parent_identifier=parent_identifier,
            icon=icon,
        ))

    def edit_location(
            self,
            identifier: LocationIdentifier,
            name: str | None,
            parent_identifier: LocationIdentifier | None,
            icon: str | EllipsisType | None,
            is_active: bool | None,
            dry_run: bool,
    ) -> Response:
        return api_response(self.locations_service.edit_location(
            identifier=identifier,
            name=name,
            parent_identifier=parent_identifier,
            icon=icon,
            is_active=is_active,
            dry_run=dry_run,
        ))

    def delete_location(self, identifier: LocationIdentifier) -> Response:
        return api_response(self.locations_service.delete_location(identifier))

    def get_location_usage(self, identifier: LocationIdentifier) -> Response:
        return api_response(self.locations_service.get_location_usage(identifier))

    def get_location_image(self, identifier: LocationIdentifier, match_header: str | None) -> Response:  # noqa: E501
        return self.locations_service.get_location_image(identifier, match_header)

    def upload_location_image(self, identifier: LocationIdentifier, filepath: Path) -> Response:
        return api_response(
            self.locations_service.upload_location_image(identifier, filepath),
        )

    def delete_location_image(self, identifier: LocationIdentifier) -> Response:
        return api_response(self.locations_service.delete_location_image(identifier))

    def get_location_labels(self) -> Response:
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            # Get distinct location_labels with their corresponding location
            # Ordered by frequency (most frequent first)
            # When multiple locations exist for a label, we take the first one
            # Only include labels that correspond to tracked blockchain accounts
            # For exchanges, include all labels since users' credentials can be removed.
            exchange_locations = tuple(loc for loc in SUPPORTED_EXCHANGES)
            placeholders = ','.join(['?' for _ in exchange_locations])
            labels = [{
                'location_label': row[0],
                'location': LocationIdentifier(row[1]),
            } for row in cursor.execute(
                f'SELECT location_label, MIN(location) as location, COUNT(*) as frequency '
                f'FROM history_events '
                f'WHERE location_label IS NOT NULL '
                f'AND (location_label IN (SELECT account FROM blockchain_accounts) '
                f'OR location IN ({placeholders})) '
                f'GROUP BY location_label '
                f'ORDER BY frequency DESC',
                exchange_locations,
            )]

        return api_response(OkResult(labels))

    @async_api_call()
    def query_online_events(self, query_type: HistoryEventQueryType) -> ApiResult:
        """Query the specified event type for data and add/update the events in the DB."""
        return self.history_service.query_online_events(query_type=query_type)

    def get_history_events(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            aggregate_by_group_ids: bool,
    ) -> Response:
        response_data = self.history_service.get_history_events(
            filter_query=filter_query,
            aggregate_by_group_ids=aggregate_by_group_ids,
        )
        return api_response(response_data)

    @async_api_call()
    def query_kraken_staking_events(
            self,
            only_cache: bool,
            query_filter: HistoryEventFilterQuery,
            value_filter: HistoryEventFilterQuery,
    ) -> ApiResult:
        return self.history_service.query_kraken_staking_events(
            only_cache=only_cache,
            query_filter=query_filter,
            value_filter=value_filter,
        )

    @async_api_call()
    def export_user_assets(self, path: Path | None) -> ApiResult:
        return self.assets_service.export_user_assets(path)

    @async_api_call()
    def import_user_assets(self, path: Path) -> ApiResult:
        return self.assets_service.import_user_assets(path)

    def download_user_assets(self, file_path: str) -> Response:
        return self.assets_service.download_user_assets(file_path)

    def get_user_db_snapshot(self, timestamp: Timestamp) -> Response:
        response_data = self.user_data_service.get_user_db_snapshot(timestamp)
        return api_response(response_data)

    def edit_user_db_snapshot(
            self,
            timestamp: Timestamp,
            location_data_snapshot: list[LocationData],
            balances_snapshot: list[DBAssetBalance],
    ) -> Response:
        response_data = self.user_data_service.edit_user_db_snapshot(
            timestamp=timestamp,
            location_data_snapshot=location_data_snapshot,
            balances_snapshot=balances_snapshot,
        )
        return api_response(response_data)

    def export_user_db_snapshot(self, timestamp: Timestamp, path: Path) -> Response:
        response_data = self.user_data_service.export_user_db_snapshot(
            timestamp=timestamp,
            path=path,
        )
        return api_response(response_data)

    def download_user_db_snapshot(self, timestamp: Timestamp) -> Response:
        response = self.user_data_service.download_user_db_snapshot(timestamp)
        if isinstance(response, Response):
            return response
        return api_response(response)

    def delete_user_db_snapshot(self, timestamp: Timestamp) -> Response:
        response_data = self.user_data_service.delete_user_db_snapshot(timestamp)
        return api_response(response_data)

    @async_api_call()
    def get_ens_mappings(
            self,
            addresses: list[ChecksumEvmAddress],
            ignore_cache: bool,
    ) -> ApiResult:
        return self.user_data_service.get_ens_mappings(
            addresses=addresses,
            ignore_cache=ignore_cache,
        )

    @async_api_call()
    def resolve_ens_name(
            self,
            name: str,
            ignore_cache: bool,
    ) -> ApiResult:
        return self.user_data_service.resolve_ens_name(
            name=name,
            ignore_cache=ignore_cache,
        )

    def import_user_snapshot(
            self,
            balances_snapshot_file: Path,
            location_data_snapshot_file: Path,
    ) -> Response:
        response_data = self.user_data_service.import_user_snapshot(
            balances_snapshot_file=balances_snapshot_file,
            location_data_snapshot_file=location_data_snapshot_file,
        )
        return api_response(response_data)

    def get_addressbook_entries(
            self,
            book_type: AddressbookType,
            filter_query: AddressbookFilterQuery,
    ) -> Response:
        response_data = self.user_data_service.get_addressbook_entries(
            book_type=book_type,
            filter_query=filter_query,
        )
        return api_response(response_data)

    def add_addressbook_entries(
            self,
            book_type: AddressbookType,
            entries: list[AddressbookEntry],
            update_existing: bool,
    ) -> Response:
        response_data = self.user_data_service.add_addressbook_entries(
            book_type=book_type,
            entries=entries,
            update_existing=update_existing,
        )
        return api_response(response_data)

    def update_addressbook_entries(
            self,
            book_type: AddressbookType,
            entries: list[AddressbookEntry],
    ) -> Response:
        response_data = self.user_data_service.update_addressbook_entries(
            book_type=book_type,
            entries=entries,
        )
        return api_response(response_data)

    def delete_addressbook_entries(
            self,
            book_type: AddressbookType,
            chain_addresses: list[OptionalChainAddress],
    ) -> Response:
        response_data = self.user_data_service.delete_addressbook_entries(
            book_type=book_type,
            chain_addresses=chain_addresses,
        )
        return api_response(response_data)

    def search_for_names_everywhere(
            self,
            chain_addresses: list[OptionalChainAddress],
    ) -> Response:
        response_data = self.user_data_service.search_for_names_everywhere(chain_addresses)
        return api_response(response_data)

    @async_api_call()
    def detect_uniswap_v3_positions(
            self,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            address: ChecksumEvmAddress,
    ) -> ApiResult:
        chains = self.rotkehlchen.chains_aggregator
        if address not in chains.get_active_addresses(blockchain):
            return FailResult(
                f'Account {address} must be tracked and enabled on {blockchain!s}.',
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            )

        manager: EvmManager = chains.get_chain_manager(blockchain)
        try:
            count = manager.tokens.detect_uniswap_v3_positions(address)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)
        except (RemoteError, BadFunctionCallOutput, DeserializationError) as e:
            return FailResult(str(e), HTTPStatus.BAD_GATEWAY, cause_of(e, FailureCause.BAD_DATA))

        return OkResult({'count': count})

    @async_api_call()
    def detect_evm_tokens(
            self,
            only_cache: bool,
            addresses: Sequence[ChecksumEvmAddress] | None,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
    ) -> ApiResult:
        manager: EvmManager = self.rotkehlchen.chains_aggregator.get_chain_manager(blockchain)
        if addresses is None:
            addresses = self.rotkehlchen.chains_aggregator.get_active_addresses(blockchain)

        try:
            account_tokens_info = manager.tokens.detect_tokens(
                only_cache=only_cache,
                addresses=addresses,
            )
        except (RemoteError, BadFunctionCallOutput) as e:
            return FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                cause_of(e, FailureCause.INVALID_INPUT),
            )

        result = {}
        for account, (tokens, last_update_ts) in account_tokens_info.items():
            result[account] = {
                'tokens': [token.identifier for token in tokens] if tokens is not None else None,
                'last_update_timestamp': last_update_ts,
            }
        return OkResult(result)

    def get_config_arguments(self) -> Response:
        config = {
            'max_size_in_mb_all_logs': {
                'value': self.rotkehlchen.args.max_size_in_mb_all_logs,
                'is_default': self.rotkehlchen.args.max_size_in_mb_all_logs == DEFAULT_MAX_LOG_SIZE_IN_MB,  # noqa: E501
            },
            'max_logfiles_num': {
                'value': self.rotkehlchen.args.max_logfiles_num,
                'is_default': self.rotkehlchen.args.max_logfiles_num == DEFAULT_MAX_LOG_BACKUP_FILES,  # noqa: E501
            },
            'sqlite_instructions': {
                'value': self.rotkehlchen.args.sqlite_instructions,
                'is_default': self.rotkehlchen.args.sqlite_instructions == DEFAULT_SQL_VM_INSTRUCTIONS_CB,  # noqa: E501
            },
            'loglevel': {
                'value': (current_level := logging.getLevelName(logger.getEffectiveLevel())),
                'is_default': current_level == DEFAULT_LOGLEVEL,
            },
        }
        return api_response(OkResult(config))

    def update_log_level(self, loglevel: str) -> Response:
        """Update the current log level"""
        (global_logger := logging.getLogger()).setLevel(numeric_level := getattr(logging, loglevel))  # noqa: E501
        for handler in global_logger.handlers:
            handler.setLevel(numeric_level)

        return self.get_config_arguments()

    def get_user_notes(self, filter_query: UserNotesFilterQuery) -> Response:
        response_data = self.user_data_service.get_user_notes(filter_query)
        return api_response(response_data)

    def add_user_note(
            self,
            title: str,
            content: str,
            location: str,
            is_pinned: bool,
    ) -> Response:
        response_data = self.user_data_service.add_user_note(
            title=title,
            content=content,
            location=location,
            is_pinned=is_pinned,
        )
        return api_response(response_data)

    def edit_user_note(self, user_note: UserNote) -> Response:
        response_data = self.user_data_service.edit_user_note(user_note)
        return api_response(response_data)

    def delete_user_note(self, identifier: int) -> Response:
        response_data = self.user_data_service.delete_user_note(identifier)
        return api_response(response_data)

    def get_custom_assets(self, filter_query: CustomAssetsFilterQuery) -> Response:
        response_data = self.assets_service.get_custom_assets(filter_query)
        return api_response(response_data)

    def add_custom_asset(self, custom_asset: CustomAsset) -> Response:
        response_data = self.assets_service.add_custom_asset(custom_asset)
        return api_response(response_data)

    def edit_custom_asset(self, custom_asset: CustomAsset) -> Response:
        response_data = self.assets_service.edit_custom_asset(custom_asset)
        return api_response(response_data)

    def get_custom_asset_types(self) -> Response:
        response_data = self.assets_service.get_custom_asset_types()
        return api_response(response_data)

    def get_event_details(self, identifier: int) -> Response:
        """Gets an evm event details"""
        dbevents = DBHistoryEvents(self.rotkehlchen.data.db)
        event = dbevents.get_evm_event_by_identifier(identifier=identifier)
        if event is None:
            return api_response(FailResult(
                'No event found',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))

        details = event.get_details()
        if details is None:
            return api_response(FailResult(
                'No details found',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))

        return api_response(OkResult(details))

    def get_history_event_group_position(
            self,
            group_identifier: str,
            filter_query: HistoryBaseEntryFilterQuery,
    ) -> Response:
        """Gets the 0-based group position of a history event group in the filtered sorted list."""
        dbevents = DBHistoryEvents(self.rotkehlchen.data.db)
        position = dbevents.get_history_event_group_position(
            group_identifier=group_identifier,
            filter_query=filter_query,
        )
        return api_response(OkResult(
            {'position': position if position is not None else -1},
        ))

    def _begin_task_commit(self) -> None:
        """Check cancellation and close the cancellation window under the same lock as DELETE."""
        if (token := current_token()) is None:
            return

        with self.task_lock:
            token.check()
            for task in self.rotkehlchen.api_tasks:
                if task.cancellation_token is token:
                    task.api_commit_started = True
                    return

    @accounting_update_required(ANNUAL_CLOSE_DISABLED)
    def check_annual_close_access(self, access: object | None = None) -> FailResult | None:
        with (database := self.rotkehlchen.data.db).conn.read_ctx() as cursor:
            if (
                not database.get_setting(cursor, 'annual_close_enabled') or
                (access is not None and access is not database.annual_close_access)
            ):
                return _ANNUAL_CLOSE_DISABLED
        return None

    def _annual_close_task_response(self, access: object, result: ApiResult) -> Response:
        """Check only after releasing task_lock. The annual writer takes that lock at commit."""
        def can_collect() -> bool:
            return (
                self.api_tasks_stop_reason is None and
                self.rotkehlchen.data.logged_in and
                access is self.rotkehlchen.data.db.annual_close_access and
                not self.session_is_for_another_user() and
                self.check_annual_close_access() is None
            )

        with self.session_usage() as usable, REDACT_SQL_BINDINGS.set(True):
            if usable and can_collect():
                response = api_response(OkResult(_serialize_task_outcome(result)))
                if can_collect():  # Access can be revoked while encoding a large journal.
                    return response

        return api_response(OkResult(_serialize_task_outcome(_ANNUAL_CLOSE_DISABLED)))

    def _annual_close_detail(self, identifier: int) -> ApiResult:
        from rotkehlchen.accounting.annual.service import AnnualCloseConflict, get_revision

        try:
            detail = get_revision(database=self.rotkehlchen.data.db, identifier=identifier)
        except NotFoundError as e:
            return FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
        except AnnualCloseConflict as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT)

        return OkResult(PreSerializedDict(detail))

    def get_annual_close(self, identifier: int | None) -> Response:
        from rotkehlchen.accounting.annual.service import list_revisions

        if identifier is not None:
            return api_response(self._annual_close_detail(identifier))

        summaries = list_revisions(database=self.rotkehlchen.data.db)
        return api_response(OkResult(PreSerializedList(summaries)))

    def preview_annual_close(self, inputs: dict[str, Any]) -> Response:
        from rotkehlchen.accounting.annual import imports

        try:
            result = imports.preview(database=self.rotkehlchen.data.db, inputs=inputs)
        except InputError:
            # CSV parser errors can contain arbitrary uploaded headers or cell values.
            return api_response(FailResult(
                'Check the payments CSV and selected column.' if 'payments_csv' in inputs else
                'Check the Kusama files, their formats and the selected address.',
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))

        return api_response(OkResult(PreSerializedDict(result)))

    @async_api_call()
    def calculate_annual_close(
            self,
            inputs: dict[str, Any],
            annual_close_access: object,
    ) -> ApiResult:
        from rotkehlchen.accounting.annual.service import AnnualCloseConflict, calculate_revision

        try:
            # The async worker can run outside the requesting thread's context.
            with REDACT_SQL_BINDINGS.set(True):
                if current_token() is not None and (
                        annual_close_access is not self.rotkehlchen.data.db.annual_close_access or
                        self.check_annual_close_access() is not None
                ):
                    return _ANNUAL_CLOSE_DISABLED
                detail = calculate_revision(
                    database=self.rotkehlchen.data.db,
                    inputs=inputs,
                    access=annual_close_access,
                    before_commit=self._begin_task_commit,
                )
        except NotFoundError as e:
            return FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
        except InputError as e:
            return FailResult(str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT)
        except AnnualCloseConflict as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT)

        return OkResult(PreSerializedDict(detail))

    def approve_annual_close(self, identifier: int, annual_close_access: object) -> Response:
        from rotkehlchen.accounting.annual.service import AnnualCloseConflict, approve_revision

        try:
            detail = approve_revision(
                database=self.rotkehlchen.data.db,
                identifier=identifier,
                access=annual_close_access,
            )
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))
        except AnnualCloseConflict as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT))

        return api_response(OkResult(PreSerializedDict(detail)))

    def export_annual_close(self, identifier: int, wide: bool) -> Response:
        from rotkehlchen.accounting.annual.export import export_report

        if isinstance(result := self._annual_close_detail(identifier), FailResult):
            return api_response(result)

        try:
            archive = export_report(detail := result.result, wide=wide)
        except InputError as e:
            return api_response(FailResult(
                str(e), HTTPStatus.BAD_REQUEST, FailureCause.INVALID_INPUT,
            ))

        return Response(
            archive,
            mimetype='application/zip',
            headers={
                'Content-Disposition': (
                    f'attachment; filename=rotki_annual_close_{detail["year"]}_{identifier}.zip'
                ),
                'Cache-Control': 'no-store',
            },
        )

    @accounting_update_required('Realized PnL from history events is disabled', response=True)
    def get_realized_pnl(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            group_by: RealizedPnlGroupBy | None,
    ) -> Response:
        return api_response(OkResult(query_realized_pnl(
            database=self.rotkehlchen.data.db,
            filter_query=filter_query,
            group_by=group_by,
        )))

    @accounting_update_required(
        'PnL report summary from history events is disabled',
        response=True,
    )
    def get_pnl_report_summary(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
    ) -> Response:
        return api_response(OkResult(query_pnl_report_summary(
            database=self.rotkehlchen.data.db,
            filter_query=filter_query,
        )))

    @staticmethod
    def _send_temp_export_file(
            path: Path,
            mimetype: str,
            download_name: str,
    ) -> Response:
        try:
            response = send_file(
                path_or_file=path,
                mimetype=mimetype,
                as_attachment=True,
                download_name=download_name,
            )
        except FileNotFoundError:
            return api_response(FailResult(
                'No file was found',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))
        except Exception:
            with suppress(OSError):
                path.unlink(missing_ok=True)
                path.parent.rmdir()
            raise
        return register_post_download_cleanup(response, path)

    @accounting_update_required(
        'PnL report export from history events is disabled',
        response=True,
    )
    def export_pnl_report(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            files: set[PnlExportFile],
            directory_path: Path | None,
    ) -> Response:
        try:
            export_result = run_pnl_report_export(
                database=self.rotkehlchen.data.db,
                filter_query=filter_query,
                files=files,
                directory_path=directory_path,
            )
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.BAD_REQUEST,
                FailureCause.INVALID_INPUT,
            ))
        except StaleCostBasisError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            ))
        except CSVWriteError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.LOCAL_DB,
            ))

        if directory_path is not None:
            return api_response(OkResult({
                'files': [str(path) for path in export_result.paths],
            }))

        assert export_result.download_path is not None
        return self._send_temp_export_file(
            path=export_result.download_path,
            mimetype=export_result.mimetype,
            download_name=export_result.download_name,
        )

    @accounting_update_required('Cost basis of history events is disabled', response=True)
    def get_events_cost_basis(self, event_identifiers: list[int]) -> Response:
        return api_response(OkResult(query_events_cost_basis(
            database=self.rotkehlchen.data.db,
            event_identifiers=event_identifiers,
        )))

    @async_api_call()
    def add_transaction_by_reference(
            self,
            blockchain: CHAINS_WITH_TRANSACTIONS_TYPE,
            tx_ref: EVMTxHash | Signature,
            associated_address: ChecksumEvmAddress | SolanaAddress,
    ) -> ApiResult:
        return self.transactions_service.add_transaction_by_reference(
            blockchain=blockchain,
            tx_ref=tx_ref,
            associated_address=associated_address,
        )

    @async_api_call()
    def get_binance_savings_history(
            self,
            only_cache: bool,
            location: LocationIdentifier,
            query_filter: HistoryEventFilterQuery,
            value_filter: HistoryEventFilterQuery,
    ) -> ApiResult:
        """Returns a summary of Binance savings events that match the filter provided."""
        return self.history_service.get_binance_savings_history(
            only_cache=only_cache,
            location=location,
            query_filter=query_filter,
            value_filter=value_filter,
        )

    def get_all_evm_chains(self) -> Response:
        """Returns a list of all EVM chain ids."""
        result = []
        for chain in ChainID:
            name, label = chain.name_and_label()
            result.append({'id': chain.value, 'name': name, 'label': label})
        return api_response(OkResult(result))

    def get_ens_avatar(self, ens_name: str, match_header: str | None) -> Response:
        return self.assets_service.get_ens_avatar(ens_name=ens_name, match_header=match_header)

    def get_nft_image(self, file_name: str, match_header: str | None) -> Response:
        return self.assets_service.get_nft_image(file_name=file_name, match_header=match_header)

    def clear_icons_cache(self, icons: list[AssetWithNameAndType] | None) -> Response:
        response_data = self.assets_service.clear_icons_cache(icons)
        return api_response(response_data)

    def clear_avatars_cache(self, avatars: list[str] | None) -> Response:
        response_data = self.assets_service.clear_avatars_cache(avatars)
        return api_response(response_data)

    def get_types_mappings(self) -> Response:
        response_data = self.assets_service.get_types_mappings()
        return api_response(response_data)

    def get_counterparties_details(self) -> Response:
        response_data = self.assets_service.get_counterparties_details()
        return api_response(response_data)

    @async_api_call()
    def refresh_protocol_data(self, cache_protocol: ProtocolsWithCache) -> ApiResult:
        return self.assets_service.refresh_protocol_data(cache_protocol)

    def get_airdrops_metadata(self) -> Response:
        response_data = self.assets_service.get_airdrops_metadata()
        return api_response(response_data)

    def get_defi_metadata(self) -> Response:
        response_data = self.assets_service.get_defi_metadata()
        return api_response(response_data)

    def get_skipped_external_events_summary(self) -> Response:
        summary = get_skipped_external_events_summary(self.rotkehlchen)
        return api_response(OkResult(summary))

    def export_skipped_external_events(self, directory_path: Path | None) -> Response:
        try:
            exportpath = export_skipped_external_events(
                rotki=self.rotkehlchen,
                directory=directory_path,
            )
        except (CSVWriteError, PermissionError) as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.LOCAL_DB))

        if directory_path is None:
            return self._send_temp_export_file(
                path=exportpath,
                mimetype='text/csv',
                download_name=FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV,
            )
        else:
            return api_response(OkResult(True))

    def reprocess_skipped_external_events(self) -> Response:
        total, successful = reprocess_skipped_external_events(self.rotkehlchen)
        return api_response(OkResult({'total': total, 'successful': successful}))

    @async_api_call()
    def export_history_events(
            self,
            filter_query: HistoryBaseEntryFilterQuery,
            directory_path: Path | None,
            match_exact_events: bool,
    ) -> ApiResult | Response:
        """Export history events data to a CSV file."""
        return self.history_service.export_history_events(
            filter_query=filter_query,
            directory_path=directory_path,
            match_exact_events=match_exact_events,
        )

    def download_history_events_csv(self, file_path: str) -> Response:
        """Download history events data CSV file."""
        return self.history_service.download_history_events_csv(file_path)

    @accounting_update_required('Liquidity pools are disabled', response=True)
    def get_liquidity_pools(self, chain_id: ChainID | None) -> Response:
        pools = DBLiquidityPools(self.rotkehlchen.data.db).get_pools(chain_id=chain_id)
        return api_response(OkResult([pool.serialize() for pool in pools]))

    @accounting_update_required('Liquidity pools are disabled', response=True)
    def add_liquidity_pool(
            self,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
            label: str | None,
            lp_token_address: ChecksumEvmAddress | None = None,
    ) -> Response:
        try:
            pool = DBLiquidityPools(self.rotkehlchen.data.db).add_pool(
                chain_id=chain_id,
                address=address,
                label=label,
                lp_token_address=lp_token_address,
            )
        except InputError as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.CONFLICT))

        return api_response(OkResult(pool.serialize()))

    @accounting_update_required('Liquidity pools are disabled', response=True)
    def remove_liquidity_pool(self, chain_id: ChainID, address: ChecksumEvmAddress) -> Response:
        try:
            DBLiquidityPools(self.rotkehlchen.data.db).remove_pool(chain_id, address)
        except InputError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))

        return api_response(OkResult(True))

    def add_accounting_rule(
            self,
            event_ids: list[int] | None,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
    ) -> Response:
        response_data = self.accounting_service.add_accounting_rule(
            event_ids=event_ids,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=counterparty,
            rule=rule,
            links=links,
        )
        return api_response(response_data)

    def update_accounting_rule(
            self,
            event_ids: list[int] | None,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
            identifier: int,
    ) -> Response:
        response_data = self.accounting_service.update_accounting_rule(
            event_ids=event_ids,
            event_type=event_type,
            event_subtype=event_subtype,
            counterparty=counterparty,
            rule=rule,
            links=links,
            identifier=identifier,
        )
        return api_response(response_data)

    def delete_accounting_rule(self, rule_id: int) -> Response:
        response_data = self.accounting_service.delete_accounting_rule(rule_id)
        return api_response(response_data)

    def query_accounting_rules(self, filter_query: AccountingRulesFilterQuery) -> Response:
        response_data = self.accounting_service.query_accounting_rules(filter_query)
        return api_response(response_data)

    def linkable_accounting_properties(self) -> Response:
        response_data = self.accounting_service.linkable_accounting_properties()
        return api_response(response_data)

    def solve_multiple_accounting_rule_conflicts(
            self,
            conflicts: list[tuple[int, Literal['remote', 'local']]],
            solve_all_using: Literal['remote', 'local'] | None,
    ) -> Response:
        response_data = self.accounting_service.solve_multiple_accounting_rule_conflicts(
            conflicts=conflicts,
            solve_all_using=solve_all_using,
        )
        return api_response(response_data)

    def list_accounting_rules_conflicts(self, filter_query: DBFilterQuery) -> Response:
        response_data = self.accounting_service.list_accounting_rules_conflicts(filter_query)
        return api_response(response_data)

    def add_to_spam_assets_false_positive(self, token: EvmToken | SolanaToken) -> Response:
        response_data = self.assets_service.add_to_spam_assets_false_positive(token)
        return api_response(response_data)

    def remove_from_spam_assets_false_positives(self, token: EvmToken | SolanaToken) -> Response:
        response_data = self.assets_service.remove_from_spam_assets_false_positives(token)
        return api_response(response_data)

    def get_spam_assets_false_positives(self) -> Response:
        response_data = self.assets_service.get_spam_assets_false_positives()
        return api_response(response_data)

    def add_tokens_to_spam(self, tokens: list[EvmToken | SolanaToken]) -> Response:
        response_data = self.assets_service.add_tokens_to_spam(tokens)
        return api_response(response_data)

    def remove_token_from_spam(self, token: EvmToken | SolanaToken) -> Response:
        response_data = self.assets_service.remove_token_from_spam(token)
        return api_response(response_data)

    def create_calendar_entry(self, calendar: CalendarEntry) -> Response:
        response_data = self.integrations_service.create_calendar_entry(calendar)
        return api_response(response_data)

    def delete_calendar_entry(self, identifier: int) -> Response:
        response_data = self.integrations_service.delete_calendar_entry(identifier)
        return api_response(response_data)

    def query_calendar(self, filter_query: CalendarFilterQuery) -> Response:
        response_data = self.integrations_service.query_calendar(filter_query)
        return api_response(response_data)

    def update_calendar_entry(self, calendar: CalendarEntry) -> Response:
        response_data = self.integrations_service.update_calendar_entry(calendar)
        return api_response(response_data)

    def create_calendar_reminder(self, reminders: list[ReminderEntry]) -> Response:
        response_data = self.integrations_service.create_calendar_reminder(reminders)
        return api_response(response_data)

    def delete_reminder_entry(self, identifier: int) -> Response:
        response_data = self.integrations_service.delete_reminder_entry(identifier)
        return api_response(response_data)

    def update_reminder_entry(self, reminder: ReminderEntry) -> Response:
        response_data = self.integrations_service.update_reminder_entry(reminder)
        return api_response(response_data)

    def query_reminders(self, event_id: int) -> Response:
        response_data = self.integrations_service.query_reminders(event_id)
        return api_response(response_data)

    def get_google_calendar_status(self) -> Response:
        response_data = self.integrations_service.get_google_calendar_status()
        return api_response(response_data)

    def sync_google_calendar(self) -> Response:
        response_data = self.integrations_service.sync_google_calendar()
        return api_response(response_data)

    def disconnect_google_calendar(self) -> Response:
        response_data = self.integrations_service.disconnect_google_calendar()
        return api_response(response_data)

    def complete_google_calendar_oauth(self, access_token: str, refresh_token: str) -> Response:
        response_data = self.integrations_service.complete_google_calendar_oauth(
            access_token=access_token,
            refresh_token=refresh_token,
        )
        return api_response(response_data)

    def get_monerium_status(self) -> Response:
        response_data = self.integrations_service.get_monerium_status()
        return api_response(response_data)

    def complete_monerium_oauth(self, access_token: str, refresh_token: str, expires_in: int) -> Response:  # noqa: E501
        response_data = self.integrations_service.complete_monerium_oauth(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
        )
        return api_response(response_data)

    def disconnect_monerium(self) -> Response:
        response_data = self.integrations_service.disconnect_monerium()
        return api_response(response_data)

    def query_wrap_stats(self, from_ts: Timestamp, to_ts: Timestamp) -> Response:
        """Query starts in the time range selected.
        This endpoint is temporary and will be removed.
        """
        db = DBHistoryEvents(self.rotkehlchen.data.db)
        stats = db.query_wrap_stats(from_ts=from_ts, to_ts=to_ts)
        score = calculate_wrap_score(
            num_of_trades=sum(stats['trades_by_exchange'].values()),
            num_of_transactions=sum(stats['transactions_per_chain'].values()),
            num_of_chains=len(stats['transactions_per_chain']),
            eth_spent_on_gas=FVal(stats['eth_on_gas']),
            gnosis_user=len(stats['gnosis_max_payments_by_currency']) > 0,
        )
        stats['score'] = score
        return api_response(OkResult(stats))

    @staticmethod
    def _serialize_data_issue(
            issue: DataIssue,
            cost_basis_context: MissingCostBasisContext | None = None,
            price_impact: MissingPriceImpact | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            'id': issue.id,
            'kind': issue.kind,
            'location': LocationIdentifier(issue.location),
            'location_label': issue.location_label or None,
            'protocol': issue.protocol or None,
            'asset': issue.asset or None,
            'event_identifier': issue.event_identifier,
            'group_identifier': issue.group_identifier,
            'ts_start': issue.ts_start,
            'ts_end': issue.ts_end,
            'severity': issue.severity,
            'state': issue.state,
            'auto_remediation_attempts': issue.auto_remediation_attempts,
            'payload': issue.payload,
            'suggested_actions': build_suggested_actions(
                issue=issue,
                cost_basis_context=cost_basis_context,
            ),
            'created_at': issue.created_at,
            'resolved_at': issue.resolved_at,
        }
        if cost_basis_context is not None:
            result['missing_cost_basis_context'] = cost_basis_context
        if issue.price_asset is not None:
            result['price_asset'] = issue.price_asset
        if price_impact is not None:
            result['missing_price_impact'] = price_impact
        return result

    @accounting_update_required('Data issues are disabled', response=True)
    def get_data_issues(
            self,
            filter_query: DataIssuesFilterQuery,
            pnl_report_filter: HistoryEventFilterQuery | None = None,
    ) -> Response:
        database = self.rotkehlchen.data.db
        manager = DataIssuesManager(database)
        result: dict[str, Any] = {'entries_limit': -1}
        impacts: dict[int, MissingPriceImpact] = {}
        cost_basis_contexts: dict[int, MissingCostBasisContext] = {}
        cost_basis_summary: MissingCostBasisSummary | None = None
        wants_cost_basis_summary = (
            filter_query.filters_only_kind(IssueKind.MISSING_COST_BASIS) and
            filter_query.filters_only_states(OPEN_ISSUE_STATES)
        )
        with database.conn.read_snapshot_ctx() as cursor:
            if pnl_report_filter is not None:
                dependencies = PnlPriceDependencies()
                effective_query = filter_query.with_issue_ids(query_pnl_report_open_issue_ids(
                    database=database,
                    filter_query=pnl_report_filter,
                    cursor=cursor,
                    price_dependencies=dependencies,
                    trace_price_impact=filter_query.allows_kind(IssueKind.MISSING_PRICE),
                ))
                entries, entries_found, impacts = manager.list_report_issues(
                    dependencies=dependencies,
                    cursor=cursor,
                    query=effective_query,
                )
                result['num_unpriced_events'] = len(dependencies.unpriced_event_ids)
            else:
                effective_query = filter_query
                entries = manager.list_issues(effective_query, cursor=cursor)
                entries_found = manager.count_issues(effective_query, cursor=cursor)

            precomputed_bucket_contexts = None
            if wants_cost_basis_summary:
                cost_basis_summary, precomputed_bucket_contexts = get_missing_cost_basis_summary(
                    cursor=cursor,
                    query=effective_query,
                )
            cost_basis_contexts = get_missing_cost_basis_contexts_for_issues(
                cursor=cursor,
                issues=entries,
                precomputed=precomputed_bucket_contexts,
            )
            if (tasks := self.rotkehlchen.task_manager) is not None:
                tasks.balance_investigations.hide_stale_results(
                    cursor, entries, cost_basis_contexts,
                )

        result['entries_found'] = entries_found
        if cost_basis_summary is not None:
            result['missing_cost_basis_summary'] = cost_basis_summary
        result['entries'] = [
            self._serialize_data_issue(
                issue=issue,
                price_impact=impacts.get(issue.id),
                cost_basis_context=cost_basis_contexts.get(issue.id),
            ) for issue in entries
        ]
        return api_response(OkResult(result))

    @accounting_update_required('Data issues are disabled', response=True)
    def get_data_issue(self, issue_id: int) -> Response:
        database = self.rotkehlchen.data.db
        manager = DataIssuesManager(database)
        try:
            with database.conn.read_snapshot_ctx() as cursor:
                issue = manager.get_issue(issue_id, cursor=cursor)
                contexts = get_missing_cost_basis_contexts_for_issues(cursor, (issue,))
                if (tasks := self.rotkehlchen.task_manager) is not None:
                    tasks.balance_investigations.hide_stale_results(cursor, (issue,), contexts)
                cost_basis_context = contexts.get(issue.id)
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))

        return api_response(OkResult(self._serialize_data_issue(
            issue=issue,
            cost_basis_context=cost_basis_context,
        )))

    @accounting_update_required('Data issues are disabled', response=True)
    def dismiss_data_issue(self, issue_id: int) -> Response:
        try:
            DataIssuesManager(self.rotkehlchen.data.db).dismiss(issue_id)
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))

        return self.get_data_issue(issue_id)

    @accounting_update_required('Data issues are disabled', response=True)
    def resolve_data_issue_manually(
            self,
            issue_id: int,
            note: str | None = None,
            disposition: str | None = None,
    ) -> Response:
        try:
            DataIssuesManager(self.rotkehlchen.data.db).resolve_manually(
                issue_id=issue_id, note=note, disposition=disposition,
            )
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))

        return self.get_data_issue(issue_id)

    @accounting_update_required('Data issues are disabled', response=True)
    def reopen_data_issue(self, issue_id: int) -> Response:
        database = self.rotkehlchen.data.db
        try:
            DataIssuesManager(database).reopen(issue_id)
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))

        return self.get_data_issue(issue_id)

    @accounting_update_required('Data issues are disabled', response=True)
    def retry_data_issue_auto_remediation(self, issue_id: int) -> Response:
        if (task_manager := self.rotkehlchen.task_manager) is None:
            return api_response(FailResult(
                'Cannot retry auto-remediation while logging out',
                HTTPStatus.CONFLICT,
                FailureCause.CONFLICT,
            ))

        issues_manager = DataIssuesManager(self.rotkehlchen.data.db)
        try:
            issue, should_schedule = issues_manager.retry_auto_remediation(issue_id)
            if should_schedule and task_manager.retry_data_issue_auto_remediation(
                issue_id=issue.id,
                from_ts=TimestampMS(issue.ts_start),
                kind=issue.kind,
            ) is False:
                issues_manager.update_state(
                    issue_id=issue.id,
                    state=IssueState.UNRESOLVED,
                    expected_state=IssueState.AUTO_REMEDIATING,
                    attempt=make_auto_remediation_attempt(
                        success=False,
                        reason='processing_already_running',
                    ),
                )
                return api_response(FailResult(
                    'Historical balance processing is already running',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                ))
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))

        return api_response(OkResult(self._serialize_data_issue(issue)))

    @staticmethod
    def _serialize_reconciliation_bucket(bucket: ReconciliationBucket) -> dict[str, Any]:
        return {
            'protocol': bucket.protocol,
            'asset': bucket.asset,
            'status': bucket.status.value,
            'reasons': [reason.value for reason in bucket.reasons],
            'derived_balance': None if bucket.derived_balance is None else str(bucket.derived_balance),  # noqa: E501
            'observed_balance': None if bucket.observed_balance is None else str(bucket.observed_balance),  # noqa: E501
            'observed_at': None if bucket.observed_at is None else int(bucket.observed_at),
            'last_event_ts': None if bucket.last_event_ts is None else int(bucket.last_event_ts),
            'issue_id': bucket.issue_id,
            'issue_kind': None if bucket.issue_kind is None else bucket.issue_kind.value,
            'check': None if bucket.check is None else {
                'derived_balance': str(bucket.check.derived_balance),
                'observed_balance': str(bucket.check.observed_balance),
                'observed_at': int(bucket.check.observed_at),
                'compared_at': int(bucket.check.compared_at),
                'delta': str(bucket.delta),
            },
            'stop': None if bucket.stop is None else {
                'event_identifier': bucket.stop.event_identifier,
                'event_timestamp': int(bucket.stop.event_timestamp),
                'derived_balance_before_event': str(bucket.stop.derived_balance_before_event),
                'negative_amount': str(bucket.stop.negative_amount),
                'group_identifier': bucket.stop.group_identifier,
            },
        }

    @accounting_update_required('Data issues are disabled', response=True)
    def get_accounting_health(self) -> Response:
        return api_response(OkResult(get_accounting_health(
            database=self.rotkehlchen.data.db,
            processing_active=(
                task_manager.is_historical_balance_processing_active()
                if (task_manager := self.rotkehlchen.task_manager) is not None else
                self.rotkehlchen.history_processing_coordinator.is_history_fetching()
            ),
        )))

    @accounting_update_required('Data issues are disabled', response=True)
    def get_data_issues_diagnosis(
            self,
            filter_query: DataIssuesFilterQuery,
            pnl_report_filter: HistoryEventFilterQuery | None = None,
    ) -> Response:
        return api_response(OkResult(list_data_issues_diagnosis(
            database=self.rotkehlchen.data.db,
            filter_query=filter_query,
            pnl_report_filter=pnl_report_filter,
        )))

    @accounting_update_required('Data issues are disabled', response=True)
    def explain_data_issue(self, issue_id: int) -> Response:
        try:
            result = explain_data_issue(database=self.rotkehlchen.data.db, issue_id=issue_id)
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))

        return api_response(OkResult(result))

    @accounting_update_required('Data issues are disabled', response=True)
    def trace_bucket(
            self,
            location: LocationIdentifier,
            location_label: str | None,
            protocol: str | None,
            asset: str,
            from_ts: TimestampMS | None,
            limit: int,
            offset: int | None,
    ) -> Response:
        return api_response(OkResult(trace_bucket(
            database=self.rotkehlchen.data.db,
            bucket=make_bucket(
                location=location,
                location_label=location_label,
                protocol=protocol,
                asset=asset,
            ),
            from_ts=from_ts,
            limit=limit,
            offset=offset,
        )))

    @accounting_update_required('Data issues are disabled', response=True)
    def inspect_transaction(self, group_identifier: str) -> Response:
        if (result := inspect_transaction(
            database=self.rotkehlchen.data.db,
            group_identifier=group_identifier,
        )) is None:
            return api_response(FailResult(
                'No events found for the given group identifier',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))

        return api_response(OkResult(result))

    @accounting_update_required('Data issues are disabled', response=True)
    def explain_bridge_match(self, event_identifier: int) -> Response:
        if (result := explain_bridge_match(
            database=self.rotkehlchen.data.db,
            event_identifier=event_identifier,
        )) is None:
            return api_response(FailResult(
                f'Event {event_identifier} does not exist or is not a bridge leg',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))

        return api_response(OkResult(result))

    @accounting_update_required('Data issues are disabled', response=True)
    def explain_exchange_transfer_match(self, event_identifier: int) -> Response:
        if (result := explain_exchange_transfer_match(
            database=self.rotkehlchen.data.db,
            event_identifier=event_identifier,
        )) is None:
            return api_response(FailResult(
                f'Event {event_identifier} does not exist or is not an exchange transfer',
                HTTPStatus.NOT_FOUND,
                FailureCause.NOT_FOUND,
            ))

        return api_response(OkResult(result))

    @staticmethod
    def _remediation_failure(error: RemediationError | NotFoundError) -> FailResult:
        if isinstance(error, NotFoundError):
            return FailResult(str(error), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)
        return FailResult(
            str(error),
            HTTPStatus.CONFLICT,
            FailureCause.CONFLICT,
            result={'code': error.code},
        )

    @async_api_call()
    @accounting_update_required('Data issues are disabled')
    def create_remediation_plan(
            self,
            kind: PlanKind,
            group_identifiers: list[str] | None,
            replace_customized: bool,
            bridge_event_identifier: int | None,
            matched_event_identifier: int | None,
    ) -> ApiResult:
        try:
            if kind == PlanKind.REDECODE:
                assert group_identifiers is not None  # checked by the schema
                plan = preview_redecode(
                    database=self.rotkehlchen.data.db,
                    chains_aggregator=self.rotkehlchen.chains_aggregator,
                    group_identifiers=group_identifiers,
                    replace_customized=replace_customized,
                )
            else:
                assert bridge_event_identifier is not None  # checked by the schema
                assert matched_event_identifier is not None
                plan = preview_bridge_link(
                    database=self.rotkehlchen.data.db,
                    bridge_event_identifier=bridge_event_identifier,
                    matched_event_identifier=matched_event_identifier,
                )
        except RemediationError as e:
            return self._remediation_failure(e)

        return OkResult(plan)

    @accounting_update_required('Data issues are disabled', response=True)
    def get_remediation_plan(self, plan_id: str) -> Response:
        try:
            result = get_remediation_plan(database=self.rotkehlchen.data.db, plan_id=plan_id)
        except NotFoundError as e:
            return api_response(self._remediation_failure(e))

        return api_response(OkResult(result))

    @async_api_call()
    @accounting_update_required('Data issues are disabled')
    def apply_remediation_plan(
            self,
            plan_id: str,
            approval_method: str,
            approved_at: Timestamp,
    ) -> ApiResult:
        try:
            result = apply_remediation_plan(
                database=self.rotkehlchen.data.db,
                chains_aggregator=self.rotkehlchen.chains_aggregator,
                plan_id=plan_id,
                approval_method=approval_method,
                approved_at=approved_at,
            )
        except (RemediationError, NotFoundError) as e:
            return self._remediation_failure(e)

        return OkResult(result)

    @accounting_update_required('Data issues are disabled', response=True)
    def reject_remediation_plan(self, plan_id: str, reason: str) -> Response:
        try:
            result = reject_remediation_plan(
                database=self.rotkehlchen.data.db,
                plan_id=plan_id,
                reason=reason,
            )
        except (RemediationError, NotFoundError) as e:
            return api_response(self._remediation_failure(e))

        return api_response(OkResult(result))

    @accounting_update_required('Data issues are disabled', response=True)
    def verify_remediation_plan(self, plan_id: str) -> Response:
        try:
            result = verify_remediation_plan(database=self.rotkehlchen.data.db, plan_id=plan_id)
        except NotFoundError as e:
            return api_response(self._remediation_failure(e))

        return api_response(OkResult(result))

    def _serialize_reconciliation_report(self, report: ReconciliationReport) -> dict[str, Any]:
        accounts = []
        for account in report.accounts:
            serialized: dict[str, Any] = {
                'location': LocationIdentifier(account.location),
                'location_label': account.location_label,
                'is_exchange': account.is_exchange,
                'counts': {status.value: count for status, count in account.counts.items()},
                'last_compared_at': (
                    None if account.last_compared_at is None else int(account.last_compared_at)
                ),
                'last_event_ts': (
                    None if account.last_event_ts is None else int(account.last_event_ts)
                ),
                'history_synced_to': (
                    None if account.history_synced_to is None else int(account.history_synced_to)
                ),
            }
            if report.scoped is True:
                serialized['buckets'] = [
                    self._serialize_reconciliation_bucket(bucket) for bucket in account.buckets
                ]
                serialized['pagination'] = {
                    'limit': report.limit,
                    'offset': report.offset,
                    'total': report.entries_found,
                }
            accounts.append(serialized)

        return {
            'stale': report.stale,
            'processing': report.processing,
            'check_blocker': report.check_blocker,
            'pending_reasons': [reason.value for reason in report.pending_reasons],
            'recovery': [{
                'chain': target.chain,
                'decode': target.decode,
                'refresh': target.refresh,
                'detect_addresses': list(target.detect_addresses),
            } for target in report.recovery],
            'totals': {status.value: count for status, count in report.totals.items()},
            'buckets_total': sum(report.totals.values()),
            'accounts': accounts,
        }

    @accounting_update_required('Historical balance reconciliation is disabled', response=True)
    def get_historical_balance_reconciliation(
            self,
            location: str | None,
            location_label: str | None,
            asset: str | None,
            statuses: list[BucketStatus] | None,
            limit: int,
            offset: int,
    ) -> Response:
        report = get_reconciliation_report(
            database=self.rotkehlchen.data.db,
            location=location,
            location_label=location_label,
            asset=asset,
            statuses=statuses,
            limit=limit,
            offset=offset,
            processing_active=(
                task_manager.is_current_balance_detection_blocked()
                if (task_manager := self.rotkehlchen.task_manager) is not None else
                self.rotkehlchen.history_processing_coordinator.is_history_fetching()
            ),
        )
        return api_response(OkResult(self._serialize_reconciliation_report(report)))

    @staticmethod
    def _is_liability_asset(asset: Asset) -> bool:
        try:
            return asset.is_evm_token() and asset.resolve_to_evm_token().is_liability()
        except (UnknownAsset, WrongAssetType):
            return False

    @async_api_call()
    @accounting_update_required('Historical balances are disabled')
    def get_historical_balance(
            self,
            filter_query: HistoricalBalancesFilterQuery,
            group_by_account: bool = False,
    ) -> ApiResult:
        """Query historical balances for all assets at a given timestamp
        by processing historical events
        """
        db = self.rotkehlchen.data.db
        with db.conn.read_snapshot_ctx() as cursor:
            stale_from = db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            )
            processing_required, balances = HistoricalBalancesManager(db).get_balances(
                filter_query=filter_query,
                group_by_account=group_by_account,
            )
        stale = stale_from is not None and int(stale_from) <= ts_sec_to_ms(filter_query.to_ts)
        result: dict[str, Any] = PreSerializedDict({
            'processing_required': processing_required,
            'stale': stale,
        })
        if balances is None:
            if group_by_account is True and processing_required is False and stale is False:
                return FailResult(
                    'No historical data found',
                    HTTPStatus.NOT_FOUND,
                    FailureCause.NOT_FOUND,
                )
        elif group_by_account is True:
            result['entries'] = [
                {
                    'location': entry.location,
                    'location_label': entry.location_label,
                    'protocol': entry.protocol,
                    'asset': entry.asset.identifier,
                    'amount': str(entry.amount),
                    'is_liability': self._is_liability_asset(entry.asset),
                }
                for entry in balances
                if isinstance(entry, HistoricalBalanceEntry)
            ]
        elif isinstance(balances, dict):
            result['entries'] = {
                asset.identifier: str(amount)
                for asset, amount in balances.items()
            }

        return OkResult(result)

    @async_api_call()
    @accounting_update_required('Historical balance series is disabled')
    def get_historical_balance_series(
            self,
            filter_query: HistoricalBalancesFilterQuery,
    ) -> ApiResult:
        processing_required, entries = HistoricalBalancesManager(
            self.rotkehlchen.data.db,
        ).get_balance_series(filter_query=filter_query)

        result: dict[str, Any] = PreSerializedDict({'processing_required': processing_required})
        if entries is None:
            if processing_required is False:
                return FailResult(
                    'No historical data found',
                    HTTPStatus.NOT_FOUND,
                    FailureCause.NOT_FOUND,
                )
        else:
            result['entries'] = [
                {
                    'location': entry.location,
                    'location_label': entry.location_label,
                    'protocol': entry.protocol,
                    'asset': entry.asset.identifier,
                    'times': [int(timestamp) for timestamp in entry.times],
                    'values': [str(value) for value in entry.values],
                }
                for entry in entries
            ]

        return OkResult(result)

    @accounting_update_required('Historical balance assets are disabled', response=True)
    def get_historical_balance_assets(
            self,
            filter_query: HistoricalBalancesFilterQuery,
            include_ignored: bool,
    ) -> Response:
        processing_required, assets = HistoricalBalancesManager(
            self.rotkehlchen.data.db,
        ).get_held_assets(filter_query=filter_query, include_ignored=include_ignored)
        return api_response(OkResult({
            'processing_required': processing_required,
            'entries': assets,
        }))

    @async_api_call()
    @accounting_update_required('Historical balances at events is disabled')
    def get_historical_balances_at_events(self, event_identifiers: list[int]) -> ApiResult:
        try:
            processing, balances, stops = HistoricalBalancesManager(
                self.rotkehlchen.data.db,
            ).get_balances_at_events(event_identifiers)
        except NotFoundError as e:
            return FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND)

        return OkResult(PreSerializedDict({
            'entries': {
                str(identifier): {
                    'processing_required': identifier in processing,
                    'buckets': [{
                        'location': bucket.location,
                        'protocol': bucket.protocol,
                        'balance': str(bucket.amount),
                    } for bucket in buckets],
                    'stop': None if (stop := stops.get(identifier)) is None else {
                        'event_identifier': stop.event_identifier,
                        'group_identifier': stop.group_identifier,
                        'issue_id': stop.issue_id,
                        'issue_kind': stop.issue_kind.value,
                    },
                } for identifier, buckets in balances.items()
            },
        }))

    def get_historical_asset_amounts(
            self,
            asset: Asset | None,
            collection_id: int | None,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        """Return graph balances by calculating them from history events on demand.

        Keep this legacy graph endpoint outside the accounting-update feature flag.
        Its event-metrics replacement depends on background processing that remains
        experimental, whereas the frontend still exposes this historical source.
        """
        assets: tuple[Asset, ...]
        try:
            if asset is not None:
                assets = (asset,)
            else:  # collection_id is present due to validation.
                with GlobalDBHandler().conn.read_ctx() as cursor:
                    cursor.execute(
                        'SELECT asset FROM multiasset_mappings WHERE collection_id=?',
                        (collection_id,),
                    )
                    assets = tuple(Asset(row[0]) for row in cursor)

            balances, last_group_identifier = HistoricalBalancesManager(
                self.rotkehlchen.data.db,
            ).get_assets_amounts(
                assets=assets,
                from_ts=from_timestamp,
                to_ts=to_timestamp,
            )
        except DeserializationError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.INTERNAL_SERVER_ERROR,
                FailureCause.LOCAL_DB,
            ))
        except NotFoundError as e:
            return api_response(FailResult(str(e), HTTPStatus.NOT_FOUND, FailureCause.NOT_FOUND))

        result: dict[str, Any] = PreSerializedDict({
            'times': list(balances),
            'values': [str(x) for x in balances.values()],
        })
        if last_group_identifier is not None:
            result['last_group_identifier'] = list(last_group_identifier)

        return api_response(OkResult(result))

    @accounting_update_required('Historical balance processing is disabled')
    def _trigger_historical_balance_processing(self) -> ApiResult:
        return OkResult(
            # task_manager is None if logout races us
            (task_manager := self.rotkehlchen.task_manager) is not None and
            task_manager.trigger_historical_balance_processing(),
        )

    @accounting_update_required('Cost basis reprocessing is disabled')
    def _trigger_cost_basis_reprocessing(self) -> ApiResult:
        return OkResult(
            # task_manager is None if logout races us
            (task_manager := self.rotkehlchen.task_manager) is not None and
            task_manager.trigger_cost_basis_reprocessing(),
        )

    @accounting_update_required('Liquidity pool profit processing is disabled')
    def _trigger_liquidity_pool_profit_processing(
            self,
            protocol: str | None,
            chain_id: ChainID | None,
            pool_address: ChecksumEvmAddress | None,
    ) -> ApiResult:
        return OkResult(
            (task_manager := self.rotkehlchen.task_manager) is not None and
            task_manager.trigger_liquidity_pool_profit_processing(
                protocol=protocol,
                chain_id=chain_id,
                pool_address=pool_address,
            ),
        )

    @async_api_call()
    def trigger_task(
            self,
            task: TaskName,
            protocol: str | None = None,
            chain_id: ChainID | None = None,
            pool_address: ChecksumEvmAddress | None = None,
    ) -> ApiResult:
        """Trigger the specified async task."""
        if task == TaskName.HISTORICAL_BALANCE_PROCESSING:
            return self._trigger_historical_balance_processing()
        elif task == TaskName.COST_BASIS_REPROCESSING:
            return self._trigger_cost_basis_reprocessing()
        elif task == TaskName.LIQUIDITY_POOL_PROFIT_PROCESSING:
            return self._trigger_liquidity_pool_profit_processing(protocol, chain_id, pool_address)
        elif task == TaskName.DATA_ISSUE_REMEDIATION:
            if not __debug__ or is_accounting_update_enabled() is False:
                return FailResult(
                    'Data issue remediation is disabled',
                    HTTPStatus.NOT_FOUND,
                    FailureCause.CONFLICT,
                )
            if (
                (task_manager := self.rotkehlchen.task_manager) is None or
                task_manager.trigger_data_issue_remediation() is False
            ):
                return FailResult(
                    'Data issue remediation cannot start before historical balance '
                    'processing completes or while history work is running.',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                )
        elif task == TaskName.CURRENT_BALANCE_DETECTION:
            if is_accounting_update_enabled() is False:
                return FailResult(
                    'Current balance detection is disabled',
                    HTTPStatus.NOT_FOUND,
                    FailureCause.CONFLICT,
                )
            if (
                (task_manager := self.rotkehlchen.task_manager) is None or
                (tasks := task_manager.trigger_current_balance_detection()) is None
            ):
                return FailResult(
                    'Current balance detection cannot start before historical balance '
                    'processing completes or while history work is running.',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                )
            compared = 0
            for detection_task in tasks:  # finish before answering so the caller sees its issues
                join_forwarding_cancellation(detection_task)
                if isinstance(exception := exception_of(detection_task), TaskCancelledError):
                    return FailResult(  # e.g. preempted by a processing run
                        'Current balance detection was cancelled',
                        HTTPStatus.CONFLICT,
                        FailureCause.CANCELLED,
                    )
                if exception is not None:
                    return FailResult(
                        f'Current balance detection failed: {exception!s}',
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        FailureCause.INTERNAL,
                    )
                compared += result_of(detection_task)
            return OkResult({'compared': compared})
        else:  # task in (TaskName.ASSET_MOVEMENT_MATCHING, TaskName.BRIDGE_MATCHING)
            if has_premium_capability(
                    premium=self.rotkehlchen.premium,
                    capability_name=ASSET_MOVEMENT_MATCHING_CAPABILITY,
            ) is False:
                return FailResult(
                    'Automatic matching is not available for your current premium tier.',
                    HTTPStatus.FORBIDDEN,
                    FailureCause.FORBIDDEN,
                )

            if task == TaskName.ASSET_MOVEMENT_MATCHING:
                process_asset_movements(
                    database=self.rotkehlchen.data.db,
                    history_processing_coordinator=self.rotkehlchen.history_processing_coordinator,
                    should_auto_match=True,
                )
            else:  # task == TaskName.BRIDGE_MATCHING
                process_bridge_transactions(
                    database=self.rotkehlchen.data.db,
                    history_processing_coordinator=self.rotkehlchen.history_processing_coordinator,
                    should_auto_match=True,
                )

        return OkResult(True)

    def set_scheduler_state(self, enabled: bool) -> Response:
        """Enable or disable the periodic task scheduler.

        This should be called by the frontend once initial data loading is complete
        (transaction decoding, balances fetch, asset movement matching, historical
        balance processing). This ensures background tasks that require exclusive
        database write access (like backup sync) don't run during DB upgrades,
        migrations, and asset updates.
        """
        if (task_manager := self.rotkehlchen.task_manager) is not None:  # None if logout races us
            task_manager.should_schedule = enabled
        return api_response(OkResult({'enabled': enabled}))

    def get_historical_netvalue(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        """Gets daily asset balances within a given time range.

        The processing_required flag indicates whether unprocessed events exist.
        Balance data is None when no processed data is available in the range.
        """
        processing_required, data = HistoricalBalancesManager(
            db=self.rotkehlchen.data.db,
        ).get_historical_netvalue(
            from_ts=from_timestamp,
            to_ts=to_timestamp,
        )

        result: dict[str, Any] = PreSerializedDict({'processing_required': processing_required})
        if data is not None:
            times, balances = data
            result['times'] = times
            result['values'] = [
                {asset_id: str(amount) for asset_id, amount in day_balances.items()}
                for day_balances in balances
            ]

        return api_response(OkResult(result))

    @async_api_call()
    def get_onchain_historical_balance(
            self,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            timestamp: Timestamp,
    ) -> ApiResult:
        evm_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain_id=evm_chain)
        if not evm_manager.node_inquirer.has_archive_node():
            return FailResult(
                f'No archive node available for {evm_chain.to_name()} to query historical balance',
                HTTPStatus.CONFLICT,
                FailureCause.UNSUPPORTED,
            )

        try:
            block_number = evm_manager.node_inquirer.get_blocknumber_by_time(ts=timestamp)
        except RemoteError as e:
            return FailResult(
                f'Failed to get block number for timestamp {timestamp}: {e!s}',
                HTTPStatus.BAD_GATEWAY,
                e.cause,
            )

        try:
            if asset == evm_manager.node_inquirer.native_token:
                balance = evm_manager.node_inquirer.query_historical_native_balance(
                    address=address,
                    block_number=block_number,
                    queried_timestamp=timestamp,
                )
            else:
                balance = evm_manager.node_inquirer.query_historical_token_balance(
                    token=asset.resolve_to_evm_token(),
                    address=address,
                    block_number=block_number,
                    queried_timestamp=timestamp,
                )
        except RemoteError as e:
            return FailResult(
                f'Failed to query historical balance for {asset.identifier} at block {block_number}. '  # noqa: E501
                f'The token may not have been deployed at this block or may not support balance queries. {e!s}',  # noqa: E501
                HTTPStatus.CONFLICT,
                e.cause,
            )

        return OkResult({asset.identifier: str(balance)})

    @staticmethod
    def _archive_node_required(evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE) -> FailResult:
        return FailResult(
            f'No archive node available for {evm_chain.to_name()}. Connect an archive RPC '
            'node for this chain in rotki Settings > RPC Nodes and retry.',
            HTTPStatus.CONFLICT,
            FailureCause.UNSUPPORTED,
            result={'code': 'archive_node_required'},
        )

    @async_api_call()
    @accounting_update_required('Historical balance comparison is disabled')
    def compare_onchain_balance_changes(
            self,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            block_number: int,
    ) -> ApiResult:
        evm_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain_id=evm_chain)
        if not evm_manager.node_inquirer.has_archive_node():
            return self._archive_node_required(evm_chain)

        try:
            return OkResult(compare_onchain_balance_changes(
                database=self.rotkehlchen.data.db,
                evm_manager=evm_manager,
                address=address,
                asset=asset,
                block_number=block_number,
            ))
        except RemoteError as e:
            return FailResult(
                f'Archive balance lookup failed for {evm_chain.to_name()} at block '
                f'{block_number - 1} or {block_number}. Check archive coverage and retry.',
                HTTPStatus.CONFLICT,
                e.cause,
                result={'code': 'archive_data_unavailable'},
            )

    @async_api_call()
    @accounting_update_required('Historical balance divergence search is disabled')
    def find_onchain_historical_balance_divergence(
            self,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            tolerance: FVal,
            issue_id: int | None = None,
            from_timestamp: Timestamp | None = None,
            to_timestamp: Timestamp | None = None,
    ) -> ApiResult:
        evm_manager = self.rotkehlchen.chains_aggregator.get_evm_manager(chain_id=evm_chain)
        if not evm_manager.node_inquirer.has_archive_node():
            return self._archive_node_required(evm_chain)

        try:
            if issue_id is not None:
                if (
                    (tasks := self.rotkehlchen.task_manager) is None or
                    from_timestamp is not None or tolerance != ZERO
                ):
                    raise InputError('Issue searches use their own bounds and tolerance.')
                result = tasks.balance_investigations.search_issue(
                    issue_id, evm_chain, address, asset, to_timestamp,
                )
            else:
                result = HistoricalBalancesManager(
                    self.rotkehlchen.data.db,
                ).find_onchain_balance_divergence(
                    evm_manager=evm_manager,
                    evm_chain=evm_chain,
                    address=address,
                    asset=asset,
                    tolerance=tolerance,
                    from_timestamp=from_timestamp,
                    to_timestamp=to_timestamp,
                )
        except RemoteError as e:
            return FailResult(
                str(e), HTTPStatus.CONFLICT, e.cause, result={'code': 'archive_data_unavailable'},
            )
        except DeserializationError as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.BAD_DATA)
        except UnknownAsset as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.NOT_FOUND)
        except (InputError, WrongAssetType) as e:
            return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

        return OkResult(result.serialize())

    @async_api_call()
    def get_historical_prices_per_asset(
            self,
            asset: Asset,
            interval: int,
            to_timestamp: Timestamp,
            from_timestamp: Timestamp,
            exclude_timestamps: set[Timestamp],
            only_cache_period: int | None = None,
    ) -> ApiResult:
        prices = {}
        no_prices_ts: list[Timestamp] = []
        rate_limited_prices_ts: list[Timestamp] = []
        failed_prices_ts: list[Timestamp] = []
        with (db := self.rotkehlchen.data.db).conn.read_ctx() as cursor:
            main_currency = db.get_setting(cursor=cursor, name='main_currency')

        # Generate timestamps at regular intervals up to current time or
        # to_timestamp (whichever comes first). Skip any timestamps found in exclude_timestamps
        timestamps = [
            ts for i in range((min(ts_now(), to_timestamp) - from_timestamp) // interval + 1)
            if (ts := Timestamp(from_timestamp + (i * interval))) not in exclude_timestamps
        ]
        if only_cache_period is not None:
            # try special assets first: they use custom logic not stored in global DB
            for ts in timestamps:
                special_asset_price = PriceHistorian().get_price_for_special_asset(
                    from_asset=asset,
                    to_asset=main_currency,
                    timestamp=ts,
                    max_seconds_distance=only_cache_period,
                )
                if special_asset_price is not None:
                    prices[ts] = str(special_asset_price)

            if (missing_timestamps := [ts for ts in timestamps if ts not in prices]):
                for price_result in PriceHistorian.get_cached_prices(
                    assets_timestamp=[(asset, ts) for ts in missing_timestamps],
                    target_asset=main_currency,
                    max_seconds_distance=only_cache_period,
                ):
                    if price_result is not None:
                        prices[price_result.timestamp] = str(price_result.price)

            return OkResult({
                'prices': prices,
                'no_prices_timestamps': [ts for ts in missing_timestamps if ts not in prices],
                'rate_limited_prices_timestamps': rate_limited_prices_ts,
                'failed_prices_timestamps': failed_prices_ts,
            })

        total = len(timestamps)
        for processed_count, current_ts in enumerate(timestamps, 1):
            try:
                price = PriceHistorian.query_historical_price(
                    from_asset=asset,
                    to_asset=main_currency,
                    timestamp=current_ts,
                )
            except NoPriceForGivenTimestamp as e:
                if e.rate_limited:
                    rate_limited_prices_ts.append(current_ts)
                elif e.remote_error:  # the oracle could not be reached, so asking later may work
                    failed_prices_ts.append(current_ts)
                else:
                    no_prices_ts.append(current_ts)
            else:
                prices[current_ts] = str(price)

            if processed_count % 10 == 0:  # Send progress update every 10 price queries
                db.msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'total': total,
                        'processed': processed_count,
                        'subtype': str(ProgressUpdateSubType.HISTORICAL_PRICE_QUERY_STATUS),
                    },
                )

        return OkResult({
            'prices': prices,
            'no_prices_timestamps': no_prices_ts,
            'rate_limited_prices_timestamps': rate_limited_prices_ts,
            'failed_prices_timestamps': failed_prices_ts,
        })

    def get_refetch_status(
            self,
            chain: SupportedBlockchain,
            address: ChecksumEvmAddress,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> Response:
        return api_response(self.transactions_service.get_refetch_status(
            chain=chain,
            address=address,
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
        ))

    @async_api_call()
    def force_refetch_transactions(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            chain: CHAINS_WITH_TRANSACTION_DECODERS_TYPE,
            address: ChecksumEvmAddress | SolanaAddress | None = None,
    ) -> ApiResult:
        return self.transactions_service.force_refetch_transactions(
            from_timestamp=from_timestamp,
            to_timestamp=to_timestamp,
            chain=chain,
            address=address,
        )

    @async_api_call()
    def get_pending_internal_tx_repull_conflicts(
            self,
            filter_query: InternalTxConflictsFilterQuery,
    ) -> ApiResult:
        return self.transactions_service.get_pending_internal_tx_repull_conflicts(
            filter_query=filter_query,
        )

    @async_api_call()
    def get_pending_internal_tx_repull_conflicts_count(
            self,
    ) -> ApiResult:
        return self.transactions_service.get_pending_internal_tx_repull_conflicts_count()

    def addresses_interacted_before(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
    ) -> Response:
        response_data = self.transactions_service.addresses_interacted_before(
            from_address=from_address,
            to_address=to_address,
        )
        return api_response(response_data)

    @async_api_call()
    def prepare_token_transfer(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
            blockchain: SUPPORTED_EVM_CHAINS_TYPE,
            token: EvmToken,
            amount: FVal,
    ) -> ApiResult:
        return self.transactions_service.prepare_token_transfer(
            from_address=from_address,
            to_address=to_address,
            blockchain=blockchain,
            token=token,
            amount=amount,
        )

    @async_api_call()
    def get_gnosis_pay_safe_admin_addresses(self) -> ApiResult:
        return self.integrations_service.get_gnosis_pay_safe_admin_addresses()

    @async_api_call()
    def get_gnosis_pay_safe_migration(self) -> ApiResult:
        return self.integrations_service.get_gnosis_pay_safe_migration()

    @async_api_call()
    def fetch_gnosis_pay_nonce(self) -> ApiResult:
        return self.integrations_service.fetch_gnosis_pay_nonce()

    @async_api_call()
    def verify_gnosis_pay_siwe_signature(self, message: str, signature: str) -> ApiResult:
        return self.integrations_service.verify_gnosis_pay_siwe_signature(
            message=message,
            signature=signature,
        )

    @async_api_call()
    def prepare_native_transfer(
            self,
            from_address: ChecksumEvmAddress,
            to_address: ChecksumEvmAddress,
            chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            amount: FVal,
    ) -> ApiResult:
        return self.transactions_service.prepare_native_transfer(
            from_address=from_address,
            to_address=to_address,
            chain=chain,
            amount=amount,
        )

    @async_api_call()
    def fetch_token_balance_for_address(
            self,
            address: ChecksumEvmAddress,
            evm_chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            asset: CryptoAsset,
    ) -> ApiResult:
        return self.transactions_service.fetch_token_balance_for_address(
            address=address,
            evm_chain=evm_chain,
            asset=asset,
        )

    @async_api_call()
    def migrate_solana_token(
            self,
            old_asset: CryptoAsset,
            address: SolanaAddress,
            decimals: int,
            token_kind: SOLANA_TOKEN_KINDS_TYPE,
    ) -> ApiResult:
        """This is a temporary endpoint to correct custom user input
        solana tokens input before release 1.40.

        Creates a new solana token with the provided address and metadata,
        replaces all references in the database and cleans up the migration table if necessary.
        """
        with GlobalDBHandler().conn.read_ctx() as cursor:
            if cursor.execute(
                'SELECT COUNT(*) FROM user_added_solana_tokens WHERE identifier = ?',
                (old_asset.identifier,),
            ).fetchone()[0] == 0:
                return FailResult(
                    'Token does not exist in user_added_solana_tokens table',
                    HTTPStatus.CONFLICT,
                    FailureCause.CONFLICT,
                )
        with self.migration_lock:  # prevent race conditions when migrating last few tokens simultaneously  # noqa: E501
            try:
                GlobalDBHandler.add_asset(solana_token := SolanaToken.initialize(
                    address=address,
                    token_kind=token_kind,
                    decimals=decimals,
                    name=old_asset.name,
                    symbol=old_asset.symbol,
                    started=old_asset.started,
                    forked=old_asset.forked,
                    swapped_for=old_asset.swapped_for,
                    coingecko=old_asset.coingecko,
                    cryptocompare=old_asset.cryptocompare,
                ))
            except InputError as e:
                return FailResult(str(e), HTTPStatus.CONFLICT, FailureCause.INVALID_INPUT)

            try:
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    self.rotkehlchen.data.db.add_asset_identifiers(
                        write_cursor=write_cursor,
                        asset_identifiers=[solana_token.identifier],
                    )
                self.rotkehlchen.data.db.replace_asset_identifier(
                    source_identifier=old_asset.identifier,
                    target_asset=solana_token,
                )
            except (UnknownAsset, InputError) as e:
                # delete newly created asset from global db, safe since we just added it above
                GlobalDBHandler.delete_asset_by_identifier(solana_token.identifier)
                AssetResolver.clean_memory_cache(solana_token.identifier)
                with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                    # delete won't fail, either asset doesn't exist or has no references
                    self.rotkehlchen.data.db.delete_asset_identifier(
                        write_cursor=write_cursor,
                        asset_id=solana_token.identifier,
                    )
                return FailResult(
                    str(e),
                    HTTPStatus.CONFLICT,
                    (
                        FailureCause.NOT_FOUND if isinstance(e, UnknownAsset)
                        else FailureCause.INVALID_INPUT
                    ),
                )

            with GlobalDBHandler().conn.write_ctx() as write_cursor:
                if write_cursor.execute('SELECT COUNT(*) FROM user_added_solana_tokens').fetchone()[0] == 0:  # noqa: E501
                    write_cursor.execute('DROP TABLE user_added_solana_tokens')

        return OkResult(True)

    def get_premium_registered_devices(self) -> Response:
        """Get list of devices registered to the premium account."""
        assert self.rotkehlchen.premium is not None, 'Should not be None since we use @require_premium_user() decorator'  # noqa: E501
        try:
            result = self.rotkehlchen.premium.get_remote_devices_information()
        except RemoteError as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, e.cause))

        return api_response(OkResult(result))

    def get_premium_capabilities(self) -> Response:
        """Get capabilities for the logged-in account."""
        try:
            capabilities = (
                self.rotkehlchen.premium.get_capabilities()
                if self.rotkehlchen.premium is not None
                else get_free_capabilities()
            )
        except (PremiumAuthenticationError, RemoteError) as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                cause_of(e, FailureCause.AUTH),
            ))

        return api_response(OkResult(capabilities))

    def delete_premium_registered_device(self, device_identifier: str) -> Response:
        """Delete a device from the premium account by identifier."""
        assert self.rotkehlchen.premium is not None, 'Should not be None since we use @require_premium_user() decorator'  # noqa: E501
        try:
            self.rotkehlchen.premium.delete_device(device_identifier)
        except InputError as e:
            return api_response(FailResult(
                str(e),
                HTTPStatus.CONFLICT,
                FailureCause.INVALID_INPUT,
            ))
        except RemoteError as e:
            return api_response(FailResult(str(e), HTTPStatus.BAD_GATEWAY, e.cause))

        return api_response(OkResult(True))

    def edit_premium_registered_device(self, device_identifier: str, device_name: str) -> Response:
        """Edit a device's name in the premium account by identifier."""
        assert self.rotkehlchen.premium is not None, 'Should not be None since we use @require_premium_user() decorator'  # noqa: E501
        try:
            self.rotkehlchen.premium.edit_device(device_identifier, device_name)
        except RemoteError as e:
            return api_response(FailResult(str(e), HTTPStatus.CONFLICT, e.cause))

        return api_response(OkResult(True))

    def match_asset_movements(
            self,
            asset_movement_identifier: int,
            matched_event_identifiers: list[int],
            external: bool = False,
    ) -> Response:
        """Match an exchange asset movement to onchain event(s), resolve it as moving to/from
        an untracked address, or mark the movement as having no match if no
        matched_event_identifiers are specified.

        Resolving as external turns a withdrawal into a payment and a deposit into income,
        so the whole amount is accounted instead of only the movement's fee.
        """
        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        if len(matched_event_identifiers) == 0:
            if external:
                with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                    events = events_db.get_history_events_internal(
                        cursor=cursor,
                        filter_query=HistoryEventFilterQuery.make(
                            identifiers=[asset_movement_identifier],
                        ),
                    )

                if len(events) != 1:
                    return api_response(FailResult(
                        f'No event found in the DB for identifier {asset_movement_identifier}',
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.NOT_FOUND,
                    ))

                if not resolve_asset_movement_external(events_db=events_db, event=events[0]):
                    return api_response(FailResult(
                        f'Event with identifier {asset_movement_identifier} is not an asset movement deposit or withdrawal',  # noqa: E501
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.INVALID_INPUT,
                    ))

                return api_response(OkResult(True))

            # No matched event specified. Mark as having no match so this movement will be ignored.
            with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                cursor_result = write_cursor.execute(
                    'INSERT OR IGNORE INTO history_event_link_ignores(event_id, link_type) '
                    'VALUES(?, ?)',
                    (asset_movement_identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
                )
                if cursor_result.rowcount > 0 and (
                    ts_row := write_cursor.execute(
                        'SELECT timestamp FROM history_events WHERE identifier=?',
                        (asset_movement_identifier,),
                    ).fetchone()
                ) is not None:
                    mark_stale_from_ts(
                        write_cursor=write_cursor,
                        from_ts=ts_row[0],
                        include_balances=False,
                    )
            return api_response(OkResult(True))

        asset_movement, matched_events, fee_event = None, [], None
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            for event in events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    identifiers=[asset_movement_identifier, *matched_event_identifiers],
                ),
            ):
                if event.identifier == asset_movement_identifier:
                    asset_movement = event
                elif event.identifier in matched_event_identifiers:
                    matched_events.append(event)

            if (
                asset_movement is not None and
                len(matched_events) > 0 and
                len(fee_events := events_db.get_history_events_internal(
                    cursor=cursor,
                    filter_query=HistoryEventFilterQuery.make(
                        entry_types=IncludeExcludeFilterData(
                            values=[HistoryBaseEntryType.ASSET_MOVEMENT_EVENT],
                        ),
                        group_identifiers=[asset_movement.group_identifier],
                        event_subtypes=[HistoryEventSubType.FEE],
                    ),
                )) == 1
            ):
                fee_event = fee_events[0]  # Asset movements only support one fee

        if asset_movement is None or not isinstance(asset_movement, AssetMovement):
            error_msg = f'No asset movement event found in the DB for identifier {asset_movement_identifier}'  # noqa: E501
        elif len(matched_events) != len(matched_event_identifiers):
            error_msg = f'Some of the specified matched event identifiers {matched_event_identifiers} are missing from the DB.'  # noqa: E501
        else:  # Successfully found events for the provided ids. Update the matched events.
            # Don't allow adding any adjustment events when multi-matching since there are
            # expected to be differences between the movement amount and each individual matched
            # event's amount in that case.
            allow_adding_adjustments = len(matched_events) == 1
            for matched_event in matched_events:
                update_asset_movement_matched_event(
                    events_db=events_db,
                    asset_movement=asset_movement,
                    fee_event=fee_event,  # type: ignore[arg-type]  # Will be asset movement fee. Query is filtered by entry type above.
                    matched_event=matched_event,
                    is_deposit=asset_movement.event_subtype == HistoryEventSubType.RECEIVE,
                    allow_adding_adjustments=allow_adding_adjustments,
                )
            return api_response(OkResult(True))

        return api_response(FailResult(
            error_msg,
            HTTPStatus.BAD_REQUEST,
            FailureCause.INVALID_INPUT,
        ))

    def get_unmatched_asset_movements(self, only_ignored: bool) -> Response:
        """Get the group identifiers of unmatched asset movements.
        Gets the movements that are marked as having no match if only_ignored is True otherwise
        gets all the movements that have not been matched or ignored yet.
        """
        if only_ignored:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                movement_group_ids = [x[0] for x in cursor.execute(
                    'SELECT DISTINCT history_events.group_identifier FROM history_events '
                    'JOIN history_event_link_ignores ON '
                    'history_events.identifier=history_event_link_ignores.event_id '
                    'WHERE history_event_link_ignores.link_type=? '
                    'ORDER BY timestamp, sequence_index',
                    (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
                )]
        else:
            asset_movements, _ = get_unmatched_asset_movements(database=self.rotkehlchen.data.db)
            # convert to id list using dict.fromkeys to remove duplicates but retain original order
            movement_group_ids = list(dict.fromkeys(event.group_identifier for event in asset_movements))  # noqa: E501

        return api_response(OkResult(movement_group_ids))

    def _get_ignored_ced_group_ids(self) -> list[str]:
        """Return group identifiers that have been marked as ignored false positives."""
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            return [
                row[0]
                for row in cursor.execute(
                    'SELECT value FROM key_value_cache WHERE name LIKE ?',
                    (f'{IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX}%',),
                )
            ]

    @async_api_call()
    def get_customized_event_duplicates(self) -> ApiResult:
        """Get customized event duplicate candidates grouped by fixability."""
        auto_fix_group_ids, manual_review_group_ids, _ = find_customized_event_duplicate_groups(
            database=self.rotkehlchen.data.db,
        )
        return OkResult({
            'auto_fix_group_ids': auto_fix_group_ids,
            'manual_review_group_ids': manual_review_group_ids,
            'ignored_group_ids': self._get_ignored_ced_group_ids(),
        })

    @async_api_call()
    def fix_customized_event_duplicates(
            self,
            group_identifiers: list[str] | None,
    ) -> ApiResult:
        """Remove exact duplicate non-customized events that only differ by sequence index.

        When group_identifiers is provided, only those groups are processed.
        """
        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        auto_fix_group_ids, manual_review_group_ids, duplicate_ids = find_customized_event_duplicate_groups(  # noqa: E501
            database=self.rotkehlchen.data.db,
            group_identifiers=group_identifiers,
        )
        if not duplicate_ids:
            return OkResult({
                'removed_event_identifiers': [],
                'auto_fix_group_ids': auto_fix_group_ids,
                'manual_review_group_ids': manual_review_group_ids,
            })

        if (error := events_db.delete_history_events_by_identifier(
            identifiers=duplicate_ids,
            force_delete=False,
        )) is not None:
            return FailResult(error, HTTPStatus.CONFLICT, FailureCause.CONFLICT)

        auto_fix_group_ids, manual_review_group_ids, _ = find_customized_event_duplicate_groups(
            database=self.rotkehlchen.data.db,
        )
        return OkResult({
            'removed_event_identifiers': duplicate_ids,
            'auto_fix_group_ids': auto_fix_group_ids,
            'manual_review_group_ids': manual_review_group_ids,
        })

    @async_api_call()
    def ignore_customized_event_duplicates(
            self,
            group_identifiers: list[str],
    ) -> ApiResult:
        """Mark the given group identifiers as ignored false positives."""
        with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO key_value_cache(name, value) VALUES(?, ?)',
                [
                    (f'{IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX}{gid}', gid)
                    for gid in group_identifiers
                ],
            )
        return OkResult(self._get_ignored_ced_group_ids())

    @async_api_call()
    def unignore_customized_event_duplicates(
            self,
            group_identifiers: list[str],
    ) -> ApiResult:
        """Remove the ignored false positive markers for the given group identifiers."""
        with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
            placeholders = ','.join('?' for _ in group_identifiers)
            write_cursor.execute(
                f'DELETE FROM key_value_cache WHERE name IN ({placeholders})',
                [
                    f'{IGNORED_CUSTOMIZED_EVENT_DUPLICATE_PREFIX}{gid}'
                    for gid in group_identifiers
                ],
            )
        return OkResult(self._get_ignored_ced_group_ids())

    def unlink_matched_asset_movements(
            self,
            identifier: int,
    ) -> Response:
        """Unlink an asset movement from its matched event. Also attempts to remove an entry for
        the matched event's identifier since it could be two asset movements matched to each other
        in which case there is an entry for both.

        For matches created by this app, events are restored from backups saved prior to matching,
        including event type/subtype, notes, and counterparty. Also clears an external
        resolution or no-match marker if the movement only had that.
        """
        link_type_db = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            linked_ids = defaultdict(list)
            for movement_id, matched_id in cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links '
                'WHERE link_type=? AND left_event_id=? '
                'UNION '
                'SELECT left_event_id, right_event_id FROM history_event_links '
                'WHERE right_event_id=? AND link_type=?',
                (link_type_db, identifier, identifier, link_type_db),
            ):
                linked_ids[movement_id].append(matched_id)

        if len(linked_ids) == 0:
            with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                if write_cursor.execute(
                    'DELETE FROM history_event_link_ignores WHERE event_id=? AND link_type=?',
                    (identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
                ).rowcount == 0:
                    return api_response(FailResult(
                        f'The specified identifier {identifier} does not correspond to either the '
                        'asset movement or its match for any matched pairs in the DB.',
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.INVALID_INPUT,
                    ))

                # Restore the original movement if it was resolved as external. The whole
                # group is restored since resolving rewrites the movement's fee alongside
                # it; events with no backup are skipped, so a merely ignored movement (which
                # was never rewritten) is unaffected.
                group_rows = write_cursor.execute(
                    'SELECT identifier, timestamp FROM history_events WHERE group_identifier='
                    '(SELECT group_identifier FROM history_events WHERE identifier=?)',
                    (identifier,),
                ).fetchall()
                group_event_ids = [row[0] for row in group_rows]
                timestamps = [row[1] for row in group_rows]
                DBHistoryEvents.maybe_restore_history_events_from_backup(
                    write_cursor=write_cursor,
                    identifiers=group_event_ids,
                )
                write_cursor.executemany(
                    'DELETE FROM history_events_mappings '
                    'WHERE parent_identifier=? AND name=? AND value=?',
                    [(
                        event_id,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.MATCHED.serialize_for_db(),
                    ) for event_id in group_event_ids],
                )
                if len(timestamps) > 0:
                    mark_stale_from_ts(
                        write_cursor=write_cursor,
                        from_ts=min(timestamps),
                    )
                return api_response(OkResult(True))

        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
            # Expand to all right-side siblings of every left-side movement whose links will be
            # deleted below (e.g. unlinking one leg of a 1-to-many match drops all links for the
            # left movement, so sibling right legs must also be restored and cleared).
            left_ids = list(linked_ids)
            left_placeholders = ','.join(['?'] * len(left_ids))
            expanded_links: defaultdict[int, set[int]] = defaultdict(set)
            for movement_id, matched_id in write_cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links '
                f'WHERE link_type=? AND left_event_id IN ({left_placeholders})',
                (link_type_db, *left_ids),
            ):
                expanded_links[movement_id].add(matched_id)
            for movement_id, matched_ids in linked_ids.items():
                expanded_links[movement_id].update(matched_ids)

            all_unlinked_ids = sorted({
                event_id
                for movement_id, matched_ids in expanded_links.items()
                for event_id in (movement_id, *matched_ids)
            })
            DBHistoryEvents.mark_cost_basis_stale_for_matched_components(
                write_cursor=write_cursor,
                event_ids=all_unlinked_ids,
            )
            for asset_movement_identifier, matched_event_identifiers in expanded_links.items():
                write_cursor.execute(
                    'DELETE FROM history_event_links WHERE left_event_id=? AND link_type=?',
                    (asset_movement_identifier, link_type_db),
                )
                write_cursor.executemany(
                    'DELETE FROM history_event_links WHERE left_event_id=? AND right_event_id=? '
                    'AND link_type=?',
                    [(
                        matched_event_identifier,
                        asset_movement_identifier,
                        link_type_db,
                    ) for matched_event_identifier in matched_event_identifiers],
                )

            # Check which unlinked endpoints still participate in another surviving match
            # (e.g. a sibling Coinbase deposit also matched to a separate wallet send).
            unlinked_placeholders = ','.join(['?'] * len(all_unlinked_ids))
            still_matched_left_ids = {
                row[0] for row in write_cursor.execute(
                    'SELECT DISTINCT left_event_id FROM history_event_links '
                    f'WHERE link_type=? AND left_event_id IN ({unlinked_placeholders})',
                    (link_type_db, *all_unlinked_ids),
                )
            }
            still_matched_right_ids = {
                row[0] for row in write_cursor.execute(
                    'SELECT DISTINCT right_event_id FROM history_event_links '
                    f'WHERE right_event_id IN ({unlinked_placeholders}) AND link_type=?',
                    (*all_unlinked_ids, link_type_db),
                )
            }

            # Remove any adjustment event that was added during matching, skipping movements
            # that still own a surviving match on the left side.
            if len(adjustment_cleanup_ids := [
                event_id for event_id in all_unlinked_ids
                if event_id not in still_matched_left_ids
            ]) != 0:
                adjustment_placeholders = ','.join(['?'] * len(adjustment_cleanup_ids))
                events_db.delete_events_and_track(
                    write_cursor=write_cursor,
                    where_clause=(
                        'WHERE type=? AND group_identifier IN '
                        '(SELECT group_identifier FROM history_events '
                        f'WHERE identifier IN ({adjustment_placeholders})) '
                        'AND identifier IN (SELECT parent_identifier '
                        'FROM history_events_mappings WHERE name=? AND value=?)'
                    ),
                    where_bindings=(
                        HistoryEventType.EXCHANGE_ADJUSTMENT.serialize(),
                        *adjustment_cleanup_ids,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.MATCHED.serialize_for_db(),
                    ),
                )

            # Restore events from the backup created before matching and drop their MATCHED
            # state, skipping endpoints still matched on the right side so their surviving
            # matched metadata stays intact. Surviving left-side links (e.g. a sibling exchange
            # movement still matched to a wallet send) are preserved by backup restoration.
            if len(restore_ids := [
                event_id for event_id in all_unlinked_ids
                if event_id not in still_matched_right_ids
            ]) != 0:
                DBHistoryEvents.maybe_restore_history_events_from_backup(
                    write_cursor=write_cursor,
                    identifiers=restore_ids,
                )
                restore_placeholders = ','.join(['?'] * len(restore_ids))
                write_cursor.execute(
                    'DELETE FROM history_events_mappings '
                    f'WHERE parent_identifier IN ({restore_placeholders}) AND name=? AND value=?',
                    (
                        *restore_ids,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.MATCHED.serialize_for_db(),
                    ),
                )

        return api_response(OkResult(True))

    def get_matches_for_asset_movement(
            self,
            asset_movement_group_identifier: str,
            time_range: int,
            only_expected_assets: bool,
            tolerance: FVal,
    ) -> Response:
        """Get possible matches for an asset movement within the given time range, limiting to only
        events with assets in the same collection depending on the `only_expected_assets` flag."""
        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        asset_movement = fee_event = None
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            for event in events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    group_identifiers=[asset_movement_group_identifier],
                    entry_types=IncludeExcludeFilterData([HistoryBaseEntryType.ASSET_MOVEMENT_EVENT]),
                ),
            ):
                if event.event_subtype == HistoryEventSubType.FEE:
                    fee_event = event
                else:  # deposit or withdrawal
                    asset_movement = event

        if asset_movement is None:
            return api_response(FailResult(
                f'No asset movement event found in the DB for group identifier {asset_movement_group_identifier}',  # noqa: E501
                HTTPStatus.BAD_REQUEST,
                FailureCause.NOT_FOUND,
            ))

        asset_movement_timestamp = ts_ms_to_sec(asset_movement.timestamp)
        assets_in_collection = GlobalDBHandler.get_assets_in_same_collection(
            identifier=asset_movement.asset.identifier,
        )

        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            blockchain_accounts = self.rotkehlchen.data.db.get_blockchain_accounts(cursor=cursor)
            already_matched_event_ids = get_already_matched_event_ids(cursor=cursor)
            close_match_identifiers = [x.identifier for x in find_asset_movement_matches(
                events_db=events_db,
                asset_movement=asset_movement,  # type: ignore  # filtered by entry_types
                is_deposit=asset_movement.event_subtype == HistoryEventSubType.RECEIVE,
                fee_event=fee_event,  # type: ignore  # filtered by entry_types
                match_window=time_range,
                cursor=cursor,
                assets_in_collection=assets_in_collection,
                blockchain_accounts=blockchain_accounts,
                already_matched_event_ids=already_matched_event_ids,
                tolerance=tolerance,
            )]

            other_events = events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    order_by_rules=[TimestampProximityOrder(anchor=asset_movement.timestamp)],
                    from_ts=Timestamp(asset_movement_timestamp - time_range),
                    to_ts=Timestamp(asset_movement_timestamp + time_range),
                    ignored_ids=close_match_identifiers + [asset_movement.identifier],  # type: ignore[arg-type]  # ids from db will not be none
                    assets=assets_in_collection if only_expected_assets else None,
                    entry_types=IncludeExcludeFilterData(
                        values=ENTRY_TYPES_TO_EXCLUDE_FROM_MATCHING,
                        operator='NOT IN',
                    ),
                ),
            )

        # Return the close_matches and filtered other_events.
        return api_response(OkResult({
            'close_matches': close_match_identifiers,
            'other_events': [
                event.identifier for event in other_events
                if not should_exclude_possible_match(
                    asset_movement=asset_movement,  # type: ignore[arg-type]  # will be an asset movement - the query is filtered by entry type
                    event=event,
                    blockchain_accounts=blockchain_accounts,
                    already_matched_event_ids=already_matched_event_ids,
                    exclude_protocol_counterparty=False,
                )
            ],
        }))

    def get_unmatched_bridge_transactions(self, only_ignored: bool) -> Response:
        """Get the unresolved bridge legs as identifier/group identifier pairs.
        Gets the legs marked as having no match if only_ignored is True, otherwise
        all bridge legs that have not been matched or ignored yet. Legs are reported
        individually since a single transaction group can carry several bridge legs
        that are matched or ignored independently.
        """
        if only_ignored:
            with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                legs = [{'identifier': x[0], 'group_identifier': x[1]} for x in cursor.execute(
                    'SELECT history_events.identifier, history_events.group_identifier '
                    'FROM history_events JOIN history_event_link_ignores ON '
                    'history_events.identifier=history_event_link_ignores.event_id '
                    'WHERE history_event_link_ignores.link_type=? '
                    'ORDER BY timestamp, sequence_index',
                    (HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),),
                )]
        else:
            deposits, withdrawals = get_unmatched_bridge_events(database=self.rotkehlchen.data.db)
            # deposits first (they are actionable anchors), then orphan withdrawals
            legs = [
                {'identifier': event.identifier, 'group_identifier': event.group_identifier}
                for event in deposits + withdrawals
            ]

        return api_response(OkResult(legs))

    def match_bridge_transactions(
            self,
            bridge_event_identifier: int,
            matched_event_identifiers: list[int],
            external: bool,
            create_counterpart: bool,
    ) -> Response:
        """Match a bridge leg to its counterpart event(s), resolve it as involving an
        external (untracked) counterpart, create a synthetic counterpart event for it,
        or mark it as having no match.

        Resolving as external turns a deposit into a payment to an untracked address
        and a withdrawal into income from an untracked source, keeping a record that
        the event was a bridge leg resolved as external. Creating a counterpart
        manufactures the missing mirror leg on the other chain — marked as synthetic —
        and links the two, for counterparts that can no longer be pulled (e.g. a chain
        whose API has shut down).
        """
        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        if len(matched_event_identifiers) == 0:
            if external or create_counterpart:
                bridge_event = None
                with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
                    events = events_db.get_history_events_internal(
                        cursor=cursor,
                        filter_query=HistoryEventFilterQuery.make(
                            identifiers=[bridge_event_identifier],
                        ),
                    )
                    bridge_event = events[0] if len(events) == 1 else None

                if bridge_event is None:
                    return api_response(FailResult(
                        f'No event found in the DB for identifier {bridge_event_identifier}',
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.NOT_FOUND,
                    ))

                if create_counterpart:
                    try:
                        create_bridge_counterpart_event(
                            events_db=events_db,
                            bridge_event=bridge_event,
                        )
                    except InputError as e:
                        return api_response(FailResult(
                            str(e),
                            HTTPStatus.BAD_REQUEST,
                            FailureCause.INVALID_INPUT,
                        ))
                elif not resolve_bridge_event_external(events_db=events_db, event=bridge_event):
                    return api_response(FailResult(
                        f'Event with identifier {bridge_event_identifier} is not a bridge deposit or withdrawal',  # noqa: E501
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.INVALID_INPUT,
                    ))

                return api_response(OkResult(True))

            with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                write_cursor.execute(
                    'INSERT OR IGNORE INTO history_event_link_ignores(event_id, link_type) '
                    'VALUES(?, ?)',
                    (bridge_event_identifier, HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()),  # noqa: E501
                )
            return api_response(OkResult(True))

        bridge_event, matched_events = None, []
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            for event in events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    identifiers=[bridge_event_identifier, *matched_event_identifiers],
                ),
            ):
                if event.identifier == bridge_event_identifier:
                    bridge_event = event
                elif event.identifier in matched_event_identifiers:
                    matched_events.append(event)

        if bridge_event is None:
            error_msg = f'No bridge event found in the DB for identifier {bridge_event_identifier}'
        elif len(matched_events) != len(matched_event_identifiers):
            error_msg = f'Some of the specified matched event identifiers {matched_event_identifiers} are missing from the DB.'  # noqa: E501
        else:
            for matched_event in matched_events:
                update_bridge_matched_event(
                    events_db=events_db,
                    bridge_event=bridge_event,
                    matched_event=matched_event,
                )
            return api_response(OkResult(True))

        return api_response(FailResult(
            error_msg,
            HTTPStatus.BAD_REQUEST,
            FailureCause.INVALID_INPUT,
        ))

    def get_matches_for_bridge_transaction(
            self,
            bridge_event_identifier: int,
            time_range: int,
            only_expected_assets: bool,
            tolerance: FVal,
    ) -> Response:
        """Get possible counterpart-leg matches for the given bridge leg within the
        given time range. Anchors on the exact leg since a transaction group can
        carry several independently-matched bridge legs."""
        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            events = events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    identifiers=[bridge_event_identifier],
                    type_and_subtype_combinations=[
                        (HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE),
                        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
                    ],
                ),
            )

        if len(events) != 1:
            return api_response(FailResult(
                f'No bridge event found in the DB for identifier {bridge_event_identifier}',
                HTTPStatus.BAD_REQUEST,
                FailureCause.NOT_FOUND,
            ))

        bridge_event = events[0]

        bridge_event_timestamp = ts_ms_to_sec(bridge_event.timestamp)
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            already_matched_event_ids = get_already_matched_event_ids(
                cursor=cursor,
                link_type=HistoryEventLinkType.BRIDGE_MATCH,
            )
            exact_matches = find_bridge_transaction_exact_matches(
                events_db=events_db,
                bridge_event=bridge_event,
                cursor=cursor,
                excluded_ids=already_matched_event_ids,
            )
            assets_in_collection = (
                GlobalDBHandler.get_assets_in_same_collection(
                    identifier=bridge_event.asset.identifier,
                )
                if len(exact_matches) > 0
                else get_bridge_match_assets_in_collection(deposit=bridge_event)
            )
            close_match_identifiers = [x.identifier for x in (
                exact_matches if len(exact_matches) > 0 else find_bridge_transaction_matches(
                    events_db=events_db,
                    bridge_event=bridge_event,
                    cursor=cursor,
                    assets_in_collection=assets_in_collection,
                    excluded_ids=already_matched_event_ids,
                    tolerance=tolerance,
                    match_window=time_range,
                )
            )]
            other_events = events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    order_by_rules=[TimestampProximityOrder(anchor=bridge_event.timestamp)],
                    from_ts=Timestamp(bridge_event_timestamp - time_range),
                    to_ts=Timestamp(bridge_event_timestamp + time_range),
                    ignored_ids=close_match_identifiers + [bridge_event.identifier],  # type: ignore[arg-type]  # ids from db will not be none
                    assets=assets_in_collection if only_expected_assets else None,
                    entry_types=IncludeExcludeFilterData(
                        values=ENTRY_TYPES_TO_EXCLUDE_FROM_BRIDGE_MATCHING,
                        operator='NOT IN',
                    ),
                ),
            )

        return api_response(OkResult({
            'close_matches': close_match_identifiers,
            'other_events': [
                event.identifier for event in other_events
                if (
                    event.location != bridge_event.location and  # bridging is always cross-chain
                    event.identifier not in already_matched_event_ids
                )
            ],
        }))

    def unlink_matched_bridge_transactions(self, identifier: int) -> Response:
        """Unlink a bridge deposit from its matched destination event(s), restoring both
        sides from the backups saved prior to matching. Also clears an external-payment
        resolution or no-match marker if the event only had that.
        """
        bridge_link_type_db = HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()
        with self.rotkehlchen.data.db.conn.read_ctx() as cursor:
            linked_ids = defaultdict(list)
            for deposit_id, matched_id in cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links '
                'WHERE link_type=? AND left_event_id=? '
                'UNION '
                'SELECT left_event_id, right_event_id FROM history_event_links '
                'WHERE right_event_id=? AND link_type=?',
                (bridge_link_type_db, identifier, identifier, bridge_link_type_db),
            ):
                linked_ids[deposit_id].append(matched_id)

        if len(linked_ids) == 0:
            with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
                if write_cursor.execute(
                    'DELETE FROM history_event_link_ignores WHERE event_id=? AND link_type=?',
                    (identifier, HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()),
                ).rowcount == 0:
                    return api_response(FailResult(
                        f'The specified identifier {identifier} does not correspond to either '
                        'side of any matched bridge transaction in the DB.',
                        HTTPStatus.BAD_REQUEST,
                        FailureCause.INVALID_INPUT,
                    ))

                # restore the original bridge event if it was resolved as external
                DBHistoryEvents.maybe_restore_history_events_from_backup(
                    write_cursor=write_cursor,
                    identifiers=[identifier],
                )
                write_cursor.execute(
                    'DELETE FROM history_events_mappings '
                    'WHERE parent_identifier=? AND name=? AND value=?',
                    (
                        identifier,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.MATCHED.serialize_for_db(),
                    ),
                )
                return api_response(OkResult(True))

        events_db = DBHistoryEvents(database=self.rotkehlchen.data.db)
        with self.rotkehlchen.data.db.conn.write_ctx() as write_cursor:
            for deposit_identifier, matched_event_identifiers in linked_ids.items():
                write_cursor.executemany(
                    'DELETE FROM history_event_links WHERE left_event_id=? AND right_event_id=? '
                    'AND link_type=?',
                    [(
                        deposit_identifier,
                        matched_event_identifier,
                        HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
                    ) for matched_event_identifier in matched_event_identifiers],
                )
                all_ids = [*matched_event_identifiers, deposit_identifier]
                placeholders = ','.join(['?'] * len(all_ids))
                synthetic_ids = {row[0] for row in write_cursor.execute(
                    'SELECT parent_identifier FROM history_events_mappings '
                    f'WHERE parent_identifier IN({placeholders}) AND name=? AND value=?',
                    (
                        *all_ids,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.SYNTHETIC.serialize_for_db(),
                    ),
                )}
                if len(synthetic_ids) != 0:
                    # synthetic counterparts only exist as the manufactured mirror of
                    # the link, so unlinking deletes them (and their backups, handled
                    # by delete_events_and_track) instead of restoring them
                    events_db.delete_events_and_track(
                        write_cursor=write_cursor,
                        where_clause=f'WHERE identifier IN({",".join("?" * len(synthetic_ids))})',
                        where_bindings=tuple(synthetic_ids),
                    )

                restore_ids = [x for x in all_ids if x not in synthetic_ids]
                DBHistoryEvents.maybe_restore_history_events_from_backup(
                    write_cursor=write_cursor,
                    identifiers=restore_ids,
                )
                placeholders = ','.join(['?'] * len(restore_ids))
                write_cursor.execute(
                    'DELETE FROM history_events_mappings '
                    f'WHERE parent_identifier IN({placeholders}) AND name=? AND value=?',
                    (
                        *restore_ids,
                        HISTORY_MAPPING_KEY_STATE,
                        HistoryMappingState.MATCHED.serialize_for_db(),
                    ),
                )

        return api_response(OkResult(True))
