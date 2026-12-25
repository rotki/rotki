"""Read-only archive investigations of the highest impact wallet issues."""
import hashlib
import json
import logging
import time
from concurrent.futures import Future
from threading import Lock
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from eth_utils import is_checksum_address

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.types import AssetFlag
from rotkehlchen.balances.historical import (
    HistoricalBalanceDivergenceResult,
    HistoricalBalancesManager,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import InputError, NotFoundError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.cost_basis_context import (
    get_missing_cost_basis_contexts_for_issues,
)
from rotkehlchen.history.data_issues.eligibility import are_queries_disabled
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.chains import location_from_chain_id
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import (
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    SPAM_PROTOCOL,
    ChecksumEvmAddress,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.data_issues.types import DataIssue, MissingCostBasisContext
    from rotkehlchen.types import EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))
STRATEGY: Final = 'balance_divergence'
BATCH_SIZE: Final = 10
INVESTIGATION_INTERVAL: Final = 300  # seconds
CHAINS: Final = {location_from_chain_id(chain): chain for chain in EVM_CHAIN_IDS_WITH_TRANSACTIONS}
KINDS: Final = (
    IssueKind.NEGATIVE_BALANCE, IssueKind.CURRENT_BALANCE_MISMATCH, IssueKind.MISSING_COST_BASIS,
)


class Search(NamedTuple):
    chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE
    address: ChecksumEvmAddress
    asset: Asset
    end: Timestamp
    revision: str


class _ProbeInterrupted(Exception):
    """The owner exited before producing a result for the other callers."""


def processing_revision(
        database: DBHandler,
        cursor: DBCursor,
        *,
        manual: bool = False,
) -> str | None:
    stale, modified, processed, pending, incomplete = database.get_static_caches(cursor, (
        DBCacheStatic.STALE_BALANCES_FROM_TS,
        DBCacheStatic.STALE_BALANCES_MODIFICATION_TS,
        DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS,
        DBCacheStatic.PENDING_DETECTION_FROM_TS,
        DBCacheStatic.INCOMPLETE_BALANCE_METRICS,
    ))
    if incomplete is not None:
        return None
    if not manual and (stale is not None or processed is None or pending is not None):
        return None

    return f'{processed}:{modified}:{stale}:{pending}:{CachedSettings().get_settings().treat_eth2_as_eth}'  # noqa: E501


def _evidence(
        issue: DataIssue,
        revision: str,
        context: MissingCostBasisContext | None,
        *,
        archived_end: int | None = None,
        stop_timestamp: int | None = None,
) -> tuple[Timestamp, str]:
    """Only detection changes the cutoff. Live refreshes and resolution notes do not.

    Distinguish comparisons using the stopping event from saved probes that carried
    the preceding balance forward to the same timestamp.
    """
    end = issue.ts_end
    at_stop = issue.kind == IssueKind.NEGATIVE_BALANCE
    if archived_end is not None:
        end = archived_end * 1000
        at_stop = stop_timestamp is not None and stop_timestamp // 1000 == archived_end
    elif context is not None:
        if (stop := context['balance_stop']) and stop['applies_to_first_shortfall']:
            end = stop['timestamp']
            at_stop = True
        else:
            end = context['first_shortfall']['timestamp']
    if at_stop:
        revision = f'{revision}:negative_stop'

    evidence = issue.payload.copy()
    evidence.pop('resolution', None)
    payload = json.dumps(evidence, sort_keys=True).encode()
    return Timestamp(end // 1000), f'{revision}:{hashlib.sha256(payload).hexdigest()}'


def _supported(asset: Asset, chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE) -> bool:
    if asset.identifier == chain.to_blockchain().get_native_token_id():
        return True
    try:
        token = asset.resolve_to_evm_token()
    except (WrongAssetType, UnknownAsset):
        return False

    return (
        token.chain_id == chain and token.token_kind == TokenKind.ERC20 and
        token.protocol != SPAM_PROTOCOL and token.swapped_for is None
    )


def _ranked_ids(
        database: DBHandler,
) -> list[tuple[int, EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE]]:
    """Rank one representative per wallet, using only local prices and no timeline payloads."""
    with database.conn.read_snapshot_ctx() as cursor:
        ignored = database.get_ignored_asset_ids(cursor)
        rows = list(cursor.execute(
            """WITH candidates AS (
                SELECT id, location, location_label, asset, kind, ts_start, payload_json,
                    COUNT(*) FILTER (WHERE kind=?) OVER bucket AS shortfalls,
                    ROW_NUMBER() OVER (PARTITION BY location, location_label, asset
                        ORDER BY CASE kind WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END,
                        ts_start, id) AS position
                FROM data_issues WHERE protocol='' AND state IN (?, ?) AND kind IN (?, ?, ?)
                WINDOW bucket AS (PARTITION BY location, location_label, asset)
            )
            SELECT id, location, location_label, asset, kind, shortfalls,
                COALESCE(json_extract(payload_json, '$.delta'),
                         json_extract(payload_json, '$.in_memory_negative_amount'),
                         json_extract(payload_json, '$.uncovered_amount'), '0'),
                (SELECT COUNT(*) FROM event_metrics em WHERE em.location=c.location
                    AND em.location_label=c.location_label AND em.asset=c.asset
                    AND em.protocol IS NULL AND em.metric_key='balance')
            FROM candidates c WHERE position=1""",
            (IssueKind.MISSING_COST_BASIS, IssueKind.NEGATIVE_BALANCE,
             IssueKind.CURRENT_BALANCE_MISMATCH, IssueState.OPEN, IssueState.UNRESOLVED, *KINDS),
        ))
        accounts = set(cursor.execute('SELECT blockchain, account FROM blockchain_accounts'))

    excluded = ignored.union(GlobalDBHandler.get_asset_ids_with_flag(AssetFlag.REBASING))
    currency = CachedSettings().get_settings().main_currency
    ranked = []
    for issue_id, location, address, identifier, kind, count, amount, events in rows:
        checkpoint()
        if (
            (chain := CHAINS.get(location)) is None or
            identifier in excluded or not is_checksum_address(address) or
            ((blockchain := chain.to_blockchain()).value, address) not in accounts or
            are_queries_disabled(blockchain, address) or
            not _supported(asset := Asset(identifier), chain)
        ):
            continue
        price = Inquirer.get_cached_current_price_entry((asset, currency))
        try:
            value = ZERO if price is None else abs(FVal(amount)) * price.price
        except ValueError:
            value = ZERO
        ranked.append((
            kind == IssueKind.NEGATIVE_BALANCE, count, value, events, (issue_id, chain),
        ))

    return [entry[-1] for entry in sorted(ranked, reverse=True)]


class BalanceInvestigations:
    """One per login. Manual and scheduled issue checks share only identical in-flight probes."""

    def __init__(self, database: DBHandler, chains: ChainsAggregator) -> None:
        self.db = database
        self.manager = DataIssuesManager(database)
        self.chains = chains
        self._lock = Lock()
        self._running: dict[Search, Future[HistoricalBalanceDivergenceResult]] = {}

    def _scope(self, cursor: DBCursor, issue: DataIssue, *, manual: bool = False) -> Search | None:
        if (
            (not manual and issue.state not in (IssueState.OPEN, IssueState.UNRESOLVED)) or
            issue.kind not in KINDS or issue.protocol or
            (chain := CHAINS.get(LocationIdentifier(issue.location))) is None or
            (revision := processing_revision(self.db, cursor, manual=manual)) is None
        ):
            return None

        if not manual and (
            are_queries_disabled(blockchain := chain.to_blockchain(), issue.location_label) or
            cursor.execute(
                'SELECT 1 FROM blockchain_accounts WHERE blockchain=? AND account=?',
                (blockchain.value, issue.location_label),
            ).fetchone() is None or
            issue.asset in self.db.get_ignored_asset_ids(cursor)
        ):
            return None

        context = None
        if issue.kind == IssueKind.MISSING_COST_BASIS:
            context = get_missing_cost_basis_contexts_for_issues(cursor, (issue,)).get(issue.id)
            if context is None and not manual:
                return None

        end, revision = _evidence(issue, revision, context)
        return Search(
            chain, string_to_evm_address(issue.location_label), Asset(issue.asset), end, revision,
        )

    def search_issue(
            self,
            issue_id: int,
            chain: EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE,
            address: ChecksumEvmAddress,
            asset: Asset,
            end: Timestamp | None,
    ) -> HistoricalBalanceDivergenceResult:
        """Join a scheduled search without allowing a stale drawer to query a different scope."""
        try:
            with self.db.conn.read_snapshot_ctx() as cursor:
                issue = self.manager.get_issue(issue_id, cursor)
                scope = self._scope(cursor, issue, manual=True)
            if scope is None or scope[:4] != (chain, address, asset, end):
                raise InputError('Balance check unavailable. Refresh the issue and try again.')
            result = self._probe(scope)
            with self.db.conn.read_snapshot_ctx() as cursor:
                current = self.manager.get_issue(issue_id, cursor)
                if self._scope(cursor, current, manual=True) != scope:
                    raise InputError('The balance changed during the search. Please retry.')
        except _ProbeInterrupted as e:
            raise InputError('Balance investigation interrupted') from e
        except NotFoundError as e:
            raise InputError('This issue no longer exists.') from e
        return result

    def hide_stale_results(
            self,
            cursor: DBCursor,
            issues: Sequence[DataIssue],
            contexts: dict[int, MissingCostBasisContext],
    ) -> None:
        """Check saved evidence against one history snapshot, independently of scheduling."""
        comparisons = [
            (issue, attempt) for issue in issues for attempt in issue.auto_remediation_attempts
            if 'divergence' in attempt
        ]
        if not comparisons:
            return

        revision = processing_revision(self.db, cursor)
        # Closed shortfalls lose their open-bucket context. Keep the original search
        # cutoff and verify any negative stop against the same snapshot in one query.
        closed = {
            issue.id for issue, _ in comparisons
            if issue.kind == IssueKind.MISSING_COST_BASIS and
            issue.state in (IssueState.RESOLVED, IssueState.DISMISSED)
        }
        stops = dict(cursor.execute(
            'SELECT d.id, s.event_timestamp FROM data_issues d '
            'JOIN bucket_processing_stops s USING(location, location_label, protocol, asset) '
            'WHERE d.id IN (SELECT value FROM json_each(?)) AND s.issue_kind=?',
            (json.dumps(list(closed)), IssueKind.NEGATIVE_BALANCE),
        )) if closed else {}
        for issue, attempt in comparisons:
            if revision is None or _evidence(
                issue, revision, contexts.get(issue.id),
                archived_end=attempt.get('to_timestamp') if issue.id in closed else None,
                stop_timestamp=stops.get(issue.id),
            ) != (
                attempt.get('to_timestamp'), attempt.get('revision'),
            ):
                del attempt['divergence']
                attempt['outcome'] = 'stale'

    def _probe(self, scope: Search) -> HistoricalBalanceDivergenceResult:
        with self._lock:
            future = self._running.get(scope)
            if owner := future is None:
                self._running[scope] = future = Future()

        assert future is not None
        if not owner:
            while not future.done():
                checkpoint()
                try:
                    return future.result(timeout=0.25)
                except TimeoutError:
                    continue
            return future.result()

        try:
            result = HistoricalBalancesManager(self.db).find_onchain_balance_divergence(
                evm_manager=self.chains.get_evm_manager(scope.chain),
                evm_chain=scope.chain,
                address=scope.address,
                asset=scope.asset,
                to_timestamp=scope.end,
            )
        except (RemoteError, DeserializationError, InputError, UnknownAsset, WrongAssetType) as e:
            future.set_exception(e)
            raise
        else:
            future.set_result(result)
            return result
        finally:
            if not future.done():
                future.set_exception(_ProbeInterrupted())
            with self._lock:
                del self._running[scope]

    def _candidates(self, deadline: float) -> Iterator[tuple[DataIssue, Search]]:
        available: dict[EVM_CHAIN_IDS_WITH_TRANSACTIONS_TYPE, bool] = {}
        selected = 0
        for issue_id, chain in _ranked_ids(self.db):
            checkpoint()
            if time.monotonic() >= deadline or self.chains.premium is None:
                break
            if available.get(chain) is False:
                continue
            node = self.chains.get_evm_manager(chain).node_inquirer
            if chain not in available:
                available[chain] = node.ensure_archive_node()
            if not available[chain] or not node.has_archive_node():
                available[chain] = False
                continue
            try:
                with self.db.conn.read_snapshot_ctx() as cursor:
                    issue = self.manager.get_issue(issue_id, cursor)
                    scope = self._scope(cursor, issue)
            except NotFoundError:
                continue
            if scope is None or scope.chain != chain:
                continue
            retry_after = ts_now() - HOUR_IN_SECONDS
            if not any(
                attempt.get('strategy') == STRATEGY and
                attempt.get('revision') == scope.revision and
                attempt.get('to_timestamp') == scope.end and
                ('divergence' in attempt or attempt.get('timestamp', 0) > retry_after)
                for attempt in issue.auto_remediation_attempts
            ):
                yield issue, scope
            selected += 1
            if selected == BATCH_SIZE:
                break

    def _notify(self, phase: str, issue_id: int | None = None) -> None:
        data: dict[str, Any] = {
            'subtype': str(ProgressUpdateSubType.DATA_ISSUE_REMEDIATION),
            'phase': phase, 'strategy': STRATEGY,
        }
        if issue_id is not None:
            data['issue_id'] = issue_id
        self.db.msg_aggregator.add_message(message_type=WSMessageType.PROGRESS_UPDATES, data=data)

    def run(self, blocked: Callable[[], bool]) -> None:
        deadline = time.monotonic() + INVESTIGATION_INTERVAL
        saved = False
        try:
            for issue, scope in self._candidates(deadline):
                if time.monotonic() >= deadline or blocked() or self.chains.premium is None:
                    break
                self._notify('running', issue.id)
                try:
                    if self._investigate(issue, scope, blocked):
                        saved = True
                except NotFoundError:
                    continue  # The issue was removed while the probe was running.
                finally:
                    self._notify('completed', issue.id)
        finally:
            if saved:
                self._notify('completed')

    def _investigate(
            self,
            issue: DataIssue,
            scope: Search,
            blocked: Callable[[], bool],
    ) -> bool:
        attempt: dict[str, Any] = {
            'strategy': STRATEGY, 'revision': scope.revision, 'to_timestamp': scope.end,
        }
        try:
            result = self._probe(scope)
        except _ProbeInterrupted:
            return False  # A cancelled owner says nothing about archive availability.
        except (RemoteError, DeserializationError, InputError, UnknownAsset, WrongAssetType) as e:
            log.warning('Balance investigation failed for issue %s: %s', issue.id, e)
            attempt['success'] = False
        else:
            attempt['divergence'] = result.serialize()
            attempt['outcome'] = result.status

        checkpoint()
        if (
            blocked() or self.chains.premium is None or
            not self.chains.get_evm_manager(scope.chain).node_inquirer.has_archive_node()
        ):
            return False

        with self.db.user_write() as cursor:
            current = self.manager.get_issue(issue.id, cursor)
            if current != issue or self._scope(cursor, current) != scope:
                return False
            attempt['timestamp'] = ts_now()
            self.manager.append_auto_remediation_attempt(issue.id, attempt)
        return True
