"""Build a single block of withdrawal events from execution data and validate the scope."""
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.staking import read_staking_blocks
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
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
) -> bool:
    """Recheck eligibility under the write lock. Return whether any validator is accumulating.

    A withdrawal group is keyed by validator and UTC day. Even a customized group or a
    withdrawal with a different recipient for that validator on the same day needs review.
    """
    if not database.is_blockchain_account_tracked(cursor, SupportedBlockchain.ETHEREUM, address):
        raise InputError('The withdrawal recipient must be a tracked Ethereum account')

    if cursor.execute(
        "SELECT 1 FROM multisettings WHERE name='ignored_asset' AND value=?", (A_ETH.identifier,),
    ).fetchone():
        raise InputError('Ignored ETH withdrawals cannot repair historical balances')

    timestamp = events[0].timestamp
    start = timestamp - timestamp % DAY_IN_MILLISECONDS
    placeholders = ','.join('?' * len(events))
    if cursor.execute(
        'SELECT 1 FROM history_events h JOIN eth_staking_events_info s '
        'ON s.identifier=h.identifier WHERE h.entry_type=? '
        f'AND s.validator_index IN ({placeholders}) AND h.timestamp<? '
        'AND (h.timestamp>=? OR s.is_exit_or_blocknumber=1) LIMIT 1',
        (HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(),
         *(event.validator_index for event in events), start + DAY_IN_MILLISECONDS, start),
    ).fetchone():
        raise InputError('A validator has a prior exit or a withdrawal on the same day')
    if cursor.execute(
        f'SELECT 1 FROM history_events WHERE group_identifier IN ({placeholders}) LIMIT 1',
        tuple(event.group_identifier for event in events),
    ).fetchone():
        raise InputError('A withdrawal group already exists for this validator and day')

    accumulating = False
    ts = ts_ms_to_sec(timestamp)
    for event in events:
        row = cursor.execute(
            'SELECT ownership_proportion, validator_type FROM eth2_validators '
            'WHERE validator_index=? '
            'AND withdrawal_address=? AND activation_timestamp<=? '
            'AND (withdrawable_timestamp IS NULL OR withdrawable_timestamp>?) '
            'AND (exited_timestamp IS NULL OR exited_timestamp>?)',
            (event.validator_index, address, ts, ts, ts),
        ).fetchone()
        if row is None or FVal(row[0]) != ONE:
            raise InputError('Only non-exit withdrawals from fully owned tracked validators '
                             'with a matching recipient can be added')

        accumulating |= row[1] == ValidatorType.ACCUMULATING.value

    return accumulating


def withdrawal_details(event: EthWithdrawalEvent) -> dict[str, Any]:
    return {
        'validator_index': event.validator_index,
        'group_identifier': event.group_identifier,
        'amount': str(event.amount),
        'timestamp_ms': event.timestamp,
        'address': event.location_label,
        'is_exit': bool(event.is_exit_or_blocknumber),
    }


def withdrawals_match(
        cursor: DBCursor,
        identifiers: list[int],
        expected: list[dict[str, Any]],
) -> bool:
    """Check both tables directly. Deserializing a withdrawal assumes ETH and staking fields."""
    if len(identifiers) != len(expected) or not identifiers:
        return False

    saved = {identifier: details for identifier, *details in cursor.execute(
        'SELECT h.identifier, h.group_identifier, h.timestamp, h.location_label, h.amount, '
        's.validator_index, s.is_exit_or_blocknumber FROM history_events h '
        'JOIN eth_staking_events_info s ON s.identifier=h.identifier '
        'WHERE h.entry_type=? AND h.location=? AND h.asset=? AND h.type=? AND h.subtype=? '
        'AND h.sequence_index=0 AND h.ignored=0 '
        'AND h.location_label IN (SELECT account FROM blockchain_accounts WHERE blockchain=?) '
        f'AND h.identifier IN ({",".join("?" * len(identifiers))})',
        (HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(), LOCATION_ETHEREUM,
         A_ETH.identifier, HistoryEventType.STAKING.serialize(),
         HistoryEventSubType.REMOVE_ASSET.serialize(), SupportedBlockchain.ETHEREUM.value,
         *identifiers),
    )}
    return all(saved.get(identifier) == [
        row['group_identifier'], row['timestamp_ms'], row['address'], row['amount'],
        row['validator_index'], row['is_exit'],
    ] for identifier, row in zip(identifiers, expected, strict=True))
