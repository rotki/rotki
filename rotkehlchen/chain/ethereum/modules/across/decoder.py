from rotkehlchen.chain.evm.decoding.across.decoder import AcrossCommonDecoder

from .constants import HUB_POOL, LP_STAKING, SPOKE_POOL


class AcrossDecoder(AcrossCommonDecoder):
    spoke_pool = SPOKE_POOL
    hub_pools = (HUB_POOL,)
    staking_contracts = (LP_STAKING,)
