"""Capture Arbitrum USDCx logs and independent end-of-block archive observations."""

import json
import os
from typing import Any, Final

import requests
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from rotkehlchen.chain.arbitrum_one.modules.cctp.constants import USDC_IDENTIFIER_ARB
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.superfluid.constants import (
    CFA_V1_ADDRESSES,
    FLOW_UPDATED_TOPIC,
    TOKEN_DOWNGRADED_TOPIC,
)
from rotkehlchen.types import ChainID

CFA: Final = CFA_V1_ADDRESSES[ChainID.ARBITRUM_ONE]
TOKEN: Final = '0xFc55F2854e74b4f42D01a6d3DAAC4c52D9dfdcFf'
USDC: Final = USDC_IDENTIFIER_ARB.split(':')[-1]
TRANSFER: Final = '0x' + ERC20_OR_ERC721_TRANSFER.hex()
DOWNGRADE: Final = '0x' + TOKEN_DOWNGRADED_TOPIC.hex()
LOG_RPC: Final = os.environ.get('ARBITRUM_LOG_RPC', 'https://arb1.arbitrum.io/rpc')
ARCHIVE_RPC: Final = os.environ.get('ARBITRUM_ARCHIVE_RPC', 'https://arbitrum-one.public.blastapi.io')
CASES: Final = {
    'both_endpoints': (
        [
            '0x56a1A34F0d33788ebA53e2706854A37A5F275536',
            '0x706A70067BE19BdadBea3600Db0626859Ff25D74',
        ],
        [408603631, 408604632, 408631021],
    ),
    'rate_changes_and_overlap': (
        ['0xF6e750553b0ccB6EFFF7abc020F31b82461E6aEF'],
        [408617614, 408625000, 408640000],
    ),
    'stream_to_unwrap': (
        ['0xc132fC52992eB435Ed672B191Ec4aEB62d608222'],
        [345435275, 370000000, 398400000, 401798477],
    ),
}


def rpc(session: requests.Session, url: str, method: str, *params: Any) -> Any:
    response = session.post(url, json={
        'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
    }, timeout=45)
    response.raise_for_status()
    payload = response.json()
    if 'error' in payload:
        raise ValueError(f'{method} failed: {payload["error"]}')
    return payload['result']


def read_state(
        session: requests.Session,
        block_hash: str,
        contract: str,
        method: str,
        addresses: list[str],
        returns: list[str],
) -> tuple[Any, ...]:
    types = ['address'] * len(addresses)
    selector = keccak(text=f'{method}({",".join(types)})')[:4]
    result = rpc(session, ARCHIVE_RPC, 'eth_call', {
        'to': contract, 'data': '0x' + (selector + encode(types, addresses)).hex(),
    }, {'blockHash': block_hash, 'requireCanonical': True})
    return decode(returns, bytes.fromhex(result[2:]))


def get_logs(
        session: requests.Session,
        accounts: list[str],
        start: int,
        end: int,
) -> list[dict[str, Any]]:
    """Query both indexed endpoints. An internal movement matches both filters."""
    indexed = ['0x' + encode(['address'], [account]).hex() for account in accounts]
    logs = {}
    for first in range(start, end + 1, 10_000_000):
        for contract, prefix in (
            (TOKEN, [TRANSFER]),
            (CFA, ['0x' + FLOW_UPDATED_TOPIC.hex(), '0x' + encode(['address'], [TOKEN]).hex()]),
        ):
            for suffix in ([indexed], [None, indexed]):
                for log in rpc(session, LOG_RPC, 'eth_getLogs', {
                    'address': contract,
                    'topics': prefix + suffix,
                    'fromBlock': hex(first),
                    'toBlock': hex(min(first + 9_999_999, end)),
                }):
                    logs[int(log['blockNumber'], 16), int(log['logIndex'], 16)] = log
    burns = {
        log['transactionHash'] for log in logs.values()
        if log['topics'][0] == TRANSFER and int(log['topics'][2], 16) == 0
    }
    for tx_hash in burns:
        receipt = rpc(session, LOG_RPC, 'eth_getTransactionReceipt', tx_hash)
        for log in receipt['logs']:
            if not log['topics']:
                continue
            if (to_checksum_address(log['address']), log['topics'][0]) in (
                (USDC, TRANSFER), (TOKEN, DOWNGRADE),
            ):
                logs[int(log['blockNumber'], 16), int(log['logIndex'], 16)] = log

    return [logs[key] for key in sorted(logs)]


def capture(session: requests.Session, accounts: list[str], blocks: list[int]) -> dict[str, Any]:
    logs = get_logs(session, accounts, blocks[0] + 1, blocks[-1])
    pairs = sorted({
        (to_checksum_address(log['topics'][2][-40:]), to_checksum_address(log['topics'][3][-40:]))
        for log in logs if log['address'].lower() == CFA.lower()
    })
    points = []
    for block in sorted(set(blocks) | {int(log['blockNumber'], 16) for log in logs}):
        header = rpc(session, LOG_RPC, 'eth_getBlockByNumber', hex(block), False)
        block_hash = header['hash']
        block_logs = [log for log in logs if int(log['blockNumber'], 16) == block]
        if int(header['number'], 16) != block or any(
            log['blockHash'] != block_hash for log in block_logs
        ):
            raise ValueError(f'Inconsistent block identity at {block} ({block_hash})')
        timestamp = int(header['timestamp'], 16)
        balances = {}
        for account in accounts:
            available, deposit, owed, at = read_state(
                session, block_hash, TOKEN, 'realtimeBalanceOfNow', [account],
                ['int256', 'uint256', 'uint256', 'uint256'],
            )
            if at != timestamp:
                raise ValueError(f'Archive returned state for {at}, expected {timestamp}')
            net_rate, = read_state(
                session, block_hash, CFA, 'getNetFlow', [TOKEN, account], ['int96'],
            )
            balances[account] = {
                'available': str(available), 'deposit': str(deposit), 'owed': str(owed),
                'net_rate': str(net_rate),
            }

        flows = []
        for sender, receiver in pairs:
            _, rate, _, _ = read_state(
                session, block_hash, CFA, 'getFlow', [TOKEN, sender, receiver],
                ['uint256', 'int96', 'uint256', 'uint256'],
            )
            flows.append({'sender': sender, 'receiver': receiver, 'rate': str(rate)})

        points.append({
            'block': block, 'hash': block_hash, 'timestamp': timestamp,
            'logs': [{
                'tx': log['transactionHash'], 'index': int(log['logIndex'], 16),
                'address': to_checksum_address(log['address']),
                'topics': log['topics'], 'data': log['data'],
            } for log in block_logs],
            'balances': balances, 'flows': flows,
        })
    return {'asset': f'eip155:42161/erc20:{TOKEN}', 'points': points}


if __name__ == '__main__':
    with requests.Session() as client:
        client.mount('https://', HTTPAdapter(max_retries=Retry(
            total=4, backoff_factor=1, status_forcelist=(429, 502, 503, 504),
            allowed_methods={'POST'},
        )))
        print(json.dumps({
            name: capture(client, accounts, blocks) for name, (accounts, blocks) in CASES.items()
        }, indent=2))
