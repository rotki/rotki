from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode as encode_abi

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    BEACON_ETH_STRATEGY,
    CPT_EIGENLAYER,
    EIGENLAYER_DELEGATION,
    SLASHING_WITHDRAWAL_COMPLETED,
    SLASHING_WITHDRAWAL_QUEUED,
    WITHDRAWAL_COMPLETED,
    WITHDRAWAL_STRUCT,
)
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_WETH
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import Timestamp
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('beacon_idx', [0, 1, 2, None])
def test_eigenlayer_strategy_order(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        beacon_idx: int | None,
) -> None:
    """A single queue log can include ETH and multiple tokens in any order."""
    decoder = ethereum_transaction_decoder
    with database.conn.read_ctx() as cursor:
        decoder.base.refresh_tracked_accounts(cursor)

    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(2)),
        from_address=(owner := ethereum_accounts[0]),
        to_address=EIGENLAYER_DELEGATION,
    )
    strategies = [make_evm_address(), make_evm_address()]
    shares = [2 * 10**18, 3 * 10**18]
    assets = [A_DAI, A_WETH]
    amounts = ['4', '6']
    calls = [
        data
        for token, amount in zip(assets, amounts, strict=True)
        for data in (
            address_to_bytes32(token.resolve_to_evm_token().evm_address),
            (int(amount) * 10**18).to_bytes(32),
        )
    ]
    if beacon_idx is not None:
        strategies.insert(beacon_idx, BEACON_ETH_STRATEGY)
        shares.insert(beacon_idx, 10**18)
        assets.insert(beacon_idx, A_ETH)
        amounts.insert(beacon_idx, '1')

    queue = EvmTxReceiptLog(
        log_index=3,
        address=EIGENLAYER_DELEGATION,
        topics=[SLASHING_WITHDRAWAL_QUEUED],
        data=encode_abi(
            types=['bytes32', WITHDRAWAL_STRUCT, 'uint256[]'],
            args=[(1).to_bytes(32), (owner, make_evm_address(), owner, 2, 1, strategies, shares), shares],  # noqa: E501
        ),
    )
    decoder.base.reset_sequence_counter(EvmTxReceipt(
        tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
        status=True, tx_type=2, logs=[queue, following := replace(queue, log_index=4)],
    ))
    with patch.object(decoder.evm_inquirer, 'multicall', return_value=calls) as multicall:
        decoder.decode_by_address_rules(context := DecoderContext(
            tx_log=queue, transaction=tx, action_items=[], all_logs=[queue, following],
            decoded_events=[],
        ), strict=True)

    multicall.assert_called_once()
    events = context.decoded_events
    assert [event.asset for event in events] == assets
    for event, units, strategy in zip(events, amounts, strategies, strict=True):
        assert event.extra_data is not None
        assert event.extra_data['amount'] == units
        assert event.extra_data['strategy'] == strategy
    assert [event.sequence_index for event in events] == list(range(3, 3 + len(strategies)))
    assert decoder.base.get_sequence_index(following) == 3 + len(strategies)
    with database.user_write() as cursor:
        event_db = DBHistoryEvents(database)
        for event in events:
            assert event_db.add_history_event(write_cursor=cursor, event=event) is not None


@pytest.mark.parametrize('payout', ['shares', 'before', 'after'])
@pytest.mark.parametrize('already_matched', [0, 1, 2])
def test_eigenlayer_complete_multiple_strategies(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        payout: str,
        already_matched: int,
) -> None:
    """One completed root consumes every queue row, even when re-decoding old completions."""
    user = ethereum_accounts[0]
    decoder = ethereum_transaction_decoder
    event_db = DBHistoryEvents(database)
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(2)),
        from_address=user,
        to_address=EIGENLAYER_DELEGATION,
    )
    completion = EvmTxReceiptLog(
        log_index=5,
        address=EIGENLAYER_DELEGATION,
        topics=[WITHDRAWAL_COMPLETED if payout == 'before' else SLASHING_WITHDRAWAL_COMPLETED],
        data=(1).to_bytes(32),
    )
    logs = [completion]
    receipts, ids = [], []
    queue_hash = make_evm_tx_hash()
    with database.user_write() as cursor:
        for i, asset in enumerate((A_DAI, A_WETH, A_DAI)):
            queue = make_evm_event(
                Timestamp(1), HistoryEventType.INFORMATIONAL, '0',
                HistoryEventSubType.REMOVE_ASSET,
                asset=asset, location_label=user, address=EIGENLAYER_DELEGATION,
                counterparty=CPT_EIGENLAYER, sequence_index=i, tx_ref=queue_hash,
            )
            queue.extra_data = {
                'amount': '1',
                'withdrawer': user,
                'withdrawal_root': '0x' + (completion.data if i < 2 else (2).to_bytes(32)).hex(),
                'strategy': (strategy := make_evm_address()),
            }
            if i < already_matched:
                queue.extra_data['completed'] = True
            ids.append(event_db.add_history_event(write_cursor=cursor, event=queue))
            if i == 2:
                continue  # another root
            if payout == 'before':
                receipts.append(make_evm_event(
                    tx.timestamp, HistoryEventType.RECEIVE, '1', asset=asset,
                    location_label=user, address=strategy, tx_ref=tx.tx_hash, sequence_index=i,
                ))
            if payout != 'shares':
                logs.append(EvmTxReceiptLog(
                    log_index=6 + i if payout == 'after' else 3 + i,
                    address=asset.resolve_to_evm_token().evm_address,
                    topics=[
                        ERC20_OR_ERC721_TRANSFER,
                        address_to_bytes32(strategy),
                        address_to_bytes32(user),
                    ],
                    data=(10**18).to_bytes(32),
                ))

    logs.sort(key=lambda entry: entry.log_index)
    decoder.base.reset_sequence_counter(EvmTxReceipt(
        tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
        status=True, tx_type=2, logs=logs,
    ))
    output = decoder.decode_by_address_rules(context := DecoderContext(
        tx_log=completion, transaction=tx, action_items=[], all_logs=logs,
        decoded_events=receipts,
    ), strict=True)
    for i, identifier in enumerate(ids):
        assert identifier is not None
        row = event_db.get_evm_event_by_identifier(identifier)
        assert row is not None and row.extra_data is not None
        assert row.extra_data.get('completed', False) is (i < 2)
    assert output.events is not None
    assert [event.asset for event in output.events] == [A_DAI, A_WETH]
    assert [event.sequence_index for event in output.events] == [5, 6]
    suffix = ' as shares' if payout == 'shares' else ''
    for event, symbol in zip(output.events, ('DAI', 'WETH'), strict=True):
        assert event.extra_data == {'matched': True}
        assert event.notes == f'Complete eigenlayer withdrawal of {symbol}{suffix}'
    if payout == 'after':
        assert [action.asset for action in context.action_items] == [A_DAI, A_WETH]
        for action in context.action_items:
            assert action.to_event_type == HistoryEventType.WITHDRAWAL
            assert action.to_event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
            assert action.to_counterparty == CPT_EIGENLAYER
    else:
        assert context.action_items == []
    for event in receipts:
        assert event.event_type == HistoryEventType.WITHDRAWAL
        assert event.event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        assert event.counterparty == CPT_EIGENLAYER


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('case', [
    'same_amount', 'recipient', 'next_root', 'previous_root', 'earlier_recipient',
    'anonymous', 'short_payment', 'two_payments', 'external', 'partial',
])
def test_eigenlayer_batched_payouts(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Only a payment from this strategy to this withdrawer can complete the token leg."""
    user, other = ethereum_accounts
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(2)),
        from_address=user, to_address=EIGENLAYER_DELEGATION, value=0,
    )
    completion = EvmTxReceiptLog(
        log_index=5,
        address=EIGENLAYER_DELEGATION,
        topics=[WITHDRAWAL_COMPLETED if case in ('previous_root', 'earlier_recipient') else SLASHING_WITHDRAWAL_COMPLETED],  # noqa: E501
        data=(1).to_bytes(32),
    )
    strategy = make_evm_address()
    recipient = make_evm_address() if case == 'external' else user
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [tx], relevant_address=None)
        for i in range(2 if case in ('two_payments', 'partial') else 1):
            queue = make_evm_event(
                Timestamp(1), HistoryEventType.INFORMATIONAL, '0',
                HistoryEventSubType.REMOVE_ASSET, asset=A_DAI, location_label=user,
                address=EIGENLAYER_DELEGATION,
                counterparty=CPT_EIGENLAYER, sequence_index=i,
            )
            queue.extra_data = {
                'amount': '1', 'withdrawer': recipient,
                'strategy': make_evm_address() if case == 'partial' and i == 0 else strategy,
                'withdrawal_root': '0x' + completion.data.hex(),
            }
            DBHistoryEvents(database).add_history_event(write_cursor=cursor, event=queue)

    payment = EvmTxReceiptLog(
        log_index=2 if case in ('previous_root', 'earlier_recipient') else 8,
        address=A_DAI.resolve_to_evm_token().evm_address,
        topics=[
            ERC20_OR_ERC721_TRANSFER,
            address_to_bytes32(strategy),
            address_to_bytes32(other if case in ('recipient', 'earlier_recipient') else recipient),
        ],
        data=(10**18).to_bytes(32),
    )
    logs = [completion, payment]
    if case == 'same_amount':
        logs.append(replace(
            payment, log_index=7,
            topics=[payment.topics[0], address_to_bytes32(make_evm_address()), payment.topics[2]],
        ))
    elif case in ('next_root', 'previous_root'):
        logs.append(replace(
            completion, log_index=6 if case == 'next_root' else 4, data=(2).to_bytes(32),
        ))
    elif case in ('anonymous', 'short_payment'):
        logs.append(replace(
            payment, log_index=7, topics=[] if case == 'anonymous' else payment.topics, data=b'',
        ))
    elif case == 'two_payments':
        logs.append(replace(payment, log_index=9, data=(2 * 10**18).to_bytes(32)))

    decoded = ethereum_transaction_decoder.decode_transaction_without_persistence(
        transaction=tx, tx_receipt=EvmTxReceipt(
            tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
            status=True, tx_type=2, logs=sorted(logs, key=lambda entry: entry.log_index),
        ),
    )
    paid = [event for event in decoded if event.event_type == HistoryEventType.WITHDRAWAL]
    if case in ('recipient', 'earlier_recipient', 'next_root', 'previous_root'):
        assert paid == []
        assert any(
            event.notes == 'Complete eigenlayer withdrawal of DAI as shares' for event in decoded
        )
    elif case == 'external':
        assert paid == []
        assert any(event.notes == 'Complete eigenlayer withdrawal of DAI' for event in decoded)
    else:
        assert [event.notes for event in decoded if event.event_type == HistoryEventType.INFORMATIONAL] == [  # noqa: E501
            'Complete eigenlayer withdrawal of DAI',
        ] * (2 if case in ('partial', 'two_payments') else 1)
        assert [(event.address, event.location_label, str(event.amount)) for event in paid] == [
            (strategy, user, amount)
            for amount in (('1', '2') if case == 'two_payments' else ('1',))
        ]
