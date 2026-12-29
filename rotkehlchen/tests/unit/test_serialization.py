import json
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest
from marshmallow.exceptions import ValidationError

from rotkehlchen.accounting.structures.balance import Balance, BalanceType, ClaimEntry
from rotkehlchen.api.v1.fields import BlockchainField
from rotkehlchen.api.v1.schemas import HistoryEventsDeletionSchema
from rotkehlchen.assets.asset import EvmToken, UnderlyingToken
from rotkehlchen.balances.manual import (
    ManuallyTrackedBalance,
    ManuallyTrackedBalanceWithValue,
    add_manually_tracked_balances,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_ETH
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.utils import read_hash
from rotkehlchen.fval import FVal
from rotkehlchen.locations.catalog import load_builtin_catalog
from rotkehlchen.locations.types import deserialize_location_identifier
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_evm_transaction,
    deserialize_int_from_hex_or_int,
)
from rotkehlchen.serialization.schemas import ExportedAssetsSchema
from rotkehlchen.serialization.serialize import (
    PreSerializedDict,
    PreSerializedList,
    _process_dict,
    process_result,
)
from rotkehlchen.types import (
    ChainID,
    EvmTransaction,
    SupportedBlockchain,
    Timestamp,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.serialization import rlk_jsondumps

if TYPE_CHECKING:
    from rotkehlchen.externalapis.etherscan_like import EtherscanLikeApi

TEST_DATA = {
    'a': FVal('5.4'),
    'b': 'foo',
    'c': FVal('32.1'),
    'd': 5,
    'e': [1, 'a', FVal('5.1')],
    'f': A_ETH,
    A_BTC: 'test_with_asset_key',
}


def test_rlk_jsondumps():
    result = rlk_jsondumps(TEST_DATA)
    assert result == (
        '{"a": "5.4", "b": "foo", "c": "32.1", "d": 5, '
        '"e": [1, "a", "5.1"], "f": "ETH", "BTC": "test_with_asset_key"}'
    )


def test_pre_serialized_list_skips_rewalk() -> None:
    """A PreSerializedList must be returned untouched by process_result (no deep
    re-walk) while producing byte-identical json to walking a plain list. This guards
    the history-events hot path where the entries are already JSON primitives -- note
    extra_data can hold floats (it is json.loads'd from the DB), so the output must
    match plain json.dumps and not go through an FVal-only encoder.
    """
    entries = [
        {'entry': {'identifier': 1, 'asset': 'BTC', 'amount': '0.5', 'extra_data': {'ratio': 1.5, 'x': None}}, 'hidden': True},  # noqa: E501
        [  # a grouped sub-list of events
            {'entry': {'identifier': 2, 'asset': 'ETH', 'amount': '3'}, 'states': [0, 1]},
            {'entry': {'identifier': 3, 'asset': 'ETH', 'amount': '1', 'extra_data': {'n': 2}}},
        ],
    ]
    marker = PreSerializedList(entries)
    processed = process_result({'result': {'entries': marker, 'entries_found': 2}, 'message': ''})
    # the wrapped list is the very same object -> no rebuild/deep copy happened
    assert processed['result']['entries'] is marker
    # and the emitted json is identical to re-walking a plain list
    plain = process_result({'result': {'entries': entries, 'entries_found': 2}, 'message': ''})
    assert json.dumps(plain) == json.dumps(processed)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_deserialize_location(database):
    for value, expected in (
            ('kraken', 'kraken'),
            ('KRAKEN', 'kraken'),
            ('polygon_pos', 'polygon pos'),
            (' Polygon PoS ', 'polygon pos'),
            ('custom:0A1b', 'custom:0A1b'),  # prefixed identifiers are taken verbatim
            ('dsadsad', 'dsadsad'),  # only syntax is checked, existence is the DB's concern
    ):
        assert deserialize_location_identifier(value) == expected
    for invalid in (15, None, '', '   '):
        with pytest.raises(DeserializationError):
            deserialize_location_identifier(invalid)

    # every built-in location except the total can hold data and round-trips through the DB
    assignable = [x.identifier for x in load_builtin_catalog() if x.identifier != 'total']
    add_manually_tracked_balances(database, [ManuallyTrackedBalance(
        identifier=-1,
        asset=A_BTC,
        label=f'Test{idx}',
        amount=ONE,
        location=location,
        tags=None,
        balance_type=BalanceType.ASSET,
    ) for idx, location in enumerate(assignable)])
    with database.conn.read_ctx() as cursor:
        assert sorted(x.location for x in database.get_manually_tracked_balances(cursor)) == sorted(assignable)  # noqa: E501


def test_deserialize_int_from_hex_or_int():
    # Etherscan can return logIndex 0x if it's the 0th log in the hash
    # https://etherscan.io/tx/0x6f1370cd9fa19d550031a30290b062dd3b56f44caf6344c05545ef15428de7ef
    assert deserialize_int_from_hex_or_int('0x', 'whatever') == 0
    assert deserialize_int_from_hex_or_int('0x1', 'whatever') == 1
    assert deserialize_int_from_hex_or_int('0x33', 'whatever') == 51
    assert deserialize_int_from_hex_or_int(66, 'whatever') == 66


def test_deserialize_deployment_ethereum_transaction():
    data = {
        'timeStamp': 0,
        'blockNumber': 1,
        'hash': '0xc5be14f87be25174846ed53ed239517e4c45c1fe024b184559c17d4f1fefa736',
        'from': '0x568Ab4b8834646f97827bB966b13d60246157B8E',
        'to': None,
        'value': 0,
        'gas': 1,
        'gasPrice': 1,
        'gasUsed': 1,
        'input': '',
        'nonce': 1,
    }
    tx, _ = deserialize_evm_transaction(
        data=data,
        internal=False,
        chain_id=ChainID.ETHEREUM,
        evm_inquirer=None,
    )
    expected = EvmTransaction(
        chain_id=ChainID.ETHEREUM,
        timestamp=Timestamp(0),
        block_number=1,
        tx_hash=deserialize_evm_tx_hash(data['hash']),
        from_address=deserialize_evm_address(data['from']),
        to_address=None,
        value=data['value'],
        gas=data['gas'],
        gas_price=data['gasPrice'],
        gas_used=data['gasUsed'],
        input_data=read_hash(data, 'input'),
        nonce=data['nonce'],
    )
    assert tx == expected


def test_blockchain_field_allow_only():
    """Test that BlockchainField properly validates the allow_only parameter."""
    field = BlockchainField(allow_only=[SupportedBlockchain.ETHEREUM, SupportedBlockchain.OPTIMISM])  # noqa: E501
    assert field.deserialize('ETH') == SupportedBlockchain.ETHEREUM
    assert field.deserialize('OPTIMISM') == SupportedBlockchain.OPTIMISM

    with pytest.raises(ValidationError, match='is not allowed in this endpoint'):
        field.deserialize('ETH2')

    with pytest.raises(ValidationError, match='is not allowed in this endpoint'):
        field.deserialize('BTC')


def test_exported_assets_schema_accepts_empty_symbol():
    """Regression test for ExportedAssetsSchema to accept assets with empty symbol."""
    data = '{"version": "15", "assets": [{"asset_type": "own chain", "name": "Test Asset", "symbol": "", "identifier": "TEST123"}]}'  # noqa: E501
    result = ExportedAssetsSchema().loads(data)
    assert result['assets'][0]['asset'].symbol is None


def test_evm_token_serialization_normalizes_underlying_token_weights() -> None:
    token = EvmToken.initialize(
        address=deserialize_evm_address('0x5a0b54d5dc17e0aadc383d2db43b0a0d3e029c4c'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        name='Pool Token',
        symbol='POOL',
        decimals=18,
        underlying_tokens=[UnderlyingToken(
            address=deserialize_evm_address('0x5a0b54d5dc17e0aadc383d2db43b0a0d3e029c4d'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.4'),
        ), UnderlyingToken(
            address=deserialize_evm_address('0x5a0b54d5dc17e0aadc383d2db43b0a0d3e029c4e'),
            token_kind=TokenKind.ERC20,
            weight=FVal('0.599999999999999999999999999999999999999999999999999999999999999999999999999999'),
        )],
    )
    serialized = token.to_dict()
    normalized_weights = [FVal(entry['weight']) / FVal(100) for entry in serialized['underlying_tokens']]  # noqa: E501
    assert normalized_weights == [FVal('0.4'), FVal('0.6')]


def test_history_events_deletion_schema_field_coverage() -> None:
    """Test that all fields in HistoryEventsDeletionSchema are explicitly categorized.

    If this test fails, add the new field to either KNOWN_FILTER_FIELDS here
    or _NON_FILTER_FIELDS in the schema.
    """
    known_filter_fields = {
        'from_timestamp',
        'to_timestamp',
        'event_types',
        'event_subtypes',
        'counterparties',
        'group_identifiers',
        'location',
        'location_labels',
        'asset',
        'entry_types',
        'state_markers',
        'identifiers',
        'notes_substring',
        'min_amount',
        'max_amount',
        'tx_refs',
        'addresses',
        'validator_indices',
    }

    schema = HistoryEventsDeletionSchema()
    all_fields = set(schema.fields.keys())
    assert all_fields - known_filter_fields - schema._NON_FILTER_FIELDS == set()


@pytest.mark.parametrize(('gas_price', 'gas_used', 'expected_price'), [
    ('', 21000, 0x1234), (False, 21000, 0x1234), (1, True, 1),
])
def test_deserialize_evm_transaction_invalid_gas(
        gas_price: str | int,
        gas_used: int,
        expected_price: int,
) -> None:
    """Replace missing or boolean listing fields with the corresponding receipt values."""
    mock_indexer = MagicMock()
    mock_indexer.get_transaction_receipt.return_value = {
        'effectiveGasPrice': '0x1234',
        'gasUsed': '0x5208',
    }

    tx, _ = deserialize_evm_transaction(
        data={
            'timeStamp': 1688269337,
            'blockNumber': 739995,
            'hash': '0x847267ff6d61f991df9c2bbfa8d0cf20f97386bb2fba2e2bb6136d9fc471b547',
            'from': '0x5153493bB1E1642A63A098A65dD3913daBB6AE24',
            'to': '0xde0B295669a9FD93d5F28D9Ec85E40f4cb697BAe',
            'value': 0,
            'gas': 21000,
            'gasPrice': gas_price,
            'gasUsed': gas_used,
            'input': '0x',
            'nonce': 0,
        },
        internal=False,
        chain_id=ChainID.ETHEREUM,
        evm_inquirer=None,
        indexer=mock_indexer,
    )

    assert tx.gas_price == expected_price
    assert tx.gas_used == 21000


@pytest.mark.parametrize(('raw_l1_fee', 'expected_l1_fee'), [(None, None), ('0', 0)])
def test_deserialize_indexer_l1_fee(raw_l1_fee: str | None, expected_l1_fee: int | None) -> None:
    data: dict[str, Any] = {
        'timeStamp': 1688269337,
        'blockNumber': 739995,
        'hash': '0x847267ff6d61f991df9c2bbfa8d0cf20f97386bb2fba2e2bb6136d9fc471b547',
        'from': '0x5153493bB1E1642A63A098A65dD3913daBB6AE24',
        'to': '0xde0B295669a9FD93d5F28D9Ec85E40f4cb697BAe',
        'value': 0,
        'gas': 21000,
        'gasPrice': 1,
        'gasUsed': 21000,
        'input': '0x',
        'nonce': 0,
    }
    if raw_l1_fee is not None:
        data['L1FeesPaid'] = raw_l1_fee
    indexer = MagicMock()

    tx, _ = deserialize_evm_transaction(
        data=data,
        internal=False,
        chain_id=ChainID.OPTIMISM,
        evm_inquirer=None,
        indexer=cast('EtherscanLikeApi', indexer),
    )

    assert isinstance(tx, L2WithL1FeesTransaction)
    assert tx.l1_fee == expected_l1_fee
    indexer.get_l1_fee.assert_not_called()


def test_balance_and_manual_balance_serialize_directly_without_rewalk() -> None:
    """Balance and ManuallyTrackedBalanceWithValue serialize directly to JSON primitives
    without passing through _process_dict or dataclasses.asdict deepcopy."""
    claim = ClaimEntry(
        amount=FVal('0.25'),
        request_id='req-1',
        finalized=True,
        requested_at=Timestamp(1700000000),
        available_at=Timestamp(1700086400),
    )
    balance = Balance(
        amount=FVal('2.5'),
        value=FVal('5000'),
        awaiting_claim=FVal('0.25'),
        claims=(claim,),
    )
    tags = ['cold', 'long-term']
    manual = ManuallyTrackedBalanceWithValue(
        identifier=7,
        asset=A_ETH,
        label='Ledger',
        location=deserialize_location_identifier('external'),
        tags=tags,
        balance_type=BalanceType.LIABILITY,
        asset_is_missing=False,
        value=balance,
    )

    with patch('rotkehlchen.serialization.serialize._process_dict', wraps=_process_dict) as spy:
        # Neither Balance nor ManuallyTrackedBalanceWithValue should trigger _process_dict
        processed_balance = process_result(balance)
        processed_manual = process_result(manual)
        spy.assert_not_called()

    assert processed_balance == {
        'amount': '2.5',
        'value': '5000',
        'awaiting_claim': '0.25',
        'claims': [{
            'amount': '0.25',
            'finalized': True,
            'id': 'req-1',
            'requested_at': 1700000000,
            'available_at': 1700086400,
        }],
    }
    assert processed_manual == {
        'identifier': 7,
        'asset': 'ETH',
        'label': 'Ledger',
        'location': 'external',
        'tags': ['cold', 'long-term'],
        'balance_type': 'liability',
        'asset_is_missing': False,
        **processed_balance,
    }
    # Tags list is copied (no aliasing with source list) and output is natively JSON-serializable
    assert processed_manual['tags'] is not tags
    json.dumps(processed_balance)
    json.dumps(processed_manual)

    marker = PreSerializedDict({'times': [1, 2], 'values': [{'ETH': '1.5'}]})
    wrapped = process_result({'result': marker, 'message': ''})
    assert wrapped['result'] is marker
    json.dumps(wrapped)
