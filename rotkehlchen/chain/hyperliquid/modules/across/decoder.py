from rotkehlchen.chain.evm.decoding.across.decoder import AcrossCommonDecoder

from .constants import SPOKE_POOL


class AcrossDecoder(AcrossCommonDecoder):
    spoke_pool = SPOKE_POOL
