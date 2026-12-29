from rotkehlchen.chain.evm.decoding.eas.decoder import EASCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class EasDecoder(EASCommonDecoder):
    attestation_service_address = string_to_evm_address(
        '0x4200000000000000000000000000000000000021',
    )
