from itertools import count
from typing import TYPE_CHECKING

import pytest
from eth_utils import keccak

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.base.modules.origin.constants import (
    CPT_ORIGIN,
    SUPER_OETH,
    SUPER_OETH_VAULT,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants.assets import A_WETH_BASE
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import ChainID, Timestamp
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.base.decoding.decoder import BaseTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('case', [
    'mint', 'old_selector', 'strategy_activity', 'wrong_vault', 'other_minter', 'other_token',
    'other_recipient', 'wrong_amount', 'no_payment', 'two_payments', 'no_mint', 'short_mint',
    'other_sender', 'other_call', 'other_destination', 'other_source', 'other_target',
    'amount_in_call', 'short_call', 'second_receipt',
])
def test_super_oeth_mint(
        database: DBHandler,
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """The vault mints before it collects payment. Require both legs for the same caller."""
    user = base_accounts[0]
    other = make_evm_address()
    weth = A_WETH_BASE.resolve_to_evm_token().evm_address
    amount = (3 * 10**18).to_bytes(32)
    if case == 'old_selector':
        data = (
            keccak(text='mint(address,uint256,uint256)')[:4] +
            address_to_bytes32(weth) + amount + bytes(32)
        )
    else:
        data = keccak(
            text='mintForStrategy(uint256)' if case == 'other_call' else 'mint(uint256)',
        )[:4] + ((4 * 10**18).to_bytes(32) if case == 'amount_in_call' else amount)

    transaction = L2WithL1FeesTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.BASE,
        timestamp=Timestamp(1_740_000_000),
        block_number=25_000_000,
        from_address=user,
        to_address=other if case == 'other_target' else SUPER_OETH_VAULT,
        value=0,
        gas=200_000,
        gas_price=1,
        gas_used=100_000,
        input_data=data[:4] if case == 'short_call' else data,
        nonce=0,
        l1_fee=0,
    )
    with database.user_write() as cursor:
        DBL2WithL1FeesTx(database).add_transactions(
            write_cursor=cursor,
            evm_transactions=[transaction],
            relevant_address=None,
        )

    logs: list[EvmTxReceiptLog] = []
    if case != 'no_mint':
        logs.append(EvmTxReceiptLog(
            log_index=0,
            address=other if case == 'wrong_vault' else SUPER_OETH_VAULT,
            topics=[keccak(text='Mint(address,uint256)')],
            data=address_to_bytes32(other if case == 'other_minter' else user) + (
                amount if case != 'short_mint' else b''
            ),
        ))
    if case == 'strategy_activity':
        logs.append(EvmTxReceiptLog(
            log_index=1,
            address=SUPER_OETH_VAULT,
            topics=[keccak(text='Mint(address,uint256)')],
            data=address_to_bytes32(other) + amount,
        ))

    indices = count(2)

    def transfer(
            token: ChecksumEvmAddress,
            sender: ChecksumEvmAddress,
            recipient: ChecksumEvmAddress,
            value: bytes,
    ) -> EvmTxReceiptLog:
        return EvmTxReceiptLog(
            log_index=next(indices),
            address=token,
            topics=[
                ERC20_OR_ERC721_TRANSFER,
                address_to_bytes32(sender),
                address_to_bytes32(recipient),
            ],
            data=value,
        )

    token = Asset(SUPER_OETH).resolve_to_evm_token().evm_address
    logs.append(transfer(
        weth if case == 'other_token' else token,
        other if case == 'other_source' else ZERO_ADDRESS,
        other if case == 'other_recipient' else user,
        amount,
    ))
    if case == 'second_receipt':
        logs.append(transfer(token, ZERO_ADDRESS, user, amount))
    if case != 'no_payment':
        logs.append(transfer(
            weth,
            other if case == 'other_sender' else user,
            other if case == 'other_destination' else SUPER_OETH_VAULT,
            (2 * 10**18).to_bytes(32) if case == 'wrong_amount' else amount,
        ))
    if case == 'two_payments':
        logs.append(transfer(weth, user, SUPER_OETH_VAULT, amount))

    events = [event for event in base_transaction_decoder.decode_transaction_without_persistence(
        transaction=transaction,
        tx_receipt=EvmTxReceipt(
            tx_hash=transaction.tx_hash,
            chain_id=ChainID.BASE,
            contract_address=None,
            status=True,
            tx_type=2,
            logs=logs,
        ),
    ) if event.counterparty != CPT_GAS]
    if case not in ('mint', 'old_selector', 'strategy_activity'):
        if case in ('no_payment', 'other_sender', 'other_recipient'):
            assert len(events) == 1
        elif case in ('two_payments', 'second_receipt'):
            assert len(events) == 3
        else:
            assert len(events) == 2
        assert all(
            event.counterparty is None and event.event_subtype == HistoryEventSubType.NONE
            for event in events
        )
        return

    deposit, receipt = events
    # Keep both original slots so saved edits at those indices cannot get duplicates.
    assert (deposit.sequence_index, receipt.sequence_index) == (3, 4)
    assert deposit.event_type == HistoryEventType.DEPOSIT
    assert deposit.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
    assert deposit.asset == A_WETH_BASE
    assert deposit.address == SUPER_OETH_VAULT
    assert deposit.notes == 'Deposit 3 WETH into the Origin Super OETH vault'
    assert receipt.event_type == HistoryEventType.RECEIVE
    assert receipt.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
    assert receipt.asset.identifier == SUPER_OETH
    assert receipt.address == ZERO_ADDRESS
    assert receipt.notes == 'Receive 3 superOETHb from the Origin Super OETH vault'
    for event in events:
        assert event.amount == FVal(3)
        assert event.counterparty == CPT_ORIGIN
        assert event.location_label == user
