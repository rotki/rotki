from typing import TYPE_CHECKING, Literal
from unittest.mock import MagicMock, patch

import pytest
from eth_abi import encode as encode_abi

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_evm_token
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_DECIMALS,
    ERC1155_POSITION_CONTRACTS,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
)
from rotkehlchen.chain.evm.decoding.erc4337.constants import (
    ERC4337_ENTRYPOINTS,
    USER_OPERATION_EVENT,
)
from rotkehlchen.chain.evm.decoding.safe.constants import SAFE_EXECUTION_SUCCESS
from rotkehlchen.chain.evm.manual_price_nfts import GNOSIS_POAP
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.errors.misc import TokenQueryFailed
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tasks.assets import MULTISEND_SPAM_THRESHOLD, autodetect_spam_assets_in_db
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.messages import consume_errors
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    CacheType,
    ChainID,
    EvmTransaction,
    Timestamp,
    TokenKind,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.chain.evm.decoding.decoder import EVMTransactionDecoder
    from rotkehlchen.chain.gnosis.manager import GnosisManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.types import ChecksumEvmAddress

pytestmark = pytest.mark.parametrize('gnosis_accounts', [[make_evm_address(), make_evm_address()]])
MAX_UINT256 = 2 ** 256 - 1


@pytest.fixture(name='decoder')
def fixture_decoder(gnosis_manager: GnosisManager) -> EVMTransactionDecoder:
    return gnosis_manager.transactions_decoder


@pytest.fixture(name='contract_info')
def fixture_contract_info(decoder: EVMTransactionDecoder) -> Generator[MagicMock]:
    with patch.object(
        decoder.evm_inquirer,
        'get_erc721_contract_info',
        return_value={'name': 'Game items', 'symbol': 'ITEM'},
    ) as query:
        yield query


def _make_log(
        contract: ChecksumEvmAddress,
        from_address: ChecksumEvmAddress,
        to_address: ChecksumEvmAddress,
        tokens: list[tuple[int, int]],
        index: int = 0,
        batch: bool = False,
) -> EvmTxReceiptLog:
    """Create the log of a transfer of the given (token id, amount) pairs"""
    if batch:
        data = encode_abi(
            ['uint256[]', 'uint256[]'],
            [[token_id for token_id, _ in tokens], [amount for _, amount in tokens]],
        )
    else:
        data = encode_abi(['uint256', 'uint256'], tokens[0])

    return EvmTxReceiptLog(
        log_index=index,
        data=data,
        address=contract,
        topics=[
            ERC1155_TRANSFER_BATCH if batch else ERC1155_TRANSFER_SINGLE,
            address_to_bytes32(make_evm_address()),  # operator
            address_to_bytes32(from_address),
            address_to_bytes32(to_address),
        ],
    )


def _add_transaction(
        database: DBHandler,
        logs: list[EvmTxReceiptLog],
        from_address: ChecksumEvmAddress | None = None,
        to_address: ChecksumEvmAddress | None = None,
) -> tuple[EvmTransaction, EvmTxReceipt]:
    """Save a transaction with the given logs. Sent by an untracked address to the contract of
    the first log by default."""
    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.GNOSIS,
        timestamp=Timestamp(1700000000),
        block_number=31000000,
        from_address=from_address or make_evm_address(),
        to_address=to_address or logs[0].address,
        value=0,
        gas=10000000,
        gas_price=0,
        gas_used=9000000,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=transaction.tx_hash,
        chain_id=ChainID.GNOSIS,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=logs,
    )
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        dbevmtx.add_transactions(write_cursor, [transaction], relevant_address=None)
        tx_id = transaction.get_or_query_db_id(write_cursor)
        write_cursor.execute(
            'INSERT INTO evmtx_receipts(tx_id, contract_address, status, type) VALUES(?, ?, ?, ?)',
            (tx_id, None, 1, 0),
        )
        for entry in logs:
            log_id = write_cursor.execute(
                'INSERT INTO evmtx_receipt_logs(tx_id, log_index, data, address) '
                'VALUES(?, ?, ?, ?) RETURNING identifier',
                (tx_id, entry.log_index, entry.data, entry.address),
            ).fetchone()[0]
            write_cursor.executemany(
                'INSERT INTO evmtx_receipt_log_topics(log, topic, topic_index) VALUES(?, ?, ?)',
                [(log_id, topic, index) for index, topic in enumerate(entry.topics)],
            )

    return transaction, receipt


def _make_smart_account_log(
        kind: Literal['safe', 'erc4337', 'fake_erc4337'],
        account: ChecksumEvmAddress,
        index: int,
) -> EvmTxReceiptLog:
    """Create the log of a smart account executing the transaction. The fake one is a user
    operation event that was not emitted by an ERC-4337 entrypoint."""
    if kind == 'safe':
        return EvmTxReceiptLog(
            log_index=index,
            data=encode_abi(['bytes32', 'uint256'], [b'\x01' * 32, 0]),
            address=account,
            topics=[SAFE_EXECUTION_SUCCESS],
        )

    return EvmTxReceiptLog(
        log_index=index,
        data=b'',
        address=ERC4337_ENTRYPOINTS[1] if kind == 'erc4337' else make_evm_address(),
        topics=[
            USER_OPERATION_EVENT,
            b'\x01' * 32,  # the hash of the user operation
            address_to_bytes32(account),  # its sender
            address_to_bytes32(ZERO_ADDRESS),  # its paymaster
        ],
    )


def _make_airdrop(
        contract: ChecksumEvmAddress,
        user: ChecksumEvmAddress,
        recipients: int,
        token_id: int = 1,
) -> list[EvmTxReceiptLog]:
    """Create the logs of a contract sending a token to the user and to other recipients"""
    return [_make_log(
        contract=contract,
        from_address=ZERO_ADDRESS,
        to_address=user if index == 3 else make_evm_address(),
        tokens=[(token_id, 1)],
        index=index,
    ) for index in range(recipients)]


def _is_hidden(database: DBHandler, contract: ChecksumEvmAddress, token_id: int = 1) -> bool:
    """Check if the token is marked as spam and ignored. Fails if only one of them is true."""
    token = get_evm_token(
        evm_address=contract,
        chain_id=ChainID.GNOSIS,
        token_kind=TokenKind.ERC1155,
        collectible_id=str(token_id),
    )
    assert token is not None
    with database.conn.read_ctx() as cursor:
        is_ignored = token.identifier in database.get_ignored_asset_ids(cursor)

    assert is_ignored is (token.protocol == SPAM_PROTOCOL)
    return is_ignored


@pytest.mark.parametrize('direction', ['receive', 'spend', 'transfer'])
def test_single_transfer(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
        direction: str,
) -> None:
    """A transfer keeps the whole amount and the full token id, also in its notes"""
    contract, other = make_evm_address(), make_evm_address()
    from_address, to_address, event_type, notes = {
        'receive': (other, gnosis_accounts[0], HistoryEventType.RECEIVE, 'Receive'),
        'spend': (gnosis_accounts[0], other, HistoryEventType.SPEND, 'Send'),
        'transfer': (gnosis_accounts[0], gnosis_accounts[1], HistoryEventType.TRANSFER, 'Transfer'),  # noqa: E501
    }[direction]
    events = decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=[
            _make_log(contract, make_evm_address(), make_evm_address(), [(5, 1)]),  # not ours
            _make_log(contract, from_address, to_address, [(MAX_UINT256, 12)], index=7),
        ],
    ), reload=False)
    assert len(events) == 1
    assert events[0].sequence_index == 7
    assert (events[0].event_type, events[0].event_subtype) == (event_type, HistoryEventSubType.NONE)  # noqa: E501
    assert events[0].asset == Asset(f'eip155:100/erc1155:{contract}/{MAX_UINT256}')
    assert events[0].amount == FVal(12)
    assert events[0].location_label == (to_address if direction == 'receive' else from_address)
    assert events[0].notes == f'{notes} 12 Game items with id {MAX_UINT256} from {from_address} to {to_address}'  # noqa: E501
    assert events[0].auto_notes() is None
    assert get_evm_token(contract, ChainID.GNOSIS, TokenKind.ERC1155, '5') is None
    contract_info.assert_called_once_with(contract)
    assert [x['type'] for x in database.msg_aggregator.consume_held()[0]] == [
        WSMessageType.NEW_TOKEN_DETECTED,
    ]


@pytest.mark.usefixtures('contract_info')
def test_batch_transfer(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """Each token of a batch gets its own event, in the order of the logs and without sharing the
    index of another one. Also if a token is repeated or if more transfers follow. Zero amounts
    are skipped without adding the token."""
    contract, other, user = make_evm_address(), make_evm_address(), gnosis_accounts[0]
    events = decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=[
            _make_log(contract, other, user, [(0, 0), (1, 5), (2, 3), (1, 4)], batch=True),
            _make_log(contract, user, other, [(1, 2), (2, 1)], index=1, batch=True),
            _make_log(contract, other, user, [], index=2, batch=True),
            _make_log(contract, other, user, [(7, 1)], index=3),
        ],
    ), reload=False)
    prefix = f'eip155:100/erc1155:{contract}/'
    assert [
        (x.sequence_index, x.event_type, x.asset.identifier.removeprefix(prefix), x.amount)
        for x in events
    ] == [
        (0, HistoryEventType.RECEIVE, '1', FVal(5)),
        (1, HistoryEventType.RECEIVE, '2', FVal(3)),
        (2, HistoryEventType.RECEIVE, '1', FVal(4)),
        (3, HistoryEventType.SPEND, '1', FVal(2)),
        (4, HistoryEventType.SPEND, '2', FVal(1)),
        (6, HistoryEventType.RECEIVE, '7', FVal(1)),
    ]
    assert get_evm_token(contract, ChainID.GNOSIS, TokenKind.ERC1155, '0') is None


def test_malformed_logs_are_skipped(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
) -> None:
    """Any contract can emit these logs with any data. A bad one must not show the user an error
    or stop the other transfers of the transaction from being decoded."""
    contract, user = make_evm_address(), gnosis_accounts[0]
    logs = [
        _make_log(contract, ZERO_ADDRESS, user, [(1, 1)], index=index, batch=index > 1)
        for index in range(8)
    ]
    logs[0].data = b''
    logs[1].data = b'\x01' * 40
    logs[2].data = encode_abi(['uint256[]', 'uint256[]'], [[1, 2], [1]])  # lengths differ
    logs[3].data = MAX_UINT256.to_bytes(32) * 2  # offsets out of the data
    logs[4].data = (64).to_bytes(32) * 2 + MAX_UINT256.to_bytes(32)  # length out of the data
    logs[5].topics.pop()  # recipient is not indexed
    logs[6].data = b'\x00' * 31
    assert decoder.decode_transaction_without_persistence(
        *_add_transaction(database=database, logs=logs), reload=False,
    )[0].sequence_index == 7
    assert contract_info.call_count == 1
    assert consume_errors(database.msg_aggregator) == []


def test_contract_without_name(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
) -> None:
    """The name is not part of the standard, so a contract without one is still decoded"""
    contract_info.return_value = {'name': None, 'symbol': None}
    events = decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=[_make_log(
            contract=(contract := make_evm_address()),
            from_address=ZERO_ADDRESS,
            to_address=gnosis_accounts[0],
            tokens=[(9, 1)],
        )],
    ), reload=False)
    assert [x.notes for x in events] == [f'Receive 1 ERC1155 token with id 9 from {ZERO_ADDRESS} to {gnosis_accounts[0]}']  # noqa: E501
    assert _is_hidden(database, contract, token_id=9) is False


def test_unreachable_node_defers_the_transaction(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
) -> None:
    """If the nodes can't be reached for the name, nothing is saved with a default one"""
    contract_info.side_effect = TokenQueryFailed('no node')
    with pytest.raises(TokenQueryFailed):
        decoder.decode_transaction_without_persistence(*_add_transaction(
            database=database,
            logs=[_make_log(
                contract=(contract := make_evm_address()),
                from_address=ZERO_ADDRESS,
                to_address=gnosis_accounts[0],
                tokens=[(1, 1)],
            )],
        ), reload=False)

    assert get_evm_token(contract, ChainID.GNOSIS, TokenKind.ERC1155, '1') is None


@pytest.mark.usefixtures('contract_info')
def test_decimals_and_position_contracts(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """Circles amounts have 18 decimals. Market positions are left out until they have a decoder."""  # noqa: E501
    (chain_id, circles), = ERC1155_DECIMALS
    position_contract, = ERC1155_POSITION_CONTRACTS[chain_id]
    events = decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=[
            _make_log(position_contract, ZERO_ADDRESS, gnosis_accounts[0], [(1, 10 ** 18)]),
            _make_log(circles, ZERO_ADDRESS, gnosis_accounts[0], [(1, 15 * 10 ** 17)], index=1),
        ],
    ), reload=False)
    assert [(x.asset.identifier, x.amount) for x in events] == [
        (f'eip155:100/erc1155:{circles}/1', FVal('1.5')),
    ]
    assert database.msg_aggregator.consume_held()[0] == []


@pytest.mark.usefixtures('contract_info')
@pytest.mark.parametrize('topic', [
    pytest.param(ERC20_OR_ERC721_TRANSFER, id='receive'),
    pytest.param(ERC20_OR_ERC721_APPROVE, id='approval'),
])
def test_circles_wrapper_notifications(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        topic: bytes,
) -> None:
    """Only wrappers involving the user should prompt for review, even after a router hop."""
    (chain_id, circles), = ERC1155_DECIMALS
    user, router = gnosis_accounts[0], make_evm_address()
    unrelated, routed, sent = make_evm_address(), make_evm_address(), make_evm_address()
    logs = [_make_log(circles, ZERO_ADDRESS, user, [(1, 10 ** 18)])]
    for contract, signature, sender, recipient in (
        (unrelated, ERC20_OR_ERC721_TRANSFER, router, ZERO_ADDRESS),
        (routed, ERC20_OR_ERC721_TRANSFER, ZERO_ADDRESS, router),
        (routed, topic, router, user),
        (sent, ERC20_OR_ERC721_TRANSFER, user, router),
    ):
        logs.append(EvmTxReceiptLog(
            log_index=len(logs),
            address=contract,
            topics=[signature, address_to_bytes32(sender), address_to_bytes32(recipient)],
            data=(10 ** 18).to_bytes(32),
        ))

    transaction, receipt = _add_transaction(database, logs)
    with patch.object(
        decoder.evm_inquirer,
        'get_erc20_contract_info_and_missing',
        return_value=({'name': 'Circles', 'symbol': 'CRC', 'decimals': 18}, frozenset()),
    ):
        events = decoder.decode_transaction_without_persistence(transaction, receipt, reload=False)

    assert (token := get_evm_token(unrelated, chain_id)) is not None
    assert token.symbol == 'CRC'
    assert [event.asset.identifier for event in events] == [
        f'eip155:100/erc1155:{circles}/1',
        f'eip155:100/erc20:{routed}',
        f'eip155:100/erc20:{sent}',
    ]
    assert [
        (msg['data']['token_identifier'], msg['data']['seen_tx_reference'])
        for msg in database.msg_aggregator.consume_held()[0]
        if msg['type'] == WSMessageType.NEW_TOKEN_DETECTED
    ] == [(f'eip155:100/erc20:{address}', str(transaction.tx_hash)) for address in (routed, sent)]


@pytest.mark.usefixtures('contract_info')
@pytest.mark.parametrize(('cutoff', 'account_idx', 'expected_count'), [
    (1700000001, 0, 0),  # pre-upgrade transfer
    (1700000000, 0, 3),  # transfer at the cutoff
    (1700000001, 1, 3),  # an account added later
])
def test_nft_backfill_notifications(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        cutoff: int,
        account_idx: int,
        expected_count: int,
) -> None:
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO evm_accounts_details(account, chain_id, key, value) '
            "VALUES (?, 100, 'nft_notification_cutoff', ?)", (gnosis_accounts[0], str(cutoff)),
        )

    account = gnosis_accounts[account_idx]
    logs = [EvmTxReceiptLog(
        log_index=index,
        data=b'',
        address=contract,
        topics=[
            ERC20_OR_ERC721_TRANSFER, address_to_bytes32(ZERO_ADDRESS),
            address_to_bytes32(account), (123).to_bytes(32),
        ],
    ) for index, contract in enumerate((GNOSIS_POAP, make_evm_address()))]
    logs.append(_make_log(
        make_evm_address(), ZERO_ADDRESS, account, [(1, 2), (2, 4)], index=2, batch=True,
    ))
    events = decoder.decode_transaction_without_persistence(
        *_add_transaction(database, logs), reload=False,
    )
    assert len(events) == 4
    messages = database.msg_aggregator.consume_held()[0]
    assert [x['type'] for x in messages] == [WSMessageType.NEW_TOKEN_DETECTED] * expected_count
    assert all(GNOSIS_POAP not in x['data']['token_identifier'] for x in messages)


@pytest.mark.parametrize(('recipients', 'sent_by_user', 'expected_hidden'), [
    (MULTISEND_SPAM_THRESHOLD + 1, False, True),
    (MULTISEND_SPAM_THRESHOLD, False, False),
    (MULTISEND_SPAM_THRESHOLD + 1, True, False),
])
def test_mass_airdrop_is_hidden(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
        recipients: int,
        sent_by_user: bool,
        expected_hidden: bool,
) -> None:
    """A token sent to many wallets starts hidden, unless the user sent the transaction"""
    contract, user = make_evm_address(), gnosis_accounts[0]
    events = decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, recipients),
        from_address=gnosis_accounts[1] if sent_by_user else None,
    ), reload=False)
    assert user in {x.location_label for x in events}  # the event exists even if hidden
    assert _is_hidden(database, contract) is expected_hidden
    assert contract_info.called is not expected_hidden


@pytest.mark.usefixtures('contract_info')
def test_many_transfers_to_the_user_are_not_an_airdrop(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """Only recipients count, and only those of the same contract"""
    contract, other_contract, user = make_evm_address(), make_evm_address(), gnosis_accounts[0]
    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=[
            _make_log(contract, ZERO_ADDRESS, user, [(1, 1)], index=index) for index in range(60)
        ] + [
            _make_log(other_contract, ZERO_ADDRESS, make_evm_address(), [(1, 1)], index=index)
            for index in range(60, 120)
        ],
    ), reload=False)
    assert _is_hidden(database, contract) is False


@pytest.mark.usefixtures('contract_info')
@pytest.mark.parametrize('sent_by_user', [True, False])
def test_airdrop_of_a_used_contract(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        sent_by_user: bool,
) -> None:
    """Airdrops of a contract the user has used are kept. A transfer logged as coming from the
    user in the transaction of someone else is not proof of that, since spam contracts fake it."""
    contract, user = make_evm_address(), gnosis_accounts[0]
    _add_transaction(  # not decoded, so it also works if it is decoded later
        database=database,
        logs=[_make_log(contract, user, make_evm_address(), [(8, 1)])],
        from_address=user if sent_by_user else None,
    )
    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, MULTISEND_SPAM_THRESHOLD + 1),
    ), reload=False)
    assert _is_hidden(database, contract) is not sent_by_user


@pytest.mark.usefixtures('contract_info')
def test_more_tokens_of_a_known_contract(
        database: DBHandler,
        globaldb: GlobalDBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """Once a contract is hidden its next tokens are too, also if sent to few wallets. A token the
    user gets in an own transaction is shown. If the user marks any of them as not being spam its
    next airdrops are also shown."""
    contract, user = make_evm_address(), gnosis_accounts[0]
    for token_id, recipients in ((1, MULTISEND_SPAM_THRESHOLD + 1), (2, 5)):
        decoder.decode_transaction_without_persistence(*_add_transaction(
            database=database,
            logs=_make_airdrop(contract, user, recipients, token_id),
        ), reload=False)
        assert _is_hidden(database, contract, token_id) is True

    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, 5, token_id=4),
        from_address=user,
    ), reload=False)
    assert _is_hidden(database, contract, token_id=4) is False

    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
            values=(evm_address_to_identifier(contract, ChainID.GNOSIS, TokenKind.ERC1155, '1'),),
        )

    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, MULTISEND_SPAM_THRESHOLD + 1, token_id=3),
    ), reload=False)
    assert _is_hidden(database, contract, token_id=3) is False


@pytest.mark.usefixtures('contract_info')
def test_indexes_with_an_event_without_log(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """The tokens of a batch, and the transfers of later logs, skip the index that a decoder took
    before them for an event that has no log"""
    contract, other, user = make_evm_address(), make_evm_address(), gnosis_accounts[0]
    _, receipt = _add_transaction(database=database, logs=[
        _make_log(make_evm_address(), other, other, [(1, 1)]),
        batch := _make_log(contract, other, user, [(1, 5), (2, 3), (3, 4)], index=1, batch=True),
        last := _make_log(contract, other, user, [(4, 1)], index=2),
    ])
    base = decoder.base
    base.reset_sequence_counter(receipt)
    indexes = [
        base.get_next_sequence_index_pre_decoding(),  # gas
        base.get_next_sequence_index(),  # an event without a log, while decoding the first log
        base.get_sequence_index(batch),
        base.get_additional_sequence_index(batch),
        base.get_additional_sequence_index(batch),
        base.get_sequence_index(last),
        base.get_next_sequence_index(),
    ]
    assert indexes[:2] == [0, 4]
    assert len(set(indexes)) == len(indexes)
    assert indexes[2:] == sorted(indexes[2:])

    # A transaction without a batch keeps the indexes it always had, also after one with a batch
    base.reset_sequence_counter(receipt)
    assert [
        base.get_next_sequence_index_pre_decoding(),
        base.get_next_sequence_index(),
        base.get_sequence_index(last),
    ] == [0, 4, 4]


@pytest.mark.usefixtures('contract_info')
def test_contract_is_checked_once_per_transaction(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """Checking if the contract is spam goes through all logs, so it is done for the first new
    token only. The result is not kept for the next transaction."""
    contract, user = make_evm_address(), gnosis_accounts[0]
    _add_transaction(
        database=database,
        logs=[_make_log(contract, user, make_evm_address(), [(8, 1)])],
        from_address=user,
    )
    with patch.object(
        decoder.dbtx,
        'user_sent_transaction_with_logs_of',
        wraps=decoder.dbtx.user_sent_transaction_with_logs_of,
    ) as query:
        for count, first_id in enumerate((100, 200), start=1):
            logs = _make_airdrop(contract, user, MULTISEND_SPAM_THRESHOLD + 1, token_id=first_id)
            logs.extend(
                _make_log(contract, ZERO_ADDRESS, user, [(first_id + x, 1)], index=len(logs) + x)
                for x in range(1, 4)
            )
            events = decoder.decode_transaction_without_persistence(
                *_add_transaction(database=database, logs=logs), reload=False,
            )
            assert len(events) == 4
            assert query.call_count == count


@pytest.mark.parametrize(('method', 'expected_index'), [
    ('user_sent_transaction_with_logs_of', 'CO-ROUTINE L'),
    ('is_own_transaction', 'sqlite_autoindex_evm_transactions_1 (tx_hash=? AND chain_id=?)'),
])
def test_own_transaction_queries_have_an_index(
        database: DBHandler,
        decoder: EVMTransactionDecoder,
        method: str,
        expected_index: str,
) -> None:
    """Without the indexes all transactions of the chain and their logs are read for every
    airdrop. The tracked accounts are bound as values, since a smart account can't be joined
    on. A contract's transactions are deduplicated first, since an airdrop emits hundreds of
    logs in one transaction."""
    with database.conn.read_ctx() as cursor:
        with patch.object(cursor, 'execute', wraps=cursor.execute) as spy:
            getattr(decoder.dbtx, method)(
                cursor=cursor,
                chain_id=ChainID.GNOSIS,
                **({'tx_hash': make_evm_tx_hash()} if method == 'is_own_transaction' else {'address': make_evm_address()}),  # noqa: E501
            )
        query, bindings = spy.call_args.args
        plan = [row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {query}', bindings)]

    assert any(expected_index in step for step in plan), plan
    # the Safe and the entrypoint logs are both found by address and transaction
    assert sum(step == 'SEARCH SL USING COVERING INDEX idx_evmtx_receipt_logs_address (address=? AND tx_id=?)' for step in plan) == 2, plan  # noqa: E501
    # only the constant row and the distinct transactions of the contract are scanned
    assert not any(step.startswith('SCAN') and step not in {'SCAN CONSTANT ROW', 'SCAN L'} for step in plan), plan  # noqa: E501


def test_contract_with_undecodable_name_is_queried_once(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
) -> None:
    """The failure to decode the name is remembered, so the next tokens don't query it again"""
    with patch.object(
        decoder.evm_inquirer,
        '_query_token_contract',
        return_value=[(True, b'\x01'), (True, b'\x01')],
    ) as query:
        events = decoder.decode_transaction_without_persistence(*_add_transaction(
            database=database,
            logs=[
                _make_log(
                    contract=(contract := make_evm_address()),
                    from_address=ZERO_ADDRESS,
                    to_address=gnosis_accounts[0],
                    tokens=[(token_id, 1) for token_id in range(10)],
                    batch=True,
                ),
                _make_log(contract, ZERO_ADDRESS, gnosis_accounts[0], [(10, 1)], index=1),
            ],
        ), reload=False)

    assert len(events) == 11
    assert {x.asset.resolve_to_evm_token().name for x in events} == {'ERC1155 token'}
    assert query.call_count == 1


@pytest.mark.parametrize('reason', ['marked', 'sent', None])
def test_name_with_a_domain(
        database: DBHandler,
        globaldb: GlobalDBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        contract_info: MagicMock,
        reason: str | None,
) -> None:
    """Real collections can also have a name that looks like spam. Their tokens are not hidden if
    the user marked another one as not being spam or sent the transaction. Also not later by the
    periodic detection."""
    contract_info.return_value = {'name': 'Guild.xyz Pins', 'symbol': 'PIN'}
    contract, user = make_evm_address(), gnosis_accounts[0]
    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, 5),
    ), reload=False)
    assert _is_hidden(database, contract) is True
    if reason == 'marked':
        with globaldb.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(CacheType.SPAM_ASSET_FALSE_POSITIVE,),
                values=(evm_address_to_identifier(contract, ChainID.GNOSIS, TokenKind.ERC1155, '1'),),  # noqa: E501
            )

    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, user, 5, token_id=2),
        from_address=user if reason == 'sent' else None,
    ), reload=False)
    assert _is_hidden(database, contract, token_id=2) is (reason is None)
    autodetect_spam_assets_in_db(database)
    assert _is_hidden(database, contract, token_id=2) is (reason is None)


@pytest.mark.usefixtures('contract_info')
@pytest.mark.parametrize(('kind', 'expected_hidden'), [
    ('safe', False),
    ('erc4337', False),
    ('fake_erc4337', True),
    ('called', True),  # a tracked contract can be called by anyone
])
def test_airdrop_made_by_a_smart_account(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        kind: Literal['safe', 'erc4337', 'fake_erc4337', 'called'],
        expected_hidden: bool,
) -> None:
    """A tracked smart account never sends its own transactions. An owner, relayer or bundler
    does. A mint it made itself is kept, as if a tracked account had sent the transaction. Being
    called is not enough, since the receipt tells whether a Safe executed it."""
    contract, smart_account = make_evm_address(), gnosis_accounts[1]
    logs = _make_airdrop(contract, gnosis_accounts[0], MULTISEND_SPAM_THRESHOLD + 1)
    if kind != 'called':
        logs.append(_make_smart_account_log(kind, smart_account, index=len(logs)))

    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=logs,
        to_address=smart_account if kind == 'called' else None,
    ), reload=False)
    assert _is_hidden(database, contract) is expected_hidden


@pytest.mark.usefixtures('contract_info')
@pytest.mark.parametrize(('kind', 'expected_hidden'), [
    ('safe', False),
    ('erc4337', False),
    ('fake_erc4337', True),
])
def test_airdrop_of_a_contract_used_by_a_smart_account(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        decoder: EVMTransactionDecoder,
        kind: Literal['safe', 'erc4337', 'fake_erc4337'],
        expected_hidden: bool,
) -> None:
    """A contract that a tracked smart account used is not spam due to its recipients"""
    contract, smart_account = make_evm_address(), gnosis_accounts[1]
    _add_transaction(database=database, logs=[  # not decoded, so it also works if it is later
        _make_log(contract, smart_account, make_evm_address(), [(8, 1)]),
        _make_smart_account_log(kind, smart_account, index=1),
    ])
    decoder.decode_transaction_without_persistence(*_add_transaction(
        database=database,
        logs=_make_airdrop(contract, gnosis_accounts[0], MULTISEND_SPAM_THRESHOLD + 1),
    ), reload=False)
    assert _is_hidden(database, contract) is expected_hidden


@pytest.mark.parametrize('kind', ['sender', 'called', 'safe', 'erc4337', 'fake_erc4337', 'untracked_safe', None])  # noqa: E501
def test_own_transaction_lookup(
        database: DBHandler,
        gnosis_accounts: list[ChecksumEvmAddress],
        gnosis_manager: GnosisManager,
        kind: str | None,
) -> None:
    """The level 1 filter asks if a transaction is the user's by its hash, before decoding.
    Transactions sent to a tracked Safe are stored without their receipt, so they are known as
    the user's by being sent to it."""
    contract, user = make_evm_address(), gnosis_accounts[1]
    logs = [_make_log(contract, ZERO_ADDRESS, gnosis_accounts[0], [(1, 1)])]
    if kind in {'safe', 'erc4337', 'fake_erc4337'}:
        logs.append(_make_smart_account_log(kind, user, index=1))  # type: ignore[arg-type]
    elif kind == 'untracked_safe':
        logs.append(_make_smart_account_log('safe', make_evm_address(), index=1))

    transaction, _ = _add_transaction(
        database=database,
        logs=logs,
        from_address=user if kind == 'sender' else None,
        to_address=user if kind == 'called' else None,
    )
    inquirer = gnosis_manager.node_inquirer
    assert inquirer._is_own_transaction(str(transaction.tx_hash)) is (kind in {'sender', 'called', 'safe', 'erc4337'})  # noqa: E501
    assert inquirer._is_own_transaction(str(make_evm_tx_hash())) is False  # not stored yet
    assert inquirer._is_own_transaction('not a hash') is False
