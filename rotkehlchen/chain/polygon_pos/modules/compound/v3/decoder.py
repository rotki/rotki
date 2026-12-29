from rotkehlchen.chain.evm.decoding.compound.v3.decoder import Compoundv3CommonDecoder
from rotkehlchen.chain.polygon_pos.modules.wmatic.constants import CPT_WMATIC

from .constants import COMPOUND_BULKER_ADDRESS, COMPOUND_REWARDS_ADDRESS


class Compoundv3Decoder(Compoundv3CommonDecoder):
    rewards_address = COMPOUND_REWARDS_ADDRESS
    bulker_address = COMPOUND_BULKER_ADDRESS
    wrapped_native_counterparty = CPT_WMATIC
