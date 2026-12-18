from typing import TYPE_CHECKING, Literal

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import symbol_to_asset_or_token
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_BAT,
    A_BCH,
    A_BNB,
    A_BSQ,
    A_BTC,
    A_BUSD,
    A_DAI,
    A_DOGE,
    A_DOT,
    A_ETC,
    A_ETH,
    A_ETH2,
    A_ETH_MATIC,
    A_EUR,
    A_KNC,
    A_SAI,
    A_UNI,
    A_USD,
    A_USDC,
    A_USDT,
)
from rotkehlchen.data_import.importers.constants import COINTRACKING_EVENT_PREFIX
from rotkehlchen.data_import.importers.cryptocom import CRYPTOCOM_LOCATION_LABEL
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import (
    HistoryEventFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryBaseEntry, HistoryEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BISQ,
    LOCATION_BITMEX,
    LOCATION_BITPANDA,
    LOCATION_BITSTAMP,
    LOCATION_BITTREX,
    LOCATION_BLOCKFI,
    LOCATION_COINBASE,
    LOCATION_COINBASEPRO,
    LOCATION_CRYPTOCOM,
    LOCATION_EXTERNAL,
    LOCATION_KRAK,
    LOCATION_KRAKEN,
    LOCATION_KUCOIN,
    LOCATION_NEXO,
    LOCATION_POLONIEX,
    LOCATION_SHAPESHIFT,
    LOCATION_UPHOLD,
)
from rotkehlchen.tests.utils.constants import (
    A_ADA,
    A_AXS,
    A_CRO,
    A_DASH,
    A_GBP,
    A_KCS,
    A_LTC,
    A_MCO,
    A_NANO,
    A_SOL,
    A_XMR,
    A_XRP,
    A_XTZ,
)
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.types import Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.tests.fixtures.websockets import WebsocketReader


def get_cryptocom_note(desc: str):
    return f'{desc}\nSource: crypto.com (CSV import)'


CRYPTOCOM_FIRST_TIMESTAMP = TimestampMS(1595833195000)
CRYPTOCOM_LAST_TIMESTAMP = TimestampMS(1744982384000)


def assert_all_events_have_csv_marker(rotki: Rotkehlchen) -> None:
    """Verify all history events have the IMPORTED_FROM_CSV marker."""
    with rotki.data.db.conn.read_ctx() as cursor:
        cursor.execute("""
            SELECT 1 FROM history_events e
            WHERE NOT EXISTS (
                SELECT 1 FROM history_events_mappings m
                WHERE m.parent_identifier = e.identifier
                AND m.name = ? AND m.value = ?
            )
            LIMIT 1
        """, (HISTORY_MAPPING_KEY_STATE, HistoryMappingState.IMPORTED_FROM_CSV.serialize_for_db()))
        assert cursor.fetchone() is None


def assert_cointracking_import_results(rotki: Rotkehlchen, websocket_connection: WebsocketReader):
    """A utility function to help assert on correctness of importing data from cointracking.info"""
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        events = dbevents.get_history_events_internal(cursor, filter_query=HistoryEventFilterQuery.make())  # noqa: E501

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    websocket_connection.wait_until_messages_num(num=1, timeout=10)
    assert websocket_connection.pop_message() == {
        'type': 'progress_updates',
        'data': {
            'source_name': 'Cointracking',
            'subtype': 'csv_import_result',
            'total': 12,
            'processed': 7,
            'messages': [
                {'msg': 'Not importing ETH Transactions from Cointracking. Cointracking does not export enough data for them. Simply enter your ethereum accounts and all your transactions will be auto imported directly from the chain', 'rows': [1, 2], 'is_error': True},  # noqa: E501
                {'msg': 'Not importing BTC Transactions from Cointracking. Cointracking does not export enough data for them. Simply enter your BTC accounts and all your transactions will be auto imported directly from the chain', 'rows': [5], 'is_error': True},  # noqa: E501
                {'msg': 'Unknown asset ADS.', 'rows': [9], 'is_error': True},
                {'msg': 'Staking event for eip155:1/erc20:0xBB0E17EF65F82Ab018d8EDd776e8DD940327B28b(Axie Infinity Shard) at 1641386280000 already exists in the DB', 'rows': [12]},  # noqa: E501
            ],
        },
    }
    assert websocket_connection.messages_num() == 0

    for entry in [AssetMovement(
        identifier=5,
        group_identifier='f152586c41f5760e06f63987ddfe009d789b4461ac4c2d0f94f5bd85ce872a78',
        location=LOCATION_POLONIEX,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1565848624000),
        asset=A_XMR,
        amount=FVal('5.00000000'),
    ), AssetMovement(
        identifier=9,
        group_identifier='228fcb7f4a396e10479a694d23d349701938114da9b3569bfe8d61010576030c',
        location=LOCATION_COINBASE,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1566726155000),
        asset=A_ETH,
        amount=FVal('0.05770427'),
    ), AssetMovement(
        identifier=10,
        group_identifier='228fcb7f4a396e10479a694d23d349701938114da9b3569bfe8d61010576030c',
        location=LOCATION_COINBASE,
        event_subtype=HistoryEventSubType.FEE,
        timestamp=TimestampMS(1566726155000),
        asset=A_ETH,
        amount=FVal('0.0001'),
    ), SwapEvent(
        identifier=6,
        group_identifier='COT294e300a1564b1f2822b97c560e9751be451d828c4854051e1ab781542565e0f',
        timestamp=TimestampMS(1566687719000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        location=LOCATION_COINBASE,
        amount=FVal('10.99000000'),
    ), SwapEvent(
        identifier=7,
        group_identifier='COT294e300a1564b1f2822b97c560e9751be451d828c4854051e1ab781542565e0f',
        timestamp=TimestampMS(1566687719000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        location=LOCATION_COINBASE,
        amount=FVal('0.05772716'),
    ), SwapEvent(
        identifier=8,
        group_identifier='COT294e300a1564b1f2822b97c560e9751be451d828c4854051e1ab781542565e0f',
        timestamp=TimestampMS(1566687719000),
        event_subtype=HistoryEventSubType.FEE,
        asset=A_EUR,
        location=LOCATION_COINBASE,
        amount=FVal('0.02'),
    ), SwapEvent(
        identifier=1,
        group_identifier='COT0f2ce7aff39dcc979efe6e60523d7e4afe2465af2277b7063716d23f6465aafe',
        timestamp=TimestampMS(1567418410000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USD,
        location=LOCATION_EXTERNAL,
        amount=ZERO,
        notes='Just a small gift from someone. Data from -no exchange- not known by rotki.',
    ), SwapEvent(
        identifier=2,
        group_identifier='COT0f2ce7aff39dcc979efe6e60523d7e4afe2465af2277b7063716d23f6465aafe',
        timestamp=TimestampMS(1567418410000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        location=LOCATION_EXTERNAL,
        amount=FVal('0.00100000'),
    ), SwapEvent(
        identifier=3,
        group_identifier='COTced23da81fd6e1a3276d0a1162686200e2a7aa41527fe8475b676c561a787775',
        timestamp=TimestampMS(1567504805000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USD,
        location=LOCATION_EXTERNAL,
        amount=ZERO,
        notes='Sign up bonus. Data from -no exchange- not known by rotki.',
    ), SwapEvent(
        identifier=4,
        group_identifier='COTced23da81fd6e1a3276d0a1162686200e2a7aa41527fe8475b676c561a787775',
        timestamp=TimestampMS(1567504805000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        location=LOCATION_EXTERNAL,
        amount=FVal('2'),
    )]:
        assert entry in events
        events.remove(entry)  # remove for simpler checking below.

    assert len(events) == 2, 'Duplicated event was not ignored'
    for event in events:
        assert event.group_identifier.startswith(COINTRACKING_EVENT_PREFIX)
        assert event.event_type == HistoryEventType.STAKING
        assert event.event_subtype == HistoryEventSubType.REWARD
        assert event.location == LOCATION_BINANCE
        assert event.location_label is None
        if event.asset == A_AXS:
            assert event.timestamp == 1641386280000
            assert event.amount == ONE
            assert event.notes == 'Stake reward of 1 AXS in binance'
        else:
            assert event.asset == A_ETH
            assert event.timestamp == 1644319740000
            assert event.amount == FVal('2.12')
            assert event.notes == 'Stake reward of 2.12 ETH in binance'


def assert_cryptocom_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from crypto.com"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('history_events_identifier', True),
            ]),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    expected_events = [SwapEvent(
        identifier=22,
        group_identifier='CCM_9ae9033697be4060e51746089335fd254528354a7ef522dbb58f455a83204ff6',
        timestamp=CRYPTOCOM_FIRST_TIMESTAMP,
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('281.14'),
        asset=A_EUR,
        notes=get_cryptocom_note('Buy ETH'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=23,
        group_identifier='CCM_9ae9033697be4060e51746089335fd254528354a7ef522dbb58f455a83204ff6',
        timestamp=CRYPTOCOM_FIRST_TIMESTAMP,
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=ONE,
        asset=A_ETH,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=20,
        group_identifier='CCM_b3b66fbb4bcfcaf6d5ef6f136753f820bdf9150145f04e9c955f75381c38a7d0',
        timestamp=TimestampMS(1596014214000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('176.05'),
        asset=A_EUR,
        notes=get_cryptocom_note('Buy MCO'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=21,
        group_identifier='CCM_b3b66fbb4bcfcaf6d5ef6f136753f820bdf9150145f04e9c955f75381c38a7d0',
        timestamp=TimestampMS(1596014214000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('50.0'),
        asset=A_MCO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=19,
        group_identifier='CCM_8742d989ca51cb724a6de9492cab6a647074635ea1fb5cad8c9db5596ec4cf46',
        sequence_index=0,
        timestamp=TimestampMS(1596014223000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('12.32402069'),
        asset=A_MCO,
        notes=get_cryptocom_note('Sign-up Bonus Unlocked'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=17,
        group_identifier='CCM_71c9914b9065de357bcba737b8d3ec6a6257647b5b04bbe63b4d56ba9864bdc7',
        timestamp=TimestampMS(1596209827000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('12.32'),
        asset=A_MCO,
        notes=get_cryptocom_note('MCO -> ETH'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=18,
        group_identifier='CCM_71c9914b9065de357bcba737b8d3ec6a6257647b5b04bbe63b4d56ba9864bdc7',
        timestamp=TimestampMS(1596209827000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('0.14445954600007045'),
        asset=A_ETH,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=16,
        group_identifier='CCM_983789e023405101a67cc9bb77faba8819e49e78de4ad4fda5281d2ecffd8052',
        sequence_index=0,
        timestamp=TimestampMS(1596429934000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00061475'),
        asset=A_ETH,
        notes=get_cryptocom_note('Crypto Earn'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=3,
        group_identifier='CCM_4a542db62c4c1ec73fcc864352a2283c03313001bc8cd4e50ae3e352525acb3b',
        timestamp=TimestampMS(1596465565000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('50.00402069'),
        asset=A_MCO,
        notes=get_cryptocom_note('MCO/CRO Overall Swap'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=4,
        group_identifier='CCM_4a542db62c4c1ec73fcc864352a2283c03313001bc8cd4e50ae3e352525acb3b',
        timestamp=TimestampMS(1596465565000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('1382.306147552291'),
        asset=A_CRO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=1,
        group_identifier='CCM_a096438fd902d39af3e2461f7dedc11720df9030de90fec5ffbca2095a454d0e',
        timestamp=TimestampMS(1596730165000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('50'),
        asset=A_MCO,
        notes=get_cryptocom_note('MCO/CRO Overall Swap'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=2,
        group_identifier='CCM_a096438fd902d39af3e2461f7dedc11720df9030de90fec5ffbca2095a454d0e',
        timestamp=TimestampMS(1596730165000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('1301.64'),
        asset=A_CRO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=15,
        group_identifier='3b0864bb7b0df437d37da91f646b9211be5494f1fbd809f7abb510200c6ed5c9',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1596992965000),
        asset=A_DAI,
        amount=FVal('115'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=14,
        group_identifier='4d70a6d7d1652c0a325a9b1a09f414c9fbf20ecc60b06898e33502bfae11a888',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1596993025000),
        asset=A_DAI,
        amount=FVal('115'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=13,
        group_identifier='CCM_f24eb95216e362d79bb4a9cec0743fbb5bfd387c743e98ce51a97c6b3c430987',
        sequence_index=0,
        timestamp=TimestampMS(1599934176000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('138.256'),
        asset=A_CRO,
        notes=get_cryptocom_note('Card Rebate: Deliveries'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=12,
        group_identifier='CCM_eadaa0af72f57a3a987faa9da84b149a14af47c94a5cf37f3dc0d3a6b795af95',
        sequence_index=0,
        timestamp=TimestampMS(1602515376000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('52.151'),
        asset=A_CRO,
        notes=get_cryptocom_note('Card Cashback'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=11,
        group_identifier='CCM_10f2e57d3ff770148095e4b1f8407858dacb5b0f738679a5e30a61a9e65abd2c',
        sequence_index=0,
        timestamp=TimestampMS(1602526176000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('482.2566417'),
        asset=A_CRO,
        notes=get_cryptocom_note('Referral Bonus Reward'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=9,
        group_identifier='CCM_7cd82c9fe61590593f7f8349586b925ad6fb3b7189301a6c4206ed4f80d490cd',
        timestamp=TimestampMS(1606833565000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('0.00050680380674961'),
        asset=A_DAI,
        notes=get_cryptocom_note('Convert Dust'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=10,
        group_identifier='CCM_7cd82c9fe61590593f7f8349586b925ad6fb3b7189301a6c4206ed4f80d490cd',
        timestamp=TimestampMS(1606833565000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('0.007231228760408149'),
        asset=A_CRO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=5,
        group_identifier='CCM_21ea7227dc931c362a5530b676c030a0823fa33ab8bd87934116e9407acf6f48',
        timestamp=TimestampMS(1608024314000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('0.734823872932330827067669172932330827067669172932330827067669172932330827067669'),
        asset=Asset('eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984'),
        notes=get_cryptocom_note('Convert Dust'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=6,
        group_identifier='CCM_21ea7227dc931c362a5530b676c030a0823fa33ab8bd87934116e9407acf6f48',
        timestamp=TimestampMS(1608024314000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('105.947588930640516443834586466165413533834586466165413533834586466165413533835'),
        asset=A_CRO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=7,
        group_identifier='CCM_73df24989bdcf041e585bf506a903db58eb093a5ad470c8c42b2fdc581619377',
        timestamp=TimestampMS(1608024314000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        amount=FVal('0.283989112781954887218045112781954887218045112781954887218045112781954887218045'),
        asset=A_DOT,
        notes=get_cryptocom_note('Convert Dust'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=8,
        group_identifier='CCM_73df24989bdcf041e585bf506a903db58eb093a5ad470c8c42b2fdc581619377',
        timestamp=TimestampMS(1608024314000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('87.0802100799785066661654135338345864661654135338345864661654135338345864661654'),
        asset=A_CRO,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=35,
        group_identifier='CCM_da60cedfc97c1df9319d7c2102e0269cbca97d4abac374d2d96a385ab02d072c',
        sequence_index=0,
        timestamp=TimestampMS(1614989135000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('7.76792828'),
        asset=A_CRO,
        notes=get_cryptocom_note('Card Rebate: Netflix'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=34,
        group_identifier='CCM_0bcbe9abf2d75f68eecebc2c99611efb56e6f8795fbaa2e2c33db348864e6f4c',
        sequence_index=0,
        timestamp=TimestampMS(1615097829000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('7.76792828'),
        asset=A_CRO,
        notes=get_cryptocom_note('Card Rebate Reversal: Netflix'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=32,
        group_identifier='CCM_a5051400dab1a0736302f3d80c969067f60def2e01f00fe5088d46016c351121',
        sequence_index=0,
        timestamp=TimestampMS(1616237351000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('10'),
        asset=A_CRO,
        notes=get_cryptocom_note('Pay Rewards'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=33,
        group_identifier='CCM_f1b8ad8d5c58fbdc361faa8e2747ac6dd3d7ddc85025dc965f6324149ffe2b08',
        sequence_index=0,
        timestamp=TimestampMS(1616237351000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('100'),
        asset=A_CRO,
        notes=get_cryptocom_note('To +49XXXXXXXXXX'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=31,
        group_identifier='CCM_29fe97c4aa05263dfccd478c2f90177f0006fea259bd71e22d3813b6602d9692',
        sequence_index=0,
        timestamp=TimestampMS(1616266740000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('100'),
        asset=A_CRO,
        notes=get_cryptocom_note('From +49XXXXXXXXXX'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=30,
        group_identifier='CCM_5450de111ff9e242523f011a42f2b1ed9684110bf2cb1b3c893ea3c5957bc3db',
        sequence_index=0,
        timestamp=TimestampMS(1616669547000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('15.38'),
        asset=A_CRO,
        notes=get_cryptocom_note('Merchant XXX'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=29,
        group_identifier='CCM_61d0b5ca125f051c7a3b04be7d94ee450d86d6777b0ef9cd334689883138bf5e',
        sequence_index=0,
        timestamp=TimestampMS(1616669548000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.3076'),
        asset=A_CRO,
        notes=get_cryptocom_note('Pay Rewards'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=28,
        group_identifier='CCM_68a055044785832276c423a6acc538b7118ce2e04021859a687c9655c47c16d9',
        sequence_index=0,
        timestamp=TimestampMS(1616670041000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('15.31'),
        asset=A_CRO,
        notes=get_cryptocom_note('Refund from Merchant XXX'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=26,
        group_identifier='CCM_5e2b8b92f3bbad193cd19f7b021366b1cb2719f837924acebc8f65cf7e564aed',
        timestamp=TimestampMS(1620192867000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_DOGE,
        amount=FVal('750.0'),
        notes=get_cryptocom_note('DOGE -> EUR'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=27,
        group_identifier='CCM_5e2b8b92f3bbad193cd19f7b021366b1cb2719f837924acebc8f65cf7e564aed',
        timestamp=TimestampMS(1620192867000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('406.22'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=24,
        group_identifier='CCM_26bccacb6107ce9bc436b98edf6262365973a3a398f962ae11f177ce4240066d',
        timestamp=TimestampMS(1626720960000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        amount=FVal('78.01'),
        notes=get_cryptocom_note('EUR -> BTC'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=25,
        group_identifier='CCM_26bccacb6107ce9bc436b98edf6262365973a3a398f962ae11f177ce4240066d',
        timestamp=TimestampMS(1626720960000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.003'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=36,
        group_identifier='CCM_87b1244732564cfaa122cb989c67c9f7d611463f7098fd4d4de00dd1a89ac763',
        timestamp=TimestampMS(1738393750000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USD,
        amount=FVal('5.0'),
        notes=get_cryptocom_note('USD -> SOL'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=37,
        group_identifier='CCM_87b1244732564cfaa122cb989c67c9f7d611463f7098fd4d4de00dd1a89ac763',
        timestamp=TimestampMS(1738393750000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_SOL,
        amount=FVal('10.0'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=38,
        group_identifier='CCM_8a618a6d3ce350415977c9bbf55661dde6614fbc47da5eb836c78c79ec3ddd7f',
        timestamp=CRYPTOCOM_LAST_TIMESTAMP,
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USD,
        amount=FVal('10.0'),
        notes=get_cryptocom_note('USD -> ETH'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=39,
        group_identifier='CCM_8a618a6d3ce350415977c9bbf55661dde6614fbc47da5eb836c78c79ec3ddd7f',
        timestamp=CRYPTOCOM_LAST_TIMESTAMP,
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal('7.99'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    )]
    assert expected_events == events


def assert_cryptocom_special_events_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from crypto.com"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('history_events_identifier', True),
            ]),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    expected_events = [AssetMovement(
        identifier=14,
        group_identifier='e8530948c9de5cb7e5b840e88558d521abecf5ff9d59007754c393040f71db83',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1609534800000),
        asset=A_ETC,
        amount=ONE,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=13,
        group_identifier='58ff366d8c0722539f18e9a0cdd17e0c3b99d4d457653de20a8f9e742c5d4176',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1609534860000),
        asset=A_ETC,
        amount=FVal('0.24'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=12,
        group_identifier='9132eee89da1706621aa20a23c2c4160b71bbe301857b3b5be7dd543af3f8858',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1609538400000),
        asset=A_BTC,
        amount=FVal('0.01'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=11,
        group_identifier='fa6fd0dc55d2a9b6d96d963b2855aadcc9ff435b610562f8d9d31155f1e6d1be',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1609542000000),
        asset=A_BTC,
        amount=FVal('0.01'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=3,
        group_identifier='CCM_26556241ec9e68acba8cd0d6a6e7b5c010f344b7c763d4b45fa1b6d2abfaf2af',
        sequence_index=0,
        timestamp=TimestampMS(1609624800000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00005'),
        asset=A_BTC,
        notes='Staking profit for BTC',
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=10,
        group_identifier='786610c51926657b38dda5ad7a84fa55874e84169ab7aebadbab8e0aa537930e',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1609624800000),
        asset=A_BTC,
        amount=FVal('0.02005'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=9,
        group_identifier='80061355c958162cea938714c41f8064ee808c07bdf273b6d72f85dcd4f5c6f9',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1609714800000),
        asset=A_BTC,
        amount=ONE,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=4,
        group_identifier='CCM_680977437f573e30752041fb8971be234a8fdb4d72f707d56eb5643d40908d82',
        sequence_index=0,
        timestamp=TimestampMS(1609797600000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.02005'),
        asset=A_BTC,
        notes='Staking profit for BTC',
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), AssetMovement(
        identifier=8,
        group_identifier='2733925c7790075f4c2b08f84221214b8f7b31cc4ed21af681909074cb7e4875',
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1609797600000),
        asset=A_BTC,
        amount=FVal('1.02005'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=1,
        group_identifier='CCM_ebe2ce31051fc960270785590b349735d10d5cd7b7b972bd1c3017a7e3f83b1c',
        timestamp=TimestampMS(1609884000000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_MCO,
        amount=FVal('0.1'),
        notes=get_cryptocom_note('MCO Earnings/Rewards Swap'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=2,
        group_identifier='CCM_ebe2ce31051fc960270785590b349735d10d5cd7b7b972bd1c3017a7e3f83b1c',
        timestamp=TimestampMS(1609884000000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_CRO,
        amount=ONE,
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=5,
        group_identifier='CCM_4edba1d54872a176b913a3a1afc476f4b7d9565d665b86d7fb0c8b1f56ca8cbf',
        sequence_index=0,
        timestamp=TimestampMS(1609884000000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=ONE,
        asset=A_CRO,
        notes=get_cryptocom_note('CRO Stake Rewards'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=6,
        group_identifier='CCM_b0bb99d65ac111caec2d5d9b6a2b69bae1a13de50f89358a2a25dfc0992c51c4',
        sequence_index=0,
        timestamp=TimestampMS(1609884000000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.5'),
        asset=A_MCO,
        notes=get_cryptocom_note('MCO Stake Rewards'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=7,
        group_identifier='CCM_afb12f3eac3e93695a1ac1b09b4708f678d7cf395a3f364390376510ec801059',
        sequence_index=0,
        timestamp=TimestampMS(1609884000000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=ONE,
        asset=A_CRO,
        notes=get_cryptocom_note('CRO Airdrop to Exchange'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=15,
        group_identifier='CCM_64288070ac60947e3fcaaf150f76c5768122a08538c8efdec806d689d4c49d62',
        sequence_index=0,
        timestamp=TimestampMS(1635390997000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00356292'),
        asset=A_AXS,
        notes=get_cryptocom_note('Supercharger Reward'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=16,
        group_identifier='CCM_060450c1d57f9e2dd52f2ab747b9cdb4c4bbd14b690d5ffa1eada014d2382f40',
        timestamp=TimestampMS(1635390998000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal('12.94'),
        notes=get_cryptocom_note('USDC -> EUR'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), SwapEvent(
        identifier=17,
        group_identifier='CCM_060450c1d57f9e2dd52f2ab747b9cdb4c4bbd14b690d5ffa1eada014d2382f40',
        timestamp=TimestampMS(1635390998000),
        location=LOCATION_CRYPTOCOM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('11.3'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    ), HistoryEvent(
        identifier=18,
        group_identifier='CCM_e66810bd6561fbe1d31aec4ad7942d854d63115808c2d1a7b2cd0df8bb110e49',
        sequence_index=0,
        timestamp=TimestampMS(1635477398000),
        location=LOCATION_CRYPTOCOM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.5678'),
        asset=A_CRO,
        notes=get_cryptocom_note('Card Cashback Reversal'),
        location_label=CRYPTOCOM_LOCATION_LABEL,
    )]
    assert expected_events == events


def assert_blockfi_transactions_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from blockfi"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    expected_events = [AssetMovement(
        identifier=5,
        group_identifier='82ba2952942c022bd7260ea564f26b39ff6097ceab2d42627b85ea0f2525b1df',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1595247055000),
        asset=A_BTC,
        amount=FVal('1.11415058'),
    ), HistoryEvent(
        identifier=4,
        group_identifier='BLF_a8ef6e164b0130b0df9b4d1e877d1c0a601bbc66f244682b6d4f3fe3aadd66e9',
        sequence_index=0,
        timestamp=TimestampMS(1600293599000),
        location=LOCATION_BLOCKFI,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.48385358'),
        asset=A_ETH,
        notes='Bonus Payment from BlockFi',
    ), AssetMovement(
        identifier=3,
        group_identifier='bcc18d93e5a257b6b66a6c6161ff840c751727092b2e6c40e0379326928e1e0f',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1605977971000),
        asset=A_ETH,
        amount=FVal('3'),
    ), HistoryEvent(
        identifier=2,
        group_identifier='BLF_e027e251abadf0f748d49341c94f0a9bdaff50a2e4f735bb410dd5b594a3b1ec',
        sequence_index=0,
        timestamp=TimestampMS(1606953599000),
        location=LOCATION_BLOCKFI,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00052383'),
        asset=A_BTC,
        notes='Referral Bonus from BlockFi',
    ), AssetMovement(
        identifier=6,
        group_identifier='c4616caf7c4461fc40a0f9818d5b99fe00c5e646b6665f20bb417ab69708cd0f',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1611734258000),
        asset=A_USDC,
        amount=FVal('3597.486277'),
    ), AssetMovement(
        identifier=7,
        group_identifier='c2403e57043a3aa3e22f8c86bba4d4dad99ed24b7f3bf1eeffd1aeda1fbc2fd5',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1611820658000),
        asset=A_BTC,
        amount=FVal('2.11415058'),
    ), HistoryEvent(
        identifier=1,
        group_identifier='BLF_d6e38784f89609668f70a37dd67f67e57fb926a74fc9c1cd1ea4e557317c0b9d',
        sequence_index=0,
        timestamp=TimestampMS(1612051199000),
        location=LOCATION_BLOCKFI,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.56469042'),
        asset=A_ETH,
        notes='Interest Payment from BlockFi',
    )]
    assert expected_events == events


def assert_blockfi_trades_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing trades data from blockfi"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    expected_events = [SwapEvent(
        timestamp=TimestampMS(1612051199000),
        identifier=1,
        group_identifier='f5fb9bcadcea3f3829282a9f12286f71aecf9dff30cef61e85a4aab8ad1e326a',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.SPEND,
        notes='One Time',
        amount=FVal('42.23878904'),
        asset=symbol_to_asset_or_token('LTC'),
    ), SwapEvent(
        timestamp=TimestampMS(1612051199000),
        identifier=2,
        group_identifier='f5fb9bcadcea3f3829282a9f12286f71aecf9dff30cef61e85a4aab8ad1e326a',
        location=LOCATION_BLOCKFI,
        event_subtype=HistoryEventSubType.RECEIVE,
        amount=FVal('6404.6'),
        asset=A_USDC,
    )]
    assert events == expected_events


def assert_nexo_results(rotki: Rotkehlchen, websocket_connection: WebsocketReader):
    """A utility function to help assert on correctness of importing data from nexo"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events_db = DBHistoryEvents(rotki.data.db)
        events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    websocket_connection.wait_until_messages_num(num=1, timeout=10)
    assert websocket_connection.pop_message() == {
        'type': 'progress_updates',
        'data': {
            'subtype': 'csv_import_result',
            'source_name': 'Nexo',
            'total': 39,
            'processed': 37,
            'messages': [
                {'msg': 'Ignoring rejected entry.', 'rows': [2, 8]},
                {'msg': 'Skipped duplicate asset movement event: exchange transfer/spend of 0.0017316 BTC at 2022/04/17 10:43:00', 'rows': [-1]},  # noqa: E501
            ],
        },
    }
    assert websocket_connection.messages_num() == 0

    expected_events = [AssetMovement(
        identifier=14,
        group_identifier='30270894f93665bb104b59a693ccd2f1c3e19dbe559b8c86c5f1efbe47e2cf5b',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1621940400000),
        asset=A_GBP,
        amount=FVal('5000'),
    ), HistoryEvent(
        identifier=1,
        group_identifier='NEXO_df0cd4ec1cfef6d56ecdc864d71e41f6629074b6453b78cadd67cef214ad3997',
        sequence_index=0,
        timestamp=TimestampMS(1643698860000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('127.5520683'),
        asset=A_GBP,
        location_label='NXTZOvzs3be6e',
        notes='Fixed Term Interest from Nexo',
    ), HistoryEvent(
        identifier=4,
        group_identifier='NEXO_3c65434b92f9e41a5274160c861ebb51890a3bb9246982d18cb0500b3babb4f9',
        sequence_index=0,
        timestamp=TimestampMS(1646092800000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.10000001'),
        asset=Asset('eip155:1/erc20:0xB62132e35a6c13ee1EE0f84dC5d40bad8d815206'),
        location_label='NXTabcdefghij',
        notes='Cashback from Nexo',
    ), AssetMovement(
        identifier=3,
        group_identifier='46383f05d585bd112c7d8a3a03258569ab1cabe7a3834a13f516964a533b5f6c',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1647963925000),
        asset=A_ETH_MATIC,
        amount=FVal('5.00000000'),
    ), AssetMovement(
        identifier=2,
        group_identifier='a5f62498f9cc39ac8d99455fe9db0abdf26c9ce5d92b30f0bc9ecce9937c9189',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1647964353000),
        asset=A_ETH_MATIC,
        amount=FVal('3050.00000000'),
    ), HistoryEvent(
        identifier=5,
        group_identifier='NEXO_f5c25b7009473f1ed6fb48c0ed42c3febf0703883740ba2a1862953d71b1e8db',
        sequence_index=0,
        timestamp=TimestampMS(1649462400000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.LOSS,
        event_subtype=HistoryEventSubType.LIQUIDATE,
        amount=FVal('710.82000000'),
        asset=A_GBP,
        location_label='NXTabcdefghij',
        notes='Liquidation from Nexo',
    ), HistoryEvent(
        identifier=6,
        group_identifier='NEXO_178eb80900dce91bc7230e95d86bf63d5a16451edfde20336915209e0cf66244',
        sequence_index=0,
        timestamp=TimestampMS(1649548800000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00999999'),
        asset=A_BTC,
        location_label='NXTabcdefghij',
        notes='Referral Bonus from Nexo',
    ), AssetMovement(
        identifier=7,
        group_identifier='44082c1422aea2a9e03665529115684e81d37f04cf5ed4c112efc956c22a3aea',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1649877300000),
        asset=A_USDC,
        amount=FVal('595.92'),
    ), SwapEvent(
        identifier=8,
        timestamp=TimestampMS(1650192060000),
        group_identifier='NEXO_1b9bf08b0a12bfb57beca6b558d3e38fd4133a6dfaea596df989753e7eef4af4',
        event_subtype=HistoryEventSubType.SPEND,
        location=LOCATION_NEXO,
        asset=A_GBP,
        amount=FVal('54'),
        notes='Exchange from Nexo',
    ), SwapEvent(
        identifier=9,
        timestamp=TimestampMS(1650192060000),
        group_identifier='NEXO_1b9bf08b0a12bfb57beca6b558d3e38fd4133a6dfaea596df989753e7eef4af4',
        event_subtype=HistoryEventSubType.RECEIVE,
        location=LOCATION_NEXO,
        asset=A_BTC,
        amount=FVal('0.0017316'),
    ), AssetMovement(
        identifier=10,
        group_identifier='fd3b3af4503ed66ab961365e9ae94cd4d301a1db2e944889c0ba00c43e3bcf9b',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1650192060000),
        asset=A_GBP,
        amount=FVal('54'),
    ), AssetMovement(
        identifier=13,
        group_identifier='22d48c31b52037480e31c626d6d38c34fc2ee501819cfea78b2e512e2900f140',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1650192180000),
        asset=A_BTC,
        amount=FVal('0.0017316'),
    ), HistoryEvent(
        identifier=11,
        group_identifier='NEXO_d31d7ee1cab8bcda90e3021abd70b578209414ac7d36d078072d8cbd052fa287',
        sequence_index=0,
        timestamp=TimestampMS(1650438000000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('1.09246793'),
        asset=A_USDC,
        location_label='NXTGWynyMmm5K',
        notes='Interest from Nexo',
    ), HistoryEvent(
        identifier=19,
        group_identifier='NEXO_139c6bd4cb1c69ea8bc856c20bebca9b0180fcdd5acd66f2b7d33e8888094c3b',
        sequence_index=0,
        timestamp=TimestampMS(1656626402000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.01000000'),
        asset=A_USD,
        location_label='NXTslZ5J6wqqmKalgCjpDEQd',
        notes='Interest from Nexo',
    ), HistoryEvent(
        identifier=24,
        group_identifier='NEXO_6ca2336b08501cf491bc3a62e8c289f2de0d303fa605ab0eb8c5ff8ed5386dbe',
        sequence_index=0,
        timestamp=TimestampMS(1656702227000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        amount=FVal('0.16962900'),
        asset=A_USDC,
        location_label='NXT53Q6ioNttPkX91sNAWbbnQ',
        notes='Manual Sell Order from Nexo',
    ), HistoryEvent(
        identifier=12,
        group_identifier='NEXO_e8137e27e69bc848578349c0dece234fd4af50487ecfdf42518de3246f900b23',
        sequence_index=0,
        timestamp=TimestampMS(1657782007000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00178799'),
        asset=A_ETH,
        location_label='NXT1isX0Refua',
        notes='Interest from Nexo',
    ), AssetMovement(
        identifier=18,
        group_identifier='c64cd362e062eba2958f2656ebb63ebb22107650e88c7a04c401687d81220056',
        location=LOCATION_NEXO,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1707003036000),
        asset=A_EUR,
        amount=FVal('47.99000000'),
    ), HistoryEvent(
        identifier=21,
        group_identifier='NEXO_d368377375acf56c2133d1e9d023b6dc17bcffc747f07b108f523228e6ad4663',
        sequence_index=0,
        timestamp=TimestampMS(1719187529000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00007929'),
        asset=A_BTC,
        location_label='NXT6tSqWCGWiEeOgZrG2ltm27',
        notes='Referral Bonus from Nexo',
    ), HistoryEvent(
        identifier=20,
        group_identifier='NEXO_b2d0ff5b09383635d27453682ac8c5f3a4f6a8b3c3e98edc0e0440c74cda72fe',
        sequence_index=0,
        timestamp=TimestampMS(1724371533000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.00001953'),
        asset=A_BTC,
        location_label='NXT5Xa0rjcaf90s3h3b5j0uZI',
        notes='Referral Bonus from Nexo',
    ), HistoryEvent(
        identifier=17,
        group_identifier='NEXO_05be9cf28e8f09148ffb0d1f7280419118aa19803dd13c6bdcdf71e7bc8e3e9d',
        sequence_index=0,
        timestamp=TimestampMS(1734971539000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('1.28539200'),
        asset=A_USDC,
        location_label='NXT44OjpCjxegVqhfHj3ZmeAa',
        notes='Exchange Cashback from Nexo',
    ), SwapEvent(
        identifier=22,
        timestamp=TimestampMS(1734971539000),
        group_identifier='NEXO_dc19313d088deb51008fe1f8b8255606f33e65e7308412525cbd8187320a2bfe',
        event_subtype=HistoryEventSubType.SPEND,
        location=LOCATION_NEXO,
        asset=Asset('eip155:1/erc20:0x05Ac103f68e05da35E78f6165b9082432FE64B58'),
        amount=FVal('500.00000000'),
        notes='Exchange from Nexo',
    ), SwapEvent(
        identifier=23,
        timestamp=TimestampMS(1734971539000),
        group_identifier='NEXO_dc19313d088deb51008fe1f8b8255606f33e65e7308412525cbd8187320a2bfe',
        event_subtype=HistoryEventSubType.RECEIVE,
        location=LOCATION_NEXO,
        asset=A_USDC,
        amount=FVal('514.15679500'),
    ), HistoryEvent(
        identifier=15,
        group_identifier='NEXO_4cf8625c0bd44e83aab18c3f380f0de765ce52174806f71a232fd16492adcba8',
        sequence_index=0,
        timestamp=TimestampMS(1735365600000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('5.37250072'),
        asset=Asset('eip155:1/erc20:0xB62132e35a6c13ee1EE0f84dC5d40bad8d815206'),
        location_label='NXT5Gz0cNLEHLbYtc3xDkZ8eR',
        notes='Fixed Term Interest from Nexo',
    ), HistoryEvent(
        identifier=16,
        group_identifier='NEXO_a1ef61959184d70ed118df337ddae6c1c63538989cd3438ab663b7ca9dc29538',
        sequence_index=0,
        timestamp=TimestampMS(1735365600000),
        location=LOCATION_NEXO,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        amount=FVal('0.12179800'),
        asset=A_USDC,
        location_label='NXT4OTjYHHRW6xseMpUarHKKT',
        notes='Interest from Nexo',
    )]
    assert len(events) == len(expected_events)
    assert len({event.identifier for event in events if event.identifier is not None}) == len(events)  # noqa: E501
    for actual, expected in zip(events, expected_events, strict=True):
        assert_is_equal_history_event(
            actual=actual,
            expected=expected,
            compare_group_identifier=True,
        )


def assert_shapeshift_trades_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing trades data from shapeshift"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    notes1 = """
Trade from ShapeShift with ShapeShift Deposit Address:
 0xc181da8187a37f8c518a2d12733c763a491a873c, and
 Transaction ID: 0xcd4b53bd1991c387558e4274fc49604487708c3878abc1a419b6120d1f489881.
  Refund Address: , and
 Transaction ID: .
  Destination Address: JWPKHH2j5YubGNpexkRrElg7D0yuCusu0Q, and
 Transaction ID: 9f9d6bb29d896080202f9f51ee1c767527bf88c468bd5e40cd568ecbad3cde61.
"""
    notes2 = """
Trade from ShapeShift with ShapeShift Deposit Address:
 0xbc7b968df007c6b4d7507763e17971c7c8cb4812, and
 Transaction ID: 0xaf026f6f53521563bb5d16e781f26f8ecd885010e5a731c6059902e01a8500a3.
  Refund Address: , and
 Transaction ID: 0x59383b5c0834d76118f7d4e3d283e512d05cbfa7d0127084642f0eb4e0188f70.
  Destination Address: 0xf7ee0f8a9a1c67558c7fce768ab40cd0771c882a2, and
 Transaction ID: 0x5395176bf37a198b7df9e7ace0f45f4cdcad0cf78a593912eae1a2fd6c40f7b9.
"""
    assert len(errors) == 0
    assert len(warnings) == 0
    expected_events = [
        SwapEvent(
            identifier=4,
            group_identifier='SHF37751fe6752dc1ee2a37e366c104a17072b8f0d9c3cdf657f1ed4d02621f9e90',
            timestamp=TimestampMS(1561551116000),
            asset=A_SAI,
            amount=FVal('103.0142883'),
            event_subtype=HistoryEventSubType.SPEND,
            notes=notes1,
            location=LOCATION_SHAPESHIFT,
        ), SwapEvent(
            identifier=5,
            group_identifier='SHF37751fe6752dc1ee2a37e366c104a17072b8f0d9c3cdf657f1ed4d02621f9e90',
            timestamp=TimestampMS(1561551116000),
            asset=A_DASH,
            amount=FVal('0.59420343'),
            event_subtype=HistoryEventSubType.RECEIVE,
            location=LOCATION_SHAPESHIFT,
        ), SwapEvent(
            identifier=6,
            group_identifier='SHF37751fe6752dc1ee2a37e366c104a17072b8f0d9c3cdf657f1ed4d02621f9e90',
            timestamp=TimestampMS(1561551116000),
            asset=A_DASH,
            amount=FVal('0.002'),
            event_subtype=HistoryEventSubType.FEE,
            location=LOCATION_SHAPESHIFT,
        ), SwapEvent(
            identifier=1,
            group_identifier='SHF67054c5ad174eccd57b727dea0b77ac78d4bac301f85c378978037f04d6a80ac',
            timestamp=TimestampMS(1630856301000),
            asset=A_USDC,
            amount=FVal('101.82'),
            event_subtype=HistoryEventSubType.SPEND,
            notes=notes2,
            location=LOCATION_SHAPESHIFT,
        ), SwapEvent(
            identifier=2,
            group_identifier='SHF67054c5ad174eccd57b727dea0b77ac78d4bac301f85c378978037f04d6a80ac',
            timestamp=TimestampMS(1630856301000),
            asset=A_ETH,
            amount=FVal('0.06198721'),
            event_subtype=HistoryEventSubType.RECEIVE,
            location=LOCATION_SHAPESHIFT,
        ), SwapEvent(
            identifier=3,
            group_identifier='SHF67054c5ad174eccd57b727dea0b77ac78d4bac301f85c378978037f04d6a80ac',
            timestamp=TimestampMS(1630856301000),
            asset=A_ETH,
            amount=FVal('0.0042'),
            event_subtype=HistoryEventSubType.FEE,
            location=LOCATION_SHAPESHIFT,
        )]
    assert events == expected_events


def assert_uphold_transactions_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing trades data from uphold.

    The failed row is skipped, a row converted on the way out gives a trade and a withdrawal
    of the converted asset, and a crypto withdrawal without a conversion gives only a withdrawal.
    """
    with rotki.data.db.conn.read_ctx() as cursor:
        history_db = DBHistoryEvents(rotki.data.db)
        events = history_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    notes1 = """
Activity from uphold with uphold transaction id:
 1a2b3c4d-5e6f-1a2b-3c4d-5e6f1a2b3c4d, origin: credit-card,
 and destination: uphold.
  Type: in.
  Status: completed.
"""
    notes2 = """
Activity from uphold with uphold transaction id:
 1a2b3c4d-5e6f-1a2b-3c4d-5e6f1a2b3c4d, origin: uphold,
 and destination: uphold.
  Type: transfer.
  Status: completed.
"""
    notes3 = """
Activity from uphold with uphold transaction id:
 1a2b3c4d-5e6f-1a2b-3c4d-5e6f1a2b3c4d, origin: uphold,
 and destination: litecoin.
  Type: out.
  Status: completed.
"""
    notes4 = """
Activity from uphold with uphold transaction id:
 1a2b3c4d-5e6f-1a2b-3c4d-5e6f1a2b3c4d, origin: uphold,
 and destination: xrp-ledger.
  Type: out.
  Status: completed.
"""
    notes5 = """
Activity from uphold with uphold transaction id:
 1a2b3c4d-5e6f-1a2b-3c4d-5e6f1a2b3c4d, origin: uphold,
 and destination: uphold.
  Type: in.
  Status: completed.
"""
    assert len(errors) == 0
    assert len(warnings) == 0
    expected_events = [AssetMovement(
        identifier=15,
        group_identifier='2db71a412540799519f2eb370198a0d11565e97509ed67c96caeb62a611fcc92',
        location=LOCATION_UPHOLD,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1573806600000),  # BTC sent out to the bitcoin network, not converted
        asset=A_BTC,
        amount=FVal('0.0105'),
    ), HistoryEvent(
        identifier=14,
        group_identifier='UPH_55d4d58869d96ad9adf18929bf89caaae87e657482ea20ae4c8c66b8ab34f4e2',
        sequence_index=0,
        timestamp=TimestampMS(1576780809000),
        location=LOCATION_UPHOLD,
        asset=A_BAT,
        amount=FVal('5.15'),
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        notes=notes5,
    ), SwapEvent(
        identifier=12,
        group_identifier='UPH_ca138ecb5850b20ada7cbc02916f98c452496bf678f0230f68520f817821658b',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1581426837000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_GBP,
        notes=notes1,
        amount=FVal('25'),
    ), SwapEvent(
        identifier=13,
        group_identifier='UPH_ca138ecb5850b20ada7cbc02916f98c452496bf678f0230f68520f817821658b',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1581426837000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.00331961'),
    ), SwapEvent(
        identifier=10,
        group_identifier='UPH_bfec53b1f8968eed54806c887dbf93da46d17bb31ee8da90b2ca028fbeb6fd64',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1585484504000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        notes=notes2,
        amount=FVal('0.00421'),
    ), SwapEvent(
        identifier=11,
        group_identifier='UPH_bfec53b1f8968eed54806c887dbf93da46d17bb31ee8da90b2ca028fbeb6fd64',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1585484504000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_GBP,
        amount=FVal('24.65'),
    ), AssetMovement(
        identifier=9,
        group_identifier='14d5caae922138d0d81187fecb8863f332fb6407b349f95613b948e206f6e60b',
        location=LOCATION_UPHOLD,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1589376604000),
        asset=symbol_to_asset_or_token('GBP'),
        amount=FVal('24.65'),
    ), SwapEvent(
        identifier=5,
        group_identifier='UPH_643f948173b4829e6a933e5102fe8cf9d35fde3da830da488da7d05b2c4e8972',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1589940026000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_NANO,
        amount=FVal('133.362002'),
        notes=notes3,
    ), SwapEvent(
        identifier=6,
        group_identifier='UPH_643f948173b4829e6a933e5102fe8cf9d35fde3da830da488da7d05b2c4e8972',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1589940026000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_LTC,
        amount=FVal('1.26155562'),
    ), SwapEvent(
        identifier=7,
        group_identifier='UPH_643f948173b4829e6a933e5102fe8cf9d35fde3da830da488da7d05b2c4e8972',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1589940026000),
        event_subtype=HistoryEventSubType.FEE,
        asset=A_NANO,
        amount=FVal('0.111123'),
    ), AssetMovement(
        identifier=8,
        group_identifier='cbb6e60d2f000c7cf9c787a9c95e51b10f6c738fe6d8cd715666123108a49bd5',
        location=LOCATION_UPHOLD,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1589940026001),  # the converted LTC leaves just after the trade
        asset=A_LTC,
        amount=FVal('1.26155562'),
    ), SwapEvent(
        identifier=1,
        location=LOCATION_UPHOLD,
        group_identifier='UPH_9c817cf738e47cde664fb26290f18c3f3a773c84f6341c2132a3a95bdf4e1e36',
        timestamp=TimestampMS(1590516388000),
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.00714216'),
        notes=notes4,
    ), SwapEvent(
        identifier=2,
        group_identifier='UPH_9c817cf738e47cde664fb26290f18c3f3a773c84f6341c2132a3a95bdf4e1e36',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1590516388000),
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_XRP,
        amount=FVal('314.642101'),
    ), SwapEvent(
        identifier=3,
        group_identifier='UPH_9c817cf738e47cde664fb26290f18c3f3a773c84f6341c2132a3a95bdf4e1e36',
        location=LOCATION_UPHOLD,
        timestamp=TimestampMS(1590516388000),
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.0000021'),
    ), AssetMovement(
        identifier=4,
        group_identifier='0c05c07811eb1019e3d805b945a84115e3b10e3c5dfc3d3206d32b56f0583693',
        location=LOCATION_UPHOLD,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1590516388001),  # the converted XRP leaves just after the trade
        asset=A_XRP,
        amount=FVal('314.642101'),
    )]
    assert events == expected_events


def assert_custom_cointracking(rotki: Rotkehlchen):
    """
    A utility function to help assert on correctness of importing data from cointracking.info
    when using custom formats for dates
    """
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    assert events == [AssetMovement(
        identifier=1,
        group_identifier='4379b63da9c7e0ecc0354611a7af70eeb42f4da8859e14fa5be3b1a03534a6d7',
        location=LOCATION_POLONIEX,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1504646040000),
        asset=A_XMR,
        amount=FVal(5),
    ), AssetMovement(
        identifier=2,
        group_identifier='63b6f9bc5ef0ef135c729822aaf52dcf42caf903fbe33bcdecaef5be845d2594',
        location=LOCATION_COINBASE,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1504646040000),
        asset=A_ETH,
        amount=FVal('0.05770427'),
    ), AssetMovement(
        identifier=3,
        group_identifier='63b6f9bc5ef0ef135c729822aaf52dcf42caf903fbe33bcdecaef5be845d2594',
        location=LOCATION_COINBASE,
        event_subtype=HistoryEventSubType.FEE,
        timestamp=TimestampMS(1504646040000),
        asset=A_ETH,
        amount=FVal('0.0001'),
    )]


def assert_bisq_trades_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing trades data from bisq"""
    with rotki.data.db.conn.read_ctx() as cursor:
        swap_events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0

    expected_swap_events = [SwapEvent(
        identifier=25,
        timestamp=TimestampMS(1517195493000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=symbol_to_asset_or_token('SC'),
        amount=FVal('9811.32075471'),
        notes='ID: exxXE',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='exxXE',
        ),
    ), SwapEvent(
        identifier=26,
        timestamp=TimestampMS(1517195493000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.0363999999999741'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='exxXE',
        ),
    ), SwapEvent(
        identifier=27,
        timestamp=TimestampMS(1517195493000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.0002'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='exxXE',
        ),
    ), SwapEvent(
        identifier=22,
        timestamp=TimestampMS(1545136553000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        amount=FVal('848.720000'),
        notes='ID: IxxWl',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='IxxWl',
        ),
    ), SwapEvent(
        identifier=23,
        timestamp=TimestampMS(1545136553000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.25'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='IxxWl',
        ),
    ), SwapEvent(
        identifier=24,
        timestamp=TimestampMS(1545136553000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.0005'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='IxxWl',
        ),
    ), SwapEvent(
        identifier=19,
        timestamp=TimestampMS(1545416958000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        amount=FVal('624.73390000'),
        notes='ID: VxxABMN',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='VxxABMN',
        ),
    ), SwapEvent(
        identifier=20,
        timestamp=TimestampMS(1545416958000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.1850'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='VxxABMN',
        ),
    ), SwapEvent(
        identifier=21,
        timestamp=TimestampMS(1545416958000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.000370'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='VxxABMN',
        ),
    ), SwapEvent(
        identifier=16,
        timestamp=TimestampMS(1560284504000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_DASH,
        amount=FVal('19.45685539'),
        notes='ID: LxxAob',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='LxxAob',
        ),
    ), SwapEvent(
        identifier=17,
        timestamp=TimestampMS(1560284504000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.2999999999074547'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='LxxAob',
        ),
    ), SwapEvent(
        identifier=18,
        timestamp=TimestampMS(1560284504000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.0009'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='LxxAob',
        ),
    ), SwapEvent(
        identifier=13,
        timestamp=TimestampMS(1577082782000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_EUR,
        amount=FVal('67.856724'),
        notes='ID: GxxL',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='GxxL',
        ),
    ), SwapEvent(
        identifier=14,
        timestamp=TimestampMS(1577082782000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.01'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='GxxL',
        ),
    ), SwapEvent(
        identifier=15,
        timestamp=TimestampMS(1577082782000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00109140'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='GxxL',
        ),
    ), SwapEvent(
        identifier=10,
        timestamp=TimestampMS(1577898084000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.0099000855'),
        notes='ID: 552',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='552',
        ),
    ), SwapEvent(
        identifier=11,
        timestamp=TimestampMS(1577898084000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BSQ,
        amount=FVal('116.65'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='552',
        ),
    ), SwapEvent(
        identifier=12,
        timestamp=TimestampMS(1577898084000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00005940'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='552',
        ),
    ), SwapEvent(
        identifier=7,
        timestamp=TimestampMS(1607706820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.05'),
        notes='ID: xxYARFU',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxYARFU',
        ),
    ), SwapEvent(
        identifier=8,
        timestamp=TimestampMS(1607706820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('794.166415'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxYARFU',
        ),
    ), SwapEvent(
        identifier=9,
        timestamp=TimestampMS(1607706820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BSQ,
        amount=FVal('2.01'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxYARFU',
        ),
    ), SwapEvent(
        identifier=4,
        timestamp=TimestampMS(1615371360000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.01'),
        notes='ID: xxcz',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxcz',
        ),
    ), SwapEvent(
        identifier=5,
        timestamp=TimestampMS(1615371360000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('505.000000'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxcz',
        ),
    ), SwapEvent(
        identifier=6,
        timestamp=TimestampMS(1615371360000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BSQ,
        amount=FVal('0.40'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxcz',
        ),
    ), SwapEvent(
        identifier=1,
        timestamp=TimestampMS(1615372820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.01'),
        notes='ID: xxhee',
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxhee',
        ),
    ), SwapEvent(
        identifier=2,
        timestamp=TimestampMS(1615372820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_EUR,
        amount=FVal('490.000000'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxhee',
        ),
    ), SwapEvent(
        identifier=3,
        timestamp=TimestampMS(1615372820000),
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BSQ,
        amount=FVal('0.29'),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_BISQ,
            unique_id='xxhee',
        ),
    )]
    assert swap_events == expected_swap_events


def assert_bitmex_import_wallet_history(rotki: Rotkehlchen):
    expected_events = [
        AssetMovement(
            identifier=3,
            group_identifier='5513db07af7655fa44222961067b13192f310e3d4225309afb67778225b99434',
            location=LOCATION_BITMEX,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1574825791000),
            asset=A_BTC,
            amount=FVal('0.05'),
        ),
        AssetMovement(
            identifier=1,
            group_identifier='c0b576d4d564dbd7f8b1a0669cceda31ff362c2c9a56ed4045ab5bf11fa13e0a',
            location=LOCATION_BITMEX,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1577252845000),
            asset=A_BTC,
            amount=FVal('0.05746216'),
            extra_data={'address': '3Qsy5NGSnGA1vd1cmcNgeMjLrKPsKNhfCe'},
        ),
        AssetMovement(
            identifier=2,
            group_identifier='c0b576d4d564dbd7f8b1a0669cceda31ff362c2c9a56ed4045ab5bf11fa13e0a',
            location=LOCATION_BITMEX,
            event_subtype=HistoryEventSubType.FEE,
            timestamp=TimestampMS(1577252845000),
            asset=A_BTC,
            amount=FVal('0.001'),
        ),
    ]
    expected_margin_positions = [
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1576738800),
            profit_loss=FVal(0.00000373),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1576825200),
            profit_loss=FVal(0.00000016),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1576911600),
            profit_loss=FVal(-0.00000123),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1576998000),
            profit_loss=FVal(-0.00000075),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1577084400),
            profit_loss=FVal(-0.00000203),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1577170800),
            profit_loss=FVal(-0.00000201),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
        MarginPosition(
            location=LOCATION_BITMEX,
            open_time=None,
            close_time=Timestamp(1577257200),
            profit_loss=FVal(0.00085517),
            pl_currency=A_BTC,
            fee=ZERO,
            fee_currency=A_BTC,
            link='Imported from BitMEX CSV file. Transact Type: RealisedPNL',
            notes='PnL from trade on XBTUSD',
        ),
    ]
    with rotki.data.db.conn.read_ctx() as cursor:
        margin_positions = rotki.data.db.get_margin_positions(cursor)
        warnings = consume_warnings(rotki.msg_aggregator)
        errors = consume_errors(rotki.msg_aggregator)
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
    assert events == expected_events
    assert margin_positions == expected_margin_positions
    assert len(warnings) == 0
    assert len(errors) == 0


def assert_binance_import_results(rotki: Rotkehlchen, websocket_connection: WebsocketReader):
    expected_events = [
        AssetMovement(
            identifier=1,
            group_identifier=(dummy_event_id := '1xyz'),
            timestamp=TimestampMS(1603922583000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_EUR,
            amount=FVal('245.25'),
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1603922583000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('245.25'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=2,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1603922583000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BNB,
            amount=FVal('0.576474665'),
            identifier=3,
        ), HistoryEvent(
            identifier=4,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1603926662000),
            location=LOCATION_BINANCE,
            asset=A_BNB,
            amount=FVal('0.577257355'),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            notes='Imported from binance CSV file. Binance operation: POS savings purchase',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604042198000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('150'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=5,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604042198000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_AXS,
            amount=FVal('1.19592356'),
            identifier=6,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604067680000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('134.4719075'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=7,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604067680000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.03605'),
            identifier=8,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604067680000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00003605'),
            identifier=9,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604070545000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.036'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=10,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604070545000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH2,
            amount=FVal('0.036'),
            identifier=11,
        ), HistoryEvent(
            identifier=12,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1604223373000),
            location=LOCATION_BINANCE,
            asset=A_ETH2,
            amount=FVal('0.000004615'),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            notes='Imported from binance CSV file. Binance operation: ETH 2.0 Staking Rewards',
        ), HistoryEvent(
            identifier=13,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1604274610000),
            location=LOCATION_BINANCE,
            asset=Asset('eip155:56/erc20:0x23CE9e926048273eF83be0A3A8Ba9Cb6D45cd978'),
            amount=FVal('0.115147055'),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            notes='Imported from binance CSV file. Binance operation: Launchpool Interest',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('333.209174'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=14,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.08345'),
            identifier=15,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00008345'),
            identifier=16,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('59.089888'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=17,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.0148'),
            identifier=18,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1604437979000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.00009009'),
            identifier=19,
        ), HistoryEvent(
            identifier=20,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1604450188000),
            location=LOCATION_BINANCE,
            asset=A_AXS,
            amount=FVal('1.18837124'),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            notes='Imported from binance CSV file. Binance operation: POS savings redemption',
        ), HistoryEvent(
            identifier=21,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1604456888000),
            location=LOCATION_BINANCE,
            asset=A_BNB,
            amount=FVal('0.000092675'),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            notes='Imported from binance CSV file. Binance operation: POS savings interest',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605169314000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('IOTA'),
            amount=FVal('67.5'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=22,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605169314000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=FVal('0.001366875'),
            identifier=23,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605169314000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.0001057'),
            identifier=24,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605903740000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_SOL,
            amount=FVal('0.002055565'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=25,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605903740000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BNB,
            amount=FVal('0.00072724'),
            identifier=26,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605903740000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_SOL,
            amount=FVal('0.00014477'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=27,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605903740000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BNB,
            amount=FVal('0.000237955'),
            identifier=28,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605910681000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:56/erc20:0x23CE9e926048273eF83be0A3A8Ba9Cb6D45cd978'),
            amount=FVal('336.5'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=29,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605910681000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('1157.56'),
            identifier=30,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605910681000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_USDT,
            amount=FVal('1.15756'),
            identifier=31,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605911401000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDT,
            amount=FVal('1146.3354'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=32,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605911401000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('IOTA'),
            amount=FVal('882'),
            identifier=33,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1605911401000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('IOTA'),
            amount=FVal('0.882'),
            identifier=34,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('1.01065076'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=36,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=FVal('0.10680859385'),
            identifier=37,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.0462623227152'),
            identifier=38,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.9049715199999999'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=39,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=FVal('0.09564009919439999'),
            identifier=40,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606837907000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.041427214681599996'),
            identifier=41,
        ), AssetMovement(
            identifier=35,
            group_identifier=dummy_event_id,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1606853204000),
            asset=A_KNC,
            amount=FVal('0.16'),
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606948201000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDT,
            amount=FVal('1146.3354'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=42,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1606948201000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('IOTA'),
            amount=FVal('882'),
            identifier=43,
        ), HistoryEvent(
            identifier=44,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1640910825000),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            amount=FVal('500.00000000'),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            location_label='CSV import',
            notes='Transfer Between Main and Funding Wallet',
        ), HistoryEvent(
            identifier=45,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1640912422000),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            amount=FVal('100.00000000'),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            location_label='CSV import',
            notes='Transfer Between Spot Account and UM Futures Account',
        ), HistoryEvent(
            identifier=46,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1640912706000),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            amount=FVal('60.00000000'),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            location_label='CSV import',
            notes='Transfer Between Spot Account and CM Futures Account',
        ), HistoryEvent(
            identifier=47,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=ts_sec_to_ms(Timestamp(1640913498)),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            amount=FVal('40.00000000'),
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            location_label='CSV import',
            notes='Transfer Between Spot Account and UM Futures Account',
        ), HistoryEvent(
            identifier=48,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1673587740000),
            location=LOCATION_BINANCE,
            asset=Asset('eip155:1/erc20:0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'),
            amount=FVal('0.00001605'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            location_label='CSV import',
            notes='Reward from Simple Earn Locked Rewards',
        ), HistoryEvent(
            identifier=49,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1673589660000),
            location=LOCATION_BINANCE,
            asset=A_BUSD,
            amount=FVal('0.00003634'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            location_label='CSV import',
            notes='Reward from Simple Earn Flexible Interest',
        ), HistoryEvent(
            identifier=51,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1673590320000),
            location=LOCATION_BINANCE,
            asset=A_BUSD,
            amount=FVal('0.00003634'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            location_label='CSV import',
            notes='Reward from Simple Earn Flexible Interest',
        ), HistoryEvent(
            identifier=50,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1673593020000),
            location=LOCATION_BINANCE,
            asset=A_BUSD,
            amount=FVal('0.00003634'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            location_label='CSV import',
            notes='Deposit in Simple Earn Flexible Subscription',
        ), HistoryEvent(
            identifier=52,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1673593560000),
            location=LOCATION_BINANCE,
            asset=A_BUSD,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            amount=FVal('0.00003634'),
            location_label='CSV import',
            notes='Deposit in Simple Earn Flexible Subscription',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1685994420000),
            location=LOCATION_BINANCE,
            asset=A_BUSD,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('125.626918'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=53,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1685994420000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'),
            amount=FVal('140.1195285'),
            identifier=54,
        ), HistoryEvent(
            identifier=55,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686389700000),
            location=LOCATION_BINANCE,
            asset=Asset('SUI'),
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            amount=FVal('0.0080696'),
            location_label='CSV import',
            notes='Reward from BNB Vault Rewards',
        ), HistoryEvent(
            identifier=56,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686538886000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REMOVE_ASSET,
            asset=A_BNB,
            amount=FVal('0.95901726'),
            location_label='CSV import',
            notes='Unstake eip155:1/erc20:0xB8c77482e45F1F44dE1745F52C74426C631bDD52(Binance Coin) in Staking Redemption',  # noqa: E501
        ), HistoryEvent(
            identifier=57,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686539468000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_BNB,
            amount=FVal('0.96455172'),
            location_label='CSV import',
            notes='Deposit in Staking Purchase',
        ), HistoryEvent(
            identifier=58,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686543089000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=Asset('eip155:1/erc20:0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'),
            amount=FVal('602.5193197'),
            location_label='CSV import',
            notes='Deposit in Simple Earn Locked Subscription',
        ), AssetMovement(
            identifier=59,
            group_identifier=dummy_event_id,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1686571601000),
            asset=A_BUSD,
            amount=FVal('479.6780028'),
        ), AssetMovement(
            identifier=60,
            group_identifier=dummy_event_id,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1686571762000),
            asset=A_EUR,
            amount=FVal('2435.34'),
        ), HistoryEvent(
            identifier=61,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686824951000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.RECEIVE,
            asset=A_BUSD,
            event_subtype=HistoryEventSubType.REWARD,
            amount=FVal('0.35628294'),
            location_label='CSV import',
            notes='Reward from Cash Voucher Distribution',
        ), HistoryEvent(
            identifier=62,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1686825000000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.RECEIVE,
            asset=A_BUSD,
            event_subtype=HistoryEventSubType.REWARD,
            amount=FVal('4.87068'),
            location_label='CSV import',
            notes='Reward from Mission Reward Distribution',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1690262284000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
            amount=FVal('2641.00000000'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=63,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1690262284000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('2641.26410000'),
            identifier=64,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1690570138000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_SOL,
            amount=FVal('1.07000000'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=65,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1690570138000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('26.82490000'),
            identifier=66,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1690570138000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.00008316'),
            identifier=67,
        ), HistoryEvent(
            identifier=68,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1694505602000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_USDT,
            amount=FVal('0.07779065'),
            location_label='CSV import',
            notes='0.07779065 USDT fee paid on binance USD-MFutures',
        ), HistoryEvent(
            identifier=69,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1694623421000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.PAYBACK_DEBT,
            asset=A_USDT,
            amount=FVal('0.05576000'),
            location_label='CSV import',
            notes='0.05576 USDT realized loss on binance USD-MFutures',
        ), HistoryEvent(
            identifier=70,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1694623421000),
            location=LOCATION_BINANCE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_USDT,
            amount=FVal('1.29642000'),
            location_label='CSV import',
            notes='1.29642 USDT realized profit on binance USD-MFutures',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1695981386000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDT,
            amount=FVal('28.46106000'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=71,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1695981386000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.01700000'),
            identifier=72,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1695981386000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.00009883'),
            identifier=73,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1704118880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('134.4719075'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=74,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1704118880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.03605'),
            identifier=75,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1704118880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00003605'),
            identifier=76,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1715864275000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_BTC,
            amount=FVal('0.14999997'),
            identifier=77,
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1715864275000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0x71Ab77b7dbB4fa7e017BC15090b2163221420282'),
            amount=FVal('2011.67800000'),
            identifier=78,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1715864275000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('eip155:1/erc20:0x71Ab77b7dbB4fa7e017BC15090b2163221420282'),
            amount=FVal('2.01167800'),
            identifier=79,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1726136106000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.54321'),
            identifier=80,
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1726136106000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('1234'),
            identifier=81,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1726136111000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.54321'),
            identifier=82,
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1726136111000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_USDT,
            amount=FVal('1234'),
            identifier=83,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('6.64663860'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=84,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=FVal('0.00007000'),
            identifier=85,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_BNB,
            amount=FVal('0.00001334'),
            identifier=86,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('5.03829000'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=87,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.00150000'),
            identifier=88,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('5.03209500'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=89,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1761762960000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('0.00150000'),
            identifier=90,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.03135060'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=91,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0xE41d2489571d322189246DaFA5ebDe1F4699F498'),
            amount=FVal('30.00000000'),
            identifier=92,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('eip155:1/erc20:0xE41d2489571d322189246DaFA5ebDe1F4699F498'),
            amount=FVal('0.03000000'),
            identifier=93,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.03135060'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=94,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0xE41d2489571d322189246DaFA5ebDe1F4699F498'),
            amount=FVal('30.00000000'),
            identifier=95,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1762799760000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=Asset('eip155:1/erc20:0xE41d2489571d322189246DaFA5ebDe1F4699F498'),
            amount=FVal('0.03000000'),
            identifier=96,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1763643255000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:1/erc20:0xE41d2489571d322189246DaFA5ebDe1F4699F498'),
            amount=FVal('25656.00000000'),
            notes='Imported from binance CSV file. Binance operation: Buy / Sell',
            identifier=97,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1763643255000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('35.45074574'),
            identifier=98,
        ), SwapEvent(
            group_identifier=dummy_event_id,
            timestamp=TimestampMS(1763643255000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.03545075'),
            identifier=99,
        ),
    ]

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('history_events_identifier', True),
            ]),
        )
    for actual, expected in zip(events, expected_events, strict=True):
        assert_is_equal_history_event(actual=actual, expected=expected)

    websocket_connection.wait_until_messages_num(num=1, timeout=10)
    assert websocket_connection.pop_message() == {
        'type': 'progress_updates',
        'data': {
            'subtype': 'csv_import_result',
            'source_name': 'Binance',
            'total': 230,
            'processed': 224,
            'messages': [
                {'msg': 'Failed to deserialize a timestamp from a null entry in binance', 'rows': [4], 'is_error': True},  # noqa: E501
                {'msg': 'Unknown asset "" provided.', 'rows': [5], 'is_error': True},
                {'msg': 'Could not process row in multi-line entry. Expected a valid combination of operations but got "Small assets exchange BNB, Small assets exchange BNB, Small assets exchange BNB" instead', 'rows': [31, 32, 33], 'is_error': True},  # noqa: E501
                {'msg': 'Could not process row in multi-line entry. Expected a valid combination of operations but got "ABC" instead', 'rows': [41], 'is_error': True},  # noqa: E501
                {'msg': 'Skipped duplicate history event: staking/reward of 0.00001605 MATIC at 2023/01/13 05:29:00', 'rows': [-1]},  # noqa: E501
            ],
        },
    }
    assert websocket_connection.messages_num() == 0


def assert_rotki_generic_trades_import_results(
        rotki: Rotkehlchen,
        websocket_connection: WebsocketReader,
        identifier_offset: int = 0,
) -> int:
    websocket_connection.wait_until_messages_num(num=1, timeout=10)
    assert websocket_connection.pop_message() == {
        'type': 'progress_updates',
        'data': {
            'subtype': 'csv_import_result',
            'source_name': 'Rotki generic trades',
            'total': 6,
            'processed': 6,
            'messages': [],
        },
    }
    assert websocket_connection.messages_num() == 0

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )

    trade1_id, trade2_id, trade3_id, trade4_id, trade5_id = '99a7a11471a153413b825040bf031e4eaaeff4e4300cb89d8dc5fa0490e594f8', '270f318e1b0afe84367bb23185c4dccb01f11eee59578f57c5aca17117bb1354', 'f40b711eb844420db11770f794142fd1afbbe5573c52b8aa42a5b554f6a8f1fc', '82e3fefb4ccafa0c418bbb26a0b7e6869bdae66fc74a1695220da2bb81e15704', '0aa12919c65abbf8dc3c5704fd6e0bd83da3e296e125559069548e2e5b467af0'  # noqa: E501
    trade4_second_fill_id = '56de26a8920b08b027f0e36a86839dc0f4d224f32ce500052309f0d8d73d6b56'  # identical trade in the same file  # noqa: E501
    expected_events = [SwapEvent(
        identifier=1,
        timestamp=TimestampMS(1659085200000),
        group_identifier=trade1_id,
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal('1875.64'),
        notes='Trade USDC for ETH',
    ), SwapEvent(
        identifier=2,
        timestamp=TimestampMS(1659085200000),
        group_identifier=trade1_id,
        location=LOCATION_BINANCE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=ONE,
    ), SwapEvent(
        identifier=3,
        timestamp=TimestampMS(1659171600000),
        group_identifier=trade2_id,
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_LTC,
        amount=FVal('392.8870'),
        notes='Trade LTC for BTC',
    ), SwapEvent(
        identifier=4,
        timestamp=TimestampMS(1659171600000),
        group_identifier=trade2_id,
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('4.3241'),
    ), SwapEvent(
        identifier=5,
        timestamp=TimestampMS(1659344400000),
        group_identifier=trade3_id,
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_UNI,
        amount=FVal('20.0000'),
        notes='Trade UNI for DAI',
    ), SwapEvent(
        identifier=6,
        timestamp=TimestampMS(1659344400000),
        group_identifier=trade3_id,
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_DAI,
        amount=FVal('880.0000'),
    ), SwapEvent(
        identifier=7,
        timestamp=TimestampMS(1659344400000),
        group_identifier=trade3_id,
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('0.1040'),
    ), SwapEvent(
        identifier=11,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_second_fill_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ADA,
        amount=FVal('4576.6400'),
        notes='Trade ADA for BCH',
    ), SwapEvent(
        identifier=12,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_second_fill_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BCH,
        amount=FVal('16.3444'),
    ), SwapEvent(
        identifier=13,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_second_fill_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('5.1345'),
    ), SwapEvent(
        identifier=8,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ADA,
        amount=FVal('4576.6400'),
        notes='Trade ADA for BCH',
    ), SwapEvent(
        identifier=9,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BCH,
        amount=FVal('16.3444'),
    ), SwapEvent(
        identifier=10,
        timestamp=TimestampMS(1659344900000),
        group_identifier=trade4_id,
        location=LOCATION_EXTERNAL,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('5.1345'),
    ), SwapEvent(
        identifier=14,
        timestamp=TimestampMS(1659345600000),
        group_identifier=trade5_id,
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal('4576.6400'),
        notes='Trade USDT for DAI',
    ), SwapEvent(
        identifier=15,
        timestamp=TimestampMS(1659345600000),
        group_identifier=trade5_id,
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_DAI,
        amount=ZERO,
    ), SwapEvent(
        identifier=16,
        timestamp=TimestampMS(1659345600000),
        group_identifier=trade5_id,
        location=LOCATION_BISQ,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('5.1345'),
    )]
    if identifier_offset:
        for event in expected_events:
            assert event.identifier is not None
            event.identifier += identifier_offset
    assert events == expected_events
    return max(event.identifier for event in events if event.identifier is not None)


def assert_rotki_generic_events_import_results(rotki: Rotkehlchen, websocket_connection: WebsocketReader):  # noqa: E501
    expected_history_events = [
        HistoryEvent(
            identifier=1,
            group_identifier=(dummy_event_id := '1xyz'),  # placeholder as this field is a hash of the row  # noqa: E501
            sequence_index=0,
            timestamp=TimestampMS(1658912400000),
            location=LOCATION_KUCOIN,
            asset=A_EUR,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            amount=FVal('1000.00'),
            notes='Deposit EUR to Kucoin',
        ), HistoryEvent(
            identifier=2,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1658998800000),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REMOVE_ASSET,
            amount=FVal('99.00'),
            notes='',
        ), HistoryEvent(
            identifier=3,
            group_identifier=dummy_event_id,
            sequence_index=1,
            timestamp=TimestampMS(1658998800000),
            location=LOCATION_BINANCE,
            asset=A_USDT,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('1.00'),
            notes='',
        ), HistoryEvent(
            identifier=4,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1659085200000),
            location=LOCATION_KRAKEN,
            asset=A_BNB,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REMOVE_ASSET,
            amount=FVal('1.01'),
            notes='',
        ), HistoryEvent(
            identifier=5,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1659340800000),
            location=LOCATION_EXTERNAL,
            asset=A_ETH,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            amount=FVal('0.0513'),
            notes='ETH Staking reward from QRS',
        ), HistoryEvent(
            identifier=6,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1659430800000),
            location=LOCATION_COINBASE,
            asset=A_BTC,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('0.0910'),
            notes='',
        ), HistoryEvent(
            identifier=7,
            group_identifier=dummy_event_id,
            sequence_index=0,
            timestamp=TimestampMS(1659513600000),
            location=LOCATION_EXTERNAL,
            asset=A_DAI,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('1000.00'),
            notes='',
        ),
    ]
    with rotki.data.db.conn.read_ctx() as cursor:
        history_db = DBHistoryEvents(rotki.data.db)
        history_events = history_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )
        warnings = consume_warnings(rotki.msg_aggregator)

    assert len(history_events) == 7
    assert len(expected_history_events) == 7
    assert len(warnings) == 0
    websocket_connection.wait_until_messages_num(num=1, timeout=10)
    assert websocket_connection.pop_message() == {
        'type': 'progress_updates',
        'data': {
            'subtype': 'csv_import_result',
            'source_name': 'Rotki generic events',
            'total': 7,
            'processed': 6,
            'messages': [
                {'msg': "Unsupported entry Invalid. Data: {'Type': 'Invalid', 'Location': 'bisq', 'Currency': 'BCH', 'Amount': '0.3456', 'Fee': '', 'Fee Currency': '', 'Description': '', 'Timestamp': '1659686400000'}", 'rows': [7], 'is_error': True},  # noqa: E501
            ],
        },
    }
    assert websocket_connection.messages_num() == 0
    for actual, expected in zip(history_events, expected_history_events, strict=True):
        assert_is_equal_history_event(actual=actual, expected=expected)


def assert_is_equal_history_event(
        actual: HistoryBaseEntry,
        expected: HistoryBaseEntry,
        compare_group_identifier: bool = False,
) -> None:
    """Compares two `HistoryEvent` objects omitting the DB-assigned `identifier` and,
    by default, the `group_identifier` as it is generated randomly upon import."""
    assert type(actual) is type(expected)
    actual_dict = actual.serialize()
    expected_dict = expected.serialize()
    assert actual_dict.pop('identifier') is not None
    expected_dict.pop('identifier')
    if not compare_group_identifier:
        actual_dict.pop('group_identifier')
        expected_dict.pop('group_identifier')
    assert actual_dict == expected_dict


def assert_bitcoin_tax_trades_import_results(
        rotki: Rotkehlchen,
        csv_file_name: Literal['bitcoin_tax_trades.csv', 'bitcoin_tax_spending.csv'],
):
    dummy_event_id = '1xyz'  # just a placeholder as comparison is done without this field
    expected_history_events: list[HistoryEvent | SwapEvent]
    if csv_file_name == 'bitcoin_tax_trades.csv':
        expected_history_events = [
            SwapEvent(
                identifier=1,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1528060575000),
                location=LOCATION_COINBASEPRO,
                asset=A_EUR,
                event_subtype=HistoryEventSubType.SPEND,
                amount=FVal('1008'),
            ),
            SwapEvent(
                identifier=2,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1528060575000),
                location=LOCATION_COINBASEPRO,
                asset=A_BCH,
                event_subtype=HistoryEventSubType.RECEIVE,
                amount=FVal('0.99735527'),
            ),
            SwapEvent(
                identifier=3,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1528060575000),
                location=LOCATION_COINBASEPRO,
                asset=A_EUR,
                event_subtype=HistoryEventSubType.FEE,
                amount=FVal('3.01495511'),
            ),
            SwapEvent(
                identifier=4,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1541771471000),
                location=LOCATION_EXTERNAL,
                asset=A_USDT,
                event_subtype=HistoryEventSubType.SPEND,
                amount=FVal('713.952'),
            ),
            SwapEvent(
                identifier=5,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1541771471000),
                location=LOCATION_EXTERNAL,
                asset=A_BTC,
                event_subtype=HistoryEventSubType.RECEIVE,
                amount=FVal('0.110778'),
            ),
            SwapEvent(
                identifier=6,
                group_identifier=dummy_event_id,
                timestamp=TimestampMS(1541771471000),
                location=LOCATION_EXTERNAL,
                asset=A_BTC,
                event_subtype=HistoryEventSubType.FEE,
                amount=FVal('0.000222'),
            ),
        ]
        with rotki.data.db.conn.read_ctx() as cursor:
            history_db = DBHistoryEvents(rotki.data.db)
            history_events = history_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),
                            )
        assert len(history_events) == 6
        assert len(expected_history_events) == 6
        for actual, expected in zip(history_events, expected_history_events, strict=True):
            assert_is_equal_history_event(actual=actual, expected=expected)

    elif csv_file_name == 'bitcoin_tax_spending.csv':
        # the spending csv file is imported after the trades csv file
        expected_history_events = [
            HistoryEvent(
                identifier=7,  # last event identifier of trades import + 1
                group_identifier=dummy_event_id,
                sequence_index=0,
                timestamp=TimestampMS(1543701600000),
                location=LOCATION_EXTERNAL,
                asset=A_BTC,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                amount=FVal('0.05'),
                notes='',
            ),
        ]
        with rotki.data.db.conn.read_ctx() as cursor:
            history_db = DBHistoryEvents(rotki.data.db)
            history_events = history_db.get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(),

            )

        assert len(history_events) == 7  # events from trades import + 1
        assert len(expected_history_events) == 1
        trade_max_id = max(
            event.identifier for event in history_events[:6] if event.identifier is not None
        )
        spending_events = history_events[6:]  # only check the last event
        assert spending_events[0].identifier is not None
        assert spending_events[0].identifier > trade_max_id
        for actual, expected in zip(spending_events, expected_history_events, strict=True):
            assert_is_equal_history_event(actual=actual, expected=expected)

    else:
        raise AssertionError(f'Unexpected csv file name {csv_file_name}')


def assert_bitstamp_trades_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from bitstamp"""
    with rotki.data.db.conn.read_ctx() as cursor:
        history_db = DBHistoryEvents(rotki.data.db)
        history_events = history_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    assert len(history_events) == 5

    expected_history_events = [
        AssetMovement(
            identifier=1,
            group_identifier='1xyz',  # just a placeholder as comparison is done without this field
            timestamp=TimestampMS(1643328780000),
            location=LOCATION_BITSTAMP,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('2.00000000'),
        ),
        SwapEvent(
            identifier=2,
            group_identifier='1xyz',  # just a placeholder as comparison is done without this field
            timestamp=TimestampMS(1643329860000),
            location=LOCATION_BITSTAMP,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('1.00000000'),
        ),
        SwapEvent(
            identifier=3,
            group_identifier='1xyz',  # just a placeholder as comparison is done without this field
            timestamp=TimestampMS(1643329860000),
            location=LOCATION_BITSTAMP,
            asset=A_EUR,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('2214.0100000000'),
        ),
        SwapEvent(
            identifier=4,
            group_identifier='1xyz',  # just a placeholder as comparison is done without this field
            timestamp=TimestampMS(1643329860000),
            location=LOCATION_BITSTAMP,
            asset=A_EUR,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('10.87005'),
        ),
        AssetMovement(
            identifier=5,
            group_identifier='1xyz',  # just a placeholder as comparison is done without this field
            timestamp=TimestampMS(1643542800000),
            location=LOCATION_BITSTAMP,
            asset=A_EUR,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('2211.01'),
        ),
    ]

    for actual, expected in zip(history_events, expected_history_events, strict=True):
        assert_is_equal_history_event(actual=actual, expected=expected)


def assert_bittrex_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from bittrex"""
    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
                    )

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    assert events == [AssetMovement(
        identifier=5,
        group_identifier='28c432c0faec444c6c0b3c6da30171260273a05a2f684f67fa5e3184500ee83a',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1451576024000),
        asset=A_ETH,
        amount=ONE,
        extra_data={'transaction_id': '0x'},
    ), AssetMovement(
        identifier=4,
        group_identifier='aac9b816a80599e72bd3e68adb9ce6165adddfcecd54ec682defbc57eb1cfe15',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1483273298000),
        asset=A_BTC,
        amount=FVal('0.001'),
        extra_data={
            'address': '3m',
            'transaction_id': 'a5577',
        },
    ), AssetMovement(
        identifier=3,
        group_identifier='3fea1671268ba41b048e6a82cc8c2e06ec296a25992b25f887d349e73c140a7a',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1495373867000),
        asset=A_BTC,
        amount=ONE,
        extra_data={
            'address': '3bamsmdamsd',
            'transaction_id': 'aaaa',
        },
    ), SwapEvent(
        identifier=10,
        group_identifier='620b844bcf05f009434ccfda55a2f4da704b6dd2cf059f45b16e3f5e79827cec',
        timestamp=TimestampMS(1502659923000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        asset=Asset('eip155:1/erc20:0x08711D3B02C8758F2FB3ab4e80228418a7F8e39c'),
        amount=FVal('857.78221905'),
        notes='Sold 857.78221905 EDGELESS for 0.15486188 BTC',
    ), SwapEvent(
        identifier=11,
        group_identifier='620b844bcf05f009434ccfda55a2f4da704b6dd2cf059f45b16e3f5e79827cec',
        timestamp=TimestampMS(1502659923000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.1552414260036690'),
    ), SwapEvent(
        identifier=12,
        group_identifier='620b844bcf05f009434ccfda55a2f4da704b6dd2cf059f45b16e3f5e79827cec',
        timestamp=TimestampMS(1502659923000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00038812'),
    ), SwapEvent(
        identifier=7,
        group_identifier='a7a3ab217975bde5c78e497e94ef1acbf4fd40959d56a94cd69c61e8b8bf9bd8',
        timestamp=TimestampMS(1512302656000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.2493676871638700'),
        notes='Bought 731.28354007 SWT for 0.24999841 BTC',
    ), SwapEvent(
        identifier=8,
        group_identifier='a7a3ab217975bde5c78e497e94ef1acbf4fd40959d56a94cd69c61e8b8bf9bd8',
        timestamp=TimestampMS(1512302656000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=Asset('eip155:1/erc20:0xB9e7F8568e08d5659f5D29C4997173d84CdF2607'),
        amount=FVal('731.28354007'),
    ), SwapEvent(
        identifier=9,
        group_identifier='a7a3ab217975bde5c78e497e94ef1acbf4fd40959d56a94cd69c61e8b8bf9bd8',
        timestamp=TimestampMS(1512302656000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00062343'),
    ), SwapEvent(
        identifier=13,
        group_identifier='130cfe32e8d0afa2baa5be124d912fd1fe4d990303ce517337692d49c99eda21',
        timestamp=TimestampMS(1546269766000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal('0.10'),
    ), SwapEvent(
        identifier=14,
        group_identifier='130cfe32e8d0afa2baa5be124d912fd1fe4d990303ce517337692d49c99eda21',
        timestamp=TimestampMS(1546269766000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.01'),
    ), SwapEvent(
        identifier=15,
        group_identifier='8ad88468123c6e521de38b9a1b687e8ff960be715a3f7ceb82c8813673d130c0',
        timestamp=TimestampMS(1546269967000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=ONE,
    ), SwapEvent(
        identifier=16,
        group_identifier='8ad88468123c6e521de38b9a1b687e8ff960be715a3f7ceb82c8813673d130c0',
        timestamp=TimestampMS(1546269967000),
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=ONE,
    ), AssetMovement(
        identifier=2,
        group_identifier='538f61a7ca39a7dc1805121b14fcb5e0ba389f952bad6b3f4b52854d94dd4f70',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1632868521000),
        asset=Asset('BCHA'),
        amount=FVal('0.00000001'),
        extra_data={'transaction_id': '1A313456CCEA5AF45B334881513CF472'},
    ), AssetMovement(
        identifier=1,
        group_identifier='082a31a46ebe3e9f89e49c5b24a52c8069c4f42a9a5a1ec1cb34ae21779cd91d',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1678175503000),
        asset=A_ETH,
        amount=FVal('0.20084931'),
        extra_data={
            'address': '0x95222290DD7278Aa3Ddd389Cc1E1d165CC4BAfe5',
            'transaction_id': '0xecac30357b613f6bcb5bc148fdd1d608bd94021e95a59233003948fde0c7c4d9',
        },
    ), AssetMovement(
        identifier=6,
        group_identifier='0cedd8004a902913273c81448450dba57001176234745e4b43e142760cebe561',
        location=LOCATION_BITTREX,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1698881807000),
        asset=A_BTC,
        amount=ONE,
        extra_data={'transaction_id': 'Aaaa'},
    )]


def assert_kucoin_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from kucoin"""
    with rotki.data.db.conn.read_ctx() as cursor:
        swap_events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KUCOIN),
                    )
    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    expected_swap_events = [SwapEvent(
        identifier=7,
        group_identifier='KUe59e969261df8f5c3224aed041c4e827d9afe527091d4152ff1f3c2232882d58',
        timestamp=TimestampMS(1557570437000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.0015240225'),
    ), SwapEvent(
        identifier=8,
        group_identifier='KUe59e969261df8f5c3224aed041c4e827d9afe527091d4152ff1f3c2232882d58',
        timestamp=TimestampMS(1557570437000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_KCS,
        amount=FVal('10.01'),
    ), SwapEvent(
        identifier=9,
        group_identifier='KUe59e969261df8f5c3224aed041c4e827d9afe527091d4152ff1f3c2232882d58',
        timestamp=TimestampMS(1557570437000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00000152'),
    ), SwapEvent(
        identifier=10,
        group_identifier='KU0ff9a604ad6bf438284ab3632b25e8bd1670e6bb7a8012694910ccd0a429435a',
        timestamp=TimestampMS(1557570438000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_KCS,
        amount=FVal('10.02'),
    ), SwapEvent(
        identifier=11,
        group_identifier='KU0ff9a604ad6bf438284ab3632b25e8bd1670e6bb7a8012694910ccd0a429435a',
        timestamp=TimestampMS(1557570438000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_BTC,
        amount=FVal('0.0015256452'),
    ), SwapEvent(
        identifier=12,
        group_identifier='KU0ff9a604ad6bf438284ab3632b25e8bd1670e6bb7a8012694910ccd0a429435a',
        timestamp=TimestampMS(1557570438000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.00000153'),
    ), SwapEvent(
        identifier=1,
        group_identifier='KUc3acf7ffda6afa76573425419ab9ce4973aaa94c297da04bd9923dac9ef507fa',
        timestamp=TimestampMS(1651149360000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_XTZ,
        amount=FVal('36.4479'),
    ), SwapEvent(
        identifier=2,
        group_identifier='KUc3acf7ffda6afa76573425419ab9ce4973aaa94c297da04bd9923dac9ef507fa',
        timestamp=TimestampMS(1651149360000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDT,
        amount=FVal('3.73590975'),
    ), SwapEvent(
        identifier=3,
        group_identifier='KUc3acf7ffda6afa76573425419ab9ce4973aaa94c297da04bd9923dac9ef507fa',
        timestamp=TimestampMS(1651149360000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USDT,
        amount=FVal('0.00373590975'),
    ), SwapEvent(
        identifier=4,
        group_identifier='KU7d8ea180dd203a993685f4fe1699642b992ae5865616c4cc00c0c5702c211584',
        timestamp=TimestampMS(1651160767000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal('280.8559209946952'),
    ), SwapEvent(
        identifier=5,
        group_identifier='KU7d8ea180dd203a993685f4fe1699642b992ae5865616c4cc00c0c5702c211584',
        timestamp=TimestampMS(1651160767000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_XRP,
        amount=FVal('432.59183198'),
    ), SwapEvent(
        identifier=6,
        group_identifier='KU7d8ea180dd203a993685f4fe1699642b992ae5865616c4cc00c0c5702c211584',
        timestamp=TimestampMS(1651160767000),
        location=LOCATION_KUCOIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USDT,
        amount=FVal('0.2808559209946952'),
    )]
    assert swap_events == expected_swap_events


def assert_blockpit_import_results(rotki: Rotkehlchen):
    """A utility function to help assert on correctness of importing data from blockpit"""
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        history_events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(order_by_rules=[
                ('timestamp', True),
                ('sequence_index', True),
                ('history_events_identifier', True),
            ]),
        )

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == len(warnings) == 0

    expected_history_events = [
        HistoryEvent(
            identifier=1,
            group_identifier='',
            sequence_index=0,
            timestamp=TimestampMS(1673035680000),
            location=LOCATION_EXTERNAL,
            asset=A_ETH_MATIC,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.001537148341223424'),
            notes='Fee of 0.001537148341223424 MATIC in external',
        ), HistoryEvent(
            identifier=2,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1673035680000),
            location=LOCATION_EXTERNAL,
            asset=Asset('META'),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('10'),
            notes='Spend 10 META in external',
        ), HistoryEvent(
            identifier=3,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1673139600000),
            location=LOCATION_BINANCE,
            asset=A_EUR,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('0.01061899'),
            notes='Receive 0.01061899 EUR in binance',
        ), SwapEvent(
            identifier=4,
            group_identifier='BPT558f00b5b6297cc7b2036b266f6c0a7d60c21fd4659bb66f30d62493f02ea4d9',
            timestamp=TimestampMS(1673181840000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('168.69217'),
            notes='spot',
        ), SwapEvent(
            identifier=5,
            group_identifier='BPT558f00b5b6297cc7b2036b266f6c0a7d60c21fd4659bb66f30d62493f02ea4d9',
            timestamp=TimestampMS(1673181840000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH_MATIC,
            amount=FVal('223.7'),
        ), SwapEvent(
            identifier=6,
            group_identifier='BPT558f00b5b6297cc7b2036b266f6c0a7d60c21fd4659bb66f30d62493f02ea4d9',
            timestamp=TimestampMS(1673181840000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH_MATIC,
            amount=FVal('0.2237'),
        ), SwapEvent(
            identifier=7,
            group_identifier='BPT0b5b344d00eaa6b7b4aebbc15684e1b997daeb8bf685532f6b427ed4fa55e0e6',
            timestamp=TimestampMS(1673192880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH_MATIC,
            amount=FVal('140.5'),
            notes='spot',
        ), SwapEvent(
            identifier=8,
            group_identifier='BPT0b5b344d00eaa6b7b4aebbc15684e1b997daeb8bf685532f6b427ed4fa55e0e6',
            timestamp=TimestampMS(1673192880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_EUR,
            amount=FVal('106.1899'),
        ), SwapEvent(
            identifier=9,
            group_identifier='BPT0b5b344d00eaa6b7b4aebbc15684e1b997daeb8bf685532f6b427ed4fa55e0e6',
            timestamp=TimestampMS(1673192880000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_EUR,
            amount=FVal('0.1061899'),
        ), AssetMovement(
            identifier=10,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1673194740000),
            asset=A_BNB,
            amount=FVal('0.0095'),
        ), AssetMovement(
            identifier=12,
            location=LOCATION_EXTERNAL,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1673194740000),
            asset=A_BNB,
            amount=FVal('0.0095'),
        ), AssetMovement(
            identifier=11,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            timestamp=TimestampMS(1673194740000),
            asset=A_BNB,
            amount=FVal('0.0005'),
        ), HistoryEvent(
            identifier=13,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1673194800000),
            location=LOCATION_EXTERNAL,
            asset=A_BNB,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00024391'),
            notes='Fee of 0.00024391 BNB in external',
        ), AssetMovement(
            identifier=14,
            location=LOCATION_EXTERNAL,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1673194920000),
            asset=A_BNB,
            amount=FVal('0.00915109'),
        ), AssetMovement(
            identifier=16,
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1673194920000),
            asset=A_BNB,
            amount=FVal('0.00915109'),
        ), AssetMovement(
            identifier=15,
            location=LOCATION_EXTERNAL,
            event_subtype=HistoryEventSubType.FEE,
            timestamp=TimestampMS(1673194920000),
            asset=A_BNB,
            amount=FVal('0.000105'),
        ), SwapEvent(
            identifier=17,
            group_identifier='BPT73ea29fba318fcf8b32f1fd3e964528c4db0554060691063f4ddd61cb8550ce7',
            timestamp=TimestampMS(1673195040000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('0.24209916'),
            asset=A_USDT,
        ), SwapEvent(
            identifier=18,
            group_identifier='BPT73ea29fba318fcf8b32f1fd3e964528c4db0554060691063f4ddd61cb8550ce7',
            timestamp=TimestampMS(1673195040000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('0.00092036'),
            asset=A_BNB,
        ), SwapEvent(
            identifier=19,
            group_identifier='BPT73ea29fba318fcf8b32f1fd3e964528c4db0554060691063f4ddd61cb8550ce7',
            timestamp=TimestampMS(1673195040000),
            location=LOCATION_BINANCE,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.0000184'),
            asset=A_BNB,
        ), AssetMovement(
            identifier=20,
            location=LOCATION_EXTERNAL,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1673204160000),
            asset=A_EUR,
            amount=FVal('150'),
        ), AssetMovement(
            identifier=21,
            location=LOCATION_BITPANDA,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1674759960000),
            asset=A_EUR,
            amount=FVal('1000'),
        ), AssetMovement(
            identifier=22,
            location=LOCATION_BITPANDA,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1674760200000),
            asset=A_EUR,
            amount=FVal('1000'),
        ), HistoryEvent(
            identifier=23,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1675532220000),
            location=LOCATION_KRAKEN,
            asset=A_EUR,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('0.0181'),
            notes='Spend 0.0181 EUR in kraken',
        ), HistoryEvent(
            identifier=24,
            group_identifier='',
            sequence_index=0,
            timestamp=TimestampMS(1675532700000),
            location=LOCATION_KRAKEN,
            asset=A_EUR,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.0021'),
            notes='Fee of 0.0021 EUR in kraken',
        ), HistoryEvent(
            identifier=25,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1675532700000),
            location=LOCATION_KRAKEN,
            asset=A_EUR,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('0.0025'),
            notes='Receive 0.0025 EUR in kraken',
        ), HistoryEvent(
            identifier=26,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1675913100000),
            location=LOCATION_KRAKEN,
            asset=A_ETH_MATIC,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            amount=FVal('0.1932938'),
            notes='Staking reward of 0.1932938 MATIC in kraken',
        ), HistoryEvent(
            identifier=27,
            group_identifier='',
            sequence_index=1,
            timestamp=TimestampMS(1675954800000),
            location=LOCATION_KRAKEN,
            asset=A_EUR,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            amount=FVal('0.06'),
            notes='Receive 0.06 EUR in kraken',
        ),
    ]
    for actual, expected in zip(history_events, expected_history_events, strict=True):
        assert_is_equal_history_event(actual=actual, expected=expected)


def assert_coinbasepro_import_results(rotki: Rotkehlchen) -> None:
    """A utility function to help assert on correctness of importing data from GDAX/Coinbase Pro"""
    with rotki.data.db.conn.read_ctx() as cursor:
        history_events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    warnings = consume_warnings(rotki.msg_aggregator)
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0
    assert len(history_events) == 21

    gid = '1xyz'  # placeholder; comparison is done without group_identifier
    # Events are ordered by (timestamp ASC, group_identifier ASC, sequence_index ASC)
    expected_history_events: list[HistoryBaseEntry] = [
        # deposit 2.5 BTC
        AssetMovement(
            identifier=1,
            group_identifier=gid,
            timestamp=TimestampMS(1521110551000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('2.5'),
        ),
        # Trade 10201: buy 52.3 ETH for 1.14732 BTC, fee 0.00344196 BTC
        SwapEvent(
            identifier=7,
            group_identifier=gid,
            timestamp=TimestampMS(1521111312000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('1.14732'),
        ),
        SwapEvent(
            identifier=8,
            group_identifier=gid,
            timestamp=TimestampMS(1521111312000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('52.3'),
        ),
        SwapEvent(
            identifier=9,
            group_identifier=gid,
            timestamp=TimestampMS(1521111312000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00344196'),
        ),
        # deposit 3 BTC
        AssetMovement(
            identifier=2,
            group_identifier=gid,
            timestamp=TimestampMS(1526825317000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('3'),
        ),
        # Trade 20502: buy 155.741 ETH for 2.81205 BTC, fee 0.00843615 BTC
        SwapEvent(
            identifier=10,
            group_identifier=gid,
            timestamp=TimestampMS(1526825564000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('2.81205'),
        ),
        SwapEvent(
            identifier=11,
            group_identifier=gid,
            timestamp=TimestampMS(1526825564000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('155.741'),
        ),
        SwapEvent(
            identifier=12,
            group_identifier=gid,
            timestamp=TimestampMS(1526825564000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00843615'),
        ),
        # withdrawal 208.041 ETH
        AssetMovement(
            identifier=3,
            group_identifier=gid,
            timestamp=TimestampMS(1533925995000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('208.041'),
        ),
        # deposit 0.25 BTC
        AssetMovement(
            identifier=4,
            group_identifier=gid,
            timestamp=TimestampMS(1560331064000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('0.25'),
        ),
        # deposit 5 BTC
        AssetMovement(
            identifier=5,
            group_identifier=gid,
            timestamp=TimestampMS(1560426128000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('5'),
        ),
        # withdrawal 1.5 BTC
        AssetMovement(
            identifier=6,
            group_identifier=gid,
            timestamp=TimestampMS(1561994913000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('1.5'),
        ),
        # Trades 305441-305443 all at same timestamp, ordered by (group_identifier, sequence_index)
        SwapEvent(
            identifier=13,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('0.000531'),
        ),
        SwapEvent(
            identifier=14,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('0.015'),
        ),
        SwapEvent(
            identifier=15,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00000159'),
        ),
        SwapEvent(
            identifier=16,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('0.000885'),
        ),
        SwapEvent(
            identifier=17,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('0.025'),
        ),
        SwapEvent(
            identifier=18,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00000266'),
        ),
        SwapEvent(
            identifier=19,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.SPEND,
            amount=FVal('0.653286'),
        ),
        SwapEvent(
            identifier=20,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_ETH,
            event_subtype=HistoryEventSubType.RECEIVE,
            amount=FVal('18.46'),
        ),
        SwapEvent(
            identifier=21,
            group_identifier=gid,
            timestamp=TimestampMS(1562019258000),
            location=LOCATION_COINBASEPRO,
            asset=A_BTC,
            event_subtype=HistoryEventSubType.FEE,
            amount=FVal('0.00195986'),
        ),
    ]

    # Trades 305441-305443 share a timestamp and get random CBP_<uuid> group_identifiers.
    # Verify each trade's 3 events (spend, receive, fee) are returned contiguously, then
    # normalize order by (timestamp, identifier) for deterministic comparison.
    for start in (12, 15, 18):
        assert len({e.group_identifier for e in history_events[start:start + 3]}) == 1
    history_events.sort(key=lambda e: (e.timestamp, e.identifier or 0))

    for actual, expected in zip(history_events, expected_history_events, strict=True):
        assert_is_equal_history_event(actual=actual, expected=expected)


def assert_krak_import_results(rotki: Rotkehlchen) -> None:
    """Check the Krak import through the API. The events themselves are checked in
    test_krak_import.py, so this only checks that the import reached the DB."""
    with rotki.data.db.conn.read_ctx() as cursor:
        history_events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    assert len(consume_errors(rotki.msg_aggregator)) == 0
    assert len(consume_warnings(rotki.msg_aggregator)) == 0
    assert len(history_events) == 14  # the 5 pending rows of the sample are skipped
    assert {x.location for x in history_events} == {LOCATION_KRAK}
