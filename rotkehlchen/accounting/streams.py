"""Materialize wallet accruals at economic boundaries for both accounting passes."""
import json
from bisect import bisect_right
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from typing import TYPE_CHECKING

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.decoding.superfluid.constants import CPT_SUPERFLUID
from rotkehlchen.chain.evm.decoding.superfluid.streams import verified_streams
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.streams import STREAM_PREFIX
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.streams import WalletStream


def _ordered(streams: list[WalletStream]) -> list[WalletStream]:
    """Fund wallets before moving their lots along chains of internal flows."""
    internal = {
        (s.sender, s.receiver): s for s in streams if s.sender_tracked and s.receiver_tracked
    }
    external = [s for s in streams if not (s.sender_tracked and s.receiver_tracked)]
    while True:
        graph: TopologicalSorter[str] = TopologicalSorter()
        for edge in internal.values():
            graph.add(edge.receiver, edge.sender)
        try:
            rank = {address: i for i, address in enumerate(graph.static_order())}
            break
        except CycleError as e:
            # Remove only circulation over the common interval. It changes no wallet
            # and processing it sequentially could spend more than any wallet owns.
            cycle = list(pairwise(e.args[1]))
            rate = min(internal[edge].rate for edge in cycle)
            for key in cycle:
                stream = internal[key]
                if stream.rate == rate:
                    del internal[key]
                else:
                    internal[key] = stream._replace(rate=stream.rate - rate)

    def priority(stream: WalletStream) -> tuple[int, str, str]:
        order = -1 if not stream.sender_tracked else (
            rank[stream.sender] if stream.receiver_tracked else len(rank)
        )
        return order, stream.sender, stream.receiver

    return sorted([*external, *internal.values()], key=priority)


def _settlements(cursor: DBCursor, streams: list[WalletStream]) -> dict[str, HistoryEvent]:
    """Cut all flows of an asset together. Other wallets can spend from its global lot pool.

    Balances sort by sequence and lots by group. Both must settle before ordinary events
    at the same instant, without mixing calculated rows into real transaction groups.
    """
    boundaries: defaultdict[str, set[int]] = defaultdict(set)
    internal_ends: defaultdict[str, set[int]] = defaultdict(set)
    for stream in streams:
        if stream.open_end and stream.sender_tracked and stream.receiver_tracked:
            internal_ends[stream.asset].add(stream.end)
        boundaries[stream.asset].add(stream.start)
        if not stream.open_end:
            boundaries[stream.asset].add(stream.end)
    for asset, instants in boundaries.items():
        instants.update(row[0] for row in cursor.execute(
            'SELECT timestamp FROM history_events WHERE asset=? AND type!=? '
            'AND group_identifier NOT GLOB ?',
            (asset, HistoryEventType.INFORMATIONAL.serialize(), STREAM_PREFIX + '*'),
        ))

    cuts = {asset: sorted(times) for asset, times in boundaries.items()}
    # An internal cycle may have different coverage limits on its edges. Align its
    # intervals without making a sync cutoff an income date for external receipts.
    internal_cuts = {
        asset: sorted(boundaries[asset] | ends) for asset, ends in internal_ends.items()
    }
    batches: defaultdict[tuple[str, int], list[WalletStream]] = defaultdict(list)
    for stream in sorted(streams):
        times = cuts[stream.asset]
        if stream.sender_tracked and stream.receiver_tracked:
            times = internal_cuts.get(stream.asset, times)
        start = stream.start
        for end in times[bisect_right(times, start):bisect_right(times, stream.end - 1)]:
            batches[stream.asset, end].append(stream._replace(start=start))
            start = end
        batches[stream.asset, stream.end].append(stream._replace(start=start))

    result = {}
    for (asset, end), batch in batches.items():
        for order, stream in enumerate(_ordered(batch)):
            if not stream.sender_tracked:
                kind = HistoryEventType.RECEIVE
            elif stream.receiver_tracked:
                kind = HistoryEventType.TRANSFER
            else:
                kind = HistoryEventType.SPEND

            group = f'{STREAM_PREFIX}{order:08}:{asset}:{stream.sender}:{stream.receiver}:{end}'
            result[group] = HistoryEvent(
                group_identifier=group,
                sequence_index=order - len(batch),
                timestamp=TimestampMS(end),
                location=stream.location,
                location_label=stream.sender if stream.sender_tracked else stream.receiver,
                asset=Asset(stream.asset),
                amount=stream.rate * (end - stream.start) / 1000,
                event_type=kind,
                event_subtype=(
                    HistoryEventSubType.REWARD if kind == HistoryEventType.RECEIVE else
                    HistoryEventSubType.NONE
                ),
                notes=f'Stream from {stream.sender} to {stream.receiver}',
                extra_data={
                    'stream_start': stream.start, 'stream_rate': str(stream.rate),
                    'sender': stream.sender, 'receiver': stream.receiver,
                    'provisional': end not in boundaries[asset],
                    'stream_underlying': stream.underlying,
                },
            )
    return result


def has_stream_history(cursor: DBCursor) -> bool:
    """Two indexed probes also catch removal of the final decoded change."""
    return cursor.execute(
        'SELECT 1 FROM chain_events_info WHERE counterparty=? '
        'UNION ALL SELECT 1 FROM history_events WHERE group_identifier GLOB ? LIMIT 1',
        (CPT_SUPERFLUID, STREAM_PREFIX + '*'),
    ).fetchone() is not None


def reconcile_streams(database: DBHandler, cursor: DBCursor) -> None:
    """Diff derived rows before reading stale markers. Keep stable ids and unaffected lots."""
    desired = _settlements(cursor, verified_streams(cursor, database.msg_aggregator))
    history = DBHistoryEvents(database)
    for identifier, group, sequence, kind, timestamp, amount, extra in cursor.execute(
        'SELECT h.identifier,h.group_identifier,h.sequence_index,h.type,h.timestamp,h.amount,'
        'h.extra_data '
        'FROM history_events h WHERE h.group_identifier GLOB ? AND h.sequence_index<0 '
        'AND EXISTS (SELECT 1 FROM history_events_mappings WHERE parent_identifier=h.identifier '
        'AND name=? AND value=?) AND json_valid(h.extra_data) '
        "AND json_type(h.extra_data,'$.stream_start')='integer'",
        (STREAM_PREFIX + '*', HISTORY_MAPPING_KEY_STATE,
         HistoryMappingState.SYNTHETIC.serialize_for_db()),
    ).fetchall():
        if (
            (event := desired.get(group)) is not None and
            event.sequence_index == sequence and event.timestamp == timestamp and
            event.event_type.serialize() == kind and str(event.amount) == amount and
            json.dumps(event.extra_data) == extra
        ):
            desired.pop(group, None)
        else:
            history.delete_events_and_track(cursor, 'WHERE identifier=?', (identifier,))

    for event in desired.values():
        history.add_history_event(
            cursor, event,
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.SYNTHETIC},
        )
