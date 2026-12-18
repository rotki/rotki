"""Trace missing prices to the PnL events that use them in a single report snapshot."""
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Final, TypedDict

_MAX_AFFECTED_EVENT_IDS: Final = 100


class MissingPriceImpact(TypedDict):
    direct: bool
    affected_events_count: int
    affected_event_ids: list[int]


@dataclass(slots=True)
class PnlPriceDependencies:
    """Reverse edges from inputs to their consumers, populated only for the report inbox.

    A missing price on a swap can affect both its proceeds and the acquired asset's basis.
    A change to the spent asset's *basis* cannot change its market price. Keep those edges
    separate so that following lots through a priced swap stops at the disposal.
    """
    unpriced_event_ids: set[int] = field(default_factory=set)
    basis_spend_ids: set[int] = field(default_factory=set)
    transferred_principal_ids: set[int] = field(default_factory=set)
    lot_consumers: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    price_consumers: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    _pool_impacts: dict[int, tuple[int, list[int]]] = field(default_factory=dict)
    _pool_spends: dict[int, tuple[int, list[int]]] | None = None

    def _index_pool_spends(self) -> dict[int, tuple[int, list[int]]]:
        """Index ACB pools without transfers in one pass, newest spend first.

        A snapshot (negative row ID) points to its spend and optionally the next snapshot.
        Earlier receipts share the same list with a longer prefix. A transfer branches into
        another pool, so it and all earlier snapshots use the general dependency walk.
        """
        snapshots: dict[int, tuple[int, list[int]]] = {}
        tails: dict[int, tuple[list[int], set[int]]] = {}
        for node in sorted(key for key in self.lot_consumers if key < 0):
            targets = self.lot_consumers[node]
            spend = max(targets)
            if self.lot_consumers.get(spend):
                continue
            if len(targets) == 1:
                ids: list[int] = []
                seen: set[int] = set()
            elif (tail := tails.pop(min(targets), None)) is not None:
                ids, seen = tail
            else:
                continue
            if spend in self.basis_spend_ids and spend not in seen:
                seen.add(spend)
                ids.append(spend)
            tails[node] = ids, seen
            snapshots[node] = len(ids), ids

        return snapshots

    def _affected_spends(self, event_id: int) -> tuple[int, list[int]]:
        """Return a count and bounded preview. Receipts in one ACB pool can share both."""
        pending = set(self.price_consumers.get(event_id, ()))
        # A validator exit may realize a loss and move principal under the same ID.
        # The price of the loss does not change the principal's carried basis.
        if event_id not in self.transferred_principal_ids:
            pending.update(self.lot_consumers.get(event_id, ()))
        if len(pending) == 1 and (node := next(iter(pending))) < 0:
            pool = node
            if (cached := self._pool_impacts.get(pool)) is not None:
                return cached
            if self._pool_spends is None:
                self._pool_spends = self._index_pool_spends()
            if (snapshot := self._pool_spends.get(pool)) is not None:
                count, ids = snapshot
                return count, sorted(ids[max(0, count - _MAX_AFFECTED_EVENT_IDS):count])
        else:
            pool = None
        visited = {event_id}
        affected = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if current in self.basis_spend_ids:
                affected.add(current)
            pending.update(self.lot_consumers.get(current, ()))

        result = len(affected), sorted(affected)[:_MAX_AFFECTED_EVENT_IDS]
        if pool is not None:
            self._pool_impacts[pool] = result
        return result

    def impact(self, event_id: int | None) -> MissingPriceImpact | None:
        """Return distinct affected report events, with the directly excluded event first."""
        if event_id is None:
            return None
        count, ids = self._affected_spends(event_id)
        direct = event_id in self.unpriced_event_ids
        if not direct and count == 0:
            return None  # The price may only concern an open acquisition or unfinished processing.

        return {
            'direct': direct,
            'affected_events_count': count + int(direct),
            'affected_event_ids': [event_id, *ids][:_MAX_AFFECTED_EVENT_IDS] if direct else ids,
        }
