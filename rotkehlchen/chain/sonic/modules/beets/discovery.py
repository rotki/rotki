from threading import Lock
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    BALANCER_CACHE_TYPE_MAPPING,
    BALANCER_V2_VAULT_ABI,
    BALANCER_V3_VAULT_ABI,
    CPT_BEETS_V2,
    CPT_BEETS_V3,
)
from rotkehlchen.chain.evm.decoding.balancer.snapshot import SnapshotPool, store_pool_tokens
from rotkehlchen.chain.evm.decoding.balancer.v2.constants import (
    BALANCER_V2_POOL_REGISTERED_ABI,
    VAULT_ADDRESS as V2_VAULT_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.balancer.v3.constants import (
    BALANCER_V3_POOL_REGISTERED_ABI,
    VAULT_ADDRESS as V3_VAULT_ADDRESS,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_last_queried_ts_by_key,
    globaldb_get_general_cache_values,
    globaldb_get_unique_cache_value,
    globaldb_set_general_cache_values_at_ts,
    globaldb_set_unique_cache_value,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.types import CacheType
from rotkehlchen.utils.misc import bytes32hexstr_to_address, ts_now

if TYPE_CHECKING:
    from eth_typing import ABI

    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.types import ChecksumEvmAddress

_GAUGE_FACTORY: Final = string_to_evm_address('0xE6338D702941998102Fc4D7550A36EA9E833bd7C')
_GAUGE_FACTORY_ABI: Final[ABI] = [{
    'anonymous': False,
    'inputs': [{'indexed': True, 'name': 'gauge', 'type': 'address'}],
    'name': 'GaugeCreated',
    'type': 'event',
}]
_GAUGE_TOKEN_ABI: Final[ABI] = [{
    'inputs': [],
    'name': 'lp_token',
    'outputs': [{'name': '', 'type': 'address'}],
    'stateMutability': 'view',
    'type': 'function',
}]
_FIRST_SONIC_BLOCK: Final = 390_000  # before either vault or the gauge factory was deployed
_CONFIRMATIONS: Final = 64
# Registration events are sparse. Sonic's public RPC handles wide ranges in one request.
_REGISTRATION_BLOCK_RANGE: Final = 10_000_000
_DISCOVERY_LOCK: Final = Lock()


def _discover_pools(
        inquirer: EvmNodeInquirer,
        version: Literal[2, 3],
        from_block: int,
        to_block: int,
) -> dict[ChecksumEvmAddress, tuple[ChecksumEvmAddress, ...]]:
    if version == 2:
        vault = EvmContract(address=V2_VAULT_ADDRESS, abi=BALANCER_V2_VAULT_ABI, deployed_block=0)
        event_abi = BALANCER_V2_POOL_REGISTERED_ABI
        address_topic = 2
        method = 'getPoolTokens'
    else:
        vault = EvmContract(address=V3_VAULT_ADDRESS, abi=BALANCER_V3_VAULT_ABI, deployed_block=0)
        event_abi = BALANCER_V3_POOL_REGISTERED_ABI
        address_topic = 1
        method = 'getPoolTokenInfo'

    registrations = {
        bytes32hexstr_to_address(event['topics'][address_topic]): event['topics'][1]
        for event in inquirer.get_logs(
            contract_address=vault.address,
            abi=event_abi,
            event_name='PoolRegistered',
            argument_filters={},
            from_block=from_block,
            to_block=to_block,
            call_order=inquirer.default_call_order(),
            initial_block_range=_REGISTRATION_BLOCK_RANGE,
        )
    }
    if len(registrations) == 0:
        return {}

    underlying = inquirer.multicall_specific(
        contract=vault,
        method_name=method,
        arguments=[
            [pool_id] if version == 2 else [pool] for pool, pool_id in registrations.items()
        ],
    )
    return {
        pool: tuple(token for token in result[0] if token != pool)
        for pool, result in zip(registrations, underlying, strict=True)
    }


def _discover_gauges(
        inquirer: EvmNodeInquirer,
        from_block: int,
        to_block: int,
        pools: set[ChecksumEvmAddress],
) -> set[ChecksumEvmAddress]:
    gauges = list(dict.fromkeys(
        bytes32hexstr_to_address(event['topics'][1]) for event in inquirer.get_logs(
            contract_address=_GAUGE_FACTORY,
            abi=_GAUGE_FACTORY_ABI,
            event_name='GaugeCreated',
            argument_filters={},
            from_block=from_block,
            to_block=to_block,
            call_order=inquirer.default_call_order(),
            initial_block_range=_REGISTRATION_BLOCK_RANGE,
        )
    ))
    if len(gauges) == 0:
        return set()

    contract = EvmContract(address=_GAUGE_FACTORY, abi=_GAUGE_TOKEN_ABI, deployed_block=0)
    results = inquirer.multicall(calls=[
        (gauge, contract.encode(method_name='lp_token')) for gauge in gauges
    ])
    return {
        gauge for gauge, result in zip(gauges, results, strict=True)
        if contract.decode(result=result, method_name='lp_token', arguments=[])[0] in pools
    }


def query_beets_pools_and_gauges(
        inquirer: EvmNodeInquirer,
        version: Literal[2, 3],
) -> None:
    """Discover registered pools and gauges and checkpoint ranges after processing them."""
    protocol: Literal['beets-v2', 'beets-v3'] = CPT_BEETS_V2 if version == 2 else CPT_BEETS_V3
    cache_type = BALANCER_CACHE_TYPE_MAPPING[protocol]
    gauge_cache_type: Literal[CacheType.BALANCER_V2_GAUGES, CacheType.BALANCER_V3_GAUGES] = (
        CacheType.BALANCER_V2_GAUGES if version == 2 else CacheType.BALANCER_V3_GAUGES
    )
    chain = str(inquirer.chain_id.value)
    checkpoint_key: tuple[Literal[CacheType.BEETS_DISCOVERY_BLOCK], str] = (
        CacheType.BEETS_DISCOVERY_BLOCK, str(version),
    )
    with _DISCOVERY_LOCK:
        globaldb = GlobalDBHandler()
        with globaldb.conn.read_ctx() as cursor:
            last_block = globaldb_get_unique_cache_value(cursor, checkpoint_key)
            known_pools = {
                string_to_evm_address(pool) for pool in globaldb_get_general_cache_values(
                    cursor=cursor,
                    key_parts=(cache_type, chain),
                )
            }

        from_block = _FIRST_SONIC_BLOCK if last_block is None else int(last_block) + 1
        if (to_block := inquirer.get_latest_block_number() - _CONFIRMATIONS) < from_block:
            return

        registrations = _discover_pools(inquirer, version, from_block, to_block)
        pools = []
        incomplete_pools = set()
        if len(registrations) > 0:
            metadata = inquirer.get_multiple_erc20_contracts_info(list(registrations))
            for pool, tokens in registrations.items():
                if len(tokens) == 0 or not {'name', 'symbol', 'decimals'} <= (info := metadata.get(pool, {})).keys():  # noqa: E501
                    incomplete_pools.add(pool)
                    continue

                pools.append(SnapshotPool(
                    address=pool,
                    name=info['name'],
                    symbol=info['symbol'],
                    decimals=info['decimals'],
                    tokens=tokens,
                    gauges=(),
                ))
            store_pool_tokens(inquirer, protocol, pools)

        completed_pools = registrations.keys() - incomplete_pools
        gauges = _discover_gauges(
            inquirer=inquirer,
            from_block=from_block,
            to_block=to_block,
            pools=known_pools | completed_pools,
        )

        with globaldb.conn.write_ctx() as write_cursor:
            for key, values in (
                ((cache_type, chain), completed_pools),
                ((gauge_cache_type, chain), gauges),
            ):
                # Partial progress must not postpone the next automatic discovery.
                timestamp = globaldb_get_general_cache_last_queried_ts_by_key(
                    cursor=write_cursor,
                    key_parts=key,
                ) if len(incomplete_pools) != 0 else ts_now()
                globaldb_set_general_cache_values_at_ts(write_cursor, key, values, timestamp)
            if len(incomplete_pools) == 0:
                globaldb_set_unique_cache_value(write_cursor, checkpoint_key, str(to_block))

        if incomplete_pools:
            raise RemoteError(
                f'Incomplete token metadata for {protocol} pools {sorted(incomplete_pools)}',
                cause=FailureCause.BAD_DATA,
            )
