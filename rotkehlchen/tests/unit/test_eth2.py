import os
import socket
import threading
from contextlib import contextmanager
from time import monotonic
from typing import TYPE_CHECKING, Final
from unittest.mock import call, patch

import pytest

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.eth2.beacon import BeaconNode
from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    CONSOLIDATION_REQUEST_CONTRACT,
    CPT_ETH2,
    MIN_EFFECTIVE_BALANCE,
    UNKNOWN_VALIDATOR_INDEX,
    WITHDRAWAL_REQUEST_CONTRACT,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import (
    ValidatorDetails,
    ValidatorDetailsWithStatus,
    ValidatorStatus,
    ValidatorType,
)
from rotkehlchen.chain.ethereum.modules.eth2.utils import ETH2_GENESIS_TIMESTAMP
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.timing import DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheDynamic, DBCacheStatic
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.beaconchain.service import BeaconChainQueryResponse
from rotkehlchen.feature_flags import ROTKI_ACCOUNTING_UPDATE
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tests.utils.factories import (
    make_eth2_deposit_event,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    ChainID,
    Eth2PubKey,
    EvmTransaction,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import ts_ms_to_sec, ts_now, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.ethereum.modules.eth2.eth2 import Eth2
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.premium.premium import Premium
    from rotkehlchen.types import ChecksumEvmAddress

HOUR_IN_MILLISECONDS: Final = 3600000
ADDR1: Final = string_to_evm_address('0xfeF0E7635281eF8E3B705e9C5B86e1d3B0eAb397')
ADDR2: Final = string_to_evm_address('0x00F8a0D8EE1c21151BCcB416bCa1C152f9952D19')


@pytest.mark.parametrize('eth2_mock_data', [{
    'eth1': {
        ADDR1: [
            ('0xb016e31f633a21fbe42a015152399361184f1e2c0803d89823c224994af74a561c4ad8cfc94b18781d589d03e952cd5b', True, 9),  # noqa: E501
        ],
        ADDR2: [
            ('0xb80777b022a115579f22674883996d0a904e51afaf0ddef4e577c7bc72ec4e14fc7714b8c58fb77ceb7b5162809d1475', True, 1647),  # noqa: E501
            ('0x946ec21927a99d0c86cd63a0fd37cc378f869aae83098fac68d41e3fb58326ce2e9f81f1d116d14d1c0bd50cb61f0e35', True, 997),  # noqa: E501
        ],
    }, 'validator': [
        {
            'activationeligibilityepoch': 0,
            'activationepoch': 0,
            'balance': 32012290563,
            'effectivebalance': 32000000000,
            'exitepoch': 9223372036854775807,
            'lastattestationslot': 8250797,
            'name': '',
            'pubkey': '0xb016e31f633a21fbe42a015152399361184f1e2c0803d89823c224994af74a561c4ad8cfc94b18781d589d03e952cd5b',  # noqa: E501
            'slashed': False,
            'status': 'active_online',
            'validatorindex': 9,
            'withdrawableepoch': 9223372036854775807,
            'withdrawalcredentials': '0x004c7691c2085648f394ffaef851f3b1d51b95f7263114bc923fc5338f5fc499',  # noqa: E501
            'total_withdrawals': 4392252178,
        }, {
            'activationeligibilityepoch': 0,
            'activationepoch': 0,
            'balance': 32012290563,
            'effectivebalance': 32000000000,
            'exitepoch': 9223372036854775807,
            'lastattestationslot': 8250797,
            'name': '',
            'pubkey': '0x946ec21927a99d0c86cd63a0fd37cc378f869aae83098fac68d41e3fb58326ce2e9f81f1d116d14d1c0bd50cb61f0e35',  # noqa: E501
            'slashed': False,
            'status': 'active_online',
            'validatorindex': 997,
            'withdrawableepoch': 9223372036854775807,
            'withdrawalcredentials': '0x010000000000000000000000347ac2e04dd10cbf70f65c058ac3a078d4d9e0e5',  # noqa: E501
            'total_withdrawals': 4392252178,
        }, {
            'activationeligibilityepoch': 0,
            'activationepoch': 0,
            'balance': 32012290563,
            'effectivebalance': 32000000000,
            'exitepoch': 9223372036854775807,
            'lastattestationslot': 8250797,
            'name': '',
            'pubkey': '0xb80777b022a115579f22674883996d0a904e51afaf0ddef4e577c7bc72ec4e14fc7714b8c58fb77ceb7b5162809d1475',  # noqa: E501
            'slashed': False,
            'status': 'active_online',
            'validatorindex': 1647,
            'withdrawableepoch': 9223372036854775807,
            'withdrawalcredentials': '0x01000000000000000000000000f8a0d8ee1c21151bccb416bca1c152f9952d19',  # noqa: E501
            'total_withdrawals': 4392252178,
        }, {
            'activationeligibilityepoch': 0,
            'activationepoch': 0,
            'balance': 32012290563,
            'effectivebalance': 32000000000,
            'exitepoch': 9223372036854775807,
            'lastattestationslot': 8250797,
            'name': '',
            'pubkey': '0xac3d4d453d58c6e6fd5186d8f231eb00ff5a753da3669c208157419055c7c562b7e317654d8c67783c656a956927209d',  # noqa: E501
            'slashed': False,
            'status': 'active_online',
            'validatorindex': 1757,
            'withdrawableepoch': 9223372036854775807,
            'withdrawalcredentials': '0x01000000000000000000000000f8a0d8ee1c21151bccb416bca1c152f9952d19',  # noqa: E501
            'total_withdrawals': 4392252178,
        },
    ],
}])
def test_ownership_proportion(eth2: Eth2, database):
    """
    Test that the ownership proportion is correct when querying validators. If proportion is
    customized then the custom value should be used. Otherwise the proportion should be ONE.
    """
    dbeth2 = DBEth2(database)
    validators = [
        ValidatorDetails(
            validator_index=9,
            public_key=(pubkey_1 := Eth2PubKey('0xb016e31f633a21fbe42a015152399361184f1e2c0803d89823c224994af74a561c4ad8cfc94b18781d589d03e952cd5b')),  # noqa: E501
            ownership_proportion=FVal(0.5),
            validator_type=ValidatorType.BLS,
        ), ValidatorDetails(
            validator_index=1647,
            public_key=(pubkey_2 := Eth2PubKey('0xb80777b022a115579f22674883996d0a904e51afaf0ddef4e577c7bc72ec4e14fc7714b8c58fb77ceb7b5162809d1475')),  # noqa: E501
            ownership_proportion=FVal(0.7),
            validator_type=ValidatorType.DISTRIBUTING,
        ), ValidatorDetails(  # This validator is tracked but not owned by any of the addresses
            validator_index=1757,
            public_key=Eth2PubKey('0xac3d4d453d58c6e6fd5186d8f231eb00ff5a753da3669c208157419055c7c562b7e317654d8c67783c656a956927209d'),
            ownership_proportion=FVal(0.9),
            validator_type=ValidatorType.DISTRIBUTING,
        ),
    ]
    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, validators)
        # Create deposit events to link depositor addresses with validators
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                make_eth2_deposit_event(pubkey=pubkey_1, depositor=ADDR1),
                make_eth2_deposit_event(pubkey=pubkey_2, depositor=ADDR2),
            ],
        )

    result = eth2.get_validators(ignore_cache=True, addresses=[ADDR1, ADDR2], validator_indices=None)  # noqa: E501
    assert result[0].validator_index == 9 and result[0].ownership_proportion == FVal(0.5), 'Proportion from the DB should be used'  # noqa: E501
    assert result[1].validator_index == 1647 and result[1].ownership_proportion == FVal(0.7), 'Proportion from the DB should be used'  # noqa: E501
    assert result[2].validator_index == 1757 and result[2].ownership_proportion == FVal(0.9), 'Proportion from the DB should be used'  # noqa: E501

    # also test filtering by index
    result = eth2.get_validators(ignore_cache=True, addresses=[], validator_indices={9, 1757})
    assert [x.validator_index for x in result] == [9, 1757]


def test_deposits_pubkey_re(eth2: Eth2, database):
    dbevents = DBHistoryEvents(database)
    pubkey1 = Eth2PubKey('0xa685b19738ac8d7ee301f434f77fdbca50f7a2b8d287f4ab6f75cae251aa821576262b79ae9d58d9b458ba748968dfda')  # noqa: E501
    pubkey2 = Eth2PubKey('0x96dab7564980306b3052649e523747fb613ebf91308a788350bbd16435f55f8d3a7090a2ec73fe636eed66ada6e52ad5')  # noqa: E501
    tx_hash1 = make_evm_tx_hash()
    tx_hash2 = make_evm_tx_hash()
    tx_hash3 = make_evm_tx_hash()
    with database.user_write() as cursor:
        dbevents.add_history_events(
            write_cursor=cursor,
            history=[EvmEvent(
                tx_ref=tx_hash1,
                sequence_index=0,
                timestamp=TimestampMS(1),
                location=LOCATION_ETHEREUM,
                location_label=ADDR1,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal(32),
                notes=f'Deposit 32 ETH to validator with pubkey {pubkey1}. Deposit index: 519464. Withdrawal credentials: 0x00c5af874f28011e2f559e1214131da5f11b12845921b0d8e436f0cd37d683a8',  # noqa: E501
                counterparty=CPT_ETH2,
            ), EvmEvent(
                tx_ref=tx_hash1,
                sequence_index=1,
                timestamp=TimestampMS(2),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.01'),
                notes='Some fees',
                counterparty=CPT_GAS,
            ), EvmEvent(
                tx_ref=tx_hash2,
                sequence_index=0,
                timestamp=TimestampMS(3),
                location=LOCATION_ETHEREUM,
                location_label=ADDR2,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal(32),
                notes=f'Deposit 32 ETH to validator with pubkey {pubkey2}. Deposit index: 529464. Withdrawal credentials: 0x00a5a0074f28011e2f559e1214131da5f11b12845921b0d8e436f0cd37d683a8',  # noqa: E501
                counterparty=CPT_ETH2,
            ), EthDepositEvent(
                tx_ref=tx_hash3,
                validator_index=100,
                sequence_index=178,
                timestamp=TimestampMS(1674558203000),
                amount=FVal('32'),
                depositor=(depositer_3 := make_evm_address()),
            )],
        )

    assert eth2._get_saved_deposit_addresses() == {ADDR1, ADDR2, depositer_3}


@pytest.mark.parametrize('ethereum_accounts', [['0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b', '0xF4fEae08C1Fa864B64024238E33Bfb4A3Ea7741d']])  # noqa: E501
@pytest.mark.parametrize('eth2_mock_data', [{
    'validator': [
        {'data_can_be_anything_here': 'with length of list being 2 (validators)'},
        {'thatswhy': 'wehavetwo. Normally these should have been validator data response'},
    ],

}])
def test_eth_validators_performance(eth2, database, ethereum_accounts):
    """Test that the performance of all multiple validators is returned fine"""
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    vindex1 = 45555
    vindex1_address = ethereum_accounts[0]
    vindex2 = 114543
    vindex2_address = ethereum_accounts[1]
    mev_builder_address = string_to_evm_address('0x690B9A9E9aa1C9dB991C7721a92d351Db4FaC990')
    block_number = 15824493
    tx_hash = deserialize_evm_tx_hash('0x8d0969db1e536969ba2e29abf8e8945e4304d49ae14523b66cbe9be5d52df804')  # noqa: E501
    # tx_hash_2 doesn't exist. Only here for testing
    tx_hash_2 = deserialize_evm_tx_hash('0x8d0969db1e536969ba2e29abf8e8945e4304d49ae14523b66cbe9be5d52df805')  # noqa: E501
    block_reward_1 = FVal('0.2')
    block_reward_2 = FVal('0.3')
    no_mev_block_reward_2 = FVal('0.8')
    mev_reward_1 = FVal('4')
    mev_reward_2 = FVal('3')
    withdrawal_1 = FVal('5')
    exit_1 = FVal('33')
    timestampms = TimestampMS(1666693607000)

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, validators=[
            ValidatorDetails(
                validator_index=vindex1,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xadd9843b2eb53ccaf5afb52abcc0a13223088320656fdfb162360ca53a71ebf8775dbebd0f1f1bf6c3e823d4bf2815f7'),
            ), ValidatorDetails(
                validator_index=vindex2,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xa41a0224e73270cee8e06a9984aa2cd902a20e66c8bb528caae602a7caf76c417d0bdf2ab3b6e50a579fa7d98c6d240c'),
            ),
        ])

        dbevents.add_history_events(write_cursor, [
            EthBlockEvent(
                validator_index=vindex1,
                timestamp=timestampms,
                amount=block_reward_1,
                fee_recipient=vindex1_address,
                fee_recipient_tracked=True,
                block_number=block_number,
                is_mev_reward=False,
            ), EthBlockEvent(
                validator_index=vindex1,
                timestamp=TimestampMS(timestampms + (1 * (HOUR_IN_SECONDS * 1000))),
                amount=mev_reward_1,
                fee_recipient=vindex1_address,
                fee_recipient_tracked=True,
                block_number=block_number,
                is_mev_reward=True,
            ), EthBlockEvent(
                validator_index=vindex2,
                timestamp=TimestampMS(timestampms + (2 * (HOUR_IN_SECONDS * 1000))),
                amount=block_reward_2,  # since mev builder gets it we shouldn't count it
                fee_recipient=mev_builder_address,
                fee_recipient_tracked=False,
                block_number=block_number + 1,
                is_mev_reward=False,
            ), EthBlockEvent(
                validator_index=vindex2,
                timestamp=TimestampMS(timestampms + (3 * (HOUR_IN_SECONDS * 1000))),
                amount=mev_reward_2,
                fee_recipient=vindex2_address,
                fee_recipient_tracked=True,
                block_number=block_number + 1,
                is_mev_reward=True,
            ), EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(timestampms + (4 * (HOUR_IN_SECONDS * 1000))),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.MEV_REWARD,
                asset=A_ETH,
                amount=mev_reward_1,
                location_label=vindex1_address,
                notes=f'Received {mev_reward_1} ETH from {mev_builder_address}',
                extra_data={'validator_index': vindex1},
            ), EvmEvent(
                tx_ref=tx_hash_2,
                sequence_index=0,
                timestamp=TimestampMS(timestampms + (5 * (HOUR_IN_SECONDS * 1000))),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.MEV_REWARD,
                asset=A_ETH,
                amount=mev_reward_2,
                location_label=vindex2_address,
                notes=f'Received {mev_reward_2} ETH from {mev_builder_address}',
                extra_data={'validator_index': vindex2},
            ), EthWithdrawalEvent(
                validator_index=vindex1,
                timestamp=TimestampMS(timestampms + (6 * (HOUR_IN_SECONDS * 1000))),
                amount=withdrawal_1,
                withdrawal_address=vindex1_address,
                is_exit=False,
            ), EthBlockEvent(
                identifier=8,
                validator_index=vindex2,
                timestamp=TimestampMS(timestampms + (7 * (HOUR_IN_SECONDS * 1000))),
                amount=no_mev_block_reward_2,
                fee_recipient=vindex2_address,
                fee_recipient_tracked=True,
                block_number=16212625,
                is_mev_reward=False,
            ), EthWithdrawalEvent(
                identifier=9,
                validator_index=vindex1,
                timestamp=TimestampMS(timestampms + (36 * (HOUR_IN_SECONDS * 1000))),
                amount=exit_1,
                withdrawal_address=vindex1_address,
                is_exit=True,
            ),
        ])

    def check_performance_validator(performance, vindex, check_keys, expected_data, expected_apr):
        for check_key in check_keys:
            assert performance['validators'][vindex][check_key] == expected_data[check_key]
            assert performance['validators'][vindex]['apr'].is_close(expected_apr)

    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=10, offset=0, ignore_cache=True)  # noqa: E501

    assert set(performance.keys()) == {'sums', 'validators', 'entries_found', 'entries_total'}
    expected_sums = {
        'execution_blocks': block_reward_1 + no_mev_block_reward_2,
        'execution_mev': mev_reward_1 + mev_reward_2,
        'exits': exit_1 - 32,
        'sum': block_reward_1 + mev_reward_1 + withdrawal_1 + (exit_1 - 32) + mev_reward_2 + no_mev_block_reward_2,   # noqa: E501
        'withdrawals': withdrawal_1,
    }
    for check_key, check_value in expected_sums.items():
        assert performance['sums'][check_key] == check_value
    assert performance['sums']['apr'].is_close(FVal('0.00404161581589250586388450985171054082159224751613839429006282479554837399160762'))  # noqa: E501

    assert set(performance['validators'].keys()) == {vindex1, vindex2}
    expected_vindex1 = {
        'execution_blocks': block_reward_1,
        'execution_mev': mev_reward_1,
        'exits': exit_1 - 32,
        'sum': block_reward_1 + mev_reward_1 + withdrawal_1 + (exit_1 - 32),
    }
    check_performance_validator(performance, vindex1, ('execution_blocks', 'execution_mev', 'exits', 'sum'), expected_vindex1, FVal('0.00588921161744336568737457149820678805432013209494451739409154470208477353062825'))  # noqa: E501
    expected_vindex2 = {
        'execution_blocks': no_mev_block_reward_2,
        'execution_mev': mev_reward_2,
        'sum': mev_reward_2 + no_mev_block_reward_2,
    }
    check_performance_validator(performance, vindex2, ('execution_blocks', 'execution_mev', 'sum'), expected_vindex2, FVal('0.00219402001434164604039444820521429358886436293733227118603410488901197445258700'))  # noqa: E501

    # Check pagination and that cache works
    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=1, offset=0, ignore_cache=False)  # noqa: E501
    assert set(performance['validators'].keys()) == {vindex1}
    check_performance_validator(performance, vindex1, ('execution_blocks', 'execution_mev', 'exits', 'sum'), expected_vindex1, FVal('0.00588921161744336568737457149820678805432013209494451739409154470208477353062825'))  # noqa: E501

    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=2, offset=1, ignore_cache=False)  # noqa: E501
    assert set(performance['validators'].keys()) == {vindex2}
    check_performance_validator(performance, vindex2, ('execution_blocks', 'execution_mev', 'sum'), expected_vindex2, FVal('0.00219402001434164604039444820521429358886436293733227118603410488901197445258700'))  # noqa: E501

    # check that filtering by an unknown address returns nothing
    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=10, offset=0, addresses=[make_evm_address()], ignore_cache=True)  # noqa: E501
    assert performance['entries_found'] == 0
    assert performance['entries_total'] == 2
    assert performance['sums'] == {}
    assert performance['validators'] == {}


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.parametrize('ethereum_accounts', [['0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b']])
@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('premium_limits_override', [{'eth_staked_limit': 8096}])
def test_eth_accumulating_validators_performance(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that the performance of accumulating validators is handled correctly.

    Validators:
    1. Accumulating - Target for consolidations.
    2. Distributing - Consolidated into validator 1
    3. Accumulating - Consolidated into validator 1 after a 64 ETH deposit
    4. Accumulating - Exits with pnl with an effective balance > 32

    Events:
    - initial deposits of 32 ETH to each validator
    - deposit of 64 ETH to validator 3
    - deposit of 10 ETH to validator 4
    - skimming withdrawal of 0.02 ETH from validator 3
    - partial withdrawal (via EL request) of 4 ETH from validator 3
    - consolidation of validators 2 and 3 into validator 1
    - exit of validator 4
    - block reward of 0.05 ETH for validator 1
    """
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    validators = [(validator1 := ValidatorDetails(
        validator_index=1073521,
        validator_type=ValidatorType.ACCUMULATING,
        public_key=Eth2PubKey('0xae44b0684220d51d11726e09115b1a9068147755bfa8dcb67fa208f6178a251c2450cc7072d75976ef5c32ab3acd8e68'),
    )), (validator2 := ValidatorDetails(
        validator_index=67929,
        validator_type=ValidatorType.DISTRIBUTING,
        public_key=Eth2PubKey('0x99e7ae8ad91b8f8fa447554858481980a57da7e93bcf49d92acadcec2e689e98b4e8c25a2f1fbb1ad337c3d4711fd977'),
    )), (validator3 := ValidatorDetails(
        validator_index=47086,
        validator_type=ValidatorType.ACCUMULATING,
        public_key=Eth2PubKey('0x97662e211e8eb3fa64ffd73ada75cfd6d14078aef7f1138d6430abb38d4d1d1b91191f18470e6e467dd4c125f73a9f48'),
    )), (validator4 := ValidatorDetails(
        validator_index=1672457,
        validator_type=ValidatorType.ACCUMULATING,
        public_key=Eth2PubKey('0x8ad15ca10be31b7fb7ad6e87f721b7311f535b3e47dc7e6e25d9c6f904a35fc0964b3ab581bb162ac474653236b5f9a6'),
    ))]

    tx_hash_1, timestamp, user_address, hour_in_ms = make_evm_tx_hash(), TimestampMS(1746119141000), ethereum_accounts[0], ts_sec_to_ms(Timestamp(HOUR_IN_SECONDS))  # noqa: E501
    events: list[HistoryBaseEntry] = [EthDepositEvent(
        tx_ref=tx_hash_1,
        validator_index=validator.validator_index,  # type: ignore[arg-type]  # validator_index has been set
        sequence_index=idx,
        timestamp=timestamp,
        amount=MIN_EFFECTIVE_BALANCE,
        depositor=user_address,
    ) for idx, validator in enumerate(validators)]
    events.extend([EthDepositEvent(
        tx_ref=make_evm_tx_hash(),
        validator_index=validator3.validator_index,  # type: ignore[arg-type]
        sequence_index=1,
        timestamp=TimestampMS(timestamp + (1 * hour_in_ms)),
        amount=FVal('64'),
        depositor=user_address,
    ), EthDepositEvent(
        tx_ref=make_evm_tx_hash(),
        validator_index=validator4.validator_index,  # type: ignore[arg-type]
        sequence_index=1,
        timestamp=TimestampMS(timestamp + (1 * hour_in_ms)),
        amount=(second_deposit := FVal('10')),
        depositor=user_address,
    ), EthWithdrawalEvent(
        validator_index=validator3.validator_index,  # type: ignore[arg-type]
        timestamp=TimestampMS(timestamp + (2 * hour_in_ms)),
        amount=(skim_amount := FVal('0.02')),
        withdrawal_address=user_address,
        is_exit=False,
    ), EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=1,
        timestamp=TimestampMS(timestamp + (3 * hour_in_ms)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.REMOVE_ASSET,
        asset=A_ETH,
        amount=(withdrawal_amount := FVal('4')),
        location_label=user_address,
        notes=f'Request to withdraw {withdrawal_amount} ETH from validator {validator3.validator_index}',  # noqa: E501
        counterparty=CPT_ETH2,
        address=WITHDRAWAL_REQUEST_CONTRACT,
        extra_data={'validator_index': validator3.validator_index},
    ), EthWithdrawalEvent(
        validator_index=validator3.validator_index,  # type: ignore[arg-type]
        timestamp=TimestampMS(timestamp + (36 * hour_in_ms)),
        amount=withdrawal_amount,
        withdrawal_address=user_address,
        is_exit=False,
    ), EthWithdrawalEvent(
        validator_index=validator4.validator_index,  # type: ignore[arg-type]
        timestamp=TimestampMS(timestamp + (72 * hour_in_ms)),
        amount=MIN_EFFECTIVE_BALANCE + second_deposit + (exit_amount := FVal('0.01')),
        withdrawal_address=user_address,
        is_exit=True,
    ), EthBlockEvent(
        validator_index=validator1.validator_index,  # type: ignore[arg-type]
        timestamp=TimestampMS(timestamp + (75 * hour_in_ms)),
        amount=(block_reward := FVal('0.05')),
        fee_recipient=user_address,
        fee_recipient_tracked=True,
        block_number=33333,
        is_mev_reward=False,
    )])
    events.extend([EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=1,
        timestamp=TimestampMS(timestamp + (40 * hour_in_ms)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.CONSOLIDATE,
        asset=A_ETH,
        amount=ZERO,
        location_label=user_address,
        counterparty=CPT_ETH2,
        address=CONSOLIDATION_REQUEST_CONTRACT,
        extra_data={
            'source_validator_index': validator.validator_index,
            'target_validator_index': validator1.validator_index,
        },
    ) for validator in (validator2, validator3)])

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, validators)
        dbevents.add_history_events(write_cursor, events)

    with patch.object(eth2.premium, 'is_active', return_value=True):  # needed to use the premium limit  # noqa: E501
        assert eth2.get_performance(
            from_ts=ts_ms_to_sec(timestamp),
            to_ts=ts_ms_to_sec(TimestampMS(timestamp + (100 * hour_in_ms))),
            limit=10,
            offset=0,
            ignore_cache=True,
        ) == {
            'validators': {
                validator3.validator_index: {'withdrawals': skim_amount, 'sum': skim_amount, 'apr': FVal('0.0188793103448275862068965517241379310344827586206896551724137931034482758620690')},  # noqa: E501
                validator4.validator_index: {'exits': exit_amount, 'sum': exit_amount, 'apr': FVal('0.0290643662906436629064366290643662906436629064366290643662906436629064366290644')},  # noqa: E501
                validator1.validator_index: {'execution_blocks': block_reward, 'sum': block_reward, 'apr': FVal('0.0411654135338345864661654135338345864661654135338345864661654135338345864661654')},  # noqa: E501
            },
            'sums': {
                'withdrawals': skim_amount,
                'sum': skim_amount + exit_amount + block_reward,
                'exits': exit_amount,
                'execution_blocks': block_reward,
                'apr': FVal('0.0297030300564352785264995314407796027147703595303844353349566167667297663190996'),  # noqa: E501
            },
            'entries_total': 4,
            'entries_found': 3,
        }


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.parametrize('ethereum_accounts', [['0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b', '0xF4fEae08C1Fa864B64024238E33Bfb4A3Ea7741d']])  # noqa: E501
@pytest.mark.freeze_time('2025-10-22 00:00:00 GMT')
def test_eth_validators_performance_recent(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
        rotki_premium_object: Premium,
) -> None:
    """Test that performance to recent time also takes into account outstanding consensus pnl"""
    eth2.premium = rotki_premium_object
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    vindex1 = 647202
    vindex2 = 647205
    block_reward_1 = FVal('0.2')

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, validators=[
            ValidatorDetails(
                validator_index=vindex1,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0x8f1e2e85780c76baede1331c1b5050b7ef752014d24eac669542051ff066dff263753bc033030ccb3c6cfdcc73de0757'),
            ), ValidatorDetails(
                validator_index=vindex2,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0x845fd413c7c5fc2073437d423167f41a51c7f13343c8beb71d5cad2092036ff8277570aec8ba9467aee7ca352dd19d87'),
            ),
        ])
        dbevents.add_history_events(write_cursor, [  # add single event to one of them
            EthBlockEvent(  # to see combining with other fields works
                validator_index=vindex1,
                timestamp=TimestampMS(1666693607000),
                amount=block_reward_1,
                fee_recipient=ethereum_accounts[0],
                fee_recipient_tracked=True,
                block_number=15824493,
                is_mev_reward=False,
            ),
        ])

    outstanding_pnl_v1 = FVal('0.000095968')
    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=ts_now(), limit=10, offset=0, ignore_cache=False)  # noqa: E501

    # Pop out APRs to compare separately
    sums_apr = performance['sums'].pop('apr')
    vindex1_apr = performance['validators'][vindex1].pop('apr')

    # Check the rest of the dict
    assert performance == {
        'entries_found': 1,
        'entries_total': 2,
        'sums': {
            'execution_blocks': block_reward_1,
            'outstanding_consensus_pnl': outstanding_pnl_v1,
            'sum': block_reward_1 + outstanding_pnl_v1,
        }, 'validators': {
            vindex1: {
                'execution_blocks': block_reward_1,
                'outstanding_consensus_pnl': outstanding_pnl_v1,
                'sum': block_reward_1 + outstanding_pnl_v1,
            },
        },
    }

    # Check APRs separately with is_close
    assert sums_apr.is_close(FVal('0.000111972949762056615807290389049698277976745326988176421527743707991954079379875'))  # noqa: E501
    assert vindex1_apr.is_close(FVal('0.000111972949762056615807290389049698277976745326988176421527743707991954079379875'))  # noqa: E501


def test_combine_block_with_tx_events(eth2, database):
    """Small unit test to see the logic of the DB query to detect and modify eth2
    mev reward events works"""
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    dbevmtx = DBEvmTx(database)
    vindex1 = 45555
    vindex1_address = string_to_evm_address('0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b')
    mev_builder_address = string_to_evm_address('0x690B9A9E9aa1C9dB991C7721a92d351Db4FaC990')
    block_number = 15824493
    tx_hash = deserialize_evm_tx_hash('0x8d0969db1e536969ba2e29abf8e8945e4304d49ae14523b66cbe9be5d52df804')  # noqa: E501
    mev_reward = FVal('0.126458404824519798')
    timestampms = TimestampMS(1666693607000)

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [
            ValidatorDetails(
                validator_index=vindex1,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xadd9843b2eb53ccaf5afb52abcc0a1322308832065v6fdfb162360ca53a71ebf8775dbebd0f1f1bf6c3e823d4bf2815f7'),
            ),
        ])
        database.add_blockchain_accounts(write_cursor, [BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=vindex1_address)])  # noqa: E501

        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(1666693607),
                block_number=block_number,
                from_address=mev_builder_address,
                to_address=vindex1_address,
                value=126458404824519798,
                gas=27500,
                gas_price=9213569214,
                gas_used=0,  # irrelevant
                input_data=b'',  # irrelevant
                nonce=16239,
            )],
            relevant_address=vindex1_address,
        )

        dbevents.add_history_events(write_cursor, [
            EthBlockEvent(
                validator_index=vindex1,
                timestamp=timestampms,
                amount=FVal('0.126419309459217215'),
                fee_recipient=mev_builder_address,
                fee_recipient_tracked=True,
                block_number=block_number,
                is_mev_reward=False,
            ), EthBlockEvent(
                validator_index=vindex1,
                timestamp=timestampms,
                amount=mev_reward,
                fee_recipient=vindex1_address,
                fee_recipient_tracked=True,
                block_number=block_number,
                is_mev_reward=True,
            ), EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=timestampms,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=mev_reward,
                location_label=vindex1_address,
                notes=f'Received {mev_reward} ETH from {mev_builder_address}',
            ),
        ])

    eth2.combine_block_with_tx_events()

    with database.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                        aggregate_by_group_ids=False,
        )

    modified_event = EvmEvent(
        identifier=3,
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestampms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.MEV_REWARD,
        asset=A_ETH,
        amount=mev_reward,
        location_label=vindex1_address,
        notes=f'Received {mev_reward} ETH from {mev_builder_address} as mev reward for block {block_number} in {tx_hash!s}',  # noqa: E501
        group_identifier=EthBlockEvent.form_group_identifier(block_number),
        extra_data={'validator_index': vindex1},
    )
    assert modified_event == events[2]

    with database.conn.read_ctx() as cursor:
        hidden_ids = dbevents.get_hidden_event_ids(cursor)
        assert hidden_ids == {2}


def test_combine_block_with_tx_events_without_relay_data(eth2, database):
    """Test mev reward event combination when relay data is missing."""
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    dbevmtx = DBEvmTx(database)
    vindex = 4242
    payout_recipient = string_to_evm_address('0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b')
    fee_recipient = string_to_evm_address('0x690B9A9E9aa1C9dB991C7721a92d351Db4FaC990')
    block_number = 1337
    tx_hash = deserialize_evm_tx_hash('0x8d0969db1e536969ba2e29abf8e8945e4304d49ae14523b66cbe9be5d52df804')  # noqa: E501
    mev_reward = FVal('0.1')
    timestampms = TimestampMS(1666693607000)

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [
            ValidatorDetails(
                validator_index=vindex,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xadd9843b2eb53ccaf5afb52abcc0a1322308832065v6fdfb162360ca53a71ebf8775dbebd0f1f1bf6c3e823d4bf2815f7'),
            ),
        ])
        database.add_blockchain_accounts(write_cursor, [BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=payout_recipient)])  # noqa: E501

        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(1666693607),
                block_number=block_number,
                from_address=fee_recipient,
                to_address=payout_recipient,
                value=100000000000000000,
                gas=27500,
                gas_price=9213569214,
                gas_used=0,  # irrelevant
                input_data=b'',  # irrelevant
                nonce=16239,
            )],
            relevant_address=payout_recipient,
        )

        dbevents.add_history_events(write_cursor, [
            EthBlockEvent(
                validator_index=vindex,
                timestamp=timestampms,
                amount=mev_reward,
                fee_recipient=fee_recipient,
                fee_recipient_tracked=False,
                block_number=block_number,
                is_mev_reward=False,
            ), EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=timestampms,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=mev_reward,
                location_label=payout_recipient,
                notes=f'Received {mev_reward} ETH from {fee_recipient}',
            ),
        ])

    eth2.combine_block_with_tx_events()

    with database.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            aggregate_by_group_ids=False,
        )

    modified_event = EvmEvent(
        identifier=2,
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestampms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.MEV_REWARD,
        asset=A_ETH,
        amount=mev_reward,
        location_label=payout_recipient,
        notes=f'Received {mev_reward} ETH from {fee_recipient} as mev reward for block {block_number} in {tx_hash!s}',  # noqa: E501
        group_identifier=EthBlockEvent.form_group_identifier(block_number),
        extra_data={'validator_index': vindex},
    )
    assert modified_event == events[1]


def test_combine_block_with_tx_events_short_circuit_and_query_plan(database: DBHandler) -> None:
    """Verify early exit when eth_staking_events_info is empty and INNER JOIN plan otherwise."""
    dbeth2 = DBEth2(database)
    dbevents = DBHistoryEvents(database)
    executed_queries: list[tuple[str, tuple]] = []
    original_read_ctx = database.conn.read_ctx

    class _RecordingCursor:
        def __init__(self, inner) -> None:
            self._inner = inner

        def execute(self, sql: str, params=()):
            executed_queries.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __iter__(self):
            return iter(self._inner)

    @contextmanager
    def recording_read_ctx():
        with original_read_ctx() as cursor:
            yield _RecordingCursor(cursor)

    # With no eth_staking_events_info rows, combine_block_with_tx_events short-circuits
    # after the single existence probe without executing relay_query or fallback_query.
    with patch.object(database.conn, 'read_ctx', recording_read_ctx):
        dbeth2.combine_block_with_tx_events()

    assert len(executed_queries) == 1
    assert 'eth_staking_events_info' in executed_queries[0][0]
    assert 'LIMIT 1' in executed_queries[0][0]

    # Insert a non-MEV staking event so eth_staking_events_info is non-empty, then verify
    # both CTE queries materialize and use INNER JOIN (never LEFT-JOIN).
    with database.user_write() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[EthWithdrawalEvent(
                validator_index=101,
                timestamp=TimestampMS(1666693607000),
                amount=ONE,
                withdrawal_address=ADDR1,
                is_exit=False,
            )],
        )

    executed_queries.clear()
    with patch.object(database.conn, 'read_ctx', recording_read_ctx):
        dbeth2.combine_block_with_tx_events()

    assert len(executed_queries) == 3
    relay_sql, relay_params = executed_queries[1]
    fallback_sql, fallback_params = executed_queries[2]
    with database.conn.read_ctx() as cursor:
        relay_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {relay_sql}', relay_params)
        ]
        fallback_plan = [
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {fallback_sql}', fallback_params)
        ]

    assert any('MATERIALIZE mev_rewards' in line for line in relay_plan), relay_plan
    assert not any('LEFT-JOIN' in line for line in relay_plan), relay_plan
    assert any('MATERIALIZE block_productions' in line for line in fallback_plan), fallback_plan
    assert any('MATERIALIZE reported' in line for line in fallback_plan), fallback_plan
    assert not any('LEFT-JOIN' in line for line in fallback_plan), fallback_plan

    # Only a single-block refresh should use the flattened plan.
    executed_queries.clear()
    with patch.object(database.conn, 'read_ctx', recording_read_ctx):
        dbeth2.combine_block_with_tx_events(block_numbers=[16_000_000])

    assert len(executed_queries) == 3
    scoped_relay_sql, scoped_relay_params = executed_queries[1]
    scoped_fallback_sql, scoped_fallback_params = executed_queries[2]
    with database.conn.read_ctx() as cursor:
        scoped_relay_plan = [
            row[3] for row in cursor.execute(
                f'EXPLAIN QUERY PLAN {scoped_relay_sql}',
                scoped_relay_params,
            )
        ]
        scoped_fallback_plan = [
            row[3] for row in cursor.execute(
                f'EXPLAIN QUERY PLAN {scoped_fallback_sql}',
                scoped_fallback_params,
            )
        ]

    assert not any('MATERIALIZE mev_rewards' in line for line in scoped_relay_plan), scoped_relay_plan  # noqa: E501
    assert not any('LEFT-JOIN' in line for line in scoped_relay_plan), scoped_relay_plan
    assert not any('MATERIALIZE block_productions' in line for line in scoped_fallback_plan), scoped_fallback_plan  # noqa: E501
    assert not any('MATERIALIZE reported' in line for line in scoped_fallback_plan), scoped_fallback_plan  # noqa: E501
    assert not any('LEFT-JOIN' in line for line in scoped_fallback_plan), scoped_fallback_plan
    # Even a two-block IN list can make SQLite join all plain receives before filtering
    # the proposals. Keep the reusable lookup for batches.
    executed_queries.clear()
    with patch.object(database.conn, 'read_ctx', recording_read_ctx):
        dbeth2.combine_block_with_tx_events(block_numbers=[42, 43])

    assert len(executed_queries) == 3
    with database.conn.read_ctx() as cursor:
        batch_plans = [
            [row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {sql}', params)]
            for sql, params in executed_queries[1:]
        ]
    assert any('MATERIALIZE mev_rewards' in line for line in batch_plans[0]), batch_plans
    assert any('MATERIALIZE reported' in line for line in batch_plans[1]), batch_plans

    # Every table is reached through an index: a full SCAN of history_events or
    # evm_transactions would make a one-block re-decode cost as much as the whole history.
    for plan in (relay_plan, fallback_plan, scoped_relay_plan, scoped_fallback_plan, *batch_plans):
        assert not any(line.startswith('SCAN ') for line in plan), plan


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.freeze_time('2023-04-30 21:52:55 GMT')
def test_refresh_activated_validators_deposits(eth2, database):
    """Test that if an eth deposit event is missing the index, the redetection task works"""
    dbevents = DBHistoryEvents(database)
    dbeth2 = DBEth2(database)
    validator1 = ValidatorDetails(
        validator_index=30932,
        validator_type=ValidatorType.DISTRIBUTING,
        public_key=Eth2PubKey('0xa7d4c301a02b7dc747c0f8ff32579226588c7771e133e9b2817cc7a9a977f0004dbee4f4f7f89451a1f5f761e3bb8c81'),
    )
    validator2 = ValidatorDetails(
        validator_index=207003,
        validator_type=ValidatorType.DISTRIBUTING,
        public_key=Eth2PubKey('0x989620ffd512c08907841e28a2c472bbfad2e57c73f474814bf64bab3ae3b44436b1db7b05e4ccc1eb2c3f949a546278'),
        withdrawal_address=string_to_evm_address('0xbC87c1C4eb04a09eB26632A2cCA5FDcf2CDFb083'),
        activation_timestamp=Timestamp(1628720855),
    )
    validator3 = ValidatorDetails(
        validator_index=4523,
        validator_type=ValidatorType.DISTRIBUTING,
        public_key=Eth2PubKey('0x967c17368bcb6a90164d1af369115b3bf265b82c350fc78d9b1fa9389f2a216867ca02121f21c4be121f334ce2ac7f4f'),
        withdrawal_address=string_to_evm_address('0x8448db7E850468592Ac8a72D5C30A7953baF8235'),
        activation_timestamp=Timestamp(ETH2_GENESIS_TIMESTAMP),
        withdrawable_timestamp=Timestamp(1755241175),
        exited_timestamp=Timestamp(1755142871),
    )
    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [validator1])  # first one is active and in DB at time of deposit decoding  # noqa: E501

    starting_events = [EthDepositEvent(
        identifier=1,
        tx_ref=make_evm_tx_hash(),
        validator_index=validator1.validator_index,
        sequence_index=1,
        timestamp=TimestampMS(360000),
        amount=FVal(32),
        depositor=string_to_evm_address('0xA3E5ff1230a38243BB64Dc1423Df40B63a4CA0c3'),
    ), EthDepositEvent(
        identifier=2,
        tx_ref=make_evm_tx_hash(),
        validator_index=UNKNOWN_VALIDATOR_INDEX,  # actual value should be 207003
        sequence_index=2,
        timestamp=TimestampMS(460000),
        amount=FVal(32),
        depositor=string_to_evm_address('0xf879704602696cD6a567eA569F5D95b4dd51b5FD'),
        extra_data={'public_key': validator2.public_key},
    ), EthDepositEvent(
        identifier=3,
        tx_ref=make_evm_tx_hash(),
        validator_index=UNKNOWN_VALIDATOR_INDEX,  # actual value should be 4523
        sequence_index=3,
        timestamp=TimestampMS(660000),
        amount=FVal(32),
        depositor=string_to_evm_address('0xFCD50905214325355A57aE9df084C5dd40D5D478'),
        extra_data={'public_key': validator3.public_key},
    )]

    with database.user_write() as write_cursor:
        dbevents.add_history_events(write_cursor, starting_events)

    eth2.refresh_activated_validators_deposits()

    with database.conn.read_ctx() as cursor:
        new_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    # make sure validator indices have been detected for the deposits
    assert isinstance(new_events, list)
    assert len(starting_events) == len(new_events)
    assert starting_events[0] == new_events[0], 'first event should not have been modified'
    edited_event_2 = starting_events[1]
    edited_event_2.extra_data = None
    edited_event_2.validator_index = validator2.validator_index
    assert edited_event_2 == new_events[1]
    edited_event_3 = starting_events[2]
    edited_event_3.extra_data = None
    edited_event_3.validator_index = validator3.validator_index
    assert edited_event_3 == new_events[2]

    # finally make sure validators are also added
    with database.conn.read_ctx() as cursor:
        validators_by_index = {
            validator.validator_index: validator
            for validator in dbeth2.get_validators(cursor)
        }
        assert validators_by_index.keys() == {
            validator1.validator_index,
            validator2.validator_index,
            validator3.validator_index,
        }
        assert validators_by_index[validator2.validator_index].public_key == validator2.public_key
        assert validators_by_index[validator3.validator_index].public_key == validator3.public_key


def test_query_chunked_endpoint_with_cursor_pagination(eth2):
    """Test that beaconchain V2 cursor pagination only stops when next_cursor is empty."""
    responses = [
        BeaconChainQueryResponse(data=[{'block': '1'}], next_cursor='next-page'),
        BeaconChainQueryResponse(data=[{'block': '2'}, {'block': '3'}], next_cursor=''),
        BeaconChainQueryResponse(data=[{'block': '4'}], next_cursor=''),
    ]

    eth2.beacon_inquirer.beaconchain.validator_query_chunk_size = 100
    with patch.object(
        eth2.beacon_inquirer.beaconchain,
        '_query_with_paging',
        side_effect=responses,
    ) as query_mock:
        result = eth2.beacon_inquirer.beaconchain._query_chunked_endpoint_with_cursor_pagination(
            indices=[1, 2],
            endpoint='validators/proposal-slots',
            page_size=10,
        )
        second_result = (
            eth2.beacon_inquirer.beaconchain._query_chunked_endpoint_with_cursor_pagination(
                indices=[1, 2],
                endpoint='validators/proposal-slots',
                page_size=10,
            )
        )

        second_call_data = query_mock.call_args_list[1].kwargs['data']
        third_call_data = query_mock.call_args_list[2].kwargs['data']

    assert result == [{'block': '1'}, {'block': '2'}, {'block': '3'}]
    assert second_result == [{'block': '4'}]
    assert query_mock.call_count == 3
    assert second_call_data['cursor'] == 'next-page'
    assert third_call_data['cursor'] == ''


def _staking_progress_frames(add_message_mock) -> list[dict]:
    return [
        {key: value for key, value in call.kwargs['data'].items() if key != 'subtype'}
        for call in add_message_mock.call_args_list
        if call.kwargs['message_type'] == WSMessageType.PROGRESS_UPDATES and
        call.kwargs['data']['subtype'] == str(ProgressUpdateSubType.STAKING_EVENTS_QUERY)
    ]


BLOCK_FEE_RECIPIENT: Final = '0x690B9A9E9aa1C9dB991C7721a92d351Db4FaC990'


@pytest.mark.parametrize(('slot', 'reference', 'address', 'needs_metadata'), [
    (12000776, None, BLOCK_FEE_RECIPIENT, False),
    (12000776, {'slot': 12000776}, BLOCK_FEE_RECIPIENT, False),
    (12000776, None, None, True),
    (12000776, None, '', True),
    (12000776, None, 'invalid', True),
    (12000776, None, {}, True),
    (12000777, {'slot': 12000776}, BLOCK_FEE_RECIPIENT, True),
    (1, None, BLOCK_FEE_RECIPIENT, True),
    (999999999, None, BLOCK_FEE_RECIPIENT, True),
    (None, None, BLOCK_FEE_RECIPIENT, True),
])
def test_produced_blocks_query_rewards_once_per_new_block(
        eth2, database, slot, reference, address, needs_metadata,
):
    """Only consistent post-merge slots and valid recipients can skip block metadata."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    proposal = {'validator': {'index': 45555}, 'block': 22779700, 'slot': slot}
    with (
        patch.object(
            beaconchain,
            '_query_chunked_endpoint_with_cursor_pagination',
            return_value=[proposal, proposal],
        ),
        patch.object(beaconchain, '_query_block_data', return_value={
            'timestamp': 1750833335,
            'fee_recipient': BLOCK_FEE_RECIPIENT,
        }) as block,
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'priority_fees': {
                'amount': '21063674879423491',
                'recipient': {'address': address} if address is not None else None,
            },
            'consensus_reference': reference,
        }) as rewards,
    ):
        for _ in range(2):  # also skip the stored block on a refetch
            beaconchain.get_and_store_produced_blocks(indices=[45555], update_cache=False)

    rewards.assert_called_once_with(22779700)
    if needs_metadata:
        block.assert_called_once_with(22779700)
    else:
        block.assert_not_called()

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT timestamp, location_label, amount FROM history_events').fetchall() == [  # noqa: E501
            (1750833335000, BLOCK_FEE_RECIPIENT, '0.021063674879423491'),
        ]


@pytest.mark.parametrize('metadata', [
    {'timestamp': 1750833335, 'fee_recipient': 'bad'},
    {'timestamp': 1750833335},
    {'timestamp': 9999999999, 'fee_recipient': BLOCK_FEE_RECIPIENT},
    {'timestamp': 1, 'fee_recipient': BLOCK_FEE_RECIPIENT},
    {'timestamp': 'unknown', 'fee_recipient': BLOCK_FEE_RECIPIENT},
])
def test_produced_blocks_invalid_metadata(eth2, database, metadata):
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            {'validator': {'index': 45555}, 'block': 22779700, 'slot': 12000776},
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value={'fee_recipient': ''}),
        patch.object(beaconchain, '_query_block_data', return_value=metadata) as block,
        pytest.raises(RemoteError, match='22779700') as exc,
    ):
        beaconchain.get_and_store_produced_blocks(indices=[45555])

    block.assert_called_once_with(22779700)
    assert exc.value.cause == FailureCause.BAD_DATA
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0


@pytest.mark.parametrize('bad_block', ['unknown', True, 123.5, {}, -1, 2**63])
def test_produced_blocks_invalid_number_preserves_earlier_events(eth2, database, bad_block):
    beaconchain = eth2.beacon_inquirer.beaconchain
    proposal = {'validator': {'index': 45555}, 'block': '22779700', 'slot': 12000776}
    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            proposal, dict(proposal, block=bad_block),
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'fee_recipient': make_evm_address(),
        }) as rewards,
        pytest.raises(RemoteError, match='block number') as exc,
    ):
        beaconchain.get_and_store_produced_blocks(indices=[45555])

    assert exc.value.cause == FailureCause.BAD_DATA
    rewards.assert_called_once_with(22779700)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT is_exit_or_blocknumber FROM eth_staking_events_info',
        ).fetchall() == [(22779700,)]
        assert database.get_dynamic_cache(
            cursor, DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS, index=45555,
        ) is None


@pytest.mark.parametrize(('rewards', 'metadata'), [
    (None, None),
    ([], None),
    ({'execution_reference': {'block': 22779701}}, None),
    ({
        'execution_reference': {'block': 22779701},
        'consensus_reference': {'slot': 12000777},
    }, None),
    ({'execution_reference': {'block': 'bad'}}, None),
    ({'execution_reference': []}, None),
    ({'consensus_reference': {'slot': 12000777}}, {'block': 22779701, 'timestamp': 1750833335}),
    (
        {'priority_fees': {'recipient': {'address': BLOCK_FEE_RECIPIENT}}},
        {'timestamp': 1750833335},
    ),
    ({'mev': {'amount': '1', 'recipient': None}}, None),
    ({'mev': {'recipient': {'address': 'bad'}}}, None),
    ({'relay': []}, None),
    ({'priority_fees': {'amount': 'bad'}}, None),
])
def test_invalid_produced_block_responses(eth2, database, rewards, metadata):
    """Inconsistent or malformed block data must not be persisted or advance the cache."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    if isinstance(rewards, dict):
        rewards = {'fee_recipient': make_evm_address(), **rewards}

    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            {'validator': {'index': 45555}, 'block': 22779700, 'slot': 12000776},
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value=rewards),
        patch.object(beaconchain, '_query_block_data', return_value=metadata) as block,
        pytest.raises(RemoteError, match='22779700') as exc,
    ):
        beaconchain.get_and_store_produced_blocks(indices=[45555])

    assert exc.value.cause == FailureCause.BAD_DATA
    if metadata is None:
        block.assert_not_called()
    else:
        block.assert_called_once_with(22779700)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0
        assert database.get_dynamic_cache(
            cursor, DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS, index=45555,
        ) is None


@pytest.mark.parametrize(('fields', 'needs_metadata'), [
    ({'fee_recipient': BLOCK_FEE_RECIPIENT}, False),
    ({'priority_fees': {'recipient': {'address': BLOCK_FEE_RECIPIENT}}}, False),
    ({
        'fee_recipient': BLOCK_FEE_RECIPIENT.lower(),
        'priority_fees': {'recipient': {'address': BLOCK_FEE_RECIPIENT}},
    }, False),
    ({
        'fee_recipient': ZERO_ADDRESS,
        'priority_fees': {'recipient': {'address': BLOCK_FEE_RECIPIENT}},
    }, True),
    ({
        'fee_recipient': '',
        'priority_fees': {'recipient': {'address': ZERO_ADDRESS}},
    }, True),
    ({
        'fee_recipient': ZERO_ADDRESS,
        'priority_fees': {'recipient': {'address': ''}},
    }, True),
])
def test_produced_block_recipient_agreement(eth2, database, fields, needs_metadata):
    """Compare normalized recipients and require metadata for malformed or conflicting fields."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            {'validator': {'index': 45555}, 'block': 22779700, 'slot': 12000776},
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'execution_reference': {'block': '22779700'},
            'execution_layer_reward': '1',
            'mev': {'amount': '0', 'recipient': None},
            **fields,
        }) as rewards,
        patch.object(beaconchain, '_query_block_data', return_value={
            'block': 22779700, 'timestamp': 1750833335, 'fee_recipient': BLOCK_FEE_RECIPIENT,
        }) as block,
    ):
        for _ in range(2):
            beaconchain.get_and_store_produced_blocks(indices=[45555], update_cache=False)

    rewards.assert_called_once_with(22779700)
    assert block.call_count == int(needs_metadata)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT location_label FROM history_events').fetchall() == [
            (BLOCK_FEE_RECIPIENT,),
        ]


@pytest.mark.parametrize('slots', [
    (12000777, 12000776),
    (12000776, 12000777),
    (12000777, 12000776, 12000777),
])
def test_conflicting_proposal_slots(eth2, database, slots):
    """Resolve conflicting duplicates before storing the first proposal, regardless of order."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            {'validator': {'index': 45555}, 'block': 22779700, 'slot': slot} for slot in slots
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'fee_recipient': BLOCK_FEE_RECIPIENT,
        }) as rewards,
        patch.object(beaconchain, '_query_block_data', return_value={
            'timestamp': 1750833335,
        }) as block,
    ):
        for _ in range(2):
            beaconchain.get_and_store_produced_blocks(indices=[45555], update_cache=False)

    rewards.assert_called_once_with(22779700)
    block.assert_called_once_with(22779700)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT timestamp FROM history_events').fetchall() == [
            (1750833335000,),
        ]


@pytest.mark.parametrize(('second_slot', 'metadata_calls'), [
    (12000776, [call(22779700), call(22779701)]),
    (12000777, []),
])
def test_produced_blocks_sharing_slot(eth2, database, second_slot, metadata_calls):
    """Resolve both blocks through metadata only if they claim the same slot."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=[
            {'validator': {'index': 45555}, 'block': 22779700, 'slot': 12000776},
            {'validator': {'index': 45555}, 'block': 22779701, 'slot': second_slot},
        ]),
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'fee_recipient': BLOCK_FEE_RECIPIENT,
        }) as rewards,
        patch.object(beaconchain, '_query_block_data', side_effect=[
            {'timestamp': 1750833335}, {'timestamp': 1750833347},
        ]) as block,
    ):
        for _ in range(2):
            beaconchain.get_and_store_produced_blocks(indices=[45555], update_cache=False)

    assert rewards.call_args_list == [call(22779700), call(22779701)]
    assert block.call_args_list == metadata_calls
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT timestamp FROM history_events ORDER BY timestamp').fetchall() == [  # noqa: E501
            (1750833335000,), (1750833347000,),
        ]


@pytest.mark.parametrize('proposers', [(1, 2), (2, 1), (1, 2, 1)])
def test_conflicting_block_proposers(eth2, database, proposers):
    """Reject disputed attribution before writing either proposer, preserving earlier blocks."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    proposals = [{'validator': {'index': 1}, 'block': 22779699, 'slot': 12000775}]
    proposals.extend(
        {'validator': {'index': index}, 'block': 22779700, 'slot': 12000776}
        for index in proposers
    )
    with (
        patch.object(beaconchain, 'has_api_key', return_value=True),
        patch.object(beaconchain, '_query_chunked_endpoint_with_cursor_pagination', return_value=proposals),  # noqa: E501
        patch.object(beaconchain, '_query_block_rewards', return_value={
            'fee_recipient': BLOCK_FEE_RECIPIENT,
        }) as rewards,
        patch.object(eth2, '_get_and_store_produced_blocks_from_indexers') as fallback,
    ):
        with pytest.raises(RemoteError, match='22779700') as exc:
            beaconchain.get_and_store_produced_blocks(indices=[1, 2])
        assert exc.value.cause == FailureCause.BAD_DATA
        eth2.get_and_store_produced_blocks(indices=[1, 2])

    fallback.assert_called_once()
    assert fallback.call_args.kwargs['indices'] == [1, 2]
    rewards.assert_called_once_with(22779699)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT validator_index, is_exit_or_blocknumber FROM eth_staking_events_info',
        ).fetchall() == [(1, 22779699)]
        for index in (1, 2):
            assert database.get_dynamic_cache(
                cursor, DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS, index=index,
            ) is None


@pytest.mark.parametrize('proposals', [
    None,
    {},
    [None],
    [{'validator': None, 'block': 22779700}],
    [{'validator': {'index': []}, 'block': 22779700}],
    [{'validator': {'index': 45555}, 'block': 'unknown'}],
])
def test_invalid_proposal_triggers_indexer_fallback(eth2, proposals):
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, 'has_api_key', return_value=True),
        patch.object(beaconchain, '_query_with_paging', return_value=BeaconChainQueryResponse(
            data=proposals,
            next_cursor=None,
        )),
        patch.object(eth2, '_get_and_store_produced_blocks_from_indexers') as fallback,
    ):
        eth2.get_and_store_produced_blocks(indices=[45555], update_cache=False)

    fallback.assert_called_once()
    assert fallback.call_args.kwargs['indices'] == [45555]
    assert fallback.call_args.kwargs['update_cache'] is False


def test_block_productions_report_progress_per_validator(eth2):
    """Test that the beaconcha.in block productions query reports a validator as processed once
    all its proposals are, and one with no proposals right away."""
    beaconchain = eth2.beacon_inquirer.beaconchain
    with (
        patch.object(beaconchain, 'has_api_key', return_value=True),
        patch.object(beaconchain, '_query_with_paging', return_value=BeaconChainQueryResponse(
            data=[  # missed slots, so no block data is queried
                {'validator': {'index': 1}, 'block': None},
                {'validator': {'index': 3}, 'block': None},
                {'validator': {'index': 1}, 'block': None},
            ],
            next_cursor='',
        )),
        patch.object(eth2.msg_aggregator, 'add_message') as add_message,
    ):
        eth2.get_and_store_produced_blocks(indices=[1, 2, 3])

    assert _staking_progress_frames(add_message) == [
        {'query_type': 'block_productions', 'processed': processed, 'total': 3, 'waiting_seconds': None}  # noqa: E501
        for processed in (0, 1, 2, 3)
    ]


def test_block_productions_from_indexers_report_progress_per_validator(eth2, database):
    """Test that the indexer fallback reports validators per withdrawal address, and the
    validators it has nothing to query for right away."""
    dbeth2, now, shared_address = DBEth2(database), ts_now(), make_evm_address()
    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [ValidatorDetails(
            validator_index=index,
            public_key=Eth2PubKey(f'0x{index:096x}'),
            validator_type=ValidatorType.DISTRIBUTING,
            withdrawal_address=address,
            activation_timestamp=activation_ts,
        ) for index, address, activation_ts in (
            (1, make_evm_address(), Timestamp(now - DAY_IN_SECONDS)),
            (2, shared_address, Timestamp(now - DAY_IN_SECONDS)),
            (3, shared_address, Timestamp(now - DAY_IN_SECONDS)),
            (4, make_evm_address(), None),  # not activated, so nothing to query
        )])

    with (
        patch.object(eth2.beacon_inquirer.beaconchain, 'has_api_key', return_value=False),
        patch.object(eth2.ethereum, 'maybe_timestamp_to_block_range', side_effect=lambda period: period),  # noqa: E501
        patch.object(eth2, '_fetch_validated_blocks_from_external_sources', return_value=[]),
        patch.object(eth2.msg_aggregator, 'add_message') as add_message,
    ):
        eth2.get_and_store_produced_blocks(indices=[1, 2, 3, 4])

    assert [frame['processed'] for frame in _staking_progress_frames(add_message)] == [0, 1, 2, 4]


@pytest.mark.parametrize('lagging', [False, True])
def test_incremental_withdrawals_fallback(
        eth2: Eth2,
        database: DBHandler,
        lagging: bool,
) -> None:
    """A fallback with an older head cannot certify the requested interval as complete."""
    with database.user_write() as write_cursor:
        DBEth2(database).add_or_update_validators(write_cursor, [ValidatorDetails(
            validator_index=1,
            public_key=Eth2PubKey(f'0x{1:096x}'),
            validator_type=ValidatorType.DISTRIBUTING,
            withdrawal_address=(address := make_evm_address()),
        )])
        database.set_dynamic_cache(
            write_cursor, DBCacheDynamic.WITHDRAWALS_IDX, 10, address=address,
        )
        database.set_dynamic_cache(
            write_cursor, DBCacheDynamic.WITHDRAWALS_TS,
            (previous := Timestamp(1_704_067_200)), address=address,
        )

    with (
        patch.object(eth2.ethereum, 'maybe_timestamp_to_block_range', side_effect=lambda period: period),  # noqa: E501
        patch.object(eth2.ethereum.etherscan, 'get_withdrawals', side_effect=RemoteError(
            'offline', cause=FailureCause.NETWORK,
        )),
        patch.object(eth2.ethereum.blockscout, '_query_v2', return_value={
            'items': [{
                'index': 9 if lagging else 11,
                'validator_index': '1',
                'timestamp': '2023-12-25T00:00:00Z' if lagging else '2024-01-08T00:00:00Z',
                'amount': str(10**17),
            }],
            'next_page_params': None,
        }) as fallback,
        patch.object(eth2.beacon_inquirer, 'get_validator_data', return_value=[]),
    ):
        eth2.query_single_address_withdrawals(
            address=address,
            to_ts=(end := Timestamp(previous + 8 * DAY_IN_SECONDS)),
        )
        fallback.assert_called_once()

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor, DBCacheDynamic.WITHDRAWALS_TS, address=address,
        ) == (previous if lagging else end)
        assert database.get_dynamic_cache(
            cursor, DBCacheDynamic.WITHDRAWALS_IDX, address=address,
        ) == (10 if lagging else 11)
        assert list(cursor.execute('SELECT amount FROM history_events')) == (
            [] if lagging else [('0.1',)]
        )


def test_withdrawals_report_progress_per_address(eth2):
    with (
        patch.object(eth2, 'query_single_address_withdrawals'),
        patch.object(eth2, 'detect_exited_validators'),
        patch.object(eth2.msg_aggregator, 'add_message') as add_message,
    ):
        eth2.query_services_for_validator_withdrawals(
            addresses=[make_evm_address(), make_evm_address()],
            to_ts=ts_now(),
        )

    assert _staking_progress_frames(add_message) == [
        {'query_type': 'eth_withdrawals', 'processed': processed, 'total': 2, 'waiting_seconds': None}  # noqa: E501
        for processed in (0, 1, 2)
    ]


@pytest.mark.freeze_time('2026-11-25 07:00:00 GMT')
def test_produced_blocks_query_only_since_last_query(eth2, database):
    """Test that the beaconcha.in produced blocks query asks only for proposals since the last
    query of already queried validators, and the whole history for the rest and for refetches.
    Previously every query walked the whole history of every validator, which with a rate
    limited key took minutes on each staking page visit."""
    beaconchain, now = eth2.beacon_inquirer.beaconchain, ts_now()
    with database.user_write() as write_cursor:
        for index, last_query_ts in ((1, now - 3 * HOUR_IN_SECONDS), (2, now - 2 * HOUR_IN_SECONDS)):  # noqa: E501
            database.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
                value=last_query_ts,
                index=index,
            )

    beaconchain.validator_query_chunk_size = 100
    with patch.object(
        beaconchain,
        '_query_with_paging',
        return_value=BeaconChainQueryResponse(data=[], next_cursor=''),
    ) as query_mock:
        beaconchain.get_and_store_produced_blocks(indices=[1, 2, 3])
        assert [call.kwargs['data'] for call in query_mock.call_args_list] == [{
            'validator': {'validator_identifiers': [3]},
            'cursor': '',
            'page_size': 10,
        }, {
            'validator': {'validator_identifiers': [1, 2]},
            'cursor': '',
            'page_size': 10,
            'range': {'timestamp': {'start': now - 4 * HOUR_IN_SECONDS, 'end': now}},
        }]

        query_mock.reset_mock()  # a refetch does not update the cache and needs everything
        beaconchain.get_and_store_produced_blocks(indices=[1, 2, 3], update_cache=False)
        assert [call.kwargs['data'] for call in query_mock.call_args_list] == [{
            'validator': {'validator_identifiers': [1, 2, 3]},
            'cursor': '',
            'page_size': 10,
        }]

        query_mock.reset_mock()  # a last query after now, e.g. the clock moved back, must not make start > end  # noqa: E501
        with database.user_write() as write_cursor:
            database.set_dynamic_cache(
                write_cursor=write_cursor,
                name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
                value=now + 2 * HOUR_IN_SECONDS,
                index=1,
            )
        beaconchain.get_and_store_produced_blocks(indices=[1])
        assert query_mock.call_args.kwargs['data']['range'] == {'timestamp': {'start': now, 'end': now}}  # noqa: E501

    with database.conn.read_ctx() as cursor:
        assert [database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_PRODUCED_BLOCKS_QUERY_TS,
            index=index,
        ) for index in (1, 2, 3)] == [now, now, now]


def test_get_active_validator_indices(database):
    active_index, exited_index, noevents_index, consolidated_index = 1, 575645, 4242, 999
    dbeth2 = DBEth2(database)
    dbevents = DBHistoryEvents(database)
    user_address = string_to_evm_address('0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b')

    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [
            ValidatorDetails(
                validator_index=active_index,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xa1d1ad0714035353258038e964ae9675dc0252ee22cea896825c01458e1807bfad2f9969338798548d9858a571f7425c'),
            ), ValidatorDetails(
                validator_index=exited_index,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0x800041b1eff8af7a583caa402426ffe8e5da001615f5ce00ba30ea8e3e627491e0aa7f8c0417071d5c1c7eb908962d8e'),
                withdrawable_timestamp=Timestamp(1699801559),
                exited_timestamp=Timestamp(1699976207000),
            ), ValidatorDetails(
                validator_index=noevents_index,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xb02c42a2cda10f06441597ba87e87a47c187cd70e2b415bef8dc890669efe223f551a2c91c3d63a5779857d3073bf288'),
            ), ValidatorDetails(
                validator_index=consolidated_index,
                validator_type=ValidatorType.DISTRIBUTING,
                public_key=Eth2PubKey('0xa7d4c301a02b7dc747c0f8ff32579226588c7771e133e9b2817cc7a9a977f0004dbee4f4f7f89451a1f5f761e3bb8c81'),
            ),
        ])

        # Add consolidation event to make consolidated_index consolidated
        dbevents.add_history_events(write_cursor, [EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=1,
            timestamp=TimestampMS(1699801559000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.CONSOLIDATE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            counterparty=CPT_ETH2,
            address=CONSOLIDATION_REQUEST_CONTRACT,
            extra_data={
                'source_validator_index': consolidated_index,
                'target_validator_index': active_index,
            },
        )])

    with database.conn.read_ctx() as cursor:
        # Consolidated validator should be excluded from active indices
        assert dbeth2.get_active_validator_indices(cursor) == {active_index, noevents_index}


@pytest.mark.parametrize('ethereum_accounts', [['0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b']])
def test_clean_cache_on_account_removal(
        ethereum_accounts: list[ChecksumEvmAddress],
        database: DBHandler,
) -> None:
    """Test that last withdrawal query timestamps are removed from the cache when """
    with database.conn.write_ctx() as write_cursor:
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.WITHDRAWALS_TS,
            address=ethereum_accounts[0],
            value=Timestamp(1739807677),
        )
        database.remove_single_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            accounts=ethereum_accounts,
        )
        assert database.get_dynamic_cache(
            cursor=write_cursor,
            name=DBCacheDynamic.WITHDRAWALS_TS,
            address=ethereum_accounts[0],
        ) is None


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('eth2_mock_data', [{
    'validator': [{'data_can_be_anything_here': 'with length of list being 1 (validator)'}],

}])
def test_staking_performance_division_by_zero_protection(eth2, ethereum_accounts) -> None:
    """Test that division by zero is prevented when time_weighted_avg is zero in APR calculation"""
    dbevents, dbeth2 = DBHistoryEvents(eth2.database), DBEth2(eth2.database)
    with eth2.database.conn.write_ctx() as write_cursor:
        dbeth2.add_or_update_validators(
            write_cursor=write_cursor,
            validators=[(validator := ValidatorDetailsWithStatus(
                activation_timestamp=Timestamp(ETH2_GENESIS_TIMESTAMP),
                validator_index=(v_index := 999999),
                public_key=Eth2PubKey('0xb912072ccf65435991175736cd73bcb4b2852a993f7d00c4bf3abab5fcfacbd72b37114320a60d9894eaced1ddee1cae'),
                withdrawal_address=ethereum_accounts[0],
                status=ValidatorStatus.ACTIVE,
                validator_type=ValidatorType.DISTRIBUTING,
            ))],
        )

    with eth2.database.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[EthWithdrawalEvent(
                identifier=1,
                validator_index=v_index,
                timestamp=TimestampMS(1631379127000),
                amount=ONE,
                withdrawal_address=ethereum_accounts[0],
                is_exit=False,
            )],
        )

    with (
        patch('rotkehlchen.chain.ethereum.modules.eth2.beacon.BeaconInquirer.get_validator_data', return_value=[validator]),  # noqa: E501
        patch('rotkehlchen.chain.ethereum.modules.eth2.eth2.Eth2._time_weighted_balance_sum', return_value=ZERO),  # noqa: E501
    ):
        result = eth2.get_performance(
            from_ts=Timestamp(1631378127),
            to_ts=Timestamp(1631379927),
            limit=100,
            offset=0,
            validator_indices=[v_index],
            ignore_cache=True,
        )
        validator_apr = result['validators'][v_index]
        assert FVal(validator_apr['sum']) == ONE
        assert FVal(validator_apr['withdrawals']) == ONE
        assert FVal(validator_apr['apr']) == ZERO


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_accumulating_validator_exit_pnl_with_multiple_deposits(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that exit PnL calculation for accumulating validators with multiple deposits is correct.
    Regression test for https://github.com/rotki/rotki/issues/11146

    It reproduces the issue where an accumulating validator (0x02 type) with:
    - Initial 32 ETH deposit
    - Multiple additional 8 ETH deposits (total 64 ETH deposited)
    - Accumulated consensus rewards through skimming withdrawals
    - Exits with a balance higher than deposits

    The issue was that the exit PnL incorrectly counted the entire difference between
    exit amount and deposits as profit, even though consensus rewards were already
    accounted for in withdrawals.
    """  # noqa: E501
    validator = ValidatorDetails(
        validator_index=123456,
        validator_type=ValidatorType.ACCUMULATING,
        public_key=Eth2PubKey('0xb016e31f633a21fbe42a015152399361184f1e2c0803d89823c224994af74a561c4ad8cfc94b18781d589d03e952cd5b'),
    )
    assert validator.validator_index is not None
    events = [EthDepositEvent(  # First deposit
            tx_ref=make_evm_tx_hash(),
            validator_index=validator.validator_index,
            sequence_index=0,
            timestamp=(start_ts := TimestampMS(1700000000000)),
            amount=MIN_EFFECTIVE_BALANCE,
            depositor=(user_address := ethereum_accounts[0]),
        ), *[  # Additional deposits of 8 ETH
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=validator.validator_index,
                sequence_index=i + 1,
                timestamp=TimestampMS(start_ts + (i + 1) * HOUR_IN_MILLISECONDS),
                amount=FVal('8'),
                depositor=user_address,
            )
            for i in range(4)
        ], EthWithdrawalEvent(  # first skimming withdrawal
            validator_index=validator.validator_index,
            timestamp=TimestampMS(start_ts + 24 * HOUR_IN_MILLISECONDS),
            amount=FVal('1'),
            withdrawal_address=user_address,
            is_exit=False,
        ), EthWithdrawalEvent(  # second skimming withdrawal
            validator_index=validator.validator_index,
            timestamp=TimestampMS(start_ts + 48 * HOUR_IN_MILLISECONDS),
            amount=FVal('1'),
            withdrawal_address=user_address,
            is_exit=False,
        ), EthWithdrawalEvent(  # exit withdrawal
            validator_index=validator.validator_index,
            timestamp=TimestampMS(start_ts + 72 * HOUR_IN_MILLISECONDS),
            amount=FVal('66'),
            withdrawal_address=user_address,
            is_exit=True,
        ),
    ]

    with database.user_write() as write_cursor:
        DBEth2(database).add_or_update_validators(write_cursor, [validator])
        DBHistoryEvents(database).add_history_events(write_cursor, events)

    with (
        patch('rotkehlchen.chain.ethereum.modules.eth2.beacon.BeaconInquirer.get_validator_data', return_value=[validator]),  # noqa: E501
        patch('rotkehlchen.chain.ethereum.modules.eth2.eth2.Eth2._check_eth_staking_limit'),
    ):
        performance = eth2.get_performance(
            from_ts=ts_ms_to_sec(start_ts),
            to_ts=ts_ms_to_sec(TimestampMS(start_ts + 100 * HOUR_IN_MILLISECONDS)),
            limit=10,
            offset=0,
            ignore_cache=True,
        )

    validator_performance = performance['validators'][validator.validator_index]
    # The validator earned 2 ETH in consensus rewards through skimming withdrawals.
    # When it exits with 66 ETH (64 deposited + 2 rewards), the exit PnL should be 0
    # since the 2 ETH profit was already accounted for in withdrawals.
    assert validator_performance['withdrawals'] == FVal('2')
    # Exit PnL should be 0 (or absent) to avoid double-counting the rewards
    assert validator_performance.get('exits', ZERO) == ZERO
    # Total sum should equal just the consensus rewards (2 ETH)
    assert validator_performance['sum'] == FVal('2')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('network_mocking', [False])
@pytest.mark.parametrize('ethereum_accounts', [['0xa966b01E2136953DF4F4914CfA9D37724E99a187']])
def test_validator_details_update(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
):
    """Test that validator details are properly updated."""
    dbeth2 = DBEth2(database)
    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, [ValidatorDetails(
            validator_index=(v_index := 765881),
            validator_type=ValidatorType.DISTRIBUTING,  # Will be updated to accumulating
            public_key=(pub_key := Eth2PubKey('0x8f4bbc39e8319c17050fd94bb609bc21b5f45d2208de5ecf73fc5f38cccfdd434aefb13ed77dea5c1745fa76b627a8af')),  # noqa: E501
        )])

    assert eth2.get_validators(
        ignore_cache=True,
        addresses=[withdrawal_address := ethereum_accounts[0]],
        validator_indices={v_index},
    ) == [ValidatorDetailsWithStatus(
        validator_index=v_index,
        validator_type=ValidatorType.ACCUMULATING,
        public_key=pub_key,
        withdrawal_address=withdrawal_address,
        activation_timestamp=Timestamp(1690165463),
        status=ValidatorStatus.ACTIVE,
    )]


def test_consolidated_validator_pending_withdrawal_outstanding_rewards(
        eth2: Eth2,
        database: DBHandler,
        rotki_premium_object: Premium,
) -> None:
    """Test that consolidated validators with pending withdrawals don't show negative outstanding rewards"""  # noqa: E501
    eth2.premium = rotki_premium_object
    with database.user_write() as write_cursor:
        DBEth2(database).add_or_update_validators(write_cursor, [ValidatorDetails(
            validator_index=(validator_index := 999999),
            validator_type=ValidatorType.DISTRIBUTING,  # consolidated/exited validator
            public_key=(pub_key := Eth2PubKey('0xb912072ccf65435991175736cd73bcb4b2852a993f7d00c4bf3abab5fcfacbd72b37114320a60d9894eaced1ddee1cae')),  # noqa: E501
        )])

    with (
        patch('rotkehlchen.chain.ethereum.modules.eth2.beacon.BeaconInquirer.get_balances', return_value={pub_key: Balance(amount=(small_balance := FVal('0.5')), value=small_balance)}),  # mock a small balance (pending withdrawal) that's less than MIN_EFFECTIVE_BALANCE  # noqa: E501
        patch('rotkehlchen.chain.ethereum.modules.eth2.eth2.DBEth2.group_validators_by_type', return_value=(set(), set())),  # no accumulating validators  # noqa: E501
    ):
        result = eth2.get_performance(
            from_ts=Timestamp(0),
            to_ts=ts_now(),
            limit=10,
            offset=0,
            ignore_cache=True,
        )
        assert result['validators'][validator_index]['outstanding_consensus_pnl'] == small_balance
        assert result['sums']['outstanding_consensus_pnl'] == small_balance


def test_detect_and_refresh_validators_only_processes_addresses_with_deposits(eth2: Eth2):
    """Test that detect_and_refresh_validators only processes addresses that have deposit events"""
    with eth2.database.user_write() as cursor:
        DBHistoryEvents(eth2.database).add_history_event(
            write_cursor=cursor,
            event=make_eth2_deposit_event(
                pubkey=Eth2PubKey('0xa685b19738ac8d7ee301f434f77fdbca50f7a2b8d287f4ab6f75cae251aa821576262b79ae9d58d9b458ba748968dfda'),
                depositor=(addr_with_deposit := make_evm_address()),
            ),
        )

    addresses_queried = []

    def mock_get_eth1_address_validators(address):
        addresses_queried.append(address)
        return []

    with (
        patch.object(eth2.beacon_inquirer, 'get_eth1_address_validators', side_effect=mock_get_eth1_address_validators),  # noqa: E501
        patch.object(eth2.beacon_inquirer, 'get_validator_data', return_value=[]),
    ):
        eth2.detect_and_refresh_validators([addr_with_deposit, make_evm_address()])

    assert addresses_queried == []


def test_detect_and_refresh_validators_skips_exited_validators(eth2: Eth2) -> None:
    """Test that detect_and_refresh_validators doesn't refresh validators marked exited."""
    with eth2.database.user_write() as write_cursor:
        DBEth2(eth2.database).add_or_update_validators(write_cursor, [
            ValidatorDetails(
                validator_index=(active_index := 42),
                validator_type=ValidatorType.ACCUMULATING,
                public_key=Eth2PubKey('0xa685b19738ac8d7ee301f434f77fdbca50f7a2b8d287f4ab6f75cae251aa821576262b79ae9d58d9b458ba748968dfda'),
            ), ValidatorDetails(
                validator_index=43,
                validator_type=ValidatorType.ACCUMULATING,
                public_key=Eth2PubKey('0xb685b19738ac8d7ee301f434f77fdbca50f7a2b8d287f4ab6f75cae251aa821576262b79ae9d58d9b458ba748968dfda'),
                exited_timestamp=Timestamp(1700000000),
            ),
        ])

    queried_indices = []

    def mock_get_validator_data(indices_or_pubkeys):
        queried_indices.extend(indices_or_pubkeys)
        return []

    with patch.object(eth2.beacon_inquirer, 'get_validator_data', side_effect=mock_get_validator_data):  # noqa: E501
        eth2.detect_and_refresh_validators([])

    assert queried_indices == [active_index]


def test_beacon_node_bad_version_response_raises_remote_error():
    """An unexpected response shape from the beacon node's version endpoint
    must raise RemoteError (which callers handle by degrading gracefully)
    instead of an unhandled TypeError that crashes user login"""
    for bad_response in ([], 'lighthouse', None):
        with (
            patch.object(BeaconNode, 'query', return_value=bad_response),
            pytest.raises(RemoteError),
        ):
            BeaconNode(rpc_endpoint='http://localhost:6969')


@pytest.mark.parametrize(('user_timeout', 'expected_timeout'), [
    ((2, 1), (2, 1)),
    ((30, 30), (5, 5)),
])
def test_beacon_node_handshake_respects_user_timeouts(
        user_timeout: tuple[int, int],
        expected_timeout: tuple[int, int],
) -> None:
    with (
        patch(
            'rotkehlchen.chain.ethereum.modules.eth2.beacon.CachedSettings.get_timeout_tuple',
            return_value=user_timeout,
        ),
        patch.object(BeaconNode, 'query', return_value={'version': 'test'}) as query,
    ):
        BeaconNode(rpc_endpoint='http://localhost:6969')

    assert query.call_args.kwargs['timeout'] == expected_timeout


def test_beacon_node_handshake_is_a_single_bounded_attempt() -> None:
    """A server that accepts but never responds gets one read attempt with a short timeout."""
    attempts = 0
    real_getaddrinfo = socket.getaddrinfo

    def counting_getaddrinfo(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        return real_getaddrinfo(*args, **kwargs)

    # a server that accepts connections and never answers, so the request can only end
    # through its own timeout and not because the endpoint refused the connection
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    held_connections: list[socket.socket] = []

    def accept_and_stay_silent() -> None:
        while True:
            try:
                held_connections.append(listener.accept()[0])  # keep it open, send nothing
            except OSError:
                return

    threading.Thread(target=accept_and_stay_silent, daemon=True).start()
    start = monotonic()
    try:
        with (
            patch('socket.getaddrinfo', side_effect=counting_getaddrinfo),
            patch('rotkehlchen.chain.ethereum.modules.eth2.beacon.BEACON_NODE_PROBE_TIMEOUT', 1),
            pytest.raises(RemoteError),
        ):
            BeaconNode(rpc_endpoint=f'http://127.0.0.1:{port}')
    finally:
        listener.close()
        for connection in held_connections:
            connection.close()

    elapsed = monotonic() - start
    assert attempts == 1, 'the handshake must not retry'
    assert elapsed < 5, f'the handshake took {elapsed:.1f}s so it did not use the probe timeout'


@pytest.mark.parametrize('ethereum_accounts', [['0x0fdAe061cAE1Ad4Af83b27A96ba5496ca992139b']])
@pytest.mark.parametrize('eth2_mock_data', [{
    'validator': [
        {'data_can_be_anything_here': 'with length of list being 2 (validators)'},
        {'thatswhy': 'wehavetwo. Normally these should have been validator data response'},
    ],
}])
def test_validator_performance_ignores_untracked_withdrawal_address(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Withdrawals to an address we don't track are not ours, so they must not show up as
    validator pnl. Tracking the address afterwards has to invalidate the caches built on
    top of them so the pnl appears."""
    dbeth2, dbevents = DBEth2(database), DBHistoryEvents(database)
    untracked_address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    with database.user_write() as write_cursor:
        dbeth2.add_or_update_validators(write_cursor, validators=[ValidatorDetails(
            validator_index=(v_tracked := 45555),
            validator_type=ValidatorType.DISTRIBUTING,
            public_key=Eth2PubKey('0xadd9843b2eb53ccaf5afb52abcc0a13223088320656fdfb162360ca53a71ebf8775dbebd0f1f1bf6c3e823d4bf2815f7'),
            withdrawal_address=ethereum_accounts[0],
        ), ValidatorDetails(
            validator_index=(v_untracked := 114543),
            validator_type=ValidatorType.DISTRIBUTING,
            public_key=Eth2PubKey('0xa41a0224e73270cee8e06a9984aa2cd902a20e66c8bb528caae602a7caf76c417d0bdf2ab3b6e50a579fa7d98c6d240c'),
            withdrawal_address=untracked_address,
        )])
        dbevents.add_history_events(write_cursor, [EthWithdrawalEvent(
            validator_index=v_tracked,
            timestamp=(timestampms := TimestampMS(1666693607000)),
            amount=(withdrawal_tracked := FVal('5')),
            withdrawal_address=ethereum_accounts[0],
            is_exit=False,
        ), EthWithdrawalEvent(
            validator_index=v_untracked,
            timestamp=TimestampMS(timestampms + (HOUR_IN_SECONDS * 1000)),
            amount=(withdrawal_untracked := FVal('7')),
            withdrawal_address=untracked_address,
            is_exit=False,
        )])

    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=10, offset=0, ignore_cache=False)  # noqa: E501
    assert performance['sums']['withdrawals'] == withdrawal_tracked
    assert performance['validators'][v_tracked]['withdrawals'] == withdrawal_tracked
    assert v_untracked not in performance['validators']

    with database.user_write() as write_cursor:  # now track the withdrawal address
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=untracked_address,
            )],
        )
    with patch.object(eth2, 'detect_and_refresh_validators'):  # avoid the remote query
        eth2.on_account_addition(untracked_address)  # drops the in-memory performance cache
    # and this is what the chains aggregator does on any ethereum account modification
    DBEth2(database).invalidate_withdrawals_derived_data(untracked_address)

    performance = eth2.get_performance(from_ts=Timestamp(0), to_ts=Timestamp(1706866836), limit=10, offset=0, ignore_cache=False)  # noqa: E501
    assert performance['sums']['withdrawals'] == withdrawal_tracked + withdrawal_untracked
    assert performance['validators'][v_untracked]['withdrawals'] == withdrawal_untracked


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_accumulating_validator_pnl_ignores_untracked_withdrawal_address(
        eth2: Eth2,
        database: DBHandler,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """For accumulating validators the withdrawal events are still needed to reconstruct the
    balance over time, so they are processed but must contribute no pnl while the withdrawal
    address is untracked. Tracking it has to drop the cached pnl and give the same numbers as
    if it had been tracked all along."""
    untracked_address = string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65')
    validator = ValidatorDetails(
        validator_index=(v_index := 123456),
        validator_type=ValidatorType.ACCUMULATING,
        public_key=Eth2PubKey('0xb016e31f633a21fbe42a015152399361184f1e2c0803d89823c224994af74a561c4ad8cfc94b18781d589d03e952cd5b'),
        withdrawal_address=untracked_address,
    )
    events = [EthDepositEvent(
        tx_ref=make_evm_tx_hash(),
        validator_index=v_index,
        sequence_index=0,
        timestamp=(start_ts := TimestampMS(1700000000000)),
        amount=MIN_EFFECTIVE_BALANCE,
        depositor=ethereum_accounts[0],
    ), EthWithdrawalEvent(  # skimming withdrawal
        validator_index=v_index,
        timestamp=TimestampMS(start_ts + 24 * HOUR_IN_MILLISECONDS),
        amount=FVal('2'),
        withdrawal_address=untracked_address,
        is_exit=False,
    ), EthWithdrawalEvent(  # exit withdrawal
        validator_index=v_index,
        timestamp=TimestampMS(start_ts + 72 * HOUR_IN_MILLISECONDS),
        amount=FVal('34'),
        withdrawal_address=untracked_address,
        is_exit=True,
    )]
    with database.user_write() as write_cursor:
        DBEth2(database).add_or_update_validators(write_cursor, [validator])
        DBHistoryEvents(database).add_history_events(write_cursor, events)

    def query_performance() -> dict:
        with (
            patch('rotkehlchen.chain.ethereum.modules.eth2.beacon.BeaconInquirer.get_validator_data', return_value=[validator]),  # noqa: E501
            patch('rotkehlchen.chain.ethereum.modules.eth2.eth2.Eth2._check_eth_staking_limit'),
        ):
            return eth2.get_performance(
                from_ts=ts_ms_to_sec(start_ts),
                to_ts=ts_ms_to_sec(TimestampMS(start_ts + 100 * HOUR_IN_MILLISECONDS)),
                limit=10,
                offset=0,
                ignore_cache=True,
            )

    assert v_index not in query_performance()['validators']  # nothing is ours yet

    with database.user_write() as write_cursor:  # now track the withdrawal address
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=untracked_address,
            )],
        )
    with patch.object(eth2, 'detect_and_refresh_validators'):  # avoid the remote query
        eth2.on_account_addition(untracked_address)  # drops the in-memory performance cache
    # and this is what the chains aggregator does on any ethereum account modification
    DBEth2(database).invalidate_withdrawals_derived_data(untracked_address)

    validator_performance = query_performance()['validators'][v_index]
    assert validator_performance['withdrawals'] == FVal('2')  # the skimming withdrawal
    # the exit adds nothing on top, its 2 ETH of profit is already in the withdrawals. This
    # only comes out right if the balance over time was reconstructed from the withdrawals
    # that were skipped for pnl above.
    assert validator_performance.get('exits', ZERO) == ZERO
    assert validator_performance['sum'] == FVal('2')


@pytest.mark.parametrize('ethereum_modules', [[]])  # eth2 module deactivated
@pytest.mark.parametrize('ethereum_accounts', [[]])
def test_withdrawals_derived_data_invalidated_without_eth2_module(
        blockchain: ChainsAggregator,
        database: DBHandler,
) -> None:
    """Tracking an eth account flips whether its validator withdrawals count as ours, so the
    data derived from them has to be dropped. That has to happen even while the eth2 module
    is deactivated, since the derived data is queried independently of the module and nothing
    revisits it when the module is activated again."""
    assert blockchain.get_module('eth2') is None
    with database.user_write() as write_cursor:
        DBEth2(database).add_or_update_validators(write_cursor, validators=[ValidatorDetails(
            validator_index=(v_index := 114543),
            validator_type=ValidatorType.ACCUMULATING,
            public_key=Eth2PubKey('0xa41a0224e73270cee8e06a9984aa2cd902a20e66c8bb528caae602a7caf76c417d0bdf2ab3b6e50a579fa7d98c6d240c'),
            withdrawal_address=(address := make_evm_address()),
        )])
        DBHistoryEvents(database).add_history_events(write_cursor, [EthWithdrawalEvent(
            validator_index=v_index,
            timestamp=(timestamp := TimestampMS(1666693607000)),
            amount=FVal('5'),
            withdrawal_address=address,
            is_exit=False,
        )])
        write_cursor.execute(  # the pnl/balance data derived from that withdrawal
            'INSERT INTO eth_validators_data_cache(validator_index, timestamp, balance, '
            'withdrawals_pnl, exit_pnl) VALUES(?, ?, ?, ?, ?)',
            (v_index, timestamp, '32', '5', '0'),
        )
        write_cursor.execute(  # and pretend the historical balances are up to date
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )

    with (
        patch.dict(os.environ, {ROTKI_ACCOUNTING_UPDATE: 'True'}),  # so the stale marking runs
        patch.object(blockchain.ethereum.node_inquirer.proxies_inquirer, 'query_address_for_proxies'),  # noqa: E501
        database.user_write() as write_cursor,
    ):
        blockchain.modify_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.ETHEREUM,
            accounts=[address],
            append_or_remove='append',
        )

    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM eth_validators_data_cache').fetchone()[0] == 0
        assert int(cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        ).fetchone()[0]) == timestamp
