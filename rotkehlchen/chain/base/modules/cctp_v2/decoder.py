from rotkehlchen.chain.base.modules.cctp.constants import USDC_IDENTIFIER_BASE
from rotkehlchen.chain.evm.decoding.cctp.v2_decoder import CctpV2CommonDecoder

from .constants import MESSAGE_TRANSMITTER_V2, TOKEN_MESSENGER_V2


class CctpV2Decoder(CctpV2CommonDecoder):
    token_messenger = TOKEN_MESSENGER_V2
    message_transmitter = MESSAGE_TRANSMITTER_V2
    asset_identifier = USDC_IDENTIFIER_BASE
