import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from rotkehlchen.chain.evm.l2_with_l1_fees.types import (
    L1_ORIGINATED_TX_TYPE,
    L2WithL1FeesTransaction,
)
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import DBFilter
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import read_integer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_timestamp
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    EvmTransactionAuthorization,
    EVMTxHash,
    deserialize_evm_tx_hash,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def unresolved_l1_fee_condition(receipts: str) -> str:
    """SQL condition matching the transactions whose L1 fee still needs a lookup, given the
    alias of the joined evmtx_receipts. L1 originated transactions are left out since their
    fee is always zero and is set without asking any remote. Binds L1_ORIGINATED_TX_TYPE."""
    return (
        f'{receipts}.type!=? AND {receipts}.tx_id IN '
        '(SELECT tx_id FROM optimism_transactions WHERE l1_fee IS NULL)'
    )


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class DBResolvedL1FeeFilter(DBFilter):
    """Leaves out the transactions of an undecoded transactions query whose L1 fee is still
    unresolved. That query joins the receipts as `A`."""

    def prepare(self) -> tuple[list[str], list[Any]]:
        condition = unresolved_l1_fee_condition(receipts='A')
        return [f'NOT ({condition})'], [L1_ORIGINATED_TX_TYPE]


class DBL2WithL1FeesTx(DBEvmTx):
    # receipt type is included at index 14, shifting auth fields to start at 15
    AUTHORIZATION_DATA_START_INDEX: ClassVar[int] = 15

    @staticmethod
    def set_l1_fee(write_cursor: DBCursor, tx_id: int, l1_fee: int) -> None:
        write_cursor.execute(
            'INSERT INTO optimism_transactions(tx_id, l1_fee) VALUES (?, ?)'
            ' ON CONFLICT(tx_id) DO UPDATE SET l1_fee=excluded.l1_fee '
            "WHERE optimism_transactions.l1_fee IS NULL OR excluded.l1_fee!='0'",
            (tx_id, str(l1_fee)),
        )

    def get_hashes_with_unresolved_l1_fee(
            self,
            chain_id: ChainID,
            tx_hashes: Sequence[EVMTxHash],
    ) -> set[EVMTxHash]:
        """Return which of the given transactions have an L1 fee that still needs a lookup."""
        unresolved: set[EVMTxHash] = set()
        condition = unresolved_l1_fee_condition(receipts='receipts')
        with self.db.conn.read_ctx() as cursor:
            for chunk, placeholders in get_query_chunks(data=tx_hashes):
                unresolved.update(deserialize_evm_tx_hash(row[0]) for row in cursor.execute(
                    'SELECT txs.tx_hash FROM evm_transactions AS txs INNER JOIN evmtx_receipts '
                    'AS receipts ON receipts.tx_id=txs.identifier WHERE txs.chain_id=? AND '
                    f'txs.tx_hash IN ({placeholders}) AND {condition}',
                    (chain_id.serialize_for_db(), *chunk, L1_ORIGINATED_TX_TYPE),
                ))
        return unresolved

    def add_transactions(
            self,
            write_cursor: DBCursor,
            evm_transactions: list[L2WithL1FeesTransaction],  # type: ignore[override]
            relevant_address: ChecksumEvmAddress | None,
    ) -> list[EVMTxHash]:
        """Adds L2WithL1Fees transactions to the database. Returns newly-inserted tx hashes.

        These transactions are used by all L2 chains with an extra L1 fee structure
        """
        newly_inserted = super().add_transactions(
            write_cursor,
            evm_transactions,  # type: ignore[arg-type]
            relevant_address,
        )

        tx_tuples = [
            (None if tx.l1_fee is None else str(tx.l1_fee), tx.tx_hash, tx.chain_id.serialize_for_db())  # noqa: E501
            for tx in evm_transactions
        ]
        query = """
            INSERT INTO optimism_transactions(tx_id, l1_fee)
            SELECT evm_transactions.identifier, ? FROM
            evm_transactions WHERE tx_hash=? and chain_id=?
            ON CONFLICT(tx_id) DO UPDATE SET l1_fee=excluded.l1_fee
            WHERE excluded.l1_fee IS NOT NULL AND (
                optimism_transactions.l1_fee IS NULL OR
                (optimism_transactions.l1_fee='0' AND excluded.l1_fee!='0')
            )
        """
        write_cursor.executemany(query, tx_tuples)
        return newly_inserted

    def _form_evm_transaction_dbquery(self, query: str, bindings: list[Any]) -> tuple[str, list[tuple]]:  # noqa: E501
        base_select = (
            'SELECT evm_transactions.tx_hash, evm_transactions.chain_id, evm_transactions.timestamp, '  # noqa: E501
            'evm_transactions.block_number, evm_transactions.from_address, evm_transactions.to_address, '  # noqa: E501
            'evm_transactions.value, evm_transactions.gas, evm_transactions.gas_price, evm_transactions.gas_used, '  # noqa: E501
            'evm_transactions.input_data, evm_transactions.nonce, evm_transactions.identifier, OP.l1_fee, r.type, auth.nonce AS auth_nonce, auth.delegated_address '  # noqa: E501
            'FROM evm_transactions '
            'LEFT JOIN optimism_transactions AS OP ON evm_transactions.identifier=OP.tx_id '
            'LEFT JOIN evmtx_receipts AS r ON evm_transactions.identifier = r.tx_id '
            'LEFT JOIN evm_transactions_authorizations AS auth ON evm_transactions.identifier = auth.tx_id'  # noqa: E501
        )

        return f'{base_select} {query}', bindings

    def _build_evm_transaction(self, result: tuple[Any, ...], authorization_list_result: list[tuple[int, ChecksumEvmAddress]]) -> L2WithL1FeesTransaction:  # noqa: E501
        return L2WithL1FeesTransaction(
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
            l1_fee=None if result[13] is None else int(result[13]),
            tx_type=0 if result[14] is None else result[14],  # the receipt may not have been pulled yet  # noqa: E501
            authorization_list=None if len(authorization_list_result) == 0 else [
                EvmTransactionAuthorization(nonce=entry[0], delegated_address=entry[1])
                for entry in authorization_list_result
            ],
        )

    def add_or_ignore_receipt_data(
            self,
            write_cursor: DBCursor,
            chain_id: ChainID,
            data: dict[str, Any],
    ) -> int:
        """Adds L2WithL1Fees receipt data and any resolved L1 fee in the receipt.
        Returns the db identifier of the transaction corresponding to this receipt.
        """
        tx_id = super().add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=chain_id,
            data=data,
        )

        if data.get('l1Fee') is None:
            return tx_id

        try:
            l1_fee = read_integer(data, 'l1Fee')
        except DeserializationError as e:
            log.warning(f'Failed to get L1 fee from receipt while adding receipt to the DB due to {e!s}.')  # noqa: E501
            return tx_id

        self.db.evm_transaction_generation += 1
        self.set_l1_fee(write_cursor=write_cursor, tx_id=tx_id, l1_fee=l1_fee)

        return tx_id
