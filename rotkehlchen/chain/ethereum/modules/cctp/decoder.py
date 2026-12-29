from rotkehlchen.chain.evm.decoding.cctp.decoder import CctpCommonDecoder
from rotkehlchen.constants.assets import A_USDC

from .constants import MESSAGE_TRANSMITTER, TOKEN_MESSENGER


class CctpDecoder(CctpCommonDecoder):
    token_messenger = TOKEN_MESSENGER
    asset_identifier = A_USDC.identifier
    message_transmitter = MESSAGE_TRANSMITTER
