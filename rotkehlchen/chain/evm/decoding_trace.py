"""Share a parent trace between native transfer decoding and protocol fee lookups."""
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from rotkehlchen.types import (
        ChainID,
        EvmImportedInternalTransfer,
        EvmInternalTransaction,
        EVMTxHash,
    )


class InternalPaymentsChanged(Exception):
    """Restart native event decoding before saving events based on an incomplete trace."""


@dataclass(slots=True)
class DecodingTrace:
    chain_id: ChainID
    tx_hash: EVMTxHash
    preview: bool
    initial: list[EvmInternalTransaction | EvmImportedInternalTransfer] | None = None
    preview_rows: list[EvmInternalTransaction] | None = None

    def check_payments(self, transactions: list[EvmInternalTransaction]) -> None:
        """Trace ids and gas can differ between sources without changing any payment."""
        if self.initial is not None and (
            len(self.initial) != len(transactions) or any(
                (old.from_address, old.to_address, old.value) !=
                (new.from_address, new.to_address, new.value)
                for old, new in zip(self.initial, transactions, strict=True)
            )
        ):
            raise InternalPaymentsChanged


DECODING_TRACE: Final[ContextVar[DecodingTrace | None]] = ContextVar(
    'decoding_trace', default=None,
)


def get_decoding_trace(chain_id: ChainID, tx_hash: EVMTxHash) -> DecodingTrace | None:
    if (trace := DECODING_TRACE.get()) is not None and (
        trace.chain_id == chain_id and trace.tx_hash == tx_hash
    ):
        return trace
    return None
