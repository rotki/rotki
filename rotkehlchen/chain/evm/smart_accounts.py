from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.decoding.erc4337.constants import (
    ERC4337_ENTRYPOINTS,
    USER_OPERATION_EVENT,
)
from rotkehlchen.chain.evm.decoding.safe.constants import SAFE_EXECUTION_SUCCESS
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
    from rotkehlchen.types import ChecksumEvmAddress


def executed_by_smart_account(
        tx_log: EvmTxReceiptLog,
        is_tracked: Callable[[ChecksumEvmAddress], bool],
) -> bool:
    """Whether the log shows that a tracked smart account executed the transaction.

    A smart account never sends its transactions itself. An owner or a relayer sends a Safe
    transaction, and a bundler an ERC-4337 user operation. So the sender of the transaction can't
    tell whether the user made it.
    """
    if len(tx_log.topics) == 0:
        return False

    if tx_log.topics[0] == SAFE_EXECUTION_SUCCESS:
        return is_tracked(tx_log.address)

    return (
        tx_log.topics[0] == USER_OPERATION_EVENT and
        len(tx_log.topics) >= 3 and
        tx_log.address in ERC4337_ENTRYPOINTS and
        is_tracked(bytes_to_address(tx_log.topics[2]))  # the sender of the user operation
    )
