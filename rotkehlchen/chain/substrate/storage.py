"""The two pieces of Substrate storage handling rotki needs to read native balances:
building the `System.Account` storage key of an account, and reading `free` and
`reserved` out of the SCALE-encoded `frame_system::AccountInfo` stored under it.

This is deliberately not a SCALE decoder. Each supported layout is described by its
exact byte length and the offsets of the two fields, and anything else is refused so
a runtime change can never produce a guessed balance.

Storage key layout:
https://docs.polkadot.com/polkadot-protocol/parachain-basics/data-encoding/
"""
from hashlib import blake2b
from typing import Final, NamedTuple

import xxhash

from .ss58 import ACCOUNT_ID_LENGTH


def twox_128(data: bytes) -> bytes:
    """Substrate's Twox128 hasher: two seeded xxhash64 digests, little-endian"""
    return b''.join(
        xxhash.xxh64_intdigest(data, seed=seed).to_bytes(8, 'little') for seed in (0, 1)
    )


def blake2_128_concat(data: bytes) -> bytes:
    """Substrate's Blake2_128Concat hasher: a 16-byte blake2b digest followed by the data"""
    return blake2b(data, digest_size=16).digest() + data


SYSTEM_ACCOUNT_PREFIX: Final = twox_128(b'System') + twox_128(b'Account')


def system_account_storage_key(account_id: bytes) -> str:
    """Return the hex storage key of `System.Account` for the given AccountId32.

    May raise:
    - ValueError: the account id is not 32 bytes long
    """
    if len(account_id) != ACCOUNT_ID_LENGTH:
        raise ValueError(
            f'Account id must be {ACCOUNT_ID_LENGTH} bytes long, got {len(account_id)}',
        )

    return '0x' + (SYSTEM_ACCOUNT_PREFIX + blake2_128_concat(account_id)).hex()


class AccountBalance(NamedTuple):
    """Native token amounts of an account, in the token's smallest unit"""
    free: int
    reserved: int

    @property
    def total(self) -> int:
        return self.free + self.reserved


ZERO_ACCOUNT_BALANCE: Final = AccountBalance(free=0, reserved=0)


class AccountLayout(NamedTuple):
    """Where `free` and `reserved` sit inside one known encoding of AccountInfo.

    Both are little-endian u128 values.
    """
    description: str
    length: int
    free_offset: int
    reserved_offset: int


U128_LENGTH: Final = 16
# Polkadot and Kusama Asset Hub, checked at runtime specVersion 2007002:
# nonce, consumers, providers and sufficients as u32, then AccountData with free,
# reserved, frozen and flags as u128. The layout before it (misc_frozen and fee_frozen
# in place of frozen and flags) has the same length with free and reserved at the
# same offsets, so it reads correctly too.
ACCOUNT_INFO_WITH_FLAGS: Final = AccountLayout(
    description='AccountInfo<u32, AccountData<u128>> with frozen and flags',
    length=4 * 4 + 4 * U128_LENGTH,
    free_offset=4 * 4,
    reserved_offset=4 * 4 + U128_LENGTH,
)
SUPPORTED_ACCOUNT_LAYOUTS: Final = {
    layout.length: layout for layout in (ACCOUNT_INFO_WITH_FLAGS,)
}


class UnsupportedAccountLayout(ValueError):
    """The stored AccountInfo does not match any layout rotki knows how to read"""


def decode_account_balance(raw: str | None) -> AccountBalance:
    """Read `free` and `reserved` from a hex-encoded `System.Account` storage value.

    A missing value (None) is an account that does not exist on chain, which holds
    nothing.

    May raise:
    - ValueError: the value is not a 0x-prefixed hex string
    - UnsupportedAccountLayout: the value has a length no supported layout has
    """
    if raw is None:
        return ZERO_ACCOUNT_BALANCE

    if not isinstance(raw, str) or not raw.startswith('0x'):
        raise ValueError(f'Account storage value is not a hex string: {raw!r}')

    try:
        data = bytes.fromhex(raw[2:])
    except ValueError as e:
        raise ValueError(f'Account storage value is not valid hex: {e!s}') from e

    if (layout := SUPPORTED_ACCOUNT_LAYOUTS.get(len(data))) is None:
        raise UnsupportedAccountLayout(
            f'Account storage value is {len(data)} bytes long, while the supported '
            f'layouts are {", ".join(str(length) for length in SUPPORTED_ACCOUNT_LAYOUTS)} bytes',
        )

    return AccountBalance(
        free=int.from_bytes(
            data[layout.free_offset:layout.free_offset + U128_LENGTH],
            'little',
        ),
        reserved=int.from_bytes(
            data[layout.reserved_offset:layout.reserved_offset + U128_LENGTH],
            'little',
        ),
    )
