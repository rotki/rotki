from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.types import CacheType

if TYPE_CHECKING:
    from eth_typing import ABI

BALANCER_LABEL: Final = 'Balancer'
CPT_BALANCER_V1: Final = 'balancer-v1'
CPT_BALANCER_V2: Final = 'balancer-v2'
CPT_BALANCER_V3: Final = 'balancer-v3'

CPT_BEETS_V2: Final = 'beets-v2'
CPT_BEETS_V3: Final = 'beets-v3'
CPT_BEETS_SWAP_V3: Final = 'beets-swap-v3'
BEETS_LABEL: Final = 'Beets'

BalancerCounterparty = Literal[
    'balancer-v1',
    'balancer-v2',
    'balancer-v3',
    'beets-v2',
    'beets-v3',
]

BALANCER_CACHE_TYPE_MAPPING: Final[dict[BalancerCounterparty, Literal[CacheType.BALANCER_V1_POOLS, CacheType.BALANCER_V2_POOLS, CacheType.BALANCER_V3_POOLS]]] = {  # noqa: E501
    CPT_BALANCER_V1: CacheType.BALANCER_V1_POOLS,
    CPT_BALANCER_V2: CacheType.BALANCER_V2_POOLS,
    CPT_BALANCER_V3: CacheType.BALANCER_V3_POOLS,
    CPT_BEETS_V2: CacheType.BALANCER_V2_POOLS,
    CPT_BEETS_V3: CacheType.BALANCER_V3_POOLS,
}
BALANCER_VERSION_MAPPING: Final[dict[BalancerCounterparty, Literal[1, 2, 3]]] = {
    CPT_BALANCER_V1: 1,
    CPT_BALANCER_V2: 2,
    CPT_BALANCER_V3: 3,
    CPT_BEETS_V2: 2,
    CPT_BEETS_V3: 3,
}

BALANCER_POOL_ABI: Final[ABI] = [
    {
        'inputs': [],
        'name': 'getPoolId',
        'outputs': [
            {
            'name': '',
            'type': 'bytes32',
            },
        ],
        'type': 'function',
    },
]

BALANCER_V1_POOL_ABI: Final[ABI] = [{
    'inputs': [],
    'name': 'getCurrentTokens',
    'outputs': [{'name': 'tokens', 'type': 'address[]'}],
    'stateMutability': 'view',
    'type': 'function',
}, {
    'inputs': [{'name': 'token', 'type': 'address'}],
    'name': 'getBalance',
    'outputs': [{'name': '', 'type': 'uint256'}],
    'stateMutability': 'view',
    'type': 'function',
}]
BALANCER_V2_VAULT_ABI: Final[ABI] = [{
    'inputs': [{'name': 'poolId', 'type': 'bytes32'}],
    'name': 'getPoolTokens',
    'outputs': [
        {'name': 'tokens', 'type': 'address[]'},
        {'name': 'balances', 'type': 'uint256[]'},
        {'name': 'lastChangeBlock', 'type': 'uint256'},
    ],
    'stateMutability': 'view',
    'type': 'function',
}]
BALANCER_V3_VAULT_ABI: Final[ABI] = [{
    'inputs': [{'name': 'pool', 'type': 'address'}],
    'name': 'getPoolTokenInfo',
    'outputs': [
        {'name': 'tokens', 'type': 'address[]'},
        {
            'components': [
                {'name': 'tokenType', 'type': 'uint8'},
                {'name': 'rateProvider', 'type': 'address'},
                {'name': 'paysYieldFees', 'type': 'bool'},
            ],
            'name': 'tokenInfo',
            'type': 'tuple[]',
        },
        {'name': 'balancesRaw', 'type': 'uint256[]'},
        {'name': 'lastBalancesLiveScaled18', 'type': 'uint256[]'},
    ],
    'stateMutability': 'view',
    'type': 'function',
}]
ERC4626_CONVERT_ABI: Final[ABI] = [{
    'inputs': [],
    'name': 'asset',
    'outputs': [{'name': '', 'type': 'address'}],
    'stateMutability': 'view',
    'type': 'function',
}, {
    'inputs': [{'name': 'shares', 'type': 'uint256'}],
    'name': 'convertToAssets',
    'outputs': [{'name': '', 'type': 'uint256'}],
    'stateMutability': 'view',
    'type': 'function',
}]
