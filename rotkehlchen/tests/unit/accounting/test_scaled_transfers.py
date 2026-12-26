from dataclasses import replace
from decimal import localcontext
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.accounting.cost_basis.lots import BasisSource, BucketLots, scale_transferred_lots
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_DAI, A_USDC
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.cost_basis import _CostBasisPass
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.types import CostBasisMethod, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('quantity', ['1', '5'])
@pytest.mark.parametrize('sources', [('3',), ('1', '1', '1')])
def test_scaled_transfer_full_spend(
        method: CostBasisMethod,
        quantity: str,
        sources: tuple[str, ...],
) -> None:
    """A full conversion followed by a full spend has no excess or uncovered quantity."""
    lots = BucketLots[str](settings := replace(DBSettings(), cost_basis_method=method))
    for idx, amount in enumerate(sources, start=1):
        lots.obtain(
            'src', str(idx), FVal(amount), FVal(2), Timestamp(idx),
            basis_source=BasisSource.PRICE_ORACLE,
        )

    moved = lots.transfer(
        'src', 'dst', A_DAI, FVal(3), destination_amount=(target := FVal(quantity)),
    )
    assert sum((entry.amount for entry in moved), start=ZERO) == FVal(3)
    assert lots.amount_remaining('src') == ZERO
    restored = BucketLots[str](settings)
    restored.restore_state(*lots.serialize_state())
    for ledger in (lots, restored):
        assert ledger.amount_remaining('dst') == target
        result = ledger.spend('dst', A_USDC, target, Timestamp(4))
        assert result.uncovered_amount == ZERO
        assert ledger.amount_remaining('dst') == ledger.basis_remaining('dst') == ZERO
        assert sum((entry.amount for entry in result.consumed), start=ZERO) == target
        assert sorted((e.lot.lot_id, e.lot.timestamp) for e in result.consumed) == [
            (str(i), Timestamp(i)) for i in range(1, len(sources) + 1)
        ]
        assert all(e.lot.basis_source == BasisSource.PRICE_ORACLE for e in result.consumed)
        assert abs(result.basis_removed - FVal(6)) < FVal('1e-70')


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_scaled_transfer_partial_coverage(method: CostBasisMethod) -> None:
    """A two-thirds funded transfer must not turn a genuine shortfall into covered units."""
    lots = BucketLots[str](replace(DBSettings(), cost_basis_method=method))
    lots.obtain('src', 'one', FVal(2), FVal(3), Timestamp(1))
    lots.transfer('src', 'dst', A_DAI, FVal(3), destination_amount=FVal(6))
    assert lots.amount_remaining('dst') == FVal(4)
    result = lots.spend('dst', A_USDC, FVal(6), Timestamp(2))
    assert result.uncovered_amount == FVal(2)
    assert result.basis_removed == FVal(6)


def test_scaled_transfer_keeps_small_lot() -> None:
    """Rounding the last slice must leave a positive lot with its original cost."""
    lots = BucketLots[str](DBSettings())
    lots.obtain('src', 'large', FVal(3) - FVal('1e-6'), FVal(2), Timestamp(1))
    lots.obtain('src', 'small', FVal('1e-6'), FVal('1e6'), Timestamp(2))
    with localcontext(prec=6):
        lots.transfer('src', 'dst', A_DAI, FVal(3), destination_amount=ONE)
        assert lots.amount_remaining('dst') == ONE
        result = lots.spend('dst', A_USDC, ONE, Timestamp(3))
        assert [x.lot.lot_id for x in result.consumed] == ['large', 'small']
        assert result.consumed[-1].amount > ZERO
        assert result.consumed[-1].amount * result.consumed[-1].basis_per_unit == ONE
        assert lots.amount_remaining('dst') == ZERO


@pytest.mark.accounting_update
@pytest.mark.parametrize('held', [0, 1, 2, 3])
def test_scaled_transfer_materialization(database: DBHandler, held: int) -> None:
    """Only the unfunded part receives zero basis, with the shortfall in source units."""
    state = _CostBasisPass(
        settings=DBSettings(),
        rules=CostBasisRules(database),
        from_ts=None,
        stored_basis={},
    )
    source = Bucket(LOCATION_ETHEREUM, None, None, A_DAI.identifier)
    destination = Bucket(LOCATION_ETHEREUM, None, None, A_USDC.identifier)
    if held:
        state.lots.obtain(source, '1', FVal(held), FVal(2), Timestamp(1))

    spend = make_evm_event(Timestamp(2), HistoryEventType.SPEND, '3', asset=A_DAI)
    receive = make_evm_event(
        Timestamp(2), HistoryEventType.RECEIVE, '5', asset=A_USDC,
        tx_ref=spend.tx_ref, sequence_index=1,
    )
    spend.identifier, receive.identifier = 2, 3
    moved, ids, basis = state.move_lots(
        event=spend,
        source=source,
        destination=destination,
        move_amount=spend.amount,
        dest_amount=receive.amount,
        received=receive,
        is_stale=True,
    )
    assert sum((entry.amount for entry in moved), start=ZERO) == FVal(held)
    assert basis == FVal(2 * held)
    assert state.lots.amount_remaining(destination) == receive.amount
    result = state.lots.spend(destination, A_USDC, receive.amount, Timestamp(3))
    assert result.uncovered_amount == state.lots.amount_remaining(destination) == ZERO
    assert abs(result.basis_removed - basis) < FVal('1e-70')
    assert [entry.lot.lot_id for entry in result.consumed] == ids
    if held == 3:
        assert ids == ['1']
        assert state.pending_issues == []
    else:
        assert ids == (['1', '3'] if held else ['3'])
        missing = result.consumed[-1]
        assert missing.lot.timestamp == Timestamp(2)
        assert missing.lot.basis_source == BasisSource.ZERO_COST
        assert missing.basis_per_unit == ZERO
        assert abs(missing.amount * 3 - FVal(5 * (3 - held))) < FVal('1e-70')
        issue, = state.pending_issues
        assert issue.kind == IssueKind.MISSING_COST_BASIS
        assert issue.bucket == source
        assert issue.payload.get('uncovered_amount') == str(3 - held)


def test_scaled_transfer_preserves_equal_hifo_rates() -> None:
    """Rounding must not move a newer equal-cost lot ahead of a tax-free one."""
    lots = BucketLots[str](replace(
        DBSettings(), cost_basis_method=CostBasisMethod.HIFO, taxfree_after_period=4,
    ))
    lots.obtain('src', 'older', FVal(2), FVal(2), Timestamp(1))
    lots.obtain('src', 'newer', ONE, FVal(2), Timestamp(2))
    lots.transfer('src', 'dst', A_DAI, FVal(3), destination_amount=ONE)

    result = lots.spend('dst', A_USDC, FVal('0.5'), Timestamp(6))
    entry, = result.consumed
    assert entry.lot.lot_id == 'older'
    assert entry.taxable is False
    assert result.basis_removed == FVal(3)


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.LIFO])
@pytest.mark.parametrize('count', [9, 10])
def test_scaled_transfer_tiny_source_lots(method: CostBasisMethod, count: int) -> None:
    """A missing slice must be independent of the order in which the source lots are added."""
    lots = BucketLots[str](DBSettings(cost_basis_method=method))
    lots.obtain('src', 'large', ONE, ONE, Timestamp(1))
    for idx in range(count):
        lots.obtain('src', str(idx), FVal('1e-78'), ONE, Timestamp(idx + 2))

    moved = lots.extract('src', A_DAI, total := ONE + FVal('1e-77'))
    converted, missing = scale_transferred_lots(moved, total, FVal(9))
    assert missing == (ZERO if count == 10 else FVal('1e-77'))
    lots.deposit_lots('dst', converted)
    result = lots.spend('dst', A_USDC, FVal(9), Timestamp(12))
    assert result.uncovered_amount == missing
    assert len(result.consumed) == 1 + count


def test_spend_tiny_source_lots() -> None:
    """An exact fill must not be flagged as missing cost basis after a one-to-one move."""
    lots = BucketLots[str](DBSettings(cost_basis_method=CostBasisMethod.FIFO))
    lots.obtain('src', 'large', ONE, ONE, Timestamp(1))
    for idx in range(10):
        lots.obtain('src', str(idx), FVal('1e-78'), ONE, Timestamp(idx + 2))

    lots.transfer('src', 'dst', A_DAI, total := ONE + FVal('1e-77'))
    result = lots.spend('dst', A_USDC, total, Timestamp(12))
    assert len(result.consumed) == 11
    assert result.uncovered_amount == ZERO


def test_unscaled_transfer_with_wide_exponent_gap() -> None:
    """A remainder wider than twice the active precision can still be partially covered."""
    lots = BucketLots[str](DBSettings(cost_basis_method=CostBasisMethod.FIFO))
    lots.obtain('src', 'large', ONE, ONE, Timestamp(1))
    lots.obtain('src', 'small', FVal('1e-20'), ONE, Timestamp(2))
    with localcontext(prec=8):
        moved = lots.extract('src', A_DAI, total := FVal('1.00000000000000000002'))
        converted, missing = scale_transferred_lots(moved, total, total)
        assert converted == moved
        assert missing == FVal('1e-20')
