from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.ordering import order_evm_blocks
from rotkehlchen.constants.assets import A_DAI, A_ETH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import ChainID, CostBasisMethod, Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


@pytest.mark.accounting_update
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('receive_hash_first', [False, True])
@pytest.mark.parametrize('insert_sale_first', [False, True])
def test_distinct_blocks_at_same_timestamp(
        database: DBHandler,
        method: CostBasisMethod,
        receive_hash_first: bool,
        insert_sale_first: bool,
) -> None:
    """An earlier block funds the sale, regardless of hash order or import order."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    t = Timestamp(1768823100)
    txs = [replace(
        make_ethereum_transaction(tx_hash=prefix * 32, timestamp=t),
        chain_id=ChainID.ARBITRUM_ONE, from_address=sender, to_address=recipient,
        block_number=10 + index, value=10 ** 18,
    ) for index, (sender, recipient, prefix) in enumerate((
        (TEST_ADDR2, TEST_ADDR1, b'A' if receive_hash_first else b'Z'),
        (TEST_ADDR1, TEST_ADDR2, b'Z' if receive_hash_first else b'A'),
    ))]
    receipt, sale = [make_evm_event(
        t, kind, asset=A_ETH, location=LOCATION_ARBITRUM_ONE,
        tx_ref=tx.tx_hash, location_label=TEST_ADDR1, address=TEST_ADDR2,
    ) for tx, kind in zip(txs, (HistoryEventType.RECEIVE, HistoryEventType.SPEND), strict=True)]
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, txs, relevant_address=TEST_ADDR1)
        for event in ((sale, receipt) if insert_sale_first else (receipt, sale)):
            event.identifier = DBHistoryEvents(database).add_history_event(cursor, event)

    run_cost_basis(database, price_map={(A_ETH, t): 10}, method=method)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT basis_removed, proceeds, realized_pnl FROM event_cost_basis "
            "WHERE event_identifier=? AND direction='spend'", (sale.identifier,),
        ).fetchone() == ('10', '10', '0')
    assert all(
        issue.kind != IssueKind.MISSING_COST_BASIS
        for issue in DataIssuesManager(database).list_issues()
    )


@pytest.mark.parametrize('case', [
    'distinct', 'same', 'missing', 'placeholder', 'edited', 'subsecond', 'other',
])
def test_order_preserves_whole_groups(database: DBHandler, case: str) -> None:
    """Only move comparable groups. An unrelated chain retains its slot between them."""
    t = Timestamp(1770000000)
    late_tx = replace(
        make_ethereum_transaction(tx_hash=b'A' * 32, timestamp=t),
        chain_id=ChainID.ARBITRUM_ONE, block_number=12,
    )
    early_tx = replace(
        make_ethereum_transaction(
            tx_hash=b'Z' * 32, timestamp=Timestamp(t - 1) if case == 'edited' else t,
        ),
        chain_id=ChainID.ETHEREUM if case == 'other' else ChainID.ARBITRUM_ONE,
        block_number={'same': 12, 'placeholder': 0}.get(case, 11),
    )
    late = make_evm_event(
        t, HistoryEventType.SPEND, tx_ref=late_tx.tx_hash, location=LOCATION_ARBITRUM_ONE,
    )
    fee = make_evm_event(
        t, HistoryEventType.SPEND, tx_ref=late_tx.tx_hash,
        location=LOCATION_ARBITRUM_ONE, sequence_index=1,
    )
    other = make_evm_event(t, HistoryEventType.RECEIVE, tx_ref=late_tx.tx_hash)
    early = make_evm_event(
        t, HistoryEventType.RECEIVE, tx_ref=early_tx.tx_hash, location=LOCATION_ARBITRUM_ONE,
    )
    events: list[HistoryBaseEntry] = [late, fee, other, early]
    if case == 'subsecond':
        for event in events:
            event.timestamp = TimestampMS(event.timestamp + 1)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(
            cursor, [late_tx] if case == 'missing' else [late_tx, early_tx],
            relevant_address=None,
        )
        order_evm_blocks(cursor, events)
    assert events == (
        [early, other, late, fee] if case == 'distinct' else [late, fee, other, early]
    )


@pytest.mark.accounting_update
def test_same_timestamp_replay(database: DBHandler) -> None:
    """Backfilling a receipt must repair the later sale even if its hash sorts last."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    t = Timestamp(1770000000)
    anchor = make_evm_event(Timestamp(t - 1), HistoryEventType.RECEIVE, asset=A_DAI)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, events=[anchor], price_map={(A_DAI, Timestamp(t - 1)): 1})
    txs = [replace(
        make_ethereum_transaction(tx_hash=prefix * 32, timestamp=t),
        block_number=12 - idx, chain_id=ChainID.ARBITRUM_ONE,
    ) for idx, prefix in enumerate((b'A', b'Z'))]
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, txs, relevant_address=TEST_ADDR1)
    sale, receipt = [make_evm_event(
        t, kind, tx_ref=tx.tx_hash, location=LOCATION_ARBITRUM_ONE,
    ) for tx, kind in zip(txs, (HistoryEventType.SPEND, HistoryEventType.RECEIVE), strict=True)]
    sale_id, = run_cost_basis(database, events=[sale], price_map={(A_ETH, t): 10})
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT realized_pnl FROM event_cost_basis WHERE event_identifier=?', (sale_id,),
        ).fetchone() == ('10',)
        DBHistoryEvents(database).add_history_event(cursor, receipt)

    restored: list[TimestampMS] = []
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price.return_value = Price(FVal(10))
        assert process_cost_basis(
            database, database.msg_aggregator, on_checkpoint_restored=restored.append,
        )
    assert restored == [(t - 1) * 1000 + 1]
    with database.user_write() as cursor:
        assert cursor.execute(
            'SELECT realized_pnl FROM event_cost_basis WHERE event_identifier=?', (sale_id,),
        ).fetchone() == ('0',)
        mark_stale_from_ts(cursor, 0, include_balances=False)

    run_cost_basis(database, price_map={(A_ETH, t): 10, (A_DAI, Timestamp(t - 1)): 1})
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT realized_pnl FROM event_cost_basis WHERE event_identifier=?', (sale_id,),
        ).fetchone() == ('0',)
    assert not any(
        issue.kind == IssueKind.MISSING_COST_BASIS and issue.state == 'open'
        for issue in DataIssuesManager(database).list_issues()
    )
