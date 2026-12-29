from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.node_inquirer import RPC_ONLY
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.concurrency import spawn
from rotkehlchen.constants.assets import A_ETH, A_USDC
from rotkehlchen.data_import.evm_csv import ExplorerRow, FileResult, parse_explorer_csv
from rotkehlchen.data_import.importers.evm_transactions import EvmTransactionsImporter
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    TX_INTERNALS_QUERIED,
    HistoryMappingState,
    InternalTxSource,
)
from rotkehlchen.db.filtering import EvmEventFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import DataIntegrityError, InputError, RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.transaction_diagnostics import inspect_transaction
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.fixtures.messages import MockRotkiNotifier
from rotkehlchen.tests.utils.base import BASE_MAINNET_NODE
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    run_cost_basis,
)
from rotkehlchen.tests.utils.decoders import patch_decoder_reload_data
from rotkehlchen.tests.utils.ethereum import wait_until_all_nodes_connected
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    EvmInternalTransaction,
    EvmTransaction,
    EvmTransactionAuthorization,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from rotkehlchen.chain.base.manager import BaseManager
    from rotkehlchen.chain.ethereum.manager import EthereumManager
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash


ACCOUNT: Final = make_evm_address()
RAW_ACCOUNT: Final = str(ACCOUNT).lower()
OTHER: Final = make_evm_address()
RAW_OTHER: Final = str(OTHER).lower()
PARENT_FROM: Final = make_evm_address()
RAW_PARENT_FROM: Final = str(PARENT_FROM).lower()
ROUTER: Final = make_evm_address()
RAW_ROUTER: Final = str(ROUTER).lower()
HASH: Final = make_evm_tx_hash()
BLOCK: Final = 26635626
TIME: Final = Timestamp(1740060599)
AMOUNT: Final = '0.018183899416657803'
WEI: Final = 18183899416657803

# Anonymized BaseScan and Blockscout exports of the same call. The extra empty field is
# present in BaseScan's download even without a PrivateNote header.
ETH_HEADER: Final = (
    '"Transaction Hash","Blockno","UnixTimestamp","DateTime (UTC)","ParentTxFrom",'
    '"ParentTxTo","ParentTxETH_Value","From","TxTo","ContractAddress","Value_IN(ETH)",'
    '"Value_OUT(ETH)","CurrentValue @ $1592.48/ETH","Historical $Price/ETH","Status",'
    '"ErrCode","Type"' + '\r\n'
)
ETH_ROW: Final = (
    f'"{HASH}","{BLOCK}","{TIME}","2025-02-20 14:09:59","{RAW_PARENT_FROM}",'
    f'"{RAW_ROUTER}","0","{RAW_OTHER}","{RAW_ACCOUNT}","","{AMOUNT}",'
    '"0","28.9527683291909","2738.98","0","","call",""' + '\r\n'
)
BS_HEADER: Final = (
    'TxHash,Index,BlockNumber,TxIndex,UnixTimestamp,FromAddress,ToAddress,ContractAddress,'
    'Type,CallType,Gas,GasUsed,Value,Input,Output,ErrCode,Fee\r\n'
)
BS_ROW: Final = (
    f'{HASH},6,{BLOCK},42,2025-02-20 14:09:59.000000Z,{OTHER},{ACCOUNT},,call,call,'
    f'3051,0,{WEI},0x,,,0\r\n'
)
TX_HEADER: Final = (
    'TxHash,BlockNumber,UnixTimestamp,FromAddress,ToAddress,ContractAddress,Type,Value,Fee,'
    'Status,ErrCode,CurrentPrice,TxDateOpeningPrice,TxDateClosingPrice,MethodName\n'
)
TX_ROW: Final = f'{HASH},{BLOCK},{TIME},{ACCOUNT},{ROUTER},,OUT,0,1,ok,,1,1,1,transfer\n'
TOKEN_HEADER: Final = (
    'Transaction Hash,Blockno,UnixTimestamp,DateTime (UTC),From,To,TokenValue,USDValueDayOfTx,'
    'ContractAddress,TokenName,TokenSymbol\n'
)
TOKEN_ROW: Final = f'{HASH},{BLOCK},{TIME},,{OTHER},{ACCOUNT},"8,453",N/A,{ROUTER},Coin,C\n'


def _parent(tx_hash: EVMTxHash = HASH, base: bool = False) -> dict[str, Any]:
    return {
        'tx_hash': tx_hash, 'timestamp': TIME, 'block_number': BLOCK,
        'chain_id': ChainID.BASE if base else ChainID.ETHEREUM,
        'from_address': PARENT_FROM, 'to_address': ROUTER, 'value': 0,
        'gas': 21000, 'gas_price': 1, 'gas_used': 21000, 'input_data': b'', 'nonce': 1,
    }


def _receipt(tx_hash: EVMTxHash = HASH) -> dict[str, Any]:
    return {
        'transactionHash': str(tx_hash), 'contractAddress': None, 'status': 1,
        'type': 2, 'logs': [], 'blockNumber': BLOCK,
    }


def _transfer_log(index: int, amount: int) -> dict[str, Any]:
    return {
        'logIndex': index, 'address': A_USDC.resolve_to_evm_token().evm_address,
        'data': '0x' + amount.to_bytes(32).hex(),
        'topics': ['0x' + topic.hex() for topic in (
            ERC20_OR_ERC721_TRANSFER, address_to_bytes32(OTHER), address_to_bytes32(ACCOUNT),
        )],
    }


@pytest.fixture(autouse=True)
def _no_remote_caches():
    with patch_decoder_reload_data():
        yield


def _events(manager: EvmManager, tx_hash: EVMTxHash = HASH) -> list:
    with manager.transactions.database.conn.read_ctx() as cursor:
        return DBHistoryEvents(manager.transactions.database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[tx_hash]),
        )


@pytest.mark.vcr(match_on=['uri', 'method', 'rpc_body_matcher'])
@pytest.mark.parametrize('base_manager_connect_at_start', [(BASE_MAINNET_NODE,)])
@pytest.mark.parametrize('base_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_base_csv_bridge_rpc_only(
        base_manager: BaseManager,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    """Two public exports of the same Across fill require only the parent, receipt and block."""
    data = Path(__file__).resolve().parents[1] / 'data'
    wait_until_all_nodes_connected([BASE_MAINNET_NODE], base_manager.node_inquirer)
    with patch.object(
        base_manager.node_inquirer, '_try_indexers_reporting_failures', side_effect=AssertionError,
    ):
        result = EvmTransactionsImporter(base_manager, base_accounts[0]).import_csv([
            (data / 'basescan_internal.csv').read_bytes(),
            (data / 'blockscout_internal.csv').read_bytes(),
        ])

    assert result.unique_hashes == result.fetched == 1
    assert result.failed_hashes == result.pending_hashes == []
    assert (result.files[0].imported, result.files[1].duplicates) == (1, 1)
    tx_hash = deserialize_evm_tx_hash('0x0e9cdfa32243c2371bfe343f9f228537c7528ed2d8a126d35ee30cf8a33551f5')  # noqa: E501
    [event] = _events(base_manager, tx_hash)
    assert event.location_label == base_accounts[0]
    assert event.event_type == HistoryEventType.WITHDRAWAL
    assert event.event_subtype == HistoryEventSubType.BRIDGE
    assert event.counterparty == CPT_ACROSS
    assert event.asset == A_ETH
    assert event.amount == FVal('0.018183899416657803')


@pytest.mark.parametrize('base_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('cached', [True, False])
@pytest.mark.parametrize('explorer', [InternalTxSource.ETHERSCAN, InternalTxSource.BLOCKSCOUT])
@pytest.mark.parametrize('outgoing', [True, False])
def test_internal_csv_decoding(
        base_manager: BaseManager,
        cached: bool,
        explorer: InternalTxSource,
        outgoing: bool,
) -> None:
    """An ordinary RPC is sufficient for a Base payment, even after an earlier decode."""
    db = base_manager.transactions.database
    tx = L2WithL1FeesTransaction(**_parent(base=True), l1_fee=123)
    data = (
        ETH_HEADER + ETH_ROW if explorer == InternalTxSource.ETHERSCAN else BS_HEADER + BS_ROW
    )
    if outgoing:
        data = data.replace(
            f'"{RAW_OTHER}","{RAW_ACCOUNT}"', f'"{RAW_ACCOUNT}","{RAW_OTHER}"',
        ).replace(f'"{AMOUNT}","0"', f'"0","{AMOUNT}"').replace(
            f'{OTHER},{ACCOUNT}', f'{ACCOUNT},{OTHER}',
        )

    if cached:
        with db.user_write() as cursor:
            base_manager.transactions.dbevmtx.add_transactions(cursor, [tx], ACCOUNT)
            base_manager.transactions.dbevmtx.add_or_ignore_receipt_data(cursor, ChainID.BASE, _receipt())  # noqa: E501
        assert base_manager.transactions_decoder.get_and_decode_undecoded_transactions() == [HASH]
        assert _events(base_manager) == []

    with (
        patch.object(base_manager.node_inquirer, 'get_transactions_by_hash', return_value=None),
        patch.object(base_manager.node_inquirer, 'get_transaction_by_hash', return_value=(tx, _receipt())) as query,  # noqa: E501
        patch.object(base_manager.node_inquirer, '_try_indexers', side_effect=AssertionError),
        patch.object(base_manager.transactions, 'get_and_ensure_internal_txns_of_parent_in_db', side_effect=AssertionError),  # noqa: E501
    ):
        result = EvmTransactionsImporter(base_manager, ACCOUNT).import_csv([data.encode()])
        assert result.files[0].imported == 1
        assert result.unique_hashes == 1
        assert result.fetched == query.call_count == int(not cached)
        events = _events(base_manager)

    assert len(events) == 1
    event = events[0]
    assert event.event_type == (HistoryEventType.SPEND if outgoing else HistoryEventType.RECEIVE)
    assert event.event_subtype == HistoryEventSubType.NONE
    assert event.location_label == ACCOUNT
    assert event.address == OTHER
    assert event.amount == FVal(AMOUNT)
    inspection = inspect_transaction(db, event.group_identifier)
    assert inspection is not None
    [internal] = inspection['transaction_metadata']['internal_transfers']
    assert internal['source'] == 'csv'
    assert internal['trace_id'] is None
    with db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value, source, trace_id, gas, gas_used FROM evm_internal_transactions',
        ).fetchall() == [(str(WEI), InternalTxSource.CSV.serialize_for_db(), -1, '0', '0')]
        assert cursor.execute(
            'SELECT address FROM evmtx_address_mappings',
        ).fetchall() == [(ACCOUNT,)]
        assert cursor.execute('SELECT value FROM evm_tx_mappings').fetchall() == [(TX_DECODED,)]
        assert cursor.execute('SELECT * FROM used_query_ranges').fetchall() == []
        assert cursor.execute('SELECT l1_fee FROM optimism_transactions').fetchone() == ('123',)


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT, OTHER]])
def test_csv_internal_occurrences_and_trace_sync(ethereum_manager: EthereumManager) -> None:
    manager = ethereum_manager
    db = manager.transactions.database
    tx = EvmTransaction(**_parent())
    reverted = ETH_ROW.replace('"0","","call"', '"1","execution reverted","call"')
    data = (ETH_HEADER + ETH_ROW * 2 + reverted).encode()
    other_side = (ETH_HEADER + ETH_ROW.replace(f'"{AMOUNT}","0"', f'"0","{AMOUNT}"') * 2).encode()
    scout = (BS_HEADER + BS_ROW + BS_ROW.replace(',6,', ',7,')).encode()

    with patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[(tx, _receipt())]) as query:  # noqa: E501
        first = EvmTransactionsImporter(manager, ACCOUNT).import_csv([data, scout])
        assert first.unique_hashes == first.fetched == 1
        assert (first.files[0].imported, first.files[0].skipped) == (2, 1)
        assert first.files[1].duplicates == 2
        assert [x.amount for x in _events(manager)] == [FVal(AMOUNT)] * 2
        for address, export, count in (
            (ACCOUNT, data, 2), (ACCOUNT, (ETH_HEADER + ETH_ROW).encode(), 1),
            (OTHER, other_side, 2),
        ):
            result = EvmTransactionsImporter(manager, address).import_csv([export])
            assert result.fetched == result.files[0].imported == 0
            assert result.files[0].duplicates == count
            assert [x.amount for x in _events(manager)] == [FVal(AMOUNT)] * 2
        query.assert_called_once_with(tx_hashes=[HASH])

    traces = [EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=index,
        from_address=OTHER, to_address=ACCOUNT, value=WEI, gas=3000, gas_used=100,
    ) for index in (6, 7)]
    with db.user_write() as cursor:
        tx_id = tx.get_or_query_db_id(cursor)
        assert {entry[0] for entry in cursor.execute(
            'SELECT address FROM evmtx_address_mappings',
        )} == {ACCOUNT, OTHER}
        assert cursor.execute(
            'SELECT trace_id FROM evm_internal_transactions ORDER BY trace_id',
        ).fetchall() == [(-2,), (-1,)]

    # Repeating a partial sync must leave the unmatched CSV occurrence intact.
    for _ in range(2):
        with patch.object(
            manager.node_inquirer, 'get_transactions_with_source',
            return_value=(iter([traces[:1]]), EvmIndexer.ETHERSCAN),
        ):
            manager.transactions._query_and_save_internal_transactions_for_range(
                address=ACCOUNT,
                period=TimestampOrBlockRange(
                    range_type='blocks', from_value=BLOCK, to_value=BLOCK,
                ),
            )
        stored = manager.transactions.dbevmtx.get_evm_internal_transactions(
            HASH, manager.node_inquirer.blockchain, tx_id, from_address=OTHER, to_address=ACCOUNT,
        )
        assert {(t.trace_id, t.source) for t in stored} == {
            (-1, InternalTxSource.CSV), (6, InternalTxSource.ETHERSCAN),
        }
        assert [x.amount for x in _events(manager)] == [FVal(AMOUNT)] * 2

    with db.user_write() as cursor:
        manager.transactions._replace_internal_transactions_for_parent_hash(
            cursor, HASH, traces, EvmIndexer.BLOCKSCOUT,
        )
        assert cursor.execute('SELECT value FROM evm_tx_mappings').fetchall() == [(TX_INTERNALS_QUERIED,)]  # noqa: E501

    assert manager.transactions_decoder.get_and_decode_undecoded_transactions() == [HASH]
    assert [x.amount for x in _events(manager)] == [FVal(AMOUNT)] * 2
    stored = manager.transactions.dbevmtx.get_evm_internal_transactions(
        HASH, manager.node_inquirer.blockchain, tx_id,
    )
    assert [(t.trace_id, t.source) for t in stored] == [
        (6, InternalTxSource.BLOCKSCOUT), (7, InternalTxSource.BLOCKSCOUT),
    ]
    again = EvmTransactionsImporter(manager, ACCOUNT).import_csv([
        (ETH_HEADER + ETH_ROW * 3).encode(),
    ])
    assert again.files[0].duplicates == 3
    assert [x.amount for x in _events(manager)] == [FVal(AMOUNT)] * 2


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_paginated_sync_and_full_replacement(ethereum_manager: EthereumManager) -> None:
    """Address pages replace only matched CSV rows. Only a full trace supersedes the rest."""
    txs = ethereum_manager.transactions
    parent = EvmTransaction(**_parent())
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (parent, _receipt()),
    ]):
        EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (BS_HEADER + BS_ROW * 2 + BS_ROW.replace(str(WEI), '1')).encode(),
        ])

    with txs.database.user_write() as cursor:
        tx_id = parent.get_or_query_db_id(cursor)
        with pytest.raises(DataIntegrityError, match='empty result'):
            txs._replace_internal_transactions_for_parent_hash(
                cursor, HASH, [], EvmIndexer.BLOCKSCOUT,
            )

    calls = [EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=index,
        from_address=OTHER, to_address=ACCOUNT, value=WEI, gas=3000, gas_used=100,
    ) for index in (0, 1)]
    with patch.object(
        ethereum_manager.node_inquirer, 'get_transactions_with_source',
        return_value=(iter([calls[:1], calls[1:]]), EvmIndexer.ETHERSCAN),
    ):
        txs._query_and_save_internal_transactions_for_range(
            address=ACCOUNT,
            period=TimestampOrBlockRange(range_type='blocks', from_value=BLOCK, to_value=BLOCK),
        )

    stored = txs.dbevmtx.get_evm_internal_transactions(
        HASH, ethereum_manager.node_inquirer.blockchain, tx_id,
    )
    assert sorted((tx.value, tx.source.serialize()) for tx in stored) == [
        (1, 'csv'), (WEI, 'etherscan'), (WEI, 'etherscan'),
    ]
    with txs.database.user_write() as cursor:
        txs._replace_internal_transactions_for_parent_hash(
            cursor, HASH, calls, EvmIndexer.BLOCKSCOUT, parent_traces=[],
        )
    assert ethereum_manager.transactions_decoder.get_and_decode_undecoded_transactions() == [HASH]
    assert [event.amount for event in _events(ethereum_manager)] == [FVal(AMOUNT)] * 2


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_discovery_and_retry(ethereum_manager: EthereumManager) -> None:
    """Three transfers in two parents use two RPC candidates. Only the missing one is retried."""
    second = make_evm_tx_hash()
    data = (TOKEN_HEADER + TOKEN_ROW * 2 + TOKEN_ROW.replace(str(HASH), str(second))).encode()
    receipt = _receipt()
    receipt['logs'] = [_transfer_log(0, 1234567), _transfer_log(1, 42)]
    manager = ethereum_manager
    db = manager.transactions.database
    importer = EvmTransactionsImporter(manager, ACCOUNT)
    with (
        patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=None) as batch,  # noqa: E501
        patch.object(manager.node_inquirer, 'get_transaction_by_hash', side_effect=[
            (EvmTransaction(**_parent()), receipt),
            RemoteError('No receipt', cause=FailureCause.NETWORK),
        ]) as single,
    ):
        result = importer.import_csv([data])
    batch.assert_called_once_with(tx_hashes=[HASH, second])
    assert single.call_count == 2
    assert RPC_ONLY.get() is False
    assert result.unique_hashes == 2 and result.fetched == 1
    assert result.failed_hashes == [str(second)]
    assert result.files == [FileResult(
        explorer='etherscan', kind='tokens', rows=3, imported=2, failed=1,
    )]
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT tx_hash FROM evm_transactions').fetchall() == [(HASH,)]
    # Token values and even the token address come from the logs, not the CSV.
    assert [(event.asset, event.amount) for event in _events(manager)] == [
        (A_USDC, FVal('1.234567')), (A_USDC, FVal('0.000042')),
    ]

    with patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (EvmTransaction(**_parent(second)), receipt | {'transactionHash': str(second)}),
    ]) as retry:
        result = importer.import_csv([data])
    retry.assert_called_once_with(tx_hashes=[second])
    assert result.files == [FileResult(
        explorer='etherscan', kind='tokens', rows=3, imported=1, duplicates=2,
    )]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_rpc_integrity(ethereum_manager: EthereumManager) -> None:
    """Do not attach a transaction to the wrong chain or leave a receipt half-written."""
    db = ethereum_manager.transactions.database
    tx = EvmTransaction(**_parent())
    cases = (
        (replace(tx, chain_id=ChainID.BASE), _receipt()),
        (replace(tx, tx_hash=make_evm_tx_hash()), _receipt()),
        (tx, _receipt(make_evm_tx_hash())),
        (tx, _receipt() | {'status': None}),
        (tx, _receipt() | {'blockNumber': BLOCK + 1}),
        (tx, _receipt() | {'logs': [{
            'logIndex': 1, 'data': '0x00', 'address': 'broken', 'topics': [],
        }]}),
    )
    for pair in cases:
        with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[pair]):  # noqa: E501
            result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
                (ETH_HEADER + ETH_ROW).encode(),
            ])
        assert result.failed_hashes == [str(HASH)]
        assert result.files[0].failed == 1

    # A bad log can fail during the receipt write, after checking the rows' timestamps.
    # An already rejected row must not be counted a second time as a failed lookup.
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        cases[-1],
    ]):
        mixed = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (ETH_HEADER + ETH_ROW + ETH_ROW.replace(str(BLOCK), '123456')).encode(),
        ]).files[0]
        assert mixed.rows == 2 and mixed.invalid == mixed.failed == 1

    with db.conn.read_ctx() as cursor:
        for table in ('evm_transactions', 'evmtx_receipts', 'evmtx_address_mappings', 'evm_internal_transactions'):  # noqa: E501
            assert cursor.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize(('block', 'root', 'expected'), [
    (4_369_999, '0x' + 'ab' * 32, True),
    (4_370_000, '0x' + 'ab' * 32, False),
    (4_369_999, '0x123', False),
    (4_369_999, None, False),
], ids=['legacy', 'byzantium', 'invalid-root', 'missing-root'])
def test_csv_receipt_without_status(
        ethereum_manager: EthereumManager,
        block: int,
        root: str | None,
        expected: bool,
) -> None:
    """Only Ethereum receipts with a state root before Byzantium can omit status."""
    tx = EvmTransaction(**(_parent() | {'from_address': ACCOUNT, 'block_number': block}))
    receipt = _receipt() | {'blockNumber': block, 'type': 0}
    del receipt['status']
    if root is not None:
        receipt['root'] = root

    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (tx, receipt),
    ]):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (TX_HEADER + TX_ROW.replace(str(BLOCK), str(block))).encode(),
        ])

    if expected:
        assert result.files[0].imported == 1
        assert result.failed_hashes == []
        assert [event.event_subtype for event in _events(ethereum_manager)] == [
            HistoryEventSubType.FEE,
        ]
    else:
        assert result.files[0].failed == 1
        assert result.failed_hashes == [str(HASH)]
        assert _events(ethereum_manager) == []


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_reverted_parent_and_wrong_chain(ethereum_manager: EthereumManager) -> None:
    db = ethereum_manager.transactions.database
    tx = EvmTransaction(**_parent())
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (tx, _receipt() | {'status': 0}),
    ]):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (BS_HEADER + BS_ROW).encode(),
            (TX_HEADER + TX_ROW).encode(),
            (ETH_HEADER + ETH_ROW.replace(str(BLOCK), '123456')).encode(),
        ])
    assert result.files[0].skipped == 1
    assert result.fetched == 1
    assert 'does not involve' in result.files[1].errors[0]
    assert 'Block or time' in result.files[2].errors[0]
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone()[0] == 0

    # A failed outer transaction still needs to be decoded for the gas it spent.
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (replace(tx, from_address=ACCOUNT), _receipt() | {'status': 0}),
    ]):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (TX_HEADER + TX_ROW).encode(), (ETH_HEADER + ETH_ROW).encode(),
        ])
    assert result.files[0].imported == result.files[1].skipped == 1
    assert [(e.event_type, e.event_subtype) for e in _events(ethereum_manager)] == [
        (HistoryEventType.FAIL, HistoryEventSubType.FEE),
    ]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_preserves_edited_history(ethereum_manager: EthereumManager) -> None:
    manager = ethereum_manager
    db = manager.transactions.database
    tx = EvmTransaction(**_parent())
    with patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[(tx, _receipt())]):  # noqa: E501
        EvmTransactionsImporter(manager, ACCOUNT).import_csv([(BS_HEADER + BS_ROW).encode()])
    [original] = _events(manager)
    with db.user_write() as cursor:
        cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES (?, ?, ?)',
            (original.identifier, HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db()),  # noqa: E501
        )
    result = EvmTransactionsImporter(manager, ACCOUNT).import_csv([
        (BS_HEADER + BS_ROW * 2).encode(),
    ])
    assert result.protected_hashes == [str(HASH)]
    assert _events(manager) == [original]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('source', ['csv', 'address', 'parent'])
def test_csv_preserves_event_specific_rule(ethereum_manager: EthereumManager, source: str) -> None:
    """New internal payments must not silently make an existing receipt non-taxable."""
    db = ethereum_manager.transactions.database
    importer = EvmTransactionsImporter(ethereum_manager, ACCOUNT)
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (EvmTransaction(**_parent()), _receipt()),
    ]):
        row = BS_ROW.replace(str(WEI), str(10**18))
        importer.import_csv([(BS_HEADER + row).encode()])
    receipt, = _events(ethereum_manager)
    assert receipt.identifier is not None
    add_nontaxable_receive_rule(db)
    rule_id = add_accounting_rule(
        db, receipt.event_type, receipt.event_subtype, receipt.counterparty,
        taxable=True, event_ids=[receipt.identifier],
    )

    def realized_pnl() -> str:
        run_cost_basis(db, price_map={(A_ETH, TIME): 2400})
        return query_pnl_report_summary(db, HistoryEventFilterQuery.make())['totals']['total_pnl']

    assert realized_pnl() == '2400'
    if source == 'csv':
        result = importer.import_csv([(BS_HEADER + row + BS_ROW.replace(',6,', ',7,')).encode()])
        assert result.files[0].imported == 1
        assert result.protected_hashes == [str(HASH)]
    else:
        with db.user_write() as cursor:
            ethereum_manager.transactions._replace_internal_transactions_for_parent_hash(
                cursor, HASH, [EvmInternalTransaction(
                    parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=index,
                    from_address=OTHER, to_address=ACCOUNT, value=amount, gas=3000, gas_used=100,
                ) for index, amount in ((6, 10**18), (7, WEI))],
                EvmIndexer.BLOCKSCOUT, address=ACCOUNT if source == 'address' else None,
            )

    with db.conn.read_ctx() as cursor:
        assert {int(r[0]) for r in cursor.execute(
            'SELECT value FROM evm_internal_transactions',
        )} == {10**18, WEI}
        assert cursor.execute(
            'SELECT event_id FROM accounting_rule_events WHERE rule_id=?', (rule_id,),
        ).fetchone() == (receipt.identifier,)
    assert _events(ethereum_manager) == [receipt]
    assert realized_pnl() == '2400'


@pytest.mark.parametrize(('header', 'row', 'reason'), [
    (ETH_HEADER, ETH_ROW.replace(AMOUNT, '0.0000000000000000001'), '18 decimal'),
    (ETH_HEADER, ETH_ROW.replace(AMOUNT, '1e-10'), '18 decimal'),
    (ETH_HEADER, ETH_ROW.replace(AMOUNT, '0.0₄5445'), '18 decimal'),
    (ETH_HEADER, ETH_ROW.replace(AMOUNT, '-1'), '18 decimal'),
    (ETH_HEADER, ETH_ROW.replace(f'"{AMOUNT}","0"', '"1","1"'), 'Value_IN'),
    (ETH_HEADER, ETH_ROW.replace(f'"{AMOUNT}","0"', '"0","1"'), 'Value_IN'),
    (ETH_HEADER, ETH_ROW.replace('"0","","call"', '"?","","call"'), 'status'),
    (ETH_HEADER, ETH_ROW.replace(str(HASH), '0x123'), '32-byte'),
    (ETH_HEADER, ETH_ROW.replace(RAW_ACCOUNT, RAW_ROUTER), 'selected account'),
    (ETH_HEADER, ETH_ROW.replace(str(TIME), 'invalid'), 'timestamp'),
    (ETH_HEADER, ETH_ROW.replace(str(BLOCK), 'invalid'), 'block'),
    (BS_HEADER, BS_ROW.replace(OTHER, '0x1234'), 'address'),
    (BS_HEADER, BS_ROW.replace(str(WEI), '1.5'), 'wei'),
    (BS_HEADER, BS_ROW.replace('call,call', 'call,unknown'), 'call type'),
    (BS_HEADER, BS_ROW.rstrip() + ',another', 'column count'),
], ids=[
    'excess-precision', 'scientific-notation', 'rounded-amount', 'negative-amount',
    'both-directions', 'wrong-direction', 'status', 'hash', 'account', 'timestamp', 'block',
    'address', 'fractional-wei', 'call-type', 'column-count',
])
def test_invalid_csv_rows(header: str, row: str, reason: str) -> None:
    report = FileResult()
    assert parse_explorer_csv((header + row).encode(), ACCOUNT, 0, report, ChainID.ETHEREUM) == {}
    assert report.invalid == 1 and report.rows == 1
    assert 'Row 2' in report.errors[0] and reason in report.errors[0]


@pytest.mark.parametrize(('header', 'row'), [
    (ETH_HEADER, ETH_ROW.replace(AMOUNT, '0')),
    (ETH_HEADER, ETH_ROW.replace('"0","","call"', '"1","","call"')),
    (BS_HEADER, BS_ROW.replace('call,call', 'call,delegatecall')),
    (BS_HEADER, BS_ROW.replace('call,call', 'call,staticcall')),
    (BS_HEADER, BS_ROW.replace('0x,,,0', '0x,,execution reverted,0')),
    (BS_HEADER, BS_ROW.replace(str(WEI), '0')),
], ids=['zero-eth', 'failed', 'delegatecall', 'staticcall', 'reverted', 'zero-wei'])
def test_non_payment_csv_rows(header: str, row: str) -> None:
    report = FileResult()
    assert parse_explorer_csv((header + row).encode(), ACCOUNT, 0, report, ChainID.ETHEREUM) == {}
    assert report.skipped == 1 and report.invalid == 0


def test_csv_redacts_invalid_dates() -> None:
    for data in (
        BS_HEADER + BS_ROW.replace('2025-02-20 14:09:59.000000Z', 'private-note'),
        (
            'Transaction Hash,Status,BlockNo,DateTime (UTC),From,To,Txn Fee\n'
            f'{HASH},Success,{BLOCK},private-note,{OTHER},{ACCOUNT},0\n'
        ),
    ):
        report = FileResult()
        assert parse_explorer_csv(data.encode(), ACCOUNT, 0, report, ChainID.ETHEREUM) == {}
        assert report.errors == ['Row 2: Invalid timestamp.']


def test_csv_creation_exact_amounts_and_limits() -> None:
    for header, row in (
        (ETH_HEADER, ETH_ROW.replace('"call"', '"create"').replace(
            f'"{RAW_ACCOUNT}",""', f'"","{RAW_ACCOUNT}"',
        ).replace(AMOUNT, '0.000000000000000001')),
        (BS_HEADER, BS_ROW.replace(f'{ACCOUNT},,call,call', f',{ACCOUNT},create,').replace(str(WEI), '1')),  # noqa: E501
    ):
        report = FileResult()
        rows = parse_explorer_csv(
            (header + row).encode('utf-8-sig'), ACCOUNT, 0, report, ChainID.ETHEREUM,
        )
        [entry] = rows[HASH]
        assert entry.transfer is not None
        assert (entry.transfer.to_address, entry.transfer.value) == (ACCOUNT, 1)
    report = FileResult()
    tokens = parse_explorer_csv(
        (TOKEN_HEADER + TOKEN_ROW * 5000).encode(), ACCOUNT, 0, report, ChainID.ETHEREUM,
    )
    assert len(tokens[HASH]) == 5000
    assert report.limit == report.rows == 5000


def test_csv_header_and_parse_errors(ethereum_manager: EthereumManager) -> None:
    with pytest.raises(InputError, match='not tracked'):
        EvmTransactionsImporter(ethereum_manager, make_evm_address()).import_csv([])
    for data, reason in (
        (b'Parent Transaction Hash,Status,From,To,Amount', 'rounds internal amounts'),
        (b'TxHash,TxHash', 'Duplicate'),
        (b'TxHash,FromAddress,ToAddress', 'Unrecognized'),
        (b'\xff', 'UTF-8'),
        ((TOKEN_HEADER + TOKEN_ROW + '"unclosed').encode(), 'Invalid CSV'),
        (TOKEN_HEADER.encode(), 'No rows'),
    ):
        report = FileResult()
        assert parse_explorer_csv(data, ACCOUNT, 0, report, ChainID.ETHEREUM) == {}
        assert reason in report.errors[0]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_account_removed_while_waiting(ethereum_manager: EthereumManager) -> None:
    """An import queued behind account removal must not bring back that account's data."""
    transactions = ethereum_manager.transactions
    db = transactions.database
    acquire = transactions.wait_until_no_query_for

    def remove_first(addresses: list[ChecksumEvmAddress]) -> AbstractContextManager[None]:
        with acquire(addresses), db.user_write() as cursor:
            db.remove_single_blockchain_accounts(
                cursor, ethereum_manager.node_inquirer.blockchain, [ACCOUNT],
            )
        return acquire(addresses)

    with (
        patch.object(transactions, 'wait_until_no_query_for', side_effect=remove_first),
        patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
            (EvmTransaction(**_parent()), _receipt()),
        ]) as fetch,
        pytest.raises(InputError, match='not tracked'),
    ):
        EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (ETH_HEADER + ETH_ROW).encode(),
        ])

    fetch.assert_not_called()
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone()[0] == 0


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_retries_only_pending_decodes(ethereum_manager: EthereumManager) -> None:
    """A missing token leaves the saved parent pending. A retry decodes it without more RPC."""
    manager = ethereum_manager
    db = manager.transactions.database
    notifier = MockRotkiNotifier()
    tx = EvmTransaction(**_parent())
    data = [(ETH_HEADER + ETH_ROW).encode()]
    unrelated = replace(tx, tx_hash=make_evm_tx_hash())
    with db.user_write() as cursor:
        manager.transactions.dbevmtx.add_transactions(cursor, [unrelated], ACCOUNT)
        manager.transactions.dbevmtx.add_or_ignore_receipt_data(
            cursor, ChainID.ETHEREUM, _receipt(unrelated.tx_hash),
        )

    with (
        patch.object(db.msg_aggregator, 'rotki_notifier', notifier),
        patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[
            (tx, _receipt()),
        ]),
        patch.object(manager.transactions_decoder, 'decode_transaction_hashes') as decode,
    ):
        result = EvmTransactionsImporter(manager, ACCOUNT).import_csv(data)
        assert result.pending_hashes == [str(HASH)]
        assert result.failed_hashes == []
        decode.assert_called_once_with(ignore_cache=False, tx_hashes=[HASH])
    assert [message.data for message in notifier.messages if (
        message.message_type == WSMessageType.PROGRESS_UPDATES
    )] == [
        {'subtype': 'evm_csv_import', 'phase': phase, 'processed': 0, 'total': 1}
        for phase in ('fetching', 'decoding')
    ]
    with (
        patch.object(manager.node_inquirer, 'get_transactions_by_hash', side_effect=AssertionError),  # noqa: E501
        patch.object(manager.node_inquirer, 'get_transaction_by_hash', side_effect=AssertionError),
    ):
        result = EvmTransactionsImporter(manager, ACCOUNT).import_csv(data)
    assert result.pending_hashes == []
    assert result.fetched == 0
    assert result.files[0].duplicates == 1
    assert [event.amount for event in _events(manager)] == [FVal(AMOUNT)]
    assert manager.transactions_decoder.count_undecoded_transactions() == 1


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_protocol_fee_without_indexer(ethereum_manager: EthereumManager) -> None:
    txs = ethereum_manager.transactions
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (EvmTransaction(**_parent()), _receipt()),
    ]):
        EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (BS_HEADER + BS_ROW).encode(),
        ])

    with (
        RPC_ONLY.set(True),
        patch.object(txs, '_query_and_save_internal_transactions_for_parent_hash', side_effect=AssertionError),  # noqa: E501
    ):
        # An address-scoped transfer does not tell a router's fees from missing inputs.
        assert txs.get_and_ensure_internal_txns_of_parent_in_db(
            HASH, ChainID.ETHEREUM, ACCOUNT, from_address=ROUTER,
        ) == []

    full = EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=4,
        from_address=OTHER, to_address=ACCOUNT, value=WEI + 1, gas=3000, gas_used=100,
    )
    with patch.object(txs, '_query_internal_transactions_for_parent_hash', return_value=(
        [full], None, EvmIndexer.BLOCKSCOUT,
    )) as query:
        assert txs.get_and_ensure_internal_txns_of_parent_in_db(
            HASH, ChainID.ETHEREUM, ACCOUNT,
        ) == [full]
        query.assert_called_once()

    assert ethereum_manager.transactions_decoder.get_and_decode_undecoded_transactions() == [HASH]
    assert [event.amount for event in _events(ethereum_manager)] == [FVal('0.018183899416657804')]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_duplicate_normal_rows_and_foreign_parent(ethereum_manager: EthereumManager) -> None:
    db = ethereum_manager.transactions.database
    tx = EvmTransaction(**_parent())
    with db.user_write() as cursor:
        ethereum_manager.transactions.dbevmtx.add_transactions(
            cursor, [replace(tx, chain_id=ChainID.GNOSIS)], ACCOUNT,
        )
        ethereum_manager.transactions.dbevmtx.add_or_ignore_receipt_data(
            cursor, ChainID.GNOSIS, _receipt(),
        )

    data = (TX_HEADER + TX_ROW * 2).encode()
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (replace(tx, from_address=ACCOUNT), _receipt()),
    ]) as query:
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([data, data])
        query.assert_called_once_with(tx_hashes=[HASH])

    assert result.fetched == result.unique_hashes == 1
    assert [(file.imported, file.duplicates) for file in result.files] == [(1, 1), (0, 2)]
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone()[0] == 2
        assert cursor.execute('SELECT COUNT(*) FROM evmtx_receipts').fetchone()[0] == 2


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_nft_spam_is_filtered_before_rpc(ethereum_manager: EthereumManager) -> None:
    header = (
        'Transaction Hash,Blockno,UnixTimestamp,DateTime (UTC),From,To,ContractAddress,'
        'TokenName,TokenSymbol,Token ID,Type,Quantity\n'
    )
    row = f'{HASH},{BLOCK},{TIME},,{OTHER},{ACCOUNT},{ROUTER},'
    data = (
        header +
        row + 'Claim example.com,Claim,42,721,1\n' +
        row + 'Collection,Token,43,1155,0\n'
    ).encode()
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash') as query:
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([data])
    query.assert_not_called()
    assert result.files == [FileResult(
        explorer='etherscan', kind='nfts', rows=2, skipped=2,
    )]
    report = FileResult()
    assert list(parse_explorer_csv(
        (header + row + 'Collection,Token,44,1155,1\n').encode(),
        ACCOUNT, 0, report, ChainID.ETHEREUM,
    )) == [HASH]


@pytest.mark.parametrize(('kind', 'extra'), [
    ('transactions', 'Amount,Value (USD),Txn Fee'),
    ('tokens', 'Amount,Value (USD),Token'),
    ('nfts', 'Type,Item,Quantity'),
])
def test_csv_page_download_discovery(kind: str, extra: str) -> None:
    data = (
        'Transaction Hash,Status,Method,BlockNo,DateTime (UTC),From,From_Nametag,To,'
        f'To_Nametag,{extra}\n{HASH},Success,Call,{BLOCK},2025-02-20 14:09:59,'
        f'{OTHER},"Some, label",{ACCOUNT},,0.0₄5445,$0.09,1\n'
    ).encode('utf-8-sig')
    rows = parse_explorer_csv(data, ACCOUNT, 0, result := FileResult(), ChainID.ETHEREUM)
    assert rows[HASH][0].timestamp == TIME
    assert result.kind == kind


@pytest.mark.parametrize('currency', ['POL', 'BNB', 'ETH'])
def test_csv_native_amount_units(currency: str) -> None:
    data = (ETH_HEADER + ETH_ROW).replace('ETH', currency).encode()
    rows = parse_explorer_csv(data, ACCOUNT, 0, FileResult(), ChainID.ETHEREUM)
    transfer = rows[HASH][0].transfer
    assert transfer is not None and transfer.value == WEI


@pytest.mark.parametrize('base_accounts', [[ACCOUNT]])
@pytest.mark.parametrize(('saved_fee', 'receipt_fee'), [(123, 42), (None, 42), (None, None)])
def test_csv_reuses_parent_missing_only_receipt(
        base_manager: BaseManager,
        saved_fee: int | None,
        receipt_fee: int | None,
) -> None:
    db = base_manager.transactions.database
    tx = L2WithL1FeesTransaction(**_parent(base=True), l1_fee=saved_fee)
    with db.user_write() as cursor:
        base_manager.transactions.dbevmtx.add_transactions(cursor, [tx], relevant_address=None)
    with (
        patch.object(base_manager.node_inquirer, 'get_transactions_by_hash', side_effect=AssertionError),  # noqa: E501
        patch.object(base_manager.node_inquirer, 'get_transaction_receipts', return_value=None),
        patch.object(base_manager.node_inquirer, 'get_transaction_receipt', return_value=(
            _receipt() | {'l1Fee': receipt_fee}
        )) as receipt,
    ):
        result = EvmTransactionsImporter(base_manager, ACCOUNT).import_csv([
            (BS_HEADER + BS_ROW).encode(),
        ])
    receipt.assert_called_once_with(tx_hash=HASH)
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone()[0] == 1
        if receipt_fee is None:
            assert result.failed_hashes == [str(HASH)]
            assert cursor.execute('SELECT * FROM evmtx_receipts').fetchall() == []
            assert cursor.execute('SELECT * FROM evmtx_address_mappings').fetchall() == []
            return

        assert result.fetched == 1
        assert cursor.execute('SELECT l1_fee FROM optimism_transactions').fetchone() == (
            str(saved_fee if saved_fee is not None else receipt_fee),
        )
    assert [event.amount for event in _events(base_manager)] == [FVal(AMOUNT)]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_missing_payments_filled_by_address_sync(ethereum_manager: EthereumManager) -> None:
    """A normal export has the receipt and mapping, but no internal refund."""
    txs = ethereum_manager.transactions
    parent = EvmTransaction(**(_parent() | {'from_address': ACCOUNT}))
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (parent, _receipt()),
    ]):
        EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (TX_HEADER + TX_ROW).encode(),
        ])
    assert [event.event_subtype for event in _events(ethereum_manager)] == [
        HistoryEventSubType.FEE,
    ]

    refund = EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=3,
        from_address=ROUTER, to_address=ACCOUNT, value=WEI, gas=2000, gas_used=500,
    )
    with patch.object(
        ethereum_manager.node_inquirer, 'get_transactions_with_source',
        return_value=(iter([[refund]]), EvmIndexer.ETHERSCAN),
    ):
        txs._query_and_save_internal_transactions_for_range(
            address=ACCOUNT,
            period=TimestampOrBlockRange(range_type='blocks', from_value=BLOCK, to_value=BLOCK),
        )

    assert ethereum_manager.transactions_decoder.get_and_decode_undecoded_transactions() == [HASH]
    assert [(event.event_type, event.amount) for event in _events(ethereum_manager)] == [
        (HistoryEventType.SPEND, FVal('0.000000000000021')),
        (HistoryEventType.RECEIVE, FVal(AMOUNT)),
    ]
    with txs.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT value FROM evm_tx_mappings').fetchall() == [(TX_DECODED,)]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('complete', [True, False])
def test_csv_respects_existing_trace_scope(
        ethereum_manager: EthereumManager,
        complete: bool,
) -> None:
    txs = ethereum_manager.transactions
    parent = EvmTransaction(**_parent())
    existing = EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=1,
        from_address=OTHER, to_address=ACCOUNT, value=WEI, gas=2300, gas_used=0,
    )
    with txs.database.user_write() as cursor:
        txs.dbevmtx.add_transactions(cursor, [parent], ACCOUNT)
        txs.dbevmtx.add_or_ignore_receipt_data(cursor, ChainID.ETHEREUM, _receipt())
        txs._replace_internal_transactions_for_parent_hash(
            cursor, HASH, [existing], EvmIndexer.BLOCKSCOUT, address=None if complete else ACCOUNT,
        )

    result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
        (ETH_HEADER + ETH_ROW * 2).encode(),
    ])
    assert result.files[0].imported == (0 if complete else 1)
    assert [event.amount for event in _events(ethereum_manager)] == (
        [FVal(AMOUNT)] * (1 if complete else 2)
    )


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT, OTHER]])
def test_csv_sync_during_buffered_decode(ethereum_manager: EthereumManager) -> None:
    """A second address can fetch a refund while the CSV decode still buffers the fee."""
    manager = ethereum_manager
    decoder = manager.transactions_decoder
    parent = EvmTransaction(**(_parent() | {'from_address': ACCOUNT}))
    refund = EvmInternalTransaction(
        parent_tx_hash=HASH, chain_id=ChainID.ETHEREUM, trace_id=6,
        from_address=ROUTER, to_address=OTHER, value=WEI, gas=3051, gas_used=0,
    )
    buffered, resume = Event(), Event()
    flush = decoder._flush_buffered_tx_event_writes
    acquire = decoder.undecoded_tx_query_lock.acquire

    def pause_flush(write_buffer: list[tuple[list[EvmEvent], str, int]]) -> None:
        buffered.set()
        assert resume.wait(timeout=10)
        flush(write_buffer)

    def wait_for_decode(timeout: float) -> bool:
        query.assert_called_once()  # Range lookup must precede waiting for the decoder.
        resume.set()
        return acquire(timeout=timeout)

    with (
        patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[
            (parent, _receipt()),
        ]),
        patch.object(
            manager.node_inquirer, 'get_transactions_with_source',
            return_value=(iter([[refund]]), EvmIndexer.ETHERSCAN),
        ) as query,
        patch.object(decoder, '_flush_buffered_tx_event_writes', side_effect=pause_flush),
    ):
        importing = spawn(
            EvmTransactionsImporter(manager, ACCOUNT).import_csv,
            [(TX_HEADER + TX_ROW).encode()],
        )
        try:
            assert buffered.wait(timeout=10)
            with patch.object(
                decoder.undecoded_tx_query_lock, 'acquire', side_effect=wait_for_decode,
            ):
                syncing = spawn(
                    manager.transactions._query_and_save_internal_transactions_for_range,
                    address=OTHER,
                    period=TimestampOrBlockRange(
                        range_type='blocks', from_value=BLOCK, to_value=BLOCK,
                    ),
                )
                syncing.join(timeout=10)
                assert syncing.dead
                syncing.get()
        finally:
            resume.set()
            importing.join(timeout=10)
        assert importing.dead
        assert importing.get().files[0].imported == 1

    assert decoder.get_and_decode_undecoded_transactions() == [HASH]
    assert [(e.location_label, e.amount) for e in _events(manager)] == [
        (ACCOUNT, FVal('0.000000000000021')),
        (OTHER, FVal(AMOUNT)),
    ]


@pytest.mark.parametrize('nft_type', ['ERC721', 'erc-721', '721', 'ERC1155', 'erc-1155', '1155'])
def test_csv_nft_spam_type_normalization_and_lazy_filter(nft_type: str) -> None:
    header = (
        'Transaction Hash,Blockno,UnixTimestamp,DateTime (UTC),From,To,ContractAddress,'
        'TokenName,TokenSymbol,Token ID,Type,Quantity\n'
    )
    row = f'{HASH},{BLOCK},{TIME},,{OTHER},{ACCOUNT},{ROUTER},Claim example.com,Claim,42,{nft_type},0\n'  # noqa: E501
    report = FileResult()
    assert parse_explorer_csv(
        (header + row).encode(), ACCOUNT, 0, report, ChainID.ETHEREUM,
    ) == {}
    assert report.skipped == 1

    with patch(
        'rotkehlchen.data_import.evm_csv.make_spam_nft_transfer_filter',
        side_effect=AssertionError,
    ):
        empty_report = FileResult()
        assert parse_explorer_csv(header.encode(), ACCOUNT, 0, empty_report, ChainID.ETHEREUM) == {}  # noqa: E501
        assert empty_report.rows == 0


def test_csv_etherscan_transactions_without_value_columns_and_zero_address_creation() -> None:
    etherscan_tx_header = (
        'Transaction Hash,Blockno,UnixTimestamp,DateTime (UTC),From,To,ContractAddress,'
        'Status,ErrCode,Method\n'
    )
    etherscan_tx_row = (
        f'{HASH},{BLOCK},{TIME},2025-02-20 14:09:59,{OTHER},{ZERO_ADDRESS},{ACCOUNT},0,,Deploy\n'
    )
    report = FileResult()
    parsed = parse_explorer_csv(
        (etherscan_tx_header + etherscan_tx_row).encode(), ACCOUNT, 0, report, ChainID.ETHEREUM,
    )
    assert report == FileResult(explorer='etherscan', kind='transactions', rows=1)
    assert parsed == {
        HASH: [ExplorerRow(0, 2, 'transactions', BLOCK, TIME, None)],
    }

    bs_creation_row = TX_ROW.replace(
        f'{ACCOUNT},{ROUTER},', f'{OTHER},{ZERO_ADDRESS},{ACCOUNT}',
    )
    bs_report = FileResult()
    assert parse_explorer_csv(
        (TX_HEADER + bs_creation_row).encode(), ACCOUNT, 0, bs_report, ChainID.ETHEREUM,
    ) == {
        HASH: [ExplorerRow(0, 2, 'transactions', BLOCK, TIME, None)],
    }


def test_csv_mid_file_error_accounting_redaction_and_page_limit() -> None:
    report = FileResult()
    assert parse_explorer_csv(
        (TOKEN_HEADER + TOKEN_ROW + '"unclosed').encode(),
        ACCOUNT, 0, report, ChainID.ETHEREUM,
    ) == {}
    assert report.rows == 2 and report.invalid == 2 and report.skipped == 0
    assert report.errors == ['Invalid CSV. Use the original UTF-8 export.']

    page_header = (
        'Transaction Hash,Status,Method,BlockNo,DateTime (UTC),From,From_Nametag,To,'
        'To_Nametag,Amount,Value (USD),Txn Fee\n'
    )
    page_row = (
        f'{HASH},Success,Call,{BLOCK},2025-02-20 14:09:59,{OTHER},"Label",{ACCOUNT},,0.1,$1,0\n'
    )
    page_report = FileResult()
    rows = parse_explorer_csv(
        (page_header + page_row * 5000).encode(), ACCOUNT, 0, page_report, ChainID.ETHEREUM,
    )
    assert len(rows[HASH]) == 5000
    assert page_report.rows == 5000 and page_report.limit is None

    redacted_report = FileResult()
    with patch(
        'rotkehlchen.data_import.evm_csv._parse_row',
        side_effect=ValueError('secret-cell-value'),
    ):
        assert parse_explorer_csv(
            (TOKEN_HEADER + TOKEN_ROW).encode(), ACCOUNT, 0, redacted_report, ChainID.ETHEREUM,
        ) == {}
    assert redacted_report.errors == ['Row 2: Invalid row data.']


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
@pytest.mark.parametrize('field', [
    'type', 'logIndex', 'sequenceIndex', 'nonce', 'authorization', 'blockNumber', 'boolean',
])
def test_csv_invalid_rpc_integer(ethereum_manager: EthereumManager, field: str) -> None:
    """One invalid RPC integer must not roll back the other parents in the batch."""
    overflow = 2**63
    tx = EvmTransaction(**_parent())
    receipt = _receipt()
    if field == 'type':
        receipt['type'] = hex(overflow)
    elif field == 'logIndex':
        receipt['logs'] = [{'logIndex': overflow, 'address': ROUTER, 'data': '0x', 'topics': []}]
    elif field == 'sequenceIndex':
        receipt['logs'] = [_transfer_log(overflow - 1, 1234567)]
    elif field == 'boolean':
        receipt['type'] = True
    elif field == 'nonce':
        tx = replace(tx, nonce=overflow)
    elif field == 'authorization':
        tx = replace(tx, authorization_list=[EvmTransactionAuthorization(overflow, ROUTER)])
    else:
        tx = replace(tx, block_number=overflow)
        receipt['blockNumber'] = overflow

    valid = make_evm_tx_hash()
    with patch.object(ethereum_manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (EvmTransaction(**_parent(valid)), _receipt(valid)), (tx, receipt),
    ]):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([(
            ETH_HEADER + ETH_ROW.replace(str(HASH), str(valid)) +
            ETH_ROW.replace(str(BLOCK), str(tx.block_number))
        ).encode()])

    assert result.failed_hashes == [str(HASH)]
    assert result.fetched == result.files[0].failed == result.files[0].imported == 1
    with ethereum_manager.transactions.database.conn.read_ctx() as cursor:
        assert list(cursor.execute('SELECT tx_hash FROM evm_transactions')) == [(valid,)]


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_invalid_receipt_type_does_not_mutate_db_generation(
        ethereum_manager: EthereumManager,
) -> None:
    db = ethereum_manager.transactions.database
    blockchain = ethereum_manager.node_inquirer.blockchain
    db.pending_txs_tracker.mark_receipts_clean(blockchain, Timestamp(1000))
    generation_before = db.evm_transaction_generation
    tx = EvmTransaction(**_parent())
    with patch.object(
        ethereum_manager.node_inquirer,
        'get_transactions_by_hash',
        return_value=[(tx, _receipt() | {'type': 'not-a-hex-type'})],
    ):
        result = EvmTransactionsImporter(ethereum_manager, ACCOUNT).import_csv([
            (ETH_HEADER + ETH_ROW).encode(),
        ])

    assert result.failed_hashes == [str(HASH)]
    assert result.fetched == 0
    assert db.evm_transaction_generation == generation_before
    assert not db.pending_txs_tracker.should_scan_receipts(blockchain, Timestamp(1000))
    with db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_transactions').fetchone()[0] == 0


@pytest.mark.parametrize('ethereum_accounts', [[ACCOUNT]])
def test_csv_duplicate_decoded_import_skips_decode_query(
        ethereum_manager: EthereumManager,
) -> None:
    manager = ethereum_manager
    tx = EvmTransaction(**_parent())
    with patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[
        (tx, _receipt()),
    ]):
        EvmTransactionsImporter(manager, ACCOUNT).import_csv([(ETH_HEADER + ETH_ROW).encode()])

    with patch.object(
        manager.transactions.dbevmtx,
        'get_transaction_hashes_not_decoded',
        side_effect=AssertionError,
    ):
        result = EvmTransactionsImporter(manager, ACCOUNT).import_csv([
            (ETH_HEADER + ETH_ROW).encode(),
        ])
    assert result.files[0].duplicates == 1
    assert result.pending_hashes == []
