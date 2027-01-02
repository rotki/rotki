"""Compare recipient withdrawals with execution payloads without running the sync machinery."""
from collections import defaultdict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from web3.exceptions import BlockNotFound

from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.diagnostics import get_processing_state
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.eth2 import EthBlockEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import TimestampMS
from rotkehlchen.utils.misc import from_gwei

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import ChecksumEvmAddress

MAX_STAKING_BLOCKS: Final = 32


class Withdrawal(NamedTuple):
    block_number: int
    timestamp_ms: TimestampMS
    validator_index: int
    amount: FVal


def _quantity(value: object) -> int:
    if isinstance(value, str) and value.startswith('0x'):
        value = int(value, 16)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**64:
        raise ValueError('Expected uint64 RPC quantity')
    return value


def _block_hash(value: object) -> bytes:
    """Web3 returns parentHash as bytes, while indexers return hex strings."""
    if isinstance(value, str) and value.startswith('0x'):
        value = bytes.fromhex(value[2:])
    if not isinstance(value, bytes) or len(value) != 32:
        raise ValueError('Invalid block hash')
    return value


def read_staking_blocks(
        node: EvmNodeInquirer,
        address: ChecksumEvmAddress,
        from_block: int,
        to_block: int,
) -> tuple[dict[int, TimestampMS], list[Withdrawal], dict[int, bool | None]]:
    """Check the whole withdrawal sequence before filtering by recipient."""
    times: dict[int, TimestampMS] = {}
    withdrawals: list[Withdrawal] = []
    fee_recipients: dict[int, bool | None] = {}
    previous_hash = previous_index = None
    for number in range(from_block, to_block + 1):
        checkpoint()
        try:
            block = node.get_block_by_number(num=number, full_transactions=False)
            if _quantity(block['number']) != number or not isinstance(block['withdrawals'], list):
                raise ValueError('Missing withdrawal evidence')
            timestamp = TimestampMS(_quantity(block['timestamp']) * 1000)
            if not 0 < timestamp < 2**63:
                raise ValueError('Invalid block time')
            if previous_hash is not None and (
                _block_hash(block['parentHash']) != previous_hash or timestamp <= times[number - 1]
            ):
                raise ValueError('Inconsistent execution blocks')
            previous_hash = _block_hash(block['hash'])
            times[number] = timestamp
            miner = block.get('miner')
            fee_recipients[number] = (
                deserialize_evm_address(miner) == address if isinstance(miner, str) else None
            )
            for row in block['withdrawals']:
                if not isinstance(row, Mapping) or not isinstance(row['address'], str):
                    raise ValueError('Malformed withdrawal')
                index = _quantity(row['index'])
                if previous_index is not None and index != previous_index + 1:
                    raise ValueError('Discontinuous withdrawal indices')
                previous_index = index
                validator = _quantity(row['validatorIndex'])
                if (amount := _quantity(row['amount'])) == 0:
                    raise ValueError('Zero withdrawal amount')
                if deserialize_evm_address(row['address']) == address:
                    withdrawals.append(Withdrawal(number, timestamp, validator, from_gwei(amount)))
        except (KeyError, ValueError, TypeError, DeserializationError, BlockNotFound) as e:
            raise RemoteError(
                f'Incomplete withdrawal data for block {number}: {e}', cause=FailureCause.BAD_DATA,
            ) from e

    return times, withdrawals, fee_recipients


def _local_rewards(
        cursor: DBCursor,
        address: ChecksumEvmAddress,
        from_block: int,
        to_block: int,
) -> dict[int, list[int]]:
    """Proposals can use custom groups. Actual MEV payments retain the default
    group even when resetting block production removes the proposal and relay report.
    """
    groups = {
        EthBlockEvent.form_group_identifier(number): number
        for number in range(from_block, to_block + 1)
    }
    rewards: dict[int, list[int]] = defaultdict(list)
    for number, group, identifier, recipient in cursor.execute(
        'SELECT s.is_exit_or_blocknumber, h.group_identifier, h.identifier, h.location_label '
        'FROM history_events h JOIN eth_staking_events_info s ON s.identifier=h.identifier '
        'WHERE h.entry_type=? AND s.is_exit_or_blocknumber BETWEEN ? AND ?',
        (HistoryBaseEntryType.ETH_BLOCK_EVENT.serialize_for_db(), from_block, to_block),
    ):
        groups[group] = number
        if recipient == address:
            rewards[number].append(identifier)

    for chunk, placeholders in get_query_chunks(list(groups)):
        for group, identifier in cursor.execute(
            'SELECT group_identifier, identifier FROM history_events WHERE entry_type=? '
            'AND location=? AND location_label=? AND asset=? AND subtype=? '
            f'AND group_identifier IN ({placeholders})',
            (HistoryBaseEntryType.EVM_EVENT.serialize_for_db(), LOCATION_ETHEREUM, address,
             A_ETH.identifier, HistoryEventSubType.MEV_REWARD.serialize(), *chunk),
        ):
            rewards[groups[group]].append(identifier)

    return {number: sorted(identifiers) for number, identifiers in rewards.items()}


def reconcile_eth_staking(
        database: DBHandler,
        node: EvmNodeInquirer,
        address: ChecksumEvmAddress,
        from_block: int,
        to_block: int,
) -> dict[str, Any]:
    """Scan an inclusive range. Match exact rows first and preserve multiplicity."""
    if not 1 <= from_block <= to_block < from_block + MAX_STAKING_BLOCKS:
        raise InputError('Invalid staking scan range')

    times, withdrawals, fee_recipients = read_staking_blocks(node, address, from_block, to_block)
    local: dict[int, list[tuple[int, int, FVal]]] = defaultdict(list)
    with database.conn.read_snapshot_ctx() as cursor:
        processing = get_processing_state(cursor, database)
        local_rewards = _local_rewards(cursor, address, from_block, to_block)
        tracked = {idx for idx, in cursor.execute(
            'SELECT validator_index FROM eth2_validators WHERE validator_index IS NOT NULL',
        )}
        for event_id, ts, amount, validator in cursor.execute(
            'SELECT h.identifier, h.timestamp, h.amount, s.validator_index FROM history_events h '
            'JOIN eth_staking_events_info s ON s.identifier=h.identifier '
            'WHERE h.entry_type=? AND h.location_label=? AND h.timestamp BETWEEN ? AND ? '
            'ORDER BY h.timestamp, h.identifier',
            (HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT.serialize_for_db(), address,
             times[from_block], times[to_block]),
        ):
            local[validator].append((event_id, ts, FVal(amount)))

    results: list[dict[str, Any]] = []
    unmatched = []
    for entry in withdrawals:
        candidates = local[entry.validator_index]
        match = next((row for row in candidates if row[1:] == (entry.timestamp_ms, entry.amount)), None)  # noqa: E501
        result = {
            'validator_index': entry.validator_index,
            'tracked': entry.validator_index in tracked,
            'block_number': entry.block_number,
            'amount': str(entry.amount),
            'timestamp_ms': entry.timestamp_ms,
        }
        results.append(result)
        if match is None:
            unmatched.append((entry, result))
        else:
            candidates.remove(match)
            result.update(status='matched', event_identifier=match[0])

    for entry, result in unmatched:
        candidates = local[entry.validator_index]
        possible = [
            row for row in candidates if row[1] == entry.timestamp_ms or row[2] == entry.amount
        ]
        if len(possible) == 1 and sum(
            other.validator_index == entry.validator_index and
            (other.timestamp_ms == possible[0][1] or other.amount == possible[0][2])
            for other, _ in unmatched
        ) == 1:
            event_id, local_ts, amount = possible[0]
            candidates.remove(possible[0])
            result.update(
                status='wrong_amount' if local_ts == entry.timestamp_ms else 'wrong_timestamp',
                event_identifier=event_id,
                local_amount=str(amount),
                local_timestamp_ms=local_ts,
            )

    # A later unique match may consume the last row for this validator.
    for entry, result in unmatched:
        if 'status' not in result:
            result['status'] = 'ambiguous' if local[entry.validator_index] else 'missing_in_window'

    for validator, rows in local.items():
        for event_id, ts, amount in rows:
            results.append({
                'status': 'possible_duplicate' if any(
                    e.validator_index == validator and e.timestamp_ms == ts and e.amount == amount
                    for e in withdrawals
                ) else 'local_only',
                'validator_index': validator,
                'event_identifier': event_id,
                'local_timestamp_ms': ts,
                'local_amount': str(amount),
            })

    return {
        'location': 'ethereum',
        'processing': processing,
        'blocks_checked': len(times),
        'coverage': 'withdrawals_only',
        'reward_checks': [{
            'block_number': number,
            'fee_recipient': recipient,
            'event_identifiers': local_rewards.get(number, []),
            'status': (
                'fee_recipient_without_local_group' if recipient and number not in local_rewards
                else 'unverified'
            ),
        } for number, recipient in fee_recipients.items()
            if recipient is not False or number in local_rewards],
        'entries': results,
    }
