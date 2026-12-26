from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.extrafi.constants import DEPOSITED, REDEEM
from rotkehlchen.chain.evm.decoding.extrafi.decoder import (
    CPT_EXTRAFI,
    EXTRAFI_FARMING_CONTRACT,
    EXTRAFI_POOL_CONTRACT,
    EXTRAFI_STAKING_CONTRACT,
    VOTE_ESCROW,
)
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.optimism.modules.extrafi.constants import EXTRAFI_COMMUNITY_FUND
from rotkehlchen.chain.optimism.modules.extrafi.decoder import ExtrafiDecoder
from rotkehlchen.constants.assets import A_ETH, A_OP, A_WETH_OPT
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BASE,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import ChainID, TimestampMS, deserialize_evm_tx_hash
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.base.node_inquirer import BaseInquirer
    from rotkehlchen.chain.optimism.decoding.decoder import OptimismTransactionDecoder
    from rotkehlchen.chain.optimism.node_inquirer import OptimismInquirer
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x4ba257EC214BA1e6a3b4E46Bd7C4654b9E81CED3']])
def test_extrafi_deposit_and_stake(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x81a87d2f8a9752ac4889ec92d6ec553417e3b4cc709a240718cf423f362e89b1')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1724325113000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000000295568286412'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=13,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:10/erc20:0x9560e827aF36c94D2Ac33a39bCE1Fe78631088Db'),
            amount=FVal('10180971820322352348298.271714677763401611'),
            location_label=optimism_accounts[0],
            address=EXTRAFI_POOL_CONTRACT,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=14,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x9560e827aF36c94D2Ac33a39bCE1Fe78631088Db'),
            amount=FVal(deposited_amount := '3259.807132247307892938'),
            location_label=optimism_accounts[0],
            notes=f'Deposit {deposited_amount} VELO into Extrafi lend',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0xC89Bddb6E5aada6Ef9e15eeA77E9C5e0dB9dAe5D'),
            extra_data={'reserve_index': 35},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x92c90a4eA6F205dEe545ac348bBF005C4a019c78']])
def test_extrafi_unstake_and_withdraw(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x6acaea14d49f1e27902064251b1656067ed2518f831ae2d75ca6806bb7a21892')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1724414161000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00000029164013947'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=19,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85'),
            amount=FVal(deposited_amount := '28996.716869'),
            location_label=optimism_accounts[0],
            notes=f'Withdraw {deposited_amount} USDC from Extrafi lend',
            address=string_to_evm_address('0x85B16A35d310Db338D7bA35b85F83ea44182A396'),
            counterparty=CPT_EXTRAFI,
            extra_data={'reserve_index': 70},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x7C16C022048b25142482CF06AC98064527395290']])
def test_extrafi_claim_from_pool(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x0c14b9d8d9a7dbe9243a29f4ec4d32852456163f80f46de7119c2c9fd8737a0b')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717599275000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000012215355410845'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=18,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:10/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=FVal(claimed_extra := '42.0693742435086256'),
            location_label=optimism_accounts[0],
            notes=f'Claim {claimed_extra} EXTRA from Extrafi',
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_STAKING_CONTRACT,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=20,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_OP,
            amount=FVal(claimed_op := '0.162673580112061904'),
            location_label=optimism_accounts[0],
            notes=f'Claim {claimed_op} OP from Extrafi',
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_STAKING_CONTRACT,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0xfE9182CD69F9fEb2A22C8bB88D03dCBBDfF77f11']])
def test_extrafi_lock_token(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x10cc6bb6d749e4c42c4d961de69bcd0d3885fe74ecc627e9069b41d000344fa7')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1724678695000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000002162513212219'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=12,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:10/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=ZERO,
            location_label=optimism_accounts[0],
            address=VOTE_ESCROW,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=13,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=FVal(locked_amount := '10077.656075837376207314'),
            location_label=optimism_accounts[0],
            notes=f'Lock {locked_amount} EXTRA until 21/08/2025 00:00:00',
            counterparty=CPT_EXTRAFI,
            address=VOTE_ESCROW,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x4003eeb8e27D300c8420ecDeDfB96C4dE7a46E7E']])
def test_extrafi_repay(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0xc1b3c8ac33f3b5d27e48377e59a6a6c384ee425f86c7ac86cec4b903e38c9bca')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1722746575000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000001297692870133'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_ETH,
            amount=FVal(repaid_amount := '0.001369169723826962'),
            location_label=optimism_accounts[0],
            notes=f'Repay {repaid_amount} ETH in Extrafi EXA-WETH farm',
            address=EXTRAFI_FARMING_CONTRACT,
            counterparty=CPT_EXTRAFI,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REFUND,
            asset=A_ETH,
            amount=FVal(refund_amount := '0.000000000000000002'),
            location_label=optimism_accounts[0],
            notes=f'Receive {refund_amount} ETH as refund from Extrafi',
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_FARMING_CONTRACT,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x225170393fCD06F3295aDa2bF33002C8ec94b8E4']])
def test_extrafi_repay_with_token(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x5b907d75ec3ba70436385071fc57e31b428b24cb92a05d802a5714273171e697')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1721340039000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000076904200008685'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=44,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
            amount=FVal('115792089237316195423570985008687907853269984665640564039457584007873814.838605'),
            location_label=optimism_accounts[0],
            address=EXTRAFI_FARMING_CONTRACT,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=45,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
            amount=FVal(repaid_amount := '1589.9698'),
            location_label=optimism_accounts[0],
            notes=f'Repay {repaid_amount} USDC.e in Extrafi USDC.e-wUSDR farm',
            address=string_to_evm_address('0x5f88d6f7beD0538Ca825404Baf20C846b4073e5D'),
            counterparty=CPT_EXTRAFI,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=46,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REFUND,
            asset=Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
            amount=FVal(refund_amount := '0.000002'),
            location_label=optimism_accounts[0],
            notes=f'Receive {refund_amount} USDC.e as refund from Extrafi',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x5f88d6f7beD0538Ca825404Baf20C846b4073e5D'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x4003eeb8e27D300c8420ecDeDfB96C4dE7a46E7E']])
def test_close_position(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0x24c5e37be0340c3713c851cbe849f2f2d7c9fd9c776d889fe065cd5aaaadb49f')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1722759379000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000001936939279642'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=96,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x1e925De1c68ef83bD98eE3E130eF14a50309C01B'),
            amount=FVal(withdrawn_amount := '6.195522513842170302'),
            location_label=optimism_accounts[0],
            notes=f'Withdraw {withdrawn_amount} EXA from Extrafi EXA-WETH farm',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x9558FF42E95dcA076A8DEB67c8FF8B86f52b2f8C'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x4003eeb8e27D300c8420ecDeDfB96C4dE7a46E7E']])
def test_farm_investment(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    tx_hash = deserialize_evm_tx_hash('0xf1f2de24757b57df7b53090369020a527f9ea54d5a876fe85fe972643c50a7e2')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1722792861000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000027486262250944'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=48,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:10/erc20:0x1e925De1c68ef83bD98eE3E130eF14a50309C01B'),
            amount=FVal(2),
            location_label=optimism_accounts[0],
            address=EXTRAFI_FARMING_CONTRACT,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=49,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x1e925De1c68ef83bD98eE3E130eF14a50309C01B'),
            amount=FVal(deposited_amount := '8.230157245731733013'),
            location_label=optimism_accounts[0],
            notes=f'Deposit {deposited_amount} EXA in Extrafi EXA-WETH farm',
            counterparty=CPT_EXTRAFI,
            extra_data={'vault_id': 70, 'vault_position': 511},
            address=string_to_evm_address('0x9558FF42E95dcA076A8DEB67c8FF8B86f52b2f8C'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=50,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT,
            asset=Asset('eip155:10/erc20:0x4200000000000000000000000000000000000006'),
            amount=FVal(borrow_amount := '0.002920375680424896'),
            location_label=optimism_accounts[0],
            notes=f'Borrow {borrow_amount} WETH in Extrafi EXA-WETH farm',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0xf9cFB8a62f50e10AdDE5Aa888B44cF01C5957055'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=51,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:10/erc20:0x4200000000000000000000000000000000000006'),
            amount=FVal(borrow_amount),
            location_label=optimism_accounts[0],
            notes=f'Deposit {borrow_amount} WETH in Extrafi EXA-WETH farm',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0xf9cFB8a62f50e10AdDE5Aa888B44cF01C5957055'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x007183900fBbe3e7815b278074a49B8C7319EDba']])
def test_new_farm_borrow_position_on_base(base_inquirer, base_accounts):
    tx_hash = deserialize_evm_tx_hash('0xb9479f2e21100ddbba10395d76abb2fb4e151b2142ba90c91151a10fcb5cfbc7')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1725972969000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000006907473477667'),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT,
            asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
            amount=FVal(borrow_amount := '4025.689364'),
            location_label=base_accounts[0],
            notes=f'Borrow {borrow_amount} USDC in Extrafi USDz-USDC farm',
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_FARMING_CONTRACT,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
            amount=FVal(borrow_amount),
            location_label=base_accounts[0],
            notes=f'Deposit {borrow_amount} USDC in Extrafi USDz-USDC farm',
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_FARMING_CONTRACT,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x007183900fBbe3e7815b278074a49B8C7319EDba']])
def test_new_farm_position_on_base(base_inquirer, base_accounts):
    tx_hash = deserialize_evm_tx_hash('0xf0458b2c208fa7362669b6430277808a2bda527fcbe5dd3514a5879c445311cc')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1725309783000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000003258939143014'),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=390,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:8453/erc20:0xB79DD08EA68A908A97220C76d19A6aA9cBDE4376'),
            amount=FVal(deposit_amount := '5042.114438'),
            location_label=base_accounts[0],
            notes=f'Deposit {deposit_amount} USD+ in Extrafi OVN-USD+ farm',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x88F6e275dD40250782ff48c9b561C8a875934043'),
            extra_data={'vault_id': 20, 'vault_position': 3408},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0xDbA7bB7Ee25d259e0a14880Ef107A7c5106A716d']])
def test_vested_extra_base(base_inquirer, base_accounts):
    tx_hash = deserialize_evm_tx_hash('0x560a5e279a7f1b9c89dca3d7f93da11c9418037c0362f01b443d50967a719d5d')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1722581379000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000002859618316575'),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=53,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:8453/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=ZERO,
            location_label=base_accounts[0],
            address=VOTE_ESCROW,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=54,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=Asset('eip155:8453/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=FVal(locked_amount := '8.004925206880061111'),
            location_label=base_accounts[0],
            notes=f'Lock {locked_amount} EXTRA until 08/08/2024 00:00:00',
            counterparty=CPT_EXTRAFI,
            address=VOTE_ESCROW,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('load_global_caches', [[CPT_EXTRAFI]])
@pytest.mark.parametrize('optimism_accounts', [['0x35d527C6aF6621DFc46f7CcCE92948d49CF1Fe27']])
def test_extrafi_claim_lending(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x6cca377983ebf715d83a3ea566e420d79abf545b8aad61c6bad68cc60fc57c05')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1727429719000)),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000000266809434775'),
            location_label=optimism_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=41,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:10/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=FVal(claimed_extra := '8.888980847307437249'),
            location_label=optimism_accounts[0],
            notes=f'Claim {claimed_extra} EXTRA from Extrafi lending',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x5DC1a8Fa98508e342FA8CFf0c49ab57138d53337'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=43,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_OP,
            amount=FVal(claimed_op := '0.137614520893025687'),
            location_label=optimism_accounts[0],
            notes=f'Claim {claimed_op} OP from Extrafi lending',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x5DC1a8Fa98508e342FA8CFf0c49ab57138d53337'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('load_global_caches', [[CPT_EXTRAFI]])
@pytest.mark.parametrize('base_accounts', [['0x8887a050A8c6873c9cA7553e3F7Bfb0e9b36AEE1']])
def test_extrafi_claim_lending_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=base_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xccefe09c6b3cfc9753494c28f07de309d26ccb5169ed478c93b4169776ac0edc')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1721419937000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000001803922832983'),
            location_label=base_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=284,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=Asset('eip155:8453/erc20:0x2dAD3a13ef0C6366220f989157009e501e7938F8'),
            amount=FVal(claimed_extra := '6.970955942301511307'),
            location_label=base_accounts[0],
            notes=f'Claim {claimed_extra} EXTRA from Extrafi lending',
            counterparty=CPT_EXTRAFI,
            address=string_to_evm_address('0x79a5a9e97Dc8f4a1c2370E1049dB960275431793'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0x0EdB39ada48BDF162C09983e0005825c4ce3E5B4']])
def test_op_incentive_rewards(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb9bb665425a4beeac4afaba637bffcdfc3fe57d2606eee44ec90bba532050a0c')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=58,
            timestamp=TimestampMS(1737018755000),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_OP,
            amount=FVal(amount := '0.769886891'),
            location_label=optimism_accounts[0],
            notes=f'Receive {amount} OP as a reward incentive for participating in an Extrafi pool',  # noqa: E501
            counterparty=CPT_EXTRAFI,
            address=EXTRAFI_COMMUNITY_FUND,
        ),
    ]


@pytest.mark.parametrize('case', [
    'wrapped', 'native', 'recipient', 'amount', 'asset', 'sender', 'shares', 'other pool',
    'missing burn', 'duplicate', 'later burn', 'earlier redemption', 'short data', 'short topics',
    'early payout', 'zero shares', 'duplicate burn', 'no topics',
])
def test_extrafi_redemption_receipt(
        optimism_transaction_decoder: OptimismTransactionDecoder,
        case: str,
) -> None:
    """Only the payout backed by this reserve's share burn is a lending withdrawal."""
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        chain_id=ChainID.OPTIMISM,
        to_address=EXTRAFI_POOL_CONTRACT,
    )
    pool = address_to_bytes32(EXTRAFI_POOL_CONTRACT)
    user = address_to_bytes32(tx.from_address)
    shares = (0 if case == 'zero shares' else 2 * 10**18).to_bytes(32)
    underlying = (25 * 10**17).to_bytes(32)
    burn = EvmTxReceiptLog(
        log_index=1,
        address=(receipt_token := make_evm_address()),
        data=underlying if case == 'shares' else shares,
        topics=[ERC20_OR_ERC721_TRANSFER, user if case == 'other pool' else pool, bytes(32)],
    )
    payout = EvmTxReceiptLog(
        log_index=3,
        address=A_WETH_OPT.resolve_to_evm_token().evm_address,
        data=underlying,
        topics=[
            ERC20_OR_ERC721_TRANSFER,
            address_to_bytes32(receipt_token),
            pool if case == 'native' else user,
        ],
    )
    redemption = EvmTxReceiptLog(
        log_index=4,
        address=EXTRAFI_POOL_CONTRACT,
        data=shares if case == 'short data' else shares + underlying,
        topics=[
            REDEEM, (9).to_bytes(32), user,
            address_to_bytes32(make_evm_address()) if case == 'recipient' else user,
        ],
    )
    if case == 'short topics':
        redemption.topics.pop()
    elif case == 'no topics':
        redemption.topics.clear()
    logs = [payout, redemption]
    if case == 'later burn':
        logs.append(replace(burn, log_index=5))
    elif case != 'missing burn':
        logs.insert(0, burn)
    if case == 'earlier redemption':
        logs.insert(1, replace(redemption, log_index=2))
    elif case == 'early payout':
        logs = [replace(payout, log_index=0), burn, redemption]
    elif case == 'duplicate burn':
        logs.insert(1, replace(burn, log_index=2))

    def receive(index: int, asset: Asset, amount: str, sender: ChecksumEvmAddress) -> EvmEvent:
        return EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=index,
            timestamp=TimestampMS(0),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            location_label=tx.from_address,
            address=sender,
            amount=FVal(amount),
            asset=asset,
        )

    events = [
        receive(1, A_OP, '2.5', make_evm_address()),
        receive(2, A_WETH_OPT, '1', receipt_token),
    ]
    if case == 'native':
        events.append(receive(3, A_ETH, '2.5', EXTRAFI_POOL_CONTRACT))
    else:
        events.append(receive(
            3,
            A_OP if case == 'asset' else A_WETH_OPT,
            '2' if case == 'amount' else '2.5',
            make_evm_address() if case == 'sender' else receipt_token,
        ))
    if case == 'duplicate':
        events.append(receive(4, A_WETH_OPT, '2.5', receipt_token))

    before = [event.serialize() for event in events]
    assert isinstance(decoder := optimism_transaction_decoder.decoders['Extrafi'], ExtrafiDecoder)
    decoder._handle_pool_events(DecoderContext(
        tx_log=redemption, transaction=tx, action_items=[], all_logs=logs, decoded_events=events,
    ))
    if case in ('wrapped', 'native'):
        assert [event.serialize() for event in events[:2]] == before[:2]
        assert events[2].event_type == HistoryEventType.WITHDRAWAL
        assert events[2].event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        assert events[2].counterparty == CPT_EXTRAFI
        assert events[2].extra_data == {'reserve_index': 9}
        assert events[2].notes == f'Withdraw 2.5 {"ETH" if case == "native" else "WETH"} from Extrafi lend'  # noqa: E501
    else:
        assert [event.serialize() for event in events] == before


@pytest.mark.parametrize('case', [
    'wrapped', 'native', 'on behalf', 'direct', 'wrong spender', 'wrong asset',
    'wrong recipient', 'wrong amount', 'missing mint', 'duplicate', 'prior deposit',
    'bad data', 'bad topics', 'zero shares', 'early mint', 'duplicate mint',
])
def test_extrafi_deposit_receipt(
        optimism_transaction_decoder: OptimismTransactionDecoder,
        case: str,
) -> None:
    """Only the payment to this reserve that matches its share mint funds the position."""
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        chain_id=ChainID.OPTIMISM,
        to_address=EXTRAFI_POOL_CONTRACT,
    )
    user = address_to_bytes32(tx.from_address)
    owner = make_evm_address() if case == 'on behalf' else tx.from_address
    pool = address_to_bytes32(EXTRAFI_POOL_CONTRACT)
    amount = (8 * 10**18).to_bytes(32)
    shares = (0 if case == 'zero shares' else 7 * 10**18).to_bytes(32)
    payment = EvmTxReceiptLog(
        log_index=1,
        address=A_WETH_OPT.resolve_to_evm_token().evm_address,
        data=amount,
        topics=[
            ERC20_OR_ERC721_TRANSFER,
            pool if case == 'native' else user,
            address_to_bytes32(receipt := make_evm_address()),
        ],
    )
    mint = EvmTxReceiptLog(
        log_index=3,
        address=receipt,
        data=shares,
        topics=[ERC20_OR_ERC721_TRANSFER, bytes(32), user if case == 'direct' else pool],
    )
    deposit = EvmTxReceiptLog(
        log_index=4,
        address=EXTRAFI_POOL_CONTRACT,
        data=amount if case == 'bad data' else user + amount + shares,
        topics=[DEPOSITED, (9).to_bytes(32), address_to_bytes32(owner), bytes(32)],
    )
    if case == 'bad topics':
        deposit.topics = [DEPOSITED]
    logs = [payment, deposit]
    if case != 'missing mint':
        logs.insert(1, mint)
    if case == 'prior deposit':
        logs.insert(1, replace(deposit, log_index=2))
    elif case == 'early mint':
        logs = [replace(mint, log_index=0), payment, deposit]
    elif case == 'duplicate mint':
        logs.insert(1, replace(mint, log_index=2))

    def spend(index: int, asset: Asset, recipient: ChecksumEvmAddress) -> EvmEvent:
        return EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=index,
            timestamp=TimestampMS(0),
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location_label=tx.from_address,
            address=recipient,
            amount=FVal(8),
            asset=asset,
        )

    events = [spend(1, A_OP, make_evm_address()), spend(2, A_WETH_OPT, make_evm_address())]
    if case == 'native':
        events.append(spend(3, A_ETH, EXTRAFI_POOL_CONTRACT))
    else:
        events.append(spend(3, A_OP if case == 'wrong asset' else A_WETH_OPT, receipt))
    if case == 'wrong amount':
        events[-1].amount = FVal(7)
    elif case == 'wrong spender':
        payment.topics[1] = address_to_bytes32(make_evm_address())
    elif case == 'wrong recipient':
        mint.topics[2] = address_to_bytes32(make_evm_address())
    elif case == 'duplicate':
        events.append(spend(4, A_WETH_OPT, receipt))

    before = [event.serialize() for event in events]
    assert isinstance(decoder := optimism_transaction_decoder.decoders['Extrafi'], ExtrafiDecoder)
    decoder._handle_pool_events(DecoderContext(
        tx_log=deposit, transaction=tx, action_items=[], all_logs=logs, decoded_events=events,
    ))
    if case in ('wrapped', 'native', 'on behalf', 'direct'):
        assert [event.serialize() for event in events[:2]] == before[:2]
        assert events[2].event_type == HistoryEventType.DEPOSIT
        assert events[2].event_subtype == HistoryEventSubType.DEPOSIT_TO_PROTOCOL
        assert events[2].counterparty == CPT_EXTRAFI
        assert events[2].extra_data == {'reserve_index': 9, 'reserve_owner': owner}
        assert events[2].notes == (
            f'Deposit 8 {"ETH" if case == "native" else "WETH"} into Extrafi lend' +
            (f' on behalf of {owner}' if case == 'on behalf' else '')
        )
    else:
        assert [event.serialize() for event in events] == before
