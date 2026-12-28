from rotkehlchen.chain.evm.decoding.eas.decoder import EASCommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address


class EasDecoder(EASCommonDecoder):
    attestation_service_address = string_to_evm_address(
        '0xbD75f629A22Dc1ceD33dDA0b68c546A1c035c458',
    )
