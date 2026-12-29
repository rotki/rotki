"""Micro-benchmarks for hot pure-python paths (measurement framework §4.4).

Excluded from normal test runs via the global `-m "not benchmark"` addopts.
Run explicitly with:

    uv run pytest -m benchmark --benchmark-only rotkehlchen/tests/benchmarks

Kept pytest-codspeed compatible: only the plain `benchmark` fixture API is
used, so switching/adding `pytest-codspeed` later is a drop-in.
"""
import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.api.services.history import HistoryService
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH, A_USDC
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.serialization.deserialize import deserialize_evm_tx_hash
from rotkehlchen.tasks.cost_basis import _earliest_straddling_group_ts
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.ethereum import txreceipt_to_data
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    CostBasisMethod,
    EvmTransaction,
    Timestamp,
    TimestampMS,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rotkehlchen import rotkehlchen
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.globaldb.handler import GlobalDBHandler

N_EVENTS = 1_000
N_CUSTOMIZED_TXS = 1_000
N_DECODE_TXS = 50
USDT_ADDRESS = string_to_evm_address('0xdAC17F958D2ee523a2206206994597C13D831ec7')


def _address_topic(address: ChecksumEvmAddress) -> bytes:
    """Left-pad a 20-byte address into a 32-byte log topic."""
    return bytes(12) + bytes.fromhex(address[2:])


def _make_decodable_transactions(
        from_address: ChecksumEvmAddress,
        to_address: ChecksumEvmAddress,
        count: int = N_DECODE_TXS,
        log_counts: tuple[int, ...] = (3,),
) -> list[tuple[EvmTransaction, EvmTxReceipt]]:
    """Build representative ERC20-transfer transactions decoded fully offline.

    Each transaction carries a gas fee plus USDT Transfer logs between two tracked
    accounts, the most common shape the decoder processes. Both endpoints are tracked so the
    transfer-decoding path actually emits events instead of bailing out early.
    """
    from_topic, to_topic = _address_topic(from_address), _address_topic(to_address)
    transactions = []
    for idx in range(count):
        # Hash zero would trigger the genesis account scan.
        tx_hash = deserialize_evm_tx_hash((idx + 1).to_bytes(32, 'big'))
        transactions.append((
            EvmTransaction(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(1700000000 + idx),
                block_number=18000000 + idx,
                from_address=from_address,
                to_address=USDT_ADDRESS,
                value=0,
                gas=45000,
                gas_price=10000000000,
                gas_used=45000,
                input_data=b'',
                nonce=idx,
            ),
            EvmTxReceipt(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                contract_address=None,
                status=True,
                tx_type=0,
                logs=[
                    EvmTxReceiptLog(
                        log_index=log_idx,
                        data=((idx + log_idx + 1) * 1000000).to_bytes(32, 'big'),
                        address=USDT_ADDRESS,
                        topics=[ERC20_OR_ERC721_TRANSFER, from_topic, to_topic],
                    )
                    for log_idx in range(log_counts[idx % len(log_counts)])
                ],
            ),
        ))

    return transactions


def _make_events() -> list[EvmEvent]:
    address = string_to_evm_address('0x9531C059098e3d194fF87FebB587aB07B30B1306')
    return [
        EvmEvent(
            tx_ref=deserialize_evm_tx_hash(idx.to_bytes(32, 'big')),
            sequence_index=idx % 16,
            timestamp=TimestampMS(1700000000000 + idx * 13_000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDC if idx % 3 == 0 else A_ETH,
            amount=FVal(f'{idx + 1}.{idx % 100:02d}'),
            location_label=address,
            counterparty='uniswap-v3' if idx % 5 == 0 else None,
            address=address,
            notes=f'Receive {idx + 1} tokens from somewhere interesting {idx}',
        )
        for idx in range(N_EVENTS)
    ]


@pytest.mark.benchmark
def test_history_event_db_serialization(benchmark: Callable) -> None:
    """Write-path serialization of history events, exercised on every
    transaction decode and event edit"""
    events = _make_events()
    benchmark(lambda: [event.serialize_for_db() for event in events])


@pytest.mark.benchmark
def test_history_event_api_serialization(benchmark: Callable) -> None:
    """API serialization of history events, exercised on every events page"""
    events = _make_events()
    benchmark(lambda: [event.serialize() for event in events])


@pytest.mark.benchmark
def test_history_export_missing_prices(
        benchmark: Callable,
        rotkehlchen_instance: rotkehlchen.Rotkehlchen,
        tmp_path: Path,
) -> None:
    """Export a full page of events with an empty price cache, excluding oracle latency."""
    db = rotkehlchen_instance.data.db
    with db.user_write() as cursor:
        DBHistoryEvents(db).add_history_events(write_cursor=cursor, history=_make_events())

    with patch.object(PriceHistorian, 'query_multiple_prices', return_value={}) as query:
        result = benchmark(
            HistoryService(rotkehlchen_instance).export_history_events,
            filter_query=EvmEventFilterQuery.make(),
            directory_path=tmp_path,
            match_exact_events=True,
        )

    assert result.result is True
    assert len(query.call_args.kwargs['assets_timestamp']) == N_EVENTS


@pytest.mark.benchmark
def test_fval_arithmetic(benchmark: Callable) -> None:
    """FVal math as done in balance aggregation loops"""
    values = [FVal(f'{idx}.{idx % 1000:03d}') for idx in range(1, N_EVENTS + 1)]
    price = FVal('1234.5678')

    def aggregate() -> FVal:
        total = FVal(0)
        for value in values:
            total += value * price
        return total

    benchmark(aggregate)


@pytest.mark.benchmark
def test_redecode_delete_customized_lookup(benchmark: Callable, database: DBHandler) -> None:
    """Per-transaction redecode delete path.

    When redecoding, rotki calls `delete_events_by_tx_ref` once per transaction (see
    `decoder._maybe_load_or_purge_events_from_db`). The customized-event exclusion lookup
    used to scan the whole `history_events_mappings` table on every call, so its cost grew
    with the user's total customized events rather than with the few txs being redecoded.

    This seeds a heavy customized-events table and measures a single delete on a fully
    customized tx. Such a tx is preserved by `preserve_transactions`, so the call deletes
    nothing and stays repeatable across benchmark rounds while still exercising the lookup.
    """
    db = DBHistoryEvents(database)
    tx_hashes = [make_evm_tx_hash() for _ in range(N_CUSTOMIZED_TXS)]
    with database.user_write() as write_cursor:
        for tx_hash in tx_hashes:
            for seq_idx in range(2):
                db.add_history_event(
                    write_cursor=write_cursor,
                    event=EvmEvent(
                        tx_ref=tx_hash,
                        sequence_index=seq_idx,
                        timestamp=TimestampMS(1700000000000),
                        location=LOCATION_ETHEREUM,
                        event_type=HistoryEventType.RECEIVE,
                        event_subtype=HistoryEventSubType.NONE,
                        asset=A_ETH,
                        amount=ONE,
                    ),
                    mapping_values={HISTORY_MAPPING_KEY_STATE: HistoryMappingState.CUSTOMIZED},
                )

    def run() -> None:
        with database.user_write() as write_cursor:
            db.delete_events_by_tx_ref(
                write_cursor=write_cursor,
                tx_refs=[tx_hashes[0]],
                location=LOCATION_ETHEREUM,
                customized_handling='preserve_transactions',
            )

    benchmark(run)


@pytest.mark.benchmark
@pytest.mark.parametrize('ethereum_accounts', [[
    '0x4bBa290826C253BD854121346c370a9886d1bC26',
    '0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC',
]])
def test_transaction_decoding(
        benchmark: Callable,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
) -> None:
    """Generic transaction-decoding hot path.

    Measures `_decode_transaction` (gas event + per-log decoder dispatch + ERC20 transfer
    decoding + post-decoding rules + event ordering), the backbone every redecode runs per
    transaction. It is read-only (the event DB write is deferred to the caller), so decoding
    the same batch each round is repeatable, deterministic and needs no network.
    """
    tx_data = _make_decodable_transactions(ethereum_accounts[0], ethereum_accounts[1])
    with database.user_write() as write_cursor:
        DBEvmTx(database).add_transactions(
            write_cursor,
            [tx for tx, _ in tx_data],
            relevant_address=None,
        )

    # guard that the data actually exercises the decode path (1 gas + 3 transfer events)
    # so the benchmark cannot silently degrade into decoding nothing
    sample_events, _, _ = ethereum_transaction_decoder._decode_transaction(
        transaction=tx_data[0][0],
        tx_receipt=tx_data[0][1],
    )
    assert len(sample_events) == 4

    def run() -> None:
        for transaction, receipt in tx_data:
            ethereum_transaction_decoder._decode_transaction(
                transaction=transaction,
                tx_receipt=receipt,
            )

    benchmark(run)


@pytest.mark.benchmark
@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('ethereum_accounts', [[
    '0x4bBa290826C253BD854121346c370a9886d1bC26',
    '0x38C3f1Ab36BdCa29133d8AF7A19811D10B6CA3FC',
]])
@pytest.mark.parametrize('operation', ['read', 'redecode'])
def test_bulk_transaction_decoding(
        benchmark: Callable,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        operation: str,
) -> None:
    """Measure DB retrieval separately from the entire redecode, including event writes."""
    decoder = ethereum_transaction_decoder
    db = DBEvmTx(database)
    tx_data = _make_decodable_transactions(
        from_address=ethereum_accounts[0],
        to_address=ethereum_accounts[1],
        count=100,
        log_counts=(1, 1, 1, 1, 1, 0, 2, 3, 6, 14),
    )
    hashes = [tx.tx_hash for tx, _ in tx_data]
    with database.user_write() as cursor:
        db.add_transactions(cursor, [tx for tx, _ in tx_data], relevant_address=None)
        for tx, receipt in tx_data:
            db.add_or_ignore_receipt_data(cursor, tx.chain_id, txreceipt_to_data(receipt))

    def read() -> None:
        # The comparison runner copies this benchmark to the base checkout too.
        if hasattr(decoder, '_transaction_contexts'):
            for _ in decoder._transaction_contexts(hashes):
                pass
        else:
            for tx_hash in hashes:
                with database.conn.read_ctx() as cursor:
                    decoder._load_transaction_context(cursor, tx_hash)

    def redecode() -> None:
        decoder.decode_transaction_hashes(ignore_cache=True, tx_hashes=hashes)

    previous = logging.root.manager.disable
    logging.disable(logging.INFO)
    try:
        redecode()  # every timed iteration replaces existing events
        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == sum(
                1 + len(receipt.logs) for _, receipt in tx_data
            )
        benchmark(read if operation == 'read' else redecode)
    finally:
        logging.disable(previous)


@pytest.mark.benchmark
def test_events_filter_query_construction(benchmark: Callable) -> None:
    """Filter-query construction + SQL preparation, done per events API call"""
    def build() -> tuple:
        filter_query = EvmEventFilterQuery.make(
            from_ts=Timestamp(1600000000),
            to_ts=Timestamp(1800000000),
            assets=(A_ETH, A_USDC),
            counterparties=['uniswap-v3', 'gas'],
            location_labels=['0x9531C059098e3d194fF87FebB587aB07B30B1306'],
            limit=50,
            offset=0,
        )
        return filter_query.prepare()

    benchmark(build)


@pytest.mark.benchmark
@pytest.mark.parametrize(
    'method',
    [CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO],
    ids=['fifo', 'lifo', 'hifo'],
)
def test_bucket_lots_spend_and_basis_remaining(
        benchmark: Callable,
        method: CostBasisMethod,
) -> None:
    """DCA/staking lot tracking hot path: obtains, spends, transfers, and basis_remaining().

    Exercises incremental `_total_amount`/`_total_basis` tracking and integer heap ordering
    across 1,000 open lots and 500 spends/transfers.
    """
    settings = DBSettings(cost_basis_method=method, taxfree_after_period=31_536_000)
    base_ts = 1_700_000_000
    obtain_specs = [
        (
            f'lot_{idx}',
            FVal(f'0.{(idx % 90) + 10:02d}'),
            FVal(f'{1500 + (idx % 200) * 10}.00'),
            Timestamp(base_ts + idx * 3600),
        )
        for idx in range(1_000)
    ]
    spend_base_ts = base_ts + 1_000 * 3600
    spend_specs = [
        (FVal(f'0.{(idx % 20) + 5:02d}'), Timestamp(spend_base_ts + idx * 1800))
        for idx in range(500)
    ]

    def run() -> FVal:
        lots: BucketLots[str] = BucketLots(settings=settings)
        b0, b1 = 'main', 'staking'
        for lot_id, amount, rate, ts in obtain_specs:
            lots.obtain(
                bucket=b0,
                lot_id=lot_id,
                amount=amount,
                basis_per_unit=rate,
                timestamp=ts,
            )
        for idx, (spend_amt, ts) in enumerate(spend_specs):
            lots.spend(bucket=b0, asset=A_ETH, amount=spend_amt, timestamp=ts)
            lots.basis_remaining(b0)
            if idx % 10 == 0:
                lots.amount_remaining(b0)
                lots.transfer(source=b0, destination=b1, asset=A_ETH, amount=FVal('0.05'))
            if idx % 25 == 24:
                moved = lots.extract(source=b1, asset=A_ETH, amount=FVal('0.03'))
                lots.deposit_lots(destination=b0, moved=moved)
        return lots.basis_remaining(b0) + lots.basis_remaining(b1)

    result = benchmark(run)
    assert result > 0


@pytest.mark.benchmark
def test_hard_asset_reset(
        benchmark: Callable,
        globaldb: GlobalDBHandler,
        database: DBHandler,
) -> None:
    """Replace the asset catalog and user identifiers from the packaged database."""
    assert benchmark(globaldb.hard_reset_assets_list, user_db=database, force=True) == (True, '')


@pytest.mark.benchmark
def test_history_events_db_deserialization(benchmark: Callable, database: DBHandler) -> None:
    """Read-path deserialization of history events from SQLite (`get_history_events_internal`)."""
    db = DBHistoryEvents(database)
    events = _make_events()
    with database.user_write() as write_cursor:
        for event in events:
            db.add_history_event(write_cursor=write_cursor, event=event)

    filter_query = EvmEventFilterQuery.make()

    def run() -> int:
        with database.conn.read_ctx() as cursor:
            loaded = db.get_history_events_internal(cursor=cursor, filter_query=filter_query)
        return len(loaded)

    assert benchmark(run) == N_EVENTS


@pytest.mark.benchmark
def test_cost_basis_replay_boundary(benchmark: Callable, database: DBHandler) -> None:
    """An incremental pass only needs groups with a leg in the stale tail."""
    events = _make_events()
    events[-2].group_identifier = events[-3].group_identifier = events[-1].group_identifier
    db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        for event in events:
            db.add_history_event(write_cursor=write_cursor, event=event)

    with database.conn.read_ctx() as cursor:
        assert benchmark(
            _earliest_straddling_group_ts, cursor, events[-2].timestamp,
        ) == events[-3].timestamp


@pytest.mark.benchmark
def test_historical_balances_processing(benchmark: Callable, database: DBHandler) -> None:
    """Historical balance bucket processing over `N_EVENTS` persisted events."""
    db = DBHistoryEvents(database)
    events = _make_events()
    with database.user_write() as write_cursor:
        for event in events:
            db.add_history_event(write_cursor=write_cursor, event=event)

    def run() -> bool:
        return process_historical_balances(
            database=database,
            msg_aggregator=database.msg_aggregator,
            from_ts=TimestampMS(0),
            notify_completion=False,
        )

    assert benchmark(run) is True
