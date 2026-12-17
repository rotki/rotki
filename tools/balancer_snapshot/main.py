"""Generate a Balancer snapshot and its address index at a pinned block."""
import argparse
import json
import os
from collections import defaultdict
from itertools import batched
from operator import itemgetter
from pathlib import Path
from typing import Final

import requests
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from web3 import HTTPProvider, Web3
from web3.exceptions import Web3RPCError
from web3.middleware import ExtraDataToPOAMiddleware
from web3.utils.abi import abi_to_signature

from rotkehlchen.chain.evm.decoding.balancer.v3.constants import BALANCER_V3_POOL_REGISTERED_ABI

MULTICALL: Final = '0xcA11bde05977b3631167028862bE2a173976CA11'
EVENTS: Final = (
    ('LOG_NEW_POOL(address,address)', 2),
    ('PoolRegistered(bytes32,address,uint8)', 2),
    (abi_to_signature(BALANCER_V3_POOL_REGISTERED_ABI[0]), 1),
)
GAUGE_EVENT: Final = 'GaugeCreated(address)'


def fetch_logs(
        web3: Web3,
        session: requests.Session,
        address: str,
        signature: str,
        start: int,
        end: int,
        explorer: str | None,
        max_blocks: int | None,
) -> list:
    """Split capped ranges to avoid consuming truncated histories."""
    topic = '0x' + keccak(text=signature).hex()
    pending = [(start, end)] if max_blocks is None else [
        (first, min(first + max_blocks - 1, end))
        for first in range(end - (end - start) % max_blocks, start - 1, -max_blocks)
    ]
    results = []
    while len(pending) > 0:
        first, last = pending.pop()
        if first > last:
            continue
        if explorer is not None:
            params = {
                'module': 'logs',
                'action': 'getLogs',
                'address': address,
                'topic0': topic,
                'fromBlock': first,
                'toBlock': last,
                'offset': 1000,
                'page': 1,
            }
            if explorer == 'https://api.etherscan.io/v2/api':
                params.update(chainid=web3.eth.chain_id, apikey=os.environ['ETHERSCAN_API_KEY'])
            try:
                response = session.get(explorer, params=params, timeout=30)
            except requests.RequestException:
                raise RuntimeError(f'Could not query {address} {signature} at blocks {first}-{last}') from None  # noqa: E501
            if not response.ok:
                raise RuntimeError(f'Explorer returned HTTP {response.status_code} for {address}')
            payload = response.json()
            if isinstance(logs := payload.get('result'), list) and len(logs) < 1000:
                results.extend(logs)
                continue
            if payload.get('message') == 'No records found':
                continue
            if not isinstance(logs, list):
                raise RuntimeError(
                    f'Could not query {address} {signature}: {payload.get("message")}',
                )

        else:
            try:
                results.extend(web3.eth.get_logs({
                    'address': to_checksum_address(address),
                    'topics': [topic],
                    'fromBlock': first,
                    'toBlock': last,
                }))
            except Web3RPCError as error:
                if not any(term in str(error).lower() for term in ('range', 'blocks', 'timeout', 'limit', 'too many')):  # noqa: E501
                    raise
            else:
                continue

        if first == last:
            raise RuntimeError(f'Cannot query all {signature} logs in block {first} for {address}')
        midpoint = (first + last) // 2
        pending.extend(((midpoint + 1, last), (first, midpoint)))

    return results


def calldata(signature: str, argument_types: tuple[str, ...] = (), arguments: tuple = ()) -> bytes:
    return keccak(text=signature)[:4] + encode(argument_types, arguments)


def query_calls(
        web3: Web3,
        calls: list[tuple[str, bytes]],
        block: int,
) -> list[tuple[bool, bytes]]:
    results: list[tuple[bool, bytes]] = []
    for chunk in batched(calls, 150, strict=False):
        response = web3.eth.call(
            {
                'to': MULTICALL,
                'data': calldata(
                    'aggregate3((address,bool,bytes)[])',
                    ('(address,bool,bytes)[]',),
                    ([(address, True, call) for address, call in chunk],),
                ),
            },
            block_identifier=block,
        )
        results.extend(decode(('(bool,bytes)[]',), response)[0])

    return results


def topic_address(topic: str | bytes) -> str:
    if isinstance(topic, str):
        topic = bytes.fromhex(topic[2:])
    return to_checksum_address(topic[-20:])


def generate(
        web3: Web3,
        log_web3: Web3,
        session: requests.Session,
        sources: dict,
        block: int,
        explorer: str | None,
        max_blocks: int | None,
        baseline: dict | None,
) -> dict[int, list[dict]]:
    chain = web3.eth.chain_id
    baseline_block = baseline['meta']['scannedAtBlock'] if baseline is not None else -1
    gauges = {
        topic_address(log['topics'][1])
        for address, start in sources['gauges']
        for log in fetch_logs(
            log_web3, session, address, GAUGE_EVENT, max(start, baseline_block + 1),
            block, explorer, max_blocks,
        )
    }
    if baseline is not None:
        gauges.update(gauge['address'] for gauge in baseline['gauges'])
    gauges.update(sources.get('extra_gauges', ()))

    by_pool = defaultdict(list)
    for gauge, (success, data) in zip(
        sorted(gauges),
        query_calls(web3, [(gauge, calldata('lp_token()')) for gauge in sorted(gauges)], block),
        strict=True,
    ):
        if success:
            by_pool[to_checksum_address(decode(('address',), data)[0])].append(gauge)

    snapshots = {}
    for raw_version, contracts in sources['pools'].items():
        version = int(raw_version)
        signature, topic_index = EVENTS[version - 1]
        token_calls = {}
        for address, start in contracts:
            for log in fetch_logs(
                log_web3, session, address, signature, max(start, baseline_block + 1),
                block, explorer, max_blocks,
            ):
                pool = topic_address(log['topics'][topic_index])
                if version == 1:
                    token_calls[pool] = pool, calldata('getCurrentTokens()')
                elif version == 2:
                    pool_id = log['topics'][1]
                    if isinstance(pool_id, str):
                        pool_id = bytes.fromhex(pool_id[2:])
                    token_calls[pool] = address, calldata('getPoolTokens(bytes32)', ('bytes32',), (pool_id,))  # noqa: E501
                else:
                    token_calls[pool] = address, calldata('getPoolTokenInfo(address)', ('address',), (pool,))  # noqa: E501

        vault = contracts[0][0]
        if version == 1:
            for pool in sources.get('extra_v1_pools', ()):
                token_calls.setdefault(pool, (pool, calldata('getCurrentTokens()')))
        elif version == 2:
            for pool, pool_id in sources.get('extra_v2_pools', ()):
                token_calls.setdefault(pool, (vault, calldata(
                    'getPoolTokens(bytes32)', ('bytes32',), (bytes.fromhex(pool_id[2:]),),
                )))

        if baseline is not None:
            for pool in baseline[f'v{version}Pools']:
                if version == 2:
                    token_calls.setdefault(pool['address'], (vault, calldata(
                        'getPoolTokens(bytes32)',
                        ('bytes32',),
                        (bytes.fromhex(pool['poolId'][2:]),),
                    )))
                elif version == 3:
                    token_calls.setdefault(pool['address'], (vault, calldata(
                        'getPoolTokenInfo(address)', ('address',), (pool['address'],),
                    )))

        print(f'{chain} v{version}: {len(token_calls)} registrations', flush=True)
        snapshots[version] = read_pool_metadata(web3, token_calls, by_pool, block)

    return snapshots


def read_pool_metadata(
        web3: Web3,
        token_calls: dict[str, tuple[str, bytes]],
        gauges: dict[str, list[str]],
        block: int,
) -> list[dict]:
    pool_data = []
    for pool, (success, data) in zip(
        token_calls,
        query_calls(web3, list(token_calls.values()), block),
        strict=True,
    ):
        if not success:
            raise RuntimeError(f'Could not read pool tokens for {pool} at {block}')
        tokens = [token for address in decode(('address[]',), data)[0] if (token := to_checksum_address(address)) != pool]  # noqa: E501
        if len(tokens) != 0:
            pool_data.append((pool, tokens))

    fields = ('name', 'symbol', 'decimals', 'totalSupply')
    metadata = query_calls(web3, [
        (pool, calldata(f'{field}()')) for pool, _ in pool_data for field in fields
    ], block)
    pools = []
    for (pool, tokens), values in zip(
        pool_data,
        batched(metadata, len(fields), strict=True),
        strict=True,
    ):
        (has_name, name), (has_symbol, symbol), (has_decimals, decimals), (has_supply, supply) = values  # noqa: E501
        if not has_supply or len(supply) != 32:
            # Vaults also register contracts that don't issue an ERC20 pool token.
            print(f'Skipping pool without ERC20 supply: {pool}')
            continue
        if not has_decimals or len(decimals) != 32:
            raise RuntimeError(f'Could not read ERC20 decimals for {pool} at {block}')

        pool_symbol = decode(('string',), symbol)[0].strip() if has_symbol and symbol else ''
        pool_name = decode(('string',), name)[0].strip() if has_name and name else ''
        pools.append({
            'address': pool,
            'name': pool_name or pool_symbol or f'Balancer pool {pool}',
            'symbol': pool_symbol or 'BPT',
            'decimals': decode(('uint8',), decimals)[0],
            'tokens': tokens,
            'gauges': gauges.get(pool, []),
        })
    return sorted(pools, key=itemgetter('address'))


def connect_rpc(url: str, chain_id: int, session: requests.Session) -> Web3:
    web3 = Web3(HTTPProvider(url, request_kwargs={'timeout': 40}, session=session))
    web3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    if web3.eth.chain_id != chain_id:
        raise ValueError(f'RPC does not serve chain {chain_id}')
    return web3


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chain', required=True, type=int)
    parser.add_argument('--block', required=True, type=int)
    parser.add_argument('--sources', type=Path, default=Path(__file__).with_name('sources.json'))
    parser.add_argument('--snapshot-dir', required=True, type=Path)
    parser.add_argument('--index-dir', required=True, type=Path)
    parser.add_argument('--explorer', help='Optional Etherscan-compatible log endpoint')
    parser.add_argument('--baseline', type=Path, help='JSON inventory from the Balancer exit app')
    parser.add_argument('--max-blocks', type=int, help='Maximum block span per log query')
    args = parser.parse_args()
    if args.max_blocks is not None and args.max_blocks <= 0:
        parser.error('--max-blocks must be positive')
    with requests.Session() as session:
        session.mount('https://', HTTPAdapter(max_retries=Retry(
            total=4,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=('GET', 'POST'),
            backoff_factor=2,
        )))
        web3 = connect_rpc(os.environ['BALANCER_SNAPSHOT_RPC'], args.chain, session)
        log_web3 = web3
        if (log_rpc := os.environ.get('BALANCER_SNAPSHOT_LOG_RPC')) is not None:
            log_web3 = connect_rpc(log_rpc, args.chain, session)

        sources = json.loads(args.sources.read_text())[str(args.chain)]
        baseline = None if args.baseline is None else json.loads(args.baseline.read_text())
        if baseline is not None and (
            baseline['meta']['scannedAtBlock'] > args.block or '1' in sources['pools']
        ):
            parser.error('Use a v2/v3 baseline at or before --block')
        snapshots = generate(
            web3, log_web3, session, sources, args.block, args.explorer, args.max_blocks, baseline,
        )
    args.snapshot_dir.mkdir(exist_ok=True, parents=True)
    args.index_dir.mkdir(exist_ok=True, parents=True)
    for version, pools in snapshots.items():
        name = f'{args.chain}-{version}'
        snapshot = {
            'chain_id': args.chain,
            'version': version,
            'block': args.block,
            'pools': pools,
        }
        if baseline is not None:
            snapshot['baseline_block'] = baseline['meta']['scannedAtBlock']
        (args.snapshot_dir / f'{name}.json').write_text(json.dumps(snapshot, separators=(',', ':')) + '\n')  # noqa: E501
        addresses = {address for pool in pools for address in [pool['address'], *pool['gauges']]}
        (args.index_dir / f'balancer-{name}.bin').write_bytes(b''.join(
            bytes.fromhex(address[2:]) for address in sorted(addresses)
        ))
        print(f'{name}: {len(pools)} pools and {len(addresses) - len(pools)} gauges')


if __name__ == '__main__':
    main()
