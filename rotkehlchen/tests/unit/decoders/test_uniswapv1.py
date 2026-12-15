from typing import Final
from unittest.mock import MagicMock

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.uniswap.v1.decoder import (
    ETH_PURCHASE,
    TOKEN_PURCHASE,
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
from rotkehlchen.tests.utils.factories import make_ethereum_event, make_ethereum_transaction
from rotkehlchen.types import EVMTxHash, TimestampMS, deserialize_evm_tx_hash

A_BAT: Final = Asset('eip155:1/erc20:0x0D8775F648430679A709E98d2b0Cb6250d2887EF')
A_BNT: Final = Asset('eip155:1/erc20:0x1F573D6Fb3F13d689FF844B4cE37794d79a7FF1C')
BAT_POOL: Final = string_to_evm_address('0x2E642b8D59B45a1D8c5aEf716A84FF44ea665914')


def _expected_swap(
        tx_hash: EVMTxHash,
        user_address: str,
        timestamp: TimestampMS,
        gas: str,
        sold: tuple[Asset, str, str],
        bought: tuple[Asset, str, str],
) -> list[EvmEvent]:
    sold_asset, sold_symbol, sold_amount = sold
    bought_asset, bought_symbol, bought_amount = bought
    return [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=sold_asset,
            amount=FVal(sold_amount),
            location_label=user_address,
            notes=f'Swap {sold_amount} {sold_symbol} in uniswap-v1 from {user_address}',
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=bought_asset,
            amount=FVal(bought_amount),
            location_label=user_address,
            notes=f'Receive {bought_amount} {bought_symbol} from uniswap-v1 swap in {user_address}',  # noqa: E501
            counterparty=CPT_UNISWAP_V1,
            address=BAT_POOL,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x8c2fD1F3Ae6162FD3CB3157222DC3979B42E699e']])
def test_uniswap_v1_token_to_eth(ethereum_inquirer, ethereum_accounts):
    """Selling a token for ETH on Uniswap V1 (`EthPurchase`) must decode both the outgoing
    token spend and incoming ETH receive as a paired swap while keeping gas separate."""
    tx_hash = deserialize_evm_tx_hash('0x9484a4c18ba61f52ed89372f7e4e7550bdb4690856eb9eb8cb1c8c8890137f9a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == _expected_swap(
        tx_hash=tx_hash,
        user_address=ethereum_accounts[0],
        timestamp=TimestampMS(1574709705000),
        gas='0.00179895',
        sold=(A_BAT, 'BAT', '698.300999999999999379'),
        bought=(A_ETH, 'ETH', '0.995417946818544192'),
    )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x0087C5900B9Bbc051B5F6299f5bCE92383273B28']])
def test_uniswap_v1_eth_to_token(ethereum_inquirer, ethereum_accounts):
    """Buying a token with ETH on Uniswap V1 (`TokenPurchase`) must decode both the ETH spend
    and token receive as a paired swap while keeping gas separate."""
    tx_hash = deserialize_evm_tx_hash('0xb75f9c39cd1ccbd3ef0531471c84406e6b98c63cd1eac0135edcb70abe4f1329')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == _expected_swap(
        tx_hash=tx_hash,
        user_address=ethereum_accounts[0],
        timestamp=TimestampMS(1574711120000),
        gas='0.000745456',
        sold=(A_ETH, 'ETH', '5.761430801450094885'),
        bought=(A_BAT, 'BAT', '4050.664913778873997972'),
    )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x08c2828ec23EAA2434861CedF8469572C2Fd2ea7']])
def test_uniswap_v1_token_to_token(ethereum_inquirer, ethereum_accounts):
    """Token-to-token swaps routed across two Uniswap V1 pools (`EthPurchase` + `TokenPurchase`)
    must pair the outgoing token spend to pool A with the incoming token receive from pool B."""
    tx_hash = deserialize_evm_tx_hash('0x7a8ba92a9ca0fa6d2e48d55413bfed7fbdc0cdc9024c3c4e3bc7c3e0f81a917a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == _expected_swap(
        tx_hash=tx_hash,
        user_address=ethereum_accounts[0],
        timestamp=TimestampMS(1574724992000),
        gas='0.000812754',
        sold=(A_BAT, 'BAT', '100.492938832701529825'),
        bought=(A_BNT, 'BNT', '83.162786870750391462'),
    )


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

    gas_event = make_ethereum_event(
        index=0, tx_ref=tx_hash, timestamp=timestamp, location_label=user,
        event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH, counterparty=CPT_GAS,
    )
    eth_receive = make_ethereum_event(
        index=4, tx_ref=tx_hash, timestamp=timestamp, location_label=user,
        event_type=HistoryEventType.RECEIVE, asset=A_ETH, address=BAT_POOL,
    )
    eth_receive.amount = eth_amount
    wrong_pool, wrong_amount, wrong_user, bat_spend = spends = [
        make_ethereum_event(
            index=idx, tx_ref=tx_hash, timestamp=timestamp, location_label=user,
            event_type=HistoryEventType.SPEND, asset=A_BAT, address=BAT_POOL,
        ) for idx in (1, 2, 3, 5)
    ]
    for spend in spends:
        spend.amount = bat_amount
    wrong_pool.address = other_addr
    wrong_amount.amount = FVal(10)
    wrong_user.location_label = other_user
    decoded_events = (
        [gas_event, eth_receive, *spends] if eth_purchase_first else
        [gas_event, *spends, eth_receive]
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
    for untouched in (wrong_pool, wrong_amount, wrong_user):
        assert untouched.event_type == HistoryEventType.SPEND
        assert untouched.event_subtype == HistoryEventSubType.NONE
        assert untouched.counterparty is None
    assert len(result) == 6


@pytest.mark.parametrize(('refunds', 'same_buyer', 'same_pool', 'matched'), [
    (['0.1'], True, True, True),
    (['0.09'], True, True, False),
    (['0.1'], False, True, False),
    (['0.1'], True, False, False),
    (['0.1', '0.1'], True, True, False),
])
def test_uniswap_v1_exact_output_refund(
        refunds: list[str],
        same_buyer: bool,
        same_pool: bool,
        matched: bool,
) -> None:
    """TokenPurchase logs the ETH sold after returning excess msg.value to the buyer."""
    tx = make_ethereum_transaction()
    buyer = tx.from_address
    spend = make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=buyer, asset=A_ETH,
        event_type=HistoryEventType.SPEND, address=BAT_POOL,
    )
    receive = make_ethereum_event(
        index=1, tx_ref=tx.tx_hash, location_label=buyer, asset=A_BAT,
        event_type=HistoryEventType.RECEIVE, address=BAT_POOL,
    )
    events = [spend, receive]
    for idx, amount in enumerate(refunds, start=2):
        refund = make_ethereum_event(
            index=idx, tx_ref=tx.tx_hash, asset=A_ETH,
            location_label=buyer if same_buyer else tx.to_address,
            event_type=HistoryEventType.RECEIVE,
            address=BAT_POOL if same_pool else tx.to_address,
        )
        refund.amount = FVal(amount)
        events.append(refund)

    log = EvmTxReceiptLog(
        log_index=1,
        address=BAT_POOL,
        topics=[
            TOKEN_PURCHASE,
            bytes.fromhex('00' * 12 + buyer[2:]),
            (9 * 10**17).to_bytes(32),
            (10**18).to_bytes(32),
        ],
        data=b'',
    )
    original = events.copy()
    decoder = Uniswapv1Decoder(MagicMock(), MagicMock(), MagicMock())
    decoder._post_decoding(transaction=tx, decoded_events=events, all_logs=[log])
    if matched:
        assert events == [spend, receive]
        assert spend.amount == FVal('0.9')
        assert spend.event_subtype == HistoryEventSubType.SPEND
        assert receive.event_subtype == HistoryEventSubType.RECEIVE
        assert all(event.event_type == HistoryEventType.TRADE for event in events)
    else:
        assert events == original
        assert spend.amount == FVal(1)
        assert all(event.event_subtype == HistoryEventSubType.NONE for event in events)
