from dataclasses import replace

import pytest

from rotkehlchen.accounting.cost_basis.lots import BasisSource, BucketLots
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_DAI, A_USDC
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.types import CostBasisMethod, Timestamp


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, 6),
    (CostBasisMethod.LIFO, 12),
])
@pytest.mark.parametrize('restore', [True, False])
@pytest.mark.parametrize('extra', [True, False])
@pytest.mark.parametrize('extract', [True, False])
def test_split_lot_order(
        method: CostBasisMethod,
        expected: int,
        restore: bool,
        extra: bool,
        extract: bool,
) -> None:
    """Removing a different acquisition must not reorder two slices of the same lot."""
    lots = BucketLots[str](settings := replace(DBSettings(), cost_basis_method=method))
    first, last = (0, 2) if method == CostBasisMethod.FIFO else (2, 0)
    if extra:
        lots.obtain('dst', 'unrelated', ONE, FVal(9), Timestamp(first + 1), order=first)

    lots.obtain(
        'src', 'shared', FVal(4), FVal(6), Timestamp(2), order=1,
        basis_source=BasisSource.PRICE_ORACLE,
    )
    lots.transfer('src', 'dst', A_DAI, FVal(2))
    lots.transfer('src', 'dst', A_DAI, FVal(2), destination_amount=ONE)
    lots.obtain('dst', 'other', FVal(3), FVal(7), Timestamp(last + 1), order=last)
    if extra:
        assert lots.spend('dst', A_USDC, ONE, Timestamp(4)).basis_removed == FVal(9)

    if restore:
        state = lots.serialize_state()
        lots = BucketLots[str](settings)
        lots.restore_state(*state)

    assert lots.amount_remaining('dst') == FVal(6)
    assert lots.basis_remaining('dst') == FVal(45)
    if extract:
        entry, = lots.extract('dst', A_USDC, ONE)
    else:
        entry, = lots.spend('dst', A_USDC, ONE, Timestamp(5)).consumed

    assert entry.lot.lot_id == 'shared'
    assert entry.lot.index == 1
    assert entry.lot.timestamp == Timestamp(2)
    assert entry.lot.basis_source == BasisSource.PRICE_ORACLE
    assert entry.basis_per_unit == FVal(expected)
    assert lots.basis_remaining('dst') == FVal(45 - expected)
    assert lots.spend('dst', A_USDC, FVal(5), Timestamp(6)).basis_removed == FVal(45 - expected)
    assert lots.amount_remaining('dst') == ZERO


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, 6),
    (CostBasisMethod.LIFO, 12),
])
def test_split_lot_after_checkpoint(method: CostBasisMethod, expected: int) -> None:
    """Restore an earlier slice before moving another part of the same acquisition."""
    lots = BucketLots[str](settings := replace(DBSettings(), cost_basis_method=method))
    lots.obtain('src', 'original', FVal(4), FVal(6), Timestamp(1))
    lots.transfer('src', 'dst', A_DAI, FVal(2))
    state = lots.serialize_state()
    lots = BucketLots[str](settings)
    lots.restore_state(*state)
    lots.transfer('src', 'dst', A_DAI, FVal(2), destination_amount=ONE)
    assert lots.spend('dst', A_USDC, ONE, Timestamp(2)).basis_removed == FVal(expected)


@pytest.mark.parametrize('source', [None, BasisSource.PRICE_ORACLE])
def test_old_checkpoint_with_single_slice(source: BasisSource | None) -> None:
    """Both old encodings of the acquisition remain readable."""
    lots = BucketLots[str](DBSettings())
    row: list[str | int] = ['first', 1, 0, '2', '1', '3']
    if source is not None:
        row.append(source.value)

    lots.restore_state(1, [('dst', {'lots': [row], 'acb': None})])
    result = lots.spend('dst', A_DAI, ONE, Timestamp(2))
    assert result.basis_removed == FVal(3)
    assert result.consumed[0].lot.basis_source == source


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, 6),
    (CostBasisMethod.LIFO, 12),
])
def test_split_lot_whole_transfer(method: CostBasisMethod, expected: int) -> None:
    """A transfer through another bucket must preserve precedence within the batch."""
    lots = BucketLots[str](settings := replace(DBSettings(), cost_basis_method=method))
    lots.obtain('src', 'shared', FVal(4), FVal(6), Timestamp(1))
    lots.transfer('src', 'middle', A_DAI, FVal(2))
    lots.transfer('src', 'middle', A_DAI, FVal(2), destination_amount=ONE)
    lots.transfer('middle', 'dst', A_USDC, FVal(3))
    restored = BucketLots[str](settings)
    restored.restore_state(*lots.serialize_state())
    assert restored.spend('dst', A_USDC, ONE, Timestamp(2)).basis_removed == FVal(expected)


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.LIFO])
def test_split_lot_old_checkpoint(method: CostBasisMethod) -> None:
    """A legacy checkpoint has no recoverable order for two tied slices."""
    lots = BucketLots[str](replace(DBSettings(), cost_basis_method=method))
    lots.obtain('existing', 'old', ONE, FVal(7), Timestamp(1))
    with pytest.raises(DeserializationError, match='ambiguous lot order'):
        lots.restore_state(1, [('dst', {
            'lots': [['same', 1, 0, '2', '2', '6'], ['same', 1, 0, '1', '1', '12']],
            'acb': None,
        })])
    assert lots.basis_remaining('existing') == FVal(7)
    assert lots.has_bucket('dst') is False


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, 6),
    (CostBasisMethod.LIFO, 12),
])
@pytest.mark.parametrize('restore', [True, False])
@pytest.mark.parametrize('extra', [True, False])
def test_split_obtain_order(
        method: CostBasisMethod,
        expected: int,
        restore: bool,
        extra: bool,
) -> None:
    """Pool allocations reinsert each inherited slice directly with its original index."""
    lots = BucketLots[str](settings := replace(DBSettings(), cost_basis_method=method))
    first, last = (0, 2) if method == CostBasisMethod.FIFO else (2, 0)
    if extra:
        lots.obtain('dst', 'unrelated', ONE, FVal(9), Timestamp(first + 1), order=first)

    lots.obtain('dst', 'shared', FVal(2), FVal(6), Timestamp(2), order=1)
    lots.obtain('dst', 'shared', ONE, FVal(12), Timestamp(2), order=1)
    lots.obtain('dst', 'other', FVal(3), FVal(7), Timestamp(last + 1), order=last)
    if extra:
        assert lots.spend('dst', A_USDC, ONE, Timestamp(4)).basis_removed == FVal(9)

    if restore:
        state = lots.serialize_state()
        lots = BucketLots[str](settings)
        lots.restore_state(*state)

    assert lots.spend('dst', A_USDC, ONE, Timestamp(5)).basis_removed == FVal(expected)
    assert lots.basis_remaining('dst') == FVal(45 - expected)


@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, 6),
    (CostBasisMethod.LIFO, 12),
])
def test_split_lot_fork_merge(method: CostBasisMethod, expected: int) -> None:
    """A fork into an existing bucket must keep the parent's precedence for tied slices."""
    lots = BucketLots[str](DBSettings(cost_basis_method=method))
    first, last = (0, 2) if method == CostBasisMethod.FIFO else (2, 0)
    lots.obtain('src', 'shared', FVal(4), FVal(6), Timestamp(2), order=1)
    lots.obtain('parent', 'other', ONE, FVal(9), Timestamp(first + 1), order=first)
    lots.transfer('src', 'parent', A_DAI, FVal(2))
    lots.transfer('src', 'parent', A_DAI, FVal(2), destination_amount=ONE)
    lots.obtain('child', 'existing', ONE, FVal(7), Timestamp(last + 1), order=last)

    assert lots.inherit_lots('parent', 'child', Timestamp(0))
    for bucket in ('parent', 'child'):
        assert lots.spend(bucket, A_USDC, ONE, Timestamp(4)).basis_removed == FVal(9)
        assert lots.spend(bucket, A_USDC, ONE, Timestamp(5)).basis_removed == FVal(expected)
