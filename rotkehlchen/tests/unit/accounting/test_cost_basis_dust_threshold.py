"""Unit tests for the `negative_balance_dust_threshold` guard across cost-basis paths."""
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.accounting.cost_basis.base import (
    AssetAcquisitionEvent,
    AverageCostBasisMethod,
    CostBasisCalculator,
    FIFOCostBasisMethod,
    HIFOCostBasisMethod,
    LIFOCostBasisMethod,
)
from rotkehlchen.accounting.cost_basis.eth2 import Eth2StakingCostBasis, validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.matched_transfers import (
    AssetMovementMatches,
    MatchedTransferState,
    _build_validated_match,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_MKR, A_USD, A_WETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import (
    DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
    DBSettings,
    ModifiableDBSettings,
)
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_KRAKEN
from rotkehlchen.tasks.cost_basis import _CostBasisPass, process_cost_basis
from rotkehlchen.tasks.events import SKY_ASSET, update_asset_movement_matched_event
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.accounting.types import MissingAcquisition
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler

BASE_TS: Final = 1_700_000_000
DUST_AMOUNT: Final = FVal('2e-76')


def _ts(offset_s: int) -> Timestamp:
    return Timestamp(BASE_TS + offset_s)


def _ts_ms(offset_s: int) -> TimestampMS:
    return TimestampMS((BASE_TS + offset_s) * 1000)


def _make_settings(
        *,
        threshold: FVal = DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
        method: CostBasisMethod = CostBasisMethod.FIFO,
        taxfree_after_period: int | None = None,
) -> DBSettings:
    return replace(
        DBSettings(),
        cost_basis_method=method,
        taxfree_after_period=taxfree_after_period,
        negative_balance_dust_threshold=threshold,
    )


@pytest.mark.parametrize(
    'method_cls',
    [FIFOCostBasisMethod, LIFOCostBasisMethod, HIFOCostBasisMethod, AverageCostBasisMethod],
)
def test_calculate_spend_cost_basis_dust_shortfall_guarded(
        method_cls: type[
            FIFOCostBasisMethod
            | LIFOCostBasisMethod
            | HIFOCostBasisMethod
            | AverageCostBasisMethod
        ],
) -> None:
    """Dust shortfalls (<= threshold) clamp cleanly without MissingAcquisition or PnL drift."""
    manager = method_cls()
    manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('1'),
        timestamp=_ts(1),
        rate=Price(FVal('1000')),
        index=0,
    ))
    missing: list[MissingAcquisition] = []
    settings = _make_settings(threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD)
    spend_amount = FVal('1') + DUST_AMOUNT

    info = manager.calculate_spend_cost_basis(
        spending_amount=spend_amount,
        spending_asset=A_ETH,
        timestamp=_ts(2),
        missing_acquisitions=missing,
        used_acquisitions=[],
        settings=settings,
        timestamp_to_date=str,
    )

    assert missing == []
    assert info.is_complete is True
    assert info.taxable_amount == spend_amount
    assert info.taxable_bought_cost == FVal('1000')
    assert info.taxfree_bought_cost == ZERO
    assert len(manager) == 0


@pytest.mark.parametrize(
    'method_cls',
    [FIFOCostBasisMethod, AverageCostBasisMethod],
)
def test_calculate_spend_cost_basis_taxfree_lot_dust_shortfall_stays_taxfree(
        method_cls: type[FIFOCostBasisMethod | AverageCostBasisMethod],
) -> None:
    """A dust shortfall on an entirely tax-free disposal does not leak into taxable_amount."""
    manager = method_cls()
    manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('1'),
        timestamp=_ts(1),
        rate=Price(FVal('1000')),
        index=0,
    ))
    missing: list[MissingAcquisition] = []
    settings = _make_settings(
        threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
        taxfree_after_period=86400,
    )
    spend_amount = FVal('1') + DUST_AMOUNT

    info = manager.calculate_spend_cost_basis(
        spending_amount=spend_amount,
        spending_asset=A_ETH,
        timestamp=_ts(100_000),
        missing_acquisitions=missing,
        used_acquisitions=[],
        settings=settings,
        timestamp_to_date=str,
    )

    assert missing == []
    assert info.is_complete is True
    assert info.taxable_amount == ZERO
    assert info.taxable_bought_cost == ZERO
    assert info.taxfree_bought_cost == FVal('1000')


@pytest.mark.parametrize(
    'method_cls',
    [FIFOCostBasisMethod, AverageCostBasisMethod],
)
def test_calculate_spend_cost_basis_empty_bucket_dust_spend_no_div_zero(
        method_cls: type[FIFOCostBasisMethod | AverageCostBasisMethod],
) -> None:
    """An entire dust spend against an empty pool succeeds without MissingAcquisition/ZeroDiv."""
    manager = method_cls()
    missing: list[MissingAcquisition] = []
    settings = _make_settings(threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD)

    info = manager.calculate_spend_cost_basis(
        spending_amount=DUST_AMOUNT,
        spending_asset=A_ETH,
        timestamp=_ts(2),
        missing_acquisitions=missing,
        used_acquisitions=[],
        settings=settings,
        timestamp_to_date=str,
    )

    assert missing == []
    assert info.is_complete is True
    assert info.taxable_amount == DUST_AMOUNT
    assert info.taxable_bought_cost == ZERO
    assert info.taxfree_bought_cost == ZERO
    assert info.matched_acquisitions == []


@pytest.mark.parametrize(
    ('threshold', 'shortfall', 'expect_missing'),
    [
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, False),
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, FVal('1e-17'), True),
        (ZERO, DUST_AMOUNT, True),
        (FVal('1e-8'), FVal('1e-9'), False),
        (FVal('1e-8'), FVal('1e-6'), True),
    ],
)
@pytest.mark.parametrize(
    'method_cls',
    [FIFOCostBasisMethod, AverageCostBasisMethod],
)
def test_calculate_spend_cost_basis_threshold_boundaries(
        method_cls: type[FIFOCostBasisMethod | AverageCostBasisMethod],
        threshold: FVal,
        shortfall: FVal,
        expect_missing: bool,
) -> None:
    """Shortfalls obey threshold boundaries and ZERO disables clamping."""
    manager = method_cls()
    manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('1'),
        timestamp=_ts(1),
        rate=Price(FVal('1000')),
        index=0,
    ))
    missing: list[MissingAcquisition] = []
    settings = _make_settings(threshold=threshold)

    info = manager.calculate_spend_cost_basis(
        spending_amount=FVal('1') + shortfall,
        spending_asset=A_ETH,
        timestamp=_ts(2),
        missing_acquisitions=missing,
        used_acquisitions=[],
        settings=settings,
        timestamp_to_date=str,
    )

    if expect_missing:
        assert len(missing) == 1
        assert missing[0].missing_amount == shortfall
        assert info.is_complete is False
    else:
        assert missing == []
        assert info.is_complete is True


def test_acb_empty_bucket_zero_threshold_records_missing() -> None:
    """ACB empty-bucket fast path still records MissingAcquisition when threshold is ZERO."""
    manager = AverageCostBasisMethod()
    missing: list[MissingAcquisition] = []
    settings = _make_settings(threshold=ZERO)

    info = manager.calculate_spend_cost_basis(
        spending_amount=DUST_AMOUNT,
        spending_asset=A_ETH,
        timestamp=_ts(2),
        missing_acquisitions=missing,
        used_acquisitions=[],
        settings=settings,
        timestamp_to_date=str,
    )

    assert len(missing) == 1
    assert missing[0].missing_amount == DUST_AMOUNT
    assert info.is_complete is False


def test_cost_basis_calculator_transfer_basis_and_reduce_asset_amount_dust(
        database: DBHandler,
) -> None:
    """`transfer_basis` and `reduce_asset_amount` respect `negative_balance_dust_threshold`."""
    calc = CostBasisCalculator(database=database, msg_aggregator=database.msg_aggregator)

    # 1. Default threshold (1e-18): dust shortfall in transfer_basis is ignored
    calc.reset(_make_settings(threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD))
    calc.get_events(A_DAI).acquisitions_manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('10'),
        timestamp=_ts(1),
        rate=Price(FVal('1')),
        index=0,
    ))
    transferred = calc.transfer_basis(
        out_asset=A_DAI,
        in_asset=A_ETH,
        out_amount=FVal('10') + DUST_AMOUNT,
        in_amount=FVal('1'),
        timestamp=_ts(2),
    )
    assert calc.missing_acquisitions == []
    assert transferred > ZERO

    # 2. Empty source bucket with entire out_amount as dust: no MissingAcquisition, no ZeroDiv
    transferred_empty = calc.transfer_basis(
        out_asset=A_DAI,
        in_asset=A_ETH,
        out_amount=DUST_AMOUNT,
        in_amount=DUST_AMOUNT,
        timestamp=_ts(3),
    )
    assert calc.missing_acquisitions == []
    assert transferred_empty == ZERO

    # 3. Threshold == ZERO disables guard in transfer_basis
    calc.reset(_make_settings(threshold=ZERO))
    calc.get_events(A_DAI).acquisitions_manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('10'),
        timestamp=_ts(1),
        rate=Price(FVal('1')),
        index=0,
    ))
    calc.transfer_basis(
        out_asset=A_DAI,
        in_asset=A_ETH,
        out_amount=FVal('10') + DUST_AMOUNT,
        in_amount=FVal('1'),
        timestamp=_ts(2),
    )
    assert len(calc.missing_acquisitions) == 1
    assert calc.missing_acquisitions[0].missing_amount == DUST_AMOUNT

    # 4. reduce_asset_amount: raised threshold 1e-8 guards 1e-9, catches 1e-6, empty dust is True
    calc.reset(_make_settings(threshold=FVal('1e-8')))
    assert calc.reduce_asset_amount(
        originating_event_id=1,
        asset=A_ETH,
        amount=FVal('1e-9'),
        timestamp=_ts(1),
    ) is True
    assert calc.missing_acquisitions == []

    calc.get_events(A_ETH).acquisitions_manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('1'),
        timestamp=_ts(1),
        rate=Price(FVal('1000')),
        index=0,
    ))
    assert calc.reduce_asset_amount(
        originating_event_id=2,
        asset=A_ETH,
        amount=FVal('1') + FVal('1e-9'),
        timestamp=_ts(2),
    ) is True
    assert calc.missing_acquisitions == []

    calc.get_events(A_ETH).acquisitions_manager.add_in_event(AssetAcquisitionEvent(
        amount=FVal('1'),
        timestamp=_ts(3),
        rate=Price(FVal('1000')),
        index=1,
    ))
    assert calc.reduce_asset_amount(
        originating_event_id=3,
        asset=A_ETH,
        amount=FVal('1') + FVal('1e-6'),
        timestamp=_ts(4),
    ) is False
    assert len(calc.missing_acquisitions) == 1
    assert calc.missing_acquisitions[0].missing_amount == FVal('1e-6')


@pytest.mark.parametrize(
    ('threshold', 'shortfall', 'expect_recorded'),
    [
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, DUST_AMOUNT, False),
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, FVal('1e-17'), True),
        (ZERO, DUST_AMOUNT, True),
        (FVal('1e-8'), FVal('1e-9'), False),
        (FVal('1e-8'), FVal('1e-6'), True),
    ],
)
def test_record_missing_cost_basis_dust_shortfall_guard(
        threshold: FVal,
        shortfall: FVal,
        expect_recorded: bool,
) -> None:
    """`BucketLots.spend` reports exact uncovered amount and `record_missing_cost_basis` guards dust."""  # noqa: E501
    settings = _make_settings(threshold=threshold)
    lots = BucketLots[str](settings)
    lots.obtain(
        bucket='b1',
        lot_id='1',
        amount=FVal('1'),
        basis_per_unit=FVal('1000'),
        timestamp=_ts(1),
    )
    result = lots.spend(
        bucket='b1',
        asset=A_ETH,
        amount=FVal('1') + shortfall,
        timestamp=_ts(2),
    )
    assert result.uncovered_amount == shortfall

    spend_ev = HistoryEvent(
        group_identifier='g-spend',
        sequence_index=0,
        timestamp=_ts_ms(2),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('1') + shortfall,
    )
    spend_ev.identifier = 1
    host = MagicMock()
    host.settings = settings
    _CostBasisPass.record_missing_cost_basis(
        host,
        event=spend_ev,
        bucket=Bucket(location=LOCATION_KRAKEN, location_label=None, protocol=None, asset=A_ETH.identifier),  # noqa: E501
        requested_amount=spend_ev.amount,
        covered_amount=spend_ev.amount - result.uncovered_amount,
    )
    if expect_recorded:
        host.record_issue.assert_called_once()
    else:
        host.record_issue.assert_not_called()


@pytest.mark.accounting_update
@pytest.mark.parametrize(
    ('threshold', 'shortfall', 'expect_recorded'),
    [
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, DUST_AMOUNT, False),
        (ZERO, DUST_AMOUNT, True),
        (FVal('1e-8'), FVal('1e-9'), False),
        (FVal('1e-8'), FVal('1e-6'), True),
    ],
)
def test_matched_transfer_out_dust_shortfall_guard(
        threshold: FVal,
        shortfall: FVal,
        expect_recorded: bool,
) -> None:
    """`MatchedTransferState.apply_out` skips `record_missing_cost_basis` for dust shortfalls."""
    out_ev = AssetMovement(
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=_ts_ms(2),
        asset=A_ETH,
        amount=FVal('1') + shortfall,
        unique_id='wd-1',
    )
    out_ev.identifier = 10
    in_ev = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(3),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('1') + shortfall,
    )
    in_ev.identifier = 11

    match = _build_validated_match(
        component=[10, 11],
        endpoints={10: out_ev, 11: in_ev},
        treat_eth2_as_eth=False,
        collection_cache={},
    )
    assert match is not None
    matches = AssetMovementMatches(by_event_id={10: match, 11: match}, unique=(match,))

    settings = _make_settings(threshold=threshold)
    host = MagicMock()
    host.settings = settings
    host.lots = BucketLots[Bucket](settings)
    host.blocked_buckets = set()
    host.record_missing_cost_basis = partial(_CostBasisPass.record_missing_cost_basis, host)
    source_bucket = match.endpoint_buckets[10]
    host.lots.obtain(
        bucket=source_bucket,
        lot_id='1',
        amount=FVal('1'),
        basis_per_unit=FVal('1000'),
        timestamp=_ts(1),
    )

    state = MatchedTransferState(host=host, matches=matches)
    state.index_events([out_ev, in_ev])
    state.apply_out(
        event=out_ev,
        source=source_bucket,
        match=match,
        timestamp=_ts(2),
        is_stale=True,
        rule=None,
        treat_eth2_as_eth=False,
    )

    if expect_recorded:
        host.record_issue.assert_called_once()
    else:
        host.record_issue.assert_not_called()


@pytest.mark.accounting_update
@pytest.mark.parametrize(
    ('threshold', 'shortfall', 'expect_recorded'),
    [
        (DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD, DUST_AMOUNT, False),
        (ZERO, DUST_AMOUNT, True),
        (FVal('1e-8'), FVal('1e-9'), False),
        (FVal('1e-8'), FVal('1e-6'), True),
    ],
)
def test_eth2_principal_withdrawal_slashed_exit_dust_shortfall_guard(
        threshold: FVal,
        shortfall: FVal,
        expect_recorded: bool,
) -> None:
    """`Eth2StakingCostBasis` skips `record_missing_cost_basis` for dust shortfalls on slashed exits."""  # noqa: E501
    validator_index = 42
    validator_bucket = validator_eth2_bucket(validator_index)
    wallet_bucket = Bucket(
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=None,
        asset=A_ETH.identifier,
    )
    settings = _make_settings(threshold=threshold)
    lots = BucketLots[Bucket](settings)
    # Deposit slightly less than 32 ETH (short by `shortfall`) before a slashed 31 ETH exit.
    lots.obtain(
        bucket=validator_bucket,
        lot_id='1',
        amount=FVal('32') - shortfall,
        basis_per_unit=FVal('2000'),
        timestamp=_ts(1),
    )

    host = MagicMock()
    host.settings = settings
    host.lots = lots
    host.blocked_buckets = set()
    host.record_missing_cost_basis = partial(_CostBasisPass.record_missing_cost_basis, host)
    host.next_lot_order.return_value = None
    host.get_price.return_value = Price(FVal('2000'))
    host.compute_spend_pnl.return_value = (FVal('2000'), ZERO, ZERO)

    def _move_lots(
            event: EthWithdrawalEvent,
            source: Bucket,
            destination: Bucket,
            move_amount: FVal,
            dest_amount: FVal,
            received: EthWithdrawalEvent,
            is_stale: bool = False,
            issue_bucket: Bucket | None = None,
    ) -> tuple[list, list[str], FVal]:
        del received, is_stale, issue_bucket
        moved = lots.transfer(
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

    host.move_lots.side_effect = _move_lots

    eth2 = Eth2StakingCostBasis(
        host=host,
        validator_types={validator_index: ValidatorType.DISTRIBUTING},
    )
    withdrawal = EthWithdrawalEvent(
        validator_index=validator_index,
        timestamp=_ts_ms(2),
        amount=FVal('31'),
        withdrawal_address=TEST_ADDR1,
        is_exit=True,
    )
    withdrawal.identifier = 20

    eth2.apply_withdrawal(
        event=withdrawal,
        wallet_bucket=wallet_bucket,
        timestamp=_ts(2),
        is_stale=True,
        rule=None,
    )

    if expect_recorded:
        host.record_issue.assert_called_once()
    else:
        host.record_issue.assert_not_called()


def _mock_price_historian(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
    del to_asset, timestamp
    if from_asset in (A_ETH, A_WETH):
        return Price(FVal('2000'))
    if from_asset == A_MKR:
        return Price(FVal('2400'))
    if from_asset == SKY_ASSET:
        return Price(FVal('0.1'))
    if from_asset in (A_DAI, A_USD):
        return Price(FVal('1'))
    raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=A_USD, time=_ts(1))


@pytest.mark.accounting_update
def test_process_cost_basis_dust_disposal_and_threshold_reprocessing(
        database: DBHandler,
) -> None:
    """Full `process_cost_basis` guards dust shortfalls on disposals, swaps, and matched transfers,
    respects `negative_balance_dust_threshold=0`, and auto-resolves issues when raised."""
    dbevents = DBHistoryEvents(database)
    db_rules = DBAccountingRules(database)
    db_rules.add_accounting_rule(
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_cost_basis_pnl=True,
            count_entire_amount_spend=False,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
        links={},
        event_ids=None,
    )

    # Buy 1 ETH on Kraken, then swap 1 + 2e-76 ETH -> 2000 USD (Kraken-style precision dust).
    buy_ev = HistoryEvent(
        group_identifier='buy-1',
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('1'),
    )
    swap_out = HistoryEvent(
        group_identifier='swap-1',
        sequence_index=0,
        timestamp=_ts_ms(2),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('1') + DUST_AMOUNT,
    )
    swap_in = HistoryEvent(
        group_identifier='swap-1',
        sequence_index=1,
        timestamp=_ts_ms(2),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USD,
        amount=FVal('2000'),
    )
    # Also add a pure dust disposal on an empty bucket (no prior acquisition at all).
    empty_dust_spend = HistoryEvent(
        group_identifier='dust-spend',
        sequence_index=0,
        timestamp=_ts_ms(3),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_DAI,
        amount=DUST_AMOUNT,
    )
    # Matched transfer with a dust shortfall on OUT and a separate 1e-9 vs 1e-6 check.
    with database.user_write() as write_cursor:
        for ev in (buy_ev, swap_out, swap_in, empty_dust_spend):
            ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=ev)

    manager = DataIssuesManager(database)
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = _mock_price_historian

        # Default threshold (1e-18): no MISSING_COST_BASIS issues recorded and PnL is uncorrupted.
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert manager.list_issues(DataIssueFilters(
            kind=IssueKind.MISSING_COST_BASIS,
            state=IssueState.OPEN,
        )) == []
        with database.conn.read_ctx() as cursor:
            swap_row = cursor.execute(
                'SELECT proceeds, basis_removed, realized_pnl, taxfree_pnl '
                'FROM event_cost_basis WHERE event_identifier = ?',
                (swap_out.identifier,),
            ).fetchone()
        assert swap_row == ('2000', '2000', '0', '0')

        # Setting threshold = 0 disables guard -> both 2e-76 shortfalls record MISSING_COST_BASIS.
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor=write_cursor,
                settings=ModifiableDBSettings(negative_balance_dust_threshold=ZERO),
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        open_issues = manager.list_issues(DataIssueFilters(
            kind=IssueKind.MISSING_COST_BASIS,
            state=IssueState.OPEN,
        ))
        assert {issue.event_identifier for issue in open_issues} == {
            swap_out.identifier,
            empty_dust_spend.identifier,
        }

        # Restoring default threshold marks cost basis stale and auto-resolves both open issues.
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor=write_cursor,
                settings=ModifiableDBSettings(
                    negative_balance_dust_threshold=DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
                ),
            )
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert manager.list_issues(DataIssueFilters(
            kind=IssueKind.MISSING_COST_BASIS,
            state=IssueState.OPEN,
        )) == []


@pytest.mark.accounting_update
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_process_cost_basis_raised_threshold_and_matched_transfer_dust(
        database: DBHandler,
) -> None:
    """Raising threshold to 1e-8 guards 1e-9 shortfalls while catching 1e-6, including matched transfers."""  # noqa: E501
    dbevents = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        # Bucket 1: matched transfer with 1e-9 shortfall (guarded under 1e-8).
        src_receive = HistoryEvent(
            group_identifier='src-recv',
            sequence_index=0,
            timestamp=_ts_ms(1),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1'),
        )
        withdrawal = AssetMovement(
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=_ts_ms(2),
            asset=A_ETH,
            amount=FVal('1') + FVal('1e-9'),
            unique_id='wd-dust-1',
        )
        wallet_receive = EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=_ts_ms(3),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1') + FVal('1e-9'),
        )
        # Bucket 2: disposal with 1e-6 shortfall (caught under 1e-8).
        addr2_recv = EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=_ts_ms(4),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR2,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1'),
        )
        addr2_spend = EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=_ts_ms(5),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR2,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('1') + FVal('1e-6'),
        )
        for ev in (src_receive, withdrawal, wallet_receive, addr2_recv, addr2_spend):
            ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=ev)

    update_asset_movement_matched_event(
        events_db=dbevents,
        asset_movement=withdrawal,
        fee_event=None,
        matched_event=wallet_receive,
        is_deposit=False,
    )
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor=write_cursor,
            settings=ModifiableDBSettings(negative_balance_dust_threshold=FVal('1e-8')),
        )

    manager = DataIssuesManager(database)
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = _mock_price_historian
        assert process_cost_basis(database, database.msg_aggregator) is True

    open_issues = manager.list_issues(DataIssueFilters(
        kind=IssueKind.MISSING_COST_BASIS,
        state=IssueState.OPEN,
    ))
    assert len(open_issues) == 1
    assert open_issues[0].event_identifier == addr2_spend.identifier
    assert open_issues[0].payload['uncovered_amount'] == str(FVal('1e-6'))

    # Verify destination lot quantity is conserved with zero-basis remainder and no issue.
    with database.conn.read_ctx() as cursor:
        row = cursor.execute(
            'SELECT lot_created_id FROM event_cost_basis WHERE event_identifier = ?',
            (wallet_receive.identifier,),
        ).fetchone()
    assert row is not None
    assert row[0] == f'{src_receive.identifier},{wallet_receive.identifier}'


@pytest.mark.accounting_update
def test_process_cost_basis_basis_transfer_dust_shortfall(
        database: DBHandler,
) -> None:
    """`BASIS_TRANSFER` with a dust shortfall guards `MISSING_COST_BASIS` and conserves dest lots."""  # noqa: E501
    dbevents = DBHistoryEvents(database)
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False,
            count_cost_basis_pnl=False,
            count_entire_amount_spend=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        ),
        links={},
        event_ids=None,
    )
    tx_ref = make_evm_tx_hash()
    recv_eth = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('1'),
    )
    bt_out = EvmEvent(
        tx_ref=tx_ref,
        sequence_index=0,
        timestamp=_ts_ms(2),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_ETH,
        amount=FVal('1') + DUST_AMOUNT,
    )
    bt_in = EvmEvent(
        tx_ref=tx_ref,
        sequence_index=1,
        timestamp=_ts_ms(2),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=A_WETH,
        amount=FVal('1') + DUST_AMOUNT,
    )
    with database.user_write() as write_cursor:
        for ev in (recv_eth, bt_out, bt_in):
            ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=ev)

    manager = DataIssuesManager(database)
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = _mock_price_historian
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert manager.list_issues(DataIssueFilters(
        kind=IssueKind.MISSING_COST_BASIS,
        state=IssueState.OPEN,
    )) == []
    with database.conn.read_ctx() as cursor:
        row = cursor.execute(
            'SELECT lot_created_id FROM event_cost_basis WHERE event_identifier = ?',
            (bt_in.identifier,),
        ).fetchone()
    assert row is not None
    assert row[0] == f'{recv_eth.identifier},{bt_in.identifier}'


@pytest.mark.accounting_update
def test_process_cost_basis_scaled_basis_transfer_dust_conserves_lots_for_full_spend(
        database: DBHandler,
) -> None:
    """Scaled `BASIS_TRANSFER` (ratio=24000) with a 1e-18 dust shortfall conserves full dest
    quantity so a subsequent full spend emits zero `MISSING_COST_BASIS` issues."""
    dbevents = DBHistoryEvents(database)
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False,
            count_cost_basis_pnl=False,
            count_entire_amount_spend=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        ),
        links={},
        event_ids=None,
    )
    tx_ref = make_evm_tx_hash()
    recv_mkr = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(1),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_MKR,
        amount=FVal('1') - DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD,
    )
    bt_out = EvmEvent(
        tx_ref=tx_ref,
        sequence_index=0,
        timestamp=_ts_ms(2),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_MKR,
        amount=FVal('1'),
    )
    bt_in = EvmEvent(
        tx_ref=tx_ref,
        sequence_index=1,
        timestamp=_ts_ms(2),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=SKY_ASSET,
        amount=FVal('24000'),
    )
    spend_sky = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=_ts_ms(3),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=SKY_ASSET,
        amount=FVal('24000'),
    )
    with database.user_write() as write_cursor:
        for ev in (recv_mkr, bt_out, bt_in, spend_sky):
            ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=ev)

    manager = DataIssuesManager(database)
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = _mock_price_historian
        assert process_cost_basis(database, database.msg_aggregator) is True

    assert manager.list_issues(DataIssueFilters(
        kind=IssueKind.MISSING_COST_BASIS,
        state=IssueState.OPEN,
    )) == []
    with database.conn.read_ctx() as cursor:
        spend_row = cursor.execute(
            'SELECT basis_removed, post_spend_basis_remaining '
            'FROM event_cost_basis WHERE event_identifier = ?',
            (spend_sky.identifier,),
        ).fetchone()
    assert spend_row is not None
    expected_basis = (FVal('1') - DEFAULT_NEGATIVE_BALANCE_DUST_THRESHOLD) * FVal('2400')
    assert FVal(spend_row[0]) == expected_basis
    assert FVal(spend_row[1]) == ZERO
