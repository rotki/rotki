from rotkehlchen.chain.evm.decoding.odos.v2.decoder import Odosv2DecoderBase

from .constants import ODOS_V2_ROUTER


class Odosv2Decoder(Odosv2DecoderBase):
    router_address = ODOS_V2_ROUTER
