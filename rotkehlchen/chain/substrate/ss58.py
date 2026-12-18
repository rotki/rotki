"""SS58 encoding for the one address form rotki supports: a 32-byte AccountId32
under a single-byte network prefix (Polkadot is 0, Kusama is 2).

Other SS58 payloads (account indices, 33-byte ECDSA keys, two-byte network
prefixes) are rejected on purpose. Supporting them is out of scope, see
https://docs.polkadot.com/polkadot-protocol/parachain-basics/accounts/#address-formats

This module must only import from the standard library and rotkehlchen.utils,
since rotkehlchen.types imports it.
"""
from hashlib import blake2b
from typing import Final

from rotkehlchen.utils.base58 import b58decode, b58encode

SS58_CHECKSUM_PREFIX: Final = b'SS58PRE'
SS58_CHECKSUM_LENGTH: Final = 2
ACCOUNT_ID_LENGTH: Final = 32
# one prefix byte, the account id and the checksum
SS58_ADDRESS_LENGTH: Final = 1 + ACCOUNT_ID_LENGTH + SS58_CHECKSUM_LENGTH
# prefixes 0-63 take one byte; 64 and above switch to the two-byte form
MAX_SINGLE_BYTE_SS58_FORMAT: Final = 63


def _checksum(data: bytes) -> bytes:
    return blake2b(SS58_CHECKSUM_PREFIX + data, digest_size=64).digest()[:SS58_CHECKSUM_LENGTH]


def _check_ss58_format(ss58_format: int) -> None:
    if not 0 <= ss58_format <= MAX_SINGLE_BYTE_SS58_FORMAT:
        raise ValueError(f'Unsupported SS58 format {ss58_format}')


def ss58_encode(account_id: bytes, ss58_format: int) -> str:
    """Encode an AccountId32 as an SS58 address of the given network.

    May raise:
    - ValueError: the account id is not 32 bytes, or the format needs two bytes.
    """
    _check_ss58_format(ss58_format)
    if len(account_id) != ACCOUNT_ID_LENGTH:
        raise ValueError(
            f'Account id must be {ACCOUNT_ID_LENGTH} bytes long, got {len(account_id)}',
        )

    payload = bytes([ss58_format]) + account_id
    return b58encode(payload + _checksum(payload)).decode('ascii')


def ss58_decode(address: str, ss58_format: int) -> bytes:
    """Decode an SS58 address of the given network into its AccountId32.

    May raise:
    - ValueError: the address is not valid base58, is not a 32-byte account
    address, belongs to another network or has a bad checksum.
    """
    _check_ss58_format(ss58_format)
    try:
        decoded = b58decode(address)
    except (ValueError, UnicodeEncodeError) as e:
        raise ValueError(f'Invalid SS58 address: {e!s}') from e

    if len(decoded) != SS58_ADDRESS_LENGTH:
        raise ValueError(
            f'Unsupported SS58 address: decodes to {len(decoded)} bytes, '
            f'expected {SS58_ADDRESS_LENGTH}',
        )

    if decoded[0] != ss58_format:
        raise ValueError(
            f'SS58 address has format {decoded[0]}, expected {ss58_format}',
        )

    payload, checksum = decoded[:-SS58_CHECKSUM_LENGTH], decoded[-SS58_CHECKSUM_LENGTH:]
    if _checksum(payload) != checksum:
        raise ValueError('Invalid SS58 checksum')

    return payload[1:]


def is_valid_ss58_address(value: str, ss58_format: int) -> bool:
    """Whether the value is an SS58 address of a 32-byte account on the given network"""
    try:
        ss58_decode(value, ss58_format)
    except ValueError:
        return False

    return True
