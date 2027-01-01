from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.chain.evm.node_inquirer import QueryEnd
from rotkehlchen.chain.evm.types import (
    EvmIndexer,
    SerializableChainIndexerOrder,
    string_to_evm_address,
)
from rotkehlchen.chain.gnosis.constants import BRIDGE_QUERIED_ADDRESS_PREFIX
from rotkehlchen.chain.gnosis.transactions import DEPLOYED_BLOCK, DEPLOYED_TS
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmTransactionsFilterQuery
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, RequestTooLargeError
from rotkehlchen.types import ChainID, ChecksumEvmAddress, Timestamp, deserialize_evm_tx_hash
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.gnosis.transactions import GnosisTransactions
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.mark.freeze_time('2025-12-01 15:17:30 GMT')
@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65', '0x2449fE0bEA58e027f374e90b296e72Dfd7bCcBaE']])  # noqa: E501
def test_gnosischain_specific_chain_data(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        gnosis_accounts: list[ChecksumEvmAddress],
        allow_gnosis_etherscan: None,
) -> None:
    now = ts_now()
    start_ts = Timestamp(1711618437)
    expected_hashes = [
        deserialize_evm_tx_hash('0x53ea77773da6ea732a8037a6104439d00dd480c080ff72eb43659ceb3c84a49f'),
        deserialize_evm_tx_hash('0x580ff7e66b3d248e827ac4b9ac584a7548ef2b06bb5ac465f9a6fd8b3c16c20e'),
        deserialize_evm_tx_hash('0xd120b4923082c30710a06df21324c91b1886a0f6451336a98a2d9e6c5dcf42c0'),
        deserialize_evm_tx_hash('0xde1157f4e48bd6d053af43e9193c278959bd636207d0b38fe90e5201bc0e9664'),
    ]

    def check_db() -> None:
        """Check that stuff are in the DB after onchain data query"""
        dbevmtx = DBEvmTx(database)
        with database.conn.read_ctx() as cursor:
            for tx_hash in expected_hashes:  # confirm hashes are in the DB
                assert len(dbevmtx.get_transactions(
                    cursor=cursor,
                    filter_=EvmTransactionsFilterQuery.make(tx_hash=tx_hash, chain_id=ChainID.GNOSIS),  # noqa: E501
                )) == 1
                assert dbevmtx.get_receipt(
                    cursor=cursor,
                    tx_hash=tx_hash,
                    chain_id=ChainID.GNOSIS,
                )

            for address in gnosis_accounts:
                # check used query ranges are set
                from_ts, to_ts = database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}')  # type: ignore # noqa: E501
                assert from_ts == start_ts
                assert to_ts == now

    with database.user_write() as write_cursor:
        for address in gnosis_accounts:
            database.update_used_query_range(
                write_cursor=write_cursor,
                name=f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}',
                start_ts=Timestamp(0),
                end_ts=Timestamp(1711618437),
            )
    gnosis_transactions.get_chain_specific_multiaddress_data(addresses=gnosis_accounts)
    check_db()


@pytest.mark.freeze_time('2023-10-25 22:50:45 GMT')
@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x0D0B3A4fB611D11b044444Ed2154cDcd7830d506', '0xdFba7a5EeE7b2Aed0E463e983CB96873DbDD25F0']])  # noqa: E501
@pytest.mark.parametrize('db_settings', [{'evm_indexers_order': SerializableChainIndexerOrder(
    order={ChainID.GNOSIS: [EvmIndexer.ETHERSCAN]},
)}])
def test_gnosischain_specific_chain_data_failing_logic(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        gnosis_accounts: list[ChecksumEvmAddress],
        allow_gnosis_etherscan: None,
) -> None:
    """Tests that in case of error while querying gnosis logs
    we correctly store the last queried timestamp.
    """
    processed_queries = 0
    real_logs = gnosis_transactions.evm_inquirer.etherscan.get_logs

    def mocked_etherscan_logs(*args, **kwargs):
        nonlocal processed_queries
        if processed_queries == 1:
            raise RemoteError('Remote error from patch', cause=FailureCause.NETWORK)

        processed_queries += 1
        return real_logs(*args, **kwargs)

    with patch.object(
        gnosis_transactions.evm_inquirer.etherscan,
        'get_logs',
        wraps=mocked_etherscan_logs,
    ):
        gnosis_transactions.get_chain_specific_multiaddress_data(addresses=gnosis_accounts)

        with database.conn.read_ctx() as cursor:
            for address in gnosis_accounts:
                # check used query ranges are set
                from_ts, to_ts = database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}')  # type: ignore # noqa: E501
                assert from_ts == DEPLOYED_TS
                assert to_ts == Timestamp(1586609555)  # timestamp after processing the first subinterval  # noqa: E501


@pytest.mark.freeze_time('2024-11-28 10:44:55 GMT')
@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65', '0x2449fE0bEA58e027f374e90b296e72Dfd7bCcBaE']])  # noqa: E501
@pytest.mark.parametrize('db_settings', [{'evm_indexers_order': SerializableChainIndexerOrder(
    order={ChainID.GNOSIS: [EvmIndexer.ETHERSCAN]},
)}])
def test_gnosischain_specific_chain_data_ts_logic(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        gnosis_accounts: list[ChecksumEvmAddress],
        allow_gnosis_etherscan: None,
) -> None:
    """
    This test ensures that the query range logic for gnosis logs works as expected.
    The tests uses 2 addresses. 0xc37b40ABdB939635068d3c5f13E7faF686F03B65 gets a
    range added to the db before the query to ensure that if addresses not queried before
    are queried then we query everything again.

    Then the logic is executed twice. We break the first execution after a few queries to
    ensure that the range is saved and in the second query we start from where it was left.
    """
    with database.user_write() as write_cursor:
        database.update_used_query_range(
            write_cursor=write_cursor,
            name=f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{gnosis_accounts[0]}',
            start_ts=Timestamp(0),
            end_ts=ts_now(),
        )

    counter = 0

    def get_logs_first_step(
            chain_id: ChainID,
            contract_address: ChecksumEvmAddress,
            topics: list[str],
            from_block: int,
            to_block: int | str = 'latest',
            existing_events: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        nonlocal counter
        counter += 1
        if counter == 5:
            raise RemoteError('Intended circuit breaker', cause=FailureCause.NETWORK)
        return []

    gno_etherscan = gnosis_transactions.evm_inquirer.etherscan
    with patch.object(gno_etherscan, 'get_logs', new=get_logs_first_step):
        gnosis_transactions.get_chain_specific_multiaddress_data(
            addresses=gnosis_accounts,
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(
            cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{gnosis_accounts[0]}',
        ) == (0, ts_now())
        assert database.get_used_query_range(
            cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{gnosis_accounts[1]}',
        ) == (DEPLOYED_TS, 1591219000)

    with patch.object(
        gno_etherscan, 'get_logs',
        side_effect=RemoteError('Intended circuit breaker', cause=FailureCause.NETWORK),
    ) as resumed:
        gnosis_transactions.get_chain_specific_multiaddress_data(addresses=gnosis_accounts)

    resumed.assert_called_once()
    assert resumed.call_args.kwargs['from_block'] == 10253328


@pytest.mark.parametrize('split', [False, True])
def test_gnosis_bridge_sync_range(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        split: bool,
) -> None:
    """A single receiver needs one filtered query unless the provider rejects the range."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    end = QueryEnd(timestamp=Timestamp(1798800529), block=50087183, failed=frozenset())
    inquirer = gnosis_transactions.evm_inquirer
    inquirer.block_to_timestamp_cache.add(key=end.block, value=end.timestamp)
    if split:
        inquirer.block_to_timestamp_cache.add(
            key=(DEPLOYED_BLOCK + end.block) // 2, value=Timestamp(1686609555),
        )
    calls: list[tuple[int, int]] = []

    def get_logs(
            from_block: int,
            to_block: int,
            topics: list[str],
            **kwargs: Any,
    ) -> list[dict[str, Any]]:
        assert topics[1] == '0x' + address[2:].lower().zfill(64)
        calls.append((from_block, to_block))
        if split and len(calls) == 1:
            raise RequestTooLargeError('range too large')
        return []

    with (
        patch.object(inquirer, '_get_indexers_in_order', return_value=[
            (EvmIndexer.BLOCKSCOUT, inquirer.blockscout),
        ]),
        patch.object(inquirer.blockscout, 'get_logs', side_effect=get_logs),
        patch.object(inquirer, '_get_latest_block_number', side_effect=AssertionError),
        patch.object(inquirer, 'get_block_by_number', side_effect=AssertionError),
        patch.object(
            gnosis_transactions, '_save_bridge_progress',
            wraps=gnosis_transactions._save_bridge_progress,
        ) as save,
    ):
        for _ in range(2):
            gnosis_transactions.get_chain_specific_multiaddress_data([address], query_end=end)

    expected = [(DEPLOYED_BLOCK, end.block)]
    if split:
        mid = (DEPLOYED_BLOCK + end.block) // 2
        expected.extend([(DEPLOYED_BLOCK, mid), (mid + 1, end.block)])
    assert calls == expected
    assert save.call_count == (2 if split else 1)
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}') == (  # noqa: E501
            DEPLOYED_TS, end.timestamp,
        )


def test_gnosis_bridge_partial_page(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
) -> None:
    """A full page must not advance the checkpoint beyond its last complete block."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    end = QueryEnd(timestamp=Timestamp(1798800529), block=50087183, failed=frozenset())
    inquirer = gnosis_transactions.evm_inquirer
    boundary = DEPLOYED_BLOCK + 100
    page = [{'blockNumber': boundary, 'topics': ['0x0', '0x1']}] * 1000
    with (
        patch.object(inquirer, '_get_indexers_in_order', return_value=[
            (EvmIndexer.BLOCKSCOUT, inquirer.blockscout),
        ]),
        patch.object(inquirer.blockscout, 'get_logs', side_effect=[page, page]) as logs,
        patch.object(inquirer, 'get_block_timestamp', return_value=1586609555) as block,
    ):
        gnosis_transactions.get_chain_specific_multiaddress_data([address], query_end=end)

    assert [call.kwargs['from_block'] for call in logs.call_args_list] == [
        DEPLOYED_BLOCK, boundary,
    ]
    block.assert_called_once_with(block_number=boundary - 1, full_transactions=False)
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}') == (  # noqa: E501
            DEPLOYED_TS, 1586609555,
        )


@pytest.mark.parametrize('cause', [FailureCause.NETWORK, FailureCause.REMOTE_REJECTED])
@pytest.mark.parametrize('fallback_fails', [False, True])
def test_gnosis_bridge_window_fallback(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        cause: FailureCause,
        fallback_fails: bool,
) -> None:
    """Retry the outstanding range in standard windows, stopping if a window also fails."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    boundary = DEPLOYED_BLOCK + 100
    end = QueryEnd(timestamp=Timestamp(1798800529), block=boundary + 600_010, failed=frozenset())
    inquirer = gnosis_transactions.evm_inquirer
    page = [{'blockNumber': boundary, 'topics': ['0x0', '0x1']}] * 1000
    inquirer.block_to_timestamp_cache.add(key=end.block, value=end.timestamp)
    inquirer.block_to_timestamp_cache.add(key=boundary - 1, value=Timestamp(1586609000))
    error = RemoteError('provider failed', cause=cause)
    with (
        patch.object(inquirer, '_get_indexers_in_order', return_value=[
            (EvmIndexer.BLOCKSCOUT, inquirer.blockscout),
        ]),
        patch.object(inquirer.blockscout, 'get_logs', side_effect=[
            page, error, [], error if fallback_fails else [], [],
        ]) as logs,
        patch.object(inquirer, 'get_block_by_number', return_value={
            'timestamp': 1586609555,
        }) as block,
    ):
        gnosis_transactions.get_chain_specific_multiaddress_data([address], query_end=end)

    expected = [
        (DEPLOYED_BLOCK, end.block),
        (boundary, end.block),
        (boundary, boundary + 300_000),
        (boundary + 300_001, boundary + 600_001),
    ]
    if fallback_fails:
        block.assert_called_once_with(num=boundary + 300_000, call_order=None, full_transactions=False)  # noqa: E501
    else:
        expected.append((boundary + 600_002, end.block))
        block.assert_not_called()
    assert [
        (call.kwargs['from_block'], call.kwargs['to_block']) for call in logs.call_args_list
    ] == expected
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}') == (  # noqa: E501
            DEPLOYED_TS, 1586609555 if fallback_fails else end.timestamp,
        )


@pytest.mark.parametrize('owned_node', [False, True])
def test_gnosis_bridge_lagging_provider(
        database: DBHandler,
        gnosis_transactions: GnosisTransactions,
        owned_node: bool,
) -> None:
    """Only save coverage up to the block the provider actually scanned."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    end = QueryEnd(timestamp=Timestamp(1798800529), block=DEPLOYED_BLOCK + 100, failed=frozenset())
    inquirer = gnosis_transactions.evm_inquirer
    covered = end.block - 20 if owned_node else end.block
    covered_ts = Timestamp(end.timestamp - 3600)
    inquirer.block_to_timestamp_cache.add(key=covered, value=covered_ts)
    web3 = MagicMock() if owned_node else None
    if web3 is not None:
        web3.eth.block_number = covered
        web3.eth.get_logs.return_value = []

    def query(method: Any, call_order: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return method(web3=web3, **kwargs)

    with (
        patch.object(inquirer, '_query', side_effect=query),
        patch.object(inquirer, '_try_indexers', return_value=[]),
        patch.object(inquirer, 'get_block_by_number', side_effect=AssertionError),
    ):
        gnosis_transactions.get_chain_specific_multiaddress_data([address], query_end=end)

    if web3 is not None:
        assert web3.eth.get_logs.call_args.args[0]['toBlock'] == covered
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}') == (  # noqa: E501
            DEPLOYED_TS, covered_ts,
        )


def test_bridge_keeps_progress_when_final_timestamp_fails(
        gnosis_transactions: GnosisTransactions,
        database: DBHandler,
) -> None:
    """A provider outage after several windows leaves a durable point to resume from."""
    address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    end = QueryEnd(
        timestamp=Timestamp(1798800529), block=DEPLOYED_BLOCK + 900_000, failed=frozenset(),
    )
    inquirer = gnosis_transactions.evm_inquirer
    failure = RemoteError('quota exhausted', cause=FailureCause.RATE_LIMITED)
    inquirer.block_to_timestamp_cache.add(
        key=DEPLOYED_BLOCK + 300_000, value=Timestamp(1586609555),
    )
    with (
        patch.object(inquirer, '_get_indexers_in_order', return_value=[
            (EvmIndexer.BLOCKSCOUT, inquirer.blockscout),
        ]),
        patch.object(inquirer.blockscout, 'get_logs', side_effect=[
            RemoteError('timeout', cause=FailureCause.NETWORK), [], [], failure,
        ]) as logs,
        patch.object(inquirer, 'get_block_by_number', side_effect=failure),
    ):
        gnosis_transactions.get_chain_specific_multiaddress_data([address], query_end=end)

    assert logs.call_count == 4
    with database.conn.read_ctx() as cursor:
        assert database.get_used_query_range(
            cursor, f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}',
        ) == (DEPLOYED_TS, 1586609555)
