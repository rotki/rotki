"""Realized PnL and inventory where legacy accounting missed or mispaired a leg."""
import json
from itertools import groupby
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.pnl import query_realized_pnl
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_3CRV, A_DAI, A_ETH, A_KSM, A_USD, A_YV1_3CRV
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.unit.accounting.parity.harness import (
    TAXFREE_DISABLED,
    _load_cost_basis_rows,
    _pnl_filter,
    evm_event,
    history_event,
    ts,
    ts_ms,
)
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Price

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import Timestamp

pytestmark = [
    pytest.mark.accounting_update,
    pytest.mark.parametrize('incremental', [False, True], ids=['clean', 'incremental']),
]


def _process(
        database: DBHandler,
        events: list[HistoryBaseEntry],
        prices: dict[tuple[Asset, Timestamp], int],
        incremental: bool,
        method: CostBasisMethod = CostBasisMethod.FIFO,
) -> list[dict[str, Any]]:
    """Process all events at once or append one timestamp at a time, resuming from checkpoints."""
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            cost_basis_method=method,
            taxfree_after_period=TAXFREE_DISABLED,
            include_crypto2crypto=True,
        ))

    rules = DBAccountingRules(database)
    for event_type, subtype, treatment, taxable in (
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, None, False),
        (HistoryEventType.SPEND, HistoryEventSubType.NONE, None, True),
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, TxAccountingTreatment.SWAP, True),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE,
         TxAccountingTreatment.BASIS_TRANSFER, False),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
         TxAccountingTreatment.BASIS_TRANSFER, False),
        (HistoryEventType.STAKING, HistoryEventSubType.REWARD, None, True),
        (HistoryEventType.STAKING, HistoryEventSubType.FEE, None, True),
    ):
        rules.add_accounting_rule(
            event_type=event_type, event_subtype=subtype, counterparty=None, links={},
            rule=BaseEventSettings(
                taxable=taxable, count_cost_basis_pnl=True, count_entire_amount_spend=False,
                accounting_treatment=treatment,
            ),
        )

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        assert to_asset == A_USD
        return Price(FVal(prices[from_asset, timestamp]))

    with (
        patch.object(PriceHistorian, '__new__') as historian,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        historian.return_value.query_historical_price.side_effect = price
        writer = DBHistoryEvents(database)
        batches = groupby(events, key=lambda e: e.timestamp if incremental else None)
        for timestamp, batch in batches:
            with database.user_write() as cursor:
                for event in batch:
                    event.identifier = writer.add_history_event(cursor, event)
            assert process_historical_balances(
                database, database.msg_aggregator, from_ts=timestamp,
            )
            assert process_cost_basis(database, database.msg_aggregator)

    return _load_cost_basis_rows(database)


def _assert_pnl(database: DBHandler, at: int, expected: FVal) -> None:
    report = query_realized_pnl(database, _pnl_filter(ts(at), ts(at)), group_by=None)
    assert not report['stale']
    assert report['num_unpriced_events'] == 0
    assert FVal(report['total_realized_pnl']) == expected
    assert FVal(report['total_taxfree_pnl']) == ZERO


def _inventory(database: DBHandler, before_sale: bool = False) -> list[tuple[str, FVal, FVal]]:
    with database.conn.read_ctx() as cursor:
        state = json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints WHERE timestamp <= ? '
            'ORDER BY timestamp DESC LIMIT 1', (ts_ms(3 if before_sale else 4),),
        ).fetchone()[0])
        lots: BucketLots[Bucket] = BucketLots(database.get_settings(cursor))
    lots.restore_state(state['next_order'], [(Bucket(*b), s) for b, s in state['buckets']])
    return [
        (bucket.asset, lots.amount_remaining(bucket), lots.basis_remaining(bucket))
        for bucket in lots.buckets() if lots.amount_remaining(bucket) != ZERO
    ]


@pytest.mark.parametrize('complete', [True, False], ids=['complete', 'incomplete'])
def test_swap_skips_approval(database: DBHandler, incremental: bool, complete: bool) -> None:
    tx_ref = make_evm_tx_hash()
    events: list[HistoryBaseEntry] = [
        evm_event(1, 1, HistoryEventType.RECEIVE),
        evm_event(2, 1, HistoryEventType.TRADE, HistoryEventSubType.SPEND, tx_ref=tx_ref),
        evm_event(2, 99, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
                  asset=A_3CRV, tx_ref=tx_ref, sequence_index=1),
    ]
    if complete:
        events.extend([
            evm_event(2, 5, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
                      asset=A_DAI, tx_ref=tx_ref, sequence_index=2),
            evm_event(3, 5, HistoryEventType.SPEND, asset=A_DAI),
        ])
    rows = _process(database, events, {
        (A_ETH, ts(1)): 30, (A_ETH, ts(2)): 50, (A_DAI, ts(2)): 9, (A_DAI, ts(3)): 12,
    }, incremental)
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    receipts = [row['event_identifier'] for row in rows if row['direction'] == 'receive']
    if not complete:
        assert receipts == [events[0].identifier]
        assert [issue.event_identifier for issue in issues] == [events[1].identifier]
        assert issues[0].payload['missing_or_excluded_reason'] == 'missing_counterpart_leg'
        assert _inventory(database) == []
        return

    assert issues == []
    assert receipts == [events[0].identifier, events[3].identifier]
    assert _inventory(database, before_sale=True) == [(A_DAI.identifier, FVal(5), FVal(50))]
    assert FVal(rows[-1]['basis_removed']) == FVal(50)
    _assert_pnl(database, 2, FVal(20))
    _assert_pnl(database, 3, FVal(10))
    assert _inventory(database) == []


@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
], ids=['global', 'wallet'])
@pytest.mark.parametrize('with_approval', [False, True])
def test_swap_approval_preserves_bridged_lot(
        database: DBHandler,
        db_settings: dict[str, bool],
        incremental: bool,
        with_approval: bool,
) -> None:
    """An allowance between swap legs must leave both halves of a split lot unchanged."""
    events: list[HistoryBaseEntry] = [
        evm_event(0, 50, HistoryEventType.RECEIVE, asset=A_DAI),
        evm_event(1, 50, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
                  asset=A_DAI, tx_ref=(tx_ref := make_evm_tx_hash())),
    ]
    if with_approval:
        events.append(evm_event(
            1, FVal(2 ** 256 - 1) / 10 ** 18, HistoryEventType.INFORMATIONAL,
            HistoryEventSubType.APPROVE, asset=A_DAI, tx_ref=tx_ref, sequence_index=1,
        ))
    events.extend([
        (receipt := evm_event(1, 5, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE,
                              tx_ref=tx_ref, sequence_index=2)),
        evm_event(2, 3, HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE,
                  group_identifier='bridge'),
        evm_event(2, 3, HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
                  location=LOCATION_ARBITRUM_ONE, group_identifier='bridge', sequence_index=1),
        evm_event(3, 2, HistoryEventType.SPEND),
        evm_event(3, 3, HistoryEventType.SPEND, location=LOCATION_ARBITRUM_ONE),
    ])
    rows = _process(database, events, {
        (A_DAI, ts(0)): 1, (A_DAI, ts(1)): 1, (A_ETH, ts(1)): 9,
        (A_ETH, ts(2)): 40, (A_ETH, ts(3)): 12,
    }, incremental)

    assert len(rows) == 7
    assert DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    ) == []
    inventory = sorted(_inventory(database, before_sale=True))
    if db_settings['wallet_based_cost_tracking']:
        assert inventory == [
            (A_ETH.identifier, FVal(2), FVal(20)),
            (A_ETH.identifier, FVal(3), FVal(30)),
        ]
    else:
        assert inventory == [(A_ETH.identifier, FVal(5), FVal(50))]

    sales = {row['location']: row for row in rows if row['timestamp'] == ts_ms(3)}
    for location, amount in ((LOCATION_ETHEREUM, 2), (LOCATION_ARBITRUM_ONE, 3)):
        sale = sales[location]
        lot, = json.loads(sale['lots_consumed_json'])
        assert lot['lot_id'] == str(receipt.identifier)
        assert lot['acquired_at'] == ts(1)
        assert FVal(lot['amount_consumed']) == FVal(amount)
        assert FVal(sale['basis_removed']) == FVal(amount * 10)
        assert FVal(sale['realized_pnl']) == FVal(amount * 2)

    _assert_pnl(database, 1, ZERO)
    _assert_pnl(database, 2, ZERO)
    _assert_pnl(database, 3, FVal(10))
    assert _inventory(database) == []


def test_vault_deposit_skips_approval(database: DBHandler, incremental: bool) -> None:
    tx_ref = make_evm_tx_hash()
    rows = _process(database, [
        evm_event(1, 10, HistoryEventType.RECEIVE, asset=A_3CRV),
        evm_event(2, 10, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                  asset=A_3CRV, tx_ref=tx_ref),
        evm_event(2, 99, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
                  asset=A_3CRV, tx_ref=tx_ref, sequence_index=1),
        evm_event(2, 3, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED,
                  asset=A_YV1_3CRV, tx_ref=tx_ref, sequence_index=2),
        evm_event(3, 3, HistoryEventType.SPEND, asset=A_YV1_3CRV),
    ], {
        (A_3CRV, ts(1)): 6, (A_3CRV, ts(2)): 7,
        (A_YV1_3CRV, ts(2)): 24, (A_YV1_3CRV, ts(3)): 25,
    }, incremental)

    assert _inventory(database, before_sale=True) == [(A_YV1_3CRV.identifier, FVal(3), FVal(60))]
    _acquisition, _deposit, mint, sale = rows
    assert mint['basis_source'] == 'transfer_in'
    assert FVal(mint['basis_per_unit']) == FVal(20)
    assert not mint['is_taxable']
    _assert_pnl(database, 2, ZERO)
    assert FVal(sale['basis_removed']) == FVal(60)
    _assert_pnl(database, 3, FVal(15))
    assert _inventory(database) == []


@pytest.mark.parametrize(('method', 'staking_pnl', 'basis', 'gain'), [
    (CostBasisMethod.FIFO, FVal('11.5'), FVal(17), FVal(16)),
    (CostBasisMethod.LIFO, FVal(10), FVal('15.5'), FVal('17.5')),
], ids=['fifo', 'lifo'])
def test_kraken_staking_fee_consumes_inventory(
        database: DBHandler,
        incremental: bool,
        method: CostBasisMethod,
        staking_pnl: FVal,
        basis: FVal,
        gain: FVal,
) -> None:
    rows = _process(database, [
        history_event(1, LOCATION_KRAKEN, HistoryEventType.RECEIVE, asset=A_KSM, amount=2),
        history_event(2, LOCATION_KRAKEN, HistoryEventType.STAKING, HistoryEventSubType.REWARD,
                      asset=A_KSM, amount=1, group_identifier='staking'),
        history_event(2, LOCATION_KRAKEN, HistoryEventType.STAKING, HistoryEventSubType.FEE,
                      asset=A_KSM, amount='0.25', group_identifier='staking', sequence_index=1),
        history_event(3, LOCATION_KRAKEN, HistoryEventType.SPEND, asset=A_KSM, amount='2.75'),
    ], {(A_KSM, ts(1)): 4, (A_KSM, ts(2)): 10, (A_KSM, ts(3)): 12}, incremental, method)

    _assert_pnl(database, 2, staking_pnl)
    assert _inventory(database, before_sale=True) == [(A_KSM.identifier, FVal('2.75'), basis)]
    _acquisition, reward, fee, sale = rows
    assert FVal(reward['realized_pnl']) == FVal(10)
    assert FVal(fee['proceeds']) == FVal('2.5')
    assert FVal(fee['basis_removed']) == FVal(18) - basis
    assert FVal(sale['basis_removed']) == basis
    _assert_pnl(database, 3, gain)
    assert _inventory(database) == []
