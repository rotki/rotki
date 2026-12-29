import logging
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any, ClassVar, get_args

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.chain.arbitrum_one.constants import ARBITRUM_ONE_GENESIS
from rotkehlchen.chain.base.constants import BASE_GENESIS
from rotkehlchen.chain.binance_sc.constants import BINANCE_SC_GENESIS
from rotkehlchen.chain.ethereum.constants import ETHEREUM_GENESIS
from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import EIGENPOD_MANAGER, POD_DEPLOYED
from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    CONSOLIDATION_REQUEST_CONTRACT,
    WITHDRAWAL_REQUEST_CONTRACT,
)
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.erc4337.constants import (
    ERC4337_ENTRYPOINTS,
    USER_OPERATION_EVENT,
)
from rotkehlchen.chain.evm.decoding.safe.constants import SAFE_EXECUTION_SUCCESS
from rotkehlchen.chain.evm.decoding.superfluid.constants import COVERAGE_PREFIX, CPT_SUPERFLUID
from rotkehlchen.chain.evm.decoding_trace import get_decoding_trace
from rotkehlchen.chain.evm.structures import EvmTransactionContext, EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import EvmAccount, string_to_evm_address
from rotkehlchen.chain.gnosis.constants import GNOSIS_GENESIS
from rotkehlchen.chain.ink.constants import INK_GENESIS
from rotkehlchen.chain.monad.constants import MONAD_GENESIS
from rotkehlchen.chain.optimism.constants import OPTIMISM_GENESIS
from rotkehlchen.chain.polygon_pos.constants import POLYGON_POS_GENESIS
from rotkehlchen.chain.robinhood.constants import ROBINHOOD_GENESIS
from rotkehlchen.chain.scroll.constants import SCROLL_GENESIS
from rotkehlchen.chain.sonic.constants import SONIC_GENESIS
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.constants import (
    EXTRAINTERNALTXPREFIX,
    TX_CSV_PENDING,
    TX_DECODED,
    TX_INTERNALS_QUERIED,
    TX_SPAM,
    InternalTxSource,
)
from rotkehlchen.db.dbtx import DBCommonTx
from rotkehlchen.db.filtering import (
    EvmTransactionsFilterQuery,
    EvmTransactionsNotDecodedFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_int_from_hex_or_int,
    deserialize_timestamp,
)
from rotkehlchen.types import (
    EVM_CHAIN_IDS_WITH_TRANSACTIONS,
    EVM_TX_RANGE_TYPES,
    SUPPORTED_CHAIN_IDS,
    SUPPORTED_EVM_CHAINS_TYPE,
    ChainID,
    ChecksumEvmAddress,
    EvmInternalTransaction,
    EvmTransaction,
    EvmTransactionAuthorization,
    EVMTxHash,
    SupportedBlockchain,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.user_messages import LocalDbProblem
from rotkehlchen.utils.hexbytes import hexstring_to_bytes

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence, ValuesView

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import EvmTxRangeType


def evm_tx_query_range_prefixes(chain: SUPPORTED_EVM_CHAINS_TYPE) -> tuple[str, str, str]:
    """The used_query_ranges prefixes whose intersection is the transaction history coverage.

    The ERC721 and ERC1155 transfer ranges (``nfttxs``, ``erc1155txs``) are left out on purpose:
    they are newer than the others, so counting them would mark every already synced account as
    not synced until they backfill.
    """
    return (
        chain.to_range_prefix('txs'),
        chain.to_range_prefix('internaltxs'),
        chain.to_range_prefix('tokentxs'),
    )


def intersect_evm_tx_query_ranges(
        ranges: Sequence[tuple[Timestamp, Timestamp] | None],
) -> tuple[Timestamp, Timestamp]:
    """The least common denominator of the normal, internal and token transaction ranges.

    A missing range means that part of the history was never queried, so the result is the empty
    range (0, 0), which callers must read as "not synced", not as "nothing to sync".
    """
    starts, ends = [], []
    for tx_range in ranges:
        if tx_range is None:
            return Timestamp(0), Timestamp(0)
        starts.append(tx_range[0])
        ends.append(tx_range[1])

    if len(starts) == 0:
        return Timestamp(0), Timestamp(0)

    return max(starts), min(ends)


class DBEvmTx(DBCommonTx[ChecksumEvmAddress, EvmTransaction, EVMTxHash, EvmTransactionsFilterQuery, EvmTransactionsNotDecodedFilterQuery]):  # noqa: E501
    # Index in the SQL result tuple where authorization fields (nonce, delegated_address) begin
    AUTHORIZATION_DATA_START_INDEX: ClassVar[int] = 13

    def add_transactions(
            self,
            write_cursor: DBCursor,
            evm_transactions: list[EvmTransaction],
            relevant_address: ChecksumEvmAddress | None,
    ) -> list[EVMTxHash]:
        """Adds evm transactions to the database. Returns list of newly-inserted tx hashes."""
        query = """
            INSERT OR IGNORE INTO evm_transactions(
              tx_hash,
              chain_id,
              timestamp,
              block_number,
              from_address,
              to_address,
              value,
              gas,
              gas_price,
              gas_used,
              input_data,
              nonce)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        self.db.evm_transaction_generation += 1
        newly_inserted: list[EVMTxHash] = []
        dirty_chains: set[ChainID] = set()
        transactions_to_redecode: defaultdict[
            SUPPORTED_CHAIN_IDS,
            dict[int, EVMTxHash],
        ] = defaultdict(dict)
        for tx in evm_transactions:
            row_id, is_new, should_redecode = self.db.write_single_tuple(
                write_cursor=write_cursor,
                tuple_type='evm_transaction',
                query=query,
                entry=(
                    tx.tx_hash,
                    tx.chain_id.serialize_for_db(),
                    tx.timestamp,
                    tx.block_number,
                    tx.from_address,
                    tx.to_address,
                    str(tx.value),
                    str(tx.gas),
                    str(tx.gas_price),
                    str(tx.gas_used),
                    tx.input_data,
                    tx.nonce,
                ),
                relevant_address=relevant_address,
            )
            if is_new:
                newly_inserted.append(tx.tx_hash)
                dirty_chains.add(tx.chain_id)
            elif (
                row_id is not None and
                should_redecode and
                tx.chain_id in EVM_CHAIN_IDS_WITH_TRANSACTIONS
            ):
                transactions_to_redecode[tx.chain_id][row_id] = tx.tx_hash

            if row_id is not None and tx.authorization_list:
                # The schema allows one row per transaction. Keep the final authorization
                # used by the delegation decoder, including a possible revocation.
                authorization = tx.authorization_list[-1]
                self.db.write_tuples(
                    write_cursor=write_cursor,
                    tuple_type='evm_transactions_authorization',
                    query='INSERT OR REPLACE INTO evm_transactions_authorizations'
                          '(tx_id, nonce, delegated_address) VALUES (?, ?, ?)',
                    tuples=[(row_id, authorization.nonce, authorization.delegated_address)],
                )

        for redecode_chain_id, transactions in transactions_to_redecode.items():
            self.flag_transactions_for_redecoding(
                write_cursor=write_cursor,
                transactions=transactions,
                chain_id=redecode_chain_id,
            )
        # Newly added transactions have no receipt yet, so mark their chains as pending.
        for dirty_chain_id in dirty_chains:
            self.db.pending_txs_tracker.mark_receipts_dirty(dirty_chain_id.to_blockchain())
        return newly_inserted

    @staticmethod
    def _get_tx_ids_with_mapping(
            cursor: DBCursor,
            tx_ids: Sequence[int],
            value: int,
    ) -> set[int]:
        """Return the subset of transaction IDs that have the given mapping value."""
        matched: set[int] = set()
        for tx_id_chunk, placeholders in get_query_chunks(list(tx_ids)):
            matched.update(row[0] for row in cursor.execute(
                f'SELECT tx_id FROM evm_tx_mappings '
                f'WHERE value=? AND tx_id IN ({placeholders})',
                (value, *tx_id_chunk),
            ))
        return matched

    @staticmethod
    def get_tx_hashes_with_event_rules(
            cursor: DBCursor,
            tx_hashes: Sequence[EVMTxHash],
            location: LocationIdentifier,
    ) -> set[bytes]:
        """Refreshing payments can reorder events. Deleting them cascades to the user's rule
        bindings, which cannot be restored by sequence index.
        """
        protected: set[bytes] = set()
        for chunk, placeholders in get_query_chunks(tx_hashes):
            protected.update(row[0] for row in cursor.execute(
                'SELECT C.tx_ref FROM chain_events_info C '
                'CROSS JOIN history_events H ON H.identifier=C.identifier '
                f'WHERE C.tx_ref IN ({placeholders}) AND H.location=? '
                'AND C.identifier IN (SELECT event_id FROM accounting_rule_events)',
                (*chunk, location),
            ))
        return protected

    def flag_transactions_for_redecoding(
            self,
            write_cursor: DBCursor,
            transactions: dict[int, EVMTxHash],
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> set[bytes]:
        """Clear decoded state except for edits, matches and event-specific rules."""
        if len(transactions) == 0:
            return set()

        decoded_tx_ids = self._get_tx_ids_with_mapping(write_cursor, list(transactions), TX_DECODED)  # noqa: E501
        if len(decoded_tx_ids) == 0:
            return set()

        location = location_from_chain_id(chain_id)
        dbevents = DBHistoryEvents(self.db)
        protected = dbevents.get_protected_tx_refs(
            cursor=write_cursor,
            tx_refs=(decoded_hashes := [transactions[tx_id] for tx_id in decoded_tx_ids]),
            location=location,
        )
        protected.update(self.get_tx_hashes_with_event_rules(
            cursor=write_cursor, tx_hashes=decoded_hashes, location=location,
        ))
        transactions_to_redecode = {
            tx_id: tx_hash for tx_id in decoded_tx_ids
            if (tx_hash := transactions[tx_id]) not in protected
        }
        if len(transactions_to_redecode) == 0:
            return protected

        for tx_hash_chunk, _ in get_query_chunks(list(transactions_to_redecode.values())):
            dbevents.delete_events_by_tx_ref(
                write_cursor=write_cursor,
                tx_refs=tx_hash_chunk,
                location=location,
                customized_handling='delete',
            )
        write_cursor.executemany(
            'DELETE FROM evm_tx_mappings WHERE tx_id=? AND value IN (?, ?)',
            [
                (tx_id, TX_DECODED, TX_SPAM)
                for tx_id in transactions_to_redecode
            ],
        )
        self.db.pending_txs_tracker.mark_decoding_dirty(chain_id.to_blockchain())
        return protected

    def add_evm_internal_transactions(
            self,
            write_cursor: DBCursor,
            transactions: list[EvmInternalTransaction],
            relevant_address: ChecksumEvmAddress | None,
            source: InternalTxSource = InternalTxSource.LEGACY,
    ) -> None:
        """Adds evm internal transactions to the database.

        source is the indexer that produced these rows and is persisted for all of them.
        It defaults to legacy for genesis/manual paths where the indexer is unknown."""
        serialized_source = source.serialize_for_db()
        tx_tuples = [(
            tx.trace_id,
            tx.from_address,
            tx.to_address,
            str(tx.value),
            str(tx.gas),
            str(tx.gas_used),
            serialized_source,
            tx.parent_tx_hash,
            tx.chain_id.serialize_for_db(),
        ) for tx in transactions]
        query = """
            INSERT OR IGNORE INTO evm_internal_transactions(
              parent_tx,
              trace_id,
              from_address,
              to_address,
              value,
              gas,
              gas_used,
              source
        ) SELECT evm_transactions.identifier, ?, ?, ?, ?, ?, ?, ? FROM evm_transactions
            WHERE tx_hash=? AND chain_id=?
        """
        self.db.write_tuples(
            write_cursor=write_cursor,
            tuple_type='evm_internal_transaction',
            query=query,
            tuples=tx_tuples,
            relevant_address=relevant_address,
        )

    def delete_evm_internal_transactions_by_parent_tx_hash(
            self,
            write_cursor: DBCursor,
            parent_tx_hash: EVMTxHash,
            chain_id: ChainID,
    ) -> None:
        """Delete all internal transactions for a single parent tx hash and chain."""
        write_cursor.execute(
            'DELETE FROM evm_internal_transactions WHERE parent_tx IN ('
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?)',
            (parent_tx_hash, chain_id.serialize_for_db()),
        )

    def delete_evm_internal_transactions_by_parent_tx_hash_and_address(
            self,
            write_cursor: DBCursor,
            parent_tx_hash: EVMTxHash,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
    ) -> None:
        """Delete internal transactions for a parent tx hash and one involved address."""
        write_cursor.execute(
            'DELETE FROM evm_internal_transactions WHERE parent_tx IN ('
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?) '
            'AND (from_address=? OR to_address=?)',
            (parent_tx_hash, chain_id.serialize_for_db(), address, address),
        )

    def refresh_partial_internal_transactions(
            self,
            cursor: DBCursor,
            chain_id: SUPPORTED_CHAIN_IDS,
            transactions: list[EvmInternalTransaction],
            source: InternalTxSource,
            address: ChecksumEvmAddress | None,
            replaced: set[EVMTxHash],
    ) -> None:
        """Reconcile address-scoped indexer results with prior imports at write time.

        Indexer pages can overlap CSVs or split identical calls across pages. Keep the
        previous count for each CSV-backed tuple until a full parent trace replaces it.
        A decoded parent may have only a receipt and no internal transactions yet.
        """
        hashes = {tx.parent_tx_hash for tx in transactions}
        decoded: dict[int, EVMTxHash] = {}
        previous: defaultdict[int, Counter[tuple[str, str, int]]] = defaultdict(Counter)
        imported: defaultdict[int, set[tuple[str, str, int]]] = defaultdict(set)
        csv_source = InternalTxSource.CSV.serialize_for_db()
        for chunk, placeholders in get_query_chunks(list(hashes)):
            for tx_id, tx_hash, marker, sender, recipient, value, origin in cursor.execute(
                'SELECT t.identifier, t.tx_hash, m.tx_id, i.from_address, i.to_address, '
                'i.value, i.source FROM evm_transactions t '
                'LEFT JOIN evm_tx_mappings m ON m.tx_id=t.identifier AND m.value=? '
                'LEFT JOIN evm_internal_transactions i ON i.parent_tx=t.identifier '
                f'WHERE t.chain_id=? AND t.tx_hash IN ({placeholders})',
                (TX_DECODED, chain_id.serialize_for_db(), *chunk),
            ):
                if marker is not None and tx_id not in decoded:
                    decoded[tx_id] = deserialize_evm_tx_hash(tx_hash)
                if recipient is not None:
                    key = (sender, recipient, int(value))
                    previous[tx_id][key] += 1
                    if origin == csv_source:
                        imported[tx_id].add(key)

        if imported:
            cursor.executemany(
                'DELETE FROM evm_internal_transactions WHERE parent_tx=? AND source=?',
                [(tx_id, csv_source) for tx_id in imported],
            )

        for tx_hash in hashes - replaced:
            if address is None:
                self.delete_evm_internal_transactions_by_parent_tx_hash(cursor, tx_hash, chain_id)
            else:
                self.delete_evm_internal_transactions_by_parent_tx_hash_and_address(
                    cursor, tx_hash, chain_id, address,
                )
        replaced.update(hashes)
        self.add_evm_internal_transactions(cursor, transactions, None, source)

        for tx_id, keys in imported.items():
            self.add_internal_transactions_from_csv(
                cursor, tx_id, {key: previous[tx_id][key] for key in sorted(keys)},
            )

        for ids, placeholders in get_query_chunks(list(decoded)):
            for tx_id, sender, recipient, value in cursor.execute(
                'SELECT parent_tx, from_address, to_address, value FROM evm_internal_transactions '
                f'WHERE parent_tx IN ({placeholders}) AND to_address IS NOT NULL',
                ids,
            ):
                previous[tx_id][sender, recipient, int(value)] -= 1

        self.flag_transactions_for_redecoding(
            write_cursor=cursor,
            transactions={
                tx_id: tx_hash for tx_id, tx_hash in decoded.items()
                if any(previous[tx_id].values())
            },
            chain_id=chain_id,
        )

    @staticmethod
    def add_internal_transactions_from_csv(
            write_cursor: DBCursor,
            parent_tx_id: int,
            transfers: Mapping[tuple[str, str, int], int],
    ) -> int:
        """Insert only occurrences missing from previous exports and indexer results.

        Reserve negative IDs per parent for CSV rows. Indexer trace IDs are nonnegative.
        Gas fields are unknown and represented by zero.
        """
        if write_cursor.execute(
            'SELECT 1 FROM evm_tx_mappings WHERE tx_id=? AND value=?',
            (parent_tx_id, TX_INTERNALS_QUERIED),
        ).fetchone() is not None:
            return 0

        trace_id = 0
        existing: Counter[tuple[str, str, int]] = Counter()
        for trace, sender, recipient, value in write_cursor.execute(
            'SELECT trace_id, from_address, to_address, value FROM evm_internal_transactions '
            'WHERE parent_tx=?',
            (parent_tx_id,),
        ):
            trace_id = min(trace_id, trace)
            existing[sender, recipient, int(value)] += 1

        rows = []
        source = InternalTxSource.CSV.serialize_for_db()
        for (sender, recipient, value), count in transfers.items():
            for _ in range(count - existing[sender, recipient, value]):
                trace_id -= 1
                rows.append((parent_tx_id, trace_id, sender, recipient, str(value), source))

        if rows:
            write_cursor.executemany(
                'INSERT INTO evm_internal_transactions('
                'parent_tx, trace_id, from_address, to_address, value, source, gas, gas_used) '
                "VALUES (?, ?, ?, ?, ?, ?, '0', '0')",
                rows,
            )
        return len(rows)

    @staticmethod
    def add_address_mapping(
            write_cursor: DBCursor,
            tx_id: int,
            address: ChecksumEvmAddress,
    ) -> bool:
        """Associate an EVM transaction with an address and return whether it is new."""
        write_cursor.execute(
            'INSERT OR IGNORE INTO evmtx_address_mappings(tx_id, address) VALUES (?, ?)',
            (tx_id, address),
        )
        return write_cursor.rowcount == 1

    @staticmethod
    def mark_csv_pending_decoding(
            write_cursor: DBCursor,
            tx_ids: Sequence[int],
    ) -> set[int]:
        """Mark undecoded CSV-imported transactions pending and return their DB identifiers."""
        if len(tx_ids) == 0:
            return set()

        decoded = DBEvmTx._get_tx_ids_with_mapping(write_cursor, tx_ids, TX_DECODED)
        undecoded = {tx_id for tx_id in tx_ids if tx_id not in decoded}
        if undecoded:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO evm_tx_mappings(tx_id, value) VALUES (?, ?)',
                [(tx_id, TX_CSV_PENDING) for tx_id in undecoded],
            )
        return undecoded

    def get_evm_internal_transactions(
            self,
            parent_tx_hash: EVMTxHash,
            blockchain: SupportedBlockchain,
            parent_tx_id: int,
            from_address: ChecksumEvmAddress | None = None,
            to_address: ChecksumEvmAddress | None = None,
    ) -> list[EvmInternalTransaction]:
        """Get all internal transactions under a parent tx for a given chain.
        Uses parent_tx_id to query directly by foreign key without joining."""
        chain_id = blockchain.to_chain_id()
        if (
            (trace := get_decoding_trace(chain_id, parent_tx_hash)) is not None and
            trace.preview_rows is not None
        ):
            return [
                tx for tx in trace.preview_rows
                if (from_address is None or tx.from_address == from_address) and
                (to_address is None or tx.to_address == to_address)
            ]

        address_filter: str = ''
        bindings: list = [parent_tx_id]
        if from_address is not None:
            address_filter += ' AND from_address=?'
            bindings.append(from_address)
        if to_address is not None:
            address_filter += ' AND to_address=?'
            bindings.append(to_address)

        query = (
            'SELECT trace_id, from_address, to_address, value, gas, gas_used, source '
            f'FROM evm_internal_transactions WHERE parent_tx=?{address_filter}'
        )
        with self.db.conn.read_ctx() as cursor:
            results = cursor.execute(query, bindings)
            transactions = []
            for result in results:
                tx = EvmInternalTransaction(
                    parent_tx_hash=parent_tx_hash,
                    chain_id=chain_id,
                    trace_id=result[0],
                    from_address=result[1],
                    to_address=result[2],
                    value=int(result[3]),
                    gas=int(result[4]),
                    gas_used=int(result[5]),
                    source=InternalTxSource.deserialize_from_db(result[6]),
                )
                transactions.append(tx)

        return transactions

    def get_transactions(
            self,
            cursor: DBCursor,
            filter_: EvmTransactionsFilterQuery,
    ) -> list[EvmTransaction]:
        """Returns a list of evm transactions optionally filtered by
        the given filter query

        This function can raise:
        - sqlcipher3.dbapi2.OperationalError if the SQL query fails due to invalid
        filtering arguments.
        """
        query, bindings = filter_.prepare()
        query, bindings = self._form_evm_transaction_dbquery(query, bindings)
        evm_transactions = []
        for row, authorizations in self._group_transactions(cursor.execute(query, bindings)):
            try:
                evm_transactions.append(self._build_evm_transaction(row, authorizations))
            except DeserializationError as e:
                self.db.msg_aggregator.add_error(
                    f'Error deserializing evm transaction from the DB. '
                    f'Skipping it. Error was: {e!s}',
                    classification=LocalDbProblem(entry=UserMessageEntry.TRANSACTION),
                )
                continue

        return evm_transactions

    def _group_transactions(
            self,
            rows: DBCursor,
    ) -> ValuesView[tuple[tuple[Any, ...], list[tuple[int, ChecksumEvmAddress]]]]:
        """Keep the first row per transaction and collect any joined authorizations."""
        grouped: dict[int, tuple[tuple[Any, ...], list[tuple[int, ChecksumEvmAddress]]]] = {}
        for row in rows:
            if (tx_id := row[12]) not in grouped:
                grouped[tx_id] = (row, [])

            if (nonce := row[self.AUTHORIZATION_DATA_START_INDEX]) is not None:
                grouped[tx_id][1].append((nonce, row[self.AUTHORIZATION_DATA_START_INDEX + 1]))

        return grouped.values()

    def get_transactions_with_receipt_headers(
            self,
            cursor: DBCursor,
            chain_id: ChainID,
            tx_hashes: Sequence[EVMTxHash],
    ) -> dict[EVMTxHash, tuple[EvmTransaction, EvmTxReceipt | None]]:
        """Load a bounded batch, including incomplete pairs, without reading any logs.

        For decoding use get_transactions_with_receipts instead. Joining logs here would
        repeat transaction input for each topic and multiply authorization rows.
        """
        query, bindings = self._form_evm_transaction_dbquery(
            f'WHERE evm_transactions.chain_id=? AND evm_transactions.tx_hash IN '
            f'({",".join(["?"] * len(tx_hashes))})',
            [chain_id.serialize_for_db(), *tx_hashes],
        )
        rows = cursor.execute(
            f'SELECT tx.*, r.contract_address, r.status, r.type FROM ({query}) AS tx '
            'LEFT JOIN evmtx_receipts AS r ON r.tx_id=tx.identifier',
            bindings,
        )
        result = {}
        for row, authorizations in self._group_transactions(rows):
            try:
                tx = self._build_evm_transaction(row, authorizations)
            except (DeserializationError, ValueError):
                # Let the single read report corrupt rows when their turn comes.
                continue

            result[tx.tx_hash] = (tx, None if row[-2] is None else EvmTxReceipt(
                tx_hash=tx.tx_hash,
                chain_id=chain_id,
                contract_address=row[-3],
                status=bool(row[-2]),
                tx_type=row[-1],
            ))
        return result

    def get_transactions_with_receipts(
            self,
            cursor: DBCursor,
            chain_id: ChainID,
            tx_hashes: Sequence[EVMTxHash],
    ) -> dict[EVMTxHash, EvmTransactionContext]:
        """Load only complete local pairs with their logs from one snapshot."""
        result = {}
        receipts = {}
        for tx, receipt in self.get_transactions_with_receipt_headers(
            cursor, chain_id, tx_hashes,
        ).values():
            if receipt is None:
                continue

            receipts[tx.db_id] = receipt
            result[tx.tx_hash] = EvmTransactionContext(tx, receipt)

        if receipts:
            self._load_receipt_logs(cursor, receipts)

        return result

    @staticmethod
    def delete_query_ranges(
            write_cursor: DBCursor,
            chains: Sequence[SUPPORTED_EVM_CHAINS_TYPE],
            range_types: Sequence[EvmTxRangeType] = EVM_TX_RANGE_TYPES,
    ) -> None:
        """Delete the given query ranges of all addresses in the given chains"""
        write_cursor.executemany(
            'DELETE FROM used_query_ranges WHERE name LIKE ? ESCAPE ?;',
            [
                (f'{chain.to_range_prefix(range_type)}\\_%', '\\')
                for chain in chains for range_type in range_types
            ],
        )

    def delete_evm_transaction_data(
            self,
            write_cursor: DBCursor,
            chain: SUPPORTED_EVM_CHAINS_TYPE | None = None,
            tx_hash: EVMTxHash | None = None,
    ) -> None:
        """Deletes evm transaction related data from the DB.
        Either all data, data related to a single chain or a single chain/tx_hash only"""
        self.db.evm_transaction_generation += 1
        self.db.evm_transaction_purge_generation += 1
        delete_query = 'DELETE FROM evm_transactions'
        delete_bindings = ()
        if chain is not None:
            chains = [chain]
            delete_query += ' WHERE chain_id = ?'
            delete_bindings = (chain.to_chain_id().serialize_for_db(),)    # type: ignore[assignment]
        else:
            chains = get_args(SUPPORTED_EVM_CHAINS_TYPE)  # type: ignore[assignment]
        if tx_hash is not None:
            delete_query += f' {"WHERE" if len(delete_bindings) == 0 else "AND"} tx_hash=?'
            delete_bindings += (tx_hash,)  # type: ignore

        else:  # for entire chains, clear ranges
            self.delete_query_ranges(write_cursor=write_cursor, chains=chains)
            prefix = COVERAGE_PREFIX if chain is None else (
                f'{COVERAGE_PREFIX}{chain.to_chain_id().value}:'
            )
            write_cursor.execute('DELETE FROM key_value_cache WHERE name GLOB ?', (prefix + '*',))
            if write_cursor.rowcount:
                mark_stale_from_ts(write_cursor, 0)

        write_cursor.execute(delete_query, delete_bindings)  # finally delete transactions

    def has_pending_transactions(
            self,
            chain_id: ChainID,
            address: ChecksumEvmAddress,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> bool:
        """Include transactions without receipts and those invalidated by a new address mapping.
        A successful decode task can leave either pending, so check the same window after it runs.
        """
        with self.db.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT 1 FROM evm_transactions t '
                'JOIN evmtx_address_mappings m ON m.tx_id=t.identifier '
                'WHERE t.chain_id=? AND m.address=? AND t.timestamp BETWEEN ? AND ? '
                'AND NOT EXISTS (SELECT 1 FROM evm_tx_mappings d '
                'WHERE d.tx_id=t.identifier AND d.value=?) LIMIT 1',
                (chain_id.serialize_for_db(), address, from_timestamp, to_timestamp, TX_DECODED),
            ).fetchone() is not None

    def get_transaction_hashes_no_receipt(
            self,
            tx_filter_query: EvmTransactionsFilterQuery | None,
            limit: int | None,
    ) -> list[EVMTxHash]:
        querystr = 'SELECT DISTINCT evm_transactions.tx_hash FROM evm_transactions '
        bindings = ()
        if tx_filter_query is not None:
            filter_query, bindings = tx_filter_query.prepare(with_order=False, with_pagination=False)  # type: ignore  # noqa: E501
            querystr += filter_query + ' AND '
        else:
            querystr += ' WHERE '

        querystr += 'evm_transactions.identifier NOT IN (SELECT tx_id from evmtx_receipts)'
        if limit is not None:
            querystr += 'LIMIT ?'
            bindings = (*bindings, limit)  # type: ignore

        hashes = []
        with self.db.conn.read_ctx() as cursor:
            for entry in cursor.execute(querystr, bindings):
                try:
                    hashes.append(deserialize_evm_tx_hash(entry[0]))
                except DeserializationError as e:
                    log.debug(f'Got error {e!s} while deserializing tx_hash {entry[0]} from the DB')  # noqa: E501

        return hashes

    def deserialize_tx_hash_from_db(self, raw_tx_hash: bytes) -> EVMTxHash:
        """Given a raw tx hash from the DB, deserialize it to an EVMTxHash"""
        return deserialize_evm_tx_hash(raw_tx_hash)

    def _get_txs_not_decoded_column_and_query(self) -> tuple[str, str]:
        return 'C.tx_hash', (
            'evmtx_receipts AS A LEFT JOIN evm_transactions AS C ON A.tx_id=C.identifier '
        )

    def add_or_ignore_receipt_data(
            self,
            write_cursor: DBCursor,
            chain_id: ChainID,
            data: dict[str, Any],
    ) -> int:
        """Add tx receipt data as they are returned by the chain to the DB

        Also need to provide the chain id.

        This assumes the transaction is already in the DB. If the receipt data
        is already in the DB do nothing.

        Returns the db identifier of the transaction corresponding to this receipt.
        May raise:
        - Key Error if any of the expected fields are missing
        - DeserializationError if there is a problem deserializing a value
        - sqlcipher3.dbapi2.IntegrityError if the transaction hash is not in the DB:
        """
        tx_hash_b = hexstring_to_bytes(data['transactionHash'])
        # some nodes miss the type field for older non EIP1559 transactions. So assume legacy (0)
        tx_type = deserialize_int_from_hex_or_int(data.get('type', '0x0'), location='receipt data insertion')  # noqa: E501
        status = data.get('status', 1)  # status may be missing for older txs. Assume 1.
        serialized_chain_id = chain_id.serialize_for_db()
        if status is None:
            status = 1

        contract_address = deserialize_evm_address(data['contractAddress']) if data['contractAddress'] else None  # noqa: E501
        tx_id = write_cursor.execute(
            'SELECT identifier from evm_transactions WHERE tx_hash=? AND chain_id=?',
            (tx_hash_b, serialized_chain_id),
        ).fetchone()[0]

        try:
            write_cursor.execute(
                'INSERT INTO evmtx_receipts (tx_id, contract_address, status, type) '
                'VALUES(?, ?, ?, ?) ',
                (tx_id, contract_address, status, tx_type),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            if 'UNIQUE constraint failed: evmtx_receipts.tx_id' not in str(e):
                log.error(f'Failed to insert transaction {tx_id} receipt to the DB due to {e!s}')
                raise
            return tx_id  # otherwise something else added the receipt so we continue

        # a new receipt was just added, so this tx is now pending decoding
        self.db.pending_txs_tracker.mark_decoding_dirty(chain_id.to_blockchain())
        topic_tuples = []
        for log_entry in data['logs']:
            write_cursor.execute(
                'INSERT INTO evmtx_receipt_logs (tx_id, log_index, data, address) '
                'VALUES(? ,? ,? ,?)',
                (
                    tx_id,
                    log_entry['logIndex'],
                    hexstring_to_bytes(log_entry['data']),
                    (address := deserialize_evm_address(log_entry['address'])),
                ),
            )
            log_id = write_cursor.lastrowid
            for idx, topic in enumerate(log_entry['topics']):
                topic_tuples.append((
                    log_id,
                    hexstring_to_bytes(topic),
                    idx,
                ))
            if (
                address == EIGENPOD_MANAGER and chain_id == ChainID.ETHEREUM and status == 1 and
                len(log_entry['topics']) == 3 and
                hexstring_to_bytes(log_entry['topics'][0]) == POD_DEPLOYED
            ):
                # Backfilling a receipt can verify a deployment whose events already exist.
                DBHistoryEvents(self.db).mark_events_stale_by_query(
                    write_cursor=write_cursor,
                    query=(
                        'SELECT h.timestamp FROM history_events h '
                        'JOIN chain_events_info c ON c.identifier=h.identifier '
                        'WHERE c.tx_ref=? AND c.address=? AND h.location=?'
                    ),
                    bindings=(tx_hash_b, address, LOCATION_ETHEREUM),
                )

        if len(topic_tuples) != 0:
            write_cursor.executemany(
                'INSERT INTO evmtx_receipt_log_topics (log, topic, topic_index) '
                'VALUES(? ,? ,?)',
                topic_tuples,
            )

        return tx_id

    def get_receipt(
            self,
            cursor: DBCursor,
            tx_hash: EVMTxHash,
            chain_id: ChainID,
    ) -> EvmTxReceipt | None:
        """Get the evm receipt for the given tx_hash and chain id"""
        if (result := cursor.execute(
            'SELECT T.identifier, R.contract_address, R.status, R.type '
            'FROM evm_transactions AS T INNER JOIN evmtx_receipts AS R ON T.identifier=R.tx_id '
            'WHERE T.tx_hash=? AND T.chain_id=?',
            (tx_hash, chain_id.serialize_for_db()),
        ).fetchone()) is None:
            return None

        tx_id = result[0]
        tx_receipt = EvmTxReceipt(
            tx_hash=tx_hash,
            chain_id=chain_id,
            contract_address=result[1],
            status=bool(result[2]),  # works since value is either 0 or 1
            tx_type=result[3],
        )

        self._load_receipt_logs(cursor, {tx_id: tx_receipt})
        return tx_receipt

    @staticmethod
    def _load_receipt_logs(cursor: DBCursor, receipts: dict[int, EvmTxReceipt]) -> None:
        """Stream ordered topics directly into their logs. (tx_id, log_index) is unique."""
        for tx_id, log_index, data, address, topic in cursor.execute(
            'SELECT L.tx_id, L.log_index, L.data, L.address, T.topic '
            'FROM evmtx_receipt_logs AS L '
            'LEFT JOIN evmtx_receipt_log_topics AS T ON L.identifier=T.log '
            f'WHERE L.tx_id IN ({",".join(["?"] * len(receipts))}) '
            'ORDER BY L.tx_id, L.log_index, T.topic_index',
            tuple(receipts),
        ):
            receipt = receipts[tx_id]
            if topic is None and address not in (
                CONSOLIDATION_REQUEST_CONTRACT,
                WITHDRAWAL_REQUEST_CONTRACT,
            ):
                log.debug(
                    'Ignoring anonymous tx log in %s at %s', receipt.tx_hash, receipt.chain_id,
                )
                continue

            if not receipt.logs or receipt.logs[-1].log_index != log_index:
                receipt.logs.append(EvmTxReceiptLog(
                    log_index=log_index,
                    data=data,
                    address=string_to_evm_address(address),
                ))

            if topic is not None:
                receipt.logs[-1].topics.append(topic)

    def delete_transactions(
            self,
            write_cursor: DBCursor,
            address: ChecksumEvmAddress,
            chain: SUPPORTED_EVM_CHAINS_TYPE,
    ) -> None:
        """Delete all of the particular evm chain transactions related data
        to the given address from the DB.

        So transactions, receipts, logs and decoded events, except for those
        whose events are customized.
        """
        dbevents = DBHistoryEvents(self.db)
        chain_id = chain.to_chain_id()
        chain_id_serialized = chain_id.serialize_for_db()
        self.db.evm_transaction_purge_generation += 1
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (f'{COVERAGE_PREFIX}{chain_id.value}:{address}',),
        )
        if write_cursor.rowcount:
            mark_stale_from_ts(write_cursor, 0)

        # A CFA transaction can be indexed solely under the sender even when both
        # wallets are tracked. Preserve the other endpoint's evidence before deletion.
        write_cursor.execute(
            """INSERT OR IGNORE INTO evmtx_address_mappings(tx_id, address)
            SELECT t.identifier, a.account FROM chain_events_info c
            JOIN history_events h ON h.identifier=c.identifier
            JOIN evm_transactions t ON t.tx_hash=c.tx_ref AND t.chain_id=?
            JOIN blockchain_accounts a ON a.blockchain=? AND a.account!=?
            WHERE c.counterparty=? AND h.location=? AND json_valid(h.extra_data)
            AND a.account=CASE
                WHEN json_extract(h.extra_data, '$.sender')=?
                    THEN json_extract(h.extra_data, '$.receiver')
                WHEN json_extract(h.extra_data, '$.receiver')=?
                    THEN json_extract(h.extra_data, '$.sender')
            END""",
            (chain_id_serialized, chain.value, address, CPT_SUPERFLUID,
             location_from_chain_id(chain_id), address, address),
        )
        write_cursor.executemany(
            'DELETE FROM used_query_ranges WHERE name=?;',
            [
                (f'{chain.to_range_prefix(range_type)}_{address}',)
                for range_type in EVM_TX_RANGE_TYPES
            ],
        )
        # Get all tx_hashes that are touched by this address and no other address for the chain
        result = write_cursor.execute(
            'SELECT A.tx_hash, A.identifier from evmtx_address_mappings AS B INNER JOIN '
            'evm_transactions AS A ON A.identifier=B.tx_id WHERE B.address=? AND A.chain_id=? '
            'AND B.tx_id NOT IN (SELECT tx_id from evmtx_address_mappings WHERE address!=? '
            'AND chain_id=?)',
            (address, chain_id_serialized, address, chain_id_serialized),
        )
        tx_hashes = []
        tx_ids = []
        for tx_hash, tx_id in result:
            tx_hashes.append(deserialize_evm_tx_hash(tx_hash))
            tx_ids.append(tx_id)

        genesis_tx_id = None
        if len(tx_hashes) == 0:
            # Need to handle the genesis tx separately since our single genesis tx contains
            # multiple genesis transactions from multiple addresses.
            genesis_tx_id = write_cursor.execute(
                'SELECT tx_id FROM evmtx_address_mappings AS M LEFT JOIN evm_transactions AS T '
                'ON T.identifier=M.tx_id WHERE T.tx_hash=? AND T.chain_id=?',
                (GENESIS_HASH, chain_id_serialized),
            ).fetchone()
            if genesis_tx_id is None:
                return
            genesis_tx_id = genesis_tx_id[0]

        dbevents.delete_events_by_tx_ref(
            write_cursor=write_cursor,
            tx_refs=tx_hashes,
            location=location_from_chain_id(chain_id),
        )
        # Delete genesis tx events related to the provided address
        dbevents.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause=(
                'WHERE identifier IN (SELECT H.identifier from history_events H '
                'INNER JOIN chain_events_info C ON H.identifier=C.identifier '
                'WHERE C.tx_ref=? AND H.location_label=?)'
            ),
            where_bindings=(GENESIS_HASH, address),
        )
        genesis_events_count = write_cursor.execute(
            'SELECT COUNT (*) FROM history_events H INNER JOIN chain_events_info C'
            ' WHERE H.identifier=C.identifier and C.tx_ref=?',
            (GENESIS_HASH,),
        ).fetchone()[0]
        if genesis_events_count == 0:
            # If there are no more events in the genesis tx, delete it
            tx_hashes.append(GENESIS_HASH)
            if genesis_tx_id is not None:
                tx_ids.append(genesis_tx_id)

        self.db.evm_transaction_generation += 1
        # Now delete all relevant transactions. By deleting all relevant transactions all tables
        # are cleared thanks to cascading (except for history_events which was cleared above)
        write_cursor.executemany(
            'DELETE FROM evm_transactions WHERE tx_hash=? AND chain_id=? AND tx_hash NOT IN (SELECT tx_ref FROM chain_events_info)',  # noqa: E501
            [(x, chain_id_serialized) for x in tx_hashes],
        )
        # Delete all remaining evm_tx_mappings so decoding can happen again
        write_cursor.executemany(
            'DELETE FROM evm_tx_mappings WHERE tx_id=? AND value IN (?, ?, ?)',
            [(x, TX_DECODED, TX_SPAM, TX_INTERNALS_QUERIED) for x in tx_ids],
        )
        # remaining txs had their decoded marker removed -> pending decoding again
        self.db.pending_txs_tracker.mark_decoding_dirty(chain)
        # Delete any key_value_cache entries
        write_cursor.executemany(
            'DELETE FROM key_value_cache WHERE name LIKE ?',
            [(f'{EXTRAINTERNALTXPREFIX}_{chain_id.value}_%_{tx_hash!s}',) for tx_hash in tx_hashes],  # noqa: E501
        )

    def get_queried_range(
            self,
            cursor: DBCursor,
            address: ChecksumEvmAddress,
            chain: SUPPORTED_EVM_CHAINS_TYPE,
    ) -> tuple[Timestamp, Timestamp]:
        """Gets the most conservative range that was queried for the
        transactions of an address for a specific evm chain

        That means the least common denominator of normal, internal and token transactions
        """
        ranges = [
            self.db.get_used_query_range(cursor, f'{prefix}_{address}')
            for prefix in evm_tx_query_range_prefixes(chain)
        ]
        return intersect_evm_tx_query_ranges(ranges)

    def get_max_genesis_trace_id(self, chain_id: ChainID) -> int:
        """Get the max trace id of genesis internal transactions from the database.
        If no internal transactions were found, returns 0 (zero)."""
        with self.db.conn.read_ctx() as cursor:
            trace_id, = cursor.execute(
                'SELECT MAX(trace_id) from evm_internal_transactions AS ITX '
                'INNER JOIN evm_transactions AS TX ON ITX.parent_tx=TX.identifier '
                'WHERE TX.tx_hash=? and chain_id=?',
                (GENESIS_HASH, chain_id.serialize_for_db()),
            ).fetchone()
        return trace_id if trace_id is not None else 0

    def get_or_create_genesis_transaction(
            self,
            account: ChecksumEvmAddress,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> EvmTransaction:
        with self.db.conn.read_ctx() as cursor:
            tx_in_db = self.get_transactions(
                cursor=cursor,
                filter_=EvmTransactionsFilterQuery.make(
                    tx_hash=GENESIS_HASH,
                    accounts=[EvmAccount(address=account)],
                    chain_id=chain_id,
                ),
            )
        if len(tx_in_db) == 1:
            tx = tx_in_db[0]
        else:
            if chain_id == ChainID.ETHEREUM:
                timestamp = ETHEREUM_GENESIS
            elif chain_id == ChainID.OPTIMISM:
                timestamp = OPTIMISM_GENESIS
            elif chain_id == ChainID.ARBITRUM_ONE:
                timestamp = ARBITRUM_ONE_GENESIS
            elif chain_id == ChainID.BASE:
                timestamp = BASE_GENESIS
            elif chain_id == ChainID.GNOSIS:
                timestamp = GNOSIS_GENESIS
            elif chain_id == ChainID.SCROLL:
                timestamp = SCROLL_GENESIS
            elif chain_id == ChainID.BINANCE_SC:
                timestamp = BINANCE_SC_GENESIS
            elif chain_id == ChainID.MONAD:
                timestamp = MONAD_GENESIS
            elif chain_id == ChainID.SONIC:
                timestamp = SONIC_GENESIS
            elif chain_id == ChainID.ROBINHOOD:
                timestamp = ROBINHOOD_GENESIS
            elif chain_id == ChainID.INK:
                timestamp = INK_GENESIS
            else:
                timestamp = POLYGON_POS_GENESIS
            tx = EvmTransaction(
                chain_id=chain_id,
                timestamp=timestamp,
                block_number=0,
                tx_hash=GENESIS_HASH,
                from_address=ZERO_ADDRESS,
                to_address=None,
                value=0,
                gas=0,
                gas_price=0,
                gas_used=0,
                input_data=b'',
                nonce=0,
            )
            with self.db.user_write() as cursor:
                self.add_transactions(
                    write_cursor=cursor,
                    evm_transactions=[tx],
                    relevant_address=account,
                )
        return tx

    def _form_evm_transaction_dbquery(self, query: str, bindings: list[Any]) -> tuple[str, list]:
        """Constructs SQL query and bindings for EVM transactions with authorization data"""
        base_select = (
            'SELECT evm_transactions.tx_hash, evm_transactions.chain_id, '
            'timestamp, block_number, from_address, to_address, value, evm_transactions.gas, '
            'gas_price, evm_transactions.gas_used, input_data, evm_transactions.nonce, '
            'identifier, auth.nonce AS auth_nonce, auth.delegated_address '
            'FROM evm_transactions LEFT JOIN evm_transactions_authorizations AS auth '
            'ON evm_transactions.identifier = auth.tx_id '
        )
        return f'{base_select} {query}', bindings

    def _build_evm_transaction(self, result: tuple[Any, ...], authorization_list_result: list[tuple[int, ChecksumEvmAddress]]) -> EvmTransaction:  # noqa: E501
        """Construct an EvmTransaction from db query result.

        `result` is a tuple containing core transaction fields from the `evm_transactions` table.
        The `authorization_list_result` is a list of (nonce, delegated_address) tuples from the
        `evm_transaction_authorizations` table.

        May raise:
        - DeserializationError
        """
        return EvmTransaction(
            tx_hash=deserialize_evm_tx_hash(result[0]),
            chain_id=ChainID.deserialize_from_db(result[1]),
            timestamp=deserialize_timestamp(result[2]),
            block_number=result[3],
            from_address=result[4],
            to_address=result[5],
            value=int(result[6]),
            gas=int(result[7]),
            gas_price=int(result[8]),
            gas_used=int(result[9]),
            input_data=result[10],
            nonce=result[11],
            db_id=result[12],
            authorization_list=None if len(authorization_list_result) == 0 else [
                EvmTransactionAuthorization(nonce=entry[0], delegated_address=entry[1])
                for entry in authorization_list_result
            ],
        )

    @staticmethod
    def _own_transaction_condition(
            cursor: DBCursor,
            chain_id: SUPPORTED_CHAIN_IDS,
            sent_to_account: bool = False,
    ) -> tuple[str, list[Any]]:
        """The condition telling whether the transaction ``T`` was made by a tracked account.

        That is if a tracked account sent it, or if a tracked smart account executed it, see
        executed_by_smart_account.

        With ``sent_to_account`` a transaction sent to a tracked account also counts, for
        transactions stored without their receipt. A Safe only executes what its owners signed
        and a plain account runs no code. Any other tracked contract that others can call, or an
        EIP-7702 account delegated to such code, would be wrongly counted.
        """
        accounts = [row[0] for row in cursor.execute(
            'SELECT account FROM blockchain_accounts WHERE blockchain=?',
            (chain_id.to_blockchain().value,),
        )]
        if len(accounts) == 0:
            return '0', []

        marks = ','.join('?' * len(accounts))
        entrypoint_marks = ','.join('?' * len(ERC4337_ENTRYPOINTS))
        # separate EXISTS for the Safe and the entrypoint logs, so both look the logs up by the
        # (address, tx_id) index instead of reading every log of the transaction
        condition = (
            f'(T.from_address IN ({marks}) OR '
            f'{f"T.to_address IN ({marks}) OR " if sent_to_account else ""}EXISTS(SELECT 1 '
            'FROM evmtx_receipt_logs AS SL '
            'INNER JOIN evmtx_receipt_log_topics AS ST ON ST.log=SL.identifier '
            f'WHERE SL.address IN ({marks}) AND SL.tx_id=T.identifier AND ST.topic_index=0 '
            'AND ST.topic=?) OR EXISTS(SELECT 1 FROM evmtx_receipt_logs AS SL '
            'INNER JOIN evmtx_receipt_log_topics AS ST ON ST.log=SL.identifier '
            f'WHERE SL.address IN ({entrypoint_marks}) AND SL.tx_id=T.identifier '
            f'AND ST.topic_index=2 AND ST.topic IN ({marks}) AND EXISTS(SELECT 1 '
            'FROM evmtx_receipt_log_topics AS T0 WHERE T0.log=SL.identifier '
            'AND T0.topic_index=0 AND T0.topic=?)))'
        )
        return condition, [
            *accounts,
            *(accounts if sent_to_account else []),
            *accounts,
            SAFE_EXECUTION_SUCCESS,
            *ERC4337_ENTRYPOINTS,
            *(bytes(12) + hexstring_to_bytes(account) for account in accounts),
            USER_OPERATION_EVENT,
        ]

    def user_sent_transaction_with_logs_of(
            self,
            cursor: DBCursor,
            address: ChecksumEvmAddress,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> bool:
        """Check if any tracked account made a transaction in which the contract emitted a log.
        A transaction executed by a tracked smart account counts as made by it."""
        condition, bindings = self._own_transaction_condition(cursor=cursor, chain_id=chain_id)
        return cursor.execute(
            # each transaction once, since an airdrop emits hundreds of logs in it
            'SELECT EXISTS(SELECT 1 FROM (SELECT DISTINCT tx_id FROM evmtx_receipt_logs '
            'WHERE address=?) AS L INNER JOIN evm_transactions AS T ON T.identifier=L.tx_id '
            f'WHERE T.chain_id=? AND {condition})',
            (address, chain_id.serialize_for_db(), *bindings),
        ).fetchone()[0] == 1

    def is_own_transaction(
            self,
            cursor: DBCursor,
            tx_hash: EVMTxHash,
            chain_id: SUPPORTED_CHAIN_IDS,
    ) -> bool:
        """Check if the transaction is stored and was made by a tracked account, also through a
        tracked smart account. The transactions of an account are stored without their receipt,
        so one sent to a tracked account counts too, see _own_transaction_condition."""
        condition, bindings = self._own_transaction_condition(
            cursor=cursor,
            chain_id=chain_id,
            sent_to_account=True,
        )
        return cursor.execute(
            'SELECT EXISTS(SELECT 1 FROM evm_transactions AS T '
            f'WHERE T.tx_hash=? AND T.chain_id=? AND {condition})',
            (tx_hash, chain_id.serialize_for_db(), *bindings),
        ).fetchone()[0] == 1

    def count_evm_transactions(self, chain_id: SUPPORTED_CHAIN_IDS) -> int:
        """Counts the number of unique evm transactions in the requested chain"""
        query, bindings = EvmTransactionsFilterQuery.make(
            chain_id=chain_id,
        ).prepare(with_pagination=False)
        query = 'SELECT COUNT(DISTINCT evm_transactions.tx_hash) FROM evm_transactions ' + query
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(query, bindings)
            return cursor.fetchone()[0]

    def get_transaction_block_by_hash(self, cursor: DBCursor, tx_hash: EVMTxHash) -> int | None:
        """Return the block number of a transaction"""
        cursor.execute('SELECT block_number FROM evm_transactions WHERE tx_hash=?', (tx_hash,))
        if (result := cursor.fetchone()) is None:
            return None
        return result[0]

    def count_transactions_in_range(
            self,
            chain_id: SUPPORTED_CHAIN_IDS,
            from_ts: Timestamp,
            to_ts: Timestamp,
    ) -> int:
        """Return the number of transactions between from_ts and to_ts for a given chain"""
        with self.db.conn.read_ctx() as cursor:
            cursor.execute(
                'SELECT COUNT(*) FROM evm_transactions WHERE chain_id = ? AND timestamp BETWEEN ? AND ?',  # noqa: E501
                (chain_id.serialize_for_db(), from_ts, to_ts),
            )
            return cursor.fetchone()[0]
