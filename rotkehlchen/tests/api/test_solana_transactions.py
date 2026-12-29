import random
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Event, Lock
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.chain.solana.constants import SOLANA_V1_ACTIVATION_SLOT
from rotkehlchen.chain.solana.transactions import (
    MAX_BACKFILL_FAILED_ATTEMPTS,
    MAX_SIGNATURE_FAILED_ATTEMPTS,
)
from rotkehlchen.chain.solana.types import SolanaTransaction
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import TX_DECODED
from rotkehlchen.db.filtering import SolanaEventFilterQuery, SolanaTransactionsFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, MissingAPIKey, RemoteError
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.tests.db.test_solana_tx import create_test_solana_transactions
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_proper_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.factories import make_solana_address, make_solana_signature
from rotkehlchen.types import SolanaAddress, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.tests.fixtures import WebsocketReader


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address(), make_solana_address()]])
def test_remove_wallet_during_solana_decode(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A buffered fee event must not be written after its payer has been removed."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    manager = rotki.chains_aggregator.solana
    decoder = manager.transactions_decoder
    payer, other = solana_accounts
    tx = create_test_solana_transactions()[0][-1]
    tx.account_keys.insert(0, payer)
    with rotki.data.db.user_write() as cursor:
        manager.transactions.dbtx.add_transactions(cursor, [tx], payer)
        manager.transactions.dbtx.map_existing_transactions([tx.signature], other)

    ready, resume = Event(), Event()
    flush = decoder._flush_buffered_tx_event_writes
    acquire = decoder.undecoded_tx_query_lock.acquire

    def pause_flush(write_buffer: list) -> None:
        assert write_buffer[0][0][0].location_label == payer
        ready.set()
        assert resume.wait(timeout=10)
        flush(write_buffer)

    def acquire_lock(timeout: float) -> bool:
        if ready.is_set():
            resume.set()
        return acquire(timeout=timeout)

    with (
        patch.object(decoder, '_flush_buffered_tx_event_writes', side_effect=pause_flush),
        patch.object(decoder.undecoded_tx_query_lock, 'acquire', side_effect=acquire_lock),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        decode = executor.submit(decoder.get_and_decode_undecoded_transactions)
        try:
            assert ready.wait(timeout=10)
            rotki.remove_single_blockchain_accounts(SupportedBlockchain.SOLANA, [payer])
        finally:
            resume.set()
        assert decode.result(timeout=10) == [tx.signature]

    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM history_events WHERE location_label=?', (payer,),
        ).fetchone() is None
        assert cursor.execute(
            'SELECT 1 FROM solana_tx_mappings WHERE tx_id=? AND value=?',
            (tx.get_or_query_db_id(cursor), TX_DECODED),
        ).fetchone() is None


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address(), make_solana_address()]])
def test_remove_wallet_during_solana_sync(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Removal waits for discovery and queued syncs cannot recreate a deleted cursor."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    address, other = solana_accounts
    tx = create_test_solana_transactions()[0][0]
    with rotki.data.db.user_write() as cursor:
        transactions.dbtx.add_transactions(cursor, [tx], other)

    started, resume = Event(), Event()
    lock = transactions.address_tx_lock(address)

    def get_lock(wallet: SolanaAddress) -> Lock:
        assert wallet == address
        if lock.locked():  # Removal reached the lock while discovery was in flight.
            resume.set()
        return lock

    def discover(**_kwargs: object) -> list[Signature]:
        started.set()
        assert resume.wait(timeout=10)
        return [tx.signature]

    with (
        patch.object(transactions, 'address_tx_lock', side_effect=get_lock),
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address', side_effect=discover,
        ) as discovery,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        sync = executor.submit(transactions.query_transactions_for_address, address)
        try:
            assert started.wait(timeout=10)
            rotki.remove_single_blockchain_accounts(SupportedBlockchain.SOLANA, [address])
        finally:
            resume.set()

        sync.result(timeout=10)
        with rotki.data.db.conn.read_ctx() as cursor:
            assert list(cursor.execute(
                'SELECT address FROM solanatx_address_mappings',
            )) == [(other,)]
        transactions.query_transactions_for_address(address)
        assert transactions.query_transactions_in_range(
            address, Timestamp(0), ts_now(),
        ).new_signatures == []
        discovery.assert_called_once()


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
@pytest.mark.parametrize('failure', ['details', 'discovery'])
def test_solana_partial_bulk_refetch(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
        failure: str,
) -> None:
    """A bulk request reports committed transactions even if the wallet later fails."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    address = solana_accounts[0]
    tx, missing = create_test_solana_transactions()[0][:2]
    error = RemoteError('offline', cause=FailureCause.NETWORK)
    with rotki.data.db.user_write() as cursor:
        cursor.execute(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            (address, make_solana_address()),
        )

    with (
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address',
            side_effect=[[tx.signature], error] if failure == 'discovery' else [
                [tx.signature, missing.signature], [],
            ],
        ),
        patch.object(
            transactions.node_inquirer, 'get_transaction_for_signature',
            side_effect=[(tx, {}), error],
        ) as fetch,
        patch.object(
            transactions.helius, 'get_transactions', side_effect=MissingAPIKey('offline'),
        ),
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource'),
            json={
                'async_query': False,
                'from_timestamp': tx.block_time - 1,
                'to_timestamp': missing.block_time + 1,
                'chain': SupportedBlockchain.SOLANA.serialize(),
            },
        ))

    assert result['new_transactions_count'] == 1
    assert result['new_transactions'] == {'solana': [str(tx.signature)]}
    assert result['incomplete_addresses'] == {'solana': [address]}
    assert fetch.call_count == (1 if failure == 'discovery' else 2)


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address(), make_solana_address()]])
@pytest.mark.parametrize('via_ata', [False, True])
@pytest.mark.parametrize('offset', [-3, -1, 1])
def test_refetch_cached_solana_transaction(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
        via_ata: bool,
        offset: int,
) -> None:
    """New ownership of a cached transaction requires decoding without another download."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    address, other = solana_accounts
    target = make_solana_address() if via_ata else address
    decoder = rotki.chains_aggregator.solana.transactions_decoder
    tx = create_test_solana_transactions()[0][-1]
    tx.account_keys.insert(0, other)
    with rotki.data.db.user_write() as cursor:
        transactions.dbtx.add_transactions(cursor, [tx], other)
        if via_ata:
            cursor.execute(
                'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
                (address, target),
            )

    def fee_count() -> int:
        with rotki.data.db.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT COUNT(*) FROM history_events WHERE location_label=?', (other,),
            ).fetchone()[0]

    assert decoder.get_and_decode_undecoded_transactions() == [tx.signature]
    assert fee_count() == 1

    def refetch(start: int) -> dict:
        return assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource'),
            json={
                'async_query': False,
                'from_timestamp': start,
                'to_timestamp': start + 2,
                'chain': SupportedBlockchain.SOLANA.serialize(),
                'address': address,
            },
        ))

    with (
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address',
            side_effect=lambda address, **_: [tx.signature] if address == target else [],
        ) as discover,
        patch.object(transactions.helius, 'get_transactions') as enhanced,
        patch.object(transactions.node_inquirer, 'get_transaction_for_signature') as rpc,
    ):
        result = refetch(tx.block_time + offset)
        assert result['new_transactions_count'] == 0
        assert result['new_transactions'] == {}
        assert result['needs_decoding'] is True
        assert fee_count() == 0
        discover.side_effect, discover.return_value = None, []
        assert refetch(tx.block_time - 1)['needs_decoding'] is True
        assert 'needs_decoding' not in refetch(tx.block_time + 1)
        assert decoder.get_and_decode_undecoded_transactions() == [tx.signature]
        assert fee_count() == 1
        assert 'needs_decoding' not in refetch(tx.block_time - 1)
        enhanced.assert_not_called()
        rpc.assert_not_called()


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [['7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY']])
def test_query_solana_transactions(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that solana transactions are properly queried and decoded from the RPCs.
    Also checks that querying with existing txs in the DB only queries new transactions.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    solana_tx_db = DBSolanaTx(rotki.data.db)
    # Add a tx to the db with a recent timestamp to ensure the logic for getting the latest
    # signature from the DB only gets signatures for the queried address.
    with rotki.data.db.conn.write_ctx() as write_cursor:
        solana_tx_db.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[SolanaTransaction(
                fee=0,
                slot=1,
                success=True,
                signature=(fake_signature := make_solana_signature()),
                block_time=ts_now(),
                account_keys=[],
                instructions=[],
            )],
            relevant_address=make_solana_address(),
        )

    signature1 = deserialize_tx_signature('5vBFfTGrcdkE7ZdsUDSU2kRkhoFp4EgKtLLB6h2m1uQoG5wCddCkFGnNjXaHrV2r1kZ8CpJfh7UcWJ9tFXAyKc8Q')  # noqa: E501
    signature2 = deserialize_tx_signature('2ZYFMzQMpDFcAmXo2UMhGErSitNpuZ4zeu548QvMU8k37cgetF91wTYnGmN1oZq6EG7zXaZyNPCzWtakDnSJEtgF')  # noqa: E501
    signature3 = deserialize_tx_signature('LLco7QQYo9HVc8w6YZeabxrdhZAjQxGRvrk1hNCJPrHGYAELjh3HwQKvTA1n8bWmkcLyKkFivieooK8C9LvYZuy')  # noqa: E501
    tx_count = 1
    for signatures_list, until_sig in (
        ((signature1, signature2), None),  # First query ignores the tx already in the DB because it's for a different address.  # noqa: E501
        ((signature3,), signature1),
    ):
        with (
            patch.object(
                target=rotki.chains_aggregator.solana.node_inquirer,
                attribute='query_tx_signatures_for_address',
                side_effect=lambda address, until, sigs=signatures_list: sigs,
            ) as mock_query_tx_signatures_for_address,
            patch.object(
                target=rotki.chains_aggregator.solana.transactions.helius,
                attribute='get_transactions',
                wraps=rotki.chains_aggregator.solana.transactions.helius.get_transactions,
            ) as mock_helius_get_transactions,
            patch.object(
                target=rotki.chains_aggregator.solana.node_inquirer,
                attribute='get_transaction_for_signature',
                wraps=rotki.chains_aggregator.solana.node_inquirer.get_transaction_for_signature,
            ) as mock_rpc_get_transaction,
            patch.object(
                target=rotki.chains_aggregator.solana.node_inquirer,
                attribute='query_token_accounts_by_owner',
                side_effect=lambda account: [],
            ),
        ):
            response = requests.post(
                api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
                json={
                    'accounts': [{'address': solana_accounts[0], 'blockchain': 'solana'}],
                    'async_query': (async_query := random.choice([False, True])),
                },
            )
            assert assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)  # noqa: E501

        assert mock_query_tx_signatures_for_address.call_count == 1
        assert mock_query_tx_signatures_for_address.call_args_list[0].kwargs['until'] == until_sig
        assert mock_helius_get_transactions.call_count == 1  # tries to query helius first (but has no api key)  # noqa: E501
        assert mock_rpc_get_transaction.call_count == len(signatures_list)  # falls back to doing a single rpc query for each tx  # noqa: E501

        with rotki.data.db.conn.read_ctx() as cursor:
            db_transactions = DBSolanaTx(rotki.data.db).get_transactions(
                cursor=cursor,
                filter_=SolanaTransactionsFilterQuery.make(),
            )

        # Check that the expected number of txs are present with all the new signatures
        # having corresponding txs in the DB.
        tx_count += len(signatures_list)
        assert len(db_transactions) == tx_count
        all_signatures_from_db = [x.signature for x in db_transactions]
        assert all(x in all_signatures_from_db for x in signatures_list)

    # check the number of undecoded transactions
    assert assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
    )) == {'solana': {'undecoded': 4, 'total': 4}}
    # trigger tx decoding
    assert_proper_response(requests.post(
        api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
        json={'chain': 'solana', 'async_query': False},
    ))
    # check undecoded tx count again
    assert assert_proper_sync_response_with_result(requests.get(  # check undecoded tx count again
        api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
    )) == {}

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=SolanaEventFilterQuery.make(),
        )
        assert {signature1, signature2, signature3} == {
            deserialize_tx_signature(x.group_identifier) for x in events
        }
        assert str(fake_signature) in rotki.data.db.get_ignored_action_ids(cursor=cursor)


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [['7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY']])
def test_query_associated_token_account_transactions(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that an account's ATAs (Associated Token Accounts) also get their transactions queried
    when querying the account's transaction history.
    """
    usdc_ata = SolanaAddress('BeWvKX4GCSzfQdWgvzH1nzNFujCAktbV2wYrUMGpQz3')  # USDC
    jl_usdc_ata = SolanaAddress('5jwXuKpgFctqmJFRevWDXto3kAETYg4DrT9sXq6ZefKK')  # Jupiter Lend USDC  # noqa: E501
    user_address = solana_accounts[0]
    usdc_ata_signature = deserialize_tx_signature('3bg38hZgFD5xwnwf3gj3oik8F22kF3GtKZmQd3bj1syK7b9GCNqbGKnir4XuhjUXhpe4qQbeYPZjCzowLUH17Rx1')  # noqa: E501
    jlusdc_ata_signature = deserialize_tx_signature('2Cxrz8NWZvN7r13GbahJPHVjL21Japmp7ThvpA2AzCjwznA72Vbb2mkD4crGVnXEajJDVHJpkC1WueGMaKJToTks')  # noqa: E501
    main_account_signature = deserialize_tx_signature('5vBFfTGrcdkE7ZdsUDSU2kRkhoFp4EgKtLLB6h2m1uQoG5wCddCkFGnNjXaHrV2r1kZ8CpJfh7UcWJ9tFXAyKc8Q')  # noqa: E501

    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.conn.write_ctx() as write_cursor:
        # Add a couple ATAs to the DB. The actual ATA query is patched below.
        write_cursor.executemany(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            [(user_address, ata_address) for ata_address in [usdc_ata, jl_usdc_ata]],
        )

    def query_sigs_for_addr_mock(address: SolanaAddress, until: Signature) -> list[Signature]:
        """Mock returned signatures to avoid so many remote calls in this test"""
        if address == usdc_ata:
            return [usdc_ata_signature]
        elif address == jl_usdc_ata:
            return [jlusdc_ata_signature]
        else:  # address == user_address
            # the jlusdc sig is also returned here since the user_address paid the tx fee etc
            return [jlusdc_ata_signature, main_account_signature]

    with (
        patch.object(
            target=rotki.chains_aggregator.solana.node_inquirer,
            attribute='query_tx_signatures_for_address',
            side_effect=query_sigs_for_addr_mock,
        ) as mock_query_tx_signatures_for_address,
        patch.object(
            target=rotki.chains_aggregator.solana.node_inquirer,
            attribute='get_transaction_for_signature',
            wraps=rotki.chains_aggregator.solana.node_inquirer.get_transaction_for_signature,
        ) as mock_rpc_get_transaction,
        patch.object(
            target=rotki.chains_aggregator.solana.node_inquirer,
            attribute='query_token_accounts_by_owner',
            side_effect=lambda account: [],
        ),
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={
                'accounts': [{'address': user_address, 'blockchain': 'solana'}],
                'async_query': (async_query := random.choice([False, True])),
            },
        )
        assert assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)

    with rotki.data.db.conn.read_ctx() as cursor:
        db_transactions = DBSolanaTx(rotki.data.db).get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(),
        )

    assert {  # All signatures present in the DB
        x.signature for x in db_transactions
    } == {main_account_signature, jlusdc_ata_signature, usdc_ata_signature}
    assert {  # All ATAs and the main account queried.
        x.kwargs['address'] for x in mock_query_tx_signatures_for_address.call_args_list
    } == {usdc_ata, jl_usdc_ata, user_address}
    # Check that the get tx function is only called once for each signature despite the jl_usdc
    # signature being returned by both the main account and the jlusdc ata.
    assert mock_rpc_get_transaction.call_count == 3

    # Now query again and check that each ata is queried with the proper until signature.
    with (
        patch.object(
            target=rotki.chains_aggregator.solana.node_inquirer,
            attribute='query_tx_signatures_for_address',
            side_effect=lambda *args, **kwargs: [],
        ) as mock_query_tx_signatures_for_address,
        patch.object(
            target=rotki.chains_aggregator.solana.node_inquirer,
            attribute='query_token_accounts_by_owner',
            side_effect=lambda account: [],
        ),
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={
                'accounts': [{'address': solana_accounts[0], 'blockchain': 'solana'}],
                'async_query': (async_query := random.choice([False, True])),
            },
        )
        assert assert_proper_response_with_result(response, rotkehlchen_api_server, async_query)

    assert {
        (x.kwargs['address'], x.kwargs['until'])
        for x in mock_query_tx_signatures_for_address.call_args_list
    } == {
        (usdc_ata, usdc_ata_signature),
        (jl_usdc_ata, jlusdc_ata_signature),
        (user_address, jlusdc_ata_signature),  # the shared transaction is newer (slot 387409426)
    }


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
@pytest.mark.parametrize(('helius_result', 'cause'), [
    (MissingAPIKey('No key'), FailureCause.NETWORK),
    ([], FailureCause.RATE_LIMITED),
])
def test_retry_missing_solana_transaction(
        helius_result: MissingAPIKey | list[Signature],
        cause: FailureCause,
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Transient failures must not exhaust retries for a gap behind a newer transaction."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    address = solana_accounts[0]
    newest, missing, oldest = txs = [SolanaTransaction(
        fee=0,
        slot=slot,
        success=True,
        signature=make_solana_signature(),
        block_time=Timestamp(slot),
        account_keys=[],
        instructions=[],
    ) for slot in (3, 2, 1)]
    signatures = [tx.signature for tx in txs]
    url = api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource')
    payload = {'accounts': [{'address': address, 'blockchain': 'solana'}]}
    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            return_value=signatures,
        ) as discover,
        patch.object(
            transactions.helius,
            'get_transactions',
            side_effect=[helius_result or [] for _ in range(MAX_SIGNATURE_FAILED_ATTEMPTS + 2)],
        ),
        patch.object(
            transactions.node_inquirer,
            'get_transaction_for_signature',
            side_effect=[
                (newest, {}),
                RemoteError('empty transaction', cause=FailureCause.BAD_DATA),
                (oldest, {}),
                *[RemoteError('RPC unavailable', cause=cause)] * MAX_SIGNATURE_FAILED_ATTEMPTS,
                (missing, {}),
            ],
        ) as fetch,
    ):
        for _ in range(MAX_SIGNATURE_FAILED_ATTEMPTS + 1):
            response = requests.post(url, json=payload)
            assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
            assert f'Solana transaction history is incomplete for {address}' in response.json()['message']  # noqa: E501
            discover.return_value = []
            with transactions.database.conn.read_ctx() as cursor:
                assert transactions.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                    address=address,
                ) == f'{missing.signature}:1'
                assert transactions.dbtx.get_existing_signatures(cursor, signatures) == {
                    newest.signature, oldest.signature,
                }

        assert assert_proper_sync_response_with_result(requests.post(url, json=payload))
        discover.assert_called_with(address=address, until=newest.signature)
        fetch.assert_called_with(missing.signature)
        with transactions.database.conn.read_ctx() as cursor:
            assert transactions.dbtx.get_existing_signatures(cursor, signatures) == set(signatures)
            assert transactions.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                address=address,
            ) is None

        assert assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert fetch.call_count == 4 + MAX_SIGNATURE_FAILED_ATTEMPTS


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
def test_backfill_missed_v1_transactions(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A failed v1 recovery remains scheduled, succeeds on retry, and then stays dormant."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    user_address = solana_accounts[0]
    old_signature, missed_signature, second_missed_signature, new_signature = (
        make_solana_signature(),
        make_solana_signature(),
        make_solana_signature(),
        make_solana_signature(),
    )

    def make_transaction(
            signature: Signature,
            slot: int,
            block_time: Timestamp,
    ) -> SolanaTransaction:
        return SolanaTransaction(
            fee=0,
            slot=slot,
            success=True,
            signature=signature,
            block_time=block_time,
            account_keys=[],
            instructions=[],
        )

    with rotki.data.db.conn.write_ctx() as write_cursor:
        transactions.dbtx.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=[
                make_transaction(old_signature, SOLANA_V1_ACTIVATION_SLOT - 1, Timestamp(1)),
                make_transaction(new_signature, SOLANA_V1_ACTIVATION_SLOT + 2, Timestamp(3)),
            ],
            relevant_address=user_address,
        )
        rotki.data.db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
            value=SOLANA_V1_ACTIVATION_SLOT,
            address=user_address,
        )

    def query_signatures(
            address: SolanaAddress,
            before: Signature | None = None,
            until: Signature | None = None,
    ) -> list[Signature]:
        assert address == user_address
        assert before is None
        assert until == new_signature
        return []

    def query_signature_pages(
            address: SolanaAddress,
            before: Signature | None = None,
            until: Signature | None = None,
            min_slot: int | None = None,
    ) -> list[list[Signature]]:
        assert address == user_address
        assert before is None
        assert until == old_signature
        assert min_slot == SOLANA_V1_ACTIVATION_SLOT
        if query_signature_pages_mock.call_count > MAX_BACKFILL_FAILED_ATTEMPTS + 1:
            return []  # the final provider doesn't return the missing signature again

        return [[new_signature, missed_signature], [second_missed_signature]]

    with (
        patch.object(
            transactions.node_inquirer,
            'query_token_accounts_by_owner',
            return_value=[],
        ),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            side_effect=query_signatures,
        ) as query_signatures_mock,
        patch.object(
            transactions.node_inquirer,
            'query_tx_signature_pages_for_address',
            side_effect=query_signature_pages,
        ) as query_signature_pages_mock,
        patch.object(
            transactions.helius,
            'get_transactions',
            side_effect=MissingAPIKey('No Helius key'),
        ),
        patch.object(
            transactions.node_inquirer,
            'get_transaction_for_signature',
            side_effect=[
                RemoteError('temporary RPC failure', cause=FailureCause.NETWORK),
                (make_transaction(
                    second_missed_signature,
                    SOLANA_V1_ACTIVATION_SLOT,
                    Timestamp(2),
                ), {}),
                *[RemoteError('rate limited', cause=FailureCause.RATE_LIMITED)] * MAX_BACKFILL_FAILED_ATTEMPTS,  # noqa: E501
                (make_transaction(
                    missed_signature,
                    SOLANA_V1_ACTIVATION_SLOT + 1,
                    Timestamp(2),
                ), {}),
            ],
        ) as get_transaction_mock,
    ):
        for _ in range(MAX_BACKFILL_FAILED_ATTEMPTS + 1):
            with pytest.raises(IncompleteTransactionsQuery, match='Solana'):
                transactions.query_transactions_for_address(user_address)

        with rotki.data.db.conn.read_ctx() as cursor:
            assert rotki.data.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=user_address,
            ) == SOLANA_V1_ACTIVATION_SLOT
            assert transactions.dbtx.get_existing_signatures(
                cursor=cursor,
                signatures=[second_missed_signature],
            ) == {second_missed_signature}

        transactions.query_transactions_for_address(user_address)
        with rotki.data.db.conn.read_ctx() as cursor:
            assert rotki.data.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=user_address,
            ) is None
            assert transactions.dbtx.get_existing_signatures(
                cursor=cursor,
                signatures=[missed_signature, second_missed_signature],
            ) == {missed_signature, second_missed_signature}

        transactions.query_transactions_for_address(user_address)

    assert get_transaction_mock.call_count == 3 + MAX_BACKFILL_FAILED_ATTEMPTS
    assert query_signatures_mock.call_count == 3 + MAX_BACKFILL_FAILED_ATTEMPTS
    assert query_signature_pages_mock.call_count == 2 + MAX_BACKFILL_FAILED_ATTEMPTS


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
def test_backfill_retries_omitted_null_transaction(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A null response during backfill must survive a provider omitting it on the next page."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    address = solana_accounts[0]
    tx = create_test_solana_transactions()[0][0]
    with rotki.data.db.user_write() as cursor:
        rotki.data.db.set_dynamic_cache(
            write_cursor=cursor, name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
            address=address, value=tx.slot,
        )
    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address', return_value=[],
        ),
        patch.object(
            transactions.node_inquirer, 'query_tx_signature_pages_for_address',
            side_effect=[[[tx.signature]], []],
        ) as pages,
        patch.object(
            transactions.helius, 'get_transactions', side_effect=MissingAPIKey('offline'),
        ),
        patch.object(
            transactions.node_inquirer, 'get_transaction_for_signature',
            side_effect=[RemoteError('null transaction', cause=FailureCause.BAD_DATA), (tx, {})],
        ) as fetch,
    ):
        with pytest.raises(IncompleteTransactionsQuery):
            transactions.query_transactions_for_address(address)
        with rotki.data.db.conn.read_ctx() as cursor:
            assert rotki.data.db.get_dynamic_cache(
                cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=address,
            ) == f'{tx.signature}:1'
        transactions.query_transactions_for_address(address)
        transactions.query_transactions_for_address(address)
        assert pages.call_count == fetch.call_count == 2

    with rotki.data.db.conn.read_ctx() as cursor:
        assert transactions.dbtx.get_existing_signatures(cursor, [tx.signature]) == {tx.signature}
        for key in (
            DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT, DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
        ):
            assert rotki.data.db.get_dynamic_cache(
                cursor=cursor, name=key, address=address,
            ) is None


@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [[make_solana_address()]])
@pytest.mark.parametrize('recovery', ['backfill', 'pending', 'omitted', 'rediscovered', 'older'])
def test_backfill_gives_up_on_unrecoverable_transaction(
        rotkehlchen_api_server: APIServer,
        recovery: str,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Only consecutive runs recovering nothing count, and giving up removes the markers."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    user_address = solana_accounts[0]
    bad_signature, late_signature = make_solana_signature(), make_solana_signature()

    def get_failed_attempts() -> int | None:
        with rotki.data.db.conn.read_ctx() as cursor:
            return rotki.data.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS,
                address=user_address,
            )

    with rotki.data.db.conn.write_ctx() as write_cursor:
        rotki.data.db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
            value=SOLANA_V1_ACTIVATION_SLOT,
            address=user_address,
        )

    def sync(attempt: int) -> None:
        if attempt < MAX_SIGNATURE_FAILED_ATTEMPTS:
            with pytest.raises(IncompleteTransactionsQuery):
                transactions.query_transactions_for_address(user_address)
        else:
            transactions.query_transactions_for_address(user_address)

    def fetch(signature: Signature) -> tuple[SolanaTransaction, dict]:
        if signature == bad_signature or get_failed_attempts() is None:
            raise RemoteError('invalid transaction', cause=FailureCause.BAD_DATA)

        return SolanaTransaction(
            fee=0,
            slot=SOLANA_V1_ACTIVATION_SLOT - int(recovery == 'older'),
            success=True,
            signature=late_signature,
            block_time=Timestamp(1),
            account_keys=[],
            instructions=[],
        ), {}

    with (
        patch.object(
            transactions.node_inquirer,
            'query_token_accounts_by_owner',
            return_value=[],
        ),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            return_value=[],
        ) as discover,
        patch.object(
            transactions.node_inquirer,
            'query_tx_signature_pages_for_address',
            return_value=[[bad_signature]],
        ) as query_signature_pages_mock,
        patch.object(
            transactions.helius,
            'get_transactions',
            side_effect=MissingAPIKey('No Helius key'),
        ),
        patch.object(
            transactions.node_inquirer,
            'get_transaction_for_signature',
            side_effect=fetch,
        ) as fetch_mock,
    ):
        if recovery != 'backfill':
            query_signature_pages_mock.return_value = [[bad_signature, late_signature]]
        sync(1)
        assert get_failed_attempts() == 1
        if recovery == 'backfill':
            query_signature_pages_mock.return_value = [[bad_signature, late_signature]]
        else:
            if recovery != 'pending':
                query_signature_pages_mock.return_value = [[bad_signature]]
            if recovery == 'rediscovered':
                discover.return_value = [late_signature]
            with rotki.data.db.conn.write_ctx() as cursor:
                rotki.data.db.set_dynamic_cache(
                    write_cursor=cursor, name=DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS,
                    address=user_address, value=MAX_BACKFILL_FAILED_ATTEMPTS - 1,
                )
        sync(2)
        if recovery != 'older':
            assert get_failed_attempts() == 0
            for failed_attempts in range(1, MAX_BACKFILL_FAILED_ATTEMPTS):
                sync(2 + failed_attempts)
                assert get_failed_attempts() == failed_attempts

            transactions.query_transactions_for_address(user_address)
        assert get_failed_attempts() is None
        with rotki.data.db.conn.read_ctx() as cursor:
            assert rotki.data.db.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=user_address,
            ) is None

        if recovery == 'older':
            for attempt in range(3, MAX_SIGNATURE_FAILED_ATTEMPTS + 1):
                sync(attempt)
        transactions.query_transactions_for_address(user_address)
        assert sum(
            call.args[0] == bad_signature for call in fetch_mock.call_args_list
        ) == MAX_SIGNATURE_FAILED_ATTEMPTS

    # Only in-range recoveries reset the backfill budget.
    assert query_signature_pages_mock.call_count == (
        2 if recovery == 'older' else 2 + MAX_BACKFILL_FAILED_ATTEMPTS
    )


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [['BESNyuGgnCqmavmmtaEe5qMcDtwWgEFMtQzQmNnMYhp4']])
def test_backfill_recovers_v1_transactions_from_rpc(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Real v1 transactions between two stored ones are recovered by a sync.

    The stored transactions leave the gap an older rotki version would have left. The backfill
    starts at the slot of the older missed v1 transaction instead of the activation slot, so
    that the older stored transaction is used as the limit and the cassette stays small.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions = rotki.chains_aggregator.solana.transactions
    user_address = solana_accounts[0]
    usdc_ata = SolanaAddress('HUYmfTmLXVNcckCUxtsqmatbFAHYgXsRw8qT2HmwnhHV')
    missed_signatures = [deserialize_tx_signature(x) for x in (
        '33Edc73cXpb3szLdUq35EBHEBVtEuXs1qUiPYkt1icNmmewrfBjUpogtsnJE5aUGE6dm7UjRHRdKqFXmGn9TFQrf',
        '3KnUK4SuxzupLHNy9rqB2aST3B7kTfFdcUQ3yu2NnVZN4VXeJbNsAdXcFxcw7joQS9ySdVryPcTrEMEiserSsNHp',
    )]
    older_than_limit_signature = deserialize_tx_signature('5kxz3pTtwtQ1psnmpACuiA3rC8pAofTaKe7x9JCTm84zyafCHrEt7ydt78aJvUAG7MqZBPvD2BURhmhb5nmqi6hQ')  # noqa: E501
    newest_tx = transactions.get_or_create_transaction(
        signature=deserialize_tx_signature('3jjQJ6U3gX4vCXWf2hgCm1Xs2GTRwMtZt2hYasUzEBDJTD8v5PiyM1WfiJTCQsvRdrjc54G2TLRVr6kaAfmwhuMQ'),
        relevant_address=user_address,
    )
    transactions.get_or_create_transaction(
        signature=deserialize_tx_signature('2bsgd9X2Qm7Y1kkDdPyheSLyBb6NesLaGNEViwyFiAVXwWsNfJdbW9pMfayH4ZXHKLs97gavaXsG9wBuCxRJ63xj'),
        relevant_address=user_address,
    )
    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute(  # stops the regular sync of the ATA from querying its full history
            'INSERT INTO solanatx_address_mappings(tx_id, address) '
            'SELECT identifier, ? FROM solana_transactions WHERE signature=?',
            (usdc_ata, newest_tx.signature.to_bytes()),
        )
        rotki.data.db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
            value=462918690,
            address=user_address,
        )

    transactions.query_transactions_for_address(user_address)

    with rotki.data.db.conn.read_ctx() as cursor:
        assert transactions.dbtx.get_existing_signatures(
            cursor=cursor,
            signatures=[*missed_signatures, older_than_limit_signature],
        ) == set(missed_signatures)
        assert rotki.data.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
            address=user_address,
        ) is None


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[]])
@pytest.mark.parametrize('solana_accounts', [['7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY']])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_refetch_txs_in_range(
        rotkehlchen_api_server: APIServer,
        solana_accounts: list[SolanaAddress],
        websocket_connection: WebsocketReader,
) -> None:
    """Test that refetching transactions in a given range works properly both for the main user
    address and one of its ATAs.

    For the user address, 3 txs are added before refetching, 2 more are found during the refetch.
    For the ATA address, 1 tx is added before refetching, 2 more are found during the refetch.

    The time range queried is between the first and third tx originally added for the user address.
    The ATA address does not actually have any txs in this range, but since we can't query by
    timestamp in solana, it queries to the nearest existing tx, finding 2 more txs and ensuring
    that if there had been missing txs in this range they would be pulled.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    solana_tx_db = DBSolanaTx(rotki.data.db)
    for signature in (
        (signature1 := '5yPBcj2gPfWhkbRi3MFNigkJUzn67WKq4Xj8jEevBpwXRezZgBN6VArxDYTtggvW8xsbTvBJFntSkqiQoz4cgMbU'),  # noqa: E501
        (signature2 := 'zXGZgpE77nKe41FLFAvCrnK4BrnQvQzvcD9ddRJuPvBDca16BZbQe4zJYQSs9VWpYqvVL2Sqm2E3QQLwbA7ZjjV'),  # noqa: E501
        (signature3 := '2ZYFMzQMpDFcAmXo2UMhGErSitNpuZ4zeu548QvMU8k37cgetF91wTYnGmN1oZq6EG7zXaZyNPCzWtakDnSJEtgF'),  # noqa: E501
    ):
        rotki.chains_aggregator.solana.transactions.get_or_create_transaction(
            signature=deserialize_tx_signature(signature),
            relevant_address=(user_address := solana_accounts[0]),
        )

    rotki.chains_aggregator.solana.transactions.get_or_create_transaction(
        signature=deserialize_tx_signature(usdc_ata_signature := '4XaCfTLNno3rAETUgRC5tfPwzvvkJzARQYcyjas4nEyzkM7iFgZtHC2rY85JxJsb7baJqcnLSdqHdrhjgffQXuyo'),  # noqa: E501
        relevant_address=(usdc_ata := SolanaAddress('BeWvKX4GCSzfQdWgvzH1nzNFujCAktbV2wYrUMGpQz3')),  # noqa: E501
    )
    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            [(user_address, ata_address) for ata_address in [usdc_ata]],
        )

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'refetchtransactionsresource'),
        json={
            'async_query': False,
            'from_timestamp': 1753836930,
            'to_timestamp': 1753911940,
            'chain': SupportedBlockchain.SOLANA.serialize(),
            'address': user_address,
        },
    ))
    assert result['new_transactions_count'] == 4
    assert set(result['new_transactions'][SupportedBlockchain.SOLANA.serialize()]) == {
        '5HzJs4E3KobYW4dfDAvxzuUPriKdK71iPG7g7w3VQBC1bgpQmHjeevkBBmp8WFf3FeosqMkcgSHV5LPqwDfmvr2X',
        '4UoyrhPVWBCkiWUMWdyHUQQ29qMxCFXM6iXt7pL9ufaGgcnA8nz1qGQZfgKJcRURgvwmpLWeBVwfp1EJDZoVXPDA',
        '3bg38hZgFD5xwnwf3gj3oik8F22kF3GtKZmQd3bj1syK7b9GCNqbGKnir4XuhjUXhpe4qQbeYPZjCzowLUH17Rx1',
        '3Nz9gnhcxgYSeK7B9PNvabUDKCt37eYNaEx8kZoXBuvY3SS9xuw9emEPdwBPBcSBL1QZ8sBDR1xGpFLj3XGVGxFb',
    }
    websocket_connection.wait_until_messages_num(num=3, timeout=2)
    assert [msg['data']['status'] for msg in websocket_connection.messages if msg['data'].get('service') is None] == [  # skip helius message  # noqa: E501
        'querying_transactions_finished',
        'querying_transactions_started',
    ]

    with rotki.data.db.conn.read_ctx() as cursor:
        assert [
            (tx.block_time, str(tx.signature))
            for tx in solana_tx_db.get_transactions(
                cursor=cursor,
                filter_=SolanaTransactionsFilterQuery.make(),
            )
        ] == [
            (1753836925, signature1),
            (1753836965, '5HzJs4E3KobYW4dfDAvxzuUPriKdK71iPG7g7w3VQBC1bgpQmHjeevkBBmp8WFf3FeosqMkcgSHV5LPqwDfmvr2X'),  # noqa: E501
            (1753836967, signature2),
            (1753836968, '4UoyrhPVWBCkiWUMWdyHUQQ29qMxCFXM6iXt7pL9ufaGgcnA8nz1qGQZfgKJcRURgvwmpLWeBVwfp1EJDZoVXPDA'),  # noqa: E501
            (1753911942, signature3),
            (1762471060, '3Nz9gnhcxgYSeK7B9PNvabUDKCt37eYNaEx8kZoXBuvY3SS9xuw9emEPdwBPBcSBL1QZ8sBDR1xGpFLj3XGVGxFb'),  # noqa: E501
            (1762471062, '3bg38hZgFD5xwnwf3gj3oik8F22kF3GtKZmQd3bj1syK7b9GCNqbGKnir4XuhjUXhpe4qQbeYPZjCzowLUH17Rx1'),  # noqa: E501
            (1762473839, usdc_ata_signature),
        ]
