import logging
from abc import ABC
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from copy import copy
from enum import IntEnum
from functools import wraps
from threading import Lock, Semaphore
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast, overload

from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError

from rotkehlchen.api.websockets.typedefs import (
    TransactionStatusStep,
    TransactionStatusSubType,
    WSMessageType,
)
from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.assets.spam_assets import is_spam_contract
from rotkehlchen.chain.decoding.decoder import decoding_lock
from rotkehlchen.chain.evm.constants import (
    ARBITRUM_NITRO_CHAIN_IDS,
    GENESIS_HASH,
    LAST_SPAM_ERC1155_TXS_CACHE,
    LAST_SPAM_NFT_TXS_CACHE,
    LAST_SPAM_TXS_CACHE,
    SYSTEM_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_TRANSFER_BATCH,
    ERC1155_TRANSFER_SINGLE,
)
from rotkehlchen.chain.evm.decoding.superfluid.discovery import discover_flows
from rotkehlchen.chain.evm.decoding_trace import get_decoding_trace
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.node_inquirer import RPC_ONLY, SYNC_BATCH_LIMITS, TransactionBatchLimits
from rotkehlchen.chain.evm.types import EvmAccount, EvmIndexer, ReceiptScan
from rotkehlchen.chain.optimism.constants import OP_BEDROCK_BLOCK
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import TX_DECODED, TX_INTERNALS_QUERIED, TX_SPAM, InternalTxSource
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import EvmTransactionsFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.ranges import DBQueryRanges
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    AlreadyExists,
    DataIntegrityError,
    IncompleteTransactionsQuery,
    IndexerRangeNotCovered,
    InputError,
    NoAvailableIndexers,
    RemoteError,
    RequestTooLargeError,
    required_cause,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import maybe_read_integer, read_integer
from rotkehlchen.locations.chains import (
    location_from_chain_id,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_int_from_hex,
    deserialize_int_from_hex_or_int,
)
from rotkehlchen.tasks.assets import MULTISEND_SPAM_THRESHOLD
from rotkehlchen.types import (
    CHAINID_TO_SUPPORTED_BLOCKCHAIN,
    SPAM_PROTOCOL,
    ChainID,
    ChecksumEvmAddress,
    EvmInternalTransaction,
    EvmTransaction,
    EVMTxHash,
    EvmTxRangeType,
    Timestamp,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import address_to_bytes32, get_chunks, ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer, QueryEnd
    from rotkehlchen.chain.evm.structures import EvmTxReceipt
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.etherscan_like import TokenTransferAction


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Receipts queried per batched JSON-RPC request. Kept modest since public
# nodes commonly cap the number of calls allowed in a single batch.
RECEIPTS_QUERY_BATCH_SIZE: Final = 25
# Smallest window we keep halving a too-large range down to. An indexer that still cannot
# serve an hour of a single address is not going to serve half an hour either, so below this
# we stop splitting and let the error surface.
MIN_SPLITTABLE_QUERY_RANGE: Final = 3600
# How far back a query range has to reach before we stop checking how much of it the
# indexers actually cover. An index that lags does so at the head of the chain, so a range
# ending further back than this is served in full by any indexer that is up at all.
RECENT_RANGE_MARGIN: Final = 2 * DAY_IN_SECONDS
# Seconds the end of a transaction sync is kept behind now. The newest blocks may not be
# indexed yet, and a range reaching into them would get them recorded as queried.
CHAIN_TOP_LAG: Final = 15
# Range of each token transfer listing. ERC721 transfers get their own range so adding them
# neither resets nor depends on the ERC20 one.
ERC1155_TRANSFER_TOPICS: Final = (ERC1155_TRANSFER_SINGLE, ERC1155_TRANSFER_BATCH)
TOKEN_TRANSFER_RANGES: Final[dict[TokenTransferAction, EvmTxRangeType]] = {
    'tokentx': 'tokentxs',
    'tokennfttx': 'nfttxs',
    'token1155tx': 'erc1155txs',
}


class _StoredParent(NamedTuple):
    tx_id: int
    block: int
    sender: str
    recipient: str | None
    gas_used: str
    gas_price: str

    def check_receipt(
            self,
            tx_hash: EVMTxHash,
            receipt: dict[str, Any],
            chain_id: ChainID,
    ) -> tuple[str, str, int] | None:
        """Check the parent identity and return a gas correction for the same DB write.

        Indexer listings can report different gas usage or a bid instead of the paid price.
        A second INSERT OR IGNORE of the full transaction would leave those values unchanged.
        """
        try:
            if (
                maybe_read_integer(
                    receipt, 'blockNumber', default_value=self.block,
                ) != self.block or
                ('from' in receipt and deserialize_evm_address(receipt['from']) != self.sender) or
                ('to' in receipt and (
                    deserialize_evm_address(receipt['to']) if receipt['to'] else None
                ) != self.recipient)
            ):
                raise DeserializationError('Receipt does not match the stored transaction')

            used = read_integer(receipt, 'gasUsed')
            # Nitro listings contain the bid. Other chains can omit the paid price on
            # legacy receipts where the transaction's gas price is already authoritative.
            if chain_id in ARBITRUM_NITRO_CHAIN_IDS or 'effectiveGasPrice' in receipt:
                price = read_integer(receipt, 'effectiveGasPrice')
            else:
                price = int(self.gas_price)
            if isinstance(used, bool) or isinstance(price, bool) or used < 0 or price < 0:
                raise DeserializationError('Invalid gas usage or price')
        except (KeyError, ValueError, DeserializationError) as e:
            raise RemoteError(
                f'Invalid receipt for {tx_hash!s}: {e}', cause=FailureCause.BAD_DATA,
            ) from e

        # Older listings could leave non-numeric text in either field. A valid
        # receipt can repair it without first parsing the malformed value.
        gas_used, gas_price = str(used), str(price)
        if gas_used == self.gas_used and gas_price == self.gas_price:
            return None

        return gas_used, gas_price, self.tx_id


def _sync_receipt_type(tx_hash: EVMTxHash, receipt: dict[str, Any]) -> int:
    """Check receipt identity and read the type as it will be stored for decoding."""
    try:
        if receipt.get('transactionHash') != tx_hash.hex():
            raise DeserializationError('Receipt hash differs from the requested hash')
        return deserialize_int_from_hex_or_int(receipt.get('type', 0), location='receipt sync')
    except DeserializationError as e:
        raise RemoteError(
            f'Invalid receipt for {tx_hash!s}: {e}', cause=FailureCause.BAD_DATA,
        ) from e


def _is_transfer_participant(
        topics: Sequence[str],
        action: TokenTransferAction,
        address_topic: str,
) -> bool:
    """Match only the indexed sender and recipient. ERC1155 indexes the operator first."""
    if len(topics) != (3 if action == 'tokentx' else 4):
        return False

    sender = 2 if action == 'token1155tx' else 1
    return topics[sender].lower() == address_topic or topics[sender + 1].lower() == address_topic


def _has_indexed_transfer(
        logs: Iterable[dict[str, Any]],
        action: TokenTransferAction,
        address_topic: str,
) -> bool:
    """Check that the batch contains the kind of transfer the indexer found for this account."""
    for entry in logs:
        if not _is_transfer_participant(topics := entry['topics'], action, address_topic):
            continue

        if action == 'token1155tx':
            if hexstring_to_bytes(topics[0]) in ERC1155_TRANSFER_TOPICS:
                return True
        elif hexstring_to_bytes(topics[0]) == ERC20_OR_ERC721_TRANSFER:
            return True

    return False


def _erc1155_log_token_ids(log_entry: dict[str, Any]) -> list[int] | None:
    """Read the token ids of a raw ERC1155 transfer log. None if the log is malformed."""
    try:
        data = hexstring_to_bytes(log_entry['data'])
        if hexstring_to_bytes(log_entry['topics'][0]) == ERC1155_TRANSFER_SINGLE:
            return [decode_abi(('uint256', 'uint256'), data)[0]]
        return list(decode_abi(('uint256[]', 'uint256[]'), data)[0])
    except (KeyError, DeserializationError, DecodingError):
        return None


def _delegatecall_key(
        entry: dict[str, Any],
        trace_id: int,
) -> tuple[int, str, str, str, str, str] | None:
    """Require the full stored trace identity without synthesizing missing gas values."""
    try:
        sender = deserialize_evm_address(entry['from'])
        recipient = deserialize_evm_address(entry['to'])
        value, gas, gas_used = str(entry['value']), str(entry['gas']), str(entry['gasUsed'])
    except (KeyError, DeserializationError):
        return None
    if value == '0' or gas == '0' or gas_used == '0':
        return None

    return trace_id, sender, recipient, value, gas, gas_used


class RangeQueryOutcome(IntEnum):
    """How the query of one kind of an address's transactions over its ranges ended.

    Ordered by severity, so max() of several outcomes is the worst of them.
    """
    QUERIED = 1  # every range was queried and recorded as such
    # No configured indexer serves a range, such as pre-Bedrock optimism internal transactions
    # without a paid etherscan key. Retrying cannot help, so it is not a failure. The range is
    # left unrecorded so a query that can serve it fills it.
    NOT_COVERED = 2
    FAILED = 3  # a range could not be queried. It is retried by the next query

    @classmethod
    def failed(cls, error: RemoteError, causes: set[FailureCause] | None) -> RangeQueryOutcome:
        """Collect only failures of required queries. Optional NFT scans omit the collector."""
        if causes is not None:
            causes.add(error.cause)
        return cls.FAILED


def with_tx_status_messaging[T: Callable[..., Any]](func: T) -> T:
    """Decorator to handle transaction query locking and status messaging.

    The query ends with QUERYING_TRANSACTIONS_FAILED if it raised or returned False, which is
    how a query reports failures it handles without raising, and with
    QUERYING_TRANSACTIONS_FINISHED otherwise.
    """

    @wraps(func)
    def wrapper(
            self: EvmTransactions,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            *args: Any,
            **kwargs: Any,
    ) -> Any:
        failed = True
        with self.address_tx_locks[address]:
            self._notify_tx_query_status(
                address=address,
                start_ts=start_ts,
                end_ts=end_ts,
                status=TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED,
            )
            try:
                result = func(self, address, start_ts, end_ts, *args, **kwargs)
                failed = result is False
            finally:  # always send completion status to prevent inconclusive frontend state
                self._notify_tx_query_status(
                    address=address,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    status=(
                        TransactionStatusStep.QUERYING_TRANSACTIONS_FAILED
                        if failed else
                        TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED
                    ),
                )

            return result

    return cast('T', wrapper)  # Cast to preserve the original type signature


class EvmTransactions(ABC):  # noqa: B024

    def __init__(
            self,
            evm_inquirer: EvmNodeInquirer,
            database: DBHandler,
    ) -> None:
        super().__init__()
        self.evm_inquirer = evm_inquirer
        self.database = database
        self.dbranges = DBQueryRanges(self.database)
        self.address_tx_locks: dict[ChecksumEvmAddress, Lock] = defaultdict(Lock)
        self.missing_receipts_lock = Lock()
        self.undecoded_tx_query_lock = Semaphore()
        self.msg_aggregator = database.msg_aggregator
        self.dbevmtx = DBEvmTx(database)

    def _notify_tx_query_status(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            status: TransactionStatusStep,
    ) -> None:
        """Tell the frontend which step the transactions query of an address is at.

        The frontend tracks each address of a sync from these messages and keeps it pending
        until it gets QUERYING_TRANSACTIONS_FINISHED or QUERYING_TRANSACTIONS_FAILED, so every
        query that sends a start must also send one of them, even if it ends up querying nothing.
        """
        self.msg_aggregator.add_message(
            message_type=WSMessageType.TRANSACTION_STATUS,
            data={
                'address': address,
                'chain': self.evm_inquirer.blockchain.value,
                'subtype': str(TransactionStatusSubType.EVM),
                'period': [start_ts, end_ts],
                'status': str(status),
            },
        )

    def fetch_transaction_batch(
            self,
            tx_hashes: list[EVMTxHash],
            *,
            allow_partial: bool = False,
    ) -> dict[EVMTxHash, tuple[EvmTransaction, dict[str, Any]]]:
        """Fetch parents and receipts, falling back to individual queries.

        A range sync must fail on a missing transaction to keep its query range open. An
        import can instead retry the missing keys and persist the other parents in the batch.
        """
        checkpoint()
        try:
            batch = self.evm_inquirer.get_transactions_by_hash(tx_hashes=tx_hashes)
        except (RemoteError, DeserializationError, KeyError) as e:
            if not allow_partial:
                raise
            log.warning('Failed to fetch %s batch: %s', self.evm_inquirer.chain_name, e)
        else:
            if batch is not None and len(batch) == len(tx_hashes):
                return dict(zip(tx_hashes, batch, strict=True))

        fetched = {}
        for tx_hash in tx_hashes:
            checkpoint()
            try:
                fetched[tx_hash] = self.evm_inquirer.get_transaction_by_hash(tx_hash)
            except (RemoteError, InputError, DeserializationError, KeyError) as e:
                if not allow_partial:
                    raise
                log.warning(
                    'Failed to fetch %s transaction %s: %s',
                    self.evm_inquirer.chain_name, tx_hash, e,
                )
        return fetched

    def _fetch_sync_receipts(
            self,
            tx_hashes: list[EVMTxHash],
    ) -> tuple[dict[EVMTxHash, dict[str, Any]], set[EVMTxHash]]:
        """Return standalone receipts and hashes requiring authorization lookups.

        EIP-7702 needs the final authorization from the transaction, even if a partial
        authorization list was previously saved by an indexer.
        """
        receipts: dict[EVMTxHash, dict[str, Any]] = {}
        needs_authorization: set[EVMTxHash] = set()
        for chunk in get_chunks(tx_hashes, n=RECEIPTS_QUERY_BATCH_SIZE):
            checkpoint()
            batch = self.fetch_receipt_batch(chunk, allow_partial=False)
            for tx_hash in chunk:
                if (receipt := batch.get(tx_hash)) is None:
                    raise RemoteError(
                        f'Missing {self.evm_inquirer.chain_name} receipt for {tx_hash!s}',
                        cause=FailureCause.BAD_DATA,
                    )
                if _sync_receipt_type(tx_hash, receipt) == 4:
                    needs_authorization.add(tx_hash)
                else:
                    receipts[tx_hash] = receipt

        return receipts, needs_authorization

    def _batch_ensure_evm_txns_in_db(
            self,
            tx_hashes: list[EVMTxHash],
            relevant_address: ChecksumEvmAddress | None,
    ) -> tuple[dict[EVMTxHash, Timestamp], list[EVMTxHash]]:
        """Fetch missing parents and receipts in batches, reusing stored transactions.

        Return timestamps for all hashes and the hashes of newly inserted transactions.
        Raise RemoteError if a transaction or receipt cannot be fetched.
        """
        # Preserve the input order for deterministic batches.
        unique_hashes = dict.fromkeys(tx_hashes)
        timestamps: dict[EVMTxHash, Timestamp] = {}
        if GENESIS_HASH in unique_hashes:
            del unique_hashes[GENESIS_HASH]
            genesis_tx, _ = self.ensure_genesis_tx_data_exists()
            timestamps[GENESIS_HASH] = genesis_tx.timestamp

        if len(unique_hashes) == 0:
            return timestamps, []

        purge_generation = self.database.evm_transaction_purge_generation
        generation = self.database.evm_transaction_generation
        chain_id_db = self.evm_inquirer.chain_id.serialize_for_db()
        unmapped_tx_data: dict[EVMTxHash, tuple[int, bool]] = {}
        pending: dict[EVMTxHash, _StoredParent] = {}
        with self.database.conn.read_ctx() as cursor:
            for chunk, placeholders in get_query_chunks(list(unique_hashes)):
                for (
                    tx_id, tx_hash, timestamp, block, sender, recipient, gas_used, gas_price,
                    receipt_id, has_address_mapping, has_mapping,
                ) in cursor.execute(
                    f'SELECT et.identifier, et.tx_hash, et.timestamp, et.block_number, '
                    f'et.from_address, et.to_address, et.gas_used, et.gas_price, etr.tx_id, '
                    f'EXISTS('
                    f'SELECT 1 FROM evmtx_address_mappings WHERE tx_id=et.identifier AND address=?'
                    f'), EXISTS('
                    f'SELECT 1 FROM evmtx_address_mappings WHERE tx_id=et.identifier'
                    f') FROM evm_transactions et '
                    f'LEFT JOIN evmtx_receipts etr ON et.identifier=etr.tx_id '
                    f'WHERE et.chain_id=? AND et.tx_hash IN ({placeholders})',
                    (relevant_address, chain_id_db, *chunk),
                ):
                    deserialized_hash = deserialize_evm_tx_hash(tx_hash)
                    timestamps[deserialized_hash] = Timestamp(timestamp)
                    if receipt_id is None:
                        pending[deserialized_hash] = _StoredParent(
                            tx_id, block, sender, recipient, gas_used, gas_price,
                        )
                    if relevant_address is not None and has_address_mapping == 0:
                        unmapped_tx_data[deserialized_hash] = tx_id, has_mapping == 1

        # The full query prefers the official node for pre-Bedrock Optimism receipts.
        receipt_only = []
        missing = []
        for tx_hash in unique_hashes:
            if tx_hash not in timestamps:
                missing.append(tx_hash)
            elif (stored := pending.get(tx_hash)) is not None:
                if (
                    self.evm_inquirer.chain_id == ChainID.OPTIMISM and
                    stored.block < OP_BEDROCK_BLOCK
                ):
                    missing.append(tx_hash)
                else:
                    receipt_only.append(tx_hash)

        receipts, needs_authorization = self._fetch_sync_receipts(receipt_only)
        missing.extend(h for h in receipt_only if h in needs_authorization)
        standalone_receipts = list(receipts.values())
        new_txs: list[EvmTransaction] = []
        for chunk in get_chunks(missing, n=RECEIPTS_QUERY_BATCH_SIZE):
            for tx_hash, (transaction, raw_receipt) in self.fetch_transaction_batch(chunk).items():
                if (
                    transaction.tx_hash != tx_hash or
                    transaction.chain_id != self.evm_inquirer.chain_id
                ):
                    raise RemoteError(
                        f'Mismatched transaction for {tx_hash!s}',
                        cause=FailureCause.BAD_DATA,
                    )

                receipt_type = _sync_receipt_type(tx_hash, raw_receipt)
                if tx_hash in needs_authorization and (
                    receipt_type != 4 or not transaction.authorization_list
                ):
                    raise RemoteError(
                        f'Missing authorization or conflicting EIP-7702 receipt for {tx_hash!s}',
                        cause=FailureCause.BAD_DATA,
                    )

                new_txs.append(transaction)
                receipts[tx_hash] = raw_receipt
                timestamps[tx_hash] = transaction.timestamp

        gas_updates = [
            update for h, parent in pending.items()
            if (update := parent.check_receipt(h, receipts[h], self.evm_inquirer.chain_id)) is not None  # noqa: E501
        ]
        for receipt_batch in get_chunks(standalone_receipts, n=RECEIPTS_QUERY_BATCH_SIZE):
            self._enrich_receipts(receipt_batch, retry_zero_fee=True)

        newly_inserted: list[EVMTxHash] = []
        if len(receipts) == 0 and len(unmapped_tx_data) == 0:
            return timestamps, newly_inserted

        with self.database.user_write() as write_cursor:
            if purge_generation != self.database.evm_transaction_purge_generation:
                raise RemoteError(
                    f'Transactions purged during {self.evm_inquirer.chain_name} sync',
                    cause=FailureCause.CONFLICT,
                )

            if generation != self.database.evm_transaction_generation:
                # A manual re-pull deletes and reinserts a parent without purging the
                # chain. Only retry if a row ID we are about to use actually changed.
                expected = {h: parent.tx_id for h, parent in pending.items()}
                expected.update((h, row[0]) for h, row in unmapped_tx_data.items())
                for chunk, placeholders in get_query_chunks(list(expected)):
                    current = dict(write_cursor.execute(
                        f'SELECT tx_hash, identifier FROM evm_transactions '
                        f'WHERE chain_id=? AND tx_hash IN ({placeholders})',
                        (chain_id_db, *chunk),
                    ))
                    if any(current.get(h) != expected[h] for h in chunk):
                        raise RemoteError(
                            f'Transactions replaced during {self.evm_inquirer.chain_name} sync',
                            cause=FailureCause.CONFLICT,
                        )

            if new_txs:
                newly_inserted = self.dbevmtx.add_transactions(
                    write_cursor=write_cursor,
                    evm_transactions=new_txs,
                    relevant_address=relevant_address,
                )
            if gas_updates:
                self.database.evm_transaction_generation += 1
                write_cursor.executemany(
                    'UPDATE evm_transactions SET gas_used=?, gas_price=? WHERE identifier=? '
                    'AND NOT EXISTS (SELECT 1 FROM evmtx_receipts '
                    'WHERE tx_id=evm_transactions.identifier)',
                    gas_updates,
                )
            for receipt_data in receipts.values():
                self.dbevmtx.add_or_ignore_receipt_data(
                    write_cursor=write_cursor,
                    chain_id=self.evm_inquirer.chain_id,
                    data=receipt_data,
                )

            if relevant_address is not None:
                transactions_to_redecode: dict[int, EVMTxHash] = {}
                location = location_from_chain_id(self.evm_inquirer.chain_id)
                dbevents = DBHistoryEvents(self.database)
                for tx_hash, (tx_id, has_mapping) in unmapped_tx_data.items():
                    if self.dbevmtx.add_address_mapping(
                        write_cursor=write_cursor,
                        tx_id=tx_id,
                        address=relevant_address,
                    ) and (
                        has_mapping or dbevents.transaction_events_reference_address(
                            cursor=write_cursor,
                            tx_ref=tx_hash,
                            location=location,
                            address=relevant_address,
                        ) is False
                    ):
                        transactions_to_redecode[tx_id] = tx_hash
                self.dbevmtx.flag_transactions_for_redecoding(
                    write_cursor=write_cursor,
                    transactions=transactions_to_redecode,
                    chain_id=self.evm_inquirer.chain_id,
                )

        return timestamps, newly_inserted

    @contextmanager
    def wait_until_no_query_for(self, addresses: list[ChecksumEvmAddress]) -> Generator[None]:
        """Will acquire all locks relevant to an address and yield to the caller

        The locks are released even if the caller's body raises, since leaking an
        acquired address lock would permanently block all transaction querying for
        that address (and with it the periodic tx query task) until restart.
        """
        locks = []
        try:
            # sort so two concurrent removals with overlapping addresses acquire the
            # locks in the same order and cannot deadlock against each other
            for address in sorted(addresses):
                (lock := self.address_tx_locks[address]).acquire()
                locks.append(lock)

            yield  # yield to caller since all locks are now acquired
        finally:  # release even on error, also covering a partially acquired list
            for lock in locks:
                lock.release()

    @with_tx_status_messaging
    def single_address_query_transactions(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            query_end: QueryEnd | None = None,
            failure_causes: set[FailureCause] | None = None,
    ) -> bool:
        """Only queries new transactions and adds them to the DB

        query_end is the end of a sync over several addresses this query is part of, so
        they all stop at the same block. Without it the end is resolved from end_ts.

        Indexer failures are not raised, so the other kinds of the query still run. False is
        returned instead, which reports the address to the frontend as failed. The ranges
        left unqueried are retried by the next query. A range no configured indexer covers
        is not a failure, see RangeQueryOutcome.NOT_COVERED.

        This is our attempt to identify as many transactions related to the address
        as possible. This unfortunately at the moment depends on etherscan as it's
        the only open indexing service for "appearances" of an address.

        Trueblocks ... we need you.
        """
        if query_end is None:
            try:
                query_end = self._resolve_query_end(end_ts)
            except RemoteError as e:
                log.warning(
                    'Skipping %s transactions query of %s up to %s: could not resolve its '
                    'end block due to %s',
                    self.evm_inquirer.chain_name, address, end_ts, e,
                )  # an end no configured indexer covers is not a failure, see NOT_COVERED
                return isinstance(e, IndexerRangeNotCovered)

        if query_end.timestamp < start_ts:
            return True  # the whole range is too recent to be indexed yet

        outcomes = [  # a list, so every kind is queried
            self._get_transactions_for_range(
                address=address,
                start_ts=start_ts,
                end_ts=query_end.timestamp,
                query_end=query_end,
                failure_causes=failure_causes,
            ),
            self._get_internal_transactions_for_ranges(
                address=address,
                start_ts=start_ts,
                end_ts=query_end.timestamp,
                query_end=query_end,
                failure_causes=failure_causes,
            ),
            self._get_token_transfers_for_ranges(
                address=address,
                start_ts=start_ts,
                end_ts=query_end.timestamp,
                query_end=query_end,
                failure_causes=failure_causes,
                action='tokentx',
            ),
        ]
        # ERC721 and ERC1155 transfers only add NFTs received in transactions the address did
        # not send. A failure leaves their range unrecorded for the next sync to retry, so it is
        # not reported as a failed query of the address's transaction history. The ERC1155 spam
        # filter skips mass mints the address did not make by the stored transactions, so they
        # are not queried if any transactions failed, which would skip its own mints for good. A
        # smart account's transactions only come from the internal and token queries, since a
        # bundler sends them.
        for action in ('tokennfttx', 'token1155tx'):
            if action == 'token1155tx' and RangeQueryOutcome.FAILED in outcomes:
                continue

            self._get_token_transfers_for_ranges(
                address=address,
                start_ts=start_ts,
                end_ts=query_end.timestamp,
                query_end=query_end,
                action=action,
            )
        flows_complete = discover_flows(self, address, query_end.block, failure_causes)
        return flows_complete and RangeQueryOutcome.FAILED not in outcomes

    def _resolve_query_end(self, end_ts: Timestamp) -> QueryEnd:
        """Return where a sync asked to end at end_ts stops.

        The end is kept CHAIN_TOP_LAG seconds behind now and resolved to a block once, so
        every address and query kind of the sync stops at the same block.

        May raise:
        - RemoteError if the end block cannot be resolved, including NoAvailableIndexers.
        With no block for the end nothing can be queried, since none of the ranges could be.
        """
        return self.evm_inquirer.resolve_query_end(
            end_ts=Timestamp(min(end_ts, ts_now() - CHAIN_TOP_LAG)),
        )

    @with_tx_status_messaging
    def _skip_address_query(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            succeeded: bool,
    ) -> bool:
        """Report the transactions query of an address as done without querying anything.

        For a sync that cannot query any address, so the frontend does not keep waiting on
        them. Unless no configured indexer covers the sync, which is not a failure, they are
        reported failed so they are not shown as complete either.
        """
        return succeeded

    def query_chain(
            self,
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
            addresses: list[ChecksumEvmAddress],
    ) -> None:
        """Queries the chain (or a remote such as etherscan) for all transactions of the specified
        evm addresses. It is the responsibility of the caller to only specify addresses for the
        correct chain. Will query only the part of the time range that has not yet been queried.

        Saves the results in the database.

        Every address is queried and reported to the frontend before an incomplete query of
        any of them is raised, so the caller's task fails rather than claiming the history
        of those addresses as loaded.

        May raise:
        - IncompleteTransactionsQuery if the transactions of any address could not be fully
        queried. The ranges left unqueried are retried by the next query.
        - sqlcipher3.dbapi2.OperationalError if the SQL query fails due to
        invalid filtering arguments.
        """
        failure_causes: set[FailureCause] = set()
        try:
            query_end = self._resolve_query_end(to_timestamp)
        except RemoteError as e:
            log.warning(
                'Skipping %s transactions query up to %s: could not resolve its end block '
                'due to %s',
                self.evm_inquirer.chain_name, to_timestamp, e,
            )
            failure_causes.add(e.cause)
            failed_addresses = [
                address for address in addresses
                if not self._skip_address_query(
                    address=address,
                    start_ts=from_timestamp,
                    end_ts=to_timestamp,
                    succeeded=isinstance(e, IndexerRangeNotCovered),
                )
            ]
        else:
            with SYNC_BATCH_LIMITS.set(TransactionBatchLimits()):
                failed_addresses = [
                    address for address in addresses
                    if self.single_address_query_transactions(
                        address=address,
                        start_ts=from_timestamp,
                        end_ts=query_end.timestamp,
                        query_end=query_end,
                        failure_causes=failure_causes,
                    ) is False
                ]

            try:
                self.get_chain_specific_multiaddress_data(addresses, query_end=query_end)
            except RemoteError as e:
                if not failed_addresses:
                    raise

                log.error(
                    'Additional %s transaction query failed: %s', self.evm_inquirer.chain_name, e,
                )
                failure_causes.add(e.cause)
        if len(failed_addresses) != 0:  # the indexer errors were logged, not passed on
            raise IncompleteTransactionsQuery(
                f'Could not query all {self.evm_inquirer.chain_name} transactions of '
                f'{", ".join(failed_addresses)}. They will be retried by the next sync.',
                cause=required_cause(failure_causes) if failure_causes else FailureCause.INTERNAL,
            )

    @overload
    def _query_and_save_transactions_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[True] = True,
    ) -> list[EVMTxHash]:
        ...

    @overload
    def _query_and_save_transactions_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[False] = False,
    ) -> None:
        ...

    @overload
    def _query_and_save_transactions_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
    ) -> list[EVMTxHash] | None:
        ...

    def _query_and_save_transactions_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
    ) -> list[EVMTxHash] | None:
        """Helper function to abstract tx querying functionality for different range types

        If update_ranges is True, updates the database tracking for this query range.
        Otherwise, data is fetched without updating the query range.
        If return_queried_hashes is True, returns only the transaction hashes that were saved.
        """
        queried_hashes: list[EVMTxHash] | None = [] if return_queried_hashes else None
        # Include a completed earlier split in the first saved batch of this one.
        queried_from_ts = progress_start_ts if progress_start_ts is not None else Timestamp(period.from_value)  # noqa: E501
        with self.evm_inquirer.block_range_skipping_stale_indexers(
                period=period,
                query_end=query_end,
        ) as period_as_blocks:
            for new_transactions in self.evm_inquirer.get_transactions(
                    account=address,
                    action='txlist',
                    period_or_hash=period_as_blocks,
            ):
                checkpoint()  # cancellation checkpoint at each pagination boundary
                # add new transactions to the DB
                if len(new_transactions) == 0:
                    continue

                with self.database.user_write() as write_cursor:
                    new_hashes = self.dbevmtx.add_transactions(
                        write_cursor=write_cursor,
                        evm_transactions=new_transactions,
                        relevant_address=address,
                    )
                    if period.range_type == 'timestamps':
                        assert location_string, 'should always be given for timestamps'
                        queried_to_ts = Timestamp(max(queried_from_ts, new_transactions[-1].timestamp))  # noqa: E501
                        log.debug('%s transactions for %s -> update range %s - %s', self.evm_inquirer.chain_name, address, queried_from_ts, queried_to_ts)  # noqa: E501
                        if update_ranges:  # update last queried time for the address
                            self.dbranges.update_used_query_range(
                                write_cursor=write_cursor,
                                location_string=location_string,
                                queried_ranges=[(queried_from_ts, queried_to_ts)],
                            )
                        queried_from_ts = queried_to_ts

                if queried_hashes is not None:
                    queried_hashes.extend(new_hashes)

                self.msg_aggregator.add_message(
                    message_type=WSMessageType.TRANSACTION_STATUS,
                    data={
                        'address': address,
                        'chain': self.evm_inquirer.blockchain.value,
                        'subtype': str(TransactionStatusSubType.EVM),
                        'period': [period.from_value, new_transactions[-1].timestamp],
                        'status': str(TransactionStatusStep.QUERYING_TRANSACTIONS),
                    },
                )
        return queried_hashes

    def _query_range_in_splittable_chunks(
            self,
            query: Callable[[Timestamp, Timestamp, Timestamp], Any],
            start_ts: Timestamp,
            end_ts: Timestamp,
    ) -> None:
        """Run query over the range, halving it whenever an indexer says it is too large.

        Etherscan answers a range whose result set it cannot assemble with a request for a
        smaller one instead of with data. rotki's first query for an address spans the whole
        chain history, so a busy address trips this on the one query that matters most, and
        on the chains where etherscan is the only indexer there is nothing to fall back to.
        Splitting the range is exactly what the indexer is asking us to do.

        query is called with the chunk's start and end, plus start_ts as the point its saved
        progress can begin from. Chunks run oldest first and a chunk only starts once every
        earlier one completed, so start_ts up to the chunk's start is always covered. A chunk
        only records progress up to its last returned item, not its end, so starting the next
        chunk's progress at its own start would leave a gap the saved query range rejects.

        May raise:
        - RemoteError if a chunk too small to split further still cannot be served
        - NoAvailableIndexers if no indexer is available for the chain
        """
        pending = [(start_ts, end_ts)]
        while len(pending) != 0:
            chunk_start, chunk_end = pending.pop()
            try:
                query(chunk_start, chunk_end, start_ts)
            except RequestTooLargeError as e:
                if chunk_end - chunk_start <= MIN_SPLITTABLE_QUERY_RANGE:
                    raise

                log.debug(
                    '%s range %s - %s was too large to serve (%s). Splitting it in half and '
                    'retrying.', self.evm_inquirer.chain_name, chunk_start, chunk_end, e,
                )  # push the later half first so the earlier one is popped next
                mid = Timestamp((chunk_start + chunk_end) // 2)
                pending.extend(((Timestamp(mid + 1), chunk_end), (chunk_start, mid)))

    def _mark_range_as_queried(
            self,
            location_string: str,
            start_ts: Timestamp,
            end_ts: Timestamp,
            replace_existing: bool = False,
            query_end: QueryEnd | None = None,
    ) -> None:
        """Record the range as queried, clamped to what the indexers were actually asked.

        Ranges are queried by block, and the upper bound is resolved with closest='before',
        so nothing after that block's timestamp was ever looked at. Recording the range up
        to end_ts regardless claims coverage we do not have: for an indexer whose view of
        the chain lags, everything between its last indexed block and now is skipped, and
        skipped permanently, since the range never comes up for querying again.

        A lagging index only ever affects the leading edge of the chain, so the covered end
        is only established for a range reaching into the recent past. Anything older is
        fully indexed by any indexer that is up at all, and checking it would cost a block
        header lookup per range for no benefit.

        On a healthy chain the clamp costs nothing, as the gap is a single block time. When
        the covered end cannot be established the range is left unrecorded, so it is
        retried rather than assumed complete.

        replace_existing is used when the new covered range cannot join an older saved fragment.
        The replacement happens only after the covered end has been established.

        query_end is the end of the sync the range was queried in. A range ending on it was
        queried up to its block, so that is the block its coverage is read from.
        """
        covered_end_ts = end_ts
        if end_ts >= ts_now() - RECENT_RANGE_MARGIN:
            try:
                if query_end is not None and query_end.timestamp == end_ts:
                    to_block = query_end.block
                else:
                    to_block = self.evm_inquirer.get_blocknumber_by_time(ts=end_ts, closest='before')  # noqa: E501
                covered_end_ts = min(end_ts, self.evm_inquirer.get_block_timestamp(
                    block_number=to_block,
                    full_transactions=False,  # only the timestamp is needed here
                    # the block is whatever the indexers' index reaches, so read its
                    # timestamp from them too instead of from a node that may sit on a
                    # different view of the chain
                    call_order=[self.evm_inquirer.indexers_node],
                ))
            except (RemoteError, NoAvailableIndexers, DeserializationError, KeyError) as e:
                log.warning(
                    'Not recording the %s query range %s - %s for %s: could not establish how '
                    'far the indexers actually covered due to %s',
                    self.evm_inquirer.chain_name, start_ts, end_ts, location_string, e,
                )
                return

        if covered_end_ts < start_ts:
            return  # the indexers do not reach this range at all yet

        log.debug(
            '%s query range for %s recorded as %s - %s (asked for %s - %s)',
            self.evm_inquirer.chain_name, location_string, start_ts, covered_end_ts,
            start_ts, end_ts,
        )
        with self.database.user_write() as write_cursor:
            if replace_existing:
                self.database.update_used_query_range(
                    write_cursor=write_cursor,
                    name=location_string,
                    start_ts=start_ts,
                    end_ts=covered_end_ts,
                )
            else:
                self.dbranges.update_used_query_range(
                    write_cursor=write_cursor,
                    location_string=location_string,
                    queried_ranges=[(start_ts, covered_end_ts)],
                )

    def _mark_covered_ranges_as_queried(
            self,
            location_string: str,
            covered_ranges: list[tuple[Timestamp, Timestamp]],
            query_end: QueryEnd | None,
    ) -> None:
        """Record the ranges that were queried in a sync where another range was not covered.

        The uncovered range stays unrecorded so that a covering query fills it later. Only one
        continuous range is saved per location, so a covered range is recorded only if it
        joins the saved coverage. A range that does not is queried again in the next sync.
        """
        for range_start, range_end in covered_ranges:
            with self.database.conn.read_ctx() as cursor:
                saved_range = self.database.get_used_query_range(cursor, location_string)
            if saved_range is not None and (
                saved_range[1] + 1 < range_start or range_end + 1 < saved_range[0]
            ):
                continue

            self._mark_range_as_queried(
                location_string=location_string,
                start_ts=range_start,
                end_ts=range_end,
                query_end=query_end,
            )

    def _get_transactions_for_range(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            query_end: QueryEnd | None = None,
            failure_causes: set[FailureCause] | None = None,
    ) -> RangeQueryOutcome:
        """Queries etherscan for all evm transactions of address in the given ranges.

        If any transactions are found, they are added in the DB.
        """
        location_string = f'{self.evm_inquirer.blockchain.to_range_prefix("txs")}_{address}'
        with self.database.conn.read_ctx() as cursor:
            ranges_to_query = self.dbranges.get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=start_ts,
                end_ts=end_ts,
            )
        not_covered = False
        covered_ranges: list[tuple[Timestamp, Timestamp]] = []
        for query_start_ts, query_end_ts in ranges_to_query:
            log.debug(f'Querying {self.evm_inquirer.chain_name} transactions for {address} -> {query_start_ts} - {query_end_ts}')  # noqa: E501
            try:
                self._query_range_in_splittable_chunks(
                    query=lambda chunk_start, chunk_end, progress_start: self._query_and_save_transactions_for_range(  # noqa: E501
                        address=address,
                        period=TimestampOrBlockRange(
                            range_type='timestamps',
                            from_value=chunk_start,
                            to_value=chunk_end,
                        ),
                        location_string=location_string,
                        progress_start_ts=progress_start,
                        query_end=query_end,
                    ),
                    start_ts=query_start_ts,
                    end_ts=query_end_ts,
                )
            except IndexerRangeNotCovered as e:
                log.warning(
                    'Skipping %s transactions query for %s from %s to %s, since no '
                    'configured indexer covers it: %s',
                    self.evm_inquirer.chain_name, address, query_start_ts, query_end_ts, e,
                )
                not_covered = True  # newer ranges may still be covered
                continue
            except NoAvailableIndexers as e:
                log.warning(
                    f'Skipping {self.evm_inquirer.chain_name} transactions query '
                    f'for {address} due to {e!s}.',
                )
                return RangeQueryOutcome.failed(e, failure_causes)
            except RemoteError as e:
                log.error(
                    f'Got error "{e!s}" while querying {self.evm_inquirer.chain_name} '
                    f'transactions from indexers. Some transactions not added to the DB '
                    f'address: {address} '
                    f'from_ts: {query_start_ts} '
                    f'to_ts: {query_end_ts} ',
                )
                return RangeQueryOutcome.failed(e, failure_causes)

            covered_ranges.append((query_start_ts, query_end_ts))

        if not_covered:  # the uncovered ranges are not recorded, so a covering query fills them
            self._mark_covered_ranges_as_queried(
                location_string=location_string,
                covered_ranges=covered_ranges,
                query_end=query_end,
            )
            return RangeQueryOutcome.NOT_COVERED

        log.debug('%s transactions done for %s', self.evm_inquirer.chain_name, address)
        self._mark_range_as_queried(
            location_string=location_string,
            start_ts=start_ts,
            end_ts=end_ts,
            query_end=query_end,
        )
        return RangeQueryOutcome.QUERIED

    @overload
    def _query_and_save_internal_transactions_for_range(
            self,
            period: TimestampOrBlockRange,
            address: ChecksumEvmAddress | None = None,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[True] = True,
    ) -> list[EVMTxHash]:
        ...

    @overload
    def _query_and_save_internal_transactions_for_range(
            self,
            period: TimestampOrBlockRange,
            address: ChecksumEvmAddress | None = None,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[False] = False,
    ) -> None:
        ...

    @overload
    def _query_and_save_internal_transactions_for_range(
            self,
            period: TimestampOrBlockRange,
            address: ChecksumEvmAddress | None = None,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
    ) -> list[EVMTxHash] | None:
        ...

    def _query_and_save_internal_transactions_for_range(
            self,
            period: TimestampOrBlockRange,
            address: ChecksumEvmAddress | None = None,
            location_string: str | None = None,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
    ) -> list[EVMTxHash] | None:
        """Query internal txs for a time/block range and persist them incrementally."""
        queried_hashes: list[EVMTxHash] | None = [] if return_queried_hashes else None
        parent_tx_timestamps: dict[EVMTxHash, Timestamp] = {}
        replaced_parent_hashes: set[EVMTxHash] = set()
        if period.range_type == 'timestamps':
            assert location_string, 'should always be given for timestamps'
            # Include a completed earlier split in the first saved batch of this one.
            queried_from_ts = progress_start_ts if progress_start_ts is not None else Timestamp(period.from_value)  # noqa: E501
        else:
            queried_from_ts = None

        with self.evm_inquirer.block_range_skipping_stale_indexers(
                period=period,
                query_end=query_end,
        ) as period_as_blocks:
            internal_txs_iterator, indexer_source = self.evm_inquirer.get_transactions_with_source(
                    account=address,
                    period_or_hash=period_as_blocks,
                    action='txlistinternal',
            )
            # a single indexer serves the whole iterator, so the source is stamped once at
            # insertion time rather than onto each row
            internal_source = indexer_source.to_internal_tx_source()
            for new_internal_txs in internal_txs_iterator:
                checkpoint()  # cancellation checkpoint at each pagination boundary
                if len(internal_txs_with_timestamps := self._process_internal_transactions_batch(
                    new_internal_txs=new_internal_txs,
                    address=address,
                    parent_tx_timestamps=parent_tx_timestamps,
                    queried_hashes=queried_hashes,
                )) == 0:
                    continue

                # A concurrent decode may have read the internal transactions without
                # flushing TX_DECODED yet. Let it finish before testing that marker.
                with (
                    decoding_lock(self.undecoded_tx_query_lock),
                    self.database.conn.write_ctx() as write_cursor,
                ):
                    self.dbevmtx.refresh_partial_internal_transactions(
                        cursor=write_cursor,
                        chain_id=self.evm_inquirer.chain_id,
                        transactions=[tx for tx, _ in internal_txs_with_timestamps],
                        source=internal_source,
                        address=address,
                        replaced=replaced_parent_hashes,
                    )

                if queried_from_ts is None:
                    continue

                # Update the used query range and notify the frontend once per fetched
                # batch instead of once per internal transaction. A DeFi-heavy address
                # can have thousands of internal txs per chain, and a committed write
                # transaction plus a websocket message for each one is orders of
                # magnitude slower. The cumulative effect is identical: the per-row
                # updates only ever extended the range to the running max timestamp.
                queried_to_ts = Timestamp(max(
                    queried_from_ts,
                    *(timestamp for _, timestamp in internal_txs_with_timestamps),
                ))
                log.debug('Internal %s transactions for %s -> update range %s - %s', self.evm_inquirer.chain_name, address, queried_from_ts, queried_to_ts)  # noqa: E501
                if update_ranges:  # update last queried time for address
                    assert location_string is not None, 'should always be given for timestamps'
                    with self.database.conn.write_ctx() as write_cursor:
                        self.dbranges.update_used_query_range(
                            write_cursor=write_cursor,
                            location_string=location_string,
                            queried_ranges=[(queried_from_ts, queried_to_ts)],
                        )

                self.msg_aggregator.add_message(
                    message_type=WSMessageType.TRANSACTION_STATUS,
                    data={
                        'address': address,
                        'chain': self.evm_inquirer.blockchain.value,
                        'subtype': str(TransactionStatusSubType.EVM),
                        'period': [period.from_value, queried_to_ts],
                        'status': str(TransactionStatusStep.QUERYING_INTERNAL_TRANSACTIONS),
                    },
                )
                queried_from_ts = queried_to_ts

        return queried_hashes

    @overload
    def _query_and_save_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: Literal[True] = True,
            tx_timestamp: Timestamp | None = None,
    ) -> list[EVMTxHash]:
        ...

    @overload
    def _query_and_save_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: Literal[False] = False,
            tx_timestamp: Timestamp | None = None,
    ) -> None:
        ...

    @overload
    def _query_and_save_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: bool = False,
            tx_timestamp: Timestamp | None = None,
    ) -> list[EVMTxHash] | None:
        ...

    def _query_and_save_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: bool = False,
            tx_timestamp: Timestamp | None = None,
    ) -> list[EVMTxHash] | None:
        """Query internal txs for a parent hash and atomically replace DB internals.

        tx_timestamp is the timestamp of the parent transaction. It is passed by callers
        that already have the transaction object in memory (e.g. after get_or_create_transaction)
        so that indexers can use it to gate their queries without an extra DB round-trip.
        """
        trace = (
            get_decoding_trace(self.evm_inquirer.chain_id, parent_tx_hash)
            if address is None else None
        )
        parent_traces: list[dict[str, Any]] = []
        parent_hash_internal_txs, queried_hashes, indexer_source = (
            self._query_internal_transactions_for_parent_hash(
                parent_tx_hash=parent_tx_hash,
                address=address,
                return_queried_hashes=return_queried_hashes,
                known_parent_timestamps=(
                    {parent_tx_hash: tx_timestamp}
                    if trace is not None and tx_timestamp is not None else None
                ),
                tx_timestamp=tx_timestamp,
                parent_traces=parent_traces,
            )
        )
        if trace is not None and trace.preview:
            # Preview may query the same trace as a real decode but must not replace
            # cached calls, invalidate saved events, or mark the parent fully queried.
            with self.database.conn.read_ctx() as cursor:
                self._remove_verified_delegatecalls(
                    cursor, parent_tx_hash, parent_hash_internal_txs, parent_traces,
                    validate_only=True,
                )
            if not parent_hash_internal_txs and trace.initial:
                raise DataIntegrityError(f'Empty trace for {parent_tx_hash!s} with saved payments')
            trace.preview_rows = parent_hash_internal_txs
        else:
            with self.database.user_write() as write_cursor:
                self._replace_internal_transactions_for_parent_hash(
                    write_cursor=write_cursor,
                    parent_tx_hash=parent_tx_hash,
                    transactions=parent_hash_internal_txs,
                    indexer_source=indexer_source,
                    parent_traces=parent_traces,
                    address=address,
                )

        if trace is not None:
            trace.check_payments(parent_hash_internal_txs)
        return queried_hashes

    def _query_internal_transactions(
            self,
            query_period_or_hash: TimestampOrBlockRange | EVMTxHash,
            address: ChecksumEvmAddress | None,
            return_queried_hashes: bool,
            known_parent_timestamps: dict[EVMTxHash, Timestamp] | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[list[tuple[EvmInternalTransaction, Timestamp]], list[EVMTxHash] | None, EvmIndexer]:
        """Query internal transactions and normalize parent-transaction state.

        This helper is shared by both range and parent-hash flows and has no
        side effects on internal-transactions persistence.
        For each non-zero-value internal transaction it ensures the parent
        transaction exists in the DB via `get_or_create_transaction`.

        tx_timestamp is the timestamp of the parent transaction passed in from callers
        that already have the transaction object in memory so that indexers can use it
        to gate their queries without an extra DB round-trip.
        """
        internal_txs_with_timestamps: list[tuple[EvmInternalTransaction, Timestamp]] = []
        parent_tx_timestamps: dict[EVMTxHash, Timestamp] = (
            known_parent_timestamps.copy() if known_parent_timestamps is not None else {}
        )
        queried_hashes: list[EVMTxHash] | None = [] if return_queried_hashes else None
        internal_txs_iterator, indexer_source = self.evm_inquirer.get_transactions_with_source(
                account=address,
                period_or_hash=query_period_or_hash,
                action='txlistinternal',
                tx_timestamp=tx_timestamp,
                parent_traces=parent_traces,
        )
        for new_internal_txs in internal_txs_iterator:
            checkpoint()  # cancellation checkpoint at each pagination boundary
            internal_txs_with_timestamps.extend(self._process_internal_transactions_batch(
                new_internal_txs=new_internal_txs,
                address=address,
                parent_tx_timestamps=parent_tx_timestamps,
                queried_hashes=queried_hashes,
            ))

        # the indexer_source (display name) is propagated to callers so persistence can
        # stamp it and the empty-repull guard can name the indexer in its error message
        return internal_txs_with_timestamps, queried_hashes, indexer_source

    def _process_internal_transactions_batch(
            self,
            new_internal_txs: list[EvmInternalTransaction],
            address: ChecksumEvmAddress | None,
            parent_tx_timestamps: dict[EVMTxHash, Timestamp],
            queried_hashes: list[EVMTxHash] | None,
    ) -> list[tuple[EvmInternalTransaction, Timestamp]]:
        """Use listing timestamps for progress even if the stored parent timestamp is stale."""
        if len(new_internal_txs) == 0:
            return []

        # Collect unresolved parent hashes in one pass (skip zero-value and already-known)
        unresolved: list[EVMTxHash] = [
            tx.parent_tx_hash
            for tx in new_internal_txs
            if tx.value != 0 and tx.parent_tx_hash not in parent_tx_timestamps
        ]
        if unresolved:
            new_timestamps, new_hashes = self._batch_ensure_evm_txns_in_db(
                tx_hashes=unresolved,
                relevant_address=address,
            )
            parent_tx_timestamps.update(new_timestamps)
            if queried_hashes is not None:
                queried_hashes.extend(new_hashes)

        return [
            (
                tx,
                tx.listing_timestamp if tx.listing_timestamp is not None else
                parent_tx_timestamps[tx.parent_tx_hash],
            )
            for tx in new_internal_txs
            if tx.value != 0  # Only reason we need internals is for ether transfers
        ]

    @overload
    def _query_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: Literal[True] = True,
            known_parent_timestamps: dict[EVMTxHash, Timestamp] | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[list[EvmInternalTransaction], list[EVMTxHash], EvmIndexer]:
        ...

    @overload
    def _query_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: Literal[False] = False,
            known_parent_timestamps: dict[EVMTxHash, Timestamp] | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[list[EvmInternalTransaction], None, EvmIndexer]:
        ...

    @overload
    def _query_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: bool = False,
            known_parent_timestamps: dict[EVMTxHash, Timestamp] | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[list[EvmInternalTransaction], list[EVMTxHash] | None, EvmIndexer]:
        ...

    def _query_internal_transactions_for_parent_hash(
            self,
            parent_tx_hash: EVMTxHash,
            address: ChecksumEvmAddress | None = None,
            return_queried_hashes: bool = False,
            known_parent_timestamps: dict[EVMTxHash, Timestamp] | None = None,
            tx_timestamp: Timestamp | None = None,
            parent_traces: list[dict[str, Any]] | None = None,
    ) -> tuple[list[EvmInternalTransaction], list[EVMTxHash] | None, EvmIndexer]:
        """Fetch internal txs for a parent hash without replacing DB internals.

        This method only performs querying/deserialization and parent-tx
        normalization. The caller decides when/how to persist using
        `_replace_internal_transactions_for_parent_hash`.

        tx_timestamp is the timestamp of the parent transaction passed in from callers
        that already have the transaction object in memory so that indexers can use it
        to gate their queries without an extra DB round-trip.
        """
        internal_txs_with_timestamps, queried_hashes, indexer_source = self._query_internal_transactions(  # noqa: E501
            query_period_or_hash=parent_tx_hash,
            address=address,
            return_queried_hashes=return_queried_hashes,
            known_parent_timestamps=known_parent_timestamps,
            tx_timestamp=tx_timestamp,
            parent_traces=parent_traces,
        )
        return [entry[0] for entry in internal_txs_with_timestamps], queried_hashes, indexer_source

    def _remove_verified_delegatecalls(
            self,
            cursor: DBCursor,
            parent_tx_hash: EVMTxHash,
            transactions: list[EvmInternalTransaction],
            parent_traces: list[dict[str, Any]],
            *,
            validate_only: bool = False,
    ) -> None:
        """A DELEGATECALL inherits call value without transferring it to the implementation.

        Only a full parent query can establish that a cached payment was such a trace. Require
        an exact match for every disappearing row before deleting any events or cached calls.
        """
        chain_id = self.evm_inquirer.chain_id
        existing = {
            (trace, sender, recipient, value, gas, gas_used): row_id
            for row_id, trace, sender, recipient, value, gas, gas_used in cursor.execute(
                'SELECT rowid, trace_id, from_address, to_address, value, gas, gas_used '
                'FROM evm_internal_transactions WHERE parent_tx IN (SELECT identifier FROM '
                'evm_transactions WHERE tx_hash=? AND chain_id=?) AND source!=?',
                (
                    parent_tx_hash, chain_id.serialize_for_db(),
                    InternalTxSource.CSV.serialize_for_db(),
                ),
            )
        }
        if not existing:
            return

        returned = {(
            tx.trace_id, tx.from_address, tx.to_address,
            str(tx.value), str(tx.gas), str(tx.gas_used),
        ) for tx in transactions}
        if not (removed := existing.keys() - returned):
            return

        # Parent queries can correct gas or renumber traces from address queries. If all
        # actual payments are still present, there is no value transfer to invalidate.
        # Count identical payments separately and exclude calls to self from this check.
        if returned and Counter(
            key[1:4] for key in removed if key[1] != key[2]
        ) <= Counter(key[1:4] for key in returned - existing.keys()):
            return

        # Only the raw parent response can distinguish a missing trace ID from zero.
        # A discarded CALL must never let a DELEGATECALL claim its trace.
        traces: set[int] = set()
        verified = set()
        for entry in parent_traces:
            trace = str(entry.get('traceId', ''))
            if (
                not trace.isascii() or not trace.isdecimal() or len(trace) > 19 or
                (trace_id := int(trace)) in traces
            ):
                raise DataIntegrityError(
                    f'Ambiguous internal calls for {parent_tx_hash!s} on {chain_id.to_name()}',
                )

            traces.add(trace_id)
            if str(entry.get('value')) == '0':
                continue
            if entry.get('callType') == 'delegatecall':
                if (delegate := _delegatecall_key(entry, trace_id)) is None:
                    raise DataIntegrityError(
                        f'Invalid delegatecall for {parent_tx_hash!s} on {chain_id.to_name()}',
                    )
                verified.add(delegate)

        if not removed.issubset(verified):
            raise DataIntegrityError(
                f'Incomplete internal calls for {parent_tx_hash!s} on {chain_id.to_name()}',
            )

        if validate_only:
            return

        location = location_from_chain_id(chain_id)
        if self.dbevmtx.get_tx_hashes_with_event_rules(cursor, [parent_tx_hash], location):
            raise DataIntegrityError(
                f'Cannot refresh internal calls for {parent_tx_hash!s} with event-specific '
                'accounting rules',
            )

        if DBHistoryEvents(self.database).delete_events_by_tx_ref(
            write_cursor=cursor, tx_refs=[parent_tx_hash], location=location,
            customized_handling='preserve_transactions',
        ):
            raise DataIntegrityError(
                f'Cannot refresh internal calls for {parent_tx_hash!s} with edited or matched history',  # noqa: E501
            )

        cursor.executemany(
            'DELETE FROM evm_internal_transactions WHERE rowid=?',
            ((existing[key],) for key in removed),
        )
        cursor.execute(
            'DELETE FROM evm_tx_mappings WHERE value IN (?, ?) AND tx_id IN ('
            'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?)',
            (TX_DECODED, TX_SPAM, parent_tx_hash, chain_id.serialize_for_db()),
        )
        self.database.pending_txs_tracker.mark_decoding_dirty(chain_id.to_blockchain())

    def _replace_internal_transactions_for_parent_hash(
            self,
            write_cursor: DBCursor,
            parent_tx_hash: EVMTxHash,
            transactions: list[EvmInternalTransaction],
            indexer_source: EvmIndexer | None,
            parent_traces: list[dict[str, Any]] | None = None,
            address: ChecksumEvmAddress | None = None,
    ) -> None:
        """Replace a full parent trace or refresh the internal transactions for one address.

        indexer_source is the indexer that produced the transactions, persisted as their
        source. It can be None for callers that did not query an indexer (no internals).

        May raise:
        - DataIntegrityError if the fetched list is empty but DB already has internals for this
          tx hash, indicating the indexer returned a bad/incomplete response that would
          overwrite existing data.
        """
        chain_id = self.evm_inquirer.chain_id
        if parent_traces is not None and (parent_traces or transactions):
            self._remove_verified_delegatecalls(
                write_cursor, parent_tx_hash, transactions, parent_traces,
            )

        if len(transactions) == 0:
            existing_count = write_cursor.execute(
                'SELECT COUNT(*) FROM evm_internal_transactions WHERE parent_tx IN ('
                'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?)',
                (parent_tx_hash, chain_id.serialize_for_db()),
            ).fetchone()[0]
            if existing_count > 0:
                indexer_name = indexer_source.serialize() if indexer_source is not None else 'unknown'  # noqa: E501
                msg = (
                    f'Refusing to replace internal transactions for {parent_tx_hash!s} on '
                    f'{self.evm_inquirer.chain_name}: indexer "{indexer_name}" returned an '
                    f'empty result but DB '
                    f'already contains {existing_count} internal transaction(s) for this '
                    f'transaction. The indexer may be experiencing issues. Retry later or '
                    f'switch to a healthy indexer.'
                )
                log.error(
                    'Prevented data loss: blocked empty re-pull of internal transactions',
                    tx_hash=str(parent_tx_hash),
                    chain=self.evm_inquirer.chain_name,
                    indexer=indexer_name,
                    existing_count=existing_count,
                )
                raise DataIntegrityError(msg)

        source = (
            indexer_source.to_internal_tx_source() if indexer_source is not None
            else InternalTxSource.LEGACY
        )
        if address is not None:
            if transactions:
                self.dbevmtx.refresh_partial_internal_transactions(
                    write_cursor, chain_id, transactions, source, address, replaced=set(),
                )
            return

        parent = None
        if indexer_source is not None:
            parent = write_cursor.execute(
                'SELECT identifier, EXISTS (SELECT 1 FROM evm_internal_transactions '
                'WHERE parent_tx=t.identifier AND source=?) FROM evm_transactions t '
                'WHERE tx_hash=? AND chain_id=?',
                (
                    InternalTxSource.CSV.serialize_for_db(),
                    parent_tx_hash, chain_id.serialize_for_db(),
                ),
            ).fetchone()

        if transactions:
            self.dbevmtx.delete_evm_internal_transactions_by_parent_tx_hash(
                write_cursor, parent_tx_hash, chain_id,
            )
            self.dbevmtx.add_evm_internal_transactions(
                write_cursor, transactions, relevant_address=None, source=source,
            )

        if parent is not None:
            tx_id, had_csv = parent
            write_cursor.execute(
                'INSERT OR IGNORE INTO evm_tx_mappings(tx_id, value) VALUES (?, ?)',
                (tx_id, TX_INTERNALS_QUERIED),
            )
            if had_csv:
                self.dbevmtx.flag_transactions_for_redecoding(
                    write_cursor=write_cursor,
                    transactions={tx_id: parent_tx_hash},
                    chain_id=chain_id,
                )

    def _get_internal_transactions_for_ranges(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            record_range: bool = True,
            update_ranges: bool | None = None,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            failure_causes: set[FailureCause] | None = None,
    ) -> RangeQueryOutcome:
        """Query internal transactions, controlling batch progress and the final mark separately."""  # noqa: E501
        location_string = f'{self.evm_inquirer.blockchain.to_range_prefix("internaltxs")}_{address}'  # noqa: E501
        with self.database.conn.read_ctx() as cursor:
            ranges_to_query = self.dbranges.get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=start_ts,
                end_ts=end_ts,
            )
        not_covered = False
        for range_start_ts, range_end_ts in ranges_to_query:
            # DBQueryRanges may extend a gap past the requested half of the split.
            query_start_ts = max(range_start_ts, start_ts) if not record_range else range_start_ts
            query_end_ts = min(range_end_ts, end_ts) if not record_range else range_end_ts
            log.debug(f'Querying {self.evm_inquirer.chain_name} internal transactions for {address} -> {query_start_ts} - {query_end_ts}')  # noqa: E501
            try:
                self._query_range_in_splittable_chunks(
                    query=lambda chunk_start, chunk_end, progress_start: self._query_and_save_internal_transactions_for_range(  # noqa: E501
                        address=address,
                        period=TimestampOrBlockRange(
                            range_type='timestamps',
                            from_value=chunk_start,
                            to_value=chunk_end,
                        ),
                        location_string=location_string,
                        update_ranges=record_range if update_ranges is None else update_ranges,
                        progress_start_ts=progress_start_ts if progress_start_ts is not None else progress_start,  # noqa: E501
                        query_end=query_end,
                    ),
                    start_ts=query_start_ts,
                    end_ts=query_end_ts,
                )
            except IndexerRangeNotCovered as e:
                log.warning(
                    'Skipping %s internal transactions query for %s from %s to %s, since no '
                    'configured indexer covers it: %s',
                    self.evm_inquirer.chain_name, address, query_start_ts, query_end_ts, e,
                )
                not_covered = True  # newer ranges may still be covered
                continue
            except NoAvailableIndexers as e:
                log.warning(
                    f'Skipping {self.evm_inquirer.chain_name} internal transactions query '
                    f'for {address} due to {e!s}.',
                )
                return RangeQueryOutcome.failed(e, failure_causes)
            except RemoteError as e:
                log.error(
                    f'Got error "{e!s}" while querying internal {self.evm_inquirer.chain_name} '
                    f'transactions from indexers. Transactions not added to the DB '
                    f'address: {address} '
                    f'from_ts: {query_start_ts} '
                    f'to_ts: {query_end_ts} ',
                )
                return RangeQueryOutcome.failed(e, failure_causes)

        if not_covered:  # the uncovered ranges are not recorded, so a covering query fills them
            return RangeQueryOutcome.NOT_COVERED

        log.debug('Internal %s transactions for address %s done', self.evm_inquirer.chain_name, address)  # noqa: E501
        if record_range:
            self._mark_range_as_queried(
                location_string=location_string,
                start_ts=start_ts,
                end_ts=end_ts,
                query_end=query_end,
            )
        return RangeQueryOutcome.QUERIED

    def _get_token_transfers_for_ranges(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            query_end: QueryEnd | None = None,
            action: TokenTransferAction = 'tokentx',
            failure_causes: set[FailureCause] | None = None,
    ) -> RangeQueryOutcome:
        """Queries the indexers for the token transfers of address in the given ranges.

        ``action`` picks ERC20 (``tokentx``), ERC721 (``tokennfttx``) or ERC1155 (``token1155tx``)
        transfers, each tracked in its own query range. If any transfers are found, they are
        added in the DB.
        """
        location_string = f'{self.evm_inquirer.blockchain.to_range_prefix(TOKEN_TRANSFER_RANGES[action])}_{address}'  # noqa: E501
        with self.database.conn.read_ctx() as cursor:
            ranges_to_query = self.dbranges.get_location_query_ranges(
                cursor=cursor,
                location_string=location_string,
                start_ts=start_ts,
                end_ts=end_ts,
            )

        not_covered = False
        covered_ranges: list[tuple[Timestamp, Timestamp]] = []
        for query_start_ts, query_end_ts in ranges_to_query:
            log.debug('Querying %s %s transfers for %s -> %s - %s', self.evm_inquirer.chain_name, action, address, query_start_ts, query_end_ts)  # noqa: E501
            try:
                self._query_range_in_splittable_chunks(
                    query=lambda chunk_start, chunk_end, progress_start: self._query_and_save_token_transfers_for_range(  # noqa: E501
                        address=address,
                        period=TimestampOrBlockRange(
                            range_type='timestamps',
                            from_value=chunk_start,
                            to_value=chunk_end,
                        ),
                        location_string=location_string,
                        progress_start_ts=progress_start,
                        query_end=query_end,
                        action=action,
                    ),
                    start_ts=query_start_ts,
                    end_ts=query_end_ts,
                )
            except IndexerRangeNotCovered as e:
                log.warning(
                    'Skipping %s token transactions query for %s from %s to %s, since no '
                    'configured indexer covers it: %s',
                    self.evm_inquirer.chain_name, address, query_start_ts, query_end_ts, e,
                )
                not_covered = True  # newer ranges may still be covered
                continue
            except NoAvailableIndexers as e:
                log.warning(
                    f'Skipping {self.evm_inquirer.chain_name} token transactions query '
                    f'for {address} due to {e!s}.',
                )
                return RangeQueryOutcome.failed(e, failure_causes)
            except RemoteError as e:
                log.error(
                    f'Got error "{e!s}" while querying {self.evm_inquirer.chain_name} '
                    f'token transactions from indexers. Transactions not added to the DB '
                    f'address: {address} '
                    f'from_ts: {query_start_ts} '
                    f'to_ts: {query_end_ts} ',
                )
                return RangeQueryOutcome.failed(e, failure_causes)

            covered_ranges.append((query_start_ts, query_end_ts))

        if not_covered:  # the uncovered ranges are not recorded, so a covering query fills them
            self._mark_covered_ranges_as_queried(
                location_string=location_string,
                covered_ranges=covered_ranges,
                query_end=query_end,
            )
            return RangeQueryOutcome.NOT_COVERED

        log.debug('%s %s transfers done for address %s', self.evm_inquirer.chain_name, action, address)  # noqa: E501
        self._mark_range_as_queried(
            location_string=location_string,
            start_ts=start_ts,
            end_ts=end_ts,
            query_end=query_end,
        )
        return RangeQueryOutcome.QUERIED

    @overload
    def _query_and_save_token_transfers_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[True] = True,
            action: TokenTransferAction = 'tokentx',
    ) -> list[EVMTxHash]:
        ...

    @overload
    def _query_and_save_token_transfers_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: Literal[False] = False,
            action: TokenTransferAction = 'tokentx',
    ) -> None:
        ...

    @overload
    def _query_and_save_token_transfers_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
            action: TokenTransferAction = 'tokentx',
    ) -> list[EVMTxHash] | None:
        ...

    def _query_and_save_token_transfers_for_range(
            self,
            address: ChecksumEvmAddress,
            period: TimestampOrBlockRange,
            location_string: str,
            update_ranges: bool = True,
            progress_start_ts: Timestamp | None = None,
            query_end: QueryEnd | None = None,
            return_queried_hashes: bool = False,
            action: TokenTransferAction = 'tokentx',
    ) -> list[EVMTxHash] | None:
        """Helper function to abstract token transfer querying functionality for different range types

        ``action`` picks ERC20 (``tokentx``), ERC721 (``tokennfttx``) or ERC1155 (``token1155tx``)
        transfers. Transfers whose transaction is already stored with its receipt cost only a DB
        read.

        If update_ranges is True, updates the database tracking for this query range.
        Otherwise, data is fetched without updating the query range.
        """  # noqa: E501
        with self.evm_inquirer.block_range_skipping_stale_indexers(
                period=period,
                query_end=query_end,
        ) as blocks:
            from_block, to_block = blocks.from_value, blocks.to_value

            log.debug('Querying %s transfers of %s from %s to %s in %s', action, address, period.from_value, period.to_value, self.evm_inquirer.chain_name)  # noqa: E501
            queried_hashes: list[EVMTxHash] | None = [] if return_queried_hashes else None
            # Include a completed earlier split in the first saved batch of this one.
            queried_from_ts = progress_start_ts if progress_start_ts is not None else Timestamp(period.from_value)  # noqa: E501
            for batch in self.evm_inquirer.get_token_transaction_data(
                account=address,
                from_block=from_block,
                to_block=to_block,
                action=action,
            ):
                checkpoint()  # cancellation checkpoint at each pagination boundary
                if not batch:
                    continue

                _, new_hashes = self._batch_ensure_evm_txns_in_db(
                    tx_hashes=[tx_hash for tx_hash, _, _ in batch],
                    relevant_address=address,
                )
                if queried_hashes is not None:
                    queried_hashes.extend(new_hashes)

                if period.range_type != 'timestamps':
                    continue

                # Only the listing tells us how far this page progressed. A stored
                # parent can have a later timestamp and skip the next page on retry.
                queried_to_ts = Timestamp(max(queried_from_ts, *(ts for _, ts, _ in batch)))
                log.debug('%s %s transfers for %s -> update range %s - %s', self.evm_inquirer.chain_name, action, address, queried_from_ts, queried_to_ts)  # noqa: E501
                self.msg_aggregator.add_message(
                    message_type=WSMessageType.TRANSACTION_STATUS,
                    data={
                        'address': address,
                        'chain': self.evm_inquirer.blockchain.value,
                        'subtype': str(TransactionStatusSubType.EVM),
                        'period': [period.from_value, queried_to_ts],
                        'status': str(TransactionStatusStep.QUERYING_EVM_TOKENS_TRANSACTIONS),
                    },
                )
                if update_ranges:
                    with self.database.user_write() as write_cursor:
                        self.dbranges.update_used_query_range(
                            write_cursor=write_cursor,
                            location_string=location_string,
                            queried_ranges=[(queried_from_ts, queried_to_ts)],
                        )
                queried_from_ts = queried_to_ts
        return queried_hashes

    def address_has_been_spammed(self, address: ChecksumEvmAddress) -> bool:
        """Check whether all ERC20, ERC721 and ERC1155 transfers of the given address are spam.

        May raise:
        - RemoteError if the transfers could not be checked.
        """
        end_ts = ts_now()  # shared so that its block is only looked up once
        scan = ReceiptScan()
        return all(
            self._has_only_spam_transfers(
                address=address,
                action=action,
                end_ts=end_ts,
                scan=scan,
            ) for action in TOKEN_TRANSFER_RANGES
        )

    def _token_logs(
            self,
            receipt: dict[str, Any],
            action: TokenTransferAction,
    ) -> Iterator[dict[str, Any]]:
        """Exclude EIP-7708 ETH transfers from both batch validation and spam counting."""
        logs = iter(receipt['logs'])
        if self.evm_inquirer.chain_id != ChainID.ETHEREUM or action == 'token1155tx':
            return logs

        system_address = str(SYSTEM_ADDRESS).lower()
        return (
            entry for entry in logs
            if not isinstance(emitter := entry.get('address'), str) or
            emitter.lower() != system_address
        )

    def _iter_spam_check_receipts(
            self,
            tx_hashes: list[EVMTxHash],
            action: TokenTransferAction,
            address_topic: str,
            scan: ReceiptScan,
    ) -> Iterator[tuple[EVMTxHash, dict[str, Any]]]:
        """Check the first transfer before fetching a batch, since it may establish activity
        on its own. Keep the individual fallback lazy for the same reason.
        """
        if not tx_hashes:
            return

        yield tx_hashes[0], self.evm_inquirer.get_transaction_receipt(tx_hashes[0], scan=scan)
        for chunk in get_chunks(tx_hashes[1:], n=RECEIPTS_QUERY_BATCH_SIZE):
            checkpoint()
            receipts = (
                self.evm_inquirer.get_transaction_receipts(tx_hashes=chunk, scan=scan)
                if len(chunk) > 1 else None
            )
            for idx, tx_hash in enumerate(chunk):
                if receipts is not None and _has_indexed_transfer(
                    self._token_logs(receipts[idx], action), action, address_topic,
                ):
                    yield tx_hash, receipts[idx]
                else:
                    yield tx_hash, self.evm_inquirer.get_transaction_receipt(tx_hash, scan=scan)

    def _has_only_spam_transfers(
            self,
            address: ChecksumEvmAddress,
            action: TokenTransferAction,
            end_ts: Timestamp,
            scan: ReceiptScan | None = None,
    ) -> bool:
        """
        Queries the token transfers of the given address until end_ts and returns True if it has
        only transfers of spam or ignored assets. Stop at the first valid transfer we find to exit
        as early as possible. If any transfer had an unknown asset mark the address as not spammed
        since we can't do more to classify it.

        May raise:
        - RemoteError if the transfers could not be checked.
        """
        if scan is None:
            scan = ReceiptScan()

        address_topic = '0x' + address_to_bytes32(address).hex()
        cache_name = {
            'tokentx': LAST_SPAM_TXS_CACHE,
            'tokennfttx': LAST_SPAM_NFT_TXS_CACHE,
            'token1155tx': LAST_SPAM_ERC1155_TXS_CACHE,
        }[action]
        with self.database.conn.read_ctx() as cursor:
            start_ts = Timestamp(0)
            if (result := self.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.LAST_QUERY_TS,
                location=self.evm_inquirer.chain_name,
                location_name=cache_name,
                account_id=address,
            )) is not None:
                start_ts = Timestamp(result)

        checked_tokens = set()
        with self.database.conn.read_ctx() as cursor:
            ignored_assets = self.database.get_ignored_asset_ids(cursor)

        log.debug('Address detection: querying %s %s transfers for %s -> %s - %s', self.evm_inquirer.chain_name, action, address, start_ts, end_ts)  # noqa: E501
        try:
            from_block = self.evm_inquirer.get_blocknumber_by_time(ts=start_ts)
            to_block = self.evm_inquirer.get_blocknumber_by_time(ts=end_ts)

            for token_tx_hashes in self.evm_inquirer.get_token_transaction_hashes(
                account=address,
                from_block=from_block,
                to_block=to_block,
                action=action,
            ):
                checkpoint()  # cancellation checkpoint at each pagination boundary
                for tx_hash, raw_receipt_data in self._iter_spam_check_receipts(
                    tx_hashes=token_tx_hashes,
                    action=action,
                    address_topic=address_topic,
                    scan=scan,
                ):
                    logs = self._token_logs(raw_receipt_data, action)
                    detected_transfers = 0
                    # per receipt, since a contract's verdict depends on its recipients here
                    spam_collections: set[ChecksumEvmAddress] = set()
                    for log_entry in logs:
                        if len(topics := log_entry['topics']) == 0:
                            continue

                        topic_raw = topics[0]
                        try:
                            topic = hexstring_to_bytes(topic_raw)
                        except DeserializationError as e:
                            log.error('Failed to read topic %s in the receipt of transaction %s. %s. Skipping', topic_raw, tx_hash, e)  # noqa: E501
                            continue

                        if action == 'token1155tx':
                            if (
                                topic not in ERC1155_TRANSFER_TOPICS or
                                not _is_transfer_participant(topics, action, address_topic)
                            ):
                                continue

                            log_address = deserialize_evm_address(log_entry['address'])
                            if (token_ids := _erc1155_log_token_ids(log_entry)) is not None and all(  # noqa: E501
                                evm_address_to_identifier(
                                    address=log_address,
                                    chain_id=self.evm_inquirer.chain_id,
                                    token_type=TokenKind.ERC1155,
                                    collectible_id=str(token_id),
                                ) in ignored_assets
                                for token_id in token_ids
                            ):
                                continue  # only tokens the user ignored

                            if not self._is_spam_nft_receipt(
                                address=log_address,
                                token_kind=TokenKind.ERC1155,
                                logs=raw_receipt_data['logs'],
                                spam_collections=spam_collections,
                            ):
                                return False

                            continue

                        if topic != ERC20_OR_ERC721_TRANSFER:
                            continue

                        if len(topics) == 3:
                            detected_transfers += 1  # include earlier ERC20 transfers to others
                        if not _is_transfer_participant(topics, action, address_topic):
                            continue

                        log_address = deserialize_evm_address(log_entry['address'])
                        is_erc721 = action == 'tokennfttx'
                        identifier = evm_address_to_identifier(
                            address=log_address,
                            chain_id=self.evm_inquirer.chain_id,
                            token_type=TokenKind.ERC721 if is_erc721 else TokenKind.ERC20,
                            collectible_id=str(deserialize_int_from_hex(topics[3], location='ERC721 transfer')) if is_erc721 else None,  # noqa: E501
                        )
                        if identifier in checked_tokens or identifier in ignored_assets:
                            continue

                        try:
                            token = EvmToken(identifier)
                        except UnknownAsset:
                            if is_erc721:
                                if not self._is_spam_nft_receipt(
                                    address=log_address,
                                    token_kind=TokenKind.ERC721,
                                    logs=raw_receipt_data['logs'],
                                    spam_collections=spam_collections,
                                ):
                                    return False

                                continue

                            if detected_transfers > MULTISEND_SPAM_THRESHOLD:
                                break

                            # Stop counting ERC20 transfers at the multisend threshold.
                            for following_log_entry in logs:
                                if (
                                    len(following_topics := following_log_entry['topics']) != 3 or
                                    hexstring_to_bytes(following_topics[0]) != ERC20_OR_ERC721_TRANSFER  # noqa: E501
                                ):
                                    continue

                                detected_transfers += 1
                                if detected_transfers > MULTISEND_SPAM_THRESHOLD:
                                    break  # break this inner loop. Spam detected
                            else:  # if we didn't break we mark it as not spammed
                                return False

                            break  # the transaction is spam and we continue to the next

                        if token.protocol == SPAM_PROTOCOL:
                            checked_tokens.add(identifier)
                            continue

                        # this token is not ignored, is not spam and exists in the database
                        return False

                    log.debug('Address detection: queried %s %s transfers for %s -> range %s - %s', self.evm_inquirer.chain_name, action, address, start_ts, end_ts)  # noqa: E501
        except (KeyError, DeserializationError) as e:
            raise RemoteError(
                f'Unexpected data {e!r} in {self.evm_inquirer.chain_name} {action} transfers of {address}',  # noqa: E501
                cause=FailureCause.BAD_DATA,
            ) from e

        with self.database.user_write() as write_cursor:
            self.database.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_QUERY_TS,
                value=end_ts,
                location=self.evm_inquirer.chain_name,
                location_name=cache_name,
                account_id=address,
            )

        return True

    def _is_spam_nft_receipt(
            self,
            address: ChecksumEvmAddress,
            token_kind: Literal[TokenKind.ERC721, TokenKind.ERC1155],
            logs: list[dict[str, Any]],
            spam_collections: set[ChecksumEvmAddress],
    ) -> bool:
        """Check the transfers of one NFT contract in a raw receipt.

        As in decoding, only distinct wallets receiving this collection count towards a
        multisend. Remember spam collections for the rest of this receipt. A non-spam
        transfer establishes activity and ends the scan.
        """
        if address in spam_collections:
            return True

        if (is_spam := is_spam_contract(
            address=address,
            chain_id=self.evm_inquirer.chain_id,
            token_kind=token_kind,
        )) is None:
            recipient, signatures = (
                (2, (ERC20_OR_ERC721_TRANSFER,)) if token_kind == TokenKind.ERC721 else
                (3, ERC1155_TRANSFER_TOPICS)
            )
            is_spam = len({
                entry['topics'][recipient].lower() for entry in logs
                if len(entry['topics']) == 4 and entry['address'].lower() == address.lower() and
                hexstring_to_bytes(entry['topics'][0]) in signatures
            } - {'0x' + '00' * 32}) > MULTISEND_SPAM_THRESHOLD

        if is_spam:
            spam_collections.add(address)
        return is_spam

    def ensure_tx_data_exists(
            self,
            cursor: DBCursor | None,
            tx_hash: EVMTxHash,
            relevant_address: ChecksumEvmAddress | None,
    ) -> tuple[EvmTransaction, EvmTxReceipt]:
        """Makes sure that the required data for the transaction are in the database.
        If not, pulls them and stores them. For most chains this is the transaction and the
        receipt. Can be extended by subclasses for chain-specific information.

        May raise:
        - RemoteError if there is a problem querying the data sources.
        - InputError if the transaction hash does not exist.
        """
        tx, receipt, _ = self._get_or_query_transaction(cursor, tx_hash, relevant_address)
        return tx, receipt

    def _get_or_query_transaction(
            self,
            cursor: DBCursor | None,
            tx_hash: EVMTxHash,
            relevant_address: ChecksumEvmAddress | None,
    ) -> tuple[EvmTransaction, EvmTxReceipt, EvmTransaction | None]:
        """Return a consistent stored pair and the RPC transaction, if fetched.

        A concurrent import may have saved the receipt without resolving its L1 fee.
        """
        chain_id = self.evm_inquirer.chain_id
        with (
            self.database.conn.read_snapshot_ctx() if cursor is None else nullcontext(cursor)
        ) as reader:
            if (receipt := self.dbevmtx.get_receipt(reader, tx_hash, chain_id)) is not None:
                return self.dbevmtx.get_transactions(
                    cursor=reader,
                    filter_=EvmTransactionsFilterQuery.make(tx_hash=tx_hash, chain_id=chain_id),
                )[0], receipt, None

        log.debug(f'Querying transaction data for {tx_hash=}({self.evm_inquirer.chain_name})')
        transaction, raw_receipt_data = self.evm_inquirer.get_transaction_by_hash(tx_hash)
        if maybe_read_integer(
            raw_receipt_data, 'blockNumber', default_value=transaction.block_number,
        ) != transaction.block_number:
            raise InputError(f'Transaction {tx_hash!s} changed during receipt lookup')

        with self.database.conn.write_ctx() as write_cursor:
            # Another writer may have populated the receipt during the RPC. In that case
            # use its transaction and fee too, without merging stale RPC fields into them.
            stored = self.dbevmtx.get_transactions_with_receipts(
                write_cursor, chain_id, [tx_hash],
            ).get(tx_hash)
            # A partial import can have a resolved fee before its receipt arrives.
            # Neither the transaction nor the receipt upsert should replace it.
            if (
                stored is None and isinstance(transaction, L2WithL1FeesTransaction) and
                (saved := write_cursor.execute(
                    'SELECT fees.l1_fee FROM evm_transactions AS tx '
                    'JOIN optimism_transactions AS fees ON fees.tx_id=tx.identifier '
                    'WHERE tx.chain_id=? AND tx.tx_hash=? AND tx.block_number=? '
                    'AND fees.l1_fee IS NOT NULL',
                    (chain_id.serialize_for_db(), tx_hash, transaction.block_number),
                ).fetchone()) is not None
            ):
                transaction = copy(transaction)
                transaction.l1_fee = int(saved[0])
                raw_receipt_data = dict(raw_receipt_data, l1Fee=None)

            if stored is None or relevant_address is not None:
                self.dbevmtx.add_transactions(
                    write_cursor=write_cursor,
                    evm_transactions=[transaction if stored is None else stored.transaction],
                    relevant_address=relevant_address,
                )
            if stored is None:
                self.dbevmtx.add_or_ignore_receipt_data(
                    write_cursor=write_cursor,
                    chain_id=chain_id,
                    data=raw_receipt_data,
                )
                stored = self.dbevmtx.get_transactions_with_receipts(
                    write_cursor, chain_id, [tx_hash],
                ).get(tx_hash)
                if stored is None:
                    raise InputError(f'Could not load transaction {tx_hash!s} on {chain_id}')
                if stored.transaction.block_number != transaction.block_number:
                    # A partial import won the insert. Roll back the receipt for the old block.
                    raise InputError(f'Transaction {tx_hash!s} changed during receipt lookup')

                # Only the final authorization fits in the DB. Preserve the full ordered
                # list for the fresh decode without losing the stored chain-specific fields.
                if transaction.authorization_list and stored.transaction.authorization_list:
                    stored.transaction.authorization_list[:] = transaction.authorization_list

            return stored.transaction, stored.receipt, transaction

    def get_and_ensure_internal_txns_of_parent_in_db(
            self,
            tx_hash: EVMTxHash,
            chain_id: ChainID,
            user_address: ChecksumEvmAddress,
            tx_timestamp: Timestamp | None = None,
            to_address: ChecksumEvmAddress | None = None,
            from_address: ChecksumEvmAddress | None = None,
    ) -> list[EvmInternalTransaction]:
        """Queries the internal transactions of a parent tx_hash, saves them in the DB and returns
        them. Uses tx mappings to avoid querying the same parent hash repeatedly.

        tx_timestamp is the timestamp of the parent transaction. Callers always have the parent
        transaction object in memory before querying its internal transactions, so this is passed
        directly rather than looked up from the DB. Indexers can use it to gate queries (e.g.
        skipping periods where they lack proper data) without an extra round-trip.

        May raise:
        - RemoteError if there is a problem querying the data sources or transaction hash does
        not exist.
        - DataIntegrityError if the indexer returns an empty result but the DB already contains
        internal transactions for this tx hash."""
        # check if full internal txs for this parent tx and chain have already been queried.
        # Also fetch the tx DB id to avoid a JOIN later.
        chain_id_db = chain_id.serialize_for_db()
        with self.database.conn.read_ctx() as cursor:
            if (row := cursor.execute(
                'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?',
                (tx_hash, chain_id_db),
            ).fetchone()) is None:
                return []  # transaction not in DB yet

            parent_tx_id = row[0]
            trace = get_decoding_trace(chain_id, tx_hash)
            was_queried = (trace is not None and trace.preview_rows is not None) or cursor.execute(
                'SELECT 1 FROM evm_tx_mappings WHERE tx_id=? AND value=?',
                (parent_tx_id, TX_INTERNALS_QUERIED),
            ).fetchone() is not None

        # Protocol decoders sometimes need a complete trace for an optional router fee.
        # An address export cannot establish that fee. Leave it for a full sync instead
        # of treating the imported payments as all the router's inputs and outputs.
        if was_queried is False and RPC_ONLY.get():
            return []

        if was_queried is False:
            self._query_and_save_internal_transactions_for_parent_hash(
                parent_tx_hash=tx_hash,
                tx_timestamp=tx_timestamp,
            )
            log.debug(
                f'Queried full internal txs for {tx_hash!s} on {chain_id.to_name()} '
                f'for {user_address} with filters from={from_address} to={to_address}.',
            )

        return self.dbevmtx.get_evm_internal_transactions(
            parent_tx_hash=tx_hash,
            blockchain=CHAINID_TO_SUPPORTED_BLOCKCHAIN[chain_id],
            from_address=from_address,
            to_address=to_address,
            parent_tx_id=parent_tx_id,
        )

    def get_or_create_transaction(
            self,
            cursor: DBCursor | None,
            tx_hash: EVMTxHash,
            relevant_address: ChecksumEvmAddress | None,
    ) -> tuple[EvmTransaction, EvmTxReceipt]:
        """Gets an evm transaction and its receipt from the database or
        if it doesn't exist, it pulls it from the data source and stores it in the database.
        It ensures that the requirements of
        the corresponding chain transaction are met before returning it. For example an
        evm transaction must have a corresponding receipt entry in the database.

        This function can raise:
        - sqlcipher3.dbapi2.OperationalError if the SQL query fails due to invalid
        filtering arguments.
        - RemoteError if there is a problem querying the data source.
        - DeserializationError if the transaction cannot be deserialized from the DB.
        """
        if tx_hash == GENESIS_HASH:
            evm_tx, evm_tx_receipt = self.ensure_genesis_tx_data_exists()
        else:
            evm_tx, evm_tx_receipt = self.ensure_tx_data_exists(
                cursor=cursor,
                tx_hash=tx_hash,
                relevant_address=relevant_address,
            )

        return evm_tx, evm_tx_receipt

    def ensure_genesis_tx_data_exists(self) -> tuple[EvmTransaction, EvmTxReceipt]:
        """
        For each tracked account, query to see if it had any transactions in the genesis
        block. We check this even if there already is a 0x0..0 transaction in the db
        in order to be sure that genesis transactions are queried for all accounts.

        Returns the genesis transaction and its receipt
        """
        with self.database.conn.read_ctx() as cursor:
            accounts_data = self.database.get_blockchain_account_data(
                cursor=cursor,
                blockchain=self.evm_inquirer.chain_id.to_blockchain(),
            )
        for data in accounts_data:
            self._get_transactions_for_range(
                address=data.address,
                start_ts=Timestamp(0),
                end_ts=Timestamp(0),
            )
        with self.database.conn.read_ctx() as cursor:
            added_tx = self.dbevmtx.get_transactions(  # Check whether the genesis tx was added
                cursor=cursor,
                filter_=EvmTransactionsFilterQuery.make(tx_hash=GENESIS_HASH, chain_id=self.evm_inquirer.chain_id),  # noqa: E501
            )

        if len(added_tx) == 0:
            raise InputError(
                f'There is no tracked {self.evm_inquirer.chain_id!s} address that '
                f'would have a genesis transaction',
            )

        tx_receipt_raw_data = self.evm_inquirer.get_transaction_receipt(tx_hash=GENESIS_HASH)
        with self.database.user_write() as write_cursor:
            self.dbevmtx.add_or_ignore_receipt_data(
                write_cursor=write_cursor,
                chain_id=self.evm_inquirer.chain_id,
                data=tx_receipt_raw_data,
            )

        with self.database.conn.read_ctx() as cursor:
            tx_receipt = self.dbevmtx.get_receipt(
                cursor=cursor,
                tx_hash=GENESIS_HASH,
                chain_id=self.evm_inquirer.chain_id,
            )

        return added_tx[0], tx_receipt  # type: ignore  # tx_receipt was just added in the DB so should be there

    def get_or_query_transaction_receipt(self, tx_hash: EVMTxHash) -> EvmTxReceipt:
        """
        Gets the receipt from the DB if it exists. If not queries the chain for it,
        saves it in the DB and then returns it.

        Also, if the actual transaction does not exist in the DB it queries it and saves it there.

        May raise:

        - DeserializationError
        - RemoteError if the transaction hash can't be found in any of the connected nodes
        """
        if tx_hash == GENESIS_HASH:
            _, tx_receipt = self.ensure_genesis_tx_data_exists()
        else:
            with self.database.conn.read_ctx() as cursor:
                # If the transaction is not in the DB then query it and add it
                transaction, tx_receipt = self.get_or_create_transaction(cursor=cursor, tx_hash=tx_hash, relevant_address=None)  # noqa: E501

            if transaction.to_address is not None:  # internal transactions only through contracts
                self._query_and_save_internal_transactions_for_parent_hash(
                    address=None,  # get all internal transactions for the parent hash
                    parent_tx_hash=tx_hash,
                    tx_timestamp=transaction.timestamp,
                )
        return tx_receipt

    def _enrich_receipts(
            self,
            receipts: list[dict[str, Any]],
            *,
            retry_zero_fee: bool = False,
    ) -> None:
        """Allow chain-specific data to be resolved before receipts are saved."""
        return None

    def fetch_receipt_batch(
            self,
            tx_hashes: list[EVMTxHash],
            *,
            allow_partial: bool = True,
    ) -> dict[EVMTxHash, dict[str, Any]]:
        """Fetch receipts for known parents, retrying failed batches individually.

        Imports and background receipt queries can keep independent successes. Range syncs
        need all receipts before advancing their coverage.
        """
        try:
            batch = self.evm_inquirer.get_transaction_receipts(tx_hashes=tx_hashes)
        except (RemoteError, DeserializationError, KeyError) as e:
            log.warning('Failed to fetch %s receipts: %s', self.evm_inquirer.chain_name, e)
        else:
            if batch is not None and len(batch) == len(tx_hashes):
                return dict(zip(tx_hashes, batch, strict=True))

        receipts = {}
        for tx_hash in tx_hashes:
            checkpoint()
            try:
                receipts[tx_hash] = self.evm_inquirer.get_transaction_receipt(tx_hash=tx_hash)
            except (RemoteError, InputError, DeserializationError, KeyError) as e:
                if not allow_partial:
                    if isinstance(e, RemoteError):
                        raise
                    raise RemoteError(
                        f'Invalid {self.evm_inquirer.chain_name} receipt for {tx_hash!s}: {e}',
                        cause=FailureCause.BAD_DATA,
                    ) from e
                log.warning(
                    'Failed to fetch %s receipt for %s: %s',
                    self.evm_inquirer.chain_name, tx_hash, e,
                )
        return receipts

    def get_receipts_for_transactions_missing_them(
            self,
            limit: int | None = None,
            addresses: list[ChecksumEvmAddress] | None = None,
    ) -> None:
        """
        Searches the database for up to `limit` transactions that have no corresponding receipt
        and for each one of them queries the receipt and saves it in the DB.

        It's protected by a lock to not enter the same code twice
        (i.e. from periodic tasks and from pnl report history events gathering)

        If the addresses argument is provided then it is used to filter the transactions missing
        their receipt. If it is None then no distinction is made among the transactions.
        """
        with self.missing_receipts_lock:
            if addresses is None:
                tx_filter_query = EvmTransactionsFilterQuery.make(
                    chain_id=self.evm_inquirer.chain_id,
                )
            else:
                tx_filter_query = EvmTransactionsFilterQuery.make(
                    accounts=[EvmAccount(address=x) for x in addresses],
                    chain_id=self.evm_inquirer.chain_id,
                )

            hash_results = self.dbevmtx.get_transaction_hashes_no_receipt(
                tx_filter_query=tx_filter_query,
                limit=limit,
            )

            if len(hash_results) == 0:
                return  # nothing to do

            for chunk in get_chunks(hash_results, n=RECEIPTS_QUERY_BATCH_SIZE):
                receipts = list(self.fetch_receipt_batch(chunk).values())
                self._enrich_receipts(receipts)
                with self.database.user_write() as write_cursor:
                    for tx_receipt_data in receipts:
                        self.dbevmtx.add_or_ignore_receipt_data(
                            write_cursor=write_cursor,
                            chain_id=self.evm_inquirer.chain_id,
                            data=tx_receipt_data,
                        )

    def is_transaction_decoded(self, tx_hash: EVMTxHash) -> bool:
        with self.database.conn.read_ctx() as cursor:
            return cursor.execute(
                'SELECT 1 FROM evm_transactions AS tx JOIN evm_tx_mappings AS m '
                'ON tx.identifier=m.tx_id WHERE tx.tx_hash=? AND tx.chain_id=? AND m.value=?',
                (tx_hash, self.evm_inquirer.chain_id.serialize_for_db(), TX_DECODED),
            ).fetchone() is not None

    def add_transaction_by_hash(
            self,
            tx_hash: EVMTxHash,
            associated_address: ChecksumEvmAddress,
            must_exist: bool = False,
            resume_undecoded: bool = False,
    ) -> tuple[EvmTransaction, EvmTxReceipt]:
        """Adds a transaction to the database by its hash and associates it with the provided address.

        May raise:
        - RemoteError if any of the remote queries fail.
        - KeyError if there's a missing key in the tx_receipt dict.
        - DeserializationError if there's an issue deserializing a value.
        - InputError if the tx_hash or its receipt is not found on the blockchain or the address is not tracked.
        - AlreadyExists if the transaction and receipt are cached, unless resume_undecoded
          is set and the transaction still needs decoding.
        """  # noqa: E501
        with self.database.conn.read_ctx() as cursor:
            tracked_accounts = self.database.get_blockchain_accounts(cursor).get(self.evm_inquirer.blockchain)  # noqa: E501
            if associated_address not in tracked_accounts:
                raise InputError(f'Address {associated_address} to associate with tx {tx_hash!s} is not tracked')  # noqa: E501

            chain_id = self.evm_inquirer.chain_id
            cached = self.dbevmtx.get_transactions(
                cursor=cursor,
                filter_=EvmTransactionsFilterQuery.make(tx_hash=tx_hash, chain_id=chain_id),
            )
            receipt = self.dbevmtx.get_receipt(
                cursor=cursor,
                tx_hash=tx_hash,
                chain_id=chain_id,
            ) if cached else None

        if receipt is not None:
            if not resume_undecoded or self.is_transaction_decoded(tx_hash):
                raise AlreadyExists(f'Transaction {tx_hash!s} is already in the DB')

            with self.database.user_write() as write_cursor:
                write_cursor.execute(
                    'INSERT OR IGNORE INTO evmtx_address_mappings(tx_id, address) VALUES (?, ?)',
                    (cached[0].db_id, associated_address),
                )
            return cached[0], receipt

        transaction, receipt_data = self.evm_inquirer.maybe_get_transaction_by_hash(tx_hash=tx_hash, must_exist=must_exist)  # noqa: E501
        with self.database.user_write() as write_cursor:
            self.dbevmtx.add_transactions(
                write_cursor=write_cursor,
                evm_transactions=[transaction],
                relevant_address=associated_address,
            )
            self.dbevmtx.add_or_ignore_receipt_data(
                write_cursor=write_cursor,
                chain_id=self.evm_inquirer.chain_id,
                data=receipt_data,
            )

        with self.dbevmtx.db.conn.read_ctx() as cursor:
            tx_receipt = self.dbevmtx.get_receipt(
                cursor=cursor,
                tx_hash=tx_hash,
                chain_id=self.evm_inquirer.chain_id,
            )
        assert tx_receipt is not None, 'transaction receipt was added just above, so should exist'
        return transaction, tx_receipt

    def get_chain_specific_multiaddress_data(
            self,
            addresses: Sequence[ChecksumEvmAddress],  # pylint: disable=unused-argument
            query_end: QueryEnd | None = None,  # pylint: disable=unused-argument
    ) -> None:
        """Can be implemented by each chain subclass to add chain-specific data queries
        for all tracked addresses at once"""
        return None

    @overload
    def refetch_transactions_for_address(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: Literal[True],
    ) -> list[EVMTxHash]:
        ...

    @overload
    def refetch_transactions_for_address(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: Literal[False] = False,
    ) -> None:
        ...

    @overload
    def refetch_transactions_for_address(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: bool,
    ) -> list[EVMTxHash] | None:
        ...

    @with_tx_status_messaging
    def refetch_transactions_for_address(
            self,
            address: ChecksumEvmAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: bool = False,
    ) -> list[EVMTxHash] | None:
        """Force refetch transactions for an address within a time range.

       Directly queries for transactions, internal transactions, and ERC20
       and ERC721 transfers without updating query ranges, allowing recovery of
       potentially missed transactions.

       May raise:
       - DeserializationError
       - sqlcipher3.dbapi2.OperationalError
       - RemoteError if any of the remote queries fail.
       """
        period = TimestampOrBlockRange(
            range_type='timestamps',
            from_value=start_ts,
            to_value=end_ts,
        )
        location_string = f'{self.evm_inquirer.blockchain.to_range_prefix("txs")}_{address}'
        new_tx_hashes = self._query_and_save_transactions_for_range(
            address=address,
            period=period,
            location_string=location_string,
            update_ranges=False,
            return_queried_hashes=return_queried_hashes,
        )
        internal_hashes = self._query_and_save_internal_transactions_for_range(
            address=address,
            period=period,
            location_string=location_string,
            update_ranges=False,
            return_queried_hashes=return_queried_hashes,
        )
        token_hashes = [
            tx_hash
            for action in TOKEN_TRANSFER_RANGES
            for tx_hash in self._query_and_save_token_transfers_for_range(
                address=address,
                period=period,
                location_string=location_string,
                update_ranges=False,
                return_queried_hashes=return_queried_hashes,
                action=action,
            ) or []
        ]
        if not return_queried_hashes:
            return None

        assert new_tx_hashes is not None and internal_hashes is not None  # mypy doesn't detect the condition based on the if properly  # noqa: E501
        return new_tx_hashes + internal_hashes + token_hashes
