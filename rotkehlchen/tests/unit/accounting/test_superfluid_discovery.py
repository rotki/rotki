"""Reconcile indexed CFA evidence with real transaction persistence and edited history."""
from dataclasses import replace
from typing import TYPE_CHECKING, Final
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.chain.evm.decoding.superfluid.constants import COVERAGE_PREFIX
from rotkehlchen.chain.evm.decoding.superfluid.discovery import discover_flows
from rotkehlchen.chain.evm.transactions import EvmTransactions
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.tests.unit.accounting.test_superfluid import (
    _balance,
    _flow,
    _index,
    _pnl,
    _replay,
    _setup,
)
from rotkehlchen.tests.unit.decoders.test_superfluid_archive import USDC
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import ChainID, Price, SupportedBlockchain, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_discovery_imports_missing_start(database: DBHandler) -> None:
    """A third-party start discovered from a known closure must work on the first sync."""
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000020, '0')
    history = DBHistoryEvents(database)
    inquirer = Mock(chain_id=ChainID.ARBITRUM_ONE)
    transactions = EvmTransactions(inquirer, database)
    logs = []
    fetched = {}
    for event, point in ((start, opening), (stop, closing)):
        log = dict(
            point['logs'][0], blockNumber=point['block'], logIndex=0,
            transactionHash=point['logs'][0]['tx'],
        )
        logs.append(log)
        fetched[event.tx_ref] = (replace(
            make_ethereum_transaction(event.tx_ref, point['timestamp']),
            chain_id=ChainID.ARBITRUM_ONE, block_number=point['block'],
        ), {'transactionHash': str(event.tx_ref), 'contractAddress': None, 'logs': [log]})

    known, receipt = fetched.pop(stop.tx_ref)
    with database.user_write() as cursor:
        transactions.dbevmtx.add_transactions(cursor, [known], TEST_ADDR2)
        transactions.dbevmtx.add_or_ignore_receipt_data(cursor, ChainID.ARBITRUM_ONE, receipt)
        history.add_history_event(cursor, stop)

    inquirer.get_block_timestamp.return_value = closing['timestamp']
    inquirer.get_logs.side_effect = [[], logs]
    with patch.object(transactions, 'fetch_transaction_batch', return_value=fetched) as fetch:
        assert discover_flows(transactions, TEST_ADDR2, closing['block'])
        fetch.assert_called_once_with([start.tx_ref])

    with database.user_write() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evmtx_receipts').fetchone()[0] == 2
        history.add_history_event(cursor, start)
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000020)) == 20


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_purge_during_discovery(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, start)
    _index(database, TEST_ADDR2, [opening])
    inquirer = Mock(chain_id=ChainID.ARBITRUM_ONE)
    transactions = EvmTransactions(inquirer, database)

    def purge(*_args: object, **_kwargs: object) -> int:
        with database.user_write() as cursor:
            transactions.dbevmtx.delete_evm_transaction_data(
                cursor, SupportedBlockchain.ARBITRUM_ONE,
            )
        return 1700000001

    inquirer.get_block_timestamp.side_effect = purge
    inquirer.get_logs.side_effect = [[], []]
    assert discover_flows(transactions, TEST_ADDR2, opening['block'] + 1)
    inquirer.get_block_timestamp.assert_called_once()
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM key_value_cache WHERE name GLOB ?', (COVERAGE_PREFIX + '*',),
        ).fetchone() is None


@pytest.mark.parametrize('arbitrum_one_accounts', [[USDC, TEST_ADDR2]])
@pytest.mark.parametrize('mapped', [True, False])
def test_receiver_can_resync_after_sender_removal(database: DBHandler, mapped: bool) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000100, '0')
    chain: Final = SupportedBlockchain.ARBITRUM_ONE
    with database.user_write() as cursor:
        for event in (start, stop):
            event.location_label = USDC  # The decoder prefers the tracked sender.
            if mapped:
                DBEvmTx(database).add_transactions(cursor, [replace(
                    make_ethereum_transaction(event.tx_ref, Timestamp(event.timestamp // 1000)),
                    chain_id=ChainID.ARBITRUM_ONE,
                )], USDC)
            DBHistoryEvents(database).add_history_event(cursor, event)
    _index(database, USDC, [opening, closing])
    with database.user_write() as cursor:
        database.remove_single_blockchain_accounts(cursor, chain, [USDC])

    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000050)) == 50


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('customized', [False, True])
def test_unindexed_edit_remains_a_gap(database: DBHandler, customized: bool) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    change, _ = _flow(token, 1700000010, '2')
    stop, closing = _flow(token, 1700000020, '0')
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        history.add_history_events(cursor, [start, stop])
        change.identifier = history.add_history_event(cursor, change)
    GlobalDBHandler.add_historical_prices([HistoricalPrice(
        token, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(1700000020), Price(ONE),
    )])
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    with database.user_write() as cursor:
        if customized:
            change.notes = 'Edited change'
            history.edit_history_event(cursor, change, HistoryMappingState.CUSTOMIZED)
        else:
            database.add_to_ignored_action_ids(cursor, [change.group_identifier])
    _replay(database, change.timestamp)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000015)) == 10
    assert _pnl(database, 1700000000, 1700000020)['total_realized_pnl'] == '0'
