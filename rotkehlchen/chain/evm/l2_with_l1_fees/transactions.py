import logging
from abc import ABC
from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.evm.constants import GENESIS_HASH
from rotkehlchen.chain.evm.l2_with_l1_fees.types import (
    L1_ORIGINATED_TX_TYPE,
    L2WithL1FeesTransaction,
    is_l1_originated_tx,
)
from rotkehlchen.chain.evm.transactions import EvmTransactions
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import maybe_read_integer, read_integer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import EVMTxHash, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.chain.evm.structures import EvmTxReceipt
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class L2WithL1FeesTransactions(EvmTransactions, ABC):
    """
    An intermediary transactions class to be inherited by L2 chains with an extra L1 Fee structure.
    """

    def __init__(
            self,
            node_inquirer: EvmNodeInquirer,
            database: DBHandler,
    ) -> None:
        super().__init__(evm_inquirer=node_inquirer, database=database)
        self.dbevmtx = DBL2WithL1FeesTx(database)

    def _enrich_receipts(
            self,
            receipts: list[dict[str, Any]],
            *,
            retry_zero_fee: bool = False,
    ) -> None:
        """Fill missing receipt fees from indexers before writing the receipt batch.

        Range sync can repair a zero from an indexer listing when the receipt omits the fee.
        Background queries keep already resolved zeros.
        """
        missing: dict[EVMTxHash, dict[str, Any]] = {}
        for receipt in receipts:
            tx_hash = deserialize_evm_tx_hash(receipt['transactionHash'])
            if tx_hash == GENESIS_HASH:
                continue
            if is_l1_originated_tx(receipt):
                # Relayed from L1, so the receipt has no l1Fee field but the fee is zero.
                # Store that instead of asking indexers. See L1_ORIGINATED_TX_TYPE.
                receipt['l1Fee'] = 0
                continue
            try:
                read_integer(receipt, 'l1Fee')
            except (KeyError, DeserializationError):
                missing[tx_hash] = receipt

        if len(missing) == 0:
            return

        placeholders = ','.join('?' for _ in missing)
        with self.database.conn.read_ctx() as cursor:
            rows = cursor.execute(
                'SELECT txs.tx_hash, txs.from_address, txs.block_number, fees.l1_fee '
                'FROM evm_transactions AS txs LEFT JOIN optimism_transactions AS fees '
                'ON txs.identifier=fees.tx_id '
                f'WHERE txs.chain_id=? AND txs.tx_hash IN ({placeholders})',
                (self.evm_inquirer.chain_id.serialize_for_db(), *missing),
            ).fetchall()

        for raw_hash, account, block_number, saved_fee in rows:
            if saved_fee is not None and not (retry_zero_fee and saved_fee == '0'):
                continue
            tx_hash = deserialize_evm_tx_hash(raw_hash)
            if (fee := self.evm_inquirer.maybe_get_l1_fees(
                account=account,
                tx_hash=tx_hash,
                block_number=block_number,
            )) is not None:
                missing[tx_hash]['l1Fee'] = fee

    def ensure_tx_data_exists(
            self,
            cursor: DBCursor | None,
            tx_hash: EVMTxHash,
            relevant_address: ChecksumEvmAddress | None,
    ) -> tuple[L2WithL1FeesTransaction, EvmTxReceipt]:
        """In addition to the base class check, also checks that the transaction has
        a corresponding l1_fee value in the database. If not, pulls it.

        May raise:
        - RemoteError if there is a problem querying the data sources.
        - InputError if the transaction hash does not exist.
        """
        evm_tx, tx_receipt, queried_tx = self._get_or_query_transaction(
            cursor=cursor,
            tx_hash=tx_hash,
            relevant_address=relevant_address,
        )
        assert isinstance(evm_tx, L2WithL1FeesTransaction)
        if evm_tx.l1_fee is not None:
            return evm_tx, tx_receipt

        l1_fee: int | None
        if tx_receipt.tx_type == L1_ORIGINATED_TX_TYPE:
            # Relayed from L1, so no L1 fee exists and asking indexers can never resolve
            # it. Covers rows saved before this was detected. See L1_ORIGINATED_TX_TYPE.
            l1_fee = 0
        elif queried_tx is not None:
            # Deserialization already tried the indexers. Only reuse a fee for the
            # same transaction and block, then recheck the row under the repair lock.
            if (
                not isinstance(queried_tx, L2WithL1FeesTransaction) or
                queried_tx.tx_hash != tx_hash or queried_tx.chain_id != evm_tx.chain_id or
                queried_tx.block_number != evm_tx.block_number or queried_tx.l1_fee is None
            ):
                return evm_tx, tx_receipt

            l1_fee = queried_tx.l1_fee
        elif (l1_fee := self.evm_inquirer.maybe_get_l1_fees(
            account=evm_tx.from_address,
            tx_hash=tx_hash,
            block_number=evm_tx.block_number,
        )) is None:
            # Old rows do not retain raw receipt fields. If indexers cannot repair one,
            # read l1Fee from a freshly queried receipt. Only the receipt is fetched since
            # deserializing the whole transaction would ask the indexers again.
            try:
                receipt = self.evm_inquirer.get_transaction_receipt(tx_hash=tx_hash)
                if deserialize_evm_tx_hash(receipt['transactionHash']) != tx_hash:
                    raise DeserializationError('Receipt hash differs from the stored transaction')

                if maybe_read_integer(
                    receipt, 'blockNumber', default_value=evm_tx.block_number,
                ) != evm_tx.block_number:
                    raise DeserializationError('Receipt block differs from the stored transaction')

                l1_fee = read_integer(receipt, 'l1Fee')
            except (RemoteError, KeyError, DeserializationError) as e:
                log.warning(
                    'Could not repair L1 fee for %s from a receipt due to %r',
                    tx_hash,
                    e,
                )

        if l1_fee is None:
            log.warning(
                'Could not resolve L1 fee for %s on %s', tx_hash, self.evm_inquirer.chain_name,
            )
            return evm_tx, tx_receipt

        with self.database.user_write() as write_cursor:
            # A repull may have deleted the original row and SQLite can reuse its id.
            # Resolve by chain and hash under the same write lock as the fee update.
            current = self.dbevmtx.get_transactions_with_receipts(
                write_cursor, self.evm_inquirer.chain_id, [tx_hash],
            ).get(tx_hash)
            if current is None or current.transaction.block_number != evm_tx.block_number:
                raise InputError(f'Transaction {tx_hash!s} changed during L1 fee lookup')

            assert isinstance(current.transaction, L2WithL1FeesTransaction)
            if current.transaction.l1_fee is None:
                self.database.evm_transaction_generation += 1
                DBL2WithL1FeesTx.set_l1_fee(
                    write_cursor=write_cursor,
                    tx_id=current.transaction.db_id,
                    l1_fee=l1_fee,
                )
                current.transaction.l1_fee = l1_fee

            return current.transaction, current.receipt
