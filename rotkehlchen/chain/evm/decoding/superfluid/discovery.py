"""Discover CFA activity independently of address transaction and ERC20 transfer indexes."""
import json
import logging
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from eth_abi import decode
from eth_abi.exceptions import DecodingError

from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, cause_of
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.locations.chains import location_from_chain_id
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import deserialize_evm_tx_hash
from rotkehlchen.utils.misc import bytes_to_address

from .constants import CFA_V1_ADDRESSES, COVERAGE_PREFIX, CPT_SUPERFLUID, FLOW_UPDATED_TOPIC

if TYPE_CHECKING:
    from eth_typing import ABI

    from rotkehlchen.chain.evm.transactions import EvmTransactions
    from rotkehlchen.types import ChainID, ChecksumEvmAddress

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))
FLOW_ABI: Final[ABI] = [{
    'name': 'FlowUpdated', 'type': 'event', 'anonymous': False,
    'inputs': [
        {'indexed': True, 'name': 'token', 'type': 'address'},
        {'indexed': True, 'name': 'sender', 'type': 'address'},
        {'indexed': True, 'name': 'receiver', 'type': 'address'},
        {'indexed': False, 'name': 'flowRate', 'type': 'int96'},
        {'indexed': False, 'name': 'totalSenderFlowRate', 'type': 'int256'},
        {'indexed': False, 'name': 'totalReceiverFlowRate', 'type': 'int256'},
        {'indexed': False, 'name': 'userData', 'type': 'bytes'},
    ],
}]


class FlowLog(NamedTuple):
    """The independent index survives deletion or editing of the decoded event."""
    block: int
    log_index: int
    tx: str
    asset: str
    sender: str
    receiver: str
    raw_rate: int

    @classmethod
    def parse(cls, chain: ChainID, entry: dict[str, Any]) -> FlowLog:
        topic, *addresses = (bytes.fromhex(t.removeprefix('0x')) for t in entry['topics'])
        if (
            topic != FLOW_UPDATED_TOPIC or len(addresses) != 3 or
            any(len(a) != 32 or a[:12] != bytes(12) or a == bytes(32) for a in addresses) or
            entry.get('removed') or entry['address'].lower() != CFA_V1_ADDRESSES[chain].lower()
        ):
            raise ValueError('Invalid CFA log')

        token, sender, receiver = map(bytes_to_address, addresses)
        rate, _, _, _ = decode(
            ['int96', 'int256', 'int256', 'bytes'],
            bytes.fromhex(entry['data'].removeprefix('0x')),
        )
        tx = deserialize_evm_tx_hash(entry['transactionHash'])
        if rate < 0 or len(tx) != 32 or sender == receiver:
            raise ValueError('Invalid CFA update')
        return cls(
            int(entry['blockNumber']), int(entry['logIndex']), bytes(tx).hex(),
            evm_address_to_identifier(token, chain), sender, receiver, rate,
        )


def discover_flows(
        transactions: EvmTransactions,
        account: ChecksumEvmAddress,
        to_block: int,
        failure_causes: set[FailureCause] | None = None,
) -> bool:
    """Backfill both indexed endpoints for known users, including third-party starts.

    Only advance the per-account cursor after both filters and the receipt import succeed.
    Use RPC directly because wildcard topics are unreliable on address indexers. A sync's
    requested end time can exceed its last block's timestamp. Return False if a required
    scan failed so transaction sync reports incomplete coverage to the user.
    """
    inquirer, database = transactions.evm_inquirer, transactions.database
    if (chain := inquirer.chain_id) not in CFA_V1_ADDRESSES:
        return True

    generation = database.evm_transaction_purge_generation
    key = f'{COVERAGE_PREFIX}{chain.value}:{account}'
    with database.conn.read_ctx() as cursor:
        if (row := cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?', (key,),
        ).fetchone()) is not None:
            previous, through, records = json.loads(row[0])
            first = previous + 1
        elif cursor.execute(
            'SELECT 1 FROM chain_events_info c JOIN history_events h ON h.identifier=c.identifier '
            'WHERE c.counterparty=? AND h.location=? AND (h.location_label=? OR '
            "(json_valid(h.extra_data) AND ? IN (json_extract(h.extra_data,'$.sender'), "
            "json_extract(h.extra_data,'$.receiver')))) LIMIT 1",
            (CPT_SUPERFLUID, location_from_chain_id(chain), account, account),
        ).fetchone() is not None:
            first, through, records = 0, 0, []
        else:
            return True

    if first > to_block:
        return True

    try:
        nodes = inquirer.default_call_order(skip_indexers=True)
        end = inquirer.get_block_timestamp(
            to_block, full_transactions=False, call_order=nodes, ignore_cache=True,
        )
        updates: set[FlowLog] = set()
        for endpoint in ('sender', 'receiver'):
            for entry in inquirer.get_logs(
                contract_address=CFA_V1_ADDRESSES[chain], abi=FLOW_ABI,
                event_name='FlowUpdated', argument_filters={endpoint: account},
                from_block=first, to_block=to_block, call_order=nodes,
                initial_block_range=9_999_999,
            ):
                change = FlowLog.parse(chain, entry)
                if (
                    not first <= change.block <= to_block or
                    account != getattr(change, endpoint)
                ):
                    raise ValueError('Unexpected CFA log outside the requested range')
                updates.add(change)

        # A decoded event already uses the stored parent timestamp. Its independent
        # evidence must come from the RPC block, even when the indexer warmed the cache.
        ordered = sorted(updates)
        block_times = {to_block: end}
        for item in ordered:
            if item.block not in block_times:
                block_times[item.block] = inquirer.get_block_timestamp(
                    item.block, full_transactions=False, call_order=nodes, ignore_cache=True,
                )

        timestamps, _ = transactions._batch_ensure_evm_txns_in_db(  # pylint: disable=protected-access
            tx_hashes=[deserialize_evm_tx_hash(item.tx) for item in ordered],
            relevant_address=account,
        )
        last_timestamp = through
        for item in ordered:
            timestamp = block_times[item.block]
            if timestamps[deserialize_evm_tx_hash(item.tx)] != timestamp:
                raise ValueError(f'CFA parent timestamp disagrees with block {item.block}')
            if not last_timestamp <= timestamp <= end:
                raise ValueError('Inconsistent CFA timestamp')
            records.append((item, timestamp))
            last_timestamp = timestamp
    except (RemoteError, InputError, DeserializationError, DecodingError, KeyError, ValueError,
            TypeError, AttributeError, OverflowError) as e:
        log.warning('Could not verify Superfluid flows for %s on %s: %s', account, chain, e)
        if failure_causes is not None:
            failure_causes.add(cause_of(e, FailureCause.BAD_DATA))
        return False

    with database.user_write() as cursor:
        if generation != database.evm_transaction_purge_generation or cursor.execute(
            'SELECT 1 FROM blockchain_accounts WHERE blockchain=? AND account=?',
            (chain.to_blockchain().value, account),
        ).fetchone() is None:
            return True  # The account or its transactions were purged during the indexed scan.
        cursor.execute(
            'INSERT INTO key_value_cache(name, value) VALUES(?, ?) ON CONFLICT(name) '
            "DO UPDATE SET value=excluded.value WHERE json_extract(value, '$[0]') < ?",
            (key, json.dumps((to_block, end, records)), to_block),
        )
        if cursor.rowcount == 0:
            return True  # Another sync already verified at least this far.
        active = {}
        for record, _ in records:
            active[tuple(record[3:6])] = record[-1]
        if updates or (end > through and any(active.values())):
            mark_stale_from_ts(cursor, (through or records[0][1]) * 1000)
    return True
