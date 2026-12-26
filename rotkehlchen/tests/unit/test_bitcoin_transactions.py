import json
import logging
from itertools import starmap
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call, patch

import pytest
import requests

from rotkehlchen.api.websockets.typedefs import (
    ProgressUpdateSubType,
    TransactionStatusStep,
    WSMessageType,
)
from rotkehlchen.chain.bitcoin.bch.manager import BitcoinCashManager
from rotkehlchen.chain.bitcoin.btc.constants import (
    BLOCKCHAIN_INFO_BASE_URL,
    BLOCKCYPHER_BASE_URL,
    BTC_GROUP_IDENTIFIER_PREFIX,
)
from rotkehlchen.chain.bitcoin.btc.manager import (
    BitcoinManager,
    query_mempool_address_transactions,
)
from rotkehlchen.chain.bitcoin.types import (
    BitcoinTx,
    BtcTxIO,
    BtcTxIODirection,
    UnplaceableTxIOsError,
)
from rotkehlchen.constants.assets import A_BTC
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.utils import BlockchainAccountData
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, UnableToDecryptRemoteData
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
)
from rotkehlchen.tests.utils.bitcoin import get_decoded_events_of_bitcoin_tx, string_to_btc_address
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import (
    BTCAddress,
    BTCTxId,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


@pytest.mark.parametrize('btc_accounts', [['bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4']])
def test_transaction_query_failure_sends_finished_status(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A failed explorer query must not leave the frontend progress row running forever."""
    with (
        patch.object(bitcoin_manager, '_query', side_effect=RemoteError(
            'explorers unavailable',
            cause=FailureCause.NETWORK,
        )),
        patch.object(bitcoin_manager.database.msg_aggregator, 'add_message') as add_message,
        pytest.raises(RemoteError, match='explorers unavailable'),
    ):
        bitcoin_manager.query_transactions(
            addresses=btc_accounts,
            from_timestamp=Timestamp(0),
            to_timestamp=Timestamp(1),
        )

    assert [message.kwargs['data']['status'] for message in add_message.call_args_list] == [
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_STARTED),
        str(TransactionStatusStep.QUERYING_TRANSACTIONS_FINISHED),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [
    ['bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4'],
    ['1G3MiaKdccQmiTr4gYSKmrCVDaLQ5nvBRp'],
    ['bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4', '1G3MiaKdccQmiTr4gYSKmrCVDaLQ5nvBRp'],
])
def test_1input_1output(bitcoin_manager: BitcoinManager, btc_accounts: list[BTCAddress]) -> None:
    tx_id, address1, address2 = (
        'e47f43692083b6b4bb3d4d6150acd3c016b09fb841e4055e1f5bb8ad44858bc6',
        string_to_btc_address('bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4'),
        string_to_btc_address('1G3MiaKdccQmiTr4gYSKmrCVDaLQ5nvBRp'),
    )
    events = get_decoded_events_of_bitcoin_tx(bitcoin_manager=bitcoin_manager, tx_id=tx_id)
    fee_event = BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1686238076000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount := FVal('0.00002492')),
        location_label=address1,
        notes=f'Spend {fee_amount} BTC for fees',
    )
    if btc_accounts == [address1]:  # only input tracked - fee event and spend event
        assert events == [fee_event, BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(transfer_amount := '0.00001437'),
            location_label=address1,
            notes=f'Send {transfer_amount} BTC to {address2}',
        )]
        assert events[1].counterparty_addresses == [address2]
    elif btc_accounts == [address2]:  # only output tracked - single receive event
        assert events == [BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(transfer_amount := '0.00001437'),
            location_label=address2,
            notes=f'Receive {transfer_amount} BTC from {address1}',
        )]
        assert events[0].counterparty_addresses == [address1]
    else:  # input and output tracked - fee event and transfer event
        assert events == [fee_event, BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(transfer_amount := '0.00001437'),
            location_label=address1,
            notes=f'Transfer {transfer_amount} BTC to {address2}',
        )]
        assert events[1].counterparty_addresses == [address2]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [
    ['17AkKFFZmMJgvvuwT2tJbSv149us1ya1cy'],
    ['17GZv9cYySVCW1TgvQ77CZUnMrfUFEukDf', '17AkKFFZmMJgvvuwT2tJbSv149us1ya1cy'],
])
def test_1input_2output(bitcoin_manager: BitcoinManager, btc_accounts: list[BTCAddress]) -> None:
    tx_id, address1, address2, address3 = (
        '450c309b70fb3f71b63b10ce60af17499bd21b1db39aa47b19bf22166ee67144',
        string_to_btc_address('17GZv9cYySVCW1TgvQ77CZUnMrfUFEukDf'),
        string_to_btc_address('17AkKFFZmMJgvvuwT2tJbSv149us1ya1cy'),
        string_to_btc_address('3CK4fEwbMP7heJarmU4eqA3sMbVJyEnU3V'),
    )
    events = get_decoded_events_of_bitcoin_tx(bitcoin_manager=bitcoin_manager, tx_id=tx_id)
    if btc_accounts == [address2]:  # only one receiver tracked - single receive event
        assert events == [BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}',
            sequence_index=0,
            timestamp=TimestampMS(1339247930000),
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(amount1 := '0.56196218'),
            notes=f'Receive {amount1} BTC from {address1}',
            location_label=address2,
        )]
    else:  # Sender and one receiver tracked - fee event, transfer event, and spend event
        assert events == [BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1339247930000)),
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BTC,
            amount=(fee_amount := FVal('0.01')),
            location_label=address1,
            notes=f'Spend {fee_amount} BTC for fees',
        ), BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(amount1 := '0.56196218'),
            notes=f'Transfer {amount1} BTC to {address2}',
            location_label=address1,
        ), BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal(amount2 := '0.1'),
            notes=f'Send {amount2} BTC to {address3}',
            location_label=address1,
        )]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4']])
@pytest.mark.parametrize('use_blockcypher', [True, False])
def test_op_return(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        use_blockcypher: bool,
) -> None:
    assert get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=(tx_id := 'eb4d2def800c4993928a6f8cc3dd350933a1fb71e6706902025f29a061e5547f'),
        use_blockcypher=use_blockcypher,
    ) == [BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1729677861000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount := FVal('0.00001')),
        location_label=btc_accounts[0],
        notes=f'Spend {fee_amount} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=ZERO,
        notes='Store text on the blockchain: #FreeSamourai',
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['17rQ1edty4CxuLHCgtvQ9kxwwpwhGrg4d9']])
def test_op_return_multiple_pushbytes(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test OP_RETURN with multiple OP_PUSHBYTES_1 operations."""
    assert get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=(tx_id := '42c4fabe072e70eae555cb41e34291ee5c9ff205c3e5704e230339abc912b339'),
    ) == [BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1749216296000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount := FVal('0.00002')),
        location_label=(user_address := btc_accounts[0]),
        notes=f'Spend {fee_amount} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=ZERO,
        notes='Store data on the blockchain: a0a1a2a3a4a5a6a7a8a9b0b1b2b3b4b5b6b7b8b9c0c1c2c3c4c5c6c7c8c9d0d1d2d3d4d5d6d7d8d9e0',  # noqa: E501
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=FVal('0.00006'),
        location_label=user_address,
        notes='Send 0.00006 BTC to bc1qjl5yclpqvqclq4elhl5g2f0fhwytesmk9nqzd0',
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['17rQ1edty4CxuLHCgtvQ9kxwwpwhGrg4d9']])
def test_op_return_pushdata1(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test OP_RETURN with OP_PUSHDATA1 (0x4c)."""
    assert get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=(tx_id := '2033435de7ce307341231e818ed937cd3a5e8597381fd83a7e5b0234f61b38d3'),
    ) == [BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1749216962000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount := FVal('0.00002')),
        location_label=(user_address := btc_accounts[0]),
        notes=f'Spend {fee_amount} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=ZERO,
        notes='Store text on the blockchain: learnmeabitcoin',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=FVal('0.00006'),
        location_label=user_address,
        notes='Send 0.00006 BTC to bc1qjl5yclpqvqclq4elhl5g2f0fhwytesmk9nqzd0',
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [
    ['bc1qyy30guv6m5ez7ntj0ayr08u23w3k5s8vg3elmxdzlh8a3xskupyqn2lp5w'],
    ['3G2W5fwfsXfgVJrBc9gxTYfHi6C9zUdtVd'],
    ['bc1qwqdg6squsna38e46795at95yu9atm8azzmyvckulcc7kytlcckxswvvzej'],
    [
        'bc1qyy30guv6m5ez7ntj0ayr08u23w3k5s8vg3elmxdzlh8a3xskupyqn2lp5w',
        'bc1qwqdg6squsna38e46795at95yu9atm8azzmyvckulcc7kytlcckxswvvzej',
        '3G2W5fwfsXfgVJrBc9gxTYfHi6C9zUdtVd',
    ],
])
def test_2input_1output(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """This tx actually has 4 inputs and 2 outputs, but 3 inputs are from the same address,
    so it only has 2 distinct inputs, and 1 output is simply returning extra btc to one of the
    input addresses, which results in only 1 actual output when decoding normal transfers.

    So this is testing both the self-transfer and multi-input single output cases.
    """
    tx_id, address1, address2, address3, transfer_amount1, transfer_amount2 = (
        '4a367acdeeaaf4bca2d9ae81d4cf4c42ac0f8131f52dc53222ff17189e2099b1',
        'bc1qyy30guv6m5ez7ntj0ayr08u23w3k5s8vg3elmxdzlh8a3xskupyqn2lp5w',
        '3G2W5fwfsXfgVJrBc9gxTYfHi6C9zUdtVd',
        'bc1qwqdg6squsna38e46795at95yu9atm8azzmyvckulcc7kytlcckxswvvzej',
        FVal('1.29845349708138288872596018273081044498336247250578083582426259094241723535052'),
        FVal('0.119546502918617111274039817269189555016637527494219164175737409057582764649484'),
    )
    events = get_decoded_events_of_bitcoin_tx(bitcoin_manager=bitcoin_manager, tx_id=tx_id)
    fee_event1 = BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1749114440000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount1 := FVal('0.000439532918617111274039817269189555016637527494219164175737409057582764649483955')),  # noqa: E501
        location_label=address1,
        notes=f'Spend {fee_amount1} BTC for fees',
    )
    fee_event2 = BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=0,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount2 := FVal('0.000040467081382888725960182730810444983362472505780835824262590942417235350516045')),  # noqa: E501
        location_label=address2,
        notes=f'Spend {fee_amount2} BTC for fees',
    )
    if btc_accounts == [address1]:  # self-transfer input address tracked
        assert events == [fee_event1, BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount1,
            location_label=address1,
            notes=f'Send {transfer_amount1} BTC to {address3}',
        )]
    elif btc_accounts == [address2]:  # other input address tracked
        assert events == [fee_event2, BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount2,
            location_label=address2,
            notes=f'Send {transfer_amount2} BTC to {address3}',
        )]
    elif btc_accounts == [address3]:  # output address tracked
        assert events == [BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount1,
            location_label=address3,
            notes=f'Receive {transfer_amount1} BTC from {address1}',
        ), BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount2,
            location_label=address3,
            notes=f'Receive {transfer_amount2} BTC from {address2}',
        )]
    else:  # all addresses tracked
        fee_event2.sequence_index = 1
        assert events == [fee_event1, fee_event2, BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount1,
            location_label=address1,
            notes=f'Transfer {transfer_amount1} BTC to {address3}',
        ), BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=group_identifier,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=transfer_amount2,
            location_label=address2,
            notes=f'Transfer {transfer_amount2} BTC to {address3}',
        )]
        # Confirm totals match the original values in the tx.
        assert fee_amount1 + fee_amount2 == FVal('0.000480000000000000000000000000000000000000000000000000000000000000000000000000000')  # noqa: E501
        assert transfer_amount1 + transfer_amount2 == FVal('1.41800000000000000000000000000000000000000000000000000000000000000000000000000')  # noqa: E501


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [[
    'bc1qpeuhg6gcs4gdze7cmp3tmu9yjzkp7edtt6f4k4',
    '1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH',
    'bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4',
    'bc1qxdw4t0uvnztl6jxuxvvpnsmx9fg4w7qxv5tgm4',
    '1HZwkjkeaoZfTSaJxDw6aKkxp45agDiEzN',
]])
def test_3input_2output(bitcoin_manager: BitcoinManager, btc_accounts: list[BTCAddress]) -> None:
    """This tx actually has 4 inputs, but 1 input is also an output, with its output value being
    more than its input value, canceling it out as an input, and resulting in only 3 actual inputs.

    Every output is tracked as well, so nothing actually leaves the wallet. The tx must cost
    only the fee and decode into transfers. Decoding it as a spend of each input plus a receive
    of each output would report a disposal and an acquisition that never happened, corrupting
    cost basis while leaving the net balance looking correct.
    """
    events = get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=(tx_id := 'cccd3a9ce6c59fd0b5ae4244cb9b239387efa31c96e0d45c0c0b82c0d7ee3bd8'),
    )
    address1, address2, address3, address4, address5 = btc_accounts
    assert events[:3] == [BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1711929790000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount1 := FVal('0.0000349900109618287314696311430719520663908035422202581481970374366538300400020661')),  # noqa: E501
        location_label=address1,
        notes=f'Spend {fee_amount1} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount2 := FVal('0.0000000549945190856342651844284640239668045982288898709259014812816730849799989669482')),  # noqa: E501
        location_label=address2,
        notes=f'Spend {fee_amount2} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx_id),
        group_identifier=group_identifier,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount3 := FVal('0.0000000549945190856342651844284640239668045982288898709259014812816730849799989669518')),  # noqa: E501
        location_label=address3,
        notes=f'Spend {fee_amount3} BTC for fees',
    )]
    assert fee_amount1 + fee_amount2 + fee_amount3 == FVal('0.0000351')

    # The remaining events are one transfer per input/output pair. A single counterparty each
    # so historical balance tracking knows exactly which address to credit.
    assert len(transfers := events[3:]) == 6
    assert all(
        x.event_type == HistoryEventType.TRANSFER and
        x.event_subtype == HistoryEventSubType.NONE and
        x.group_identifier == group_identifier and
        x.timestamp == timestamp and
        x.counterparty_addresses is not None and len(x.counterparty_addresses) == 1
        for x in transfers
    )
    for output_address, output_amount in (
        (address4, FVal('0.00031546')),
        (address5, FVal('0.00313426')),
    ):  # each output is credited exactly what it received in the tx
        assert sum(
            (x.amount for x in transfers
             if x.counterparty_addresses == [output_address]),
            ZERO,
        ).is_close(output_amount, max_diff='1e-20')

    for input_address, input_amount in (
        (address1, FVal('0.00343890998903817126853036885692804793')),
        (address2, FVal('0.00000540500548091436573481557153597603')),
        (address3, FVal('0.00000540500548091436573481557153597603')),
    ):  # and each input sends out everything it put in, minus its fee share
        assert sum(
            (x.amount for x in transfers if x.location_label == input_address),
            ZERO,
        ).is_close(input_amount, max_diff='1e-20')


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['1PJJygLB42VsaTgo2twFPgRT8CNz1bpGNE']])
@pytest.mark.parametrize('use_blockcypher', [True, False])
def test_p2pk(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        use_blockcypher: bool,
) -> None:
    """This is an old tx that used P2PK instead of P2PKH and has no fee."""
    assert get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=(tx_id := '1db6251a9afce7025a2061a19e63c700dffc3bec368bd1883decfac353357a9d'),
        use_blockcypher=use_blockcypher,
        ) == [expected_event := BitcoinEvent(
            tx_ref=BTCTxId(tx_id),
            group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}',
            sequence_index=0,
            timestamp=TimestampMS(1313042188000),
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_BTC,
            amount=FVal('50'),
            location_label=btc_accounts[0],
            notes='Send 50 BTC to 15WvMGm9qG1wDb54TMcvgzZsfvz9KdxzoN',
        )]

    assert expected_event.serialize()['tx_ref'] == tx_id


@pytest.mark.parametrize('btc_accounts', [['bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm']])  # noqa: E501
def test_skip_unconfirmed_blockchain_info_txs(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that unconfirmed txs are skipped without affecting the processing of confirmed txs.
    Unlike the other apis we use, blockchain.info doesn't allow limiting to only confirmed txs.
    Mocks the api result to return one unconfirmed tx and one confirmed tx.
    """
    blockchain_info_response = """{"addresses":[{"address":"bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm","final_balance":29488,"n_tx":14,"total_received":366022,"total_sent":336534}],"wallet":{"final_balance":29488,"n_tx":14,"n_tx_filtered":14,"total_received":366022,"total_sent":336534},
    "txs":[
        {"hash":"f6bcea42da69ec935e13c29241f15a72e055219549403ffe1aef251a306581e6","ver":2,"vin_sz":2,"vout_sz":2,"size":312,"weight":846,"fee":423,"relayed_by":"0.0.0.0","lock_time":0,"tx_index":8110189530268861,"double_spend":false,"time":1754493540,"block_index":null,"block_height":null,"inputs":[{"sequence":4294967295,"witness":"01400ecb3c368d33b70b680f051462d9a682a3f293cfe7d6592961094263611ff90ce24778927f861b9b59e381ecce9560c8d51b8e9f524662c85c124715ff5b146b","script":"","index":0,"prev_out":{"type":0,"spent":true,"value":26084,"spending_outpoints":[{"tx_index":8110189530268861,"n":0}],"n":0,"tx_index":228530240517491,"script":"51206cb9e60510b7862a40f6c16fcb007115269ceab4f0144834c59202895ef8d98e","addr":"bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm"}},{"sequence":4294967295,"witness":"0140b40a01cc81b8ac749f4afa18d3bd7854039f498aa24e4584c3ac59ad4b714a36b6ea06b31c8b7df80d764907895336f984c49d3e6460b397a4e95aef50a32da4","script":"","index":1,"prev_out":{"type":0,"spent":true,"value":20000,"spending_outpoints":[{"tx_index":8110189530268861,"n":1}],"n":0,"tx_index":1648502504821630,"script":"51206cb9e60510b7862a40f6c16fcb007115269ceab4f0144834c59202895ef8d98e","addr":"bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm"}}],"out":[{"type":0,"spent":true,"value":44000,"spending_outpoints":[{"tx_index":6739226631653152,"n":0}],"n":0,"tx_index":8110189530268861,"script":"5120dc699bbaa6a0d1cd8a14aec20a27d9c3ade02fa63bff6b709d8db84c59f50c8b","addr":"bc1pm35ehw4x5rgumzs54mpq5f7ecwk7qtax80lkkuya3kuyck04pj9sy3clgm"},{"type":0,"spent":false,"value":1661,"spending_outpoints":[],"n":1,"tx_index":8110189530268861,"script":"51206cb9e60510b7862a40f6c16fcb007115269ceab4f0144834c59202895ef8d98e","addr":"bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm"}],"result":-44423,"balance":27850},
        {"hash":"821a49c9e315a03c7c7f2ab9f82d38caa622df7d331a11102af09bb0316fda2e","ver":2,"vin_sz":1,"vout_sz":2,"size":234,"weight":609,"fee":612,"relayed_by":"0.0.0.0","lock_time":0,"tx_index":1648502504821630,"double_spend":false,"time":1754493473,"block_index":908880,"block_height":908880,"inputs":[{"sequence":4294967295,"witness":"02473044022071bbf6d314c51c53b24148db9d6f0022a37db519b0a2558455f0564c62741a8e02203e6c0c55076f181f732e4233c354af431953db40867b6c5126e172c38446a4ea012103d785c33d1624ea6113949c58ce4c1d459f16c4d25aeeacf040bd86ed1164d1ab","script":"","index":0,"prev_out":{"type":0,"spent":true,"value":49593,"spending_outpoints":[{"tx_index":1648502504821630,"n":0}],"n":3,"tx_index":920394186050089,"script":"00149f16a0e067f24307f39b373f6c498e71043d0b02","addr":"bc1qnut2pcr87fps0uumxulkcjvwwyzr6zczenmd4r"}}],"out":[{"type":0,"spent":true,"value":20000,"spending_outpoints":[{"tx_index":8110189530268861,"n":1}],"n":0,"tx_index":1648502504821630,"script":"51206cb9e60510b7862a40f6c16fcb007115269ceab4f0144834c59202895ef8d98e","addr":"bc1pdju7vpgsk7rz5s8kc9hukqr3z5nfe6457q2ysdx9jgpgjhhcmx8qjte9tm"}],"result":20000,"balance":72273}
    ],"info":{"nconnected":4,"conversion":100000000,"symbol_local":{"code":"USD","symbol":"XXX","name":"U.S.dollar","conversion":"+inf","symbolAppearsAfter":false,"local":true},"symbol_btc":{"code":"BTC","symbol":"BTC","name":"Bitcoin","conversion":100000000,"symbolAppearsAfter":true,"local":false},"latest_block":{"hash":"00000000000000000000e97a137c2a12a9f098fb840c2212d1c70ea394ab979b","height":908880,"time":1754493565,"block_index":908880}},"recommend_include_fee":true}
    """  # noqa: E501
    with patch('rotkehlchen.chain.bitcoin.manager.requests.get', return_value=MockResponse(200, blockchain_info_response)):  # noqa: E501
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(bitcoin_manager.database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    # Check that there is only one event present and that it's from the confirmed tx.
    assert len(events) == 1
    assert '821a49c9e315a03c7c7f2ab9f82d38caa622df7d331a11102af09bb0316fda2e' in events[0].group_identifier  # noqa: E501


# Real mainnet transaction from block 700000. Two inputs pay 0.01 BTC to an external address
# and send the remainder back to a change address, which is the shape an xpub wallet produces
# when spending to an exchange.
CHANGE_TX_ID = '3281f96f3c458a4bee6248d6667c45e8481f51f4f79b878faedbf2e385dfdb95'
CHANGE_TX_INPUT1 = string_to_btc_address('bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0')
CHANGE_TX_INPUT2 = string_to_btc_address('bc1q5242kk7ut5nkyv74g765amvwqnglrya6xgj6mz')
CHANGE_TX_EXTERNAL_OUTPUT = string_to_btc_address('3CXosf9wCHdSkGieziJ4BVg8g9HpwbX45t')
CHANGE_TX_CHANGE_OUTPUT = string_to_btc_address('bc1qm4lpczdpkcs6j4twpzd2lgguy0sd8zzsm6puhl')
CHANGE_TX_GROUP_IDENTIFIER = f'{BTC_GROUP_IDENTIFIER_PREFIX}{CHANGE_TX_ID}'
CHANGE_TX_FEE = FVal('0.0003135')
CHANGE_TX_EXTERNAL_AMOUNT = FVal('0.01')
CHANGE_TX_CHANGE_AMOUNT = FVal('0.02543836')
# Its TxIOs, used to hand the manager or the db partial views of the transaction.
CHANGE_TX_INPUT_IO = BtcTxIO(
    value=CHANGE_TX_EXTERNAL_AMOUNT + CHANGE_TX_CHANGE_AMOUNT + CHANGE_TX_FEE,
    script=b'\x01',
    address=CHANGE_TX_INPUT1,
    direction=BtcTxIODirection.INPUT,
    io_index=0,
)
CHANGE_TX_EXTERNAL_IO = BtcTxIO(
    value=CHANGE_TX_EXTERNAL_AMOUNT,
    script=b'\x02',
    address=CHANGE_TX_EXTERNAL_OUTPUT,
    direction=BtcTxIODirection.OUTPUT,
    io_index=0,
)
CHANGE_TX_CHANGE_IO = BtcTxIO(
    value=CHANGE_TX_CHANGE_AMOUNT,
    script=b'\x03',
    address=CHANGE_TX_CHANGE_OUTPUT,
    direction=BtcTxIODirection.OUTPUT,
    io_index=1,
)


def _partial_change_tx(outputs: list[BtcTxIO]) -> BitcoinTx:
    """Build a view of the change tx holding only the given outputs, the way the apis that
    return just the TxIOs touching the queried addresses do.
    """
    return BitcoinTx(
        tx_id=CHANGE_TX_ID,
        timestamp=Timestamp(1700000000),
        block_height=1,
        fee=CHANGE_TX_FEE,
        inputs=[CHANGE_TX_INPUT_IO],
        outputs=outputs,
        vin_count=1,
        vout_count=2,
    )


def _sum_amounts(
        events: Sequence[HistoryBaseEntry],
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
) -> FVal:
    return sum(
        (x.amount for x in events
         if x.event_type == event_type and x.event_subtype == event_subtype),
        ZERO,
    )


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [[
    'bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0',
    'bc1q5242kk7ut5nkyv74g765amvwqnglrya6xgj6mz',
    'bc1qm4lpczdpkcs6j4twpzd2lgguy0sd8zzsm6puhl',
]])
def test_change_output_is_not_double_counted(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Both inputs and the change output belong to the wallet, as happens with an xpub.

    The change must never surface as a receive. Doing so reports a disposal of the whole
    input and an acquisition of the change that never happened, which corrupts cost basis
    even though the net balance stays correct.
    """
    events = get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=CHANGE_TX_ID,
    )
    # Only the amount actually leaving the wallet is a spend, and it goes to the external
    # address alone. The change stays inside the wallet, so it is a balance-only transfer.
    assert _sum_amounts(events, HistoryEventType.SPEND) == CHANGE_TX_EXTERNAL_AMOUNT
    assert _sum_amounts(events, HistoryEventType.TRANSFER) == CHANGE_TX_CHANGE_AMOUNT
    assert _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE) == CHANGE_TX_FEE
    assert _sum_amounts(events, HistoryEventType.RECEIVE) == ZERO

    for event in events:
        if event.event_type == HistoryEventType.SPEND and event.event_subtype == HistoryEventSubType.NONE:  # noqa: E501
            assert event.counterparty_addresses == [CHANGE_TX_EXTERNAL_OUTPUT]
        elif event.event_type == HistoryEventType.TRANSFER:
            # a single counterparty per transfer so balance tracking knows which
            # address to credit
            assert event.counterparty_addresses == [CHANGE_TX_CHANGE_OUTPUT]

    # The wallet's net position must equal what it actually lost on chain.
    assert (
        _sum_amounts(events, HistoryEventType.RECEIVE) -
        _sum_amounts(events, HistoryEventType.SPEND) -
        _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE)
    ) == -(CHANGE_TX_EXTERNAL_AMOUNT + CHANGE_TX_FEE)


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [[
    'bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0',
    'bc1q5242kk7ut5nkyv74g765amvwqnglrya6xgj6mz',
    '3CXosf9wCHdSkGieziJ4BVg8g9HpwbX45t',
    'bc1qm4lpczdpkcs6j4twpzd2lgguy0sd8zzsm6puhl',
]])
def test_fully_internal_tx_only_costs_the_fee(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """When every output is owned the tx is a consolidation/self transfer.
    It must cost the wallet the fee and nothing else - no spend and no receive.
    """
    events = get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=CHANGE_TX_ID,
    )
    assert _sum_amounts(events, HistoryEventType.SPEND) == ZERO
    assert _sum_amounts(events, HistoryEventType.RECEIVE) == ZERO
    assert _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE) == CHANGE_TX_FEE
    assert _sum_amounts(events, HistoryEventType.TRANSFER) == (
        CHANGE_TX_EXTERNAL_AMOUNT + CHANGE_TX_CHANGE_AMOUNT
    )


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['bc1qm4lpczdpkcs6j4twpzd2lgguy0sd8zzsm6puhl']])
def test_receive_only_tx_is_not_charged_a_fee(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """The wallet owns none of the inputs, so the sender paid the fee.
    Only the received amount should be recorded.
    """
    events = get_decoded_events_of_bitcoin_tx(
        bitcoin_manager=bitcoin_manager,
        tx_id=CHANGE_TX_ID,
    )
    assert _sum_amounts(events, HistoryEventType.RECEIVE) == CHANGE_TX_CHANGE_AMOUNT
    assert _sum_amounts(events, HistoryEventType.SPEND) == ZERO
    assert _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE) == ZERO
    assert _sum_amounts(events, HistoryEventType.TRANSFER) == ZERO


@pytest.mark.vcr
@pytest.mark.parametrize('btc_accounts', [['bc1qdlt2jrplkf0v7ucvhhjhs0qf7cqr0j27k7j7p0']])
def test_redecoding_after_tracking_more_accounts(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Query the tx with only one address tracked, then again after the rest of the wallet
    is added, as happens when an xpub is added after a standalone address.

    Sequence indexes are positional, so the second decode used to collide with the stale
    events under UNIQUE(group_identifier, sequence_index). That silently kept outdated rows
    and dropped the corrected ones, leaving duplicated spends and missing fee events.
    """
    def query_and_get_tx_events(accounts: list[BTCAddress]) -> list[HistoryBaseEntry]:
        """Query the given accounts and return only the events of the change tx."""
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=accounts,
        )
        with bitcoin_manager.database.conn.read_ctx() as cursor:
            return [
                x for x in DBHistoryEvents(bitcoin_manager.database).get_history_events_internal(
                    cursor=cursor,
                    filter_query=HistoryEventFilterQuery.make(),
                ) if x.group_identifier == CHANGE_TX_GROUP_IDENTIFIER
            ]

    assert len(query_and_get_tx_events(btc_accounts)) == 2  # one fee event and one spend event

    with bitcoin_manager.database.user_write() as write_cursor:
        bitcoin_manager.database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.BITCOIN, address=x)
                for x in (CHANGE_TX_INPUT2, CHANGE_TX_CHANGE_OUTPUT)
            ],
        )

    events = query_and_get_tx_events(
        accounts=[*btc_accounts, CHANGE_TX_INPUT2, CHANGE_TX_CHANGE_OUTPUT],
    )

    # No leftovers from the first decode: two fees, two spends and two transfers.
    assert len(events) == 6
    assert len({x.sequence_index for x in events}) == len(events)  # no duplicate indexes
    assert _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE) == CHANGE_TX_FEE
    assert _sum_amounts(events, HistoryEventType.SPEND) == CHANGE_TX_EXTERNAL_AMOUNT
    assert _sum_amounts(events, HistoryEventType.TRANSFER) == CHANGE_TX_CHANGE_AMOUNT
    assert _sum_amounts(events, HistoryEventType.RECEIVE) == ZERO


def _query_change_transaction(bitcoin_manager: BitcoinManager, accounts: list[BTCAddress]) -> None:
    """Exercise the manager's save and decode path with a complete view of the change tx."""
    with patch.object(
        bitcoin_manager,
        '_query',
        return_value=(
            dict.fromkeys(accounts, 1),
            [_partial_change_tx([CHANGE_TX_EXTERNAL_IO, CHANGE_TX_CHANGE_IO])],
        ),
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=accounts,
        )


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_transactions_are_saved_and_redecoded_offline(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that queried transactions are saved and can be decoded again without querying
    the explorers, which is what makes correcting a decoding mistake possible at all.
    """
    _query_change_transaction(bitcoin_manager, btc_accounts)
    dbevents, dbtx = DBHistoryEvents(bitcoin_manager.database), bitcoin_manager.dbtx
    with bitcoin_manager.database.conn.read_ctx() as cursor:
        saved_txs = dbtx.get_transactions(cursor=cursor, location=LOCATION_BITCOIN)
        original_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
        # everything queried is saved, decoded and associated with the address it came from
        assert len(saved_txs) > 0
        assert dbtx.count_undecoded_transactions(cursor=cursor, location=LOCATION_BITCOIN) == 0
        assert dbtx.get_transaction_ids_for_address(
            cursor=cursor,
            location=LOCATION_BITCOIN,
            address=btc_accounts[0],
        ) != []
        assert (change_tx := next(
            x for x in saved_txs if x.tx_id == CHANGE_TX_ID
        )).is_complete is True
        assert {x.address for x in change_tx.outputs} == {
            CHANGE_TX_EXTERNAL_OUTPUT,
            CHANGE_TX_CHANGE_OUTPUT,
        }

    with patch.object(  # any explorer query during the redecode must fail the test
        bitcoin_manager,
        '_query',
        side_effect=AssertionError('Redecoding should not query the explorers'),
    ):
        assert bitcoin_manager.redecode_transactions() == len(saved_txs)

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        redecoded_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    assert len(redecoded_events) == len(original_events)
    for redecoded, original in zip(redecoded_events, original_events, strict=True):
        assert redecoded.group_identifier == original.group_identifier
        assert redecoded.sequence_index == original.sequence_index
        assert redecoded.amount == original.amount
        assert redecoded.notes == original.notes


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_query_checkpoint_reset_does_not_redecode_saved_transactions(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """An address whose query checkpoint was reset is queried from the start like a newly
    tracked one, but the transactions already saved for it were decoded with it tracked.
    Only a transaction it takes part in without having been saved for it is outdated.
    """
    _query_change_transaction(bitcoin_manager, btc_accounts)
    dbtx = bitcoin_manager.dbtx
    bitcoin_manager.mark_addresses_transactions_for_redecode(btc_accounts)
    with bitcoin_manager.database.conn.read_ctx() as cursor:
        assert dbtx.count_undecoded_transactions(cursor=cursor, location=LOCATION_BITCOIN) == 0

    with bitcoin_manager.database.user_write() as write_cursor:
        write_cursor.execute(  # as if the change tx had been saved for another address only
            'DELETE FROM bitcointx_address_mappings WHERE address=? AND tx_id IN '
            '(SELECT identifier FROM bitcoin_transactions WHERE tx_id=?)',
            (btc_accounts[0], CHANGE_TX_ID),
        )

    bitcoin_manager.mark_addresses_transactions_for_redecode(btc_accounts)
    with bitcoin_manager.database.conn.read_ctx() as cursor:
        assert dbtx.get_transaction_ids(
            cursor=cursor,
            location=LOCATION_BITCOIN,
            undecoded_only=True,
        ) == [CHANGE_TX_ID]


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_bitcoin_decoding_sends_progress_updates(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Bitcoin decoding reports an initial and terminal progress update like EVM decoding."""
    _query_change_transaction(bitcoin_manager, btc_accounts)
    with bitcoin_manager.database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(bitcoin_manager.database).reset_events_for_redecode(
            write_cursor=write_cursor,
            location=LOCATION_BITCOIN,
        )

    with patch.object(bitcoin_manager.database.msg_aggregator, 'add_message') as msg_mock:
        decoded_count = bitcoin_manager.decode_transactions(send_ws_notifications=True)

    assert decoded_count > 0
    msg_mock.assert_has_calls([
        call(
            message_type=WSMessageType.PROGRESS_UPDATES,
            data={
                'chain': SupportedBlockchain.BITCOIN.value,
                'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                'total': decoded_count,
                'processed': 0,
            },
        ),
        call(
            message_type=WSMessageType.PROGRESS_UPDATES,
            data={
                'chain': SupportedBlockchain.BITCOIN.value,
                'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                'total': decoded_count,
                'processed': decoded_count,
            },
        ),
    ])


def test_blockcypher_sends_query_progress_per_page(bitcoin_manager: BitcoinManager) -> None:
    """Each BlockCypher page advances the transaction-query cursor before processing starts."""
    progress_callback = MagicMock()
    address = BTCAddress('bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4')
    page_1 = {
        'address': address,
        'txs': [{
            'block_height': 900_000,
            'confirmed': '2026-08-01T12:00:00Z',
        }],
        'hasMore': True,
    }
    page_2 = {
        'address': address,
        'txs': [{
            'block_height': 800_000,
            'confirmed': '2026-07-01T12:00:00Z',
        }],
        'hasMore': False,
    }
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.request_get_dict',
            return_value={'height': 900_000},
        ),
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.request_get',
            side_effect=[page_1, page_2],
        ) as request_get_mock,
        patch.object(
            bitcoin_manager,
            '_process_raw_tx_lists',
            return_value=([900_000], []),
        ) as process_mock,
    ):
        bitcoin_manager._query_blockcypher_transactions(
            accounts=[address],
            options={'progress_callback': progress_callback},
        )

    assert progress_callback.call_args_list == [
        call(Timestamp(1785585600)),
        call(Timestamp(1782907200)),
    ]
    assert request_get_mock.call_count == 2
    process_mock.assert_called_once()


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_saved_transaction_completed_by_a_second_partial_view(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that two partial views of the same transaction complete each other instead of
    duplicating rows. blockchain.info returns only the TxIOs touching the queried addresses,
    so a transaction saved for one address may be missing the TxIOs of another.
    """
    dbtx = bitcoin_manager.dbtx
    with bitcoin_manager.database.conn.write_ctx() as write_cursor:
        assert dbtx.add_transactions(  # only the change output is known at first
            write_cursor=write_cursor,
            transactions=[_partial_change_tx(outputs=[CHANGE_TX_CHANGE_IO])],
            location=LOCATION_BITCOIN,
            relevant_addresses=[CHANGE_TX_INPUT1],
        ) == {CHANGE_TX_ID}

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        assert (saved := dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )[0]).is_complete is False
        assert saved.multi_io is False  # only one input, so it is still a single-to-many
        assert saved.outputs == [CHANGE_TX_CHANGE_IO]

    with bitcoin_manager.database.conn.write_ctx() as write_cursor:
        assert dbtx.add_transactions(  # the other output arrives with another address' query
            write_cursor=write_cursor,
            transactions=[_partial_change_tx(
                outputs=[CHANGE_TX_EXTERNAL_IO, CHANGE_TX_CHANGE_IO],
            )],
            location=LOCATION_BITCOIN,
            relevant_addresses=[CHANGE_TX_CHANGE_OUTPUT],
        ) == {CHANGE_TX_ID}

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        assert (saved := dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )[0]).is_complete is True
        assert saved.outputs == [CHANGE_TX_EXTERNAL_IO, CHANGE_TX_CHANGE_IO]
        assert saved.fee == CHANGE_TX_FEE  # amounts survive the satoshi roundtrip
        # gaining a TxIO makes the events decoded from the incomplete copy outdated
        assert dbtx.count_undecoded_transactions(cursor=cursor, location=LOCATION_BITCOIN) == 1


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1, CHANGE_TX_CHANGE_OUTPUT]])
def test_partial_views_from_a_single_query_are_all_saved(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that a transaction returned more than once by the same query ends up saved as one
    complete transaction instead of one view overwriting the other.

    blockchain.info takes at most 80 addresses per request and returns only the TxIOs touching
    the requested ones, so a transaction paying two tracked addresses that fall into different
    batches comes back once per batch, each time missing the other's TxIOs. Deduplicating them
    by transaction id would keep whichever came last and persist an incomplete transaction.
    """
    def query_two_partial_views(**_kwargs: Any) -> tuple[dict[BTCAddress, int], list[BitcoinTx]]:
        return dict.fromkeys(btc_accounts, 1), [
            _partial_change_tx(outputs=[CHANGE_TX_EXTERNAL_IO]),
            _partial_change_tx(outputs=[CHANGE_TX_CHANGE_IO]),
        ]

    with patch.object(bitcoin_manager, '_query', side_effect=query_two_partial_views):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    database = bitcoin_manager.database
    with database.conn.read_ctx() as cursor:
        assert (saved := bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )[0]).is_complete is True  # no view was dropped, so every TxIO is there
        assert saved.outputs == [CHANGE_TX_EXTERNAL_IO, CHANGE_TX_CHANGE_IO]
        assert cursor.execute(  # and both addresses count as a reason to keep it
            'SELECT COUNT(*) FROM bitcointx_address_mappings',
        ).fetchone()[0] == 2
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    # Decoded from the complete transaction, so the change is a transfer inside the wallet
    # instead of part of the spend an incomplete copy would have produced.
    assert _sum_amounts(events, HistoryEventType.SPEND, HistoryEventSubType.FEE) == CHANGE_TX_FEE
    assert _sum_amounts(events, HistoryEventType.SPEND) == CHANGE_TX_EXTERNAL_AMOUNT
    assert _sum_amounts(events, HistoryEventType.TRANSFER) == CHANGE_TX_CHANGE_AMOUNT
    assert _sum_amounts(events, HistoryEventType.RECEIVE) == ZERO


def test_truncated_blockchain_info_tx_without_indexes_is_rejected(
        bitcoin_manager: BitcoinManager,
) -> None:
    """Test that a transaction whose TxIOs came back both incomplete and without their real
    index is rejected instead of saved under the wrong ones.

    The saved copy is keyed on the real index so that two partial views complete each other.
    Placing a TxIO by its position in a response that omitted some of the others would put it
    where another one belongs, shadowing that one instead of completing the transaction.
    """
    def blockchain_info_tx(vin_count: int, with_index: bool) -> dict[str, Any]:
        """One input of a transaction that declares vin_count of them."""
        return {
            'hash': CHANGE_TX_ID,
            'time': 1700000000,
            'block_height': 700000,
            'fee': 31350,
            'vin_sz': vin_count,
            'vout_sz': 1,
            'inputs': [{'script': '', 'prev_out': {
                'value': 3575186,
                'script': '00',
                'addr': CHANGE_TX_INPUT1,
            }} | ({'index': 3} if with_index else {})],
            'out': [{
                'value': 1000000,
                'script': '00',
                'addr': CHANGE_TX_EXTERNAL_OUTPUT,
                'n': 0,
            }],
        }

    with pytest.raises(UnplaceableTxIOsError, match='without a index on all of them'):
        bitcoin_manager.deserialize_tx_from_blockchain_info(
            data=blockchain_info_tx(vin_count=2, with_index=False),
        )

    # a transaction that came back whole is deserialized by position as before, and so is
    # an incomplete one that does carry the real indexes
    for vin_count, with_index, expected_index in ((1, False, 0), (2, True, 3)):
        assert (tx := bitcoin_manager.deserialize_tx_from_blockchain_info(
            data=blockchain_info_tx(vin_count=vin_count, with_index=with_index),
        )) is not None
        assert tx.inputs[0].io_index == expected_index


# A confirmed transaction newer than the change tx, used to place a valid transaction ahead
# of an unplaceable one in the same response.
NEWER_TX_ID = 'a' * 64
NEWER_TX_BLOCK_HEIGHT = 700001
CHANGE_TX_BLOCK_HEIGHT = 700000
CHANGE_TX_INPUT1_VALUE = 2000000
CHANGE_TX_INPUT2_VALUE = 1575186


def _blockchain_info_response() -> str:
    """A blockchain.info multiaddr response holding the newer transaction and, after it, the
    change tx with only the input touching the queried address and no index on it.
    """
    return json.dumps({'addresses': [], 'txs': [{
        'hash': NEWER_TX_ID,
        'time': 1700000100,
        'block_height': NEWER_TX_BLOCK_HEIGHT,
        'fee': 1000,
        'vin_sz': 1,
        'vout_sz': 1,
        'inputs': [{'index': 0, 'prev_out': {
            'value': 5000000, 'script': '00', 'addr': CHANGE_TX_EXTERNAL_OUTPUT,
        }}],
        'out': [{'n': 0, 'value': 4999000, 'script': '00', 'addr': CHANGE_TX_INPUT1}],
    }, {
        'hash': CHANGE_TX_ID,
        'time': 1700000000,
        'block_height': CHANGE_TX_BLOCK_HEIGHT,
        'fee': 31350,
        'vin_sz': 2,  # but only the one touching the queried address is returned...
        'vout_sz': 2,
        'inputs': [{'prev_out': {  # ...and without an index saying where it belongs
            'value': CHANGE_TX_INPUT1_VALUE, 'script': '00', 'addr': CHANGE_TX_INPUT1,
        }}],
        'out': [
            {'n': 0, 'value': 1000000, 'script': '00', 'addr': CHANGE_TX_EXTERNAL_OUTPUT},
            {'n': 1, 'value': 2543836, 'script': '00', 'addr': CHANGE_TX_CHANGE_OUTPUT},
        ],
    }]})


def _blockcypher_response() -> str:
    """The same two transactions as blockcypher returns them, with every TxIO present."""
    return json.dumps({
        'address': CHANGE_TX_INPUT1,
        'hasMore': False,
        'txs': [{
            'hash': NEWER_TX_ID,
            'confirmed': '2023-11-14T22:15:00Z',
            'block_height': NEWER_TX_BLOCK_HEIGHT,
            'fees': 1000,
            'vin_sz': 1,
            'vout_sz': 1,
            'inputs': [{'output_value': 5000000, 'addresses': [CHANGE_TX_EXTERNAL_OUTPUT]}],
            'outputs': [{'value': 4999000, 'script': '00', 'addresses': [CHANGE_TX_INPUT1]}],
        }, {
            'hash': CHANGE_TX_ID,
            'confirmed': '2023-11-14T22:13:20Z',
            'block_height': CHANGE_TX_BLOCK_HEIGHT,
            'fees': 31350,
            'vin_sz': 2,
            'vout_sz': 2,
            'inputs': [
                {'output_value': CHANGE_TX_INPUT1_VALUE, 'addresses': [CHANGE_TX_INPUT1]},
                {'output_value': CHANGE_TX_INPUT2_VALUE, 'addresses': [CHANGE_TX_INPUT2]},
            ],
            'outputs': [
                {'value': 1000000, 'script': '00', 'addresses': [CHANGE_TX_EXTERNAL_OUTPUT]},
                {'value': 2543836, 'script': '00', 'addresses': [CHANGE_TX_CHANGE_OUTPUT]},
            ],
        }],
    })


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_unplaceable_txios_fall_back_to_the_next_explorer(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that a transaction blockchain.info returns incomplete and without the real index
    of its TxIOs is obtained from the next explorer instead of being dropped for good.

    Skipping it would not be recoverable: the newer transaction of the same response sets the
    cached block height past its block, so no later query would ever reach it again, and the
    fallback that has the whole transaction would never be tried either.
    """
    def mock_get(url: str, **_kwargs: Any) -> MockResponse:
        if BLOCKCHAIN_INFO_BASE_URL in url:
            return MockResponse(200, _blockchain_info_response())

        assert BLOCKCYPHER_BASE_URL in url
        if url == BLOCKCYPHER_BASE_URL:
            return MockResponse(200, json.dumps({'height': NEWER_TX_BLOCK_HEIGHT}))
        return MockResponse(200, _blockcypher_response())

    with patch('rotkehlchen.chain.bitcoin.manager.requests.get', side_effect=mock_get):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        saved = {x.tx_id: x for x in bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )}
        cached_block = bitcoin_manager.database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=btc_accounts[0],
        )

    assert set(saved) == {NEWER_TX_ID, CHANGE_TX_ID}  # neither transaction was lost
    # and the one blockchain.info could not place came from the fallback whole
    assert (change_tx := saved[CHANGE_TX_ID]).is_complete is True
    assert [x.address for x in change_tx.inputs] == [CHANGE_TX_INPUT1, CHANGE_TX_INPUT2]
    assert [x.address for x in change_tx.outputs] == [
        CHANGE_TX_EXTERNAL_OUTPUT,
        CHANGE_TX_CHANGE_OUTPUT,
    ]
    assert cached_block == NEWER_TX_BLOCK_HEIGHT


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
def test_unplaceable_txios_do_not_advance_the_query_range(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that when no explorer can place the TxIOs the query fails without caching a
    block height, so that the whole range is asked for again on the next query instead of
    the unplaceable transaction being left behind.
    """
    def mock_get(url: str, **_kwargs: Any) -> MockResponse:
        if BLOCKCHAIN_INFO_BASE_URL in url:
            return MockResponse(200, _blockchain_info_response())

        return MockResponse(500, '{}')  # the fallback is unavailable too

    with (
        patch('rotkehlchen.chain.bitcoin.manager.requests.get', side_effect=mock_get),
        patch.object(CachedSettings(), 'get_query_retry_limit', return_value=1),
        pytest.raises(RemoteError),
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    with bitcoin_manager.database.conn.read_ctx() as cursor:
        assert bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        ) == []
        assert bitcoin_manager.database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=btc_accounts[0],
        ) is None


def _blockcypher_batch_response(entries: list[tuple[BTCAddress, str, int | None]]) -> str:
    """A blockcypher response for (address, txid, height) entries; None means no history."""
    def entry(address: BTCAddress, txid: str, block_height: int | None) -> dict[str, Any]:
        return {
            'address': address,
            'hasMore': False,
            'txs': [] if block_height is None else [{
                'hash': txid,
                'confirmed': '2023-11-14T22:15:00Z',
                'block_height': block_height,
                'fees': 1000,
                'vin_sz': 1,
                'vout_sz': 1,
                'inputs': [{'output_value': 5000000, 'addresses': [address]}],
                'outputs': [{'value': 4999000, 'script': '00', 'addresses': [address]}],
            }],
        }

    return json.dumps(list(starmap(entry, entries)))


def _mock_blockcypher_responses(
        heights: list[int],
        batches: list[str],
) -> AbstractContextManager[MagicMock]:
    height_responses, batch_responses = iter(heights), iter(batches)

    def router(url: str, **_kwargs: Any) -> MockResponse:
        assert url.startswith(BLOCKCYPHER_BASE_URL), f'unexpected blockcypher request {url}'
        return MockResponse(200, (
            json.dumps({'height': next(height_responses)})
            if url == BLOCKCYPHER_BASE_URL else next(batch_responses)
        ))

    return patch('requests.get', side_effect=router)


@pytest.mark.parametrize('inactive_height', [None, 900_000])
def test_blockcypher_checkpoint_advances_past_inactive_batches(
        bitcoin_manager: BitcoinManager,
        inactive_height: int | None,
) -> None:
    """Inactive batches must not cause already-saved transactions to be returned again."""
    accounts = [CHANGE_TX_INPUT1, CHANGE_TX_INPUT2, CHANGE_TX_EXTERNAL_OUTPUT]
    active_response = _blockcypher_batch_response([
        (accounts[0], 'a' * 64, 900_001),
        (accounts[1], '', None),
    ])
    inactive_response = _blockcypher_batch_response([(accounts[2], 'c' * 64, inactive_height)])
    with _mock_blockcypher_responses(
        heights=[900_001, 900_001],
        batches=[active_response, inactive_response] * 2,
    ):
        heights, transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )
        assert {tx.tx_id for tx in transactions} == (
            {'a' * 64} if inactive_height is None else {'a' * 64, 'c' * 64}
        )
        assert heights == dict.fromkeys(accounts, 900_001)
        retry_heights, retry_transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={'last_queried_block': heights[accounts[0]], 'to_timestamp': ts_now()},
        )
    assert retry_heights == heights
    assert retry_transactions == []


def test_blockcypher_checkpoint_does_not_skip_blocks_arriving_mid_query(
        bitcoin_manager: BitcoinManager,
) -> None:
    """A later batch observing a new block must not skip its unfetched earlier-batch txs."""
    accounts = [CHANGE_TX_INPUT1, CHANGE_TX_INPUT2, CHANGE_TX_EXTERNAL_OUTPUT]
    with _mock_blockcypher_responses(
        heights=[900_000, 900_001],
        batches=[
            _blockcypher_batch_response([
                (accounts[0], 'a' * 64, 900_000), (accounts[1], '', None),
            ]),
            _blockcypher_batch_response([(accounts[2], 'b' * 64, 900_001)]),
            _blockcypher_batch_response([
                (accounts[0], 'c' * 64, 900_001), (accounts[1], '', None),
            ]),
            _blockcypher_batch_response([(accounts[2], 'b' * 64, 900_001)]),
        ],
    ):
        heights, transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )
        assert {tx.tx_id for tx in transactions} == {'a' * 64, 'b' * 64}
        assert heights == dict.fromkeys(accounts, 900_000)
        retry_heights, retry_transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={'last_queried_block': heights[accounts[0]], 'to_timestamp': ts_now()},
        )
    assert retry_heights == dict.fromkeys(accounts, 900_001)
    assert {tx.tx_id for tx in retry_transactions} == {'b' * 64, 'c' * 64}


def test_blockcypher_checkpoint_preserves_transactions_after_end_timestamp(
        bitcoin_manager: BitcoinManager,
) -> None:
    """A historical query must leave excluded blocks queryable on a later refresh."""
    accounts = [CHANGE_TX_INPUT1]
    with _mock_blockcypher_responses(
        heights=[900_001, 900_001],
        batches=[_blockcypher_batch_response([(accounts[0], 'a' * 64, 900_000)])] * 2,
    ):
        heights, transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={'last_queried_block': 0, 'to_timestamp': Timestamp(1700000099)},
        )
        assert transactions == []
        assert heights == dict.fromkeys(accounts, 899_999)
        retry_heights, retry_transactions = bitcoin_manager._query_blockcypher_transactions(
            accounts=accounts,
            options={
                'last_queried_block': heights[accounts[0]],
                'to_timestamp': Timestamp(1700000100),
            },
        )
    assert retry_heights == dict.fromkeys(accounts, 900_001)
    assert [tx.tx_id for tx in retry_transactions] == ['a' * 64]


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1]])
@pytest.mark.parametrize(('processing_error', 'raw_height', 'expected_checkpoint'), [
    pytest.param(RemoteError(
        'TxIO timeout',
        cause=FailureCause.NETWORK,
    ), 900_001, 900_000, id='remote-error'),
    pytest.param(
        DeserializationError('Invalid TxIO'), 900_001, 900_000, id='deserialization-error',
    ),
    pytest.param(KeyError('inputs'), 900_001, 900_000, id='missing-key'),
    pytest.param(ValueError('Invalid script'), 900_001, 900_000, id='invalid-value'),
    pytest.param(
        UnableToDecryptRemoteData('Invalid response'), 900_001, 900_000, id='invalid-response',
    ),
    pytest.param(RemoteError(
        'TxIO timeout',
        cause=FailureCause.NETWORK,
    ), 'invalid', 900_000, id='invalid-height'),
    pytest.param(RemoteError(
        'TxIO timeout',
        cause=FailureCause.NETWORK,
    ), 900_003, 900_002, id='advance-to-safe-block'),
])
def test_blockcypher_failed_transaction_is_retried(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        processing_error: Exception,
        raw_height: int | str,
        expected_checkpoint: int,
) -> None:
    address = btc_accounts[0]
    database = bitcoin_manager.database
    with database.conn.write_ctx() as write_cursor:
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            value=900_000,
            address=address,
        )

    bitcoin_manager.api_callbacks = [
        callback for callback in bitcoin_manager.api_callbacks
        if callback.name == 'blockcypher.com'
    ]
    response = _blockcypher_batch_response([
        (address, tx_id := 'a' * 64, raw_height if isinstance(raw_height, int) else 900_001),
    ])
    failed_response = json.loads(response)
    failed_response[0]['txs'][0]['block_height'] = raw_height

    with _mock_blockcypher_responses(
        heights=[900_005, 900_005],
        batches=[json.dumps(failed_response), response],
    ):
        with patch.object(
            bitcoin_manager,
            '_process_raw_tx_from_blockcypher',
            side_effect=processing_error,
        ):
            bitcoin_manager.query_transactions(
                addresses=btc_accounts,
                from_timestamp=Timestamp(0),
                to_timestamp=ts_now(),
            )
        with database.conn.read_ctx() as cursor:
            assert database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
                address=address,
            ) == expected_checkpoint
            assert bitcoin_manager.dbtx.get_transactions(
                cursor=cursor,
                location=LOCATION_BITCOIN,
            ) == []

        bitcoin_manager.query_transactions(
            addresses=btc_accounts,
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address,
        ) == 900_005
        assert [tx.tx_id for tx in bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )] == [tx_id]
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
    assert any(
        event.group_identifier == f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx_id}' for event in events
    )


@pytest.mark.parametrize('btc_accounts', [
    pytest.param([CHANGE_TX_INPUT1, CHANGE_TX_INPUT2], id='one-batch'),
    pytest.param([
        CHANGE_TX_INPUT1, CHANGE_TX_INPUT2, CHANGE_TX_EXTERNAL_OUTPUT, CHANGE_TX_CHANGE_OUTPUT,
    ], id='multiple-batches'),
])
def test_blockcypher_fallback_preserves_batching_on_next_refresh(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    batch_responses = {
        ';'.join(btc_accounts[offset:offset + 2]): _blockcypher_batch_response([
            (address, f'{index + 1:064x}', 900_001 - index)
            for index, address in enumerate(btc_accounts[offset:offset + 2], start=offset)
        ])
        for offset in range(0, len(btc_accounts), 2)
    }
    info_requests: list[str] = []

    def mock_get(url: str, **_kwargs: Any) -> MockResponse:
        if BLOCKCHAIN_INFO_BASE_URL in url:
            info_requests.append(url)
            if len(info_requests) == 1:
                raise requests.exceptions.RequestException('blockchain.info is down')
            return MockResponse(200, json.dumps({'addresses': [], 'txs': []}))

        assert BLOCKCYPHER_BASE_URL in url
        if url == BLOCKCYPHER_BASE_URL:
            return MockResponse(200, json.dumps({'height': 900_001}))
        for batch_key, response in batch_responses.items():
            if batch_key in url:
                return MockResponse(200, response)
        raise AssertionError(f'unexpected blockcypher request {url}')

    with (
        patch('requests.get', side_effect=mock_get),
        patch.object(CachedSettings(), 'get_query_retry_limit', return_value=1),
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )
        with bitcoin_manager.database.conn.read_ctx() as cursor:
            assert {
                address: bitcoin_manager.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
                    address=address,
                )
                for address in btc_accounts
            } == dict.fromkeys(btc_accounts, 900_001)

        assert len(info_requests) == 1
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )
    assert len(info_requests) == 2
    assert '|'.join(btc_accounts) in info_requests[-1]


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1, CHANGE_TX_INPUT2]])
def test_empty_refresh_does_not_rewrite_unchanged_checkpoints(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """An empty refresh must not rewrite checkpoint rows whose height did not change.

    Previously the empty-result path wrote every address's checkpoint on every
    refresh, one identical INSERT OR REPLACE per address plus a commit, even when
    nothing had moved. Only a previously missing checkpoint still needs persisting
    (as zero); unchanged rows are left untouched.
    """
    address_old, address_new = btc_accounts
    database = bitcoin_manager.database
    with database.conn.write_ctx() as write_cursor:
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            value=900_000,
            address=address_old,
        )

    with (
        patch.object(bitcoin_manager, '_query', return_value=({}, [])),
        patch.object(database, 'set_dynamic_cache', wraps=database.set_dynamic_cache) as mock_set_cache,  # noqa: E501
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    # The unchanged checkpoint was not rewritten; the missing one was persisted as zero.
    checkpoint_writes = [
        (call.kwargs['address'], call.kwargs['value'])
        for call in mock_set_cache.call_args_list
        if call.kwargs.get('name') == DBCacheDynamic.LAST_BTC_TX_BLOCK
    ]
    assert checkpoint_writes == [(address_new, 0)]
    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address_old,
        ) == 900_000
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address_new,
        ) == 0


def test_each_raw_tx_list_is_processed_on_its_own(bitcoin_manager: BitcoinManager) -> None:
    """Test that every list of raw transactions is processed separately.

    The apis return their transactions newest first, but only within a single request. Going
    through the concatenation of two requests would stop at the first transaction older than
    the last queried block and skip everything the other request returned, and would take the
    newest queried block from the first list alone, caching a height the rest never reached.
    """
    def process(entry: dict[str, Any]) -> BitcoinTx:
        return BitcoinTx(
            tx_id=f'{entry["height"]:064x}',
            timestamp=Timestamp(1700000000),
            block_height=entry['height'],
            fee=ZERO,
            inputs=[],
            outputs=[],
        )

    new_block_heights, txs = bitcoin_manager._process_raw_tx_lists(
        raw_tx_lists=[
            [{'height': 600}, {'height': 400}],  # the last one predates the requested range
            [{'height': 900}, {'height': 550}],  # this list reaches a newer block than the first
        ],
        options={'last_queried_block': 500, 'to_timestamp': ts_now()},
        processing_fn=process,
    )
    assert [x.block_height for x in txs] == [600, 900, 550]
    assert new_block_heights == [600, 900]  # the newest block each list reached, in order


def _blockchain_info_tx(txid: str, block_height: int) -> dict[str, Any]:
    """A minimal blockchain.info transaction at the given height."""
    return {
        'hash': txid,
        'time': 1700000000,
        'block_height': block_height,
        'fee': 1000,
        'vin_sz': 1,
        'vout_sz': 1,
        'inputs': [{'index': 0, 'prev_out': {
            'value': 100000, 'script': '00', 'addr': P2WPKH_ADDRESS,
        }}],
        'out': [{'n': 0, 'value': 99000, 'script': '00', 'addr': P2WPKH_ADDRESS}],
    }


def test_blockchain_info_chunk_boundary_aligns_heights(
        bitcoin_manager: BitcoinManager,
) -> None:
    """81 addresses are queried in chunks of 80, producing two raw transaction lists.

    The per-address heights must align with those chunks: the first 80 addresses get the
    first list's height and the final address gets the second's. The addresses are
    synthetic since only the chunking and the positional alignment are under test.
    """
    accounts = [BTCAddress(f'chunk-test-address-{i:03d}') for i in range(81)]
    with patch.object(
        BitcoinManager,
        '_query_blockchain_info',
        return_value=[
            [_blockchain_info_tx(txid='a' * 64, block_height=900_001)],
            [_blockchain_info_tx(txid='b' * 64, block_height=900_000)],
        ],
    ) as query_mock:
        address_heights, _ = bitcoin_manager._query_blockchain_info_transactions(
            accounts=accounts,
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )
    assert query_mock.call_count == 1
    assert [address_heights[address] for address in accounts[:80]] == [900_001] * 80
    assert address_heights[accounts[80]] == 900_000


def _haskoin_tx(txid: str, block_height: int) -> dict[str, Any]:
    """A minimal haskoin transaction at the given height."""
    return {
        'txid': txid,
        'time': 1700000000,
        'block': {'height': block_height},
        'fee': 1000,
        'inputs': [{'value': 100000, 'pkscript': '00'}],
        'outputs': [{'value': 99000, 'pkscript': '00'}],
    }


def test_haskoin_chunk_boundary_aligns_heights(
        bitcoin_cash_manager: BitcoinCashManager,
) -> None:
    """101 addresses are queried in chunks of 100, producing two raw transaction lists.

    The per-address heights must align with those chunks: the first 100 addresses get the
    first list's height and the final address gets the second's. The addresses are
    synthetic since only the chunking and the positional alignment are under test.
    """
    accounts = [BTCAddress(f'chunk-test-address-{i:03d}') for i in range(101)]
    with (
        patch.object(BitcoinCashManager, '_check_haskoin_health'),
        patch(
            'rotkehlchen.chain.bitcoin.bch.manager.request_get',
            side_effect=[
                [_haskoin_tx(txid='a' * 64, block_height=900_001)],
                [_haskoin_tx(txid='b' * 64, block_height=900_000)],
            ],
        ),
    ):
        address_heights, _ = bitcoin_cash_manager._query_haskoin_transactions(
            base_url='https://api.haskoin.com',
            accounts=accounts,
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )
    assert [address_heights[address] for address in accounts[:100]] == [900_001] * 100
    assert address_heights[accounts[100]] == 900_000


@pytest.mark.parametrize('btc_accounts', [[CHANGE_TX_INPUT1, CHANGE_TX_CHANGE_OUTPUT]])
def test_removing_an_address_keeps_shared_transactions(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Test that removing an address only deletes the transactions no other tracked address
    was queried for.
    """
    _query_change_transaction(bitcoin_manager, btc_accounts)
    database, dbtx = bitcoin_manager.database, bitcoin_manager.dbtx
    with database.conn.read_ctx() as cursor:
        assert CHANGE_TX_ID in {  # the change tx was queried for both addresses
            x.tx_id for x in dbtx.get_transactions(cursor=cursor, location=LOCATION_BITCOIN)
        }

    with database.user_write() as write_cursor:
        database.remove_single_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.BITCOIN,
            accounts=[CHANGE_TX_CHANGE_OUTPUT],
        )

    with database.conn.read_ctx() as cursor:
        saved_tx_ids = {
            x.tx_id for x in dbtx.get_transactions(cursor=cursor, location=LOCATION_BITCOIN)
        }
        assert CHANGE_TX_ID in saved_tx_ids  # still needed by the address left tracking it
        # but its events were decoded while the removed address was tracked, so the transfer
        # to it is no longer what happened. It is pending decoding again.
        assert CHANGE_TX_ID in dbtx.get_transaction_ids(
            cursor=cursor,
            location=LOCATION_BITCOIN,
            undecoded_only=True,
        )

    with database.user_write() as write_cursor:
        database.remove_single_blockchain_accounts(
            write_cursor=write_cursor,
            blockchain=SupportedBlockchain.BITCOIN,
            accounts=[CHANGE_TX_INPUT1],
        )

    with database.conn.read_ctx() as cursor:
        assert dbtx.get_transactions(cursor=cursor, location=LOCATION_BITCOIN) == []
        assert DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_BITCOIN),
        ) == []


# Real mainnet transaction in the esplora format served by mempool.space and blockstream.info.
# Same transaction as test_p2pk: a P2PK input and a P2PK change output, for which esplora
# gives no address, plus a P2PKH output. Only the fields the deserializer uses are kept.
P2PK_TX_ID = '1db6251a9afce7025a2061a19e63c700dffc3bec368bd1883decfac353357a9d'
P2PK_ADDRESS = string_to_btc_address('1PJJygLB42VsaTgo2twFPgRT8CNz1bpGNE')
P2PK_SCRIPT = '41049464205950188c29d377eebca6535e0f3699ce4069ecd77ffebfbd0bcf95e3c134cb7d2742d800a12df41413a09ef87a80516353a2f0a280547bb5512dc03da8ac'  # noqa: E501
P2PKH_SCRIPT = '76a91431891996d28cc0214faa3760a765b40846bd035888ac'
ESPLORA_P2PK_TX: dict[str, Any] = {
    'txid': P2PK_TX_ID,
    'vin': [{
        'txid': 'd675157268aee592e02d5434414209f5673ac4d190d50e44ef6c522ee8430474',
        'vout': 1,
        'prevout': {
            'scriptpubkey': P2PK_SCRIPT,
            'scriptpubkey_type': 'p2pk',
            'value': 30000000000,
        },
        'is_coinbase': False,
    }],
    'vout': [{
        'scriptpubkey': P2PKH_SCRIPT,
        'scriptpubkey_type': 'p2pkh',
        'scriptpubkey_address': '15WvMGm9qG1wDb54TMcvgzZsfvz9KdxzoN',
        'value': 5000000000,
    }, {
        'scriptpubkey': P2PK_SCRIPT,
        'scriptpubkey_type': 'p2pk',
        'value': 25000000000,
    }],
    'fee': 0,
    'status': {
        'confirmed': True,
        'block_height': 140496,
        'block_hash': '0000000000000564f91b41d1d82f08c755a0091e7bc2811e56778d1e75f91b2f',
        'block_time': 1313042188,
    },
}
P2WPKH_ADDRESS = string_to_btc_address('bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4')
P2WPKH_SCRIPT = '0014751e76e8199196d454941c45d1b3a323f1433bd6'


def _esplora_tx(
        block_height: int | None,
        block_time: int = 1700000000,
        vin: list[dict[str, Any]] | None = None,
        vout: list[dict[str, Any]] | None = None,
        fee: int = 0,
) -> dict[str, Any]:
    """Build a minimal esplora transaction. Unconfirmed when block_height is None."""
    status: dict[str, Any] = {'confirmed': False}
    if block_height is not None:
        status = {'confirmed': True, 'block_height': block_height, 'block_time': block_time}

    return {
        'txid': f'{block_height or block_time:064x}',
        'vin': vin or [],
        'vout': vout or [],
        'fee': fee,
        'status': status,
    }


def _esplora_p2wpkh_txio(value: int, address: BTCAddress = P2WPKH_ADDRESS) -> dict[str, Any]:
    return {
        'scriptpubkey': P2WPKH_SCRIPT,
        'scriptpubkey_type': 'v0_p2wpkh',
        'scriptpubkey_address': address,
        'value': value,
    }


def test_deserialize_mempool_tx(bitcoin_manager: BitcoinManager) -> None:
    """Every TxIO of an esplora transaction is returned, so the position is the real index
    and the counts stay unset.
    """
    other = string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=150_000)}],
        vout=[_esplora_p2wpkh_txio(value=100_000, address=other), _esplora_p2wpkh_txio(value=49_000)],  # noqa: E501
        fee=1_000,
    ))
    assert tx == BitcoinTx(
        tx_id=f'{900_000:064x}',
        timestamp=Timestamp(1700000000),
        block_height=900_000,
        fee=FVal('0.00001'),
        inputs=[BtcTxIO(
            value=FVal('0.0015'),
            script=bytes.fromhex(P2WPKH_SCRIPT),
            address=P2WPKH_ADDRESS,
            direction=BtcTxIODirection.INPUT,
            io_index=0,
        )],
        outputs=[BtcTxIO(
            value=FVal('0.001'),
            script=bytes.fromhex(P2WPKH_SCRIPT),
            address=other,
            direction=BtcTxIODirection.OUTPUT,
            io_index=0,
        ), BtcTxIO(
            value=FVal('0.00049'),
            script=bytes.fromhex(P2WPKH_SCRIPT),
            address=P2WPKH_ADDRESS,
            direction=BtcTxIODirection.OUTPUT,
            io_index=1,
        )],
    )
    assert tx.is_complete


# How the mempool backends report a TxIO without an address: mempool.space omits the key or
# sets it to null, an instance on an electrum backend sets it to an empty string.
NO_ADDRESS_VARIANTS = pytest.mark.parametrize('no_address', [
    pytest.param({}, id='omitted'),
    pytest.param({'scriptpubkey_address': None}, id='null'),
    pytest.param({'scriptpubkey_address': ''}, id='empty'),
])


@NO_ADDRESS_VARIANTS
@pytest.mark.parametrize('btc_accounts', [[P2PK_ADDRESS]])
def test_deserialize_mempool_p2pk_tx(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        no_address: dict[str, Any],
) -> None:
    """Esplora gives no address for P2PK scripts, so it is derived from the public key in the
    script and the transaction decodes exactly like test_p2pk does from the other explorers.
    """
    tx = bitcoin_manager.deserialize_tx_from_mempool(ESPLORA_P2PK_TX | {
        'vin': [ESPLORA_P2PK_TX['vin'][0] | {'prevout': ESPLORA_P2PK_TX['vin'][0]['prevout'] | no_address}],  # noqa: E501
        'vout': [ESPLORA_P2PK_TX['vout'][0], ESPLORA_P2PK_TX['vout'][1] | no_address],
    })
    assert tx is not None
    assert tx.inputs[0].address == P2PK_ADDRESS
    assert tx.outputs[1].address == P2PK_ADDRESS
    assert tx.outputs[0].address == '15WvMGm9qG1wDb54TMcvgzZsfvz9KdxzoN'

    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId(P2PK_TX_ID),
        group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}{P2PK_TX_ID}',
        sequence_index=0,
        timestamp=TimestampMS(1313042188000),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=FVal('50'),
        location_label=btc_accounts[0],
        notes='Send 50 BTC to 15WvMGm9qG1wDb54TMcvgzZsfvz9KdxzoN',
    )]


def test_deserialize_mempool_malformed_p2pk_script(
        bitcoin_manager: BitcoinManager,
) -> None:
    """A P2PK script that holds no public key is a deserialization error, so the pipeline
    skips the transaction instead of crashing the whole query.
    """
    with pytest.raises(DeserializationError):
        bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
            block_height=140_496,
            vout=[{'scriptpubkey': '00ac', 'scriptpubkey_type': 'p2pk', 'value': 1}],
        ))


@NO_ADDRESS_VARIANTS
@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_deserialize_mempool_op_return_tx(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        no_address: dict[str, Any],
) -> None:
    """An op_return output has no address and keeps its script for decoding."""
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000)}],
        vout=[
            {'scriptpubkey': '6a0b68656c6c6f20776f726c64', 'scriptpubkey_type': 'op_return', 'value': 0} | no_address,  # noqa: E501
            _esplora_p2wpkh_txio(value=99_000),
        ],
        fee=1_000,
    ))
    assert tx is not None
    assert tx.outputs[0] == BtcTxIO(
        value=ZERO,
        script=bytes.fromhex('6a0b68656c6c6f20776f726c64'),
        address=None,
        direction=BtcTxIODirection.OUTPUT,
        io_index=0,
    )

    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId(tx.tx_id),
        group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx.tx_id}'),
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1700000000000)),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=(fee_amount := FVal('0.00001')),
        location_label=btc_accounts[0],
        notes=f'Spend {fee_amount} BTC for fees',
    ), BitcoinEvent(
        tx_ref=BTCTxId(tx.tx_id),
        group_identifier=group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_BTC,
        amount=ZERO,
        notes='Store text on the blockchain: hello world',
    )]


def test_deserialize_mempool_coinbase_tx(bitcoin_manager: BitcoinManager) -> None:
    """A coinbase input has no prevout and deserializes as a zero-valued placeholder input."""
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        vin=[{'is_coinbase': True, 'prevout': None}],
        vout=[_esplora_p2wpkh_txio(value=312_500_000)],
    ))
    assert tx is not None
    assert len(tx.inputs) == 1
    assert tx.inputs[0].value == ZERO
    assert tx.inputs[0].address is None
    assert tx.inputs[0].direction == BtcTxIODirection.INPUT
    assert tx.is_coinbase is True
    assert len(tx.outputs) == 1


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_coinbase_tx_to_tracked_address_is_a_reward(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A coinbase transaction pays newly minted coins to a miner. Its single input
    creates value instead of spending it, so the outputs a tracked address receives
    decode as reward events even though the input cannot be deserialized.
    """
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': True, 'prevout': None}],
        vout=[
            _esplora_p2wpkh_txio(value=312_500_000),
            _esplora_p2wpkh_txio(value=5_000, address=string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')),  # noqa: E501
        ],
        fee=0,
    ))
    assert tx is not None
    assert tx.is_coinbase is True
    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId(tx.tx_id),
        group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx.tx_id}',
        sequence_index=0,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_BTC,
        amount=FVal('3.125'),
        location_label=btc_accounts[0],
        notes='Receive 3.125 BTC as a mining reward',
    )]


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_coinbase_tx_to_untracked_addresses_decodes_to_nothing(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Outputs of a coinbase transaction that pay nobody tracked produce no events."""
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        vin=[{'is_coinbase': True, 'prevout': None}],
        vout=[
            _esplora_p2wpkh_txio(value=312_500_000, address=string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')),  # noqa: E501
            {'scriptpubkey': '6a0b68656c6c6f20776f726c64', 'scriptpubkey_type': 'op_return', 'value': 0},  # noqa: E501
        ],
        fee=0,
    ))
    assert tx is not None
    assert tx.is_coinbase is True
    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == []


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS, string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')]])  # noqa: E501
def test_coinbase_tx_with_two_tracked_addresses_gets_one_event_each(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Like mining pools paying several tracked addresses, every tracked address gets its own
    reward event with a distinct sequence index.
    """
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': True, 'prevout': None}],
        vout=[
            _esplora_p2wpkh_txio(value=312_500_000, address=btc_accounts[0]),
            _esplora_p2wpkh_txio(value=5_000, address=btc_accounts[1]),
        ],
        fee=0,
    ))
    assert tx is not None
    assert tx.is_coinbase is True
    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [
        BitcoinEvent(
            tx_ref=BTCTxId(tx.tx_id),
            group_identifier=(group_identifier := f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx.tx_id}'),
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1700000000000)),
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_BTC,
            amount=FVal('3.125'),
            location_label=btc_accounts[0],
            notes='Receive 3.125 BTC as a mining reward',
        ),
        BitcoinEvent(
            tx_ref=BTCTxId(tx.tx_id),
            group_identifier=group_identifier,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BITCOIN,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_BTC,
            amount=FVal('0.00005'),
            location_label=btc_accounts[1],
            notes='Receive 0.00005 BTC as a mining reward',
        ),
    ]


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_coinbase_tx_with_multiple_outputs_to_same_address_aggregates_into_single_event(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """When a coinbase transaction contains multiple outputs paying the same tracked address,
    the amounts are combined into a single reward event for that address, matching the
    established address-level aggregation convention of decode_transaction.
    """
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': True, 'prevout': None}],
        vout=[
            _esplora_p2wpkh_txio(value=300_000_000, address=btc_accounts[0]),
            _esplora_p2wpkh_txio(value=12_500_000, address=btc_accounts[0]),
        ],
        fee=0,
    ))
    assert tx is not None
    assert tx.is_coinbase is True
    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId(tx.tx_id),
        group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx.tx_id}',
        sequence_index=0,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_BTC,
        amount=FVal('3.125'),
        location_label=btc_accounts[0],
        notes='Receive 3.125 BTC as a mining reward',
    )]


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_incomplete_non_coinbase_tx_not_detected_as_coinbase(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """An incomplete regular transaction with missing inputs (e.g. vin_count=2, inputs=[])
    must NOT be classified as a coinbase transaction and must NOT generate mining reward events.
    """
    tx = BitcoinTx(
        tx_id='abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
        timestamp=Timestamp(1700000000),
        block_height=900_000,
        fee=FVal('0.0001'),
        inputs=[],
        outputs=[
            BtcTxIO(
                value=FVal('1.5'),
                script=b'\x00\x14' + b'\x11' * 20,
                address=btc_accounts[0],
                direction=BtcTxIODirection.OUTPUT,
                io_index=0,
            ),
        ],
        vin_count=2,
        vout_count=1,
    )
    assert tx.is_complete is False
    assert tx.is_coinbase is False

    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == []


@pytest.mark.parametrize('btc_accounts', [['1PuJjnF476W3zXfVYmJfGnouzFDAXakkL4']])
def test_deserialize_blockcypher_real_coinbase_tx(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A real BlockCypher coinbase transaction (e.g. block 900000 tx) omits both 'addresses'
    and 'output_value' fields on the coinbase input entirely, has vout_sz=5, and multiple
    null-data outputs. Deserialization must succeed and reach the coinbase decoder.
    """
    blockcypher_raw_tx = {
        'block_hash': '000000000000000000010538edbfd2d5b809a33dd83f284aeea41c6d0d96968a',
        'block_height': 900000,
        'block_index': 0,
        'hash': '21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c',
        'addresses': [
            btc_accounts[0],
        ],
        'total': 314291835,
        'fees': 0,
        'size': 392,
        'vsize': 365,
        'preference': 'low',
        'confirmed': '2025-06-06T05:42:00.123Z',
        'received': '2025-06-06T05:42:00.123Z',
        'ver': 1,
        'double_spend': False,
        'vin_sz': 1,
        'vout_sz': 5,
        'data_protocol': 'unknown',
        'confirmations': 69526,
        'inputs': [
            {
                'output_index': -1,
                'script': (
                    '03a0bb0d162f5669614254432f4d696e6564206279206e6476312f2cfabe6d6df'
                    '2d93a8929b144c37681bb0dbd323c2f2be9558c4ac93a4648ee3bea5f070d5010'
                    '0000000000000010ac16650078daec1bf295d508a963000000000000'
                ),
                'sequence': 4294967295,
                'script_type': 'empty',
                'age': 900000,
            },
        ],
        'outputs': [
            {
                'value': 314291835,
                'script': '76a914fb37342f6275b13936799def06f2eb4c0f20151588ac',
                'spent_by': '54037a000f155f1e43871272bdbecc205502b887ad75e7aade448b321fa8385b',
                'addresses': [
                    btc_accounts[0],
                ],
                'script_type': 'pay-to-pubkey-hash',
            },
            {
                'value': 0,
                'script': (
                    '6a27737973c247ca537630c8f8341c67965842a448796ff567e496700da8133f7dd2'
                    'd4e469ac2f1f00'
                ),
                'addresses': None,
                'script_type': 'null-data',
                'data_hex': (
                    '737973c247ca537630c8f8341c67965842a448796ff567e496700da8133f7dd2'
                    'd4e469ac2f1f00'
                ),
            },
            {
                'value': 0,
                'script': '6a124558534154011508000113021b1a1f120013',
                'addresses': None,
                'script_type': 'null-data',
                'data_hex': '4558534154011508000113021b1a1f120013',
            },
            {
                'value': 0,
                'script': (
                    '6a2952534b424c4f434b3a1ebb475190b26d90d37c58e4a07e520b241c061f2f220'
                    '0957bdc4e14007491a8'
                ),
                'addresses': None,
                'script_type': 'null-data',
                'data_hex': (
                    '52534b424c4f434b3a1ebb475190b26d90d37c58e4a07e520b241c061f2f220'
                    '0957bdc4e14007491a8'
                ),
            },
            {
                'value': 0,
                'script': (
                    '6a24aa21a9edbecd35348fb234841c425bf812d02d47b45bfef8c29458069e8e968e'
                    '35fe2c57'
                ),
                'addresses': None,
                'script_type': 'null-data',
                'data_hex': (
                    'aa21a9edbecd35348fb234841c425bf812d02d47b45bfef8c29458069e8e968e'
                    '35fe2c57'
                ),
            },
        ],
    }
    tx = bitcoin_manager.deserialize_tx_from_blockcypher(blockcypher_raw_tx)
    assert tx.is_coinbase is True
    assert len(tx.inputs) == 1
    assert tx.inputs[0].value == ZERO
    assert tx.inputs[0].address is None
    assert len(tx.outputs) == 5

    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId('21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c'),
        group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c',
        sequence_index=0,
        timestamp=TimestampMS(1749188520000),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_BTC,
        amount=FVal('3.14291835'),
        location_label=btc_accounts[0],
        notes='Receive 3.14291835 BTC as a mining reward',
    )]


@pytest.mark.parametrize('btc_accounts', [['1PuJjnF476W3zXfVYmJfGnouzFDAXakkL4']])
def test_deserialize_blockchain_info_real_coinbase_tx(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A real blockchain.info coinbase transaction (block 900000 tx) reports the coinbase
    input as a prev_out with value 0, an empty script and no addr. Deserialization must
    succeed and decoding must produce the mining reward, without any decode errors for the
    placeholder input or the four addressless op_return outputs.
    """
    blockchain_info_raw_tx = {
        'hash': '21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c',
        'ver': 1,
        'vin_sz': 1,
        'vout_sz': 5,
        'size': 392,
        'weight': 1460,
        'fee': 0,
        'lock_time': 0,
        'tx_index': 2691162401434660,
        'double_spend': False,
        'time': 1749188499,
        'block_index': 900000,
        'block_height': 900000,
        'inputs': [{
            'sequence': 4294967295,
            'witness': '01200000000000000000000000000000000000000000000000000000000000000000',
            'script': (
                '03a0bb0d162f5669614254432f4d696e6564206279206e6476312f2cfabe6d6df'
                '2d93a8929b144c37681bb0dbd323c2f2be9558c4ac93a4648ee3bea5f070d5010'
                '0000000000000010ac16650078daec1bf295d508a963000000000000'
            ),
            'index': 0,
            'prev_out': {
                'type': 0,
                'spent': True,
                'value': 0,
                'n': 4294967295,
                'tx_index': 0,
                'script': '',
            },
        }],
        'out': [
            {
                'type': 0,
                'spent': True,
                'value': 314291835,
                'n': 0,
                'tx_index': 2691162401434660,
                'script': '76a914fb37342f6275b13936799def06f2eb4c0f20151588ac',
                'addr': btc_accounts[0],
            },
            {
                'type': 0,
                'spent': False,
                'value': 0,
                'n': 1,
                'tx_index': 2691162401434660,
                'script': '6a27737973c247ca537630c8f8341c67965842a448796ff567e496700da8133f7dd2d4e469ac2f1f00',  # noqa: E501
            },
            {
                'type': 0,
                'spent': False,
                'value': 0,
                'n': 2,
                'tx_index': 2691162401434660,
                'script': '6a124558534154011508000113021b1a1f120013',
            },
            {
                'type': 0,
                'spent': False,
                'value': 0,
                'n': 3,
                'tx_index': 2691162401434660,
                'script': '6a2952534b424c4f434b3a1ebb475190b26d90d37c58e4a07e520b241c061f2f2200957bdc4e14007491a8',  # noqa: E501
            },
            {
                'type': 0,
                'spent': False,
                'value': 0,
                'n': 4,
                'tx_index': 2691162401434660,
                'script': '6a24aa21a9edbecd35348fb234841c425bf812d02d47b45bfef8c29458069e8e968e35fe2c57',  # noqa: E501
            },
        ],
    }
    tx = bitcoin_manager.deserialize_tx_from_blockchain_info(blockchain_info_raw_tx)
    assert tx is not None
    assert tx.is_coinbase is True
    assert len(tx.inputs) == 1
    assert tx.inputs[0].value == ZERO
    assert tx.inputs[0].address is None
    assert len(tx.outputs) == 5

    bitcoin_manager.refresh_tracked_accounts()
    assert bitcoin_manager.decode_transaction(tx) == [BitcoinEvent(
        tx_ref=BTCTxId('21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c'),
        group_identifier=f'{BTC_GROUP_IDENTIFIER_PREFIX}21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c',
        sequence_index=0,
        timestamp=TimestampMS(1749188499000),
        location=LOCATION_BITCOIN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_BTC,
        amount=FVal('3.14291835'),
        location_label=btc_accounts[0],
        notes='Receive 3.14291835 BTC as a mining reward',
    )]


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_coinbase_tx_decoding_does_not_emit_spurious_decode_errors(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Decoding a coinbase transaction with zero-valued placeholder input and addressless
    OP_RETURN outputs does not log any 'Failed to decode' errors.
    """
    tx = BitcoinTx(
        tx_id='21a71ec52cee51aa32db9cb7c1d2a3f016ce9a182403a7d1892761c397c87c4c',
        timestamp=Timestamp(1700000000),
        block_height=900_000,
        fee=ZERO,
        inputs=[
            BtcTxIO(
                value=ZERO,
                script=b'\x03\x60\xbb\x0d',
                address=None,
                direction=BtcTxIODirection.INPUT,
                io_index=0,
            ),
        ],
        outputs=[
            BtcTxIO(
                value=FVal('3.125'),
                script=b'\x00\x14' + b'\x11' * 20,
                address=btc_accounts[0],
                direction=BtcTxIODirection.OUTPUT,
                io_index=0,
            ),
            BtcTxIO(
                value=ZERO,
                script=b'\x6a\x24\xaa\x21\xa9\xed',
                address=None,
                direction=BtcTxIODirection.OUTPUT,
                io_index=1,
            ),
        ],
        vin_count=1,
        vout_count=2,
    )
    assert tx.is_coinbase is True

    bitcoin_manager.refresh_tracked_accounts()
    with caplog.at_level(logging.ERROR):
        events = bitcoin_manager.decode_transaction(tx)

    assert len(events) == 1
    assert events[0].event_subtype == HistoryEventSubType.REWARD
    assert 'Failed to decode' not in caplog.text


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
@pytest.mark.parametrize('tracked_input', [True, False])
def test_malformed_op_return_logging(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        caplog: pytest.LogCaptureFixture,
        tracked_input: bool,
) -> None:
    tx = bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(
        block_height=900_000,
        vin=[{'prevout': _esplora_p2wpkh_txio(
            value=100_000,
            address=btc_accounts[0] if tracked_input else P2PK_ADDRESS,
        )}],
        vout=[
            _esplora_p2wpkh_txio(value=100_000),
            {'scriptpubkey': '6a4c', 'scriptpubkey_type': 'op_return', 'value': 0},
        ],
    ))
    assert tx is not None
    bitcoin_manager.refresh_tracked_accounts()
    with caplog.at_level(logging.ERROR):
        bitcoin_manager.decode_transaction(tx)

    assert ('Failed to decode' in caplog.text) is tracked_input


def test_deserialize_mempool_unconfirmed_tx(bitcoin_manager: BitcoinManager) -> None:
    assert bitcoin_manager.deserialize_tx_from_mempool(_esplora_tx(block_height=None)) is None


def _mock_esplora_pages(pages: dict[str, Any]) -> Any:
    """Serve the given json responses keyed by the path after `/api`, via requests.get."""
    def router(url: str, **kwargs: Any) -> MockResponse:
        path = url.removeprefix('https://mempool.example/api')
        assert path in pages, f'unexpected esplora request {url}'
        return MockResponse(200, json.dumps(pages[path]))

    return patch('requests.get', side_effect=router)


def test_mempool_pagination_stops_at_last_queried_block(
        bitcoin_manager: BitcoinManager,
) -> None:
    """Mempool pages have no fixed size (10 on electrum backends, 25 on mempool.space), so
    pages are followed via the last txid until one ends at or below the last queried
    block. Unconfirmed entries come first and are skipped by the processing.
    """
    progress_callback = MagicMock()
    address_a = P2WPKH_ADDRESS
    address_b = string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')
    page_1 = [
        _esplora_tx(block_height=None),
        _esplora_tx(block_height=900_010, block_time=1700000300),
        _esplora_tx(block_height=900_005, block_time=1700000200),
        _esplora_tx(block_height=900_001, block_time=1700000100),
    ]
    page_2 = [
        _esplora_tx(block_height=899_990, block_time=1699999000),
        _esplora_tx(block_height=850_000, block_time=1600000000),
    ]
    with _mock_esplora_pages({
        f'/address/{address_a}/txs': page_1,
        f'/address/{address_a}/txs?after_txid={page_1[-1]["txid"]}': page_2,
        f'/address/{address_b}/txs': [],
    }) as requests_mock:
        block_heights, txs = bitcoin_manager._query_mempool_transactions(
            base_url='https://mempool.example/api',
            accounts=[address_a, address_b],
            options={
                'last_queried_block': 880_000,
                'to_timestamp': ts_now(),
                'progress_callback': progress_callback,
            },
        )

    assert requests_mock.call_count == 3  # no request for the page after 850_000
    assert block_heights == {address_a: 900_010, address_b: 880_000}  # the address with no new txs keeps its last queried block  # noqa: E501
    assert [tx.block_height for tx in txs] == [900_010, 900_005, 900_001, 899_990]
    assert progress_callback.call_args_list == [
        call(Timestamp(1700000100)),
        call(Timestamp(1600000000)),
    ]


def test_mempool_pagination_with_only_unconfirmed_first_page(
        bitcoin_manager: BitcoinManager,
) -> None:
    """A first page holding only mempool entries is paged past via its last entry, and the
    confirmed history follows.
    """
    address = P2WPKH_ADDRESS
    unconfirmed_txs = [_esplora_tx(block_height=None, block_time=1), _esplora_tx(block_height=None, block_time=2)]  # noqa: E501
    confirmed_tx = _esplora_tx(block_height=900_010, block_time=1700000300)
    with _mock_esplora_pages({
        f'/address/{address}/txs': unconfirmed_txs,
        f'/address/{address}/txs?after_txid={unconfirmed_txs[-1]["txid"]}': [confirmed_tx],
        f'/address/{address}/txs?after_txid={confirmed_tx["txid"]}': [],
    }) as requests_mock:
        block_heights, txs = bitcoin_manager._query_mempool_transactions(
            base_url='https://mempool.example/api',
            accounts=[address],
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )

    assert requests_mock.call_count == 3
    assert block_heights == {address: 900_010}
    assert [tx.tx_id for tx in txs] == [confirmed_tx['txid']]


def test_mempool_pagination_stops_on_a_repeated_page(bitcoin_manager: BitcoinManager) -> None:
    """A mempool instance on an electrum backend serves the first page again when asked for
    the transactions after the newest one of the address. That must end the history
    instead of looping forever.
    """
    address = P2WPKH_ADDRESS
    tx = _esplora_tx(block_height=900_010, block_time=1700000300)
    with _mock_esplora_pages({
        f'/address/{address}/txs': [tx],
        f'/address/{address}/txs?after_txid={tx["txid"]}': [tx],
    }) as requests_mock:
        block_heights, txs = bitcoin_manager._query_mempool_transactions(
            base_url='https://mempool.example/api',
            accounts=[address],
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )

    assert requests_mock.call_count == 2
    assert block_heights == {address: 900_010}
    assert [x.tx_id for x in txs] == [tx['txid']]


@pytest.mark.parametrize('first_page_confirmed', [True, False])
def test_mempool_pagination_falls_back_to_chain_pages(
        bitcoin_manager: BitcoinManager,
        first_page_confirmed: bool,
) -> None:
    """The esplora of blockstream ignores `after_txid` and serves the first page again. A
    repeated page with more than one transaction known means that, so the confirmed
    history is paged via esplora's `/txs/chain/{txid}` from the last confirmed transaction
    of the first page, or from the start when the first page held only mempool entries.
    """
    address = P2WPKH_ADDRESS
    unconfirmed_txs = [_esplora_tx(block_height=None, block_time=1), _esplora_tx(block_height=None, block_time=2)]  # noqa: E501
    confirmed_txs = [
        _esplora_tx(block_height=900_010, block_time=1700000300),
        _esplora_tx(block_height=900_005, block_time=1700000200),
        _esplora_tx(block_height=899_990, block_time=1699999000),
        _esplora_tx(block_height=850_000, block_time=1600000000),
    ]
    if first_page_confirmed:
        page_1 = unconfirmed_txs + confirmed_txs[:2]
        chain_page_1_path = f'/address/{address}/txs/chain/{confirmed_txs[1]["txid"]}'
    else:
        page_1 = unconfirmed_txs
        chain_page_1_path = f'/address/{address}/txs/chain'

    with _mock_esplora_pages({
        f'/address/{address}/txs': page_1,
        f'/address/{address}/txs?after_txid={page_1[-1]["txid"]}': page_1,
        chain_page_1_path: confirmed_txs[2:3] if first_page_confirmed else confirmed_txs[:3],
        f'/address/{address}/txs/chain/{confirmed_txs[2]["txid"]}': confirmed_txs[3:],
    }) as requests_mock:
        block_heights, txs = bitcoin_manager._query_mempool_transactions(
            base_url='https://mempool.example/api',
            accounts=[address],
            options={'last_queried_block': 880_000, 'to_timestamp': ts_now()},
        )

    assert requests_mock.call_count == 4  # no request for the page after 850_000
    assert block_heights == {address: 900_010}
    assert [tx.block_height for tx in txs] == [900_010, 900_005, 899_990]


def test_mempool_pagination_fails_when_chain_pages_repeat_too(
        bitcoin_manager: BitcoinManager,
) -> None:
    """An api serving a known page under both paginations can't be paged. That must fail the
    query, so that no block height gets cached past the history it never reached.
    """
    address = P2WPKH_ADDRESS
    page = [_esplora_tx(block_height=900_010), _esplora_tx(block_height=900_005)]
    with (
        _mock_esplora_pages({
            f'/address/{address}/txs': page,
            f'/address/{address}/txs?after_txid={page[-1]["txid"]}': page,
            f'/address/{address}/txs/chain/{page[-1]["txid"]}': page,
        }),
        pytest.raises(RemoteError, match='served an already seen page'),
    ):
        bitcoin_manager._query_mempool_transactions(
            base_url='https://mempool.example/api',
            accounts=[address],
            options={'last_queried_block': 0, 'to_timestamp': ts_now()},
        )


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_custom_mempool_api_queries_transactions(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A custom mempool endpoint serves transactions too, not only balances."""
    with patch(
        'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
        return_value=None,
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')

    assert len(bitcoin_manager.api_callbacks) == 1
    assert bitcoin_manager.api_callbacks[0].transactions_fn is not None

    tx = _esplora_tx(
        block_height=900_000,
        block_time=1700000000,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000)}],
        vout=[_esplora_p2wpkh_txio(value=99_000, address=string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8'))],  # noqa: E501
        fee=1_000,
    )
    with _mock_esplora_pages({
        f'/address/{btc_accounts[0]}/txs': [tx],
        f'/address/{btc_accounts[0]}/txs?after_txid={tx["txid"]}': [],
    }):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    database = bitcoin_manager.database
    with database.conn.read_ctx() as cursor:
        assert [x.tx_id for x in bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        )] == [tx['txid']]
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=btc_accounts[0],
        ) == 900_000
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_BITCOIN),
        )

    assert [(x.event_type, x.event_subtype, x.amount) for x in events] == [
        (HistoryEventType.SPEND, HistoryEventSubType.FEE, FVal('0.00001')),
        (HistoryEventType.SPEND, HistoryEventSubType.NONE, FVal('0.00099')),
    ]


@pytest.mark.parametrize(
    'btc_accounts',
    [[P2WPKH_ADDRESS, string_to_btc_address('bc1qzg82aqxsqd0kuawsrkklj8s78mvmdzm5f70vn8')]],
)
def test_checkpoint_does_not_advance_past_unfetched_blocks(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A block arriving between the sequential per-address queries of a mempool api must
    not advance the checkpoint of an address past transactions it never fetched.

    Regression test for https://github.com/rotki/rotki/issues/13182: address A is queried
    first while the chain is at block 900_000, then block 900_001 arrives with a
    transaction for B before B is queried. Only B's checkpoint may advance to 900_001;
    A's transaction in that block is still unfetched and a later refresh must find it.
    """
    address_a, address_b = btc_accounts
    tx_a = _esplora_tx(
        block_height=900_000,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000, address=address_a)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=99_000, address=address_a)],
        fee=1_000,
    )
    tx_b = _esplora_tx(
        block_height=900_001,
        block_time=1700000001,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=200_000, address=address_b)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=199_000, address=address_b)],
        fee=1_000,
    )
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages({
            f'/address/{address_a}/txs': [tx_a],
            f'/address/{address_a}/txs?after_txid={tx_a["txid"]}': [],
            f'/address/{address_b}/txs': [tx_b],
            f'/address/{address_b}/txs?after_txid={tx_b["txid"]}': [],
        }),
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    database = bitcoin_manager.database
    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address_a,
        ) == 900_000
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address_b,
        ) == 900_001

    # A later refresh exposes A's block-900001 transaction. It must be saved and decoded,
    # proving the missed transaction is picked up rather than skipped for good.
    tx_a2 = _esplora_tx(
        block_height=900_001,
        block_time=1700000002,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=99_000, address=address_a)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=97_000, address=address_a)],
        fee=2_000,
    )
    tx_a2['txid'] = 'a' * 64  # the helper derives the txid from the block height
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages({
            f'/address/{address_a}/txs': [tx_a2],
            f'/address/{address_a}/txs?after_txid={tx_a2["txid"]}': [],
            f'/address/{address_b}/txs': [tx_b],
            f'/address/{address_b}/txs?after_txid={tx_b["txid"]}': [],
        }),
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    with database.conn.read_ctx() as cursor:
        assert tx_a2['txid'] in [
            x.tx_id for x in bitcoin_manager.dbtx.get_transactions(
                cursor=cursor,
                location=LOCATION_BITCOIN,
            )
        ]
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address_a,
        ) == 900_001
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
    assert any(tx_a2['txid'] in event.group_identifier for event in events)


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_checkpoint_rolls_back_when_saving_fails(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """Checkpoints and transactions share one write transaction: if saving the fetched
    transactions fails, the checkpoint must roll back with them, so the next refresh
    re-queries from the old checkpoint instead of skipping the transactions that were
    never stored. The address already has a checkpoint, so the test actually exercises
    the checkpoint write: a newly tracked address would skip it and keep the assertion
    true even if the atomicity broke.
    """
    address = btc_accounts[0]
    database = bitcoin_manager.database
    with database.conn.write_ctx() as write_cursor:  # seed the existing checkpoint
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            value=900_000,
            address=address,
        )
    tx = _esplora_tx(
        block_height=900_001,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000, address=address)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=99_000, address=address)],
        fee=1_000,
    )
    pages = {
        f'/address/{address}/txs': [tx],
        f'/address/{address}/txs?after_txid={tx["txid"]}': [],
    }
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages(pages),
        patch.object(bitcoin_manager, '_save_transactions', side_effect=RuntimeError('boom')),
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        with pytest.raises(RuntimeError, match='boom'):
            bitcoin_manager.query_transactions(
                from_timestamp=Timestamp(0),
                to_timestamp=ts_now(),
                addresses=btc_accounts,
            )

    with database.conn.read_ctx() as cursor:
        # The checkpoint write was rolled back together with the failed save, so the
        # previously stored 900_000 is still there instead of the new 900_001.
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address,
        ) == 900_000
        assert bitcoin_manager.dbtx.get_transactions(
            cursor=cursor,
            location=LOCATION_BITCOIN,
        ) == []

    # A later refresh re-queries from the old checkpoint and stores everything.
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages(pages),
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address,
        ) == 900_001
        assert tx['txid'] in [
            x.tx_id for x in bitcoin_manager.dbtx.get_transactions(
                cursor=cursor,
                location=LOCATION_BITCOIN,
            )
        ]


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_migrated_address_failed_decode_keeps_checkpoint(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """A v53->v54 migrated address keeps a stored zero checkpoint instead of a missing
    row, so it is not treated as newly tracked: its checkpoint is persisted together
    with the saved transactions, before decoding. If that first decode fails, the
    checkpoint must stay at the persisted height, so the next refresh does not pull
    the full history from block zero again; the pending decode is retried through
    the empty-result path instead.
    """
    address = btc_accounts[0]
    database = bitcoin_manager.database
    with database.conn.write_ctx() as write_cursor:  # the upgrade reset the row to 0
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            value=0,
            address=address,
        )
    tx = _esplora_tx(
        block_height=900_001,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000, address=address)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=99_000, address=address)],
        fee=1_000,
    )
    pages = {
        f'/address/{address}/txs': [tx],
        f'/address/{address}/txs?after_txid={tx["txid"]}': [],
    }
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages(pages),
        patch.object(bitcoin_manager, 'decode_transactions', side_effect=RuntimeError('boom')),
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        with pytest.raises(RuntimeError, match='boom'):
            bitcoin_manager.query_transactions(
                from_timestamp=Timestamp(0),
                to_timestamp=ts_now(),
                addresses=btc_accounts,
            )

    with database.conn.read_ctx() as cursor:
        # The checkpoint was persisted before decoding, so the failed decode does not
        # send the next refresh back to block zero. Had the upgrade deleted the row,
        # the address would have counted as newly tracked and the checkpoint would
        # still be missing here.
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address,
        ) == 900_001

    # The retry finds nothing new, so the empty-result path decodes the pending
    # transaction instead of re-pulling the full history. The mempool query is
    # watched to prove the retry resumes from the persisted checkpoint rather
    # than block zero.
    with (
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
            return_value=None,
        ),
        _mock_esplora_pages({f'/address/{address}/txs': []}),
        patch(
            'rotkehlchen.chain.bitcoin.btc.manager.query_mempool_address_transactions',
            wraps=query_mempool_address_transactions,
        ) as mock_mempool_query,
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    assert mock_mempool_query.call_count == 1
    assert mock_mempool_query.call_args.kwargs['last_queried_block'] == 900_001

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=address,
        ) == 900_001
        assert tx['txid'] in [
            x.tx_id for x in bitcoin_manager.dbtx.get_transactions(
                cursor=cursor,
                location=LOCATION_BITCOIN,
            )
        ]
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
    assert any(tx['txid'] in event.group_identifier for event in events)


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
@pytest.mark.parametrize('include_new_transactions', [
    pytest.param(False, id='empty-refresh'),
    pytest.param(True, id='mixed-refresh'),
])
def test_failed_initial_redecode_is_retried(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
        include_new_transactions: bool,
) -> None:
    tracked = btc_accounts[0]
    new_address = string_to_btc_address('1G3MiaKdccQmiTr4gYSKmrCVDaLQ5nvBRp')
    tx = _esplora_tx(
        block_height=900_000,
        vin=[{'is_coinbase': False, 'prevout': _esplora_p2wpkh_txio(value=100_000, address=tracked)}],  # noqa: E501
        vout=[_esplora_p2wpkh_txio(value=99_000, address=new_address)],
        fee=1_000,
    )
    with (
        patch.object(BitcoinManager, '_connect_node', return_value=None),
        _mock_esplora_pages({
            f'/address/{tracked}/txs': [tx],
            f'/address/{tracked}/txs?after_txid={tx["txid"]}': [],
        }),
    ):
        bitcoin_manager.set_custom_mempool_api('https://mempool.example')
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=btc_accounts,
        )

    database = bitcoin_manager.database
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.BITCOIN,
                address=new_address,
            )],
        )

    new_tx = _esplora_tx(
        block_height=900_001,
        vin=tx['vin'],
        vout=tx['vout'],
        fee=1_000,
    )
    pages = {
        f'/address/{new_address}/txs': [],
        f'/address/{tracked}/txs': [new_tx] if include_new_transactions else [],
        f'/address/{tracked}/txs?after_txid={new_tx["txid"]}': [],
    }
    addresses = [tracked, new_address] if include_new_transactions else [new_address]
    with (
        _mock_esplora_pages(pages),
        patch.object(bitcoin_manager, 'decode_transactions', side_effect=RuntimeError('boom')),
        pytest.raises(RuntimeError, match='boom'),
    ):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=addresses,
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=new_address,
        ) is None
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=tracked,
        ) == (900_001 if include_new_transactions else 900_000)
        assert {
            saved_tx.tx_id for saved_tx in bitcoin_manager.dbtx.get_transactions(
                cursor=cursor,
                location=LOCATION_BITCOIN,
            )
        } == ({tx['txid'], new_tx['txid']} if include_new_transactions else {tx['txid']})
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
    assert any(
        event.group_identifier == f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx["txid"]}' and
        event.event_type == HistoryEventType.SPEND and
        event.event_subtype == HistoryEventSubType.NONE
        for event in events
    )

    with _mock_esplora_pages(pages):
        bitcoin_manager.query_transactions(
            from_timestamp=Timestamp(0),
            to_timestamp=ts_now(),
            addresses=addresses,
        )

    with database.conn.read_ctx() as cursor:
        assert database.get_dynamic_cache(
            cursor=cursor,
            name=DBCacheDynamic.LAST_BTC_TX_BLOCK,
            address=new_address,
        ) == 0
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )
    assert any(
        event.group_identifier == f'{BTC_GROUP_IDENTIFIER_PREFIX}{tx["txid"]}' and
        event.event_type == HistoryEventType.TRANSFER and event.location_label == tracked
        for event in events
    )


@pytest.mark.parametrize('btc_accounts', [[P2WPKH_ADDRESS]])
def test_custom_mempool_api_setting_is_queried_under_its_api_path(
        bitcoin_manager: BitcoinManager,
        btc_accounts: list[BTCAddress],
) -> None:
    """The setting keeps the endpoint as entered, without the /api path that
    set_custom_mempool_api adds. A manager created from the setting at login must add it
    too, or every query hits the web ui of the instance and gets html back.
    """
    cached_settings = MagicMock()
    cached_settings.return_value.get_entry.return_value = 'https://mempool.example'
    with patch('rotkehlchen.chain.bitcoin.btc.manager.CachedSettings', cached_settings):
        manager = BitcoinManager(database=bitcoin_manager.database)

    assert [x.name for x in manager.api_callbacks] == ['custom mempool api']
    with _mock_esplora_pages({
        f'/address/{btc_accounts[0]}': {'chain_stats': {'funded_txo_sum': 1000, 'spent_txo_sum': 0, 'tx_count': 1}},  # noqa: E501
    }):
        assert manager.have_transactions(btc_accounts) == {
            btc_accounts[0]: (True, FVal('0.00001')),
        }
