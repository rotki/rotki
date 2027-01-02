"""Build a single block of withdrawal events from execution data and validate the scope."""
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.constants import ONE
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.staking import read_staking_blocks
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.types import SupportedBlockchain
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import ChecksumEvmAddress

MAX_WITHDRAWALS_PER_PLAN: Final = 16


def withdrawal_events(
        node: EvmNodeInquirer,
        address: ChecksumEvmAddress,
        block_number: int,
) -> list[EthWithdrawalEvent]:
    """The caller supplies neither validator indices nor amounts."""
    times, rows, _ = read_staking_blocks(node, address, block_number, block_number)
    timestamp = times[block_number]
    if ts_ms_to_sec(timestamp) > ts_now():
        raise InputError('The withdrawal block has a future timestamp')
    if not 0 < len(rows) <= MAX_WITHDRAWALS_PER_PLAN:
        raise InputError('Expected one to sixteen withdrawals for the recipient in this block')
    if (
        len({row.validator_index for row in rows}) != len(rows) or
        any(row.validator_index >= 2**63 for row in rows)
    ):
        raise InputError('Invalid or ambiguous withdrawal evidence')

    return [EthWithdrawalEvent(
        validator_index=row.validator_index,
        timestamp=timestamp,
        amount=row.amount,
        withdrawal_address=address,
        is_exit=False,
    ) for row in rows]


def check_withdrawals(
        database: DBHandler,
        cursor: DBCursor,
        address: ChecksumEvmAddress,
        events: Sequence[EthWithdrawalEvent],
) -> None:
    """Check under the write lock again immediately before inserting the entire batch.

    A withdrawal group is keyed by validator and UTC day. Even a customized group or a
    withdrawal with a different recipient for that validator on the same day needs review.
    """
    if not database.is_blockchain_account_tracked(cursor, SupportedBlockchain.ETHEREUM, address):
        raise InputError('The withdrawal recipient must be a tracked Ethereum account')

    for event in events:
        ts = ts_ms_to_sec(event.timestamp)
        row = cursor.execute(
            'SELECT ownership_proportion FROM eth2_validators WHERE validator_index=? '
            'AND withdrawal_address=? AND activation_timestamp<=? '
            'AND (withdrawable_timestamp IS NULL OR withdrawable_timestamp>?) '
            'AND (exited_timestamp IS NULL OR exited_timestamp>?)',
            (event.validator_index, address, ts, ts, ts),
        ).fetchone()
        if row is None or FVal(row[0]) != ONE:
            raise InputError('Only non-exit withdrawals from fully owned tracked validators '
                             'with a matching recipient can be added')

        start = event.timestamp - event.timestamp % DAY_IN_MILLISECONDS
        if cursor.execute(
            'SELECT 1 FROM history_events h JOIN eth_staking_events_info s '
            'ON s.identifier=h.identifier WHERE h.entry_type=? AND s.validator_index=? '
            'AND h.timestamp>=? AND h.timestamp<? LIMIT 1',
            (HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
             event.validator_index, start, start + DAY_IN_MILLISECONDS),
        ).fetchone() or cursor.execute(
            'SELECT 1 FROM history_events WHERE group_identifier=? LIMIT 1',
            (event.group_identifier,),
        ).fetchone():
            raise InputError('A withdrawal or group already exists for this validator and day')


def withdrawal_details(event: EthWithdrawalEvent) -> dict[str, Any]:
    return {
        'validator_index': event.validator_index,
        'amount': str(event.amount),
        'timestamp_ms': event.timestamp,
        'address': event.location_label,
        'is_exit': bool(event.is_exit_or_blocknumber),
    }
