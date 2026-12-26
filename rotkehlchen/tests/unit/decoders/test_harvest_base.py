from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.base.modules.harvest_finance.constants import HARVEST_MOONWELL_VAULTS
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import CPT_HARVEST_FINANCE
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import asset_id_is_evm_token
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import ChainID
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.base.decoding.decoder import BaseTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.types import ChecksumEvmAddress

pytestmark = pytest.mark.parametrize('base_accounts', [[TEST_ADDR1]])


def _vault_context(
        database: DBHandler,
        user: ChecksumEvmAddress,
        vault: ChecksumEvmAddress,
        deposit: bool,
) -> DecoderContext:
    assert (token := asset_id_is_evm_token(HARVEST_MOONWELL_VAULTS[vault])) is not None
    assert token[0] == ChainID.BASE
    asset = get_or_create_evm_token(
        userdb=database, evm_address=token[1], chain_id=ChainID.BASE,
        name='Example asset', symbol='ASSET', decimals=6,
    )
    share = get_or_create_evm_token(
        userdb=database, evm_address=vault, chain_id=ChainID.BASE,
        name='Example share', symbol='SHARE', decimals=18,
    )
    assert asset.decimals is not None and share.decimals is not None
    tx = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash()),
        chain_id=ChainID.BASE, from_address=user, to_address=vault,
    )
    payment = make_evm_event(
        tx.timestamp, HistoryEventType.SPEND if deposit else HistoryEventType.RECEIVE,
        '4', asset=asset, location_label=user, location=LOCATION_BASE, address=vault,
        sequence_index=int(deposit), tx_ref=tx.tx_hash,
    )
    shares = make_evm_event(
        tx.timestamp, HistoryEventType.RECEIVE if deposit else HistoryEventType.SPEND,
        '3', asset=share, location_label=user, location=LOCATION_BASE, address=ZERO_ADDRESS,
        sequence_index=int(not deposit), tx_ref=tx.tx_hash,
    )
    log = EvmTxReceiptLog(
        log_index=3, address=vault,
        topics=[DEPOSIT_TOPIC if deposit else WITHDRAW_TOPIC_V3] + [
            address_to_bytes32(user),
        ] * (2 if deposit else 3),
        data=(4 * 10**asset.decimals).to_bytes(32) + (3 * 10**share.decimals).to_bytes(32),
    )
    return DecoderContext(
        tx_log=log, transaction=tx, action_items=[], all_logs=[log],
        decoded_events=[shares, payment] if deposit else [payment, shares],
    )


@pytest.mark.parametrize('deposit', [True, False])
@pytest.mark.parametrize('vault', list(HARVEST_MOONWELL_VAULTS))
def test_harvest_base_vault(
        database: DBHandler,
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        vault: ChecksumEvmAddress,
        deposit: bool,
) -> None:
    """The two sides have different units and may arrive in the reverse accounting order."""
    with database.conn.read_ctx() as cursor:
        base_transaction_decoder.base.refresh_tracked_accounts(cursor)

    context = _vault_context(database, base_accounts[0], vault, deposit)
    received, spent = context.decoded_events
    base_transaction_decoder.decode_by_address_rules(context, strict=True)
    assert spent.counterparty == received.counterparty == CPT_HARVEST_FINANCE
    assert spent.sequence_index < received.sequence_index
    if deposit:
        assert spent.event_type == HistoryEventType.DEPOSIT
        assert spent.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
        assert received.event_type == HistoryEventType.RECEIVE
        assert received.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
        assert spent.notes == f'Deposit 4 {spent.asset.symbol_or_name()} in Harvest Finance'
        assert received.notes == 'Receive 3 SHARE from Harvest Finance'
    else:
        assert spent.event_type == HistoryEventType.SPEND
        assert spent.event_subtype == HistoryEventSubType.RETURN_WRAPPED
        assert received.event_type == HistoryEventType.WITHDRAWAL
        assert received.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
        assert spent.notes == 'Return 3 SHARE to Harvest Finance'
        assert received.notes == f'Withdraw 4 {received.asset.symbol_or_name()} from Harvest Finance'  # noqa: E501


@pytest.mark.parametrize('deposit', [True, False])
@pytest.mark.parametrize('case', [
    'missing_payment', 'missing_shares', 'duplicate', 'duplicate_payment', 'wrong_owner',
    'untracked', 'different_wallet', 'invalid_padding',
    'wrong_asset', 'wrong_vault', 'wrong_address', 'wrong_side', 'wrong_amount',
    'wrong_shares', 'other_protocol', 'classified', 'unknown_emitter', 'short_data',
    'malformed_topic', 'missing_topic', 'zero_shares', 'unknown_topic',
])
def test_harvest_base_requires_both_transfers(
        database: DBHandler,
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        deposit: bool,
        case: str,
) -> None:
    """An incomplete or ambiguous pair must leave both events untouched."""
    with database.conn.read_ctx() as cursor:
        base_transaction_decoder.base.refresh_tracked_accounts(cursor)

    context = _vault_context(
        database, make_evm_address() if case == 'untracked' else base_accounts[0],
        next(iter(HARVEST_MOONWELL_VAULTS)), deposit,
    )
    events, log = context.decoded_events, context.tx_log
    payment, shares = events[::-1] if deposit else events
    match case:
        case 'missing_payment':
            events.remove(payment)
        case 'missing_shares':
            events.remove(shares)
        case 'duplicate':
            events.append(other := copy(shares))
            other.sequence_index = 2
        case 'duplicate_payment':
            events.append(other := copy(payment))
            other.sequence_index = 2
        case 'different_wallet':
            shares.location_label = make_evm_address()
        case 'invalid_padding':
            log.topics[1:] = [b'X' + topic[1:] for topic in log.topics[1:]]
        case 'wrong_owner':
            log.topics[-1] = address_to_bytes32(make_evm_address())
        case 'wrong_vault':
            payment.address = make_evm_address()
        case 'wrong_asset':
            payment.asset = A_ETH
        case 'wrong_address':
            shares.address = make_evm_address()
        case 'wrong_side':
            shares.event_type = payment.event_type
        case 'wrong_amount':
            payment.amount = shares.amount
        case 'wrong_shares':
            shares.amount = payment.amount
        case 'other_protocol':
            shares.counterparty = 'other'
        case 'classified':
            payment.event_subtype = HistoryEventSubType.REWARD
        case 'unknown_emitter':
            log.address = make_evm_address()
        case 'short_data':
            log.data = log.data[:-1]
        case 'malformed_topic':
            log.topics[1] = log.topics[1][1:]
        case 'missing_topic':
            log.topics.pop()
        case 'zero_shares':
            log.data = log.data[:32] + bytes(32)
        case 'unknown_topic':
            log.topics[0] = bytes(32)

    before = [event.serialize() for event in events]
    base_transaction_decoder.decode_by_address_rules(context, strict=True)
    assert [event.serialize() for event in events] == before


@pytest.mark.parametrize('deposit', [True, False])
@pytest.mark.parametrize('reversed_order', [True, False])
def test_harvest_base_preserves_transfer_indices(
        database: DBHandler,
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        deposit: bool,
        reversed_order: bool,
) -> None:
    """The original log positions identify customized events when decoding again."""
    with database.conn.read_ctx() as cursor:
        base_transaction_decoder.base.refresh_tracked_accounts(cursor)

    context = _vault_context(
        database, base_accounts[0], next(iter(HARVEST_MOONWELL_VAULTS)), deposit,
    )
    received, spent = context.decoded_events
    context.tx_log.log_index = 14
    spent.sequence_index, received.sequence_index = (9, 4) if reversed_order else (4, 9)
    unrelated = copy(received)
    unrelated.address = make_evm_address()
    unrelated.sequence_index = 12
    context.decoded_events.append(unrelated)
    before = unrelated.serialize()
    base_transaction_decoder.decode_by_address_rules(context, strict=True)
    assert spent.counterparty == received.counterparty == CPT_HARVEST_FINANCE
    assert (spent.sequence_index, received.sequence_index) == (4, 9)
    assert unrelated.serialize() == before


@pytest.mark.parametrize('approval', [True, False])
def test_vault_intervening_event(
        database: DBHandler,
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        approval: bool,
) -> None:
    """An approval can move before the pair. A competing receipt must not inherit its basis."""
    with database.conn.read_ctx() as cursor:
        base_transaction_decoder.base.refresh_tracked_accounts(cursor)

    context = _vault_context(
        database, base_accounts[0], next(iter(HARVEST_MOONWELL_VAULTS)), deposit=True,
    )
    received, spent = context.decoded_events
    context.tx_log.log_index = 14
    spent.sequence_index, received.sequence_index = 4, 9
    between = copy(spent)
    between.event_type = HistoryEventType.INFORMATIONAL if approval else HistoryEventType.RECEIVE
    if approval:
        between.event_subtype = HistoryEventSubType.APPROVE
    between.sequence_index = 6
    unrelated = copy(received)
    unrelated.address = make_evm_address()
    unrelated.sequence_index = 12
    context.decoded_events.extend((between, unrelated))
    before = [event.serialize() for event in context.decoded_events]
    base_transaction_decoder.decode_by_address_rules(context, strict=True)
    if not approval:
        assert [event.serialize() for event in context.decoded_events] == before
        return

    assert (between.sequence_index, spent.sequence_index, received.sequence_index) == (4, 6, 9)
    assert between.event_subtype == HistoryEventSubType.APPROVE
    assert between.counterparty is None
    assert spent.counterparty == received.counterparty == CPT_HARVEST_FINANCE
    assert unrelated.serialize() == before[-1]
