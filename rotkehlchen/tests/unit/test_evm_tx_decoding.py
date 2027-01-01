from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.decoding.decoder import (
    IGNORED_ACTIONS_LOOKUP_SQL_BY_SIZE,
    KEY_VALUE_CACHE_LOOKUP_SQL_BY_SIZE,
)
from rotkehlchen.chain.ethereum.modules.gitcoin.constants import GITCOIN_GRANTS_OLD1
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V1
from rotkehlchen.chain.evm.decoding.balancer.v1.decoder import Balancerv1CommonDecoder
from rotkehlchen.chain.evm.decoding.constants import (
    CPT_ACCOUNT_DELEGATION,
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
)
from rotkehlchen.chain.evm.decoding.interfaces import ReloadableCacheDecoderMixin
from rotkehlchen.chain.evm.decoding.pendle.constants import CPT_PENDLE
from rotkehlchen.chain.evm.decoding.pendle.decoder import PendleCommonDecoder
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    FAILED_ENRICHMENT_OUTPUT,
    TransferEnrichmentOutput,
)
from rotkehlchen.chain.evm.decoding.superfluid.constants import CPT_SUPERFLUID
from rotkehlchen.chain.evm.decoding.superfluid.decoder import SuperfluidCommonDecoder
from rotkehlchen.chain.evm.decoding.velodrome.constants import CPT_VELODROME
from rotkehlchen.chain.evm.decoding.velodrome.decoder import VelodromeLikeDecoder
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import EvmAccount, RemoteDataQueryStatus, string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_SAI
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    TX_DECODED,
    TX_INTERNALS_QUERIED,
    TX_SPAM,
    HistoryMappingState,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EvmEventFilterQuery,
    EvmTransactionsFilterQuery,
    EvmTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import HISTORY_EVENT_BULK_BATCH_SIZES, DBHistoryEvents
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntry,
    HistoryBaseEntryType,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.events.structures.eth2 import EthBlockEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tests.utils.ethereum import (
    INFURA_ETH_NODE,
    TEST_ADDR1,
    TEST_ADDR2,
    get_decoded_events_of_transaction,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.tests.utils.messages import consume_errors
from rotkehlchen.types import (
    CacheType,
    ChainID,
    ChecksumEvmAddress,
    EvmTransaction,
    EVMTxHash,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.ethereum.transactions import EthereumTransactions
    from rotkehlchen.chain.evm.decoding.structures import EnricherContext
    from rotkehlchen.chain.optimism.decoding.decoder import OptimismTransactionDecoder
    from rotkehlchen.chain.optimism.transactions import OptimismTransactions
    from rotkehlchen.db.dbhandler import DBHandler


def _add_transactions_to_db(
        db: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> tuple[EVMTxHash, EVMTxHash, EVMTxHash]:
    """Add to the database transactions in different optimism and ethereum for testing"""
    tx_hash_opt = deserialize_evm_tx_hash('0x063d45910f29e0954a52aee39febba9be784d49af7588a590dc2fd7d156b4665')  # noqa: E501
    tx_hash_eth = deserialize_evm_tx_hash('0x3f313e90ed07044fdbb1016ff7986fd26adaeb05e8e9d3252ae0a8318cb8100d')  # noqa: E501
    tx_hash_eth_yabir = deserialize_evm_tx_hash('0x91016e7fb9f524449dd1a0b4faef9bc630e9c01c31b6d3383c94975269335afe')  # noqa: E501
    transaction_opt = L2WithL1FeesTransaction(
        tx_hash=tx_hash_opt,
        chain_id=ChainID.OPTIMISM,
        timestamp=Timestamp(1646375440),
        block_number=14318825,
        from_address=ethereum_accounts[0],
        to_address=string_to_evm_address('0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0xa9059cbb000000000000000000000000106b62fdd27b748cf2da3bacab91a2cabaee6dca0000000000000000000000000000000000000000000000000000000086959530'),
        nonce=507,
        l1_fee=455063072063200,
    )
    transaction_eth = EvmTransaction(
        tx_hash=tx_hash_eth,
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1646375440),
        block_number=14318825,
        from_address=ethereum_accounts[0],
        to_address=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0xa9059cbb000000000000000000000000c5d494aa0cbabd7871af0ef122fb410fa25c3379000000000000000000000000000000000000000000000000000000257a9974a0'),
        nonce=507,
    )
    transaction_eth_yabir = EvmTransaction(
        tx_hash=tx_hash_eth_yabir,
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1646375440),
        block_number=14318825,
        from_address=ethereum_accounts[1],
        to_address=string_to_evm_address('0x6B175474E89094C44Da98b954EedeAC495271d0F'),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=hexstring_to_bytes('0xa9059cbb000000000000000000000000d9e40f3e33f62029172f6f8b691cf09d476bda3c000000000000000000000000000000000000000000000001a055690d9db80000'),
        nonce=507,
    )

    dbevmtx = DBEvmTx(db)
    dbl2withl1feestx = DBL2WithL1FeesTx(db)
    with db.user_write() as cursor:
        dbl2withl1feestx.add_transactions(cursor, [transaction_opt], relevant_address=ethereum_accounts[0])  # noqa: E501
        dbevmtx.add_transactions(cursor, [transaction_eth], relevant_address=ethereum_accounts[0])
        dbevmtx.add_transactions(cursor, [transaction_eth_yabir], relevant_address=ethereum_accounts[1])  # noqa: E501

    return tx_hash_eth, tx_hash_eth_yabir, tx_hash_opt


def assert_events_equal(e1: HistoryBaseEntry, e2: HistoryBaseEntry) -> None:
    for a in dir(e1):
        if a.startswith('__') or callable(getattr(e1, a)) or a == 'identifier':
            continue
        e1_value = getattr(e1, a)
        e2_value = getattr(e2, a)
        assert e1_value == e2_value, f'Events differ at {a}. {e1_value} != {e2_value}'


@pytest.mark.parametrize('use_custom_database', ['ethtxs.db'])
def test_tx_decode(ethereum_transaction_decoder, database):
    dbevmtx = DBEvmTx(database)
    addr1 = '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'
    approve_tx_hash = deserialize_evm_tx_hash('0x5cc0e6e62753551313412492296d5e57bea0a9d1ce507cc96aa4aa076c5bde7a')  # noqa: E501
    with database.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(
                accounts=[EvmAccount(addr1)],
                tx_hash=approve_tx_hash,
                chain_id=ChainID.ETHEREUM,
            ),
        )
    decoder = ethereum_transaction_decoder
    with patch.object(decoder, '_decode_transaction', wraps=decoder._decode_transaction) as decode_mock:  # noqa: E501
        with database.conn.read_ctx() as cursor:
            for tx in transactions:
                receipt = dbevmtx.get_receipt(cursor, tx.tx_hash, ChainID.ETHEREUM)
                assert receipt is not None, 'all receipts should be queried in the test DB'
                events, _, _ = decoder._get_or_decode_transaction_events(tx, receipt, ignore_cache=False)  # noqa: E501
                if tx.tx_hash == approve_tx_hash:
                    assert len(events) == 2
                    assert_events_equal(events[0], EvmEvent(
                        # The no-member is due to https://github.com/PyCQA/pylint/issues/3162
                        tx_ref=approve_tx_hash,
                        sequence_index=0,
                        timestamp=1569924574000,
                        location=LOCATION_ETHEREUM,
                        location_label=addr1,
                        asset=A_ETH,
                        amount=FVal('0.000030921'),
                        # The no-member is due to https://github.com/PyCQA/pylint/issues/3162
                        event_type=HistoryEventType.SPEND,
                        event_subtype=HistoryEventSubType.FEE,
                        counterparty=CPT_GAS,
                    ))
                    assert_events_equal(events[1], EvmEvent(
                        # The no-member is due to https://github.com/PyCQA/pylint/issues/3162
                        tx_ref=approve_tx_hash,
                        sequence_index=163,
                        timestamp=1569924574000,
                        location=LOCATION_ETHEREUM,
                        location_label=addr1,
                        asset=A_SAI,
                        amount=1,
                        event_type=HistoryEventType.INFORMATIONAL,
                        event_subtype=HistoryEventSubType.APPROVE,
                        address=GITCOIN_GRANTS_OLD1,
                    ))

            assert decode_mock.call_count == len(transactions)
            # now go again, and see that no more decoding happens as it's all pulled from the DB
            for tx in transactions:
                receipt = dbevmtx.get_receipt(cursor, tx.tx_hash, ChainID.ETHEREUM)
                assert receipt is not None, 'all receipts should be queried in the test DB'
                events, _, _ = decoder._get_or_decode_transaction_events(tx, receipt, ignore_cache=False)  # noqa: E501
        assert decode_mock.call_count == len(transactions)

    dbevents = DBHistoryEvents(database)
    # customize one evm event to check that the logic for them works correctly
    with database.user_write() as write_cursor:
        assert dbevents.edit_history_event(
            write_cursor=write_cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        ) is None

    with database.user_write() as write_cursor:
        assert write_cursor.execute('SELECT COUNT(*) from history_events').fetchone()[0] == 2
        assert write_cursor.execute('SELECT COUNT(*) from chain_events_info').fetchone()[0] == 2
        assert write_cursor.execute('SELECT COUNT(*) from evm_tx_mappings').fetchone()[0] == 1

        dbevents.reset_events_for_redecode(write_cursor, LOCATION_ETHEREUM)
        # after deletion all events in the customized event's transaction are preserved
        assert write_cursor.execute('SELECT COUNT(*) from history_events').fetchone()[0] == 2
        assert write_cursor.execute('SELECT COUNT(*) from chain_events_info').fetchone()[0] == 2
        # decoded status is preserved for transactions with customized events
        assert write_cursor.execute('SELECT COUNT(*) from evm_tx_mappings').fetchone()[0] == 1


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])  # noqa: E501
@pytest.mark.parametrize('optimism_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306']])
def test_query_and_decode_transactions_works_with_different_chains(
        database: DBHandler,
        eth_transactions: EthereumTransactions,
        optimism_transactions: OptimismTransactions,
        ethereum_accounts: list[ChecksumEvmAddress],
        optimism_transaction_decoder: OptimismTransactionDecoder,
) -> None:
    """
    Test that the different evm transactions modules only query receipts for their chain
    and the decoding of transactions using an instance of the EVMTransactionDecoder
    only decodes transactions from the correct chain.
    """
    tx_hash_eth, tx_hash_eth_yabir, tx_hash_opt = _add_transactions_to_db(
        database, ethereum_accounts,
    )
    dbevmtx = DBEvmTx(database)
    dbl2withl1feestx = DBL2WithL1FeesTx(database)
    assert len(dbevmtx.get_transaction_hashes_no_receipt(tx_filter_query=None, limit=None)) == 3
    eth_transactions.get_receipts_for_transactions_missing_them(addresses=[ethereum_accounts[0]])
    assert dbevmtx.get_transaction_hashes_no_receipt(tx_filter_query=None, limit=None) == [tx_hash_opt, tx_hash_eth_yabir]  # noqa: E501
    optimism_transactions.get_receipts_for_transactions_missing_them()
    assert dbevmtx.get_transaction_hashes_no_receipt(tx_filter_query=None, limit=None) == [tx_hash_eth_yabir]  # noqa: E501

    hashes = dbl2withl1feestx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.OPTIMISM, limit=None),  # noqa: E501
    )
    assert hashes == [tx_hash_opt]
    hashes = dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM, limit=None),  # noqa: E501
    )
    assert hashes == [tx_hash_eth]

    # get the receipts for the last address, which should mark 1 more transaction as not decoded
    eth_transactions.get_receipts_for_transactions_missing_them(addresses=[ethereum_accounts[1]])
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE evm_transactions SET timestamp=? WHERE tx_hash=?',
            (1, tx_hash_eth_yabir),
        )
    hashes = dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(
            chain_id=ChainID.ETHEREUM, limit=None,
        ),
    )
    assert hashes == [tx_hash_eth_yabir, tx_hash_eth]

    # see that setting the spam attribute alone does not count it as decoded
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (3, TX_SPAM),
        )
    hashes = dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM, limit=None),  # noqa: E501
    )
    assert hashes == [tx_hash_eth_yabir, tx_hash_eth]

    # see that setting internals queried does not duplicate undecoded txs nor count as decoded
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (3, TX_INTERNALS_QUERIED),
        )
    hashes = dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM, limit=None),  # noqa: E501
    )
    assert hashes == [tx_hash_eth_yabir, tx_hash_eth]
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM),
    ) == 2
    assert dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM, limit=2),
    ) == [tx_hash_eth_yabir, tx_hash_eth]

    # see that setting the decoded attribute counts properly
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (3, TX_DECODED),
        )
    hashes = dbevmtx.get_transaction_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM, limit=None),  # noqa: E501
    )
    assert hashes == [tx_hash_eth]
    assert dbevmtx.count_hashes_not_decoded(
        filter_query=EvmTransactionsNotDecodedFilterQuery.make(chain_id=ChainID.ETHEREUM),
    ) == 1


def _make_mock_receipt(tx_hash: EVMTxHash) -> dict[str, Any]:
    return {
        'transactionHash': tx_hash.hex(),
        'type': '0x2',
        'status': 1,
        'contractAddress': None,
        'logs': [],
    }


@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])  # noqa: E501
def test_get_receipts_missing_them_uses_batching(
        database: DBHandler,
        eth_transactions: EthereumTransactions,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that missing receipts are queried via a batched JSON-RPC request and
    saved, without falling back to per-tx queries when batching works"""
    tx_hash_eth, tx_hash_eth_yabir, tx_hash_opt = _add_transactions_to_db(database, ethereum_accounts)  # noqa: E501
    batch_queries = []

    def mock_batch(tx_hashes: list[EVMTxHash], call_order: Any | None = None) -> list[dict[str, Any]]:  # noqa: E501
        batch_queries.append(list(tx_hashes))
        return [_make_mock_receipt(x) for x in tx_hashes]

    with (
        patch.object(eth_transactions.evm_inquirer, 'get_transaction_receipts', side_effect=mock_batch),  # noqa: E501
        patch.object(eth_transactions.evm_inquirer, 'get_transaction_receipt', side_effect=AssertionError('should not query receipts per-tx when batching works')),  # noqa: E501
    ):
        eth_transactions.get_receipts_for_transactions_missing_them()

    assert batch_queries == [[tx_hash_eth, tx_hash_eth_yabir]]
    assert DBEvmTx(database).get_transaction_hashes_no_receipt(
        tx_filter_query=None,
        limit=None,
    ) == [tx_hash_opt]  # both ethereum receipts got saved from the batch


@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])  # noqa: E501
def test_get_receipts_missing_them_falls_back_to_per_tx(
        database: DBHandler,
        eth_transactions: EthereumTransactions,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that when no node can serve a batched receipt query the receipts are
    queried and saved with the per-tx fallback"""
    tx_hash_eth, tx_hash_eth_yabir, tx_hash_opt = _add_transactions_to_db(database, ethereum_accounts)  # noqa: E501
    per_tx_queries = []

    def mock_single(tx_hash: EVMTxHash, call_order: Any | None = None) -> dict[str, Any]:
        per_tx_queries.append(tx_hash)
        return _make_mock_receipt(tx_hash)

    with (
        patch.object(eth_transactions.evm_inquirer, 'get_transaction_receipts', return_value=None),
        patch.object(eth_transactions.evm_inquirer, 'get_transaction_receipt', side_effect=mock_single),  # noqa: E501
    ):
        eth_transactions.get_receipts_for_transactions_missing_them()

    assert per_tx_queries == [tx_hash_eth, tx_hash_eth_yabir]
    assert DBEvmTx(database).get_transaction_hashes_no_receipt(
        tx_filter_query=None,
        limit=None,
    ) == [tx_hash_opt]


@pytest.mark.parametrize('ethereum_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306', '0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])  # noqa: E501
def test_delete_transactions_removes_internals_queried_mapping(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Ensure TX_INTERNALS_QUERIED mapping is removed when deleting txs for an address.

    Covers the case where the tx itself is preserved due customized events.
    """
    tx_hash_eth, _, _ = _add_transactions_to_db(database, ethereum_accounts)
    dbevmtx = DBEvmTx(database)
    with database.user_write() as write_cursor:
        tx_id = write_cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash_eth, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT INTO evm_tx_mappings(tx_id, value) VALUES(?, ?)',
            (tx_id, TX_INTERNALS_QUERIED),
        )
        event_id = write_cursor.execute(
            'INSERT INTO history_events(entry_type, group_identifier, sequence_index, '
            'timestamp, location, location_label, asset, amount, notes, type, subtype, '
            'extra_data, ignored) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                HistoryBaseEntryType.EVM_EVENT.value,
                f'10x{tx_hash_eth!s}',
                0,
                TimestampMS(1646375440000),
                LOCATION_ETHEREUM,
                ethereum_accounts[0],
                A_ETH.identifier,
                '1',
                'customized event to preserve tx',
                HistoryEventType.SPEND.value,
                HistoryEventSubType.NONE.value,
                None,
                0,
            ),
        ).lastrowid
        write_cursor.execute(
            'INSERT INTO chain_events_info(identifier, tx_ref, counterparty, address) '
            'VALUES(?, ?, ?, ?)',
            (event_id, tx_hash_eth, None, None),
        )
        write_cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES(?, ?, ?)',
            (
                event_id,
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )
        dbevmtx.delete_transactions(
            write_cursor=write_cursor,
            address=ethereum_accounts[0],
            chain=SupportedBlockchain.ETHEREUM,
        )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash_eth, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0] == 1  # tx is preserved by customized event
        assert (
            cursor.execute(
                'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id IN ('
                'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?) '
                'AND value=?',
                (tx_hash_eth, ChainID.ETHEREUM.serialize_for_db(), TX_INTERNALS_QUERIED),
            ).fetchone()[0] == 0
        ), 'Expected TX_INTERNALS_QUERIED mapping to be removed with deleted tx data'


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[
    '0x756F45E3FA69347A9A973A725E3C98bC4db0b5a0',
    '0x9328D55ccb3FCe531f199382339f0E576ee840A3',
    '0x4bba290826c253bd854121346c370a9886d1bc26',
]])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [(INFURA_ETH_NODE,)])
def test_genesis_remove_address(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
):
    """
    Checks that if an address had a genesis transaction:
    1. The decoded event gets deleted when the address is removed
    2. Genesis tx gets removed if it was the last tracked address with a genesis tx
    """
    dbevmtx = DBEvmTx(database)
    dbevents = DBHistoryEvents(database)
    genesis_address_1, genesis_address_2, no_genesis_address = ethereum_accounts

    def get_genesis_events() -> list[EvmEvent]:
        with database.conn.read_ctx() as cursor:
            return dbevents.get_history_events_internal(
                cursor=cursor,
                filter_query=EvmEventFilterQuery.make(tx_hashes=[GENESIS_HASH]),
            )

    def delete_transactions_for_address(address: ChecksumEvmAddress) -> None:
        with database.user_write() as write_cursor:
            dbevmtx.delete_transactions(
                write_cursor=write_cursor,
                address=address,
                chain=SupportedBlockchain.ETHEREUM,
            )

    ethereum_transaction_decoder.decode_transaction_hashes(
        ignore_cache=True,
        tx_hashes=[GENESIS_HASH],
    )
    all_events = get_genesis_events()
    assert len(all_events) == 2

    delete_transactions_for_address(no_genesis_address)
    assert get_genesis_events() == all_events, 'Events should have not been modified'

    delete_transactions_for_address(genesis_address_1)
    assert get_genesis_events() == [all_events[1]], 'One of the events should have been deleted'

    delete_transactions_for_address(genesis_address_2)
    assert get_genesis_events() == [], 'There should be no events at this point'

    with database.conn.read_ctx() as cursor:
        genesis_tx = dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(tx_hash=GENESIS_HASH),
        )

    assert len(genesis_tx) == 0, 'Genesis transaction should have been deleted'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xcBe21204C4b9F1810363D69773b74203376681a2']])
def test_token_detection_after_decoding(
        database: DBHandler,
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that the tokens found in new IN history events are saved as detected tokens."""
    get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=deserialize_evm_tx_hash('0x21713730e79832ad0a88c9695745a95cd6e475fe69232f2aa8993ca98e6db92f'),
    )
    with database.conn.read_ctx() as cursor:
        assert database.get_tokens_for_address(
            cursor=cursor,
            address=ethereum_accounts[0],
            blockchain=SupportedBlockchain.ETHEREUM,
            token_exceptions=set(),
        )[0] == [Asset('eip155:1/erc20:0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c')]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xf4ae64c5c4fb632D0e0D77097b957941c399d26e']])
def test_eip7702_transaction(ethereum_transaction_decoder, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x42402dcf6658abaf2c47593a7ebe1264fb2f331de918239d1717a7a9d2996abf')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=tx_hash,
    )
    expected_events = [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1746615035000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0002516693954254'),
            location_label=(user_address := ethereum_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.MESSAGE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            address=user_address,
            notes='Message: hello!',
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.DELEGATE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            address=string_to_evm_address('0x775c8D470CC8d4530b8F233322480649f4FAb758'),
            notes='Execute account delegation to 0x775c8D470CC8d4530b8F233322480649f4FAb758',
            counterparty=CPT_ACCOUNT_DELEGATION,
        ),
    ]
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x22d094Fb289DD45B02490F97b015891FD9d4C145']])
def test_eip7702_revocation_transaction(ethereum_transaction_decoder, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x8419cf2c21e755a9a3e916749b8356beca49d85fb4fc31f7e5fbb7f36d21fe62')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=tx_hash,
    )
    expected_events = [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1746793655000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0001836334598192'),
            location_label=(user_address := ethereum_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.DELEGATE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            address=ZERO_ADDRESS,
            notes=f'Revoke account delegation for {user_address}',
            counterparty=CPT_ACCOUNT_DELEGATION,
        ),
    ]
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xC5d494aa0CBabD7871af0Ef122fB410Fa25c3379']])
def test_contract_deployment(ethereum_transaction_decoder, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x36d18e69806af47ea9469156917af9e0278fa315256d08a566023dce5df08c70')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_transaction_decoder.evm_inquirer,
        tx_hash=tx_hash,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1756420055000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001220261148478126'),
            location_label=(user_address := '0xC5d494aa0CBabD7871af0Ef122fB410Fa25c3379'),
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPLOY,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            address='0x3337286E850cf01B8A8B6094574f0dd6a2108B16',
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xC5d494aa0CBabD7871af0Ef122fB410Fa25c3379']])
def test_redecode_skips_customized_event_original_position(
        ethereum_inquirer: EthereumInquirer,
        database: DBHandler,
) -> None:
    """Test that redecoding a tx skips events at positions where customized events originated.

    Uses contract deployment tx which creates events at seq_indexes 0 (gas) and 1 (deploy).
    1. Decode tx -> creates events at sequence index 0 and 1
    2. Edit event at 1 to position 200 -> caches original seq_index=1
    3. Redecode tx -> should create event at 0, skip seq_index=1 (cached)
    4. Verify no duplicate at position 1
    """
    dbevents = DBHistoryEvents(database)
    get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x36d18e69806af47ea9469156917af9e0278fa315256d08a566023dce5df08c70')),  # noqa: E501
    )
    with database.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[tx_hash]),
        )
    assert len(events) == 2
    assert events[0].sequence_index == 0  # gas event
    assert events[1].sequence_index == 1  # deploy event

    events[1].sequence_index = (new_seq_index := 200)
    events[1].notes = (edited_note := 'this note was edited')
    with database.user_write() as write_cursor:
        dbevents.edit_history_event(
            write_cursor=write_cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    # 3. reset decoded status and redecode
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM evm_tx_mappings WHERE tx_id IN '
            '(SELECT identifier FROM evm_transactions WHERE tx_hash = ?)',
            (tx_hash,),
        )

    get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=tx_hash,
    )
    with database.conn.read_ctx() as cursor:
        all_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[tx_hash]),
        )
        assert len(all_events) == len(events)
        assert all_events[1].sequence_index == new_seq_index
        assert all_events[1].notes == edited_note


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_write_events_relocates_sequence_index_collision(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that events sharing a sequence index are relocated to a free index when
    written to the DB instead of being silently dropped by the unique constraint on
    (group_identifier, sequence_index) via INSERT OR IGNORE.

    Decoders allocate sequence indices via independent schemes (log-based and
    counter-based) with no global uniqueness guarantee, so the write boundary
    has to guard against collisions.
    """
    transaction = EvmTransaction(
        tx_hash=(tx_hash := make_evm_tx_hash()),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1646375440),
        block_number=14318825,
        from_address=(user_address := ethereum_accounts[0]),
        to_address=make_evm_address(),
        value=0,
        gas=171249,
        gas_price=22990000000,
        gas_used=171249,
        input_data=b'',
        nonce=0,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(write_cursor, [transaction], relevant_address=user_address)  # noqa: E501
    with database.conn.read_ctx() as cursor:
        db_id = transaction.get_or_query_db_id(cursor)

    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[EvmEvent(
            tx_ref=tx_hash,
            sequence_index=sequence_index,
            timestamp=TimestampMS(1646375440000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=notes,
        ) for sequence_index, notes in ((0, 'gas event'), (3, 'first at 3'), (3, 'second at 3'))],
        action_id=transaction.identifier,
        db_id=db_id,
    )

    with database.conn.read_ctx() as cursor:
        saved_events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[tx_hash]),
        )
    assert [(x.sequence_index, x.notes) for x in saved_events] == [
        (0, 'gas event'),
        (3, 'first at 3'),
        (4, 'second at 3'),  # relocated past the max used index instead of being dropped
    ]


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('existing_mev_reward', [False, True])
def test_reward_fallback_only_persists_after_normal_decoding(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        existing_mev_reward: bool,
) -> None:
    """Preview preserves customized events and rewards; fresh decoding persists the fallback."""
    decoder = ethereum_transaction_decoder
    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1739574323),
        block_number=21847848,
        from_address=TEST_ADDR2,
        to_address=TEST_ADDR1,
        value=2 * 10**18,
        gas=21000,
        gas_price=0,
        gas_used=21000,
        input_data=b'',
        nonce=0,
    )
    receipt = EvmTxReceipt(
        tx_hash=transaction.tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
    )
    dbevents = DBHistoryEvents(database)
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=TEST_ADDR1)
        cursor.execute(
            'INSERT INTO eth2_validators(validator_index, public_key, validator_type, '
            'ownership_proportion, activation_timestamp) VALUES(?, ?, ?, ?, ?)',
            (397160, '0xaabb', 1, '1', 0),
        )
        dbevents.add_history_event(cursor, EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(transaction.timestamp * 1000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(3),
            location_label=TEST_ADDR1,
            notes='Customized receive',
        ), mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED})
        if existing_mev_reward:
            dbevents.add_history_event(cursor, EthBlockEvent(
                validator_index=397160,
                timestamp=TimestampMS(transaction.timestamp * 1000),
                amount=FVal(1),
                fee_recipient=TEST_ADDR1,
                fee_recipient_tracked=True,
                block_number=transaction.block_number,
                is_mev_reward=True,
                extra_data={'tx_hashes': []},
            ))

    tables = (
        'history_events', 'chain_events_info', 'history_events_mappings',
        'eth_staking_events_info', 'evm_tx_mappings',
    )
    with database.conn.read_ctx() as cursor:
        before_preview = [cursor.execute(f'SELECT * FROM {table}').fetchall() for table in tables]

    with (
        patch.object(decoder, 'beacon_chain', Mock(has_api_key=Mock(return_value=False))),
        patch.object(decoder, '_get_beacon_node', return_value=Mock(
            query_block_proposer=Mock(return_value=397160),
        )),
        patch.object(decoder.evm_inquirer, '_try_indexers', return_value={
            'blockMiner': TEST_ADDR1,
            'blockReward': str(10**18),
        }),
    ):
        preview = decoder.decode_transaction_without_persistence(transaction, receipt)
        assert len(preview) == 1
        assert preview[0].amount == FVal(2)
        with database.conn.read_ctx() as cursor:
            assert [cursor.execute(f'SELECT * FROM {table}').fetchall() for table in tables] == before_preview  # noqa: E501

        write_buffer: list[tuple[list[EvmEvent], str, int]] = []
        events, _, _ = decoder._get_or_decode_transaction_events(
            transaction, receipt, ignore_cache=True, delete_customized=True,
            write_buffer=write_buffer,
        )
        assert events == preview
        assert write_buffer == []

    with database.conn.read_ctx() as cursor:
        rewards = cursor.execute(
            'SELECT amount, extra_data FROM history_events WHERE subtype=?',
            (HistoryEventSubType.MEV_REWARD.serialize(),),
        ).fetchall()
        assert len(rewards) == 1
        assert FVal(rewards[0][0]) == FVal(3)
        assert transaction.tx_hash.hex() in rewards[0][1]
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE subtype=?',
            (HistoryEventSubType.BLOCK_PRODUCTION.serialize(),),
        ).fetchone()[0] == (0 if existing_mev_reward else 1)
        assert cursor.execute(
            'SELECT COUNT(*) FROM evm_tx_mappings WHERE value=?', (TX_DECODED,),
        ).fetchone()[0] == 1

    with patch.object(decoder, '_maybe_create_produced_block_event_from_eth_receive') as fallback:
        cached_events, _, _ = decoder._get_or_decode_transaction_events(
            transaction, receipt, ignore_cache=False,
        )
        assert len(cached_events) == 1
        assert cached_events[0].tx_ref == transaction.tx_hash
        assert cached_events[0].amount == FVal(2)
        fallback.assert_not_called()


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
def test_reward_fallback_keeps_write_batch_without_validators(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Without validators a plain ETH receive leaves the batched event writes deferred."""
    decoder = ethereum_transaction_decoder
    transaction = EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1739574323),
        block_number=21847848,
        from_address=TEST_ADDR2,
        to_address=TEST_ADDR1,
        value=2 * 10**18,
        gas=21000,
        gas_price=0,
        gas_used=21000,
        input_data=b'',
        nonce=0,
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=TEST_ADDR1)

    write_buffer: list[tuple[list[EvmEvent], str, int]] = []
    with (
        patch.object(decoder, 'beacon_chain', Mock(has_api_key=Mock(return_value=False))),
        patch.object(decoder, '_get_beacon_node') as get_beacon_node,
    ):
        events, _, _ = decoder._get_or_decode_transaction_events(
            transaction,
            EvmTxReceipt(
                tx_hash=transaction.tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=0,
            ),
            ignore_cache=True,
            delete_customized=True,
            write_buffer=write_buffer,
        )

    get_beacon_node.assert_not_called()
    assert [(event.event_type, event.amount) for event in events] == [
        (HistoryEventType.RECEIVE, FVal(2)),
    ]
    assert [buffered_events for buffered_events, _, _ in write_buffer] == [events]


def test_decode_transaction_without_persistence_discards_write_buffer(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    transaction = make_ethereum_transaction()
    receipt = EvmTxReceipt(
        tx_hash=transaction.tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
    )
    expected_events = [EvmEvent(
        tx_ref=transaction.tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(0),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ZERO,
    )]
    with (
        patch.object(ethereum_transaction_decoder, 'reload_data') as reload_data,
        patch.object(
            ethereum_transaction_decoder,
            '_decode_transaction',
            return_value=(expected_events, False, None),
        ) as decode_transaction,
    ):
        assert ethereum_transaction_decoder.decode_transaction_without_persistence(
            transaction=transaction,
            tx_receipt=receipt,
        ) == expected_events
        reload_data.assert_called_once()
        decode_transaction.assert_called_once_with(
            transaction=transaction,
            tx_receipt=receipt,
            write_buffer=[],
            strict=True,
        )

        reload_data.reset_mock()
        assert ethereum_transaction_decoder.decode_transaction_without_persistence(
            transaction=transaction,
            tx_receipt=receipt,
            reload=False,
        ) == expected_events
        reload_data.assert_not_called()


@pytest.mark.parametrize('ethereum_accounts', [[
    '0x4bBa290826C253BD854121346c370a9886d1bC26',
    '0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC',
]])
def test_decoding_before_protocol_caches_are_loaded(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Decoding a plain token transfer must work before reload_data() has populated the
    protocol caches.

    The enricher rules run for every ERC20/721 transfer and are not gated on the
    address mappings, so some of them read a protocol cache container (e.g. balancer v3's
    gauges) while `cache_data` is still the empty tuple. That used to raise IndexError,
    which decode_safely turned into a user facing error per transfer log.
    """
    from_address, to_address = ethereum_accounts
    transaction = EvmTransaction(
        tx_hash=(tx_hash := make_evm_tx_hash()),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1700000000),
        block_number=18000000,
        from_address=from_address,
        to_address=(usdt_address := string_to_evm_address('0xdAC17F958D2ee523a2206206994597C13D831ec7')),  # noqa: E501
        value=0,
        gas=45000,
        gas_price=10000000000,
        gas_used=45000,
        input_data=b'',
        nonce=0,
    )
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(write_cursor, [transaction], relevant_address=None)

    receipt = EvmTxReceipt(
        tx_hash=tx_hash,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=0,
        logs=[EvmTxReceiptLog(
            log_index=0,
            data=(1000000).to_bytes(32, 'big'),
            address=usdt_address,
            topics=[
                ERC20_OR_ERC721_TRANSFER,
                bytes(12) + bytes.fromhex(from_address[2:]),
                bytes(12) + bytes.fromhex(to_address[2:]),
            ],
        )],
    )
    for decoder in ethereum_transaction_decoder.decoders.values():
        assert not isinstance(decoder, ReloadableCacheDecoderMixin) or decoder.cache_data == (), \
            'the caches must still be unloaded for this test to exercise the regression'

    events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=transaction,
        tx_receipt=receipt,
    )
    assert [(x.event_type, x.event_subtype) for x in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.FEE),
        (HistoryEventType.TRANSFER, HistoryEventSubType.NONE),
    ]
    assert consume_errors(database.msg_aggregator) == []


@pytest.mark.parametrize(('topic', 'expected_rule'), [
    (ERC20_OR_ERC721_APPROVE, '_maybe_decode_erc20_approve'),
    (ERC20_OR_ERC721_TRANSFER, '_maybe_decode_erc20_721_transfer'),
    (ERC1155_TRANSFER_SINGLE, '_maybe_decode_erc1155_transfer'),
    (ERC1155_TRANSFER_BATCH, '_maybe_decode_erc1155_transfer'),
    (bytes(32), None),
])
def test_token_rule_dispatch(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        topic: bytes,
        expected_rule: str | None,
) -> None:
    """Only the matching token rule runs before the general protocol rules."""
    tx_log = EvmTxReceiptLog(log_index=0, data=b'', address=TEST_ADDR1, topics=[topic])
    with patch(
        'rotkehlchen.chain.evm.decoding.decoder.decode_safely',
        return_value=(DEFAULT_EVM_DECODING_OUTPUT, False),
    ) as decode:
        ethereum_transaction_decoder.try_all_rules(
            token=None,
            tx_log=tx_log,
            transaction=make_ethereum_transaction(),
            decoded_events=[],
            action_items=[],
            all_logs=[tx_log],
        )

    expected = [] if expected_rule is None else [
        getattr(ethereum_transaction_decoder, expected_rule),
    ]
    assert [call.kwargs['func'] for call in decode.call_args_list] == [
        *expected, *ethereum_transaction_decoder.rules.event_rules,
    ]


def test_one_failing_enricher_does_not_hide_the_rest(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """A raising enricher rule must not stop the enrichers after it from being tried,
    the same way try_all_rules keeps going over the remaining event rules."""
    reached = []

    def raising_enricher(context: EnricherContext) -> TransferEnrichmentOutput:
        raise IndexError('boom')

    def recording_enricher(context: EnricherContext) -> TransferEnrichmentOutput:
        reached.append(context)
        return FAILED_ENRICHMENT_OUTPUT

    # EvmDecodingRules is frozen, so swap the rules in place and put them back after
    enricher_rules = ethereum_transaction_decoder.rules.token_enricher_rules
    original_rules = enricher_rules.copy()
    enricher_rules[:] = [raising_enricher, recording_enricher]
    try:
        assert ethereum_transaction_decoder._enrich_protocol_transfers(
            context=Mock(transaction=Mock(tx_hash=make_evm_tx_hash())),
        ) == FAILED_ENRICHMENT_OUTPUT
    finally:
        enricher_rules[:] = original_rules

    assert len(reached) == 1


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
def test_flush_buffered_tx_event_writes_batches_events_cache_ignored_and_mappings(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Buffered decoder flushes batch key_value_cache lookups, issue a single
    add_history_events call across the buffer, safely batch ignored_action_ids even when
    some already exist or repeat in the buffer, and mark all buffered txs decoded."""
    user_address = ethereum_accounts[0]
    txs = [
        EvmTransaction(
            tx_hash=make_evm_tx_hash(),
            chain_id=ChainID.ETHEREUM,
            timestamp=Timestamp(1700000000 + idx),
            block_number=18000000 + idx,
            from_address=user_address,
            to_address=make_evm_address(),
            value=0,
            gas=21000,
            gas_price=1,
            gas_used=21000,
            input_data=b'',
            nonce=idx,
        )
        for idx in range(5)
    ]
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(write_cursor, txs, relevant_address=user_address)
    with database.conn.read_ctx() as cursor:
        db_ids = [tx.get_or_query_db_id(cursor) for tx in txs]

    ev_tx0_keep = EvmEvent(
        tx_ref=txs[0].tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.001'),
        location_label=user_address,
    )
    ev_tx0_customized_cached = EvmEvent(
        tx_ref=txs[0].tx_hash,
        sequence_index=1,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('1'),
        location_label=user_address,
    )
    ev_tx1_keep = EvmEvent(
        tx_ref=txs[1].tx_hash,
        sequence_index=0,
        timestamp=TimestampMS(1700000001000),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.002'),
        location_label=user_address,
    )

    # Pre-seed a customized-position cache key for ev_tx0_customized_cached and an existing
    # ignored_action_id for txs[2] so the batch flush must handle both cleanly.
    cached_key = DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
        group_identifier=ev_tx0_customized_cached.group_identifier,
        sequence_index=ev_tx0_customized_cached.sequence_index,
    )
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?)',
            (cached_key, '999'),
        )
        database.add_to_ignored_action_ids(
            write_cursor=write_cursor,
            identifiers=[txs[2].identifier],
        )

    write_buffer: list[tuple[list[EvmEvent], str, int]] = []
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[ev_tx0_keep, ev_tx0_customized_cached],
        action_id=txs[0].identifier,
        db_id=db_ids[0],
        write_buffer=write_buffer,
    )
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[ev_tx1_keep],
        action_id=txs[1].identifier,
        db_id=db_ids[1],
        write_buffer=write_buffer,
    )
    # Empty-event txs: already ignored (txs[2]), brand new (txs[3]), and duplicate in buffer
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[],
        action_id=txs[2].identifier,
        db_id=db_ids[2],
        write_buffer=write_buffer,
    )
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[],
        action_id=txs[3].identifier,
        db_id=db_ids[3],
        write_buffer=write_buffer,
    )
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[],
        action_id=txs[3].identifier,
        db_id=db_ids[3],
        write_buffer=write_buffer,
    )

    with patch.object(
        ethereum_transaction_decoder.dbevents,
        'add_history_events',
        wraps=ethereum_transaction_decoder.dbevents.add_history_events,
    ) as spy_add_events:
        ethereum_transaction_decoder._flush_buffered_tx_event_writes(write_buffer)

    assert write_buffer == []
    assert spy_add_events.call_count == 1
    assert len(spy_add_events.call_args.kwargs['history']) == 2

    # Unbuffered single empty-tx write (write_buffer=None) must also work cleanly.
    ethereum_transaction_decoder._write_new_tx_events_to_the_db(
        events=[],
        action_id=txs[4].identifier,
        db_id=db_ids[4],
        write_buffer=None,
    )

    with database.conn.read_ctx() as cursor:
        saved_events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(tx_hashes=[txs[0].tx_hash, txs[1].tx_hash]),
        )
        assert {(ev.tx_ref, ev.sequence_index) for ev in saved_events} == {
            (txs[0].tx_hash, 0),
            (txs[1].tx_hash, 0),
        }

        ignored_ids = {
            row[0] for row in cursor.execute('SELECT identifier FROM ignored_actions')
        }
        assert ignored_ids == {txs[2].identifier, txs[3].identifier, txs[4].identifier}

        decoded_tx_ids = {
            row[0] for row in cursor.execute(
                'SELECT tx_id FROM evm_tx_mappings WHERE value=?',
                (TX_DECODED,),
            )
        }
        assert decoded_tx_ids == set(db_ids)


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
def test_write_tx_events_batch_bounds_lookup_statement_shapes(
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Batched decoder writes must look up ignored actions and customized-position cache keys
    using only the precomputed IN-list sizes, while still covering every key in the batch."""
    user_address = ethereum_accounts[0]
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(1700000000))
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(write_cursor, [tx], relevant_address=user_address)
    with database.conn.read_ctx() as cursor:
        db_id = tx.get_or_query_db_id(cursor)

    max_size = HISTORY_EVENT_BULK_BATCH_SIZES[0] + 45
    events = [
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=idx,
            timestamp=TimestampMS(1700000000000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ONE,
            location_label=user_address,
        )
        for idx in range(max_size)
    ]
    action_ids = [f'shape_action_{idx}' for idx in range(max_size)]
    # Keys beyond the first fixed-size batch must still be found by the tail lookups.
    customized_idx, ignored_idx = max_size - 2, max_size - 3
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES (?, ?)',
            (DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
                group_identifier=events[customized_idx].group_identifier,
                sequence_index=customized_idx,
            ), '999'),
        )
        database.add_to_ignored_action_ids(
            write_cursor=write_cursor,
            identifiers=[action_ids[ignored_idx]],
        )

    seen_sql: set[str] = set()

    class RecordingCursor:
        def __init__(self, cursor: Any) -> None:
            self._cursor = cursor

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            seen_sql.add(sql)
            return self._cursor.execute(sql, *args, **kwargs)

        def __iter__(self) -> Any:
            return iter(self._cursor)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cursor, name)

    with database.user_write() as write_cursor:
        recording_cursor: Any = RecordingCursor(write_cursor)
        for size in (*range(1, 30), max_size - 1, max_size):
            ethereum_transaction_decoder._write_tx_events_batch(
                write_cursor=recording_cursor,
                batch=[
                    (events[:size], f'{tx.identifier}_{size}', db_id),
                    *(([], action_id, db_id) for action_id in action_ids[:size]),
                ],
            )

    ignored_sqls = {s for s in seen_sql if s.startswith('SELECT identifier FROM ignored_actions')}
    cache_sqls = {s for s in seen_sql if s.startswith('SELECT name FROM key_value_cache')}
    assert len(ignored_sqls) > 0
    assert len(cache_sqls) > 0
    assert ignored_sqls <= set(IGNORED_ACTIONS_LOOKUP_SQL_BY_SIZE.values())
    assert cache_sqls <= set(KEY_VALUE_CACHE_LOOKUP_SQL_BY_SIZE.values())

    with database.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute(
            'SELECT sequence_index FROM history_events WHERE group_identifier=?',
            (events[0].group_identifier,),
        )} == set(range(max_size)) - {customized_idx}
        assert {row[0] for row in cursor.execute(
            "SELECT identifier FROM ignored_actions WHERE identifier LIKE 'shape_action_%'",
        )} == set(action_ids)


@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1, CPT_PENDLE, CPT_SUPERFLUID, CPT_VELODROME]])  # noqa: E501
def test_reloadable_decoder_guards_skip_redundant_globaldb_reads(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        optimism_transaction_decoder: OptimismTransactionDecoder,
) -> None:
    """ReloadableCacheDecoderMixin, Pendle, Superfluid, Velodrome, and BalancerV1 must skip
    redundant GlobalDB reads when already loaded and GlobalDB has not changed, while still
    reloading if GlobalDB is mutated externally."""
    globaldb = GlobalDBHandler()

    # 1. ReloadableCacheDecoderMixin (via Balancerv1CommonDecoder) + addresses_to_counterparties
    bal_v1 = next(
        d for d in ethereum_transaction_decoder.decoders.values()
        if isinstance(d, Balancerv1CommonDecoder)
    )
    pool1, pool2 = make_evm_address(), make_evm_address()
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V1_POOLS, str(ChainID.ETHEREUM.value)),
            values=[pool1],
        )
    with patch.object(
        bal_v1.evm_inquirer,
        'ensure_cache_data_is_updated',
        return_value=RemoteDataQueryStatus.NO_UPDATE,
    ):
        assert bal_v1.reload_data() is not None
        assert pool1 in bal_v1.pools

        # Second reload with NO_UPDATE & unchanged GlobalDB must skip reading DB completely
        with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
            assert bal_v1.reload_data() is None
            assert bal_v1.addresses_to_counterparties() == {pool1: bal_v1.counterparty}
            read_spy.assert_not_called()

        # External write to GlobalDB must invalidate and trigger reload even on NO_UPDATE
        with globaldb.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(CacheType.BALANCER_V1_POOLS, str(ChainID.ETHEREUM.value)),
                values=[pool2],
            )
        new_mappings = bal_v1.reload_data()
        assert new_mappings is not None
        assert pool2 in new_mappings
        assert pool2 in bal_v1.pools

    # 2. PendleCommonDecoder: fixed inverted `len(self.sy_tokens) != 0` guard
    pendle = next(
        d for d in ethereum_transaction_decoder.decoders.values()
        if isinstance(d, PendleCommonDecoder)
    )
    pendle_pool, pendle_sy = make_evm_address(), make_evm_address()
    chain_id_str = str(ChainID.ETHEREUM.serialize())
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.PENDLE_POOLS, chain_id_str),
            values=[pendle_pool],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.PENDLE_SY_TOKENS, chain_id_str),
            values=[pendle_sy],
        )
    with patch(
        'rotkehlchen.chain.evm.decoding.pendle.decoder.should_update_protocol_cache',
        return_value=False,
    ):
        assert pendle.reload_data() is not None
        assert pendle_pool in pendle.pools
        assert pendle_sy in pendle.sy_tokens
        with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
            assert pendle.reload_data() is None
            read_spy.assert_not_called()

    # 3. SuperfluidCommonDecoder early return guard
    superfluid = next(
        d for d in optimism_transaction_decoder.decoders.values()
        if isinstance(d, SuperfluidCommonDecoder)
    )
    super_token, underlying = make_evm_address(), make_evm_address()
    opt_chain_str = str(ChainID.OPTIMISM.serialize())
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.SUPERFLUID_SUPER_TOKENS, opt_chain_str),
            values=[f'{super_token},{underlying}'],
        )
    with patch(
        'rotkehlchen.chain.evm.decoding.superfluid.decoder.should_update_protocol_cache',
        return_value=False,
    ):
        assert superfluid.reload_data() is not None
        assert superfluid.supertoken_addresses[super_token] == underlying
        with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
            assert superfluid.reload_data() is None
            read_spy.assert_not_called()

    # 4. VelodromeLikeDecoder skips addresses_to_decoders() on unchanged NO_UPDATE
    velodrome = next(
        d for d in optimism_transaction_decoder.decoders.values()
        if isinstance(d, VelodromeLikeDecoder)
    )
    fee_contract = make_evm_address()
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(velodrome.gauge_fees_cache_type,),
            values=[fee_contract],
        )
    with patch.object(
        velodrome.evm_inquirer,
        'ensure_cache_data_is_updated',
        return_value=RemoteDataQueryStatus.NO_UPDATE,
    ):
        first = velodrome.reload_data()
        assert first is not None
        assert fee_contract in first
        with patch.object(globaldb.conn, 'read_ctx', wraps=globaldb.conn.read_ctx) as read_spy:
            assert velodrome.reload_data() is None
            read_spy.assert_not_called()

        # Adding a new fee contract externally triggers reload on next call
        fee_contract_2 = make_evm_address()
        with globaldb.conn.write_ctx() as write_cursor:
            globaldb_set_general_cache_values(
                write_cursor=write_cursor,
                key_parts=(velodrome.gauge_fees_cache_type,),
                values=[fee_contract_2],
            )
        reloaded = velodrome.reload_data()
        assert reloaded is not None
        assert fee_contract_2 in reloaded
