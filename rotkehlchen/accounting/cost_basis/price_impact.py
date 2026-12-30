"""Trace missing prices to the PnL events that use them in a single report snapshot."""
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, TypedDict

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_MAX_AFFECTED_EVENT_IDS: Final = 100
# ACB snapshots use negated SQLite row IDs. Shared price groups live below that range.
_FIRST_PRICE_GROUP: Final = -(1 << 63)


class MissingPriceImpact(TypedDict):
    direct: bool
    affected_events_count: int
    affected_event_ids: list[int]


@dataclass(eq=False, slots=True)
class SharedPrice:
    """A common rate used by multiple receipts. Its impact is computed once per report."""
    consumers: set[int] = field(default_factory=set)
    impact: tuple[int, list[int]] | None = None
    subsequent: list[SharedPrice] = field(default_factory=list)

    @staticmethod
    def all_consumers(prices: Iterable[SharedPrice]) -> Iterator[int]:
        """Walk later allocations once, including where a transfer split the holding."""
        pending = list(prices)
        seen: set[SharedPrice] = set()
        while pending:
            price = pending.pop()
            if price in seen:
                continue
            seen.add(price)
            yield from price.consumers
            pending.extend(price.subsequent)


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
    deferred_sales: set[int] = field(default_factory=set)
    lot_consumers: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    price_consumers: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    shared_prices: defaultdict[int, set[SharedPrice]] = field(
        default_factory=lambda: defaultdict(set),
    )
    _pool_impacts: dict[int, tuple[int, list[int]]] = field(default_factory=dict)
    _pool_spends: dict[int, tuple[int, list[int]]] | None = None
    _deferred_impacts: dict[int, tuple[int, list[int]]] = field(default_factory=dict)
    _next_price_group: int = _FIRST_PRICE_GROUP
    _shared_indexed: bool = False

    def share_price_consumers(self, consumers: set[int], following: int | None) -> int:
        """Store a group of consumers once, including any later groups it can reach."""
        node = self._next_price_group
        self._next_price_group -= 1
        self.lot_consumers[node].update(consumers)
        if following is not None:
            self.lot_consumers[node].add(following)
        return node

    def _index_price_groups(self) -> None:
        """Reuse the count and preview of later sales for each earlier pool quote.

        Groups are created newest first. A transfer or deferred sale can branch into
        another pool, so it and all preceding groups need the general dependency walk.
        """
        tails: dict[int, set[int]] = {}
        for node in range(_FIRST_PRICE_GROUP, self._next_price_group, -1):
            targets = self.lot_consumers[node]
            if (following := min(targets)) <= _FIRST_PRICE_GROUP:
                if (seen := tails.pop(following, None)) is None:
                    continue
                preview = self._pool_impacts[following][1].copy()
            else:
                seen = set()
                preview = []
            for spend in targets:
                if spend <= _FIRST_PRICE_GROUP:
                    continue
                if self.lot_consumers.get(spend):
                    break
                if spend in self.basis_spend_ids and spend not in seen:
                    seen.add(spend)
                    preview.append(spend)
            else:
                tails[node] = seen
                self._pool_impacts[node] = len(seen), sorted(preview)[:_MAX_AFFECTED_EVENT_IDS]

    def _index_shared_prices(self) -> None:
        """Count each chain of UK pool draws once, from the latest sale backwards.

        Several purchases can feed the same draw. Undo each branch's additions before
        visiting its siblings so that overlapping direct matches count only once.
        Splits into multiple pools and transfers still use the general graph walk.
        """
        parents: defaultdict[SharedPrice, list[SharedPrice]] = defaultdict(list)
        pending = [price for prices in self.shared_prices.values() for price in prices]
        visited: set[SharedPrice] = set()
        roots: list[SharedPrice] = []
        while pending:
            price = pending.pop()
            if price in visited:
                continue
            visited.add(price)
            if not price.subsequent:
                roots.append(price)
            elif len(price.subsequent) == 1:
                parents[price.subsequent[0]].append(price)
            pending.extend(price.subsequent)

        seen: set[int] = set()
        stack: list[tuple[SharedPrice, set[int] | None]] = [(root, None) for root in roots]
        while stack:
            price, added = stack.pop()
            if added is not None:
                seen.difference_update(added)
                continue
            if any(self.lot_consumers.get(event_id) for event_id in price.consumers):
                continue
            added = (price.consumers & self.basis_spend_ids) - seen
            seen.update(added)
            following = price.subsequent[0].impact if price.subsequent else None
            preview = following[1] if following is not None else []
            price.impact = len(seen), sorted([*preview, *added])[:_MAX_AFFECTED_EVENT_IDS]
            stack.append((price, added))
            stack.extend((parent, None) for parent in parents.get(price, ()))

    def _index_pool_spends(self) -> dict[int, tuple[int, list[int]]]:
        """Index ACB pools without transfers in one pass, newest spend first.

        A snapshot (negative row ID) points to its spend and optionally the next snapshot.
        Earlier receipts share the same list with a longer prefix. A transfer branches into
        another pool, so it and all earlier snapshots use the general dependency walk.
        """
        snapshots: dict[int, tuple[int, list[int]]] = {}
        tails: dict[int, tuple[list[int], set[int]]] = {}
        for node in sorted(key for key in self.lot_consumers if _FIRST_PRICE_GROUP < key < 0):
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

    def _walk_lots(self, event_id: int, pending: set[int]) -> set[int]:
        """Find all downstream consumers, including links outside the report period."""
        visited = {event_id}
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            pending.update(self.lot_consumers.get(current, ()))
        visited.remove(event_id)
        return visited

    def _report_spends(self, consumers: set[int]) -> tuple[int, list[int]]:
        affected = consumers & self.basis_spend_ids
        return len(affected), sorted(affected)[:_MAX_AFFECTED_EVENT_IDS]

    def _deferred_impact(self, event_id: int) -> tuple[int, list[int]] | None:
        """Share the downstream count and preview along Canadian sale/repurchase chains.

        Walk a branching tail once, then extend the result for each preceding sale. A
        cycle back to a sale in the chain needs the general walk to avoid double counting.
        """
        path: dict[int, None] = {}
        node = event_id
        while (result := self._deferred_impacts.get(node)) is None:
            if not (consumers := self.lot_consumers.get(node)):
                result = 0, []
                break
            if node in path:
                return None
            if len(consumers) > 1:
                reachable = self._walk_lots(node, consumers.copy())
                if not reachable.isdisjoint(path):
                    return None
                result = self._report_spends(reachable)
                break
            path[node] = None
            node = next(iter(consumers))

        count, ids = result
        for parent in reversed(path):
            if node in self.basis_spend_ids:
                count += 1
                ids = sorted([*ids, node])[:_MAX_AFFECTED_EVENT_IDS]
            if parent in self.deferred_sales:
                self._deferred_impacts[parent] = count, ids
            node = parent
        return count, ids

    def _affected_spends(self, event_id: int) -> tuple[int, list[int]]:
        """Return a count and bounded preview. Receipts in one ACB pool can share both."""
        pending = set(self.price_consumers.get(event_id, ()))
        # A validator exit may realize a loss and move principal under the same ID.
        # The price of the loss does not change the principal's carried basis.
        if event_id not in self.transferred_principal_ids:
            if len(pending) == 0 and event_id in self.deferred_sales and (
                deferred := self._deferred_impact(event_id)
            ) is not None:
                return deferred
            pending.update(self.lot_consumers.get(event_id, ()))
            # A capitalized fee feeds its sale through a price edge. Include that sale
            # in the preview, but keep the general walk if a cycle can count the fee itself.
            if (
                len(pending) == 1 and (sale := next(iter(pending))) in self.deferred_sales and
                event_id not in self.basis_spend_ids and
                (deferred := self._deferred_impact(sale)) is not None
            ):
                if sale not in self.basis_spend_ids:
                    return deferred
                count, ids = deferred
                return count + 1, sorted([*ids, sale])[:_MAX_AFFECTED_EVENT_IDS]
        shared = None
        if prices := self.shared_prices.get(event_id):
            if not self._shared_indexed:
                self._index_shared_prices()
                self._shared_indexed = True
            # A payment may also price a different asset. Only share the complete
            # result when this price accounts for every outgoing edge.
            if len(prices) == 1 and pending.issubset((price := next(iter(prices))).consumers):
                if price.impact is not None:
                    return price.impact
                shared = price
            pending.update(SharedPrice.all_consumers(prices))
        if len(pending) == 1 and (node := next(iter(pending))) < 0:
            pool = node
            if self._pool_spends is None:
                self._pool_spends = self._index_pool_spends()
                self._index_price_groups()
            if (cached := self._pool_impacts.get(pool)) is not None:
                return cached
            if (snapshot := self._pool_spends.get(pool)) is not None:
                count, ids = snapshot
                return count, sorted(ids[max(0, count - _MAX_AFFECTED_EVENT_IDS):count])
        else:
            pool = None
        result = self._report_spends(self._walk_lots(event_id, pending))
        if shared is not None:
            shared.impact = result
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
