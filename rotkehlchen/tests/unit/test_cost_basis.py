from decimal import localcontext

import pytest

from rotkehlchen.accounting.cost_basis import AssetAcquisitionEvent
from rotkehlchen.accounting.cost_basis.base import (
    AverageCostBasisMethod,
    FIFOCostBasisMethod,
    LIFOCostBasisMethod,
)
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.types import (
    CostBasisMethod,
    Price,
    Timestamp,
)


def test_exact_spend_does_not_match_next_lot() -> None:
    """The shared spend loop must not record a zero-amount match against the next lot."""
    manager = FIFOCostBasisMethod()
    for index in (1, 2):
        manager.add_in_event(AssetAcquisitionEvent(
            amount=ONE, timestamp=Timestamp(index), rate=Price(ONE), index=index,
        ))

    result = manager.calculate_spend_cost_basis(
        spending_amount=ONE,
        spending_asset=A_ETH,
        timestamp=Timestamp(3),
        settings=DBSettings(),
    )
    assert [(x.event.index, x.amount) for x in result.matched_acquisitions] == [(1, ONE)]


@pytest.mark.parametrize('restore', ['none', 'before_spend', 'after_spend'])
@pytest.mark.parametrize(('amounts', 'rate', 'average'), [
    ((FVal('1e-80'),), FVal(5), FVal(2)),
    ((FVal('1e-80'), FVal('2e-80')), FVal(5), FVal(2)),
    ((FVal('1.1e-77'),), FVal(2), FVal(2)),
    ((FVal('8e-78'), FVal('8e-78')), FVal(2), FVal(2)),
    ((FVal(2),), FVal(5), FVal(4)),
], ids=['rounded-away', 'multiple-rounded-away', 'rounded-down', 'positive-residual', 'ordinary'])
def test_acb_spend_at_lot_boundary(
        amounts: tuple[FVal, ...],
        rate: FVal,
        average: FVal,
        restore: str,
) -> None:
    """An exact spend leaves all later lots available at the pooled rate, even after restore."""
    settings = DBSettings(cost_basis_method=CostBasisMethod.ACB)
    lots: BucketLots[str] = BucketLots(settings)
    lots.obtain('pool', 'first', ONE, FVal(2), Timestamp(1))
    for index, amount in enumerate(amounts, start=2):
        lots.obtain('pool', str(index), amount, rate, Timestamp(index))

    if restore == 'before_spend':
        state = lots.serialize_state()
        lots = BucketLots(settings)
        lots.restore_state(*state)

    first = lots.spend('pool', A_ETH, ONE, Timestamp(4))
    assert first.uncovered_amount == ZERO
    assert first.basis_removed == average
    assert [(x.lot.lot_id, x.amount) for x in first.consumed] == [('first', ONE)]
    if restore == 'after_spend':
        state = lots.serialize_state()
        lots = BucketLots(settings)
        lots.restore_state(*state)

    remainder = sum(amounts, start=ZERO)
    assert lots.amount_remaining('pool') == remainder
    assert lots.basis_remaining('pool') == remainder * average
    second = lots.spend('pool', A_ETH, remainder, Timestamp(5))
    assert second.uncovered_amount == ZERO
    assert second.basis_removed == remainder * average
    assert tuple(x.amount for x in second.consumed) == amounts
    assert lots.amount_remaining('pool') == lots.basis_remaining('pool') == ZERO


@pytest.mark.parametrize('amount', [ONE, FVal('0.5')])
def test_acb_extraction_keeps_skipped_inventory(amount: FVal) -> None:
    """A reserved receipt stays in the pool even when it is hidden from the extraction."""
    lots = BucketLots[str](settings := DBSettings(cost_basis_method=CostBasisMethod.ACB))
    lots.obtain('pool', 'reserved', ONE, FVal(2), Timestamp(1))
    lots.obtain('pool', 'available', ONE, FVal(6), Timestamp(2))
    moved = lots.extract('pool', A_ETH, amount, exclude=lambda lot: lot.timestamp == 1)
    assert [(entry.lot.lot_id, entry.amount, entry.basis_per_unit) for entry in moved] == [
        ('available', amount, FVal(4)),
    ]
    assert lots.amount_remaining('pool') == (remaining := FVal(2) - amount)
    assert lots.basis_remaining('pool') == remaining * 4
    restored = BucketLots[str](settings)
    restored.restore_state(*lots.serialize_state())
    spend = restored.spend('pool', A_ETH, remaining, Timestamp(3))
    assert spend.uncovered_amount == ZERO
    assert spend.basis_removed == remaining * 4
    assert restored.amount_remaining('pool') == restored.basis_remaining('pool') == ZERO


@pytest.mark.parametrize('full_spend', [True, False], ids=['full', 'partial'])
def test_acb_spend_preserves_wide_lot_precision(full_spend: bool) -> None:
    """Negating a lot wider than the Decimal context must preserve its low digits."""
    lots: BucketLots[str] = BucketLots(DBSettings(cost_basis_method=CostBasisMethod.ACB))
    wide = FVal('1.' + '0' * 77 + '8')
    lots.obtain('pool', 'first', wide, FVal(2), Timestamp(1))
    lots.obtain('pool', 'second', FVal('1e-78'), FVal(2), Timestamp(2))
    lots.obtain('pool', 'third', FVal('1e-78'), FVal(2), Timestamp(3))

    first = lots.spend('pool', A_ETH, wide if full_spend else ONE, Timestamp(4))
    assert first.uncovered_amount == ZERO
    remainder = FVal('2e-78' if full_spend else '1e-77')
    assert lots.amount_remaining('pool') == remainder
    assert lots.basis_remaining('pool') == remainder * 2
    second = lots.spend('pool', A_ETH, remainder, Timestamp(5))
    assert second.uncovered_amount == ZERO
    assert second.basis_removed == remainder * 2
    assert lots.amount_remaining('pool') == lots.basis_remaining('pool') == ZERO


@pytest.mark.parametrize('restore', ['none', 'before_spend', 'after_spend'])
def test_acb_positive_residual_followup_acquisition_pricing(restore: str) -> None:
    """A positive rounding residual must not distort subsequent ACB pool repricing."""
    settings = DBSettings(cost_basis_method=CostBasisMethod.ACB)
    lots: BucketLots[str] = BucketLots(settings)
    lots.obtain('pool', 'first', ONE, FVal(2), Timestamp(1))
    lots.obtain('pool', 'second', FVal('8e-78'), FVal(2), Timestamp(2))
    lots.obtain('pool', 'third', FVal('8e-78'), FVal(2), Timestamp(3))

    if restore == 'before_spend':
        state = lots.serialize_state()
        lots = BucketLots(settings)
        lots.restore_state(*state)

    first = lots.spend('pool', A_ETH, ONE, Timestamp(4))
    assert first.uncovered_amount == ZERO
    if restore == 'after_spend':
        state = lots.serialize_state()
        lots = BucketLots(settings)
        lots.restore_state(*state)

    assert lots.amount_remaining('pool') == FVal('1.6e-77')
    assert lots.basis_remaining('pool') == FVal('3.2e-77')

    # Acquiring 1.6e-77 at 20 on top of 1.6e-77 at 2 must yield an average rate of 11 (not 10).
    lots.obtain('pool', 'fourth', FVal('1.6e-77'), FVal(20), Timestamp(5))
    assert lots.amount_remaining('pool') == FVal('3.2e-77')
    assert lots.basis_remaining('pool') == FVal('3.52e-76')

    second = lots.spend('pool', A_ETH, FVal('3.2e-77'), Timestamp(6))
    assert second.uncovered_amount == ZERO
    assert second.basis_removed == FVal('3.52e-76')
    assert all(entry.basis_per_unit == FVal(11) for entry in second.consumed)
    assert lots.amount_remaining('pool') == lots.basis_remaining('pool') == ZERO


def test_acb_restore_rejects_inconsistent_checkpoint() -> None:
    """Restoring a pre-fix checkpoint whose ACB totals contradict its lots must fail atomically."""
    settings = DBSettings(cost_basis_method=CostBasisMethod.ACB)
    lots: BucketLots[str] = BucketLots(settings)
    lots.obtain('existing', 'e1', ONE, FVal(10), Timestamp(1))

    # Pre-fix transfer of 1 out of (1 @ 2, 1e-80 @ 5) serialized a surviving lot with acb=['0','0']
    with pytest.raises(DeserializationError):
        lots.restore_state(2, [
            ('pool', {
                'lots': [['2', 2, 1, '1e-80', '1e-80', '5']],
                'acb': ['0', '0'],
            }),
        ])
    # Existing state must remain untouched after a rejected restore
    assert lots.amount_remaining('existing') == ONE
    assert lots.basis_remaining('existing') == FVal(10)

    # Pre-fix positive rounding residual: surviving lots total 1.6e-77, serialized total is 2e-77
    with pytest.raises(DeserializationError):
        lots.restore_state(3, [
            ('pool', {
                'lots': [
                    ['2', 2, 1, '8e-78', '8e-78', '2'],
                    ['3', 3, 2, '8e-78', '8e-78', '2'],
                ],
                'acb': ['2e-77', '4e-77'],
            }),
        ])

    # Empty bucket with nonzero totals must also be rejected
    with pytest.raises(DeserializationError):
        lots.restore_state(1, [
            ('pool', {
                'lots': [],
                'acb': ['1', '2'],
            }),
        ])


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO,
    CostBasisMethod.LIFO,
    CostBasisMethod.HIFO,
    CostBasisMethod.ACB,
])
def test_bucket_lots_incremental_totals_match_heap_sum(method: CostBasisMethod) -> None:
    """Verify O(1) basis_remaining/amount_remaining match heap sums across all mutations."""
    settings = DBSettings(cost_basis_method=method)
    lots: BucketLots[str] = BucketLots(settings)

    def assert_matches_heap(bucket: str, *, exact: bool = True) -> None:
        if not lots.has_bucket(bucket):
            assert lots.amount_remaining(bucket) == ZERO
            assert lots.basis_remaining(bucket) == ZERO
            return
        manager = lots._buckets[bucket]
        if isinstance(manager, AverageCostBasisMethod):
            assert lots.amount_remaining(bucket) == manager.current_amount
            assert lots.basis_remaining(bucket) == manager.current_total_acb
            return
        acqs = manager.get_acquisitions()
        expected_amount = sum((lot.remaining_amount for lot in acqs), start=ZERO)
        expected_basis = sum((lot.remaining_amount * lot.rate for lot in acqs), start=ZERO)
        if exact:
            assert lots.amount_remaining(bucket) == expected_amount
            assert lots.basis_remaining(bucket) == expected_basis
        else:
            assert abs(lots.amount_remaining(bucket) - expected_amount) <= FVal('1e-70')
            assert abs(lots.basis_remaining(bucket) - expected_basis) <= FVal('1e-70')

    # Reading an unknown bucket returns ZERO without creating a bucket entry
    assert lots.amount_remaining('missing') == ZERO
    assert lots.basis_remaining('missing') == ZERO
    assert lots.has_bucket('missing') is False

    # Exact finite decimals stay bit-for-bit identical across obtain, partial/multi spend, transfer
    lots.obtain('exact', 'e1', FVal('10.5'), FVal('100.25'), Timestamp(100))
    lots.obtain('exact', 'e2', FVal('4.25'), FVal('200.5'), Timestamp(200))
    assert_matches_heap('exact')
    lots.spend('exact', A_ETH, FVal('2.25'), Timestamp(300))
    assert_matches_heap('exact')
    lots.spend('exact', A_ETH, FVal('9.5'), Timestamp(400))
    assert_matches_heap('exact')
    lots.transfer('exact', 'exact_dst', A_ETH, FVal('1.5'))
    assert_matches_heap('exact')
    assert_matches_heap('exact_dst')

    # Obtain lots with repeating decimal rates to exercise 78-digit Decimal precision
    rate_a = FVal(100) / FVal(3)
    rate_b = FVal(250) / FVal(7)
    rate_c = FVal(500) / FVal(9)
    lots.obtain('src', 'lot-1', FVal(10), rate_a, Timestamp(1000))
    lots.obtain('src', 'lot-2', FVal(5), rate_b, Timestamp(2000))
    lots.obtain('src', 'lot-3', FVal(7), rate_c, Timestamp(3000))
    assert_matches_heap('src', exact=False)

    # Single-lot partial spend with repeating decimal amount
    lots.spend('src', A_ETH, FVal(1) / FVal(7), Timestamp(4000))
    assert_matches_heap('src', exact=False)

    # Multi-lot spend ending in a partial lot
    lots.spend('src', A_ETH, FVal(12), Timestamp(5000))
    assert_matches_heap('src', exact=False)

    # Extract + deposit_lots with non-unit ratio (wrapped token scaling)
    moved = lots.extract('src', A_ETH, FVal(4), event=None)
    assert_matches_heap('src', exact=False)
    lots.deposit_lots('dst', moved, ratio=FVal(95) / FVal(100))
    assert_matches_heap('dst', exact=False)

    # Serialize and restore with partially-consumed lots
    next_order, serialized = lots.serialize_state()
    restored: BucketLots[str] = BucketLots(settings)
    restored.restore_state(next_order, serialized)
    assert restored.amount_remaining('exact') == lots.amount_remaining('exact')
    assert restored.basis_remaining('exact') == lots.basis_remaining('exact')
    assert restored.amount_remaining('exact_dst') == lots.amount_remaining('exact_dst')
    assert restored.basis_remaining('exact_dst') == lots.basis_remaining('exact_dst')
    assert abs(restored.amount_remaining('src') - lots.amount_remaining('src')) <= FVal('1e-70')
    assert abs(restored.basis_remaining('src') - lots.basis_remaining('src')) <= FVal('1e-70')
    assert abs(restored.amount_remaining('dst') - lots.amount_remaining('dst')) <= FVal('1e-70')
    assert abs(restored.basis_remaining('dst') - lots.basis_remaining('dst')) <= FVal('1e-70')

    # Draining a bucket completely must reset totals to exact ZERO (no Decimal dust)
    lots.spend('src', A_ETH, FVal(1000), Timestamp(6000))
    assert lots.amount_remaining('src') == ZERO
    assert lots.basis_remaining('src') == ZERO
    assert str(lots.basis_remaining('src')) == '0'
    assert_matches_heap('src')

    # Dropping a bucket removes its totals too
    lots.drop_bucket('dst')
    assert lots.has_bucket('dst') is False
    assert lots.amount_remaining('dst') == ZERO
    assert lots.basis_remaining('dst') == ZERO


def test_fifo_lifo_int_counter_and_out_of_order_transfers() -> None:
    """FIFO/LIFO/ACB use plain int counters and still honor out-of-order transferred lots."""
    for cls in (FIFOCostBasisMethod, LIFOCostBasisMethod, AverageCostBasisMethod):
        mgr = cls()
        assert type(mgr._count) is int
        mgr.add_in_event(AssetAcquisitionEvent(
            amount=ONE,
            timestamp=Timestamp(1000),
            rate=Price(FVal(10)),
            index=0,
        ))
        assert type(mgr._count) is int
        assert mgr._count == 1
        assert type(mgr._acquisitions_heap[0].priority) is int

    # Out-of-order deposit into a bucket must preserve original acquisition order
    for method, expected_first_lot in (
        (CostBasisMethod.FIFO, 'older'),
        (CostBasisMethod.LIFO, 'newer'),
    ):
        lots: BucketLots[str] = BucketLots(DBSettings(cost_basis_method=method))
        lots.obtain('a', 'older', FVal(2), FVal(100), Timestamp(1000))  # order 0
        lots.obtain('b', 'newer', FVal(2), FVal(200), Timestamp(2000))  # order 1
        lots.transfer('a', 'b', A_ETH, FVal(2))  # arrives in 'b' after 'newer' with order 0
        spend_res = lots.spend('b', A_ETH, FVal(1), Timestamp(3000))
        assert spend_res.consumed[0].lot.lot_id == expected_first_lot


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO,
    CostBasisMethod.LIFO,
    CostBasisMethod.HIFO,
])
@pytest.mark.parametrize('transfer', [True, False])
@pytest.mark.parametrize(('quantity', 'rate'), [
    (ONE, ONE / 3),
    (FVal('1e-80'), ONE),
    (FVal('8e-78'), FVal(2)),
    (FVal('1e-200'), FVal(3)),
    (ONE, FVal(2)),
], ids=['repeating', 'rounded-away', 'rounded-up', 'wide-range', 'integer'])
def test_remaining_lots_after_checkpoint(
        method: CostBasisMethod,
        transfer: bool,
        quantity: FVal,
        rate: FVal,
) -> None:
    """Removing a large lot must preserve both smaller lots across a checkpoint."""
    lots: BucketLots[str] = BucketLots(settings := DBSettings(cost_basis_method=method))
    lots.obtain(
        'src', 'first', ONE, FVal(1000), Timestamp(1),
        order=3 if method == CostBasisMethod.LIFO else 0,
    )
    lots.obtain('src', 'second', quantity, rate, Timestamp(2), order=1)
    lots.obtain('src', 'third', quantity, rate, Timestamp(3), order=2)
    if transfer:
        lots.transfer('src', 'dst', A_ETH, ONE)
    else:
        lots.spend('src', A_ETH, ONE, Timestamp(4))

    restored: BucketLots[str] = BucketLots(settings)
    restored.restore_state(*lots.serialize_state())
    for ledger in (lots, restored):
        assert ledger.amount_remaining('src') == quantity * 2
        assert ledger.basis_remaining('src') == quantity * rate * 2
        spend = ledger.spend('src', A_ETH, quantity * 2, Timestamp(5))
        assert spend.uncovered_amount == ZERO
        assert spend.basis_removed == quantity * rate * 2
        assert ledger.basis_remaining('src') == ledger.amount_remaining('src') == ZERO


def test_remaining_lots_after_partial_spend() -> None:
    """A partial spend replaces the old lot contribution with the actual remaining one."""
    settings = DBSettings(cost_basis_method=CostBasisMethod.FIFO)
    lots: BucketLots[str] = BucketLots(settings)
    lots.obtain('src', 'whole', ONE, FVal(1000), Timestamp(1))
    lots.obtain('src', 'partial', FVal(2), ONE / 3, Timestamp(2))
    lots.obtain('src', 'tail', ONE, ONE / 7, Timestamp(3))
    lots.inherit_lots('src', 'fork', Timestamp(0))
    lots.spend('src', A_ETH, FVal('2.5'), Timestamp(4))
    restored: BucketLots[str] = BucketLots(settings)
    restored.restore_state(*lots.serialize_state())
    for ledger in (lots, restored):
        assert ledger.amount_remaining('src') == FVal('1.5')
        assert ledger.basis_remaining('src') == FVal('0.5') * (ONE / 3) + ONE / 7
        ledger.transfer('fork', 'dst', A_ETH, FVal(2))
        assert ledger.amount_remaining('fork') == FVal(2)
        assert ledger.basis_remaining('fork') == ONE / 3 + ONE / 7
        assert ledger.amount_remaining('src') == FVal('1.5')
        ledger.transfer('src', 'dst', A_ETH, FVal('1.5'))
        assert ledger.basis_remaining('src') == ledger.amount_remaining('src') == ZERO


def test_unscaled_transfer_preserves_exact_remainder() -> None:
    """A remainder wider than the working precision must survive an unscaled transfer."""
    lots = BucketLots[str](DBSettings(cost_basis_method=CostBasisMethod.FIFO))
    with localcontext(prec=8):
        lots.obtain('src', 'partial', amount := FVal('1.79999999'), ONE, Timestamp(1))
        lots.transfer('src', 'dst', A_ETH, amount)
        result = lots.spend('dst', A_ETH, amount, Timestamp(2))
        assert result.consumed[0].lot.amount == amount
        assert result.uncovered_amount == ZERO
        assert lots.amount_remaining('dst') == lots.basis_remaining('dst') == ZERO


def test_acb_restore_wide_singleton() -> None:
    """Restoring a partially consumed singleton must not reprice its remaining cost."""
    settings = DBSettings(cost_basis_method=CostBasisMethod.ACB)
    lots = BucketLots[str](settings)
    lots.obtain('pool', 'first', FVal('21.001'), FVal(1000), Timestamp(1))
    lots.extract('pool', A_ETH, FVal('21.001') / 21)
    restored = BucketLots[str](settings)
    restored.restore_state(*lots.serialize_state())
    assert restored.amount_remaining('pool') == lots.amount_remaining('pool')
    assert restored.basis_remaining('pool') == lots.basis_remaining('pool')
