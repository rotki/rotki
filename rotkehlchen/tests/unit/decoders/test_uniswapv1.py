from unittest.mock import MagicMock

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.uniswap.v1.decoder import (
    ETH_PURCHASE,
    Uniswapv1Decoder,
)
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V1
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.types import TimestampMS, deserialize_evm_tx_hash

A_BAT = Asset('eip155:1/erc20:0x0D8775F648430679A709E98d2b0Cb6250d2887EF')
A_BNT = Asset('eip155:1/erc20:0x1F573D6Fb3F13d689FF844B4cE37794d79a7FF1C')
BAT_POOL = string_to_evm_address('0x2E642b8D59B45a1D8c5aEf716A84FF44ea665914')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x8c2fD1F3Ae6162FD3CB3157222DC3979B42E699e']])
def test_uniswap_v1_token_to_eth(ethereum_inquirer, ethereum_accounts):
    """Selling a token for ETH on Uniswap V1 (`EthPurchase`) must decode both the outgoing
    token spend and incoming ETH receive as a paired swap while keeping gas separate."""
    tx_hash = deserialize_evm_tx_hash('0x9484a4c18ba61f52ed89372f7e4e7550bdb4690856eb9eb8cb1c8c8890137f9a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    bat_amount = FVal('698.300999999999999379')
    eth_amount = FVal('0.995417946818544192')
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1574709705000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00179895'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_BAT,
            amount=bat_amount,
            location_label=user_address,
            notes=f'Swap {bat_amount} BAT in uniswap-v1 from {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=eth_amount,
            location_label=user_address,
            notes=f'Receive {eth_amount} ETH from uniswap-v1 swap in {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x0087C5900B9Bbc051B5F6299f5bCE92383273B28']])
def test_uniswap_v1_eth_to_token(ethereum_inquirer, ethereum_accounts):
    """Buying a token with ETH on Uniswap V1 (`TokenPurchase`) must decode both the ETH spend
    and token receive as a paired swap while keeping gas separate."""
    tx_hash = deserialize_evm_tx_hash('0xb75f9c39cd1ccbd3ef0531471c84406e6b98c63cd1eac0135edcb70abe4f1329')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    eth_amount = FVal('5.761430801450094885')
    bat_amount = FVal('4050.664913778873997972')
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1574711120000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000745456'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=eth_amount,
            location_label=user_address,
            notes=f'Swap {eth_amount} ETH in uniswap-v1 from {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BAT,
            amount=bat_amount,
            location_label=user_address,
            notes=f'Receive {bat_amount} BAT from uniswap-v1 swap in {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x08c2828ec23EAA2434861CedF8469572C2Fd2ea7']])
def test_uniswap_v1_token_to_token(ethereum_inquirer, ethereum_accounts):
    """Token-to-token swaps routed across two Uniswap V1 pools (`EthPurchase` + `TokenPurchase`)
    must pair the outgoing token spend to pool A with the incoming token receive from pool B."""
    tx_hash = deserialize_evm_tx_hash('0x7a8ba92a9ca0fa6d2e48d55413bfed7fbdc0cdc9024c3c4e3bc7c3e0f81a917a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1574724992000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000812754'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_BAT,
            amount=(bat_amount := FVal('100.492938832701529825')),
            location_label=user_address,
            notes=f'Swap {bat_amount} BAT in uniswap-v1 from {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BNT,
            amount=(bnt_amount := FVal('83.162786870750391462')),
            location_label=user_address,
            notes=f'Receive {bnt_amount} BNT from uniswap-v1 swap in {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ),
    ]


@pytest.mark.parametrize('eth_purchase_first', [False, True])
def test_uniswap_v1_eth_purchase_either_log_order_and_unrelated_transfers(
        eth_purchase_first: bool,
) -> None:
    """`EthPurchase` must correlate the matching token spend regardless of log order and must not
    capture gas or unrelated transfers (different pool, amount, or participant)."""
    user = string_to_evm_address('0x8c2fD1F3Ae6162FD3CB3157222DC3979B42E699e')
    other_user = string_to_evm_address('0x0087C5900B9Bbc051B5F6299f5bCE92383273B28')
    other_addr = string_to_evm_address('0x000000000000000000000000000000000000dEaD')
    tx_hash = deserialize_evm_tx_hash('0xb4c1727c150900000000000000000000000000000000000000000000003d6ed6')  # noqa: E501
    timestamp = TimestampMS(1580000000000)

    raw_bat = 4017215484246055500
    raw_eth = 5823627857747047
    bat_amount = FVal('4.0172154842460555')
    eth_amount = FVal('0.005823627857747047')

    eth_purchase_log = EvmTxReceiptLog(
        log_index=0 if eth_purchase_first else 5,
        address=BAT_POOL,
        topics=[
            ETH_PURCHASE,
            bytes.fromhex('00' * 12 + user[2:]),
            raw_bat.to_bytes(32, 'big'),
            raw_eth.to_bytes(32, 'big'),
        ],
        data=b'',
    )
    transfer_log = EvmTxReceiptLog(
        log_index=5 if eth_purchase_first else 0,
        address=string_to_evm_address('0x0D8775F648430679A709E98d2b0Cb6250d2887EF'),
        topics=[],
        data=b'',
    )
    all_logs = [eth_purchase_log, transfer_log] if eth_purchase_first else [transfer_log, eth_purchase_log]  # noqa: E501

    gas_event = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.001'),
        location_label=user,
        counterparty=CPT_GAS,
    )
    unrelated_wrong_pool = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BAT,
        amount=bat_amount,
        location_label=user,
        address=other_addr,
    )
    unrelated_wrong_amount = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BAT,
        amount=FVal('10'),
        location_label=user,
        address=BAT_POOL,
    )
    unrelated_wrong_user = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BAT,
        amount=bat_amount,
        location_label=other_user,
        address=BAT_POOL,
    )
    eth_receive = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=eth_amount,
        location_label=user,
        address=BAT_POOL,
    )
    bat_spend = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=5,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BAT,
        amount=bat_amount,
        location_label=user,
        address=BAT_POOL,
    )
    decoded_events = (
        [gas_event, eth_receive, unrelated_wrong_pool, unrelated_wrong_amount, unrelated_wrong_user, bat_spend]  # noqa: E501
        if eth_purchase_first
        else [gas_event, unrelated_wrong_pool, unrelated_wrong_amount, unrelated_wrong_user, bat_spend, eth_receive]  # noqa: E501
    )

    base_tools = MagicMock()
    base_tools.is_tracked.side_effect = lambda addr: addr in (user, other_user)
    decoder = Uniswapv1Decoder(
        evm_inquirer=MagicMock(),
        base_tools=base_tools,
        msg_aggregator=MagicMock(),
    )
    result = decoder._post_decoding(
        transaction=MagicMock(),
        decoded_events=decoded_events,
        all_logs=all_logs,
    )

    assert bat_spend.event_type == HistoryEventType.TRADE
    assert bat_spend.event_subtype == HistoryEventSubType.SPEND
    assert bat_spend.counterparty == CPT_UNISWAP_V1
    assert eth_receive.event_type == HistoryEventType.TRADE
    assert eth_receive.event_subtype == HistoryEventSubType.RECEIVE
    assert eth_receive.counterparty == CPT_UNISWAP_V1
    assert eth_receive.sequence_index == bat_spend.sequence_index + 1

    # Gas and all unrelated transfers must stay untouched
    assert gas_event.event_type == HistoryEventType.SPEND
    assert gas_event.event_subtype == HistoryEventSubType.FEE
    assert gas_event.counterparty == CPT_GAS
    for untouched in (unrelated_wrong_pool, unrelated_wrong_amount, unrelated_wrong_user):
        assert untouched.event_type == HistoryEventType.SPEND
        assert untouched.event_subtype == HistoryEventSubType.NONE
        assert untouched.counterparty is None
    assert len(result) == 6
