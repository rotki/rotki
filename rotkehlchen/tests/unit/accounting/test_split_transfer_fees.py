"""Conservation across receipts of the same exchange withdrawal."""
import json
from itertools import permutations
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.accounting.cost_basis.pnl import query_realized_pnl
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.api.rest import RestAPI
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_EUR
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_KRAKEN
from rotkehlchen.tests.unit.accounting.parity.harness import swap_group
from rotkehlchen.tests.unit.test_cost_basis_materialization import (
    _add_asset_movement,
    _add_evm_event,
    _check_cost_basis_on_login_or_restore,
    _init_cost_basis_db,
    _rows,
    _rows_by_id,
    _spend_row,
    _ts,
    _ts_ms,
)
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.cost_basis_report import make_swap_events, run_cost_basis
from rotkehlchen.types import CostBasisMethod

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import TimestampMS


def _withdraw(
        database: DBHandler,
        gross: str,
        receipts: tuple[str, ...],
        purchases: list[tuple[int, str, str]],
        method: CostBasisMethod = CostBasisMethod.UK,
        *,
        reverse: bool = False,
        wallet: bool = False,
) -> tuple[int, list[int]]:
    currency = A_EUR if method == CostBasisMethod.FRANCE else A_GBP
    events = _init_cost_basis_db(
        database, method=method, main_currency=currency, swap_rule=True,
        wallet_based_cost_tracking=wallet,
    )
    with database.user_write() as cursor:
        for at, amount, paid in purchases:
            for event in swap_group(
                _ts(at), None, LOCATION_KRAKEN, 'kraken', (currency, paid), (A_ETH, amount),
            ):
                events.add_history_event(cursor, event)
        withdrawal = _add_asset_movement(
            cursor, events, at=10 if reverse else 2, amount=gross,
            event_subtype=HistoryEventSubType.SPEND,
        )
        assert withdrawal.identifier is not None
        ids = []
        for at, amount in enumerate(receipts, start=3):
            receipt = _add_evm_event(
                cursor, events, at=at, amount=amount, event_type=HistoryEventType.RECEIVE,
            )
            assert receipt.identifier is not None
            ids.append(receipt.identifier)

    rest = MagicMock()
    rest.rotkehlchen.data.db = database
    with patch('rotkehlchen.api.rest.api_response') as response:
        RestAPI.match_asset_movements(rest, withdrawal.identifier, ids)
    assert response.call_args.args[0].result is True
    return withdrawal.identifier, ids


def _checkpoint(database: DBHandler) -> dict[str, Any]:
    with database.conn.read_ctx() as cursor:
        return json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()[0])


def _assert_closed(database: DBHandler) -> None:
    state = _checkpoint(database)
    assert all(not book['lots'] for _, book in state['buckets'])
    if state['method'] == 'uk':
        assert state['uk_reserved'] == {}
        assert all(not book['lots'] for _, book in state['uk_section104'][1])


@pytest.mark.parametrize(('gross', 'receipts', 'prior', 'bought', 'paid', 'sales', 'gain'), [
    ('1.1', legs, ('0.1', '90'), '1', '1000', sales, '910')
    for legs in (('0.5', '0.5'), ('0.25', '0.75'), ('0.75', '0.25'))
    for sales in (('1',), ('0.95', '0.05'))
] + [
    ('17.1', legs, ('8', '4000'), '9.1', '9100', ('8.5', '8.5'), '20900')
    for legs in permutations(('7', '10'))
] + [
    (gross, legs, None, gross, paid, ('17',), gain)
    for gross, paid, gain, amounts in (
        ('17.1', '17100', '16900', ('7', '10')),
        ('17.001', '17001', '16999', ('3', '10', '4')),
    ) for legs in permutations(amounts)
])
def test_uk_split_transfer_fee(
        database: DBHandler,
        gross: str,
        receipts: tuple[str, ...],
        prior: tuple[str, str] | None,
        bought: str,
        paid: str,
        sales: tuple[str, ...],
        gain: str,
) -> None:
    purchases = [(1, bought, paid)]
    if prior is not None:
        purchases.insert(0, (-DAY_IN_SECONDS, *prior))
    _, ids = _withdraw(database, gross, receipts, purchases)
    run_cost_basis(database)
    for day, amount in enumerate(sales):
        run_cost_basis(database, make_swap_events(
            _ts(20 + day * DAY_IN_SECONDS), spend=(A_ETH, amount),
            receive=(A_GBP, str(FVal(amount) * 2000)),
        ))
    rows = _rows_by_id(database, 'lot_created_id, basis_source')
    for receipt_id in ids:
        origins, source = rows[receipt_id]
        assert source == 'transfer_in' and str(receipt_id) not in origins.split(',')
    report = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert report['totals']['basis_removed'] == str(int(paid) + (int(prior[1]) if prior else 0))
    assert report['totals']['total_pnl'] == gain
    pnl = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert pnl['report_readiness']['ready']
    _assert_closed(database)
    incremental = _rows(database)
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database)
    assert _rows(database) == incremental
    _assert_closed(database)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('sales', [('1',), ('0.4', '0.6')])
def test_uk_split_transfer_missing_purchase(
        database: DBHandler,
        reverse: bool,
        sales: tuple[str, ...],
) -> None:
    withdrawal, _ = _withdraw(
        database, '1.1', ('0.5', '0.5'), [(1, '0.55', '550')], reverse=reverse,
    )
    sale_ids = run_cost_basis(database, [
        event for at, amount in enumerate(sales, start=20)
        for event in make_swap_events(
            _ts(at), spend=(A_ETH, amount), receive=(A_GBP, str(FVal(amount) * 2000)),
        )
    ])[::2]
    with database.conn.read_ctx() as cursor:
        payload, = cursor.execute(
            "SELECT payload_json FROM data_issues WHERE kind='missing_cost_basis' "
            "AND state='open' AND event_identifier=?", (withdrawal,),
        ).fetchone()
    assert json.loads(payload)['uncovered_amount'] == '0.55'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is False
    for sale, amount in zip(sale_ids, sales, strict=True):
        lots, gain, basis, _ = _spend_row(database, str(sale))
        assert sum((part for _, part in lots), start=ZERO) == FVal(amount)
        assert (gain, basis) == (FVal(amount) * 1450, FVal(amount) * 550)
    _assert_closed(database)


@pytest.mark.parametrize('receipts', sorted(set(permutations(('1', '10', '10')))))
@pytest.mark.parametrize('tiny', [False, True])
def test_french_split_transfer_later_sale(
        database: DBHandler,
        receipts: tuple[str, ...],
        tiny: bool,
) -> None:
    purchases = [(1, '21.001', '21001')]
    if tiny:
        purchases.insert(0, (-DAY_IN_SECONDS, '1e-18', '1e-15'))
    _withdraw(database, '21.001', receipts, purchases, CostBasisMethod.FRANCE)
    run_cost_basis(database, make_swap_events(
        _ts(20), spend=(A_ETH, '21'), receive=(A_EUR, '42000'),
    ))
    restored: list[TimestampMS] = []
    _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(_ts(60 * DAY_IN_SECONDS), spend=(A_EUR, '100'), receive=(A_BTC, '1')),
        *make_swap_events(_ts(61 * DAY_IN_SECONDS), spend=(A_BTC, '1'), receive=(A_EUR, '150')),
    ], on_checkpoint_restored=restored.append)
    assert restored == [_ts_ms(20) + 1]
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is not tiny
    if tiny:
        with database.conn.read_ctx() as cursor:
            payload, = cursor.execute(
                "SELECT payload_json FROM data_issues WHERE kind='missing_price' AND asset='ETH' "
                "AND state='open' AND event_identifier=?", (sale,),
            ).fetchone()
        assert FVal(json.loads(payload)['amount']) == FVal('1e-18')
    else:
        _assert_closed(database)
        assert _spend_row(database, str(sale))[1:] == (50, 100, ZERO)
        assert report['total_realized_pnl'] == '21049'
    original = _rows(database)
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database)
    assert _rows(database) == original


@pytest.mark.parametrize(('method', 'wallet'), [
    (method, wallet)
    for method in (
        CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO, CostBasisMethod.ACB,
    )
    for wallet in (False, True)
] + [(CostBasisMethod.CANADA, False)])
@patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1)
def test_split_transfer_restore(
        database: DBHandler,
        method: CostBasisMethod,
        wallet: bool,
) -> None:
    _withdraw(
        database, '21.001', ('1', '10', '10'), [(1, '21.001', '21001')], method, wallet=wallet,
    )
    sale, _ = run_cost_basis(database, make_swap_events(
        _ts(20), spend=(A_ETH, '21'), receive=(A_GBP, '42000'),
    ))
    assert _spend_row(database, str(sale))[1:] == (20999, 21001, ZERO)
    original = _rows(database)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, _ts_ms(4), include_balances=False)
    restored: list[TimestampMS] = []
    run_cost_basis(database, on_checkpoint_restored=restored.append)
    assert restored == [_ts_ms(4)]
    assert _rows(database) == original
    _assert_closed(database)


@pytest.mark.parametrize('via_backup', [False, True])
def test_split_transfer_recalculated_once(database: DBHandler, via_backup: bool) -> None:
    database.invalidate_outdated_cost_basis()
    _withdraw(database, '1.1', ('0.5', '0.5'), [(-DAY_IN_SECONDS, '0.1', '90'), (1, '1', '1000')])
    run_cost_basis(database)
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS.value,),
        )
    original = _rows(database)
    assert original
    _check_cost_basis_on_login_or_restore(database, via_backup)
    assert _rows(database) == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM cost_basis_checkpoints').fetchone() == (0,)
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) == '0'
    run_cost_basis(database)
    assert _rows(database) == original
    database.invalidate_outdated_cost_basis()
    assert _rows(database) == original


@pytest.mark.parametrize('receipts', [('1', '1e-90'), ('1e-90', '1')])
@pytest.mark.parametrize('wallet', [True, False])
def test_split_transfer_tiny_receipt(
        database: DBHandler,
        receipts: tuple[str, str],
        wallet: bool,
) -> None:
    """A receipt below the precision of the larger one still carries acquisition cost."""
    _, ids = _withdraw(
        database, '1.1', receipts, [(1, '1.1', '1100')], CostBasisMethod.FIFO, wallet=wallet,
    )
    sale, _ = run_cost_basis(database, make_swap_events(
        _ts(20), spend=(A_ETH, '1'), receive=(A_GBP, '2000'),
    ))
    origins = _rows_by_id(database, 'lot_created_id')
    assert origins[ids[0]] == origins[ids[1]]
    assert _spend_row(database, str(sale))[3] > ZERO
    remaining, = [lot for _, book in _checkpoint(database)['buckets'] for lot in book['lots']]
    assert FVal(remaining[4]) == FVal('1e-90')


def test_split_transfer_migration_skips_unrelated_history(database: DBHandler) -> None:
    database.invalidate_outdated_cost_basis()
    run_cost_basis(database, make_swap_events(
        _ts(1), spend=(A_GBP, '100'), receive=(A_ETH, '1'),
    ), method=CostBasisMethod.UK, main_currency=A_GBP)
    original = _rows(database)
    assert original
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS.value,),
        )
    database.invalidate_outdated_cost_basis()
    assert _rows(database) == original
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.SPLIT_TRANSFER_FEES_MIGRATION_TS)


@pytest.mark.parametrize('receipts', [('7', '10'), ('10', '7')])
@pytest.mark.parametrize(('method', 'removed', 'wallet'), [
    (method, removed, wallet)
    for method, removed in (
        (CostBasisMethod.FIFO, 4550),
        (CostBasisMethod.LIFO, 8550),
        (CostBasisMethod.HIFO, 8550),
        (CostBasisMethod.ACB, 6550),
    ) for wallet in (False, True)
] + [(CostBasisMethod.CANADA, 6550, False)])
def test_split_transfer_partial_sale(
        database: DBHandler,
        receipts: tuple[str, str],
        wallet: bool,
        method: CostBasisMethod,
        removed: int,
) -> None:
    """A receipt can span two acquisition rates. Its position cannot change either cost."""
    _withdraw(
        database, '17.1', receipts, [(-DAY_IN_SECONDS, '8', '4000'), (1, '9.1', '9100')],
        method, wallet=wallet,
    )
    sale, _ = run_cost_basis(database, make_swap_events(
        _ts(20), spend=(A_ETH, '8.5'), receive=(A_GBP, '17000'),
    ))
    assert _spend_row(database, str(sale))[1:] == (17000 - removed, removed, 13100 - removed)
    sale, _ = run_cost_basis(database, make_swap_events(
        _ts(20 + DAY_IN_SECONDS), spend=(A_ETH, '8.5'), receive=(A_GBP, '17000'),
    ))
    assert _spend_row(database, str(sale))[2:] == (13100 - removed, ZERO)
    _assert_closed(database)
