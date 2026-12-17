"""Identify the wallet legs of liquidity operations independently of accounting policy."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, getcontext
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.constants import ZERO
from rotkehlchen.db.constants import LP_PROFIT_EXTRA_DATA_KEY
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import LP_OPERATION_EXTRA_DATA_KEY, EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import location_to_chain_id

if TYPE_CHECKING:
    from collections.abc import Sequence, Set as AbstractSet

    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress


type _OperationType = Literal['join', 'exit']
type _Owner = tuple[str, LocationIdentifier, str | None, str]
type _Group = tuple[_Owner, str, str]
_WRAPPED_LEGS: Final[dict[tuple[HistoryEventType, HistoryEventSubType], _OperationType]] = {
    (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED): 'exit',
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED): 'exit',
    (HistoryEventType.STAKING, HistoryEventSubType.REDEEM_WRAPPED): 'exit',
    (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED): 'join',
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED): 'join',
    (HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_FOR_WRAPPED): 'join',
}


@dataclass(frozen=True, slots=True)
class LiquidityPoolOperation:
    operation_type: _OperationType
    group_identifier: str
    location: LocationIdentifier
    location_label: str | None
    protocol: str
    pool_id: str | None
    pool_address: str | None
    lp_token: str | None
    operation_id: str
    out_events: tuple[HistoryBaseEntry, ...]
    in_events: tuple[HistoryBaseEntry, ...]
    fee_events: tuple[HistoryBaseEntry, ...]
    ignored_legs: tuple[HistoryBaseEntry, ...]
    is_complete: bool
    missing_reason: str | None

    @property
    def legs(self) -> tuple[HistoryBaseEntry, ...]:
        return self.out_events + self.in_events + self.fee_events


def allocate_proportional_total(
        total: FVal,
        leg_values: Sequence[tuple[tuple[str, int], FVal]],
) -> list[FVal]:
    """Sum in canonical order and assign the rounding remainder to the smallest key."""
    order = sorted(range(len(leg_values)), key=lambda idx: leg_values[idx][0])
    denominator = sum((leg_values[idx][1] for idx in order), start=ZERO)
    if denominator <= ZERO:
        raise ValueError('Liquidity allocation requires positive total market value')
    if len(order) == 1:
        return [total]
    if total == ZERO:
        return [ZERO] * len(order)

    # Different decimal scales can round intermediate sums differently across permutations.
    # Limit each slice to the finest common scale at which even the full sum fits.
    quantum = Decimal(1).scaleb(total.num.adjusted() - getcontext().prec + 1)
    amounts = [
        FVal((total * value / denominator).num.quantize(quantum, rounding=ROUND_DOWN))
        for _, value in leg_values
    ]
    amounts[order[0]] += total - sum((amounts[idx] for idx in order), start=ZERO)
    return amounts


def group_liquidity_pool_operations(
        events: Sequence[HistoryBaseEntry],
        ignored_asset_ids: set[str],
        user_pool_addresses: AbstractSet[tuple[int, ChecksumEvmAddress]] = frozenset(),
) -> dict[int, LiquidityPoolOperation]:
    """Map each participating input index to its operation, including excluded asset legs.

    A decoder's log identity takes precedence over contract and legacy wrapped-leg matching.
    Without a log, multiple possible share legs are ambiguous and cannot safely be paired.
    """
    pool_tokens = {
        f'eip155:{chain}/erc20:{address}': (chain, address)
        for chain, address in user_pool_addresses
    }
    groups: defaultdict[_Group, list[int]] = defaultdict(list)
    metadata: dict[_Group, dict[str, str]] = {}
    conflicting: set[_Group] = set()
    fees: defaultdict[_Owner, list[int]] = defaultdict(list)
    plain_wraps: set[tuple[str, LocationIdentifier]] = set()
    for idx, event in enumerate(events):
        extra = event.extra_data or {}
        protocol = getattr(event, 'counterparty', None) or ''
        if (
            not protocol and event.event_type == HistoryEventType.DEPOSIT and
            event.event_subtype == HistoryEventSubType.DEPOSIT_TO_PROTOCOL
        ):
            plain_wraps.add((event.group_identifier, event.location))
        if (
            protocol == CPT_GAS or LP_PROFIT_EXTRA_DATA_KEY in extra or
            event.event_type in (
                HistoryEventType.INFORMATIONAL, HistoryEventType.TRADE,
                HistoryEventType.MULTI_TRADE, HistoryEventType.TRANSFER,
            ) or event.event_subtype in (
                HistoryEventSubType.APPROVE, HistoryEventSubType.REWARD,
                HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            )
        ):
            continue

        owner = (event.group_identifier, event.location, event.location_label, protocol)
        wrapped = _WRAPPED_LEGS.get((event.event_type, event.event_subtype))
        address = None
        if user_pool_addresses and isinstance(event, EvmEvent):
            chain = location_to_chain_id(event.location)
            if (
                (token := pool_tokens.get(event.asset.identifier)) is not None and
                token[0] == chain
            ):
                address = token[1]
            elif event.address is not None and (chain, event.address) in user_pool_addresses:
                address = event.address

        if isinstance(tag := extra.get(LP_OPERATION_EXTRA_DATA_KEY), dict) and (
            isinstance(operation_id := tag.get('operation_id'), str)
        ):
            key = (owner, 'log', operation_id)
            data = metadata.setdefault(key, {})
            for name in ('operation_type', 'pool_id', 'pool_address', 'lp_token'):
                if (
                    isinstance(value := tag.get(name), str) and
                    data.setdefault(name, value) != value
                ):
                    conflicting.add(key)
        elif address is not None:
            key = ((*owner[:3], 'user'), 'contract', address)
            metadata[key] = {
                'pool_address': address,
                'lp_token': f'eip155:{chain}/erc20:{address}',
            }
        elif wrapped is not None:
            key = (owner, 'wrapped', wrapped)
        elif event.event_subtype == HistoryEventSubType.FEE:
            fees[owner].append(idx)
            continue
        else:
            continue
        if event.event_subtype == HistoryEventSubType.FEE or event.maybe_get_direction() in (
            EventDirection.IN, EventDirection.OUT,
        ):
            groups[key].append(idx)

    by_owner: defaultdict[_Owner, list[_Group]] = defaultdict(list)
    for key in groups:
        by_owner[key[0]].append(key)
    for owner, indices in fees.items():
        if len(matches := by_owner.get(owner, [])) == 1:
            groups[matches[0]].extend(indices)

    result: dict[int, LiquidityPoolOperation] = {}
    for key, indices in groups.items():
        owner, source, operation_id = key
        data = metadata.get(key, {})
        outgoing, incoming, charges = [], [], []
        kind: _OperationType | None = None
        if (tagged_kind := data.get('operation_type')) in ('join', 'exit'):
            kind = 'join' if tagged_kind == 'join' else 'exit'

        for idx in indices:
            event = events[idx]
            if event.event_subtype == HistoryEventSubType.FEE:
                charges.append(event)
                continue
            if event.maybe_get_direction() == EventDirection.OUT:
                outgoing.append(event)
            else:
                incoming.append(event)
            if kind is None:
                kind = _WRAPPED_LEGS.get((event.event_type, event.event_subtype))
        # A plain protocol deposit can wrap to another wallet. Its receipt belongs to
        # the ordinary pair lookup unless a pool tag or a wrapped deposit identifies a join.
        if (
            source == 'wrapped' and kind == 'join' and not owner[3] and
            not outgoing and len(incoming) == 1 and owner[:2] in plain_wraps
        ):
            continue
        if not (outgoing or incoming):
            continue

        lp_token = data.get('lp_token')
        if kind is None:
            kind = 'exit' if (
                any(ev.asset.identifier == lp_token for ev in outgoing) or
                len(incoming) > 1
            ) else 'join'
        shares = outgoing if kind == 'exit' else incoming
        if (lp_token is None or source == 'contract') and len(shares) == 1:
            lp_token = shares[0].asset.identifier

        ignored = tuple(ev for ev in (*outgoing, *incoming, *charges) if (
            ev.asset.identifier in ignored_asset_ids
        ))
        reason = None
        if ignored:
            reason = 'ignored_asset'
        elif not outgoing or not incoming or any(
            ev.amount <= ZERO for ev in (*outgoing, *incoming)
        ):
            reason = 'missing_counterpart_leg'
        elif key in conflicting or len(shares) != 1 or shares[0].asset.identifier != lp_token:
            reason = 'ambiguous_pool'

        operation = LiquidityPoolOperation(
            operation_type=kind, group_identifier=owner[0], location=owner[1],
            location_label=owner[2], protocol=owner[3], pool_id=data.get('pool_id'),
            pool_address=data.get('pool_address'), lp_token=lp_token, operation_id=operation_id,
            out_events=tuple(outgoing), in_events=tuple(incoming), fee_events=tuple(charges),
            ignored_legs=ignored, is_complete=reason is None, missing_reason=reason,
        )
        result.update(dict.fromkeys(sorted(indices), operation))

    return result
