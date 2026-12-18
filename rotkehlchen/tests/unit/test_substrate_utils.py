from hashlib import blake2b
from unittest.mock import MagicMock

import pytest
from marshmallow import ValidationError

from rotkehlchen.api.v1.schemas import BlockchainAccountsDeleteSchema, BlockchainAccountsPutSchema
from rotkehlchen.chain.substrate.ss58 import is_valid_ss58_address, ss58_decode, ss58_encode
from rotkehlchen.chain.substrate.utils import (
    get_substrate_address_from_public_key,
    is_valid_substrate_address,
)
from rotkehlchen.db.utils import is_valid_db_blockchain_account
from rotkehlchen.tests.utils.substrate import (
    SUBSTRATE_ACC1_DOT_ADDR,
    SUBSTRATE_ACC1_KSM_ADDR,
    SUBSTRATE_ACC1_PUBLIC_KEY,
    SUBSTRATE_ACC2_DOT_ADDR,
    SUBSTRATE_ACC2_KSM_ADDR,
    SUBSTRATE_ACC2_PUBLIC_KEY,
)
from rotkehlchen.types import SupportedBlockchain
from rotkehlchen.utils.base58 import b58encode

# The well known //Alice development account, with its addresses as published in the
# Substrate and Polkadot documentation, so they do not come from the code under test.
ALICE_ACCOUNT_ID = bytes.fromhex(
    'd43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d',
)
ALICE_POLKADOT = '15oF4uVJwmo4TdGW7VfQxNLavjCXviqxT9S1MgbjMNHr6Sp5'
ALICE_KUSAMA = 'HNZata7iMYWmk5RvZRTiAsSDhV8366zq2YGb3tLH5Upf74F'
ALICE_GENERIC = '5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY'


def _encode_with_checksum(payload: bytes, checksum_length: int = 2) -> str:
    """Build an SS58 string with a valid checksum around an arbitrary payload"""
    checksum = blake2b(b'SS58PRE' + payload, digest_size=64).digest()[:checksum_length]
    return b58encode(payload + checksum).decode()


@pytest.mark.parametrize(('ss58_format', 'address'), [
    (0, ALICE_POLKADOT),
    (2, ALICE_KUSAMA),
    (42, ALICE_GENERIC),
])
def test_ss58_round_trip(ss58_format: int, address: str) -> None:
    assert ss58_encode(ALICE_ACCOUNT_ID, ss58_format) == address
    assert ss58_decode(address, ss58_format) == ALICE_ACCOUNT_ID
    assert is_valid_ss58_address(address, ss58_format) is True


@pytest.mark.parametrize(('address', 'ss58_format', 'error'), [
    (ALICE_POLKADOT, 2, 'has format 0, expected 2'),
    (ALICE_KUSAMA, 0, 'has format 2, expected 0'),
    # last character changed, so the checksum no longer matches
    (ALICE_KUSAMA[:-1] + ('G' if ALICE_KUSAMA[-1] != 'G' else 'H'), 2, 'checksum'),
    (_encode_with_checksum(bytes([2]) + ALICE_ACCOUNT_ID[:-1]), 2, 'decodes to 34 bytes'),
    (_encode_with_checksum(bytes([2]) + ALICE_ACCOUNT_ID + b'\x00'), 2, 'decodes to 36 bytes'),
    ('', 2, 'decodes to'),
    ('0x' + ALICE_ACCOUNT_ID.hex(), 2, 'invalid base58 character'),
    ('l' * 47, 2, 'invalid base58 character'),
    ('ĸusama', 2, 'Invalid SS58 address'),
    # a one byte account index, a valid SS58 form that rotki does not support
    (_encode_with_checksum(bytes([2, 7]), checksum_length=1), 2, 'decodes to'),
    # a 33 byte ECDSA public key, also valid SS58 but not an AccountId32
    (_encode_with_checksum(bytes([2]) + b'\x02' * 33), 2, 'decodes to'),
    # a two byte network prefix (format 64 and above)
    (_encode_with_checksum(bytes([0b0100_0000, 0b0100_0000]) + ALICE_ACCOUNT_ID), 2, 'decodes to'),
])
def test_ss58_decode_rejects(address: str, ss58_format: int, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        ss58_decode(address, ss58_format)

    assert is_valid_ss58_address(address, ss58_format) is False


@pytest.mark.parametrize('account_id', [b'', ALICE_ACCOUNT_ID[:-1], ALICE_ACCOUNT_ID + b'\x00'])
def test_ss58_encode_rejects_wrong_account_id_length(account_id: bytes) -> None:
    with pytest.raises(ValueError, match='must be 32 bytes'):
        ss58_encode(account_id, 2)


@pytest.mark.parametrize('ss58_format', [-1, 64, 16383])
def test_ss58_rejects_two_byte_formats(ss58_format: int) -> None:
    with pytest.raises(ValueError, match='Unsupported SS58 format'):
        ss58_encode(ALICE_ACCOUNT_ID, ss58_format)

    with pytest.raises(ValueError, match='Unsupported SS58 format'):
        ss58_decode(ALICE_GENERIC, ss58_format)


@pytest.mark.parametrize(('value', 'is_valid'), [
    (SUBSTRATE_ACC1_KSM_ADDR, True),
    (SUBSTRATE_ACC2_KSM_ADDR, True),
    (SUBSTRATE_ACC1_PUBLIC_KEY, False),
    (SUBSTRATE_ACC2_PUBLIC_KEY, False),
    (SUBSTRATE_ACC1_DOT_ADDR, False),
    (SUBSTRATE_ACC2_DOT_ADDR, False),
])
def test_is_valid_substrate_address(value, is_valid):
    result = is_valid_substrate_address(SupportedBlockchain.KUSAMA, value)
    assert result is is_valid


@pytest.mark.parametrize(('public_key', 'address'), [
    (SUBSTRATE_ACC1_PUBLIC_KEY, SUBSTRATE_ACC1_KSM_ADDR),
    (SUBSTRATE_ACC2_PUBLIC_KEY, SUBSTRATE_ACC2_KSM_ADDR),
])
def test_get_kusama_address_from_public_key(public_key, address):
    kusama_address = get_substrate_address_from_public_key(
        chain=SupportedBlockchain.KUSAMA,
        public_key=public_key,
    )
    assert kusama_address == address


@pytest.mark.parametrize('public_key', [
    SUBSTRATE_ACC1_DOT_ADDR,
    SUBSTRATE_ACC1_KSM_ADDR,
])
def test_get_kusama_address_from_public_key_invalid(public_key):
    with pytest.raises(ValueError):
        get_substrate_address_from_public_key(
            chain=SupportedBlockchain.KUSAMA,
            public_key=public_key,
        )


def test_stored_short_form_account_stays_removable() -> None:
    """An account index or other SS58 form that new input refuses can still be loaded
    from the DB and removed through the API, so a user who added one earlier can clear it."""
    account_index = '1FnKC'  # a valid SS58 account index on Polkadot
    assert is_valid_substrate_address(SupportedBlockchain.POLKADOT, account_index) is False
    assert is_valid_db_blockchain_account(SupportedBlockchain.POLKADOT, account_index) is True
    assert is_valid_db_blockchain_account(SupportedBlockchain.POLKADOT, '') is False

    ethereum_inquirer = MagicMock()
    assert BlockchainAccountsDeleteSchema(ethereum_inquirer=ethereum_inquirer).load({
        'blockchain': 'dot',
        'accounts': [account_index],
    })['accounts'] == [account_index]
    with pytest.raises(ValidationError, match='appears multiple times'):
        BlockchainAccountsDeleteSchema(ethereum_inquirer=ethereum_inquirer).load({
            'blockchain': 'dot',
            'accounts': [account_index, account_index],
        })
    with pytest.raises(ValidationError, match='is not a valid polkadot address'):
        BlockchainAccountsPutSchema(ethereum_inquirer=ethereum_inquirer).load({
            'blockchain': 'dot',
            'accounts': [{'address': account_index}],
        })
