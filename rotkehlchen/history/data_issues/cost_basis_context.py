"""Read-time root-cause context and bucket summaries for ``missing_cost_basis`` issues.

Unlike ``historical_balances`` (which stops at the first shortfall per bucket and writes one
``bucket_processing_stops`` row), ``cost_basis`` continues with zero-basis fallback and emits
a new ``missing_cost_basis`` issue for every subsequent spend or fee in that bucket. This module
correlates active ``missing_cost_basis`` issues per canonical bucket key
``(location, location_label, protocol, asset)`` with:

- The earliest active ``missing_cost_basis`` shortfall in the bucket (across full history).
- The profile-wide count of active ``missing_cost_basis`` issues in that bucket.
- Any authoritative ``negative_balance`` row in ``bucket_processing_stops`` for that bucket
  (and its active ``negative_balance`` issue ID when one exists).
- Any active ``current_balance_mismatch`` issue on that bucket.

Drive each lookup from the target buckets. Reversing the join scans json_each once per issue.
"""
import json
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.constants import ZERO
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.event_metrics import BALANCE_REPLAY_SEQUENCE
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_state import BucketKey, make_bucket_key
from rotkehlchen.history.data_issues.constants import OPEN_ISSUE_STATES, IssueKind
from rotkehlchen.history.data_issues.types import (
    CostBasisBalanceMismatch,
    CostBasisBalanceStop,
    CostBasisRebaseReconciliation,
    CostBasisShortfallSummary,
    MissingCostBasisContext,
    MissingCostBasisGroup,
    MissingCostBasisSummary,
)
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import EventMetricKey

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import DataIssuesFilterQuery
    from rotkehlchen.history.data_issues.types import DataIssue

MAX_COST_BASIS_GROUPS: Final = 100
_OPEN_STATE_VALUES: Final[tuple[str, ...]] = tuple(state.value for state in OPEN_ISSUE_STATES)
_OPEN_STATE_PLACEHOLDERS: Final = ', '.join('?' for _ in _OPEN_STATE_VALUES)
_TARGET_BUCKETS_CTE: Final = """
WITH target_buckets(location, location_label, protocol, asset) AS (
    SELECT
        json_extract(value, '$[0]'),
        json_extract(value, '$[1]'),
        json_extract(value, '$[2]'),
        json_extract(value, '$[3]')
    FROM json_each(?)
)
"""


def _parse_json_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_uncovered_amount(payload_json: str) -> str | None:
    amount = _parse_json_dict(payload_json).get('uncovered_amount')
    return str(amount) if amount is not None else None


def _extract_observed_at_ms(payload_json: str, fallback_ts_ms: int) -> int:
    queried_at_ts = _parse_json_dict(payload_json).get('queried_at_ts')
    if isinstance(queried_at_ts, int):
        return queried_at_ts * 1000
    return fallback_ts_ms


def _bucket_key_for_issue(issue: DataIssue) -> BucketKey:
    return make_bucket_key(
        location=issue.location,
        location_label=issue.location_label,
        protocol=issue.protocol,
        asset=issue.asset,
    )


def get_missing_cost_basis_contexts(
        cursor: DBCursor,
        bucket_keys: Collection[BucketKey],
) -> dict[BucketKey, MissingCostBasisContext]:
    """Compute bucket-level root-cause context for each bucket key in three bounded queries."""
    unique_keys = list(dict.fromkeys(bucket_keys))
    if len(unique_keys) == 0:
        return {}

    buckets_json = json.dumps([list(key) for key in unique_keys], separators=(',', ':'))

    # Match the historical balance pass: timestamp, sequence index, then event identifier.
    first_positions: dict[BucketKey, tuple[int, int]] = {}
    shortfalls: dict[BucketKey, tuple[CostBasisShortfallSummary, int]] = {}
    for (
        location,
        location_label,
        protocol,
        asset,
        issue_id,
        event_identifier,
        ts_start,
        payload_json,
        open_count,
        sequence_index,
    ) in cursor.execute(
        f'{_TARGET_BUCKETS_CTE}, '
        'ranked AS ('
        '    SELECT '
        '        d.location, d.location_label, d.protocol, d.asset, '
        '        d.id, d.event_identifier, d.ts_start, d.payload_json, '
        f'        {BALANCE_REPLAY_SEQUENCE} AS sequence_index, '
        '        ROW_NUMBER() OVER ('
        '            PARTITION BY d.location, d.location_label, d.protocol, d.asset '
        f'            ORDER BY d.ts_start, {BALANCE_REPLAY_SEQUENCE}, '
        '                     he.identifier, d.id'
        '        ) AS rn, '
        '        COUNT(*) OVER ('
        '            PARTITION BY d.location, d.location_label, d.protocol, d.asset'
        '        ) AS open_count '
        '    FROM target_buckets tb '
        '    CROSS JOIN data_issues d INDEXED BY idx_data_issues_location_label_asset '
        '        ON d.location = tb.location '
        '        AND d.location_label = tb.location_label '
        '        AND d.protocol = tb.protocol '
        '        AND d.asset = tb.asset '
        '    LEFT JOIN history_events he ON he.identifier = d.event_identifier '
        f'    WHERE d.kind = ? AND d.state IN ({_OPEN_STATE_PLACEHOLDERS})'
        ') '
        'SELECT location, location_label, protocol, asset, '
        'id, event_identifier, ts_start, payload_json, open_count, '
        'sequence_index '
        'FROM ranked WHERE rn = 1',
        (buckets_json, IssueKind.MISSING_COST_BASIS.value, *_OPEN_STATE_VALUES),
    ):
        key = make_bucket_key(location, location_label, protocol, asset)
        if sequence_index is not None:
            first_positions[key] = (sequence_index, event_identifier)
        shortfalls[key] = (
            CostBasisShortfallSummary(
                issue_id=issue_id,
                event_identifier=event_identifier,
                timestamp=ts_start,
                uncovered_amount=_extract_uncovered_amount(payload_json),
            ),
            open_count,
        )

    if len(shortfalls) == 0:
        return {}

    active_buckets_json = json.dumps([list(key) for key in shortfalls], separators=(',', ':'))

    stops: dict[BucketKey, CostBasisBalanceStop] = {}
    for (
        location,
        location_label,
        protocol,
        asset,
        event_identifier,
        event_timestamp,
        negative_amount,
        group_identifier,
        sequence_index,
        stop_issue_id,
    ) in cursor.execute(
        f'{_TARGET_BUCKETS_CTE} '
        'SELECT '
        '    s.location, s.location_label, s.protocol, s.asset, '
        '    s.event_identifier, s.event_timestamp, s.negative_amount, '
        f'    he.group_identifier, {BALANCE_REPLAY_SEQUENCE}, '
        '    ('
        '        SELECT d.id FROM data_issues d '
        '        WHERE d.kind = s.issue_kind '
        f'       AND d.state IN ({_OPEN_STATE_PLACEHOLDERS}) '
        '        AND d.location = s.location '
        '        AND d.location_label = s.location_label '
        '        AND d.protocol = s.protocol '
        '        AND d.asset = s.asset '
        '        AND d.event_identifier = s.event_identifier '
        '        ORDER BY d.id DESC LIMIT 1'
        '    ) AS stop_issue_id '
        'FROM target_buckets tb '
        'CROSS JOIN bucket_processing_stops s '
        '    ON s.location = tb.location '
        '    AND s.location_label = tb.location_label '
        '    AND s.protocol = tb.protocol '
        '    AND s.asset = tb.asset '
        'LEFT JOIN history_events he ON he.identifier = s.event_identifier '
        'WHERE s.issue_kind IN (?, ?)',
        (
            active_buckets_json,
            *_OPEN_STATE_VALUES,
            IssueKind.NEGATIVE_BALANCE.value,
            IssueKind.REBASING_TOKEN.value,
        ),
    ):
        key = make_bucket_key(location, location_label, protocol, asset)
        first = shortfalls[key][0]
        # A deleted stop event has no position. A timestamp tie alone cannot prove causality.
        applies = event_timestamp < first['timestamp'] or (
            event_timestamp == first['timestamp'] and (
                event_identifier == first['event_identifier'] or (
                    sequence_index is not None and
                    (position := first_positions.get(key)) is not None and
                    (sequence_index, event_identifier) <= position
                )
            )
        )
        stops[key] = CostBasisBalanceStop(
            applies_to_first_shortfall=applies,
            issue_id=stop_issue_id,
            event_identifier=event_identifier,
            group_identifier=group_identifier,
            timestamp=event_timestamp,
            negative_amount=negative_amount,
        )

    mismatches: dict[BucketKey, CostBasisBalanceMismatch] = {}
    for (
        location,
        location_label,
        protocol,
        asset,
        mismatch_issue_id,
        ts_end,
        payload_json,
    ) in cursor.execute(
        f'{_TARGET_BUCKETS_CTE}, '
        'ranked_mismatches AS ('
        '    SELECT '
        '        d.location, d.location_label, d.protocol, d.asset, '
        '        d.id, d.ts_end, d.payload_json, '
        '        ROW_NUMBER() OVER ('
        '            PARTITION BY d.location, d.location_label, d.protocol, d.asset '
        '            ORDER BY d.ts_end DESC, d.id DESC'
        '        ) AS rn '
        '    FROM target_buckets tb '
        '    CROSS JOIN data_issues d INDEXED BY idx_data_issues_location_label_asset '
        '        ON d.location = tb.location '
        '        AND d.location_label = tb.location_label '
        '        AND d.protocol = tb.protocol '
        '        AND d.asset = tb.asset '
        f'    WHERE d.kind = ? AND d.state IN ({_OPEN_STATE_PLACEHOLDERS})'
        ') '
        'SELECT location, location_label, protocol, asset, id, ts_end, payload_json '
        'FROM ranked_mismatches WHERE rn = 1',
        (active_buckets_json, IssueKind.CURRENT_BALANCE_MISMATCH.value, *_OPEN_STATE_VALUES),
    ):
        key = make_bucket_key(location, location_label, protocol, asset)
        mismatches[key] = CostBasisBalanceMismatch(
            issue_id=mismatch_issue_id,
            observed_at=_extract_observed_at_ms(payload_json, ts_end),
        )

    return {
        key: MissingCostBasisContext(
            first_shortfall=first_shortfall,
            open_issues_count=open_count,
            balance_stop=stops.get(key),
            balance_mismatch=mismatches.get(key),
        )
        for key, (first_shortfall, open_count) in shortfalls.items()
    }


def _rebase_reconciliations(
        cursor: DBCursor,
        issues: Sequence[DataIssue],
) -> dict[int, CostBasisRebaseReconciliation]:
    """Compare open shortfalls with the one wallet measurement at their timestamp.

    The balance pass reconciles only after the last movement at a timestamp, which can
    even span several blocks. A measurement is shared by the affected issues, including
    rows outside the requested page. It cannot assign an acquisition to a particular spend.
    """
    targets = {
        (issue.location, issue.location_label, issue.asset, issue.ts_start)
        for issue in issues if issue.location_label and not issue.protocol
    }
    if len(targets) == 0:
        return {}

    # Start with exact indexed metric lookups. Only matched timestamps need a search
    # for sibling shortfalls. Discard stale, incomplete and ambiguous measurements.
    rows = cursor.execute(
        'WITH targets(location, label, asset, ts) AS ('
        "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), "
        "json_extract(value, '$[2]'), json_extract(value, '$[3]') FROM json_each(?)"
        '), measurements AS ('
        'SELECT m.id, m.location, m.location_label, m.asset, m.timestamp, m.event_identifier, '
        'm.metric_value, m.sequence_index FROM targets t CROSS JOIN event_metrics m '
        'ON m.metric_key=? AND m.location=t.location AND m.location_label=t.label '
        'AND m.protocol IS NULL AND m.asset=t.asset AND m.timestamp=t.ts '
        'WHERE NOT EXISTS (SELECT 1 FROM key_value_cache WHERE name IN (?, ?) '
        'AND CAST(value AS INTEGER)<=t.ts) '
        'AND NOT EXISTS (SELECT 1 FROM key_value_cache WHERE name=?) '
        'GROUP BY m.location, m.location_label, m.asset, m.timestamp HAVING COUNT(*)=1'
        ') SELECT m.id, m.event_identifier, m.timestamp, m.metric_value, d.id, d.payload_json, '
        f'({BALANCE_REPLAY_SEQUENCE}, he.identifier)<=(m.sequence_index, m.event_identifier) '
        'FROM measurements m CROSS JOIN history_events he ON he.timestamp=m.timestamp '
        'CROSS JOIN data_issues d INDEXED BY idx_data_issues_event_identifier '
        'ON d.event_identifier=he.identifier AND d.location=m.location '
        "AND d.location_label=m.location_label AND d.protocol='' AND d.asset=m.asset "
        'AND d.ts_start=m.timestamp AND d.kind=? '
        f'AND d.state IN ({_OPEN_STATE_PLACEHOLDERS}) '
        'WHERE EXISTS (SELECT 1 FROM event_metrics b WHERE b.event_identifier=m.event_identifier '
        'AND b.metric_key=? AND b.location=m.location AND b.location_label=m.location_label '
        'AND b.protocol IS NULL AND b.asset=m.asset AND b.timestamp=m.timestamp '
        'AND b.sequence_index=m.sequence_index) '
        'ORDER BY m.id',
        (
            json.dumps(list(targets)), EventMetricKey.REBASE_YIELD.serialize(),
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
            DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
            DBCacheStatic.INCOMPLETE_BALANCE_METRICS.value,
            IssueKind.MISSING_COST_BASIS.value, *_OPEN_STATE_VALUES,
            EventMetricKey.BALANCE.serialize(),
        ),
    )
    result: dict[int, CostBasisRebaseReconciliation] = {}
    for (_, event_id, timestamp, delta), group in groupby(rows, key=itemgetter(0, 1, 2, 3)):
        # A spend with no known block can follow the last verified balance. Keep
        # it in the group so even a one-row page withholds the partial comparison.
        shortfalls = {
            row[4]: _extract_uncovered_amount(row[5]) if row[6] else None for row in group
        }
        try:
            adjustment = FVal(delta)
            amounts = [FVal(amount) for amount in shortfalls.values() if amount is not None]
        except ValueError:
            continue  # Malformed legacy quantities cannot support a comparison.
        if (
            len(amounts) != len(shortfalls) or not adjustment.num.is_finite() or
            any(not amount.num.is_finite() or amount <= ZERO for amount in amounts)
        ):
            continue

        uncovered = sum(amounts, ZERO)
        reconciliation = CostBasisRebaseReconciliation(
            event_identifier=event_id,
            timestamp=timestamp,
            adjustment=str(adjustment),
            uncovered_amount=str(uncovered),
            unexplained_amount=str(max(ZERO, uncovered - max(ZERO, adjustment))),
            shortfalls_count=len(shortfalls),
        )
        for issue_id in shortfalls:
            result[issue_id] = reconciliation
    return result


def get_missing_cost_basis_contexts_for_issues(
        cursor: DBCursor,
        issues: Sequence[DataIssue],
        precomputed: dict[BucketKey, MissingCostBasisContext] | None = None,
) -> dict[int, MissingCostBasisContext]:
    """Resolve ``missing_cost_basis_context`` keyed by issue ID for active cost-basis issues."""
    active_basis_issues = [
        issue for issue in issues
        if issue.kind == IssueKind.MISSING_COST_BASIS and issue.state in OPEN_ISSUE_STATES
    ]
    if len(active_basis_issues) == 0:
        return {}

    bucket_contexts = dict(precomputed) if precomputed is not None else {}
    missing_keys = [
        key for issue in active_basis_issues
        if (key := _bucket_key_for_issue(issue)) not in bucket_contexts
    ]
    if len(missing_keys) != 0:
        bucket_contexts.update(get_missing_cost_basis_contexts(cursor, missing_keys))

    reconciliations = _rebase_reconciliations(cursor, active_basis_issues)
    result: dict[int, MissingCostBasisContext] = {}
    for issue in active_basis_issues:
        if (context := bucket_contexts.get(_bucket_key_for_issue(issue))) is not None:
            if (measurement := reconciliations.get(issue.id)) is not None:
                context = {**context, 'rebase_reconciliation': measurement}
            result[issue.id] = context
    return result


def get_missing_cost_basis_summary(
        cursor: DBCursor,
        query: DataIssuesFilterQuery,
) -> tuple[MissingCostBasisSummary, dict[BucketKey, MissingCostBasisContext]]:
    """Aggregate matching active ``missing_cost_basis`` issues by bucket before pagination.

    Returns both the serialized summary (capped at ``MAX_COST_BASIS_GROUPS``) and the
    computed bucket contexts so page-row serialization can reuse them without extra queries.
    """
    filterstr, bindings = query.prepare(with_pagination=False, with_order=False)
    groups_count = 0
    bucket_counts: dict[BucketKey, int] = {}
    # Filters determine the counts, but ties depend on the earliest active issue across history.
    for location, label, protocol, asset, count, total in cursor.execute(
        'WITH matching AS ('
        '  SELECT location, location_label, protocol, asset, COUNT(*) AS issue_count '
        f' FROM data_issues {filterstr} '
        '  GROUP BY location, location_label, protocol, asset'
        ') '
        'SELECT m.*, COUNT(*) OVER () FROM matching m '
        'ORDER BY m.issue_count DESC, ('
        '  SELECT MIN(d.ts_start) FROM data_issues d '
        '  INDEXED BY idx_data_issues_location_label_asset '
        '  WHERE d.location = m.location AND d.location_label = m.location_label '
        '  AND d.protocol = m.protocol AND d.asset = m.asset '
        f' AND d.kind = ? AND d.state IN ({_OPEN_STATE_PLACEHOLDERS})'
        '), m.location, m.location_label, m.protocol, m.asset LIMIT ?',
        (*bindings, IssueKind.MISSING_COST_BASIS, *_OPEN_STATE_VALUES, MAX_COST_BASIS_GROUPS),
    ):
        groups_count = total
        bucket_counts[make_bucket_key(location, label, protocol, asset)] = count

    contexts = get_missing_cost_basis_contexts(cursor, bucket_counts.keys())
    groups: list[MissingCostBasisGroup] = []
    for key, matching_count in bucket_counts.items():
        location, location_label, protocol, asset = key
        ctx = contexts[key]
        groups.append(MissingCostBasisGroup(
            location=LocationIdentifier(location),
            location_label=location_label or None,
            protocol=protocol or None,
            asset=asset,
            matching_issues_count=matching_count,
            first_shortfall=ctx['first_shortfall'],
            balance_stop=ctx['balance_stop'],
            balance_mismatch=ctx['balance_mismatch'],
        ))

    return (
        MissingCostBasisSummary(
            groups_count=groups_count,
            groups=groups,
        ),
        contexts,
    )
