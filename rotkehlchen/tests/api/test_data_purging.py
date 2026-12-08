import typing
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import requests

from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.zksync_lite.structures import (
    ZKSyncLiteSwapData,
    ZKSyncLiteTransaction,
    ZKSyncLiteTXType,
)
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_DAI, A_ETH, A_SOL
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EvmTransactionsFilterQuery,
    HistoryEventFilterQuery,
    SolanaEventFilterQuery,
    SolanaTransactionsFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import (
    BITCOIN_LOCATIONS,
)
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_ETHEREUM,
    LOCATION_FTX,
    LOCATION_KRAKEN,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.db.test_solana_tx import create_test_solana_transactions
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.exchanges import (
    check_saved_events_for_exchange,
    mock_exchange_data_in_db,
)
from rotkehlchen.tests.utils.factories import (
    make_eth_withdrawal_and_block_events,
    make_evm_address,
    make_evm_tx_hash,
    make_random_timestamp,
)
from rotkehlchen.types import (
    BTCAddress,
    BTCTxId,
    ChainID,
    EvmTransaction,
    ModuleName,
    OnlyPurgeableModuleName,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.rotkehlchen import Rotkehlchen


def _poloniex_id(rotki: Rotkehlchen) -> str:
    poloniex = rotki.exchange_manager.get_exchange_by_name(LOCATION_POLONIEX, 'poloniex')
    assert poloniex is not None
    return poloniex.connection_identifier


def test_csv_imported_events_purge(rotkehlchen_api_server: APIServer) -> None:
    """CSV purge is location-scoped, includes edits, and leaves API state untouched."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        identifiers = []
        for idx, (location, mapping_values) in enumerate((
            (LOCATION_BINANCE, {
                HISTORY_MAPPING_KEY_STATE: HistoryMappingState.IMPORTED_FROM_CSV,
            }),
            (LOCATION_KRAKEN, {
                HISTORY_MAPPING_KEY_STATE: HistoryMappingState.IMPORTED_FROM_CSV,
            }),
            (LOCATION_BINANCE, None),
        )):
            identifiers.append(events_db.add_history_event(
                write_cursor=write_cursor,
                event=HistoryEvent(
                    timestamp=TimestampMS((idx + 1) * 1000),
                    sequence_index=0,
                    location=location,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_BTC,
                    amount=ONE,
                    group_identifier=f'event_{idx}',
                ),
                mapping_values=mapping_values,
            ))
        write_cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES(?, ?, ?)',
            (
                identifiers[0],
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )
        database.update_used_query_range(
            write_cursor=write_cursor,
            name='binance_history_events_binance',
            start_ts=Timestamp(0),
            end_ts=Timestamp(999),
        )

    endpoint = api_url_for(rotkehlchen_api_server, 'csvimportedeventsresource')
    summary = assert_proper_sync_response_with_result(requests.get(endpoint))
    assert summary == [
        {'location': 'binance', 'events_count': 1, 'customized_events_count': 1},
        {'location': 'kraken', 'events_count': 1, 'customized_events_count': 0},
    ]

    assert_simple_ok_response(requests.delete(endpoint, json={'location': 'binance'}))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events ORDER BY identifier',
        ).fetchall() == [(identifiers[1],), (identifiers[2],)]
        assert database.get_used_query_range(
            cursor=cursor,
            name='binance_history_events_binance',
        ) == (Timestamp(0), Timestamp(999))

    assert_simple_ok_response(requests.delete(endpoint, json={}))
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events ORDER BY identifier',
        ).fetchall() == [(identifiers[2],)]


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_purge_all_exchange_data(
        rotkehlchen_api_server_with_exchanges: APIServer,
        added_exchanges: tuple[LocationIdentifier, ...],
) -> None:
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    exchange_locations = added_exchanges + (LOCATION_FTX,)  # Also check that data for dead exchanges is purged  # noqa: E501
    mock_exchange_data_in_db(exchange_locations, rotki)
    for exchange_location in added_exchanges:  # a dead exchange has no connection to query
        check_saved_events_for_exchange(exchange_location, rotki.data.db, should_exist=True)
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'exchangesdataresource',
        ),
    )
    assert_simple_ok_response(response)
    for exchange_location in added_exchanges:
        check_saved_events_for_exchange(exchange_location, rotki.data.db, should_exist=False)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events WHERE location=?', (LOCATION_FTX,)).fetchone()[0] == 0  # noqa: E501


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_purge_single_exchange_data(
        rotkehlchen_api_server_with_exchanges: APIServer,
        added_exchanges: tuple[LocationIdentifier, ...],
) -> None:
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    target_exchange = LOCATION_POLONIEX
    mock_exchange_data_in_db(added_exchanges, rotki)
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server_with_exchanges,
            'named_exchanges_data_resource',
            location=target_exchange,
        ),
    )
    assert_simple_ok_response(response)
    check_saved_events_for_exchange(target_exchange, rotki.data.db, should_exist=False)
    check_saved_events_for_exchange(LOCATION_BINANCE, rotki.data.db, should_exist=True)


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_purge_exchange_data_by_category(
        rotkehlchen_api_server_with_exchanges: APIServer,
) -> None:
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    db = rotki.data.db
    target_location = LOCATION_POLONIEX
    history_db = DBHistoryEvents(db)
    with db.user_write() as cursor:
        history_db.add_history_events(write_cursor=cursor, history=[
            HistoryEvent(
                group_identifier='purge-category-trade',
                sequence_index=0,
                timestamp=TimestampMS(1),
                location=target_location,
                location_label='poloniex',
                asset=A_BTC,
                amount=ONE,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
            ),
            HistoryEvent(
                group_identifier='purge-category-movement',
                sequence_index=0,
                timestamp=TimestampMS(2),
                location=target_location,
                location_label='poloniex',
                asset=A_BTC,
                amount=ONE,
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
            ),
            HistoryEvent(
                group_identifier='purge-category-adjustment',
                sequence_index=0,
                timestamp=TimestampMS(3),
                location=target_location,
                location_label='poloniex',
                asset=A_BTC,
                amount=ONE,
                event_type=HistoryEventType.EXCHANGE_ADJUSTMENT,
                event_subtype=HistoryEventSubType.SPEND,
            ),
            HistoryEvent(
                group_identifier='purge-category-other',
                sequence_index=0,
                timestamp=TimestampMS(4),
                location=target_location,
                location_label='poloniex',
                asset=A_BTC,
                amount=ONE,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REWARD,
            ),
        ])
        db.update_used_query_range(
            write_cursor=cursor,
            name=(events_range := connection_range_name(_poloniex_id(rotki), 'history_events')),
            start_ts=Timestamp(0),
            end_ts=Timestamp(10),
        )

    response = requests.delete(
        f'{api_url_for(rotkehlchen_api_server_with_exchanges, "named_exchanges_data_resource", location=target_location)}?data_type=asset_movements',  # noqa: E501
    )
    assert_simple_ok_response(response)

    with db.conn.read_ctx() as cursor:
        remaining_types = {
            row[0] for row in cursor.execute(
                'SELECT type FROM history_events WHERE location=?',
                (target_location,),
            )
        }
        assert remaining_types == {
            HistoryEventType.TRADE.serialize(),
            HistoryEventType.STAKING.serialize(),
        }
        assert db.get_used_query_range(cursor, events_range) == (Timestamp(0), Timestamp(10))


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_purge_exchange_data_by_category_without_shared_range_fallback(
        rotkehlchen_api_server_with_exchanges: APIServer,
) -> None:
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    db = rotki.data.db
    target_location = LOCATION_POLONIEX
    with db.user_write() as cursor:
        db.update_used_query_range(
            write_cursor=cursor,
            name=(events_range := connection_range_name(_poloniex_id(rotki), 'history_events')),
            start_ts=Timestamp(0),
            end_ts=Timestamp(10),
        )

    response = requests.delete(
        f'{api_url_for(rotkehlchen_api_server_with_exchanges, "named_exchanges_data_resource", location=target_location)}?data_type=trades',  # noqa: E501
    )
    assert_simple_ok_response(response)
    with db.conn.read_ctx() as cursor:
        assert db.get_used_query_range(cursor, events_range) == (Timestamp(0), Timestamp(10))


def test_purge_blockchain_transaction_data(rotkehlchen_api_server: APIServer) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    addr1 = make_evm_address()
    db, dbevents = DBEvmTx(rotki.data.db), DBHistoryEvents(rotki.data.db)
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=addr1),
                BlockchainAccountData(chain=SupportedBlockchain.OPTIMISM, address=addr1),
                BlockchainAccountData(chain=SupportedBlockchain.GNOSIS, address=addr1),
                BlockchainAccountData(chain=SupportedBlockchain.ZKSYNC_LITE, address=addr1),
            ],
        )
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=make_eth_withdrawal_and_block_events() + [EvmEvent(
                tx_ref=(evm_tx_hash_1 := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(0),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(0),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            )],
        )
        for chain_id in (ChainID.ETHEREUM, ChainID.OPTIMISM, ChainID.GNOSIS):
            for i in range(3 if chain_id == ChainID.ETHEREUM else 2):
                db.add_transactions(
                    write_cursor,
                    [EvmTransaction(
                        tx_hash=evm_tx_hash_1 if chain_id == ChainID.ETHEREUM and i == 0 else make_evm_tx_hash(),  # noqa: E501
                        chain_id=chain_id,
                        timestamp=Timestamp(i),
                        block_number=1,
                        from_address=addr1,
                        to_address=make_evm_address(),
                        value=1,
                        gas=1,
                        gas_price=1,
                        gas_used=1,
                        input_data=b'',
                        nonce=1,
                    )],
                    relevant_address=addr1,
                )

    with rotki.data.db.conn.read_ctx() as cursor:
        result = db.get_transactions(cursor, EvmTransactionsFilterQuery.make())
        assert len(result) == 7
        response = requests.delete(
            api_url_for(
                rotkehlchen_api_server,
                'blockchaintransactionsresource',
            ),
            json={'chain': 'eth'},
        )
        assert_simple_ok_response(response)
        result = db.get_transactions(cursor, EvmTransactionsFilterQuery.make())
        assert len(result) == 4
        result = db.get_transactions(cursor, EvmTransactionsFilterQuery.make(chain_id=ChainID.ETHEREUM))  # noqa: E501
        assert len(result) == 0
        assert dbevents.get_history_events_count(
            cursor=cursor,
            query_filter=HistoryEventFilterQuery.make(),
        )[0] == 3  # the eth withdrawal event, eth block event, and evm event with no corresponding tx are not deleted  # noqa: E501

    def _add_zksynclitetxs(write_cursor: DBCursor) -> None:
        for i in range(2):
            rotki.chains_aggregator.zksync_lite._add_zksynctxs_db(
                write_cursor=write_cursor,
                transactions=[ZKSyncLiteTransaction(
                    tx_hash=make_evm_tx_hash(),
                    tx_type=ZKSyncLiteTXType.TRANSFER if i == 0 else ZKSyncLiteTXType.SWAP,
                    timestamp=Timestamp(1),
                    block_number=1,
                    from_address=addr1,
                    to_address=make_evm_address(),
                    asset=A_ETH,
                    amount=ONE,
                    fee=ONE,
                    swap_data=None if i == 0 else ZKSyncLiteSwapData(from_asset=A_ETH, from_amount=ONE, to_asset=A_DAI, to_amount=FVal(3000)),  # noqa: E501
                )],
            )
        rotki.data.db.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
            value=1,
            address=addr1,
        )

    def _assert_zksynclite_txs_num(cursor: DBCursor, tx_num: int, swap_num: int) -> None:
        assert cursor.execute('SELECT COUNT(*) FROM zksynclite_transactions').fetchone()[0] == tx_num  # noqa: E501
        assert cursor.execute('SELECT COUNT(*) FROM zksynclite_swaps').fetchone()[0] == swap_num

    # now add a few zksync lite transactions
    with rotki.data.db.user_write() as write_cursor:
        _add_zksynclitetxs(write_cursor)
        _assert_zksynclite_txs_num(write_cursor, tx_num=2, swap_num=1)

    # see that purging without arguments removes the remaining
    # optimism, gnosis and zksync_lite transactions
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ),
    )
    assert_simple_ok_response(response)
    with rotki.data.db.conn.read_ctx() as cursor:
        result = db.get_transactions(cursor, EvmTransactionsFilterQuery.make())
        assert len(result) == 0
        _assert_zksynclite_txs_num(cursor, tx_num=0, swap_num=0)
        assert rotki.data.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
            address=addr1,
        ) is None

    # re-add a few zksync lite transactions
    with rotki.data.db.user_write() as write_cursor:
        _add_zksynclitetxs(write_cursor)
        _assert_zksynclite_txs_num(write_cursor, tx_num=2, swap_num=1)

    # and check removing only zksync_lite by argument works
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'blockchaintransactionsresource',
        ),
        json={'chain': 'zksync_lite'},
    )
    assert_simple_ok_response(response)
    with rotki.data.db.conn.read_ctx() as cursor:
        _assert_zksynclite_txs_num(cursor, tx_num=0, swap_num=0)
        assert rotki.data.db.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
            address=addr1,
        ) is None

    # Check that removing btc/bch events works.
    # For each chain add three events with one customized.
    events_db = DBHistoryEvents(rotki.data.db)
    btc_tx_hash1, btc_tx_hash2, btc_tx_hash3, bch_tx_hash1, bch_tx_hash2, bch_tx_hash3 = (
        'e47f43692083b6b4bb3d4d6150acd3c016b09fb841e4055e1f5bb8ad44858bc6',
        '450c309b70fb3f71b63b10ce60af17499bd21b1db39aa47b19bf22166ee67144',
        'eb4d2def800c4993928a6f8cc3dd350933a1fb71e6706902025f29a061e5547f',
        '9f7685e8499de98433c805038281412b0a2f41cd8e2cde76ebe3032aeac2329f',
        '8eea0096cba9765b10b6053cf72b57f3c332d89f569358c26045985bbbd204da',
        'a8cc486127d9c787219f08dac7abe497a95a3f0fd8d55755882caa27c3356453',
    )
    with rotki.data.db.user_write() as write_cursor:
        for event in [BitcoinEvent(
            tx_ref=BTCTxId(tx_hash),
            sequence_index=0,
            timestamp=TimestampMS(1600000000000),
            location=location,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=FVal('0.0001'),
        ) for hashes, location, asset in (
            ((btc_tx_hash1, btc_tx_hash2, btc_tx_hash3), BITCOIN_LOCATIONS[0], A_BTC),
            ((bch_tx_hash1, bch_tx_hash2, bch_tx_hash3), BITCOIN_LOCATIONS[1], A_BCH),
        ) for tx_hash in hashes]:
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=event,
                mapping_values=(  # Mark the first event as customized
                    {HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED}
                    if btc_tx_hash1 in event.group_identifier or bch_tx_hash1 in event.group_identifier else {}  # noqa: E501
                ),
            )
        for cache_key in (DBCacheDynamic.LAST_BTC_TX_BLOCK, DBCacheDynamic.LAST_BCH_TX_BLOCK):
            rotki.data.db.set_dynamic_cache(  # also add a cache entry that should get deleted in purge  # noqa: E501
                write_cursor=write_cursor,
                name=cache_key,
                value=12345,
                address=BTCAddress('xxxxxxxxxx'),
            )

    # a tx ref that is not a bitcoin transaction id is refused instead of reaching the
    # deletion, where turning it into the bytes of a tx_ref would fail
    assert_error_response(
        response=requests.delete(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={'chain': 'btc', 'tx_ref': 'not a transaction id'},
        ),
        contained_in_msg='Invalid bitcoin transaction id',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    for chain, location, tx_hash, customized_tx_hash, cache_key in (
        ('btc', LOCATION_BITCOIN, btc_tx_hash2, btc_tx_hash1, DBCacheDynamic.LAST_BTC_TX_BLOCK),
        ('bch', LOCATION_BITCOIN_CASH, bch_tx_hash2, bch_tx_hash1, DBCacheDynamic.LAST_BCH_TX_BLOCK),  # noqa: E501
    ):
        # check deleting by hash
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={'chain': chain, 'tx_ref': tx_hash},
        )
        assert_simple_ok_response(response)
        with rotki.data.db.conn.read_ctx() as cursor:
            assert len(events := events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(location=location),
            )) == 2  # only deleted the one event for the specified hash
            assert all(tx_hash not in x.group_identifier for x in events)

        # then delete all for this chain
        response = requests.delete(
            api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
            json={'chain': chain},
        )
        assert_simple_ok_response(response)
        with rotki.data.db.conn.read_ctx() as cursor:
            assert len(events := events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(location=location),
            )) == 1  # Only the customized event remains
            assert customized_tx_hash in events[0].group_identifier
            # also check that the cached tx block is removed
            assert cursor.execute(
                'SELECT COUNT(*) FROM key_value_cache WHERE name LIKE ?;',
                (f"{cache_key.value[0].format(address='')}%",),
            ).fetchone()[0] == 0


def test_purge_solana_transaction_data(rotkehlchen_api_server: APIServer) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    solana_tx_db = DBSolanaTx(rotki.data.db)
    events_db = DBHistoryEvents(rotki.data.db)
    txs, address1, _, _ = create_test_solana_transactions()
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.SOLANA,
                address=address1,
            )],
        )
        solana_tx_db.add_transactions(
            write_cursor=write_cursor,
            solana_transactions=txs,
            relevant_address=address1,
        )
        events = [SolanaEvent(
            tx_ref=tx.signature,
            sequence_index=0,
            timestamp=TimestampMS(0),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=ONE,
        ) for tx in txs]
        events_db.add_history_events(write_cursor=write_cursor, history=events[1:])
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=(customized_event := events[0]),
            mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
        )

    # check deleting by hash
    assert_simple_ok_response(requests.delete(
        api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
        json={'chain': 'solana', 'tx_ref': (deleted_signature := str(txs[-1].signature))},
    ))
    with rotki.data.db.conn.read_ctx() as cursor:
        assert len(txs := solana_tx_db.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(),
        )) == 2  # only deleted the tx for the specified hash
        assert all(deleted_signature != str(x.signature) for x in txs)
        assert len(events := events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=SolanaEventFilterQuery.make(),
        )) == 2  # only deleted one event for the specified hash
        assert all(deleted_signature != x.group_identifier for x in events)

    # then delete all
    assert_simple_ok_response(requests.delete(
        api_url_for(rotkehlchen_api_server, 'blockchaintransactionsresource'),
    ))
    with rotki.data.db.conn.read_ctx() as cursor:
        assert len(solana_tx_db.get_transactions(
            cursor=cursor,
            filter_=SolanaTransactionsFilterQuery.make(),
        )) == 0  # all transactions are removed
        assert len(events := events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=SolanaEventFilterQuery.make(),
        )) == 1  # Only the customized event remains
        assert events[0].group_identifier == customized_event.group_identifier


def test_purge_module_data(rotkehlchen_api_server: APIServer) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    def populate_data() -> None:
        with rotki.data.db.user_write() as write_cursor:
            write_cursor.execute(
                'INSERT INTO multisettings(name, value) VALUES(?, ?)',
                ('loopring_0xfoo_account_id', '42'),
            )
            write_cursor.execute(
                'INSERT OR IGNORE INTO eth2_validators(validator_index, '
                'public_key, validator_type, ownership_proportion) VALUES(?, ?, ?, ?)',
                (42, '0xfoo', 1, '1.0'),
            )
            write_cursor.execute(
                'INSERT INTO cowswap_orders(identifier, order_type, raw_fee_amount) '
                'VALUES(?, ?, ?)',
                ('foo', 'valid_type', '42'),
            )
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES(?, ?)',
                (DBCacheStatic.LAST_GNOSISPAY_QUERY_TS.value, '42'),
            )
            write_cursor.execute(
                'INSERT OR REPLACE INTO gnosispay_data(tx_hash, timestamp, merchant_name, '
                'merchant_city, country, mcc, transaction_symbol, transaction_amount, '
                'billing_symbol, billing_amount, reversal_symbol, reversal_amount) '
                'VALUES(?, ?, ?, ?, ? ,?, ?, ?, ?, ?, ?, ?)',
                (make_evm_tx_hash(), 1727172416, 'foo', 'foo', 'ES', 4242, 'EUR', '1', None, None, None, None),  # noqa: E501
            )

    def check_data(name: str | None, before: bool) -> None:
        with rotki.data.db.conn.read_ctx() as cursor:
            if not name or name == 'loopring':
                assert cursor.execute("SELECT COUNT(*) FROM multisettings WHERE name='loopring_0xfoo_account_id'").fetchone()[0] == (1 if before else 0)  # noqa: E501
            if not name or name == 'cowswap':
                assert cursor.execute('SELECT COUNT(*) FROM cowswap_orders').fetchone()[0] == (1 if before else 0)  # noqa: E501
            if not name or name == 'gnosis_pay':
                assert cursor.execute('SELECT COUNT(*) FROM gnosispay_data').fetchone()[0] == (1 if before else 0)  # noqa: E501
                assert cursor.execute(
                    'SELECT COUNT(*) FROM key_value_cache WHERE name=?',
                    (DBCacheStatic.LAST_GNOSISPAY_QUERY_TS.value,),
                ).fetchone()[0] == (1 if before else 0)

    populate_data()
    check_data(name=None, before=True)
    valid_names = typing.get_args(ModuleName) + typing.get_args(OnlyPurgeableModuleName)
    for name in valid_names:
        response = requests.delete(
            api_url_for(
                rotkehlchen_api_server,
                'namedethereummoduledataresource',
                module_name=name,
            ),
        )
        assert_simple_ok_response(response)
        check_data(name=name, before=False)

    # now recheck that no module name purges all
    populate_data()
    check_data(name=None, before=True)
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'ethereummoduledataresource',
        ),
    )
    assert_simple_ok_response(response)
    check_data(name=None, before=False)


def test_purge_eth2_staking_events_and_cache(rotkehlchen_api_server: APIServer) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    events_db = DBHistoryEvents(db)
    with db.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=make_eth_withdrawal_and_block_events(),
        )
        for i in range(10):
            db.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.WITHDRAWALS_IDX,
                value=i,
                address=(addy := make_evm_address()),
            )
            db.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.WITHDRAWALS_TS,
                value=make_random_timestamp(),
                address=addy,
            )
            db.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
                value=make_random_timestamp(),
                index=i,
            )

    for entry_type, cache_keys, expected_event_count in (
            ('eth withdrawal event', ['ethwithdrawalsts%', 'ethwithdrawalsidx%'], 1),
            ('eth block event', ['last_produced_blocks_query_ts%'], 0),
    ):
        response = requests.delete(
            api_url_for(
                rotkehlchen_api_server,
                'eth2stakingeventsresource',
            ), json={'entry_type': entry_type},
        )
        assert_proper_sync_response_with_result(response)
        with db.conn.read_ctx() as cursor:
            assert cursor.execute(
                f'SELECT COUNT(*) FROM key_value_cache WHERE {" OR ".join(["name LIKE ?"] * len(cache_keys))}',  # noqa: E501
                cache_keys,
            ).fetchone()[0] == 0
            assert events_db.get_history_events_count(
                cursor=cursor,
                query_filter=HistoryEventFilterQuery.make(),
            )[0] == expected_event_count
