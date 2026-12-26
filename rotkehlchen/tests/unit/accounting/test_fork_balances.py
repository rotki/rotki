import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    load_cost_basis_event_rows,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.bitcoin.bch.manager import BitcoinCashManager
from rotkehlchen.chain.bitcoin.btc.manager import BitcoinManager
from rotkehlchen.chain.bitcoin.types import BitcoinTx, BtcTxIO, BtcTxIODirection
from rotkehlchen.constants.assets import A_BCH, A_BSV, A_BTC, A_ETC, A_ETH
from rotkehlchen.constants.timing import (
    BCH_BSV_FORK_TS,
    BTC_BCH_FORK_TS,
    ETH_DAO_FORK_TS,
    MONTH_IN_SECONDS,
)
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.diagnostics import trace_bucket
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.events import update_asset_movement_matched_event
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.unit.accounting.parity.harness import history_event
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.types import BTCAddress, BTCTxId, CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

pytestmark = pytest.mark.accounting_update


@pytest.mark.parametrize(('method', 'basis', 'remaining'), [
    (CostBasisMethod.FIFO, 10, 60),
    (CostBasisMethod.LIFO, 30, 20),
    (CostBasisMethod.HIFO, 30, 20),
    (CostBasisMethod.ACB, 20, 40),
])
def test_fork_lot_selection(
        database: DBHandler,
        method: CostBasisMethod,
        basis: int,
        remaining: int,
) -> None:
    """A partial disposal changes the snapshot. A purchase at the fork is too late."""
    t1, t2, t3, fork = (Timestamp(ETH_DAO_FORK_TS - n) for n in (3, 2, 1, 0))
    prices = {(A_ETH, t1): 10, (A_ETH, t2): 30, (A_ETH, t3): 40, (A_ETH, fork): 50,
              (A_ETC, fork): 60}
    run_cost_basis(database, [
        make_evm_event(t1, HistoryEventType.RECEIVE, '2'),
        make_evm_event(t2, HistoryEventType.RECEIVE, '2'),
        make_evm_event(t3, HistoryEventType.SPEND),
    ], prices, method)
    run_cost_basis(database, [
        make_evm_event(fork, HistoryEventType.RECEIVE, '5'),
        make_evm_event(fork, HistoryEventType.SPEND, asset=A_ETC, sequence_index=1),
    ], prices)
    for rebuild in (False, True):
        if rebuild:
            with database.user_write() as cursor:
                database.wipe_cost_basis(cursor)
            with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
                run_cost_basis(database, price_map=prices)
        assert process_historical_balances(database, database.msg_aggregator)
        trace = trace_bucket(database, Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, 'ETC'))
        assert trace['summary']['final_balance'] == '2'
        assert trace['summary']['stored_balance_mismatches'] == 0
        assert trace['summary']['stop_row_index'] is None
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT timestamp, metric_value FROM event_metrics WHERE asset='ETC' "
                'ORDER BY sort_key',
            ).fetchall() == [(fork * 1000, '3'), (fork * 1000, '2')]
            assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone() == (5,)
            assert cursor.execute('SELECT COUNT(*) FROM event_cost_basis').fetchone() == (5,)
            assert tuple(map(FVal, cursor.execute(
                'SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis '
                "WHERE asset='ETC'",
            ).fetchone())) == (basis, remaining)


def test_fork_transfer_and_ignored_child(database: DBHandler) -> None:
    before, transfer, after = (Timestamp(ETH_DAO_FORK_TS + n) for n in (-2, -1, 1))
    prices = {(A_ETH, before): 12, (A_ETC, after): 40}
    received, _, _ = run_cost_basis(database, [
        make_evm_event(before, HistoryEventType.RECEIVE, '4'),
        make_evm_event(transfer, HistoryEventType.TRANSFER, '3', address=TEST_ADDR2),
        make_evm_event(after, HistoryEventType.SPEND, asset=A_ETC, location_label=TEST_ADDR2),
    ], prices)
    for ignored in (True, False):
        with database.user_write() as cursor:
            if ignored:
                database.add_to_ignored_assets(cursor, A_ETC)
            else:
                database.remove_from_ignored_assets(cursor, A_ETC)
        assert process_historical_balances(database, database.msg_aggregator)
        run_cost_basis(database, price_map=prices)
        with database.conn.read_ctx() as cursor:
            assert dict(cursor.execute(
                "SELECT location_label, metric_value FROM event_metrics WHERE asset='ETC' "
                'AND timestamp=?', (ETH_DAO_FORK_TS * 1000,),
            )) == ({} if ignored else {TEST_ADDR1: '1', TEST_ADDR2: '3'})
            rows = cursor.execute(
                "SELECT lots_consumed_json FROM event_cost_basis WHERE asset='ETC'",
            ).fetchall()
            if ignored:
                assert rows == []
            else:
                assert json.loads(rows[0][0])[0]['lot_id'] == str(received)


def test_chained_fork_backfill(database: DBHandler) -> None:
    """A late BCH sale changes BSV even when the BTC event is before the replay window."""
    buy = Timestamp(BTC_BCH_FORK_TS - 1)
    sale = Timestamp(BCH_BSV_FORK_TS - 1)
    after = Timestamp(BCH_BSV_FORK_TS + 1)
    prices = {(A_BTC, buy): 100, (A_BCH, sale): 70, (A_BSV, after): 10}
    run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=3),
        history_event(after, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BSV, amount=2),
    ], prices)
    assert process_historical_balances(database, database.msg_aggregator)
    run_cost_basis(database, [
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH, amount=2),
    ], prices)
    for start in (TimestampMS(sale * 1000), None):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        run_cost_basis(database, price_map=prices)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT timestamp, metric_value FROM event_metrics WHERE asset='BSV'",
            ).fetchall() == [(BCH_BSV_FORK_TS * 1000, '1')]
            assert cursor.execute(
                "SELECT basis_removed FROM event_cost_basis WHERE asset='BSV'",
            ).fetchall() == [('100',)]


def test_fork_credits_untouched_holdings(database: DBHandler) -> None:
    """A replay from before the forks must credit holdings none of its events touch."""
    buy, other = Timestamp(BTC_BCH_FORK_TS - 9), Timestamp(BTC_BCH_FORK_TS - 1)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=3),
        ])
    assert process_historical_balances(database, database.msg_aggregator)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [
            make_evm_event(other, HistoryEventType.RECEIVE),
        ])
    for start in (TimestampMS(other * 1000), None):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT asset, timestamp, metric_value FROM event_metrics "
                "WHERE asset IN ('BCH', 'BSV') ORDER BY timestamp",
            ).fetchall() == [
                ('BCH', BTC_BCH_FORK_TS * 1000, '3'), ('BSV', BCH_BSV_FORK_TS * 1000, '3'),
            ]


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_fork_without_later_activity(database: DBHandler) -> None:
    """The fork happens without a sale. Backfilling a parent spend must undo the snapshot."""
    buy, sale = Timestamp(BTC_BCH_FORK_TS - 2), Timestamp(BTC_BCH_FORK_TS - 1)
    prices = {(A_BTC, buy): 200, (A_BTC, sale): 300}
    manager = HistoricalBalancesManager(database)
    for event_type, timestamp in (
        (HistoryEventType.RECEIVE, buy), (HistoryEventType.SPEND, sale),
    ):
        run_cost_basis(database, [
            history_event(timestamp, LOCATION_BITCOIN, event_type, asset=A_BTC, amount=1),
        ], prices)
        assert process_historical_balances(database, database.msg_aggregator)
        assert manager.get_balances(HistoricalBalancesFilterQuery.make(
            timestamp=sale, asset=A_BCH,
        )) == (False, None)
        with database.conn.read_ctx() as cursor:
            state = json.loads(cursor.execute(
                'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
            ).fetchone()[0])
        lots = BucketLots[Bucket](DBSettings())
        lots.restore_state(state['next_order'], [
            (Bucket(*bucket), data) for bucket, data in state['buckets']
        ])
        for child, fork in ((A_BCH, BTC_BCH_FORK_TS), (A_BSV, BCH_BSV_FORK_TS)):
            held = event_type == HistoryEventType.RECEIVE
            assert manager.get_balances(HistoricalBalancesFilterQuery.make(
                timestamp=Timestamp(fork), asset=child,
            )) == (False, {child: FVal(1)} if held else None)
            bucket = Bucket(LOCATION_BITCOIN_CASH, None, None, child.identifier)
            assert lots.amount_remaining(bucket) == (1 if held else 0)
            assert lots.basis_remaining(bucket) == (200 if held else 0)


def test_ignore_inherited_bsv(database: DBHandler) -> None:
    """A BTC receipt can produce BSV without any BCH events."""
    buy = Timestamp(BTC_BCH_FORK_TS - 1)
    run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1),
    ], {(A_BTC, buy): 200})
    assert process_historical_balances(database, database.msg_aggregator)
    with database.user_write() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS) is None
        database.add_to_ignored_assets(cursor, A_BSV)
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_BALANCES_FROM_TS,
        ) == str(BCH_BSV_FORK_TS * 1000)


def test_ignore_without_child_events(database: DBHandler) -> None:
    """Changing ignored assets must also refresh lots that have no receipt or sale."""
    buy = Timestamp(ETH_DAO_FORK_TS - 1)
    prices = {(A_ETH, buy): 12}
    run_cost_basis(database, [make_evm_event(buy, HistoryEventType.RECEIVE)], prices)
    assert process_historical_balances(database, database.msg_aggregator)
    for asset in (A_ETC, A_ETH):
        for ignored in (True, False):
            with database.user_write() as cursor:
                if ignored:
                    database.ignore_multiple_assets(cursor, [asset.identifier])
                else:
                    database.remove_from_ignored_assets(cursor, asset)
            assert process_historical_balances(
                database, database.msg_aggregator, from_ts=TimestampMS(ETH_DAO_FORK_TS * 1000),
            )
            run_cost_basis(database, price_map=prices)
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    "SELECT metric_value FROM event_metrics WHERE asset='ETC'",
                ).fetchall() == ([] if ignored else [('1',)])
                row = cursor.execute(
                    'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
                ).fetchone()
                buckets = json.loads(row[0])['buckets'] if row else []
                assert [b[3] for b, _ in buckets if b[3] == 'ETC'] == ([] if ignored else ['ETC'])


@pytest.mark.parametrize('method', list(CostBasisMethod))
def test_shared_fork_checkpoint(method: CostBasisMethod) -> None:
    """A fork snapshot stays independent through partial spends, transfers and restores."""
    lots = BucketLots[str](DBSettings(cost_basis_method=method))
    buy = Timestamp(BTC_BCH_FORK_TS - 1)
    after = Timestamp(BCH_BSV_FORK_TS + 1)
    lots.obtain('BTC', '1', FVal(10), FVal(12), buy)
    lots.spend('BTC', A_BTC, FVal(2), buy)
    assert lots.inherit_lots('BTC', 'BCH', buy)
    assert lots.inherit_lots('BCH', 'BSV', buy)
    order, state = lots.serialize_state()
    assert sum('lots' in data for _, data in state) == 1
    lots.restore_state(order, state)
    lots.transfer('BCH', 'other', A_BCH, FVal(3))
    order, state = lots.serialize_state()
    lots.restore_state(order, state)
    lots.obtain('BTC', '2', FVal(4), FVal(5), after)
    consumed = lots.spend('BSV', A_BSV, FVal(1), after).consumed
    assert [(entry.lot.timestamp, entry.basis_per_unit) for entry in consumed] == [(buy, 12)]
    lots.restore_state(*lots.serialize_state())
    assert {
        bucket: (lots.amount_remaining(bucket), lots.basis_remaining(bucket))
        for bucket in lots.buckets()
    } == {'BTC': (12, 116), 'BCH': (5, 60), 'BSV': (7, 84), 'other': (3, 36)}


@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
@pytest.mark.parametrize('label', [
    '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu',
    'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a',
    'BITCOINCASH:QPM2QSZNHKS23Z7629MMS6S4CWEF74VCWVY22GDX6A',
    'QPM2QSZNHKS23Z7629MMS6S4CWEF74VCWVY22GDX6A',
])
def test_bch_chain_history(database: DBHandler, label: str) -> None:
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    buy = Timestamp(BTC_BCH_FORK_TS - 1)
    sale = Timestamp(BCH_BSV_FORK_TS + 1)
    run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                      amount=1, location_label=address),
        history_event(buy, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=label),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BSV,
                      amount=1, location_label=label),
    ], {(A_BTC, buy): 100, (A_BSV, sale): 20})
    assert process_historical_balances(database, database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT asset, location_label, metric_value FROM event_metrics WHERE asset!='BTC' "
            'ORDER BY timestamp',
        ).fetchall() == [('BCH', label, '1'), ('BSV', label, '1'), ('BSV', label, '0')]
        assert cursor.execute(
            "SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis "
            "WHERE asset='BSV'",
        ).fetchone() == ('100', '0')


def test_ignored_intermediate_fork(database: DBHandler) -> None:
    buy = Timestamp(BTC_BCH_FORK_TS - 1)
    spend = Timestamp(BTC_BCH_FORK_TS + 1)
    sale = Timestamp(BCH_BSV_FORK_TS + 1)
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_BCH)
    run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1),
        history_event(spend, LOCATION_BITCOIN, HistoryEventType.SPEND, asset=A_BTC, amount=1),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BSV, amount=1),
    ], {(A_BTC, buy): 2800, (A_BTC, spend): 3000, (A_BSV, sale): 10})
    for start in (None, TimestampMS(BCH_BSV_FORK_TS * 1000)):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT asset, timestamp, metric_value FROM event_metrics WHERE asset!='BTC' "
                'ORDER BY timestamp',
            ).fetchall() == [('BSV', BCH_BSV_FORK_TS * 1000, '1'), ('BSV', sale * 1000, '0')]
            assert cursor.execute(
                "SELECT basis_removed FROM event_cost_basis WHERE asset='BSV'",
            ).fetchone() == ('2800',)


def test_stopped_fork_child(database: DBHandler) -> None:
    buy = Timestamp(BTC_BCH_FORK_TS - 2)
    before = Timestamp(BTC_BCH_FORK_TS - 1)
    after = Timestamp(BTC_BCH_FORK_TS + 1)
    run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=5),
        history_event(before, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND,
                      asset=A_BCH, amount=2),
        history_event(after, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH, amount=1),
    ], {(A_BTC, buy): 100, (A_BTC, before): 50, (A_BCH, after): 60})
    for start in (None, TimestampMS(BTC_BCH_FORK_TS * 1000), TimestampMS(after * 1000)):
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT 1 FROM event_metrics WHERE asset!='BTC'",
            ).fetchall() == []


@pytest.mark.parametrize('child', [A_BCH, A_BSV])
def test_acb_fork_price_issue(database: DBHandler, child: Asset) -> None:
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy = Timestamp(BTC_BCH_FORK_TS - 2)
    missing = Timestamp(BTC_BCH_FORK_TS - 1)
    sale = Timestamp(BCH_BSV_FORK_TS + 1)
    _, unpriced = run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1),
        history_event(missing, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1),
    ], {(A_BTC, buy): 1000}, CostBasisMethod.ACB)
    if child == A_BCH:  # Exercise retained rows as well as a restored fork checkpoint.
        with database.user_write() as cursor:
            cursor.execute('DELETE FROM cost_basis_checkpoints')
    sold, = run_cost_basis(database, [
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=child, amount=1),
    ], {(child, sale): 100})
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=sale), price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(unpriced) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
    }

    drain, refill, resale = (Timestamp(sale + offset) for offset in (1, 2, 3))
    drained, _, _ = run_cost_basis(database, [
        history_event(drain, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=child, amount=1),
        history_event(refill, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE,
                      asset=child, amount=1),
        history_event(resale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND,
                      asset=child, amount=1),
    ], {(child, ts): 100 for ts in (drain, refill, resale)})
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=drain), price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(unpriced) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [drained],
    }


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_ignored_fork_acb_checkpoint(database: DBHandler) -> None:
    """The exact fork checkpoint must support unignoring ETC, later ones need no inputs."""
    buy = Timestamp(ETH_DAO_FORK_TS - 1)
    fork = Timestamp(ETH_DAO_FORK_TS)
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_ETC)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        receipt, _ = run_cost_basis(database, [
            make_evm_event(buy, HistoryEventType.RECEIVE),
            make_evm_event(fork, HistoryEventType.RECEIVE),
        ], {(A_ETH, buy): 12, (A_ETH, fork): 20}, CostBasisMethod.ACB)
    with database.conn.read_ctx() as cursor:
        checkpoints = {
            ts: json.loads(state)['acb_receipts'] for ts, state in cursor.execute(
                'SELECT timestamp, state FROM cost_basis_checkpoints',
            )
        }
    assert checkpoints[fork * 1000] == [[[LOCATION_ETHEREUM, TEST_ADDR1, None, 'ETH'], [receipt]]]
    assert max(checkpoints) > fork * 1000
    assert checkpoints[max(checkpoints)] == []


@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
def test_prefork_shared_bitcoin_income_deduplicated_in_both_modes(
        database: DBHandler,
) -> None:
    """A shared pre-fork BTC/BCH BitcoinEvent realizes taxable income once in both modes while
    preserving per-address fork holdings, BCH-only addresses, and distinct tx_ref payments."""
    add_accounting_rule(database, HistoryEventType.RECEIVE, taxable=True)
    add_accounting_rule(database, HistoryEventType.SPEND, taxable=True)

    shared_legacy = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    shared_cashaddr = 'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a'
    bch_only_addr = '1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'
    tx_shared = BTCTxId('11' * 32)
    tx_distinct = BTCTxId('22' * 32)
    tx_bch_only = BTCTxId('33' * 32)
    tx_sale = BTCTxId('44' * 32)

    buy = Timestamp(BTC_BCH_FORK_TS - 2)
    sale = Timestamp(BTC_BCH_FORK_TS + 2)
    buy_ms = TimestampMS(buy * 1000)
    sale_ms = TimestampMS(sale * 1000)

    run_cost_basis(database, [
        BitcoinEvent(
            tx_ref=tx_shared,
            sequence_index=0,
            timestamp=buy_ms,
            location=LOCATION_BITCOIN,
            location_label=shared_legacy,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(1),
        ),
        BitcoinEvent(
            tx_ref=tx_shared,
            sequence_index=0,
            timestamp=buy_ms,
            location=LOCATION_BITCOIN_CASH,
            location_label=shared_cashaddr,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH,
            amount=FVal(1),
        ),
        # A payment on an address tracked only on BCH.
        BitcoinEvent(
            tx_ref=tx_distinct,
            sequence_index=0,
            timestamp=buy_ms,
            location=LOCATION_BITCOIN_CASH,
            location_label=bch_only_addr,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH,
            amount=FVal(1),
        ),
        # Post-fork BCH sale on shared_cashaddr consumes the inherited BTC lot (basis 100).
        BitcoinEvent(
            tx_ref=tx_sale,
            sequence_index=0,
            timestamp=sale_ms,
            location=LOCATION_BITCOIN_CASH,
            location_label=shared_cashaddr,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH,
            amount=FVal(1),
        ),
    ], {(A_BTC, buy): 100, (A_BCH, sale): 150})

    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    # Income counts the shared BTC/BCH tx once (100) plus the BCH-only address (100);
    # the post-fork disposal realizes +50 against the inherited 100 basis.
    assert summary['totals']['income_taxable_pnl'] == '200'
    assert summary['totals']['disposals_taxable_pnl'] == '50'
    assert summary['totals']['taxable_pnl'] == '250'

    # Add a distinct payment at the shared address, then sell both remaining units.
    run_cost_basis(database, [
        BitcoinEvent(
            tx_ref=tx_bch_only,
            sequence_index=0,
            timestamp=buy_ms,
            location=LOCATION_BITCOIN_CASH,
            location_label=shared_cashaddr,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH,
            amount=FVal(1),
        ),
        *(
            BitcoinEvent(
                tx_ref=BTCTxId('55' * 32),
                sequence_index=index,
                timestamp=TimestampMS(sale_ms + 1),
                location=LOCATION_BITCOIN_CASH,
                location_label=address,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BCH,
                amount=FVal(1),
            )
            for index, address in enumerate((shared_cashaddr, bch_only_addr))
        ),
    ], {(A_BTC, buy): 100, (A_BCH, sale): 150})
    summary_with_distinct = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary_with_distinct['totals']['income_taxable_pnl'] == '300'
    assert summary_with_distinct['totals']['basis_removed'] == '300'
    assert summary_with_distinct['totals']['disposals_taxable_pnl'] == '150'


@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
def test_prefork_matched_bitcoin_receipt(database: DBHandler) -> None:
    """Matching the BTC receipt changes its type but not the shared chain transaction."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, sent, received, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-3, -2, -1, 1))
    events = DBHistoryEvents(database)
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    withdrawal = AssetMovement(
        timestamp=TimestampMS(sent * 1000), location=LOCATION_KRAKEN, location_label='kraken',
        event_subtype=HistoryEventSubType.SPEND, asset=A_BTC, amount=FVal(1),
        group_identifier='prefork-withdrawal',
    )
    btc, bch = (
        BitcoinEvent(
            tx_ref=BTCTxId('aa' * 32), sequence_index=0, timestamp=TimestampMS(received * 1000),
            location=location, location_label=address, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE, asset=asset, amount=FVal(1),
        ) for asset, location in ((A_BTC, LOCATION_BITCOIN), (A_BCH, LOCATION_BITCOIN_CASH))
    )
    with database.user_write() as cursor:
        withdrawal.identifier = events.add_history_event(cursor, withdrawal)
        btc.identifier = events.add_history_event(cursor, btc)
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None, matched_event=btc,
        is_deposit=False,
    )
    run_cost_basis(database, [
        history_event(buy, LOCATION_KRAKEN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1,
                      location_label='kraken'),
        bch,
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH, amount=1,
                      location_label=address),
    ], {(A_BTC, buy): 100, (A_BTC, received): 150, (A_BCH, sale): 200})
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['income_taxable_pnl'] == '100'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis "
            "WHERE asset='BCH' AND direction='spend'",
        ).fetchone() == ('100', '0')


@pytest.mark.parametrize('db_settings', [
    {'wallet_based_cost_tracking': False},
    {'wallet_based_cost_tracking': True},
])
@pytest.mark.parametrize(('method', 'expected'), [
    (CostBasisMethod.FIFO, [('100', '300'), ('300', '0')]),
    (CostBasisMethod.LIFO, [('300', '100'), ('100', '0')]),
    (CostBasisMethod.ACB, [('200', '200'), ('200', '0')]),
])
def test_prefork_bch_spend_uses_shared_receipts(
        database: DBHandler,
        method: CostBasisMethod,
        expected: list[tuple[str, str]],
) -> None:
    """Distinct BCH spends see the shared lots in order, without reducing BTC holdings."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    shared, other, before, after = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-3, -2, -1, 1))
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    run_cost_basis(database, [
        history_event(shared, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC, amount=1,
                      location_label=address),
        history_event(shared, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=address),
        history_event(other, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=address),
        history_event(before, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=address),
        history_event(after, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=address),
        history_event(after, LOCATION_BITCOIN, HistoryEventType.SPEND, asset=A_BTC, amount=1,
                      location_label=address),
    ], {(A_BTC, shared): 100, (A_BTC, other): 300, (A_BTC, before): 400, (A_BCH, after): 400,
        (A_BTC, after): 400}, method)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis "
            "WHERE asset='BCH' AND direction='spend' ORDER BY timestamp",
        ).fetchall() == expected
        assert cursor.execute(
            "SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis "
            "WHERE asset='BTC' AND direction='spend'",
        ).fetchone() == ('100', '0')
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['income_taxable_pnl'] == '400'


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_bch_acb_price_issue_across_address_formats(database: DBHandler) -> None:
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, missing, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (1, 2, 3))
    legacy = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    cash = 'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a'
    _, unpriced, sold = run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=legacy),
        history_event(missing, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=cash),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=legacy),
    ], {(A_BCH, buy): 100, (A_BCH, sale): 200}, CostBasisMethod.ACB)
    dependencies = PnlPriceDependencies()
    sale_filter = HistoryEventFilterQuery.make(from_ts=sale, location_labels=[legacy])
    assert len(query_pnl_report_open_issue_ids(
        database, sale_filter, price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(unpriced) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
    }
    assert query_pnl_report_summary(database, sale_filter)['totals']['basis_removed'] == '50'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT location_label FROM event_cost_basis WHERE event_identifier=?', (unpriced,),
        ).fetchone() == (cash,)


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_prefork_bch_checkpoint_reconciles_later_btc_activity(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """Apply parent changes once after a BCH-only spend, including on checkpoint replay."""
    buy, spend, debit, refill, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-4, -3, -2, -1, 1))
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    add_accounting_rule(database, HistoryEventType.SPEND)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                          amount=2, location_label=address),
            history_event(buy, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                          amount=2, location_label=address),
            history_event(spend, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                          amount=1, location_label=address),
            history_event(debit, LOCATION_BITCOIN, HistoryEventType.SPEND, asset=A_BTC,
                          amount='0.5', location_label=address),
            history_event(refill, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                          amount=1, location_label=address),
            history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                          amount='1.5', location_label=address),
        ], prices := {
            (A_BTC, buy): 100, (A_BTC, spend): 200, (A_BTC, debit): 200,
            (A_BTC, refill): 300, (A_BCH, sale): 400,
        }, method)

    def bch_spends() -> list[tuple[str, str]]:
        with database.conn.read_ctx() as cursor:
            return cursor.execute(
                "SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis "
                "WHERE asset='BCH' AND direction='spend' ORDER BY timestamp",
            ).fetchall()

    initial = bch_spends()
    first, (removed, remaining) = initial
    assert first == ('100', '100')
    assert FVal(removed).is_close(FVal(350))
    assert remaining == '0'
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp=?', (debit * 1000,),
        ).fetchone() is not None
        mark_stale_from_ts(cursor, from_ts=debit * 1000, include_balances=False)
    run_cost_basis(database, price_map=prices)
    assert bch_spends() == initial


@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.parametrize(('child_spend', 'sale_amount', 'basis'), [
    ('0.25', '1.25', '325'),
    ('0.75', '0.75', '225'),
    ('1', '0.5', '150'),
])
@pytest.mark.parametrize('buy_after_spend', [False, True])
def test_prefork_parent_debit_preserves_unaffected_lot(
        buy_after_spend: bool,
        database: DBHandler,
        wallet_based: bool,
        monkeypatch: pytest.MonkeyPatch,
        checkpoint_interval: int,
        child_spend: str,
        sale_amount: str,
        basis: str,
) -> None:
    monkeypatch.setattr('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval)  # noqa: E501
    first, second, spend, debit, sale = (
        Timestamp(BTC_BCH_FORK_TS + n) for n in (-5, -2 if buy_after_spend else -4, -3, -1, 1)
    )
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    add_accounting_rule(database, HistoryEventType.SPEND)
    *_, sale_id = run_cost_basis(database, [
        history_event(first, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                      amount=1, location_label=address),
        history_event(second, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                      amount=1, location_label=address),
        history_event(spend, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=child_spend, location_label=address),
        history_event(debit, LOCATION_BITCOIN, HistoryEventType.SPEND, asset=A_BTC,
                      amount='0.5', location_label=address),
        history_event(debit, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount='0.5', location_label=address),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=sale_amount, location_label=address),
    ], {
        (A_BTC, first): 100, (A_BTC, second): 300, (A_BTC, spend): 400,
        (A_BTC, debit): 400, (A_BCH, sale): 400,
    }, wallet_based_cost_tracking=wallet_based)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis '
            'WHERE event_identifier=?', (sale_id,),
        ).fetchone() == (basis, '0')


@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('destination_only', [True, False])
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize('both_on_btc', [True, False])
def test_prefork_transfer_with_one_address_on_bch(
        database: DBHandler,
        wallet_based: bool,
        destination_only: bool,
        both_on_btc: bool,
        monkeypatch: pytest.MonkeyPatch,
        checkpoint_interval: int,
        method: CostBasisMethod,
) -> None:
    """One chain sees an owned transfer while the other sees only one side of it."""
    monkeypatch.setattr('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval)  # noqa: E501
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    sender = '1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'
    destination = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    cash = 'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a'
    buy, transfer, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-2, -1, 1))
    tx = BTCTxId('77' * 32)
    buy_on_btc = both_on_btc or not destination_only
    buy_id, _, single_id, sale_id = run_cost_basis(database, [
        history_event(
            buy, LOCATION_BITCOIN if buy_on_btc else LOCATION_BITCOIN_CASH,
            HistoryEventType.RECEIVE, asset=A_BTC if buy_on_btc else A_BCH,
            amount=1, location_label=sender,
        ),
        BitcoinEvent(
            tx_ref=tx, sequence_index=0, timestamp=TimestampMS(transfer * 1000),
            location=LOCATION_BITCOIN if both_on_btc else LOCATION_BITCOIN_CASH,
            location_label=sender,
            event_type=HistoryEventType.TRANSFER, event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC if both_on_btc else A_BCH, amount=FVal(1),
            notes=(
                f'Transfer 1 BTC to {destination}' if both_on_btc else f'Transfer 1 BCH to {cash}'
            ),
        ),
        BitcoinEvent(
            tx_ref=tx, sequence_index=0, timestamp=TimestampMS(transfer * 1000),
            location=LOCATION_BITCOIN_CASH if both_on_btc else LOCATION_BITCOIN,
            location_label=(cash if both_on_btc else destination) if destination_only else sender,
            event_type=HistoryEventType.RECEIVE if destination_only else HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE, asset=A_BCH if both_on_btc else A_BTC,
            amount=FVal(1),
        ),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=cash),
    ], {(A_BTC, buy): 100, (A_BTC, transfer): 150, (A_BCH, sale): 200},
        method=method, wallet_based_cost_tracking=wallet_based)
    totals = query_pnl_report_summary(database, HistoryEventFilterQuery.make())['totals']
    assert totals['income_taxable_pnl'] == '100'
    assert totals['disposals_taxable_pnl'] == '100'
    with database.conn.read_ctx() as cursor:
        if both_on_btc:
            assert cursor.execute(
                'SELECT 1 FROM event_cost_basis WHERE event_identifier=?', (single_id,),
            ).fetchone() is None
        removed, remaining, lots = cursor.execute(
            'SELECT basis_removed, post_spend_basis_remaining, lots_consumed_json '
            'FROM event_cost_basis WHERE event_identifier=?', (sale_id,),
        ).fetchone()
        assert (removed, remaining) == ('100', '0')
        assert json.loads(lots)[0]['lot_id'] == str(buy_id)
    if destination_only or both_on_btc:
        btc_sale, = run_cost_basis(database, [
            history_event(sale + 1, LOCATION_BITCOIN, HistoryEventType.SPEND, asset=A_BTC,
                          amount=1, location_label=destination),
        ], {(A_BTC, Timestamp(sale + 1)): 200})
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis '
                'WHERE event_identifier=?', (btc_sale,),
            ).fetchone() == ('100', '0')


@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('reverse_chains', [False, True])
@pytest.mark.parametrize(('first', 'second', 'outgoing'), [
    ('AB', 'A', False),
    ('AB', 'B', False),
    ('ABC', 'AB', False),
    ('AB', 'BC', False),
    ('AB', 'BC', True),
])
def test_prefork_mixed_bitcoin_payment(
        database: DBHandler,
        wallet_based: bool,
        reverse_chains: bool,
        first: str,
        second: str,
        outgoing: bool,
) -> None:
    """A and optionally C each fund half a unit at B. Only the other half is external.

    Both chains can see the same transfer, or each can see a different one. Reversing
    the payment also checks the disposed quantity when B is the sender.
    """
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    transfer = Timestamp(BTC_BCH_FORK_TS - MONTH_IN_SECONDS)
    buy, sale = Timestamp(transfer - 1), Timestamp(BTC_BCH_FORK_TS + 1)
    addresses = {
        'A': BTCAddress('1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'),
        'B': BTCAddress('1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'),
        'C': BTCAddress('1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH'),
    }
    btc, bch = BitcoinManager(database), BitcoinCashManager(database)
    for manager, tracked in zip(
        (bch, btc) if reverse_chains else (btc, bch), (first, second), strict=True,
    ):
        manager.tracked_accounts_set = frozenset(addresses[key] for key in tracked)
    owned = btc.tracked_accounts_set | bch.tracked_accounts_set
    # C's transfer comes first and has the same amount as A's.
    inputs = {addresses[key]: FVal(1) for key in 'CA' if addresses[key] in owned}
    amount = len(inputs)
    inputs[BTCAddress('1BoatSLRHtKNngkdXEeobR76b53LETtpyT')] = FVal(amount)
    outputs = {
        addresses['B']: FVal(amount),
        BTCAddress('1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa'): FVal(amount),
    }
    if outgoing:
        inputs, outputs = outputs, inputs

    purchases = []
    for address, value in inputs.items():
        if address in owned:
            owner = btc if address in btc.tracked_accounts_set else bch
            purchases.append(history_event(
                buy, owner.location, HistoryEventType.RECEIVE, asset=owner.asset,
                amount=value, location_label=address,
            ))
    tx = BitcoinTx(
        'ab' * 32, transfer, 470000, FVal(0),
        [BtcTxIO(value, None, address, BtcTxIODirection.INPUT, i)
         for i, (address, value) in enumerate(inputs.items())],
        [BtcTxIO(value, None, address, BtcTxIODirection.OUTPUT, i)
         for i, (address, value) in enumerate(outputs.items())],
    )
    run_cost_basis(database, [
        *purchases, *btc.decode_transaction(tx), *bch.decode_transaction(tx),
        *(history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                        amount=value, location_label=address)
          for address, value in outputs.items() if address in owned),
    ], {(A_BTC, buy): 100, (A_BTC, transfer): 150, (A_BCH, sale): 200},
        wallet_based_cost_tracking=wallet_based)
    report = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert report['totals']['income_taxable_pnl'] == str(175 * amount)
    assert report['totals']['disposals_taxable_pnl'] == str(100 * amount)
    assert report['totals']['num_unpriced_events'] == 0
    assert report['health']['open_data_issues']['total'] == 0
    assert sum(
        FVal(asset['amount_disposed'])
        for account in report['breakdowns']['by_account'] for asset in account['assets']
    ) == FVal('1.5') * amount
    with database.conn.read_ctx() as cursor:
        rows = load_cost_basis_event_rows(cursor, HistoryEventFilterQuery.make())
        external = HistoryEventType.SPEND if outgoing else HistoryEventType.RECEIVE
        assert [
            row.amount for row in rows
            if row.timestamp_ms == transfer * 1000 and row.event_type == external
        ] == [FVal('0.5') * amount]
        sales = cursor.execute(
            'SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis '
            'WHERE timestamp=? ORDER BY id', (sale * 1000,),
        ).fetchall()
        assert sum(FVal(basis) for basis, _ in sales) == 125 * amount
        assert sales[-1][1] == '0'


@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('reverse_chains', [False, True])
@pytest.mark.parametrize(('first', 'second', 'with_fee'), [
    ('ABCD', 'AC', False),
    ('ABCD', 'BD', False),
    ('ABCD', 'AB', False),
    ('ABCD', 'AC', True),
    ('BCD', 'AB', False),  # Only B is shared. A pays D across the two decoders.
    ('AC', 'BD', True),  # Both sides aggregate their two counterparties.
    ('ABC', 'D', False),
    ('A', 'BCD', False),
])
def test_prefork_many_to_many(
        database: DBHandler,
        wallet_based: bool,
        reverse_chains: bool,
        first: str,
        second: str,
        with_fee: bool,
) -> None:
    """A and C fund B and D. The choice of tracked wallets must not create income."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, transfer, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-2, -1, 1))
    addresses = {
        'A': BTCAddress('1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'),
        'B': BTCAddress('1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'),
        'C': BTCAddress('1BoatSLRHtKNngkdXEeobR76b53LETtpyT'),
        'D': BTCAddress('1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa'),
    }
    inputs = {addresses[key]: FVal(1) for key in 'AC'}
    outputs = {addresses[key]: FVal(1) for key in 'BD'}
    fee = FVal('0.01') if with_fee else FVal(0)
    tx = BitcoinTx('ab' * 32, transfer, 470000, 2 * fee, [], [])
    btc, bch = BitcoinManager(database), BitcoinCashManager(database)
    for manager, tracked in zip(
        (bch, btc) if reverse_chains else (btc, bch), (first, second), strict=True,
    ):
        manager.tracked_accounts_set = frozenset(addresses[key] for key in tracked)
    purchases = []
    for address, amount in inputs.items():
        manager = btc if address in btc.tracked_accounts_set else bch
        purchases.append(history_event(
            buy, manager.location, HistoryEventType.RECEIVE, asset=manager.asset,
            amount=amount + fee, location_label=address,
        ))

    legs = []
    for manager in (btc, bch):
        fees, adjusted = manager._maybe_create_fee_events(
            tx, {address: amount + fee for address, amount in inputs.items()},
        )
        decoded = manager._decode_many_to_many_transfers(tx, adjusted, outputs)
        for index, event in enumerate(fees + decoded):
            event.sequence_index = index
            legs.append(event)
    *_, sale1, sale2 = run_cost_basis(database, [
        *purchases,
        *legs,
        *(history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                        amount=1, location_label=address) for address in outputs),
    ], {(A_BTC, buy): 100, (A_BTC, transfer): 150, (A_BCH, sale): 200},
        wallet_based_cost_tracking=wallet_based)
    totals = query_pnl_report_summary(database, HistoryEventFilterQuery.make())['totals']
    assert FVal(totals['income_taxable_pnl']) == 200 * (1 + fee)
    assert totals['disposals_taxable_pnl'] == '200'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_removed, post_spend_basis_remaining FROM event_cost_basis '
            'WHERE event_identifier IN (?, ?) ORDER BY id', (sale1, sale2),
        ).fetchall() == [('100', '0' if wallet_based else '100'), ('100', '0')]


@pytest.mark.parametrize('counterparty', ['reciprocal', 'different', 'multiple', 'missing'])
def test_prefork_reciprocal_counterparties(database: DBHandler, counterparty: str) -> None:
    """The same amount in one transaction is not enough to turn a payment into a transfer."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, transfer, sale = (Timestamp(BTC_BCH_FORK_TS + n) for n in (-2, -1, 1))
    sender = BTCAddress('1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7')
    external = BTCAddress('1BoatSLRHtKNngkdXEeobR76b53LETtpyT')
    _, _, _, sold = run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                      amount=1, location_label=sender),
        BitcoinEvent(
            tx_ref=(tx := BTCTxId('dd' * 32)), sequence_index=0,
            timestamp=(at := TimestampMS(transfer * 1000)), location=LOCATION_BITCOIN,
            location_label=sender, event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE, asset=A_BTC, amount=FVal(1),
            counterparty_addresses=[BTCAddress('1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu')],
        ),
        BitcoinEvent(
            tx_ref=tx, sequence_index=0, timestamp=at, location=LOCATION_BITCOIN_CASH,
            location_label=(recipient := 'bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a'),
            event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH, amount=FVal(1), counterparty_addresses={
                'reciprocal': [sender],
                'different': [external],
                'multiple': [sender, external],
                'missing': [],
            }[counterparty],
        ),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=recipient),
    ], {(A_BTC, buy): 100, (A_BTC, transfer): 150, (A_BCH, sale): 200},
        method=CostBasisMethod.ACB, wallet_based_cost_tracking=True)
    totals = query_pnl_report_summary(database, HistoryEventFilterQuery.make())['totals']
    assert totals['income_taxable_pnl'] == ('100' if counterparty == 'reciprocal' else '250')
    assert totals['disposals_taxable_pnl'] == '100'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE event_identifier=?', (sold,),
        ).fetchone()[0] == ('100' if counterparty == 'reciprocal' else '150')


def _replacement_transfer_events(
        first: Timestamp,
        second: Timestamp,
        spend: Timestamp,
        transfer: Timestamp,
        sale: Timestamp,
        sender: str,
        destination: str,
        btc_transfer: bool,
) -> list[HistoryBaseEntry]:
    """Only BCH spends the first unit before the shared half-unit transfer."""
    tx = BTCTxId('77' * 32)
    return [
        *(history_event(at, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                        amount=1, location_label=sender) for at in (first, second)),
        history_event(spend, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=sender),
        BitcoinEvent(
            tx_ref=tx, sequence_index=0, timestamp=TimestampMS(transfer * 1000),
            location=LOCATION_BITCOIN, location_label=sender,
            event_type=HistoryEventType.TRANSFER if btc_transfer else HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE, asset=A_BTC, amount=FVal('0.5'),
            notes=f'Transfer 0.5 BTC to {destination}' if btc_transfer else None,
        ),
        BitcoinEvent(
            tx_ref=tx, sequence_index=0, timestamp=TimestampMS(transfer * 1000),
            location=LOCATION_BITCOIN_CASH, location_label=sender,
            event_type=HistoryEventType.TRANSFER, event_subtype=HistoryEventSubType.NONE,
            asset=A_BCH, amount=FVal('0.5'), notes=f'Transfer 0.5 BCH to {destination}',
        ),
        *(history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                        amount='0.5', location_label=address)
          for address in (sender, destination)),
    ]


@pytest.mark.parametrize('btc_transfer', [False, True])
@pytest.mark.parametrize('buy_after_spend', [False, True])
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
def test_prefork_replacement_transfer(
        database: DBHandler,
        btc_transfer: bool,
        buy_after_spend: bool,
        checkpoint_interval: int,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An owned transfer moves the remaining BCH basis even if BTC spent a different lot."""
    monkeypatch.setattr(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    first, second, spend, transfer, sale = (
        Timestamp(BTC_BCH_FORK_TS + n) for n in (-5, -2 if buy_after_spend else -4, -3, -1, 1)
    )
    sender = '1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'
    destination = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    events = _replacement_transfer_events(
        first, second, spend, transfer, sale, sender, destination, btc_transfer,
    )
    _, replacement, *_, sale1, sale2 = run_cost_basis(database, events, prices := {
        (A_BTC, first): 100, (A_BTC, second): 300, (A_BTC, spend): 400, (A_BCH, sale): 400,
    }, wallet_based_cost_tracking=True)

    def check_sales() -> None:
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT basis_removed, post_spend_basis_remaining, '
                "json_extract(lots_consumed_json, '$[0].lot_id') FROM event_cost_basis "
                'WHERE event_identifier IN (?, ?)', (sale1, sale2),
            ).fetchall() == [('150', '0', str(replacement))] * 2

    check_sales()
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=transfer * 1000, include_balances=False)
    run_cost_basis(database, price_map=prices)
    check_sales()


@pytest.mark.parametrize('btc_transfer', [False, True])
@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('missing_replacement', [False, True])
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
def test_prefork_replacement_acb_prices(
        database: DBHandler,
        btc_transfer: bool,
        wallet_based: bool,
        missing_replacement: bool,
        checkpoint_interval: int,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both sales depend only on the replacement price, including after checkpoint replay."""
    monkeypatch.setattr(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    first, second, spend, transfer, sale = (
        Timestamp(BTC_BCH_FORK_TS + n) for n in (-5, -2, -3, -1, 1)
    )
    sender = '1KAt6STtisWMMVo5XGdos9P7DBNNsFfjx7'
    destination = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    events = _replacement_transfer_events(
        first, second, spend, transfer, sale, sender, destination, btc_transfer,
    )
    original, replacement, *_, sale1, sale2 = run_cost_basis(database, events, prices := {
        (A_BTC, first if missing_replacement else second): 300,
        (A_BTC, spend): 400, (A_BCH, sale): 400,
    }, CostBasisMethod.ACB, wallet_based_cost_tracking=wallet_based)

    def check_sales() -> None:
        for address, sold in ((sender, sale1), (destination, sale2)):
            sale_filter = HistoryEventFilterQuery.make(from_ts=sale, location_labels=[address])
            dependencies = PnlPriceDependencies()
            assert len(query_pnl_report_open_issue_ids(
                database, sale_filter, price_dependencies=dependencies,
            )) == int(missing_replacement)
            assert dependencies.impact(original) is None
            if missing_replacement:
                assert dependencies.impact(replacement) == {
                    'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
                }
            assert query_pnl_report_summary(database, sale_filter)['totals']['basis_removed'] == (
                '0' if missing_replacement else '150'
            )

    check_sales()
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=transfer * 1000, include_balances=False)
    run_cost_basis(database, price_map=prices)
    check_sales()


@pytest.mark.parametrize('wallet_based', [False, True])
@pytest.mark.parametrize('drained', [False, True])
@pytest.mark.parametrize('checkpoint_interval', [1, 10_000])
@pytest.mark.parametrize('refill_before_fork', [False, True])
def test_prefork_acb_drain(
        database: DBHandler,
        wallet_based: bool,
        drained: bool,
        refill_before_fork: bool,
        checkpoint_interval: int,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a full reconciliation drain ends the previous average's price dependencies."""
    monkeypatch.setattr(
        'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', checkpoint_interval,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy, spend, debit, refill, sale = (
        Timestamp(BTC_BCH_FORK_TS + n) for n in (-4, -3, -2, -1 if refill_before_fork else 1, 2)
    )
    address = '1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu'
    missing, *_, sold = run_cost_basis(database, [
        history_event(buy, LOCATION_BITCOIN, HistoryEventType.RECEIVE, asset=A_BTC,
                      amount=1, location_label=address),
        history_event(spend, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount='0.5', location_label=address),
        *(history_event(debit, location, HistoryEventType.SPEND, asset=asset,
                        amount='0.5' if drained else '0.25', location_label=address)
          for location, asset in ((LOCATION_BITCOIN, A_BTC), (LOCATION_BITCOIN_CASH, A_BCH))),
        history_event(refill, LOCATION_BITCOIN_CASH, HistoryEventType.RECEIVE, asset=A_BCH,
                      amount=1, location_label=address),
        history_event(sale, LOCATION_BITCOIN_CASH, HistoryEventType.SPEND, asset=A_BCH,
                      amount=1, location_label=address),
    ], prices := {
        (A_BTC, spend): 200, (A_BTC, debit): 200, (A_BCH, sale): 400,
        (A_BTC if refill_before_fork else A_BCH, refill): 300,
    }, CostBasisMethod.ACB, wallet_based_cost_tracking=wallet_based)
    sale_filter = HistoryEventFilterQuery.make(from_ts=sale)

    def check_sale() -> None:
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, sale_filter, price_dependencies=dependencies,
        )) == int(not drained)
        assert dependencies.impact(missing) == (None if drained else {
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sold],
        })
        assert query_pnl_report_summary(database, sale_filter)['totals']['basis_removed'] == (
            '300' if drained else '240'
        )

    check_sale()
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, from_ts=refill * 1000, include_balances=False)
    run_cost_basis(database, price_map=prices)
    check_sale()
