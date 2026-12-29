from rotkehlchen.chain.evm.decoding.cctp.decoder import CctpCommonDecoder

from .constants import MESSAGE_TRANSMITTER, TOKEN_MESSENGER, USDC_IDENTIFIER_POLYGON


class CctpDecoder(CctpCommonDecoder):
    token_messenger = TOKEN_MESSENGER
    message_transmitter = MESSAGE_TRANSMITTER
    asset_identifier = USDC_IDENTIFIER_POLYGON
