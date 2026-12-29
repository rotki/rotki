from rotkehlchen.chain.evm.decoding.eas.decoder import EASCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class EasDecoder(EASCommonDecoder):
    attestation_service_address = string_to_evm_address(
        '0xA1207F3BBa224E2c9c3c6D5aF63D0eb1582Ce587',
    )
