from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.evm.types import string_to_evm_address

if TYPE_CHECKING:
    from eth_typing import ABI

V2_SWAP = b'!p\xc7A\xc4\x151\xae\xc2\x0e|\x10|$\xee\xcf\xdd\x15\xe6\x9c\x9b\xb0\xa8\xdd7\xb1\x84\x0b\x9e\x0b {'  # noqa: E501
VAULT_ADDRESS = string_to_evm_address('0xBA12222222228d8Ba445958a75a0704d566BF2C8')

BALANCER_V2_POOL_REGISTERED_ABI: Final[ABI] = [{
    'anonymous': False,
    'inputs': [
        {'indexed': True, 'name': 'poolId', 'type': 'bytes32'},
        {'indexed': True, 'name': 'poolAddress', 'type': 'address'},
        {'indexed': False, 'name': 'specialization', 'type': 'uint8'},
    ],
    'name': 'PoolRegistered',
    'type': 'event',
}]
