"""Price dependencies for UK acquisitions skipped because an input quote is missing."""
import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.base import remaining_after_consumption
from rotkehlchen.accounting.cost_basis.lots import sum_lot_quantities
from rotkehlchen.accounting.cost_basis.price_impact import SharedPrice
from rotkehlchen.constants import ZERO
from rotkehlchen.fval import FVal
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from typing import Any

    from rotkehlchen.db.drivers.sqlite import DBCursor


UK_PENDING_INPUTS: Final = 'uk_pending_inputs'
UK_PENDING_PRICES: Final = 'uk_pending_prices'
UK_PENDING_GROUP: Final = 'uk_pending_group'
type _PriceRef = tuple[str, int]  # Asset and either a payment or a prior pool draw.


@dataclass(slots=True)
class _PendingPool:
    """Extra units after repricing and the purchase days that can affect this average."""
    extra: FVal = ZERO
    refs: set[_PriceRef] = field(default_factory=set)

    def add(self, amount: FVal, days: Iterable[_PriceRef]) -> None:
        self.extra = sum_lot_quantities((self.extra.num, amount.num))
        self.refs.update(days)


class UKPriceGaps:
    """Store each missing allocation once and share its dependencies across pool draws."""

    def __init__(self) -> None:
        self.inputs: defaultdict[int, dict[str, list[int]]] = defaultdict(dict)
        self.direct: defaultdict[int, set[int]] = defaultdict(set)
        self.additions: defaultdict[int, list[tuple[Bucket, FVal, set[int]]]] = defaultdict(list)
        self.pools: dict[Bucket, _PendingPool] = {}
        self.draws: dict[int, _PendingPool] = {}

    def add_to_pool(self, pool: Bucket, amount: FVal, days: Iterable[_PriceRef]) -> None:
        if (pending := self.pools.get(pool)) is None:
            self.pools[pool] = pending = _PendingPool()
        pending.add(amount, days)

    def activate(self, event_id: int) -> None:
        """A missing purchase or a displaced pool draw can only affect later disposals."""
        for pool, amount, inputs in self.additions.pop(event_id, ()):
            self.add_to_pool(pool, amount, ((pool.asset, anchor) for anchor in inputs))

    def draw(
            self,
            pool: Bucket,
            event_id: int | None,
            uncovered: FVal,
            depleted: bool,
    ) -> frozenset[_PriceRef]:
        """A transfer carries the inputs, a sale references them from its spend row."""
        pending = self.pools[pool]
        if event_id is not None:
            self.draws[event_id] = pending
        pending.extra = remaining_after_consumption(pending.extra, min(pending.extra, uncovered))
        if depleted and pending.extra == ZERO:
            del self.pools[pool]
        return frozenset(pending.refs) if event_id is None else frozenset()

    def spend(
            self,
            event_id: int,
            asset: str,
    ) -> tuple[set[int], dict[str, list[int]] | None]:
        """Collapse the old references into this draw before recording the next addition."""
        anchors = self.direct.pop(event_id, set())
        if (pool := self.draws.pop(event_id, None)) is None:
            return anchors, None

        if len(pool.refs) == 1:
            source, anchor = next(iter(pool.refs))
            if source == asset:
                anchors.add(anchor)
                return anchors, None

        group: dict[str, list[int]] = {}
        for source, anchor in sorted(pool.refs):
            group.setdefault(source, []).append(anchor)
        # Reuse this row as a boundary. A subsequent day stores only its additions
        # and a reference to this group, even after a checkpoint or basis transfer.
        pool.refs = {(asset, event_id)}
        anchors.add(event_id)
        return anchors, group

    def checkpoint(self) -> list[tuple[Bucket, str, list[_PriceRef]]]:
        return [
            (pool, str(pending.extra.num), sorted(pending.refs))
            for pool, pending in self.pools.items()
        ]

    def restore(self, state: Iterable[list[Any]]) -> None:
        self.pools = {
            Bucket(*bucket): _PendingPool(FVal(amount), set(map(tuple, inputs)))
            for bucket, amount, inputs in state
        }


def pending_price_inputs(
        cursor: DBCursor,
        groups: dict[tuple[int, str], set[int]],
) -> Iterator[tuple[list[int], SharedPrice]]:
    """Load prior draws and payments in one query, even outside the report range.

    Traverse shared boundaries by event ID, then restrict each edge to the original
    asset. An exit may allocate several tokens, with different later sales for each.
    Keep the links between groups instead of copying the list of sales to every input.
    """
    if len(groups) == 0:
        return

    inputs: dict[tuple[int, str], list[int]] = {}
    shared: dict[tuple[int, str], list[tuple[int, str]]] = {}
    for event_id, asset, lots_json in cursor.execute(
        'WITH RECURSIVE anchors(id) AS ('
        'SELECT value FROM json_each(?) UNION '
        'SELECT ref.value FROM anchors a JOIN event_cost_basis b '
        "ON b.event_identifier=a.id AND b.direction='spend' "
        f"CROSS JOIN json_each(b.lots_consumed_json, '$[0].{UK_PENDING_GROUP}') AS g "
        'CROSS JOIN json_each(g.value) AS ref) '
        'SELECT b.event_identifier, b.asset, b.lots_consumed_json FROM anchors a '
        "JOIN event_cost_basis b ON b.event_identifier=a.id AND b.direction='spend'",
        (json.dumps(sorted({anchor for anchor, _ in groups})),),
    ):
        if not lots_json or not (lots := json.loads(lots_json)):
            continue

        for source, ids in lots[0].get(UK_PENDING_INPUTS, {}).items():
            inputs[event_id, source] = ids
        if group := lots[0].get(UK_PENDING_GROUP):
            shared[event_id, asset] = [
                (day, source) for source, days in group.items() for day in days
            ]

    prices = {key: SharedPrice(consumers=consumers) for key, consumers in groups.items()}
    pending = list(prices)
    while pending:
        key = pending.pop()
        for parent in shared.get(key, ()):
            if parent not in prices:
                prices[parent] = SharedPrice()
                pending.append(parent)
            prices[parent].subsequent.append(prices[key])

    for key, price in prices.items():
        if sources := inputs.get(key):
            yield sources, price
        elif key not in shared:
            # A partial withdrawal or fee collection references the payout legs directly.
            yield [key[0]], price
