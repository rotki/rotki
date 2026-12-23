from typing import TYPE_CHECKING

from rotkehlchen.types import EventMetricKey

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor


def latest_balance_metrics(
        cursor: DBCursor,
        filters: str,
        bindings: Sequence,
) -> DBCursor:
    """Return one balance per bucket, including zero, in replay order.

    Filters must constrain only bucket identity and timestamp. Use the covering index to
    find the last timestamp, then break ties only among events at that timestamp. The
    legacy sort_key can cross timestamps and cannot distinguish equal sequence indexes.
    """
    metric_key = EventMetricKey.BALANCE.serialize()
    return cursor.execute(
        f"""WITH latest AS (
                SELECT location, location_label, protocol, asset, MAX(timestamp) AS last_ts
                FROM event_metrics em WHERE metric_key = ? {filters}
                GROUP BY location, location_label, protocol, asset
            )
            SELECT m.location, m.location_label, m.protocol, m.asset, m.metric_value,
                   m.event_identifier, m.timestamp
            FROM latest b JOIN event_metrics m ON m.id = (
                SELECT id FROM event_metrics
                WHERE metric_key = ? AND location = b.location AND asset = b.asset
                    AND location_label IS b.location_label AND protocol IS b.protocol
                    AND timestamp = b.last_ts
                ORDER BY sequence_index DESC, event_identifier DESC, id DESC LIMIT 1
            )""",
        (metric_key, *bindings, metric_key),
    )
