from typing import Any

import pytest

from rotkehlchen.chain.substrate.storage import (
    ZERO_ACCOUNT_BALANCE,
    AccountBalance,
    UnsupportedAccountLayout,
    decode_account_balance,
    system_account_storage_key,
    twox_128,
)
from rotkehlchen.tests.utils.substrate import SUBSTRATE_ACC1_PUBLIC_KEY

# The well known //Alice development account
ALICE_ACCOUNT_ID = bytes.fromhex(
    'd43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d',
)
# Published System.Account storage key of Alice, as shown in the Substrate docs and by
# polkadot.js for `api.query.system.account.key(alice)`.
ALICE_SYSTEM_ACCOUNT_KEY = (
    '0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9'
    'de1e86a9a8c739864cf3cc5ec2bea59fd43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d'
)
# System.Account key of SUBSTRATE_ACC1 and the value Kusama Asset Hub (specVersion 2007002)
# returned for it from state_queryStorageAt.
ACC1_SYSTEM_ACCOUNT_KEY = (
    '0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9'
    '6e7c0b02a1eeddcde3976af5362c8c24a6659e4c3f22c2aa97d54a36e31ab57a617af62bd43ec62ed570771492069270'
)
ACC1_KUSAMA_ACCOUNT_INFO = (
    '0x01000000'  # nonce
    '03000000'  # consumers
    '01000000'  # providers
    '00000000'  # sufficients
    '4d026f06793401000000000000000000'  # free
    'e63aaf381fbd00000000000000000000'  # reserved
    '00407a10f35a00000000000000000000'  # frozen
    '00000000000000000000000000000080'  # flags
)


def test_twox_128_known_prefixes() -> None:
    """The pallet and storage item prefixes every Substrate chain shares"""
    assert twox_128(b'System').hex() == '26aa394eea5630e07c48ae0c9558cef7'
    assert twox_128(b'Account').hex() == 'b99d880ec681799c0cf30e8886371da9'


@pytest.mark.parametrize(('account_id', 'key'), [
    (ALICE_ACCOUNT_ID, ALICE_SYSTEM_ACCOUNT_KEY),
    (bytes.fromhex(SUBSTRATE_ACC1_PUBLIC_KEY[2:]), ACC1_SYSTEM_ACCOUNT_KEY),
])
def test_system_account_storage_key(account_id: bytes, key: str) -> None:
    assert system_account_storage_key(account_id) == key


@pytest.mark.parametrize('account_id', [b'', ALICE_ACCOUNT_ID[:-1], ALICE_ACCOUNT_ID + b'\x00'])
def test_system_account_storage_key_rejects_wrong_length(account_id: bytes) -> None:
    with pytest.raises(ValueError, match='must be 32 bytes'):
        system_account_storage_key(account_id)


def test_decode_recorded_account() -> None:
    balance = decode_account_balance(ACC1_KUSAMA_ACCOUNT_INFO)
    assert balance == AccountBalance(free=339169380336205, reserved=207941792643814)
    assert balance.total == 547111172980019


def test_decode_missing_account_is_zero() -> None:
    assert decode_account_balance(None) == ZERO_ACCOUNT_BALANCE
    assert ZERO_ACCOUNT_BALANCE.total == 0


def test_decode_maximum_values() -> None:
    max_u128 = 'ff' * 16
    raw = '0x' + 'ff' * 16 + max_u128 + max_u128 + 'ff' * 32
    assert decode_account_balance(raw) == AccountBalance(free=2**128 - 1, reserved=2**128 - 1)


def test_decode_zero_account_value() -> None:
    assert decode_account_balance('0x' + '00' * 80) == ZERO_ACCOUNT_BALANCE


@pytest.mark.parametrize(('raw', 'error'), [
    (ACC1_KUSAMA_ACCOUNT_INFO[2:], 'not a hex string'),
    (ACC1_KUSAMA_ACCOUNT_INFO[:-2] + 'zz', 'not valid hex'),
    (ACC1_KUSAMA_ACCOUNT_INFO[:-1], 'not valid hex'),  # odd length
    (b'\x00' * 80, 'not a hex string'),
    (80, 'not a hex string'),
])
def test_decode_malformed_value(raw: Any, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        decode_account_balance(raw)


@pytest.mark.parametrize('raw', [
    '0x',
    ACC1_KUSAMA_ACCOUNT_INFO[:-2],  # truncated
    ACC1_KUSAMA_ACCOUNT_INFO + '00',  # extended
    # the layout of early runtimes: nonce and refcount as u32, then four u128
    '0x' + '00' * 72,
])
def test_decode_unsupported_layout(raw: str) -> None:
    with pytest.raises(UnsupportedAccountLayout, match='supported layouts are 80 bytes'):
        decode_account_balance(raw)
