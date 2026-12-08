from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.lido.constants import (
    CPT_LIDO,
    LIDO_WITHDRAWAL_CLAIMED,
    LIDO_WITHDRAWAL_QUEUE,
    LIDO_WITHDRAWAL_REQUESTED,
)
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants.assets import A_ETH, A_STETH, A_WSTETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_ethereum_transaction,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    ChainID,
    EvmInternalTransaction,
    Location,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x4C49d4Bd6a571827B4A556a0e1e3071DA6231B9D']])
def test_lido_steth_staking(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x23a3ee601475424e91bdc0999a780afe57bf37cbcce6d1c09a4dfaaae1765451')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1710486191000)),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_str := '0.002846110430778206'),
            location_label=ethereum_accounts[0],
            notes=f'Burn {gas_str} ETH for gas',
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=Location.ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_ETH,
            amount=FVal(amount_deposited := '1.12137397'),
            location_label=ethereum_accounts[0],
            notes=f'Submit {amount_deposited} ETH to Lido',
            counterparty=CPT_LIDO,
            address=A_STETH.resolve_to_evm_token().evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=Location.ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_STETH,
            amount=FVal(amount_minted := '1.121373969999999999'),
            location_label=ethereum_accounts[0],
            notes=f'Receive {amount_minted} stETH in exchange for the deposited ETH',
            counterparty=CPT_LIDO,
            address=ZERO_ADDRESS,
            extra_data={'staked_eth': str(amount_deposited)},
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x4F243B4b795502AA5Cf562cB42EccD444c0321b0']])
def test_lido_wsteth_wrapping(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x21e291c980e6ca90b6b52bf13bc43c26bead4d3129bdbc463e140592294fe5bd')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1733619851000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_amount := '0.00117399752663733'),
        location_label=(user_address := ethereum_accounts[0]),
        notes=f'Burn {gas_amount} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=322,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_STETH,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke stETH spending approval of {user_address} by 0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0',  # noqa: E501
        address=A_WSTETH.resolve_to_evm_token().evm_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=323,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_STETH,
        amount=FVal(amount_steth := '26.235763844022460916'),
        location_label=user_address,
        notes=f'Wrap {amount_steth} stETH in {A_WSTETH.symbol_or_name()}',
        counterparty=CPT_LIDO,
        address=A_WSTETH.resolve_to_evm_token().evm_address,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=324,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=A_WSTETH,
        amount=FVal(amount_wsteth := '22.101307407211190709'),
        location_label=user_address,
        notes=f'Receive {amount_wsteth} wstETH after wrapping',
        counterparty=CPT_LIDO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize(('ethereum_accounts', 'tx_hash', 'token', 'amount', 'request_id'), [
    pytest.param(
        ['0x35fbE1f0cd9bcA9c395Fb09f726287e99B7BD6b0'],
        '0x6a2ba9eb75a00b0e7e12964d42ceb2387555a9f15f8fe20a1501db1da8fce196',
        A_WSTETH, '80.939898061351658262', '127360',
        id='wsteth_permit',
    ),
    pytest.param(
        ['0x3e94952843F83Ef45DD019Bc14ae4845D9eFDa6D'],
        '0x7dca381f47a761c850580bbc5f989e3c065d1056f1c78a25df6cdfe299d732df',
        A_STETH, '1.29', '127383',
        id='steth',
    ),
])
def test_lido_withdrawal_request(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        tx_hash: str,
        token: Asset,
        amount: str,
        request_id: str,
) -> None:
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=deserialize_evm_tx_hash(tx_hash),
    )
    deposit, nft = [event for event in events if event.counterparty == CPT_LIDO]
    assert (deposit.event_type, deposit.event_subtype, deposit.asset, deposit.amount) == (
        HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, token, FVal(amount),
    )
    assert deposit.address == LIDO_WITHDRAWAL_QUEUE
    assert deposit.location_label == ethereum_accounts[0]
    assert deposit.notes == f'Queue {amount} {token.symbol_or_name()} for withdrawal through Lido (request #{request_id})'  # noqa: E501
    assert (nft.event_type, nft.event_subtype, nft.amount) == (
        HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, FVal(1),
    )
    assert nft.asset.identifier == evm_address_to_identifier(
        address=LIDO_WITHDRAWAL_QUEUE,
        chain_id=ChainID.ETHEREUM,
        token_type=TokenKind.ERC721,
        collectible_id=request_id,
    )
    assert nft.address == ZERO_ADDRESS
    assert nft.location_label == ethereum_accounts[0]
    assert nft.notes == f'Receive Lido withdrawal request NFT #{request_id}'
    assert not any(event.asset == token and event.event_type == HistoryEventType.SPEND for event in events)  # noqa: E501


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x9d9c2b609F89beF4B1E5825409F01cE8444f6f97']])
def test_lido_withdrawal_claim(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=deserialize_evm_tx_hash('0xfc1e096e3af9e35c488a79d7edc3cdef62dbf4a3d6676db7d63bbb267b70edc4'),
        relevant_address=ethereum_accounts[0],
    )
    gas, nft, payout = events
    assert gas.counterparty == CPT_GAS
    assert (nft.event_type, nft.event_subtype, nft.amount) == (
        HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, FVal(1),
    )
    assert nft.asset.identifier == evm_address_to_identifier(
        address=LIDO_WITHDRAWAL_QUEUE,
        chain_id=ChainID.ETHEREUM,
        token_type=TokenKind.ERC721,
        collectible_id='125675',
    )
    assert nft.address == ZERO_ADDRESS
    assert nft.location_label == ethereum_accounts[0]
    assert nft.notes == 'Burn Lido withdrawal request NFT #125675'
    assert (payout.event_type, payout.event_subtype, payout.asset, payout.amount) == (
        HistoryEventType.WITHDRAWAL,
        HistoryEventSubType.REDEEM_WRAPPED,
        A_ETH,
        FVal(amount := '1.504702299067203498'),
    )
    assert payout.address == LIDO_WITHDRAWAL_QUEUE
    assert payout.location_label == ethereum_accounts[0]
    assert payout.notes == f'Claim {amount} ETH from Lido withdrawal request #125675'
    assert nft.counterparty == payout.counterparty == CPT_LIDO


def test_lido_batch_withdrawal_request(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Each queue log consumes the preceding token transfer, even for equal amounts."""
    user_address = ethereum_accounts[0]
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    transaction = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    events: list[EvmEvent] = []
    for request_id in (1, 2):
        events.append(deposit := make_ethereum_event(
            index=request_id * 2 - 1,
            tx_ref=transaction.tx_hash,
            event_type=HistoryEventType.SPEND,
            asset=A_WSTETH,
            location_label=user_address,
            address=LIDO_WITHDRAWAL_QUEUE,
        ))
        output = ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
            tx_log=EvmTxReceiptLog(
                log_index=request_id * 2,
                address=LIDO_WITHDRAWAL_QUEUE,
                topics=[
                    LIDO_WITHDRAWAL_REQUESTED,
                    request_id.to_bytes(32, 'big'),
                    (user_word := address_to_bytes32(user_address)),
                    user_word,
                ],
                data=(12 * 10**17).to_bytes(32, 'big') + (10**18 - 1).to_bytes(32, 'big'),
            ),
            transaction=transaction,
            decoded_events=events,
            all_logs=[],
            action_items=[],
        ))
        assert deposit.event_type == HistoryEventType.DEPOSIT
        assert deposit.amount == FVal(1)
        assert deposit.notes == (
            f'Queue 1 wstETH for withdrawal through Lido (request #{request_id})'
        )
        assert output.action_items[0].paired_events_data == ((deposit,), True)

    assert events[0].notes == 'Queue 1 wstETH for withdrawal through Lido (request #1)'


@pytest.mark.parametrize('ethereum_accounts', [['0x0000000000000000000000000000000000000001', '0x0000000000000000000000000000000000000002']])  # noqa: E501
@pytest.mark.parametrize('trace_count', [0, 1, 2])
def test_lido_batch_claim_to(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        trace_count: int,
) -> None:
    """Two equal payouts must be matched once each, including when a trace is missing."""
    owner, recipient = ethereum_accounts
    transaction = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        from_address=owner,
        to_address=LIDO_WITHDRAWAL_QUEUE,
        value=0,
    )
    logs: list[EvmTxReceiptLog] = []
    nfts = []
    raw_amount = 10**18
    for request_id in (1, 2):
        nfts.append(get_or_create_evm_token(
            userdb=database,
            evm_address=LIDO_WITHDRAWAL_QUEUE,
            chain_id=ChainID.ETHEREUM,
            token_kind=TokenKind.ERC721,
            collectible_id=str(request_id),
            name='Lido: stETH Withdrawal NFT',
            symbol='unstETH',
        ))
        logs.extend([EvmTxReceiptLog(
            log_index=len(logs),
            address=LIDO_WITHDRAWAL_QUEUE,
            topics=[
                LIDO_WITHDRAWAL_CLAIMED,
                (request_word := request_id.to_bytes(32, 'big')),
                (owner_word := address_to_bytes32(owner)),
                address_to_bytes32(recipient),
            ],
            data=raw_amount.to_bytes(32, 'big'),
        ), EvmTxReceiptLog(
            log_index=len(logs) + 1,
            address=LIDO_WITHDRAWAL_QUEUE,
            topics=[ERC20_OR_ERC721_TRANSFER, owner_word, bytes(32), request_word],
            data=b'',
        )])

    dbtx = DBEvmTx(database)
    with database.user_write() as cursor:
        dbtx.add_transactions(cursor, [transaction], relevant_address=owner)
        dbtx.add_evm_internal_transactions(cursor, [
            EvmInternalTransaction(
                parent_tx_hash=transaction.tx_hash,
                chain_id=ChainID.ETHEREUM,
                trace_id=idx,
                from_address=LIDO_WITHDRAWAL_QUEUE,
                to_address=recipient,
                value=raw_amount,
                gas=0,
                gas_used=0,
            ) for idx in range(trace_count)
        ], relevant_address=recipient)

    events, _, _ = ethereum_transaction_decoder._decode_transaction(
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
    gas, first_nft, first_payout, second_nft, second_payout = events
    assert gas.counterparty == CPT_GAS
    for request_id, (burn, payout, nft) in enumerate(
        zip((first_nft, second_nft), (first_payout, second_payout), nfts, strict=True),
        start=1,
    ):
        assert (burn.asset, burn.event_type, burn.event_subtype, burn.location_label) == (
            nft, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, owner,
        )
        assert (payout.asset, payout.event_type, payout.event_subtype, payout.location_label) == (
            A_ETH, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, recipient,
        )
        assert payout.amount == FVal(1)
        assert burn.counterparty == payout.counterparty == CPT_LIDO
        assert payout.notes == f'Claim 1 ETH from Lido withdrawal request #{request_id}'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x29eC7360170367F86F4e18dA8Cf232A9C108Dc60']])
def test_lido_wsteth_unwrapping(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x104e9b227fb672dd32f3b9bfca002eec783846a6e8787010f6c0f5579f111ef1')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1759185275000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_amount := '0.000030746884486906'),
        location_label=(user_address := ethereum_accounts[0]),
        notes=f'Burn {gas_amount} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=A_WSTETH,
        amount=FVal(amount_wsteth := '22.593785199529477044'),
        location_label=user_address,
        notes=f'Return {amount_wsteth} wstETH to be unwrapped',
        counterparty=CPT_LIDO,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=A_STETH,
        amount=FVal(amount_steth := '27.451978417858478677'),
        location_label=user_address,
        notes=f'Unwrap {amount_steth} stETH',
        counterparty=CPT_LIDO,
        address=A_WSTETH.resolve_to_evm_token().evm_address,
    )]
