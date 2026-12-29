import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from json import dumps
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import MagicMock, call, patch

import pytest
import requests
from base58 import b58decode, b58encode

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.websockets.typedefs import TransactionStatusStep
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_solana_token, get_solana_token
from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode, SolanaNodeCapabilities
from rotkehlchen.chain.solana.constants import SOLANA_V1_ACTIVATION_SLOT
from rotkehlchen.chain.solana.decoding.constants import (
    SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR,
    SPL_TOKEN_PROGRAM,
)
from rotkehlchen.chain.solana.rpc import (
    Client,
    MemcmpOpts,
    Pubkey,
    SerdeJSONError,
    Signature,
    SolanaRpcException,
    TokenAccountOpts,
)
from rotkehlchen.chain.solana.transactions import MAX_SIGNATURE_FAILED_ATTEMPTS
from rotkehlchen.chain.solana.types import SolanaTransaction
from rotkehlchen.chain.solana.utils import (
    STAKE_ACCOUNT_DELEGATED_SIZE,
    STAKE_ACCOUNT_META_SIZE,
    MetadataInfo,
    MintInfo,
    StakeAccountInfo,
    deserialize_stake_account,
    is_solana_token_nft,
)
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL
from rotkehlchen.constants.assets import A_SOL, A_WSOL
from rotkehlchen.constants.misc import ONE, ZERO
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.helius import HELIUS_RPC_NODE_NAME
from rotkehlchen.fval import FVal
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import Price, SolanaAddress, SupportedBlockchain, Timestamp, TokenKind
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.solana.manager import SolanaManager
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.globaldb.handler import GlobalDBHandler


def identifier_to_address(identifier: str) -> SolanaAddress:
    """Extract the address from a solana token identifier."""
    return SolanaAddress(identifier.split(':')[1])


@pytest.mark.parametrize('error', [
    RemoteError('empty transaction', cause=FailureCause.BAD_DATA),
    DeserializationError('invalid transaction'),
])
@pytest.mark.parametrize('solana_accounts', [[SolanaAddress(str(Pubkey.new_unique()))]])
def test_pending_signature_retry_limit(
        solana_accounts: list[SolanaAddress],
        solana_manager: SolanaManager,
        error: RemoteError | DeserializationError,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """A missing newest transaction keeps appearing in discovery until the cursor advances."""
    transactions = solana_manager.transactions
    address = solana_accounts[0]
    missing, newer = Signature.new_unique(), Signature.new_unique()
    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            return_value=[missing],
        ) as discover,
        patch.object(transactions.helius, 'get_transactions', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'get_transaction_for_signature',
            side_effect=error,
        ) as fetch,
    ):
        for _ in range(MAX_SIGNATURE_FAILED_ATTEMPTS - 1):
            with pytest.raises(IncompleteTransactionsQuery):
                transactions.query_transactions_for_address(address)

        give_up_message = f'Giving up on solana transaction {missing} for {address}'
        assert give_up_message not in caplog.text
        transactions.query_transactions_for_address(address)
        transactions.query_transactions_for_address(address)
        assert fetch.call_count == MAX_SIGNATURE_FAILED_ATTEMPTS
        assert caplog.text.count(give_up_message) == 1

        discover.return_value = [newer, missing]
        with pytest.raises(IncompleteTransactionsQuery):
            transactions.query_transactions_for_address(address)

        fetch.assert_called_with(newer)
        assert caplog.text.count(give_up_message) == 1


@pytest.mark.parametrize('solana_accounts', [[SolanaAddress(str(Pubkey.new_unique()))]])
def test_partial_solana_range_retries_behind_cursor(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A range refetch can advance the same cursor used by incremental sync."""
    transactions = solana_manager.transactions
    address = solana_accounts[0]
    newest, missing = [SolanaTransaction(
        fee=0,
        slot=slot,
        success=True,
        signature=Signature.new_unique(),
        block_time=Timestamp(slot),
        account_keys=[],
        instructions=[],
    ) for slot in (2, 1)]
    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            side_effect=[[newest.signature, missing.signature], [], []],
        ) as discover,
        patch.object(
            transactions.node_inquirer,
            'get_transaction_for_signature',
            side_effect=[
                (newest, {}),
                RemoteError('offline', cause=FailureCause.NETWORK),
                (missing, {}),
            ],
        ) as fetch,
    ):
        with pytest.raises(IncompleteTransactionsQuery, match='1 Solana transaction'):
            transactions.query_transactions_in_range(address, Timestamp(0), Timestamp(3))

        transactions.query_transactions_for_address(address)
        transactions.query_transactions_for_address(address)
        discover.assert_called_with(address=address, until=newest.signature)
        assert fetch.call_args_list == [
            call(newest.signature), call(missing.signature), call(missing.signature),
        ]

    with transactions.database.conn.read_ctx() as cursor:
        assert transactions.database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=address,
        ) is None
        assert transactions.dbtx.get_existing_signatures(
            cursor, [newest.signature, missing.signature],
        ) == {newest.signature, missing.signature}


@pytest.mark.parametrize('solana_accounts', [[
    SolanaAddress(str(Pubkey.new_unique())) for _ in range(2)
]])
def test_shared_solana_pending_queue(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A range query finishing last must preserve another owner's pending signatures."""
    transactions = solana_manager.transactions
    first, second = solana_accounts
    ata = SolanaAddress(str(Pubkey.new_unique()))
    old, missing, newest = [SolanaTransaction(
        fee=0, slot=slot, success=True, signature=Signature.new_unique(),
        block_time=Timestamp(slot), account_keys=[], instructions=[],
    ) for slot in (1, 2, 3)]
    with transactions.database.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            [(wallet, ata) for wallet in solana_accounts],
        )

    started, resume = Event(), Event()

    def discover(
            address: SolanaAddress,
            until: Signature | None,
            **kwargs: object,
    ) -> list[Signature]:
        if address != ata or until == newest.signature:
            return []
        if 'before' in kwargs:
            return [old.signature]
        return [newest.signature, missing.signature, old.signature]

    def fetch(signature: Signature) -> tuple[SolanaTransaction, dict]:
        if signature == old.signature and not started.is_set():
            started.set()
            assert resume.wait(timeout=10)
        if signature == missing.signature:
            if not resume.is_set():
                raise RemoteError('offline', cause=FailureCause.NETWORK)
            return missing, {}
        return (old if signature == old.signature else newest), {}

    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address', side_effect=discover,
        ),
        patch.object(
            transactions.node_inquirer, 'get_transaction_for_signature', side_effect=fetch,
        ) as rpc,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        query = executor.submit(
            transactions.query_transactions_in_range, first, Timestamp(0), Timestamp(2),
        )
        try:
            assert started.wait(timeout=10)
            with pytest.raises(IncompleteTransactionsQuery):
                transactions.query_transactions_for_address(second)
        finally:
            resume.set()
        query.result(timeout=10)
        rpc.reset_mock()
        transactions.query_transactions_for_address(second)
        rpc.assert_called_once_with(missing.signature)

    with transactions.database.conn.read_ctx() as cursor:
        assert transactions.database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=ata,
        ) is None
        assert transactions.dbtx.get_existing_signatures(cursor, [missing.signature]) == {
            missing.signature,
        }


@pytest.mark.parametrize('source', ['exhausted', 'range', 'backfill'])
@pytest.mark.parametrize('solana_accounts', [[SolanaAddress(str(Pubkey.new_unique()))]])
def test_solana_recovery_through_another_account(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
        source: str,
) -> None:
    """A later account can supply a transaction the first account could not retrieve."""
    transactions = solana_manager.transactions
    address = solana_accounts[0]
    ata = SolanaAddress(str(Pubkey.new_unique()))
    tx = SolanaTransaction(
        signature=Signature.new_unique(), slot=2, block_time=Timestamp(2), fee=0,
        success=True, account_keys=[address, ata], instructions=[],
    )
    with transactions.database.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            (address, ata),
        )
        if source == 'exhausted':
            transactions.dbtx.add_transactions(cursor, [tx], relevant_address=ata)
            transactions.database.set_dynamic_cache(
                write_cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                address=address, value=f'{tx.signature}:{MAX_SIGNATURE_FAILED_ATTEMPTS}',
            )
        elif source == 'backfill':
            transactions.database.set_dynamic_cache(
                write_cursor=cursor, name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=address, value=1,
            )

    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer, 'query_tx_signatures_for_address',
            return_value=[] if source == 'backfill' else [tx.signature],
        ),
        patch.object(
            transactions.node_inquirer, 'query_tx_signature_pages_for_address',
            return_value=[[tx.signature]],
        ),
        patch.object(
            transactions.node_inquirer, 'get_transaction_for_signature',
            side_effect=[RemoteError('offline', cause=FailureCause.NETWORK), (tx, {})],
        ) as fetch,
    ):
        if source == 'range':
            assert transactions.query_transactions_in_range(
                address, Timestamp(0), Timestamp(3), return_queried_hashes=True,
            ) == [tx.signature]
        else:
            transactions.query_transactions_for_address(address)
        assert fetch.call_count == (0 if source == 'exhausted' else 2)

    with transactions.database.conn.read_ctx() as cursor:
        assert set(cursor.execute('SELECT address FROM solanatx_address_mappings')) == {
            (address,), (ata,),
        }
        for account in (address, ata):
            assert transactions.database.get_dynamic_cache(
                cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=account,
            ) is None
        assert transactions.database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT, address=address,
        ) is None


@pytest.mark.parametrize('solana_accounts', [[
    SolanaAddress(str(Pubkey.new_unique())) for _ in range(2)
]])
def test_solana_sync_address_lock(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Hold the wallet lock across discovery and queue updates, releasing it on failure."""
    transactions = solana_manager.transactions
    address, other = solana_accounts

    def discover(address: SolanaAddress, until: Signature | None) -> list[Signature]:
        assert transactions.address_tx_locks[address].locked()
        if address == other:
            return []

        transactions.query_transactions_for_address(other)
        return [Signature.new_unique()]

    def check_lock(*args: object, **kwargs: object) -> None:
        assert transactions.address_tx_locks[address].locked()
        assert not transactions.address_tx_locks[other].locked()

    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            side_effect=discover,
        ),
        patch.object(transactions, 'query_transactions_for_signatures', return_value=([], set())),
        patch.object(transactions, '_save_pending_signatures', side_effect=check_lock) as save,
        pytest.raises(IncompleteTransactionsQuery),
    ):
        transactions.query_transactions_for_address(address)

    assert save.call_count == 2
    assert not transactions.address_tx_locks[address].locked()


@pytest.mark.parametrize('failure_source', ['address', 'range', 'backfill'])
@pytest.mark.parametrize('solana_accounts', [[SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM')]])  # noqa: E501
def test_transaction_query_failure_sends_finished_status(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
        failure_source: str,
) -> None:
    """A failed RPC query must not leave the frontend progress row running forever."""
    address = solana_accounts[0]
    transactions = solana_manager.transactions
    if failure_source == 'backfill':
        with transactions.database.conn.write_ctx() as write_cursor:
            transactions.database.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                value=SOLANA_V1_ACTIVATION_SLOT,
                address=address,
            )

    with (
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(
            transactions.node_inquirer,
            'query_tx_signatures_for_address',
            return_value=[],
            side_effect=None if failure_source == 'backfill' else RemoteError(
                'RPC unavailable',
                cause=FailureCause.NETWORK,
            ),
        ) as query_signatures,
        patch.object(
            transactions.node_inquirer,
            'query_tx_signature_pages_for_address',
            side_effect=RemoteError('RPC unavailable', cause=FailureCause.NETWORK),
        ) as query_signature_pages,
        patch.object(transactions.database.msg_aggregator, 'add_message') as add_message,
    ):
        if failure_source == 'range':
            with pytest.raises(RemoteError, match='RPC unavailable'):
                transactions.query_transactions_in_range(
                    address=address,
                    start_ts=Timestamp(0),
                    end_ts=Timestamp(1),
                )
        else:
            with pytest.raises(RemoteError, match='RPC unavailable'):
                transactions.query_transactions_for_address(address=address)

    assert [message.kwargs['data']['status'] for message in add_message.call_args_list] == [
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED),
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED),
    ]
    query_signatures.assert_called_once()
    if failure_source == 'backfill':
        query_signature_pages.assert_called_once_with(
            address=address,
            until=None,
            min_slot=SOLANA_V1_ACTIVATION_SLOT,
        )
        with transactions.database.conn.read_ctx() as cursor:
            assert transactions.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=address,
            ) == SOLANA_V1_ACTIVATION_SLOT
    else:
        query_signature_pages.assert_not_called()


@pytest.mark.parametrize('solana_accounts', [[
    SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'),
    SolanaAddress('FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa'),
]])
def test_transaction_query_continues_after_address_failure(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """One failed address must not prevent the remaining addresses from being queried."""
    addresses = solana_accounts[:2]
    with patch.object(
        solana_manager.transactions,
        'query_transactions_for_address',
        side_effect=[RemoteError('RPC unavailable', cause=FailureCause.NETWORK), None],
    ) as query_address, pytest.raises(IncompleteTransactionsQuery, match='Solana'):
        solana_manager.query_transactions(
            addresses=addresses,
            from_timestamp=Timestamp(0),
            to_timestamp=Timestamp(1),
        )

    assert query_address.call_args_list == [call(address=address) for address in addresses]


def mock_solana_rpc_response(payload: Any) -> MagicMock:
    """Build a mocked requests response containing a JSON-RPC payload."""
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


@pytest.mark.parametrize(('status', 'omitted', 'retries'), [
    (503, 0, 0),
    (429, 1, 1),
    (200, 1, 0),
])
def test_helius_partial_batch_fallback(
        solana_manager: SolanaManager,
        status: int,
        omitted: int,
        retries: int,
) -> None:
    """Only signatures missing after the last committed Helius batch need an RPC request."""
    transactions = solana_manager.transactions
    address = SolanaAddress(str(Pubkey.new_unique()))
    signatures = [Signature.new_unique() for _ in range(200)]
    client = Client(endpoint='https://rpc.invalid', timeout=1)
    first_batch = [{
        'signature': str(sig), 'slot': 2, 'timestamp': 2, 'fee': 5000,
        'instructions': [], 'accountData': [{'account': address}],
    } for sig in signatures[:100 - omitted]]

    def rpc_response(json: dict[str, Any], **kwargs: Any) -> MagicMock:
        assert json['method'] == 'getTransaction'
        return mock_solana_rpc_response({'result': {
            'slot': 1, 'blockTime': 1, 'meta': {'fee': 5000},
            'transaction': {
                'signatures': [json['params'][0]],
                'message': {'accountKeys': [address], 'instructions': []},
            },
        }})

    with (
        patch.object(transactions.helius, '_get_api_key', return_value='unused'),
        patch('rotkehlchen.externalapis.helius.cancellable_sleep') as sleep,
        patch('rotkehlchen.externalapis.helius.requests.post', side_effect=[
            MockResponse(status_code=200, text=dumps(first_batch)),
            *[MockResponse(status_code=status, text='[]')] * (1 + retries),
        ]) as enhanced,
        patch.object(client.session, 'post', side_effect=rpc_response) as rpc,
        patch.object(
            transactions.node_inquirer, 'query', side_effect=lambda method, **_: method(client),
        ),
    ):
        fetched, errors = transactions.query_transactions_for_signatures(signatures, address)
        assert transactions.query_transactions_for_signatures(signatures, address) == ([], set())

    assert enhanced.call_count == 2 + retries
    assert sleep.call_count == retries
    assert rpc.call_count == 100 + omitted
    assert [c.kwargs['json']['params'][0] for c in rpc.call_args_list] == [
        str(sig) for sig in signatures[100 - omitted:]
    ]
    assert fetched == signatures
    assert errors == set()
    with transactions.database.conn.read_ctx() as cursor:
        assert transactions.dbtx.get_existing_signatures(cursor, signatures) == set(signatures)


@pytest.mark.parametrize('solana_accounts', [[SolanaAddress(str(Pubkey.new_unique()))]])
def test_shared_solana_transactions_use_each_accounts_cursor(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """A wallet and its ATAs share transaction data, but each needs its own pagination cursor."""
    transactions = solana_manager.transactions
    address = solana_accounts[0]
    atas = [SolanaAddress(str(Pubkey.new_unique())) for _ in range(12)]
    signatures = [str(Signature.new_unique()) for _ in range(3)]
    client = Client(endpoint='https://rpc.invalid', timeout=1)
    with transactions.database.conn.write_ctx() as cursor:
        cursor.executemany(
            'INSERT INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',
            [(address, ata) for ata in atas],
        )

    def rpc_response(json: dict[str, Any], **kwargs: Any) -> MagicMock:
        key, config = json['params']
        if json['method'] == 'getTransaction':
            slot = 3 - signatures.index(key)
            return mock_solana_rpc_response({'result': {
                'slot': slot, 'blockTime': slot, 'meta': {'fee': 5000},
                'transaction': {
                    'signatures': [key],
                    'message': {'accountKeys': [address, *atas], 'instructions': []},
                },
            }})

        assert json['method'] == 'getSignaturesForAddress'
        if 'until' in config:
            assert config['until'] == signatures[0]
            page = []
        elif 'before' in config:
            assert config['before'] == signatures[1]
            page = signatures[2:]
        else:
            page = signatures[:2]
        return mock_solana_rpc_response({'result': [
            {'signature': sig, 'slot': 3 - signatures.index(sig)} for sig in page
        ]})

    with (
        patch('rotkehlchen.chain.solana.node_inquirer.SIGNATURES_PAGE_SIZE', 2),
        patch.object(transactions.node_inquirer, 'query_token_accounts_by_owner', return_value=[]),
        patch.object(client.session, 'post', side_effect=rpc_response) as rpc,
        patch('rotkehlchen.externalapis.helius.requests.post') as enhanced,
        patch.object(
            transactions.node_inquirer, 'query', side_effect=lambda method, **_: method(client),
        ),
    ):
        transactions.query_transactions_for_address(address)
        assert rpc.call_count == 2 * (1 + len(atas)) + len(signatures)
        rpc.reset_mock()
        transactions.query_transactions_for_address(address)
        assert rpc.call_count == 1 + len(atas)
        assert {c.kwargs['json']['params'][0] for c in rpc.call_args_list} == {address, *atas}
        enhanced.assert_not_called()

    with transactions.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM solanatx_address_mappings').fetchone()[0] == (
            (1 + len(atas)) * len(signatures)
        )


def test_vendored_solana_types() -> None:
    """Test the local Solana types match the behavior rotki relies on."""
    address = 'So11111111111111111111111111111111111111112'
    pubkey = Pubkey.from_string(address)
    assert str(pubkey) == address
    assert Pubkey.from_bytes(bytes(pubkey)) == pubkey

    signature = Signature.from_string(
        '58F9fNP78FiBCbVc2Gdy6on2d6pZiJcTbqib4MsTfNcgAXqS7UGp3a3eeEy7fRWnLiXaJjncUHdqtpCnEFuVsVEM',
    )
    assert str(Signature.from_bytes(signature.to_bytes())) == str(signature)

    metadata_pda, bump = Pubkey.find_program_address(
        seeds=[
            b'metadata',
            bytes(Pubkey.from_string('metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s')),
            bytes(pubkey),
        ],
        program_id=Pubkey.from_string('metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s'),
    )
    assert str(metadata_pda) == '6dM4TqWyWJsbx7obrdLcviBkTafD5E8av61zfU6jq57X'
    assert bump == 255


@pytest.mark.parametrize('payload', [[], None, 'ok'])
def test_solana_rpc_invalid_envelope_raises_serde_error(payload: Any) -> None:
    client = Client(endpoint='http://example.invalid', timeout=1)
    with (
        patch.object(client.session, 'post', return_value=mock_solana_rpc_response(payload)),
        pytest.raises(SerdeJSONError, match='Unexpected solana RPC response format'),
    ):
        client.get_health()


def test_solana_rpc_invalid_json_body_raises_serde_error() -> None:
    client = Client(endpoint='http://example.invalid', timeout=1)
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.side_effect = requests.exceptions.JSONDecodeError('Expecting value', 'x', 0)
    with (
        patch.object(client.session, 'post', return_value=response),
        pytest.raises(SerdeJSONError, match='Expecting value'),
    ):
        client.get_health()


def test_solana_rpc_method_decode_errors_raise_serde_error() -> None:
    client = Client(endpoint='http://example.invalid', timeout=1)
    pubkey = Pubkey.from_string('11111111111111111111111111111111')
    signature = Signature.default()

    for method, payload in (
        (partial(client.get_genesis_hash), {'result': 'bad'}),
        (partial(client.get_block, 0), {'result': {}}),
        (partial(client.get_account_info, pubkey), {'result': {'value': {
            'data': ['', 'base64'],
            'executable': False,
            'lamports': 1,
            'owner': 'bad',
        }}}),
        (partial(client.get_multiple_accounts, [pubkey]), {'result': {'value': [{
            'data': ['', 'base64'],
            'executable': False,
            'lamports': 1,
            'owner': 'bad',
        }]}}),
        (partial(
            client.get_token_accounts_by_owner,
            owner=pubkey,
            opts=TokenAccountOpts(program_id=pubkey),
        ), {'result': {'value': [{'pubkey': 'bad', 'account': {}}]}}),
        (partial(client.get_program_accounts, pubkey, filters=[MemcmpOpts(offset=0, bytes='')]), {'result': [{'pubkey': 'bad', 'account': {}}]}),  # noqa: E501
        (partial(client.get_signatures_for_address, pubkey, limit=1), {'result': [{'signature': 'bad'}]}),  # noqa: E501
        (partial(client.get_transaction, signature, max_supported_transaction_version=0), {'result': {}}),  # noqa: E501
    ):
        with (
            patch.object(client.session, 'post', return_value=mock_solana_rpc_response(payload)),
            pytest.raises(SerdeJSONError, match='Failed to decode solana'),
        ):
            method()


@pytest.mark.vcr
def test_query_v1_tx_from_rpc(solana_inquirer: SolanaInquirer) -> None:
    """Test that v1 transactions are requested and deserialized."""
    signature_str = '3UTqecoEGPw1fq28hHFiJSWAPtKBtBQAv8dLyDEUbtmwC7bC1DZwxuLvDhZPPVSr69YnSQjDA2wwBwzZKiFnyR5q'  # noqa: E501
    # Cassette replay ignores the request body, so a reverted version would still get this
    # response. The spy is what ties the test to the version that is actually requested.
    with patch(
        'requests.Session.post',
        autospec=True,
        side_effect=requests.Session.post,
    ) as post_mock:
        tx, token_account_mapping = solana_inquirer.get_transaction_for_signature(
            signature=(signature := deserialize_tx_signature(signature_str)),
        )

    assert post_mock.call_args.kwargs['json']['params'] == [signature_str, {
        'encoding': 'json',
        'maxSupportedTransactionVersion': 1,
    }]
    assert tx.signature == signature
    assert tx.fee == 10470
    assert tx.slot == 463752700
    assert tx.block_time == Timestamp(1793463445)
    assert tx.success is True
    assert len(tx.account_keys) == 16
    assert tx.account_keys[0] == 'ybrFb3UHYRgs2NXJviyGAWVKk1F87uRfCD6KmpnZWkt'
    assert tx.account_keys[-1] == 'GyY3R42mB5xYuuXEFruACXANikTh5SimtwTffcMZ9Cy7'
    assert len(tx.instructions) == 6
    assert len([x for x in tx.instructions if x.parent_execution_index is None]) == 3
    assert token_account_mapping == {}


@pytest.mark.vcr
def test_query_tx_with_closed_lookup_table(solana_inquirer: SolanaInquirer) -> None:
    """Accounts from a closed lookup table are read from the tx meta, in key order.

    The cassette has no getAccountInfo for the table, so querying it would fail the test.
    """
    tx, _ = solana_inquirer.get_transaction_for_signature(
        signature=(signature := deserialize_tx_signature('539VNkXupFrdFLS6NbMbhBVLjcsu5aGmZGtd8rdGXs7LYcT9LbFJ8ft8txKCxfrn1wCRTRTnhD9gfdg2r2N4rgye')),  # noqa: E501
    )
    assert tx.signature == signature
    assert tx.fee == 15000
    assert tx.slot == 447140000
    assert tx.block_time == Timestamp(1789440582)
    assert tx.success is True
    assert len(tx.account_keys) == 30
    assert tx.account_keys[19:] == [
        '3HjjzkfzPdNSEbHpEZ5Um934SJ2Ek35MngA1K2k4SjFD',  # last key from the tx's account keys
        '35cTmMoEFSJTsaV1CAp8BQpV5fkxJRSbEcUUaorTQAFb',  # first writable from the closed table
        '9rocekFk1wFNt2ZKmxtWPBfkcwuobtNEfCr6PdtwPenG',
        '9dG6xjHko2zWrhgGERXbWk41QhxaHtdoTuBXFvtXRHkc',
        'So11111111111111111111111111111111111111112',  # first readonly from the closed table
        'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb',
        'ADyA8hdefvWN2dbGGWFotbzWxrAvLW83WG6QCVXvJKqw',
        'GS4CU59F31iL7aR2Q8zVS8DRrcRnXX1yjQ66TqNVQnaR',
        'C2aFPdENg4A2HQsmrd5rTw5TaYBX5Ku887cWjbFKtZpw',
        '5PHirr8joyTMp9JMm6nW7hNDVyEYdkzDqazxPD7RaTjx',
        'pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ',
    ]
    assert len(tx.instructions) == 25


@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
@pytest.mark.parametrize(('amount', 'other_amount'), [
    ('0', None), ('1000000000', None), (None, None), (None, '0'), (None, '1000000000'),
    (False, None), (0.25, None),
])
def test_decode_wsol_close_from_saved_balances(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
        amount: str | bool | float | None,
        other_amount: str | None,
) -> None:
    """Only an unknown opening balance needs a second RPC call when decoding from the DB."""
    owner = solana_accounts[0]
    client = Client(endpoint='http://example.invalid', timeout=1)
    balances = [{
        'accountIndex': 1,
        'mint': 'So11111111111111111111111111111111111111112',
        'owner': owner,
        'uiTokenAmount': {} if amount is None else {'amount': amount},
    }]
    if other_amount is not None:
        balances.append(dict(balances[0], accountIndex=3, uiTokenAmount={'amount': other_amount}))

    meta: dict[str, Any] = {'fee': 5000, 'preTokenBalances': balances, 'postTokenBalances': []}
    response = mock_solana_rpc_response({'result': {
        'slot': 300000001,
        'blockTime': 1735931000,
        'transaction': {
            'signatures': [str(signature := Signature.new_unique())],
            'message': {
                'accountKeys': [
                    owner, 'ESMaZb2wUiMw85eeXR2SaeLWsYvbdohZzsNkyZiHyW9a', SPL_TOKEN_PROGRAM,
                    '9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin',
                ],
                'instructions': [{
                    'programIdIndex': 2,
                    'accounts': [1, 0, 0],
                    'data': b58encode(SPL_TOKEN_CLOSE_ACCOUNT_DISCRIMINATOR).decode(),
                }],
            },
        },
        'meta': meta,
    }})
    with (
        patch.object(client.session, 'post', return_value=response),
        patch.object(
            solana_manager.node_inquirer, 'query', side_effect=lambda method, **_: method(client),
        ) as query,
    ):
        if isinstance(amount, (bool, float)):
            with pytest.raises(SerdeJSONError, match='Invalid solana token amount'):
                solana_manager.transactions.get_or_create_transaction(signature, owner)
            return

        solana_manager.transactions.get_or_create_transaction(signature, owner)
        query.side_effect = RemoteError('offline', cause=FailureCause.NETWORK)
        decode = partial(
            solana_manager.transactions_decoder.decode_and_get_transaction_hashes,
            ignore_cache=False,
            tx_hashes=[signature],
        )
        if amount is None:
            with pytest.raises(RemoteError, match='offline'):
                decode()
            assert query.call_count == 2
            query.side_effect = lambda method, **_: method(client)
            for partial_balances in (balances, None):
                meta['preTokenBalances'] = partial_balances
                with pytest.raises(DeserializationError, match='Incomplete WSOL'):
                    decode()

            meta['preTokenBalances'] = balances
            balances[0]['uiTokenAmount'] = {'amount': '1000000000'}
            assert [(event.asset, event.amount) for event in decode()] == [
                (A_SOL, FVal('0.000005')), (A_WSOL, ONE), (A_SOL, ONE),
            ]
            return

        expected = [(A_SOL, FVal('0.000005'))]
        if amount != '0':
            expected.extend([(A_WSOL, ONE), (A_SOL, ONE)])
        assert [(event.asset, event.amount) for event in decode()] == expected
        query.assert_called_once()


def test_query_tx_without_loaded_addresses_uses_lookup_table(
        solana_inquirer: SolanaInquirer,
) -> None:
    """Without loaded addresses in the tx meta the lookup table is queried instead.

    Real responses include them, so this path can only be reached with a mocked response.
    """
    client = Client(endpoint='http://example.invalid', timeout=1)
    response = mock_solana_rpc_response({'result': {
        'blockTime': 1786000000,
        'meta': {
            'err': None,
            'fee': 5000,
            'innerInstructions': [],
            'postTokenBalances': [],
            'preTokenBalances': [],
        },
        'slot': 447140000,
        'transaction': {
            'message': {
                'accountKeys': [(user_address := 'ybrFb3UHYRgs2NXJviyGAWVKk1F87uRfCD6KmpnZWkt')],
                'addressTableLookups': [{
                    'accountKey': '7xgG7mVnWVFKTp1VXQJaaAeMhsfaz5VchLACJXzjnFiK',
                    'readonlyIndexes': [1],
                    'writableIndexes': [0],
                }],
                'instructions': [{
                    'accounts': [0, 1],
                    'data': '3Bxs412MvVNQj175',
                    'programIdIndex': 2,
                }],
            },
            'signatures': ['539VNkXupFrdFLS6NbMbhBVLjcsu5aGmZGtd8rdGXs7LYcT9LbFJ8ft8txKCxfrn1wCRTRTnhD9gfdg2r2N4rgye'],  # noqa: E501
        },
        'version': 0,
    }})
    with (
        patch.object(client.session, 'post', return_value=response),
        patch.object(
            solana_inquirer,
            'query',
            side_effect=lambda method, **_: method(client),
        ),
        patch.object(
            solana_inquirer,
            '_query_address_lookup_table',
            return_value=(
                [(writable_address := 'So11111111111111111111111111111111111111112')],
                [(readonly_address := '11111111111111111111111111111111')],
            ),
        ) as lookup_table_mock,
    ):
        tx, _ = solana_inquirer.get_transaction_for_signature(
            signature=deserialize_tx_signature('539VNkXupFrdFLS6NbMbhBVLjcsu5aGmZGtd8rdGXs7LYcT9LbFJ8ft8txKCxfrn1wCRTRTnhD9gfdg2r2N4rgye'),
        )

    assert lookup_table_mock.call_count == 1
    assert tx.account_keys == [user_address, writable_address, readonly_address]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [[
    SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'),
    SolanaAddress('FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa'),
]])
def test_solana_balances(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    assert solana_manager.get_multi_balance(accounts=solana_accounts) == {
        solana_accounts[0]: FVal('3.063908962'),
        solana_accounts[1]: FVal('0.564503502'),
    }


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['7pFGok3zuvacRP797Ke3bUZqbq24PbVQNLvwopfErvih']])
def test_solana_token_balances(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that the solana token balances are returned correctly.
    The address tested currently holds 3 tokens and 11 NFTs according to solscan.

    1 token (JUPDROP) appears to be a scam token, with a token_standard of 2 (normal token) but
    with zero decimals and is classified as an NFT on solscan. We simply stick to the
    token_standard for this and class it as a normal token.

    1 token (catwifhat) is from the new Token 2022 Program, and the others are from the original
    Token Program.
    """
    balances = solana_manager.get_token_balances(account=solana_accounts[0])
    assert len(balances) == 14
    assert len([x for x in balances if '/token:' in x.identifier]) == 4
    assert len([x for x in balances if '/nft:' in x.identifier]) == 10
    # Check several token and nft balances
    assert balances[Asset('solana/token:Hv69wUkD225TYq111eAar9CtjhNpzBTRFpHkpY3pbonk')] == FVal('233884.967632')  # noqa: E501
    assert balances[Asset('solana/token:7KUZ5CoUZfcxYbjLzXT6sgAqo3CZbHxMvzwKGcUtpump')] == FVal('55689.635733')  # noqa: E501
    assert balances[Asset('solana/token:7atgF8KQo4wJrD5ATGX7t1V2zVvykPJbFfNeVf1icFv1')] == FVal('0.11')  # noqa: E501
    assert balances[Asset('solana/nft:GQqWmmdLGSwDRbN5fRdDfx17ZM55icmHtNyBSKcnLhNm')] == ONE
    assert balances[Asset('solana/nft:ByqVeGqR8VzvJG67E92rijxvuCzkLrbqotx2kPPo6eot')] == ONE
    assert balances[Asset('solana/nft:Cg4noWpzmDHhPZZXDwmCLJns43PJpLmd6E8aYL1pRcRJ')] == ONE


@pytest.mark.vcr
def test_solana_query_token_metadata(
        solana_inquirer: SolanaInquirer,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that the solana token metadata is queried correctly for different types of tokens.
    Also check that get_solana_token can load tokens and nfts from the db using only the address.
    """
    for asset in (
        (a_amep := Asset('solana/token:6XLSXS1HDXsTbq53onqAUeCqU6fxuMSgu7JkfZ9kbonk')),  # legacy token using metaplex  # noqa: E501
        (a_cwif := Asset('solana/token:7atgF8KQo4wJrD5ATGX7t1V2zVvykPJbFfNeVf1icFv1')),  # token 2022 using metaplex  # noqa: E501
        (a_img := Asset('solana/token:znv3FZt2HFAvzYf5LxzVyryh3mBXWuTRRng25gEZAjh')),  # token 2022 using token extensions  # noqa: E501
        (a_pxwl := Asset('solana/nft:Cg4noWpzmDHhPZZXDwmCLJns43PJpLmd6E8aYL1pRcRJ')),  # nft using metaplex  # noqa: E501
    ):
        with suppress(InputError):  # Ensure it's not in the db so it queries the metadata
            globaldb.delete_asset_by_identifier(identifier=asset.identifier)

        get_or_create_solana_token(
            userdb=solana_inquirer.database,
            address=SolanaAddress(asset.identifier.split(':')[1]),
            solana_inquirer=solana_inquirer,
        )

    amep_token = get_solana_token(identifier_to_address(a_amep.identifier))
    assert amep_token is not None
    assert amep_token.name == 'America Party'
    assert amep_token.symbol == 'AMEP'
    assert amep_token.decimals == 6
    assert amep_token.token_kind == TokenKind.SPL_TOKEN
    cwif_token = get_solana_token(identifier_to_address(a_cwif.identifier))
    assert cwif_token is not None
    assert cwif_token.name == 'catwifhat'
    assert cwif_token.symbol == '$CWIF'
    assert cwif_token.decimals == 2
    assert cwif_token.token_kind == TokenKind.SPL_TOKEN
    img_token = get_solana_token(identifier_to_address(a_img.identifier))
    assert img_token is not None
    assert img_token.name == 'Infinite Money Glitch'
    assert img_token.symbol == 'IMG'
    assert img_token.decimals == 6
    assert img_token.token_kind == TokenKind.SPL_TOKEN
    pxwl_token = get_solana_token(identifier_to_address(a_pxwl.identifier))
    assert pxwl_token is not None
    assert pxwl_token.name == 'Pixie Willie #1089'
    assert pxwl_token.symbol == 'PXWL'
    assert pxwl_token.decimals == ZERO
    assert pxwl_token.token_kind == TokenKind.SPL_NFT


@pytest.mark.vcr
def test_is_nft_via_offchain_metadata() -> None:
    """Test that NFTs are still correctly identified when using the offchain metadata.
    Calls is_solana_token_nft with decimals == 0, supply > 1 and token_standard == None, which
    forces it to use the offchain metadata from the given uri to determine if it's an NFT or not.
    """
    for uri, is_nft in (
        ('https://gateway.pinit.io/ipfs/QmSTAhtdaqJmm9FTxWEdjQwKqvvjf99uGvN3vQaxzhRGqP/1089.json', True),  # Pixie Willie NFT  # noqa: E501
        ('https://bafkreib5jykd5ehlvmi7f253jdjzzknj6eqlnqhzenfmdc6okrwksqfu6a.ipfs.dweb.link/', False),  # catwifhat token  # noqa: E501
    ):
        assert is_solana_token_nft(
            token_address=SolanaAddress('Cg4noWpzmDHhPZZXDwmCLJns43PJpLmd6E8aYL1pRcRJ'),
            mint_info=MintInfo(supply=100, decimals=0, tlv_data=None),
            metadata=MetadataInfo(name='Some Token', symbol='ST', uri=uri, token_standard=None),
        ) == is_nft


@pytest.mark.vcr
def test_query_tx_from_rpc(solana_inquirer: SolanaInquirer) -> None:
    tx, token_account_mapping = solana_inquirer.get_transaction_for_signature(
        signature=(signature := deserialize_tx_signature('58F9fNP78FiBCbVc2Gdy6on2d6pZiJcTbqib4MsTfNcgAXqS7UGp3a3eeEy7fRWnLiXaJjncUHdqtpCnEFuVsVEM')),  # noqa: E501
    )
    assert tx is not None
    assert tx.signature == signature
    assert tx.fee == 15001
    assert tx.slot == 344394079
    assert tx.block_time == Timestamp(1748974662)
    assert tx.success is True
    assert len(tx.account_keys) == 25
    assert tx.account_keys[12:] == [  # Check that addresses from the address lookup tables (ALTs) are correct.  # noqa: E501
        'src5qyZHqTqecJV4aY6Cb6zDZLMDzrDKKezs22MPHr4',  # last key from the tx's account keys
        '81MPQqJY58rgT83sy99MkRHs2g3dyy6uWKHD24twV62F',  # first writable from ALT 1
        '7ixaquirw9k3VNkxJ5zpbx9GTAbAvUrrNeZovw7TBqyu',
        '2JwKVhEeJZn8bHsHVK1rFuATHni3wDft3UFAsrKKMKfP',
        'CdaNdGvQ1mCz9kKushqgkoKy2DwETQscJuBZEP9E2sMM',
        '8djrA5qrjHMExDfau983kZjpNdhPVLHedvjJcrjTEwkD',
        '9yfN3qv6tKxhniWcrQi7bP1kZgXmdd4dLm84rostKvQG',  # one writable from ALT 2
        'So11111111111111111111111111111111111111112',  # first readonly from ALT 1
        'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        'LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo',
        'D1ZN9Wj1fRSUQfCjhvnu1hqDMT7hzjzBBpi12nVniYD6',
        'HJEPgYkbqjetrphNHG2W33SjG9mB4PrXorW358MzfggY',  # first readonly from ALT 2
        '12hWR4XhwfmjMcJ2ykfwcVVbP1mW7Cdu7LUqdzzYar8m',
    ]
    assert len(tx.instructions) == 23
    assert len([x for x in tx.instructions if x.parent_execution_index is None]) == 8
    assert len([x for x in tx.instructions if x.parent_execution_index == 2]) == 4
    assert len([x for x in tx.instructions if x.parent_execution_index == 5]) == 5
    assert len([x for x in tx.instructions if x.parent_execution_index == 7]) == 6
    assert token_account_mapping == {
        'F54yhxDkhsprqQoRV5L1dCQKKFSY1WBzFQ6YaVRuW42T': (
            '9rJ4QzDLYm5VARnuWcMFMzB4Nr1hKprGQWb8LTfsU6Q2',
            'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        ),
        '7ixaquirw9k3VNkxJ5zpbx9GTAbAvUrrNeZovw7TBqyu': (
            '81MPQqJY58rgT83sy99MkRHs2g3dyy6uWKHD24twV62F',
            'So11111111111111111111111111111111111111112',
        ),
        '2JwKVhEeJZn8bHsHVK1rFuATHni3wDft3UFAsrKKMKfP': (
            '81MPQqJY58rgT83sy99MkRHs2g3dyy6uWKHD24twV62F',
            'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        ),
        '9yfN3qv6tKxhniWcrQi7bP1kZgXmdd4dLm84rostKvQG': (
            '6p6RCUtoXDvrwqx9AJmyM3wCFd9nDvMaLs3Fwif6QeXH',
            'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        ),
        '9PzW3acuWjfCb74AKRK7BsZq9tjBxvwqPoTLSeXonGLu': (
            'EEne7rPNgqPXLEK3Hv74KwkxJKPgaMHUd39LNx9yXbiK',
            'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        ),
    }


@pytest.mark.vcr
def test_query_signatures_for_address(solana_inquirer: SolanaInquirer) -> None:
    signatures = solana_inquirer.query_tx_signatures_for_address(
        address=SolanaAddress('7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY'),
    )
    assert len(signatures) == 312
    assert signatures[0] == deserialize_tx_signature('5gJFZweW8EsTQCNWH2EyjJA3vm2VcT91vQtrNAcx7YXeq4zHmqXzSqxxnhb9GxiLvecWJJZv8xxW6opHSnJME643')  # noqa: E501
    assert signatures[63] == deserialize_tx_signature('63u9VxkLKDSBs2nH7Knv4MwX7dU9BKx8WEMGXquWkzVkCm9McGrDcbhhfw8TRm7LgRzXDvutdX74pNMRmo7L2TbL')  # noqa: E501


def test_query_signatures_for_address_min_slot(solana_inquirer: SolanaInquirer) -> None:
    """Signatures at the boundary are included and pagination stops after reaching older slots."""
    boundary_signature, old_signature = Signature.new_unique(), Signature.new_unique()
    client = MagicMock(spec=Client)
    client.get_signatures_for_address.side_effect = [
        SimpleNamespace(value=[
            *[SimpleNamespace(
                signature=Signature.new_unique(),
                slot=SOLANA_V1_ACTIVATION_SLOT + 1,
            ) for _ in range(999)],
            SimpleNamespace(
                signature=boundary_signature,
                slot=SOLANA_V1_ACTIVATION_SLOT,
            ),
        ]),
        SimpleNamespace(value=[SimpleNamespace(
            signature=old_signature,
            slot=SOLANA_V1_ACTIVATION_SLOT - 1,
        )]),
    ]
    with patch.object(
        solana_inquirer,
        'query',
        side_effect=lambda method, **kwargs: method(client),
    ):
        signatures = solana_inquirer.query_tx_signatures_for_address(
            address=SolanaAddress('7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY'),
            min_slot=SOLANA_V1_ACTIVATION_SLOT,
        )

    assert len(signatures) == 1000
    assert signatures[-1] == boundary_signature
    assert old_signature not in signatures
    assert client.get_signatures_for_address.call_count == 2
    assert (
        client.get_signatures_for_address.call_args_list[1].kwargs['before'] == boundary_signature
    )


@pytest.mark.parametrize('solana_accounts', [[SolanaAddress('7T8ckKtdc5DH7ACS5AnCny7rVXYJPEsaAbdBri1FhPxY')]])  # noqa: E501
@pytest.mark.parametrize('solana_nodes_connect_at_start', [(
    WeightedNode(node_info=NodeName(name='therpc', endpoint='https://solana-rpc.publicnode.com/', blockchain=SupportedBlockchain.SOLANA, owned=False), weight=ONE, active=True),  # noqa: E501
    WeightedNode(node_info=NodeName(name='solana.com', endpoint='https://api.mainnet-beta.solana.com', blockchain=SupportedBlockchain.SOLANA, owned=False), weight=ONE, active=True),  # noqa: E501
)])
def test_only_archive_nodes(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Test that non-archive nodes are skipped when making a request for historical data.
    solana_nodes_connect_at_start sets the call order to be first a non-archive node and then an
    archive node, so it always tries the non-archive node first unless explicitly skipped.
    """
    client_to_endpoint: dict[int, str] = {}
    original_query = solana_manager.node_inquirer.query

    def mock_client_creation(endpoint: str, timeout: int) -> Client:
        client = MagicMock(spec=Client)
        client.is_connected.return_value = True
        client.get_signatures_for_address.return_value = SimpleNamespace(value=[SimpleNamespace(
            signature=deserialize_tx_signature('5gJFZweW8EsTQCNWH2EyjJA3vm2VcT91vQtrNAcx7YXeq4zHmqXzSqxxnhb9GxiLvecWJJZv8xxW6opHSnJME643'),
        )])
        client.get_multiple_accounts.return_value = SimpleNamespace(
            value=[SimpleNamespace(lamports=1_000_000_000)],
        )
        client_to_endpoint[id(client)] = endpoint
        return client

    def check_client(client: Client, method: Callable, expected_endpoint: str) -> Any:
        assert client_to_endpoint[id(client)] == expected_endpoint
        return method(client)

    for query_func, expected_endpoint, expected_result_len in ((
        lambda: solana_manager.node_inquirer.query_tx_signatures_for_address(address=solana_accounts[0]),  # noqa: E501
        'https://api.mainnet-beta.solana.com',  # archive node
        1,
    ), (
        lambda: solana_manager.get_multi_balance(accounts=solana_accounts),
        'https://solana-rpc.publicnode.com/',  # non-archive node
        1,
    )):
        with (
            patch('rotkehlchen.chain.mixins.rpc_nodes.Client', side_effect=mock_client_creation),
            patch(
                'rotkehlchen.chain.mixins.rpc_nodes.SolanaRPCMixin._is_archive',
                side_effect=lambda client: client_to_endpoint[id(client)] == 'https://api.mainnet-beta.solana.com',
            ),
            patch.object(
                target=solana_manager.node_inquirer,
                attribute='query',
                side_effect=lambda method, call_order=None, only_archive_nodes=False, endpoint=expected_endpoint: original_query(  # noqa: E501
                    method=partial(check_client, method=method, expected_endpoint=endpoint),
                    call_order=call_order,
                    only_archive_nodes=only_archive_nodes,
                ),
            ) as query_mock,
        ):
            assert len(query_func()) == expected_result_len
            assert query_mock.call_count == 1


def test_rate_limit_handling(
        solana_inquirer: SolanaInquirer,
) -> None:
    """Test that rate limits are properly handled so that other non-rate limited nodes are used
    instead of blocking until the rate limit backoff time is over.

    1. First query: node1 returns 429, falls back to node2 which succeeds
    2. Second query (within backoff): skips node1, uses node2 directly
    3. Third query (after backoff expires): tries node1 again

    Mocks the nodes and rpc clients to avoid actual network calls and for easier tracking of
    which node is queried.
    """
    call_order = [WeightedNode(
        node_info=(node1_info := NodeName(name='node1', endpoint='https://node1.example.com', blockchain=SupportedBlockchain.SOLANA, owned=False)),  # noqa: E501
        weight=ONE,
        active=True,
    ), WeightedNode(
        node_info=(node2_info := NodeName(name='node2', endpoint='https://node2.example.com', blockchain=SupportedBlockchain.SOLANA, owned=False)),  # noqa: E501
        weight=ONE,
        active=True,
    )]
    mock_client1 = MagicMock(spec=Client)
    mock_client1.name = 'node1'  # For tracking which client is called
    mock_client2 = MagicMock(spec=Client)
    mock_client2.name = 'node2'
    solana_inquirer.rpc_mapping = {
        node1_info: RPCNode(rpc_client=mock_client1, is_pruned=False, is_archive=False),
        node2_info: RPCNode(rpc_client=mock_client2, is_pruned=False, is_archive=False),
    }
    call_log, do_rate_limit = [], True

    def mock_method(client: Client) -> None:
        """Mock RPC method that rate limits node1 when flag is set."""
        client_name = client.name  # type: ignore[attr-defined]  # name was added via MagicMock
        call_log.append(client_name)

        if client_name == 'node1' and do_rate_limit:
            response = requests.Response()
            response.status_code = 429
            response.headers['retry-after'] = '5'
            raise SolanaRpcException(MagicMock(), MagicMock(), '', client) from requests.exceptions.HTTPError(  # noqa: E501
                'Rate Limit',
                response=response,
            )

    # Query 1: node1 rate limits, falls back to node2
    solana_inquirer.query(method=mock_method, call_order=call_order)
    assert call_log == ['node1', 'node2']  # node1 rate limited, fell back to node2
    assert 'node1' in solana_inquirer.node_backoff_info
    assert 'node2' not in solana_inquirer.node_backoff_info
    backoff_end_ts, attempts, _ = solana_inquirer.node_backoff_info['node1']
    assert attempts == 1
    assert backoff_end_ts is not None
    assert backoff_end_ts > ts_now()

    # Query 2: skips node1 even though do_rate_limit is false since the backoff time is not up yet
    do_rate_limit = False
    call_log.clear()
    solana_inquirer.query(method=mock_method, call_order=call_order)
    assert call_log == ['node2']

    # Query 3: simulate backoff expiry by setting the end ts to now
    solana_inquirer.node_backoff_info['node1'] = (ts_now(), 1, 0)
    call_log.clear()
    solana_inquirer.query(method=mock_method, call_order=call_order)
    assert call_log == ['node1']

    # Query 4: require archive nodes (neither of the current nodes are marked as archive) to make
    # sure we don't loop forever if the query fails for non-rate-limit reasons.
    with pytest.raises(RemoteError):
        solana_inquirer.query(method=mock_method, call_order=call_order, only_archive_nodes=True)
    assert solana_inquirer.known_node_capabilities['node1'] == SolanaNodeCapabilities(
        is_archive=False,
        supports_program_accounts=False,
    )
    assert solana_inquirer.known_node_capabilities['node2'] == SolanaNodeCapabilities(
        is_archive=False,
        supports_program_accounts=False,
    )

    with (
        patch('rotkehlchen.chain.solana.node_inquirer.log.debug') as debug_mock,
        pytest.raises(RemoteError),
    ):
        solana_inquirer.query(method=mock_method, call_order=call_order, only_archive_nodes=True)
    assert debug_mock.call_count == 0


def _build_stake_account_data(
        state: int,
        staker: str,
        withdrawer: str,
        voter: str | None = None,
) -> bytes:
    """Build raw stake account data for testing.
    Layout:
    [0:4]     u32 state
    [4:12]    u64 rent_exempt_reserve
    [12:44]   Pubkey staker
    [44:76]   Pubkey withdrawer
    [76:124]  Lockup (i64 + u64 + Pubkey)
    For state==2 (delegated):
    [124:156] Pubkey voter_pubkey
    [156:164] u64 delegated stake
    [164:172] u64 activation_epoch
    [172:180] u64 deactivation_epoch
    [180:188] f64 warmup_cooldown_rate
    [188:196] u64 credits_observed
    """
    data = bytearray()
    data += struct.pack('<I', state)  # state enum
    data += struct.pack('<Q', 2_282_880)  # rent_exempt_reserve
    data += b58decode(staker)  # staker pubkey (32 bytes)
    data += b58decode(withdrawer)  # withdrawer pubkey (32 bytes)
    data += struct.pack('<q', 0)  # lockup timestamp
    data += struct.pack('<Q', 0)  # lockup epoch
    data += bytes(32)  # lockup custodian pubkey

    if state == 2 and voter is not None:  # delegated
        data += b58decode(voter)  # voter pubkey (32 bytes)
        data += struct.pack('<Q', 5_000_000_000)  # delegated stake (5 SOL)
        data += struct.pack('<Q', 100)  # activation_epoch
        data += struct.pack('<Q', 18446744073709551615)  # deactivation_epoch (u64::MAX)
        data += struct.pack('<d', 0.0)  # warmup_cooldown_rate
        data += struct.pack('<Q', 0)  # credits_observed

    return bytes(data)


TEST_STAKE_ADDRESS: Final = SolanaAddress('StakeAcc1111111111111111111111111111111111111')


def test_deserialize_stake_account_delegated() -> None:
    """Test deserialization of a delegated stake account."""
    staker_addr = 'updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'
    withdrawer_addr = 'updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'
    voter_addr = '7Sys29UqSSRwczo8N4VZ3phNUtGhGdYTkKMGCR4bx6wH'

    data = _build_stake_account_data(
        state=2,
        staker=staker_addr,
        withdrawer=withdrawer_addr,
        voter=voter_addr,
    )
    assert len(data) >= STAKE_ACCOUNT_DELEGATED_SIZE

    result = deserialize_stake_account(
        address=TEST_STAKE_ADDRESS,
        account_data=data,
        lamports=8_000_000_000,
    )
    assert result == StakeAccountInfo(
        address=TEST_STAKE_ADDRESS,
        lamports=8_000_000_000,
        staker=SolanaAddress(staker_addr),
        withdrawer=SolanaAddress(withdrawer_addr),
        voter=SolanaAddress(voter_addr),
    )


def test_deserialize_stake_account_initialized() -> None:
    """Test deserialization of an initialized (non-delegated) stake account."""
    staker_addr = 'updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'
    withdrawer_addr = 'FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa'

    data = _build_stake_account_data(state=1, staker=staker_addr, withdrawer=withdrawer_addr)
    assert len(data) >= STAKE_ACCOUNT_META_SIZE

    result = deserialize_stake_account(
        address=TEST_STAKE_ADDRESS,
        account_data=data,
        lamports=3_000_000_000,
    )
    assert result == StakeAccountInfo(
        address=TEST_STAKE_ADDRESS,
        lamports=3_000_000_000,
        staker=SolanaAddress(staker_addr),
        withdrawer=SolanaAddress(withdrawer_addr),
        voter=None,
    )


def test_deserialize_stake_account_uninitialized() -> None:
    """Test that uninitialized stake accounts raise DeserializationError."""
    data = _build_stake_account_data(
        state=0,
        staker='updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM',
        withdrawer='updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM',
    )
    with pytest.raises(DeserializationError, match='uninitialized'):
        deserialize_stake_account(
            address=TEST_STAKE_ADDRESS,
            account_data=data,
            lamports=1_000_000,
        )


def test_deserialize_stake_account_too_short() -> None:
    """Test that stake account data that is too short raises DeserializationError."""
    with pytest.raises(DeserializationError, match='at least'):
        deserialize_stake_account(
            address=TEST_STAKE_ADDRESS,
            account_data=bytes(50),
            lamports=1_000_000,
        )


def test_get_staked_balance(solana_manager: SolanaManager) -> None:
    """Test that staked SOL balance is correctly computed from stake accounts."""
    staker_addr = 'updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'
    voter_addr = '7Sys29UqSSRwczo8N4VZ3phNUtGhGdYTkKMGCR4bx6wH'

    stake_account_1 = _build_stake_account_data(
        state=2, staker=staker_addr, withdrawer=staker_addr, voter=voter_addr,
    )
    stake_account_2 = _build_stake_account_data(
        state=2, staker=staker_addr, withdrawer=staker_addr, voter=voter_addr,
    )

    mock_response = SimpleNamespace(value=[
        SimpleNamespace(
            pubkey='StakeAcc1111111111111111111111111111111111111',
            account=SimpleNamespace(data=stake_account_1, lamports=5_000_000_000),
        ),
        SimpleNamespace(
            pubkey='StakeAcc2222222222222222222222222222222222222',
            account=SimpleNamespace(data=stake_account_2, lamports=3_000_000_000),
        ),
    ])

    with patch.object(
        solana_manager.node_inquirer,
        'query',
        return_value=mock_response,
    ):
        result = solana_manager.get_staked_balance(
            account=SolanaAddress(staker_addr),
        )
        assert result == FVal('8')  # 5 + 3 SOL


def test_get_stake_accounts_by_owner(solana_manager: SolanaManager) -> None:
    """Test that stake accounts are grouped by owner and owners without any are left out."""
    owner = SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM')
    voter = SolanaAddress('7Sys29UqSSRwczo8N4VZ3phNUtGhGdYTkKMGCR4bx6wH')
    stake_account = StakeAccountInfo(
        address=TEST_STAKE_ADDRESS,
        lamports=5_000_000_000,
        staker=owner,
        withdrawer=owner,
        voter=voter,
    )
    with patch.object(
        solana_manager.node_inquirer,
        'get_stake_accounts',
        side_effect=lambda owner: [stake_account] if owner == stake_account.withdrawer else [],
    ):
        result = solana_manager.get_stake_accounts_by_owner(accounts=[
            owner,
            SolanaAddress('FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa'),
        ])

    assert result == ({owner: [stake_account]}, [])


def test_get_stake_accounts_by_owner_skips_failing_owner(solana_manager: SolanaManager) -> None:
    """A failing owner is skipped, and the error is raised only if every owner fails."""
    owner = SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM')
    failing = SolanaAddress('FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa')
    stake_account = StakeAccountInfo(
        address=TEST_STAKE_ADDRESS,
        lamports=5_000_000_000,
        staker=owner,
        withdrawer=owner,
        voter=None,
    )

    def get_stake_accounts(owner: SolanaAddress) -> list[StakeAccountInfo]:
        if owner == failing:
            raise RemoteError('boom', cause=FailureCause.NETWORK)
        return [stake_account]

    with patch.object(solana_manager.node_inquirer, 'get_stake_accounts', side_effect=get_stake_accounts):  # noqa: E501
        assert solana_manager.get_stake_accounts_by_owner(accounts=[failing, owner]) == ({owner: [stake_account]}, [failing])  # noqa: E501
        with pytest.raises(RemoteError):
            solana_manager.get_stake_accounts_by_owner(accounts=[failing])


def test_get_stake_accounts_readable_error(solana_manager: SolanaManager) -> None:
    """The error of a failed stake accounts query names the getProgramAccounts requirement."""
    with (
        patch.object(solana_manager.node_inquirer, 'query', side_effect=RemoteError(
            'x',
            cause=FailureCause.NETWORK,
        )),
        pytest.raises(RemoteError, match='getProgramAccounts'),
    ):
        solana_manager.node_inquirer.get_stake_accounts(
            owner=SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'),
        )


def test_get_staked_balance_no_accounts(solana_manager: SolanaManager) -> None:
    """Test that zero is returned when there are no stake accounts."""
    mock_response = SimpleNamespace(value=[])
    with patch.object(
        solana_manager.node_inquirer,
        'query',
        return_value=mock_response,
    ):
        result = solana_manager.get_staked_balance(
            account=SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'),
        )
        assert result == ZERO


def test_solana_query_balances_batches_prices_outside_account_loop(
        solana_manager: SolanaManager,
) -> None:
    """Native, staked, and SPL token balances across accounts are priced in a single call."""
    addr_a = SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM')
    addr_b = SolanaAddress('63eec9FfGyksm7PkVC6z8uAmqozbQcTzbkWJNsgqjkFs')
    token_a = Asset('solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
    token_b = Asset('solana/token:Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB')
    with (
        patch.object(solana_manager, 'get_multi_balance', return_value={addr_a: FVal('2'), addr_b: ZERO}),  # noqa: E501
        patch.object(solana_manager, 'get_token_balances', side_effect=[{token_a: FVal('10')}, {token_b: FVal('20')}]),  # noqa: E501
        patch.object(solana_manager, 'get_staked_balance', side_effect=[ZERO, FVal('3')]),
        patch.object(solana_manager.jupiter_lend_balances, 'query_balances', return_value={}),
        patch('rotkehlchen.chain.solana.manager.Inquirer.find_holding_prices', return_value={
            A_SOL: Price(FVal('100')),
            token_a: Price(ONE),
            token_b: Price(ONE),
        }) as mock_find_prices,
        patch('rotkehlchen.chain.solana.manager.Inquirer.find_holding_price') as mock_find_price,
    ):
        balances = solana_manager.query_balances(addresses=[addr_a, addr_b])

    mock_find_price.assert_not_called()
    mock_find_prices.assert_called_once()
    assert set(mock_find_prices.call_args[0][0]) == {A_SOL, token_a, token_b}
    assert balances[addr_a].assets[A_SOL][DEFAULT_BALANCE_LABEL] == Balance(amount=FVal('2'), value=FVal('200'))  # noqa: E501
    assert balances[addr_a].assets[token_a][DEFAULT_BALANCE_LABEL] == Balance(amount=FVal('10'), value=FVal('10'))  # noqa: E501
    assert balances[addr_b].assets[token_b][DEFAULT_BALANCE_LABEL] == Balance(amount=FVal('20'), value=FVal('20'))  # noqa: E501
    assert balances[addr_b].assets[A_SOL]['staking'] == Balance(amount=FVal('3'), value=FVal('300'))  # noqa: E501


def test_known_capabilities_skip_probing(
        solana_inquirer: SolanaInquirer,
) -> None:
    """Test that nodes with pre-declared capabilities (e.g. Helius) skip the slow
    _is_archive and _supports_program_accounts probes at connection time."""
    node = NodeName(
        name='known-provider',
        endpoint='https://known-provider.example.com',
        blockchain=SupportedBlockchain.SOLANA,
        owned=False,
    )
    solana_inquirer.known_node_capabilities[node.name] = SolanaNodeCapabilities(
        is_archive=True,
        supports_program_accounts=True,
    )
    mock_client = MagicMock(spec=Client)
    mock_client.is_connected.return_value = True
    with (
        patch(
            target='rotkehlchen.chain.mixins.rpc_nodes.Client',
            return_value=mock_client,
        ),
        patch(
            target='rotkehlchen.chain.mixins.rpc_nodes.SolanaRPCMixin._is_archive',
        ) as mock_is_archive,
        patch(
            target='rotkehlchen.chain.mixins.rpc_nodes.SolanaRPCMixin._supports_program_accounts',
        ) as mock_supports_pa,
    ):
        success, _ = solana_inquirer.attempt_connect(node=node)

    assert success is True
    rpc_node = solana_inquirer.rpc_mapping[node]
    assert rpc_node.supports_program_accounts is True
    assert rpc_node.is_archive is True
    mock_is_archive.assert_not_called()  # probes should be skipped
    mock_supports_pa.assert_not_called()


def test_archive_queries_prefer_helius(
        solana_inquirer: SolanaInquirer,
) -> None:
    call_order = [WeightedNode(
        node_info=(public_node := NodeName(
            name='PublicNode',
            endpoint='https://public.example.com',
            blockchain=SupportedBlockchain.SOLANA,
            owned=False,
        )),
        weight=FVal('0.5'),
        active=True,
    ), WeightedNode(
        node_info=(helius_node := NodeName(
            name=HELIUS_RPC_NODE_NAME,
            endpoint='https://mainnet.helius-rpc.com/?api-key=key',
            blockchain=SupportedBlockchain.SOLANA,
            owned=False,
        )),
        weight=FVal('0.5'),
        active=True,
    )]
    public_client, helius_client = MagicMock(spec=Client), MagicMock(spec=Client)
    public_client.name = 'PublicNode'
    helius_client.name = HELIUS_RPC_NODE_NAME
    solana_inquirer.rpc_mapping = {
        public_node: RPCNode(rpc_client=public_client, is_pruned=False, is_archive=True),
        helius_node: RPCNode(rpc_client=helius_client, is_pruned=False, is_archive=True),
    }
    solana_inquirer.known_node_capabilities[HELIUS_RPC_NODE_NAME] = SolanaNodeCapabilities(
        is_archive=True,
        supports_program_accounts=True,
    )

    assert solana_inquirer.query(
        method=lambda client: client.name,  # type: ignore[attr-defined]
        call_order=call_order,
        only_archive_nodes=True,
    ) == HELIUS_RPC_NODE_NAME

    signature = Signature.new_unique()
    helius_client.get_transaction.return_value = SimpleNamespace(value=None)
    public_client.get_transaction.return_value = SimpleNamespace(value=(raw_tx := object()))
    with (
        patch.object(solana_inquirer, 'default_call_order', return_value=call_order),
        patch.object(solana_inquirer, 'deserialize_solana_tx_from_rpc') as deserialize,
    ):
        solana_inquirer.get_transaction_for_signature(signature)
        deserialize.assert_called_once_with(raw_tx=raw_tx)
        helius_client.get_transaction.assert_called_once()
        public_client.get_transaction.return_value = SimpleNamespace(value=None)
        with pytest.raises(RemoteError) as exc:
            solana_inquirer.get_transaction_for_signature(signature)
        assert str(exc.value) == f'Empty response from the RPC for solana tx {signature!s}'
        assert exc.value.cause == FailureCause.BAD_DATA

        public_client.get_transaction.side_effect = SolanaRpcException('offline')
        with pytest.raises(RemoteError) as exc:
            solana_inquirer.get_transaction_for_signature(signature)
        assert exc.value.cause == FailureCause.NETWORK

        del solana_inquirer.rpc_mapping[public_node]
        with patch.object(solana_inquirer, 'attempt_connect', return_value=(False, 'offline')):
            for _ in range(2):  # initial connection failure and cached failure
                with pytest.raises(RemoteError) as exc:
                    solana_inquirer.get_transaction_for_signature(signature)
                assert exc.value.cause == FailureCause.NETWORK

        helius_client.get_transaction.side_effect = SolanaRpcException('offline')
        with pytest.raises(RemoteError) as exc:
            solana_inquirer.get_transaction_for_signature(signature)
        assert exc.value.cause == FailureCause.NETWORK
        assert deserialize.call_count == 1


def test_stake_query_skips_unsupported_nodes(
        solana_inquirer: SolanaInquirer,
) -> None:
    """Test that get_stake_accounts skips nodes that don't support getProgramAccounts
    and only queries nodes that do."""
    capable_node_info = NodeName(name='capable', endpoint='https://capable.example.com', blockchain=SupportedBlockchain.SOLANA, owned=False)  # noqa: E501
    incapable_node_info = NodeName(name='incapable', endpoint='https://incapable.example.com', blockchain=SupportedBlockchain.SOLANA, owned=False)  # noqa: E501
    mock_capable_client = MagicMock(spec=Client)
    mock_incapable_client = MagicMock(spec=Client)

    stake_data = _build_stake_account_data(
        state=2,
        staker=(staker := 'updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM'),
        withdrawer=staker,
        voter='7Sys29UqSSRwczo8N4VZ3phNUtGhGdYTkKMGCR4bx6wH',
    )
    mock_capable_client.get_program_accounts.return_value = SimpleNamespace(value=[
        SimpleNamespace(
            pubkey='StakeAcc1111111111111111111111111111111111111',
            account=SimpleNamespace(data=stake_data, lamports=2_000_000_000),
        ),
    ])

    solana_inquirer.rpc_mapping = {
        incapable_node_info: RPCNode(rpc_client=mock_incapable_client, is_pruned=False, is_archive=False, supports_program_accounts=False),  # noqa: E501
        capable_node_info: RPCNode(rpc_client=mock_capable_client, is_pruned=False, is_archive=False, supports_program_accounts=True),  # noqa: E501
    }
    call_order = [
        WeightedNode(node_info=incapable_node_info, weight=ONE, active=True),
        WeightedNode(node_info=capable_node_info, weight=ONE, active=True),
    ]
    with patch.object(solana_inquirer, 'default_call_order', return_value=call_order):
        result = solana_inquirer.get_stake_accounts(owner=SolanaAddress(staker))

    assert len(result) == 1
    assert result[0].lamports == 2_000_000_000
    mock_incapable_client.get_program_accounts.assert_not_called()
    mock_capable_client.get_program_accounts.assert_called_once()


@pytest.mark.parametrize('solana_accounts', [[SolanaAddress('updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM')]])  # noqa: E501
def test_decode_transaction_avoids_write_ctx_for_db_id(
        solana_manager: SolanaManager,
        solana_accounts: list[SolanaAddress],
) -> None:
    """_decode_transaction must skip DB lookup when db_id is known and use read_ctx otherwise."""
    decoder = solana_manager.transactions_decoder
    signature = Signature.default()
    tx_with_id = SolanaTransaction(
        fee=5000,
        slot=1,
        success=True,
        signature=signature,
        block_time=Timestamp(1700000000),
        account_keys=[],
        instructions=[],
        db_id=42,
    )
    write_buffer: list[Any] = []
    with (
        patch.object(decoder.database.conn, 'write_ctx', wraps=decoder.database.conn.write_ctx) as write_ctx_spy,  # noqa: E501
        patch.object(decoder.database.conn, 'read_ctx', wraps=decoder.database.conn.read_ctx) as read_ctx_spy,  # noqa: E501
    ):
        decoder._decode_transaction(transaction=tx_with_id, write_buffer=write_buffer)
        write_ctx_spy.assert_not_called()
        read_ctx_spy.assert_not_called()
        assert write_buffer == [([], str(signature), 42)]

    # Insert a transaction and test db_id == -1 path uses read_ctx, never write_ctx
    tx_unknown_id = SolanaTransaction(
        fee=5000,
        slot=2,
        success=True,
        signature=signature,
        block_time=Timestamp(1700000000),
        account_keys=[],
        instructions=[],
        db_id=-1,
    )
    with decoder.database.user_write() as write_cursor:
        DBSolanaTx(decoder.database).add_transactions(
            write_cursor,
            [tx_unknown_id],
            solana_accounts[0],
        )

    write_buffer = []
    with (
        patch.object(decoder.database.conn, 'write_ctx', wraps=decoder.database.conn.write_ctx) as write_ctx_spy,  # noqa: E501
        patch.object(decoder.database.conn, 'read_ctx', wraps=decoder.database.conn.read_ctx) as read_ctx_spy,  # noqa: E501
    ):
        decoder._decode_transaction(transaction=tx_unknown_id, write_buffer=write_buffer)
        write_ctx_spy.assert_not_called()
        read_ctx_spy.assert_called_once()
        assert tx_unknown_id.db_id != -1
        assert write_buffer == [([], str(signature), tx_unknown_id.db_id)]
