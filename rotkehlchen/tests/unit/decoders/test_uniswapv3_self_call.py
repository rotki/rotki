from copy import copy
from dataclasses import replace
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.base.modules.cctp.constants import USDC_IDENTIFIER_BASE
from rotkehlchen.chain.base.modules.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER
from rotkehlchen.chain.base.modules.uniswap.v3.decoder import Uniswapv3Decoder
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC_V2
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import (
    INCREASE_LIQUIDITY_SIGNATURE,
    POOL_MINT_SIGNATURE,
)
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH, A_WETH_BASE
from rotkehlchen.constants.misc import ONE
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import ChainID, TimestampMS
from rotkehlchen.utils.misc import address_to_bytes32


@pytest.mark.parametrize('base_manager_connect_at_start', [[]])
@pytest.mark.parametrize('case', [
    'self', 'internal', 'pool', 'recipient', 'wrap', 'batch', 'value', 'payment', 'token1',
])
def test_uniswap_v3_self_call(base_manager, ethereum_accounts, case):
    """Only infer the native payment for the wallet's own mint when traces are missing."""
    decoder = Uniswapv3Decoder(
        base_inquirer=base_manager.node_inquirer,
        base_tools=base_manager.transactions_decoder.base,
        msg_aggregator=base_manager.node_inquirer.database.msg_aggregator,
    )
    transaction = replace(
        make_ethereum_transaction(tx_hash=bytes(32)),
        chain_id=ChainID.BASE,
        from_address=(user := ethereum_accounts[0]),
        to_address=user,
        value=10**18,
    )
    manager = address_to_bytes32(UNISWAP_V3_NFT_MANAGER)
    pool = string_to_evm_address('0x6c561B446416E1A00E8E93E221854d6eA4171372')
    weth = A_WETH_BASE.resolve_to_evm_token().evm_address
    usdc = Asset(USDC_IDENTIFIER_BASE).resolve_to_evm_token().evm_address
    amount = transaction.value.to_bytes(32)
    user_topic = address_to_bytes32(user)
    pool_topic = address_to_bytes32(pool)
    token_id = (42).to_bytes(32)
    token_amount = (10**6).to_bytes(32)
    if case == 'token1':
        tokens, amounts = (usdc, weth), token_amount + amount
    else:
        tokens, amounts = (weth, usdc), amount + token_amount
    increase = (123).to_bytes(32) + amounts
    logs = [
        EvmTxReceiptLog(0, amount, weth, [DEPOSIT_TOPIC_V2, manager]),
        EvmTxReceiptLog(1, amount, weth, [ERC20_OR_ERC721_TRANSFER, manager, pool_topic]),
        EvmTxReceiptLog(2, token_amount, usdc, [ERC20_OR_ERC721_TRANSFER, user_topic, pool_topic]),
        EvmTxReceiptLog(3, manager + increase, pool, [
            POOL_MINT_SIGNATURE, manager, bytes(32), (1).to_bytes(32),
        ]),
        EvmTxReceiptLog(4, b'', UNISWAP_V3_NFT_MANAGER, [
            ERC20_OR_ERC721_TRANSFER, bytes(32), user_topic, token_id,
        ]),
        EvmTxReceiptLog(5, increase, UNISWAP_V3_NFT_MANAGER, [
            INCREASE_LIQUIDITY_SIGNATURE, token_id,
        ]),
    ]
    event = EvmEvent(
        tx_ref=transaction.tx_hash,
        sequence_index=1,
        timestamp=TimestampMS(0),
        location=LOCATION_BASE,
        event_type=HistoryEventType.TRANSACTION_TO_SELF,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        location_label=user,
        address=user,
    )
    events = [event]
    if case == 'internal':
        (internal := copy(event)).event_type = HistoryEventType.SPEND
        internal.address = UNISWAP_V3_NFT_MANAGER
        internal.sequence_index = 2
        events.append(internal)
    elif case == 'pool':
        logs[1].topics[2] = manager
    elif case == 'recipient':
        logs[4].topics[2] = manager
    elif case == 'wrap':
        logs[0].data = bytes(32)
    elif case == 'token1':
        logs.insert(0, logs.pop(2))
    elif case == 'batch':
        logs.insert(0, logs[0])
    elif case == 'value':
        transaction = replace(transaction, value=transaction.value + 1)
    elif case == 'payment':
        logs[2].topics[1] = manager

    with patch.object(
        base_manager.node_inquirer, 'call_contract', return_value=(0, user, *tokens, 3000),
    ):
        decoder._decode_deposits_and_withdrawals(DecoderContext(
            tx_log=logs[-1],
            transaction=transaction,
            action_items=[],
            all_logs=logs,
            decoded_events=events,
        ))

    if case not in ('self', 'token1'):
        assert event.event_type == HistoryEventType.TRANSACTION_TO_SELF
    if case in ('internal', 'self', 'token1'):
        assert (deposit := events[-1]).event_type == HistoryEventType.DEPOSIT
        assert deposit.event_subtype == HistoryEventSubType.DEPOSIT_TO_PROTOCOL
        assert deposit.amount == ONE
        assert deposit.counterparty == CPT_UNISWAP_V3
        assert deposit.address == UNISWAP_V3_NFT_MANAGER
        assert deposit.notes == 'Deposit 1 ETH to Uniswap V3 LP 42'
