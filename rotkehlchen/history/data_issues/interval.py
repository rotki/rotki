"""Compare changes between archive snapshots and the historical balance replay."""
from collections import Counter
from typing import TYPE_CHECKING, Any

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.diagnostics import (
    get_processing_state,
    make_bucket,
    replay_bucket,
    serialize_bucket,
)
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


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
            timestamp = ts_sec_to_ms(node.get_block_timestamp(
                block_number=block, full_transactions=False, ignore_cache=True,
            ))
        except (DeserializationError, KeyError) as e:
            raise RemoteError('Invalid block timestamp', cause=FailureCause.BAD_DATA) from e
        if boundaries and boundaries[-1]['timestamp_ms'] >= timestamp:
            raise InputError('Block timestamps overlap. Choose more widely spaced checkpoints')

        boundaries.append({
            'block_number': block,
            'timestamp_ms': timestamp,
            'onchain': str(node.query_archive_balance(
                address=address, block_number=block, token=token,
            )),
        })

    with database.conn.read_snapshot_ctx() as cursor:
        processing = get_processing_state(cursor, database)
        rows, _, summary = replay_bucket(database, bucket, to_ts=ts_ms_to_sec(boundaries[-1]['timestamp_ms']))  # noqa: E501

    pos = 0
    intervals = []
    for index, end in enumerate(boundaries):
        start = pos
        while pos < len(rows) and rows[pos]['timestamp_ms'] <= end['timestamp_ms']:
            pos += 1
        end['derived'] = None
        if pos and rows[pos - 1]['status'] in ('applied', 'stop'):
            end['derived'] = rows[pos - 1]['balance_after']
        if index == 0:
            continue

        opening = boundaries[index - 1]
        onchain = FVal(end['onchain']) - FVal(opening['onchain'])
        derived = difference = None
        if opening['derived'] is not None and end['derived'] is not None:
            derived = FVal(end['derived']) - FVal(opening['derived'])
            difference = onchain - derived
        intervals.append({
            'opening': opening,
            'closing': end,
            'onchain_change': str(onchain),
            'derived_change': None if derived is None else str(derived),
            'unexplained_change': None if difference is None else str(difference),
            'effects': dict(Counter(row['event_subtype'] for row in rows[start:pos])),
            'skipped': sum(row['status'] == 'skipped_after_stop' for row in rows[start:pos]),
        })

    return {
        'bucket': serialize_bucket(bucket),
        'processing': processing,
        'intervals': intervals,
        'coverage': 'sampled',
        'local_boundary': 'timestamp',
        'stored_balance_mismatches': summary['stored_balance_mismatches'],
    }
