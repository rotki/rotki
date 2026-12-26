from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from eth_utils import keccak

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants.assets import A_DAI, A_SNX, A_SUSD
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import ChainID, Timestamp
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('case', [
    'sell', 'buy', 'settled', 'wrong_proxy', 'wrong_topic', 'missing_topic', 'short_data',
    'different_account', 'different_recipient', 'wrong_source', 'wrong_destination',
    'wrong_burn_amount', 'wrong_mint_amount', 'no_burn', 'no_mint', 'duplicate_burn',
    'duplicate_mint', 'ordinary_send', 'ordinary_receive', 'unknown_key',
])
def test_synthetix_exchange(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Match both user transfers using the final exchange amounts, excluding fee pool issuance."""
    user, other = ethereum_accounts[0], make_evm_address()
    proxy = A_SNX.resolve_to_evm_token().evm_address
    seth = Asset('eip155:1/erc20:0x5e74C9036fb86BD7eCdcb084a0673EFc32eA31cb')
    if case == 'buy':
        source, destination, spent, received = A_SUSD, seth, 3200, 2
    else:
        source, destination, spent, received = seth, A_SUSD, 2, 3200

    source_key = source.resolve_to_asset_with_symbol().symbol.encode().ljust(32, b'\x00')
    dest_key = destination.resolve_to_asset_with_symbol().symbol.encode().ljust(32, b'\x00')
    transaction = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(1_650_000_000)),
        from_address=user,
        to_address=proxy,
        value=0,
        input_data=(
            keccak(text='exchange(bytes32,uint256,bytes32)')[:4] + source_key +
            ((3 if case == 'settled' else spent) * 10**18).to_bytes(32) + dest_key
        ),
    )
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [transaction], relevant_address=user)

    logs: list[EvmTxReceiptLog] = []

    def transfer(
            asset: Asset,
            sender: ChecksumEvmAddress,
            recipient: ChecksumEvmAddress,
            amount: int,
    ) -> None:
        logs.append(EvmTxReceiptLog(
            log_index=len(logs),
            address=asset.resolve_to_evm_token().evm_address,
            topics=[
                ERC20_OR_ERC721_TRANSFER,
                address_to_bytes32(sender),
                address_to_bytes32(recipient),
            ],
            data=(amount * 10**18).to_bytes(32),
        ))

    if case != 'no_burn':
        transfer(
            A_DAI if case == 'wrong_source' else source,
            user,
            other if case == 'ordinary_send' else ZERO_ADDRESS,
            spent + 1 if case == 'wrong_burn_amount' else spent,
        )
    if case == 'duplicate_burn':
        transfer(source, user, ZERO_ADDRESS, spent)
    if case != 'no_mint':
        transfer(
            A_DAI if case == 'wrong_destination' else destination,
            other if case == 'ordinary_receive' else ZERO_ADDRESS,
            user,
            received + 1 if case == 'wrong_mint_amount' else received,
        )
    if case == 'duplicate_mint':
        transfer(destination, ZERO_ADDRESS, user, received)

    transfer(A_SUSD, ZERO_ADDRESS, other, 1)
    topics = [keccak(
        text='Unsupported()' if case == 'wrong_topic' else
        'SynthExchange(address,bytes32,uint256,bytes32,uint256,address)',
    )]
    if case != 'missing_topic':
        topics.append(address_to_bytes32(other if case == 'different_account' else user))

    logs.append(EvmTxReceiptLog(
        log_index=len(logs),
        address=other if case == 'wrong_proxy' else proxy,
        topics=topics,
        data=(
            (bytes(32) if case == 'unknown_key' else source_key) +
            (spent * 10**18).to_bytes(32) + dest_key + (received * 10**18).to_bytes(32) +
            (b'' if case == 'short_data' else address_to_bytes32(
                other if case == 'different_recipient' else user,
            ))
        ),
    ))
    gas, *events = ethereum_transaction_decoder.decode_transaction_without_persistence(
        transaction=transaction,
        tx_receipt=EvmTxReceipt(
            tx_hash=transaction.tx_hash,
            chain_id=ChainID.ETHEREUM,
            contract_address=None,
            status=True,
            tx_type=2,
            logs=logs,
        ),
    )
    assert gas.counterparty == CPT_GAS
    if case not in ('sell', 'buy', 'settled'):
        if case in ('no_burn', 'no_mint'):
            assert len(events) == 1
        elif case in ('duplicate_burn', 'duplicate_mint'):
            assert len(events) == 3
        else:
            assert len(events) == 2
        assert all(
            event.counterparty is None and event.event_subtype == HistoryEventSubType.NONE
            for event in events
        )
        return

    spend, receipt = events
    for event in events:
        assert isinstance(event, EvmSwapEvent)
        assert event.event_type == HistoryEventType.TRADE
        assert event.location_label == user
        assert event.counterparty == 'synthetix'
        assert event.address == proxy

    assert receipt.sequence_index == spend.sequence_index + 1
    assert spend.event_subtype == HistoryEventSubType.SPEND
    assert spend.asset == source
    assert spend.amount == FVal(spent)
    assert spend.notes == f'Swap {spent} {source.resolve_to_asset_with_symbol().symbol} in Synthetix'  # noqa: E501
    assert receipt.event_subtype == HistoryEventSubType.RECEIVE
    assert receipt.asset == destination
    assert receipt.amount == FVal(received)
    assert receipt.notes == f'Receive {received} {destination.resolve_to_asset_with_symbol().symbol} from Synthetix swap'  # noqa: E501
