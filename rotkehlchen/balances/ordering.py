"""Block ordering for historical balance replay and its diagnostic trace."""

from collections import defaultdict
from itertools import groupby
from operator import attrgetter
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.locations.chains import is_evm_location, location_to_chain_id
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import TimestampMS


type BlockNumbers = dict[LocationIdentifier, dict[bytes, int]]


def transaction_blocks(
        database: DBHandler,
        keys: set[tuple[bytes, int]],
) -> dict[tuple[bytes, int], tuple[int, TimestampMS]]:
    """Read each requested parent once per chain, including its timestamp in milliseconds."""
    if not keys:
        return {}

    blocks: dict[tuple[bytes, int], tuple[int, TimestampMS]] = {}
    hashes_by_chain: defaultdict[int, list[bytes]] = defaultdict(list)
    for tx_hash, chain_id in keys:
        hashes_by_chain[chain_id].append(tx_hash)

    with database.conn.read_ctx() as cursor:
        for chain_id, tx_hashes in hashes_by_chain.items():
            for chunk, placeholders in get_query_chunks(data=tx_hashes):
                blocks.update({
                    (bytes(tx_hash), chain_id): (block_number, ts_sec_to_ms(timestamp))
                    for tx_hash, block_number, timestamp in cursor.execute(
                        'SELECT tx_hash, block_number, timestamp FROM evm_transactions '
                        f'WHERE chain_id=? AND tx_hash IN ({placeholders})',
                        [chain_id, *chunk],
                    )
                })

    return blocks


class BlockOrder(NamedTuple):
    """Keep the original slots of every chain, including already applied legs on a split."""
    events: list[HistoryBaseEntry]
    blocks: BlockNumbers

    def sort(self) -> None:
        """Stable-sort each chain in its existing slots, preserving same-block sequence order."""
        slots: defaultdict[LocationIdentifier, list[tuple[int, int]]] = defaultdict(list)
        for index, event in enumerate(self.events):
            if isinstance(event, EvmEvent) and (chain := self.blocks.get(event.location)):
                slots[event.location].append((chain[event.tx_ref], index))

        for positions in slots.values():
            ordered = [self.events[index] for _, index in sorted(positions)]
            for (_, index), event in zip(positions, ordered, strict=True):
                self.events[index] = event

    def positions(self) -> dict[int | None, int]:
        return {event.identifier: index for index, event in enumerate(self.events)}

    def insert_reward(self, reward: HistoryBaseEntry) -> dict[int | None, int]:
        """Restore the updated SQL order before reassigning the timestamp's block slots."""
        self.events.append(reward)
        self.events.sort(key=attrgetter('sequence_index', 'identifier'))
        self.sort()
        return self.positions()


def order_balance_events(
        database: DBHandler,
        events: list[HistoryBaseEntry],
) -> dict[TimestampMS, BlockOrder]:
    """Break timestamp ties only between distinct, known blocks of the same chain.

    Keep the original order for the entire chain at that instant if a parent is missing,
    has a placeholder block, or disagrees with an edited event timestamp. Retain the block
    order for timestamps where a newly split reward can require sorting the suffix again.
    """
    batches: list[tuple[int, int, dict[LocationIdentifier, set[bytes]]]] = []
    keys: set[tuple[bytes, int]] = set()
    start = 0
    for _, same_time in groupby(events, key=attrgetter('timestamp')):
        batch = list(same_time)
        end = start + len(batch)
        if len(batch) > 1:
            parents: defaultdict[LocationIdentifier, set[bytes]] = defaultdict(set)
            for event in batch:
                if isinstance(event, EvmEvent) and is_evm_location(event.location):
                    parents[event.location].add(event.tx_ref)

            if ties := {loc: refs for loc, refs in parents.items() if len(refs) > 1}:
                for location, refs in ties.items():
                    keys.update((ref, location_to_chain_id(location)) for ref in refs)
                batches.append((start, end, ties))
        start = end

    blocks = transaction_blocks(database, keys)
    orders: dict[TimestampMS, BlockOrder] = {}
    for start, end, ties in batches:
        timestamp = events[start].timestamp
        order: BlockNumbers = {}
        for location, refs in ties.items():
            chain_id = location_to_chain_id(location)
            by_hash = {
                ref: parent[0] for ref in refs
                if (parent := blocks.get((ref, chain_id))) is not None and
                parent[0] > 0 and parent[1] == timestamp
            }
            if len(by_hash) == len(refs) and len(set(by_hash.values())) > 1:
                order[location] = by_hash

        if order:
            batch_order = orders[timestamp] = BlockOrder(events[start:end], order)
            batch_order.sort()
            events[start:end] = batch_order.events

    return orders
