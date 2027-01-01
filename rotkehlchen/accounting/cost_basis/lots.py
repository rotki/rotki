"""Acquisition lots grouped by cost basis pool and ordered by the selected method."""
from collections import OrderedDict
from collections.abc import Hashable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, Inexact, getcontext, localcontext
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.base import (
    AssetAcquisitionEvent,
    AverageCostBasisMethod,
    BaseCostBasisMethod,
    HIFOCostBasisMethod,
    LotTotals,
    create_cost_basis_method,
    remaining_after_consumption,
)
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.types import CostBasisMethod, Price, Timestamp

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


# RECEIVE rows have no consumed lots. The JSON column can instead hold acquisition metadata.
# For transfer-in rows it holds source spend IDs; for swaps it holds the inputs that priced
# the receipt (the outgoing leg when it priced the swap or was unpriced, plus capitalized
# fees that contributed to or lacked a price for total fees).
# A swap spend into fiat stores it on its first spend-list entry for capitalized fees
# that changed its proceeds, even when it consumes no lots.
BASIS_DEPENDENCY_EVENT_IDS: Final = 'basis_dependency_event_ids'
# A fork or the identification of an implicit aToken claim brings receipts into a pool
# without a transfer row. Retain the original key for existing fork histories.
ACB_INHERITED_RECEIPTS: Final = 'acb_fork_receipts'
# Reconciliation has no history row. The next row starts a new average.
ACB_POOL_RESET: Final = 'acb_pool_reset'
# A spend or a transfer fee can empty the ACB pool. Receipts store metadata as an object.
ACB_POOL_DEPLETED: Final = 'acb_pool_depleted'
ACB_POOL_DEPLETED_SQL: Final = (
    f"coalesce(json_extract(lots_consumed_json, '$[0].{ACB_POOL_DEPLETED}'), "
    f"json_extract(lots_consumed_json, '$.{ACB_POOL_DEPLETED}'))"
)
# Pool snapshots funding a transfer. Early receipts can fix the average before withdrawal.
ACB_SOURCE_EVENT_IDS: Final = 'acb_source_event_ids'
# A pooled transfer uses the OUT snapshots or its own receipt position for early reservations.
# These price inputs apply only to the transfer row, never to the pool after a drain.
TRANSFER_ACB_SOURCE_EVENT_IDS: Final = 'transfer_acb_source_event_ids'
# Stored on paired swap receive metadata and on the first spend-list entry for a swap fee,
# even when the fee consumes no lots.
SWAP_OUT_EVENT_ID: Final = 'swap_out_event_id'
# Stored on the first spend-list entry for a taxable spend to record whether its effective
# treatment counts cost-basis PnL, even when it consumes no lots.
COUNTS_COST_BASIS: Final = 'counts_cost_basis'
# Stored on the first spend-list entry for a taxable spend to record whether its effective
# treatment also deducts the full spend proceeds as an expense, even when it consumes no lots.
COUNTS_ENTIRE_AMOUNT_SPEND: Final = 'counts_entire_amount_spend'
# Stored on the first spend-list entry when a BASIS_TRANSFER rule pairs the spend with its
# receiving leg, even when it consumes no lots.
BASIS_TRANSFER_IN_EVENT_ID: Final = 'basis_transfer_in_event_id'
# Stored on the first spend-list entry for a taxable spend when a dust shortfall was treated as
# tax-free by the engine (all matched lots were tax-free and shortfall <= dust threshold).
UNCOVERED_TAXABLE: Final = 'uncovered_taxable'
# Stored on ETH2 withdrawal rows when a single event combines validator principal transfer and
# excess staking reward so downstream surfaces preserve both components without re-deriving them.
ETH2_PRINCIPAL_AMOUNT: Final = 'eth2_principal_amount'
ETH2_PRINCIPAL_BASIS: Final = 'eth2_principal_basis'
ETH2_PRINCIPAL_LOT_IDS: Final = 'eth2_principal_lot_ids'
ETH2_CLEANUP_AMOUNT: Final = 'eth2_cleanup_amount'
ETH2_CLEANUP_BASIS: Final = 'eth2_cleanup_basis'
ETH2_CLEANUP_LOT_IDS: Final = 'eth2_cleanup_lot_ids'
ETH2_REWARD_AMOUNT: Final = 'eth2_reward_amount'
ETH2_REWARD_BASIS_PER_UNIT: Final = 'eth2_reward_basis_per_unit'
# A position's taxable quantity can differ from the wallet movement, e.g. the disposed NFT
# fraction on a liquidity withdrawal or only the interest on a loan repayment.
POSITION_DISPOSAL_AMOUNT: Final = 'position_disposal_amount'
# The external part of a pre-fork BTC/BCH payment when neither chain saw every transfer.
PREFORK_PAYMENT_AMOUNT: Final = 'prefork_payment_amount'
POOL_FEES: Final = 'pool_fees'
SPEND_METADATA_KEYS: Final = frozenset({
    SWAP_OUT_EVENT_ID,
    BASIS_DEPENDENCY_EVENT_IDS,
    COUNTS_COST_BASIS,
    COUNTS_ENTIRE_AMOUNT_SPEND,
    BASIS_TRANSFER_IN_EVENT_ID,
    UNCOVERED_TAXABLE,
    POSITION_DISPOSAL_AMOUNT,
    PREFORK_PAYMENT_AMOUNT,
    POOL_FEES,
    ETH2_PRINCIPAL_AMOUNT,
    ETH2_PRINCIPAL_BASIS,
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_CLEANUP_AMOUNT,
    ETH2_CLEANUP_BASIS,
    ETH2_CLEANUP_LOT_IDS,
})


def is_undated_transfer(event_type: HistoryEventType, subtype: HistoryEventSubType) -> bool:
    """Arrival establishes possession, but does not date the original purchase.

    Resolving a standalone bridge withdrawal as external income changes its type to RECEIVE.
    """
    return event_type == HistoryEventType.EXCHANGE_TRANSFER or (
        event_type == HistoryEventType.WITHDRAWAL and subtype == HistoryEventSubType.BRIDGE
    )


class Eth2TransferSlice(NamedTuple):
    """Persisted amount, basis, and lot IDs for an ETH2 principal or cleanup movement."""
    amount: FVal
    basis: FVal
    lot_ids: tuple[str, ...] = ()


class Eth2ReceiveBreakdown(NamedTuple):
    """Principal and reward on a single receipt.

    Principal lot IDs identify carried lots. When empty, the entire receipt
    entered one new lot at the withdrawal price, as on Aave V2.
    """
    principal_amount: FVal
    principal_basis: FVal
    principal_lot_ids: tuple[str, ...]
    reward_amount: FVal
    reward_basis_per_unit: FVal

    def serialize(self) -> dict[str, str | list[str]]:
        return {
            ETH2_PRINCIPAL_AMOUNT: str(self.principal_amount),
            ETH2_PRINCIPAL_BASIS: str(self.principal_basis),
            ETH2_PRINCIPAL_LOT_IDS: list(self.principal_lot_ids),
            ETH2_REWARD_AMOUNT: str(self.reward_amount),
            ETH2_REWARD_BASIS_PER_UNIT: str(self.reward_basis_per_unit),
        }


class BasisSource(StrEnum):
    """Where the basis of a lot created by a receive comes from."""
    # The amount paid is carried by the events themselves, e.g. an acquisition paid in fiat.
    EVENT_AMOUNT = auto()
    # The basis is the market price of the asset, queried from the historical price oracles.
    PRICE_ORACLE = auto()
    # The lots were carried over from another bucket of the user, keeping their basis.
    TRANSFER_IN = auto()
    # The asset was acquired at no cost. It is also what is used when no price can be found.
    ZERO_COST = auto()
    # Lot-only provenance. A conversion carries this missing input to the eventual sale.
    UNPRICED = auto()
    # The receipt adds no acquisition cost, e.g. non-taxable loan principal in France.
    FREE_ACQUISITION = auto()


class CostBasisDirection(StrEnum):
    RECEIVE = auto()
    SPEND = auto()


def _serialize_quantity(amount: FVal) -> str:
    """Preserve partial lots wider than the active context across reports and checkpoints.

    FVal.__str__ normalizes the decimal, which rounds it to the current precision.
    """
    if '.' in (text := format(amount.num, 'f')):
        text = text.rstrip('0').rstrip('.')
    return '0' if text == '-0' else text


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class Lot(AssetAcquisitionEvent):
    """An acquisition with an identity that survives a move to another bucket.

    `index` is the position of the acquisition among all lots of the user. A lot moved to
    another bucket keeps it, so that FIFO and LIFO consume it by when it was acquired and not
    by when it arrived. `basis_source` preserves per-lot provenance when a single event creates
    lots with distinct basis origins (e.g. uncovered zero-basis principal vs priced ETH2 reward).
    """
    lot_id: str
    basis_source: BasisSource | None = None
    # Sibling receipts cannot charge a second fee on the same units across a checkpoint.
    receipt_id: int | None = None
    # Transfers can split an acquisition into lots with different unit costs.
    # Only use their arrival order when both heap priority and timestamp tie.
    arrival: int = 0
    # A transfer may be priced at arrival without revealing the original acquisition date.
    acquisition_date_known: bool = True
    # In transit only. On deposit the destination pool owns the price dependencies.
    pending_prices: frozenset[tuple[str, int]] = frozenset()

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, Lot) and self.timestamp == other.timestamp:
            return self.arrival < other.arrival

        return super().__lt__(other)

    def serialize_state(self) -> list[str | int]:
        state: list[str | int] = [
            self.lot_id,
            self.timestamp,
            self.index,
            _serialize_quantity(self.amount),
            _serialize_quantity(self.remaining_amount),
            _serialize_quantity(self.rate),
        ]
        if self.basis_source is not None:
            state.append(self.basis_source.value)
        if self.receipt_id is not None:
            state.append(self.receipt_id)
        if self.arrival or self.receipt_id is not None:
            state.append(self.arrival)
        if not self.acquisition_date_known or self.basis_source == BasisSource.ZERO_COST:
            state.append(self.acquisition_date_known)
        return state

    @classmethod
    def from_state(cls, state: list[str | int]) -> Lot:
        lot_id, timestamp, index, amount, remaining_amount, rate, *extra = state
        # Read the optional date flag before the arrival since bool is a subclass of int.
        date_known = (
            bool(extra.pop()) if extra and isinstance(extra[-1], bool)
            else not extra or extra[0] != BasisSource.ZERO_COST
        )
        # A receipt id is always followed by an arrival, including zero for HIFO and ACB.
        arrival = int(extra.pop()) if extra and isinstance(extra[-1], int) else 0
        lot = cls(
            arrival=arrival,
            acquisition_date_known=date_known,
            amount=FVal(amount),
            timestamp=Timestamp(int(timestamp)),
            rate=Price(FVal(rate)),
            index=int(index),
            lot_id=str(lot_id),
            basis_source=BasisSource(extra[0]) if extra and isinstance(extra[0], str) else None,
            receipt_id=extra[-1] if extra and isinstance(extra[-1], int) else None,
        )
        lot.remaining_amount = FVal(remaining_amount)
        return lot


class ConsumedLot(NamedTuple):
    lot: Lot
    amount: FVal  # amount taken out of the lot
    basis_per_unit: FVal  # the average basis of the bucket for ACB, otherwise the rate of the lot
    taxable: bool  # False if the lot was held for longer than the tax free period

    def serialize(self) -> dict[str, str | int | bool]:
        result: dict[str, str | int | bool] = {
            'lot_id': self.lot.lot_id,
            'acquired_at': self.lot.timestamp,
            'amount_consumed': _serialize_quantity(self.amount),
            'basis_per_unit': str(self.basis_per_unit),
            'taxable': self.taxable,
        }
        if self.lot.basis_source is not None:
            result['basis_source'] = self.lot.basis_source.value
        if not self.lot.acquisition_date_known or self.lot.basis_source == BasisSource.ZERO_COST:
            result['acquisition_date_known'] = self.lot.acquisition_date_known
        return result


def transfer_basis(moved: list[ConsumedLot]) -> tuple[list[str], FVal]:
    """Lot identifiers and total cost carried by the transfer's covered quantity."""
    return (
        list(dict.fromkeys(entry.lot.lot_id for entry in moved)),
        sum((entry.amount * entry.basis_per_unit for entry in moved), start=ZERO),
    )


def sum_lot_amounts(lots: Sequence[ConsumedLot]) -> FVal:
    """Sum source quantities without rounding small slices out of a covered transfer."""
    if len(lots) <= 1:
        return lots[0].amount if lots else ZERO

    return sum_lot_quantities([entry.amount.num for entry in lots])


def sum_lot_quantities(quantities: Sequence[Decimal]) -> FVal:
    """Keep scaled slices exact in both inventory and serialized disposal reports."""
    if len(quantities) <= 1:
        return FVal._from_decimal(quantities[0]) if quantities else ZERO

    with localcontext() as ctx:
        ctx.prec *= 2
        ctx.traps[Inexact] = True
        try:
            return FVal._from_decimal(sum(quantities, ZERO.num))
        except Inexact:
            # Allow for the widest exponent gap and a carry when many slices are summed.
            ctx.prec = max(q.adjusted() for q in quantities) - min(
                int(q.as_tuple().exponent) for q in quantities
            ) + len(str(len(quantities))) + 1
            return FVal._from_decimal(sum(quantities, ZERO.num))


def allocate_transfer_amounts(
        amounts: Sequence[FVal],
        source_amount: FVal,
        destination_amount: FVal,
) -> list[FVal]:
    """Scale positive weights, leaving the exact remainder for the largest share.

    When the totals are close, apportion the difference so even a tiny fee keeps
    its sign on every leg. When shrinking by more than half, apportion the net
    instead so a tiny receipt cannot disappear in the subtraction.
    """
    if len(amounts) == 1:
        return [destination_amount]
    if source_amount == destination_amount:
        return list(amounts)

    increase = destination_amount > source_amount
    difference = (
        remaining_after_consumption(destination_amount, source_amount) if increase else
        remaining_after_consumption(source_amount, destination_amount)
    )
    target = min(destination_amount, difference)
    largest = max(range(len(amounts)), key=amounts.__getitem__)
    shares = [
        ZERO if i == largest else amount * target / source_amount
        for i, amount in enumerate(amounts)
    ]
    shares[largest] = remaining_after_consumption(
        target, sum_lot_quantities([share.num for share in shares]),
    )
    if target == destination_amount:
        return shares
    if increase:
        return [
            sum_lot_quantities((amount.num, share.num))
            for amount, share in zip(amounts, shares, strict=True)
        ]
    return list(map(remaining_after_consumption, amounts, shares, strict=True))


def scale_transferred_lots(
        moved: list[ConsumedLot],
        source_amount: FVal,
        destination_amount: FVal,
        *,
        matched: bool = False,
) -> tuple[list[ConsumedLot], FVal]:
    """Return converted lots and the destination units without a source lot.

    Multiplying each amount by a rounded ratio can leave dust even with one lot.
    Allocate the shortfall alongside the known lots. Keep one common decimal scale
    so consuming the lots in a different order still exhausts the exact total.
    """
    if source_amount <= ZERO:
        return moved, ZERO
    if not moved:
        return [], destination_amount

    covered = min(source_amount, sum_lot_amounts(moved))
    unknown = remaining_after_consumption(source_amount, covered)
    if source_amount == destination_amount:
        return moved, unknown

    amounts = [entry.amount for entry in moved]
    if unknown > ZERO:
        amounts.append(unknown)

    if matched and destination_amount < source_amount:
        # Keep the precision of a product through both divisions. A later sale can
        # draw part of the same acquisition from more than one receipt.
        with localcontext(prec=getcontext().prec * 2):
            converted = allocate_transfer_amounts(amounts, source_amount, destination_amount)
            missing = converted.pop() if unknown > ZERO else ZERO
            return _rescale_lots(moved, converted), missing

    if len(amounts) == 1:
        converted = [destination_amount]
    else:
        # Even at reduced precision the largest slice can fund one step per tiny lot.
        digits = len(str(len(amounts)))
        precision = max(getcontext().prec, 2 * digits + 1)
        step = Decimal(1).scaleb(destination_amount.num.adjusted() - precision + 1)
        with localcontext(prec=precision + digits + 1):
            largest = max(range(len(amounts)), key=amounts.__getitem__)
            converted = [
                ZERO if i == largest else
                FVal(max(step, (destination_amount * value / source_amount).num.quantize(
                    step, rounding=ROUND_DOWN,
                ))) for i, value in enumerate(amounts)
            ]
            converted[largest] = remaining_after_consumption(
                destination_amount, sum(converted, start=ZERO),
            )

    missing = converted.pop() if unknown > ZERO else ZERO
    return _rescale_lots(moved, converted), missing


def _rescale_lots(moved: list[ConsumedLot], converted: list[FVal]) -> list[ConsumedLot]:
    # Dividing the cost of each lot by its rounded share can give two equal rates
    # different priorities in the HIFO heap, changing which holding period applies.
    totals: dict[FVal, tuple[FVal, FVal]] = {}
    for entry, amount in zip(moved, converted, strict=True):
        before, after = totals.get(entry.basis_per_unit, (ZERO, ZERO))
        totals[entry.basis_per_unit] = (before + entry.amount, after + amount)
    rates = {rate: rate * before / after for rate, (before, after) in totals.items()}
    return [
        entry._replace(amount=amount, basis_per_unit=rates[entry.basis_per_unit])
        for entry, amount in zip(moved, converted, strict=True)
    ]


class SpendResult(NamedTuple):
    consumed: list[ConsumedLot]
    taxable_amount: FVal  # includes any amount for which no lot was found
    taxable_basis: FVal
    taxfree_basis: FVal
    uncovered_amount: FVal = ZERO

    @property
    def basis_removed(self) -> FVal:
        return self.taxable_basis + self.taxfree_basis

    @property
    def is_uncovered_taxfree_dust(self) -> bool:
        """Whether an uncovered dust shortfall was treated as tax-free alongside tax-free lots."""
        return (
            self.uncovered_amount > ZERO and
            self.taxable_amount == ZERO and
            any(not entry.taxable for entry in self.consumed)
        )


@dataclass(slots=True)
class SharedAverageCost:
    """Cost shared by several custody buckets, independent of their individual lot heaps."""

    amount: FVal = ZERO
    basis: FVal = ZERO

    def credit(self, amount: FVal, basis: FVal) -> None:
        self.amount = sum_lot_quantities((self.amount.num, amount.num))
        self.basis += basis

    def debit(self, amount: FVal) -> None:
        if amount == ZERO:
            return
        if amount == self.amount:
            self.amount = self.basis = ZERO
            return
        remaining = remaining_after_consumption(self.amount, amount)
        self.basis *= remaining / self.amount
        self.amount = remaining

    def debit_lots(self, lots: list[ConsumedLot]) -> None:
        """Match AverageCostBasisMethod's rounding after each consumed slice."""
        for entry in lots:
            self.debit(entry.amount)

    def share(self, amount: FVal) -> FVal:
        return self.basis if amount == self.amount else self.basis * amount / self.amount


class BucketLots[K: Hashable]:
    """The lots of each bucket, consumed in the order of the given cost basis method."""

    def __init__(
            self,
            settings: DBSettings,
            pool_key: Callable[[K], K] = lambda bucket: bucket,
            manager_factory: Callable[[], BaseCostBasisMethod] | None = None,
    ) -> None:
        self.pool_key = pool_key
        self._manager_factory = manager_factory
        self.settings = settings
        self._fifo = settings.cost_basis_method in (CostBasisMethod.FIFO, CostBasisMethod.FRANCE)
        self.shared_acb: Callable[[K], SharedAverageCost | None] | None = None
        self._buckets: dict[K, BaseCostBasisMethod] = {}
        self._balance_candidates: OrderedDict[K, None] | None = (
            OrderedDict() if settings.cost_basis_method == CostBasisMethod.FRANCE else None
        )
        self._acb_sources: dict[K, set[int]] = {}
        self._shared: dict[BaseCostBasisMethod, int] = {}
        self._next_order = 0
        self.has_unpriced_lots = False

    def _for_write(self, bucket: K) -> BaseCostBasisMethod:
        """Detach a shared heap before mutating it. Lot.remaining_amount is mutable."""
        if self._balance_candidates is not None:
            self._balance_candidates[bucket] = None
        if (manager := self._buckets.get(bucket)) is None:
            manager = (
                self._manager_factory() if self._manager_factory is not None else
                create_cost_basis_method(self.settings.cost_basis_method)
            )
            if not isinstance(manager, AverageCostBasisMethod):
                manager.lot_totals = LotTotals()
            self._buckets[bucket] = manager
        elif manager in self._shared:
            self._release(manager)
            manager = self._buckets[bucket] = manager.clone()

        return manager

    def _add_lot(
            self,
            manager: BaseCostBasisMethod,
            lot: Lot,
            pool: SharedAverageCost | None = None,
    ) -> None:
        if lot.basis_source == BasisSource.UNPRICED:
            self.has_unpriced_lots = True
        if self.has_unpriced_lots and isinstance(
            manager, AverageCostBasisMethod | HIFOCostBasisMethod,
        ):
            # A missing price changes the pool average or which HIFO lot is selected.
            # Every withdrawal can inherit this uncertainty until the pool empties.
            # Mark existing lots only once, when the first missing input joins the pool.
            first = next(manager.processing_iterator(), None)
            if isinstance(first, Lot) and first.basis_source == BasisSource.UNPRICED:
                lot.basis_source = BasisSource.UNPRICED
            elif lot.basis_source == BasisSource.UNPRICED:
                for existing in manager.get_acquisitions():
                    assert isinstance(existing, Lot)
                    existing.basis_source = BasisSource.UNPRICED

        manager.add_in_event(lot, order=lot.index)
        if manager.lot_totals is not None:
            manager.lot_totals.adjust(lot.remaining_amount, lot.rate)
        if pool is not None:
            pool.credit(lot.remaining_amount, lot.remaining_amount * lot.rate)

    def _pool(self, bucket: K) -> SharedAverageCost | None:
        return None if self.shared_acb is None else self.shared_acb(bucket)

    def _release(self, manager: BaseCostBasisMethod) -> None:
        if (owners := self._shared[manager]) == 2:
            del self._shared[manager]
        else:
            self._shared[manager] = owners - 1

    def _share(self, source: K, destination: K) -> None:
        """Forks with identical holdings share a single heap and checkpoint entry."""
        manager = self._buckets[destination] = self._buckets[source]
        if self._balance_candidates is not None:
            self._balance_candidates[destination] = None
        self._shared[manager] = self._shared.get(manager, 1) + 1
        if source in self._acb_sources:
            self._acb_sources[destination] = self._acb_sources[source].copy()

    def serialize_state(self) -> tuple[int, list[tuple[K, dict[str, Any]]]]:
        """The lots of every bucket, to be restored by `restore_state`.

        The lots of a bucket are listed in the order of its heap, which pushing them back in
        reproduces exactly, including the order between lots that the method ranks the same.
        Unchanged forks refer to the first identical bucket by its position in this checkpoint.
        """
        states: list[tuple[K, dict[str, Any]]] = []
        shared: dict[tuple[BaseCostBasisMethod, tuple[int, ...]], int] = {}
        for bucket, manager in self._buckets.items():
            if manager in self._shared:
                key = (manager, self.acb_sources(bucket))
                if key in shared:
                    states.append((bucket, {'shared_with': shared[key]}))
                    continue

                shared[key] = len(states)

            states.append((bucket, self._serialize_bucket(bucket, manager)))

        return self._next_order, states

    def _serialize_bucket(self, bucket: K, manager: BaseCostBasisMethod) -> dict[str, Any]:
        return {
            'lots': [
                lot.serialize_state()  # type: ignore[attr-defined]  # only lots are added to the buckets
                for lot in manager.get_acquisitions()
            ],
            'acb': (
                [_serialize_quantity(manager.current_amount), str(self.basis_remaining(bucket))]
                if isinstance(manager, AverageCostBasisMethod) else None
            ),
            **(
                {'acb_sources': sorted(sources)}
                if (sources := self._acb_sources.get(bucket)) else {}
            ),
        }

    def restore_state(self, next_order: int, buckets: list[tuple[K, dict[str, Any]]]) -> None:
        """Replace the lots with ones serialized by `serialize_state`.

        Raises DeserializationError for inconsistent ACB totals or an ambiguous FIFO/LIFO
        order, leaving the current state untouched.
        """
        restored: BucketLots[K] = BucketLots(self.settings, manager_factory=self._manager_factory)
        restored._next_order = next_order
        for bucket, state in buckets:
            if 'shared_with' in state:
                restored._share(buckets[state['shared_with']][0], bucket)
                continue

            manager = restored._for_write(bucket)
            seen: set[tuple[int, Timestamp, int]] = set()
            for lot_state in state['lots']:
                lot = Lot.from_state(lot_state)
                if self._fifo or self.settings.cost_basis_method == CostBasisMethod.LIFO:
                    key = (lot.index, lot.timestamp, lot.arrival)
                    if key in seen:
                        # Old checkpoints lack the arrival order. Replay from an earlier one.
                        raise DeserializationError('Inconsistent checkpoint: ambiguous lot order')
                    seen.add(key)
                restored._add_lot(manager, lot)
            if isinstance(manager, AverageCostBasisMethod):
                if not isinstance(acb := state.get('acb'), list | tuple) or len(acb) != 2:
                    raise DeserializationError(
                        f'Inconsistent ACB checkpoint: missing totals for bucket {bucket}',
                    )
                try:
                    current_amount = FVal(acb[0])
                    current_total_acb = FVal(acb[1])
                except ValueError as e:
                    raise DeserializationError(
                        f'Inconsistent ACB checkpoint: invalid totals {acb} for bucket {bucket}',
                    ) from e
                manager.restore_totals(
                    current_amount=current_amount,
                    current_total_acb=current_total_acb,
                )
                if sources := state.get('acb_sources'):
                    restored._acb_sources[bucket] = set(sources)

        self.has_unpriced_lots = restored.has_unpriced_lots
        self._buckets = restored._buckets
        self._balance_candidates = restored._balance_candidates
        self._acb_sources = restored._acb_sources
        self._shared = restored._shared
        self._next_order = restored._next_order

    @staticmethod
    def _average_basis(
            manager: BaseCostBasisMethod,
            pool: SharedAverageCost | None,
    ) -> FVal | None:
        """The basis of each unit in an ACB bucket. None for the other methods."""
        if not isinstance(manager, AverageCostBasisMethod) or manager.current_amount == ZERO:
            return None

        if pool is not None:
            return pool.basis / pool.amount
        return manager.current_total_acb / manager.current_amount

    def reserve_order(self, count: int = 1) -> int:
        """Reserve `count` consecutive monotonic acquisition order slots for a deferred event."""
        order = self._next_order
        self._next_order += count
        return order

    def _reserve_arrivals(self, count: int) -> int:
        """Break ties for inherited lots, leaving other methods' priorities unchanged."""
        if self._fifo:
            return self.reserve_order(count) + 1
        if self.settings.cost_basis_method == CostBasisMethod.LIFO:
            return -(self.reserve_order(count) + count)
        return 0

    def obtain(
            self,
            bucket: K,
            lot_id: str,
            amount: FVal,
            basis_per_unit: FVal,
            timestamp: Timestamp,
            order: int | None = None,
            basis_source: BasisSource | None = None,
            receipt_id: int | None = None,
            acquisition_date_known: bool = True,
    ) -> None:
        """Add a new lot to the bucket, at `order` if given or after every lot added before it."""
        bucket = self.pool_key(bucket)
        arrival = 0
        if order is None:
            lot_order = self.reserve_order()
        else:
            lot_order = order
            if order >= self._next_order:
                self._next_order = order + 1
            else:
                # A pool can return several slices with the same original acquisition index.
                arrival = self._reserve_arrivals(1)
        lot = Lot(
            amount=amount,
            timestamp=timestamp,
            rate=Price(basis_per_unit),
            index=lot_order,
            arrival=arrival,
            lot_id=lot_id,
            basis_source=basis_source,
            acquisition_date_known=acquisition_date_known,
            receipt_id=receipt_id,
        )
        self._add_lot(self._for_write(bucket), lot, self._pool(bucket))

    def spend(
            self,
            bucket: K,
            asset: Asset,
            amount: FVal,
            timestamp: Timestamp,
            event: HistoryBaseEntry | None = None,
    ) -> SpendResult:
        """Consume lots of the bucket for the given amount.

        Any part of the amount that no lot covers has no basis and counts as taxable.
        """
        bucket = self.pool_key(bucket)
        pool = self._pool(bucket)
        average_basis = self._average_basis(manager := self._for_write(bucket), pool)
        info = manager.calculate_spend_cost_basis(
            spending_amount=amount,
            spending_asset=asset,
            timestamp=timestamp,
            settings=self.settings,
            average_cost_basis=average_basis,
            event=event,
        )
        consumed = [ConsumedLot(
            lot=matched.event,  # type: ignore[arg-type]  # only lots are added to the buckets
            amount=matched.amount,
            basis_per_unit=matched.event.rate if average_basis is None else average_basis,
            taxable=matched.taxable,
        ) for matched in info.matched_acquisitions if matched.amount > ZERO]
        covered = sum_lot_amounts(consumed)
        # Price the combined disposal once, independently of receipt order.
        taxable_basis, taxfree_basis = info.taxable_bought_cost, info.taxfree_bought_cost
        if len(consumed) > 1 and all(
            part.lot.receipt_id is not None and part.taxable == consumed[0].taxable
            for part in consumed
        ):
            if average_basis is not None:
                basis = average_basis * covered
                if pool is not None:
                    pool.debit(covered)
                elif isinstance(manager, AverageCostBasisMethod):
                    manager.current_total_acb = average_basis * manager.current_amount
            else:
                with localcontext(prec=getcontext().prec * 2):
                    cost = sum(
                        (part.amount * part.basis_per_unit for part in consumed), start=ZERO,
                    )
                basis = FVal._from_decimal(+cost.num)
            if consumed[0].taxable:
                taxable_basis = basis
            else:
                taxfree_basis = basis
        elif pool is not None:
            pool.debit_lots(consumed)
        if isinstance(manager, AverageCostBasisMethod) and manager.current_amount == ZERO:
            self._acb_sources.pop(bucket, None)
        return SpendResult(
            consumed=consumed,
            taxable_amount=info.taxable_amount,
            taxable_basis=taxable_basis,
            taxfree_basis=taxfree_basis,
            uncovered_amount=max(ZERO, amount - covered),
        )

    def inherit_lots(self, source: K, destination: K, genesis: Timestamp) -> bool:
        """Copy the remaining lots at a fork without consuming or repricing the parent."""
        source = self.pool_key(source)
        destination = self.pool_key(destination)
        manager = self._buckets[source]
        acquisitions = manager.get_acquisitions()
        if destination not in self._buckets and all(
            lot.timestamp >= genesis for lot in acquisitions
        ):
            self._share(source, destination)
            if (pool := self._pool(destination)) is not None:
                pool.credit(
                    sum_lot_quantities([lot.remaining_amount.num for lot in acquisitions]),
                    self.basis_remaining(source),
                )
            return True

        average = self._average_basis(manager, self._pool(source))
        inherited = [
            ConsumedLot(
                lot=lot,
                amount=lot.remaining_amount,
                basis_per_unit=lot.rate if average is None else average,
                taxable=False,
            )
            for lot in acquisitions if isinstance(lot, Lot) and lot.timestamp >= genesis
        ]
        if not inherited:
            return False

        if self._fifo or self.settings.cost_basis_method == CostBasisMethod.LIFO:
            # Heap iteration does not order siblings. Restore each tie's precedence before
            # deposit_lots assigns arrival numbers for the new bucket.
            inherited.sort(key=lambda entry: entry.lot.arrival)

        self.deposit_lots(destination, inherited)
        self.add_acb_sources(destination, self.acb_sources(source))
        return True

    def snapshot(self, bucket: K, *, use_average: bool = True) -> Iterator[ConsumedLot]:
        """Yield remaining quantities in heap order without consuming or reordering lots."""
        bucket = self.pool_key(bucket)
        manager = self._buckets[bucket]
        average = self._average_basis(manager, self._pool(bucket)) if use_average else None
        for lot in manager.get_acquisitions():
            assert isinstance(lot, Lot)
            yield ConsumedLot(
                lot, lot.remaining_amount, lot.rate if average is None else average, False,
            )

    def preview(
            self,
            source: K,
            amount: FVal,
            exclude_bucket: K | None = None,
            exclude_receipts: frozenset[int] = frozenset(),
            reserved_lots: Iterable[ConsumedLot] = (),
    ) -> list[ConsumedLot]:
        """Describe a transfer within one pool without changing the order or basis of its lots.

        Skip quantities still in transit and those already reserved by deferred receipts.
        Skip lots already credited by sibling receipts, including zero-cost shortfalls.
        """
        source = self.pool_key(source)
        if (manager := self._buckets.get(source)) is None:
            return []

        remaining_reserved: dict[tuple[str, int], FVal] = {}
        for entry in reserved_lots:
            key = (entry.lot.lot_id, entry.lot.index)
            remaining_reserved[key] = (
                entry.amount if key not in remaining_reserved else
                sum_lot_quantities((remaining_reserved[key].num, entry.amount.num))
            )
        if (
            exclude_bucket is not None and
            (excluded := self._buckets.get(self.pool_key(exclude_bucket))) is not None
        ):
            for excluded_lot in excluded.get_acquisitions():
                assert isinstance(excluded_lot, Lot)
                key = (excluded_lot.lot_id, excluded_lot.index)
                quantity = excluded_lot.remaining_amount
                remaining_reserved[key] = (
                    quantity if key not in remaining_reserved else
                    sum_lot_quantities((remaining_reserved[key].num, quantity.num))
                )

        average = self._average_basis(manager, self._pool(source))
        moved = []
        for lot in manager.peek_acquisitions():
            assert isinstance(lot, Lot)
            if lot.receipt_id in exclude_receipts:
                continue
            available = lot.remaining_amount
            if remaining_reserved and (
                claimed := remaining_reserved.get(key := (lot.lot_id, lot.index))
            ):
                skip = min(available, claimed)
                available = remaining_after_consumption(available, skip)
                if skip == claimed:
                    del remaining_reserved[key]
                else:
                    remaining_reserved[key] = remaining_after_consumption(claimed, skip)
            if available <= ZERO:
                continue
            used = min(amount, available)
            moved.append(ConsumedLot(lot, used, lot.rate if average is None else average, False))
            amount = remaining_after_consumption(amount, used)
            if amount <= ZERO:
                break

        return moved

    def extract(
            self,
            source: K,
            asset: Asset,
            amount: FVal | None,
            event: HistoryBaseEntry | None = None,
            exclude: Callable[[AssetAcquisitionEvent], bool] | None = None,
            *,
            within_pool: bool = False,
    ) -> list[ConsumedLot]:
        """Remove lots for `amount` from `source`, or all lots when `amount` is None.

        Used when a transfer's spend and receive legs occur at different timestamps (such as
        matched exchange transfers), so the extracted lots travel in transit until the
        destination leg is reached and calls `deposit_lots`.
        """
        source = self.pool_key(source)
        # An uncovered withdrawal must not turn an unknown delegation into a known zero.
        if source not in self._buckets:
            return []

        pool = self._pool(source)
        average_basis = self._average_basis(manager := self._for_write(source), pool)
        remaining, moved = amount, []
        with (
            closing(manager.excluding_acquisitions(exclude)) if exclude is not None
            else nullcontext(manager.processing_iterator())
        ) as acquisitions:
            for lot in acquisitions:
                if remaining is None:
                    used = lot.remaining_amount
                elif remaining <= ZERO:
                    break
                else:
                    used = min(remaining, lot.remaining_amount)
                    remaining = remaining_after_consumption(remaining, used)
                moved.append(ConsumedLot(
                    lot=lot,  # type: ignore[arg-type]  # only lots are added to the buckets
                    amount=used,
                    basis_per_unit=lot.rate if average_basis is None else average_basis,
                    taxable=False,
                ))
                manager.consume_result(used_amount=used, asset=asset, event=event)
                if remaining == ZERO:
                    break  # Do not search the remaining heap for another eligible acquisition.

        if pool is not None and not within_pool:
            pool.debit_lots(moved)
        if isinstance(manager, AverageCostBasisMethod) and manager.current_amount == ZERO:
            self._acb_sources.pop(source, None)

        return moved

    def apply_transfer_fee(
            self,
            bucket: K,
            event: HistoryBaseEntry,
            moved: list[ConsumedLot],
            covered: FVal,
            fee: FVal,
            exclude_receipts: frozenset[int],
    ) -> bool:
        """Reduce live quantity by the fee. Return whether this emptied the average-cost pool."""
        if fee <= ZERO:
            return False

        key = self.pool_key(bucket)
        pool = self._pool(key)
        manager = self._buckets.get(key)
        prior_basis = pool.basis if pool is not None else (
            manager.current_total_acb if isinstance(manager, AverageCostBasisMethod) else ZERO
        )
        origins = {(entry.lot.lot_id, entry.lot.index) for entry in moved}
        live = self.extract(
            bucket, event.asset, covered, event,
            exclude=lambda lot: isinstance(lot, Lot) and (
                lot.receipt_id in exclude_receipts or (lot.lot_id, lot.index) not in origins
            ),
        )
        available = sum_lot_amounts(live)
        if available <= fee:
            # The sale exhausted the transferred lots. The fee still reduces the shared pool.
            extra = self.extract(
                bucket, event.asset, remaining_after_consumption(covered, available), event,
                exclude=lambda lot: isinstance(lot, Lot) and lot.receipt_id in exclude_receipts,
            )
            live.extend(extra)
            available = sum_lot_amounts(live)
        if available > fee:
            converted, _ = scale_transferred_lots(
                live, available, remaining_after_consumption(available, fee), matched=True,
            )
            self.deposit_lots(bucket, converted, receipt_id=event.identifier)

        # A capitalized fee removes units but keeps the pool's entire pre-fee cost.
        # The wallet can be empty, with no lot to redeposit, while a custodian holds units.
        if pool is not None and pool.amount > ZERO:
            pool.basis = prior_basis
        elif (
            pool is None and
            isinstance(manager := self._buckets.get(key), AverageCostBasisMethod) and
            manager.current_amount > ZERO
        ):
            manager.current_total_acb = prior_basis
        return (
            available > ZERO and self.settings.cost_basis_method.uses_average_cost and
            self.amount_remaining(bucket) == ZERO and (pool is None or pool.amount == ZERO)
        )

    def deposit_lots(
            self,
            destination: K,
            moved: list[ConsumedLot],
            ratio: FVal = ONE,
            receipt_id: int | None = None,
            *,
            within_pool: bool = False,
    ) -> None:
        """Deposit previously extracted lots into `destination`, preserving identity and basis."""
        destination = self.pool_key(destination)
        destination_manager = self._for_write(destination)
        pool = None if within_pool else self._pool(destination)
        # Within a batch the source heap already put the first slice to consume first.
        # Across batches FIFO prefers earlier arrivals and LIFO prefers later ones.
        first = self._reserve_arrivals(len(moved))
        for offset, entry in enumerate(moved):
            self._add_lot(destination_manager, Lot(
                amount=entry.amount if ratio == ONE else entry.amount * ratio,
                timestamp=entry.lot.timestamp,
                rate=Price(entry.basis_per_unit if ratio == ONE else entry.basis_per_unit / ratio),
                index=entry.lot.index,
                lot_id=entry.lot.lot_id,
                arrival=first + offset if first else 0,
                basis_source=entry.lot.basis_source,
                acquisition_date_known=entry.lot.acquisition_date_known,
                receipt_id=receipt_id,
            ), pool)

    def transfer(
            self,
            source: K,
            destination: K,
            asset: Asset,
            amount: FVal,
            destination_amount: FVal | None = None,
            event: HistoryBaseEntry | None = None,
    ) -> list[ConsumedLot]:
        """Move lots for the given amount from one bucket to another.

        The moved lots keep their identity, acquisition time and basis, so nothing is realized.
        A lot that is only partly moved exists in both buckets afterwards. For ACB what moves
        is the average basis of the source bucket. Returns what was moved, in units of the
        source, which is less than the amount if the source bucket does not hold enough.

        `destination_amount` is what the amount turns into when the two buckets hold different
        assets, e.g. a token and its wrapped version. The lots are scaled to it, so that their
        total basis stays the same.
        """
        # A change in custody alone leaves the shared total untouched, including any
        # fraction of a unit's cost that would round on a debit followed by a credit.
        within_pool = (
            self.shared_acb is not None and
            (destination_amount is None or destination_amount == amount) and
            (pool := self.shared_acb(self.pool_key(source))) is not None and
            pool is self.shared_acb(self.pool_key(destination))
        )
        moved = self.extract(
            source=source, asset=asset, amount=amount, event=event, within_pool=within_pool,
        )
        converted = moved
        if destination_amount is not None and destination_amount != amount:
            converted, _ = scale_transferred_lots(moved, amount, destination_amount)

        self.deposit_lots(destination=destination, moved=converted, within_pool=within_pool)
        return moved

    def add_acb_sources(self, bucket: K, event_ids: Iterable[int]) -> None:
        """Record inputs to an internal ACB pool that cannot be reconstructed from rows."""
        bucket = self.pool_key(bucket)
        if self.settings.cost_basis_method.uses_average_cost:
            self._acb_sources.setdefault(bucket, set()).update(event_ids)

    def acb_sources(self, bucket: K) -> tuple[int, ...]:
        """Return the sources of the current pool, including lots already partly consumed."""
        bucket = self.pool_key(bucket)
        return tuple(sorted(self._acb_sources.get(bucket, ())))

    def basis_remaining(self, bucket: K) -> FVal:
        """The total basis of what the bucket still holds."""
        bucket = self.pool_key(bucket)
        if (manager := self._buckets.get(bucket)) is None:
            return ZERO
        if isinstance(manager, AverageCostBasisMethod):
            if (pool := self._pool(bucket)) is not None:
                return pool.share(manager.current_amount)
            return manager.current_total_acb

        assert manager.lot_totals is not None
        return FVal._from_decimal(+manager.lot_totals.basis)

    def amount_remaining(self, bucket: K) -> FVal:
        """The total amount of what the bucket still holds."""
        bucket = self.pool_key(bucket)
        if (manager := self._buckets.get(bucket)) is None:
            return ZERO
        if isinstance(manager, AverageCostBasisMethod):
            return manager.current_amount

        assert manager.lot_totals is not None
        return FVal._from_decimal(+manager.lot_totals.amount)

    def has_bucket(self, bucket: K) -> bool:
        """Whether the bucket currently exists in the lot table."""
        bucket = self.pool_key(bucket)
        return bucket in self._buckets

    def active_balances(self) -> Iterator[tuple[K, FVal]]:
        """Yield positive balances without revisiting every previously closed position.

        France tracks candidates from the first write to avoid a full scan on the first
        empty check. Any write or fork reactivates a bucket, preserving it for has_bucket().
        """
        if self._balance_candidates is None:
            self._balance_candidates = OrderedDict.fromkeys(self._buckets)

        # A caller checking for an empty portfolio can stop at the first positive balance.
        # An ordered list of live keys avoids scanning deleted prefixes on every such check.
        closed = []
        try:
            for bucket in self._balance_candidates:
                if (amount := self.amount_remaining(bucket)) > ZERO:
                    yield bucket, amount
                else:
                    closed.append(bucket)
        finally:
            for bucket in closed:
                del self._balance_candidates[bucket]

    def buckets(self) -> tuple[K, ...]:
        """All buckets currently present in the lot table."""
        return tuple(self._buckets)

    def drop_bucket(self, bucket: K) -> None:
        """Unconditionally remove a bucket from the lot table."""
        bucket = self.pool_key(bucket)
        if self._balance_candidates is not None:
            self._balance_candidates.pop(bucket, None)
        if (manager := self._buckets.pop(bucket, None)) is not None:
            if (pool := self._pool(bucket)) is not None:
                pool.debit(sum_lot_quantities([
                    lot.remaining_amount.num for lot in manager.get_acquisitions()
                ]))
            if manager in self._shared:
                self._release(manager)
        self._acb_sources.pop(bucket, None)
