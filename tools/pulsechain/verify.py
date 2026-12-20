"""Small public controls independent of the sync runner. No account input or local profile."""

import time
from typing import Any, Final

import requests
from eth_abi import decode, encode
from eth_utils import keccak

from rotkehlchen.types import ChainID

from .benchmark import PULSE_RPC, fixture
from .fusionscan import FIRST_BLOCK, FusionScan

MULTICALL: Final = '0xcA11bde05977b3631167028862bE2a173976CA11'
LEGACY: Final = '0x86F25b64e1Fe4C5162cDEeD5245575D32eC549db'
SCANNER: Final = '0x54eCF3f6f61F63fdFE7c27Ee8A86e54899600C92'
WETH: Final = '0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'
DAI: Final = '0x6B175474E89094C44Da98b954EedeAC495271d0F'
PAIR: Final = '0xA478c2975Ab1Ea89e8196811F51A7B7Ade33eB11'


def rpc(session: requests.Session, method: str, *params: Any) -> Any:
    time.sleep(0.25)
    response = session.post(
        PULSE_RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if 'error' in payload:
        raise ValueError(payload['error'])
    return payload['result']


def check_scanners(session: requests.Session) -> None:
    assert int(rpc(session, 'eth_chainId'), 16) == 369
    parent, fork = [
        rpc(session, 'eth_getBlockByNumber', hex(height), False)
        for height in (FIRST_BLOCK - 2, FIRST_BLOCK - 1)
    ]
    assert fork['parentHash'] == parent['hash'] and fork['transactions'] == []
    print('Last shared block and fork', parent['hash'], fork['hash'])
    height = hex(18000000)
    assert int(rpc(session, 'eth_getBalance', WETH, height), 16) == 2972392263410584793215145542
    inputs = encode(['address', 'address[]'], [PAIR, [DAI]])
    legacy = keccak(text='tokensBalance(address,address[])')[:4] + inputs
    current = keccak(text='tokens_balance(address,address[])')[:4] + inputs
    for block, calls in (
        (height, [(LEGACY, legacy)]),
        ('latest', [(LEGACY, legacy), (SCANNER, current)]),
    ):
        data = keccak(text='tryAggregate(bool,(address,bytes)[])')[:4] + encode(
            ['bool', '(address,bytes)[]'], [False, calls],
        )
        result = rpc(session, 'eth_call', {'to': MULTICALL, 'data': '0x' + data.hex()}, block)
        rows = decode(['(bool,bytes)[]'], bytes.fromhex(result[2:]))[0]
        direct = rpc(
            session, 'eth_call', {'to': DAI, 'data': '0x70a08231' + PAIR[2:].zfill(64)}, block,
        )
        assert rows[0][0] and decode(['uint256[]'], rows[0][1])[0] == (int(direct, 16),)
        print('DAI balance', block, int(direct, 16), 'scanner success', [r[0] for r in rows])


def check_history(session: requests.Session) -> None:
    account = str(fixture('token'))
    response = requests.get(
        FusionScan._get_url(ChainID.PULSECHAIN),
        params={
            'module': 'account', 'action': 'txlistinternal', 'address': account,
            'startblock': FIRST_BLOCK, 'endblock': 21431986,
            'page': 1, 'offset': 1000, 'sort': 'asc',
        },
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload['result']
    assert payload['status'] == '1' and len(rows) == 14
    reverted = 0
    for row in rows:
        traces = rpc(session, 'trace_transaction', row['hash'])
        path = [int(component) for component in row['traceId'].split('_')]
        call = next(trace['action'] for trace in traces if trace['traceAddress'] == path)
        assert call['from'] == row['from'] and call['to'] == row['to']
        assert int(call['value'], 16) == int(row['value'])
        failed = any(
            t.get('error') and t['traceAddress'] == path[:len(t['traceAddress'])]
            for t in traces
        )
        assert failed == (row['isError'] == '1')
        reverted += failed
    print('Verified internal rows', len(rows), 'reverted', reverted)

    # The fixture recipient is derived from Transfer log 51, outside the call tree.
    block = rpc(session, 'eth_getBlockByNumber', hex(28356500), True)
    tx = block['transactions'][6]
    assert account[2:].lower() not in tx['input']
    assert all(
        account.lower() not in t['action'].values()
        for t in rpc(session, 'trace_transaction', tx['hash'])
    )
    for direction, cursor in (('Before', 28356501), ('After', 28356499)):
        result = rpc(session, 'ots_searchTransactions' + direction, account, cursor, 3)
        print(direction, 'found log-only transfer', any(
            item['hash'] == tx['hash'] for item in result['txs']
        ))


if __name__ == '__main__':
    with requests.Session() as client:
        check_scanners(client)
        check_history(client)
