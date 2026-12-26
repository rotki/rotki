"""Order complete EVM transaction groups when blocks share a timestamp."""

from collections import defaultdict
from itertools import chain, groupby
from operator import attrgetter
from typing import TYPE_CHECKING

from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.locations.chains import is_evm_location, location_to_chain_id
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


type _GroupSlots = dict[int, list[tuple[int, bytes]]]


def order_evm_blocks(cursor: DBCursor, events: list[HistoryBaseEntry]) -> None:
    """Break timestamp ties by block number within each chain, preserving whole groups.

    The input is already grouped by transaction. Reuse its group slots so unrelated chains
    keep their relative positions and existing same-block ordering (including LPs) survives.
    A missing parent, unknown block or edited timestamp leaves that chain's batch untouched.
    """
    batches: list[tuple[int, int, _GroupSlots]] = []
    hashes: defaultdict[int, set[bytes]] = defaultdict(set)
    start = 0
    for _, same_time in groupby(events, key=attrgetter('timestamp')):
        batch = list(same_time)
        end = start + len(batch)
        if len(batch) > 1 and batch[0].group_identifier != batch[-1].group_identifier:
            slots: defaultdict[int, list[tuple[int, bytes]]] = defaultdict(list)
            for index, (_, legs) in enumerate(groupby(batch, key=attrgetter('group_identifier'))):
                first = next(legs)
                if (
                    isinstance(first, EvmEvent) and is_evm_location(first.location) and
                    all(
                        isinstance(leg, EvmEvent) and leg.location == first.location and
                        leg.tx_ref == first.tx_ref for leg in legs
                    )
                ):
                    slots[location_to_chain_id(first.location)].append((
                        index, bytes(first.tx_ref),
                    ))

            ties = {chain_id: group for chain_id, group in slots.items() if len(group) > 1}
            if ties:
                for chain_id, group in ties.items():
                    hashes[chain_id].update(tx_hash for _, tx_hash in group)
                batches.append((start, end, ties))
        start = end

    blocks: dict[tuple[int, bytes, int], int] = {}
    for chain_id, tx_hashes in hashes.items():
        for chunk, placeholders in get_query_chunks(data=list(tx_hashes)):
            blocks.update({
                (chain_id, tx_hash, ts_sec_to_ms(timestamp)): block
                for tx_hash, timestamp, block in cursor.execute(
                    'SELECT tx_hash, timestamp, block_number FROM evm_transactions '
                    f'WHERE chain_id=? AND block_number>0 AND tx_hash IN ({placeholders})',
                    [chain_id, *chunk],
                )
            })

    for start, end, ties in batches:
        groups = [list(legs) for _, legs in groupby(
            events[start:end], key=attrgetter('group_identifier'),
        )]
        timestamp = events[start].timestamp
        for chain_id, group in ties.items():
            ordered = []
            for index, tx_hash in group:
                if (block := blocks.get((chain_id, tx_hash, timestamp))) is None:
                    break
                ordered.append((block, index))
            else:
                replacements = [groups[index] for _, index in sorted(ordered)]
                for (index, _), replacement in zip(group, replacements, strict=True):
                    groups[index] = replacement

        events[start:end] = chain.from_iterable(groups)
