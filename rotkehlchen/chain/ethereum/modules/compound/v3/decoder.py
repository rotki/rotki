from rotkehlchen.chain.evm.decoding.compound.v3.decoder import Compoundv3CommonDecoder

from .constants import COMPOUND_BULKER_ADDRESS, COMPOUND_REWARDS_ADDRESS


class Compoundv3Decoder(Compoundv3CommonDecoder):
    rewards_address = COMPOUND_REWARDS_ADDRESS
    bulker_address = COMPOUND_BULKER_ADDRESS
