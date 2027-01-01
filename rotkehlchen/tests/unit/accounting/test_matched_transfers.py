"""Direct unit tests for `rotkehlchen.accounting.cost_basis.matched_transfers`."""
from contextlib import contextmanager
from decimal import localcontext
from typing import TYPE_CHECKING, Final, Literal
from unittest.mock import MagicMock

import pytest

from rotkehlchen.accounting.cost_basis.lots import BasisSource, BucketLots, CostBasisDirection
from rotkehlchen.accounting.cost_basis.matched_transfers import (
    AssetMovementMatches,
    MatchedTransferState,
    _build_validated_match,
    _compute_in_move_amounts,
    _connected_components,
    asset_movement_transit_bucket,
)
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_MKR, A_USD, A_WETH
from rotkehlchen.db.settings import DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.constants import LOCATION_COINBASE, LOCATION_ETHEREUM, LOCATION_KRAKEN
from rotkehlchen.tasks.events import SKY_ASSET
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from rotkehlchen.accounting.cost_basis.lots import ConsumedLot
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress


BASE_TS_MS: Final = 1_700_000_000_000


def _ts_ms(offset_s: int) -> TimestampMS:
    return TimestampMS(BASE_TS_MS + offset_s * 1000)


def _movement(
        identifier: int,
        at: int,
        subtype: Literal[
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.SPEND,
            HistoryEventSubType.FEE,
        ],
        amount: str = '1',
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_KRAKEN,
) -> AssetMovement:
    ev = AssetMovement(
        location=location,
        event_subtype=subtype,
        timestamp=_ts_ms(at),
        asset=asset,
        amount=FVal(amount),
        unique_id=f'am-{identifier}',
    )
    ev.identifier = identifier
    return ev


def _evm(
        identifier: int,
        at: int,
        event_type: HistoryEventType = HistoryEventType.RECEIVE,
        amount: str = '1',
        asset: Asset = A_ETH,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
) -> EvmEvent:
    ev = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(at),
        location=LOCATION_ETHEREUM,
        location_label=location_label,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=asset,
        amount=FVal(amount),
    )
    ev.identifier = identifier
    return ev


def _make_bucket_lots() -> BucketLots[Bucket]:
    settings = MagicMock()
    settings.cost_basis_method = CostBasisMethod.FIFO
    settings.taxfree_after_period = -1
    settings.negative_balance_dust_threshold = DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD
    return BucketLots[Bucket](settings)


class _StubHost:
    """Minimal `MatchedTransferHost` implementation for unit-testing `MatchedTransferState`."""

    def __init__(self) -> None:
        self.lots = _make_bucket_lots()
        self.blocked_buckets: set[Bucket] = set()
        self.suppressed_ids: set[int] = set()
        self.extra_buckets: dict[int, tuple[Bucket, ...]] = {}
        self.applied_ids: list[int] = []
        self.received_ids: list[int] = []
        self.spent_ids: list[int] = []
        self.rows: list[tuple[int, CostBasisDirection, BasisSource | None]] = []
        self._current_lot_order: int | None = None

    def is_event_suppressed(self, event_id: int) -> bool:
        return event_id in self.suppressed_ids

    def extra_touched_buckets(self, event: HistoryBaseEntry) -> Sequence[Bucket]:
        if event.identifier is None:
            return ()
        return self.extra_buckets.get(event.identifier, ())

    def _event_buckets(
            self,
            event: HistoryBaseEntry,
            treat_eth2_as_eth: bool,
    ) -> Sequence[tuple[Bucket, EventDirection]]:
        return Bucket.from_event(event=event, treat_eth2_as_eth=treat_eth2_as_eth)

    def reserve_lot_order(self, event: HistoryBaseEntry) -> int:
        del event
        if self._current_lot_order is not None:
            return self._current_lot_order
        return self.lots.reserve_order()

    def next_lot_order(self) -> int | None:
        return self._current_lot_order

    @contextmanager
    def with_lot_order(self, order: int | None) -> Generator[None]:
        prev = self._current_lot_order
        self._current_lot_order = order
        try:
            yield
        finally:
            self._current_lot_order = prev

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
    ) -> None:
        del (
            acb_source_event_ids,
            transfer_acb_source_event_ids,
            acb_pool_depleted,
            basis_dependency_event_ids,
            bucket,
            lot_created_id,
            basis_per_unit,
            lots_consumed,
            proceeds,
            realized_pnl,
            taxfree_pnl,
            basis_removed,
            post_spend_basis_remaining,
            is_taxable,
        )
        assert event.identifier is not None
        self.rows.append((event.identifier, direction, basis_source))

    def record_missing_cost_basis(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            requested_amount: FVal,
            covered_amount: FVal,
    ) -> None:
        del event, bucket, requested_amount, covered_amount

    def move_lots(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket,
            move_amount: FVal,
            dest_amount: FVal,
            received: HistoryBaseEntry,
    ) -> tuple[list[ConsumedLot], list[str], FVal]:
        del received
        moved = self.lots.transfer(
            source=source,
            destination=destination,
            asset=event.asset,
            amount=move_amount,
            destination_amount=dest_amount,
            event=event,
        )
        lot_ids = list(dict.fromkeys(entry.lot.lot_id for entry in moved))
        basis = sum((entry.amount * entry.basis_per_unit for entry in moved), start=ZERO)
        return moved, lot_ids, basis

    def receive(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
            *,
            is_taxable: bool | None = None,
    ) -> None:
        del bucket, timestamp, is_stale, rule, is_taxable
        assert event.identifier is not None
        self.received_ids.append(event.identifier)

    def spend(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        del bucket, timestamp, is_stale, rule
        assert event.identifier is not None
        self.spent_ids.append(event.identifier)

    def apply(
            self,
            event: HistoryBaseEntry,
            next_event: HistoryBaseEntry | None,
            treat_eth2_as_eth: bool,
            swap_fee_events: Sequence[HistoryBaseEntry] = (),
            *,
            lot_order: int | None = None,
    ) -> None:
        del next_event, treat_eth2_as_eth, swap_fee_events, lot_order
        assert event.identifier is not None
        self.applied_ids.append(event.identifier)


def test_connected_components_and_telescoping_in_move_amounts() -> None:
    """Connected components group symmetric/chained edges, and unequal 1-to-many splits telescope
    exactly to `total_out_amount` without rounding dust."""
    components = _connected_components({
        1: {2},
        2: {1, 3},
        3: {2},
        10: {11},
        11: {10},
    })
    assert sorted(sorted(comp) for comp in components) == [[1, 2, 3], [10, 11]]

    # Single IN gets full OUT amount.
    assert _compute_in_move_amounts(
        in_entries=[((1, 'g', 0, 5), 5, FVal('0.9'))],
        total_out_amount=FVal('1'),
        total_in_amount=FVal('0.9'),
    ) == {5: FVal('1')}

    # Equal totals preserve exact IN amounts.
    assert _compute_in_move_amounts(
        in_entries=[((1, 'g', 0, 5), 5, FVal('0.3')), ((2, 'g', 0, 6), 6, FVal('0.7'))],
        total_out_amount=FVal('1'),
        total_in_amount=FVal('1'),
    ) == {5: FVal('0.3'), 6: FVal('0.7')}

    # Unequal 3-way split of 1 ETH across three equal receipts sums strictly to 1.
    shares = _compute_in_move_amounts(
        in_entries=[
            ((1, 'g', 0, 10), 10, FVal('1')),
            ((2, 'g', 0, 11), 11, FVal('1')),
            ((3, 'g', 0, 12), 12, FVal('1')),
        ],
        total_out_amount=FVal('1'),
        total_in_amount=FVal('3'),
    )
    assert sum(shares.values(), start=ZERO) == FVal('1')


def test_build_validated_match_rules_and_signature(database: DBHandler) -> None:
    """`_build_validated_match` validates asset compatibility, directions, amounts, and updates
    its signature when endpoint buckets, amounts, or timestamps change."""
    del database
    collection_cache: dict[str, tuple[Asset, ...]] = {}
    out_eth = _movement(1, at=1, subtype=HistoryEventSubType.SPEND, amount='1', asset=A_ETH)
    in_eth = _evm(2, at=2, amount='1', asset=A_ETH, location_label=TEST_ADDR1)
    match = _build_validated_match([1, 2], {1: out_eth, 2: in_eth}, False, collection_cache)
    assert match is not None
    assert match.is_cross_asset is False
    assert match.transit_bucket == asset_movement_transit_bucket('1->2')
    assert match.move_amount_for_in(2) == FVal('1')
    with pytest.raises(KeyError):
        match.move_amount_for_in(99)

    # Cross-asset compatible pair (ETH -> WETH) is accepted; incompatible (ETH -> DAI) rejected.
    in_weth = _evm(3, at=2, amount='1', asset=A_WETH, location_label=TEST_ADDR1)
    cross_match = _build_validated_match([1, 3], {1: out_eth, 3: in_weth}, False, collection_cache)
    assert cross_match is not None and cross_match.is_cross_asset is True

    in_dai = _evm(4, at=2, amount='1', asset=A_DAI, location_label=TEST_ADDR1)
    assert _build_validated_match([1, 4], {1: out_eth, 4: in_dai}, False, collection_cache) is None

    # Fiat, zero-amount, missing endpoint, and same-direction components are rejected.
    in_usd = _evm(5, at=2, amount='1', asset=A_USD, location_label=TEST_ADDR1)
    assert _build_validated_match([1, 5], {1: out_eth, 5: in_usd}, False, collection_cache) is None
    zero_in = _evm(6, at=2, amount='0', asset=A_ETH, location_label=TEST_ADDR1)
    assert _build_validated_match(
        [1, 6], {1: out_eth, 6: zero_in}, False, collection_cache,
    ) is None
    assert _build_validated_match([1, 999], {1: out_eth}, False, collection_cache) is None
    out_eth2 = _movement(7, at=2, subtype=HistoryEventSubType.SPEND, location=LOCATION_COINBASE)
    assert _build_validated_match(
        [1, 7], {1: out_eth, 7: out_eth2}, False, collection_cache,
    ) is None

    # Changing the destination bucket or timestamp changes `signature`.
    moved_in = _evm(2, at=2, amount='1', asset=A_ETH, location_label=TEST_ADDR2)
    moved_match = _build_validated_match(
        [1, 2], {1: out_eth, 2: moved_in}, False, collection_cache,
    )
    assert moved_match is not None and moved_match.signature != match.signature

    # Mixed-asset OUTs (0.5 MKR + 12,000 SKY -> 24,000 SKY) normalize to SKY transit units
    # pre-penalty, and are rejected post-penalty when no fixed conversion rate exists.
    out_mkr = _movement(20, at=1, subtype=HistoryEventSubType.SPEND, amount='0.5', asset=A_MKR)
    out_sky = _movement(
        21, at=2, subtype=HistoryEventSubType.SPEND, amount='12000', asset=SKY_ASSET,
    )
    in_sky = _movement(
        22, at=3, subtype=HistoryEventSubType.RECEIVE, amount='24000',
        asset=SKY_ASSET, location=LOCATION_COINBASE,
    )
    mixed_match = _build_validated_match(
        [20, 21, 22], {20: out_mkr, 21: out_sky, 22: in_sky}, False, collection_cache,
    )
    assert mixed_match is not None
    assert mixed_match.transit_amount_for_out(20) == FVal(12000)
    assert mixed_match.transit_amount_for_out(21) == FVal(12000)
    assert mixed_match.total_out_amount == FVal(24000)
    assert mixed_match.move_amount_for_in(22) == FVal(24000)
    with pytest.raises(KeyError):
        mixed_match.transit_amount_for_out(99)

    post_penalty_ts = TimestampMS(1_760_000_000_000)
    out_mkr.timestamp = post_penalty_ts
    out_sky.timestamp = post_penalty_ts
    in_sky.timestamp = post_penalty_ts
    assert _build_validated_match(
        [20, 21, 22], {20: out_mkr, 21: out_sky, 22: in_sky}, False, collection_cache,
    ) is None


def test_asset_movement_matches_snapshot() -> None:
    """Snapshot changes rewind to the earliest added or removed match."""
    m1 = _build_validated_match(
        [1, 2],
        {1: _movement(1, at=10, subtype=HistoryEventSubType.SPEND), 2: _evm(2, at=30)},
        False,
        {},
    )
    m2 = _build_validated_match(
        [3, 4],
        {3: _movement(3, at=20, subtype=HistoryEventSubType.SPEND), 4: _evm(4, at=40)},
        False,
        {},
    )
    assert m1 is not None and m2 is not None
    matches = AssetMovementMatches(by_event_id={1: m1, 2: m1, 3: m2, 4: m2}, unique=(m1, m2))

    assert matches.pullback_from_ts(start_ts=_ts_ms(0), from_ts=_ts_ms(40)) == _ts_ms(10)
    snap = matches.serialized_snapshot()
    assert matches.earliest_changed_ts(snap) is None
    assert matches.earliest_changed_ts(None) == _ts_ms(10)

    # Removing m2 from current matches reports m2's min_ts from stored snapshot.
    only_m1 = AssetMovementMatches(by_event_id={1: m1, 2: m1}, unique=(m1,))
    assert only_m1.earliest_changed_ts(snap) == _ts_ms(20)


def test_matched_transfer_state_circular_deferral_and_endpoint_blocking() -> None:
    """Circular reverse-timestamp dependencies break cleanly instead of deadlocking, and
    `apply_out` detects blocked sibling endpoints directly from `endpoint_buckets`."""
    # Match A: IN at t=1 (TEST_ADDR1) waits for OUT at t=4 (TEST_ADDR2)
    # Match B: IN at t=2 (TEST_ADDR2) waits for OUT at t=3 (TEST_ADDR1)
    in_a = _evm(1, at=1, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR1)
    in_b = _evm(2, at=2, event_type=HistoryEventType.RECEIVE, location_label=TEST_ADDR2)
    out_b = _evm(3, at=3, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR1)
    out_a = _evm(4, at=4, event_type=HistoryEventType.SPEND, location_label=TEST_ADDR2)
    match_a = _build_validated_match([1, 4], {1: in_a, 4: out_a}, False, {})
    match_b = _build_validated_match([2, 3], {2: in_b, 3: out_b}, False, {})
    assert match_a is not None and match_b is not None

    host = _StubHost()
    state = MatchedTransferState(
        host=host,
        matches=AssetMovementMatches(
            by_event_id={1: match_a, 4: match_a, 2: match_b, 3: match_b},
            unique=(match_a, match_b),
        ),
    )
    state.index_events([in_a, in_b, out_b, out_a])

    b_addr1 = Bucket.from_event(in_a, treat_eth2_as_eth=False)[0][0]
    b_addr2 = Bucket.from_event(in_b, treat_eth2_as_eth=False)[0][0]
    state.apply_in(in_a, b_addr1, match_a, Timestamp(1), is_stale=True, rule=None)
    state.apply_in(in_b, b_addr2, match_b, Timestamp(2), is_stale=True, rule=None)

    # out_b touches b_addr1 (waiting on match_a) -> deferred, recording match_b waits on match_a.
    assert state.maybe_defer_event(
        event=out_b,
        next_event=None,
        treat_eth2_as_eth=False,
        swap_fee_events=(),
        bucket_directions=[(b_addr1, EventDirection.OUT)],
        next_buckets=(),
        treatment=None,
    ) is True
    # out_a touches b_addr2 (waiting on match_b, which waits on match_a) -> breaks cycle!
    assert state.maybe_defer_event(
        event=out_a,
        next_event=None,
        treat_eth2_as_eth=False,
        swap_fee_events=(),
        bucket_directions=[(b_addr2, EventDirection.OUT)],
        next_buckets=(),
        treatment=None,
    ) is False

    # Blocked sibling endpoint detection uses precomputed `endpoint_buckets` without re-deriving.
    host2 = _StubHost()
    out_k = _movement(10, at=1, subtype=HistoryEventSubType.SPEND)
    in_blocked = _evm(11, at=2, location_label=TEST_ADDR2)
    match_c = _build_validated_match([10, 11], {10: out_k, 11: in_blocked}, False, {})
    assert match_c is not None
    state2 = MatchedTransferState(
        host=host2,
        matches=AssetMovementMatches(by_event_id={10: match_c, 11: match_c}, unique=(match_c,)),
    )
    state2.index_events([out_k, in_blocked])
    host2.blocked_buckets.add(match_c.endpoint_buckets[11])
    state2.apply_out(
        event=out_k,
        source=match_c.endpoint_buckets[10],
        match=match_c,
        timestamp=Timestamp(1),
        is_stale=True,
        rule=None,
        treat_eth2_as_eth=False,
    )
    assert host2.spent_ids == [10]
    assert match_c.transit_bucket in host2.blocked_buckets


def test_multi_in_drained_transit_stays_registered_for_checkpoint() -> None:
    """When a non-final IN leg of a 1-to-many match drains `transit` to zero, the empty transit
    bucket stays registered until the final IN leg so intermediate checkpoints pass
    `check_checkpoint` without rolling back to `match.min_ts`."""
    out_ev = _movement(1, at=10, subtype=HistoryEventSubType.SPEND, amount='10')
    in_1 = _evm(2, at=20, amount='5', location_label=TEST_ADDR1)
    in_2 = _evm(3, at=30, amount='5', location_label=TEST_ADDR2)
    match = _build_validated_match([1, 2, 3], {1: out_ev, 2: in_1, 3: in_2}, False, {})
    assert match is not None
    matches = AssetMovementMatches(
        by_event_id={1: match, 2: match, 3: match},
        unique=(match,),
    )

    host = _StubHost()
    source_bucket = match.endpoint_buckets[1]
    host.lots.obtain(
        bucket=source_bucket,
        lot_id='seed',
        amount=FVal('4'),
        basis_per_unit=FVal('2000'),
        timestamp=Timestamp(1),
    )
    state = MatchedTransferState(host=host, matches=matches)
    state.index_events([out_ev, in_1, in_2])

    state.apply_out(
        event=out_ev,
        source=source_bucket,
        match=match,
        timestamp=Timestamp(10),
        is_stale=True,
        rule=None,
        treat_eth2_as_eth=False,
    )
    state.apply_in(
        event=in_1,
        destination=match.endpoint_buckets[2],
        match=match,
        timestamp=Timestamp(20),
        is_stale=True,
        rule=None,
    )

    assert host.lots.amount_remaining(match.transit_bucket) == ZERO
    assert host.lots.has_bucket(match.transit_bucket) is True

    # Simulate checkpoint serialization/restoration at t=25 between IN_1 and IN_2.
    next_order, serialized_buckets = host.lots.serialize_state()
    resumed_host = _StubHost()
    resumed_host.lots.restore_state(next_order, serialized_buckets)
    assert matches.check_checkpoint(_ts_ms(25), resumed_host.lots, set()) == (None, False)

    # Resuming from the checkpoint completes IN_2 and cleans up the transit bucket.
    resumed_state = MatchedTransferState(host=resumed_host, matches=matches)
    resumed_state.index_events([in_2])
    resumed_state.apply_in(
        event=in_2,
        destination=match.endpoint_buckets[3],
        match=match,
        timestamp=Timestamp(30),
        is_stale=True,
        rule=None,
    )
    assert resumed_host.lots.has_bucket(match.transit_bucket) is False
    assert matches.check_checkpoint(_ts_ms(35), resumed_host.lots, set()) == (None, False)


@pytest.mark.parametrize(('gross', 'first', 'second'), [
    ('17.1', '7', '10'), ('1.1', '1', '1e-90'), ('1.1', '1e-90', '1'),
    ('1', '1', '1e-90'), ('0.1', '1e-90', '1'),
])
def test_split_transfer_exact_source_shares(
        database: DBHandler,
        gross: str,
        first: str,
        second: str,
) -> None:
    """A positive receipt always has a source share, even across a wide exponent gap."""
    del database
    events = {
        1: _movement(1, 1, HistoryEventSubType.SPEND, amount=gross),
        2: _evm(2, 2, amount=first),
        3: _evm(3, 3, amount=second),
    }
    match = _build_validated_match([1, 2, 3], events, True, {})
    assert match is not None
    with localcontext(prec=200):
        assert match.total_in_amount == FVal(first) + FVal(second)
        assert sum(match.in_move_amounts.values(), ZERO) == FVal(gross)
        for event_id in (2, 3):
            share = match.move_amount_for_in(event_id)
            assert share > ZERO
            if match.total_out_amount > match.total_in_amount:
                assert share > events[event_id].amount
            else:
                assert share <= events[event_id].amount
