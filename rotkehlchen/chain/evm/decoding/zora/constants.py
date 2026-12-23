from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address

CPT_ZORA: Final = 'zora'
# Sells ERC1155 mints of Zora collections at a fixed price. It has the same address in all chains.
ZORA_TIMED_SALE_STRATEGY: Final = string_to_evm_address('0x777777722D078c97c6ad07d9f36801e653E356Ae')  # noqa: E501
# ZoraTimedSaleStrategyRewards, logged by each mint right after the transfer of the minted token
ZORA_TIMED_SALE_REWARDS: Final = b'\xc7s\xe2\x03\xaf?0y\xb1\x8c!\xf9\x8b\xb8\xd8\xcc\xd2\xfe\xa0\x97\xd61\xd4H\xdf\x89\xdeN\xdb\xe7\xa2\xa8'  # noqa: E501
