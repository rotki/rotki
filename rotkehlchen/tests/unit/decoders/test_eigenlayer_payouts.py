from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    BEACON_ETH_STRATEGY,
    CPT_EIGENLAYER,
    DELAYED_WITHDRAWALS_CLAIMED,
    EIGENLAYER_DELEGATION,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
    RESTAKED_BEACON_CHAIN_ETH_WITHDRAWN,
    SLASHING_WITHDRAWAL_COMPLETED,
    WITHDRAWAL_COMPLETED,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.decoder import EigenlayerDecoder
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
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


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('case', [
    'same_amount', 'missing', 'already_classified', 'reward', 'empty', 'truncated', 'repeated',
    'anonymous', 'bad_padding',
])
def test_eigenlayer_delayed_claim(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """A claim belongs to the router's own receipt, even with other ETH in the same call."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    user, other = ethereum_accounts
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(2))
    router = EIGENPOD_DELAYED_WITHDRAWAL_ROUTER
    claim = EvmTxReceiptLog(
        log_index=10,
        address=router,
        topics=[] if case == 'anonymous' else [DELAYED_WITHDRAWALS_CLAIMED],
        data=(
            (b'\x01' + address_to_bytes32(user)[1:] if case == 'bad_padding' else address_to_bytes32(user)) +  # noqa: E501
            (0 if case == 'empty' else 2 * 10**18).to_bytes(32) +
            (b'' if case == 'truncated' else (1).to_bytes(32))
        ),
    )
    receipts = [
        make_evm_event(
            tx.timestamp, HistoryEventType.RECEIVE, amount, location_label=account,
            tx_ref=tx.tx_hash, address=sender, sequence_index=i,
        ) for i, (account, sender, amount) in enumerate((
            (user, make_evm_address(), '2'), (other, router, '2'), (user, router, '1'),
        ))
    ]
    if case != 'missing':
        receipts.append(make_evm_event(
            tx.timestamp, HistoryEventType.RECEIVE, '2',
            HistoryEventSubType.REWARD if case == 'reward' else HistoryEventSubType.NONE,
            location_label=user, address=router, tx_ref=tx.tx_hash, sequence_index=3,
            counterparty='other' if case == 'already_classified' else None,
        ))
    if case == 'repeated':
        receipts.append(make_evm_event(
            tx.timestamp, HistoryEventType.RECEIVE, '2', sequence_index=4,
            location_label=user, address=router, tx_ref=tx.tx_hash,
        ))
    before = [event.serialize() for event in receipts]
    with patch('rotkehlchen.chain.ethereum.modules.eigenlayer.decoder.log.error') as error:
        ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
            tx_log=claim, transaction=tx, action_items=[], all_logs=[claim],
            decoded_events=receipts,
        ), strict=True)

    if case in ('same_amount', 'repeated'):
        error.assert_not_called()
        receipt = receipts.pop(3)
        before.pop(3)
        assert receipt.event_type == HistoryEventType.TRANSFER
        assert receipt.event_subtype == HistoryEventSubType.NONE
        assert receipt.counterparty == CPT_EIGENLAYER
        assert receipt.notes == 'Withdraw 2 ETH from Eigenlayer delayed withdrawals'
        assert receipt.location_label == user and receipt.address == router
        assert receipt.extra_data == {'delayed_withdrawals_completed': 1}
    elif case in ('empty', 'anonymous', 'bad_padding', 'truncated'):
        error.assert_not_called()
    elif case == 'missing':
        error.assert_called_once()

    assert [event.serialize() for event in receipts] == before


@pytest.mark.parametrize('number_of_eth_accounts', [2])
@pytest.mark.parametrize('queued', [True, False])
@pytest.mark.parametrize('post_slashing', [True, False])
@pytest.mark.parametrize('case', [
    'paid', 'no_receipt', 'classified', 'separate_completion', 'missing_log', 'wrong_recipient',
    'truncated', 'another_user', 'bad_padding', 'known_other_pod', 'anonymous', 'short_root',
])
def test_eigenlayer_beacon_claim(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        queued: bool,
        post_slashing: bool,
        case: str,
) -> None:
    """Use the pod's payout within this completion, with or without a known queue event."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    user, other = ethereum_accounts
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=Timestamp(2)),
        from_address=user,
        to_address=EIGENLAYER_DELEGATION,
    )
    completion = EvmTxReceiptLog(
        log_index=5,
        address=EIGENLAYER_DELEGATION,
        topics=[SLASHING_WITHDRAWAL_COMPLETED if post_slashing else WITHDRAWAL_COMPLETED],
        data=(1).to_bytes(32),
    )
    if queued:
        queue = make_evm_event(
            Timestamp(1), HistoryEventType.INFORMATIONAL, '0', HistoryEventSubType.REMOVE_ASSET,
            location_label=user, address=EIGENLAYER_DELEGATION, counterparty=CPT_EIGENLAYER,
        )
        queue.extra_data = {
            'amount': '3' if post_slashing else '2',
            'withdrawer': user,
            'withdrawal_root': '0x' + completion.data.hex(),
            'strategy': BEACON_ETH_STRATEGY,
        }
        with database.user_write() as cursor:
            DBHistoryEvents(database).add_history_event(write_cursor=cursor, event=queue)

    if case == 'anonymous':
        completion = replace(completion, topics=[])
    elif case == 'short_root':
        completion = replace(completion, data=completion.data[1:])

    logs = [completion]
    pod = make_evm_address()
    if case == 'known_other_pod':
        assert isinstance(decoder := ethereum_transaction_decoder.decoders['Eigenlayer'], EigenlayerDecoder)  # noqa: E501
        decoder.eigenpod_owner_mapping = {pod: other}

    if case != 'missing_log':
        logs.append(EvmTxReceiptLog(
            log_index=7 if post_slashing else 3,
            address=pod,
            topics=[
                RESTAKED_BEACON_CHAIN_ETH_WITHDRAWN,
                b'\x01' + address_to_bytes32(user)[1:] if case == 'bad_padding' else
                address_to_bytes32(other if case in ('wrong_recipient', 'another_user') else user),
            ],
            data=(2 * 10**18).to_bytes(31 if case == 'truncated' else 32),
        ))
    if case == 'separate_completion':
        logs.append(replace(
            completion, log_index=6 if post_slashing else 4, data=(2).to_bytes(32),
        ))
    receipts = [
        make_evm_event(
            tx.timestamp, HistoryEventType.RECEIVE, amount, location_label=account,
            tx_ref=tx.tx_hash, address=sender, sequence_index=i,
        ) for i, (account, sender, amount) in enumerate((
            (user, make_evm_address(), '2'), (user, pod, '1'),
        ))
    ]
    if case != 'no_receipt':
        receipts.append(make_evm_event(
            tx.timestamp, HistoryEventType.RECEIVE, '2', sequence_index=2,
            location_label=other if case == 'another_user' else user,
            address=pod, tx_ref=tx.tx_hash,
            counterparty='other' if case == 'classified' else None,
        ))
    before = [event.serialize() for event in receipts]
    output = ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
        tx_log=completion, transaction=tx, action_items=[],
        all_logs=sorted(logs, key=lambda x: x.log_index), decoded_events=receipts,
    ), strict=True)
    if case in ('anonymous', 'short_root'):
        assert not output.events
        assert [event.serialize() for event in receipts] == before
        return

    assert output.events is not None
    info, = output.events
    assert info.event_type == HistoryEventType.INFORMATIONAL
    if (
        case == 'paid' or
        (case == 'another_user' and not queued) or
        (case == 'known_other_pod' and not post_slashing)
    ):
        receipt = receipts.pop()
        before.pop()
        assert receipt.event_type == HistoryEventType.TRANSFER
        assert receipt.event_subtype == HistoryEventSubType.NONE
        assert receipt.counterparty == CPT_EIGENLAYER
        assert receipt.notes == 'Withdraw 2 ETH from Eigenlayer'
        assert receipt.address == pod
        assert receipt.location_label == (other if case == 'another_user' else user)
        assert info.notes == 'Complete eigenlayer withdrawal of ETH'
    elif queued and case in ('no_receipt', 'classified'):
        assert info.notes == 'Complete eigenlayer withdrawal of ETH'
    elif queued and case in (
        'separate_completion', 'missing_log', 'wrong_recipient', 'another_user', 'truncated',
        'bad_padding', 'known_other_pod',
    ):
        assert info.notes == 'Complete eigenlayer withdrawal of ETH as shares'

    assert [event.serialize() for event in receipts] == before
