"""Reconstruct liquidity changes that leave the position NFT in the wallet."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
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
from rotkehlchen.db.constants import SQL_VARIABLE_CHUNK_SIZE
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain, location_to_chain_id
from rotkehlchen.types import ChainID, EVMTxHash, TimestampMS, TokenKind
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier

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
    empty_burn: bool = False


class _NftTransfer(NamedTuple):
    timestamp: TimestampMS
    chain: int
    location: LocationIdentifier
    sender: str | None
    recipient: str | None
    group_identifier: str
    sequence_index: int
    tx_ref: EVMTxHash
    token: str
    internal: bool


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

    pending: dict[str, tuple[int, int, int, bool]] = {}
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
        if topic == INCREASE_LIQUIDITY_SIGNATURE and token in pending:
            # An increase while a prior decrease is uncollected separates active
            # liquidity from owed tokens; mark both operations incomplete rather
            # than attributing new deposits to the earlier decrease.
            old, first, second, _ = pending[token]
            pending[token] = (old, first, second, True)
            if tx_hash in transactions:
                changes[tx_hash].append(_Delta(token, units, -1))
            continue
        if topic == DECREASE_LIQUIDITY_SIGNATURE:
            old, first, second, tainted = pending.get(token, (0, 0, 0, False))
            pending[token] = (old + units, first + amount0, second + amount1, tainted)
            continue
        if topic == COLLECT_LIQUIDITY_SIGNATURE:
            removed, first, second, tainted = pending.pop(token, (0, 0, 0, False))
            if amount0 < first or amount1 < second:
                # A split collection cannot be apportioned as a complete redemption.
                pending[token] = (removed, max(0, first - amount0), max(0, second - amount1), True)
                if tx_hash in transactions:
                    changes[tx_hash].append(_Delta(token, -removed, -1))
                continue
            units = -removed
            if tainted:
                if tx_hash in transactions:
                    changes[tx_hash].append(_Delta(token, units, -1))
                continue
        if tx_hash in transactions:
            changes[tx_hash].append(_Delta(token, units, int(amount0 > 0) + int(amount1 > 0)))

    v4_rows: list[tuple[int, int, bytes, bytes, bytes]] = []
    for batch in batched(transactions, SQL_VARIABLE_CHUNK_SIZE, strict=False):
        v4_rows.extend(cursor.execute(
            'SELECT tx.block_number, l.log_index, tx.tx_hash, sender.topic, l.data '
            'FROM evm_transactions tx '
            'JOIN evmtx_receipt_logs l ON l.tx_id=tx.identifier '
            'JOIN evmtx_receipt_log_topics t ON t.log=l.identifier AND t.topic_index=0 '
            'JOIN evmtx_receipt_log_topics sender ON sender.log=l.identifier AND sender.topic_index=2 '  # noqa: E501
            f'WHERE tx.chain_id=? AND tx.tx_hash IN ({",".join("?" * len(batch))}) '
            'AND t.topic=? ORDER BY tx.block_number, l.log_index',
            (chain, *batch, MODIFY_LIQUIDITY),
        ))
    if len(transactions) > SQL_VARIABLE_CHUNK_SIZE:
        v4_rows.sort(key=itemgetter(0, 1))
    for _, _, tx_hash, sender, data in v4_rows:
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
            if len(assets) == 0 and holding.liquidity == 0 and valid and units in (None, 0):
                return PositionChange(nft, ZERO, complete=True, empty_burn=True)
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


def _nft_transfers(
        cursor: DBCursor,
        nft_tokens: set[str],
) -> list[_NftTransfer]:
    """Load outgoing transfers and sales of tracked position NFTs to follow wallet ownership."""
    if not nft_tokens:
        return []

    accounts: set[tuple[str, str]] = set(
        cursor.execute('SELECT blockchain, account FROM blockchain_accounts'),
    )
    transfer_type = HistoryEventType.TRANSFER.serialize()
    spend_type = HistoryEventType.SPEND.serialize()
    trade_type = HistoryEventType.TRADE.serialize()
    multi_trade_type = HistoryEventType.MULTI_TRADE.serialize()
    none_subtype = HistoryEventSubType.NONE.serialize()
    spend_subtype = HistoryEventSubType.SPEND.serialize()

    transfers: list[_NftTransfer] = []
    for batch in batched(sorted(nft_tokens), SQL_VARIABLE_CHUNK_SIZE, strict=False):
        placeholders = ','.join('?' * len(batch))
        for (
            timestamp, location, sender, group_id, seq_idx,
            raw_type, token, tx_ref, recipient,
        ) in cursor.execute(
            'SELECT he.timestamp, he.location, he.location_label, he.group_identifier, '
            'he.sequence_index, he.type, he.asset, cei.tx_ref, cei.address '
            'FROM history_events he '
            'JOIN chain_events_info cei ON cei.identifier = he.identifier '
            f'WHERE he.asset IN ({placeholders}) AND +he.ignored = 0 '
            'AND ((he.type=? AND he.subtype=?) OR (he.type=? AND he.subtype=?) '
            'OR (he.type=? AND he.subtype=?) OR (he.type=? AND he.subtype=?)) '
            'AND NOT EXISTS (SELECT 1 FROM ignored_actions ia WHERE ia.identifier=he.group_identifier)',  # noqa: E501
            (
                *batch,
                transfer_type, none_subtype,
                spend_type, none_subtype,
                trade_type, spend_subtype,
                multi_trade_type, spend_subtype,
            ),
        ):
            is_trade = raw_type in (trade_type, multi_trade_type)
            if not is_trade and recipient is not None and recipient == sender:
                continue
            internal = not is_trade and recipient is not None and (
                raw_type == transfer_type or
                (location_to_chain(location).value, recipient) in accounts
            )
            transfers.append(_NftTransfer(
                timestamp=timestamp,
                chain=location_to_chain_id(location),
                location=location,
                sender=sender,
                recipient=recipient,
                group_identifier=group_id,
                sequence_index=seq_idx,
                tx_ref=tx_ref,
                token=token,
                internal=internal,
            ))
    return transfers


def position_changes(
        cursor: DBCursor,
        events: Sequence[HistoryBaseEntry],
) -> dict[int, PositionChange]:
    """Index real wallet legs by event ID. Never mint synthetic wallet NFTs."""
    batches: defaultdict[tuple[int, int], dict[tuple[str, str | None, str, bool], list[EvmEvent]]] = defaultdict(dict)  # noqa: E501
    managers: defaultdict[int, set[str]] = defaultdict(set)
    transactions: defaultdict[int, set[bytes]] = defaultdict(set)
    nft_tokens: set[str] = set()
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
            nft_tokens.add(event.asset.identifier)
        transactions[chain].add(event.tx_ref)
        deposit = event.event_subtype == _MINT or event.event_subtype in _DEPOSITS
        batches[event.timestamp, chain].setdefault(
            (event.group_identifier, event.location_label, event.counterparty, deposit), [],
        ).append(event)

    transfer_batches: defaultdict[tuple[int, int], list[_NftTransfer]] = defaultdict(list)
    for transfer in _nft_transfers(cursor, nft_tokens):
        transfer_batches[transfer.timestamp, transfer.chain].append(transfer)

    changes = {
        chain: _receipt_changes(cursor, chain, hashes, managers[chain])
        for chain, hashes in transactions.items()
    }
    result: dict[int, PositionChange] = {}
    active: defaultdict[tuple[int, str | None], dict[str, _Holding]] = defaultdict(dict)
    for scope in sorted(batches.keys() | transfer_batches.keys()):
        _, chain = scope
        op_groups = list(batches.get(scope, {}).values())
        tx_transfers = transfer_batches.get(scope, [])
        if len(tx_transfers) == 0:
            # No NFT transfers at this timestamp: unrelated wallets/protocols are independent.
            by_owner: defaultdict[tuple[str | None, str | None], list[list[EvmEvent]]] = defaultdict(list)  # noqa: E501
            for legs in op_groups:
                by_owner[legs[0].location_label, legs[0].counterparty].append(legs)
            for owner_groups in by_owner.values():
                if (owner_order := lp_transaction_order(
                    cursor, [legs[0] for legs in owner_groups],
                )) is not None:
                    resolved = owner_order
                    owner_groups.sort(
                        key=lambda legs: (
                            resolved[legs[0].group_identifier], legs[0].sequence_index,
                        ),
                    )
                for legs in owner_groups:
                    change = _position_change(
                        legs, active[chain, legs[0].location_label],
                        changes[chain].get(legs[0].tx_ref, ()),
                        ordered=owner_order is not None,
                    )
                    if change is not None:
                        for leg in legs:
                            if leg.identifier is not None:
                                result[leg.identifier] = change
            continue

        items: list[list[EvmEvent] | _NftTransfer] = [*op_groups, *tx_transfers]
        order_events: list[EvmEvent] = [
            legs[0] if isinstance(legs, list) else EvmEvent(
                tx_ref=legs.tx_ref,
                group_identifier=legs.group_identifier,
                sequence_index=legs.sequence_index,
                location=legs.location,
                location_label=legs.sender,
                timestamp=legs.timestamp,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=op_groups[0][0].asset if op_groups else events[0].asset,
                amount=ONE,
            )
            for legs in items
        ]
        order = lp_transaction_order(cursor, order_events)
        if order is not None:
            items.sort(key=lambda item: (
                order[item[0].group_identifier if isinstance(item, list) else item.group_identifier],  # noqa: E501
                item[0].sequence_index if isinstance(item, list) else item.sequence_index,
            ))
        for item in items:
            if isinstance(item, _NftTransfer):
                holding = active[chain, item.sender].pop(item.token, None)
                if holding is not None and item.internal:
                    active[chain, item.recipient][item.token] = holding
                continue
            change = _position_change(
                item, active[chain, item[0].location_label],
                changes[chain].get(item[0].tx_ref, ()),
                ordered=order is not None,
            )
            if change is not None:
                for leg in item:
                    if leg.identifier is not None:
                        result[leg.identifier] = change
    return result
