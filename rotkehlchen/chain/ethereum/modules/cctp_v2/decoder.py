from rotkehlchen.chain.evm.decoding.cctp.v2_decoder import CctpV2CommonDecoder
from rotkehlchen.constants.assets import A_USDC

from .constants import MESSAGE_TRANSMITTER_V2, TOKEN_MESSENGER_V2


class CctpV2Decoder(CctpV2CommonDecoder):
    token_messenger = TOKEN_MESSENGER_V2
    message_transmitter = MESSAGE_TRANSMITTER_V2
    asset_identifier = A_USDC.identifier
