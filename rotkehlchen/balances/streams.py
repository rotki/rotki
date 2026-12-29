"""Project exact wallet amounts between sparse stream settlements."""
from collections import defaultdict
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import DAY_IN_MILLISECONDS, ZERO
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.fval import FVal
from rotkehlchen.history.streams import STREAM_PREFIX
from rotkehlchen.locations.types import LocationIdentifier
from rotkehlchen.types import EventMetricKey, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery

# CROSS JOIN starts with the indexed group prefix. Never interpolate a stopped bucket
# or a user-created row that happens to have a similar group name.
_INTERVALS: Final = """
    SELECT m.location,m.location_label,m.protocol,m.asset,h.timestamp AS end_ms,
        json_extract(h.extra_data,'$.stream_start') AS start,
        json_extract(h.extra_data,'$.stream_rate') AS rate,
        json_extract(h.extra_data,'$.sender') AS sender
    FROM history_events h CROSS JOIN event_metrics m ON m.event_identifier=h.identifier
    WHERE h.group_identifier GLOB ? AND h.sequence_index<0 AND h.timestamp>?
    AND h.ignored=0 AND m.metric_key=? AND json_valid(h.extra_data)
    AND EXISTS (SELECT 1 FROM history_events_mappings WHERE parent_identifier=h.identifier
        AND name=? AND value=?)
"""


def _bindings(after: int) -> tuple:
    return (
        STREAM_PREFIX + '*', after, EventMetricKey.BALANCE.serialize(),
        HISTORY_MAPPING_KEY_STATE, HistoryMappingState.SYNTHETIC.serialize_for_db(),
    )


def stream_deltas(
        cursor: DBCursor,
        at: Timestamp | None,
        filters: str,
        bindings: Sequence,
) -> dict[tuple[str, str, str | None, str], FVal]:
    """Only interpolate strictly inside an applied settlement. At its end the metric
    already includes the full amount. Project the requested time before applying the
    caller's location, account, protocol and asset filters.
    """
    if at is None:
        return {}

    timestamp = ts_sec_to_ms(at)
    deltas: dict[tuple[str, str, str | None, str], FVal] = {}
    for location, label, protocol, asset, start, rate, sender in cursor.execute(
        f"""SELECT location,location_label,protocol,asset,start,rate,sender FROM (
            SELECT *, ? AS timestamp FROM ({_INTERVALS})
        ) em WHERE start < ? {filters}""",
        (timestamp, *_bindings(timestamp), timestamp, *bindings),
    ):
        key = location, label, protocol, asset
        amount = FVal(rate) * (timestamp - start) / 1000
        deltas[key] = deltas.get(key, ZERO) + (-amount if label == sender else amount)
    return deltas


def stream_boundaries(
        cursor: DBCursor,
        filter_query: HistoricalBalancesFilterQuery,
) -> dict[tuple[LocationIdentifier, str, str | None, Asset], list[tuple[Timestamp, FVal]]]:
    """Bound a sparse series even when neither requested endpoint has a transaction."""
    filters, bindings = filter_query.prepare()
    result = defaultdict(list)
    bounds = filter_query.timestamp_filter
    for at in dict.fromkeys((bounds.from_ts, bounds.to_ts)):
        if at is None:
            continue
        for (location, label, protocol, asset), delta in stream_deltas(
            cursor, at, filters, bindings,
        ).items():
            row = cursor.execute(
                'SELECT metric_value FROM event_metrics WHERE metric_key=? AND location=? '
                'AND location_label=? AND protocol IS ? AND asset=? AND timestamp<=? '
                'ORDER BY timestamp DESC,sequence_index DESC,event_identifier DESC,id DESC '
                'LIMIT 1',
                (EventMetricKey.BALANCE.serialize(), location, label, protocol, asset,
                 ts_sec_to_ms(at)),
            ).fetchone()
            amount = delta if row is None else FVal(row[0]) + delta
            key = LocationIdentifier(location), label, protocol, Asset(asset)
            result[key].append((at, amount))
    return result


def apply_daily_streams(
        cursor: DBCursor,
        lower: TimestampMS,
        upper: TimestampMS,
        snapshots: dict[Timestamp, dict[str, FVal]],
) -> None:
    """Only expand days requested by the net value chart. Never persist daily events."""
    additions: defaultdict[Timestamp, dict[str, FVal]] = defaultdict(dict)
    for asset, label, sender, rate, start, end in cursor.execute(
        f'SELECT asset,location_label,sender,rate,start,end_ms FROM ({_INTERVALS}) WHERE start<?',
        (*_bindings(lower), upper),
    ):
        day = max(start, lower) // DAY_IN_MILLISECONDS * DAY_IN_MILLISECONDS
        while day <= upper:
            at = min(upper, day + DAY_IN_MILLISECONDS - 1000)
            if at >= end:
                break
            values = additions[ts_ms_to_sec(TimestampMS(day))]
            delta = FVal(rate) * (at - start) / 1000
            values[asset] = values.get(asset, ZERO) + (-delta if label == sender else delta)
            day += DAY_IN_MILLISECONDS

    if len(additions) == 0:
        return

    # Only settled metrics carry forward. Each day's projection is relative to that base.
    settled: dict[str, FVal] = {}
    original = snapshots.copy()
    snapshots.clear()
    for timestamp in sorted(original.keys() | additions.keys()):
        settled = original.get(timestamp, settled)
        snapshot = snapshots[timestamp] = settled.copy()
        for asset, delta in additions.get(timestamp, {}).items():
            snapshot[asset] = snapshot.get(asset, ZERO) + delta
