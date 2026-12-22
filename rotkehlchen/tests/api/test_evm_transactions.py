import random
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.chain.ethereum.modules.makerdao.sai.constants import CPT_SAI
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.l2_with_l1_fees.transactions import L2WithL1FeesTransactions
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.connections.types import ConnectorIdentifier
from rotkehlchen.constants import DAY_IN_SECONDS
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.constants import CHAIN_EVENT_FIELDS, TX_DECODED, TX_INTERNALS_QUERIED
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EVENTS_WITH_COUNTERPARTY_JOIN, EvmTransactionsFilterQuery
from rotkehlchen.db.history_events import HISTORY_BASE_ENTRY_FIELDS
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_async_response,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.ethereum import (
    TEST_ADDR1,
    TEST_ADDR2,
    setup_ethereum_transactions_test,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    CHAINS_WITH_TRANSACTIONS,
    ApiKey,
    ApiSecret,
    ChainID,
    ChecksumEvmAddress,
    SolanaAddress,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.drivers.sqlite import DBCursor

ADDY = string_to_evm_address('0x48ac67dC110BC42FC2D01a68b8E52FD04A5e87AF')
YABIR_ADDRESS = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')


def _assert_evm_transaction_status(
        cursor: DBCursor,
        tx_hash: str,
        chain_id: ChainID,
        address: ChecksumEvmAddress,
        transaction_should_exist: bool,
) -> None:
    """Asserts whether an evm transaction is present in the database.

    If `transaction_should_exist` is False, the assertion is negated.
    """
    # check that the transaction was added
    tx_id_query = cursor.execute(
        'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
        (hexstring_to_bytes(tx_hash), chain_id.value),
    ).fetchone()
    assert tx_id_query is not None if transaction_should_exist else tx_id_query is None

    tx_id = -1 if tx_id_query is None else tx_id_query[0]

    # and the address was associated with the transaction
    count = cursor.execute(
        'SELECT COUNT(*) FROM evmtx_address_mappings WHERE tx_id=? AND address=?',
        (tx_id, address),
    ).fetchone()
    assert count[0] == 1 if transaction_should_exist else count[0] == 0


@pytest.mark.parametrize('ethereum_accounts', [[YABIR_ADDRESS]])
@pytest.mark.parametrize('hyperliquid_accounts', [[YABIR_ADDRESS]])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [FVal(1.5)])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_query_transactions(rotkehlchen_api_server: APIServer) -> None:
    """Query one address's transactions across Ethereum and Hyperliquid."""
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
        json={
            'async_query': False,
            'from_timestamp': 1758672000,  # 2025-09-24 00:00:00 UTC
            'to_timestamp': 1758758399,  # 2025-09-24 23:59:59 UTC
        },
    )
    assert assert_proper_sync_response_with_result(response) is True

    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = DBEvmTx(rotki.data.db).get_transactions(
            cursor, EvmTransactionsFilterQuery.make(),
        )

    chain_ids = [transaction.chain_id for transaction in transactions]
    assert chain_ids.count(ChainID.ETHEREUM) == 1
    assert chain_ids.count(ChainID.HYPERLIQUID) == 4
    assert len(chain_ids) == 5


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
@pytest.mark.parametrize('solana_accounts', [['4DrfzUpTdNtfr7D1RBVw2WhPshasifw97mH3aj27Skp9']])
@pytest.mark.parametrize('have_decoders', [[True]])
def test_transaction_reference_addition(rotkehlchen_api_server: APIServer, solana_accounts: list[SolanaAddress]) -> None:  # noqa: E501
    """Test that adding a transaction by reference works as expected."""
    is_async_query = random.choice([True, False])
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    tx_hash = '0xf7049668cb7cbb9c00d80092b2dce7ea59984f4c52c83e5c0940535a93f3d5a0'
    random_tx_hash = '0x4ad739488421162a45bf28aa66df580d8d1c790307d637e798e2180d71f12fd8'
    chain_id = ChainID.ETHEREUM
    expected_decoded_events = [
        # gas transaction is only added for tracked accounts.
        EvmEvent(
            identifier=1,
            tx_ref=deserialize_evm_tx_hash(tx_hash),
            sequence_index=22,
            timestamp=TimestampMS(1513958719000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label='0x01349510117dC9081937794939552463F5616dfb',
            notes='Create CDP 131',
            counterparty=CPT_SAI,
            address=string_to_evm_address('0x448a5065aeBB8E423F0896E6c5D525C040f59af3'),
        ),
    ]
    # first check that there's no such transaction in the db
    with database.conn.read_ctx() as cursor:
        _assert_evm_transaction_status(
            cursor=cursor,
            tx_hash=tx_hash,
            chain_id=chain_id,
            address=ADDY,
            transaction_should_exist=False,
        )

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={
            'async_query': is_async_query,
            'blockchain': (blockchain := str(chain_id.to_blockchain().serialize())),
            'tx_ref': tx_hash,
            'associated_address': ADDY,
        },
    )
    assert assert_proper_response_with_result(
        response=response,
        rotkehlchen_api_server=rotkehlchen_api_server,
        async_query=is_async_query,
    )

    # now see that the transaction is present in the db
    # and the transaction was decoded properly
    with database.conn.read_ctx() as cursor:
        _assert_evm_transaction_status(
            cursor=cursor,
            tx_hash=tx_hash,
            chain_id=chain_id,
            address=ADDY,
            transaction_should_exist=True,
        )
        cursor.execute(f'SELECT {HISTORY_BASE_ENTRY_FIELDS}, {CHAIN_EVENT_FIELDS} {EVENTS_WITH_COUNTERPARTY_JOIN} WHERE tx_ref=?', (hexstring_to_bytes(tx_hash),))  # noqa: E501
        events = [EvmEvent.deserialize_from_db(entry[1:]) for entry in cursor]
        assert expected_decoded_events == events

    # check for errors
    # use an unsupported blockchain and see that it fails
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={
            'async_query': is_async_query,
            'blockchain': SupportedBlockchain.KUSAMA.serialize(),
            'tx_ref': tx_hash,
            'associated_address': ADDY,
        },
    )
    assert_error_response(response, 'rotki does not support transactions for kusama')

    # add an already existing transaction
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={
            'async_query': is_async_query,
            'blockchain': blockchain,
            'tx_ref': tx_hash,
            'associated_address': ADDY,
        },
    )
    assert_error_response(response, f'tx_ref {tx_hash} for {blockchain} already present in the database')  # noqa: E501

    # use an associated address that is not tracked by rotki
    random_address = make_evm_address()
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={
            'async_query': is_async_query,
            'blockchain': blockchain,
            'tx_ref': random_tx_hash,
            'associated_address': random_address,
        },
    )
    assert_error_response(response, f'address {random_address} provided is not tracked by rotki for {blockchain}')  # noqa: E501

    # use a tx_hash that does not exist on-chain
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={
            'async_query': is_async_query,
            'blockchain': blockchain,
            'tx_ref': random_tx_hash,
            'associated_address': ADDY,
        },
    )
    if is_async_query:
        task_id = assert_ok_async_response(response)
        response_data = wait_for_async_task(rotkehlchen_api_server, task_id)
        assert_error_async_response(response_data, f'Transaction {random_tx_hash} was not found on ethereum', status_code=HTTPStatus.NOT_FOUND)  # noqa: E501
    else:
        assert_error_response(response, f'Transaction {random_tx_hash} was not found on ethereum', status_code=HTTPStatus.NOT_FOUND)  # noqa: E501

    # Test Solana transaction addition
    assert assert_proper_response_with_result(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={
                'async_query': is_async_query,
                'blockchain': 'solana',
                'tx_ref': (solana_signature := '2RrXcP3MMgjjt46SJ34wT4pXKhCV94psPJnZgVyVRkPZpk5JSmCMgFyd1rwKuz3LMTAi3hhay11N41YPtodav81z'),  # noqa: E501
                'associated_address': solana_accounts[0],
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
        async_query=is_async_query,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM solana_transactions WHERE signature=?', (deserialize_tx_signature(solana_signature).to_bytes(),)).fetchone()[0] == 1  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM history_events WHERE group_identifier=?', (solana_signature,)).fetchone()[0] == 2  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xb8553D9ee35dd23BB96fbd679E651B929821969B']])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.freeze_time('2022-12-30 06:06:00 GMT')
def test_force_refetch_evm_transactions_success(
        ethereum_accounts: list[ChecksumEvmAddress],
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that force refetching EVM transactions works successfully"""
    now = ts_now()
    four_days_ago = Timestamp(now - 4 * DAY_IN_SECONDS)
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    db_evmtx = DBEvmTx(db)

    # First, query all transactions to get initial state
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={'async_query': False},
    )
    assert_proper_sync_response_with_result(response)

    # Count initial transactions
    total_transaction_count = db_evmtx.count_evm_transactions(ChainID.ETHEREUM)
    with db.conn.read_ctx() as cursor:
        expected_hashes = {
            str(deserialize_evm_tx_hash(tx_hash))
            for (tx_hash,) in cursor.execute(
                'SELECT tx_hash FROM evm_transactions WHERE chain_id = ? AND timestamp >= ? AND timestamp <= ?',  # noqa: E501
                (ChainID.ETHEREUM.serialize_for_db(), four_days_ago, now),
            )
        }

    # Delete some transactions to simulate missing data
    with db.conn.write_ctx() as cursor:
        removed_transactions = cursor.execute(
            'DELETE FROM evm_transactions WHERE chain_id = ? AND timestamp >= ? AND timestamp <= ?',  # noqa: E501
            (ChainID.ETHEREUM.serialize_for_db(), four_days_ago, now),
        ).rowcount

    # Count transactions after deletion
    assert db_evmtx.count_evm_transactions(ChainID.ETHEREUM) == 8

    # Now, refetch the transactions
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'refetchtransactionsresource',
        ), json={
            'async_query': False,
            'from_timestamp': four_days_ago,
            'to_timestamp': now,
            'chain': SupportedBlockchain.ETHEREUM.serialize(),
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['new_transactions_count'] == removed_transactions
    assert (
        len(result['new_transactions'][SupportedBlockchain.ETHEREUM.serialize()]) ==
        removed_transactions
    )
    assert set(result['new_transactions'][SupportedBlockchain.ETHEREUM.serialize()]) == expected_hashes  # noqa: E501

    # Count transactions after refetch
    assert total_transaction_count == db_evmtx.count_evm_transactions(ChainID.ETHEREUM)

    # check validation errors
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'refetchtransactionsresource',
        ), json={
            'async_query': False,
            'from_timestamp': four_days_ago,
            'to_timestamp': now,
            'address': ZERO_ADDRESS,
            'chain': SupportedBlockchain.ETHEREUM.serialize(),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='is not tracked by rotki',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'refetchtransactionsresource',
        ), json={
            'async_query': False,
            'from_timestamp': four_days_ago,
            'to_timestamp': now,
            'address': ethereum_accounts[0],
            'chain': SupportedBlockchain.ARBITRUM_ONE.serialize(),
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='is not tracked by rotki',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_history_status_summary(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that querying the transactions status endpoint works correctly.
    Checks both with and without txs and queried ranges in the DB.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historystatussummaryresource'),
        json={'async_query': (async_query := random.choice([False, True]))},
    )
    result = assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)
    assert result == {
        'evm_last_queried_ts': 0,
        'exchanges_last_queried_ts': 0,
        'undecoded_tx_count': 0,
        'has_evm_accounts': True,
        'has_exchanges_accounts': False,
    }

    # Add some undecoded txs to the db
    setup_ethereum_transactions_test(
        database=rotki.data.db,
        transaction_already_queried=True,
        one_receipt_in_db=True,
        second_receipt_in_db=True,
    )
    # Manually set query ranges instead of making actual API calls
    last_queried_ts = Timestamp(100)
    with rotki.data.db.user_write() as write_cursor:
        for address in ethereum_accounts:
            write_cursor.execute(
                'INSERT OR REPLACE INTO used_query_ranges(name, start_ts, end_ts) '
                'VALUES (?, ?, ?)',
                (f'ETHtxs_{address}', 0, last_queried_ts),
            )

    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historystatussummaryresource'),
        json={'async_query': async_query},
    )
    result = assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)
    assert result == {
        'evm_last_queried_ts': last_queried_ts,
        'exchanges_last_queried_ts': 0,
        'undecoded_tx_count': 2,
        'has_evm_accounts': True,
        'has_exchanges_accounts': False,
    }

    # Remove all ethereum accounts to test has_evm_accounts: False
    with rotki.data.db.conn.write_ctx() as write_cursor:
        rotki.data.db.remove_single_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            accounts=ethereum_accounts,
        )

    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historystatussummaryresource'),
        json={'async_query': async_query},
    )
    result = assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)
    assert result == {
        'evm_last_queried_ts': 0,
        'exchanges_last_queried_ts': 0,
        'undecoded_tx_count': 0,
        'has_evm_accounts': False,
        'has_exchanges_accounts': False,
    }

    # a connection counts as an account and its progress is stored under its identifier
    with rotki.data.db.user_write() as write_cursor:
        connection = DBConnections.add(
            write_cursor=write_cursor,
            name='kraken1',
            connector=ConnectorIdentifier(LOCATION_KRAKEN),
            location=LOCATION_KRAKEN,
            api_key=ApiKey('key'),
            api_secret=ApiSecret(b'secret'),
        )
        write_cursor.execute(
            'INSERT INTO used_query_ranges(name, start_ts, end_ts) VALUES (?, ?, ?)',
            (f'{connection.identifier}_history_events', 0, last_queried_ts),
        )

    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'historystatussummaryresource'),
        json={'async_query': async_query},
    )
    result = assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)
    assert result['exchanges_last_queried_ts'] == last_queried_ts
    assert result['has_exchanges_accounts'] is True


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('async_query', [False, True])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_latest_blockchain_transaction_timestamps(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        async_query: bool,
) -> None:
    """The endpoint reads raw transactions and their address mappings, not history events."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    evm_address = ethereum_accounts[0]
    zksync_address = make_evm_address()
    solana_address = '3nLtkK8knvR6V9x6YdQW1fJ3uV6d2W9V8M9QpJc5mN7H'
    btc_address = 'bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0'
    bch_address = 'qrfec2pytp47p5drvfsdexqd0ue4r3hrhv9tq7vj5z'
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
            (SupportedBlockchain.ZKSYNC_LITE.value, zksync_address),
        )
        write_cursor.execute(
            'INSERT INTO evm_transactions(tx_hash, chain_id, timestamp, block_number, '
            'from_address, to_address, value, gas, gas_price, gas_used, input_data, nonce) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (b'evm-older', ChainID.ETHEREUM.value, 100, 1, evm_address, None, '0', '0', '0', '0', b'', 0),  # noqa: E501
        )
        write_cursor.execute(
            'INSERT INTO evmtx_address_mappings(tx_id, address) VALUES (?, ?)',
            (write_cursor.lastrowid, evm_address),
        )
        write_cursor.execute(
            'INSERT INTO evm_transactions(tx_hash, chain_id, timestamp, block_number, '
            'from_address, to_address, value, gas, gas_price, gas_used, input_data, nonce) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (b'evm-newer', ChainID.ETHEREUM.value, 120, 2, evm_address, None, '0', '0', '0', '0', b'', 1),  # noqa: E501
        )
        write_cursor.execute(
            'INSERT INTO zksynclite_transactions(tx_hash, timestamp, block_number, from_address, '
            'to_address, asset, amount) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (b'zksync', 200, 1, zksync_address, make_evm_address(), 'ETH', '1'),
        )
        write_cursor.execute(
            'INSERT INTO solana_transactions(slot, fee, block_time, success, signature) '
            'VALUES (?, ?, ?, ?, ?)',
            (1, 1, 300, 1, b'solana'),
        )
        write_cursor.execute(
            'INSERT INTO solanatx_address_mappings(tx_id, address) VALUES (?, ?)',
            (write_cursor.lastrowid, solana_address),
        )
        for location, tx_id, timestamp, address in (
            (LOCATION_BITCOIN, 'btc-tx', 400, btc_address),
            (LOCATION_BITCOIN_CASH, 'bch-tx', 500, bch_address),
        ):
            write_cursor.execute(
                'INSERT INTO bitcoin_transactions(location, tx_id, timestamp, block_height, fee) '
                'VALUES (?, ?, ?, ?, ?)',
                (location, tx_id, timestamp, 1, 1),
            )
            write_cursor.execute(
                'INSERT INTO bitcointx_address_mappings(tx_id, address) VALUES (?, ?)',
                (write_cursor.lastrowid, address),
            )

    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'latestblockchaintransactiontimestampsresource'),
        json={'async_query': async_query},
    )
    result = assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)
    assert result == {
        chain.serialize(): {'latest_timestamp': 0, 'addresses': {}}
        for chain in CHAINS_WITH_TRANSACTIONS
    } | {
        SupportedBlockchain.ETHEREUM.serialize(): {
            'latest_timestamp': 120,
            'addresses': {evm_address: 100},
        },
        SupportedBlockchain.ZKSYNC_LITE.serialize(): {
            'latest_timestamp': 200,
            'addresses': {zksync_address: 200},
        },
        SupportedBlockchain.SOLANA.serialize(): {
            'latest_timestamp': 300,
            'addresses': {solana_address: 300},
        },
        SupportedBlockchain.BITCOIN.serialize(): {
            'latest_timestamp': 400,
            'addresses': {btc_address: 400},
        },
        SupportedBlockchain.BITCOIN_CASH.serialize(): {
            'latest_timestamp': 500,
            'addresses': {bch_address: 500},
        },
    }


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
def test_force_refetch_transactions_without_chain(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that force refetching transactions without specifying a chain works."""
    now = ts_now()
    four_days_ago = Timestamp(now - 4 * DAY_IN_SECONDS)

    for extra_params in [
        {},  # no chain, no address: queries all tracked chains
        {'address': ethereum_accounts[0]},  # address but no chain
    ]:
        with patch(
            'rotkehlchen.chain.evm.transactions.EvmTransactions.refetch_transactions_for_address',
            return_value=[],
        ) as mock_refetch:
            assert assert_proper_sync_response_with_result(requests.post(
                api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource'),
                json={
                    'async_query': False,
                    'from_timestamp': four_days_ago,
                    'to_timestamp': now,
                    **extra_params,
                },
            )) == {
                'new_transactions': {},
                'new_transactions_count': 0,
                'new_history_events_count': 0,
            }
            mock_refetch.assert_called_once_with(
                address=ethereum_accounts[0],
                start_ts=four_days_ago,
                end_ts=now,
                return_queried_hashes=True,
            )


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('should_mock_price_queries', [True])
def test_force_redecode_repairs_unresolved_l1_fee(
        rotkehlchen_api_server: APIServer,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """A user-triggered redecode of the whole chain asks again for an unresolved fee and
    repairs it."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.optimism.transactions
    assert isinstance(transactions, L2WithL1FeesTransactions)
    with rotki.data.db.user_write() as write_cursor:
        transactions.dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[L2WithL1FeesTransaction(
                tx_hash=(tx_hash := make_evm_tx_hash()),
                chain_id=ChainID.OPTIMISM,
                timestamp=Timestamp(1689113567),
                block_number=106757395,
                from_address=optimism_accounts[0],
                to_address=make_evm_address(),
                value=0,
                gas=21000,
                gas_price=1,
                gas_used=21000,
                input_data=b'',
                nonce=1,
                l1_fee=None,
            )],
            relevant_address=optimism_accounts[0],
        )
        tx_id = transactions.dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.OPTIMISM,
            data={
                'transactionHash': str(tx_hash),
                'contractAddress': None,
                'status': 1,
                'type': 0,
                'logs': [],
            },
        )
        write_cursor.execute(  # avoid querying internal transactions during the decode
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_INTERNALS_QUERIED),
        )

    with patch.object(
        transactions.evm_inquirer,
        'maybe_get_l1_fees',
        return_value=321,
    ) as indexer_fee_query:
        assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
                json={'async_query': False, 'ignore_cache': True, 'chain': 'optimism'},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
            async_query=False,
        )

    indexer_fee_query.assert_called_once_with(
        account=optimism_accounts[0],
        tx_hash=tx_hash,
        block_number=106757395,
    )
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT l1_fee FROM optimism_transactions WHERE tx_id=?', (tx_id,),
        ).fetchone() == ('321',)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_targeted_refetch(rotkehlchen_api_server: APIServer) -> None:
    """Retrying an interrupted refetch must pick up unprocessed hashes, even without receipts."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    url = api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource')
    window: dict[str, str | int] = {
        'chain': SupportedBlockchain.ETHEREUM.serialize(),
        'address': TEST_ADDR1,
        'from_timestamp': 100,
        'to_timestamp': 200,
    }
    payload = {**window, 'async_query': False}
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=cursor,
            evm_transactions=[tx := make_ethereum_transaction(timestamp=Timestamp(200))],
            relevant_address=TEST_ADDR1,
        )

    with patch(
        'rotkehlchen.chain.evm.transactions.EvmTransactions.refetch_transactions_for_address',
        return_value=[],
    ):
        result = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert result['new_transactions_count'] == 0
        assert result['needs_decoding'] is True

        # A completed pass can leave the receipt missing and the same transaction pending.
        with patch(
            'rotkehlchen.chain.evm.transactions.EvmTransactions.get_receipts_for_transactions_missing_them',
        ) as fetch_receipts:
            assert_proper_sync_response_with_result(requests.post(
                api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
                json={'chain': window['chain']},
            ))
            fetch_receipts.assert_called_once_with()

        assert assert_proper_sync_response_with_result(requests.get(url, params=window)) == {
            'needs_decoding': True,
        }
        assert assert_proper_sync_response_with_result(requests.get(
            url, params={**window, 'to_timestamp': 199},
        )) == {'needs_decoding': False}
        assert assert_proper_sync_response_with_result(requests.get(
            url, params={**window, 'address': TEST_ADDR2},
        )) == {'needs_decoding': False}
        outside = assert_proper_sync_response_with_result(requests.post(
            url, json={**payload, 'to_timestamp': 199},
        ))
        assert not outside.get('needs_decoding')
        second_address = {**payload, 'address': TEST_ADDR2}
        unrelated = assert_proper_sync_response_with_result(requests.post(
            url, json=second_address,
        ))
        assert not unrelated.get('needs_decoding')

        with database.user_write() as cursor:
            cursor.execute(
                'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
                (tx.get_or_query_db_id(cursor), TX_DECODED),
            )
        assert assert_proper_sync_response_with_result(requests.get(url, params=window)) == {
            'needs_decoding': False,
        }
        decoded = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert not decoded.get('needs_decoding')

        # Rediscovering this hash for another account invalidates its previous decode.
        with database.user_write() as cursor:
            assert DBEvmTx(database).add_transactions(
                write_cursor=cursor,
                evm_transactions=[tx],
                relevant_address=TEST_ADDR2,
            ) == []
        shared = assert_proper_sync_response_with_result(requests.post(url, json=second_address))
        assert shared['new_transactions_count'] == 0
        assert shared['needs_decoding'] is True


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_refetch_indexer_failure(rotkehlchen_api_server: APIServer) -> None:
    """A failed targeted query is an error. Bulk queries still retain successful addresses."""
    url = api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource')
    payload = {
        'chain': SupportedBlockchain.ETHEREUM.serialize(),
        'from_timestamp': 100,
        'to_timestamp': 200,
        'async_query': False,
    }
    error = RemoteError('indexer timed out', cause=FailureCause.NETWORK)
    with patch(
        'rotkehlchen.chain.evm.transactions.EvmTransactions.refetch_transactions_for_address',
        side_effect=[error, error, [tx_hash := make_evm_tx_hash()]],
    ):
        response = requests.post(url, json={**payload, 'address': TEST_ADDR1})
        assert_error_response(response, 'indexer timed out', status_code=HTTPStatus.BAD_GATEWAY)
        assert response.json()['cause'] == 'network'

        bulk = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert bulk['new_transactions'] == {payload['chain']: [str(tx_hash)]}
