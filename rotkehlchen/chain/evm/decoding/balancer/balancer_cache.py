import logging
from typing import TYPE_CHECKING, Final, Literal

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_values,
    globaldb_update_cache_last_ts,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import CacheType, ChainID, ChecksumEvmAddress

if TYPE_CHECKING:
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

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
        reload_all: bool,  # pylint: disable=unused-argument
) -> tuple[set[ChecksumEvmAddress], set[ChecksumEvmAddress]]:
    """Return the balancer pools and gauges already in the cache.

    Balancer wound down in 2026 and the API that listed its pools is gone. Pools are
    withdrawal-only, so no new ones appear and the pools cached so far are kept as
    they are. This only runs for a user-requested cache refresh, since the decoders
    skip the freshness check. It refreshes the timestamp of the pools already cached,
    which on a chain with no cached pools updates nothing.
    """
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_update_cache_last_ts(
            write_cursor=write_cursor,
            cache_type=cache_type,
            key_parts=(str(inquirer.chain_id.value),),
        )

    return read_balancer_pools_and_gauges_from_cache(
        chain_id=inquirer.chain_id,
        version=_CACHE_TYPE_TO_VERSION[cache_type],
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
