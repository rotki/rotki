import logging
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.assets.asset import DeserializationError, RotkehlchenLogsAdapter
from rotkehlchen.chain.evm.node_inquirer import DEGRADED_INDEXERS
from rotkehlchen.chain.evm.transactions import EvmTransactions
from rotkehlchen.errors.misc import AlreadyExists, RemoteError
from rotkehlchen.types import ChecksumEvmAddress, Timestamp, deserialize_evm_tx_hash
from rotkehlchen.utils.misc import bytes32hexstr_to_address

from .constants import BRIDGE_QUERIED_ADDRESS_PREFIX
from .modules.xdai_bridge.constants import BLOCKREWARDS_ADDRESS

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from eth_typing.abi import ABI

    from rotkehlchen.chain.evm.node_inquirer import QueryEnd
    from rotkehlchen.db.dbhandler import DBHandler

    from .node_inquirer import GnosisInquirer

ADDED_RECEIVER_ABI: Final[ABI] = [{'anonymous': False, 'inputs': [{'indexed': False, 'name': 'amount', 'type': 'uint256'}, {'indexed': True, 'name': 'receiver', 'type': 'address'}, {'indexed': True, 'name': 'bridge', 'type': 'address'}], 'name': 'AddedReceiver', 'type': 'event'}]  # noqa: E501
DEPLOYED_BLOCK: Final = 9053325
DEPLOYED_TS: Final = Timestamp(1539027985)
BRIDGE_CHECKPOINT_INTERVAL: Final = 10

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


@dataclass
class GnosisWithdrawalsQueryParameters:
    expected_topics: set[str]
    gnosis_transactions: GnosisTransactions
    save_progress: Callable[[int], None]
    windows: int = 0
    pending_block: int | None = None


def _process_withdrawals_events_cb(
        last_block_queried: int,
        filters: dict[str, Any],  # pylint: disable=unused-argument
        new_events: list[dict[str, Any]],
        cb_arguments: GnosisWithdrawalsQueryParameters,
) -> None:
    """Advance the checkpoint only after all matching transactions have been stored."""
    for event in new_events:
        if event['topics'][1] in cb_arguments.expected_topics:
            with suppress(AlreadyExists):
                cb_arguments.gnosis_transactions.add_transaction_by_hash(
                    tx_hash=deserialize_evm_tx_hash(event['transactionHash']),
                    associated_address=bytes32hexstr_to_address(event['topics'][1]),
                    must_exist=True,
                )
    # Keep a recovery point even if the provider later stops serving block timestamps.
    if cb_arguments.windows % BRIDGE_CHECKPOINT_INTERVAL == 0:
        cb_arguments.save_progress(last_block_queried)
        cb_arguments.pending_block = None
    else:
        cb_arguments.pending_block = last_block_queried
    cb_arguments.windows += 1


class GnosisTransactions(EvmTransactions):

    def __init__(
            self,
            gnosis_inquirer: GnosisInquirer,
            database: DBHandler,
    ) -> None:
        super().__init__(evm_inquirer=gnosis_inquirer, database=database)

    def get_chain_specific_multiaddress_data(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            query_end: QueryEnd | None = None,
    ) -> None:
        """Get Gnosis XDAI withdrawals in gnosis chain by querying log events"""
        if len(addresses) == 0:
            return  # do nothing for no addresses

        # A new receiver needs the full history. Otherwise resume at the earliest checkpoint.
        with self.database.conn.read_ctx() as cursor:
            question_marks = ','.join('?' * len(addresses))
            count, earliest = cursor.execute(
                f'SELECT COUNT(*), MIN(end_ts) FROM used_query_ranges '
                f'WHERE name IN ({question_marks})',
                [f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}' for address in addresses],
            ).fetchone()
        from_ts = DEPLOYED_TS if count != len(addresses) else Timestamp(earliest)
        if query_end is not None and from_ts >= query_end.timestamp:
            return

        if from_ts <= DEPLOYED_TS:
            from_block = DEPLOYED_BLOCK
        else:
            from_block = self.evm_inquirer.get_blocknumber_by_time(from_ts)

        progress = GnosisWithdrawalsQueryParameters(
            save_progress=partial(self._save_bridge_progress, addresses, from_ts, query_end),
            expected_topics={'0x000000000000000000000000' + x.lower()[2:] for x in addresses},
            gnosis_transactions=self,
        )

        token = DEGRADED_INDEXERS.set(
            DEGRADED_INDEXERS.get() | (query_end.failed if query_end is not None else frozenset()),
        )
        try:
            self.evm_inquirer.get_logs(
                contract_address=BLOCKREWARDS_ADDRESS,
                abi=ADDED_RECEIVER_ABI,
                event_name='AddedReceiver',
                # For multiple addresses unfortunately have to query all and filter later
                argument_filters={'receiver': addresses[0]} if len(addresses) == 1 else {},
                from_block=from_block,
                to_block=query_end.block if query_end is not None else 'latest',
                # Receiver-filtered withdrawals are sparse even over the full chain history.
                query_full_indexer_range=len(addresses) == 1,
                log_iteration_cb=_process_withdrawals_events_cb,
                log_iteration_cb_arguments=progress,
            )
        except (RemoteError, DeserializationError) as e:
            log.error(
                'Failed to query Gnosis bridge logs from %s for %s: %s', from_ts, addresses, e,
            )
        finally:
            DEGRADED_INDEXERS.reset(token)
            if progress.pending_block is not None:
                progress.save_progress(progress.pending_block)

    def _save_bridge_progress(
            self,
            addresses: Sequence[ChecksumEvmAddress],
            from_ts: Timestamp,
            query_end: QueryEnd | None,
            last_block: int,
    ) -> None:
        """The requested cutoff can be ahead of the actual timestamp of its resolved block."""
        try:
            end_ts = self.evm_inquirer.get_block_timestamp(
                block_number=last_block,
                full_transactions=False,
            )
        except (KeyError, RemoteError, DeserializationError) as e:
            log.error(
                'Failed to query Gnosis bridge block %s for %s: %s', last_block, addresses, e,
            )
            return

        if query_end is not None:
            end_ts = min(end_ts, query_end.timestamp)
        if end_ts < from_ts:
            return

        with self.database.user_write() as write_cursor:
            write_cursor.executemany(
                'INSERT INTO used_query_ranges(name, start_ts, end_ts) VALUES (?, ?, ?) '
                'ON CONFLICT(name) DO UPDATE SET '
                'start_ts=excluded.start_ts, end_ts=excluded.end_ts '
                'WHERE excluded.end_ts > used_query_ranges.end_ts',
                [(f'{BRIDGE_QUERIED_ADDRESS_PREFIX}{address}', from_ts, end_ts)
                 for address in addresses],
            )
