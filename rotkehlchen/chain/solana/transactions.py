import logging
from collections import defaultdict
from threading import Lock
from typing import TYPE_CHECKING, Final, Literal, overload

from rotkehlchen.api.websockets.typedefs import (
    TransactionStatusStep,
    TransactionStatusSubType,
    WSMessageType,
)
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.chain.solana.types import SolanaTransaction, pubkey_to_solana_address
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.filtering import SolanaTransactionsFilterQuery
from rotkehlchen.db.solanatx import DBSolanaTx
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, MissingAPIKey, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.types import SolanaAddress, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import get_chunks, ts_now

if TYPE_CHECKING:
    from collections.abc import Collection

    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.externalapis.helius import Helius

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# The number of txs to query from RPCs before saving progress in the DB.
# Using the api.mainnet-beta.solana.com RPC 10 txs took ~1 minute.
RPC_TX_BATCH_SIZE: Final = 10
# The number of consecutive backfill runs allowed to recover nothing before giving up, so that a
# transaction which can never be queried does not repeat the backfill on every sync.
MAX_BACKFILL_FAILED_ATTEMPTS: Final = 5
MAX_SIGNATURE_FAILED_ATTEMPTS: Final = 5


type PendingSignatures = dict[SolanaAddress, tuple[dict[Signature, int], set[Signature]]]


class SolanaTransactions:

    def __init__(
            self,
            node_inquirer: SolanaInquirer,
            database: DBHandler,
            helius: Helius,
    ) -> None:
        self.node_inquirer = node_inquirer
        self.database = database
        self.dbtx = DBSolanaTx(database=database)
        self.helius = helius
        self.address_tx_locks: dict[SolanaAddress, Lock] = {}

    def get_or_create_transaction(
            self,
            signature: Signature,
            relevant_address: SolanaAddress | None = None,
    ) -> SolanaTransaction:
        """Gets a transaction from the DB or from onchain. If it must be queried from onchain, it
        is also saved to the DB.
        May raise:
        - RemoteError if there is a problem with querying the external service.
        - DeserializationError if there is a problem deserializing the transaction data.
        """
        with self.database.conn.read_ctx() as cursor:
            txs = self.dbtx.get_transactions(
                cursor=cursor,
                filter_=SolanaTransactionsFilterQuery.make(signature=signature),
            )
        if txs:
            if relevant_address is not None:
                self.dbtx.map_existing_transactions([signature], relevant_address)
            return txs[0]

        tx, token_accounts_mapping = self.node_inquirer.get_transaction_for_signature(
            signature=signature,
        )
        with self.database.conn.write_ctx() as write_cursor:
            self.dbtx.add_transactions(
                write_cursor=write_cursor,
                solana_transactions=[tx],
                relevant_address=relevant_address,
            )
            self.dbtx.add_token_account_mappings(
                write_cursor=write_cursor,
                token_accounts_mappings=token_accounts_mapping,
            )

        return tx

    def _send_tx_status_message(
            self,
            address: SolanaAddress,
            period: tuple[Timestamp, Timestamp],
            status: TransactionStatusStep,
    ) -> None:
        self.database.msg_aggregator.add_message(
            message_type=WSMessageType.TRANSACTION_STATUS,
            data={
                'address': address,
                'chain': SupportedBlockchain.SOLANA.value,
                'subtype': str(TransactionStatusSubType.SOLANA),
                'period': period,
                'status': str(status),
            },
        )

    def address_tx_lock(self, address: SolanaAddress) -> Lock:
        """Serialize sync and removal before either acquires a database write lock."""
        return self.address_tx_locks.setdefault(address, Lock())

    def _is_tracked(self, address: SolanaAddress) -> bool:
        """A queued query may acquire the wallet lock after removal has completed."""
        with self.database.conn.read_ctx() as cursor:
            return self.database.is_blockchain_account_tracked(
                cursor=cursor, blockchain=SupportedBlockchain.SOLANA, account=address,
            )

    def query_transactions_for_address(self, address: SolanaAddress) -> None:
        """Query the transactions for the given address and save them to the DB.
        Retry outstanding signatures even when discovery returns no new transactions.
        May raise RemoteError if there is a problem with querying the external service.
        """
        with self.address_tx_lock(address):
            if self._is_tracked(address):
                self._query_transactions_for_address(address)

    def _query_transactions_for_address(self, address: SolanaAddress) -> None:
        ata_accounts = self.node_inquirer.query_token_accounts_by_owner(account=address)
        with self.database.conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                'INSERT OR IGNORE INTO solana_ata_address_mappings(account, ata_address) VALUES (?, ?)',  # noqa: E501
                [
                    (address, pubkey_to_solana_address(ata_account.pubkey))
                    for ata_account in ata_accounts
                ],
            )

        last_existing_sigs: dict[SolanaAddress, Signature | None] = {}
        start_timestamps, end_ts = set(), ts_now()
        with self.database.conn.read_ctx() as cursor:
            backfill_from_slot = self.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                address=address,
            )
            # Query the user address and all its ATAs with the signature and block time of the
            # latest existing tx associated with each address.
            for result in cursor.execute(
                'SELECT address, signature, block_time FROM ('
                '  SELECT addresses.address, st.signature, st.block_time, ROW_NUMBER() OVER ('
                '    PARTITION BY addresses.address ORDER BY st.block_time DESC '
                '  ) as row_num FROM ('
                '    SELECT ? as address UNION '
                '    SELECT ata_address as address FROM solana_ata_address_mappings WHERE account = ? '  # noqa: E501
                '  ) AS addresses '
                '  LEFT JOIN solanatx_address_mappings sam ON sam.address = addresses.address '
                '  LEFT JOIN solana_transactions st ON st.identifier = sam.tx_id '
                ') WHERE row_num = 1',
                (address, address),
            ):
                if result is None or result[0] is None:
                    continue

                last_existing_sigs[SolanaAddress(result[0])] = (
                    None if result[1] is None else deserialize_tx_signature(result[1])
                )
                start_timestamps.add(Timestamp(0 if result[2] is None else result[2]))

        self._send_tx_status_message(
            address=address,
            period=((min_start_ts := min(start_timestamps, default=Timestamp(0))), end_ts),
            status=TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED,
        )
        log.debug(
            f'Starting solana transaction query for {address}. '
            f'Will query signatures for {len(last_existing_sigs)} addresses/ATAs.',
        )
        pending: PendingSignatures = {}
        prior_pending: set[Signature] = set()
        downloaded: set[Signature] = set()
        try:
            for ata_or_account, last_existing_sig in last_existing_sigs.items():
                # Get the list of signatures from the RPCs and query the corresponding txs
                log.debug(
                    'Querying solana signatures for %s belonging to %s with until=%s',
                    ata_or_account,
                    address,
                    last_existing_sig,
                )
                signatures = self.node_inquirer.query_tx_signatures_for_address(
                    address=ata_or_account,
                    until=last_existing_sig,
                )
                log.debug(
                    'Finished querying solana signatures for %s belonging to %s. Got %s signatures.',  # noqa: E501
                    ata_or_account,
                    address,
                    len(signatures),
                )
                attempts = self._prepare_pending_signatures(
                    ata_or_account, signatures,
                    prior_pending=prior_pending if backfill_from_slot is not None else None,
                )
                data_errors: set[Signature] = set()
                if to_query := [
                    sig for sig, count in attempts.items() if count < MAX_SIGNATURE_FAILED_ATTEMPTS
                ]:
                    fetched, data_errors = self.query_transactions_for_signatures(
                        signatures=to_query,
                        relevant_address=ata_or_account,
                    )
                    if backfill_from_slot is not None:
                        downloaded.update(fetched)

                if attempts:
                    pending[ata_or_account] = attempts, data_errors
                log.debug(
                    'Finished querying solana transactions for %s belonging to %s.',
                    ata_or_account,
                    address,
                )

            if backfill_from_slot is not None:
                self._backfill_transactions(
                    address=address,
                    addresses=list(last_existing_sigs),
                    from_slot=backfill_from_slot,
                    pending=pending,
                    recovered_pending=downloaded.intersection(prior_pending),
                )

            # Another ATA or the backfill may have recovered a missing transaction.
            missing = set()
            for account, (attempts, data_errors) in pending.items():
                saved = self.dbtx.map_existing_transactions(list(attempts), account)
                for sig in saved:
                    del attempts[sig]

                for sig, count in attempts.items():
                    if count >= MAX_SIGNATURE_FAILED_ATTEMPTS:
                        continue

                    if sig in data_errors:
                        attempts[sig] = count + 1

                    if attempts[sig] == MAX_SIGNATURE_FAILED_ATTEMPTS:
                        log.error(
                            'Giving up on solana transaction %s for %s after %s failed attempts.',
                            sig, account, attempts[sig],
                        )
                    else:
                        missing.add(sig)

                self._save_pending_signatures(account, remove=saved, failed=data_errors)

            if missing:
                raise IncompleteTransactionsQuery(
                    f'{len(missing)} Solana transactions are missing for {address}.',
                )
        finally:
            self._send_tx_status_message(
                address=address,
                period=(min_start_ts, end_ts),
                status=TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED,
            )

    def _prepare_pending_signatures(
            self,
            address: SolanaAddress,
            discovered: list[Signature],
            *,
            prior_pending: set[Signature] | None = None,
    ) -> dict[Signature, int]:
        """Save new signatures before a partial batch can advance the sync cursor.
        Keep exhausted signatures while a backfill can still encounter them or discovery
        returns them above the cursor.
        """
        attempts = dict.fromkeys(discovered, 0)
        with self.database.conn.read_ctx() as cursor:
            saved = self._get_pending_signatures(cursor, address)

        dropped = set()
        for sig, count in saved.items():
            if (
                count < MAX_SIGNATURE_FAILED_ATTEMPTS or sig in attempts or
                prior_pending is not None
            ):
                attempts[sig] = count
                if prior_pending is not None:
                    prior_pending.add(sig)
            else:
                dropped.add(sig)

        if (new := [sig for sig in attempts if sig not in saved]) or dropped:
            self._save_pending_signatures(address, add=new, remove=dropped)

        return attempts

    def _get_pending_signatures(
            self,
            cursor: DBCursor,
            address: SolanaAddress,
    ) -> dict[Signature, int]:
        saved = self.database.get_dynamic_cache(
            cursor=cursor, name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES, address=address,
        )
        attempts = {}
        for entry in (saved or '').split():
            raw_sig, _, failures = entry.partition(':')
            attempts[Signature.from_string(raw_sig)] = int(failures or 0)
        return attempts

    def _save_pending_signatures(
            self,
            address: SolanaAddress,
            *,
            add: Collection[Signature] = (),
            remove: Collection[Signature] = (),
            failed: Collection[Signature] = (),
    ) -> None:
        """Apply only this query's changes atomically. Historical owners of a token account
        have separate wallet locks but share its retry queue.
        """
        if len(add) == len(remove) == len(failed) == 0:
            return

        with self.database.conn.write_ctx() as write_cursor:
            attempts = self._get_pending_signatures(write_cursor, address)
            for sig in add:
                attempts.setdefault(sig, 0)
            for sig in remove:
                attempts.pop(sig, None)
            for sig in failed:
                if sig in attempts and attempts[sig] < MAX_SIGNATURE_FAILED_ATTEMPTS:
                    attempts[sig] += 1

            if attempts:
                self.database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                    address=address,
                    value=' '.join(f'{sig}:{count}' for sig, count in attempts.items()),
                )
            else:
                self.database.delete_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                    address=address,
                )

    def _backfill_transactions(
            self,
            address: SolanaAddress,
            addresses: list[SolanaAddress],
            from_slot: int,
            pending: PendingSignatures,
            recovered_pending: set[Signature],
    ) -> None:
        """Query and persist any missing transactions at or after from_slot.

        The marker is removed once every returned signature for the account and its ATAs is present
        in the DB. Only persistent data errors count towards MAX_BACKFILL_FAILED_ATTEMPTS.
        Keep missing signatures in the incremental retry queue even if the next provider
        omits them from discovery. Signature discovery failures propagate as RemoteError.
        """
        # A provider may omit a recovered signature from its pages. Only previously queued
        # transactions inside the backfill range count as progress during incremental sync.
        with self.database.conn.read_ctx() as cursor:
            recovered_any = any(
                cursor.execute(
                    'SELECT 1 FROM solana_transactions WHERE slot>=? '
                    f'AND signature IN ({placeholders}) LIMIT 1',
                    (from_slot, *(sig.to_bytes() for sig in chunk)),
                ).fetchone() is not None
                for chunk, placeholders in get_query_chunks(list(recovered_pending))
            )

        unresolved: defaultdict[SolanaAddress, set[Signature]] = defaultdict(set)
        for ata_or_account in addresses:
            with self.database.conn.read_ctx() as cursor:
                result = cursor.execute(
                    'SELECT st.signature FROM solana_transactions st '
                    'JOIN solanatx_address_mappings sam ON st.identifier = sam.tx_id '
                    'WHERE sam.address=? AND st.slot < ? ORDER BY st.slot DESC LIMIT 1',
                    (ata_or_account, from_slot),
                ).fetchone()
                until = None if result is None else deserialize_tx_signature(result[0])

            log.debug(
                'Backfilling solana transactions for %s belonging to %s from slot %s with '
                'until=%s.',
                ata_or_account,
                address,
                from_slot,
                until,
            )
            attempts, data_errors = pending.get(ata_or_account, ({}, set()))
            for signatures in self.node_inquirer.query_tx_signature_pages_for_address(
                address=ata_or_account,
                until=until,
                min_slot=from_slot,
            ):
                # Incremental sync has already tried this account's pending signatures.
                fetched, invalid = self.query_transactions_for_signatures(
                    signatures=[sig for sig in signatures if sig not in attempts],
                    relevant_address=ata_or_account,
                )
                if len(fetched) != 0:
                    recovered_any = True

                with self.database.conn.read_ctx() as cursor:
                    missing = set(signatures) - self.dbtx.get_existing_signatures(
                        cursor, signatures,
                    )
                if len(missing) == 0:
                    continue

                unresolved[ata_or_account].update(missing)
                if unqueued := missing - attempts.keys():
                    attempts.update(dict.fromkeys(unqueued, 0))
                    data_errors.update(invalid)
                    pending[ata_or_account] = attempts, data_errors
                    self._save_pending_signatures(ata_or_account, add=unqueued)

        completed, temporary_failure = True, False
        for account, missing in unresolved.items():
            missing.difference_update(self.dbtx.map_existing_transactions(list(missing), account))
            if len(missing) == 0:
                continue

            completed = False
            if account in pending:
                attempts, data_errors = pending[account]
                if any(
                    sig in attempts and attempts[sig] < MAX_SIGNATURE_FAILED_ATTEMPTS and
                    sig not in data_errors for sig in missing
                ):
                    temporary_failure = True

        if not completed:
            if temporary_failure and not recovered_any:
                return  # the incremental queue reports the gap without spending a backfill retry

            with self.database.conn.read_ctx() as cursor:
                previous_attempts = self.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS,
                    address=address,
                )
            failed_attempts = 0 if recovered_any else 1 + (
                previous_attempts if isinstance(previous_attempts, int) else 0
            )

            if failed_attempts < MAX_BACKFILL_FAILED_ATTEMPTS:
                with self.database.conn.write_ctx() as write_cursor:
                    self.database.set_dynamic_cache(
                        write_cursor=write_cursor,
                        name=DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS,
                        value=failed_attempts,
                        address=address,
                    )
                return

            log.error(
                'Giving up on solana transaction backfill for %s from slot %s after %s '
                'consecutive runs recovered no transactions.',
                address,
                from_slot,
                failed_attempts,
            )

        with self.database.conn.write_ctx() as write_cursor:
            for cache_key in (
                DBCacheDynamic.SOLANA_TX_BACKFILL_FROM_SLOT,
                DBCacheDynamic.SOLANA_TX_BACKFILL_FAILED_ATTEMPTS,
            ):
                self.database.delete_dynamic_cache(
                    write_cursor=write_cursor,
                    name=cache_key,
                    address=address,
                )

        if completed:
            log.debug(
                'Completed solana transaction backfill for %s from slot %s.',
                address,
                from_slot,
            )

    def query_transactions_for_signatures(
            self,
            signatures: list[Signature],
            relevant_address: SolanaAddress,
    ) -> tuple[list[Signature], set[Signature]]:
        """Save transactions from Helius or RPCs and return the fetched signatures and
        those with invalid or missing RPC data. Temporary failures leave the retry count intact.
        """
        data_errors: set[Signature] = set()
        existing_sigs = self.dbtx.map_existing_transactions(signatures, relevant_address)

        filtered_signatures = [
            sig for sig in dict.fromkeys(signatures) if sig not in existing_sigs
        ]
        if not filtered_signatures:
            return [], data_errors

        try:
            queried_signatures = self.helius.get_transactions(
                signatures=[str(x) for x in filtered_signatures],
                relevant_address=relevant_address,
                return_queried_hashes=True,
            )
        except (RemoteError, MissingAPIKey) as e:
            log.debug(
                'Falling back to RPCs for Solana transactions for %s after Helius failed (%s).',
                relevant_address, type(e).__name__,
            )
            # Helius commits each batch separately. A later failure loses the return value
            # even though some transactions (potentially with omissions) are already saved.
            saved = self.dbtx.map_existing_transactions(filtered_signatures, relevant_address)
            queried_signatures = [sig for sig in filtered_signatures if sig in saved]

        if queried_signatures:
            saved = set(queried_signatures)
            filtered_signatures = [sig for sig in filtered_signatures if sig not in saved]

        for chunk in get_chunks(filtered_signatures, RPC_TX_BATCH_SIZE):
            txs, token_accounts_mappings = [], {}
            for signature in chunk:
                try:
                    tx, token_accounts_mapping = self.node_inquirer.get_transaction_for_signature(signature)  # noqa: E501
                    txs.append(tx)
                    queried_signatures.append(tx.signature)
                    token_accounts_mappings.update(token_accounts_mapping)
                except (RemoteError, DeserializationError) as e_:
                    if isinstance(e_, DeserializationError) or e_.cause == FailureCause.BAD_DATA:
                        data_errors.add(signature)

                    log.error(
                        f'Failed to query solana transaction with signature {signature} '
                        f'from the RPCs due to {e_!s}. Skipping.',
                    )
                    continue

            with self.database.conn.write_ctx() as write_cursor:
                self.dbtx.add_transactions(
                    write_cursor=write_cursor,
                    solana_transactions=txs,
                    relevant_address=relevant_address,
                )
                self.dbtx.add_token_account_mappings(
                    write_cursor=write_cursor,
                    token_accounts_mappings=token_accounts_mappings,
                )
        return queried_signatures, data_errors

    @overload
    def query_transactions_in_range(
            self,
            address: SolanaAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: Literal[True],
    ) -> list[Signature]:
        ...

    @overload
    def query_transactions_in_range(
            self,
            address: SolanaAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: Literal[False] = False,
    ) -> None:
        ...

    def query_transactions_in_range(
            self,
            address: SolanaAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: bool = False,
    ) -> list[Signature] | None:
        """Query any missing transactions for the given address and its ATAs in the given range
        and save them to the DB.

        Since solana txs can't be queried by timestamp, this uses the existing txs on either side
        of the range as the before/until parameters for the query. If these boundary txs are not
        present in the DB for one or both sides of the range, then we query all txs on that side
        to ensure we get all missed transactions for the given range.

        Returns the signatures queried in this run when requested.
        May raise RemoteError if there is a problem querying an external service.
        """
        with self.address_tx_lock(address):
            if not self._is_tracked(address):
                return [] if return_queried_hashes else None

            return self._query_transactions_in_range(
                address, start_ts, end_ts, return_queried_hashes,
            )

    def _query_transactions_in_range(
            self,
            address: SolanaAddress,
            start_ts: Timestamp,
            end_ts: Timestamp,
            return_queried_hashes: bool,
    ) -> list[Signature] | None:
        self._send_tx_status_message(
            address=address,
            period=(start_ts, end_ts),
            status=TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED,
        )

        # For each address (user address and all associated ATAs) get the signature and block
        # time for each tx within the specified range, including the next txs on either side
        # of the range to use for the before/until limits.
        txs_by_address: defaultdict[SolanaAddress, list] = defaultdict(list)
        with self.database.conn.read_ctx() as cursor:
            txs_by_address.update({SolanaAddress(x[0]): [] for x in cursor.execute(
                'SELECT ? UNION ALL SELECT ata_address FROM solana_ata_address_mappings WHERE account = ?',  # noqa: E501
                (address, address),
            )})

            for chunk, placeholders in get_query_chunks(list(txs_by_address)):
                for addr, sig, block_time in cursor.execute(
                    'SELECT sam.address as current_address, st.signature, st.block_time '
                    'FROM solana_transactions st '
                    'JOIN solanatx_address_mappings sam ON st.identifier = sam.tx_id '
                    f'WHERE sam.address IN ({placeholders}) '
                    f'AND block_time >= COALESCE(('
                    '   SELECT MAX(block_time) FROM solana_transactions st '
                    '   JOIN solanatx_address_mappings sam ON st.identifier = sam.tx_id '
                    '   WHERE sam.address = current_address AND block_time < ?'
                    '), ?) AND block_time <= COALESCE(('
                    '   SELECT MIN(block_time) FROM solana_transactions st '
                    '   JOIN solanatx_address_mappings sam ON st.identifier = sam.tx_id '
                    '   WHERE sam.address = current_address AND block_time > ?'
                    '), ?) ORDER BY sam.address, st.block_time;',
                    (*chunk, start_ts, start_ts, end_ts, end_ts),
                ):
                    txs_by_address[addr].append((sig, block_time))

        new_signatures: list[Signature] = []
        pending_range: dict[SolanaAddress, list[Signature]] = {}
        log.debug(
            f'Starting solana transaction range query for {address} from {start_ts} to {end_ts}. '
            f'Will query signatures for {len(txs_by_address)} addresses/ATAs.',
        )
        try:
            for ata_or_account, existing_txs in txs_by_address.items():
                until_sig, before_sig = None, None
                if len(existing_txs) > 0:
                    first_sig, first_block_time = existing_txs[0]
                    if first_block_time <= start_ts:
                        until_sig = Signature(first_sig)

                    last_sig, last_block_time = existing_txs[-1]
                    if last_block_time >= end_ts:
                        before_sig = Signature(last_sig)

                existing_signatures = {deserialize_tx_signature(x) for x, _ in existing_txs}
                log.debug(
                    'Querying solana signatures for %s belonging to %s in range %s-%s with '
                    'before=%s, until=%s, and %s existing signatures.',
                    ata_or_account,
                    address,
                    start_ts,
                    end_ts,
                    before_sig,
                    until_sig,
                    len(existing_signatures),
                )
                if sigs_to_query := [x for x in self.node_inquirer.query_tx_signatures_for_address(
                    address=ata_or_account,
                    until=until_sig,
                    before=before_sig,
                ) if x not in existing_signatures]:
                    self._save_pending_signatures(ata_or_account, add=sigs_to_query)
                    queried_signatures, _ = self.query_transactions_for_signatures(
                        signatures=sigs_to_query,
                        relevant_address=ata_or_account,
                    )
                    pending_range[ata_or_account] = sigs_to_query
                    if return_queried_hashes:
                        new_signatures.extend(queried_signatures)

                    log.debug(
                        'Finished querying solana transactions for %s belonging to %s. Queried %s '
                        'new signatures.',
                        ata_or_account,
                        address,
                        len(queried_signatures),
                    )
                else:
                    log.debug(
                        'No new solana transactions found for %s belonging to %s.',
                        ata_or_account,
                        address,
                    )

            missing = set()
            for account, requested in pending_range.items():
                saved = self.dbtx.map_existing_transactions(requested, account)
                self._save_pending_signatures(account, remove=saved)
                missing.update(set(requested) - saved)

            if missing:
                raise IncompleteTransactionsQuery(
                    f'{len(missing)} Solana transactions are missing for {address}.',
                )
        finally:
            self._send_tx_status_message(
                address=address,
                period=(start_ts, end_ts),
                status=TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED,
            )
        return new_signatures if return_queried_hashes else None
