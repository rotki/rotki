"""Matched-transfer component loading, validation, and reverse-timestamp deferral state.

Separated into two layers:
- Pure value objects, component loading, validation, and checkpoint/snapshot consistency
  (`AssetMovementMatch`, `AssetMovementMatches`, `load_asset_movement_matches`).
- Stateful transfer application and reverse-timestamp deferral/replay (`MatchedTransferState`).
"""
import json
import threading
from collections import defaultdict, deque
from dataclasses import dataclass, field
from itertools import chain
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from weakref import WeakKeyDictionary

from rpds import HashTrieMap
from xxhash import xxh3_128_intdigest

from rotkehlchen.accounting.cost_basis.base import remaining_after_consumption
from rotkehlchen.accounting.cost_basis.french_bridges import (
    FrenchTransferIndex,
    bridge_route_matches_events,
    french_transfer_pairs,
)
from rotkehlchen.accounting.cost_basis.lots import (
    BasisSource,
    ConsumedLot,
    CostBasisDirection,
    allocate_transfer_amounts,
    sum_lot_amounts,
    sum_lot_quantities,
    transfer_basis,
)
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DAI, A_GLM, A_MKR, A_REP, A_SAI
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_LINK_TYPES, HistoryEventLinkType
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.tasks.events import (
    OLD_GNT_ASSET,
    OLD_REP_ASSET,
    REP_UPGRADED_ASSET,
    REP_V2_OLD,
    SKY_ASSET,
    get_match_compatible_assets,
)
from rotkehlchen.tasks.historical_balances import Bucket, get_single_exchange_labels
from rotkehlchen.types import CostBasisMethod, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_ms_to_sec

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from contextlib import AbstractContextManager
    from typing import Protocol

    from rotkehlchen.accounting.cost_basis.claims import ReceiptClaims
    from rotkehlchen.accounting.cost_basis.lots import BucketLots
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBConnection, DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

    class MatchedTransferHost(Protocol):
        """Cost-basis pass primitives used by `MatchedTransferState`."""

        lots: BucketLots[Bucket]
        blocked_buckets: set[Bucket]

        def is_event_suppressed(self, event_id: int) -> bool: ...

        def extra_touched_buckets(self, event: HistoryBaseEntry) -> Sequence[Bucket]: ...

        def _event_buckets(
                self,
                event: HistoryBaseEntry,
                treat_eth2_as_eth: bool,
        ) -> Sequence[tuple[Bucket, EventDirection]]: ...

        def reserve_lot_order(self, event: HistoryBaseEntry) -> int: ...

        def next_lot_order(self) -> int | None: ...

        def with_lot_order(self, order: int | None) -> AbstractContextManager[None]: ...

        def add_row(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                direction: CostBasisDirection,
                lot_created_id: str | None = None,
                basis_per_unit: FVal | None = None,
                basis_source: BasisSource | None = None,
                lots_consumed: list[dict[str, str | int | bool]] | None = None,
                proceeds: FVal | None = None,
                realized_pnl: FVal | None = None,
                taxfree_pnl: FVal | None = None,
                basis_removed: FVal | None = None,
                post_spend_basis_remaining: FVal | None = None,
                is_taxable: bool = False,
                *,
                basis_dependency_event_ids: Sequence[int] = (),
                acb_source_event_ids: Sequence[int] | None = None,
                transfer_acb_source_event_ids: Sequence[int] = (),
                acb_pool_depleted: bool = False,
        ) -> None: ...

        def record_missing_cost_basis(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                requested_amount: FVal,
                covered_amount: FVal,
        ) -> None: ...

        def move_lots(
                self,
                event: HistoryBaseEntry,
                source: Bucket,
                destination: Bucket,
                move_amount: FVal,
                dest_amount: FVal,
                received: HistoryBaseEntry,
        ) -> tuple[list[ConsumedLot], list[str], FVal]: ...

        def receive(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                timestamp: Timestamp,
                is_stale: bool,
                rule: BaseEventSettings | None,
                *,
                is_taxable: bool | None = None,
        ) -> None: ...

        def spend(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                timestamp: Timestamp,
                is_stale: bool,
                rule: BaseEventSettings | None,
        ) -> None: ...

        def apply(
                self,
                event: HistoryBaseEntry,
                next_event: HistoryBaseEntry | None,
                treat_eth2_as_eth: bool,
                swap_fee_events: Sequence[HistoryBaseEntry] = (),
                *,
                lot_order: int | None = None,
        ) -> None: ...


# Sky's pre-penalty MKR -> SKY conversion rate (1 MKR = 24,000 SKY) and the UTC timestamp
# when Sky's delayed upgrade penalty began reducing the SKY-per-MKR rate every 3 months
# (2025-09-18 00:00:00 UTC).
SKY_PRE_PENALTY_RATE: Final = FVal(24_000)
SKY_DELAYED_UPGRADE_PENALTY_TS: Final = Timestamp(1758153600)
ONE_TO_ONE_MANUAL_GROUPS: Final = (
    frozenset((A_DAI, A_SAI)),
    frozenset((A_REP, OLD_REP_ASSET, REP_UPGRADED_ASSET, REP_V2_OLD)),
    frozenset((A_GLM, OLD_GNT_ASSET)),
)


def asset_movement_transit_bucket(match_key: str) -> Bucket:
    """Internal in-flight lot bucket for a matched transfer group."""
    return Bucket(
        location=ASSET_MOVEMENT_TRANSIT_LOCATION,
        location_label=f'match:{match_key}',
        protocol=None,
        asset='transit',
    )


@dataclass(frozen=True, slots=True)
class AssetMovementMatch:
    """A validated connected component of exchange or bridge transfers."""

    match_key: str
    out_ids: tuple[int, ...]
    in_ids: tuple[int, ...]
    out_id_set: frozenset[int]
    in_id_set: frozenset[int]
    out_transit_amounts: Mapping[int, FVal]
    in_move_amounts: Mapping[int, FVal]
    total_out_amount: FVal
    total_in_amount: FVal
    min_ts: TimestampMS
    max_ts: TimestampMS
    endpoint_buckets: Mapping[int, Bucket]
    is_cross_asset: bool
    transit_bucket: Bucket
    transit_asset: str
    signature: str
    inferred_exchange: bool

    def transit_amount_for_out(self, out_event_id: int) -> FVal:
        if (amount := self.out_transit_amounts.get(out_event_id)) is None:
            raise KeyError(f'Unknown matched OUT event {out_event_id} in {self.match_key}')
        return amount

    def move_amount_for_in(self, in_event_id: int) -> FVal:
        if (amount := self.in_move_amounts.get(in_event_id)) is None:
            raise KeyError(f'Unknown matched IN event {in_event_id} in {self.match_key}')
        return amount


@dataclass(frozen=True, slots=True)
class _MatchBatch:
    """Immutable French match history. A pass can stop at the last pre-checkpoint batch."""
    entries: tuple[AssetMovementMatch, ...]
    previous: _MatchBatch | None
    count: int
    min_ts: TimestampMS
    max_ts: TimestampMS
    fingerprint: int

    @classmethod
    def append(
            cls,
            entries: tuple[AssetMovementMatch, ...],
            previous: _MatchBatch | None = None,
    ) -> _MatchBatch:
        # Signatures include all endpoint IDs and are unique. Combining their checksums
        # independently of import order gives a cold rebuild the same compact snapshot.
        fingerprint = 0 if previous is None else previous.fingerprint
        earliest, latest = entries[0].min_ts, entries[0].max_ts
        for match in entries:
            fingerprint ^= xxh3_128_intdigest(match.signature.encode())
            earliest, latest = min(earliest, match.min_ts), max(latest, match.max_ts)
        return cls(
            entries=entries, previous=previous, fingerprint=fingerprint,
            count=len(entries) + (0 if previous is None else previous.count),
            min_ts=earliest if previous is None else min(earliest, previous.min_ts),
            max_ts=latest if previous is None else max(latest, previous.max_ts),
        )

    def __len__(self) -> int:
        return self.count

    def __iter__(self) -> Iterator[AssetMovementMatch]:
        return self.since(0)

    def since(self, timestamp: int) -> Iterator[AssetMovementMatch]:
        batch: _MatchBatch | None = self
        while batch is not None and batch.max_ts >= timestamp:
            yield from batch.entries
            batch = batch.previous


@dataclass(frozen=True, slots=True)
class AssetMovementMatches:
    """Validated matches loaded for a cost-basis pass, with snapshot and checkpoint helpers."""

    by_event_id: Mapping[int, AssetMovementMatch]
    unique: tuple[AssetMovementMatch, ...] | _MatchBatch
    conflicting_receipts: frozenset[int] = frozenset()
    appended_to: str | None = None
    appended_from: TimestampMS | None = None

    @classmethod
    def empty(cls) -> AssetMovementMatches:
        return cls(by_event_id={}, unique=())

    def get(self, event_id: int) -> AssetMovementMatch | None:
        return self.by_event_id.get(event_id)

    def update_transfers(
            self,
            candidates: Sequence[int],
            additions: AssetMovementMatches,
            previous_snapshot: str,
    ) -> tuple[AssetMovementMatches, str]:
        """Replace only affected pairs. A newly ambiguous ID can remove an earlier match."""
        replaced = {
            match.match_key for event_id in candidates
            if (match := self.by_event_id.get(event_id)) is not None
        }
        if not replaced and not additions.unique and not additions.conflicting_receipts:
            return self, previous_snapshot

        # Readers can still be applying the previous pass. Share unchanged branches
        # of the endpoint map and the previous batches without mutating either.
        by_event_id = HashTrieMap.convert(self.by_event_id)
        conflicts = self.conflicting_receipts | additions.conflicting_receipts
        assert isinstance(additions.unique, tuple)
        entries = additions.unique
        previous = self.unique if isinstance(self.unique, _MatchBatch) else None
        if replaced:
            for event_id in candidates:
                by_event_id = by_event_id.discard(event_id)
            entries += tuple(m for m in self.unique if m.match_key not in replaced)
            previous = None

        result = AssetMovementMatches(
            by_event_id=by_event_id.update(additions.by_event_id),
            unique=_MatchBatch.append(entries, previous) if entries else previous or (),
            conflicting_receipts=conflicts,
            appended_to=None if replaced else previous_snapshot,
            appended_from=min((m.min_ts for m in additions.unique), default=None),
        )
        return result, result.serialized_snapshot()

    def since(self, timestamp: int) -> Iterator[AssetMovementMatch]:
        if isinstance(self.unique, _MatchBatch):
            return self.unique.since(timestamp)
        return iter(self.unique)

    def _snapshot(self) -> dict[str, int]:
        if isinstance(self.unique, _MatchBatch):
            # For a cold edit or deletion we conservatively replay from the first match.
            key = f'france:{len(self.unique)}:{self.unique.fingerprint:032x}'
            return {key: self.unique.min_ts}
        return {match.signature: int(match.min_ts) for match in self.unique}

    def serialized_snapshot(self) -> str:
        """Map each signature or French portfolio fingerprint to its earliest leg timestamp."""
        return json.dumps(self._snapshot(), separators=(',', ':'))

    def earliest_changed_ts(self, raw_stored_snapshot: str | None) -> TimestampMS | None:
        """Return a safe replay boundary for changes since the materialized snapshot."""
        if self.appended_to is not None and raw_stored_snapshot == self.appended_to:
            return self.appended_from

        stored: dict[str, int] = (
            {} if raw_stored_snapshot is None else json.loads(raw_stored_snapshot)
        )
        current = self._snapshot()
        changed_keys = stored.keys() ^ current.keys()
        if len(changed_keys) == 0:
            return None
        return TimestampMS(min(
            stored[key] if key in stored else current[key]
            for key in changed_keys
        ))

    def check_checkpoint(
            self,
            candidate_start_ts: TimestampMS,
            lots: BucketLots[Bucket],
            blocked_buckets: set[Bucket],
    ) -> tuple[TimestampMS | None, bool]:
        """Check whether a candidate checkpoint is consistent with current validated matches.

        Returns `(split_min_ts, has_orphaned_transit)` where `split_min_ts` is the earliest
        `min_ts` of a match spanning the checkpoint without an active/blocked transit bucket, and
        `has_orphaned_transit` indicates a checkpoint transit bucket with no matching active span.
        """
        expected_transit_buckets: set[Bucket] = set()
        split_min_ts: TimestampMS | None = None
        for match in self.since(candidate_start_ts):
            if match.min_ts < candidate_start_ts <= match.max_ts:
                expected_transit_buckets.add(match.transit_bucket)
                if (
                    not lots.has_bucket(match.transit_bucket) and
                    match.transit_bucket not in blocked_buckets and
                    (split_min_ts is None or match.min_ts < split_min_ts)
                ):
                    split_min_ts = match.min_ts

        has_orphaned_transit = any(
            bucket.location == ASSET_MOVEMENT_TRANSIT_LOCATION and
            bucket not in expected_transit_buckets
            for bucket in (*lots.buckets(), *blocked_buckets)
        )
        return split_min_ts, has_orphaned_transit

    def pullback_from_ts(
            self,
            start_ts: TimestampMS,
            from_ts: TimestampMS,
    ) -> TimestampMS:
        """Pull `from_ts` back across any match spanning it, clamped at `start_ts`."""
        all_match_spans = [(match.min_ts, match.max_ts) for match in self.since(start_ts)]
        while (spanning_min_ts := min(
            (
                effective_min_ts for span_min_ts, span_max_ts in all_match_spans
                if (effective_min_ts := max(start_ts, span_min_ts)) < from_ts <= span_max_ts
            ),
            default=None,
        )) is not None:
            from_ts = spanning_min_ts
        return from_ts


def _connected_components(adj: Mapping[int, set[int]]) -> list[list[int]]:
    """Group undirected adjacency lists into connected components."""
    components: list[list[int]] = []
    visited: set[int] = set()
    for start_id in adj:
        if start_id in visited:
            continue
        component: list[int] = []
        queue: deque[int] = deque([start_id])
        visited.add(start_id)
        while len(queue) > 0:
            curr = queue.popleft()
            component.append(curr)
            for neighbor in adj[curr]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)
        components.append(component)
    return components


def _cached_collection(
        asset: Asset,
        collection_cache: dict[str, tuple[Asset, ...]],
) -> tuple[Asset, ...]:
    if (collection := collection_cache.get(asset.identifier)) is None:
        collection = GlobalDBHandler.get_assets_in_same_collection(identifier=asset.identifier)
        collection_cache[asset.identifier] = collection
    return collection


def _are_one_to_one_assets(
        assets: set[Asset],
        collection_cache: dict[str, tuple[Asset, ...]],
) -> bool:
    """Whether all `assets` share a 1:1 unit (same collection or a 1:1 migration group)."""
    if len(assets) <= 1:
        return True

    first = next(iter(assets))
    first_collection = set(_cached_collection(first, collection_cache))
    if assets.issubset(first_collection):
        return True

    for manual_group in ONE_TO_ONE_MANUAL_GROUPS:
        if any(member in first_collection for member in manual_group):
            expanded = set(first_collection)
            for member in manual_group:
                expanded.update(_cached_collection(member, collection_cache))
            if assets.issubset(expanded):
                return True
    return False


def _normalize_leg_amounts(
        entries: Sequence[tuple[int, FVal, Asset]],
        max_ts: TimestampMS,
        collection_cache: dict[str, tuple[Asset, ...]],
) -> tuple[list[FVal], str | None] | None:
    """Return the amounts and, if converted, the asset identifying their common unit.

    Single-leg sides and sides whose assets are all 1:1 compatible keep their raw amounts.
    Mixed-unit sides (e.g. MKR and SKY) are converted into a common unit (SKY for pre-penalty
    MKR/SKY) when a reliable fixed conversion rate exists, or return `None` so the caller can
    fall back to standalone treatment.
    """
    if len(entries) <= 1:
        return [ev_amount for _ev_id, ev_amount, _asset in entries], None

    assets = {asset for _ev_id, _amt, asset in entries}
    if _are_one_to_one_assets(assets, collection_cache):
        return [ev_amount for _ev_id, ev_amount, _asset in entries], None

    mkr_assets = set(_cached_collection(A_MKR, collection_cache)) | {A_MKR}
    sky_assets = set(_cached_collection(SKY_ASSET, collection_cache)) | {SKY_ASSET}
    if (
        assets.issubset(mkr_assets | sky_assets) and
        ts_ms_to_sec(max_ts) < SKY_DELAYED_UPGRADE_PENALTY_TS
    ):
        return [
            ev_amount * SKY_PRE_PENALTY_RATE if asset in mkr_assets else ev_amount
            for _ev_id, ev_amount, asset in entries
        ], SKY_ASSET.identifier

    return None


def _compute_in_move_amounts(
        in_entries: Sequence[tuple[tuple[int, str, int, int], int, FVal]],
        total_out_amount: FVal,
        total_in_amount: FVal,
) -> dict[int, FVal]:
    """Allocate the exact withdrawal across the ordered, normalized receipts."""
    shares = allocate_transfer_amounts(
        [amount for _, _, amount in in_entries], total_in_amount, total_out_amount,
    )
    return {entry[1]: share for entry, share in zip(in_entries, shares, strict=True)}


def _compatible_match_assets(
        entries: Sequence[tuple[Asset, TimestampMS]],
        collection_cache: dict[str, tuple[Asset, ...]],
) -> bool:
    """Every endpoint must accept all the other assets at its own timestamp."""
    assets = {asset for asset, _ in entries}
    return len(assets) == 1 or all(
        assets.issubset(get_match_compatible_assets(
            asset=asset,
            timestamp=timestamp,
            collection_cache=collection_cache,
        ))
        for asset, timestamp in entries
    )


def _build_validated_match(
        component: Sequence[int],
        endpoints: Mapping[int, HistoryBaseEntry],
        treat_eth2_as_eth: bool,
        collection_cache: dict[str, tuple[Asset, ...]],
        single_exchange_labels: Mapping[str, str] | None = None,
        allow_bridge_conversion: bool = False,
        inferred_exchange: bool = False,
) -> AssetMovementMatch | None:
    """Validate one connected component and build its `AssetMovementMatch`, or None if invalid."""
    out_entries: list[tuple[int, FVal, Asset]] = []
    in_entries: list[tuple[tuple[int, str, int, int], int, FVal, Asset]] = []
    endpoint_buckets_ordered: list[tuple[int, Bucket]] = []
    component_endpoint_assets: list[tuple[Asset, TimestampMS]] = []
    min_ts: TimestampMS | None = None
    max_ts: TimestampMS | None = None

    for ev_id in sorted(component):
        if (endpoint := endpoints.get(ev_id)) is None:
            return None
        if endpoint.amount <= ZERO or endpoint.asset.is_fiat():
            return None

        direction = endpoint.maybe_get_direction(for_balance_tracking=True)
        if direction not in (EventDirection.OUT, EventDirection.IN):
            return None

        bucket_directions = Bucket.from_event(
            event=endpoint,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
        )
        if len(bucket_directions) != 1 or bucket_directions[0][1] != direction:
            return None

        bucket = bucket_directions[0][0]
        endpoint_asset = Asset(bucket.asset)
        if direction == EventDirection.OUT:
            out_entries.append((ev_id, endpoint.amount, endpoint_asset))
        else:
            in_entries.append((
                (
                    int(endpoint.timestamp),
                    endpoint.group_identifier,
                    endpoint.sequence_index,
                    ev_id,
                ),
                ev_id,
                endpoint.amount,
                endpoint_asset,
            ))

        endpoint_buckets_ordered.append((ev_id, bucket))
        component_endpoint_assets.append((endpoint_asset, endpoint.timestamp))
        min_ts = endpoint.timestamp if min_ts is None or endpoint.timestamp < min_ts else min_ts
        max_ts = endpoint.timestamp if max_ts is None or endpoint.timestamp > max_ts else max_ts

    if len(out_entries) == 0 or len(in_entries) == 0 or min_ts is None or max_ts is None:
        return None

    is_cross_asset = len({asset for asset, _ts in component_endpoint_assets}) > 1
    # A French bridge can convert assets. A single input and output give both
    # quantities directly, without any exchange rate for combining unlike units.
    conversion = allow_bridge_conversion and len(component) == 2 and all(
        endpoints[i].event_type in (HistoryEventType.DEPOSIT, HistoryEventType.WITHDRAWAL) and
        endpoints[i].event_subtype == HistoryEventSubType.BRIDGE for i in component
    )
    if is_cross_asset and not conversion and not _compatible_match_assets(
        component_endpoint_assets,
        collection_cache,
    ):
        # A later token upgrade can remove an endpoint from the group that matched
        # the transfer. Check the original units together, keeping the current buckets.
        original = []
        for event_id, bucket in endpoint_buckets_ordered:
            endpoint = endpoints[event_id]
            if (
                endpoint.asset.identifier != bucket.asset and
                endpoint.asset.resolve_swapped_for().identifier != bucket.asset
            ):
                return None

            original.append((endpoint.asset, endpoint.timestamp))

        if original == component_endpoint_assets or not _compatible_match_assets(
            original,
            collection_cache,
        ):
            return None

        out_entries = [(i, amount, endpoints[i].asset) for i, amount, _ in out_entries]
        in_entries = [(key, i, amount, endpoints[i].asset) for key, i, amount, _ in in_entries]

    # Normalize mixed-unit OUT legs into a common transit unit before pooling them in transit,
    # or fall back to standalone treatment when no reliable fixed conversion rate exists.
    if (normalized_out := _normalize_leg_amounts(
        entries=out_entries,
        max_ts=max_ts,
        collection_cache=collection_cache,
    )) is None:
        return None
    out_weights, out_unit = normalized_out
    out_ids = tuple(ev_id for ev_id, _amt, _asset in out_entries)
    out_transit_amounts = {
        ev_id: weight
        for (ev_id, _amt, _asset), weight in zip(out_entries, out_weights, strict=True)
    }
    total_out_amount = sum_lot_quantities([amount.num for amount in out_weights])

    # Use a stable order for the match signature and allocation ties. Block ordering
    # can change which receipt actually finishes the match during a pass.
    in_entries.sort(key=itemgetter(0))
    if (normalized_in := _normalize_leg_amounts(
        entries=[(ev_id, amt, asset) for _key, ev_id, amt, asset in in_entries],
        max_ts=max_ts,
        collection_cache=collection_cache,
    )) is None:
        return None
    in_weights, in_unit = normalized_in
    weight_total = sum_lot_quantities([amount.num for amount in in_weights])
    total_in_amount = weight_total if in_unit is None else sum_lot_quantities([
        amount.num for _, _, amount, _ in in_entries
    ])

    in_ids = tuple(ev_id for _key, ev_id, _amt, _asset in in_entries)
    weighted_in_entries = [
        (key, ev_id, weight)
        for (key, ev_id, _amt, _asset), weight in zip(in_entries, in_weights, strict=True)
    ]
    in_move_amounts = _compute_in_move_amounts(
        in_entries=weighted_in_entries,
        total_out_amount=total_out_amount,
        total_in_amount=weight_total,
    )

    # Encode full OUT and IN membership so adding or removing any leg changes the transit
    # bucket key and forces checkpoints spanning the match to step back.
    out_key = ','.join(str(ev_id) for ev_id in out_ids)
    in_key = ','.join(str(ev_id) for ev_id in in_ids)
    match_key = f'{out_key}->{in_key}'
    out_amounts_sig = ','.join(f'{ev_id}:{out_transit_amounts[ev_id]}' for ev_id in out_ids)
    in_amounts_sig = ','.join(f'{ev_id}:{in_move_amounts[ev_id]}' for ev_id in in_ids)
    buckets_sig = json.dumps(
        [[ev_id, list(bucket)] for ev_id, bucket in endpoint_buckets_ordered],
        separators=(',', ':'),
    )
    signature = (
        f'{match_key}|{total_out_amount}|{total_in_amount}|{out_amounts_sig}|{in_amounts_sig}|'
        f'{min_ts}-{max_ts}|{buckets_sig}'
    )
    return AssetMovementMatch(
        match_key=match_key,
        out_ids=out_ids,
        in_ids=in_ids,
        out_id_set=frozenset(out_ids),
        in_id_set=frozenset(in_ids),
        out_transit_amounts=out_transit_amounts,
        in_move_amounts=in_move_amounts,
        total_out_amount=total_out_amount,
        total_in_amount=total_in_amount,
        min_ts=min_ts,
        max_ts=max_ts,
        endpoint_buckets=dict(endpoint_buckets_ordered),
        is_cross_asset=is_cross_asset,
        transit_bucket=asset_movement_transit_bucket(match_key),
        transit_asset=out_unit or out_entries[0][2].identifier,
        signature=signature,
        inferred_exchange=inferred_exchange,
    )


def load_asset_movement_matches(
        database: DBHandler,
        cursor: DBCursor,
        treat_eth2_as_eth: bool,
        single_exchange_labels: Mapping[str, str] | None = None,
        transfer_candidates: tuple[int, ...] = (),
        after_event_id: int = 0,
        allow_bridge_conversion: bool = False,
) -> AssetMovementMatches:
    """Load validated exchange and bridge transfer links grouped by connected component.

    Symmetric exchange-to-exchange links collapse into one component, and 1-to-many / many-to-1
    matches share a single transit bucket. Components with ignored assets, ignored actions,
    untracked withdrawals, fiat assets, non-positive amounts, incompatible assets, or missing
    opposite directions are skipped. A French bridge can have different input and output assets.
    """
    asset_movement_entry_type = HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize_for_db()
    new_links = 'l.left_event_id>? AND ' if after_event_id else ''
    raw_edges: list[tuple[int, int, int | None, int | None]] = [
        (int(left_id), int(right_id), left_type, right_type)
        for left_id, right_id, left_type, right_type in cursor.execute(
            'SELECT l.left_event_id, l.right_event_id, le.entry_type, re.entry_type '
            'FROM history_event_links l '
            'LEFT JOIN history_events le ON le.identifier = l.left_event_id '
            'LEFT JOIN history_events re ON re.identifier = l.right_event_id '
            f'WHERE {new_links}(l.link_type = ? OR '
            '(l.link_type = ? AND le.type = ? AND le.subtype = ? '
            'AND re.type = ? AND re.subtype = ?))',
            (
                *((after_event_id,) if after_event_id else ()),
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
                HistoryEventType.DEPOSIT.serialize(), HistoryEventSubType.BRIDGE.serialize(),
                HistoryEventType.WITHDRAWAL.serialize(), HistoryEventSubType.BRIDGE.serialize(),
            ),
        )
    ]
    if len(raw_edges) == 0 and len(transfer_candidates) == 0:
        return AssetMovementMatches.empty()

    directed_edges = {(l_id, r_id) for l_id, r_id, _lt, _rt in raw_edges}
    adj: defaultdict[int, set[int]] = defaultdict(set)
    for l_id, r_id, left_type, right_type in raw_edges:
        # Exchange-to-exchange (AssetMovement <-> AssetMovement) matches are written as symmetric
        # link pairs; a one-way edge between two AssetMovements is an obsolete reverse edge left
        # behind when one side was rematched in an older database.
        if (
            left_type == asset_movement_entry_type and
            right_type == asset_movement_entry_type and
            (r_id, l_id) not in directed_edges
        ):
            continue
        adj[l_id].add(r_id)
        adj[r_id].add(l_id)

    if len(adj) == 0 and len(transfer_candidates) == 0:
        return AssetMovementMatches.empty()

    dbevents = DBHistoryEvents(database)
    endpoints: dict[int, HistoryBaseEntry] = {}
    for chunk, _ in get_query_chunks([*adj, *transfer_candidates]):
        for ev in dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                identifiers=list(chunk),
                exclude_ignored_assets=True,
                exclude_ignored_actions=True,
                exclude_untracked_withdrawals=True,
            ),
        ):
            if ev.identifier is not None:
                endpoints[ev.identifier] = ev

    inferred_exchanges: set[int] = set()
    for source, destination in french_transfer_pairs(transfer_candidates, endpoints):
        adj[source].add(destination)
        adj[destination].add(source)
        if endpoints[source].event_type == HistoryEventType.EXCHANGE_TRANSFER:
            inferred_exchanges.update((source, destination))

    collection_cache: dict[str, tuple[Asset, ...]] = {}
    by_event_id: dict[int, AssetMovementMatch] = {}
    unique: list[AssetMovementMatch] = []
    conflicting_receipts: set[int] = set()
    for component in _connected_components(adj):
        if (match := _build_validated_match(
            component=component,
            endpoints=endpoints,
            treat_eth2_as_eth=treat_eth2_as_eth,
            collection_cache=collection_cache,
            single_exchange_labels=single_exchange_labels,
            allow_bridge_conversion=allow_bridge_conversion,
            inferred_exchange=component[0] in inferred_exchanges,
        )) is None:
            continue
        if (
            allow_bridge_conversion and len(component) == 2 and
            all(endpoints[i].event_subtype == HistoryEventSubType.BRIDGE for i in component) and
            not bridge_route_matches_events(
                endpoints[match.out_ids[0]], endpoints[match.in_ids[0]],
            )
        ):
            conflicting_receipts.add(match.in_ids[0])
            continue

        unique.append(match)
        for ev_id in component:
            by_event_id[ev_id] = match

    return AssetMovementMatches(by_event_id, tuple(unique), frozenset(conflicting_receipts))


class _CachedAssetMovementMatches(NamedTuple):
    cache_key: tuple[Any, ...]
    transfer_index: FrenchTransferIndex | None
    through_id: int
    link_version: str | None
    links: tuple[int, int, int]
    matches: AssetMovementMatches
    serialized_snapshot: str

    def can_reuse_links(
            self,
            cursor: DBCursor,
            link_version: str | None,
            links: tuple[int, int, int],
    ) -> bool:
        """Only new, disjoint pairs preserve every previous endpoint's eligibility."""
        if link_version != self.link_version:
            return False
        if links == self.links:
            return True
        if self.transfer_index is None or links[0] <= self.links[0]:
            return False

        return _links_fingerprint(cursor, self.through_id) == (
            links[0] - self.links[0], links[1] - self.links[1], links[2] - self.links[2],
        )


_MATCH_CACHE_LOCK = threading.Lock()
# Keyed by `DBConnection` (not `DBHandler`) so an in-session DB replacement via
# `DBHandler.import_unencrypted` (which reconnects `database.conn`) can never reuse stale matches.
_MATCH_CACHE: WeakKeyDictionary[DBConnection, _CachedAssetMovementMatches] = WeakKeyDictionary()


def get_global_collections_revision() -> str:
    """Return a deterministic digest of asset collections and upgrades.

    Covers every mutation path (asset updates, resets, and direct edits) so cached match
    validation and early-return checks detect collection membership changes.
    """
    return GlobalDBHandler.get_collections_revision()


def _links_fingerprint(cursor: DBCursor, after_id: int = 0) -> tuple[int, int, int]:
    """Count links and their endpoints, optionally restricting both legs to new events."""
    clause = ' AND left_event_id>? AND right_event_id>?' if after_id else ''
    return cursor.execute(
        'SELECT COUNT(*), COALESCE(SUM(left_event_id), 0), COALESCE(SUM(right_event_id), 0) '
        f'FROM history_event_links WHERE link_type IN (?, ?){clause}',
        COST_BASIS_LINK_TYPES + ((after_id, after_id) if after_id else ()),
    ).fetchone()


def get_or_load_asset_movement_matches(
        database: DBHandler,
        cursor: DBCursor,
        treat_eth2_as_eth: bool,
        tracked_eth_accounts: set[str],
        ignored_asset_ids: set[str],
        collections_revision: str | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
        include_french_transfers: bool = False,
) -> tuple[AssetMovementMatches, str]:
    """Load validated matches, reusing the cached result across passes when unchanged.

    Invalidation covers link writes/deletes (both via `COST_BASIS_MATCH_CACHE_VERSION` and a
    lightweight aggregate fingerprint on `history_event_links`), endpoint edits/deletes,
    match-eligibility state (`treat_eth2_as_eth`, `tracked_eth_accounts`, `ignored_asset_ids`,
    and `ignored_actions`), and GlobalDB asset collection mappings and upgrades.
    """
    link_version = database.get_static_cache(cursor, DBCacheStatic.COST_BASIS_MATCH_CACHE_VERSION)
    ignored_actions = frozenset(
        row[0] for row in cursor.execute('SELECT identifier FROM ignored_actions')
    )
    links = _links_fingerprint(cursor)
    if collections_revision is None:
        collections_revision = get_global_collections_revision()
    cache_key = (
        include_french_transfers,
        treat_eth2_as_eth,
        frozenset(tracked_eth_accounts),
        frozenset(ignored_asset_ids),
        ignored_actions,
        collections_revision,
        tuple(sorted(single_exchange_labels.items())) if single_exchange_labels else (),
    )
    with _MATCH_CACHE_LOCK:
        previous = cached = _MATCH_CACHE.get(database.conn)
    if cached is not None and (
        cached.cache_key != cache_key or not cached.can_reuse_links(cursor, link_version, links)
    ):
        cached = None

    through_id = after_id = 0
    transfer_index = updates = None
    transfer_candidates: tuple[int, ...] = ()
    if include_french_transfers:
        through_id = cursor.execute(
            'SELECT COALESCE(MAX(identifier), 0) FROM history_events',
        ).fetchone()[0]
        if cached is not None and through_id < cached.through_id:
            cached = None

        if cached is not None:
            after_id = cached.through_id
            transfer_index = cached.transfer_index
        if transfer_index is None:
            transfer_index = FrenchTransferIndex()
        updates = transfer_index.read_updates(cursor, after_id, through_id)
        transfer_candidates = updates.candidates()

    if cached is not None and links == cached.links and len(transfer_candidates) == 0:
        if cached.through_id == through_id:
            return cached.matches, cached.serialized_snapshot
        matches, serialized_snapshot = cached.matches, cached.serialized_snapshot
    else:
        matches = load_asset_movement_matches(
            database=database,
            cursor=cursor,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
            transfer_candidates=transfer_candidates,
            after_event_id=after_id,
            allow_bridge_conversion=include_french_transfers,
        )
        if cached is None:
            if include_french_transfers and matches.unique:
                assert isinstance(matches.unique, tuple)
                matches = AssetMovementMatches(
                    HashTrieMap(matches.by_event_id), _MatchBatch.append(matches.unique),
                    matches.conflicting_receipts,
                )
            serialized_snapshot = matches.serialized_snapshot()
        else:
            matches, serialized_snapshot = cached.matches.update_transfers(
                transfer_candidates, matches, cached.serialized_snapshot,
            )

    with _MATCH_CACHE_LOCK:
        if _MATCH_CACHE.get(database.conn) is not previous:
            return matches, serialized_snapshot
        if transfer_index is not None and updates is not None:
            transfer_index.publish(updates)
        _MATCH_CACHE[database.conn] = _CachedAssetMovementMatches(
            cache_key=cache_key,
            transfer_index=transfer_index,
            through_id=through_id,
            link_version=link_version,
            links=links,
            matches=matches,
            serialized_snapshot=serialized_snapshot,
        )
    return matches, serialized_snapshot


def get_collections_stale_from_ts(
        cursor: DBCursor,
        database: DBHandler,
        collections_revision: str | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> TimestampMS | None:
    """Earliest timestamp invalidated by a GlobalDB asset collection change, or None.

    Fast-paths without querying GlobalDB when the user DB has neither stored validated matches
    nor any transfer match links, and returns None immediately when the stored
    `COST_BASIS_COLLECTIONS_REVISION` already matches GlobalDB's live revision. Otherwise
    compares live validated matches (cached per connection and revision) against the stored
    `COST_BASIS_MATCH_SNAPSHOT` so unrelated collection edits do not mark rows stale.
    """
    stored_collections_revision, raw_snapshot = database.get_static_caches(
        cursor=cursor,
        names=(
            DBCacheStatic.COST_BASIS_COLLECTIONS_REVISION,
            DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT,
        ),
    )
    raw_stored_snapshot = raw_snapshot if isinstance(raw_snapshot, str) else None
    if raw_stored_snapshot in (None, '{}') and cursor.execute(
        'SELECT 1 FROM history_event_links WHERE link_type IN (?, ?) LIMIT 1',
        COST_BASIS_LINK_TYPES,
    ).fetchone() is None:
        return None

    if collections_revision is None:
        collections_revision = get_global_collections_revision()
    if stored_collections_revision == collections_revision:
        return None

    settings = database.get_settings(cursor)
    tracked_eth_accounts: set[str] = set(database.get_blockchain_accounts(cursor).eth)
    ignored_asset_ids = database.get_ignored_asset_ids(cursor=cursor)
    if single_exchange_labels is None:
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
    asset_movement_matches, serialized_match_snapshot = get_or_load_asset_movement_matches(
        database=database,
        cursor=cursor,
        treat_eth2_as_eth=settings.treat_eth2_as_eth,
        include_french_transfers=settings.cost_basis_method == CostBasisMethod.FRANCE,
        tracked_eth_accounts=tracked_eth_accounts,
        ignored_asset_ids=ignored_asset_ids,
        collections_revision=collections_revision,
        single_exchange_labels=single_exchange_labels,
    )
    if raw_stored_snapshot == serialized_match_snapshot:
        return None
    return asset_movement_matches.earliest_changed_ts(raw_stored_snapshot=raw_stored_snapshot)


class DeferredMatchIn(NamedTuple):
    """An IN leg of a match recorded before an OUT leg, waiting for that OUT to be applied."""
    event: HistoryBaseEntry
    destination: Bucket
    timestamp: Timestamp
    is_stale: bool
    rule: BaseEventSettings | None
    lot_order: int


class DeferredEvent(NamedTuple):
    """An event touching a bucket whose reverse-timestamp matched IN is still waiting."""
    event: HistoryBaseEntry
    next_event: HistoryBaseEntry | None
    swap_fee_events: tuple[HistoryBaseEntry, ...]
    lot_order: int


@dataclass(slots=True)
class _MatchProgress:
    """Live allocations for one transfer until its last leg completes.

    Forward withdrawals have a checkpointable transit snapshot. Reverse receipts and
    standalone replacements must replay from the first leg if a later block changes.
    """

    provisional_from: TimestampMS | None = None
    deferred_ins: list[DeferredMatchIn] = field(default_factory=list)
    reserved: list[ConsumedLot] = field(default_factory=list)
    advanced: FVal = ZERO
    unallocated_out: FVal = ZERO
    # Keep uncovered quantities in sequence so a sibling cannot fill an earlier gap.
    preclaimed: deque[tuple[FVal, ConsumedLot | None, int]] = field(default_factory=deque)

    def consume_preclaimed_out(
            self,
            amount: FVal,
    ) -> tuple[list[ConsumedLot], FVal, list[int]]:
        """Attribute earlier receipts to this OUT without touching the pool a second time."""
        moved: list[ConsumedLot] = []
        receipts: list[int] = []
        while self.preclaimed and amount > ZERO:
            reserved, entry, receipt_id = self.preclaimed.popleft()
            used = min(amount, reserved)
            if entry is not None:
                moved.append(entry._replace(amount=used))
                if len(receipts) == 0 or receipts[-1] != receipt_id:
                    receipts.append(receipt_id)
            if used < reserved:
                self.preclaimed.appendleft((
                    remaining_after_consumption(reserved, used), entry, receipt_id,
                ))
            amount = remaining_after_consumption(amount, used)
        return moved, amount, receipts


class MatchedTransferState:
    """Per-pass matched-transfer lot movement and reverse-timestamp deferral/replay state."""

    def __init__(
            self,
            host: MatchedTransferHost,
            matches: AssetMovementMatches | None = None,
            claims: ReceiptClaims | None = None,
    ) -> None:
        self._host = host
        self._claims = claims
        self._matches: AssetMovementMatches = (
            AssetMovementMatches.empty() if matches is None else matches
        )
        self._overridden_exchanges: set[int] = set()
        self._pooled_matches: set[str] = set()
        self._event_positions: dict[int, int] = {}
        self._last_in_ids: dict[str, int] = {}
        self._skipped_endpoints: set[int] = set()
        # OUT legs that an IN leg recorded before them waits for, see `apply_in`.
        self._pending_out_ids: dict[int, AssetMovementMatch] = {}
        self._progress: defaultdict[str, _MatchProgress] = defaultdict(_MatchProgress)
        # Buckets with a waiting reverse-timestamp IN (or transitively affected by one), and the
        # intervening events deferred behind them so destination-bucket order is preserved too.
        self._deferred_buckets: defaultdict[Bucket, set[str]] = defaultdict(set)
        self._deferred_events: list[DeferredEvent] = []
        self._deferred_group_ids: dict[int, set[str]] = {}
        self._visited_out_ids: set[int] = set()
        self._visited_in_ids: set[int] = set()
        self.invalidated_matches: dict[str, TimestampMS] = {}
        self._standalone_matches: frozenset[str] = frozenset()
        self._match_waits_on: defaultdict[str, set[str]] = defaultdict(set)
        self._pending_resumes: deque[AssetMovementMatch] = deque()
        self._is_replaying_deferred = False
        self._resuming_match_key: str | None = None
        self._replaying_deferred_min_ts: TimestampMS | None = None

    def skip_endpoint(self, event_id: int) -> None:
        """An ignored swap suppresses this leg, so siblings must wait for fallback processing."""
        if (match := self._matches.get(event_id)) is not None:
            self._skipped_endpoints.add(event_id)
            self._pooled_matches.discard(match.match_key)

    def index_events(
            self,
            events: Sequence[HistoryBaseEntry],
            standalone_matches: frozenset[str] = frozenset(),
            start_ts: int = 0,
            transit_assets: dict[Bucket, str] | None = None,
            rules: CostBasisRules | None = None,
    ) -> None:
        """Record stream positions for legs participating in active matches."""
        self._standalone_matches = standalone_matches
        if len(self._matches.by_event_id) == 0:
            return
        for idx, event in enumerate(events):
            if (
                (event_id := event.identifier) is None or
                (match := self._matches.get(event_id)) is None
            ):
                continue
            if (
                match.inferred_exchange and rules is not None and
                (rule := rules.get(event)) is not None and
                (rule.taxable or rule.accounting_treatment is not None)
            ):
                # Timing alone cannot override an explicit disposition or income rule.
                self._overridden_exchanges.update(match.endpoint_buckets)
                continue
            self._event_positions[event_id] = idx
            if event_id in match.in_id_set:
                self._last_in_ids[match.match_key] = event_id

        lots = self._host.lots
        if lots.settings.wallet_based_cost_tracking:
            return

        for match in self._matches.since(start_ts):
            # Ignored swaps can suppress a leg before we index the ordered stream.
            if not self._skipped_endpoints.isdisjoint(match.endpoint_buckets):
                continue
            if (
                match.is_cross_asset or
                len({lots.pool_key(bucket) for bucket in match.endpoint_buckets.values()}) > 1
            ):
                if transit_assets is not None:
                    transit_assets[match.transit_bucket] = match.transit_asset
                continue
            self._pooled_matches.add(match.match_key)
            # Even an empty transit bucket from an uncovered OUT counts towards the receipt.
            if lots.has_bucket(match.transit_bucket):
                self._progress[match.match_key].unallocated_out = sum_lot_quantities([
                    match.transit_amount_for_out(out_id).num for out_id in match.out_ids
                    if out_id not in self._event_positions
                ])

    def is_pooled(self, match: AssetMovementMatch) -> bool:
        """Whether the movement keeps the asset in its original pool while in transit."""
        return match.match_key in self._pooled_matches

    def get_match(self, event_id: int) -> AssetMovementMatch | None:
        return None if event_id in self._overridden_exchanges else self._matches.get(event_id)

    @property
    def has_deferred_state(self) -> bool:
        """Whether any bucket or paired event group is currently waiting on a deferred match."""
        return len(self._deferred_buckets) != 0 or len(self._deferred_group_ids) != 0

    @property
    def has_pending(self) -> bool:
        """Whether any matched IN leg or intervening event is currently deferred."""
        return (
            len(self._pending_out_ids) != 0 or len(self._deferred_events) != 0 or
            any(state.provisional_from is not None for state in self._progress.values())
        )

    @property
    def earliest_deferred_ts(self) -> TimestampMS | None:
        """Earliest timestamp of any deferred reverse-timestamp receipt or waiting event."""
        timestamps = [
            state.provisional_from for state in self._progress.values()
            if state.provisional_from is not None
        ]
        timestamps.extend(
            deferred.event.timestamp
            for state in self._progress.values()
            for deferred in state.deferred_ins
        )
        timestamps.extend(match.min_ts for match in self._pending_out_ids.values())
        timestamps.extend(deferred.event.timestamp for deferred in self._deferred_events)
        if self._replaying_deferred_min_ts is not None:
            timestamps.append(self._replaying_deferred_min_ts)
        return min(timestamps) if len(timestamps) != 0 else None

    def _has_blocked_endpoint(self, match: AssetMovementMatch) -> bool:
        """Check every outstanding leg before committing either side of a transfer."""
        if match.match_key in self._standalone_matches:
            return True
        if len(self._host.blocked_buckets) == len(self._skipped_endpoints) == 0:
            return False

        deferred = {
            entry.event.identifier for entry in self._progress[match.match_key].deferred_ins
        }
        return any(
            event_id in self._event_positions and
            event_id not in self._visited_out_ids and
            (event_id not in self._visited_in_ids or event_id in deferred) and
            (event_id in self._skipped_endpoints or bucket in self._host.blocked_buckets)
            for event_id, bucket in match.endpoint_buckets.items()
        )

    def _needs_replay(self, match: AssetMovementMatch) -> bool:
        """Early receipts and pooled withdrawals have already affected the shared pool."""
        if match.match_key in self._standalone_matches:
            return False

        state = self._progress.get(match.match_key)
        return (state is not None and state.provisional_from is not None) or (
            match.match_key in self._pooled_matches and
            self._host.lots.has_bucket(match.transit_bucket)
        )

    def _block_transit(self, match: AssetMovementMatch) -> None:
        """Collect every pending match affected by the block before restarting the pass."""
        self._host.blocked_buckets.add(match.transit_bucket)
        if not self._needs_replay(match):
            return

        # The triggering leg may already be marked visited. For siblings, only outstanding
        # endpoints can invalidate a previously applied preview.
        if len(self.invalidated_matches) == 0:
            self.invalidated_matches.update(
                (other.match_key, other.min_ts) for other in self._matches.unique
                if self._needs_replay(other) and self._has_blocked_endpoint(other)
            )
        self.invalidated_matches[match.match_key] = match.min_ts

    def _cleanup_finished_transit(self, match: AssetMovementMatch) -> None:
        """Drop and unblock transit once every leg of `match` in this pass has finished."""
        if (
            match.match_key != self._resuming_match_key and
            not self._progress[match.match_key].deferred_ins and
            all(
                out_id in self._visited_out_ids or out_id not in self._event_positions
                for out_id in match.out_ids
            ) and
            all(
                in_id in self._visited_in_ids or in_id not in self._event_positions
                for in_id in match.in_ids
            )
        ):
            transit = match.transit_bucket
            self._host.lots.drop_bucket(transit)
            self._host.blocked_buckets.discard(transit)
            self._progress.pop(match.match_key, None)

    def _fund_transit(
            self,
            match: AssetMovementMatch,
            source: Bucket,
            amount: FVal,
    ) -> list[ConsumedLot]:
        """Snapshot pooled lots for attribution without hiding them from other wallets."""
        lots = self._host.lots
        moved = lots.preview(
            source,
            amount,
            exclude_bucket=match.transit_bucket,
            exclude_receipts=match.in_id_set,
            reserved_lots=self._progress[match.match_key].reserved,
        )
        lots.deposit_lots(match.transit_bucket, moved)
        return moved

    def _reserve_early_receipt(
            self,
            match: AssetMovementMatch,
            destination: Bucket,
            event: HistoryBaseEntry,
    ) -> None:
        """Use prior withdrawals first, then reserve the balance at the current pool price."""
        assert event.identifier is not None
        state = self._progress[match.match_key]
        state.provisional_from = match.min_ts
        amount = match.move_amount_for_in(event.identifier)
        allocated = min(amount, state.unallocated_out)
        state.unallocated_out = remaining_after_consumption(state.unallocated_out, allocated)
        if (needed := remaining_after_consumption(amount, allocated)) <= ZERO:
            return

        moved = self._fund_transit(match, destination, needed)
        for entry in moved:
            state.preclaimed.append((entry.amount, entry, event.identifier))
            needed = remaining_after_consumption(needed, entry.amount)
        if needed > ZERO:
            state.preclaimed.append((needed, None, event.identifier))
        if moved:
            # The receipt's own row marks the pool snapshot before any later purchases.
            self._host.lots.add_acb_sources(match.transit_bucket, (event.identifier,))

    def _is_ready_to_resume(self, match: AssetMovementMatch) -> bool:
        return bool(self._progress[match.match_key].deferred_ins) and not any(
            out_id in self._pending_out_ids for out_id in match.out_ids
        )

    def apply_out(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            match: AssetMovementMatch,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
            treat_eth2_as_eth: bool,
    ) -> None:
        """Move lots out of `source` into the match's transit bucket without realizing PnL.

        If `source` is blocked, the leg is skipped and transit is marked blocked so healthy IN
        legs fall back to standalone receives. If `source` is healthy but transit, an uncompleted
        IN leg's bucket, or the bucket of a sibling OUT leg not applied yet is blocked, transit
        carryover is skipped and `source` still spends its lots via `spend` so withdrawn lots do
        not remain in the healthy bucket. A sibling OUT leg that was already applied has moved its
        lots into transit, so its bucket getting blocked afterwards does not affect this leg.
        """
        assert event.identifier is not None
        state = self._progress[match.match_key]
        if match.match_key in self._standalone_matches:
            state.provisional_from = match.min_ts
        self._visited_out_ids.add(event.identifier)
        self._pending_out_ids.pop(event.identifier, None)
        transit = match.transit_bucket
        if source in self._host.blocked_buckets:
            self._block_transit(match)
            self._resume_deferred_ins(match, treat_eth2_as_eth=treat_eth2_as_eth)
            self._cleanup_finished_transit(match)
            return

        if transit in self._host.blocked_buckets or self._has_blocked_endpoint(match):
            self._block_transit(match)
            self._host.spend(event, source, timestamp, is_stale, rule)
            self._resume_deferred_ins(match, treat_eth2_as_eth=treat_eth2_as_eth)
            self._cleanup_finished_transit(match)
            return

        debit = event.amount
        if self._claims is not None and state.advanced == ZERO:
            debit, _ = self._claims.debit(event, source)
        snapshots: list[int] = []
        transit_amount = match.transit_amount_for_out(event.identifier)
        if state.advanced > ZERO:
            # The last funding check ran immediately before this event. Any
            # unreserved part is genuinely uncovered at the outgoing timestamp.
            moved = state.reserved
        elif match.match_key in self._pooled_matches:
            moved, remaining, snapshots = state.consume_preclaimed_out(debit)
            if remaining > ZERO:
                extra = self._fund_transit(match, source, remaining)
                state.unallocated_out = sum_lot_quantities((
                    state.unallocated_out.num, remaining.num,
                ))
                if extra:
                    if snapshots:
                        snapshots.append(event.identifier)
                    self._host.lots.add_acb_sources(transit, (event.identifier,))
                moved.extend(extra)
        else:
            if event.amount not in (debit, transit_amount):
                transit_amount = transit_amount * debit / event.amount
            moved = self._host.lots.transfer(
                source=source,
                destination=transit,
                asset=event.asset,
                amount=debit,
                destination_amount=transit_amount if transit_amount != event.amount else None,
                event=event,
            )
            if moved:
                self._host.lots.add_acb_sources(transit, (event.identifier,))
        if is_stale:
            if (covered := sum_lot_amounts(moved)) < event.amount:
                self._host.record_missing_cost_basis(
                    event=event,
                    bucket=source,
                    requested_amount=event.amount,
                    covered_amount=covered,
                )
            basis = sum((entry.amount * entry.basis_per_unit for entry in moved), start=ZERO)
            self._host.add_row(
                event=event,
                bucket=source,
                direction=CostBasisDirection.SPEND,
                lots_consumed=[entry.serialize() for entry in moved],
                acb_source_event_ids=snapshots,
                realized_pnl=ZERO,
                basis_removed=basis,
                post_spend_basis_remaining=self._host.lots.basis_remaining(source),
            )
        self._resume_deferred_ins(match, treat_eth2_as_eth=treat_eth2_as_eth)
        self._cleanup_finished_transit(match)

    def apply_in(
            self,
            event: HistoryBaseEntry,
            destination: Bucket,
            match: AssetMovementMatch,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        """Pull lots from the match's transit bucket into `destination`, keeping basis and age.

        In a shared pool, reserve the lots and write the receipt immediately. Across pools,
        a leg recorded before an OUT leg of its match waits until that OUT is applied at its own
        position, so the source bucket gives the lots it holds at the withdrawal and its events in
        between consume theirs in order. Subsequent events touching `destination` are also
        deferred behind this match and replayed once the lots arrive, preserving destination-bucket
        order as well.
        """
        assert event.identifier is not None
        self._visited_in_ids.add(event.identifier)
        if (in_pos := self._event_positions.get(event.identifier)) is not None and len(
            pending_out_ids := [
                out_id for out_id in match.out_ids
                if (
                    out_id not in self._visited_out_ids and
                    (out_pos := self._event_positions.get(out_id)) is not None and
                    out_pos > in_pos
                )
            ],
        ) != 0:
            self._pending_out_ids.update(dict.fromkeys(pending_out_ids, match))
            if (
                self._host.lots.settings.cost_basis_method == CostBasisMethod.FRANCE and
                (event.event_subtype == HistoryEventSubType.BRIDGE or match.inferred_exchange) and
                match.match_key in self._pooled_matches and
                len(match.in_ids) == len(match.out_ids) == 1 and
                self._host.lots.amount_remaining(destination) < match.move_amount_for_in(event.identifier)  # noqa: E501
            ):
                # Reserving unfunded units would manufacture a zero-cost receipt
                # before its source acquisition. Wait for the outgoing leg instead.
                self._pooled_matches.discard(match.match_key)
            if match.match_key in self._standalone_matches:
                self._progress[match.match_key].provisional_from = match.min_ts
            elif match.match_key not in self._pooled_matches:
                self._deferred_buckets[self._host.lots.pool_key(destination)].add(match.match_key)
                self._progress[match.match_key].deferred_ins.append(DeferredMatchIn(
                    event=event,
                    destination=destination,
                    timestamp=timestamp,
                    is_stale=is_stale,
                    rule=rule,
                    lot_order=self._host.reserve_lot_order(event),
                ))
                return

            if self._has_blocked_endpoint(match):
                self._block_transit(match)
            elif (
                destination not in self._host.blocked_buckets and
                match.transit_bucket not in self._host.blocked_buckets
            ):
                self._reserve_early_receipt(match, destination, event)

        self._complete_matched_in(
            event=event,
            destination=destination,
            match=match,
            timestamp=timestamp,
            is_stale=is_stale,
            rule=rule,
        )

    def on_event_applied(
            self,
            event: HistoryBaseEntry,
            treat_eth2_as_eth: bool,
    ) -> None:
        """Fallback cleanup when a matched leg finished without calling `apply_out`/`apply_in`."""
        if event.identifier is None or (match := self.get_match(event.identifier)) is None:
            return

        if (
            event.identifier in match.out_id_set and
            event.identifier not in self._visited_out_ids
        ):
            self._visited_out_ids.add(event.identifier)
            self._pending_out_ids.pop(event.identifier, None)
            self._block_transit(match)  # it moved nothing into transit
            self._resume_deferred_ins(match, treat_eth2_as_eth=treat_eth2_as_eth)
            self._cleanup_finished_transit(match)
        elif (
            event.identifier in match.in_id_set and
            event.identifier not in self._visited_in_ids
        ):
            self._visited_in_ids.add(event.identifier)
            # Always block transit when an IN leg is skipped so any later OUT leg falls back
            # to a normal spend instead of dumping lots into an undrained transit bucket.
            # `_cleanup_finished_transit` drops and unblocks transit once all legs finish.
            self._block_transit(match)
            self._cleanup_finished_transit(match)

    def _match_depends_on(self, start_key: str, target_key: str) -> bool:
        """Whether `start_key` transitively waits on `target_key` in the deferral graph."""
        visited: set[str] = {start_key}
        queue: deque[str] = deque([start_key])
        while len(queue) > 0:
            curr = queue.popleft()
            for nxt in self._match_waits_on.get(curr, ()):
                if nxt == target_key:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return False

    def _fund_early_bridge(self, match: AssetMovementMatch, source: Bucket) -> bool:
        """Credit only funded units, in receipt order, before the next French valuation.

        The original lots also describe the eventual OUT row. Keep the receipt pending
        until then so a later top-up cannot change an earlier disposal or be spent twice.
        """
        state = self._progress[match.match_key]
        if (
            not match.is_cross_asset or len(match.in_ids) != 1 or len(match.out_ids) != 1 or
            not state.deferred_ins or
            (receipt := state.deferred_ins[0]).event.event_subtype != HistoryEventSubType.BRIDGE
        ):
            return False

        lots = self._host.lots
        if (
            state.advanced == match.total_out_amount or
            (available := lots.amount_remaining(source)) <= ZERO or
            self._has_blocked_endpoint(match) or match.transit_bucket in self._host.blocked_buckets
        ):
            return True

        amount = min(available, match.total_out_amount - state.advanced)
        if self._claims is not None:
            amount, _ = self._claims.debit(receipt.event, source, amount=amount)
            if amount == ZERO:
                return True

        # Cumulative ratios leave the exact remainder for the last slice.
        before = receipt.event.amount * state.advanced / match.total_out_amount
        state.advanced += amount
        after = (
            receipt.event.amount if state.advanced == match.total_out_amount else
            receipt.event.amount * state.advanced / match.total_out_amount
        )
        credited = after - before
        state.reserved.extend(lots.transfer(
            source=source, destination=receipt.destination, asset=Asset(source.asset),
            amount=amount, destination_amount=credited, event=receipt.event,
        ))
        if self._claims is not None:
            self._claims.receive(receipt.event, receipt.destination, credited)
        state.provisional_from = match.min_ts
        return True

    def maybe_defer_event(
            self,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry],
            bucket_directions: Sequence[tuple[Bucket, EventDirection]],
            next_buckets: Sequence[tuple[Bucket, EventDirection]],
            treatment: TxAccountingTreatment | None,
    ) -> bool:
        """Defer an event that depends on a bucket with a waiting reverse-timestamp matched IN."""
        if event.identifier is None or not self.has_deferred_state:
            return False

        if self._host.is_event_suppressed(event.identifier):
            return False

        touched_buckets: set[Bucket] = {bucket for bucket, _dir in bucket_directions}
        touched_buckets.update(self._host.extra_touched_buckets(event))

        event_match = self.get_match(event.identifier)
        if (
            event_match is not None and
            len(bucket_directions) == 1 and
            bucket_directions[0][1] == EventDirection.IN
        ):
            touched_buckets.add(event_match.transit_bucket)

        if treatment is not None:
            touched_buckets.update(bucket for bucket, _dir in next_buckets)
            if treatment != TxAccountingTreatment.BASIS_TRANSFER:
                for fee in swap_fee_events:
                    touched_buckets.update(
                        bucket for bucket, _dir in self._host._event_buckets(fee, treat_eth2_as_eth)  # noqa: E501
                    )

        # A deferred conversion blocks every wallet sharing the destination asset pool.
        touched_buckets = {self._host.lots.pool_key(bucket) for bucket in touched_buckets}
        blocking_keys = set(self._deferred_group_ids.pop(event.identifier, ()))
        if self._host.lots.settings.cost_basis_method == CostBasisMethod.FRANCE:
            # Until the source is funded, keep processing in timestamp order. Advancing
            # a later purchase ahead of a sale would inflate both capital and holdings.
            lots = self._host.lots
            for out_id, match in self._pending_out_ids.items():
                source = match.endpoint_buckets[out_id]
                if self._fund_early_bridge(match, source):
                    continue
                if lots.amount_remaining(source) >= match.transit_amount_for_out(out_id):
                    blocking_keys.add(match.match_key)
        else:
            for bucket in touched_buckets:
                if (keys := self._deferred_buckets.get(bucket)) is not None:
                    blocking_keys.update(keys)
        if len(blocking_keys) == 0:
            return False

        if (out_match := self._pending_out_ids.get(event.identifier)) is not None:
            if (
                out_match.match_key in blocking_keys or
                any(self._match_depends_on(key, out_match.match_key) for key in blocking_keys)
            ):
                return False  # break circular timestamp dependency
            self._match_waits_on[out_match.match_key].update(blocking_keys)
            touched_buckets.add(out_match.transit_bucket)
        elif (
            event_match is not None and
            len(bucket_directions) == 1 and
            bucket_directions[0][1] == EventDirection.OUT
        ):
            touched_buckets.add(event_match.transit_bucket)

        for bucket in touched_buckets:
            self._deferred_buckets[bucket].update(blocking_keys)
        if treatment is not None:
            assert next_event is not None and next_event.identifier is not None
            self._deferred_group_ids.setdefault(next_event.identifier, set()).update(blocking_keys)
            if treatment != TxAccountingTreatment.BASIS_TRANSFER:
                for fee in swap_fee_events:
                    assert fee.identifier is not None
                    self._deferred_group_ids.setdefault(fee.identifier, set()).update(
                        blocking_keys,
                    )

        self._deferred_events.append(DeferredEvent(
            event=event,
            next_event=next_event,
            swap_fee_events=tuple(swap_fee_events),
            lot_order=self._host.reserve_lot_order(event),
        ))
        return True

    def _rebuild_deferred_state(self) -> None:
        """Rebuild deferral tracking from only the still-pending reverse-timestamp matches."""
        self._deferred_buckets.clear()
        self._deferred_group_ids.clear()
        self._match_waits_on.clear()
        for match_key, state in self._progress.items():
            for deferred in state.deferred_ins:
                pool = self._host.lots.pool_key(deferred.destination)
                self._deferred_buckets[pool].add(match_key)

    def _resume_deferred_ins(
            self,
            match: AssetMovementMatch,
            treat_eth2_as_eth: bool,
    ) -> None:
        """Complete the IN legs of the match that waited, once none of its OUT legs is pending.

        After the IN legs move lots into their destination buckets, deferral tracking is rebuilt
        from only the still-pending matches and all saved deferred events are replayed in their
        original order so earlier events that became unblocked are not re-deferred behind later
        still-blocked ones. Nested resumes triggered during replay are queued and preserve the
        unprocessed tail of the replay list in chronological order. An OUT leg visited without
        reaching `apply_out` moved nothing into transit, so the caller blocks transit
        and the waiting legs fall back to standalone receives.
        """
        if not self._is_ready_to_resume(match):
            return

        self._pending_resumes.append(match)
        if self._is_replaying_deferred:
            return

        self._is_replaying_deferred = True
        prev_replaying_min_ts = self._replaying_deferred_min_ts
        try:
            while len(self._pending_resumes) != 0:
                resumed_match = self._pending_resumes.popleft()
                if not self._is_ready_to_resume(resumed_match):
                    continue

                state = self._progress[resumed_match.match_key]
                deferred_ins, state.deferred_ins = state.deferred_ins, []
                batch_min_ts = min(
                    chain(
                        (deferred.event.timestamp for deferred in deferred_ins),
                        (deferred_ev.event.timestamp for deferred_ev in self._deferred_events),
                    ),
                )
                self._replaying_deferred_min_ts = (
                    batch_min_ts if self._replaying_deferred_min_ts is None
                    else min(self._replaying_deferred_min_ts, batch_min_ts)
                )
                self._resuming_match_key = resumed_match.match_key
                try:
                    for deferred in deferred_ins:
                        with self._host.with_lot_order(deferred.lot_order):
                            self._complete_matched_in(
                                event=deferred.event,
                                destination=deferred.destination,
                                match=resumed_match,
                                timestamp=deferred.timestamp,
                                is_stale=deferred.is_stale,
                                rule=deferred.rule,
                            )
                finally:
                    self._resuming_match_key = None
                self._cleanup_finished_transit(resumed_match)

                self._rebuild_deferred_state()
                pending_events = self._deferred_events
                self._deferred_events = []
                for idx, deferred_ev in enumerate(pending_events):
                    self._host.apply(
                        event=deferred_ev.event,
                        next_event=deferred_ev.next_event,
                        treat_eth2_as_eth=treat_eth2_as_eth,
                        swap_fee_events=deferred_ev.swap_fee_events,
                        lot_order=deferred_ev.lot_order,
                    )
                    if len(self._pending_resumes) != 0:
                        self._deferred_events.extend(pending_events[idx + 1:])
                        break
        finally:
            self._pending_resumes.clear()
            self._is_replaying_deferred = False

        # Only restored on clean completion so an interrupting price error keeps `batch_min_ts`
        # visible in `earliest_deferred_ts`.
        self._replaying_deferred_min_ts = prev_replaying_min_ts

    def _complete_matched_in(
            self,
            event: HistoryBaseEntry,
            destination: Bucket,
            match: AssetMovementMatch,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        """Move the share of the transit lots of the IN leg into `destination`.

        When transit or `destination` is blocked the carryover is skipped: a blocked destination
        stays skipped, while a healthy one falls back to a standalone `receive`.
        """
        assert event.identifier is not None
        transit = match.transit_bucket
        if destination in self._host.blocked_buckets or transit in self._host.blocked_buckets:
            self._block_transit(match)
            self._cleanup_finished_transit(match)
            if destination not in self._host.blocked_buckets:
                self._host.receive(event, destination, timestamp, is_stale, rule)
            return

        state = self._progress[match.match_key]
        if self._resuming_match_key == match.match_key:
            state.provisional_from = match.min_ts
        move_amount = match.move_amount_for_in(event.identifier)
        # Never stretch same-asset lots beyond `move_amount` when `event.amount > move_amount`:
        # scaling is only valid for cross-asset pairs (e.g. MKR -> SKY) or unrecorded transit
        # fee dust (`event.amount < move_amount`). Excess same-asset units have no lot carried in.
        dest_amount = (
            event.amount if match.is_cross_asset or event.amount <= move_amount
            else move_amount
        )
        acb_sources = self._host.lots.acb_sources(transit)
        pooled = self.is_pooled(match)
        fee_drained_pool = False
        if pooled:
            lots = self._host.lots
            moved = lots.extract(transit, event.asset, move_amount, event)
            lot_ids, basis = transfer_basis(moved)
            covered = sum_lot_amounts(moved)
            unknown_amount = remaining_after_consumption(move_amount, covered)
            if dest_amount < move_amount:
                # The withdrawal is only a snapshot. Charge the quantity difference once
                # at arrival, preserving the basis of the units still held after any sales.
                if unknown_amount == ZERO:
                    net_covered = dest_amount
                elif covered == ZERO:
                    net_covered, unknown_amount = ZERO, dest_amount
                else:
                    net_covered, unknown_amount = allocate_transfer_amounts(
                        [covered, unknown_amount], move_amount, dest_amount,
                    )
                fee_drained_pool = lots.apply_transfer_fee(
                    bucket=destination,
                    event=event,
                    moved=moved,
                    covered=covered,
                    fee=remaining_after_consumption(covered, net_covered),
                    exclude_receipts=match.in_id_set,
                )
            else:
                self._progress[match.match_key].reserved.extend(moved)
            if unknown_amount > ZERO:
                lot_ids.append(lot_id := str(event.identifier))
                self._host.lots.obtain(
                    bucket=destination,
                    lot_id=lot_id,
                    amount=unknown_amount,
                    receipt_id=event.identifier,
                    basis_per_unit=ZERO,
                    timestamp=ts_ms_to_sec(event.timestamp),
                    order=self._host.next_lot_order(),
                    basis_source=BasisSource.ZERO_COST,
                    acquisition_date_known=False,
                )
        elif state.advanced == move_amount:
            moved = state.reserved
            lot_ids, basis = transfer_basis(moved)
        else:
            if state.advanced > ZERO:
                dest_amount -= event.amount * state.advanced / move_amount
                move_amount -= state.advanced
            moved, lot_ids, basis = self._host.move_lots(
                event=event,
                source=transit,
                destination=destination,
                move_amount=move_amount,
                dest_amount=dest_amount,
                received=event,
            )
            if state.advanced > ZERO:
                early_ids, early_basis = transfer_basis(state.reserved)
                lot_ids = list(dict.fromkeys([*early_ids, *lot_ids]))
                basis += early_basis
        if self._claims is not None and state.advanced != match.total_out_amount:
            self._claims.receive(
                event, destination, dest_amount if state.advanced > ZERO else None,
            )
        if event.identifier == self._last_in_ids.get(match.match_key):
            self._cleanup_finished_transit(match)
        if is_stale:
            # Pooled transfers never reintroduce a prior average after a drain.
            self._host.add_row(
                event=event,
                bucket=destination,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=','.join(lot_ids),
                basis_per_unit=basis / event.amount,
                basis_source=BasisSource.TRANSFER_IN,
                basis_dependency_event_ids=match.out_ids if str(event.identifier) in lot_ids else (),  # noqa: E501
                acb_source_event_ids=acb_sources if moved and not pooled else (),
                transfer_acb_source_event_ids=acb_sources if moved and pooled else (),
                acb_pool_depleted=fee_drained_pool,
            )
