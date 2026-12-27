"""Explorer files discover parents and provide partial, address-scoped native payments."""
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.chain.decoding.decoder import decoding_lock
from rotkehlchen.chain.evm.l2_with_l1_fees.types import (
    L2WithL1FeesTransaction,
    is_l1_originated_tx,
)
from rotkehlchen.chain.evm.node_inquirer import RPC_ONLY, valid_receipt_logs
from rotkehlchen.chain.evm.transactions import RECEIPTS_QUERY_BATCH_SIZE
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.data_import.evm_csv import HASH_RE, ExplorerRow, FileResult, parse_explorer_csv
from rotkehlchen.db.constants import TX_CSV_PENDING, TX_DECODED
from rotkehlchen.db.filtering import DBMultiBytesFilter, EvmTransactionsNotDecodedFilterQuery
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import maybe_read_integer, read_integer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import (
    ChainID,
    EvmImportedInternalTransfer,
    EVMTxHash,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import get_chunks

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)
DECODE_BATCH_SIZE: Final = 500
ETHEREUM_BYZANTIUM_BLOCK: Final = 4_370_000


@dataclass
class EvmImportResult:
    files: list[FileResult] = field(default_factory=list)
    unique_hashes: int = 0
    fetched: int = 0
    failed_hashes: list[str] = field(default_factory=list)
    pending_hashes: list[str] = field(default_factory=list)
    protected_hashes: list[str] = field(default_factory=list)


class EvmTransactionsImporter:
    def __init__(self, manager: EvmManager, address: ChecksumEvmAddress) -> None:
        self.manager = manager
        self.chain_id = manager.node_inquirer.chain_id
        self.db = manager.transactions.database
        self.dbtx = manager.transactions.dbevmtx
        self.address = address
        self.result: EvmImportResult
        self.parents: dict[EVMTxHash, int] = {}

    def import_csv(self, files: list[bytes]) -> EvmImportResult:
        """Group all the files before fetching. Never record a query range for an export."""
        self.result = EvmImportResult()
        self.parents.clear()
        grouped: defaultdict[EVMTxHash, list[ExplorerRow]] = defaultdict(list)
        for index, data in enumerate(files):
            checkpoint()
            self.result.files.append(report := FileResult())
            parsed = parse_explorer_csv(data, self.address, index, report, self.chain_id)
            for tx_hash, rows in parsed.items():
                grouped[tx_hash].extend(rows)

        self.result.unique_hashes = len(grouped)
        with self.manager.transactions.wait_until_no_query_for([self.address]):
            with self.db.conn.read_ctx() as cursor:
                if cursor.execute(
                    'SELECT 1 FROM blockchain_accounts WHERE blockchain=? AND account=?',
                    (self.manager.node_inquirer.blockchain.value, self.address),
                ).fetchone() is None:
                    raise InputError(
                        f'The address {self.address} is not tracked on {self.chain_id.to_name()}.',
                    )

            processed = 0
            for chunk in get_chunks(list(grouped), n=RECEIPTS_QUERY_BATCH_SIZE):
                checkpoint()
                self._progress('fetching', processed, self.result.unique_hashes)
                self._import_batch(chunk, grouped)
                processed += len(chunk)

            self._decode_imported_parents()

        return self.result

    def _progress(
            self,
            phase: Literal['fetching', 'decoding'],
            processed: int,
            total: int,
    ) -> None:
        self.db.msg_aggregator.add_message(
            message_type=WSMessageType.PROGRESS_UPDATES,
            data={
                'subtype': str(ProgressUpdateSubType.EVM_CSV_IMPORT),
                'phase': phase,
                'processed': processed,
                'total': total,
            },
        )

    def _decode_imported_parents(self) -> None:
        """Decode just this import, even before the background scheduler starts after login.

        Check the decoded marker under the decoder lock. A concurrent sync may have picked
        up some of these hashes already. Any deferred ones remain eligible for a later sync.
        """
        decoder = self.manager.transactions_decoder
        ordered = sorted(self.parents, key=self.parents.__getitem__)
        retry_tokens = any(
            tx_hash in self.parents
            for tx_hash in self.db.pending_txs_tracker.get_token_query_deferred_hashes(
                self.manager.node_inquirer.blockchain,
            )
        )
        for index, batch in enumerate(get_chunks(ordered, n=DECODE_BATCH_SIZE)):
            checkpoint()
            self._progress('decoding', index * DECODE_BATCH_SIZE, len(ordered))
            query = EvmTransactionsNotDecodedFilterQuery.make(chain_id=self.chain_id)
            query.filters.append(DBMultiBytesFilter(and_op=True, column='C.tx_hash', values=batch))
            with decoding_lock(decoder.undecoded_tx_query_lock), RPC_ONLY.set(True):
                if len(pending := self.dbtx.get_transaction_hashes_not_decoded(query)) == 0:
                    continue
                if retry_tokens:
                    self.manager.node_inquirer.forget_token_query_failures()
                    retry_tokens = False
                try:
                    decoder.decode_transaction_hashes(ignore_cache=False, tx_hashes=pending)
                except (RemoteError, InputError, DeserializationError) as e:
                    log.warning('Could not decode %s imports: %s', self.chain_id, e)
                self.result.pending_hashes.extend(
                    str(tx_hash) for tx_hash in self.dbtx.get_transaction_hashes_not_decoded(query)
                )

    def _import_batch(
            self,
            hashes: list[EVMTxHash],
            grouped: dict[EVMTxHash, list[ExplorerRow]],
    ) -> None:
        # Keep network requests outside the write transaction and the decoder lock.
        generation = self.db.evm_transaction_generation
        with self.db.conn.read_snapshot_ctx() as cursor:
            cached = self.dbtx.get_transactions_with_receipt_headers(cursor, self.chain_id, hashes)

        missing = [tx_hash for tx_hash in hashes if tx_hash not in cached]
        missing_receipts = [h for h, (_, receipt) in cached.items() if receipt is None]
        fetched: dict[EVMTxHash, tuple[EvmTransaction, dict[str, Any]]] = {}
        with RPC_ONLY.set(True):
            if missing:
                fetched = self.manager.transactions.fetch_transaction_batch(
                    missing, allow_partial=True,
                )
            if missing_receipts:
                receipts = self.manager.transactions.fetch_receipt_batch(missing_receipts)
                for tx_hash, raw in receipts.items():
                    fetched[tx_hash] = (cached[tx_hash][0], raw)

        accepted_ids: list[int] = []
        redecode: dict[int, EVMTxHash] = {}
        with (
            decoding_lock(self.manager.transactions_decoder.undecoded_tx_query_lock),
            self.db.user_write() as cursor,
        ):
            if generation != self.db.evm_transaction_generation or missing_receipts:
                # Another sync may have replaced a parent or filled its receipt during RPC.
                cached = self.dbtx.get_transactions_with_receipt_headers(
                    cursor, self.chain_id, hashes,
                )

            for tx_hash in hashes:
                rows = grouped[tx_hash]
                tx, receipt = cached.get(tx_hash, (None, None))
                if tx is not None and receipt is not None:
                    accepted = self._accepted_rows(
                        rows, tx, receipt.contract_address, receipt.status,
                    )
                    tx_id = tx.db_id
                elif (pair := fetched.get(tx_hash)) is not None:
                    accepted = rows
                    try:
                        transaction, raw = self._validated_pair(tx_hash, pair, existing=tx)
                        contract = raw['contractAddress']
                        accepted = self._accepted_rows(
                            rows=rows,
                            tx=transaction,
                            contract=deserialize_evm_address(contract) if contract else None,
                            success=bool(raw['status']),
                        )
                        if len(accepted) == 0:
                            self.result.fetched += 1
                            continue

                        with self.db.conn.savepoint_ctx() as write_cursor:
                            if tx is None:
                                self.dbtx.add_transactions(
                                    write_cursor, [transaction], relevant_address=None,
                                )
                            tx_id = self.dbtx.add_or_ignore_receipt_data(
                                write_cursor, self.chain_id, raw,
                            )
                    except (
                            DeserializationError, KeyError, ValueError, TypeError, OverflowError,
                            sqlcipher.IntegrityError,  # pylint: disable=no-member
                    ) as e:
                        log.warning(
                            'Invalid %s RPC response for %s: %s', self.chain_id, tx_hash, e,
                        )
                        self._failed_lookup(tx_hash, accepted)
                        continue

                    self.result.fetched += 1
                else:
                    self._failed_lookup(tx_hash, rows)
                    continue

                if len(accepted) == 0:
                    continue

                self.parents[tx_hash] = accepted[0].timestamp
                accepted_ids.append(tx_id)
                cursor.execute(
                    'INSERT OR IGNORE INTO evmtx_address_mappings(tx_id, address) VALUES (?, ?)',
                    (tx_id, self.address),
                )
                new_mapping = cursor.rowcount == 1
                new_payments = self._record_rows(
                    cursor, tx_id, accepted, new_parent=new_mapping or receipt is None,
                )
                if new_mapping or new_payments:
                    redecode[tx_id] = tx_hash

            protected = self.dbtx.flag_transactions_for_redecoding(cursor, redecode, self.chain_id)
            if accepted_ids:
                # Persist the scope before releasing the lock. A background decoder can
                # pick up the batch before this import, or retry it after a restart.
                cursor.execute(
                    'INSERT OR IGNORE INTO evm_tx_mappings(tx_id, value) '
                    'SELECT identifier, ? FROM evm_transactions '
                    f'WHERE identifier IN ({",".join("?" * len(accepted_ids))}) '
                    'AND NOT EXISTS (SELECT 1 FROM evm_tx_mappings '
                    'WHERE tx_id=evm_transactions.identifier AND value=?)',
                    (TX_CSV_PENDING, *accepted_ids, TX_DECODED),
                )
            self.result.protected_hashes.extend(
                str(tx_hash) for tx_hash in hashes if tx_hash in protected
            )

    def _failed_lookup(self, tx_hash: EVMTxHash, rows: list[ExplorerRow]) -> None:
        self.result.failed_hashes.append(str(tx_hash))
        for row in rows:
            self.result.files[row.file_index].failed += 1

    def _validated_pair(
            self,
            tx_hash: EVMTxHash,
            pair: tuple[EvmTransaction, dict[str, Any]],
            existing: EvmTransaction | None,
    ) -> tuple[EvmTransaction, dict[str, Any]]:
        """Validate both RPC results before storing either part of a newly discovered parent."""
        tx, raw = pair
        # Before EIP-658 receipts carried a state root instead of a status. Match
        # DBEvmTx.add_or_ignore_receipt_data's legacy assumption for those receipts only.
        if (
            raw.get('status') is None and self.chain_id == ChainID.ETHEREUM and
            tx.block_number < ETHEREUM_BYZANTIUM_BLOCK and
            isinstance(root := raw.get('root'), str) and HASH_RE.fullmatch(root)
        ):
            raw = dict(raw, status=1)

        if (
            tx.tx_hash != tx_hash or tx.chain_id != self.chain_id or
            deserialize_evm_tx_hash(raw['transactionHash']) != tx_hash or
            maybe_read_integer(
                raw, 'blockNumber', default_value=tx.block_number,
            ) != tx.block_number or
            raw.get('status') not in (0, 1) or not valid_receipt_logs(raw['logs'], str(tx_hash)) or
            (existing is not None and existing.block_number != tx.block_number) or
            (existing is None and tx.db_id != -1)
        ):
            raise DeserializationError('Incomplete or mismatched transaction and receipt.')

        if existing is not None:
            tx = existing
        if isinstance(tx, L2WithL1FeesTransaction):
            if tx.l1_fee is not None:
                # A saved parent can already have a resolved L1 fee before its receipt arrives.
                raw = dict(raw, l1Fee=None)
            elif is_l1_originated_tx(raw):
                raw = dict(raw, l1Fee=0)
            else:
                read_integer(raw, 'l1Fee')  # reject a receipt which would leave the fee unresolved

        return tx, raw

    def _accepted_rows(
            self,
            rows: list[ExplorerRow],
            tx: EvmTransaction,
            contract: ChecksumEvmAddress | None,
            success: bool,
    ) -> list[ExplorerRow]:
        accepted = []
        for row in rows:
            report = self.result.files[row.file_index]
            if row.block != tx.block_number or row.timestamp != tx.timestamp:
                report.reject(row.line, 'Block or time does not match this chain.')
            elif report.kind == 'transactions' and self.address not in (
                tx.from_address, tx.to_address, contract,
            ):
                report.reject(row.line, 'The transaction does not involve the selected account.')
            elif row.transfer is not None and not success:
                report.skipped += 1
            else:
                accepted.append(row)
        return accepted

    def _record_rows(
            self,
            cursor: DBCursor,
            tx_id: int,
            rows: list[ExplorerRow],
            new_parent: bool,
    ) -> bool:
        """Rows arrive in file order. Count repeated payments within each file independently."""
        changed = False
        discovered: set[str] = set()
        for file_index, entries in groupby(rows, key=attrgetter('file_index')):
            report = self.result.files[file_index]
            if report.kind == 'internal':
                transfers: Counter[EvmImportedInternalTransfer] = Counter(
                    row.transfer for row in entries if row.transfer is not None
                )
                added = self.dbtx.add_internal_transfers_from_csv(cursor, tx_id, transfers)
                report.imported += added
                report.duplicates += transfers.total() - added
                changed |= added > 0
            else:
                # Several token logs can share a parent. All are discovered on its first
                # import, and the receipt decoder determines the actual number of events.
                count = sum(1 for _ in entries)
                added = 0
                if new_parent and report.kind not in discovered:
                    added = 1 if report.kind == 'transactions' else count
                    discovered.add(report.kind)
                report.imported += added
                report.duplicates += count - added

        return changed
