from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.base.modules.cctp.constants import USDC_IDENTIFIER_BASE
from rotkehlchen.chain.base.modules.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC_V2
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
)
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import (
    INCREASE_LIQUIDITY_SIGNATURE,
    POOL_MINT_SIGNATURE,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH, A_WETH_BASE
from rotkehlchen.constants.misc import ONE
from rotkehlchen.errors.misc import NotERC20Conformant
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    EvmInternalTransaction,
    EvmTransactionAuthorization,
    Timestamp,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.history.events.structures.evm_event import EvmEvent

pytestmark = [
    pytest.mark.parametrize('base_manager_connect_at_start', [[]]),
    pytest.mark.parametrize('base_accounts', [[make_evm_address()]]),
]


@pytest.fixture(name='mint_events')
def fixture_mint_events(base_transaction_decoder, base_accounts, case) -> list[EvmEvent]:
    """Decode a self-funded position mint through the regular non-strict write path."""
    decoder = base_transaction_decoder
    transaction = L2WithL1FeesTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.BASE,
        timestamp=Timestamp(1),
        block_number=1,
        from_address=(user := base_accounts[0]),
        to_address=user,
        value=10**18 + int(case == 'value'),
        gas=100000,
        gas_price=1,
        gas_used=50000,
        input_data=b'',
        nonce=0,
        l1_fee=1,
        db_id=1,
        tx_type=4 if case == 'delegation' else 2,
        authorization_list=[EvmTransactionAuthorization(
            nonce=1, delegated_address=make_evm_address(),
        )] if case == 'delegation' else None,
    )
    manager = address_to_bytes32(UNISWAP_V3_NFT_MANAGER)
    pool = string_to_evm_address('0x6c561B446416E1A00E8E93E221854d6eA4171372')
    weth = A_WETH_BASE.resolve_to_evm_token().evm_address
    other = (
        make_evm_address() if case == 'unknown' else
        Asset(USDC_IDENTIFIER_BASE).resolve_to_evm_token().evm_address
    )
    amount = (10**18).to_bytes(32)
    user_topic = address_to_bytes32(user)
    pool_topic = address_to_bytes32(pool)
    token_id = (42).to_bytes(32)
    token_amount = bytes(32) if case == 'one_sided' else (10**6).to_bytes(32)
    if case in ('token1', 'approval_token1'):
        tokens, amounts = (other, weth), token_amount + amount
    else:
        tokens, amounts = (weth, other), amount + token_amount
    increase = (123).to_bytes(32) + amounts
    logs = [
        EvmTxReceiptLog(0, amount, weth, [DEPOSIT_TOPIC_V2, manager]),
        EvmTxReceiptLog(1, amount, weth, [ERC20_OR_ERC721_TRANSFER, manager, pool_topic]),
        EvmTxReceiptLog(2, token_amount, other, [
            ERC20_OR_ERC721_TRANSFER, user_topic, pool_topic,
        ]),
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
    if case == 'pool':
        logs[1].topics[2] = manager
    elif case == 'incomplete_mint':
        logs[3].topics = logs[3].topics[:2]
    elif case == 'recipient':
        logs[4].topics[2] = manager
    elif case == 'wrap':
        logs[0].data = bytes(32)
    elif case == 'duplicate_wrap':
        logs.insert(0, replace(logs[0]))
    elif case == 'batch':
        logs.extend(replace(log) for log in logs.copy())
    elif case == 'extra_transfer':
        logs.insert(2, replace(logs[2]))
    elif case == 'payment':
        logs[2].topics[1] = manager
    elif case in ('token1', 'approval_token1'):
        logs.insert(0, logs.pop(2))

    if case.startswith('approval'):
        payment_index = 0 if case == 'approval_token1' else 2
        logs.insert(payment_index + int(case == 'approval_after'), EvmTxReceiptLog(
            log_index=0,
            data=bytes(32),
            address=weth if case == 'approval_token' else other,
            topics=[
                ERC20_OR_ERC721_APPROVE,
                pool_topic if case == 'approval_owner' else user_topic,
                pool_topic if case == 'approval_spender' else manager,
            ],
        ))
    for idx, log in enumerate(logs):
        log.log_index = idx

    write_buffer: list[tuple[list[EvmEvent], str, int]] = []
    with (
        patch.object(decoder.dbtx, 'get_evm_internal_transactions', return_value=[
            EvmInternalTransaction(
                parent_tx_hash=transaction.tx_hash, chain_id=ChainID.BASE, trace_id=0,
                from_address=user, to_address=UNISWAP_V3_NFT_MANAGER, value=10**18,
                gas=1, gas_used=1,
            ),
        ] if case == 'internal' else []),
        patch.object(decoder.evm_inquirer, 'call_contract', return_value=(0, user, *tokens, 3000)),
        patch.object(decoder.evm_inquirer, 'get_erc721_contract_info', return_value={
            'name': 'Uniswap V3 Positions', 'symbol': 'UNI-V3-POS',
        }),
        patch.object(
            decoder.evm_inquirer, 'get_erc20_contract_info_and_missing',
            side_effect=NotERC20Conformant,
        ) as metadata,
    ):
        decoder._decode_transaction(
            transaction=transaction,
            tx_receipt=EvmTxReceipt(
                tx_hash=transaction.tx_hash, chain_id=ChainID.BASE, contract_address=None,
                status=True, tx_type=transaction.tx_type, logs=logs,
            ),
            write_buffer=write_buffer,
        )
    if case == 'unknown':
        metadata.assert_called_with(other)
    return write_buffer[0][0]


@pytest.mark.parametrize('case', [
    'self', 'token1', 'delegation', 'approval', 'approval_token1', 'approval_after', 'internal',
])
def test_uniswap_v3_self_call(mint_events, base_accounts, case):
    """Both payments fund the new NFT, with an existing internal spend taking precedence."""
    deposits = [e for e in mint_events if e.event_type == HistoryEventType.DEPOSIT]
    assert [e.asset for e in deposits] == [A_ETH, Asset(USDC_IDENTIFIER_BASE)]
    for deposit in deposits:
        assert deposit.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
        assert deposit.amount == ONE
        assert deposit.location_label == base_accounts[0]
        assert deposit.counterparty == CPT_UNISWAP_V3
        assert deposit.extra_data == {'liquidity_pool': True}
    assert deposits[0].address == UNISWAP_V3_NFT_MANAGER
    assert deposits[0].notes == 'Deposit 1 ETH to Uniswap V3 LP 42'
    nft, = [e for e in mint_events if e.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED]
    assert nft.notes == 'Create Uniswap V3 LP with id 42'
    informational = [
        e.event_subtype for e in mint_events if e.event_type == HistoryEventType.INFORMATIONAL
    ]
    assert informational == (
        [HistoryEventSubType.DELEGATE] if case == 'delegation' else
        [HistoryEventSubType.APPROVE] if case.startswith('approval') else []
    )
    assert [e.event_type for e in mint_events if e.event_subtype == HistoryEventSubType.NONE] == (
        [HistoryEventType.TRANSACTION_TO_SELF] if case == 'internal' else []
    )


@pytest.mark.parametrize('case', [
    'unknown', 'pool', 'recipient', 'wrap', 'batch', 'value', 'payment', 'duplicate_wrap',
    'extra_transfer', 'approval_owner', 'approval_spender', 'approval_token', 'one_sided',
    'incomplete_mint',
])
def test_uniswap_v3_preserves_self_transfer(mint_events, base_accounts, case):
    """Incomplete or ambiguous mint evidence must leave the native self-transfer intact."""
    native, = [
        e for e in mint_events if e.asset == A_ETH and e.event_subtype != HistoryEventSubType.FEE
    ]
    assert native.event_type == HistoryEventType.TRANSACTION_TO_SELF
    assert native.event_subtype == HistoryEventSubType.NONE
    assert native.address == native.location_label == base_accounts[0]
    assert native.counterparty is None
    assert native.extra_data is None
