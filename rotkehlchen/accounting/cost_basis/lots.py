"""Acquisition lots grouped by cost basis pool and ordered by the selected method."""
from collections.abc import Hashable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.base import (
    AssetAcquisitionEvent,
    AverageCostBasisMethod,
    BaseCostBasisMethod,
    CostBasisEvents,
)
from rotkehlchen.chain.bitcoin.bch.utils import force_address_to_legacy_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import LOCATION_BITCOIN_CASH
from rotkehlchen.types import CostBasisMethod, Price, Timestamp

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.tasks.historical_balances import Bucket


# RECEIVE rows have no consumed lots. The JSON column can instead hold acquisition metadata.
# For transfer-in rows it holds source spend IDs; for swaps it holds the inputs that priced
# the receipt (the outgoing leg when it priced the swap or was unpriced, plus capitalized
# fees that contributed to or lacked a price for total fees).
# A swap spend into fiat stores it on its first spend-list entry for capitalized fees
# that changed its proceeds, even when it consumes no lots.
BASIS_DEPENDENCY_EVENT_IDS: Final = 'basis_dependency_event_ids'
# The first spend after a fork anchors the inherited receipts for the entire pool.
ACB_FORK_RECEIPTS: Final = 'acb_fork_receipts'
# Stored on the first consumed-lot entry when an ACB spend empties the pool.
ACB_POOL_DEPLETED: Final = 'acb_pool_depleted'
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
POOL_FEES: Final = 'pool_fees'
SPEND_METADATA_KEYS: Final = frozenset({
    SWAP_OUT_EVENT_ID,
    BASIS_DEPENDENCY_EVENT_IDS,
    COUNTS_COST_BASIS,
    COUNTS_ENTIRE_AMOUNT_SPEND,
    BASIS_TRANSFER_IN_EVENT_ID,
    UNCOVERED_TAXABLE,
    POSITION_DISPOSAL_AMOUNT,
    POOL_FEES,
    ETH2_PRINCIPAL_AMOUNT,
    ETH2_PRINCIPAL_BASIS,
    ETH2_PRINCIPAL_LOT_IDS,
    ETH2_CLEANUP_AMOUNT,
    ETH2_CLEANUP_BASIS,
    ETH2_CLEANUP_LOT_IDS,
})


class Eth2TransferSlice(NamedTuple):
    """Persisted amount, basis, and lot IDs for an ETH2 principal or cleanup movement."""
    amount: FVal
    basis: FVal
    lot_ids: tuple[str, ...] = ()


class Eth2ReceiveBreakdown(NamedTuple):
    """Persisted principal/reward split for a mixed ETH2 exit/withdrawal receive row."""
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
    # The user marked the event as not counting as an acquisition. Nothing sets this yet.
    FREE_ACQUISITION = auto()


class CostBasisDirection(StrEnum):
    RECEIVE = auto()
    SPEND = auto()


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

    def serialize_state(self) -> list[str | int]:
        state: list[str | int] = [
            self.lot_id,
            self.timestamp,
            self.index,
            str(self.amount),
            str(self.remaining_amount),
            str(self.rate),
        ]
        if self.basis_source is not None:
            state.append(self.basis_source.value)
        if self.receipt_id is not None:
            state.append(self.receipt_id)
        return state

    @classmethod
    def from_state(cls, state: list[str | int]) -> Lot:
        lot_id, timestamp, index, amount, remaining_amount, rate, *extra = state
        lot = cls(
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
            'amount_consumed': str(self.amount),
            'basis_per_unit': str(self.basis_per_unit),
            'taxable': self.taxable,
        }
        if self.lot.basis_source is not None:
            result['basis_source'] = self.lot.basis_source.value
        return result


def wallet_pool(bucket: Bucket) -> Bucket:
    """Keep per-wallet pools separate while normalizing BCH CashAddr and legacy aliases."""
    if bucket.location == LOCATION_BITCOIN_CASH and bucket.location_label:
        return bucket._replace(
            location_label=force_address_to_legacy_address(bucket.location_label),
        )
    return bucket


def transfer_basis(moved: list[ConsumedLot]) -> tuple[list[str], FVal]:
    """Lot identifiers and total cost carried by the transfer's covered quantity."""
    return (
        list(dict.fromkeys(entry.lot.lot_id for entry in moved)),
        sum((entry.amount * entry.basis_per_unit for entry in moved), start=ZERO),
    )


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


class BucketLots[K: Hashable]:
    """The lots of each bucket, consumed in the order of the given cost basis method."""

    def __init__(
            self,
            settings: DBSettings,
            pool_key: Callable[[K], K] = lambda bucket: bucket,
    ) -> None:
        self.pool_key = pool_key
        self.settings = settings
        self._buckets: dict[K, BaseCostBasisMethod] = {}
        self._total_amount: dict[K, FVal] = {}
        self._total_basis: dict[K, FVal] = {}
        self._acb_sources: dict[K, set[int]] = {}
        self._shared: dict[BaseCostBasisMethod, int] = {}
        self._next_order = 0

    def _for_write(self, bucket: K) -> BaseCostBasisMethod:
        """Detach a shared heap before mutating it. Lot.remaining_amount is mutable."""
        if (manager := self._buckets.get(bucket)) is None:
            manager = CostBasisEvents(self.settings.cost_basis_method).acquisitions_manager
            self._buckets[bucket] = manager
        elif manager in self._shared:
            self._release(manager)
            manager = self._buckets[bucket] = manager.clone()

        return manager

    def _release(self, manager: BaseCostBasisMethod) -> None:
        if (owners := self._shared[manager]) == 2:
            del self._shared[manager]
        else:
            self._shared[manager] = owners - 1

    def _share(self, source: K, destination: K) -> None:
        """Forks with identical holdings share a single heap and checkpoint entry."""
        manager = self._buckets[destination] = self._buckets[source]
        self._shared[manager] = self._shared.get(manager, 1) + 1
        self._total_amount[destination] = self.amount_remaining(source)
        self._total_basis[destination] = self.basis_remaining(source)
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
                [str(manager.current_amount), str(manager.current_total_acb)]
                if isinstance(manager, AverageCostBasisMethod) else None
            ),
            **(
                {'acb_sources': sorted(sources)}
                if (sources := self._acb_sources.get(bucket)) else {}
            ),
        }

    def restore_state(self, next_order: int, buckets: list[tuple[K, dict[str, Any]]]) -> None:
        """Replace the lots with ones serialized by `serialize_state`.

        Raises DeserializationError if a serialized ACB bucket has totals inconsistent with its
        lots, leaving the current state untouched.
        """
        restored: BucketLots[K] = BucketLots(self.settings)
        restored._next_order = next_order
        for bucket, state in buckets:
            if 'shared_with' in state:
                restored._share(buckets[state['shared_with']][0], bucket)
                continue

            manager = restored._for_write(bucket)
            is_acb = isinstance(manager, AverageCostBasisMethod)
            total_amount = total_basis = ZERO
            for lot_state in state['lots']:
                lot = Lot.from_state(lot_state)
                manager.add_in_event(lot, order=lot.index)
                if not is_acb:
                    total_amount += lot.remaining_amount
                    total_basis += lot.remaining_amount * lot.rate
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
            else:
                restored._total_amount[bucket] = total_amount
                restored._total_basis[bucket] = total_basis

        self._buckets = restored._buckets
        self._total_amount = restored._total_amount
        self._total_basis = restored._total_basis
        self._acb_sources = restored._acb_sources
        self._shared = restored._shared
        self._next_order = restored._next_order

    @staticmethod
    def _average_basis(manager: BaseCostBasisMethod) -> FVal | None:
        """The basis of each unit in an ACB bucket. None for the other methods."""
        if not isinstance(manager, AverageCostBasisMethod) or manager.current_amount == ZERO:
            return None

        return manager.current_total_acb / manager.current_amount

    def reserve_order(self, count: int = 1) -> int:
        """Reserve `count` consecutive monotonic acquisition order slots for a deferred event."""
        order = self._next_order
        self._next_order += count
        return order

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
    ) -> None:
        """Add a new lot to the bucket, at `order` if given or after every lot added before it."""
        bucket = self.pool_key(bucket)
        if order is None:
            lot_order = self._next_order
            self._next_order += 1
        else:
            lot_order = order
            if order >= self._next_order:
                self._next_order = order + 1
        lot = Lot(
            amount=amount,
            timestamp=timestamp,
            rate=Price(basis_per_unit),
            index=lot_order,
            lot_id=lot_id,
            basis_source=basis_source,
            receipt_id=receipt_id,
        )
        manager = self._for_write(bucket)
        manager.add_in_event(lot, order=lot.index)
        if not isinstance(manager, AverageCostBasisMethod):
            self._total_amount[bucket] = self._total_amount.get(bucket, ZERO) + amount
            self._total_basis[bucket] = self._total_basis.get(bucket, ZERO) + amount * basis_per_unit  # noqa: E501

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
        average_basis = self._average_basis(manager := self._for_write(bucket))
        info = manager.calculate_spend_cost_basis(
            spending_amount=amount,
            spending_asset=asset,
            timestamp=timestamp,
            missing_acquisitions=[],
            used_acquisitions=[],
            settings=self.settings,
            timestamp_to_date=str,
            event=event,
        )
        consumed = [ConsumedLot(
            lot=matched.event,  # type: ignore[arg-type]  # only lots are added to the buckets
            amount=matched.amount,
            basis_per_unit=matched.event.rate if average_basis is None else average_basis,
            taxable=matched.taxable,
        ) for matched in info.matched_acquisitions if matched.amount > ZERO]
        covered = sum((entry.amount for entry in consumed), start=ZERO)
        if isinstance(manager, AverageCostBasisMethod):
            if manager.current_amount == ZERO:
                self._acb_sources.pop(bucket, None)
        elif covered > ZERO:
            if len(manager) == 0:
                self._total_amount[bucket] = ZERO
                self._total_basis[bucket] = ZERO
            else:
                self._total_amount[bucket] = self._total_amount.get(bucket, ZERO) - covered
                basis_removed = info.taxable_bought_cost + info.taxfree_bought_cost
                if (last := consumed[-1]).lot.remaining_amount > ZERO:
                    # Telescope the partially-consumed lot so 78-digit Decimal rounding
                    # matches sum(lot.remaining_amount * lot.rate) without drift.
                    rem_after = last.lot.remaining_amount
                    rem_before = rem_after + last.amount
                    if len(consumed) == 1:
                        basis_removed = rem_before * last.lot.rate - rem_after * last.lot.rate
                    else:
                        basis_removed = (
                            basis_removed
                            - last.amount * last.lot.rate
                            + rem_before * last.lot.rate
                            - rem_after * last.lot.rate
                        )
                self._total_basis[bucket] = self._total_basis.get(bucket, ZERO) - basis_removed
        return SpendResult(
            consumed=consumed,
            taxable_amount=info.taxable_amount,
            taxable_basis=info.taxable_bought_cost,
            taxfree_basis=info.taxfree_bought_cost,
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
            return True

        average = self._average_basis(manager)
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

        self.deposit_lots(destination, inherited)
        self.add_acb_sources(destination, self.acb_sources(source))
        return True

    def sync_fork_lots(
            self,
            source: K,
            destination: K,
            genesis: Timestamp,
            previous: dict[str, FVal],
            child_asset: Asset,
    ) -> bool:
        """Merge only changes since an early fork snapshot, preserving child-side disposals.

        Debit matching lots first. If the child has already used some of those units,
        charge only the outstanding amount against its remaining lots in method order.
        """
        source, destination = self.pool_key(source), self.pool_key(destination)
        current: dict[str, FVal] = {}
        additions: list[ConsumedLot] = []
        manager = self._buckets[source]
        # Only the opening snapshot carries the parent average. Later additions enter
        # at their own rate, since the surviving parent lots are already in the child.
        average = None if previous else self._average_basis(manager)
        for lot in manager.get_acquisitions():
            assert isinstance(lot, Lot)
            if lot.timestamp < genesis:
                continue

            old = previous.get(lot.lot_id, ZERO)
            total = current.get(lot.lot_id, ZERO) + lot.remaining_amount
            current[lot.lot_id] = total
            if total > old:
                additions.append(ConsumedLot(
                    lot, min(lot.remaining_amount, total - old),
                    lot.rate if average is None else average, False,
                ))

        removed = {
            key: amount - current.get(key, ZERO) for key, amount in previous.items()
            if amount > current.get(key, ZERO)
        }
        previous.clear()
        previous.update(current)
        if removed and (child := self._buckets.get(destination)) is not None:
            # Rebuild only on parent withdrawals. A child ACB pool keeps its own average.
            child_average = self._average_basis(child)
            retained = []
            for lot in child.get_acquisitions():
                assert isinstance(lot, Lot)
                debit = min(lot.remaining_amount, removed.get(lot.lot_id, ZERO))
                if debit > ZERO:
                    removed[lot.lot_id] -= debit
                if lot.remaining_amount > debit:
                    retained.append(ConsumedLot(
                        lot, lot.remaining_amount - debit,
                        lot.rate if child_average is None else child_average, False,
                    ))
            self.drop_bucket(destination)
            self.deposit_lots(destination, retained)
            if (outstanding := sum(removed.values(), start=ZERO)) > ZERO:
                self.extract(destination, child_asset, outstanding)

        if additions:
            self.deposit_lots(destination, additions)
        return bool(additions)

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
        if (manager := self._buckets.get(self.pool_key(source))) is None:
            return []

        remaining_reserved: dict[tuple[str, int], FVal] = {}
        for entry in reserved_lots:
            key = (entry.lot.lot_id, entry.lot.index)
            remaining_reserved[key] = remaining_reserved.get(key, ZERO) + entry.amount
        if (
            exclude_bucket is not None and
            (excluded := self._buckets.get(self.pool_key(exclude_bucket))) is not None
        ):
            for excluded_lot in excluded.get_acquisitions():
                assert isinstance(excluded_lot, Lot)
                key = (excluded_lot.lot_id, excluded_lot.index)
                remaining_reserved[key] = (
                    remaining_reserved.get(key, ZERO) + excluded_lot.remaining_amount
                )

        average = self._average_basis(manager)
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
                available -= skip
                if skip == claimed:
                    del remaining_reserved[key]
                else:
                    remaining_reserved[key] = claimed - skip
            if available <= ZERO:
                continue
            used = min(amount, available)
            moved.append(ConsumedLot(lot, used, lot.rate if average is None else average, False))
            amount -= used
            if amount <= ZERO:
                break

        return moved

    def extract(
            self,
            source: K,
            asset: Asset,
            amount: FVal,
            event: HistoryBaseEntry | None = None,
            exclude: Callable[[AssetAcquisitionEvent], bool] | None = None,
    ) -> list[ConsumedLot]:
        """Remove lots for `amount` from `source` without depositing them yet.

        Used when a transfer's spend and receive legs occur at different timestamps (such as
        matched exchange transfers), so the extracted lots travel in transit until the
        destination leg is reached and calls `deposit_lots`.
        """
        source = self.pool_key(source)
        # An uncovered withdrawal must not turn an unknown delegation into a known zero.
        if source not in self._buckets:
            return []

        average_basis = self._average_basis(manager := self._for_write(source))
        is_acb = isinstance(manager, AverageCostBasisMethod)
        remaining, moved = amount, []
        amount_removed = basis_removed = ZERO
        with (
            closing(manager.excluding_acquisitions(exclude)) if exclude is not None
            else nullcontext(manager.processing_iterator())
        ) as acquisitions:
            for lot in acquisitions:
                if remaining <= ZERO:
                    break

                rem_before = lot.remaining_amount
                used = min(remaining, rem_before)
                moved.append(ConsumedLot(
                    lot=lot,  # type: ignore[arg-type]  # only lots are added to the buckets
                    amount=used,
                    basis_per_unit=lot.rate if average_basis is None else average_basis,
                    taxable=False,
                ))
                remaining -= used
                manager.consume_result(used_amount=used, asset=asset, event=event)
                if not is_acb:
                    amount_removed += used
                    if lot.remaining_amount == ZERO:
                        basis_removed += rem_before * lot.rate
                    else:
                        basis_removed += rem_before * lot.rate - lot.remaining_amount * lot.rate
                if remaining == ZERO:
                    break  # Do not search the remaining heap for another eligible acquisition.

        if isinstance(manager, AverageCostBasisMethod):
            if manager.current_amount == ZERO:
                self._acb_sources.pop(source, None)
        elif amount_removed > ZERO:
            if len(manager) == 0:
                self._total_amount[source] = ZERO
                self._total_basis[source] = ZERO
            else:
                self._total_amount[source] = self._total_amount.get(source, ZERO) - amount_removed
                self._total_basis[source] = self._total_basis.get(source, ZERO) - basis_removed

        return moved

    def apply_transfer_fee(
            self,
            bucket: K,
            event: HistoryBaseEntry,
            moved: list[ConsumedLot],
            covered: FVal,
            fee: FVal,
            exclude_receipts: frozenset[int],
    ) -> None:
        """Reduce the live pool by the fee without restoring lots sold since withdrawal."""
        if fee <= ZERO:
            return

        origins = {(entry.lot.lot_id, entry.lot.index) for entry in moved}
        live = self.extract(
            bucket, event.asset, covered, event,
            exclude=lambda lot: isinstance(lot, Lot) and (
                lot.receipt_id in exclude_receipts or (lot.lot_id, lot.index) not in origins
            ),
        )
        available = sum((entry.amount for entry in live), start=ZERO)
        if available <= fee:
            # The sale exhausted the transferred lots. The fee still reduces the shared pool.
            extra = self.extract(
                bucket, event.asset, covered - available, event,
                exclude=lambda lot: isinstance(lot, Lot) and lot.receipt_id in exclude_receipts,
            )
            available += sum((entry.amount for entry in extra), start=ZERO)
            live.extend(extra)
        if available > fee:
            self.deposit_lots(
                bucket, live, ratio=(available - fee) / available, receipt_id=event.identifier,
            )

    def deposit_lots(
            self,
            destination: K,
            moved: list[ConsumedLot],
            ratio: FVal = ONE,
            receipt_id: int | None = None,
    ) -> None:
        """Deposit previously extracted lots into `destination`, preserving identity and basis."""
        destination = self.pool_key(destination)
        destination_manager = self._for_write(destination)
        is_acb = isinstance(destination_manager, AverageCostBasisMethod)
        amount_added = basis_added = ZERO
        for entry in moved:
            lot_amount = entry.amount * ratio
            lot_rate = Price(entry.basis_per_unit / ratio)
            destination_manager.add_in_event(Lot(
                amount=lot_amount,
                timestamp=entry.lot.timestamp,
                rate=lot_rate,
                index=entry.lot.index,
                lot_id=entry.lot.lot_id,
                basis_source=entry.lot.basis_source,
                receipt_id=receipt_id,
            ), order=entry.lot.index)
            if not is_acb:
                amount_added += lot_amount
                basis_added += lot_amount * lot_rate

        if not is_acb and moved:
            self._total_amount[destination] = self._total_amount.get(destination, ZERO) + amount_added  # noqa: E501
            self._total_basis[destination] = self._total_basis.get(destination, ZERO) + basis_added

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
        ratio = ONE if destination_amount is None else destination_amount / amount
        moved = self.extract(source=source, asset=asset, amount=amount, event=event)
        self.deposit_lots(destination=destination, moved=moved, ratio=ratio)
        return moved

    def add_acb_sources(self, bucket: K, event_ids: Iterable[int]) -> None:
        """Record inputs to an internal ACB pool that cannot be reconstructed from rows."""
        bucket = self.pool_key(bucket)
        if self.settings.cost_basis_method == CostBasisMethod.ACB:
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
            return manager.current_total_acb

        return self._total_basis.get(bucket, ZERO)

    def amount_remaining(self, bucket: K) -> FVal:
        """The total amount of what the bucket still holds."""
        bucket = self.pool_key(bucket)
        if (manager := self._buckets.get(bucket)) is None:
            return ZERO
        if isinstance(manager, AverageCostBasisMethod):
            return manager.current_amount

        return self._total_amount.get(bucket, ZERO)

    def has_bucket(self, bucket: K) -> bool:
        """Whether the bucket currently exists in the lot table."""
        bucket = self.pool_key(bucket)
        return bucket in self._buckets

    def buckets(self) -> tuple[K, ...]:
        """All buckets currently present in the lot table."""
        return tuple(self._buckets)

    def drop_bucket(self, bucket: K) -> None:
        """Unconditionally remove a bucket from the lot table."""
        bucket = self.pool_key(bucket)
        if (manager := self._buckets.pop(bucket, None)) is not None and manager in self._shared:
            self._release(manager)
        self._acb_sources.pop(bucket, None)
        self._total_amount.pop(bucket, None)
        self._total_basis.pop(bucket, None)
