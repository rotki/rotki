"""Public fixtures only. Run in its own process with a disposable DB, no rotki profile."""

import argparse
import hashlib
import json
import logging
import operator
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from enum import Enum
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Final, Never, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from eth_utils import to_checksum_address
from hexbytes import HexBytes
from web3 import HTTPProvider, Web3
from web3.exceptions import Web3Exception
from web3.types import RPCEndpoint

from rotkehlchen.chain.ethereum.constants import EVM_INDEXERS_NODE
from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
from rotkehlchen.chain.evm.transactions import RECEIPTS_QUERY_BATCH_SIZE, EvmTransactions
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.chain.structures import TimestampOrBlockRange
from rotkehlchen.db.constants import InternalTxSource
from rotkehlchen.db.dbhandler import DBHandler
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RecoverableRemoteError, RemoteError
from rotkehlchen.externalapis.etherscan_like import TRANSACTIONS_BATCH_NUM
from rotkehlchen.externalapis.routescan import Routescan
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.logging import TRACE, add_logging_level
from rotkehlchen.types import (
    CHAINID_TO_SUPPORTED_BLOCKCHAIN,
    EVM_TX_RANGE_TYPES,
    SUPPORTED_CHAIN_IDS,
    ChainID,
    Timestamp,
)
from rotkehlchen.user_messages import MessagesAggregator
from rotkehlchen.utils.data_structures import LRUCacheWithRemove

from .fusionscan import FIRST_BLOCK, FusionScan, invalid

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from rotkehlchen.chain.evm.types import WeightedNode
    from rotkehlchen.externalapis.etherscan_like import EtherscanLikeApi
    from rotkehlchen.types import (
        SUPPORTED_EVM_CHAINS_TYPE,
        ChecksumEvmAddress,
        EvmTransaction,
        EVMTxHash,
    )

PULSE_RPC: Final = 'https://rpc.pulsechain.com'
ETH_RPC: Final = 'https://ethereum-rpc.publicnode.com'
DEFAULT_BUDGET: Final = 300
MAX_BUDGET: Final = 36000
MAX_SECONDS: Final = 1800


class TrialChain(Enum):
    PULSECHAIN = 'PULSECHAIN'

    def to_range_prefix(self, range_type: str) -> str:
        return self.value + range_type


class TrialSource(Enum):
    FUSIONSCAN = 'FusionScan'

    def to_internal_tx_source(self) -> InternalTxSource:
        return InternalTxSource.LEGACY


@contextmanager
def trial_registration() -> Generator[None]:
    """Only the disposable DB needs chain-specific dirty tracking and range names."""
    with (
        patch.dict(CHAINID_TO_SUPPORTED_BLOCKCHAIN, {ChainID.PULSECHAIN: TrialChain.PULSECHAIN}),
        patch.dict(EVM_CHAIN_ID_TO_LOCATION, {ChainID.PULSECHAIN: 'pulsechain'}),
    ):
        yield


class TrialInquirer(EvmNodeInquirer):
    """Use rotki's indexer dispatch and Web3 batches with exactly one endpoint each."""

    # No wrapped asset, contracts or chain manager are registered for this offline DB.
    def __init__(self, database: DBHandler, pulse: bool) -> None:  # pylint: disable=super-init-not-called
        self.database = database
        self.chain_id = cast(
            'SUPPORTED_CHAIN_IDS', ChainID.PULSECHAIN if pulse else ChainID.ETHEREUM,
        )
        self.blockchain = cast('SUPPORTED_EVM_CHAINS_TYPE', self.chain_id.to_blockchain())
        self.chain_name = self.chain_id.to_name()
        self.indexers_node = EVM_INDEXERS_NODE
        self._etherscan_refused_chain = False
        self.timestamp_to_block_cache = defaultdict(lambda: LRUCacheWithRemove(maxsize=32))
        self.range_indexer_failures = LRUCacheWithRemove(maxsize=32)
        self.block_to_timestamp_cache = LRUCacheWithRemove(maxsize=2048)
        self.provider = Web3(
            HTTPProvider(
                PULSE_RPC if pulse else ETH_RPC,
                request_kwargs={'timeout': 22},
                exception_retry_configuration=None,
            ),
        )
        self.indexer = (
            FusionScan(database) if pulse else Routescan(database, database.msg_aggregator)
        )
        self.source = cast('EvmIndexer', TrialSource.FUSIONSCAN if pulse else EvmIndexer.ROUTESCAN)
        self.available_indexers = {self.source: cast('Any', self.indexer)}

    def _get_pruned_check_tx_hash(self) -> Never:
        raise NotImplementedError

    def _get_archive_check_data(self) -> Never:
        raise NotImplementedError

    def _get_indexers_in_order(self) -> list[tuple[EvmIndexer, EtherscanLikeApi]]:
        return [(self.source, self.indexer)]

    def get_block_by_number(
            self,
            num: int,
            call_order: Sequence[WeightedNode] | None = None,
            full_transactions: bool = True,
    ) -> dict[str, Any]:
        header = self.indexer.get_block_by_number(self.chain_id, num, full_transactions)
        if header['number'] != num:
            raise invalid('wrong block header')
        return header

    def get_transactions_by_hash(
            self,
            tx_hashes: Sequence[EVMTxHash],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> list[tuple[EvmTransaction, dict[str, Any]]]:
        try:
            rows = self._get_transactions_by_hash(self.provider, tx_hashes)
        except (requests.RequestException, Web3Exception, ValueError, KeyError) as e:
            raise RemoteError(type(e).__name__, cause=FailureCause.NETWORK) from e
        for expected, (tx, receipt) in zip(tx_hashes, rows, strict=True):
            if (
                tx.tx_hash != expected
                or bytes.fromhex(receipt['transactionHash'][2:]) != expected
                or (isinstance(self.indexer, FusionScan) and tx.block_number < FIRST_BLOCK)
            ):
                raise invalid('incorrect transaction or receipt')
        return rows

    def get_transaction_receipts(
            self,
            tx_hashes: Sequence[EVMTxHash],
            call_order: Sequence[WeightedNode] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            rows = self._get_transaction_receipts(self.provider, tx_hashes)
        except (requests.RequestException, Web3Exception, ValueError, KeyError) as e:
            raise RemoteError(type(e).__name__, cause=FailureCause.NETWORK) from e
        if [bytes.fromhex(r['transactionHash'][2:]) for r in rows] != list(tx_hashes):
            raise invalid('incorrect receipts')
        return rows


@contextmanager
def meter(rpc_limit: int) -> Generator[Counter[str]]:
    """Count actual wire attempts, including retries. Refuse unbounded fallback."""
    send = requests.Session.send
    counts: Counter[str] = Counter()
    started = time.monotonic()

    def measured(
            session: requests.Session,
            request: requests.PreparedRequest,
            **kwargs: Any,
    ) -> requests.Response:
        if time.monotonic() - started >= MAX_SECONDS:
            raise RecoverableRemoteError('Time budget', cause=FailureCause.RATE_LIMITED)
        if request.method == 'POST':
            payload = json.loads(cast('bytes', request.body))
            items = payload if isinstance(payload, list) else [payload]
            if counts['methods'] + len(items) > rpc_limit:
                raise RecoverableRemoteError('RPC budget', cause=FailureCause.RATE_LIMITED)
            counts['rpc'] += 1
            counts['methods'] += len(items)
            counts.update('rpc_' + item['method'] for item in items)
            if counts['rpc'] % 50 == 0:
                print(
                    'RPC progress', counts['rpc'], counts['methods'],
                    round(time.monotonic() - started),
                )
            time.sleep(0.25)
        else:
            if counts['get'] >= 50:
                raise RecoverableRemoteError('indexer budget', cause=FailureCause.RATE_LIMITED)
            counts['get'] += 1
        response = send(session, request, **kwargs)
        counts['bytes'] += len(response.content)
        if response.status_code != 200:
            counts[f'http_{response.status_code}'] += 1
        elif request.method == 'GET':
            args = parse_qs(urlsplit(request.url or '').query)
            action = args['action'][0]
            counts[action] += 1
            try:
                result = response.json().get('result')
            except (ValueError, AttributeError):
                return response
            print(
                action,
                args.get('startblock'),
                args.get('endblock'),
                len(result) if isinstance(result, list) else str(result)[:65],
                flush=True,
            )
        return response

    with patch.object(requests.Session, 'send', measured):
        yield counts


def run(
        database: DBHandler,
        address: ChecksumEvmAddress,
        pulse: bool,
        start: int,
        end: int,
        label: str,
        rpc_limit: int = DEFAULT_BUDGET,
) -> bool:
    node = TrialInquirer(database, pulse)
    txs = EvmTransactions(node, database)
    begin = time.monotonic()
    # Match the existing receipt chunk size on long runs. Only patch this standalone process.
    with (
        patch(
            'rotkehlchen.externalapis.etherscan_like.TRANSACTIONS_BATCH_NUM',
            RECEIPTS_QUERY_BATCH_SIZE if rpc_limit > DEFAULT_BUDGET else TRANSACTIONS_BATCH_NUM,
        ),
        meter(rpc_limit) as counts,
    ):
        success = txs.single_address_query_transactions(address, Timestamp(start), Timestamp(end))
        try:
            txs.get_receipts_for_transactions_missing_them()
        except RemoteError as e:
            print('missing receipts', str(e)[:75])
            success = False
    with database.conn.read_ctx() as cursor:
        ranges = {
            k: database.get_used_query_range(
                cursor,
                node.blockchain.to_range_prefix(k) + '_' + address,
            )
            for k in EVM_TX_RANGE_TYPES
        }
        totals = [
            cursor.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            for table in (
                'evm_transactions',
                'evm_internal_transactions',
                'evmtx_receipts',
            )
        ]
        success &= (
            all(value == (start, end) for value in ranges.values()) and totals[0] == totals[2]
        )
        elapsed = round(time.monotonic() - begin, 2)
        # Compare natural keys across restarts without retaining account or transaction data.
        digest = hashlib.sha256()
        for query in (
            ('SELECT tx_hash, block_number, status FROM evm_transactions t '
            'LEFT JOIN evmtx_receipts r ON t.identifier=r.tx_id'),
            ('SELECT tx_hash, trace_id, i.from_address, i.to_address, i.value, i.gas, i.gas_used '
            'FROM evm_internal_transactions i JOIN evm_transactions t '
             'ON t.identifier=i.parent_tx'),
            ('SELECT tx_hash, log_index, address, data, topic_index, topic FROM '
            'evmtx_receipt_logs l '
            'JOIN evm_transactions t ON t.identifier=l.tx_id '
            'LEFT JOIN evmtx_receipt_log_topics p ON l.identifier=p.log'),
        ):
            # Bound memory to the largest transaction.
            rows = cursor.execute(query + ' ORDER BY hex(tx_hash)')
            for _, group in groupby(rows, key=operator.itemgetter(0)):
                for row in sorted(map(repr, group)):
                    digest.update(row.encode())
        print(
            label,
            elapsed,
            success,
            totals,
            ranges,
            dict(counts),
            digest.hexdigest(),
            flush=True,
        )
    return success


def fixture(name: str) -> ChecksumEvmAddress:
    """Address derivation is outside the sync timers."""
    if name.startswith('eth'):
        block = Web3(HTTPProvider(ETH_RPC)).eth.get_block(24000000, full_transactions=True)
        return to_checksum_address(cast('dict', block['transactions'][int(name[3:])])['from'])
    w3 = Web3(HTTPProvider(PULSE_RPC))
    if name == 'internal':
        traces: list[dict[str, Any]] = w3.provider.make_request(
            RPCEndpoint('trace_block'), [hex(28356500)],
        ).get('result', [])
        return to_checksum_address(
            next(
                t['action']['to']
                for t in traces
                if t['transactionPosition'] == 6 and t['traceAddress'] == [16, 0, 0, 13]
            ),
        )
    if name == 'token':
        receipt = w3.eth.get_transaction_receipt(
            HexBytes('0xbb322e88ded388e070b9830d31028fe7fd3185d290091d6b94c06cdb337c2d1c'),
        )
        return to_checksum_address(
            next(log['topics'][2][-20:] for log in receipt['logs'] if log['logIndex'] == 51),
        )
    number, index, field = {
        'low': (18000002, 6, 'from'),
        'medium': (28356501, 42, 'to'),
        'high': (28356501, 10, 'from'),
    }[name]
    block = w3.eth.get_block(number, full_transactions=True)
    return to_checksum_address(cast('dict', block['transactions'][index])[field])


def discover(database: DBHandler, address: ChecksumEvmAddress, start: int, end: int) -> None:
    """Isolate the two stress queries without fetching parents or writing any ranges."""
    node = TrialInquirer(database, True)
    txs = EvmTransactions(node, database)
    parents: set[EVMTxHash] = set()

    def measure(action: str) -> None:
        seen: set[object] = set()

        def query(lo: Timestamp, hi: Timestamp, _origin: Timestamp) -> None:
            with node.block_range_skipping_stale_indexers(
                TimestampOrBlockRange('timestamps', lo, hi),
            ) as period:
                if action == 'txlistinternal':
                    for batch in node.get_transactions(address, 'txlistinternal', period):
                        seen.update((t.parent_tx_hash, t.trace_id, t.value) for t in batch)
                        parents.update(t.parent_tx_hash for t in batch)
                else:
                    for hashes in node.get_token_transaction_hashes(
                        address, period.from_value, period.to_value,
                    ):
                        seen.update(hashes)
                        parents.update(hashes)

        begin = time.monotonic()
        with meter(0) as counts:
            txs._query_range_in_splittable_chunks(query, Timestamp(start), Timestamp(end))
        print(action, len(seen), round(time.monotonic() - begin, 2), dict(counts))

    measure('txlistinternal')
    measure('tokentx')
    print('Distinct parents across both actions', len(parents))


def main(name: str, periods: list[tuple[int, int, int]]) -> None:
    add_logging_level('TRACE', TRACE)
    logging.basicConfig(level=logging.ERROR)
    discovery = name.startswith('discover-')
    name = name.removeprefix('discover-')
    if discovery and (name.startswith('eth') or len(periods) != 1):
        raise ValueError('Discovery takes one PulseChain period')
    if any(start > end or not 0 <= limit <= MAX_BUDGET for start, end, limit in periods):
        raise ValueError(f'Expected start <= end and RPC budget between 0 and {MAX_BUDGET}')
    address = fixture(name)
    with TemporaryDirectory() as tmp, trial_registration():
        root = Path(tmp)
        msg = MessagesAggregator()
        GlobalDBHandler(root, 0, False, msg)
        directory = root / 'users' / 'prototype'
        directory.mkdir(parents=True)
        database = DBHandler(directory, 'trial', msg, None, 0, False)
        try:
            if discovery:
                return discover(database, address, periods[0][0], periods[0][1])
            complete = False
            for start, end, limit in periods:
                print('Sync', start, end, limit, flush=True)
                complete = run(database, address, not name.startswith('eth'), start, end, name, limit)  # noqa: E501
            if not complete:
                raise SystemExit('Incomplete ranges or receipts. Disposable DB will be removed.')
        finally:
            database.logout()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', choices=(
        'low', 'medium', 'high', 'internal', 'token', 'eth41', 'eth123',
        'discover-internal', 'discover-token',
    ))
    parser.add_argument('start', type=int, help='Start timestamp in seconds')
    parser.add_argument(
        'ends', nargs='+', metavar='END[/METHODS]',
        help=f'End timestamp and optional RPC method budget (default {DEFAULT_BUDGET}, '
        f'max {MAX_BUDGET}). Higher budgets enable {RECEIPTS_QUERY_BATCH_SIZE}-item groups.',
    )
    arguments = parser.parse_args()
    main(arguments.fixture, [
        (arguments.start, int(end), int(limit or DEFAULT_BUDGET))
        for end, _, limit in (arg.partition('/') for arg in arguments.ends)
    ])
