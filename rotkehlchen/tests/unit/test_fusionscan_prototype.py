"""Offline controls using public PulseChain rows. No network or user profile is required."""
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.chain.evm.transactions import EvmTransactions, RangeQueryOutcome
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RecoverableRemoteError, RemoteError, RequestTooLargeError
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import ChainID, Timestamp, deserialize_evm_tx_hash
from tools.pulsechain.benchmark import TrialInquirer, trial_registration
from tools.pulsechain.fusionscan import FIRST_BLOCK, MAX_SPLITS, TIMEOUT, FusionScan

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler

ROUTER = string_to_evm_address('0x165C3410fC91EF562C50559f7d2289fEbed552d9')
START = Timestamp(1691553045)
END = Timestamp(1691553135)
# Projection of R2's WPLS transfer query, including multiple rows per parent and height.
ROWS = [
    {'hash': h, 'blockNumber': str(height), 'timeStamp': str(ts), 'logIndex': str(i)}
    for height, ts, h, first in (
        (18000000, START, '0xc559e9f4d632a889f147bab9da6f39854476b435738c12b60493b6f44ddba5d9', 153),  # noqa: E501
        (18000000, START, '0xc4a2ced91228ce4557395ad65c9dd84317ac676b2e08dbd72eac51488f803643', 165),  # noqa: E501
        (18000004, START + 40, '0xd30b6a9cbcb67a2ef9a3b2e74c92dc1b12e32794afe1863ca537c5c1e0b8d3f1', 0),  # noqa: E501
        (18000004, START + 40, '0xf760d037cf09f40658e9fa2b53a96c135aa4d786103ae6b285ed128b5a08e6d7', 90),  # noqa: E501
        (18000009, END, '0x72c69f41500b359a08ba0619b0af71dc05837047ceab13ab55635c3e54006aae', 187),
    ) for i in (first, first + 1)
]


@pytest.fixture(name='trial')
def fixture_trial(database: DBHandler) -> Iterator[tuple[TrialInquirer, FusionScan]]:
    with trial_registration():
        node = TrialInquirer(database, True)
        assert isinstance(node.indexer, FusionScan)
        with patch.object(node.indexer._rate_limiter, 'acquire'):
            yield node, node.indexer


def test_fusion_classification(trial) -> None:
    node, api = trial
    assert node.chain_id == ChainID.PULSECHAIN
    with patch.object(api.session, 'get', return_value=MockResponse(
        200, json.dumps({'status': '0', 'message': 'NOTOK', 'result': TIMEOUT}),
    )):
        for _ in range(MAX_SPLITS):
            with pytest.raises(RequestTooLargeError):
                api._query(node.chain_id, 'account', 'tokentx')
        with pytest.raises(RecoverableRemoteError, match='split limit'):
            api._query(node.chain_id, 'account', 'tokentx')
        with pytest.raises(RemoteError, match='unexpected'):
            api._query(node.chain_id, 'block', 'getblocknobytime')


def test_detection_disabled(trial) -> None:
    node, api = trial
    with patch.object(api, '_query') as query, pytest.raises(NotImplementedError):
        api.has_activity(node.chain_id, ROUTER)
    query.assert_not_called()


def test_partial_split_stays_retryable(trial) -> None:
    node, api = trial
    txs = EvmTransactions(node, node.database)
    end = Timestamp(START + 7200)
    for offset, block in ((0, 18000000), (3600, 18000360), (3601, 18000360), (7200, 18000720)):
        node.timestamp_to_block_cache[node.chain_id].add(Timestamp(START + offset), block)
    timeout = MockResponse(200, json.dumps({'status': '0', 'message': 'NOTOK', 'result': TIMEOUT}))
    empty = MockResponse(200, json.dumps({
        'status': '0', 'message': 'No transactions found', 'result': [],
    }))
    with patch.object(api.session, 'get', side_effect=[timeout, empty, timeout, empty]) as query:
        assert txs._get_token_transfers_for_ranges(ROUTER, START, end) == RangeQueryOutcome.FAILED
        assert query.call_count == 3
        with node.database.conn.read_ctx() as cursor:
            assert node.database.get_used_query_range(
                cursor, f'PULSECHAINtokentxs_{ROUTER}',
            ) is None
        assert txs._get_token_transfers_for_ranges(ROUTER, START, end) == RangeQueryOutcome.QUERIED
        with node.database.conn.read_ctx() as cursor:
            assert node.database.get_used_query_range(cursor, f'PULSECHAINtokentxs_{ROUTER}') == (
                START, end,
            )


@pytest.mark.parametrize('bad', [
    {'status': '0', 'message': 'NOTOK', 'result': 'Query Timeout'},
    {'status': '0', 'message': 'NOTOK', 'result': []},
    {'status': '1', 'message': 'OK', 'result': ROWS, 'coverage': {'complete': False}},
    {'status': '1', 'message': 'OK', 'result': [dict(ROWS[0], hash='malformed')]},
    {'status': '1', 'message': 'OK', 'result': [dict(ROWS[0], hash='0x00')]},
    {'status': '1', 'message': 'OK', 'result': [ROWS[0], dict(ROWS[1], timeStamp=str(END))]},
    {'status': '1', 'message': 'OK', 'result': [dict(ROWS[0], blockNumber='17233000')]},
])
def test_bad_pages_stay_retryable(trial, bad: dict[str, Any]) -> None:
    node, api = trial
    txs = EvmTransactions(node, node.database)
    node.timestamp_to_block_cache[node.chain_id].add(START, 18000000)
    node.timestamp_to_block_cache[node.chain_id].add(END, 18000009)
    with patch.object(api.session, 'get', return_value=MockResponse(200, json.dumps(bad))):
        assert txs._get_token_transfers_for_ranges(
            ROUTER, START, END,
        ) == RangeQueryOutcome.FAILED
    assert api.splits == 0
    with node.database.conn.read_ctx() as cursor:
        assert node.database.get_used_query_range(cursor, f'PULSECHAINtokentxs_{ROUTER}') is None


def test_fork_and_full_boundary(trial) -> None:
    node, api = trial
    starts = []

    def page(**kwargs):
        starts.append(int(kwargs['options']['startblock']))
        return ROWS[:7] if len(starts) == 1 else ROWS[4:]

    api.pagination_limit = 7
    with patch.object(api, '_query', side_effect=page):
        assert list(api.get_token_transaction_hashes(node.chain_id, ROUTER, 1, FIRST_BLOCK - 1)) == [[]]  # noqa: E501
        result = list(api.get_token_transaction_hashes(node.chain_id, ROUTER, 0, 18000009))
    assert starts == [FIRST_BLOCK, 18000004]
    assert len(result) == 1 and len(result[0]) == 5
    assert set(result[0]) == {deserialize_evm_tx_hash(row['hash']) for row in ROWS}


def test_batch_threshold_inside_second_block(trial) -> None:
    node, api = trial
    with (
        patch('rotkehlchen.externalapis.etherscan_like.TRANSACTIONS_BATCH_NUM', 3),
        patch.object(api, '_query', return_value=ROWS),
    ):
        batches = api.get_token_transaction_hashes(node.chain_id, ROUTER, 18000000, 18000009)
        assert [len(batch) for batch in batches] == [4, 1]


def test_saturated_block_fails_without_retry_loop(trial) -> None:
    node, api = trial
    api.pagination_limit = 4
    with (
        patch.object(api, '_query', return_value=ROWS[:4]) as query,
        pytest.raises(RemoteError, match='saturated block'),
    ):
        list(api.get_token_transaction_hashes(node.chain_id, ROUTER, 18000000, 18000009))
    query.assert_called_once()


@pytest.mark.parametrize('second', [[], ROWS[:7], ROWS[8:]])
def test_no_stall_or_lost_boundary(trial, second) -> None:
    node, api = trial
    api.pagination_limit = 7
    with (
        patch.object(api, '_query', side_effect=[ROWS[:7], second]) as query,
        pytest.raises(RemoteError),
    ):
        list(api.get_token_transaction_hashes(node.chain_id, ROUTER, 18000000, 18000009))
    assert query.call_count == 2


def test_internal_status_and_paths(trial) -> None:
    node, api = trial
    recipient = string_to_evm_address('0xcE90562982dA108f9954431506cdEe246A17c1E7')
    failed = {
        'blockNumber': '21409495', 'timeStamp': '1726302515', 'isError': '1',
        'hash': '0xe0135ab153c0a6b73a01a00383d7ce3aab1cf9149871d84f2251ee4b636cdc0f',
        'from': '0xCEAa14200bAa86a567A33Eb0cd12213F0f4162CB', 'to': recipient,
        'type': 'call', 'traceId': '8_2_0_0_21', 'value': '339227233478374',
    }
    committed = dict(
        failed, blockNumber='21409500', timeStamp='1726302565', isError='0',
        hash='0xf8e0294428a48c5a4e5c804d26311a1f6b10a41530a5c329a770fa93ffacbe31',
        traceId='6_2_0_0_21',
    )

    def read(rows: list[dict[str, Any]]) -> list[Any]:
        with patch.object(api, '_query', return_value=rows):
            return list(api.get_transactions(
                node.chain_id, recipient, 'txlistinternal',
                TimestampOrBlockRange('blocks', 21409495, 21409500),
            ))

    assert (tx := read([failed, committed])) and len(tx[0]) == 1
    assert tx[0][0].parent_tx_hash == deserialize_evm_tx_hash(committed['hash'])
    assert len(read([committed, committed, dict(committed, traceId='6_2_0_0_22')])[0]) == 2
    with pytest.raises(RemoteError, match='ambiguous trace'):
        read([committed, dict(committed, traceId='620021')])
    with pytest.raises(RemoteError, match='ambiguous internal'):
        read([dict(committed, callType='delegatecall')])
    with pytest.raises(RemoteError, match='ambiguous internal'):
        read([dict(committed, errCode='Reverted')])


def test_interrupted_sync_keeps_complete_blocks(trial) -> None:
    node, api = trial
    txs = EvmTransactions(node, node.database)
    saved: set[bytes] = set()
    times = {deserialize_evm_tx_hash(t['hash']): Timestamp(int(t['timeStamp'])) for t in ROWS}
    ranges = []

    def page(**kwargs):
        ranges.append(int(kwargs['options']['startblock']))
        return [v for v in ROWS if int(v['blockNumber']) >= ranges[-1]]

    def hydrate(tx_hashes, relevant_address):
        assert relevant_address == ROUTER
        if saved and len(ranges) == 1:
            raise RemoteError('interrupted', cause=FailureCause.NETWORK)
        saved.update(tx_hashes)
        return {h: times[h] for h in tx_hashes}, []

    for ts, block in ((START, 18000000), (Timestamp(START + 1), 18000000), (END, 18000009)):
        node.timestamp_to_block_cache[node.chain_id].add(ts, block)
    with (
        patch('rotkehlchen.externalapis.etherscan_like.TRANSACTIONS_BATCH_NUM', 1),
        patch.object(api, '_query', side_effect=page),
        patch.object(txs, '_batch_ensure_evm_txns_in_db', side_effect=hydrate),
    ):
        assert txs._get_token_transfers_for_ranges(ROUTER, START, END) == RangeQueryOutcome.FAILED
        assert len(saved) == 2
        with node.database.conn.read_ctx() as cursor:
            assert node.database.get_used_query_range(
                cursor, f'PULSECHAINtokentxs_{ROUTER}',
            ) == (START, START)
        assert txs._get_token_transfers_for_ranges(ROUTER, START, END) == RangeQueryOutcome.QUERIED
        assert saved == set(times)
        assert txs._get_token_transfers_for_ranges(ROUTER, START, END) == RangeQueryOutcome.QUERIED
        assert ranges == [18000000, 18000000]
