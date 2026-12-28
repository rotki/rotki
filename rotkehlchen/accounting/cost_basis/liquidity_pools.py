"""Identify the wallet legs of liquidity operations independently of accounting policy."""
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, getcontext, localcontext
from operator import itemgetter
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.oneinch.liquidity.constants import CPT_ONEINCH_LIQUIDITY
from rotkehlchen.chain.ethereum.modules.sushiswap.constants import CPT_SUSHISWAP
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.balancer.constants import BALANCER_VERSION_MAPPING
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.hop.constants import CPT_HOP
from rotkehlchen.chain.evm.decoding.quickswap.constants import CPT_QUICKSWAP_V3, CPT_QUICKSWAP_V4
from rotkehlchen.chain.evm.decoding.uniswap.constants import (
    CPT_UNISWAP_V1,
    CPT_UNISWAP_V2,
    CPT_UNISWAP_V3,
    CPT_UNISWAP_V4,
)
from rotkehlchen.chain.evm.protocol_constants import LP_TOKEN_AS_POOL_PROTOCOLS
from rotkehlchen.chain.hyperliquid.modules.project_x.constants import CPT_PROJECT_X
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
    from collections.abc import Iterable, Sequence, Set as AbstractSet

    from rotkehlchen.accounting.cost_basis.uniswap import PositionChange
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress


type _OperationType = Literal['join', 'exit']
type _OperationSource = Literal['log', 'contract', 'wrapped', 'position']
type _Owner = tuple[str, LocationIdentifier, str | None, str]
type _Group = tuple[_Owner, _OperationSource, str]
type UserPoolsInput = (
    Mapping[tuple[int, ChecksumEvmAddress], ChecksumEvmAddress] |
    AbstractSet[tuple[int, ChecksumEvmAddress]]
)
_LP_PROTOCOLS: Final = {
    *BALANCER_VERSION_MAPPING, *LP_TOKEN_AS_POOL_PROTOCOLS, CPT_CURVE, CPT_UNISWAP_V1,
    CPT_UNISWAP_V3, CPT_UNISWAP_V4, CPT_SUSHISWAP, CPT_ONEINCH_LIQUIDITY, CPT_ACROSS,
    CPT_HOP, CPT_QUICKSWAP_V3, CPT_QUICKSWAP_V4, CPT_PROJECT_X,
}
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
    source: _OperationSource = 'log'
    position: PositionChange | None = None

    @property
    def legs(self) -> tuple[HistoryBaseEntry, ...]:
        return self.out_events + self.in_events + self.fee_events


def lp_transaction_order(
        cursor: DBCursor,
        events: Sequence[EvmEvent],
) -> dict[str, int] | None:
    """Rank tied transactions on one chain. A hash or DB insertion ID has no time meaning.

    A placeholder block or a parent timestamp that disagrees with the tied events
    cannot establish their order. Receipt log indexes are block-wide. Without logs,
    nonces are comparable only for transactions sent by the same account.
    """
    groups = {event.tx_ref: event.group_identifier for event in events}
    if len(groups) != len({event.group_identifier for event in events}):
        return None
    if len(groups) < 2:
        return dict.fromkeys(groups.values(), 0)

    blocks: defaultdict[int, list[tuple[str, int | None, str, int]]] = defaultdict(list)
    for tx_hash, block, first_log, sender, nonce in cursor.execute(
        'SELECT tx_hash, block_number, (SELECT MIN(log_index) FROM evmtx_receipt_logs '
        'WHERE tx_id=tx.identifier), from_address, nonce FROM evm_transactions AS tx '
        'WHERE chain_id=? AND block_number>0 AND timestamp*1000=? '
        f'AND tx_hash IN ({",".join("?" * len(groups))})',
        (location_to_chain_id(events[0].location), events[0].timestamp, *groups),
    ):
        blocks[block].append((groups[tx_hash], first_log, sender, nonce))

    order: dict[str, int] = {}
    for block in sorted(blocks):
        rows = blocks[block]
        logs = {row[1] for row in rows}
        if len(rows) == 1 or (None not in logs and len(logs) == len(rows)):
            rows.sort(key=lambda row: row[1] or 0)
        elif len({row[2] for row in rows}) == 1 and len({row[3] for row in rows}) == len(rows):
            rows.sort(key=itemgetter(3))
        else:
            return None
        for group, _, _, _ in rows:
            order[group] = len(order)

    return order if len(order) == len(groups) else None


def order_pool_cost_basis_events(
        cursor: DBCursor,
        events: list[HistoryBaseEntry],
        operations: Iterable[LiquidityPoolOperation],
) -> set[str]:
    """Move whole transaction groups, preserving the sequence of legs inside each one."""
    assets: defaultdict[tuple, set[str]] = defaultdict(set)
    for op in operations:
        for leg in op.legs:
            if isinstance(leg, EvmEvent):
                assets[leg.timestamp, leg.location].add(leg.asset.identifier)

    if len(assets) == 0:
        return set()

    batches: defaultdict[tuple, dict[str, EvmEvent]] = defaultdict(dict)
    for event in events:
        if (
            isinstance(event, EvmEvent) and
            event.asset.identifier in assets.get(key := (event.timestamp, event.location), ())
        ):
            batches[key][event.group_identifier] = event

    ambiguous: set[str] = set()
    ranks: dict[str, str] = {}
    for batch in batches.values():
        if len(batch) < 2:
            continue
        if (order := lp_transaction_order(cursor, list(batch.values()))) is None:
            ambiguous.update(batch)
            continue
        # Reuse the tied groups' existing sort positions so unrelated events stay in place.
        ranks.update(zip(order, sorted(order), strict=True))

    if ranks:
        events.sort(key=lambda ev: (
            ev.timestamp, ranks.get(ev.group_identifier, ev.group_identifier),
        ))

    return ambiguous


def allocate_proportional_total(
        total: FVal,
        leg_values: Sequence[tuple[tuple[str, int], FVal]],
        *,
        as_units: bool = False,
) -> list[FVal]:
    """Assign the remainder to the smallest key and preserve positive lot sizes for units."""
    order = sorted(range(len(leg_values)), key=lambda idx: leg_values[idx][0])
    denominator = sum((leg_values[idx][1] for idx in order), start=ZERO)
    if denominator <= ZERO:
        raise ValueError('Liquidity allocation requires positive total market value')
    if len(order) == 1:
        return [total]
    if total == ZERO:
        return [ZERO] * len(order)

    # Use a common scale so permutations keep the same total. For units reserve
    # at least one step per lot even in a context with very few significant digits.
    precision = getcontext().prec
    if as_units:
        precision = max(precision, len(str(len(order))) + 1)
    quantum = Decimal(1).scaleb(total.num.adjusted() - precision + 1)
    shares = [(total * value / denominator).num for _, value in leg_values]
    # A share just below a power of ten may round up before quantization.
    with localcontext(prec=precision + len(str(len(order))) + 1):
        amounts = [FVal(share.quantize(quantum, rounding=ROUND_DOWN)) for share in shares]
        amounts[order[0]] += total - sum((amounts[idx] for idx in order), start=ZERO)
        if as_units and min(amounts) <= ZERO:
            unit = FVal(quantum)
            needed = ZERO
            for idx in order:
                if amounts[idx] <= ZERO < leg_values[idx][1]:
                    needed += unit - amounts[idx]
                    amounts[idx] = unit

            # Fund the shortfall in canonical tie order, keeping a step for each donor.
            for idx in sorted(order, key=amounts.__getitem__, reverse=True):
                if needed == ZERO:
                    break
                donated = min(needed, amounts[idx] - unit)
                amounts[idx] -= donated
                needed -= donated
    return amounts


def is_generated_lp_profit_event(event: HistoryBaseEntry) -> bool:
    """Only generated adjustments have both a task and an exit reference."""
    return (
        isinstance(extra := (event.extra_data or {}).get(LP_PROFIT_EXTRA_DATA_KEY), dict) and
        isinstance(extra.get('task_id'), str) and
        isinstance(extra.get('exit_event_id'), int)
    )


def group_liquidity_pool_operations(
        events: Sequence[HistoryBaseEntry],
        ignored_asset_ids: set[str],
        user_pool_addresses: UserPoolsInput = frozenset(),
        positions: Mapping[int, PositionChange] | None = None,
) -> dict[int, LiquidityPoolOperation]:
    """Map each participating input index to its operation, including excluded asset legs.

    A decoder's log identity takes precedence over contract and legacy wrapped-leg matching.
    Without a log, multiple possible share legs are ambiguous and cannot safely be paired.
    """
    if isinstance(user_pool_addresses, Mapping):
        pool_share_tokens = dict(user_pool_addresses)
    else:
        pool_share_tokens = {(chain, address): address for chain, address in user_pool_addresses}
    token_to_pools: defaultdict[tuple[int, str], list[ChecksumEvmAddress]] = defaultdict(list)
    for (chain, pool_addr), share_addr in pool_share_tokens.items():
        token_to_pools[chain, f'eip155:{chain}/erc20:{share_addr}'].append(pool_addr)

    groups: defaultdict[_Group, list[int]] = defaultdict(list)
    metadata: dict[_Group, dict[str, str]] = {}
    conflicting: set[_Group] = set()
    fees: defaultdict[_Owner, list[int]] = defaultdict(list)
    incomplete: set[_Group] = set()
    payout_counts: dict[_Group, int] = {}
    for idx, event in enumerate(events):
        extra = event.extra_data or {}
        protocol = getattr(event, 'counterparty', None) or ''
        if (
            positions is not None and event.identifier is not None and
            (change := positions.get(event.identifier)) is not None
        ):
            owner = (event.group_identifier, event.location, event.location_label, protocol)
            side = 'join' if event.event_type in (HistoryEventType.DEPOSIT, HistoryEventType.RECEIVE) else 'exit'  # noqa: E501
            position_key: _Group = (owner, 'position', f'{side}:{change.token}')
            groups[position_key].append(idx)
            metadata[position_key] = {'lp_token': change.token, 'operation_type': side}
            if not change.complete:
                incomplete.add(position_key)
            continue
        if (
            protocol == CPT_GAS or is_generated_lp_profit_event(event) or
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
        matched_pool: tuple[int, ChecksumEvmAddress, ChecksumEvmAddress] | None = None
        if pool_share_tokens and isinstance(event, EvmEvent):
            chain = location_to_chain_id(event.location)
            if (
                event.address is not None and
                (pool_share := pool_share_tokens.get((chain, event.address))) is not None
            ):
                matched_pool = (chain, event.address, pool_share)
            elif (
                (candidates := token_to_pools.get((chain, event.asset.identifier))) is not None and
                len(candidates) == 1
            ):
                pool_addr = candidates[0]
                matched_pool = (chain, pool_addr, pool_share_tokens[chain, pool_addr])

        tag = extra.get(LP_OPERATION_EXTRA_DATA_KEY)
        if isinstance(tag, dict) and isinstance(operation_id := tag.get('operation_id'), str):
            key: _Group = (owner, 'log', operation_id)
            if (
                wrapped is not None and
                isinstance(tagged_op_type := tag.get('operation_type'), str) and
                tagged_op_type != wrapped
            ):
                conflicting.add(key)
            if isinstance(payout_count := tag.get('payout_count'), int):
                payout_counts[key] = payout_count
            data = metadata.setdefault(key, {})
            for name in ('operation_type', 'pool_id', 'pool_address', 'lp_token'):
                if (
                    isinstance(value := tag.get(name), str) and
                    data.setdefault(name, value) != value
                ):
                    conflicting.add(key)
        elif wrapped is not None and protocol == CPT_UNISWAP_V2 and isinstance(event, EvmEvent):
            # V2 sends native payouts through a router. The decoded pair address is
            # authoritative on the underlying legs, and the share asset IS the pair.
            if event.event_subtype in (
                HistoryEventSubType.RECEIVE_WRAPPED, HistoryEventSubType.RETURN_WRAPPED,
            ):
                pair = event.asset.identifier
            elif isinstance(address := extra.get('pool_address'), str):
                pair = f'eip155:{location_to_chain_id(event.location)}/erc20:{address}'
            else:
                pair = ''
            key = (owner, 'wrapped', f'{wrapped}:{pair}')
            metadata[key] = {'lp_token': pair, 'pool_id': pair}
        elif wrapped is not None and protocol in _LP_PROTOCOLS:
            key = (owner, 'wrapped', wrapped)
        elif matched_pool is not None:
            pool_chain, pool_addr, share_addr = matched_pool
            key = ((*owner[:3], f'user_pool:{pool_chain}:{pool_addr}'), 'contract', pool_addr)
            metadata[key] = {
                'pool_address': pool_addr,
                'lp_token': f'eip155:{pool_chain}/erc20:{share_addr}',
            }
        elif wrapped is not None:
            key = (owner, 'wrapped', wrapped)
        elif event.event_subtype == HistoryEventSubType.FEE:
            fees[owner].append(idx)
            continue
        else:
            continue

        if isinstance(tag, dict) and tag.get('incomplete') is True:
            incomplete.add(key)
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
            if event.maybe_get_direction(for_balance_tracking=source == 'position') == EventDirection.OUT:  # noqa: E501
                outgoing.append(event)
            else:
                incoming.append(event)
            if kind is None:
                kind = _WRAPPED_LEGS.get((event.event_type, event.event_subtype))
        # Several ordinary one-to-one wraps in a transaction are still independent pairs.
        if source == 'wrapped' and owner[3] not in _LP_PROTOCOLS and not (
            (kind == 'join' and len(outgoing) > 1 and len(incoming) == 1) or
            (kind == 'exit' and len(outgoing) == 1 and len(incoming) > 1)
        ):
            continue
        if len(outgoing) == 0 and len(incoming) == 0:
            continue

        lp_token = data.get('lp_token')
        if kind is None:
            kind = 'exit' if (
                any(ev.asset.identifier == lp_token for ev in outgoing) or
                len(incoming) > 1
            ) else 'join'
        shares = outgoing if kind == 'exit' else incoming
        counterparts = incoming if kind == 'exit' else outgoing
        if source == 'contract':
            if not any(ev.asset.identifier == lp_token for ev in shares):
                continue
            # Plain movements of the share token with no underlying token legs are transfers.
            if not any(ev.asset.identifier != lp_token for ev in counterparts) and all(
                ev.event_subtype == HistoryEventSubType.NONE for ev in (*outgoing, *incoming)
            ):
                continue
        if lp_token is None and len(shares) == 1:
            lp_token = shares[0].asset.identifier

        ignored = tuple(ev for ev in (*outgoing, *incoming, *charges) if (
            ev.asset.identifier in ignored_asset_ids
        ))
        position = None
        if source == 'position' and positions is not None:
            identifier = events[indices[0]].identifier
            assert identifier is not None
            position = positions[identifier]
        reason = None
        if ignored:
            reason = 'ignored_asset'
        elif position is not None:
            if position.empty_burn:
                if key in incomplete or len(shares) != 1 or shares[0].amount <= ZERO:
                    reason = 'missing_counterpart_leg'
            elif key in incomplete or len(counterparts) == 0 or any(ev.amount <= ZERO for ev in counterparts):  # noqa: E501
                reason = 'missing_counterpart_leg'
        elif (
            key in incomplete or len(outgoing) == 0 or len(incoming) == 0 or
            (key in payout_counts and len(incoming) != payout_counts[key]) or
            (owner[3] == CPT_UNISWAP_V2 and (
                len(counterparts) != 2 or len({leg.asset for leg in counterparts}) != 2 or
                any(leg.asset.identifier == lp_token for leg in counterparts)
            )) or
            any(ev.amount <= ZERO for ev in (*outgoing, *incoming))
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
            source=source, position=position,
        )
        result.update(dict.fromkeys(sorted(indices), operation))

    return result
