from rotkehlchen.chain.evm.decoding.odos.v1.decoder import Odosv1DecoderBase

from .constants import ODOS_V1_ROUTER


class Odosv1Decoder(Odosv1DecoderBase):
    router_address = ODOS_V1_ROUTER
