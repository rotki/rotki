from rotkehlchen.chain.evm.decoding.crosscurve.constants import (
    UNIFIED_ROUTER_V2,
    UNIFIED_ROUTER_V2_NEW,
)
from rotkehlchen.chain.evm.decoding.crosscurve.decoder import CrossCurveCommonDecoder


class CrosscurveDecoder(CrossCurveCommonDecoder):
    router_addresses = (UNIFIED_ROUTER_V2, UNIFIED_ROUTER_V2_NEW)
