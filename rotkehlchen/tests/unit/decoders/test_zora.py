from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC1155_TRANSFER_SINGLE
from rotkehlchen.chain.evm.decoding.zora.constants import (
    CPT_ZORA,
    ZORA_TIMED_SALE_REWARDS,
    ZORA_TIMED_SALE_STRATEGY,
)
from rotkehlchen.chain.evm.l2_with_l1_fees.types import L2WithL1FeesTransaction
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.l2withl1feestx import DBL2WithL1FeesTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_OPTIMISM
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.optimism import OPTIMISM_MAINNET_NODE
from rotkehlchen.types import (
    ChainID,
    EvmInternalTransaction,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.hexbytes import hexstring_to_bytes
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.optimism.manager import OptimismManager
    from rotkehlchen.chain.optimism.node_inquirer import OptimismInquirer
    from rotkehlchen.types import ChecksumEvmAddress

COLLECTION: Final = string_to_evm_address('0x5D1E1A5Cdd95f68ff18D78242C252F6cEAa4538B')
MINT_PRICE: Final = 111000000000000


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('optimism_manager_connect_at_start', [(OPTIMISM_MAINNET_NODE,)])
@pytest.mark.parametrize('optimism_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_mint(
        optimism_inquirer: OptimismInquirer,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x86dc164a97bc11263a837ce4df77f86ae84ddf70e14c17d3a6d177c129a837a2')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=optimism_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1729778763000)),
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000000301124250238'),
        location_label=(user := optimism_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_OPTIMISM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('0.000111'),
        location_label=user,
        notes='Spend 0.000111 ETH to mint an NFT with id 2 on Zora',
        counterparty=CPT_ZORA,
        address=ZORA_TIMED_SALE_STRATEGY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_OPTIMISM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset(f'eip155:10/erc1155:{COLLECTION}/2'),
        amount=ONE,
        location_label=user,
        notes='Mint 1 Superchain with id 2 on Zora',
        counterparty=CPT_ZORA,
        address=ZORA_TIMED_SALE_STRATEGY,
    )]


def _transfer_log(
        log_index: int,
        operator: ChecksumEvmAddress,
        receiver: ChecksumEvmAddress,
        token_id: int,
        amount: int,
) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(
        log_index=log_index,
        address=COLLECTION,
        topics=[
            ERC1155_TRANSFER_SINGLE,
            address_to_bytes32(operator),
            address_to_bytes32(ZERO_ADDRESS),
            address_to_bytes32(receiver),
        ],
        data=token_id.to_bytes(32) + amount.to_bytes(32),
    )


def _decode_mints(
        optimism_manager: OptimismManager,
        payer: ChecksumEvmAddress,
        mints: list[tuple[ChecksumEvmAddress, int, int]],
        value: int,
        internal_payers: Sequence[ChecksumEvmAddress] = (),
        other_mints: Sequence[tuple[ChecksumEvmAddress, int, int]] = (),
) -> list[tuple]:
    """Decode a transaction of the payer with the given (receiver, token id, amount) mints and
    return what matters of its events, apart from the gas one. Each of the internal payers pays
    for a single unit in an internal transaction, as the smart wallets of a bundle do. The
    other mints are of the same collection, but not made by Zora, and are logged first."""
    database = optimism_manager.node_inquirer.database
    logs = [
        _transfer_log(index, make_evm_address(), receiver, token_id, amount)
        for index, (receiver, token_id, amount) in enumerate(other_mints)
    ]
    for receiver, token_id, amount in mints:
        get_or_create_evm_token(  # with a name, so that the contract is not asked for it
            userdb=database,
            evm_address=COLLECTION,
            chain_id=ChainID.OPTIMISM,
            token_kind=TokenKind.ERC1155,
            collectible_id=str(token_id),
            name='Punks',
            symbol='PNK',
        )
        rewards = b''.join(
            address_to_bytes32(make_evm_address()) + (reward * amount).to_bytes(32)
            for reward in (55500000000000, 11100000000000, 22200000000000, 11100000000000, 11100000000000)  # noqa: E501
        )
        logs += [_transfer_log(
            log_index=len(logs),
            operator=ZORA_TIMED_SALE_STRATEGY,
            receiver=receiver,
            token_id=token_id,
            amount=amount,
        ), EvmTxReceiptLog(
            log_index=len(logs) + 1,
            address=ZORA_TIMED_SALE_STRATEGY,
            topics=[
                ZORA_TIMED_SALE_REWARDS,
                address_to_bytes32(COLLECTION),
                hexstring_to_bytes(f'0x{token_id:064x}'),
            ],
            data=rewards,
        )]

    transaction = L2WithL1FeesTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.OPTIMISM,
        timestamp=Timestamp(1729778763),
        block_number=127090505,
        from_address=payer,
        to_address=ZORA_TIMED_SALE_STRATEGY,
        value=value,
        gas=300000,
        gas_price=1,
        gas_used=150000,
        input_data=b'',
        nonce=0,
        l1_fee=0,
    )
    with database.user_write() as write_cursor:
        DBL2WithL1FeesTx(database).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[transaction],
            relevant_address=None,
        )
        DBL2WithL1FeesTx(database).add_evm_internal_transactions(
            write_cursor=write_cursor,
            transactions=[EvmInternalTransaction(
                parent_tx_hash=transaction.tx_hash,
                chain_id=ChainID.OPTIMISM,
                trace_id=trace_id,
                from_address=internal_payer,
                to_address=ZORA_TIMED_SALE_STRATEGY,
                value=MINT_PRICE,
                gas=0,
                gas_used=0,
            ) for trace_id, internal_payer in enumerate(internal_payers)],
            relevant_address=None,
        )

    events = optimism_manager.transactions_decoder.decode_transaction_without_persistence(
        transaction,
        EvmTxReceipt(
            tx_hash=transaction.tx_hash,
            chain_id=ChainID.OPTIMISM,
            contract_address=None,
            status=True,
            tx_type=2,
            logs=logs,
        ),
        reload=False,
    )
    return [
        (x.event_type, x.event_subtype, x.amount, x.location_label, x.counterparty, x.notes)
        for x in events if x.counterparty != CPT_GAS
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address(), make_evm_address()]])
def test_mint_of_several(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """The price is of all the units of a mint"""
    user = optimism_accounts[0]
    assert _decode_mints(
        optimism_manager=optimism_manager,
        payer=user,
        mints=[(user, 7, 3)],
        value=MINT_PRICE * 3,
    ) == [
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, FVal('0.000333'), user, CPT_ZORA, 'Spend 0.000333 ETH to mint an NFT with id 7 on Zora'),  # noqa: E501
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, FVal(3), user, CPT_ZORA, 'Mint 3 Punks with id 7 on Zora'),  # noqa: E501
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address(), make_evm_address()]])
@pytest.mark.parametrize(('payer_tracked', 'receiver_tracked'), [
    (True, True), (True, False), (False, True),
])
def test_mint_for_another_account(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
        payer_tracked: bool,
        receiver_tracked: bool,
) -> None:
    """The payment and the NFT are not a swap if they are of different accounts"""
    payer = optimism_accounts[0] if payer_tracked else make_evm_address()
    receiver = optimism_accounts[1] if receiver_tracked else make_evm_address()
    spend = (HistoryEventType.SPEND, HistoryEventSubType.NONE, FVal('0.000111'), payer, CPT_ZORA, 'Spend 0.000111 ETH to mint an NFT with id 7 on Zora')  # noqa: E501
    mint = (HistoryEventType.MINT, HistoryEventSubType.NFT, ONE, receiver, CPT_ZORA, 'Mint 1 Punks with id 7 on Zora')  # noqa: E501
    assert _decode_mints(
        optimism_manager=optimism_manager,
        payer=payer,
        mints=[(receiver, 7, 1)],
        value=MINT_PRICE,
    ) == [spend] * payer_tracked + [mint] * receiver_tracked


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
def test_payment_of_another_amount_is_not_matched(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """The contract takes only the exact price, so another amount is not the payment"""
    events = _decode_mints(
        optimism_manager=optimism_manager,
        payer=(user := optimism_accounts[0]),
        mints=[(user, 7, 1)],
        value=MINT_PRICE * 2,
    )
    assert [(x[0], x[1], x[4]) for x in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.NONE, None),
        (HistoryEventType.MINT, HistoryEventSubType.NFT, CPT_ZORA),
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address(), make_evm_address()]])
def test_accounts_minting_in_the_same_bundle(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """Each account gets its own payment, although all the payments are of the same amount and
    the mints are logged in another order than the payments."""
    first, second = optimism_accounts
    assert _decode_mints(
        optimism_manager=optimism_manager,
        payer=make_evm_address(),
        mints=[(second, 8, 1), (first, 7, 1)],
        value=0,
        internal_payers=[first, second],
    ) == [
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, FVal('0.000111'), second, CPT_ZORA, 'Spend 0.000111 ETH to mint an NFT with id 8 on Zora'),  # noqa: E501
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, ONE, second, CPT_ZORA, 'Mint 1 Punks with id 8 on Zora'),  # noqa: E501
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, FVal('0.000111'), first, CPT_ZORA, 'Spend 0.000111 ETH to mint an NFT with id 7 on Zora'),  # noqa: E501
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, ONE, first, CPT_ZORA, 'Mint 1 Punks with id 7 on Zora'),  # noqa: E501
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address(), make_evm_address()]])
def test_mint_paid_by_others_in_a_bundle(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """A mint that an untracked account paid for does not take the payment of another mint"""
    gifted, buyer = optimism_accounts
    events = _decode_mints(
        optimism_manager=optimism_manager,
        payer=make_evm_address(),
        mints=[(gifted, 8, 1), (buyer, 7, 1)],
        value=0,
        internal_payers=[make_evm_address(), buyer],
    )
    assert {(x[0], x[1], x[3]) for x in events} == {
        (HistoryEventType.MINT, HistoryEventSubType.NFT, gifted),
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, buyer),
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, buyer),
    }


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('other_amount', [1, 3])
def test_unrelated_mint_of_the_same_token(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
        other_amount: int,
) -> None:
    """Paying for the mint of an untracked account is not linked to a mint of the same token
    that the payer got from elsewhere in the same transaction."""
    user = optimism_accounts[0]
    events = _decode_mints(
        optimism_manager=optimism_manager,
        payer=user,
        mints=[(make_evm_address(), 7, 1)],
        value=MINT_PRICE,
        other_mints=[(user, 7, other_amount)],
    )
    assert [(x[0], x[1], x[2], x[4]) for x in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.NONE, FVal('0.000111'), CPT_ZORA),
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, FVal(other_amount), None),
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
def test_zora_mint_after_another_mint_of_the_same_token(
        optimism_manager: OptimismManager,
        optimism_accounts: list[ChecksumEvmAddress],
) -> None:
    """Only the units that Zora minted are linked to the payment"""
    user = optimism_accounts[0]
    events = _decode_mints(
        optimism_manager=optimism_manager,
        payer=user,
        mints=[(user, 7, 1)],
        value=MINT_PRICE,
        other_mints=[(user, 7, 3)],
    )
    assert {(x[0], x[1], x[2], x[4]) for x in events} == {
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE, FVal(3), None),
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND, FVal('0.000111'), CPT_ZORA),
        (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, ONE, CPT_ZORA),
    }
