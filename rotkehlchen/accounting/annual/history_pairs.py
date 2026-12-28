"""Pair annual history legs using native event groups and persisted transfer links."""
from collections import defaultdict
from dataclasses import replace
from itertools import batched
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.matched_transfers import asset_movement_transit_bucket
from rotkehlchen.accounting.cost_basis.pools import aave_reserve
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.constants import ZERO
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import is_evm_or_evmlike_location
from rotkehlchen.tasks.bridges import MATCHED_BRIDGE_KEY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.accounting.annual.types import Movement
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.history_events import DBHistoryEvents
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


type TransferLinks = dict[int, set[tuple[int, int]]]

_CONVERSIONS: Final = {
    HistoryEventSubType.DEPOSIT_FOR_WRAPPED: 'wrap',
    HistoryEventSubType.RECEIVE_WRAPPED: 'wrap',
    HistoryEventSubType.RETURN_WRAPPED: 'unwrap',
    HistoryEventSubType.REDEEM_WRAPPED: 'unwrap',
}


def get_transfer_links(cursor: DBCursor, start: int, end: int) -> TransferLinks:
    """Keep dangling edges visible if a match crosses the period or an ignored group.

    Exchange-to-exchange matches are symmetric. A lone reverse edge can survive a
    rematch in older databases, as in cost_basis.matched_transfers.
    """
    links: TransferLinks = defaultdict(set)
    movement_type = HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize_for_db()
    for left, right, kind in cursor.execute(
        'SELECT l.left_event_id, l.right_event_id, l.link_type FROM history_event_links l '
        'JOIN history_events a ON a.identifier=l.left_event_id '
        'JOIN history_events b ON b.identifier=l.right_event_id '
        'WHERE ((a.timestamp>=? AND a.timestamp<?) OR (b.timestamp>=? AND b.timestamp<?)) '
        'AND (a.entry_type!=? OR b.entry_type!=? OR EXISTS ('
        'SELECT 1 FROM history_event_links r WHERE r.left_event_id=l.right_event_id '
        'AND r.right_event_id=l.left_event_id AND r.link_type=l.link_type))',
        (start * 1000, end * 1000, start * 1000, end * 1000, movement_type, movement_type),
    ):
        links[left].add((right, kind))
        links[right].add((left, kind))
    return links


def boundary_events(
        database: DBHistoryEvents,
        cursor: DBCursor,
        links: TransferLinks,
        events: Sequence[HistoryBaseEntry],
        start: int,
        end: int,
) -> list[HistoryBaseEntry]:
    """Read only missing linked counterparts. They validate transfers but never post here."""
    if not links:
        return []

    outside = links.keys() - {event.identifier for event in events}
    matched: list[HistoryBaseEntry] = []
    for ids, placeholders in get_query_chunks(sorted(outside)):
        # A second link wholly outside this year is invisible to get_transfer_links().
        for left, right, kind in cursor.execute(
            'SELECT left_event_id, right_event_id, link_type FROM history_event_links '
            f'WHERE left_event_id IN ({placeholders}) OR right_event_id IN ({placeholders})',
            (*ids, *ids),
        ):
            links[left].add((right, kind))
            links[right].add((left, kind))

        matched.extend(event for event in database.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                identifiers=list(ids),
                exclude_ignored_actions=True,
                exclude_fully_ignored_groups=True,
            ),
        ) if not start <= event.get_timestamp_in_sec() < end)
    return matched


def _record_transfer(
        legs: dict[int, Movement],
        spend: HistoryBaseEntry,
        receipt: HistoryBaseEntry,
        category: str,
        order: dict[int, int],
) -> None:
    """Only combine equal-time endpoints if no other movement can observe the balance."""
    out_id, in_id = spend.identifier, receipt.identifier
    assert out_id is not None and in_id is not None
    incoming = legs[in_id]
    outgoing = replace(
        legs[out_id],
        amount=incoming.amount,
        category=category,
        treatment='transfer',
        problem=(
            'Matched receipt comes before departure. Check timestamps and event order.'
            if receipt.timestamp < spend.timestamp else ''
        ),
        matched_ref=incoming.ref,
    )
    if spend.timestamp == receipt.timestamp and abs(order[in_id] - order[out_id]) == 1:
        legs[out_id] = replace(
            outgoing, destination=incoming.destination, source_ids=(out_id, in_id),
            source_keys=outgoing.source_keys + incoming.source_keys,
            source_details=outgoing.source_details + incoming.source_details,
        )
        del legs[in_id]
        return

    transit = asset_movement_transit_bucket(f'{out_id}->{in_id}')._replace(
        asset=spend.asset.identifier,
    )
    legs[out_id] = replace(
        outgoing, destination=transit, arrival_timestamp=incoming.timestamp,
    )
    legs[in_id] = replace(
        incoming,
        source=transit,
        category=category,
        treatment='transfer',
        matched_ref=outgoing.ref,
        problem=(
            'Matched receipt comes before departure. Check timestamps and event order.'
            if order[in_id] < order[out_id] else ''
        ),
    )


def _pair_transfers(
        events: Sequence[HistoryBaseEntry],
        legs: dict[int, Movement],
        links: TransferLinks,
        order: dict[int, int],
) -> dict[int, Movement]:
    """Process complete one-to-one matches. Return any implicit bridge fees by source ID."""
    fees: dict[int, Movement] = {}
    if not links:
        return fees

    endpoints: dict[int, HistoryBaseEntry] = {}
    for event in events:
        identifier = event.identifier
        assert identifier is not None
        if identifier not in links or identifier not in legs:
            continue
        if event.amount > ZERO:
            endpoints[identifier] = event
            legs[identifier] = replace(
                legs[identifier],
                problem='Expected one matching transfer leg in this period.',
            )

    for identifier, event in endpoints.items():
        if (
            (outgoing := legs.get(identifier)) is None or outgoing.source is None or
            outgoing.destination is not None or len(links[identifier]) != 1
        ):
            continue

        other_id, link_type = next(iter(links[identifier]))
        if (
            len(links[other_id]) != 1 or (other := endpoints.get(other_id)) is None or
            (incoming := legs.get(other_id)) is None or incoming.destination is None or
            incoming.source is not None
        ):
            continue

        if (
            link_type == HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db() and
            event.event_type == HistoryEventType.DEPOSIT and
            other.event_type == HistoryEventType.WITHDRAWAL and
            event.event_subtype == other.event_subtype == HistoryEventSubType.BRIDGE
        ):
            category = 'bridge'
        elif (
            link_type == HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db() and
            event.event_type == other.event_type == HistoryEventType.EXCHANGE_TRANSFER and
            event.event_subtype == HistoryEventSubType.SPEND and
            other.event_subtype == HistoryEventSubType.RECEIVE
        ):
            category = 'exchange transfer'
        else:
            continue

        if (difference := outgoing.amount - incoming.amount) != ZERO:
            # Only bridge matches record an implied fee for economically equivalent assets.
            # Exchange adjustments and non-unit conversions cannot be assumed to be fees.
            metadata = (event.extra_data or {}).get(MATCHED_BRIDGE_KEY)
            if category != 'bridge' or difference < ZERO or (
                event.asset != other.asset and
                (not isinstance(metadata, dict) or metadata.get('fee_amount') != str(difference))
            ):
                for leg_id in (identifier, other_id):
                    legs[leg_id] = replace(
                        legs[leg_id],
                        problem='Matched amounts differ. Reconcile both legs and any fees.',
                    )
                continue

            fees[identifier] = replace(
                outgoing,
                ref=f'{outgoing.ref}:fee',
                amount=difference,
                category='fee',
                treatment='expense',
                notes='Fee withheld from the bridged amount',
                problem='',
            )

        _record_transfer(legs, event, other, category, order)

    return fees


def _record_principal(
        legs: dict[int, Movement],
        spend: HistoryBaseEntry,
        receipt: HistoryBaseEntry,
        order: dict[int, int],
) -> None:
    """Recognize the claim at the wrapped leg, even when the underlying moves separately."""
    out_id, in_id = spend.identifier, receipt.identifier
    assert out_id is not None and in_id is not None
    outgoing, incoming = legs[out_id], legs[in_id]
    source, destination = outgoing.source, incoming.destination
    assert source is not None and destination is not None
    protocol = getattr(spend, 'counterparty', None)
    deposit = spend.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
    if (
        not isinstance(protocol, str) or not protocol.strip() or
        protocol != getattr(receipt, 'counterparty', None) or
        not source.location_label or source.location_label != destination.location_label or
        source.location != destination.location or spend.timestamp != receipt.timestamp or
        source.protocol != destination.protocol or source.protocol == protocol or
        source.asset == destination.asset or
        receipt.event_subtype != (
            HistoryEventSubType.RECEIVE_WRAPPED if deposit else HistoryEventSubType.REDEEM_WRAPPED
        )
    ):
        for identifier in (out_id, in_id):
            legs[identifier] = replace(
                legs[identifier],
                problem='Check lending pair assets, protocol, account, location and timestamp.',
            )
        return

    underlying_id, wrapped_id = (out_id, in_id) if deposit else (in_id, out_id)
    underlying = legs[underlying_id]
    wrapped = legs[wrapped_id]
    principal = underlying.bucket._replace(protocol=protocol)
    if protocol in (CPT_AAVE_V2, CPT_AAVE_V3) and is_evm_or_evmlike_location(principal.location):
        principal = aave_reserve(principal)
    if order[in_id] == order[out_id] + 1:
        posting_id, matched_ref = underlying_id, wrapped.ref
        settlement = underlying.bucket
        del legs[wrapped_id]
    else:
        posting_id, matched_ref = wrapped_id, underlying.ref
        settlement = asset_movement_transit_bucket(f'{out_id}->{in_id}')._replace(
            asset=underlying.bucket.asset,
        )
        legs[underlying_id] = replace(
            underlying,
            source=source if deposit else settlement,
            destination=settlement if deposit else destination,
            category='transfer',
            treatment='transfer',
            matched_ref=wrapped.ref,
            problem='',
        )

    legs[posting_id] = replace(
        legs[posting_id],
        amount=underlying.amount,
        source_ids=(out_id, in_id),
        source_keys=outgoing.source_keys + incoming.source_keys,
        source_details=outgoing.source_details + incoming.source_details,
        source=settlement if deposit else principal,
        destination=principal if deposit else settlement,
        category='principal deposit' if deposit else 'principal redemption',
        treatment='principal_in' if deposit else 'principal_out',
        matched_ref=matched_ref,
        wrapped_asset=wrapped.bucket.asset,
        wrapped_amount=wrapped.amount,
        problem='',
    )


def pair_movements(
        events: Sequence[HistoryBaseEntry],
        legs: dict[int, Movement],
        links: TransferLinks,
        *,
        principal_protocols: frozenset[str] = frozenset(),
) -> dict[int, Movement]:
    """Pair movements in place and return fees to emit alongside their source events.

    Include ignored or zero legs when determining pair boundaries. They cannot form a
    valid pair, but dropping them first could pair the surviving halves of two trades.
    """
    # Freeze order before combining any rows. Ignored and informational events do
    # not affect adjacency, but fees and other movements in the same millisecond do.
    order: dict[int, int] = {}
    groups: defaultdict[tuple[str, str], list[HistoryBaseEntry]] = defaultdict(list)
    for event in events:
        assert event.identifier is not None
        if event.identifier in legs:
            order[event.identifier] = len(order)
        if event.identifier in links or event.event_subtype == HistoryEventSubType.FEE:
            continue
        operation: str | None
        if event.event_type in (HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE):
            if event.event_subtype == HistoryEventSubType.NONE:
                continue
            operation = 'swap'
        elif event.event_type == HistoryEventType.MIGRATE:
            operation = 'migration'
        elif (operation := _CONVERSIONS.get(event.event_subtype)) is None:
            continue
        groups[event.group_identifier, operation].append(event)

    fees = _pair_transfers(events, legs, links, order)
    for (_, operation), group in groups.items():
        if len(group) % 2 != 0 or any(
            spend.maybe_get_direction() != EventDirection.OUT or
            receipt.maybe_get_direction() != EventDirection.IN or
            (operation == 'swap' and spend.event_type != receipt.event_type)
            for spend, receipt in batched(group, 2, strict=True)
        ):
            continue

        for spend, receipt in batched(group, 2, strict=True):
            out_id, in_id = spend.identifier, receipt.identifier
            assert out_id is not None and in_id is not None
            if (
                (outgoing := legs.get(out_id)) is None or outgoing.source is None or
                (incoming := legs.get(in_id)) is None or incoming.destination is None or
                spend.amount <= ZERO or receipt.amount <= ZERO
            ):
                continue
            if operation == 'swap':
                if spend.timestamp != receipt.timestamp:
                    continue
                legs[out_id] = replace(
                    outgoing, treatment='swap_out', pair=outgoing.ref, problem='',
                )
                legs[in_id] = replace(incoming, treatment='swap_in', pair=outgoing.ref, problem='')
            elif principal_protocols and operation in ('wrap', 'unwrap') and (
                getattr(spend, 'counterparty', None) in principal_protocols or
                getattr(receipt, 'counterparty', None) in principal_protocols
            ):
                _record_principal(legs, spend, receipt, order)
            elif outgoing.amount == incoming.amount:
                _record_transfer(legs, spend, receipt, operation, order)

    return fees
