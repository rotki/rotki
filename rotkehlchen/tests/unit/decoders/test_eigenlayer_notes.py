from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CHECKPOINT_FINALIZED,
    CPT_EIGENLAYER,
    DELAYED_WITHDRAWALS_CREATED,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
    EIGENPOD_MANAGER,
    FULL_WITHDRAWAL_REDEEMED,
    PARTIAL_WITHDRAWAL_REDEEMED,
    POD_DEPLOYED,
    POD_SHARES_UPDATED,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.decoder import EigenlayerDecoder
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.constants import ZERO
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress


def _request(owner: ChecksumEvmAddress, index: int, amount: int, position: int) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(
        log_index=index,
        address=EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
        topics=[DELAYED_WITHDRAWALS_CREATED],
        data=(
            address_to_bytes32(owner) * 2 + (amount * 10**18).to_bytes(32) + position.to_bytes(32)
        ),
    )


def _redemption(
        owner: ChecksumEvmAddress,
        pod: ChecksumEvmAddress,
        index: int,
        amount: int,
        full: bool = False,
) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(
        log_index=index,
        address=pod,
        topics=[
            FULL_WITHDRAWAL_REDEEMED if full else PARTIAL_WITHDRAWAL_REDEEMED,
            address_to_bytes32(owner),
        ],
        data=index.to_bytes(32) + (2).to_bytes(32) + (amount * 10**9).to_bytes(32),
    )


@pytest.mark.parametrize('known_pod', [True, False])
def test_eigenlayer_multiple_requests(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        known_pod: bool,
) -> None:
    """Each request has its own preceding redemptions. Full exits can also queue principal."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Eigenlayer'], EigenlayerDecoder)  # noqa: E501
    owner, pod = ethereum_accounts[0], make_evm_address()
    decoder.eigenpod_owner_mapping = {pod: owner} if known_pod else {}
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    logs = [
        _redemption(owner, pod, 1, 1),
        first := _request(owner, 2, 1, 0),
        _redemption(owner, pod, 3, 1),
        _redemption(owner, pod, 4, 2),
        _redemption(owner, pod, 5, 33, full=True),
        second := _request(owner, 6, 4, 1),
        third := _request(owner, 7, 2, 2),
    ]
    for request, position, amount, suffix in (
            (first, 0, 1, ' by processing 1 partial and 0 full beaconchain withdrawals'),
            (second, 1, 4, ' by processing 2 partial and 1 full beaconchain withdrawals'),
            (third, 2, 2, ''),
    ):
        result = ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
            tx_log=request, transaction=tx, action_items=[], all_logs=logs, decoded_events=[],
        ), strict=True)
        assert result.events is not None
        event, = result.events
        assert event.notes == f'Start a delayed withdrawal of {amount} ETH from Eigenlayer{suffix}'
        assert event.event_type == HistoryEventType.INFORMATIONAL
        assert event.event_subtype == HistoryEventSubType.NONE
        assert event.amount == amount
        assert event.counterparty == CPT_EIGENLAYER
        assert event.location_label == owner
        assert event.extra_data == {
            'recipient': owner, 'delayed_withdrawal_index': position,
        }


@pytest.mark.parametrize('case', [
    'prior_request', 'other_router', 'other_recipient', 'other_pod', 'unrelated_emitter',
    'amount_mismatch', 'extra_transfer', 'ambiguous', 'full_too_small', 'missing_topic',
    'short_data', 'anonymous', 'untracked', 'bad_request', 'empty', 'forwarded', 'recipient_only',
    'padded_owner', 'padded_recipient', 'empty_redemption',
])
def test_eigenlayer_request_scope(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Attach counts only if the matching logs support the current request."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Eigenlayer'], EigenlayerDecoder)  # noqa: E501
    owner = make_evm_address() if case == 'untracked' else ethereum_accounts[0]
    other, pod = make_evm_address(), make_evm_address()
    decoder.eigenpod_owner_mapping = {} if case == 'ambiguous' else {pod: owner}
    request = _request(owner, 4, 1, 0)
    redemption = _redemption(owner, pod, 1, 1)
    logs = [redemption]
    if case == 'prior_request':
        logs.append(_request(other, 2, 1, 0))
    elif case == 'other_router':
        logs.append(replace(_request(owner, 2, 1, 0), address=other))
    elif case == 'other_recipient':
        logs[0] = _redemption(other, pod, 1, 1)
    elif case == 'other_pod':
        decoder.eigenpod_owner_mapping = {pod: other}
    elif case == 'unrelated_emitter':
        logs[0] = _redemption(owner, other, 1, 1)
    elif case == 'amount_mismatch':
        request = _request(owner, 4, 2, 0)
    elif case in ('extra_transfer', 'ambiguous'):
        logs.append(_redemption(owner, other, 2, 1))
        if case == 'ambiguous':
            request = _request(owner, 4, 2, 0)
    elif case == 'full_too_small':
        logs[0] = _redemption(owner, pod, 1, 1, full=True)
        request = _request(owner, 4, 2, 0)
    elif case == 'missing_topic':
        logs[0] = replace(redemption, topics=[PARTIAL_WITHDRAWAL_REDEEMED])
    elif case == 'short_data':
        logs[0] = replace(redemption, data=redemption.data[:64])
    elif case == 'anonymous':
        logs.append(EvmTxReceiptLog(log_index=2, address=other, data=b''))
    elif case in ('forwarded', 'recipient_only'):
        if case == 'forwarded':
            request = replace(request, data=(
                address_to_bytes32(owner) + address_to_bytes32(other) + request.data[64:]
            ))
            logs[0] = _redemption(other, pod, 1, 1)
        else:
            request = replace(request, data=address_to_bytes32(other) + request.data[32:])
    elif case in ('padded_owner', 'padded_recipient'):
        offset = 0 if case == 'padded_owner' else 32
        request = replace(
            request, data=request.data[:offset] + b'\x01' + request.data[offset + 1:],
        )
    elif case == 'empty_redemption':
        logs.append(_redemption(owner, pod, 2, 0))
    elif case == 'bad_request':
        request = replace(request, data=request.data[:96])
    elif case == 'empty':
        request = _request(owner, 4, 0, 0)

    result = ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
        tx_log=request, transaction=make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        action_items=[], all_logs=[*logs, request], decoded_events=[],
    ), strict=True)
    if case in ('untracked', 'bad_request', 'empty', 'padded_owner', 'padded_recipient'):
        assert result.events is None
        return

    assert result.events is not None
    event, = result.events
    amount = 2 if case in ('amount_mismatch', 'ambiguous', 'full_too_small') else 1
    expected = f'Start a delayed withdrawal of {amount} ETH from Eigenlayer'
    if case in ('other_router', 'extra_transfer', 'anonymous', 'empty_redemption'):
        expected += ' by processing 1 partial and 0 full beaconchain withdrawals'
    assert event.location_label == (other if case == 'recipient_only' else owner)
    assert event.amount == amount
    assert event.extra_data == {
        'recipient': other if case == 'forwarded' else owner,
        'delayed_withdrawal_index': 0,
    }
    assert event.notes == expected


@pytest.mark.parametrize('delta', [2, -2, 0])
@pytest.mark.parametrize('owner_calls', [True, False])
def test_eigenlayer_share_delta(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        delta: int,
        owner_calls: bool,
) -> None:
    """The pod manager and the pod both log their deltas as signed wei."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Eigenlayer'], EigenlayerDecoder)  # noqa: E501
    owner = ethereum_accounts[0]
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    if owner_calls:
        tx = replace(tx, from_address=owner)

    manager = EvmTxReceiptLog(
        log_index=1,
        address=EIGENPOD_MANAGER,
        data=(delta * 10**18).to_bytes(32, signed=True),
        topics=[POD_SHARES_UPDATED, address_to_bytes32(owner)],
    )
    checkpoint = EvmTxReceiptLog(
        log_index=2,
        address=make_evm_address(),
        data=manager.data,
        topics=[CHECKPOINT_FINALIZED, (1).to_bytes(32)],
    )
    context = DecoderContext(
        tx_log=manager, transaction=tx, action_items=[], all_logs=[manager, checkpoint],
        decoded_events=[],
    )
    result = ethereum_transaction_decoder.decode_by_address_rules(context, strict=True)
    assert result.events is not None
    share_event, = result.events
    result = decoder.decode_eigenpod_events(replace(context, tx_log=checkpoint))
    assert result.events is not None
    final_event, = result.events
    suffix = '' if owner_calls else f' for {owner}'
    action = 'remove 2 ETH from' if delta < 0 else 'add 2 ETH for'
    assert share_event.location_label == owner
    if delta == 0:
        assert share_event.notes == f'No change in restaked ETH{suffix}'
        assert final_event.notes == (
            'Finalize an eigenpod checkpoint with no change in restaked ETH'
        )
    else:
        assert (share_event.notes, final_event.notes) == (
            f'{"Unstake" if delta < 0 else "Restake"} 2 ETH{suffix}',
            f'Finalize an eigenpod checkpoint and {action} restaking across all validators',
        )
    for event in (share_event, final_event):
        assert event.amount == ZERO
        assert event.event_type == HistoryEventType.INFORMATIONAL
        assert event.event_subtype == HistoryEventSubType.NONE


@pytest.mark.parametrize('case', ['anonymous', 'missing', 'short', 'long', 'padding'])
@pytest.mark.parametrize('manager', [False, True])
def test_eigenlayer_malformed_deltas(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
        manager: bool,
) -> None:
    """Truncated or oversized event fields cannot prove a signed balance change."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Eigenlayer'], EigenlayerDecoder)  # noqa: E501
    word = address_to_bytes32(ethereum_accounts[0]) if manager else (1).to_bytes(32)
    topics = [POD_SHARES_UPDATED if manager else CHECKPOINT_FINALIZED, word]
    data = (-1).to_bytes(32, signed=True)
    if case == 'anonymous':
        topics = []
    elif case == 'missing':
        topics.pop()
    elif case == 'short':
        data = data[1:]
    elif case == 'long':
        data += bytes(32)
    elif case == 'padding':
        topics[1] = b'\x01' + word[1:]

    log = EvmTxReceiptLog(
        log_index=1, address=EIGENPOD_MANAGER if manager else make_evm_address(),
        topics=topics, data=data,
    )
    context = DecoderContext(
        tx_log=log, transaction=make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        action_items=[], all_logs=[log], decoded_events=[],
    )
    if manager:
        assert ethereum_transaction_decoder.decode_by_address_rules(context, strict=True).events is None  # noqa: E501
    else:
        assert decoder.decode_eigenpod_events(context).events is None


@pytest.mark.parametrize('case', [
    'missing', 'extra', 'short', 'bad pod', 'bad owner', 'zero pod', 'data',
])
def test_eigenlayer_invalid_deployment(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """The decoder and the withdrawal filter must reject the same invalid deployment logs."""
    with database.conn.read_ctx() as cursor:
        ethereum_transaction_decoder.base.refresh_tracked_accounts(cursor)

    topics = [
        POD_DEPLOYED,
        address_to_bytes32(make_evm_address()),
        address_to_bytes32(ethereum_accounts[0]),
    ]
    if case == 'missing':
        topics.pop()
    elif case == 'extra':
        topics.append(bytes(32))
    elif case == 'short':
        topics[1] = topics[1][12:]
    elif case == 'bad pod':
        topics[1] = b'\x01' + topics[1][1:]
    elif case == 'bad owner':
        topics[2] = b'\x01' + topics[2][1:]
    elif case == 'zero pod':
        topics[1] = bytes(32)

    log = EvmTxReceiptLog(
        log_index=1, address=EIGENPOD_MANAGER, topics=topics,
        data=bytes(32) if case == 'data' else b'',
    )
    result = ethereum_transaction_decoder.decode_by_address_rules(DecoderContext(
        tx_log=log, transaction=make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        action_items=[], all_logs=[log], decoded_events=[],
    ), strict=True)
    assert result.events is None
