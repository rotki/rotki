from dataclasses import replace
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset, CryptoAsset
from rotkehlchen.assets.types import AssetType
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.constants.assets import A_ARB, A_DAI, A_ETH, A_WETH_ARB
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.bucket_state import (
    invalidate_swapped_asset_identities,
    make_bucket_key,
)
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.cost_basis_context import get_missing_cost_basis_contexts
from rotkehlchen.history.data_issues.diagnostics import trace_bucket
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.observations import (
    get_wallet_observations,
    record_token_detection_observations,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import ChainID, EventMetricKey, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import EvmTransaction


_TIME: Final = Timestamp(1770000000)


def _parents() -> tuple[EvmTransaction, EvmTransaction]:
    return (
        replace(
            make_ethereum_transaction(tx_hash=b'Z' * 32, timestamp=_TIME),
            chain_id=ChainID.ARBITRUM_ONE, block_number=10,
        ),
        replace(
            make_ethereum_transaction(tx_hash=b'A' * 32, timestamp=_TIME),
            chain_id=ChainID.ARBITRUM_ONE, block_number=11,
        ),
    )


@pytest.mark.parametrize('stop', [False, True])
@pytest.mark.parametrize('sequence', [0, 7])
def test_balance_block_order(database: DBHandler, stop: bool, sequence: int) -> None:
    """The earlier receipt funds the spend. A real shortfall starts only at the spend."""
    early, late = _parents()
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [late, early], relevant_address=TEST_ADDR1)
        spend = history.add_history_event(cursor, make_evm_event(
            _TIME, HistoryEventType.SPEND, '3' if stop else '1',
            location=LOCATION_ARBITRUM_ONE, tx_ref=late.tx_hash,
        ))
        receipt = history.add_history_event(cursor, make_evm_event(
            _TIME, HistoryEventType.RECEIVE, '2', sequence_index=sequence,
            location=LOCATION_ARBITRUM_ONE, tx_ref=early.tx_hash,
        ))
        note = history.add_history_event(cursor, make_evm_event(
            _TIME, HistoryEventType.INFORMATIONAL, '0', sequence_index=sequence + 1,
            location=LOCATION_ARBITRUM_ONE, tx_ref=early.tx_hash,
        ))

    assert receipt is not None and spend is not None and note is not None
    manager = HistoricalBalancesManager(database)
    query = HistoricalBalancesFilterQuery.make(timestamp=_TIME)
    with patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 1):
        for start in (None, TimestampMS(_TIME * 1000)):
            assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
            pending, snapshots, stops = manager.get_balances_at_events([receipt, note, spend])
            assert pending == set()
            assert {key: value.event_identifier for key, value in stops.items()} == (
                {spend: spend} if stop else {}
            )
            assert {key: [entry.amount for entry in entries] for key, entries in snapshots.items()} == {  # noqa: E501
                receipt: [FVal(2)], note: [FVal(2)], spend: [FVal(2 if stop else 1)],
            }
            closing = FVal(2 if stop else 1)
            assert manager.get_balances(query) == (False, {A_ETH: closing})
            assert manager.get_assets_amounts_event_metrics((A_ETH,), _TIME, _TIME) == (
                False, {_TIME: closing},
            )
            processing, series = manager.get_balance_series(query)
            assert processing is False and series is not None and len(series) == 1
            assert series[0].values == ([FVal(2)] if stop else [FVal(2), FVal(1)])
            result = manager.get_historical_netvalue(_TIME, _TIME)
            assert result.processing_required is False
            assert result.processing_stops == int(stop)
            assert list(result.balances.values()) == [{A_ETH.identifier: closing}]
            trace = trace_bucket(
                database, Bucket(LOCATION_ARBITRUM_ONE, TEST_ADDR1, None, A_ETH.identifier),
            )
            assert [row['event_identifier'] for row in trace['rows']] == [receipt, spend]
            assert trace['summary']['stored_balance_mismatches'] == 0
            assert trace['summary']['stop_row_index'] == (1 if stop else None)
            assert [point.event_identifier for point in manager._get_tracked_wallet_balance_events(
                evm_chain=ChainID.ARBITRUM_ONE, location=LOCATION_ARBITRUM_ONE, address=TEST_ADDR1,
                asset=A_ETH, to_timestamp=TimestampMS(_TIME * 1000),
            )] == [receipt, spend]
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT sequence_index FROM history_events ORDER BY identifier',
                ).fetchall() == [(0,), (sequence,), (sequence + 1,)]
                assert cursor.execute(
                    "SELECT event_identifier FROM event_metrics WHERE metric_key='balance' "
                    'ORDER BY sequence_index, event_identifier',
                ).fetchall() == ([(receipt,)] if stop else [(receipt,), (spend,)])

    with database.user_write() as cursor:
        history.add_history_event(cursor, make_evm_event(
            (later := Timestamp(_TIME + 1)), HistoryEventType.RECEIVE,
            location=LOCATION_ARBITRUM_ONE,
        ))
    assert process_historical_balances(
        database, database.msg_aggregator, from_ts=TimestampMS(later * 1000),
    )
    query = HistoricalBalancesFilterQuery.make(timestamp=later)
    assert manager.get_balances(query) == (False, {A_ETH: FVal(2)})
    assert process_historical_balances(database, database.msg_aggregator)
    assert manager.get_balances(query) == (False, {A_ETH: FVal(2)})


@pytest.mark.parametrize('case', [
    'distinct', 'same', 'missing', 'placeholder', 'edited', 'subsecond', 'other',
])
def test_block_order_scope(database: DBHandler, case: str) -> None:
    """A different chain retains its slot. Only fully comparable blocks are sorted."""
    early, late = _parents()
    early = replace(
        early,
        chain_id=ChainID.ETHEREUM if case == 'other' else ChainID.ARBITRUM_ONE,
        block_number={'same': 11, 'placeholder': 0}.get(case, 10),
        timestamp=Timestamp(_TIME - 1) if case == 'edited' else _TIME,
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(
            cursor, [late] if case == 'missing' else [late, early], relevant_address=None,
        )
        events = [
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, '4',
                location=LOCATION_ARBITRUM_ONE, tx_ref=late.tx_hash,
            ),
            make_evm_event(_TIME, HistoryEventType.RECEIVE, '3', tx_ref=late.tx_hash),
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, '2',
                location=LOCATION_ARBITRUM_ONE, tx_ref=early.tx_hash,
            ),
        ]
        if case == 'subsecond':
            for event in events:
                event.timestamp = TimestampMS(event.timestamp + 1)
        DBHistoryEvents(database).add_history_events(cursor, events)

    assert process_historical_balances(database, database.msg_aggregator)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT metric_value FROM event_metrics WHERE metric_key='balance' "
            "ORDER BY sequence_index, event_identifier",
        ).fetchall() == [('2' if case == 'distinct' else '4',), ('3',), ('6',)]


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
@pytest.mark.parametrize('interleaved', [False, True])
def test_profit_split_before_later_block(database: DBHandler, interleaved: bool) -> None:
    """After splitting a withdrawal, both its principal and reward fund the next block."""
    early, late = _parents()
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [early, late], relevant_address=TEST_ADDR1)
        history.add_history_events(cursor, [
            make_evm_event(
                Timestamp(_TIME - 2), HistoryEventType.RECEIVE, '5',
                location=LOCATION_ARBITRUM_ONE,
            ),
            make_evm_event(
                Timestamp(_TIME - 1), HistoryEventType.DEPOSIT, '5',
                HistoryEventSubType.DEPOSIT_TO_PROTOCOL, location=LOCATION_ARBITRUM_ONE,
                counterparty='lending',
            ),
            make_evm_event(
                _TIME, HistoryEventType.SPEND, '6', location=LOCATION_ARBITRUM_ONE,
                tx_ref=late.tx_hash,
            ),
            make_evm_event(
                _TIME, HistoryEventType.WITHDRAWAL, '6',
                HistoryEventSubType.WITHDRAW_FROM_PROTOCOL, location=LOCATION_ARBITRUM_ONE,
                tx_ref=early.tx_hash, sequence_index=4, counterparty='lending',
            ),
        ])
        if interleaved:
            history.add_history_events(cursor, [
                make_evm_event(
                    _TIME, HistoryEventType.SPEND, location=LOCATION_ARBITRUM_ONE,
                    tx_ref=late.tx_hash, sequence_index=1,
                ),
                make_evm_event(_TIME, HistoryEventType.RECEIVE, '3', sequence_index=2),
                make_evm_event(
                    _TIME, HistoryEventType.RECEIVE, location=LOCATION_ARBITRUM_ONE,
                    tx_ref=early.tx_hash, sequence_index=3,
                ),
            ])

    for start in (None, TimestampMS(_TIME * 1000), None):
        with patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 1):
            assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                "SELECT metric_value FROM event_metrics WHERE metric_key='balance' "
                'AND protocol IS NULL AND timestamp=? ORDER BY sequence_index, event_identifier',
                (_TIME * 1000,),
            ).fetchall() == (
                [('1',), ('2',), ('3',), ('7',), ('1',), ('0',)] if interleaved else
                [('1',), ('6',), ('0',)]
            )
            assert cursor.execute('SELECT 1 FROM bucket_processing_stops').fetchone() is None
            assert cursor.execute(
                "SELECT amount FROM history_events WHERE subtype='reward'",
            ).fetchall() == [('1',)]


def test_later_block_stop_cannot_explain_earlier_shortfall(database: DBHandler) -> None:
    """An earlier missing cost can precede a later stop even when both share a timestamp."""
    early, late = _parents()
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [early, late], relevant_address=TEST_ADDR1)
        history.add_history_event(cursor, make_evm_event(
            Timestamp(_TIME - 1), HistoryEventType.RECEIVE, location=LOCATION_ARBITRUM_ONE,
        ))
        spends = [make_evm_event(
            _TIME, HistoryEventType.SPEND, location=LOCATION_ARBITRUM_ONE, tx_ref=tx.tx_hash,
        ) for tx in (late, early)]
        for spend in spends:
            spend.identifier = history.add_history_event(cursor, spend)

    assert process_historical_balances(database, database.msg_aggregator)
    manager = DataIssuesManager(database)
    for spend in spends:
        assert spend.identifier is not None
        manager.write_issue(
            IssueKind.MISSING_COST_BASIS, location=LOCATION_ARBITRUM_ONE,
            location_label=TEST_ADDR1, protocol=None, asset=A_ETH.identifier,
            ts_start=spend.timestamp, ts_end=spend.timestamp,
            payload={
                'event_identifier': spend.identifier, 'group_identifier': spend.group_identifier,
                'requested_amount': '1', 'covered_amount': '0',
                'uncovered_amount': '1', 'fallback_basis': '0',
            },
        )

    key = make_bucket_key(LOCATION_ARBITRUM_ONE, TEST_ADDR1, '', A_ETH.identifier)
    with database.conn.read_ctx() as cursor:
        context = get_missing_cost_basis_contexts(cursor, [key])[key]
        assert context['first_shortfall']['event_identifier'] == spends[1].identifier
        assert context['balance_stop'] is not None
        assert context['balance_stop']['event_identifier'] == spends[0].identifier
        assert context['balance_stop']['applies_to_first_shortfall'] is False


def test_partial_parent_backfill(database: DBHandler) -> None:
    """A missing parent in another asset still affects the chain's entire timestamp."""
    early, late = _parents()
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [early, late], relevant_address=TEST_ADDR1)
        history.add_history_events(cursor, [
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, '4', location=LOCATION_ARBITRUM_ONE,
                tx_ref=late.tx_hash,
            ),
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, '2', location=LOCATION_ARBITRUM_ONE,
                tx_ref=early.tx_hash, sequence_index=2,
            ),
        ])
        note = history.add_history_event(cursor, make_evm_event(
            _TIME, HistoryEventType.INFORMATIONAL, '0', location=LOCATION_ARBITRUM_ONE,
            tx_ref=early.tx_hash, sequence_index=3,
        ))

    assert note is not None
    manager = HistoricalBalancesManager(database)
    assert process_historical_balances(database, database.msg_aggregator)
    assert manager.get_balances_at_events([note])[1][note][0].amount == FVal(2)
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM event_metrics WHERE metric_key=?',
            (EventMetricKey.REPLAY_POSITION.serialize(),),
        ).fetchone() == (1,)
        history.add_history_event(cursor, make_evm_event(
            _TIME, HistoryEventType.RECEIVE, asset=A_DAI, location=LOCATION_ARBITRUM_ONE,
        ))

    assert process_historical_balances(
        database, database.msg_aggregator, from_ts=TimestampMS(_TIME * 1000),
    )
    assert manager.get_balances_at_events([note])[1][note][0].amount == FVal(6)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM event_metrics WHERE metric_key=?',
            (EventMetricKey.REPLAY_POSITION.serialize(),),
        ).fetchone() == (0,)

    trace = trace_bucket(
        database, Bucket(LOCATION_ARBITRUM_ONE, TEST_ADDR1, None, A_ETH.identifier),
    )
    assert trace['summary']['stored_balance_mismatches'] == 0
    assert [row['balance_after'] for row in trace['rows']] == ['4', '6']


@pytest.mark.parametrize('db_settings', [{'auto_create_profit_events': True}])
def test_profit_split_moves_preceding_slots(database: DBHandler) -> None:
    """A new reward can sort after an unrelated chain even when the original leg came first."""
    early, late = _parents()
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [early, late], relevant_address=TEST_ADDR1)
        DBHistoryEvents(database).add_history_events(cursor, [
            make_evm_event(
                Timestamp(_TIME - 2), HistoryEventType.RECEIVE, '5',
                location=LOCATION_ARBITRUM_ONE,
            ),
            make_evm_event(
                Timestamp(_TIME - 1), HistoryEventType.DEPOSIT, '5',
                HistoryEventSubType.DEPOSIT_TO_PROTOCOL, location=LOCATION_ARBITRUM_ONE,
                counterparty='lending',
            ),
            make_evm_event(
                _TIME, HistoryEventType.WITHDRAWAL, '6',
                HistoryEventSubType.WITHDRAW_FROM_PROTOCOL, location=LOCATION_ARBITRUM_ONE,
                tx_ref=late.tx_hash, counterparty='lending',
            ),
            make_evm_event(_TIME, HistoryEventType.RECEIVE, '3'),
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, '4', location=LOCATION_ARBITRUM_ONE,
                tx_ref=early.tx_hash, sequence_index=2,
            ),
        ])

    with patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 1):
        for _ in range(2):
            assert process_historical_balances(database, database.msg_aggregator)
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    "SELECT metric_value FROM event_metrics WHERE metric_key='balance' "
                    'AND protocol IS NULL AND timestamp=? '
                    'ORDER BY sequence_index, event_identifier', (_TIME * 1000,),
                ).fetchall() == [('3',), ('4',), ('5',), ('10',)]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('replaced', [False, True])
def test_replay_position_is_not_a_balance(database: DBHandler, replaced: bool) -> None:
    """Moving a note must not create wallet evidence or invalidate an upgraded asset again."""
    early, late = _parents()
    asset = A_ARB
    if replaced:
        asset = Asset('before-upgrade')
        GlobalDBHandler.add_asset(CryptoAsset.initialize(
            identifier=asset.identifier, name=asset.identifier, symbol=asset.identifier,
            asset_type=AssetType.OWN_CHAIN, swapped_for=CryptoAsset(A_ARB.identifier),
        ))

    with database.user_write() as cursor:
        if replaced:
            database.add_asset_identifiers(cursor, [asset.identifier])
        DBEvmTx(database).add_transactions(cursor, [late, early], relevant_address=TEST_ADDR1)
        DBHistoryEvents(database).add_history_events(cursor, [
            make_evm_event(
                _TIME, HistoryEventType.RECEIVE, location=LOCATION_ARBITRUM_ONE,
                tx_ref=late.tx_hash, asset=A_WETH_ARB,
            ),
            make_evm_event(
                _TIME, HistoryEventType.INFORMATIONAL, '0', sequence_index=7,
                location=LOCATION_ARBITRUM_ONE, tx_ref=early.tx_hash, asset=asset,
            ),
        ])

    assert process_historical_balances(database, database.msg_aggregator)
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT sequence_index FROM event_metrics WHERE metric_key=?',
            (EventMetricKey.REPLAY_POSITION.serialize(),),
        ).fetchall() == [(0,)]
        assert invalidate_swapped_asset_identities(cursor) is False
        record_token_detection_observations(
            write_cursor=cursor, blockchain=SupportedBlockchain.ARBITRUM_ONE,
            address=TEST_ADDR1, amounts={}, previous_assets=(),
            queried_assets=(A_ARB.identifier, A_WETH_ARB.identifier), observed_at=_TIME,
        )

    assert set(get_wallet_observations(database)) == {
        (LOCATION_ARBITRUM_ONE, TEST_ADDR1, A_WETH_ARB.identifier),
    }
