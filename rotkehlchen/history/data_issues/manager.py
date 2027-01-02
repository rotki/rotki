import json
import logging
from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, cast

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.gnosis.circles import GNOSIS_ERC20_PREFIX, is_circles_wrapper
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_ETH2
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.filtering import (
    DataIssuesFilterQuery,
    DBEqualsFilter,
    DBIgnoreValuesFilter,
    DBJsonIntSetFilter,
    DBMultiStringFilter,
    DBNestedFilter,
    DBNotEqualFilter,
)
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.misc import InputError, NotFoundError, StaleHistoryError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import (
    ALLOWED_STATE_TRANSITIONS,
    COST_BASIS_ISSUE_KINDS,
    ISSUE_KIND_SEVERITY,
    OPEN_ISSUE_STATES,
    IssueKind,
    IssueSeverity,
    IssueState,
    transition_sources,
)
from rotkehlchen.history.data_issues.types import (
    AutoRemediationAttempt,
    CurrentBalanceMismatchIssuePayload,
    DataIssue,
    DataIssueFilters,
    DataIssuePayload,
)
from rotkehlchen.history.forks import is_prefork_bch
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import TimestampMS
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from rotkehlchen.accounting.cost_basis.price_impact import (
        MissingPriceImpact,
        PnlPriceDependencies,
    )
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

DATA_ISSUE_COLUMN_NAMES = (
    'id',
    'kind',
    'location',
    'location_label',
    'protocol',
    'asset',
    'event_identifier',
    'ts_start',
    'ts_end',
    'severity',
    'state',
    'auto_remediation_attempts_json',
    'payload_json',
    'created_at',
    'resolved_at',
)
DATA_ISSUE_COLUMNS = ', '.join(DATA_ISSUE_COLUMN_NAMES)
DATA_ISSUE_SELECT_QUERY = (
    f'SELECT {", ".join(f"data_issues.{column}" for column in DATA_ISSUE_COLUMN_NAMES)}, '
    'history_events.group_identifier, history_events.asset AS event_asset, '
    'history_events.timestamp AS event_timestamp '
    'FROM data_issues LEFT JOIN history_events ON '
    'history_events.identifier = CASE '
    f"WHEN data_issues.kind = '{IssueKind.CURRENT_BALANCE_MISMATCH}' "
    "THEN json_extract(data_issues.payload_json, '$.latest_event_identifier') "
    'ELSE data_issues.event_identifier END'
)

DATA_ISSUE_INSERT_QUERY = """
INSERT OR IGNORE INTO data_issues (
    kind,
    location,
    location_label,
    protocol,
    asset,
    event_identifier,
    ts_start,
    ts_end,
    severity,
    state,
    auto_remediation_attempts_json,
    payload_json,
    created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


MAX_REMEDIATION_ATTEMPTS: Final = 20
"""How many remediation attempts a data issue keeps. They are a diagnostic timeline, not an
audit log, and unbounded growth would bloat every read of the issue."""

CEX_ONCHAIN_MATCHING: Final = 'cex_onchain_matching'
ATTRIBUTION_REPROCESSING_PENDING: Final = 'reprocessing_pending'
ATTRIBUTIONS_KEEPING_VERIFICATION_PENDING: Final = frozenset({'timeout', 'strategy_failed'})
"""Attributions of attempts that end without concluding a pending verification."""


def get_pending_remediation_verification(attempts: Sequence[Any]) -> dict[str, Any] | None:
    """Return the unsettled `reprocessing_pending` attempt if an issue still owes verification.

    Matching records it in the transaction that creates the links, so it survives a run that
    is cancelled or crashes before the verification. It stays owed through operational
    failures and is settled by any other attempt of this strategy: a verification outcome,
    or a later trial of the matcher.
    """
    pending: dict[str, Any] | None = None
    for attempt in attempts:
        if attempt.get('strategy') != CEX_ONCHAIN_MATCHING:
            continue
        if attempt.get('attribution') == ATTRIBUTION_REPROCESSING_PENDING:
            pending = attempt
        elif attempt.get('attribution') not in ATTRIBUTIONS_KEEPING_VERIFICATION_PENDING:
            pending = None
    return pending


MANUAL_RESOLVE_DISPOSITIONS: Final[dict[str, IssueKind]] = {
    'confirm_zero_basis': IssueKind.MISSING_COST_BASIS,
    'dismiss_as_standalone': IssueKind.INCOMPLETE_SWAP,
}
"""Allowed `disposition` values for manual resolution mapped to their required issue kind."""

type EventIssueKey = tuple[str, str, str, str, int]
"""Natural key of an event-scoped data issue:
`(location, location_label, protocol, asset, event_identifier)`."""


def event_issue_key(
        location: str,
        location_label: str | None,
        protocol: str | None,
        asset: str | None,
        event_identifier: int,
) -> EventIssueKey:
    """Build the normalized natural key stored in `data_issues` for an event-scoped issue."""
    return (
        location,
        '' if location_label is None else location_label,
        '' if protocol is None else protocol,
        '' if asset is None else asset,
        event_identifier,
    )


def _with_remediation_attempt(
        attempts: list[Any],
        attempt: Mapping[str, Any],
) -> list[Any]:
    """Return `attempts` plus `attempt`, capped at MAX_REMEDIATION_ATTEMPTS.

    Keep the latest evidence per strategy. A balance check must not discard the
    customized transaction comparison the user may still need to review.
    """
    history = []
    for old in attempts:
        if old.get('strategy') != attempt.get('strategy'):
            history.append(old)
        else:
            history.append({
                k: v for k, v in old.items() if k not in ('transactions', 'divergence')
            })
    history.append(attempt)
    if len(history) > MAX_REMEDIATION_ATTEMPTS:
        latest = {item.get('strategy'): i for i, item in enumerate(history)}
        # Evict the oldest superseded attempt first, preserving chronological order.
        history.pop(next((
            i for i, item in enumerate(history) if latest[item.get('strategy')] != i
        ), 0))
    return history


def _price_asset_override(
        event_asset: str,
        bucket_asset: str,
        location: str,
        timestamp: TimestampMS,
) -> str | None:
    """Return the historical price source when it differs from the wallet asset.

    Only follow a confirmed migration. Re-decoding can reuse the same event ID for a
    different asset in the same transaction before the next cost basis pass.
    """
    if bucket_asset == A_ETH2.identifier:
        # A portfolio sale can require an ETH2 valuation on another asset's event.
        return A_ETH.identifier
    if event_asset == A_ETH2.identifier:
        return None
    if event_asset == bucket_asset:
        return A_BTC.identifier if is_prefork_bch(location, event_asset, timestamp) else None

    try:
        if Asset(event_asset).resolve_swapped_for().identifier == bucket_asset:
            return event_asset
    except UnknownAsset as e:
        log.debug('Could not verify price source for missing asset: %s', e)
    return None


def _row_to_data_issue(
        row: tuple[Any, ...],
        previous: DataIssue | None = None,
) -> DataIssue:
    payload = json.loads(row[12])
    if previous is not None:  # UPDATE ... RETURNING omits the joined history event.
        joined_group, price_asset = previous.group_identifier, previous.price_asset
    else:
        joined_group, event_asset, event_timestamp = row[15], row[16], row[17]
        price_asset = None
        if row[1] == IssueKind.CURRENT_BALANCE_MISMATCH and event_timestamp != row[7]:
            joined_group = None  # The linked event ID may have been reused.
        if row[1] == IssueKind.MISSING_PRICE and event_asset is not None:
            payload_group = payload.get('group_identifier')
            if (
                event_timestamp != row[7] or
                (payload_group is not None and joined_group != payload_group)
            ):
                joined_group = None  # The history ID may have been reused before reprocessing.
            else:
                price_asset = _price_asset_override(event_asset, row[5], row[2], event_timestamp)
    resolved_group = joined_group if joined_group is not None else payload.get('group_identifier')
    event_identifier = row[6] if row[6] is not None else payload.get('event_identifier')
    return DataIssue(
        id=row[0],
        kind=row[1],
        location=row[2],
        location_label=row[3],
        protocol=row[4],
        asset=row[5],
        price_asset=price_asset,
        event_identifier=event_identifier,
        group_identifier=resolved_group,
        ts_start=row[7],
        ts_end=row[8],
        severity=row[9],
        state=row[10],
        auto_remediation_attempts=json.loads(row[11]),
        payload=payload,
        created_at=row[13],
        resolved_at=row[14],
    )


def _validate_state_transition(current_state: str | IssueState, new_state: IssueState) -> None:
    if isinstance(current_state, IssueState):
        current = current_state
    else:
        current = IssueState(current_state)
    allowed = ALLOWED_STATE_TRANSITIONS.get(current, frozenset())
    if new_state not in allowed:
        raise InputError(
            f'Invalid data issue state transition from {current_state} to {new_state}',
        )


def _check_expected_state(issue: DataIssue, expected_state: IssueState | None) -> None:
    """Raise InputError if `expected_state` is given and `issue` is no longer in it."""
    if expected_state is not None and issue.state != expected_state:
        raise InputError(
            f'Data issue {issue.id} is {issue.state} instead of the expected {expected_state}',
        )


def switch_cost_basis_decisions(cursor: DBCursor) -> None:
    """Swap user decisions when entering or leaving French portfolio accounting.

    Wallet pooling can change the shortfall for the same event. Store the inactive
    decision on the issue so deleting the event also removes it. SQLite reads the old
    row for every assignment. Without a saved decision the issue reopens on rediscovery.
    Restored manual decisions undergo the usual payload check.
    """
    decided = (
        "state='dismissed' OR "
        "(state='resolved' AND json_extract(payload_json, '$.resolution.manual')=1)"
    )
    cursor.execute(
        f"""
        UPDATE data_issues SET
            other_cost_basis_decision=CASE WHEN {decided} THEN json_object(
                'state', state, 'start', ts_start, 'end', ts_end,
                'payload', payload_json, 'resolved_at', resolved_at
            ) END,
            state=COALESCE(json_extract(other_cost_basis_decision, '$.state'), 'resolved'),
            ts_start=COALESCE(json_extract(other_cost_basis_decision, '$.start'), ts_start),
            ts_end=COALESCE(json_extract(other_cost_basis_decision, '$.end'), ts_end),
            payload_json=COALESCE(json_extract(other_cost_basis_decision, '$.payload'),
                                  json_remove(payload_json, '$.resolution')),
            resolved_at=CASE WHEN other_cost_basis_decision IS NULL THEN unixepoch()
                             ELSE json_extract(other_cost_basis_decision, '$.resolved_at') END
        WHERE kind IN ({','.join('?' * len(COST_BASIS_ISSUE_KINDS))})
            AND (other_cost_basis_decision IS NOT NULL OR {decided})
        """,
        tuple(COST_BASIS_ISSUE_KINDS),
    )


def _is_manual_resolution(payload: Mapping[str, Any]) -> bool:
    """Whether `payload` carries a user-authored manual resolution."""
    resolution = payload.get('resolution')
    return isinstance(resolution, dict) and resolution.get('manual') is True


def _resolution_disposition(payload: Mapping[str, Any]) -> str | None:
    """Return the manual resolution disposition stored in `payload`, if any."""
    resolution = payload.get('resolution')
    return resolution.get('disposition') if isinstance(resolution, dict) else None


def _is_standalone_swap_disposition(issue: DataIssue, disposition: str | None) -> bool:
    return (
        issue.kind == IssueKind.INCOMPLETE_SWAP and
        disposition == 'dismiss_as_standalone'
    )


def _mark_cost_basis_stale_for_issue(write_cursor: DBCursor, issue: DataIssue) -> None:
    """Mark cost basis stale from ``issue.ts_start`` without invalidating balances."""
    mark_stale_from_ts(
        write_cursor=write_cursor,
        from_ts=TimestampMS(issue.ts_start),
        include_balances=False,
    )


def _is_unchanged_manual_resolution(stored_payload_json: str, payload: DataIssuePayload) -> bool:
    """Whether a resolved issue was resolved by the user and `payload` rediscovers it unchanged.

    Only a manual resolution is final: when a scan rediscovers the same unchanged candidate
    it must keep the user's decision and note. Issues resolved automatically or by system
    cleanup reopen as soon as the candidate is seen again, even when its content is
    unchanged. A manual decision is stored in the payload's ``resolution`` entry with
    ``manual: true``; any other value means the user did not resolve it.
    """
    stored_payload = dict(json.loads(stored_payload_json))
    if not _is_manual_resolution(stored_payload):
        return False

    stored_payload.pop('resolution', None)
    return stored_payload == payload


def _resolved_at_for(state: IssueState) -> int | None:
    """The `resolved_at` value a row takes when it enters `state`."""
    return ts_now() if state == IssueState.RESOLVED else None


def _source_states_clause(target: IssueState) -> tuple[str, list[IssueState]]:
    """SQL condition and bindings selecting the rows allowed to move to `target`."""
    sources = transition_sources(target)
    return f'state IN ({", ".join("?" * len(sources))})', list(sources)


def make_auto_remediation_attempt(
        success: bool,
        reason: str | None = None,
) -> AutoRemediationAttempt:
    attempt = AutoRemediationAttempt(
        attribution='system',
        strategy='historical_balance_reprocessing',
        success=success,
        timestamp=ts_now(),
    )
    if reason is not None:
        attempt['reason'] = reason
    return attempt


class AccountingInputsChanged(StaleHistoryError):
    """The profile, cost basis decisions or ignored events changed during accounting."""


class DataIssuesManager:
    """Read and write data quality issues for the issues inbox."""

    def __init__(self, database: DBHandler, *, track_accounting: bool = False) -> None:
        self.db = database
        self._accounting_revision: int | None = None
        if track_accounting:
            # A pooled reader cannot see uncommitted changes. Wait for a writer that may
            # have already advanced the revision before reading the accounting inputs.
            self._accounting_revision = database.accounting_revision
            if self._accounting_revision != 0 and database.conn.transaction_lock.locked():
                with database.conn.write_ctx():
                    self._accounting_revision = database.accounting_revision

    def check_accounting_revision(self) -> None:
        """Reject writes from a stale accounting pass under the profile write lock."""
        if (
            self._accounting_revision is not None and
            self._accounting_revision != self.db.accounting_revision
        ):
            raise AccountingInputsChanged

    def write_issue(
            self,
            kind: IssueKind,
            location: str,
            location_label: str | None,
            protocol: str | None,
            asset: str | None,
            payload: DataIssuePayload,
            ts_start: int,
            ts_end: int,
            severity: IssueSeverity | None = None,
    ) -> int:
        """Write an issue row idempotently and return its id."""
        return self.write_issue_with_state(
            kind=kind,
            location=location,
            location_label=location_label,
            protocol=protocol,
            asset=asset,
            payload=payload,
            ts_start=ts_start,
            ts_end=ts_end,
            severity=severity,
        )[0]

    def write_issue_with_state(
            self,
            kind: IssueKind,
            location: str,
            location_label: str | None,
            protocol: str | None,
            asset: str | None,
            payload: DataIssuePayload,
            ts_start: int,
            ts_end: int,
            severity: IssueSeverity | None = None,
    ) -> tuple[int, str | IssueState]:
        """Write an issue idempotently and return its id and resulting state.

        A dismissed issue is never revived. A resolved issue keeps a *manual* resolution
        when the rediscovered candidate is unchanged, while issues resolved automatically
        or by system cleanup reopen as soon as the candidate is seen again.

        Raises `StaleHistoryError` if a foreign-key violation occurs because the referenced
        `event_identifier` was concurrently deleted from `history_events`.
        """
        location_label = '' if location_label is None else location_label
        protocol = '' if protocol is None else protocol
        asset = '' if asset is None else asset
        issue_severity = severity if severity is not None else ISSUE_KIND_SEVERITY[kind]
        payload_json = json.dumps(payload, separators=(',', ':'))
        created_at = ts_now()
        event_identifier = cast('int | None', payload.get('event_identifier'))
        with self.db.user_write() as write_cursor:
            self.check_accounting_revision()
            try:
                write_cursor.execute(
                    DATA_ISSUE_INSERT_QUERY,
                    (
                        kind,
                        location,
                        location_label,
                        protocol,
                        asset,
                        event_identifier,
                        ts_start,
                        ts_end,
                        issue_severity,
                        IssueState.OPEN,
                        '[]',
                        payload_json,
                        created_at,
                    ),
                )
            except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                errorcode = getattr(e, 'sqlite_errorcode', None)
                if (
                    event_identifier is not None and
                    errorcode == sqlcipher.SQLITE_CONSTRAINT_FOREIGNKEY and  # pylint: disable=no-member
                    write_cursor.execute(
                        'SELECT 1 FROM history_events WHERE identifier = ?',
                        (event_identifier,),
                    ).fetchone() is None
                ):
                    raise StaleHistoryError from e
                raise
            if write_cursor.rowcount == 1:
                return write_cursor.lastrowid, IssueState.OPEN

            # Read the stored row under the write lock that updates it, so the decision
            # below cannot act on a state another writer changed in between.
            (
                issue_id,
                existing_state,
                stored_ts_start,
                stored_ts_end,
                stored_payload_json,
            ) = self._get_stored_issue_by_natural_key(
                cursor=write_cursor,
                kind=kind,
                location=location,
                location_label=location_label,
                protocol=protocol,
                asset=asset,
                event_identifier=event_identifier,
            )
            if existing_state == IssueState.DISMISSED:
                return issue_id, existing_state

            if existing_state == IssueState.RESOLVED:
                if (
                    stored_ts_start == ts_start and
                    stored_ts_end == ts_end and
                    _is_unchanged_manual_resolution(stored_payload_json, payload)
                ):
                    return issue_id, existing_state

                _validate_state_transition(existing_state, IssueState.OPEN)
                write_cursor.execute(
                    'UPDATE data_issues SET state = ?, ts_start = ?, ts_end = ?, '
                    'payload_json = ?, resolved_at = ? WHERE id = ?',
                    (
                        IssueState.OPEN,
                        ts_start,
                        ts_end,
                        payload_json,
                        _resolved_at_for(IssueState.OPEN),
                        issue_id,
                    ),
                )
                return issue_id, IssueState.OPEN

            write_cursor.execute(
                'UPDATE data_issues SET ts_start = ?, ts_end = ?, payload_json = ? '
                'WHERE id = ?',
                (ts_start, ts_end, payload_json, issue_id),
            )
            return issue_id, existing_state

    def resolve_superseded_negative_balance_issues(self, assets: frozenset[str]) -> None:
        """Resolve negative-balance issues for assets now handled as rebasing tokens."""
        if len(assets) == 0:
            return

        resolved_at = _resolved_at_for(IssueState.RESOLVED)
        sources_clause, sources = _source_states_clause(IssueState.RESOLVED)
        with self.db.user_write() as write_cursor:
            self.check_accounting_revision()
            for chunk, placeholders in get_query_chunks(data=list(assets)):
                write_cursor.execute(
                    'UPDATE data_issues SET state = ?, resolved_at = ? WHERE kind = ? '
                    f'AND asset IN ({placeholders}) AND {sources_clause}',
                    [
                        IssueState.RESOLVED,
                        resolved_at,
                        IssueKind.NEGATIVE_BALANCE,
                        *chunk,
                        *sources,
                    ],
                )

    def report_current_balance_mismatch(
            self,
            location: str,
            location_label: str,
            asset: str,
            payload: CurrentBalanceMismatchIssuePayload,
            ts_start: int,
            ts_end: int,
    ) -> IssueState | str:
        """Write or refresh the mismatch issue of a wallet bucket and return its resulting state.

        An unresolved issue whose divergence grew is made open again for a new attempt, since the
        earlier attempt did not account for the larger difference. Dismissed issues are untouched.
        """
        previous_delta: FVal | None = None
        if len(existing := self.list_issues(DataIssueFilters(
            kind=IssueKind.CURRENT_BALANCE_MISMATCH,
            location=location,
            location_label=location_label,
            protocol='',
            asset=asset,
        ))) != 0 and existing[0].state == IssueState.UNRESOLVED:
            previous_delta = FVal(existing[0].payload['delta'])

        issue_id, state = self.write_issue_with_state(
            kind=IssueKind.CURRENT_BALANCE_MISMATCH,
            location=location,
            location_label=location_label,
            protocol=None,
            asset=asset,
            payload=payload,
            ts_start=ts_start,
            ts_end=ts_end,
        )
        if previous_delta is not None and abs(FVal(payload['delta'])) > abs(previous_delta):
            _validate_state_transition(state, IssueState.OPEN)
            with self.db.user_write() as write_cursor:
                write_cursor.execute(
                    'UPDATE data_issues SET state = ?, resolved_at = ? WHERE id = ? AND state = ?',
                    (IssueState.OPEN, _resolved_at_for(IssueState.OPEN), issue_id, state),
                )
            return IssueState.OPEN

        return state

    def resolve_current_balance_mismatch(
            self,
            location: str,
            location_label: str,
            asset: str,
    ) -> None:
        """Resolve, attributed to the system, a mismatch that is back within tolerance."""
        sources_clause, sources = _source_states_clause(IssueState.RESOLVED)
        with self.db.user_write() as write_cursor:
            write_cursor.execute(
                'UPDATE data_issues SET state = ?, resolved_at = ?, '
                "payload_json = json_set(payload_json, '$.resolution', json(?)) "
                "WHERE kind = ? AND location = ? AND location_label = ? AND protocol = '' "
                f'AND asset = ? AND {sources_clause}',
                (
                    IssueState.RESOLVED,
                    _resolved_at_for(IssueState.RESOLVED),
                    json.dumps({'reason': 'within_tolerance'}),
                    IssueKind.CURRENT_BALANCE_MISMATCH,
                    location,
                    location_label,
                    asset,
                    *sources,
                ),
            )

    def resolve_event_issues_except(
            self,
            kind: IssueKind,
            still_active_ids: set[int] | None = None,
            *,
            still_active_keys: set[EventIssueKey] | None = None,
            from_ts: int | None = None,
            to_ts: int | None = None,
    ) -> None:
        """Resolve unseen event issues unless a historical balance stop still backs them.

        Cost basis and historical balances can see different events and report the same kind.
        An event missing from the cost basis pass does not clear a balance stop's issue.
        When `still_active_keys` is provided, rows are matched on their full natural key
        `(location, location_label, protocol, asset, event_identifier)` so editing an event's
        asset or bucket resolves the superseded row instead of stranding it.
        When `from_ts` / `to_ts` are given, only issues with `ts_start >= from_ts` and
        `ts_start < to_ts` are eligible to be auto-resolved.
        """
        if still_active_ids is None and still_active_keys is None:
            raise ValueError('Either still_active_ids or still_active_keys must be provided')

        sources_clause, sources = _source_states_clause(IssueState.RESOLVED)
        select_query = (
            'SELECT id, location, location_label, protocol, asset, event_identifier, '
            'auto_remediation_attempts_json '
            f'FROM data_issues WHERE kind = ? AND {sources_clause}'
        )
        if kind == IssueKind.INVALID_EVENT_AMOUNT:
            select_query += (
                ' AND NOT EXISTS (SELECT 1 FROM bucket_processing_stops s '
                'WHERE s.location = data_issues.location '
                'AND s.location_label = data_issues.location_label '
                'AND s.protocol = data_issues.protocol AND s.asset = data_issues.asset '
                'AND s.event_identifier = data_issues.event_identifier '
                'AND s.issue_kind = data_issues.kind)'
            )
        select_bindings: list[Any] = [kind, *sources]
        if from_ts is not None:
            select_query += ' AND ts_start >= ?'
            select_bindings.append(from_ts)
        if to_ts is not None:
            select_query += ' AND ts_start < ?'
            select_bindings.append(to_ts)

        resolved_at = _resolved_at_for(IssueState.RESOLVED)
        with self.db.user_write() as write_cursor:
            self.check_accounting_revision()
            ids_to_resolve = [
                issue_id
                for (
                    issue_id,
                    location,
                    location_label,
                    protocol,
                    asset,
                    event_id,
                    attempts_json,
                ) in write_cursor.execute(select_query, select_bindings)
                if (
                    get_pending_remediation_verification(json.loads(attempts_json)) is None and (
                        (still_active_keys is not None and (
                            location, location_label, protocol, asset, event_id,
                        ) not in still_active_keys) or
                        (still_active_keys is None and still_active_ids is not None and (
                            event_id not in still_active_ids
                        ))
                    )
                )
            ]
            for chunk, placeholders in get_query_chunks(data=ids_to_resolve):
                write_cursor.execute(
                    f'UPDATE data_issues SET state = ?, resolved_at = ? '
                    f'WHERE id IN ({placeholders})',
                    [IssueState.RESOLVED, resolved_at, *chunk],
                )

    def resolve_unmatched_bridge_issues_except(self, still_unmatched_ids: set[int]) -> None:
        """Resolve unmatched bridge issues whose event is no longer unmatched."""
        self.resolve_event_issues_except(
            kind=IssueKind.UNMATCHED_BRIDGE,
            still_active_ids=still_unmatched_ids,
        )

    def reset_orphaned_remediations(self) -> None:
        """Make remediation rows left by a previous process retryable after login."""
        # At login no remediation tasks are running yet. Avoid marking a clean DB as edited.
        with self.db.conn.read_ctx() as cursor:
            if cursor.execute(
                'SELECT 1 FROM data_issues WHERE state=? LIMIT 1',
                (IssueState.AUTO_REMEDIATING,),
            ).fetchone() is None:
                return

        _validate_state_transition(IssueState.AUTO_REMEDIATING, IssueState.UNRESOLVED)
        with self.db.user_write() as write_cursor:
            write_cursor.execute(
                'UPDATE data_issues SET state = ?, resolved_at = ? WHERE state = ?',
                (
                    IssueState.UNRESOLVED,
                    _resolved_at_for(IssueState.UNRESOLVED),
                    IssueState.AUTO_REMEDIATING,
                ),
            )

    def resolve_event_issues(
            self,
            kind: IssueKind,
            issues: list[tuple[str, str | None, str | None, str, int]],
    ) -> None:
        """Resolve event-scoped issues whose buckets processed successfully."""
        if len(issues) == 0:
            return

        resolved_at = _resolved_at_for(IssueState.RESOLVED)
        sources_clause, sources = _source_states_clause(IssueState.RESOLVED)
        with self.db.user_write() as write_cursor:
            self.check_accounting_revision()
            write_cursor.executemany(
                'UPDATE data_issues SET state = ?, resolved_at = ? WHERE kind = ? '
                'AND location = ? AND location_label = ? AND protocol = ? AND asset = ? '
                f'AND event_identifier = ? AND {sources_clause}',
                [(
                    IssueState.RESOLVED,
                    resolved_at,
                    kind,
                    location,
                    location_label or '',
                    protocol or '',
                    asset,
                    event_identifier,
                    *sources,
                ) for location, location_label, protocol, asset, event_identifier in issues],
            )

    def delete_issues_for_assets(
            self,
            assets: Sequence[str],
            write_cursor: DBCursor | None = None,
    ) -> int:
        """Delete all persisted data issues for the given asset identifiers.

        All persisted rows for the asset—including dismissed and resolved rows—are
        intentionally deleted when an asset is ignored or marked as spam so ignored/spam
        tokens do not linger in filtered views or keep ``baselineTotal`` non-zero
        (preventing the all-clear state). Un-ignoring the asset later re-evaluates it
        cleanly from scratch.

        Returns the number of deleted rows.
        """
        asset_ids = list(dict.fromkeys(asset for asset in assets if asset))
        if len(asset_ids) == 0:
            return 0

        def _delete(cursor: DBCursor) -> int:
            deleted = 0
            for chunk, placeholders in get_query_chunks(data=asset_ids):
                cursor.execute(
                    f'DELETE FROM data_issues WHERE asset IN ({placeholders})',
                    chunk,
                )
                deleted += cursor.rowcount
            return deleted

        if write_cursor is not None:
            return _delete(write_cursor)

        with self.db.user_write() as cursor:
            return _delete(cursor)

    @staticmethod
    def inbox_query(cursor: DBCursor, query: DataIssuesFilterQuery) -> DataIssuesFilterQuery:
        """Quiet recurring Circles price gaps in the inbox without resolving them.

        An open price gap can make a later sale provisional. Report, asset and event
        lookups must still expose the underlying issue and its manual price action.
        The all-states total keeps the inbox filters available even if only these gaps remain.
        """
        if not query.allows_kind(IssueKind.MISSING_PRICE) or any(
            isinstance(fil, DBJsonIntSetFilter) or
            (isinstance(fil, DBEqualsFilter) and fil.column in ('asset', 'state')) or
            (isinstance(fil, DBMultiStringFilter) and fil.column == 'state' and
             set(fil.values) == set(IssueState))
            for fil in query.filters
        ):
            return query

        # History events reference assets.identifier. A prefix range on its primary key
        # avoids scanning every open price issue for each summary count.
        wrappers = [
            asset for (asset,) in cursor.execute(
                'SELECT identifier FROM assets WHERE identifier GLOB ?',
                (f'{GNOSIS_ERC20_PREFIX}*',),
            ) if is_circles_wrapper(asset)
        ]
        if not wrappers:
            return query

        return replace(query, filters=[*query.filters, DBNestedFilter(and_op=False, filters=[
            DBNotEqualFilter(column='kind', value=IssueKind.MISSING_PRICE),
            DBIgnoreValuesFilter(column='state', values=OPEN_ISSUE_STATES),
            DBIgnoreValuesFilter(column='asset', values=wrappers),
        ])])

    def list_issues(
            self,
            filters: DataIssueFilters | DataIssuesFilterQuery | None = None,
            cursor: DBCursor | None = None,
    ) -> list[DataIssue]:
        query = f'SELECT * FROM ({DATA_ISSUE_SELECT_QUERY})'
        where_parts: list[str] = []
        bindings: list[Any] = []
        if isinstance(filters, DataIssuesFilterQuery):
            filterstr, bindings = filters.prepare()
            query += f' {filterstr}'
        else:
            if filters is not None:
                for column, value in (
                    ('kind', filters.kind),
                    ('state', filters.state),
                    ('location', filters.location),
                    ('location_label', filters.location_label),
                    ('protocol', filters.protocol),
                    ('asset', filters.asset),
                ):
                    if value is not None:
                        where_parts.append(f'{column} = ?')
                        bindings.append(value)

            if len(where_parts) != 0:
                query += ' WHERE ' + ' AND '.join(where_parts)
            query += ' ORDER BY ts_start DESC, id DESC'

        cursor_ctx = nullcontext(cursor) if cursor is not None else self.db.conn.read_ctx()
        with cursor_ctx as read_cursor:
            read_cursor.execute(query, bindings)
            return [_row_to_data_issue(row) for row in read_cursor]

    def list_report_issues(
            self,
            dependencies: PnlPriceDependencies,
            cursor: DBCursor,
            query: DataIssuesFilterQuery,
    ) -> tuple[list[DataIssue], int, dict[int, MissingPriceImpact]]:
        """Prioritize price-only results before pagination. Keep mixed inboxes chronological."""
        if not query.filters_only_kind(IssueKind.MISSING_PRICE):
            entries = self.list_issues(query, cursor=cursor)
            return entries, self.count_issues(query, cursor=cursor), {
                entry.id: impact for entry in entries
                if entry.kind == IssueKind.MISSING_PRICE and
                (impact := dependencies.impact(entry.event_identifier)) is not None
            }

        # Fetch only IDs for ranking. The stable sort preserves newest-first order on ties.
        filters, bindings = query.prepare(with_pagination=False)
        impacts: dict[int, MissingPriceImpact] = {}
        counts: dict[int, int] = {}
        for issue_id, event_id in cursor.execute(
            f'SELECT id, event_identifier FROM data_issues {filters}', bindings,
        ):
            if (impact := dependencies.impact(event_id)) is not None:
                impacts[issue_id] = impact
                counts[issue_id] = impact['affected_events_count']
            else:
                counts[issue_id] = 0

        ids = sorted(counts, key=counts.__getitem__, reverse=True)
        if (page := query.pagination) is not None:
            start = max(page.offset or 0, 0)
            ids = ids[start:start + page.limit if page.limit and page.limit > 0 else None]

        # Fetch only the requested page's payloads in the same read snapshot.
        entries = self.list_issues(DataIssuesFilterQuery.make(issue_ids=ids), cursor=cursor)
        entries.sort(key=lambda entry: counts[entry.id], reverse=True)
        return entries, len(counts), impacts

    def count_issues(
            self,
            filter_query: DataIssuesFilterQuery,
            cursor: DBCursor | None = None,
    ) -> int:
        filterstr, bindings = filter_query.prepare(with_pagination=False, with_order=False)
        cursor_ctx = nullcontext(cursor) if cursor is not None else self.db.conn.read_ctx()
        with cursor_ctx as read_cursor:
            return read_cursor.execute(
                f'SELECT COUNT(*) FROM data_issues {filterstr}',
                bindings,
            ).fetchone()[0]

    def get_issue(self, issue_id: int, cursor: DBCursor | None = None) -> DataIssue:
        cursor_ctx = nullcontext(cursor) if cursor is not None else self.db.conn.read_ctx()
        with cursor_ctx as read_cursor:
            return self._get_issue_with_cursor(read_cursor, issue_id)

    @staticmethod
    def _get_issue_with_cursor(cursor: DBCursor, issue_id: int) -> DataIssue:
        """Read an issue through `cursor`.

        A writer that derives its update from the stored row must pass its own write
        cursor: read under a separate read context, the row can be changed by another
        writer before the update executes, which then overwrites that change.
        """
        row = cursor.execute(
            f'SELECT * FROM ({DATA_ISSUE_SELECT_QUERY}) WHERE id = ?',
            (issue_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f'Data issue with id {issue_id} not found')
        return _row_to_data_issue(row)

    def update_state(
            self,
            issue_id: int,
            state: IssueState,
            attempt: Mapping[str, Any] | None = None,
            resolution: dict[str, Any] | None = None,
            expected_state: IssueState | None = None,
    ) -> DataIssue:
        """Move an issue to `state`, optionally recording an attempt and a resolution.

        The stored row is read, validated and updated in one write transaction, so the
        transition is always checked against the state it replaces.

        May raise:
        - NotFoundError if the issue does not exist
        - InputError if the transition is not allowed, or if `expected_state` is given
        and the issue is no longer in it
        """
        with self.db.user_write() as write_cursor:
            issue = self._get_issue_with_cursor(write_cursor, issue_id)
            _check_expected_state(issue, expected_state)
            _validate_state_transition(issue.state, state)

            attempts = issue.auto_remediation_attempts
            if attempt is not None:
                attempts = _with_remediation_attempt(attempts, attempt)

            payload = issue.payload
            if resolution is not None:
                payload = {**payload, 'resolution': resolution}

            row = write_cursor.execute(
                'UPDATE data_issues SET state = ?, auto_remediation_attempts_json = ?, '
                'payload_json = ?, resolved_at = ? WHERE id = ? RETURNING '
                f'{DATA_ISSUE_COLUMNS}',
                (
                    state,
                    json.dumps(attempts, separators=(',', ':')),
                    json.dumps(payload, separators=(',', ':')),
                    _resolved_at_for(state),
                    issue_id,
                ),
            ).fetchone()
        return _row_to_data_issue(row, previous=issue)

    def append_auto_remediation_attempt(
            self,
            issue_id: int,
            attempt: Mapping[str, Any],
            resolution: dict[str, Any] | None = None,
            expected_state: IssueState | None = None,
    ) -> DataIssue:
        """Record an attempt, and optionally a resolution, without changing the state.

        The stored row is read, checked and updated in one write transaction, so nothing
        is written to an issue that left `expected_state`.

        May raise:
        - NotFoundError if the issue does not exist
        - InputError if `expected_state` is given and the issue is no longer in it
        """
        with self.db.user_write() as write_cursor:
            issue = self._get_issue_with_cursor(write_cursor, issue_id)
            _check_expected_state(issue, expected_state)
            payload = (
                issue.payload if resolution is None else
                {**issue.payload, 'resolution': resolution}
            )
            row = write_cursor.execute(
                'UPDATE data_issues SET auto_remediation_attempts_json = ?, payload_json = ? '
                'WHERE id = ? '
                f'RETURNING {DATA_ISSUE_COLUMNS}',
                (
                    json.dumps(
                        _with_remediation_attempt(issue.auto_remediation_attempts, attempt),
                        separators=(',', ':'),
                    ),
                    json.dumps(payload, separators=(',', ':')),
                    issue_id,
                ),
            ).fetchone()
        return _row_to_data_issue(row, previous=issue)

    def dismiss(self, issue_id: int) -> DataIssue:
        with self.db.user_write() as write_cursor:
            issue = self._get_issue_with_cursor(write_cursor, issue_id)
            if issue.state == IssueState.DISMISSED:
                return issue

            _validate_state_transition(issue.state, IssueState.DISMISSED)
            payload = dict(issue.payload)
            payload.pop('resolution', None)
            row = write_cursor.execute(
                'UPDATE data_issues SET state = ?, payload_json = ?, resolved_at = ? '
                f'WHERE id = ? RETURNING {DATA_ISSUE_COLUMNS}',
                (
                    IssueState.DISMISSED,
                    json.dumps(payload, separators=(',', ':')),
                    _resolved_at_for(IssueState.DISMISSED),
                    issue_id,
                ),
            ).fetchone()
            if _is_standalone_swap_disposition(issue, _resolution_disposition(issue.payload)):
                _mark_cost_basis_stale_for_issue(write_cursor, issue)
        return _row_to_data_issue(row, previous=issue)

    def resolve_manually(
            self,
            issue_id: int,
            note: str | None = None,
            disposition: str | None = None,
    ) -> DataIssue:
        resolution: dict[str, Any] = {'manual': True}
        if disposition is not None:
            resolution['disposition'] = disposition
        if note is not None:
            resolution['note'] = note

        with self.db.user_write() as write_cursor:
            issue = self._get_issue_with_cursor(write_cursor, issue_id)
            if (
                disposition is not None and
                issue.kind != MANUAL_RESOLVE_DISPOSITIONS.get(disposition)
            ):
                raise InputError(
                    f'Disposition {disposition!r} is not valid for {issue.kind} data issues',
                )
            if issue.state == IssueState.DISMISSED:
                raise InputError(
                    f'Cannot resolve a dismissed data issue. Current state is {issue.state}',
                )
            if issue.state == IssueState.RESOLVED:
                raise InputError(
                    'Cannot resolve an already resolved data issue. '
                    f'Current state is {issue.state}',
                )

            _validate_state_transition(issue.state, IssueState.RESOLVED)
            row = write_cursor.execute(
                'UPDATE data_issues SET state = ?, payload_json = ?, resolved_at = ? '
                f'WHERE id = ? RETURNING {DATA_ISSUE_COLUMNS}',
                (
                    IssueState.RESOLVED,
                    json.dumps({**issue.payload, 'resolution': resolution}, separators=(',', ':')),
                    _resolved_at_for(IssueState.RESOLVED),
                    issue_id,
                ),
            ).fetchone()
            if _is_standalone_swap_disposition(issue, disposition):
                _mark_cost_basis_stale_for_issue(write_cursor, issue)
        return _row_to_data_issue(row, previous=issue)

    def reopen(self, issue_id: int) -> DataIssue:
        """Reopen a previously resolved or dismissed issue, clearing its resolution metadata.

        Marks cost basis stale at ``issue.ts_start`` when undoing a standalone swap disposition
        or reopening a non-manually-resolved (auto-resolved or dismissed) cost-basis issue so
        the next pass re-evaluates it.
        """
        with self.db.user_write() as write_cursor:
            issue = self._get_issue_with_cursor(write_cursor, issue_id)
            if issue.state not in {IssueState.RESOLVED, IssueState.DISMISSED}:
                raise InputError(
                    f'Cannot reopen a data issue in state {issue.state}. '
                    'Only resolved or dismissed issues can be reopened',
                )

            _validate_state_transition(issue.state, IssueState.OPEN)
            payload = dict(issue.payload)
            payload.pop('resolution', None)
            row = write_cursor.execute(
                'UPDATE data_issues SET state = ?, payload_json = ?, resolved_at = ? '
                f'WHERE id = ? RETURNING {DATA_ISSUE_COLUMNS}',
                (
                    IssueState.OPEN,
                    json.dumps(payload, separators=(',', ':')),
                    _resolved_at_for(IssueState.OPEN),
                    issue_id,
                ),
            ).fetchone()
            if (
                _is_standalone_swap_disposition(issue, _resolution_disposition(issue.payload)) or
                (issue.kind in COST_BASIS_ISSUE_KINDS and not _is_manual_resolution(issue.payload))
            ):
                _mark_cost_basis_stale_for_issue(write_cursor, issue)
        return _row_to_data_issue(row, previous=issue)

    def retry_auto_remediation(self, issue_id: int) -> tuple[DataIssue, bool]:
        issue = self.get_issue(issue_id)
        if issue.kind not in {IssueKind.REBASING_TOKEN, IssueKind.UNMATCHED_EXCHANGE_TRANSFER}:
            raise InputError(f'Auto-remediation is not supported for {issue.kind} data issues')
        if issue.state == IssueState.AUTO_REMEDIATING:
            return issue, False
        if issue.state not in {IssueState.OPEN, IssueState.UNRESOLVED}:
            raise InputError(
                f'Cannot retry auto-remediation for a {issue.state} data issue',
            )

        return self.update_state(issue_id, IssueState.AUTO_REMEDIATING), True

    @staticmethod
    def _get_stored_issue_by_natural_key(
            cursor: DBCursor,
            kind: str,
            location: str,
            location_label: str,
            protocol: str,
            asset: str,
            event_identifier: int | None,
    ) -> tuple[int, str, int, int, str]:
        """Return the id, state, ts_start, ts_end and payload JSON of the issue with this key."""
        query = (
            'SELECT id, state, ts_start, ts_end, payload_json FROM data_issues WHERE kind = ? '
            'AND location = ? AND location_label = ? AND protocol = ? AND asset = ? AND '
        )
        bindings: tuple[Any, ...] = (kind, location, location_label, protocol, asset)
        if event_identifier is None:
            query += 'event_identifier IS NULL'
        else:
            query += 'event_identifier = ?'
            bindings += (event_identifier,)

        if (row := cursor.execute(query, bindings).fetchone()) is None:
            raise NotFoundError('Expected existing data issue after upsert conflict')
        return row
