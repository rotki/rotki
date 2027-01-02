"""Compare changes between archive snapshots and the historical balance replay."""
from bisect import bisect_left
from collections import Counter
from typing import TYPE_CHECKING, Any

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.history.data_issues.diagnostics import (
    get_processing_state,
    make_bucket,
    replay_bucket,
    serialize_bucket,
)
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import ChecksumEvmAddress


def _checkpoint_ms(seconds: int) -> TimestampMS:
    """Archive timestamps must fit a signed SQLite binding after scaling."""
    if type(seconds) is not int or not 0 <= seconds <= (2**63 - 1) // 1000:
        raise RemoteError('Invalid block timestamp', cause=FailureCause.BAD_DATA)
    return TimestampMS(seconds * 1000)


def reconcile_balance_interval(
        database: DBHandler,
        evm_manager: EvmManager,
        address: ChecksumEvmAddress,
        asset: Asset,
        from_block: int,
        to_block: int,
        segments: int,
) -> dict[str, Any]:
    """Sample end-of-block state and replay once. Local cutoffs use block timestamps.

    A stop's negative balance is evidence at that event. A later skipped event makes the
    running balance unknown. Never project a frozen balance through that missing history.
    """
    if not 1 <= from_block < to_block or not 1 <= segments <= min(8, to_block - from_block):
        raise InputError('Expected increasing positive blocks and one to eight nonempty segments')

    node = evm_manager.node_inquirer
    token = None if asset == node.native_token else asset.resolve_to_evm_token()
    bucket = make_bucket(EVM_CHAIN_ID_TO_LOCATION[node.chain_id], address, None, asset.identifier)
    boundaries: list[dict[str, Any]] = []
    for index in range(segments + 1):
        block = from_block + (to_block - from_block) * index // segments
        try:
            timestamp = node.get_block_timestamp(
                block_number=block, full_transactions=False, ignore_cache=True,
            )
        except (DeserializationError, KeyError) as e:
            raise RemoteError('Invalid block timestamp', cause=FailureCause.BAD_DATA) from e
        cutoff = _checkpoint_ms(timestamp)
        if boundaries and boundaries[-1]['timestamp_ms'] >= cutoff:
            raise InputError('Block timestamps overlap. Choose more widely spaced checkpoints')

        boundaries.append({
            'block_number': block,
            'timestamp_ms': cutoff,
            'onchain': node.query_archive_balance(
                address=address, block_number=block, token=token,
            ),
        })

    cutoffs = [entry['timestamp_ms'] for entry in boundaries]
    effects: list[Counter[str]] = [Counter() for _ in boundaries]
    skipped = [0] * len(boundaries)

    def record_effect(
            ts: TimestampMS,
            subtype: str,
            balance: FVal | None,
            unapplied: bool,
    ) -> None:
        index = bisect_left(cutoffs, ts)
        boundaries[index]['derived'] = balance
        if index != 0:
            effects[index][subtype] += 1
            skipped[index] += unapplied

    with database.conn.read_snapshot_ctx() as cursor:
        processing = get_processing_state(cursor, database)
        _, _, summary = replay_bucket(
            database, bucket, to_ts=Timestamp(cutoffs[-1] // 1000), contract=token,
            on_effect=record_effect,
        )

    intervals = []
    boundaries[0].setdefault('derived', None)
    for index, end in enumerate(boundaries[1:], start=1):
        opening = boundaries[index - 1]
        # An empty segment carries forward its opening, including an unknown balance.
        end.setdefault('derived', opening['derived'])
        onchain = end['onchain'] - opening['onchain']
        derived = difference = None
        if opening['derived'] is not None and end['derived'] is not None:
            derived = end['derived'] - opening['derived']
            difference = onchain - derived
        intervals.append({
            'opening': opening,
            'closing': end,
            'onchain_change': str(onchain),
            'derived_change': None if derived is None else str(derived),
            'unexplained_change': None if difference is None else str(difference),
            'effects': dict(effects[index]),
            'skipped': skipped[index],
        })

    for boundary in boundaries:
        boundary['onchain'] = str(boundary['onchain'])
        if boundary['derived'] is not None:
            boundary['derived'] = str(boundary['derived'])

    return {
        'bucket': serialize_bucket(bucket),
        'processing': processing,
        'intervals': intervals,
        'coverage': 'sampled',
        'local_boundary': 'timestamp',
        'stored_balance_mismatches': summary['stored_balance_mismatches'],
    }
