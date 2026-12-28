import logging
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager, nullcontext, suppress
from threading import Semaphore
from typing import TYPE_CHECKING, Final, Literal

from more_itertools import peekable

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.chain.discovery import discover_submodules
from rotkehlchen.chain.solana.types import SolanaTransaction
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import TX_CSV_PENDING, TX_DECODED, TX_SPAM
from rotkehlchen.db.dbtx import DBCommonTx
from rotkehlchen.db.history_events import (
    HISTORY_EVENT_BULK_BATCH_SIZES,
    DBHistoryEvents,
    iter_fixed_size_batches,
)
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import ConversionError, DeserializationError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.mixins.customizable_date import CustomizableDateMixin

from .constants import CPT_GAS
from .tools import BaseDecoderTools
from .types import CounterpartyDetails, DecodingRulesBase

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence

    from rotkehlchen.assets.asset import AssetWithOracles
    from rotkehlchen.chain.solana.rpc import Signature
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import (
        EvmTransactionsNotDecodedFilterQuery,
        SolanaTransactionsNotDecodedFilterQuery,
    )
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.premium.premium import Premium
    from rotkehlchen.types import (
        EvmTransaction,
        EVMTxHash,
    )

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Number of decoded transactions whose event writes are flushed to the DB in a single
# write transaction during batch decoding. Bounds both the work lost if decoding dies
# mid-batch and the size of the buffered payload, while amortizing the per-commit cost
# (the dominant DB overhead of the decode loop) over the whole batch.
EVENT_WRITES_BATCH_SIZE: Final = 25
# Lookups made while flushing a write buffer only use these precomputed IN-list sizes, so
# varying buffer contents reuse a bounded set of cached SQLite statements.
IGNORED_ACTIONS_LOOKUP_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: f'SELECT identifier FROM ignored_actions WHERE identifier IN ({",".join(["?"] * size)})'
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}
KEY_VALUE_CACHE_LOOKUP_SQL_BY_SIZE: Final[dict[int, str]] = {
    size: f'SELECT name FROM key_value_cache WHERE name IN ({",".join(["?"] * size)})'
    for size in HISTORY_EVENT_BULK_BATCH_SIZES
}


@contextmanager
def decoding_lock(lock: Semaphore) -> Generator[None]:
    """Acquire the decoder lock cooperatively, releasing it if cancellation wins the race."""
    checkpoint()
    while not lock.acquire(timeout=0.1):
        checkpoint()
    try:
        checkpoint()
        yield
    finally:
        lock.release()


class TransactionDecoder[
        T_Transaction: 'SolanaTransaction | EvmTransaction',
        T_DecodingRules: DecodingRulesBase,
        T_DecoderInterface,
        T_TxHash: 'EVMTxHash | Signature',
        T_Event: 'HistoryBaseEntry',
        T_TransactionDecodingContext,
        T_DecoderTools: BaseDecoderTools,
        T_DBTx: DBCommonTx,
        T_EventFilterQuery,
        T_TxNotDecodedFilterQuery: EvmTransactionsNotDecodedFilterQuery | SolanaTransactionsNotDecodedFilterQuery,  # noqa: E501
](ABC):
    def __init__(
            self,
            database: DBHandler,
            dbtx: T_DBTx,
            tx_mappings_table: Literal['evm_tx_mappings', 'solana_tx_mappings'],
            chain_name: str,
            value_asset: AssetWithOracles,
            rules: T_DecodingRules,
            misc_counterparties: list[CounterpartyDetails],
            base_tools: T_DecoderTools,
            premium: Premium | None = None,
            possible_decoding_exceptions: tuple[type[Exception], ...] | None = None,
            undecoded_tx_query_lock: Semaphore | None = None,
    ) -> None:
        """Initialize a transaction decoder module for a particular blockchain.

        `value_asset` is the asset that is normally transferred at value transfers
        and the one that is spent for gas in this chain

        `misc_counterparties` is a list of counterparties not associated with any specific
        decoder that should be included for this decoder modules.

        `premium` is the Premium object for checking user limits
        """
        self.database = database
        self.dbtx = dbtx
        self.tx_mappings_table = tx_mappings_table
        self.premium = premium
        self.misc_counterparties = [CounterpartyDetails(identifier=CPT_GAS, label='gas', icon='lu-flame')] + misc_counterparties  # noqa: E501
        self.msg_aggregator = database.msg_aggregator
        self.chain_name = chain_name
        self.chain_modules_root = f'rotkehlchen.chain.{self.chain_name}.modules'
        self.dbevents = DBHistoryEvents(self.database)
        self.base = base_tools
        self.value_asset = value_asset
        self.rules = rules
        self.decoders: dict[str, T_DecoderInterface] = {}
        self.possible_decoding_exceptions: tuple[type[Exception], ...] = (
            UnknownAsset,
            WrongAssetType,
            DeserializationError,
            IndexError,
            ValueError,
            ConversionError,
            RemoteError,
        )
        if possible_decoding_exceptions is not None:
            self.possible_decoding_exceptions += possible_decoding_exceptions

        # Add the built-in decoders
        self._add_builtin_decoders(self.rules)
        # Recursively check all submodules to get all decoder address mappings and rules
        self.rules += self._initialize_decoders()
        self.undecoded_tx_query_lock = undecoded_tx_query_lock or Semaphore()

    def get_all_counterparties(self) -> set[CounterpartyDetails]:
        """Return all known counterparties for this decoder instance."""
        return set(self.rules.all_counterparties).union(self.misc_counterparties)

    @abstractmethod
    def _add_builtin_decoders(self, rules: T_DecodingRules) -> None:
        """Adds decoders that should be built-in for every decoding run

        Think: Perhaps we can move them under a specific directory and use the
        normal loading?
        """

    @abstractmethod
    def _add_single_decoder(
            self,
            class_name: str,
            decoder_class: type[T_DecoderInterface],
            rules: T_DecodingRules,
    ) -> None:
        """Initialize a single decoder, add it to the set of decoders to use
        and append its rules to the passed rules
        """

    @staticmethod
    @abstractmethod
    def _load_default_decoding_rules() -> T_DecodingRules:
        """Return a fresh rules object with all chain-specific defaults."""

    def _initialize_decoders(self) -> T_DecodingRules:
        """Instantiate the decoder of every module under the chain's modules root and merge
        their rules.
        May raise:
         - ModuleLoadingError if a decoder is registered more than once
         - ImportError for unexpected import failures while loading submodules
        """
        rules = self._load_default_decoding_rules()
        for relative_name, submodule in discover_submodules(self.chain_modules_root, 'decoder'):
            # transform the module path to the decoder class name and find it if it exists
            class_name = ''.join(
                part.capitalize() for part in relative_name.translate({ord('.'): None}).split('_')
            )
            if (submodule_decoder := getattr(submodule, f'{class_name}Decoder', None)):
                self._add_single_decoder(class_name=class_name, decoder_class=submodule_decoder, rules=rules)  # noqa: E501

        return rules

    def _reload_single_decoder(self, cursor: DBCursor, decoder: T_DecoderInterface) -> None:
        """Reload data for a single decoder"""
        if isinstance(decoder, CustomizableDateMixin):
            decoder.reload_settings(cursor)

    def reload_data(self, cursor: DBCursor) -> None:
        """Reload all related settings from DB and data that any decoder may require from the chain
        so that decoding happens with latest data
        """
        self.base.refresh_tracked_accounts(cursor)
        for decoder in self.decoders.values():
            self._reload_single_decoder(cursor, decoder)

    def reload_specific_decoders(self, cursor: DBCursor, decoders: set[str]) -> None:
        """Reload DB data for the given decoders. Decoders are identified by the class name
        (without the Decoder suffix)
        """
        self.base.refresh_tracked_accounts(cursor)
        for decoder_name in decoders:
            if (decoder := self.decoders.get(decoder_name)) is None:
                log.error(f'Requested reloading of data for unknown {self.chain_name} decoder {decoder_name}')  # noqa: E501
                continue

            self._reload_single_decoder(cursor, decoder)

    @abstractmethod
    def _get_tx_not_decoded_filter_query(
            self,
            limit: int | None,
            retry_deferred: bool = False,
    ) -> T_TxNotDecodedFilterQuery:
        """Return a filter query for loading txs that still need decoding for this chain using
        the specified limit. Chains may leave out txs whose decoding was recently deferred,
        unless retry_deferred is True.
        """

    def count_undecoded_transactions(self) -> int:
        """Count the transactions that get_and_decode_undecoded_transactions would decode."""
        return self.dbtx.count_hashes_not_decoded(
            filter_query=self._get_tx_not_decoded_filter_query(limit=None),
        )

    def get_and_decode_undecoded_transactions(
            self,
            limit: int | None = None,
            send_ws_notifications: bool = False,
            retry_deferred: bool = False,
    ) -> list[T_TxHash]:
        """Checks the DB for up to `limit` undecoded transactions and decodes them.
        If a list of addresses is provided then only the transactions involving those
        addresses are decoded. retry_deferred also includes the transactions whose decoding
        was recently deferred, for requests of the user.

        This is protected by concurrent access from a lock"""
        with decoding_lock(self.undecoded_tx_query_lock):
            if retry_deferred:
                self._prepare_retry_of_deferred()
            log.debug(f'Starting task to process undecoded transactions for {self.chain_name} with {limit=}')  # noqa: E501
            hashes = self.dbtx.get_transaction_hashes_not_decoded(
                filter_query=self._get_tx_not_decoded_filter_query(
                    limit=limit,
                    retry_deferred=retry_deferred,
                ),
            )
            if len(hashes) != 0:
                log.debug('Will decode %s transactions for %s', len(hashes), self.chain_name)
                self._decode_undecoded_transaction_hashes(
                    tx_hashes=hashes,
                    send_ws_notifications=send_ws_notifications,
                )

            log.debug(f'Finished task to process undecoded transactions for {self.chain_name} with {limit=}')  # noqa: E501
            return hashes

    @abstractmethod
    def _prepare_retry_of_deferred(self) -> None:
        """Called for requests of the user that retry the deferred transactions, holding
        undecoded_tx_query_lock right before decoding, so that a periodic decoding that held
        the lock can't defer them again in between. Drops the state that would defer the
        transactions again without trying."""

    def _decode_undecoded_transaction_hashes(
            self,
            tx_hashes: list[T_TxHash],
            send_ws_notifications: bool,
    ) -> None:
        """Decode the transactions found by get_and_decode_undecoded_transactions. Chains
        can override it to change how the batch is decoded."""
        self.decode_transaction_hashes(
            ignore_cache=False,
            tx_hashes=tx_hashes,
            send_ws_notifications=send_ws_notifications,
        )

    def decode_and_get_transaction_hashes(
            self,
            ignore_cache: bool,
            tx_hashes: list[T_TxHash],
            send_ws_notifications: bool = False,
            delete_customized: bool = False,
            retry_deferred: bool = False,
    ) -> list[T_Event]:
        """
        Thin wrapper around _decode_transaction_hashes that returns the decoded events.

        May raise:
        - DeserializationError if there is a problem with contacting a remote to get receipts
        - RemoteError if there is a problem with contacting a remote to get receipts
        - InputError if the transaction hash is not found in the DB
        """
        events: list[T_Event] = []
        self._decode_transaction_hashes(
            ignore_cache=ignore_cache,
            tx_hashes=tx_hashes,
            events=events,
            send_ws_notifications=send_ws_notifications,
            delete_customized=delete_customized,
            retry_deferred=retry_deferred,
        )
        return events

    def decode_transaction_hashes(
            self,
            ignore_cache: bool,
            tx_hashes: list[T_TxHash],
            send_ws_notifications: bool = False,
            delete_customized: bool = False,
    ) -> None:
        """
        Thin wrapper around _decode_transaction_hashes that ignores decoded events

        May raise:
        - DeserializationError if there is a problem with contacting a remote to get receipts
        - RemoteError if there is a problem with contacting a remote to get receipts
        - InputError if the transaction hash is not found in the DB
        """
        self._decode_transaction_hashes(
            ignore_cache=ignore_cache,
            tx_hashes=tx_hashes,
            events=None,
            send_ws_notifications=send_ws_notifications,
            delete_customized=delete_customized,
        )

    @abstractmethod
    def _load_transaction_context(
            self,
            cursor: DBCursor,
            tx_hash: T_TxHash,
    ) -> T_TransactionDecodingContext:
        """Return the chain-specific decoding context for `tx_hash`.

        The context can be any type (tuple, dataclass, etc.) that the subclass
        understands and will later pass to `_decode_transaction_from_context`.
        Implementations should raise `InputError` if the transaction cannot be
        located or fetched.
        """

    def _transaction_contexts(
            self,
            tx_hashes: list[T_TxHash],
    ) -> Iterator[T_TransactionDecodingContext]:
        """Yield one context per requested hash, releasing the reader before decoding."""
        for tx_hash in tx_hashes:
            with self.database.conn.read_ctx() as cursor:
                context = self._load_transaction_context(cursor=cursor, tx_hash=tx_hash)
            yield context

    @abstractmethod
    def _decode_transaction_from_context(
            self,
            context: T_TransactionDecodingContext,
            ignore_cache: bool,
            delete_customized: bool,
            write_buffer: list[tuple[list[T_Event], str, int]] | None = None,
    ) -> tuple[list[T_Event], bool, set[str] | None]:
        """Decode a transaction using the previously loaded `context`.

        If `write_buffer` is given, the decoded events' DB write is deferred by appending
        its payload to the buffer instead of committing it per transaction. The caller is
        then responsible for flushing via `_flush_buffered_tx_event_writes`.

        Returns `(events, refresh_balances, reload_decoders)` where:
        - `events` is the list of decoded events for this transaction,
        - `refresh_balances` signals whether balances must be refreshed,
        - `reload_decoders` lists decoder names that should be reloaded (or `None`).
        """

    @abstractmethod
    def _make_event_filter_query(self, tx_ref: T_TxHash) -> T_EventFilterQuery:
        """Make a query to filter events by the given tx_ref."""

    def _maybe_load_or_purge_events_from_db(
            self,
            transaction: T_Transaction,
            tx_ref: T_TxHash,
            location: LocationIdentifier,
            ignore_cache: bool,
            delete_customized: bool,
    ) -> list[T_Event] | None:
        """Load cached or preserved events. Return None only when decoding should proceed."""
        if not ignore_cache:
            with self.database.conn.read_ctx() as cursor:
                # The indexed fallback detects a missing marker without a separate query
                # or a write transaction for each new transaction in a pending batch.
                if (row := cursor.execute(
                    f'SELECT 1 FROM {self.tx_mappings_table} WHERE tx_id=? AND value=? '
                    'UNION ALL SELECT 0 FROM chain_events_info WHERE tx_ref=? LIMIT 1',
                    (transaction.get_or_query_db_id(cursor), TX_DECODED, bytes(tx_ref)),
                ).fetchone()) is None:
                    return None

                if row[0] == 1:
                    return self.dbevents.get_history_events_internal(  # type: ignore[call-overload]
                        cursor=cursor,
                        filter_query=self._make_event_filter_query(tx_ref),
                    )

        with self.database.user_write() as write_cursor:
            tx_id = transaction.get_or_query_db_id(write_cursor)
            if self.dbevents.get_protected_tx_refs(
                cursor=write_cursor,
                tx_refs=[bytes(tx_ref)],
                location=location,
                delete_customized=delete_customized,
            ):
                # A failed Solana transaction only ever produces a fee, so there are no
                # missing siblings to restore even if the fee is the only saved edit.
                if (
                    not ignore_cache and
                    (not isinstance(transaction, SolanaTransaction) or transaction.success) and
                    self.dbevents.has_only_customized_events(write_cursor, bytes(tx_ref), location)
                ):
                    return None

                # A refetch can give the same transaction a new DB id. Keep it decoded so a
                # later background pass cannot insert new indices alongside the saved events.
                write_cursor.execute(
                    f'INSERT OR IGNORE INTO {self.tx_mappings_table}(tx_id, value) VALUES(?, ?)',
                    (tx_id, TX_DECODED),
                )
                return self.dbevents.get_history_events_internal(  # type: ignore[call-overload]
                    cursor=write_cursor,
                    filter_query=self._make_event_filter_query(tx_ref),
                )

            if not ignore_cache:
                return None

            self.dbevents.delete_events_by_tx_ref(
                write_cursor=write_cursor,
                tx_refs=[tx_ref],
                location=location,
                customized_handling='delete',
            )
            write_cursor.execute(
                f'DELETE FROM {self.tx_mappings_table} WHERE tx_id=? AND value IN (?, ?)',
                (tx_id, TX_DECODED, TX_SPAM),
            )

        return None

    def _decode_transaction_hashes(
            self,
            ignore_cache: bool,
            tx_hashes: list[T_TxHash],
            events: list[T_Event] | None = None,
            send_ws_notifications: bool = False,
            delete_customized: bool = False,
            retry_deferred: bool = False,
    ) -> tuple[bool, list[T_Event]]:
        """Make sure that receipts are pulled + events decoded for the given transaction hashes.
        If delete_customized is True then also customized events are deleted before redecoding.

        The transaction hashes must exist in the DB at the time of the call.
        This logic modifies the `events` argument if it isn't none.

        When ignore_cache is True the undecoded_tx_query_lock is acquired to
        prevent the undecoded-transactions periodic task from picking up the
        same tx while TX_DECODED is temporarily cleared during redecoding.
        retry_deferred is for requests of the user and only applies with ignore_cache, since
        it needs the lock. See _prepare_retry_of_deferred.

        May raise:
        - DeserializationError if there is a problem with contacting a remote to get receipts
        - RemoteError if there is a problem with contacting a remote to get receipts
        - InputError if the transaction hash is not found in the DB
        """
        with decoding_lock(self.undecoded_tx_query_lock) if ignore_cache else nullcontext():
            if ignore_cache and retry_deferred:
                self._prepare_retry_of_deferred()
            return self._do_decode_transaction_hashes(
                ignore_cache=ignore_cache,
                tx_hashes=tx_hashes,
                events=events,
                send_ws_notifications=send_ws_notifications,
                delete_customized=delete_customized,
            )

    def _do_decode_transaction_hashes(
            self,
            ignore_cache: bool,
            tx_hashes: list[T_TxHash],
            events: list[T_Event] | None = None,
            send_ws_notifications: bool = False,
            delete_customized: bool = False,
    ) -> tuple[bool, list[T_Event]]:
        """Inner decode logic called by _decode_transaction_hashes after lock acquisition."""
        with self.database.conn.read_ctx() as cursor:
            self.reload_data(cursor)

        refresh_balances, new_events = False, []
        write_buffer: list[tuple[list[T_Event], str, int]] = []
        total_transactions = len(tx_hashes)
        log.debug(f'Started logic to decode {total_transactions} transactions from {self.chain_name}')  # noqa: E501
        contexts = self._transaction_contexts(tx_hashes)
        for tx_index, tx_hash in enumerate(tx_hashes):
            checkpoint()  # cancellation checkpoint of the bulk decoding loop
            time.sleep(0)  # release the GIL between transactions so concurrent DB readers interleave  # noqa: E501
            log.debug(f'Decoding logic started for {tx_hash!s} ({self.chain_name})')
            if send_ws_notifications and tx_index % 10 == 0:
                log.debug(f'Processed {tx_index} out of {total_transactions} transactions from {self.chain_name}')  # noqa: E501
                self.msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'chain': self.chain_name,
                        'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                        'total': total_transactions,
                        'processed': tx_index,
                    },
                )

            fresh_events, new_refresh_balances, reload_decoders = self._decode_transaction_from_context(  # noqa: E501
                context=next(contexts),
                ignore_cache=ignore_cache,
                delete_customized=delete_customized,
                write_buffer=write_buffer,
            )
            if len(write_buffer) >= EVENT_WRITES_BATCH_SIZE:
                self._flush_buffered_tx_event_writes(write_buffer)

            if events is not None:
                events.extend(fresh_events)

            new_events.extend(fresh_events)
            if new_refresh_balances is True:
                refresh_balances = True

            if reload_decoders is not None:
                # decoder reloads may read the just-decoded events from the DB
                # (e.g. eigenpod deployments), so persist any deferred writes first
                self._flush_buffered_tx_event_writes(write_buffer)
                with self.database.conn.read_ctx() as cursor:
                    self.reload_specific_decoders(cursor, decoders=reload_decoders)

        self._flush_buffered_tx_event_writes(write_buffer)

        if send_ws_notifications:
            self.msg_aggregator.add_message(
                message_type=WSMessageType.PROGRESS_UPDATES,
                data={
                    'chain': self.chain_name,
                    'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                    'total': total_transactions,
                    'processed': total_transactions,
                },
            )

        return refresh_balances, new_events

    def _write_new_tx_events_to_the_db(
            self,
            events: list[T_Event],
            action_id: str,
            db_id: int,
            write_buffer: list[tuple[list[T_Event], str, int]] | None = None,
    ) -> None:
        """Writes new events from a single tx to the DB and sets the decoded flag.

        `action_id` uniquely identifies the tx (for example, chain id + tx hash for EVM txs)
        which is added to the ignored_action_ids if there are no events.
        `db_id` is the id of the transaction in the DB, used in the tx mappings table.

        If `write_buffer` is given, the write is deferred by appending its payload to the
        buffer instead of opening a write transaction per tx. The caller is responsible
        for flushing via `_flush_buffered_tx_event_writes`. Sequence index relocation
        still happens here so the returned events carry their final indices either way.

        Events at positions that were previously customized (original position cached) are
        filtered out to prevent duplicates during redecoding.

        Events that ended up sharing a sequence index (decoders allocate indices via
        independent schemes that are not guaranteed to be collision-free) are relocated
        past all used indices, since the unique constraint on
        (group_identifier, sequence_index) would otherwise silently drop them at insertion.
        """
        seen_indices = set()
        collided_events = []
        for event in events:
            if event.sequence_index in seen_indices:
                collided_events.append(event)
            else:
                seen_indices.add(event.sequence_index)

        if len(collided_events) != 0:
            next_index = max(seen_indices) + 1
            for event in collided_events:
                log.error(
                    'Sequence index collision at %s for %s. Relocating it to index %s '
                    'so it is not silently dropped at insertion',
                    action_id, event, next_index,
                )
                event.sequence_index = next_index
                next_index += 1

        if write_buffer is not None:
            write_buffer.append((events, action_id, db_id))
            return

        with self.database.user_write() as write_cursor:
            self._write_tx_events(
                write_cursor=write_cursor,
                events=events,
                action_id=action_id,
                db_id=db_id,
            )

    def _flush_buffered_tx_event_writes(
            self,
            write_buffer: list[tuple[list[T_Event], str, int]],
    ) -> None:
        """Writes all buffered per-tx event payloads to the DB in a single write
        transaction using batched SQL operations and clears the buffer. Amortizes the
        per-commit cost and modification tracking over the whole batch while keeping the
        write lock hold short."""
        if len(write_buffer) == 0:
            return

        with self.database.user_write() as write_cursor:
            self._write_tx_events_batch(
                write_cursor=write_cursor,
                batch=write_buffer,
            )

        write_buffer.clear()

    def _write_tx_events(
            self,
            write_cursor: DBCursor,
            events: list[T_Event],
            action_id: str,
            db_id: int,
    ) -> None:
        """Writes a single tx's events to the DB with the given cursor and sets the
        decoded flag. See _write_new_tx_events_to_the_db for the arguments."""
        self._write_tx_events_batch(
            write_cursor=write_cursor,
            batch=[(events, action_id, db_id)],
        )

    def _write_tx_events_batch(
            self,
            write_cursor: DBCursor,
            batch: Sequence[tuple[list[T_Event], str, int]],
    ) -> None:
        """Write one or more decoded transactions' events, ignored action IDs, and
        tx_mappings rows in batched SQL statements using the given write cursor."""
        # A partial address export may reveal a real payment in a later file. Never
        # auto-ignore an empty decode of one, since user ignores must survive redecoding.
        csv_parents: set[int] = set()
        if self.tx_mappings_table == 'evm_tx_mappings':
            for ids, placeholders in get_query_chunks([tx_id for _, _, tx_id in batch]):
                csv_parents.update(row[0] for row in write_cursor.execute(
                    'SELECT tx_id FROM evm_tx_mappings '
                    f'WHERE tx_id IN ({placeholders}) AND value=?',
                    (*ids, TX_CSV_PENDING),
                ))

        empty_action_ids: list[str] = []
        all_events: list[T_Event] = []
        tx_mapping_rows: list[tuple[int, int]] = []
        for events, action_id, db_id in batch:
            if len(events) == 0:
                if db_id not in csv_parents:
                    empty_action_ids.append(action_id)
            else:
                all_events.extend(events)
            tx_mapping_rows.append((db_id, TX_DECODED))

        if csv_parents:
            write_cursor.executemany(
                'DELETE FROM evm_tx_mappings WHERE tx_id=? AND value=?',
                [
                    (tx_id, TX_CSV_PENDING) for events, _, tx_id in batch
                    if events and tx_id in csv_parents
                ],
            )

        if len(empty_action_ids) != 0:
            # These are probably phishing zero value token transfer txs.
            # Details here: https://github.com/rotki/rotki/issues/5749
            unique_empty_action_ids = list(dict.fromkeys(empty_action_ids))
            existing_ignored: set[str] = set()
            for id_batch in iter_fixed_size_batches(unique_empty_action_ids):
                existing_ignored.update(
                    row[0] for row in write_cursor.execute(
                        IGNORED_ACTIONS_LOOKUP_SQL_BY_SIZE[len(id_batch)],
                        id_batch,
                    )
                )
            if len(new_ignored_action_ids := [
                action_id for action_id in unique_empty_action_ids
                if action_id not in existing_ignored
            ]) != 0:
                with suppress(InputError):  # We don't care if it's already in the DB
                    self.database.add_to_ignored_action_ids(
                        write_cursor=write_cursor,
                        identifiers=new_ignored_action_ids,
                    )

        if len(all_events) != 0:
            # Filter out events at positions previously customized to prevent duplicates
            event_keys = [
                DBCacheDynamic.CUSTOMIZED_EVENT_ORIGINAL_SEQ_IDX.get_db_key(
                    group_identifier=event.group_identifier,
                    sequence_index=event.sequence_index,
                )
                for event in all_events
            ]
            cached_keys: set[str] = set()
            for key_batch in iter_fixed_size_batches(list(set(event_keys))):
                cached_keys.update(
                    row[0] for row in write_cursor.execute(
                        KEY_VALUE_CACHE_LOOKUP_SQL_BY_SIZE[len(key_batch)],
                        key_batch,
                    )
                )
            if len(filtered_events := [
                event for event, key in zip(all_events, event_keys, strict=True)
                if key not in cached_keys
            ]) != 0:
                self.dbevents.add_history_events(
                    write_cursor=write_cursor,
                    history=filtered_events,
                )

        write_cursor.executemany(
            f'INSERT OR IGNORE INTO {self.tx_mappings_table}(tx_id, value) VALUES(?, ?)',
            tx_mapping_rows,
        )

    def _process_swaps(
            self,
            transaction: T_Transaction,
            decoded_events: list[T_Event],
    ) -> list[T_Event]:
        """Convert trade events into chain-specific swap events.

        Assumes that the decoding logic has already ordered the sequence indexes of trade events
        in the correct spend/receive/fee order with no other events between them (although the
        indexes do not need to be consecutive). If an incomplete or unordered group of Trade events
        is encountered an error will be logged and the original events saved to the db.

        If a swap has multiple spend receive or fee events, then the event_type will be set to
        MULTI_TRADE for all the events in the swap.

        Returns the list of decoded events ordered by sequence index with any complete groups
        of trade events replaced with chain-specific swap events.
        """
        processed_events = []
        trade_subtypes = (HistoryEventSubType.SPEND, HistoryEventSubType.RECEIVE, HistoryEventSubType.FEE)  # noqa: E501
        events_iterator = peekable(iter(decoded_events))
        while (next_event := events_iterator.peek(None)) is not None:
            if (
                    next_event.event_type != HistoryEventType.TRADE or
                    next_event.event_subtype not in trade_subtypes
            ):  # event is not part of a swap - save it and continue
                processed_events.append(next(events_iterator))
                continue

            trade_events: list[T_Event] = []
            event_type = HistoryEventType.TRADE
            for subtype in trade_subtypes:
                subtype_events = []
                while (
                        (next_event := events_iterator.peek(None)) is not None and
                        next_event.event_type == HistoryEventType.TRADE and
                        next_event.event_subtype == subtype
                ):  # match events in the order defined in trade_subtypes
                    subtype_events.append(next(events_iterator))

                if len(subtype_events) > 1:
                    event_type = HistoryEventType.MULTI_TRADE
                elif len(subtype_events) == 0 and subtype != HistoryEventSubType.FEE:  # if no spend or receive was found then the group is incomplete or out of order.  # noqa: E501
                    # If no events yet (failed on SPEND), save next(events_iterator), so that
                    # we move on to the event after in the next while loop iteration.
                    # If some events (failed on RECEIVE), save only the already matched
                    # trade_events so the next event (could be the SPEND of another group) will be
                    # reprocessed in the next iteration of the main while loop.
                    processed_events.extend(trade_events if len(trade_events) > 0 else [next(events_iterator)])  # noqa: E501
                    log.error(
                        'Encountered incomplete or unordered swap event group '
                        f'{trade_events + [next_event]} in transaction {transaction!s}',
                    )
                    trade_events = []
                    break

                trade_events.extend(subtype_events)

            if len(trade_events) == 0:
                continue  # swap group was incomplete or unordered.

            spend_event = trade_events[0]
            for idx, trade_event in enumerate(trade_events):
                processed_events.append(self._create_swap_event(
                    trade_event=trade_event,
                    spend_event=spend_event,
                    sequence_index=spend_event.sequence_index + idx,
                    event_type=event_type,
                ))

        return processed_events

    @abstractmethod
    def _calculate_fees(self, tx: T_Transaction) -> FVal:
        """Calculates the transaction fee using the chain's formula."""

    @abstractmethod
    def _create_swap_event(
            self,
            trade_event: T_Event,
            spend_event: T_Event,
            sequence_index: int,
            event_type: HistoryEventType,
    ) -> T_Event:
        """Creates a chain-specific swap event from trade event data.

        `trade_event` is the main trade/swap event being processed.
        `spend_event` is the "spend" side of the swap (outgoing asset) used as
        the source for consistent metadata across all events in the swap group.

        * Make indexes consecutive (required for retrieving the receive and fee
          events when editing a swap event group via the api)
        * Location label can be different on the spend versus the receive,
          but if its missing, fall back to setting it from the spend event
        * Counterparty, product, and address should be the
          same for the whole group, so set from the spend event
        """

    if __debug__:  # for now only debug as decoders are constant

        def assert_keys_are_unique(self, new_struct: dict, main_struct: dict, class_name: str, type_name: str) -> None:  # noqa: E501
            """Asserts that some decoders keys of new rules are unique"""
            intersection = set(new_struct).intersection(set(main_struct))
            if len(intersection) != 0:
                raise AssertionError(f'{type_name} duplicates found in decoding rules of {self.chain_name} {class_name}: {intersection}')  # noqa: E501
