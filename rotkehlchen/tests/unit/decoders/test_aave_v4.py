import pytest

from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V4
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_AAVE, A_ETH, A_USDC, A_USDT, A_WETH
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.types import TimestampMS, deserialize_evm_tx_hash

MAIN_SPOKE = string_to_evm_address('0x94e7A5dCbE816e498b89aB752661904E2F56c485')
USER = '0x58f2aA5b752E284C45894ab0D435d0D53A8794CC'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[USER]])
def test_aave_v4_supply(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0x389b65c15b525efc5cdadd67a37dcbe47a104fd61bfb6532f5791897aeeee060')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, deposit_amount = '0.000170068794641691', '5'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1774876679000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=270,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=A_USDC,
            amount=FVal(deposit_amount),
            location_label=ethereum_accounts[0],
            address=MAIN_SPOKE,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=271,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=A_USDC,
            amount=FVal(deposit_amount),
            location_label=ethereum_accounts[0],
            notes=f'Deposit {deposit_amount} USDC into AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'reserve_id': 7},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=276,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDC,
            amount=FVal(0),
            location_label=ethereum_accounts[0],
            notes='Enable USDC as collateral on AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[USER]])
def test_aave_v4_borrow(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0x59d1ffdd4075af00a5073164967f4d5cb17ad859e70514ce490f0deea775dabc')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, borrow_amount = '0.00030879466250618', '0.1'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1774877159000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=388,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.GENERATE_DEBT,
            asset=A_USDT,
            amount=FVal(borrow_amount),
            location_label=ethereum_accounts[0],
            notes=f'Borrow {borrow_amount} USDT from AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'reserve_id': 8},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [[USER]])
def test_aave_v4_repay(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0xaf81bf68b2ffcb473cd05a0bd3ffe54270bc83789fcfc3103e3b43cdbac04ab6')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, repay_amount = '0.000101952169406487', '0.100001'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1774877279000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=258,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDT,
            amount=FVal(repay_amount),
            location_label=ethereum_accounts[0],
            notes=f'Repay {repay_amount} USDT on AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'reserve_id': 8},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x8A5f414137587a0113C24917cd159a5BFC4193C0']])
def test_aave_v4_withdraw(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0x0d1ff6f97a85f6c29fd6bd4cbe1c2ba10433fee10c684966d0d95b5003b5230d')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, withdraw_amount = '0.000340656372525256', '0.1'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1774877951000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=244,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            asset=A_AAVE,
            amount=FVal(withdraw_amount),
            location_label=ethereum_accounts[0],
            notes=f'Withdraw {withdraw_amount} AAVE from AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'reserve_id': 5},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xdCB1F9DFF7860A9F4DF3f3Eb944A9a74C6FB42B6']])
def test_aave_v4_liquidation(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0x81c93a2c2240ef20f98a1e1274ca247218296ca3fdfc51c469b3981a7a5e3f71')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    payback_amount, liquidation_amount = '1466.587884', '0.68239416828779338'
    timestamp = TimestampMS(1777569911000)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=11,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDC,
            amount=FVal(payback_amount),
            location_label=ethereum_accounts[0],
            notes=f'Payback {payback_amount} USDC for an AAVE v4 position',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'is_liquidation': True},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=23,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.LOSS,
            event_subtype=HistoryEventSubType.LIQUIDATE,
            asset=A_WETH,
            amount=FVal(liquidation_amount),
            location_label=ethereum_accounts[0],
            notes=f'An AAVE v4 position got liquidated for {liquidation_amount} WETH',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x5929D94eb4C41D91955154465a58a531Ad4CF7b8']])
def test_aave_v4_supply_native(ethereum_inquirer, ethereum_accounts) -> None:
    tx_hash = deserialize_evm_tx_hash('0x1391d999c9bcf74eb9702f0a28d972955bca8b880c63930df5d5e853c3f129ac')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_fees, deposit_amount = '0.000035323923883829', '0.03'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1774879343000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_fees),
            location_label=ethereum_accounts[0],
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=A_ETH,
            amount=FVal(deposit_amount),
            location_label=ethereum_accounts[0],
            notes=f'Deposit {deposit_amount} ETH into AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
            extra_data={'reserve_id': 0},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=554,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_WETH,
            amount=FVal(0),
            location_label=ethereum_accounts[0],
            notes='Enable WETH as collateral on AAVE v4',
            counterparty=CPT_AAVE_V4,
            address=MAIN_SPOKE,
        ),
    ]
