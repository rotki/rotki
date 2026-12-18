from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.chain.evm.decoding.balancer.snapshot import ensure_balancer_snapshot
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.sonic.modules.beets.discovery import query_beets_pools_and_gauges
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_values,
    globaldb_update_cache_last_ts,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.types import CacheType, ChainID, ChecksumEvmAddress

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.user_messages import MessagesAggregator

_CACHE_TYPE_TO_VERSION: Final[dict[CacheType, Literal[1, 2, 3]]] = {
    CacheType.BALANCER_V1_POOLS: 1,
    CacheType.BALANCER_V2_POOLS: 2,
    CacheType.BALANCER_V3_POOLS: 3,
}


def _get_gauge_cache_type(version: Literal[1, 2, 3]) -> Literal[CacheType.BALANCER_V1_GAUGES, CacheType.BALANCER_V2_GAUGES, CacheType.BALANCER_V3_GAUGES]:  # noqa: E501
    """Get gauge cache type for balancer version."""
    if version == 1:
        return CacheType.BALANCER_V1_GAUGES
    elif version == 2:
        return CacheType.BALANCER_V2_GAUGES
    else:  # version '3'
        return CacheType.BALANCER_V3_GAUGES


def query_balancer_data(
        inquirer: EvmNodeInquirer,
        cache_type: Literal[CacheType.BALANCER_V1_POOLS, CacheType.BALANCER_V2_POOLS, CacheType.BALANCER_V3_POOLS],  # noqa: E501
        msg_aggregator: MessagesAggregator,  # pylint: disable=unused-argument
        reload_all: bool,
) -> tuple[set[ChecksumEvmAddress], set[ChecksumEvmAddress]]:
    """Refresh live Beets data and return the chain's cached pools and gauges."""
    version = _CACHE_TYPE_TO_VERSION[cache_type]
    if inquirer.chain_id == ChainID.SONIC and version != 1:
        query_beets_pools_and_gauges(inquirer, version)
    elif reload_all:
        ensure_balancer_snapshot(inquirer, version, force_refresh=True)

    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_update_cache_last_ts(
            write_cursor=write_cursor,
            cache_type=cache_type,
            key_parts=(str(inquirer.chain_id.value),),
        )

    return read_balancer_pools_and_gauges_from_cache(
        chain_id=inquirer.chain_id,
        version=version,
        cache_type=cache_type,
    )


def read_balancer_pools_and_gauges_from_cache(
        chain_id: ChainID,
        version: Literal[1, 2, 3],
        cache_type: Literal[CacheType.BALANCER_V1_POOLS, CacheType.BALANCER_V2_POOLS, CacheType.BALANCER_V3_POOLS],  # noqa: E501
) -> tuple[set[ChecksumEvmAddress], set[ChecksumEvmAddress]]:
    """Retrieves cached balancer pool and gauge addresses for a given chain and version.

    Returns:
        - Set of pool addresses
        - Set of gauge addresses
    """
    with GlobalDBHandler().conn.read_ctx() as cursor:
        pool_addresses = {
            string_to_evm_address(pool_address)
            for pool_address in globaldb_get_general_cache_values(
                cursor=cursor,
                key_parts=(cache_type, str(chain_id.value)),
            )
        }
        gauge_addresses = {
            string_to_evm_address(gauge_address)
            for gauge_address in globaldb_get_general_cache_values(
                cursor=cursor,
                key_parts=(_get_gauge_cache_type(version), str(chain_id.value)),
            )
        }

    return pool_addresses, gauge_addresses
