from dataclasses import asdict, replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.arbitrum_one.types import ArbitrumOneTransaction
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_APPROVE,
    ERC20_OR_ERC721_TRANSFER,
)
from rotkehlchen.chain.evm.decoding.gains_network.constants import CPT_GAINS_NETWORK, GAINS_VAULTS
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import asset_id_is_evm_token
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_ethereum_transaction, make_evm_tx_hash
from rotkehlchen.types import ChainID
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import SUPPORTED_CHAIN_IDS, ChecksumEvmAddress

pytestmark = [
    pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR1]]),
    pytest.mark.parametrize('polygon_pos_accounts', [[TEST_ADDR1]]),
    pytest.mark.parametrize('base_accounts', [[TEST_ADDR1]]),
]


@pytest.mark.parametrize(('chain', 'vault'), [
    (chain, vault) for chain, vaults in GAINS_VAULTS.items() for vault in vaults
])
@pytest.mark.parametrize('deposit', [True, False])
def test_gains_vault(
        database: DBHandler,
        blockchain: ChainsAggregator,
        chain: SUPPORTED_CHAIN_IDS,
        vault: ChecksumEvmAddress,
        deposit: bool,
) -> None:
    """Decode transfers and the vault log together, keeping approvals outside the pair."""
    decoder = blockchain.get_evm_manager(chain).transactions_decoder
    assert (underlying := asset_id_is_evm_token(GAINS_VAULTS[chain][vault])) is not None
    assert underlying[0] == chain
    asset = get_or_create_evm_token(
        userdb=database, evm_address=underlying[1], chain_id=chain,
        name='Example asset', symbol='ASSET', decimals=18,
    )
    share = get_or_create_evm_token(
        userdb=database, evm_address=vault, chain_id=chain,
        name='Example vault share', symbol='SHARE', decimals=asset.decimals,
    )
    assert asset.decimals is not None and share.decimals is not None
    amount = ((6 if deposit else 7) * 10**asset.decimals).to_bytes(32)
    shares = (5 * 10**share.decimals).to_bytes(32)
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        chain_id=chain, from_address=TEST_ADDR1, to_address=vault, value=0,
    )
    if chain == ChainID.BASE:
        tx = L2WithL1FeesTransaction(**asdict(tx), l1_fee=1)
    elif chain == ChainID.ARBITRUM_ONE:
        tx = ArbitrumOneTransaction(**asdict(tx), tx_type=0)

    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [tx], relevant_address=TEST_ADDR1)
        decoder.base.refresh_tracked_accounts(cursor)

    user, pool, zero = map(address_to_bytes32, (TEST_ADDR1, vault, ZERO_ADDRESS))
    logs = [
        EvmTxReceiptLog(
            log_index=0, address=asset.evm_address if deposit else vault,
            topics=[ERC20_OR_ERC721_TRANSFER, user, pool if deposit else zero],
            data=amount if deposit else shares,
        ),
    ]
    if deposit:
        logs.append(EvmTxReceiptLog(
            log_index=1, address=asset.evm_address, data=bytes(32),
            topics=[ERC20_OR_ERC721_APPROVE, user, pool],
        ))

    logs.extend([
        EvmTxReceiptLog(
            log_index=2, address=vault if deposit else asset.evm_address,
            topics=[ERC20_OR_ERC721_TRANSFER, zero if deposit else pool, user],
            data=shares if deposit else amount,
        ),
        EvmTxReceiptLog(
            log_index=3, address=vault, data=amount + shares,
            topics=[DEPOSIT_TOPIC if deposit else WITHDRAW_TOPIC_V3] + (
                [user, user] if deposit else [user, user, user]
            ),
        ),
    ])
    with patch.object(decoder.evm_inquirer, 'get_storage_at', return_value=bytes(32)) as storage:
        events = decoder.decode_transaction_without_persistence(
            transaction=tx,
            tx_receipt=EvmTxReceipt(
                tx_hash=tx.tx_hash, chain_id=chain, contract_address=None,
                status=True, tx_type=0, logs=logs,
            ),
            reload=False,
        )

    assert events[0].event_subtype == HistoryEventSubType.FEE
    spent, received = events[-2:]
    assert spent.counterparty == received.counterparty == CPT_GAINS_NETWORK
    storage.assert_not_called()  # No fallback beacon lookup for a known vault.
    assert spent.location_label == received.location_label == TEST_ADDR1
    assert (spent.amount, received.amount) == ((6, 5) if deposit else (5, 7))
    # Approval precedes the pair. Without one, the receipt has no log at index 1.
    assert [event.sequence_index for event in events] == ([0, 1, 2, 3] if deposit else [0, 1, 3])
    if deposit:
        assert len(events) == 4
        assert events[1].event_subtype == HistoryEventSubType.APPROVE
        assert events[1].counterparty is None
        assert events[1].address == vault and events[1].amount == 0
        assert events[1].sequence_index < spent.sequence_index
        assert spent.asset == asset and received.asset == share
        assert spent.event_type == HistoryEventType.DEPOSIT
        assert spent.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
        assert received.event_type == HistoryEventType.RECEIVE
        assert received.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
        assert spent.notes == f'Deposit 6 {asset.symbol} in Gains Network'
        assert received.notes == f'Receive 5 {share.symbol} from Gains Network'
    else:
        assert len(events) == 3
        assert spent.asset == share and received.asset == asset
        assert spent.event_type == HistoryEventType.SPEND
        assert spent.event_subtype == HistoryEventSubType.RETURN_WRAPPED
        assert received.event_type == HistoryEventType.WITHDRAWAL
        assert received.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
        assert spent.notes == f'Return 5 {share.symbol} to Gains Network'
        assert received.notes == f'Withdraw 7 {asset.symbol} from Gains Network'
