from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.constants import CPT_KRAKEN
from rotkehlchen.chain.ethereum.decoding.constants import CPT_GNOSIS_CHAIN
from rotkehlchen.chain.evm.decoding.monerium.constants import CPT_MONERIUM
from rotkehlchen.chain.hyperliquid.constants import CPT_HYPER
from rotkehlchen.constants import HOUR_IN_SECONDS, ONE
from rotkehlchen.constants.assets import (
    A_AAVE,
    A_BAT,
    A_BTC,
    A_DAI,
    A_ETH,
    A_EUR,
    A_GLM,
    A_GNO,
    A_MKR,
    A_REP,
    A_SAI,
    A_USD,
    A_USDC,
    A_WETH_OPT,
    A_WSOL,
)
from rotkehlchen.constants.timing import SAI_DAI_MIGRATION_TS
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import (
    DEFAULT_ASSET_MOVEMENT_TIME_RANGE,
    ModifiableDBSettings,
)
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    AssetMovementExtraData,
    AssetMovementSubtype,
)
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BASE,
    LOCATION_BITSTAMP,
    LOCATION_BYBIT,
    LOCATION_COINBASE,
    LOCATION_COINBASEPRO,
    LOCATION_ETHEREUM,
    LOCATION_GEMINI,
    LOCATION_HYPERLIQUID,
    LOCATION_KRAK,
    LOCATION_KRAKEN,
    LOCATION_OPTIMISM,
    LOCATION_POLONIEX,
    LOCATION_SOLANA,
)
from rotkehlchen.tasks import events as task_events
from rotkehlchen.tasks.events import match_asset_movements
from rotkehlchen.tests.fixtures import MockedWsMessage
from rotkehlchen.tests.unit.test_eth2 import HOUR_IN_MILLISECONDS
from rotkehlchen.tests.utils.factories import (
    make_evm_address,
    make_evm_tx_hash,
    make_solana_address,
    make_solana_signature,
)
from rotkehlchen.types import ChecksumEvmAddress, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


def _match_and_check(database: DBHandler, expected_matches: list[tuple[int, int]]) -> None:
    """Helper function for testing that the expected events are properly matched."""
    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()) == set(expected_matches)


def _get_match_for_movement(cursor: DBCursor, movement_id: int | None) -> int | None:
    """Helper function to check the id of the event matched with a movement."""
    return None if (result := cursor.execute(
        'SELECT right_event_id FROM history_event_links WHERE link_type=? AND left_event_id=?',
        (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(), movement_id),
    ).fetchone()) is None else result[0]


@pytest.mark.parametrize(
    ('movement_subtype', 'event_type'),
    [
        (HistoryEventSubType.RECEIVE, HistoryEventType.DEPOSIT),
        (HistoryEventSubType.SPEND, HistoryEventType.WITHDRAWAL),
    ],
)
def test_match_hyperliquid_core_movement_with_evm_bridge_event(
        database: DBHandler,
        movement_subtype: AssetMovementSubtype,
        event_type: HistoryEventType,
) -> None:
    """Match Core deposits and withdrawals with their Arbitrum bridge events."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(movement := AssetMovement(
                identifier=1,
                location=LOCATION_HYPERLIQUID,
                event_subtype=movement_subtype,
                timestamp=TimestampMS(1740826458000),
                asset=(arb_usdc := Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831')),  # noqa: E501
                amount=FVal('500.59'),
                unique_id='hyperliquid-core-movement',
                location_label=make_evm_address(),
            )), (bridge_event := EvmEvent(
                identifier=2,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=movement.timestamp,
                location=LOCATION_ARBITRUM_ONE,
                event_type=event_type,
                event_subtype=HistoryEventSubType.BRIDGE,
                asset=arb_usdc,
                amount=movement.amount,
                counterparty=CPT_HYPER,
            ))],
        )

    assert movement.identifier is not None
    assert bridge_event.identifier is not None
    _match_and_check(database, [(movement.identifier, bridge_event.identifier)])


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_match_asset_movements(database: DBHandler) -> None:
    """Test that the asset movement matching logic works correctly.

    Adds some test events to the DB, runs the matching, and checks that events were properly
    matched and updated. Then runs the matching again to check that already matched events
    are properly excluded from subsequent matching.
    """
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # deposit1, Fiat, should be auto ignored
                location=LOCATION_GEMINI,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1500000000000),
                asset=A_USD,
                amount=FVal('100'),
                unique_id='1',
                location_label='Gemini 1',
            ), (deposit2 := AssetMovement(  # deposit2, two matches, one with tx ref
                location=LOCATION_GEMINI,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='2',
                extra_data=AssetMovementExtraData(
                    blockchain='eth',
                    transaction_id=str(tx_ref := make_evm_tx_hash()),
                ),
                location_label='Gemini 2',
            )), EvmEvent(  # deposit2's matched event, same tx ref
                tx_ref=tx_ref,
                sequence_index=0,
                timestamp=TimestampMS(deposit2.timestamp - 60000),  # timestamp differs some but is < 1 hour different.  # noqa: E501
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.1'),
                counterparty=CPT_MONERIUM,
                notes='Important info',
                location_label=make_evm_address(),
            ), (deposit_2_wrong_ref_event := EvmEvent(  # deposit2 similar event, wrong tx ref
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=deposit2.timestamp,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.1'),
            )), (withdrawal1 := AssetMovement(  # withdrawal1, with matched event
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=A_USDC,
                amount=FVal('0.2'),
                unique_id='3',
                location_label='Coinbase 1',
            )), EvmEvent(  # withdrawal1's matched event, already an exchange_transfer/receive, but notes and counterparty will be updated.  # noqa: E501
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=withdrawal1.timestamp,
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=FVal('0.2'),
                location_label=(withdrawal1_user_address := make_evm_address()),
            ), (withdrawal1_wrong_amount_event := EvmEvent(  # similar to withdrawal1's matched event, but the amount is wrong  # noqa: E501
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=withdrawal1.timestamp,
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=FVal('0.21'),
            )), (withdrawal1_wrong_ts_event := EvmEvent(  # similar to withdrawal1's matched event, but timestamp is farther away than the time range  # noqa: E501
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(withdrawal1.timestamp + ts_sec_to_ms(Timestamp(DEFAULT_ASSET_MOVEMENT_TIME_RANGE + 1))),  # noqa: E501
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                amount=FVal('0.2'),
            )), (withdrawal2 := AssetMovement(  # withdrawal2, with two similar events
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1530000000000),
                asset=A_USDC,
                amount=FVal('0.3'),
                unique_id='4',
                location_label='Kraken 1',
            )), EvmEvent(  # withdrawal2 possible event 1
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=withdrawal2.timestamp,
                location=LOCATION_BASE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('0.3'),
            ), EvmEvent(  # withdrawal2 possible event 2
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=withdrawal2.timestamp,
                location=LOCATION_BASE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('0.3'),
            ), (withdrawal3 := AssetMovement(  # withdrawal3, no matched events
                location=LOCATION_BYBIT,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1540000000000),
                asset=A_BTC,
                amount=FVal('0.4'),
                unique_id='5',
                location_label='Bybit 1',
            )), (deposit3 := AssetMovement(  # deposit3, with fee
                location=LOCATION_BYBIT,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1550000000000),
                asset=A_USDC,
                amount=FVal('99'),
                unique_id='6',
            )), AssetMovement(  # deposit3 fee
                location=LOCATION_BYBIT,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=TimestampMS(1550000000000),
                asset=A_USDC,
                amount=ONE,
                unique_id='6',
            ), SolanaEvent(  # deposit3 match, amount includes fee
                tx_ref=make_solana_signature(),
                sequence_index=0,
                timestamp=TimestampMS(1550000000000),
                location=LOCATION_SOLANA,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('100'),
                location_label=(deposit3_user_address := make_solana_address()),
            ), AssetMovement(  # deposit5, for blockchain that will have no transactions
                location=LOCATION_GEMINI,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1555000000000),
                asset=A_ETH,
                amount=FVal('0.6'),
                unique_id='9',
                location_label='Gemini 1',
                extra_data=AssetMovementExtraData(blockchain='monero'),
            ), (withdrawal4 := AssetMovement(  # withdrawal4, with another asset movement for the matched event  # noqa: E501
                location=LOCATION_BITSTAMP,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1560000000000),
                asset=A_USDC,
                amount=FVal('5.5'),
                unique_id='7',
                location_label='Bitstamp 1',
            )), (withdrawal4_matched_event := AssetMovement(  # withdrawal4's matched event
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1560000000001),
                asset=A_USDC,
                amount=FVal('5.49'),  # Slightly different amount but within the tolerance so will still auto match and add a fee event to cover the difference. # noqa: E501
                unique_id='8',
                location_label='Kraken 1',
            ))],
        )

    match_asset_movements(database=database)

    with database.conn.read_ctx() as cursor:
        all_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('sequence_index', True),
                ('history_events_identifier', True),
            ]),
        )

    asset_movements = [
        event for event in all_events
        if isinstance(event, (AssetMovement, HistoryEvent))
    ]  # include plain history events so the adjustments are included.
    events = [event for event in all_events if isinstance(event, OnchainEvent)]

    assert len(events) == 8
    # Corresponding event for deposit2
    assert (deposit2_matched_event := events[0]).event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert deposit2_matched_event.event_subtype == HistoryEventSubType.SPEND
    assert deposit2_matched_event.notes == 'Important info'  # Notes shouldn't be updated on monerium events.  # noqa: E501
    assert deposit2_matched_event.counterparty == LOCATION_GEMINI
    # Second event matching deposit2 but with the wrong ref. Unmodified.
    # (except for identifier since its from the db here)
    deposit_2_wrong_ref_event.identifier = events[1].identifier
    assert events[1] == deposit_2_wrong_ref_event
    # Corresponding event for withdrawal1
    assert (withdrawal1_matched_event := events[2]).event_type == HistoryEventType.EXCHANGE_TRANSFER  # noqa: E501
    assert withdrawal1_matched_event.event_subtype == HistoryEventSubType.RECEIVE
    assert withdrawal1_matched_event.notes == f'Receive 0.2 USDC in {withdrawal1_user_address} from Coinbase'  # noqa: E501
    assert withdrawal1_matched_event.counterparty == LOCATION_COINBASE
    # Second event matching withdrawal1 but with the wrong amount. Unmodified.
    withdrawal1_wrong_amount_event.identifier = events[3].identifier
    assert events[3] == withdrawal1_wrong_amount_event
    # Third event matching withdrawal1 but with the wrong timestamp. Unmodified.
    withdrawal1_wrong_ts_event.identifier = events[4].identifier
    assert events[4] == withdrawal1_wrong_ts_event
    # The next two events are related to withdrawal2,
    # but neither are modified since both match.
    assert all(event.notes is None for event in events[5:7])
    # Corresponding event for deposit3
    assert (deposit3_matched_event := events[7]).event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert deposit3_matched_event.event_subtype == HistoryEventSubType.SPEND
    # Check that the note has been updated but doesn't include the 'to {exchange}' part since
    # deposit3 doesn't have a location_label set.
    assert deposit3_matched_event.notes == f'Send 100 USDC from {deposit3_user_address} to Bybit'
    assert deposit3_matched_event.counterparty == LOCATION_BYBIT

    # Last two events should be withdrawal4's matched event and a new adjustment event to cover the
    # difference between withdrawal4 and its matched event. Note that since the matched event is
    # also an asset movement in this case, the adjustment is actually added to the group of the
    # matched event since it gets processed first.
    withdrawal4_matched_event.identifier = asset_movements[-2].identifier
    withdrawal4_matched_event.extra_data = AssetMovementExtraData(matched_asset_movement={
        'group_identifier': withdrawal4.group_identifier,
        'exchange': 'bitstamp',
    })
    assert asset_movements[-2] == withdrawal4_matched_event
    assert (withdrawal4_adjustment := asset_movements[-1]).event_type == HistoryEventType.EXCHANGE_ADJUSTMENT  # noqa: E501
    assert withdrawal4_adjustment.event_subtype == HistoryEventSubType.SPEND
    assert withdrawal4_adjustment.group_identifier == withdrawal4_matched_event.group_identifier
    assert withdrawal4_adjustment.amount == withdrawal4.amount - withdrawal4_matched_event.amount

    # Check that matches have been cached and that the cached identifiers
    # refer to the correct asset movements
    deposit_1_identifier = 1
    deposit_2_identifier = 2
    withdrawal_1_identifier = 5
    deposit_3_identifier = 13
    deposit_4_identifier = 16
    withdrawal4_identifier = 17
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()) == {
            (withdrawal4_matched_event.identifier, withdrawal4_identifier),
            (withdrawal4_identifier, withdrawal4_matched_event.identifier),
            (deposit_3_identifier, deposit3_matched_event.identifier),
            (withdrawal_1_identifier, withdrawal1_matched_event.identifier),
            (deposit_2_identifier, deposit2_matched_event.identifier),
        }
        assert set(cursor.execute(
            'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()) == {
            (deposit_4_identifier,),
            (deposit_1_identifier,),
        }
        matched_asset_movements = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[
                deposit_2_identifier,
                withdrawal_1_identifier,
                deposit_3_identifier,
                withdrawal4_identifier,
            ], order_by_rules=[('history_events_identifier', True)]),
        )
    assert len(matched_asset_movements) == 4
    deposit2.identifier = deposit_2_identifier
    assert matched_asset_movements[0] == deposit2
    withdrawal1.identifier = withdrawal_1_identifier
    assert matched_asset_movements[1] == withdrawal1
    deposit3.identifier = deposit_3_identifier
    assert matched_asset_movements[2] == deposit3
    # since withdrawal4 is part of an exchange to exchange movement, it is also the matched event
    # for the other asset movement and has the matched_asset_movement extra data.
    withdrawal4.extra_data = AssetMovementExtraData(matched_asset_movement={
        'group_identifier': withdrawal4_matched_event.group_identifier,
        'exchange': 'kraken',
    })
    withdrawal4.identifier = withdrawal4_identifier
    assert matched_asset_movements[3] == withdrawal4

    # Check that the unmatched movements ws message was sent
    assert database.msg_aggregator.rotki_notifier.pop_message() == MockedWsMessage(  # type: ignore  # pop_message will be present since it's a MockRotkiNotifier
        message_type=WSMessageType.UNMATCHED_ASSET_MOVEMENTS,
        data={'count': (unmatched_count := 2)},
    )

    # Check that the matching logic is now only run for unmatched asset movements
    with patch('rotkehlchen.tasks.events.find_asset_movement_matches', return_value=[]) as find_match_mock:  # noqa: E501
        match_asset_movements(database=database)

    assert find_match_mock.call_count == unmatched_count
    # Processed in order of descending timestamp: withdrawal3, withdrawal2, deposit1
    withdrawal3.identifier = 12
    assert find_match_mock.call_args_list[0].kwargs['asset_movement'] == withdrawal3
    withdrawal2.identifier = 9
    assert find_match_mock.call_args_list[1].kwargs['asset_movement'] == withdrawal2

    # Check that the modified matched events are not removed when resetting for redecode
    assert deposit2_matched_event.identifier is not None
    with database.conn.write_ctx() as write_cursor:
        events_db.reset_events_for_redecode(write_cursor, LOCATION_ETHEREUM)
        assert len(events_db.get_history_events_internal(
            cursor=write_cursor,
            filter_query=HistoryEventFilterQuery.make(
                identifiers=[deposit2_matched_event.identifier],
            ),
        )) == 1


@pytest.mark.parametrize(('event_type', 'event_subtype'), [
    (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REMOVE_ASSET),
    (HistoryEventType.RECEIVE, HistoryEventSubType.NONE),
])
def test_withdrawal_fee(
        database: DBHandler,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
) -> None:
    """Regression test for incorrect matching due to fee tolerance."""
    with database.conn.write_ctx() as write_cursor:
        (events_db := DBHistoryEvents(database)).add_history_events(
            write_cursor=write_cursor,
            history=[(withdrawal_movement := AssetMovement(
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700001000000),
                asset=A_AAVE,
                amount=FVal('64.57557962'),
                unique_id='polo_withdrawal_1',
                location_label='Poloniex 1',
            )), AssetMovement(
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=TimestampMS(1700001000000),
                asset=A_AAVE,
                amount=FVal('0.32548608'),
                unique_id='polo_withdrawal_1',
                location_label='Poloniex 1',
            ), (receive_event := EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700001010000),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=A_AAVE,
                amount=FVal('64.25009354'),
                location_label=make_evm_address(),
            ))],
        )

    with database.conn.read_ctx() as cursor:
        inserted_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                group_identifiers=[
                    withdrawal_movement.group_identifier,
                    receive_event.group_identifier,
                ],
                order_by_rules=[('history_events_identifier', True)],
            ),
        )

    group_id_to_identifier = {
        event.group_identifier: event.identifier
        for event in inserted_events
    }
    assert group_id_to_identifier[withdrawal_movement.group_identifier] is not None
    assert group_id_to_identifier[receive_event.group_identifier] is not None

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        withdrawal_id = cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=?',
            (withdrawal_movement.group_identifier,),
        ).fetchone()[0]
        receive_id = cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier=?',
            (receive_event.group_identifier,),
        ).fetchone()[0]
        assert _get_match_for_movement(cursor=cursor, movement_id=withdrawal_id) == receive_id


def test_multiple_close_matches_clustered(database: DBHandler) -> None:
    """Ensure clustered movements are matched to the closest amounts."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor=write_cursor,
            settings=ModifiableDBSettings(
                asset_movement_amount_tolerance=FVal('0.01'),
            ),
        )

    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                identifier=(evm_event_1_id := 1),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal('25.61'),
                location_label=make_evm_address(),
            ), EvmEvent(
                identifier=(evm_event_2_id := 2),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700000000000 + 6 * 60 * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal('25.50'),
                location_label=make_evm_address(),
            ), AssetMovement(
                identifier=(movement_1_id := 3),
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000000000 + 2 * 60 * 1000),
                asset=A_ETH,
                amount=FVal('25.59'),
                unique_id='polo_deposit_1',
                location_label='Poloniex 1',
            ), AssetMovement(
                identifier=(movement_2_id := 4),
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000000000 + 4 * 60 * 1000),
                asset=A_ETH,
                amount=FVal('25.45'),
                unique_id='polo_deposit_2',
                location_label='Poloniex 1',
            )],
        )

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        matched_1 = _get_match_for_movement(cursor=cursor, movement_id=movement_1_id)
        matched_2 = _get_match_for_movement(cursor=cursor, movement_id=movement_2_id)

    assert matched_1 == evm_event_1_id
    assert matched_2 == evm_event_2_id


def test_customized_deposit(database: DBHandler) -> None:
    """Test matching a customized deposit event with a gas event present.

    The issue in this test is the difference being off by 0.3%. We had 0.2% before.
    """
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(gas_event := EvmEvent(
                identifier=1,
                tx_ref=(tx_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1700002000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.001'),
                counterparty=CPT_GAS,
                location_label=(location_label := make_evm_address()),
            )), EvmEvent(
                identifier=(customized_id := 2),
                tx_ref=tx_hash,
                sequence_index=1,
                timestamp=gas_event.timestamp,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=ONE,
                location_label=location_label,
            ), AssetMovement(
                identifier=(movement_id := 3),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700002060000),
                asset=A_ETH,
                amount=FVal('0.997109827'),
                unique_id='kraken_deposit_eth_1',
                location_label='Kraken 1',
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700002000000 + 900000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.00182'),
                counterparty=CPT_GAS,
                location_label=location_label,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700002000000 + 1800000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.00182'),
                counterparty=CPT_GAS,
                location_label=location_label,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700002000000 + 2700000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.00182'),
                counterparty=CPT_GAS,
                location_label=location_label,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700002000000 + 3600000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.00182'),
                counterparty=CPT_GAS,
                location_label=location_label,
            )],
        )
        write_cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) '
            'VALUES(?, ?, ?)',
            (
                customized_id,
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        assert _get_match_for_movement(cursor=cursor, movement_id=movement_id) == customized_id


@pytest.mark.parametrize('legacy', [False, True])
def test_gno_kraken_flow(database: DBHandler, legacy: bool) -> None:
    """Match both plain sends and receipts and legacy deposits and withdrawals."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(  # deposit to kraken
                identifier=(deposit_event_id := 1),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700004000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT if legacy else HistoryEventType.SPEND,
                event_subtype=(
                    HistoryEventSubType.DEPOSIT_ASSET if legacy else HistoryEventSubType.NONE
                ),
                asset=A_GNO,
                amount=FVal('64'),
                counterparty=CPT_KRAKEN,
                location_label=make_evm_address(),
            ), EvmEvent(  # gas fee for deposit
                identifier=2,
                tx_ref=make_evm_tx_hash(),
                sequence_index=1,
                timestamp=TimestampMS(1700004000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.001'),
                counterparty=CPT_GAS,
                location_label=make_evm_address(),
            ), AssetMovement(
                identifier=(deposit_id := 3),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700004060000),
                asset=A_GNO,
                amount=FVal('64'),
                unique_id='kraken_gno_deposit_1',
                location_label='Kraken 1',
            ), AssetMovement(
                identifier=(withdrawal_id := 4),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700005000000),
                asset=A_GNO,
                amount=FVal('64'),
                unique_id='kraken_gno_withdrawal_1',
                location_label='Kraken 1',
            ), AssetMovement(  # withdrawal fee
                identifier=5,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=TimestampMS(1700005000000),
                asset=A_GNO,
                amount=FVal('0.01'),
                unique_id='kraken_gno_withdrawal_1',
                location_label='Kraken 1',
            ), EvmEvent(  # onchain received after withdrawal
                identifier=(withdraw_event_id := 6),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700005060000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.WITHDRAWAL if legacy else HistoryEventType.RECEIVE,
                event_subtype=(
                    HistoryEventSubType.REMOVE_ASSET if legacy else HistoryEventSubType.NONE
                ),
                counterparty=None if legacy else CPT_KRAKEN,
                asset=A_GNO,
                amount=FVal('63.99'),
                location_label=make_evm_address(),
            ), EvmEvent(  # bridge event
                identifier=7,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700006000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.BRIDGE,
                asset=A_GNO,
                amount=FVal('64'),
                counterparty=CPT_GNOSIS_CHAIN,
                location_label=make_evm_address(),
            )],
        )

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        assert _get_match_for_movement(cursor=cursor, movement_id=deposit_id) == deposit_event_id
        assert _get_match_for_movement(cursor=cursor, movement_id=withdrawal_id) == withdraw_event_id  # noqa: E501


def test_match_asset_movements_settings(database: DBHandler) -> None:
    """Test that the amount tolerance and time range settings works correctly, with the match
    failing when tolerance or time range is too small but succeeding with higher values.
    """
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(movement_event := AssetMovement(
                identifier=(movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=A_USDC,
                amount=FVal('0.2'),
                unique_id='xyz',
                location_label='Kraken 1',
            )), (matched_event := EvmEvent(
                identifier=(match_id := 2),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(movement_event.timestamp + HOUR_IN_MILLISECONDS * 2),
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('0.199'),  # Differs by 0.001 (0.5%)
                location_label=make_evm_address(),
            ))],
        )

    for tolerance, time_range, expected_value in (
        (FVal('0.01'), HOUR_IN_SECONDS, None),  # ok tolerance, but range too small - Fail
        (FVal('0.0001'), HOUR_IN_SECONDS * 3, None),  # ok range, but tolerance too low - Fail
        (FVal('0.01'), HOUR_IN_SECONDS * 3, match_id),  # ok tolerance, and ok range - Success
    ):
        with database.user_write() as write_cursor:
            database.set_settings(
                write_cursor=write_cursor,
                settings=ModifiableDBSettings(
                    asset_movement_amount_tolerance=tolerance,
                    asset_movement_time_range=time_range,
                ),
            )

        match_asset_movements(database=database)
        with database.conn.read_ctx() as cursor:
            result = cursor.execute(
                'SELECT right_event_id FROM history_event_links '
                'WHERE left_event_id=? AND link_type=?',
                (movement_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            ).fetchone()
            assert (None if result is None else result[0]) == expected_value

    # Verify the adjustment event was created properly
    with database.conn.read_ctx() as cursor:
        all_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    assert len(all_events) == 3
    assert all_events[0].group_identifier == movement_event.group_identifier
    assert all_events[1].group_identifier == movement_event.group_identifier
    assert all_events[1].event_type == HistoryEventType.EXCHANGE_ADJUSTMENT
    assert all_events[1].event_subtype == HistoryEventSubType.SPEND
    assert all_events[1].amount == movement_event.amount - matched_event.amount
    assert all_events[2].group_identifier == matched_event.group_identifier

    # the manufactured adjustment carries both the matched and synthetic states
    with database.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute(
            'SELECT value FROM history_events_mappings WHERE parent_identifier=? AND name=?',
            (all_events[1].identifier, HISTORY_MAPPING_KEY_STATE),
        )} == {
            HistoryMappingState.MATCHED.serialize_for_db(),
            HistoryMappingState.SYNTHETIC.serialize_for_db(),
        }


def test_auto_ignore_by_asset(database: DBHandler) -> None:
    """Test that movements are auto-ignored if their asset is for an unsupported chain."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=idx + 1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=asset,
                amount=ONE,
                unique_id=f'xyz{idx}',
                location_label='Kraken 1',
            ) for idx, asset in enumerate([
                A_BTC,  # Native token for supported chain
                A_WETH_OPT,  # EVM token from a supported chain
                A_WSOL,  # Solana token
                Asset('ICP'),  # Native token for unsupported chain
                Asset('eip155:250/erc20:0xc60D7067dfBc6f2caf30523a064f416A5Af52963'),  # Unsupported EVM chain.  # noqa: E501
                Asset('STRK'),  # STRK is an unsupported chain but another token in the collection
                # is from a supported chain, so don't ignore since it may be either token.
            ])],
        )

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()) == {  # only 4 & 5 (ICP, and unsupported EVM chain token) are ignored
            (4,),
            (5,),
        }


@pytest.mark.parametrize('number_of_arbitrum_one_accounts', [2])
def test_ignore_transfers_between_tracked_accounts(
        database: DBHandler,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that transfers between tracked accounts are not included as possible matches."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(movement_event := AssetMovement(
                identifier=(movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=A_USDC,
                amount=FVal('25'),
                unique_id='xyz',
                location_label='Kraken 1',
            )), EvmEvent(  # Matched event
                identifier=(match_id := 2),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(movement_event.timestamp + 1),
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=movement_event.asset,
                amount=movement_event.amount,
                location_label=arbitrum_one_accounts[0],
            ), EvmEvent(  # Ignored transfer between tracked addresses
                identifier=3,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(movement_event.timestamp + 2),
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=movement_event.asset,
                amount=movement_event.amount,
                location_label=arbitrum_one_accounts[0],
                address=arbitrum_one_accounts[1],
            )],
        )

    # Run matching and check that it matched properly with the receive event instead of seeing
    # the transfer event as a second close match.
    _match_and_check(database=database, expected_matches=[(movement_id, match_id)])


def test_timestamp_tolerance(database: DBHandler) -> None:
    """Test that events that are not on the expected side of the asset movement can still be
    auto matched as long as they are within the 1 hour tolerance.
    """
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(movement_event := AssetMovement(
                identifier=(movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=A_USDC,
                amount=FVal('25'),
                unique_id='xyz',
                location_label='Kraken 1',
            )), EvmEvent(  # Matched event. Timestamp is before movement but within tolerance
                identifier=(match_id := 2),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(movement_event.timestamp - 10),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=movement_event.asset,
                amount=movement_event.amount,
            ), EvmEvent(  # Ignored event. Timestamp is before movement outside tolerance
                identifier=3,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(movement_event.timestamp - HOUR_IN_MILLISECONDS * 2),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=movement_event.asset,
                amount=movement_event.amount,
            )],
        )

    # Run matching and check that it matched properly with the event inside the tolerance.
    _match_and_check(database=database, expected_matches=[(movement_id, match_id)])


def test_exchange_deposit_delayed_credit(database: DBHandler) -> None:
    """Test matching a delayed exchange deposit credit to the onchain spend."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(EvmEvent(
                identifier=(match_id := 1),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1488715200000),  # 2017-03-05 12:00:00 UTC
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=(user_address := make_evm_address()),
            )), (asset_movement := AssetMovement(
                identifier=(movement_id := 2),
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1488974400000),  # 2017-03-08 12:00:00 UTC
                asset=A_ETH,
                amount=ONE,
                unique_id='polo_deposit_1',
                location_label='Poloniex 1',
            ))],
        )

    _match_and_check(database=database, expected_matches=[(movement_id, match_id)])
    with database.conn.read_ctx() as cursor:
        matched_event = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[match_id]),
        )[0]

    assert matched_event.event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert matched_event.event_subtype == HistoryEventSubType.SPEND
    assert matched_event.counterparty == 'poloniex'  # type: ignore[attr-defined]
    assert matched_event.notes == f'Send 1 ETH from {user_address} to Poloniex'
    assert matched_event.extra_data == {'matched_asset_movement': {
        'group_identifier': asset_movement.group_identifier,
        'exchange': 'poloniex',
    }}


def test_exchange_deposit_sai_to_dai_credit(database: DBHandler) -> None:
    """Test matching a SAI onchain deposit with a DAI exchange credit."""
    events_db = DBHistoryEvents(database)
    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(EvmEvent(
                identifier=(match_id := 1),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(ts_sec_to_ms(Timestamp(SAI_DAI_MIGRATION_TS + 1))),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_SAI,
                amount=FVal('25'),
                location_label=make_evm_address(),
            )), AssetMovement(
                identifier=(movement_id := 2),
                location=LOCATION_POLONIEX,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(ts_sec_to_ms(Timestamp(SAI_DAI_MIGRATION_TS + 2))),
                asset=A_DAI,
                amount=FVal('25'),
                unique_id='polo_deposit_sai_dai_1',
                location_label='Poloniex 1',
            )],
        )

    _match_and_check(database=database, expected_matches=[(movement_id, match_id)])


@pytest.mark.parametrize(
    ('movement_asset', 'expected_related_asset'),
    [
        (Asset('eip155:1/erc20:0x48c80F1f4D53D5951e5D5438B54Cba84f29F32a5'), A_REP),  # old REP -> REPv2  # noqa: E501
        (A_REP, Asset('eip155:1/erc20:0x48c80F1f4D53D5951e5D5438B54Cba84f29F32a5')),  # REPv2 -> old REP  # noqa: E501
        (A_MKR, Asset('eip155:1/erc20:0x56072C95FAA701256059aa122697B133aDEd9279')),  # MKR -> SKY
        (Asset('eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d'), A_GLM),  # GNT -> GLM
        (A_GLM, Asset('eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d')),  # GLM -> GNT
    ],
)
def test_manual_matchable_asset_pairs(
        movement_asset: Asset,
        expected_related_asset: Asset,
) -> None:
    """Manually matchable pairs are included even when not in the same collection."""
    movement = AssetMovement(
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1700000000000),
        asset=movement_asset,
        amount=ONE,
        unique_id='manual-pair-1',
    )
    collection_cache: dict[str, tuple[Asset, ...]] = {}
    with patch(
        'rotkehlchen.tasks.events.GlobalDBHandler.get_assets_in_same_collection',
        return_value=(movement_asset,),
    ) as get_assets_in_same_collection:
        assets_in_collection = task_events._get_assets_in_collection(
            asset_movement=movement,
            assets_in_collection_cache=collection_cache,
        )
        cached_assets_in_collection = task_events._get_assets_in_collection(
            asset_movement=movement,
            assets_in_collection_cache=collection_cache,
        )

    assert set(assets_in_collection) >= {movement_asset, expected_related_asset}
    assert set(cached_assets_in_collection) == set(assets_in_collection)
    get_assets_in_same_collection.assert_called_once_with(identifier=movement_asset.identifier)


def test_adjustments(database: DBHandler) -> None:
    """Test that we properly create adjustment events during matching if amounts differ."""
    events_db = DBHistoryEvents(database)

    events_to_add = []
    movement_data: list[tuple[Asset, AssetMovementSubtype, float, float]] = [
        (A_ETH, HistoryEventSubType.RECEIVE, 5.49, 5.5),
        (A_BTC, HistoryEventSubType.RECEIVE, 5.5, 5.49),
        (A_USDC, HistoryEventSubType.SPEND, 5.49, 5.5),
        (A_WSOL, HistoryEventSubType.SPEND, 5.5, 5.49),
    ]
    for idx, (asset, movement_subtype, movement_amount, match_amount) in enumerate(movement_data):
        events_to_add.extend([(movement_event := AssetMovement(
            location=LOCATION_KRAKEN,
            event_subtype=movement_subtype,
            timestamp=TimestampMS(1600000000000 + idx),
            asset=asset,
            amount=FVal(movement_amount),
            location_label='kraken',
        )), HistoryEvent(  # Existing adjustment event should be replaced
            group_identifier=movement_event.group_identifier,
            sequence_index=1,
            timestamp=movement_event.timestamp,
            location=movement_event.location,
            event_type=HistoryEventType.EXCHANGE_ADJUSTMENT,
            event_subtype=HistoryEventSubType.SPEND,
            asset=movement_event.asset,
            amount=FVal('0.1234'),
        ), EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=1,
            timestamp=movement_event.timestamp,
            location=LOCATION_OPTIMISM,
            event_type=(
                HistoryEventType.SPEND if movement_subtype == HistoryEventSubType.RECEIVE
                else HistoryEventType.RECEIVE
            ),
            event_subtype=HistoryEventSubType.NONE,
            asset=asset,
            amount=FVal(match_amount),
        )])

    with database.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=events_to_add,
        )

    # Run matching and check that the adjustment events were created with proper subtypes
    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        for asset, expected_adjustment_subtype in (
            (A_ETH, HistoryEventSubType.SPEND),
            (A_BTC, HistoryEventSubType.RECEIVE),
            (A_USDC, HistoryEventSubType.RECEIVE),
            (A_WSOL, HistoryEventSubType.SPEND),
        ):
            assert len(events := events_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(
                    assets=(asset,),
                    event_types=[HistoryEventType.EXCHANGE_ADJUSTMENT],
                ),
            )) == 1
            assert events[0].event_subtype == expected_adjustment_subtype
            assert events[0].amount == FVal('0.01')


def test_deposit_withdrawal_direction(database: DBHandler) -> None:
    """Test that when there are multiple close matches due to the accounting direction being
    neutral that we narrow the match with deposits as OUT events and withdrawals as IN events.
    """
    events_db = DBHistoryEvents(database)
    for movement_type in (
        HistoryEventSubType.SPEND,  # OUT from exchange matches with the Withdrawal
        HistoryEventSubType.RECEIVE,  # IN to exchange matches with the Deposit
    ):
        with database.conn.write_ctx() as write_cursor:
            movement_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=(movement_event := AssetMovement(
                    location=LOCATION_KRAKEN,
                    event_subtype=movement_type,
                    timestamp=TimestampMS(1520000000000),
                    asset=A_USDC,
                    amount=FVal('25'),
                    unique_id='xyz',
                    location_label='Kraken 1',
                )),
            )
            withdrawal_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=movement_event.timestamp,
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.WITHDRAWAL,
                    event_subtype=HistoryEventSubType.REMOVE_ASSET,
                    asset=movement_event.asset,
                    amount=movement_event.amount,
                ),
            )
            deposit_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=movement_event.timestamp,
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                    asset=movement_event.asset,
                    amount=movement_event.amount,
                ),
            )

        expected_match_id = (
            withdrawal_id if movement_type == HistoryEventSubType.SPEND else deposit_id
        )
        assert movement_id is not None
        assert expected_match_id is not None
        _match_and_check(database=database, expected_matches=[(movement_id, expected_match_id)])
        with database.conn.write_ctx() as write_cursor:
            write_cursor.execute('DELETE FROM history_events')


def test_match_by_transaction_id_without_0x_prefix(database: DBHandler) -> None:
    """Match by tx hash when movement transaction_id is missing the 0x prefix."""
    tx_hash = make_evm_tx_hash()
    tx_hash_str = str(tx_hash)
    amount = FVal('110')
    ts = TimestampMS(1700000000000)
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=(movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=ts,
                asset=A_USDC,
                amount=amount,
                unique_id='kraken_withdrawal_1',
                extra_data=AssetMovementExtraData(
                    transaction_id=tx_hash_str[2:],
                    address=make_evm_address(),
                ),
                location_label='Kraken 1',
            ), EvmEvent(  # Matched by tx hash
                identifier=(match_id := 2),
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(ts + 12000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            ), EvmEvent(  # Same amount, wrong tx hash
                identifier=3,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(ts + 18000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            )],
        )

    _match_and_check(database=database, expected_matches=[(movement_id, match_id)])


def test_reprocess_ambiguous_movement_after_candidate_gets_matched(database: DBHandler) -> None:
    """Retry ambiguous movements when one of their candidates gets matched later."""
    tx_ref = make_evm_tx_hash()
    tx_ref_str = str(tx_ref)
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # Processed first (newer timestamp): two close matches.
                identifier=(ambiguous_movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700004000000),
                asset=A_USDC,
                amount=(amount := FVal('110')),
                unique_id='kraken_withdrawal_ambiguous',
                location_label='Kraken 1',
            ), AssetMovement(  # Processed later, but uniquely matched by tx hash.
                identifier=(tx_ref_movement_id := 2),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700003000000),
                asset=A_USDC,
                amount=amount,
                unique_id='kraken_withdrawal_txref',
                extra_data=AssetMovementExtraData(
                    transaction_id=tx_ref_str[2:],
                    address=make_evm_address(),
                ),
                location_label='Kraken 2',
            ), EvmEvent(  # Candidate 1: tx-ref movement should pick this one.
                identifier=(tx_ref_match_id := 3),
                tx_ref=tx_ref,
                sequence_index=0,
                timestamp=TimestampMS(1700003005000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            ), EvmEvent(  # Candidate 2: remaining match for the previously ambiguous movement.
                identifier=(remaining_match_id := 4),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700003006000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            )],
        )

    _match_and_check(
        database=database,
        expected_matches=[
            (tx_ref_movement_id, tx_ref_match_id),
            (ambiguous_movement_id, remaining_match_id),
        ],
    )


def test_retry_ambiguous_movement_stays_ambiguous(database: DBHandler) -> None:
    """Retry path should update candidate mappings when ambiguity remains."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # Processed first: 3 matching candidates.
                identifier=(ambiguous_movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700005000000),
                asset=A_USDC,
                amount=(amount := FVal('110')),
                unique_id='kraken_withdrawal_ambiguous',
                location_label='Kraken 1',
            ), AssetMovement(  # Processed second: uniquely matches candidate 1 by tx hash.
                identifier=(tx_ref_movement_id := 2),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700004000000),
                asset=A_USDC,
                amount=amount,
                unique_id='kraken_withdrawal_txref',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_ref := make_evm_tx_hash())[2:],
                    address=make_evm_address(),
                ),
                location_label='Kraken 2',
            ), EvmEvent(  # Candidate 1: matched by tx-ref movement.
                identifier=(tx_ref_match_id := 3),
                tx_ref=tx_ref,
                sequence_index=0,
                timestamp=TimestampMS(1700004005000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            ), EvmEvent(  # Candidate 2: remains for ambiguous movement after retry.
                identifier=4,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700004006000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            ), EvmEvent(  # Candidate 3: remains for ambiguous movement after retry.
                identifier=5,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700004007000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            )],
        )

    with patch(
        'rotkehlchen.tasks.events._set_ambiguous_candidate_mappings',
        wraps=task_events._set_ambiguous_candidate_mappings,
    ) as set_mappings_mock:
        match_asset_movements(database=database)

    with database.conn.read_ctx() as cursor:
        assert _get_match_for_movement(cursor=cursor, movement_id=tx_ref_movement_id) == tx_ref_match_id  # noqa: E501
        assert _get_match_for_movement(cursor=cursor, movement_id=ambiguous_movement_id) is None

    ambiguous_calls = [
        call for call in set_mappings_mock.call_args_list
        if call.kwargs['movement_id'] == ambiguous_movement_id
    ]
    assert [len(call.kwargs['matched_events']) for call in ambiguous_calls] == [3, 2]


def test_retry_ambiguous_movement_loses_all_candidates(database: DBHandler) -> None:
    """Retry path should clear candidate mappings when no candidates remain."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # Processed first: 2 matching candidates.
                identifier=(ambiguous_movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700005000000),
                asset=A_USDC,
                amount=(amount := FVal('110')),
                unique_id='kraken_withdrawal_ambiguous',
                location_label='Kraken 1',
            ), AssetMovement(  # Uniquely matches candidate 1 by tx hash.
                identifier=(tx_ref_movement_id_1 := 2),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700004000000),
                asset=A_USDC,
                amount=amount,
                unique_id='coinbasepro_withdrawal_txref_1',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_ref_1 := make_evm_tx_hash())[2:],
                    address=make_evm_address(),
                ),
                location_label='Kraken 2',
            ), AssetMovement(  # Uniquely matches candidate 2 by tx hash.
                identifier=(tx_ref_movement_id_2 := 3),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700003990000),
                asset=A_USDC,
                amount=amount,
                unique_id='coinbasepro_withdrawal_txref_2',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_ref_2 := make_evm_tx_hash())[2:],
                    address=make_evm_address(),
                ),
                location_label='Kraken 3',
            ), EvmEvent(  # Candidate 1
                identifier=(tx_ref_match_id_1 := 4),
                tx_ref=tx_ref_1,
                sequence_index=0,
                timestamp=TimestampMS(1700004005000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            ), EvmEvent(  # Candidate 2
                identifier=(tx_ref_match_id_2 := 5),
                tx_ref=tx_ref_2,
                sequence_index=0,
                timestamp=TimestampMS(1700003995000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=amount,
                location_label=make_evm_address(),
            )],
        )

    with patch(
        'rotkehlchen.tasks.events._set_ambiguous_candidate_mappings',
        wraps=task_events._set_ambiguous_candidate_mappings,
    ) as set_mappings_mock:
        match_asset_movements(database=database)

    with database.conn.read_ctx() as cursor:
        assert _get_match_for_movement(cursor=cursor, movement_id=tx_ref_movement_id_1) == tx_ref_match_id_1  # noqa: E501
        assert _get_match_for_movement(cursor=cursor, movement_id=tx_ref_movement_id_2) == tx_ref_match_id_2  # noqa: E501
        assert _get_match_for_movement(cursor=cursor, movement_id=ambiguous_movement_id) is None

    ambiguous_calls = [
        call for call in set_mappings_mock.call_args_list
        if call.kwargs['movement_id'] == ambiguous_movement_id
    ]
    assert [len(call.kwargs['matched_events']) for call in ambiguous_calls] == [2, 0]


def test_match_coinbasepro_coinbase_transfer(database: DBHandler) -> None:
    """CoinbasePro transfers and Coinbase transfer-note movements are auto-ignored."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=1,
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1670000330000),
                asset=A_USDC,
                amount=FVal('2.256789'),
                unique_id='xyz1',
            ), AssetMovement(
                identifier=2,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1670000329000),
                asset=A_USDC,
                amount=FVal('2.256789'),
                unique_id='xyz2',
                notes='Transfer funds from CoinbasePro',
            ), AssetMovement(
                identifier=3,
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1670000315000),
                asset=Asset('ICP'),
                amount=FVal('0.0098765'),
                unique_id='xyz3',
            ), AssetMovement(
                identifier=4,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1670000313000),
                asset=Asset('ICP'),
                amount=FVal('0.0098765'),
                unique_id='xyz4',
                notes='Transfer funds from CoinbasePro',
            )],
        )

    _match_and_check(database=database, expected_matches=[])
    with database.conn.read_ctx() as cursor:
        ignored_ids = {
            row[0] for row in cursor.execute(
                'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
                (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
            ).fetchall()
        }

    assert ignored_ids == {1, 2, 3, 4}


def test_coinbasepro_transfer_with_onchain_event(database: DBHandler) -> None:
    """CoinbasePro and Coinbase transfer-note movements are not matched to onchain events."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                identifier=(match_id := 1),
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700012000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
                location_label=make_evm_address(),
            ), AssetMovement(
                identifier=(movement_id := 2),
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700012005000),
                asset=A_ETH,
                amount=ONE,
                unique_id='cbpro_deposit_1',
                location_label='CoinbasePro 1',
            ), AssetMovement(
                identifier=(movement_id_2 := 3),
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700013000000),
                asset=A_ETH,
                amount=ONE,
                unique_id='cbpro_withdrawal_1',
                location_label='CoinbasePro 1',
                notes='Transfer funds to CoinbasePro',
            ), AssetMovement(
                identifier=(match_id_2 := 4),
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700013001000),
                asset=A_ETH,
                amount=ONE,
                unique_id='cb_deposit_1',
                location_label='Coinbase 1',
                notes='Transfer funds from CoinbasePro',
            )],
        )

    _match_and_check(database=database, expected_matches=[])
    with database.conn.read_ctx() as cursor:
        ignored_ids = {
            row[0] for row in cursor.execute(
                'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
                (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
            ).fetchall()
        }

    assert ignored_ids == {movement_id, movement_id_2, match_id_2}
    assert match_id == 1  # Onchain event should not be ignored.


def test_auto_ignored_movements_excluded_as_candidates(database: DBHandler) -> None:
    """Auto-ignored movements (e.g. Coinbase Pro) are not considered candidate matches."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=(movement_id := 1),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700013000000),
                asset=A_ETH,
                amount=ONE,
                unique_id='kraken_withdrawal_1',
                location_label='Kraken 1',
            ), AssetMovement(  # Would be a matching candidate without ignore filtering.
                identifier=2,
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700013001000),
                asset=A_ETH,
                amount=ONE,
                unique_id='cbpro_deposit_1',
                location_label='Coinbase Pro 1',
            ), AssetMovement(
                identifier=(match_id := 3),
                location=LOCATION_BITSTAMP,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700013002000),
                asset=A_ETH,
                amount=ONE,
                unique_id='bitstamp_deposit_1',
                location_label='Bitstamp 1',
            )],
        )

    _match_and_check(
        database=database,
        expected_matches=[(movement_id, match_id), (match_id, movement_id)],
    )


def test_coinbase_unprefixed_hash(database: DBHandler) -> None:
    """Coinbase withdrawal still matches unprefixed tx hash while transfer movements are
    ignored.
    """
    tx_hash = make_evm_tx_hash()
    window_offset = ts_sec_to_ms(Timestamp(DEFAULT_ASSET_MOVEMENT_TIME_RANGE + 1))
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # Oldest: Coinbase deposit from CoinbasePro transfer
                identifier=1,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000000000),
                asset=A_BAT,
                amount=(amount := FVal('5.49')),
                unique_id='coinbase_deposit_1',
                location_label='Coinbase 1',
                notes='Transfer funds from CoinbasePro',
            ), AssetMovement(  # CoinbasePro withdrawal should match the transfer deposit above.
                identifier=2,
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700000010000),
                asset=A_BAT,
                amount=amount,
                unique_id='coinbasepro_withdrawal_1',
                location_label='Coinbase Pro 1',
                notes='Withdraw 5.49 from Coinbase Pro',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash),
                    address=make_evm_address(),
                ),
            ), AssetMovement(  # Coinbase withdrawal should match the EVM receive below.
                identifier=(coinbase_withdrawal_id := 3),
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700000010000 + window_offset),
                asset=A_BAT,
                amount=amount,
                unique_id='coinbase_withdrawal_1',
                location_label='Coinbase 1',
                notes='Withdraw 5.49 BAT from Coinbase',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash)[2:],  # same hash as onchain, but without 0x
                    address=make_evm_address(),
                ),
            ), EvmEvent(  # Newest
                identifier=(evm_receive_id := 4),
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(1700000011000 + window_offset),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=amount,
                location_label=make_evm_address(),
            )],
        )

    match_asset_movements(database=database)
    with database.conn.read_ctx() as cursor:
        links = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()

    # Transfer movement pairs are stored bidirectionally, so assert logical (deduplicated) matches.
    logical_matches = {tuple(sorted(link)) for link in links}
    assert logical_matches == {
        tuple(sorted((coinbase_withdrawal_id, evm_receive_id))),
    }


def test_no_double_link_coinbase_withdrawal(database: DBHandler) -> None:
    """Regression test for double linking a Coinbase withdrawal.

    The bug was that after matching Coinbase withdrawal to an onchain receive,
    a later CoinbasePro withdrawal could still match that same Coinbase withdrawal.
    This created two links involving the same Coinbase withdrawal event.
    """
    base_ts = TimestampMS(1700000000000)
    cbpro_ts = TimestampMS(
        base_ts + ts_sec_to_ms(Timestamp(DEFAULT_ASSET_MOVEMENT_TIME_RANGE + 5)),
    )
    tx_hash = make_evm_tx_hash()
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(  # outside time window for the CoinbasePro withdrawal below
                identifier=(coinbase_deposit_id := 1),
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=base_ts,
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='coinbase_deposit_1',
                location_label='Coinbase 1',
                notes='Transfer funds from CoinbasePro',
            ), AssetMovement(
                identifier=(coinbasepro_withdrawal_id := 2),
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=cbpro_ts,
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='coinbasepro_withdrawal_1',
                location_label='Coinbase Pro 1',
                notes='Withdraw 5.49 from Coinbase Pro',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash),
                    address=make_evm_address(),
                ),
            ), AssetMovement(
                identifier=(coinbase_withdrawal_id := 3),
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(cbpro_ts + 1000),
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='coinbase_withdrawal_1',
                location_label='Coinbase 1',
                notes='Withdraw 5.49 BAT from Coinbase',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash)[2:],  # same hash without 0x
                    address=make_evm_address(),
                ),
            ), EvmEvent(
                identifier=(evm_receive_id := 4),
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(cbpro_ts + 2000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('5.49'),
                location_label=make_evm_address(),
            )],
        )

    match_asset_movements(database=database)

    with database.conn.read_ctx() as cursor:
        links = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()
        involved_links = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links '
            'WHERE link_type=? AND (left_event_id=? OR right_event_id=?)',
            (
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                coinbase_withdrawal_id,
                coinbase_withdrawal_id,
            ),
        ).fetchall()

    # Expected behavior: Coinbase withdrawal should only match the EVM event.
    assert tuple(sorted((coinbase_withdrawal_id, evm_receive_id))) in {
        tuple(sorted(link)) for link in links
    }
    assert len(involved_links) == 1
    assert set(involved_links) == {(coinbase_withdrawal_id, evm_receive_id)}
    assert (coinbasepro_withdrawal_id, coinbase_withdrawal_id) not in set(links)
    assert (coinbase_withdrawal_id, coinbasepro_withdrawal_id) not in set(links)
    assert (coinbasepro_withdrawal_id, coinbase_deposit_id) not in set(links)


def test_deposit_to_anon(database: DBHandler) -> None:
    """Regression test for wrong pairing when a deposit is followed by a withdrawal.

    Scenario: user deposits onchain to Coinbase, then Coinbase withdraws to a different
    address on the same chain. We expect the deposit movement to match the outgoing
    onchain transfer and the withdrawal movement to match the incoming transfer. In the
    reported bug these get swapped due to the matching heuristics.
    """
    with database.conn.write_ctx() as write_cursor:
        (events_db := DBHistoryEvents(database)).add_history_events(
            write_cursor=write_cursor,
            history=[(spend_event := EvmEvent(  # onchain spend to exchange
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('100'),
                location_label=make_evm_address(),
                address=make_evm_address(),
            )), (deposit_movement := AssetMovement(
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000050000),
                asset=A_USDC,
                amount=FVal('100'),
                unique_id='cb_deposit_1',
                location_label='Coinbase 1',
            )), (withdrawal_movement := AssetMovement(
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700000300000),
                asset=A_USDC,
                amount=FVal('100'),
                unique_id='cb_withdrawal_1',
                location_label='Coinbase 1',
            )), (receive_event := EvmEvent(  # onchain receive from exchange
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700000350000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal('100'),
                location_label=make_evm_address(),
                address=make_evm_address(),
            )),
        ])

    with database.conn.read_ctx() as cursor:
        inserted_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                group_identifiers=[
                    spend_event.group_identifier,
                    deposit_movement.group_identifier,
                    withdrawal_movement.group_identifier,
                    receive_event.group_identifier,
                ],
                order_by_rules=[('history_events_identifier', True)],
            ),
        )

    match_asset_movements(database=database)
    group_id_to_identifier = {
        event.group_identifier: event.identifier
        for event in inserted_events
    }

    with database.conn.read_ctx() as cursor:
        deposit_match = _get_match_for_movement(
            cursor=cursor,
            movement_id=group_id_to_identifier[deposit_movement.group_identifier],  # deposit id
        )
        withdrawal_match = _get_match_for_movement(
            cursor=cursor,
            movement_id=group_id_to_identifier[withdrawal_movement.group_identifier],  # withdrawal_id  # noqa: E501
        )

    assert deposit_match == group_id_to_identifier[spend_event.group_identifier]  # outgoing_event_id  # noqa: E501
    assert withdrawal_match == group_id_to_identifier[receive_event.group_identifier]  # incoming_event_id  # noqa: E501


def test_match_krak_transfer_with_kraken(database: DBHandler) -> None:
    """Krak transfers are matched with the Kraken side of the move even though they are in fiat,
    and only with Kraken. Krak's other fiat movements, which go to banks, are still ignored."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(  # what the Kraken ledger has for the move to Krak
                identifier=1,
                group_identifier='kraken_transfer_1',
                sequence_index=0,
                timestamp=TimestampMS((krak_ts := 1777713011000) - 3000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal(amount_str := '1250'),
            ), AssetMovement(
                identifier=2,
                group_identifier='KRK_TRK4D2M-7QPLA-W8ZN3E',
                location=LOCATION_KRAK,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(krak_ts),
                asset=A_EUR,
                amount=FVal(amount_str),
                extra_data={'reference': 'TRK4D2M-7QPLA-W8ZN3E', 'krak_transfer': True},
            ), AssetMovement(  # a withdrawal to a bank, not a transfer
                identifier=3,
                group_identifier='KRK_FTQ8x2K-LmN4pRs7Tu1Vw3Xy5Za9Bc',
                location=LOCATION_KRAK,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(krak_ts + 300000),
                asset=A_EUR,
                amount=FVal('1200'),
                extra_data={'reference': 'FTQ8x2K-LmN4pRs7Tu1Vw3Xy5Za9Bc'},
            ), AssetMovement(  # a transfer without a Kraken counterpart in the window
                identifier=4,
                group_identifier='KRK_TRB7Y4N-K2QXM-H9D3PL',
                location=LOCATION_KRAK,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(krak_ts + 86400000),
                asset=A_EUR,
                amount=FVal('100'),
                extra_data={'reference': 'TRB7Y4N-K2QXM-H9D3PL', 'krak_transfer': True},
            ), HistoryEvent(  # same amount but an hour before, outside the Krak transfer window
                identifier=5,
                group_identifier='kraken_transfer_2',
                sequence_index=0,
                timestamp=TimestampMS(krak_ts + 86400000 - 3600000),
                location=LOCATION_KRAKEN,
                event_type=HistoryEventType.TRANSFER,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_EUR,
                amount=FVal('100'),
            )],
        )

    _match_and_check(database=database, expected_matches=[(2, 1)])
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall() == [(3,)]
        kraken_event = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[1]),
        )[0]

    assert kraken_event.event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert kraken_event.event_subtype == HistoryEventSubType.SPEND
    assert kraken_event.notes == f'Send {amount_str} EUR to Krak'
    assert [x.identifier for x in task_events.get_unmatched_asset_movements(database)[0]] == [4]  # kept for a later Kraken sync  # noqa: E501


def test_krak_transfer_is_not_matched_outside_kraken(database: DBHandler) -> None:
    """A Krak crypto transfer is not paired with an onchain event or another exchange's
    movement of the same amount, from either side."""
    with database.conn.write_ctx() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                identifier=1,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS((krak_ts := 1777713011000) - 60000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                amount=FVal(amount_str := '405.550602'),
                location_label=make_evm_address(),
            ), AssetMovement(
                identifier=2,
                group_identifier='KRK_TRCMM99-2QLAH-XA38J9',
                location=LOCATION_KRAK,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(krak_ts),
                asset=A_USDC,
                amount=FVal(amount_str),
                extra_data={'reference': 'TRCMM99-2QLAH-XA38J9', 'krak_transfer': True},
            ), AssetMovement(
                identifier=3,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(krak_ts - 120000),
                asset=A_USDC,
                amount=FVal(amount_str),
                unique_id='coinbase_withdrawal',
            )],
        )

    _match_and_check(database=database, expected_matches=[])
