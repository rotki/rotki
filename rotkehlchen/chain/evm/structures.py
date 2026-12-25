import dataclasses
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.chain.evm.constants import SYSTEM_ADDRESS
from rotkehlchen.constants import ZERO
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction, EVMTxHash


@dataclasses.dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class EvmTxReceiptLog:
    log_index: int
    data: bytes
    address: ChecksumEvmAddress
    topics: list[bytes] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class EvmTxReceipt:
    tx_hash: EVMTxHash
    chain_id: ChainID
    contract_address: ChecksumEvmAddress | None
    status: bool  # False if the transaction failed
    tx_type: int
    logs: list[EvmTxReceiptLog] = dataclasses.field(default_factory=list)

    def without_system_logs(self) -> EvmTxReceipt:
        """Exclude EIP-7708 logs from token decoding while preserving the original receipt.

        These logs use the ERC20 Transfer signature for ETH movements already handled via
        the transaction value and internal transfers.
        """
        if self.chain_id == ChainID.ETHEREUM:
            for entry in self.logs:
                if entry.address == SYSTEM_ADDRESS:
                    return dataclasses.replace(
                        self, logs=[log for log in self.logs if log.address != SYSTEM_ADDRESS],
                    )

        return self


class EvmTransactionContext(NamedTuple):
    transaction: EvmTransaction
    receipt: EvmTxReceipt


class SwapData(NamedTuple):
    """Class that holds basic data for swaps"""
    from_asset: Asset
    from_amount: FVal
    to_asset: Asset
    to_amount: FVal
    fee_amount: FVal = ZERO
