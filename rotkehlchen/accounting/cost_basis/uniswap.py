"""Reconstruct liquidity changes that leave the position NFT in the wallet."""
from collections import defaultdict
from dataclasses import dataclass
from operator import itemgetter
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.liquidity_pools import lp_transaction_order
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3, CPT_UNISWAP_V4
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import (
    COLLECT_LIQUIDITY_SIGNATURE,
    DECREASE_LIQUIDITY_SIGNATURE,
    INCREASE_LIQUIDITY_SIGNATURE,
)
from rotkehlchen.chain.evm.decoding.uniswap.v4.constants import MODIFY_LIQUIDITY
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.constants.resolver import evm_address_to_identifier, identifier_to_evm_address
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain_id
from rotkehlchen.types import ChainID, TokenKind
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

NFT_POOLS: Final = (CPT_UNISWAP_V3, CPT_UNISWAP_V4)
POSITION_LEGS: Final = (
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL),
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL),
)
POSITION_EVENTS: Final = (
    *POSITION_LEGS,
    (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED),
    (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED),
)
_DEPOSITS: Final = {
    HistoryEventSubType.DEPOSIT_FOR_WRAPPED, HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
}
_MINT: Final = HistoryEventSubType.RECEIVE_WRAPPED
_BURN: Final = HistoryEventSubType.RETURN_WRAPPED


@dataclass(frozen=True, slots=True)
class PositionChange:
    token: str
    # Increases use the fraction of the updated position. Decreases use the
    # fraction of the original position. A zero withdrawal fraction is fee-only.
    fraction: FVal | None
    complete: bool = True


@dataclass(slots=True)
class _Holding:
    assets: set[str]
    liquidity: int | None
    complete: bool


class _Delta(NamedTuple):
    token: str
    units: int
    leg_count: int | None = None


def _receipt_changes(
        cursor: DBCursor,
        chain: int,
        transactions: set[bytes],
        managers: set[str],
) -> dict[bytes, list[_Delta]]:
    """Read the position ID and liquidity units from the stored receipts.

    V3 can decrease and collect in different transactions. Carry the principal
    forward until collection. A collect without a decrease only pays fees.
    V4 encodes the NFT ID as the position manager's salt.
    """
    changes: defaultdict[bytes, list[_Delta]] = defaultdict(list)
    if len(managers) == 0:
        return changes

    pending: dict[str, tuple[int, int, int]] = {}
    for tx_hash, address, topic, token_id, data in cursor.execute(
        'SELECT tx.tx_hash, l.address, t.topic, n.topic, l.data FROM evm_transactions tx '
        'JOIN evmtx_receipt_logs l ON l.tx_id=tx.identifier '
        'JOIN evmtx_receipt_log_topics t ON t.log=l.identifier AND t.topic_index=0 '
        'JOIN evmtx_receipt_log_topics n ON n.log=l.identifier AND n.topic_index=1 '
        f'WHERE tx.chain_id=? AND l.address IN ({",".join("?" * len(managers))}) '
        'AND t.topic IN (?, ?, ?) ORDER BY tx.block_number, l.log_index',
        (chain, *managers, INCREASE_LIQUIDITY_SIGNATURE, DECREASE_LIQUIDITY_SIGNATURE,
         COLLECT_LIQUIDITY_SIGNATURE),
    ):
        if len(data) < 96 or len(token_id) != 32:
            continue
        token = evm_address_to_identifier(
            address, ChainID(chain), TokenKind.ERC721, str(int.from_bytes(token_id)),
        )
        units = int.from_bytes(data[:32])
        amount0, amount1 = int.from_bytes(data[32:64]), int.from_bytes(data[64:96])
        if topic == DECREASE_LIQUIDITY_SIGNATURE:
            old, first, second = pending.get(token, (0, 0, 0))
            pending[token] = (old + units, first + amount0, second + amount1)
            continue
        if topic == COLLECT_LIQUIDITY_SIGNATURE:
            removed, first, second = pending.pop(token, (0, 0, 0))
            if amount0 < first or amount1 < second:
                # A split collection cannot be apportioned as a complete redemption.
                pending[token] = (removed, max(0, first - amount0), max(0, second - amount1))
                changes[tx_hash].append(_Delta(token, -removed, -1))
                continue
            units = -removed
        if tx_hash in transactions:
            changes[tx_hash].append(_Delta(token, units, int(amount0 > 0) + int(amount1 > 0)))

    for tx_hash, sender, data in cursor.execute(
        'SELECT tx.tx_hash, sender.topic, l.data FROM evm_transactions tx '
        'JOIN evmtx_receipt_logs l ON l.tx_id=tx.identifier '
        'JOIN evmtx_receipt_log_topics t ON t.log=l.identifier AND t.topic_index=0 '
        'JOIN evmtx_receipt_log_topics sender ON sender.log=l.identifier AND sender.topic_index=2 '
        f'WHERE tx.chain_id=? AND tx.tx_hash IN ({",".join("?" * len(transactions))}) '
        'AND t.topic=? ORDER BY tx.block_number, l.log_index',
        (chain, *transactions, MODIFY_LIQUIDITY),
    ):
        if len(data) != 128 or len(sender) != 32 or (manager := bytes_to_address(sender)) not in managers:  # noqa: E501
            continue
        token = evm_address_to_identifier(
            manager, ChainID(chain), TokenKind.ERC721, str(int.from_bytes(data[96:])),
        )
        changes[tx_hash].append(_Delta(token, int.from_bytes(data[64:96], signed=True)))
    return changes


def _position_change(
        legs: list[EvmEvent],
        positions: dict[str, _Holding],
        deltas: Sequence[_Delta],
        ordered: bool,
) -> PositionChange | None:
    """Return None for ordinary mints and burns that have a real share event."""
    deposit = legs[0].event_subtype in _DEPOSITS or legs[0].event_subtype == _MINT
    shares = [e for e in legs if e.event_subtype in (_MINT, _BURN)]
    assets = {e.asset.identifier for e in legs if e.event_subtype not in (_MINT, _BURN)}
    matches = [delta for delta in deltas if (delta.units > 0) == deposit]
    token, units, count = matches[0] if len(matches) == 1 else ('', None, None)
    valid = (
        ordered and len(matches) <= 1 and len(assets) == len(legs) - len(shares) and
        (count is None or count == len(assets))
    )
    if shares:
        nft = shares[0].asset.identifier
        holding = positions.pop(nft, None)
        valid = valid and len(shares) == 1 and shares[0].amount == ONE and (
            token in ('', nft)
        )
        if deposit:
            positions[nft] = _Holding(assets, units, valid and len(assets) > 0)
        elif holding is not None:
            valid &= holding.complete
            if holding.liquidity is not None and units is not None:
                valid &= -units == holding.liquidity
        return None if valid else PositionChange(nft, None, False)

    # Legacy histories may lack receipts. Only a unique same-pair addition can
    # carry to a later full burn. Never infer a partial fraction from token values.
    if token == '' and deposit and len(deltas) == 0 and len(assets) == 2:
        candidates = [nft for nft, holding in positions.items() if holding.assets == assets]
        if len(candidates) == 1:
            token = candidates[0]

    holding = positions.get(token)
    if token == '':
        # A later exit must not compare the original deposit with just the last
        # payout after an unidentified increase or withdrawal.
        for candidate in positions.values():
            if not candidate.assets.isdisjoint(assets):
                candidate.complete = False
    if holding is None:
        return PositionChange(token, None, False)
    if not valid or not holding.complete:
        holding.complete = False
        return PositionChange(token, None, False)
    if deposit:
        holding.assets.update(assets)
        if units is None or holding.liquidity is None:
            holding.liquidity = None
            return PositionChange(token, None)
        holding.liquidity += units
        return PositionChange(token, FVal(units) / holding.liquidity)

    if units == 0:
        return PositionChange(token, ZERO)
    if units is None or holding.liquidity is None or -units > holding.liquidity:
        holding.complete = False
        return PositionChange(token, None, False)
    fraction = FVal(-units) / holding.liquidity
    holding.liquidity += units
    return PositionChange(token, fraction)


def position_changes(
        cursor: DBCursor,
        events: Sequence[HistoryBaseEntry],
) -> dict[int, PositionChange]:
    """Index real wallet legs by event ID. Never mint synthetic wallet NFTs."""
    batches: defaultdict[tuple, dict[tuple[str, bool], list[EvmEvent]]] = defaultdict(dict)
    managers: defaultdict[int, set[str]] = defaultdict(set)
    transactions: defaultdict[int, set[bytes]] = defaultdict(set)
    for event in events:
        if (
            not isinstance(event, EvmEvent) or event.counterparty not in NFT_POOLS or
            (event.event_type, event.event_subtype) not in POSITION_EVENTS
        ):
            continue
        chain = location_to_chain_id(event.location)
        if (
            event.event_subtype in (_MINT, _BURN) and '/erc721:' in event.asset.identifier and
            (manager := identifier_to_evm_address(event.asset.identifier)) is not None
        ):
            managers[chain].add(manager)
        transactions[chain].add(event.tx_ref)
        deposit = event.event_subtype == _MINT or event.event_subtype in _DEPOSITS
        scope = (event.timestamp, chain, event.counterparty, event.location_label)
        batches[scope].setdefault((event.group_identifier, deposit), []).append(event)

    changes = {
        chain: _receipt_changes(cursor, chain, hashes, managers[chain])
        for chain, hashes in transactions.items()
    }
    result: dict[int, PositionChange] = {}
    active: defaultdict[tuple, dict[str, _Holding]] = defaultdict(dict)
    for scope in sorted(batches, key=itemgetter(0)):
        groups = list(batches[scope].values())
        order = lp_transaction_order(cursor, [legs[0] for legs in groups])
        if order is not None:
            groups.sort(key=lambda legs: (order[legs[0].group_identifier], legs[0].sequence_index))
        for legs in groups:
            change = _position_change(
                legs, active[scope[1:]], changes[scope[1]].get(legs[0].tx_ref, ()),
                ordered=order is not None,
            )
            if change is not None:
                for leg in legs:
                    if leg.identifier is not None:
                        result[leg.identifier] = change
    return result
