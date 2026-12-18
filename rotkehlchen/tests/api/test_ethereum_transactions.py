import os
import random
from contextlib import ExitStack
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, _patch, patch

import pytest
import requests
from requests import Response

from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.transactions import EthereumTransactions
from rotkehlchen.chain.evm.constants import GENESIS_HASH
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.monerium.constants import CPT_MONERIUM
from rotkehlchen.chain.evm.decoding.monerium.decoder import MoneriumCommonDecoder
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.transactions import RangeQueryOutcome
from rotkehlchen.chain.evm.types import EvmIndexer, string_to_evm_address
from rotkehlchen.chain.gnosis.modules.gnosis_pay.constants import CPT_GNOSIS_PAY
from rotkehlchen.concurrency import wait
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_EUR, A_MKR, A_USDT, A_WETH
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EvmEventFilterQuery,
    EvmTransactionsFilterQuery,
    HistoryEventFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.internal_tx_conflicts import INTERNAL_TX_CONFLICT_ACTION_REPULL
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.utils import notify_reauthentication_required
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_GNOSIS,
)
from rotkehlchen.premium.premium import GNOSIS_PAY_CAPABILITY, MONERIUM_CAPABILITY
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.checks import assert_serialized_lists_equal
from rotkehlchen.tests.utils.constants import (
    GRAPH_QUERY_CRED,
    TEST_PREMIUM_HISTORY_EVENTS_LIMIT,
    TXHASH_HEX_TO_BYTES,
)
from rotkehlchen.tests.utils.ethereum import (
    TEST_ADDR1,
    TEST_ADDR2,
    get_decoded_events_of_transaction,
    setup_ethereum_transactions_test,
    txreceipt_to_data,
)
from rotkehlchen.tests.utils.factories import (
    generate_events_response,
    make_eth_withdrawal_and_block_events,
    make_ethereum_event,
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.tests.utils.mock import MockResponse, mock_evm_chains_with_transactions
from rotkehlchen.types import (
    EVM_TX_RANGE_TYPES,
    ApiKey,
    ChainID,
    ChecksumEvmAddress,
    EvmInternalTransaction,
    EvmTransaction,
    ExternalService,
    ExternalServiceApiCredentials,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.etherscan import Etherscan
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


EXPECTED_AFB7_TXS = [
    EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0x13684203a4bf07aaed0112983cb380db6004acac772af2a5d46cb2a28245fbad'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1439984408),
        block_number=111083,
        from_address=string_to_evm_address('0xC47Aaa860008be6f65B58c6C6E02a84e666EfE31'),
        to_address=string_to_evm_address('0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7'),
        value=37451082560000003241,
        gas=90000,
        gas_price=58471444665,
        gas_used=21000,
        input_data=b'',
        nonce=100,
    ), EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0xe58af420fd8430c061303e4c5bd2668fafbc0fd41078fa6aa01d7781c1dadc7a'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1461221228),
        block_number=1375816,
        from_address=string_to_evm_address('0x9e6316f44BaEeeE5d41A1070516cc5fA47BAF227'),
        to_address=string_to_evm_address('0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7'),
        value=389359660000000000,
        gas=250000,
        gas_price=20000000000,
        gas_used=21000,
        input_data=b'',
        nonce=326,
    ), EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0x0ae8b470b4a69c7f6905b9ec09f50c8772821080d11ba0acc83ac23a7ccb4ad8'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1461399856),
        block_number=1388248,
        from_address=string_to_evm_address('0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7'),
        to_address=string_to_evm_address('0x2910543Af39abA0Cd09dBb2D50200b3E800A63D2'),
        value=37840020860000003241,
        gas=21068,
        gas_price=20000000000,
        gas_used=21068,
        input_data=b'\x01',
        nonce=0,
    ), EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0x2f6f167e32e9cb1bef40b92e831c3f1d1cd0348bb72dcc723bde94f51944ebd6'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1494458609),
        block_number=3685519,
        from_address=string_to_evm_address('0x4aD11d04CCd80A83d48096478b73D1E8e0ed49D6'),
        to_address=string_to_evm_address('0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7'),
        value=6000000000000000000,
        gas=21000,
        gas_price=21000000000,
        gas_used=21000,
        input_data=b'',
        nonce=1,
    ), EvmTransaction(
        tx_hash=deserialize_evm_tx_hash('0x5d81f937ad37349f89dc6e9926988855bb6c6e1e00c683ee3b7cb7d7b09b5567'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(1494458861),
        block_number=3685532,
        from_address=string_to_evm_address('0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7'),
        to_address=string_to_evm_address('0xFa52274DD61E1643d2205169732f29114BC240b3'),
        value=5999300000000000000,
        gas=35000,
        gas_price=20000000000,
        gas_used=30981,
        input_data=b'\xf7eAv',
        nonce=1,
    )]

EXPECTED_4193_TXS = [EvmTransaction(
    tx_hash=deserialize_evm_tx_hash('0x2964f3a91408337b05aeb8f8f670f4107999be05376e630742404664c96a5c31'),
    chain_id=ChainID.ETHEREUM,
    timestamp=Timestamp(1439979000),
    block_number=110763,
    from_address=string_to_evm_address('0x976349705b839e2F5719387Fb27D2519d519da03'),
    to_address=string_to_evm_address('0x4193122032b38236825BBa166F42e54fc3F4A1EE'),
    value=100000000000000000,
    gas=90000,
    gas_price=57080649960,
    gas_used=21000,
    input_data=b'',
    nonce=30,
), EvmTransaction(
    tx_hash=deserialize_evm_tx_hash('0xb99a6e0b40f38c4887617bc1df560fde1d0456b712cb2bb1b52fdb8880d3cd74'),
    chain_id=ChainID.ETHEREUM,
    timestamp=Timestamp(1439984825),
    block_number=111111,
    from_address=string_to_evm_address('0x4193122032b38236825BBa166F42e54fc3F4A1EE'),
    to_address=string_to_evm_address('0x1177848589133f5C4E69EdFcb18bBCd9cACE72D1'),
    value=20000000000000000,
    gas=90000,
    gas_price=59819612547,
    gas_used=21000,
    input_data=b'',
    nonce=0,
), EvmTransaction(
    tx_hash=deserialize_evm_tx_hash('0xfadf1f12281ee2c0311055848b4ffc0046ac80afae4a9d3640b5f57bb8a7795a'),
    chain_id=ChainID.ETHEREUM,
    timestamp=Timestamp(1507291254),
    block_number=4341870,
    from_address=string_to_evm_address('0x4193122032b38236825BBa166F42e54fc3F4A1EE'),
    to_address=string_to_evm_address('0x2B06E2ea21e184589853225888C93b9b8e0642f6'),
    value=78722788136513000,
    gas=21000,
    gas_price=1000000000,
    gas_used=21000,
    input_data=b'',
    nonce=1,
)]


def assert_txlists_equal(l1: list[EvmTransaction], l2: list[EvmTransaction]) -> None:
    l1.sort(key=lambda x: x.timestamp)
    l2.sort(key=lambda x: x.timestamp)

    for idx, tx1 in enumerate(l1):
        for attr_name in EvmTransaction.__annotations__:
            if attr_name == 'db_id':
                continue

            assert getattr(tx1, attr_name) == getattr(l2[idx], attr_name)


def query_events(
        server: APIServer,
        json: dict[str, Any],
        expected_num_with_grouping: int,
        expected_totals_with_grouping: int,
        entries_limit: int = TEST_PREMIUM_HISTORY_EVENTS_LIMIT,
) -> list[dict[str, Any]]:
    """Query history events as frontend would have, with grouped identifiers

    First query all events with grouping enabled. Then if any events have more,
    take those events and ask for the extras. Return the full set.
    """
    extra_json = json.copy() | {'aggregate_by_group_ids': True}
    response = requests.post(
        api_url_for(server, 'historyeventresource'),
        json=extra_json,
    )
    result = assert_proper_sync_response_with_result(response)
    entries = result['entries']
    assert result['entries_limit'] == entries_limit
    assert result['entries_found'] == expected_num_with_grouping
    assert result['entries_total'] == expected_totals_with_grouping
    assert len(entries) == expected_num_with_grouping

    augmented_entries = []
    for entry in entries:
        if entry['grouped_events_num'] != 1:
            extra_json = json.copy() | {'group_identifiers': [entry['entry']['group_identifier']]}
            response = requests.post(
                api_url_for(server, 'historyeventresource'),
                json=extra_json,
            )
            result = assert_proper_sync_response_with_result(response)
            augmented_entries.extend(result['entries'])
        else:
            entry.pop('grouped_events_num')
            augmented_entries.append(entry)

    return remove_added_event_fields(augmented_entries)


def assert_force_redecode_txns_works(api_server: APIServer) -> None:
    rotki = api_server.rest_api.rotkehlchen
    get_eth_txns_patch = patch.object(
        rotki.chains_aggregator.ethereum.transactions_decoder.transactions,
        'get_or_create_transaction',
        wraps=rotki.chains_aggregator.ethereum.transactions_decoder.transactions.get_or_create_transaction,
    )
    get_or_decode_txn_events_patch = patch.object(
        rotki.chains_aggregator.ethereum.transactions_decoder,
        '_get_or_decode_transaction_events',
        wraps=rotki.chains_aggregator.ethereum.transactions_decoder._get_or_decode_transaction_events,
    )
    with ExitStack() as stack:
        function_call_counters: list = []
        function_call_counters.extend((
            stack.enter_context(get_or_decode_txn_events_patch),
            stack.enter_context(get_eth_txns_patch)),
        )

        response = requests.post(
            api_url_for(
                api_server,
                'transactionsdecodingresource',
            ), json={
                'async_query': False,
                'ignore_cache': True,
                'chain': 'eth',
            },
        )
        assert_proper_response(response)
        for fn in function_call_counters:
            assert fn.call_count == 14


def _write_transactions_to_db(
        db: DBHandler,
        transactions: list[EvmTransaction],
        extra_transactions: list[EvmTransaction],
        ethereum_accounts: list[ChecksumEvmAddress],
        start_ts: Timestamp,
        end_ts: Timestamp,
) -> None:
    """Common function to replicate writing transactions in the DB for tests in this file"""
    with db.user_write() as cursor:
        dbevmtx = DBEvmTx(db)
        dbevmtx.add_transactions(cursor, transactions, relevant_address=ethereum_accounts[0])
        dbevmtx.add_transactions(cursor, extra_transactions, relevant_address=ethereum_accounts[1])
        # Also make sure to update query ranges so as not to query etherscan at all
        for address in ethereum_accounts:
            for prefix in (SupportedBlockchain.ETHEREUM.to_range_prefix(x) for x in EVM_TX_RANGE_TYPES):  # noqa: E501
                DBQueryRanges(db).update_used_query_range(
                    write_cursor=cursor,
                    location_string=f'{prefix}_{address}',
                    queried_ranges=[(start_ts, end_ts)],
                )


def _prepare_repull_test_transaction(db: DBHandler) -> tuple[DBEvmTx, EvmTransaction]:
    """Insert a tx, receipt, and one internal tx used by repull regression tests."""
    dbevmtx = DBEvmTx(db)
    transaction = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    with db.user_write() as write_cursor:
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=transaction.from_address,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data=txreceipt_to_data(EvmTxReceipt(
                tx_hash=transaction.tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=2,
                logs=[],
            )),
        )
        dbevmtx.add_evm_internal_transactions(
            write_cursor=write_cursor,
            transactions=[EvmInternalTransaction(
                parent_tx_hash=transaction.tx_hash,
                chain_id=ChainID.ETHEREUM,
                trace_id=0,
                from_address=transaction.from_address,
                to_address=transaction.to_address,
                value=1,
                gas=21000,
                gas_used=21000,
            )],
            relevant_address=None,
        )

    return dbevmtx, transaction


def remove_added_event_fields(returned_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """removes any fields added to events during serialization"""
    for event in returned_events:
        event.pop('missing_accounting_rule', None)
    return returned_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.freeze_time('2024-02-07 23:00:00 GMT')
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[
    '0xaFB7ed3beBE50E0b62Fa862FAba93e7A46e59cA7',
    '0x4193122032b38236825BBa166F42e54fc3F4A1EE',
]])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [FVal(1.5)])
def test_query_transactions(rotkehlchen_api_server: APIServer) -> None:
    """Test that querying the ethereum transactions endpoint works as expected.
    Also tests that requesting for transaction decoding works.

    This test uses real data.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # Check that we get all transactions
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ), json={'async_query': True},
    )
    task_id = assert_ok_async_response(response)
    outcome = wait_for_async_task(rotkehlchen_api_server, task_id)
    assert outcome['message'] == ''
    assert outcome['result'] is True

    dbevmtx = DBEvmTx(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())

    assert_txlists_equal(transactions[0:8], EXPECTED_AFB7_TXS + EXPECTED_4193_TXS)

    hashes = [str(EXPECTED_AFB7_TXS[0].tx_hash), str(EXPECTED_4193_TXS[0].tx_hash)]
    with (patch_safe_check := patch(
        'rotkehlchen.chain.evm.node_inquirer.EvmNodeInquirer.is_safe_proxy_or_eoa',
        return_value=False,
    )):
        task_ids = []
        for tx_hash in hashes:
            response = requests.put(
                api_url_for(
                    rotkehlchen_api_server,
                    'transactionsdecodingresource',
                ), json={
                    'async_query': True,
                    'chain': 'eth',
                    'tx_refs': [tx_hash],
                },
            )

            task_ids.append(assert_ok_async_response(response))

        for task_id in task_ids:
            outcome = wait_for_async_task(rotkehlchen_api_server, task_id)
            assert outcome['message'] == ''
            assert outcome['result'] is True

    dbevmtx = DBEvmTx(rotki.data.db)
    dbevents = DBHistoryEvents(rotki.data.db)
    event_ids = set()
    with rotki.data.db.conn.read_ctx() as cursor:
        for tx_hash_hex in hashes:
            receipt = dbevmtx.get_receipt(cursor, deserialize_evm_tx_hash(hexstring_to_bytes(tx_hash_hex)), ChainID.ETHEREUM)  # noqa: E501
            assert isinstance(receipt, EvmTxReceipt) and receipt.tx_hash == hexstring_to_bytes(tx_hash_hex)  # noqa: E501
            events = dbevents.get_history_events_internal(  # for this function we don't limit. We only limit txs.  # noqa: E501
                cursor=cursor,
                filter_query=EvmEventFilterQuery.make(
                    tx_hashes=[TXHASH_HEX_TO_BYTES[tx_hash_hex]],
                ),
            )
            event_ids.add(events[0].identifier)
            assert len(events) == 1

    with patch_safe_check:
        assert_force_redecode_txns_works(rotkehlchen_api_server)


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_request_transaction_decoding_errors(rotkehlchen_api_server: APIServer) -> None:
    """Test that the request transaction decoding endpoint handles input errors"""
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={
            'async_query': False,
            'chain': 'eth',
            'tx_refs': [1],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='"tx_refs": {"0": ["Not a valid string."]}',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={
            'async_query': False,
            'chain': 'eth',
            'tx_refs': ['dasd'],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Could not turn transaction hash dasd to bytes',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={
            'async_query': False,
            'chain': 'eth',
            'tx_refs': ['0x34af01'],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='EVM transaction hashes should be 32 bytes in length',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    nonexisting_hash = '0x1c4f300f4d9e6436825ed0dc85716df4648a64a29570280c6e6261acf041aa41'
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={
            'async_query': False,
            'chain': 'eth',
            'tx_refs': [nonexisting_hash],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg=f'Transaction {nonexisting_hash} was not found on ethereum',
        status_code=HTTPStatus.CONFLICT,
    )


@pytest.mark.skipif(
    'CI' in os.environ,
    reason='SLOW TEST -- run locally from time to time',
)
@pytest.mark.parametrize('ethereum_accounts', [['0xe62193Bc1c340EF2205C0Bd71691Fad5e5072253']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_query_over_10k_transactions(rotkehlchen_api_server: APIServer) -> None:
    """Test that querying for an address with over 10k transactions works

    This test uses real etherscan queries and an address that we found that has > 10k transactions.

    Etherscan has a limit for 1k transactions per query and we need to make
    sure that we properly pull all data by using pagination
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    original_get = requests.get

    def mock_some_etherscan_queries(etherscan: Etherscan) -> _patch:
        """Just hit etherscan for the actual transactions and mock all else.
        This test just needs to see that pagination works on the tx endpoint
        """
        def mocked_request_dict(url: str, *_args: Any, **_kwargs: Any) -> Response | MockResponse:
            params = _kwargs.get('params')
            if params is None and _args and isinstance(_args[0], dict):
                params = _args[0]
            if params is not None:
                action = params.get('action')
                if action in {'txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx'}:
                    payload = '{"status":"1","message":"OK","result":[]}'
                    return MockResponse(200, payload)
                if action in {'getblocknobytime', 'txlist', 'eth_getBlockByNumber'}:
                    return original_get(url, *_args, **_kwargs)
                raise AssertionError(
                    f'Unexpected etherscan query {params} at test mock',
                )

            if any(f'={x}&' in url for x in ('txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx')):  # noqa: E501
                # don't return any internal or token transactions
                payload = '{"status":"1","message":"OK","result":[]}'
            elif (
                '=getblocknobytime&' in url or
                '=txlist&' in url or
                '=eth_getBlockByNumber&' in url
            ):
                # we don't really care about this in this test so return original
                return original_get(url, *_args, **_kwargs)
            else:
                raise AssertionError(f'Unexpected etherscan query {url} at test mock')
            return MockResponse(200, payload)

        return patch.object(etherscan.session, 'get', wraps=mocked_request_dict)

    expected_at_least = 16097  # 30/08/2020
    with mock_some_etherscan_queries(rotki.chains_aggregator.ethereum.node_inquirer.etherscan):
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'blockchaintransactionsresource',
            ),
        )

    result = assert_proper_sync_response_with_result(response)
    if result is True:
        return
    assert len(result['entries']) >= expected_at_least
    assert result['entries_found'] >= expected_at_least
    assert result['entries_limit'] == -1

    # Also check some entries in the list that we know of to see that they exist
    rresult = [x['entry'] for x in result['entries'][::-1]]

    assert rresult[1]['tx_hash'] == '0xec72748b8b784380ff6fcca9b897d649a0992eaa63b6c025ecbec885f64d2ac9'  # noqa: E501
    assert rresult[1]['nonce'] == 0
    assert rresult[11201]['tx_hash'] == '0x118edf91d6d47fcc6bc9c7ceefe2ee2344e0ff3b5a1805a804fa9c9448efb746'  # noqa: E501
    assert rresult[11201]['nonce'] == 11198
    assert rresult[16172]['tx_hash'] == '0x92baec6dbf3351a1aea2371453bfcb5af898ffc8172fcf9577ca2e5335df4c71'  # noqa: E501
    assert rresult[16172]['nonce'] == 16169


@pytest.mark.vcr(filter_query_parameters=['apikey'], allow_playback_repeats=True)
@pytest.mark.freeze_time('2024-02-07 23:00:00 GMT')
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[  # just 2 random addresses
    '0x21c4E3dDf1b6EcbC32C883dbe2e360fCb5848689',
    '0xf2C7D395Ac78FB6868aB449B64969B3500938A4d',
]])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_query_transactions_removed_address(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Make sure that if an address is removed so are the transactions from the DB.
    Also assure that a transaction is not deleted so long as it touches a tracked
    address, even if one of the touched address is removed.
    """
    start_ts = Timestamp(0)
    end_ts = Timestamp(1598453214)
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    transactions = [EvmTransaction(
        tx_hash=deserialize_evm_tx_hash(b'1'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=ethereum_accounts[0],
        to_address=make_evm_address(),
        value=1,
        gas=1,
        gas_price=1,
        gas_used=1,
        input_data=b'',
        nonce=0,
    ), EvmTransaction(
        tx_hash=deserialize_evm_tx_hash(b'2'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=ethereum_accounts[0],
        to_address=make_evm_address(),
        value=1,
        gas=1,
        gas_price=1,
        gas_used=1,
        input_data=b'',
        nonce=1,
    ), EvmTransaction(  # should remain after deleting account[0]
        tx_hash=deserialize_evm_tx_hash(b'3'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=make_evm_address(),
        to_address=ethereum_accounts[1],
        value=1,
        gas=1,
        gas_price=1,
        gas_used=1,
        input_data=b'',
        nonce=55,
    ), EvmTransaction(  # should remain after deleting account[0]
        tx_hash=deserialize_evm_tx_hash(b'4'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=ethereum_accounts[1],
        to_address=ethereum_accounts[0],
        value=1,
        gas=1,
        gas_price=1,
        gas_used=1,
        input_data=b'',
        nonce=0,
    ), EvmTransaction(  # should remain after deleting account[0]
        tx_hash=deserialize_evm_tx_hash(b'5'),
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=0,
        from_address=ethereum_accounts[0],
        to_address=ethereum_accounts[1],
        value=1,
        gas=1,
        gas_price=1,
        gas_used=1,
        input_data=b'',
        nonce=0,
    )]

    _write_transactions_to_db(db=db, transactions=transactions[0:2] + transactions[3:], extra_transactions=transactions[2:], ethereum_accounts=ethereum_accounts, start_ts=start_ts, end_ts=end_ts)  # noqa: E501

    # Now remove the first account
    response = requests.delete(api_url_for(
        rotkehlchen_api_server,
        'blockchainsaccountsresource',
        blockchain='ETH',
    ), json={'accounts': [ethereum_accounts[0]]})
    assert_proper_sync_response_with_result(response)

    # Check that only the 3 remaining transactions from the other account are returned
    dbevmtx = DBEvmTx(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())
    assert len(transactions) == 3


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_transaction_same_hash_same_nonce_two_tracked_accounts(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Make sure that if we track two addresses and they send one transaction
    to each other it's not counted as duplicate in the DB but is returned
    every time by both addresses"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    def mock_etherscan_transaction_response(
            etherscan: Etherscan,
            eth_accounts: list[ChecksumEvmAddress],
    ) -> _patch:
        def mocked_request_dict(url: str, params: dict[str, str], *_args: Any, **_kwargs: Any) -> MockResponse:  # noqa: E501

            addr1_tx = f"""{{"blockNumber":"1","timeStamp":"1","hash":"0x9c81f44c29ff0226f835cd0a8a2f2a7eca6db52a711f8211b566fd15d3e0e8d4","nonce":"0","blockHash":"0xd3cabad6adab0b52ea632c386ea19403680571e682c62cb589b5abcd76de2159","transactionIndex":"0","from":"{eth_accounts[0]}","to":"{eth_accounts[1]}","value":"1","gas":"2000000","gasPrice":"10000000000000","isError":"0","txreceipt_status":"","input":"0x","contractAddress":"","cumulativeGasUsed":"1436963","gasUsed":"1436963","confirmations":"1"}}"""  # noqa: E501
            addr2_txs = f"""{addr1_tx}, {{"blockNumber":"2","timeStamp":"2","hash":"0x1c81f54c29ff0226f835cd0a2a2f2a7eca6db52a711f8211b566fd15d3e0e8d4","nonce":"1","blockHash":"0xd1cabad2adab0b56ea632c386ea19403680571e682c62cb589b5abcd76de2159","transactionIndex":"0","from":"{eth_accounts[1]}","to":"{make_evm_address()}","value":"1","gas":"2000000","gasPrice":"10000000000000","isError":"0","txreceipt_status":"","input":"0x","contractAddress":"","cumulativeGasUsed":"1436963","gasUsed":"1436963","confirmations":"1"}}"""  # noqa: E501
            if (action := params.get('action')) in ('txlistinternal', 'tokentx', 'tokennfttx', 'token1155tx'):  # noqa: E501
                # don't return any internal or token transactions
                payload = '{"status":"1","message":"OK","result":[]}'
            elif action == 'txlist':
                if (address := params.get('address')) == eth_accounts[0]:
                    tx_str = addr1_tx
                elif address == eth_accounts[1]:
                    tx_str = addr2_txs
                else:
                    raise AssertionError(
                        'Requested etherscan transactions for unknown address in tests',
                    )
                payload = f'{{"status":"1","message":"OK","result":[{tx_str}]}}'
            elif action == 'getblocknobytime':
                # we don't really care about this so just return whatever
                payload = '{"status":"1","message":"OK","result": "1"}'
            else:
                raise AssertionError('Got in unexpected section during test')

            return MockResponse(200, payload)

        return patch.object(etherscan.session, 'get', wraps=mocked_request_dict)

    with mock_etherscan_transaction_response(rotki.chains_aggregator.ethereum.node_inquirer.etherscan, ethereum_accounts):  # noqa: E501
        # Check that we get transaction both when we query all accounts and each one individually
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'blockchaintransactionsresource',
            ),
        )
        assert_simple_ok_response(response)
        dbevmtx = DBEvmTx(rotki.data.db)
        with rotki.data.db.conn.read_ctx() as cursor:
            transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())

        assert len(transactions) == 2


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.freeze_time('2022-01-21 22:19:26 GMT')
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0x6e15887E2CEC81434C16D587709f64603b39b545']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_query_transactions_check_decoded_events(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that transactions and associated events can be queried via their respective endpoints.

    Also test that if an event is edited or added to a transaction that transaction and
    event are not purged when the ethereum transactions are purged. And if transactions
    are requeried the edited events are there.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    start_ts = Timestamp(0)
    end_ts = Timestamp(1642803566)  # time of test writing
    dbevents = DBHistoryEvents(rotki.data.db)

    def query_transactions(rotki: Rotkehlchen) -> None:
        rotki.chains_aggregator.ethereum.transactions.single_address_query_transactions(
            address=ethereum_accounts[0],
            start_ts=start_ts,
            end_ts=end_ts,
        )
        assert rotki.task_manager is not None
        with mock_evm_chains_with_transactions():
            rotki.task_manager._maybe_schedule_evm_txreceipts()
            wait(rotki.task_supervisor.tasks)
            rotki.task_manager._maybe_decode_transactions()
            wait(rotki.task_supervisor.tasks)
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={'from_timestamp': start_ts, 'to_timestamp': end_ts},
        )
        assert_simple_ok_response(response)

    query_transactions(rotki)
    dbevmtx = DBEvmTx(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())

    assert len(transactions) == 4

    returned_events = query_events(rotkehlchen_api_server, json={'location': 'ethereum'}, expected_num_with_grouping=4, expected_totals_with_grouping=4)  # noqa: E501
    tx1_events: list[dict] = [{
        'entry': {
            'identifier': 5,
            'entry_type': 'evm event',
            'asset': 'ETH',
            'amount': '0.00863351371344',
            'counterparty': CPT_GAS,
            'address': None,
            'group_identifier': '10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',  # noqa: E501
            'event_subtype': 'fee',
            'event_type': 'spend',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Burn 0.00863351371344 ETH for gas',
            'sequence_index': 0,
            'timestamp': 1642802807000,
            'tx_ref': '0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }, {
        'entry': {
            'identifier': 6,
            'entry_type': 'evm event',
            'asset': 'ETH',
            'amount': '0.096809163374771208',
            'counterparty': None,
            'address': '0xA090e606E30bD747d4E6245a1517EbE430F0057e',
            'group_identifier': '10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',  # noqa: E501
            'event_subtype': 'none',
            'event_type': 'spend',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Send 0.096809163374771208 ETH to 0xA090e606E30bD747d4E6245a1517EbE430F0057e',  # noqa: E501
            'sequence_index': 1,
            'timestamp': 1642802807000,
            'tx_ref': '0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }]
    assert returned_events[:2] == tx1_events
    tx2_events: list[dict] = [{
        'entry': {
            'identifier': 3,
            'entry_type': 'evm event',
            'asset': 'ETH',
            'address': None,
            'amount': '0.017690836625228792',
            'counterparty': CPT_GAS,
            'group_identifier': '10x38ed9c2d4f0855f2d88823d502f8794b993d28741da48724b7dfb559de520602',  # noqa: E501
            'event_subtype': 'fee',
            'event_type': 'spend',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Burn 0.017690836625228792 ETH for gas',
            'sequence_index': 0,
            'timestamp': 1642802735000,
            'tx_ref': '0x38ed9c2d4f0855f2d88823d502f8794b993d28741da48724b7dfb559de520602',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }, {
        'entry': {
            'identifier': 4,
            'entry_type': 'evm event',
            'asset': A_USDT.identifier,
            'address': '0xb5d85CBf7cB3EE0D56b3bB207D5Fc4B82f43F511',
            'amount': '1166',
            'counterparty': None,
            'group_identifier': '10x38ed9c2d4f0855f2d88823d502f8794b993d28741da48724b7dfb559de520602',  # noqa: E501
            'event_subtype': 'none',
            'event_type': 'spend',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Send 1166 USDT from 0x6e15887E2CEC81434C16D587709f64603b39b545 to 0xb5d85CBf7cB3EE0D56b3bB207D5Fc4B82f43F511',  # noqa: E501
            'sequence_index': 308,
            'timestamp': 1642802735000,
            'tx_ref': '0x38ed9c2d4f0855f2d88823d502f8794b993d28741da48724b7dfb559de520602',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }]
    assert returned_events[2:4] == tx2_events
    tx3_events: list[dict] = [{
        'entry': {
            'identifier': 2,
            'entry_type': 'evm event',
            'asset': 'ETH',
            'address': '0xeB2629a2734e272Bcc07BDA959863f316F4bD4Cf',
            'amount': '0.125',
            'counterparty': None,
            'group_identifier': '10x6c27ea39e5046646aaf24e1bb451caf466058278685102d89979197fdb89d007',  # noqa: E501
            'event_subtype': 'none',
            'event_type': 'receive',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Receive 0.125 ETH from 0xeB2629a2734e272Bcc07BDA959863f316F4bD4Cf',
            'sequence_index': 0,
            'timestamp': 1642802651000,
            'tx_ref': '0x6c27ea39e5046646aaf24e1bb451caf466058278685102d89979197fdb89d007',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }]
    assert returned_events[4:5] == tx3_events
    tx4_events: list[dict] = [{
        'entry': {
            'identifier': 1,
            'entry_type': 'evm event',
            'asset': A_USDT.identifier,
            'address': '0xE21c192cD270286DBBb0fBa10a8B8D9957d431E5',
            'amount': '1166',
            'counterparty': None,
            'group_identifier': '10xccb6a445e136492b242d1c2c0221dc4afd4447c96601e88c156ec4d52e993b8f',  # noqa: E501
            'event_subtype': 'none',
            'event_type': 'receive',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'auto_notes': 'Receive 1166 USDT from 0xE21c192cD270286DBBb0fBa10a8B8D9957d431E5 to 0x6e15887E2CEC81434C16D587709f64603b39b545',  # noqa: E501
            'sequence_index': 385,
            'timestamp': 1642802286000,
            'tx_ref': '0xccb6a445e136492b242d1c2c0221dc4afd4447c96601e88c156ec4d52e993b8f',
            'extra_data': None,
        },
        'event_accounting_rule_status': 'not processed',
    }]
    assert returned_events[5:6] == tx4_events

    # Now let's edit 1 event and add another one
    event = tx2_events[1]['entry']
    event['asset'] = A_DAI.identifier
    event['amount'] = '2500'
    event['event_type'] = 'spend'
    event['event_subtype'] = 'payback debt'
    event['user_notes'] = 'Edited event'
    event.pop('auto_notes')  # no longer a plain transfer, so nothing is generated for it
    tx2_events[1]['states'] = [HistoryMappingState.CUSTOMIZED.serialize()]
    response = requests.patch(
        api_url_for(rotkehlchen_api_server, 'historyeventresource'),
        json={key: value for key, value in event.items() if key != 'group_identifier'},
    )
    assert_simple_ok_response(response)

    tx4_events.insert(0, {
        'entry': {
            'entry_type': 'evm event',
            'asset': 'ETH',
            'address': '0xE21c192cD270286DBBb0fBa10a8B8D9957d431E5',
            'amount': '1',
            'counterparty': CPT_CURVE,
            'group_identifier': '10xccb6a445e136492b242d1c2c0221dc4afd4447c96601e88c156ec4d52e993b8f',  # noqa: E501
            'event_subtype': 'deposit asset',
            'event_type': 'deposit',
            'location': 'ethereum',
            'location_label': '0x6e15887E2CEC81434C16D587709f64603b39b545',
            'user_notes': 'Some kind of deposit',
            'sequence_index': 1,
            'timestamp': 1642802286000,
            'tx_ref': '0xccb6a445e136492b242d1c2c0221dc4afd4447c96601e88c156ec4d52e993b8f',
            'extra_data': None,
        },
        'states': [HistoryMappingState.CUSTOMIZED.serialize()],
        'event_accounting_rule_status': 'not processed',
    })
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'historyeventresource'),
        json={key: value for key, value in tx4_events[0]['entry'].items() if key != 'group_identifier'},  # noqa: E501
    )
    result = assert_proper_sync_response_with_result(response)
    tx4_events[0]['entry']['identifier'] = result['identifier']

    # Also add a cache entry for a transaction
    with rotki.data.db.user_write() as write_cursor:
        random_receiver_in_cache = make_evm_address()
        random_user_address = make_evm_address()
        rotki.data.db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.EXTRA_INTERNAL_TX,
            value=random_user_address,
            chain_id=1,
            tx_hash='0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',
            receiver=random_receiver_in_cache,
        )
        assert rotki.data.db.get_dynamic_cache(  # ensure it's properly set
            cursor=write_cursor,
            name=DBCacheDynamic.EXTRA_INTERNAL_TX,
            chain_id=1,
            tx_hash='0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',
            receiver=random_receiver_in_cache,
        ) == random_user_address

    # Now let's check DB tables to see they will get modified at purging
    with rotki.data.db.conn.read_ctx() as cursor:
        for name, count in (
                ('evm_transactions', 4), ('evm_internal_transactions', 0),
                ('evmtx_receipts', 4), ('evmtx_receipt_log_topics', 6),
                ('evmtx_address_mappings', 4), ('evm_tx_mappings', 4),
                ('history_events_mappings', 2),
        ):
            assert cursor.execute(f'SELECT COUNT(*) from {name}').fetchone()[0] == count

    # Now purge all transactions of this address and see data is deleted BUT that
    # the edited/added event and all it's tied to is not
    dbevmtx = DBEvmTx(rotki.data.db)
    with rotki.data.db.user_write() as write_cursor:
        dbevmtx.delete_transactions(write_cursor, ethereum_accounts[0], SupportedBlockchain.ETHEREUM)  # noqa: E501

    with rotki.data.db.conn.read_ctx() as cursor:
        for name, count in (
                ('evm_transactions', 2), ('evm_internal_transactions', 0),
                ('evmtx_receipts', 2), ('evmtx_receipt_log_topics', 6),
                ('evmtx_address_mappings', 2), ('evm_tx_mappings', 0),
                ('history_events_mappings', 2),
        ):
            assert cursor.execute(f'SELECT COUNT(*) from {name}').fetchone()[0] == count
        customized_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(),
        )

        # Check if related cache is removed
        assert rotki.data.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.EXTRA_INTERNAL_TX,
            chain_id=1,
            tx_hash='0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f',
            receiver=random_receiver_in_cache,
        ) is None

    assert customized_events[0].serialize() == tx4_events[0]['entry']
    assert customized_events[1].serialize() == tx2_events[1]['entry']
    # requery all transactions and events. Assert they are the same (different event id though)
    query_transactions(rotki)
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())

    assert len(transactions) == 4
    returned_events = query_events(rotkehlchen_api_server, json={'location': 'ethereum'}, expected_num_with_grouping=4, expected_totals_with_grouping=4)  # noqa: E501

    assert len(returned_events) == 7
    assert_serialized_lists_equal(returned_events[0:2], tx1_events, ignore_keys=['identifier'])
    assert_serialized_lists_equal(remove_added_event_fields(returned_events[2:4]), tx2_events, ignore_keys=['identifier'])  # noqa: E501
    assert_serialized_lists_equal(returned_events[4:5], tx3_events, ignore_keys=['identifier'])
    assert_serialized_lists_equal(returned_events[5:7], tx4_events, ignore_keys=['identifier'])

    # explicitly delete the customized (added/edited) transactions
    dbevents.delete_history_events_by_identifier([x.identifier for x in customized_events if x.identifier is not None])  # noqa: E501

    with rotki.data.db.user_write() as write_cursor:
        # and now purge all transactions again and see everything is deleted
        dbevmtx.delete_transactions(write_cursor, ethereum_accounts[0], SupportedBlockchain.ETHEREUM)  # noqa: E501

    with rotki.data.db.conn.read_ctx() as cursor:
        for name in (
                'evm_transactions', 'evm_internal_transactions',
                'evmtx_receipts', 'evmtx_receipt_log_topics',
                'evmtx_address_mappings', 'evm_tx_mappings',
                'history_events_mappings',
        ):
            assert cursor.execute(f'SELECT COUNT(*) from {name}').fetchone()[0] == 0
        assert dbevents.get_history_events(cursor, EvmEventFilterQuery.make(), True) == []


@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
@patch.object(EthereumTransactions, '_get_transactions_for_range', lambda *args, **kargs: RangeQueryOutcome.QUERIED)  # noqa: E501
@patch.object(EthereumTransactions, '_get_internal_transactions_for_ranges', lambda *args, **kargs: RangeQueryOutcome.QUERIED)  # noqa: E501
@patch.object(EthereumTransactions, '_get_token_transfers_for_ranges', lambda *args, **kargs: RangeQueryOutcome.QUERIED)  # noqa: E501
@pytest.mark.parametrize('start_with_valid_premium', [True])  # TODO: Test for whichever filters we allow in free  # noqa: E501
def test_events_filter_params(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        start_with_valid_premium: bool,
) -> None:
    """Tests filtering by transaction's events' properties
    Test cases:
        - Filtering by asset
        - Filtering by protocol (counterparty)
        - Filtering by both asset and a protocol
        - Transaction has multiple related events
        - Transaction has no related events
        - Multiple transactions are queried
        - Filtering by event type
        - Filtering by event subtype
    since the transactions filtered here are created in here and don't come from etherscan
    remove any external query that is not needed
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    tx1 = make_ethereum_transaction(tx_hash=b'1', timestamp=Timestamp(1))
    tx2 = make_ethereum_transaction(tx_hash=b'2', timestamp=Timestamp(2))
    tx3 = make_ethereum_transaction(tx_hash=b'3', timestamp=Timestamp(3))
    tx4 = make_ethereum_transaction(tx_hash=b'4', timestamp=Timestamp(4))
    test_contract_address = make_evm_address()
    event1 = make_ethereum_event(tx_ref=b'1', index=1, asset=A_ETH, timestamp=TimestampMS(1), location_label=ethereum_accounts[0])  # noqa: E501
    event2 = make_ethereum_event(tx_ref=b'1', index=2, asset=A_ETH, counterparty='EXAMPLE_PROTOCOL', timestamp=TimestampMS(1), location_label=ethereum_accounts[0])  # noqa: E501
    event3 = make_ethereum_event(tx_ref=b'1', index=3, asset=A_WETH, counterparty='EXAMPLE_PROTOCOL', timestamp=TimestampMS(1), location_label=ethereum_accounts[0])  # noqa: E501
    event4 = make_ethereum_event(tx_ref=b'2', index=4, asset=A_WETH, timestamp=TimestampMS(2), location_label=ethereum_accounts[0])  # noqa: E501
    event5 = make_ethereum_event(tx_ref=b'4', index=5, asset=A_DAI, event_type=HistoryEventType.STAKING, event_subtype=HistoryEventSubType.DEPOSIT_ASSET, timestamp=TimestampMS(4), location_label=ethereum_accounts[2], address=test_contract_address)  # noqa: E501
    event6 = make_ethereum_event(tx_ref=b'4', index=6, asset=A_DAI, event_type=HistoryEventType.STAKING, event_subtype=HistoryEventSubType.REMOVE_ASSET, timestamp=TimestampMS(4), location_label=ethereum_accounts[2])  # noqa: E501
    dbevmtx = DBEvmTx(db)
    dbevents = DBHistoryEvents(db)
    with db.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [tx1, tx2], relevant_address=ethereum_accounts[0])
        dbevmtx.add_transactions(cursor, [tx3], relevant_address=ethereum_accounts[1])
        dbevmtx.add_transactions(cursor, [tx4], relevant_address=ethereum_accounts[2])
        dbevents.add_history_events(cursor, [event1, event2, event3, event4, event5, event6])

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historyeventresource',
        ),
        json={
            'location': 'ethereum',
            'asset': A_WETH.serialize(),
            'counterparties': [],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='{"counterparties": ["List cant be empty"]}',
    )

    entries_limit = TEST_PREMIUM_HISTORY_EVENTS_LIMIT if start_with_valid_premium else FREE_HISTORY_EVENTS_LIMIT  # noqa: E501
    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'location': 'ethereum',
            'asset': A_WETH.serialize(),
            'location_labels': [ethereum_accounts[0]],
        },
        expected_num_with_grouping=2,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response([event4, event3])
    assert returned_events == expected

    returned_events = query_events(
        rotkehlchen_api_server,
        json={'asset': A_ETH.serialize(), 'location': 'ethereum'},
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response([event1, event2])
    assert returned_events == expected

    returned_events = query_events(
        rotkehlchen_api_server,
        json={'asset': A_WETH.serialize(), 'location': 'ethereum'},
        expected_num_with_grouping=2,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response([event4, event3])
    assert returned_events == expected

    returned_events = query_events(
        rotkehlchen_api_server,
        json={'counterparties': ['EXAMPLE_PROTOCOL'], 'location': 'ethereum'},
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response([event2, event3])
    assert returned_events == expected

    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'location': 'ethereum',
            'asset': A_WETH.serialize(),
            'counterparties': ['EXAMPLE_PROTOCOL'],
        },
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response([event3])
    assert returned_events == expected

    # test that filtering by type works
    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'location': 'ethereum',
            'event_types': ['staking'],
        },
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response(
        data=[event5, event6],
        accounting_status=EventAccountingRuleStatus.NOT_PROCESSED,
    )
    assert returned_events == expected

    # test that filtering by subtype works
    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'location': 'ethereum',
            'event_types': ['staking'],
            'event_subtypes': ['deposit_asset'],
        },
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response(
        data=[event5],
        accounting_status=EventAccountingRuleStatus.NOT_PROCESSED,
    )
    assert returned_events == expected

    # test filtering by address
    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'addresses': [test_contract_address],
        },
        expected_num_with_grouping=1,
        expected_totals_with_grouping=3,
        entries_limit=entries_limit,
    )
    expected = generate_events_response(
        data=[event5],
        accounting_status=EventAccountingRuleStatus.NOT_PROCESSED,
    )
    assert returned_events == expected


@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_ignored_assets(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """This test tests that transactions with ignored assets are excluded when needed"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor, A_BTC)
        db.add_to_ignored_assets(write_cursor, A_DAI)

    dbevmtx = DBEvmTx(db)
    dbevents = DBHistoryEvents(db)
    tx1 = make_ethereum_transaction(tx_hash=b'\x01' * 32, timestamp=Timestamp(1))
    tx2 = make_ethereum_transaction(tx_hash=b'\x02' * 32, timestamp=Timestamp(2))
    tx3 = make_ethereum_transaction(timestamp=Timestamp(3))
    event1 = make_ethereum_event(tx_ref=tx1.tx_hash, index=1, asset=A_ETH, timestamp=TimestampMS(1))  # noqa: E501
    event2 = make_ethereum_event(tx_ref=tx1.tx_hash, index=2, asset=A_BTC, timestamp=TimestampMS(1))  # noqa: E501
    event3 = make_ethereum_event(tx_ref=tx2.tx_hash, index=3, asset=A_MKR, timestamp=TimestampMS(1))  # noqa: E501
    event4 = make_ethereum_event(tx_ref=tx3.tx_hash, index=4, asset=A_DAI, timestamp=TimestampMS(2))  # noqa: E501
    with db.user_write() as cursor:
        dbevmtx.add_transactions(cursor, [tx1, tx2, tx3], relevant_address=ethereum_accounts[0])
        dbevents.add_history_events(cursor, [event1, event2, event3, event4])

    returned_events = query_events(
        rotkehlchen_api_server,
        json={
            'exclude_ignored_assets': False,
            'location': 'ethereum',
        },
        expected_num_with_grouping=3,
        expected_totals_with_grouping=3,
        entries_limit=1000,
    )
    expected = generate_events_response([event4, event1, event2, event3], has_ignored_assets=[True, True, True, False])  # noqa: E501
    assert returned_events == expected

    returned_events = query_events(
        rotkehlchen_api_server,  # test that default exclude_ignored_assets is True
        json={'location': 'ethereum'},
        expected_num_with_grouping=2,
        expected_totals_with_grouping=3,
        entries_limit=1000,
    )
    # event1's group has ignored BTC asset, event3's group has no ignored assets
    expected = generate_events_response([event1, event3], has_ignored_assets=[True, False])
    assert returned_events == expected


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0x59ABf3837Fa962d6853b4Cc0a19513AA031fd32b']])
@patch.object(EthereumTransactions, '_get_internal_transactions_for_ranges', lambda *args, **kargs: RangeQueryOutcome.QUERIED)  # noqa: E501
@patch.object(EthereumTransactions, '_get_token_transfers_for_ranges', lambda *args, **kargs: RangeQueryOutcome.QUERIED)  # noqa: E501
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [FVal(1.5)])
def test_no_value_eth_transfer(rotkehlchen_api_server: APIServer) -> None:
    """Test that eth transactions with no value are correctly decoded and returned in the API.
    In this case we don't need any erc20 or internal transaction, this is why they are omitted
    in this test.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    tx_str = '0x6cbae2712ded4254cc0dbd3daa9528b049c27095b5216a4c52e2e3be3d6905a5'
    # Make sure that the transactions get decoded
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
        json={'async_query': False, 'chain': 'eth', 'tx_refs': [tx_str]},
    )
    assert_simple_ok_response(response)

    # retrieve the transaction
    response = requests.post(api_url_for(
        rotkehlchen_api_server,
        'blockchaintransactionsresource',
    ), json={'async_query': False, 'from_timestamp': 1668407732, 'to_timestamp': 1668407737})

    assert_simple_ok_response(response)
    dbevmtx = DBEvmTx(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(cursor, EvmTransactionsFilterQuery.make())

    assert len(transactions) == 1
    assert str(transactions[0].tx_hash) == tx_str
    # retrieve the event
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historyeventresource',
        ),
        json={'tx_refs': [tx_str]},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['entries'][0]['entry']['asset'] == A_ETH
    assert result['entries'][0]['entry']['amount'] == '0'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_decoding_missing_transactions(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Test that decoding all pending transactions works fine"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    transactions, _ = setup_ethereum_transactions_test(
        database=rotki.data.db,
        transaction_already_queried=True,
        one_receipt_in_db=True,
        second_receipt_in_db=True,
    )
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={'async_query': False, 'chain': 'eth'},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['decoded_tx_number'] == len(transactions)

    websocket_connection.wait_until_messages_num(num=4, timeout=4)
    assert websocket_connection.pop_message() == {'type': 'progress_updates', 'data': {'chain': 'ethereum', 'total': 2, 'processed': 0, 'subtype': 'undecoded_transactions'}}  # noqa: E501
    assert websocket_connection.pop_message()
    assert websocket_connection.pop_message()
    assert websocket_connection.pop_message() == {'type': 'progress_updates', 'data': {'chain': 'ethereum', 'total': 2, 'processed': 2, 'subtype': 'undecoded_transactions'}}  # noqa: E501

    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(
                tx_hashes=[transactions[0].tx_hash],
            ),
        )
        assert len(events) == 3
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(
                tx_hashes=[transactions[1].tx_hash],
            ),
        )
        assert len(events) == 2

    # call again and no new transaction should be decoded
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={'async_query': True, 'chain': 'eth'},
    )
    result = assert_proper_sync_response_with_result(response)
    outcome = wait_for_async_task(rotkehlchen_api_server, result['task_id'])
    assert outcome['result']['decoded_tx_number'] == 0


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]])
def test_count_transactions_missing_decoding(rotkehlchen_api_server: APIServer) -> None:
    """Test that we can correctly count the number of transactions not decoded yet"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    async_query = random.choice([False, True])
    # setup 2 ethereum transactions, 1 OP transaction and 1 Base transaction not decoded
    dbevmtx = DBEvmTx(rotki.data.db)
    eth_transactions, _ = setup_ethereum_transactions_test(
        database=rotki.data.db,
        transaction_already_queried=True,
        one_receipt_in_db=True,
        second_receipt_in_db=True,
    )
    optimism_transaction_hash = make_evm_tx_hash()
    base_transaction_hash = make_evm_tx_hash()

    for chain, tx_hash in (
        (ChainID.BASE, base_transaction_hash),
        (ChainID.OPTIMISM, optimism_transaction_hash),
    ):
        transaction = EvmTransaction(
            tx_hash=tx_hash,
            chain_id=chain,
            timestamp=Timestamp(1631013757),
            block_number=13178342,
            from_address=TEST_ADDR2,
            to_address=string_to_evm_address('0xEaDD9B69F96140283F9fF75DA5FD33bcF54E6296'),
            value=0,
            gas=77373,
            gas_price=int(0.000000100314697497 * 10**18),
            gas_used=46782,
            input_data=hexstring_to_bytes('0xa9059cbb00000000000000000000000020c8032d4f7d4a380385f87aeadf05bed84504cb000000000000000000000000000000000000000000000000000000003b9deec6'),
            nonce=3,
        )
        with rotki.data.db.user_write() as cursor:
            dbevmtx.add_transactions(cursor, evm_transactions=[transaction], relevant_address=TEST_ADDR2)  # noqa: E501

        expected_receipt = EvmTxReceipt(
            tx_hash=tx_hash,
            chain_id=chain,
            contract_address=None,
            status=True,
            tx_type=2,
            logs=[
                EvmTxReceiptLog(
                    log_index=438,
                    data=hexstring_to_bytes('0x000000000000000000000000000000000000000000000000000000003b9deec6'),
                    address=string_to_evm_address('0xEaDD9B69F96140283F9fF75DA5FD33bcF54E6296'),
                    topics=[
                        hexstring_to_bytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
                        hexstring_to_bytes('0x000000000000000000000000442068f934be670adab81242c87144a851d56d16'),
                        hexstring_to_bytes('0x00000000000000000000000020c8032d4f7d4a380385f87aeadf05bed84504cb'),
                    ],
                ),
            ],
        )

        with rotki.data.db.user_write() as cursor:
            dbevmtx.add_or_ignore_receipt_data(cursor, chain, txreceipt_to_data(expected_receipt))

    get_decoded_events_of_transaction(
        evm_inquirer=rotki.chains_aggregator.ethereum.node_inquirer,
        tx_hash=eth_transactions[0].tx_hash,
    )  # decode 1 transaction in ethereum

    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={'async_query': async_query},
    )
    if async_query:
        task_id = assert_ok_async_response(response)
        outcome = wait_for_async_task(rotkehlchen_api_server, task_id)
        assert outcome['message'] == ''
        result = outcome['result']
    else:
        result = assert_proper_sync_response_with_result(response)

    assert result == {
        'base': {'undecoded': 1, 'total': 1},
        'ethereum': {'undecoded': 1, 'total': 2},
        'optimism': {'undecoded': 1, 'total': 1},
    }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
@pytest.mark.parametrize('should_mock_price_queries', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])
def test_repulling_transaction_with_internal_txs(rotkehlchen_api_server: APIServer) -> None:
    """Check that re-decoding a transaction that has internal ETH transfers correctly
    repulls them"""
    tx_hash = deserialize_evm_tx_hash('0x4ea72ae535e32d5edc543a9ace5f736c7037cc63e4088de38511297c764049b5')  # noqa: E501
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    with database.user_write() as write_cursor:
        database.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.THEGRAPH,
                api_key=ApiKey(GRAPH_QUERY_CRED),
            )])

    dbevents = DBHistoryEvents(database)
    ethereum_inquirer = rotki.chains_aggregator.ethereum
    get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer.node_inquirer,
        tx_hash=tx_hash,
    )

    filter_query = EvmEventFilterQuery.make(tx_hashes=[tx_hash])
    with database.conn.read_ctx() as cursor:
        events_before_redecoding = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=filter_query,
            aggregate_by_group_ids=False,
        )

    # trigger the deletion of the transaction's data by redecoding it
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO evm_internal_tx_conflicts(transaction_hash, chain, action, fixed) '
            'VALUES (?, ?, ?, ?)',
            (
                tx_hash,
                ChainID.ETHEREUM.serialize_for_db(),
                INTERNAL_TX_CONFLICT_ACTION_REPULL,
                0,
            ),
        )

    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
        json={'async_query': False, 'chain': 'eth', 'tx_refs': [str(tx_hash)]},
    )
    assert_proper_response(response)

    with database.conn.read_ctx() as cursor:
        events_after_redecoding = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=filter_query,
            aggregate_by_group_ids=False,
        )
        assert cursor.execute(
            'SELECT fixed FROM evm_internal_tx_conflicts WHERE transaction_hash=? AND chain=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0] == 1

    # Repulling replaces every row while preserving the decoded event contents.
    assert len(events_before_redecoding) > 0
    last_id = max(e.identifier for e in events_before_redecoding if e.identifier is not None)
    for before, after in zip(events_before_redecoding, events_after_redecoding, strict=True):
        assert after.identifier is not None and after.identifier > last_id
        before.identifier = after.identifier
        assert before == after


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_repulling_transaction_fetch_error_does_not_drop_existing_data(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Ensure a tx repull failure does not drop the existing tx/receipt/internal tx rows."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevmtx, transaction = _prepare_repull_test_transaction(rotki.data.db)
    tx_hash = transaction.tx_hash

    tx_filter = EvmTransactionsFilterQuery.make(tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)
    with rotki.data.db.conn.read_ctx() as cursor:
        tx_count_before = len(dbevmtx.get_transactions(cursor=cursor, filter_=tx_filter))
        receipt_before = dbevmtx.get_receipt(cursor=cursor, tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)  # noqa: E501
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    internal_before = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert tx_count_before == 1
    assert receipt_before is not None
    assert len(internal_before) > 0

    with patch.object(
        rotki.chains_aggregator.ethereum.node_inquirer,
        'get_transaction_by_hash',
        side_effect=RemoteError('indexer temporarily unavailable', cause=FailureCause.NETWORK),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'async_query': False, 'chain': 'eth', 'tx_refs': [str(tx_hash)]},
        )
    assert_error_response(
        response=response,
        contained_in_msg='does not correspond to a transaction',
        status_code=HTTPStatus.CONFLICT,
    )
    assert response.json()['cause'] == FailureCause.NETWORK

    with rotki.data.db.conn.read_ctx() as cursor:
        tx_count_after = len(dbevmtx.get_transactions(cursor=cursor, filter_=tx_filter))
        receipt_after = dbevmtx.get_receipt(cursor=cursor, tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)  # noqa: E501
    internal_after = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )

    assert tx_count_after == tx_count_before
    assert receipt_after == receipt_before
    assert internal_after == internal_before


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_repull_empty_internals_preserves_db(
        rotkehlchen_api_server: APIServer,
) -> None:
    """When redecode gets an empty internal-tx payload from the indexer for a tx that already
    has internal txs in DB, the API should reject the redecode (conflict) and keep the existing
    internal tx rows untouched.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevmtx, transaction = _prepare_repull_test_transaction(rotki.data.db)
    tx_hash = transaction.tx_hash

    with rotki.data.db.conn.read_ctx() as cursor:
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    internal_before = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert len(internal_before) > 0
    fresh_transaction = make_ethereum_transaction(
        tx_hash=tx_hash,
        timestamp=Timestamp(transaction.timestamp + 1),
    )

    with (
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transaction_by_hash',
            return_value=(fresh_transaction, txreceipt_to_data(EvmTxReceipt(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=2,
                logs=[],
            ))),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transactions_with_source',
            return_value=(iter([[]]), EvmIndexer.BLOCKSCOUT),
        ),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'async_query': False, 'chain': 'eth', 'tx_refs': [str(tx_hash)]},
        )

    assert_error_response(
        response=response,
        contained_in_msg='empty result',
        status_code=HTTPStatus.CONFLICT,
    )

    with rotki.data.db.conn.read_ctx() as cursor:
        parent_tx_id_after = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    internal_after = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id_after,
    )
    assert internal_after == internal_before


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_repulling_transaction_internal_fetch_error_restores_previous_internal_txs(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Ensure old internal txs are restored if internal-tx repull fails."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevmtx, transaction = _prepare_repull_test_transaction(rotki.data.db)
    tx_hash = transaction.tx_hash

    with rotki.data.db.conn.read_ctx() as cursor:
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    internal_before = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert len(internal_before) > 0
    fresh_transaction = make_ethereum_transaction(
        tx_hash=tx_hash,
        timestamp=Timestamp(transaction.timestamp + 1),
    )

    with (
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transaction_by_hash',
            return_value=(fresh_transaction, txreceipt_to_data(EvmTxReceipt(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=2,
                logs=[],
            ))),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.transactions,
            '_query_internal_transactions_for_parent_hash',
            side_effect=RemoteError('internal indexer unavailable', cause=FailureCause.NETWORK),
        ),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'async_query': False, 'chain': 'eth', 'tx_refs': [str(tx_hash)]},
        )
    assert_error_response(
        response=response,
        contained_in_msg='internal indexer unavailable',
        status_code=HTTPStatus.BAD_GATEWAY,
    )

    internal_after = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert internal_after == internal_before


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_repulling_transaction_internal_replace_failure_rolls_back_tx_data(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Ensure tx+receipt replacement is rolled back if internal replacement fails."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevmtx, transaction = _prepare_repull_test_transaction(rotki.data.db)
    tx_hash = transaction.tx_hash

    tx_filter = EvmTransactionsFilterQuery.make(tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)
    with rotki.data.db.conn.read_ctx() as cursor:
        tx_before = dbevmtx.get_transactions(cursor=cursor, filter_=tx_filter)[0]
        receipt_before = dbevmtx.get_receipt(cursor=cursor, tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)  # noqa: E501
        parent_tx_id = cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash, ChainID.ETHEREUM.serialize_for_db()),
        ).fetchone()[0]
    internal_before = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert receipt_before is not None
    fresh_transaction = make_ethereum_transaction(
        tx_hash=tx_hash,
        timestamp=Timestamp(transaction.timestamp + 1),
    )

    with (
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transaction_by_hash',
            return_value=(fresh_transaction, txreceipt_to_data(EvmTxReceipt(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=2,
                logs=[],
            ))),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.transactions,
            '_query_internal_transactions_for_parent_hash',
            return_value=(internal_before, None, EvmIndexer.ETHERSCAN),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.transactions,
            '_replace_internal_transactions_for_parent_hash',
            side_effect=RemoteError('failed replacing internals', cause=FailureCause.NETWORK),
        ),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'async_query': False, 'chain': 'eth', 'tx_refs': [str(tx_hash)]},
        )
    assert_error_response(
        response=response,
        contained_in_msg='failed replacing internals',
        status_code=HTTPStatus.BAD_GATEWAY,
    )

    with rotki.data.db.conn.read_ctx() as cursor:
        tx_after = dbevmtx.get_transactions(cursor=cursor, filter_=tx_filter)[0]
        receipt_after = dbevmtx.get_receipt(cursor=cursor, tx_hash=tx_hash, chain_id=ChainID.ETHEREUM)  # noqa: E501
    internal_after = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=tx_hash,
        blockchain=SupportedBlockchain.ETHEREUM,
        parent_tx_id=parent_tx_id,
    )
    assert tx_after == tx_before
    assert receipt_after == receipt_before
    assert internal_after == internal_before


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_redecode_genesis_uses_genesis_data_path(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Ensure redecode handles genesis tx hash without indexer tx-by-hash query."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    genesis_tx = replace(
        make_ethereum_transaction(tx_hash=GENESIS_HASH, timestamp=Timestamp(1)),
        to_address=None,  # skip internal tx querying for this mocked path
    )
    genesis_receipt = EvmTxReceipt(
        tx_hash=GENESIS_HASH,
        chain_id=ChainID.ETHEREUM,
        contract_address=None,
        status=True,
        tx_type=2,
        logs=[],
    )
    with (
        patch.object(
            rotki.chains_aggregator.ethereum.transactions,
            'ensure_genesis_tx_data_exists',
            return_value=(genesis_tx, genesis_receipt),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transaction_receipt',
            return_value=txreceipt_to_data(genesis_receipt),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.node_inquirer,
            'get_transaction_by_hash',
            side_effect=AssertionError('genesis path should not query tx by hash'),
        ),
        patch.object(
            rotki.chains_aggregator.ethereum.transactions_decoder,
            'decode_and_get_transaction_hashes',
            return_value=[],
        ),
    ):
        assert_proper_response(requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'chain': 'eth', 'tx_refs': [str(GENESIS_HASH)]},
        ))


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
def test_force_redecode_evm_transactions(rotkehlchen_api_server: APIServer) -> None:
    """Test that forcefully redecoding transactions does not remove EthWithdrawalEvent or EthBlockEvent instances.
    Regression test for https://github.com/orgs/rotki/projects/11/views/2?pane=issue&itemId=111708772"
    """  # noqa: E501
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    eth_transactions, _ = setup_ethereum_transactions_test(
        database=rotki.data.db,
        transaction_already_queried=True,
        one_receipt_in_db=True,
        second_receipt_in_db=True,
    )

    for tx in eth_transactions:
        get_decoded_events_of_transaction(
            evm_inquirer=rotki.chains_aggregator.ethereum.node_inquirer,
            tx_hash=tx.tx_hash,
        )
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=make_eth_withdrawal_and_block_events(),
        )
        assert dbevents.get_history_events_count(
            cursor=write_cursor,
            query_filter=HistoryEventFilterQuery.make(),
        )[0] == 5

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'transactionsdecodingresource',
        ), json={'async_query': False, 'ignore_cache': True, 'chain': 'eth'},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result == {'decoded_tx_number': 2}
    with rotki.data.db.conn.read_ctx() as cursor:
        assert dbevents.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(),
        )[0] == 5


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('start_with_valid_premium', [True, False])
@pytest.mark.parametrize('have_decoders', [True])
def test_monerium_gnosis_pay_events_update(
        rotkehlchen_api_server: APIServer,
        monerium_credentials: None,
        gnosispay_credentials: None,
        start_with_valid_premium: bool,
) -> None:
    """Test that monerium and gnosis pay event are properly updated when decoding/redecoding.
    Also check that this functionality is only available for valid premium users.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    if start_with_valid_premium:
        assert rotki.premium is not None
        rotki.chains_aggregator.activate_premium_status(rotki.premium)

    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO gnosispay_data(tx_hash, timestamp, merchant_name, '
            'merchant_city, country, mcc, transaction_symbol, transaction_amount, '
            'billing_symbol, billing_amount, reversal_symbol, reversal_amount) '
            'VALUES(?, ?, ?, ?, ? ,?, ?, ?, ?, ?, ?, ?)',
            (
                (gnosis_pay_tx_1 := make_evm_tx_hash()),
                (gnosis_pay_ts_1 := TimestampMS(1600000000)),
                'SomeCompany', 'Sevilla', 'ES', 6666,
                'EUR', '50', None, None, 'EUR', '5',
            ),
        )
        # We can go ahead and add these events, and they won't be removed when re-decoding since
        # there aren't any corresponding txs in the evm_transactions table.
        DBHistoryEvents(rotki.data.db).add_history_events(
            write_cursor=write_cursor,
            history=[(gnosispay_event1 := EvmEvent(
                tx_ref=gnosis_pay_tx_1,
                sequence_index=0,
                timestamp=gnosis_pay_ts_1,
                location=LOCATION_GNOSIS,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=ONE,
                counterparty=CPT_GNOSIS_PAY,
            )), (gnosispay_event2 := EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1610000000),
                location=LOCATION_GNOSIS,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=ONE,
                counterparty=CPT_GNOSIS_PAY,
            )), (monerium_event := EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1620000000),
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                counterparty=CPT_MONERIUM,
            )), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1630000000),
                location=LOCATION_GNOSIS,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )],
        )

    monerium_instance_mock = MagicMock()
    gnosis_pay_instance_mock = MagicMock()

    def mocked_get_tx_by_hash(chain_id: ChainID, tx_hash: bytes) -> tuple[EvmTransaction, dict[str, Any]]:  # noqa: E501
        return EvmTransaction(
            tx_hash=deserialize_evm_tx_hash(tx_hash),
            chain_id=chain_id,
            timestamp=Timestamp(1),
            block_number=1,
            from_address=make_evm_address(),
            to_address=None,  # skip internal tx querying for this mocked path
            value=1,
            gas=1,
            gas_price=1,
            gas_used=1,
            input_data=b'',
            nonce=0,
        ), txreceipt_to_data(EvmTxReceipt(
            tx_hash=deserialize_evm_tx_hash(tx_hash),
            chain_id=chain_id,
            contract_address=None,
            status=True,
            tx_type=2,
            logs=[],
        ))

    monerium_decoder = rotki.chains_aggregator.arbitrum_one.transactions_decoder.decoders['Monerium']  # noqa: E501
    assert isinstance(monerium_decoder, MoneriumCommonDecoder)
    monerium_decoder.monerium_api = monerium_instance_mock
    with (
        patch('rotkehlchen.chain.gnosis.modules.gnosis_pay.decoder.init_gnosis_pay', return_value=gnosis_pay_instance_mock),  # noqa: E501
        patch.object(
            rotki.chains_aggregator.gnosis.node_inquirer,
            'get_transaction_by_hash',
            side_effect=lambda tx_hash: mocked_get_tx_by_hash(ChainID.GNOSIS, tx_hash),
        ),
        patch.object(
            rotki.chains_aggregator.arbitrum_one.node_inquirer,
            'get_transaction_by_hash',
            side_effect=lambda tx_hash: mocked_get_tx_by_hash(ChainID.ARBITRUM_ONE, tx_hash),
        ),
        patch.object(
            rotki.chains_aggregator.gnosis.transactions_decoder,
            '_get_or_decode_transaction_events',
            side_effect=lambda **kwargs: ([gnosispay_event1, gnosispay_event2], False, None),
        ),
        patch.object(
            rotki.chains_aggregator.arbitrum_one.transactions_decoder,
            '_get_or_decode_transaction_events',
            side_effect=lambda **kwargs: ([monerium_event], False, None),
        ),
    ):
        assert_proper_response(requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'chain': 'gnosis', 'tx_refs': [
                str(gnosispay_event1.tx_ref),
                str(gnosispay_event2.tx_ref),
            ]},
        ))
        assert_proper_response(requests.put(
            api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
            json={'chain': 'arbitrum_one', 'tx_refs': [str(monerium_event.tx_ref)]},
        ))

        if start_with_valid_premium:
            assert monerium_instance_mock.update_events.call_count == 1
            assert gnosis_pay_instance_mock.update_events.call_count == 2  # because we individually trigger the decoding for two transactions  # noqa: E501
        else:
            assert monerium_instance_mock.update_events.call_count == 0
            assert gnosis_pay_instance_mock.update_events.call_count == 0


@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('legacy_messages_via_websockets', [True])
def test_notify_reauthentication_on_redecode(
        rotkehlchen_api_server: APIServer,
        websocket_connection: WebsocketReader,
) -> None:
    """Check that redecoding Gnosis Pay or Monerium events asks the user to sign in only
    when the redecode leaves events that the service's API would enrich, the user was
    already signed out before decoding, and with wording for never connected vs expired.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.monerium is not None
    authenticated = {'monerium': False}

    def redecode(
            counterparty: str,
            event_subtype: HistoryEventSubType,
            notes: str,
            decode_side_effect: Any = None,
    ) -> None:
        event = EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(1610000000),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE if event_subtype == HistoryEventSubType.CASHBACK else HistoryEventType.SPEND,  # noqa: E501
            event_subtype=event_subtype,
            asset=A_EUR,
            amount=ONE,
            notes=notes,
            counterparty=counterparty,
        )

        def decode(*args: Any, **kwargs: Any) -> list[EvmEvent]:
            if decode_side_effect is not None:
                decode_side_effect()
            return [event]

        with (
            patch.object(
                rotki.chains_aggregator.gnosis.node_inquirer,
                'get_transaction_by_hash',
                return_value=(EvmTransaction(
                    tx_hash=event.tx_ref,
                    chain_id=ChainID.GNOSIS,
                    timestamp=Timestamp(1),
                    block_number=1,
                    from_address=make_evm_address(),
                    to_address=None,  # skip internal tx querying for this mocked path
                    value=1,
                    gas=1,
                    gas_price=1,
                    gas_used=1,
                    input_data=b'',
                    nonce=0,
                ), txreceipt_to_data(EvmTxReceipt(
                    tx_hash=event.tx_ref,
                    chain_id=ChainID.GNOSIS,
                    contract_address=None,
                    status=True,
                    tx_type=2,
                    logs=[],
                ))),
            ),
            patch.object(
                target=rotki.chains_aggregator.gnosis.transactions_decoder,
                attribute='decode_and_get_transaction_hashes',
                side_effect=decode,
            ),
            patch.object(
                target=rotki.monerium.oauth_client,  # type: ignore[union-attr]  # checked above
                attribute='is_authenticated',
                side_effect=lambda: authenticated['monerium'],
            ),
            patch(
                'rotkehlchen.api.services.transactions.has_premium_capability',
                side_effect=lambda premium, capability: capability in {GNOSIS_PAY_CAPABILITY, MONERIUM_CAPABILITY},  # noqa: E501
            ),
        ):
            assert_proper_response(requests.put(
                api_url_for(rotkehlchen_api_server, 'transactionsdecodingresource'),
                json={'chain': 'gnosis', 'tx_refs': [str(event.tx_ref)]},
            ))

    def lose_monerium_session() -> None:
        """What a rejected refresh token does while decoding: sign out and notify once"""
        authenticated['monerium'] = False
        notify_reauthentication_required(msg_aggregator=rotki.msg_aggregator, service='monerium')

    with patch(
        'rotkehlchen.api.services.transactions.notify_reauthentication_required',
        wraps=notify_reauthentication_required,
    ) as notify_mock:
        for counterparty, event_subtype, notes, decode_side_effect, expected_call in (
            # Gnosis Pay payment without credentials can only be enriched by connecting
            (CPT_GNOSIS_PAY, HistoryEventSubType.PAYMENT, 'Spend 1 EURe via Gnosis Pay', None, ('gnosispay', 'not_connected')),  # noqa: E501
            # cashback is never enriched from the API, so there is nothing to sign in for
            (CPT_GNOSIS_PAY, HistoryEventSubType.CASHBACK, 'Receive cashback of 1 GNO from Gnosis Pay', None, None),  # noqa: E501
            # Monerium event without the orders data, never connected
            (CPT_MONERIUM, HistoryEventSubType.NONE, 'Mint 1 EURe', None, ('monerium', 'not_connected')),  # noqa: E501
            # Monerium event that already has the orders data
            (CPT_MONERIUM, HistoryEventSubType.NONE, 'Receive 1 EURe via bank transfer', None, None),  # noqa: E501
        ):
            notify_mock.reset_mock()
            redecode(counterparty, event_subtype, notes, decode_side_effect)
            if expected_call is None:
                assert notify_mock.call_count == 0
            else:
                assert notify_mock.call_count == 1
                assert notify_mock.call_args.kwargs['service'] == expected_call[0]
                assert notify_mock.call_args.kwargs['reason'] == expected_call[1]
                assert notify_mock.call_args.kwargs['reminder'] is True

        # once the orders were queried the user had connected, so the session expired
        with rotki.data.db.conn.write_ctx() as write_cursor:
            rotki.data.db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.LAST_MONERIUM_QUERY_TS,
                value=Timestamp(1),
            )
        notify_mock.reset_mock()
        redecode(CPT_MONERIUM, HistoryEventSubType.NONE, 'Mint 1 EURe')
        assert notify_mock.call_count == 1
        assert notify_mock.call_args.kwargs['reason'] == 'expired'
        assert notify_mock.call_args.kwargs['reminder'] is True

        # signed in going into the redecode and the session was lost while decoding. The
        # refresh already notified the user, so the redecode must not notify again.
        authenticated['monerium'] = True
        notify_mock.reset_mock()
        redecode(CPT_MONERIUM, HistoryEventSubType.NONE, 'Mint 1 EURe', lose_monerium_session)
        assert notify_mock.call_count == 0

    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.LAST_MONERIUM_QUERY_TS.value,),
        )
    redecode(CPT_MONERIUM, HistoryEventSubType.NONE, 'Mint 1 EURe')

    # Every notification reaches the websocket from another thread, so nothing below may
    # assume a message is already queued: wait for the total this test produces before
    # popping, which keeps each message attributable to the redecode that produced it.
    websocket_connection.wait_until_messages_num(num=5, timeout=5)
    assert [websocket_connection.pop_message() for _ in range(5)] == [
        {
            'type': 'gnosispay_sessionkey_expired',
            'data': {
                'error': 'Sign in with Gnosis Pay to add merchant details to your Gnosis Pay events',  # noqa: E501
                'reason': 'not_connected',
                'reminder': True,
            },
        },
        {
            'type': 'monerium_sessionkey_expired',
            'data': {
                'error': 'Sign in with Monerium to add bank transfer details to your Monerium events',  # noqa: E501
                'reason': 'not_connected',
                'reminder': True,
            },
        },
        {
            'type': 'monerium_sessionkey_expired',
            'data': {
                'error': 'Please sign in with Monerium again to refresh your data',
                'reason': 'expired',
                'reminder': True,
            },
        },
        {
            'type': 'monerium_sessionkey_expired',
            'data': {
                'error': 'Please sign in with Monerium again to refresh your data',
                'reason': 'expired',
                'reminder': False,  # sent by the refresh when it finds the session expired
            },
        },
        {
            'type': 'monerium_sessionkey_expired',
            'data': {
                'error': 'Sign in with Monerium to add bank transfer details to your Monerium events',  # noqa: E501
                'reason': 'not_connected',
                'reminder': True,
            },
        },
    ]
