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
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, MissingAPIKey, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.types import SolanaAddress, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import get_chunks, ts_now

if TYPE_CHECKING:
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.db.dbhandler import DBHandler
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
            if len(txs := self.dbtx.get_transactions(
                cursor=cursor,
                filter_=SolanaTransactionsFilterQuery.make(signature=signature),
            )) == 1:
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

    def query_transactions_for_address(self, address: SolanaAddress) -> None:
        """Query the transactions for the given address and save them to the DB.
        Retry outstanding signatures even when discovery returns no new transactions.
        May raise RemoteError if there is a problem with querying the external service.
        """
        with self.address_tx_locks.setdefault(address, Lock()):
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
        pending = {}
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
                attempts = self._prepare_pending_signatures(ata_or_account, signatures)
                if to_query := [
                    sig for sig, count in attempts.items() if count < MAX_SIGNATURE_FAILED_ATTEMPTS
                ]:
                    pending[ata_or_account] = attempts
                    self.query_transactions_for_signatures(
                        signatures=to_query,
                        relevant_address=ata_or_account,
                    )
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
                )

            # Another ATA or the backfill may have recovered a missing transaction.
            missing = set()
            for account, attempts in pending.items():
                with self.database.conn.read_ctx() as cursor:
                    existing = self.dbtx.get_existing_signatures(cursor, list(attempts))
                for sig in existing:
                    del attempts[sig]

                for sig, count in attempts.items():
                    if count >= MAX_SIGNATURE_FAILED_ATTEMPTS:
                        continue

                    attempts[sig] = count + 1
                    if attempts[sig] == MAX_SIGNATURE_FAILED_ATTEMPTS:
                        log.error(
                            'Giving up on solana transaction %s for %s after %s failed attempts.',
                            sig, account, attempts[sig],
                        )
                    else:
                        missing.add(sig)

                self._save_pending_signatures(account, attempts)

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
    ) -> dict[Signature, int]:
        """Save new signatures before a partial batch can advance the sync cursor.
        Keep exhausted signatures only while discovery still returns them above the cursor.
        """
        attempts = dict.fromkeys(discovered, 0)
        with self.database.conn.read_ctx() as cursor:
            saved = self.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.SOLANA_PENDING_SIGNATURES,
                address=address,
            )
        dropped_exhausted = False
        if saved is not None:
            for entry in saved.split():
                raw_sig, _, failures = entry.partition(':')
                sig, count = Signature.from_string(raw_sig), int(failures or 0)
                if count < MAX_SIGNATURE_FAILED_ATTEMPTS or sig in attempts:
                    attempts[sig] = count
                else:
                    dropped_exhausted = True

        if dropped_exhausted or 0 in attempts.values():
            self._save_pending_signatures(address, attempts)

        return attempts

    def _save_pending_signatures(
            self,
            address: SolanaAddress,
            attempts: dict[Signature, int],
    ) -> None:
        with self.database.conn.write_ctx() as write_cursor:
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
    ) -> None:
        """Query and persist any missing transactions at or after from_slot.

        The marker is removed once every returned signature for the account and its ATAs is present
        in the DB. Failed queries leave it in place for the next sync, unless
        MAX_BACKFILL_FAILED_ATTEMPTS consecutive runs recover nothing. May raise RemoteError if
        querying signatures fails, which doesn't count as a failed attempt.
        """
        completed, recovered_any = True, False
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
            for signatures in self.node_inquirer.query_tx_signature_pages_for_address(
                address=ata_or_account,
                until=until,
                min_slot=from_slot,
            ):
                with self.database.conn.read_ctx() as cursor:
                    existing_count = len(self.dbtx.get_existing_signatures(
                        cursor=cursor,
                        signatures=signatures,
                    ))

                self.query_transactions_for_signatures(
                    signatures=signatures,
                    relevant_address=ata_or_account,
                )

                with self.database.conn.read_ctx() as cursor:
                    missing_signatures = set(signatures) - self.dbtx.get_existing_signatures(
                        cursor=cursor,
                        signatures=signatures,
                    )
                if len(signatures) - len(missing_signatures) > existing_count:
                    recovered_any = True

                if len(missing_signatures) != 0:
                    completed = False
                    log.error(
                        'Failed to complete solana transaction backfill for %s belonging to %s. '
                        '%s transactions remain.',
                        ata_or_account,
                        address,
                        len(missing_signatures),
                    )

        if not completed:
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

    @overload
    def query_transactions_for_signatures(
            self,
            signatures: list[Signature],
            relevant_address: SolanaAddress,
            return_queried_hashes: Literal[True],
    ) -> list[Signature]:
        ...

    @overload
    def query_transactions_for_signatures(
            self,
            signatures: list[Signature],
            relevant_address: SolanaAddress,
            return_queried_hashes: Literal[False] = False,
    ) -> None:
        ...

    @overload
    def query_transactions_for_signatures(
            self,
            signatures: list[Signature],
            relevant_address: SolanaAddress,
            return_queried_hashes: bool = False,
    ) -> list[Signature] | None:
        ...

    def query_transactions_for_signatures(
            self,
            signatures: list[Signature],
            relevant_address: SolanaAddress,
            return_queried_hashes: bool = False,
    ) -> list[Signature] | None:
        """Query the transactions for the given signatures from either Helius or the RPCs,
        and save them to the DB.
        """
        solana_tx_db = DBSolanaTx(database=self.database)
        existing_sigs: set[Signature] = set()
        with self.database.conn.read_ctx() as cursor:
            existing_sigs.update(solana_tx_db.get_existing_signatures(
                cursor=cursor,
                signatures=signatures,
            ))

        # Filter out any signatures that are already in the DB. For instance, some txs are returned
        # both for the main user address and for one of its ATAs, and will have already been
        # queried when it's present here for the second address.
        filtered_signatures = [x for x in signatures if x not in existing_sigs]
        queried_signatures: list[Signature] | None = [] if return_queried_hashes else None
        try:
            received = self.helius.get_transactions(
                signatures=[str(x) for x in filtered_signatures],
                relevant_address=relevant_address,
                return_queried_hashes=True,
            )
        except (RemoteError, MissingAPIKey) as e:
            log.debug(
                f'Unable to query solana transactions from Helius due to {e!s} '
                f'Falling back to querying from the RPCs for address {relevant_address}.',
            )
        else:
            # A successful Helius response can omit transactions or contain invalid entries.
            if queried_signatures is not None:
                queried_signatures.extend(received)
            existing_sigs.update(received)
            filtered_signatures = [sig for sig in filtered_signatures if sig not in existing_sigs]

        for chunk in get_chunks(filtered_signatures, RPC_TX_BATCH_SIZE):
            txs, token_accounts_mappings = [], {}
            for signature in chunk:
                try:
                    tx, token_accounts_mapping = self.node_inquirer.get_transaction_for_signature(signature)  # noqa: E501
                    txs.append(tx)
                    if queried_signatures is not None:
                        queried_signatures.append(tx.signature)
                    token_accounts_mappings.update(token_accounts_mapping)
                except (RemoteError, DeserializationError) as e_:
                    log.error(
                        f'Failed to query solana transaction with signature {signature} '
                        f'from the RPCs due to {e_!s}. Skipping.',
                    )
                    continue

            with self.database.conn.write_ctx() as write_cursor:
                solana_tx_db.add_transactions(
                    write_cursor=write_cursor,
                    solana_transactions=txs,
                    relevant_address=relevant_address,
                )
                solana_tx_db.add_token_account_mappings(
                    write_cursor=write_cursor,
                    token_accounts_mappings=token_accounts_mappings,
                )
        return queried_signatures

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

                existing_signatures = [deserialize_tx_signature(x) for x, _ in existing_txs]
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
                if (
                    len(sigs_to_query := [x for x in self.node_inquirer.query_tx_signatures_for_address(  # noqa: E501
                        address=ata_or_account,
                        until=until_sig,
                        before=before_sig,
                    ) if x not in existing_signatures]) != 0 and
                    (queried_signatures := self.query_transactions_for_signatures(
                        signatures=sigs_to_query,
                        relevant_address=ata_or_account,
                        return_queried_hashes=return_queried_hashes,
                    )) is not None
                ):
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
        finally:
            self._send_tx_status_message(
                address=address,
                period=(start_ts, end_ts),
                status=TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED,
            )
        return new_signatures if return_queried_hashes else None
