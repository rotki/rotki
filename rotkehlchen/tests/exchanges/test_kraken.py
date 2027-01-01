import base64
import binascii
import json
import time
import warnings as test_warnings
from collections import defaultdict
from contextlib import ExitStack
from http import HTTPStatus
from http.client import RemoteDisconnected
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import _patch, call, patch
from uuid import uuid4

import pytest
import requests
from urllib3.exceptions import ProtocolError

from rotkehlchen.accounting.structures.balance import Balance
from rotkehlchen.api.v1.types import IncludeExcludeFilterData
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset, CustomAsset
from rotkehlchen.assets.converters import asset_from_kraken
from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.connections.types import connection_range_name
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_BCH,
    A_BTC,
    A_DOT,
    A_ETH,
    A_ETH2,
    A_GRT,
    A_KFEE,
    A_KSM,
    A_USD,
    A_USDC,
    A_USDT,
)
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.constants.resolver import strethaddress_to_identifier
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.exchange import ExchangeQueryBalances
from rotkehlchen.exchanges.kraken import Kraken, KrakenApiMethod
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import create_asset_movement_with_fee
from rotkehlchen.history.events.structures.base import (
    HistoryBaseEntryType,
    HistoryEvent,
    get_event_direction,
)
from rotkehlchen.history.events.structures.swap import SwapEvent, create_swap_events
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.events.utils import create_group_identifier_from_unique_id
from rotkehlchen.locations.constants import (
    LOCATION_KRAKEN,
)
from rotkehlchen.serialization.deserialize import deserialize_timestamp_from_floatstr
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.constants import (
    A_ADA,
    A_DAO,
    A_EUR,
    A_GBP,
    A_LTC,
    A_XRP,
    TEST_PREMIUM_HISTORY_EVENTS_LIMIT,
)
from rotkehlchen.tests.utils.exchanges import (
    get_exchange_asset_symbols,
    try_get_first_exchange,
)
from rotkehlchen.tests.utils.history import prices
from rotkehlchen.tests.utils.kraken import (
    KRAKEN_DELISTED,
    KRAKEN_FUTURES_ACCOUNT_LOG_RESPONSE,
    MockKraken,
)
from rotkehlchen.tests.utils.messages import consume_errors, consume_warnings
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import ApiKey, ApiSecret, AssetAmount, Timestamp, TimestampMS
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


def _check_trade_history_events_order(db, expected):
    """Check that the history events for the trades have the expected order"""
    dbevents = DBHistoryEvents(db)
    with db.conn.read_ctx() as cursor:
        events = dbevents.get_history_events(cursor, HistoryEventFilterQuery.make(), True)
        assert len(events) == len(expected)
        for event in events:
            assert event.sequence_index == expected[event.sequence_index][0]
            assert event.event_type == expected[event.sequence_index][1]
            assert event.event_subtype == expected[event.sequence_index][2]


def _get_events_balance_delta(events: list[HistoryEvent]) -> FVal:
    """Return the location balance change represented by history events."""
    balance_delta = ZERO
    for event in events:
        direction = get_event_direction(
            event_type=event.event_type,
            event_subtype=event.event_subtype,
            location=event.location,
            for_balance_tracking=True,
        )
        assert direction in {EventDirection.IN, EventDirection.OUT}
        balance_delta += event.amount if direction == EventDirection.IN else -event.amount

    return balance_delta


def _patch_ledger(kraken: MockKraken, ledger_data: str) -> _patch:
    kraken.random_trade_data = False
    kraken.random_ledgers_data = False
    kraken.cache_ttl_secs = 0
    return patch(
        target='rotkehlchen.tests.utils.kraken.KRAKEN_GENERAL_LEDGER_RESPONSE',
        new=ledger_data,
    )


def _make_futures_account_log_entry(**overrides: Any) -> dict[str, Any]:
    """Create a complete account-log row while keeping Futures regressions readable."""
    entry: dict[str, Any] = {
        'asset': 'usd',
        'booking_uid': 'booking-1',
        'collateral': None,
        'contract': None,
        'conversion_spread_percentage': None,
        'date': '2026-08-24T15:16:10.614Z',
        'execution': None,
        'fee': None,
        'funding_rate': None,
        'id': 1,
        'info': 'conversion',
        'liquidation_fee': None,
        'margin_account': 'flex',
        'mark_price': None,
        'new_average_entry_price': None,
        'new_balance': 0,
        'old_average_entry_price': None,
        'old_balance': 0,
        'position_uid': None,
        'realized_funding': None,
        'realized_pnl': None,
        'trade_price': None,
    }
    entry.update(overrides)
    return entry


def test_name():
    exchange = Kraken('kraken1', 'a', b'YQ==', object(), object())  # b'YQ==' is base64 for 'a'
    assert exchange.location == LOCATION_KRAKEN
    assert exchange.name == 'kraken1'


@pytest.mark.parametrize('total', [50, 101])
def test_kraken_ledger_pagination(kraken: Kraken, total: int) -> None:
    """Follow Kraken's cursors even when a trade spans two pages. A full page
    without a next cursor also completes the range.
    """
    reward = {'type': 'staking', 'asset': 'XETH', 'amount': '1', 'fee': '0'}
    trade = {'refid': 'trade', 'time': 100, 'type': 'trade', 'fee': '0'}
    entries = [
        dict(reward, refid=str(i), time=1000 - i) for i in range(total - 2)
    ] + [
        dict(trade, asset='XETH', amount='-1'),
        dict(trade, asset='ZEUR', amount='100'),
    ]
    params = {'start': 0, 'end': 2000, 'with_cursor': 'true'}
    pages, calls = [], [call('Ledgers', params)]
    for offset in range(0, total, 50):
        page: dict[str, object] = {
            'ledger': {f'L{i}': entries[i] for i in range(offset, min(offset + 50, total))},
            'count': None,
        }
        if offset + 50 < total:
            page['cursor'] = {'next': (token := f'page-{offset + 50}')}
            calls.append(call('Ledgers', dict(params, cursor=token)))
        pages.append(page)

    with (
        patch('rotkehlchen.exchanges.kraken.ts_now', return_value=2000),
        patch.object(kraken, 'api_query', side_effect=pages) as query,
    ):
        kraken.query_history_events()
        kraken.query_history_events()  # A completed range must not be fetched again.

    assert query.call_args_list == calls
    with kraken.db.conn.read_ctx() as cursor:
        assert kraken.db.get_used_query_range(
            cursor, connection_range_name(kraken.connection_identifier, 'history_events'),
        ) == (0, 2000)
        events = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )
    assert len(events) == total
    assert [(event.asset, event.amount) for event in events if isinstance(event, SwapEvent)] == [
        (A_ETH, ONE), (A_EUR, FVal(100)),
    ]


@pytest.mark.parametrize('bad_cursor', [{'next': 'repeat'}, {'next': 1}, 'invalid'])
def test_kraken_invalid_ledger_cursor(kraken: Kraken, bad_cursor: object) -> None:
    """A stalled or malformed cursor must not mark an incomplete range as synced."""
    with patch.object(kraken, 'api_query', side_effect=[
        {'ledger': {'L1': {'refid': '1', 'time': 2}}, 'cursor': {'next': 'repeat'}},
        {'ledger': {'L2': {'refid': '2', 'time': 1}}, 'cursor': bad_cursor},
    ]):
        entries, failed = kraken._query_ledgers(start_ts=Timestamp(0), end_ts=Timestamp(1))

    assert failed is True
    assert entries == [{'refid': '1', 'time': 2}]


def test_partial_history_query_saves_events_without_advancing_range(kraken: Kraken) -> None:
    event = HistoryEvent(
        group_identifier='partial-kraken-query',
        sequence_index=0,
        timestamp=TimestampMS(1000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ONE,
        location_label=kraken.name,
        notes='Saved from an incomplete Kraken ledger query',
    )
    with (
        patch.object(kraken, 'api_query', side_effect=[
            {'ledger': {'L1': {'refid': 'a', 'time': 100}}, 'cursor': {'next': 'page-2'}},
            RemoteError('Failed to fetch the second page', cause=FailureCause.NETWORK),
        ]),
        patch.object(kraken, 'process_kraken_raw_events', return_value=([event], set())),
    ):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE group_identifier=?',
            (event.group_identifier,),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) FROM used_query_ranges WHERE name=?',
            (connection_range_name(kraken.connection_identifier, 'history_events'),),
        ).fetchone()[0] == 0


KRAKEN_LEDGER_PAGE_SIZE = 50


def _make_paged_ledger(total: int) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """Build `total` ledger entries newest first, as Kraken pages them, with the two legs
    of trade TRADE-1 on either side of the boundary of the last page.

    Returns the entries and the index of the trade's first (newer) leg.
    """
    trade_leg_index = (total - 1) // KRAKEN_LEDGER_PAGE_SIZE * KRAKEN_LEDGER_PAGE_SIZE - 1
    entries: list[tuple[str, dict[str, Any]]] = []
    for index in range(total):
        entry = {
            'aclass': 'currency',
            'fee': '0',
            'balance': '1',
            'time': str(1_700_000_000 - index * 60),
            'subtype': '',
        }
        if index == trade_leg_index:
            entry |= {
                'refid': 'TRADE-1',
                'type': 'trade',
                'asset': 'ZEUR',
                'amount': '100',
            }
        elif index == trade_leg_index + 1:
            entry |= {
                'refid': 'TRADE-1',
                'type': 'trade',
                'asset': 'XXBT',
                'amount': '-0.01',
                'time': str(1_700_000_000 - trade_leg_index * 60 - 0.0005),
            }
        else:
            entry |= {
                'refid': f'STAKE-{index}',
                'type': 'staking',
                'asset': 'XETH',
                'amount': '0.001',
            }
        entries.append((f'L{index}', entry))

    return entries, trade_leg_index


def _query_paged_ledger(
        kraken: MockKraken,
        entries: list[tuple[str, dict[str, Any]]],
        failing_offset: int | None = None,
) -> tuple[list[int], list[str]]:
    """Run a Kraken history query against `entries`, served the way Kraken pages Ledgers
    with cursors: pages of 50 entries, each but the last naming the cursor of the next.

    Returns the offset of each requested Ledgers page and every API method called.
    """
    offsets: list[int] = []
    methods: list[str] = []
    mock_api_query = kraken.api_query

    def api_query(method: KrakenApiMethod, req: dict | None = None) -> dict:
        methods.append(method)
        if method != 'Ledgers':
            return mock_api_query(method, req)

        assert req is not None
        offsets.append(offset := int(req.get('cursor', 'page-0').removeprefix('page-')))
        if offset == failing_offset:
            raise RemoteError('Kraken remote error', cause=FailureCause.NETWORK)

        page: dict[str, Any] = {
            'ledger': dict(entries[offset:offset + KRAKEN_LEDGER_PAGE_SIZE]),
            'count': None,
        }
        if offset + KRAKEN_LEDGER_PAGE_SIZE < len(entries):
            page['cursor'] = {'next': f'page-{offset + KRAKEN_LEDGER_PAGE_SIZE}'}
        return page

    with (
        patch('rotkehlchen.exchanges.kraken.ts_now', return_value=Timestamp(1_800_000_000)),
        patch.object(kraken, 'api_query', side_effect=api_query),
    ):
        kraken.query_history_events()

    return offsets, methods


def _query_ledger_losing_the_last_page(
        kraken: MockKraken,
        entries: list[tuple[str, dict[str, Any]]],
) -> None:
    """Run a Kraken history query the way it went before Kraken's count change was
    handled: the last page was never fetched and the rest was saved as a partial result."""
    lost = len(entries) % KRAKEN_LEDGER_PAGE_SIZE or KRAKEN_LEDGER_PAGE_SIZE
    with patch.object(
        kraken,
        '_query_ledgers',
        return_value=([entry for _, entry in entries[:-lost]], True),
    ):
        kraken.query_history_events()


def _get_kraken_swaps(kraken: MockKraken) -> list[tuple[int, HistoryEventSubType, Asset, FVal]]:
    """The identifier, subtype, asset and amount of each saved Kraken swap event"""
    with kraken.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )

    return [
        (event.identifier, event.event_subtype, event.asset, event.amount)  # type: ignore[misc]  # events read from the DB have an identifier
        for event in events if isinstance(event, SwapEvent)
    ]


@pytest.mark.parametrize('legs_in_same_millisecond', [False, True])
def test_swap_saved_with_a_zero_side_is_replaced_by_the_complete_trade(
        kraken: MockKraken,
        legs_in_same_millisecond: bool,
) -> None:
    """A query that lost the older leg of a trade saved a swap with a zero side. Once the
    whole trade is queried, that swap must give way to the complete one, whether it was
    saved under the same identifier (same leg timestamps) or under one of its own."""
    entries, trade_leg_index = _make_paged_ledger(103)
    received, spent = entries[trade_leg_index][1], entries[trade_leg_index + 1][1]
    if legs_in_same_millisecond:
        spent['time'] = received['time']

    _query_ledger_losing_the_last_page(kraken, entries)
    assert [swap[1:] for swap in _get_kraken_swaps(kraken)] == [
        (HistoryEventSubType.SPEND, A_USD, ZERO),
        (HistoryEventSubType.RECEIVE, A_EUR, FVal(received['amount'])),
    ]

    _query_paged_ledger(kraken, entries)
    assert [swap[1:] for swap in _get_kraken_swaps(kraken)] == [
        (HistoryEventSubType.SPEND, A_BTC, -FVal(spent['amount'])),
        (HistoryEventSubType.RECEIVE, A_EUR, FVal(received['amount'])),
    ]


def test_swap_saved_without_its_fee_is_replaced_by_the_complete_trade(kraken: MockKraken) -> None:
    """A query that lost only the older fee entry of a trade saved a swap that looks whole,
    under an identifier of its own. The complete trade must not be added next to it."""
    entries, trade_leg_index = _make_paged_ledger(103)
    received, spent = entries[trade_leg_index][1], entries[trade_leg_index + 1][1]
    fee = received | {'asset': 'KFEE', 'amount': '0.00', 'fee': '1.145'}
    trade_time = int(received['time'])
    received['time'], spent['time'], fee['time'] = (
        str(trade_time + offset) for offset in (0.0006, 0.0004, -0.5)
    )
    for index, entry in enumerate((received, spent, fee), start=trade_leg_index - 1):
        entries[index] = (f'L{index}', entry)  # the fee entry is the only one on the last page

    _query_ledger_losing_the_last_page(kraken, entries)
    swap_without_fee = [
        (HistoryEventSubType.SPEND, A_BTC, -FVal(spent['amount'])),
        (HistoryEventSubType.RECEIVE, A_EUR, FVal(received['amount'])),
    ]
    assert [swap[1:] for swap in _get_kraken_swaps(kraken)] == swap_without_fee

    _query_paged_ledger(kraken, entries)
    assert [swap[1:] for swap in _get_kraken_swaps(kraken)] == [
        *swap_without_fee,
        (HistoryEventSubType.FEE, A_KFEE, FVal('1.145')),
    ]


def test_failed_kraken_swap_replacement_keeps_previous_rows(kraken: MockKraken) -> None:
    """A failed insert must roll back deletion of the previous swap."""
    entries, _ = _make_paged_ledger(103)
    _query_ledger_losing_the_last_page(kraken, entries)
    assert len(previous := _get_kraken_swaps(kraken)) == 2

    with (
        patch.object(
            DBHistoryEvents, 'add_history_events',
            side_effect=DeserializationError('Cannot save replacement'),
        ),
        pytest.raises(DeserializationError, match='Cannot save replacement'),
    ):
        _query_paged_ledger(kraken, entries)
    assert _get_kraken_swaps(kraken) == previous
    _query_paged_ledger(kraken, entries)
    assert [row[2:] for row in _get_kraken_swaps(kraken)] == [
        (A_BTC, FVal('0.01')), (A_EUR, FVal(100)),
    ]


def test_kraken_swap_repair_only_on_save(kraken: MockKraken) -> None:
    """Fetching a replacement without saving it must leave the saved swap alone."""
    entries, _ = _make_paged_ledger(103)
    _query_ledger_losing_the_last_page(kraken, entries)
    assert len(previous := _get_kraken_swaps(kraken)) == 2
    with patch.object(kraken, '_query_ledgers', return_value=(
        [entry for _, entry in entries], False,
    )):
        events, _ = kraken.query_online_history_events(Timestamp(0), Timestamp(1_800_000_000))
    assert len([event for event in events if isinstance(event, SwapEvent)]) == 2
    assert _get_kraken_swaps(kraken) == previous


def test_kraken_does_not_replace_another_accounts_trade(kraken: MockKraken) -> None:
    """A matching ID does not authorize deleting rows from a different account."""
    entries, _ = _make_paged_ledger(103)
    _query_ledger_losing_the_last_page(kraken, entries)
    assert len(previous := _get_kraken_swaps(kraken)) == 2
    with kraken.db.user_write() as cursor:
        cursor.execute(
            "UPDATE history_events SET location_label='second' WHERE entry_type=?",
            (HistoryBaseEntryType.SWAP_EVENT.serialize_for_db(),),
        )

    _query_paged_ledger(kraken, entries)
    assert len(swaps := _get_kraken_swaps(kraken)) == 4
    assert all(swap in swaps for swap in previous)


@pytest.mark.parametrize('same_timestamp', [False, True])
def test_customized_incomplete_swap_is_kept(kraken: MockKraken, same_timestamp: bool) -> None:
    """Preserve user edits without importing a second copy of the same trade."""
    entries, index = _make_paged_ledger(103)
    if same_timestamp:
        entries[index + 1][1]['time'] = entries[index][1]['time']
    _query_ledger_losing_the_last_page(kraken, entries)
    incomplete_swap = _get_kraken_swaps(kraken)
    with kraken.db.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO history_events_mappings(parent_identifier, name, value) VALUES(?, ?, ?)',
            (
                incomplete_swap[0][0],
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.CUSTOMIZED.serialize_for_db(),
            ),
        )

    _query_paged_ledger(kraken, entries)
    assert _get_kraken_swaps(kraken) == incomplete_swap
    warnings = consume_warnings(kraken.msg_aggregator)
    assert any('customized' in warning and 'Kraken' in warning for warning in warnings)


def test_dust_trade_with_a_zero_side_is_not_deleted(kraken: MockKraken) -> None:
    """A trade whose other side rounds to zero has a single ledger entry and is a swap with
    a zero side for good. Querying it again must leave it alone, also when a complete trade
    is queried along with it."""
    entries, trade_leg_index = _make_paged_ledger(103)
    entries[trade_leg_index - 2][1].update(
        {'refid': 'DUST-1', 'type': 'trade', 'asset': 'ZEUR', 'amount': '0.0001'},
    )
    _query_paged_ledger(kraken, entries)
    assert len(swaps := _get_kraken_swaps(kraken)) == 4
    assert [swap[2:] for swap in swaps].count((A_USD, ZERO)) == 1

    with kraken.db.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM used_query_ranges')
    with patch.object(
        kraken.history_events_db,
        'delete_events_and_track',
        wraps=kraken.history_events_db.delete_events_and_track,
    ) as delete_events:
        _query_paged_ledger(kraken, entries)

    assert delete_events.call_count == 0
    assert _get_kraken_swaps(kraken) == swaps


def test_kraken_defers_adjustments_until_paging_completes(kraken: MockKraken) -> None:
    """Adjustment pairs can have different refids on opposite sides of a page boundary."""
    entries, _ = _make_paged_ledger(103)
    entries[49][1].update({'type': 'adjustment', 'asset': 'XETH', 'amount': '1'})
    entries[50][1].update({'type': 'adjustment', 'asset': 'XDAO', 'amount': '-2'})

    _query_paged_ledger(kraken, entries, failing_offset=100)
    _query_paged_ledger(kraken, entries)
    with kraken.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events WHERE type=?',
            (HistoryEventType.ADJUSTMENT.serialize(),),
        ).fetchone()[0] == 0
    assert len(_get_kraken_swaps(kraken)) == 4


def test_ledger_query_failure_drops_trades_split_by_the_failed_page(kraken: MockKraken) -> None:
    """A page that fails after the trade's newer leg was fetched must not produce a swap with
    a zero side. The entries of the last page fetched are dropped and no range is saved."""
    entries, trade_leg_index = _make_paged_ledger(103)
    assert trade_leg_index == 99  # the newer leg is on the page before the failing one
    offsets, methods = _query_paged_ledger(kraken, entries, failing_offset=100)

    assert offsets == [0, 50, 100]
    assert 'QueryTrades' not in methods
    with kraken.db.conn.read_ctx() as cursor:
        assert kraken.db.get_used_query_range(
            cursor,
            connection_range_name(kraken.connection_identifier, 'history_events'),
        ) is None
        events = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )

    assert not any(isinstance(event, SwapEvent) for event in events)
    # the first page is kept and the second, whose refids may continue on the failed page, not
    assert len(events) == KRAKEN_LEDGER_PAGE_SIZE
    assert all(event.event_type == HistoryEventType.STAKING for event in events)
    assert consume_errors(kraken.msg_aggregator) == []  # the next query may well succeed


@pytest.mark.parametrize(('bad_page', 'kept', 'reason'), [
    ({'ledger': [], 'count': None}, 0, 'a ledger page that rotki could not read'),
    ({'count': None}, 0, 'a ledger page that rotki could not read'),
    ({'ledger': {'L50': None}}, 0, 'a ledger page that rotki could not read'),
    ({'ledger': {'L50': {'refid': []}}}, 0, 'a ledger page that rotki could not read'),
    ({'ledger': {'L50': {'time': 100}}}, 0, 'a ledger page that rotki could not read'),
    ({'ledger': {'L50': {'refid': 'a'}}}, 0, 'a ledger page that rotki could not read'),
    (  # the cursor repeats the one that led to this page
        {'ledger': {'L50': {'refid': 'STAKE-50', 'time': 100}}, 'cursor': {'next': 'page-50'}},
        50,
        'a ledger cursor that rotki could not follow',
    ),
    (
        {'ledger': {'L50': {'refid': 'STAKE-50', 'time': 100}}, 'cursor': 'page-100'},
        50,
        'a ledger cursor that rotki could not follow',
    ),
])
def test_ledger_query_reports_paging_it_cannot_continue(
        kraken: Kraken,
        bad_page: dict[str, Any],
        kept: int,
        reason: str,
) -> None:
    """A page of an unknown shape or a cursor that can't be followed must stop the query as
    incomplete and tell the user why, since every later query would stop at it too. The
    last page fetched is dropped, as it may hold trades that continue past it."""
    entries, _ = _make_paged_ledger(50)
    with patch.object(kraken, 'api_query', side_effect=[
        {'ledger': dict(entries), 'count': None, 'cursor': {'next': 'page-50'}},
        bad_page,
    ]):
        result, with_errors = kraken._query_ledgers(
            start_ts=Timestamp(0),
            end_ts=Timestamp(1_800_000_000),
        )

    assert with_errors is True
    assert result == [entry for _, entry in entries[:kept]]
    assert len(errors := consume_errors(kraken.msg_aggregator)) == 1
    assert 'Failed to query all Kraken ledger entries' in errors[0]
    assert reason in errors[0]


def test_kraken_connection_reset_does_not_notify_user(kraken: Kraken) -> None:
    with patch.object(
        kraken,
        'api_query',
        side_effect=RemoteError(
            "Kraken API request failed due to ('Connection aborted.', "
            "ConnectionResetError(104, 'Connection reset by peer'))",
            cause=FailureCause.NETWORK,
        ),
    ):
        events, queried_until = kraken.query_online_history_events(
            start_ts=Timestamp(1),
            end_ts=Timestamp(2),
        )

    assert events == []
    assert queried_until == Timestamp(1)
    assert consume_errors(kraken.msg_aggregator) == []


@pytest.mark.asset_test
def test_coverage_of_kraken_balances():
    response = requests.get('https://api.kraken.com/0/public/Assets')
    got_assets = set(response.json()['result'].keys())
    expected_assets = get_exchange_asset_symbols(
        exchange=LOCATION_KRAKEN,
        query_suffix=';',  # exclude false-positives of delisted assets
    )

    # Special/staking assets and which assets they should map to
    special_assets = {
        'XTZ.S': Asset('XTZ'),
        'DOT.S': A_DOT,
        'ATOM.S': Asset('ATOM'),
        'EUR.M': A_EUR,
        'USD.M': A_USD,
        'XBT.M': A_BTC,
        'KSM.S': A_KSM,
        'ETH2.S': A_ETH2,
        'KAVA.S': Asset('KAVA'),
        'EUR.HOLD': A_EUR,
        'USD.HOLD': A_USD,
        'FLOW.S': Asset('FLOW'),
        'FLOWH.S': Asset('FLOW'),
        'FLOWH': Asset('FLOW'),
        'ADA.S': A_ADA,
        'SOL.S': Asset('SOL'),
        'KSM.P': A_KSM,  # kusama bonded for parachains
        'ALGO.S': Asset('ALGO'),
        'DOT.P': A_DOT,
        'MINA.S': Asset('MINA'),
        'TRX.S': strethaddress_to_identifier('0x50327c6c5a14DCaDE707ABad2E27eB517df87AB5'),
        'LUNA.S': strethaddress_to_identifier('0xd2877702675e6cEb975b4A1dFf9fb7BAF4C91ea9'),
        'SCRT.S': Asset('SCRT'),
        'MATIC.S': strethaddress_to_identifier('0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'),
        'GBP.HOLD': Asset('GBP'),
        'CHF.HOLD': Asset('CHF'),
        'CAD.HOLD': Asset('CAD'),
        'AUD.HOLD': Asset('AUD'),
        'AED.HOLD': Asset('AED'),
        'USDC.M': A_USDC,
        'GRT.S': A_GRT,
        'FLR.S': Asset('FLR'),
        'USDT.M': A_USDT,
        'DOT28.S': A_DOT,
        'GRT28.S': A_GRT,
        'SCRT21.S': Asset('SCRT'),
        'KAVA21.S': Asset('KAVA'),
        'ATOM21.S': Asset('ATOM'),
        'SOL03.S': Asset('SOL'),
        'FLOW14.S': Asset('FLOW'),
        'MATIC04.S': strethaddress_to_identifier('0x7D1AfA7B718fb893dB30A3aBc0Cfc608AaCfeBB0'),
        'KSM07.S': A_KSM,
    }
    missing_assets = {
        'ZARS',  # doesn't appear yet in the platform
        'ZMXN',  # not listed yet in the platform
    }

    for kraken_asset in got_assets:
        if kraken_asset in special_assets:
            assert asset_from_kraken(kraken_asset) == special_assets[kraken_asset]
        elif kraken_asset not in KRAKEN_DELISTED:
            try:
                asset_from_kraken(kraken_asset)
            except (DeserializationError, UnknownAsset):
                if kraken_asset not in missing_assets:
                    test_warnings.warn(UserWarning(
                        f'Found unknown primary asset {kraken_asset} in kraken. '
                        f'Support for it has to be added',
                    ))

    delisted = expected_assets - got_assets - set(KRAKEN_DELISTED)
    if delisted:
        test_warnings.warn(UserWarning(
            f'Detected newly delisted assets from Kraken: {delisted}. '
            f'Please update KRAKEN_DELISTED constant.',
        ))


def test_querying_balances(kraken):
    result, error_or_empty, _ = kraken.query_balances()
    assert error_or_empty == ''
    assert isinstance(result, dict)
    for asset, entry in result.items():
        assert isinstance(asset, Asset)
        assert isinstance(entry, Balance)


def test_querying_rate_limit_exhaustion(kraken, database):
    """Test that if kraken api rates limit us we don't get stuck in an infinite loop
    and also that we return what we managed to retrieve until rate limit occurred,
    except the last page fetched, whose trades may continue on the page that failed.

    Regression test for https://github.com/rotki/rotki/issues/3629
    """
    kraken.use_original_kraken = True
    kraken.reduction_every_secs = 0.05

    count = 0

    def mock_response(url, **kwargs):  # pylint: disable=unused-argument
        nonlocal count
        if 'Ledgers' in url:
            if count == 0:
                text = '{"result":{"ledger":{"L1":{"refid":"AOEXXV-61T63-AKPSJ0","time":1609950165.4497,"type":"trade","subtype":"","aclass":"currency","asset":"KFEE","amount":"0.00","fee":"1.145","balance":"0.00"},"L2":{"refid":"AOEXXV-61T63-AKPSJ0","time":1609950165.4492,"type":"trade","subtype":"","aclass":"currency","asset":"ZEUR","amount":"50","fee":"0.4429","balance":"500"},"L3":{"refid":"AOEXXV-61T63-AKPSJ0","time":1609950165.4486,"type":"trade","subtype":"","aclass":"currency","asset":"XETH","amount":"-0.1","fee":"0.0000000000","balance":1.1}},"count":null,"cursor":{"next":"page-2"}}}'  # noqa: E501
                count += 1
                return MockResponse(200, text)
            if count == 1:
                text = '{"result":{"ledger":{"L4":{"refid":"FTNBOR-4ALBP-5OMDTV","time":1609950100.1,"type":"trade","subtype":"","aclass":"currency","asset":"XETH","amount":"0.1","fee":"0","balance":"1.2"}},"count":null,"cursor":{"next":"page-3"}}}'  # noqa: E501
                count += 1
                return MockResponse(200, text)
            # else
            text = '{"result": "", "error": "EAPI Rate limit exceeded"}'
            count += 1
            return MockResponse(200, text)
        if 'AssetPairs' in url:
            dir_path = Path(__file__).resolve().parent.parent
            return MockResponse(200, (dir_path / 'data' / 'assets_kraken.json').read_text(encoding='utf8'))  # noqa: E501

        # else
        raise AssertionError(f'Unexpected url in kraken query: {url}')

    patch_kraken = patch.object(kraken.session, 'post', side_effect=mock_response)
    patch_retries = patch('rotkehlchen.exchanges.kraken.KRAKEN_QUERY_TRIES', new=2)
    patch_dividend = patch('rotkehlchen.exchanges.kraken.KRAKEN_BACKOFF_DIVIDEND', new=1)
    patch_sleep = patch('rotkehlchen.exchanges.kraken.cancellable_sleep')

    with ExitStack() as stack:
        stack.enter_context(patch_retries)
        stack.enter_context(patch_dividend)
        stack.enter_context(patch_sleep)
        stack.enter_context(patch_kraken)
        # run in a task so we can bound it -- getting stuck in an infinite
        # loop is exactly the regression this test guards against
        query_task = spawn(kraken.query_history_events)
        query_task.join(timeout=8)
        assert query_task.dead, 'kraken.query_history_events did not finish within 8 seconds'
        query_task.get()  # raise if it died with an exception

    with database.conn.read_ctx() as cursor:
        assert len(DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )) == 4  # spend, receive, fee, and kfee
        assert database.get_used_query_range(
            cursor,
            connection_range_name(kraken.connection_identifier, 'history_events'),
        ) is None  # pages are newest-first, so a partial response has no safe range boundary


def test_kraken_retries_after_remote_disconnect(kraken) -> None:
    kraken.use_original_kraken = True

    initial_session = kraken.session
    response_text = (
        '{"error":[],"result":{"ledger":{"L1":{"refid":"AOEXXV-61T63-AKPSJ0",'
        '"time":1609950165.4497,"type":"trade","subtype":"","aclass":"currency",'
        '"asset":"KFEE","amount":"0.00","fee":"1.145","balance":"0.00"}},"count":1}}'
    )

    with (
        patch(
            'requests.sessions.Session.send',
            side_effect=[
                requests.ConnectionError(
                    'Connection aborted.',
                    RemoteDisconnected('Remote end closed connection without response'),
                ),
                MockResponse(200, response_text),
            ],
        ) as post_patch,
        patch('rotkehlchen.exchanges.kraken.cancellable_sleep') as sleep_patch,
    ):
        response = kraken.api_query('Ledgers', {'start': 1, 'end': 2})

    assert response['count'] == 1
    assert len(response['ledger']) == 1
    assert post_patch.call_count == 2
    assert kraken.session is not initial_session
    sleep_patch.assert_not_called()


def test_kraken_does_not_retry_other_request_exceptions(kraken) -> None:
    kraken.use_original_kraken = True

    initial_session = kraken.session

    with (
        patch(
            'requests.sessions.Session.post',
            side_effect=requests.exceptions.ReadTimeout('timed out'),
        ) as post_patch,
        patch.object(kraken.session, 'close') as close_patch,
        pytest.raises(RemoteError, match='timed out'),
    ):
        kraken.api_query('Ledgers', {'start': 1, 'end': 2})

    assert post_patch.call_count == 1
    assert kraken.session is initial_session
    close_patch.assert_not_called()


def test_kraken_retries_after_wrapped_remote_disconnect(kraken) -> None:
    kraken.use_original_kraken = True

    response_text = (
        '{"error":[],"result":{"ledger":{"L1":{"refid":"AOEXXV-61T63-AKPSJ0",'
        '"time":1609950165.4497,"type":"trade","subtype":"","aclass":"currency",'
        '"asset":"KFEE","amount":"0.00","fee":"1.145","balance":"0.00"}},"count":1}}'
    )

    with patch(
        'requests.sessions.Session.send',
        side_effect=[
            requests.exceptions.ConnectionError(ProtocolError(
                'Connection aborted.',
                RemoteDisconnected('Remote end closed connection without response'),
            )),
            MockResponse(200, response_text),
        ],
    ) as post_patch, patch('rotkehlchen.exchanges.kraken.cancellable_sleep') as sleep_patch:
        response = kraken.api_query('Ledgers', {'start': 1, 'end': 2})

    assert response['count'] == 1
    assert len(response['ledger']) == 1
    assert post_patch.call_count == 2
    sleep_patch.assert_not_called()


def test_kraken_waits_before_resetting_session_if_another_request_is_in_flight(kraken) -> None:
    """Ensure reset waits until other in-flight session requests complete.

    Strategy:
    1. Start a "slow" request on the exchange session and block it in `send()`.
    2. While it is still in flight, start a second request that raises a recoverable
       connection error (`ConnectionError` wrapping `RemoteDisconnected`).
    3. Instrument `initial_session.close()` and verify close is *not* performed
       before the slow request completes.
    """
    kraken.use_original_kraken = True

    slow_started = Event()
    allow_slow_finish = Event()
    slow_finished = Event()
    recover_started = Event()
    close_while_slow = False
    recover_attempt = 0
    initial_session = kraken.session

    def mock_send(*args, **kwargs):  # pylint: disable=unused-argument
        nonlocal recover_attempt
        request = kwargs.get('request') or args[0]
        if request.url.endswith('/slow'):
            slow_started.set()
            assert allow_slow_finish.wait(timeout=2) is True
            slow_finished.set()
            return MockResponse(200, '{}')

        if request.url.endswith('/recover'):
            if recover_attempt == 0:
                recover_attempt += 1
                recover_started.set()
                # First recover request fails with the wrapped disconnect variant.
                # Recovery code should catch this and reset the session.
                raise requests.exceptions.ConnectionError(ProtocolError(
                    'Connection aborted.',
                    RemoteDisconnected('Remote end closed connection without response'),
                ))

            return MockResponse(200, '{}')

        raise AssertionError(f'Unexpected request url: {request.url}')

    original_close = initial_session.close

    def tracked_close() -> None:
        nonlocal close_while_slow
        if slow_started.is_set() and not slow_finished.is_set():
            close_while_slow = True
        original_close()

    with (
        patch('requests.sessions.Session.send', side_effect=mock_send),
        patch.object(initial_session, 'close', side_effect=tracked_close),
    ):
        slow_task = spawn(kraken.session.get, 'https://rotki.test/slow')
        assert slow_started.wait(timeout=2) is True

        recover_task = spawn(kraken.session.get, 'https://rotki.test/recover')
        assert recover_started.wait(timeout=2) is True
        time.sleep(0.1)  # let the recover task reach the session reset/close wait

        allow_slow_finish.set()
        wait([slow_task, recover_task], timeout=2)
        assert slow_task.dead and recover_task.dead, 'session requests did not finish in time'
        slow_task.get()
        recover_task.get()

    assert recover_attempt == 1
    assert close_while_slow is False


def test_querying_deposits_withdrawals(kraken):
    kraken.random_ledgers_data = False
    kraken.query_history_events()
    with kraken.db.conn.read_ctx() as cursor:
        result = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                location=LOCATION_KRAKEN,
                from_ts=Timestamp(1439994442),
                event_types=[HistoryEventType.EXCHANGE_TRANSFER],
                entry_types=IncludeExcludeFilterData(
                    values=[HistoryBaseEntryType.ASSET_MOVEMENT_EVENT],
                ),
            ),
        )

    assert len(result) == 8
    assert len([event for event in result if event.event_subtype == HistoryEventSubType.FEE]) == 3


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_kraken_query_balances_unknown_asset(kraken):
    """Test that if a kraken balance query returns unknown asset no exception
    is raised and a message is generated"""
    kraken.random_balance_data = False
    balances, msg, _ = kraken.query_balances()

    assert msg == ''
    assert len(balances) == 2
    assert balances[A_BTC].amount == FVal('5.0')
    assert balances[A_BTC].value == FVal('7.5')
    assert balances[A_ETH].amount == FVal('10.0')
    assert balances[A_ETH].value == FVal('15.0')

    messages = kraken.msg_aggregator.rotki_notifier.messages
    assert len(messages) == 1
    assert messages[0].message_type == WSMessageType.EXCHANGE_UNKNOWN_ASSET
    assert messages[0].data['identifier'] == 'NOTAREALASSET'


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_kraken_query_deposit_withdrawals_unknown_asset(kraken):
    """Test that if a kraken deposits_withdrawals query returns unknown asset
    no exception is raised, an unknown asset message is sent for it and the
    deposits/withdrawals with valid assets are still returned"""
    input_ledger = """
    {
    "ledger": {
        "0": {
            "refid": "2",
            "time": 1439994442,
            "type": "withdrawal",
            "subtype": "",
            "aclass": "currency",
            "asset": "XETH",
            "amount": "-1.0000000000",
            "fee": "0.0035000000",
            "balance": "0.0000100000"
        },
        "L12382343902": {
            "refid": "0",
            "time": 1458994441.396,
            "type": "deposit",
            "subtype": "",
            "aclass": "currency",
            "asset": "EUR.HOLD",
            "amount": "4000000.0000",
            "fee": "1.7500",
            "balance": "3999998.25"
        },
        "L12382343903": {
            "refid": "3",
            "time": 1458994441.396,
            "type": "deposit",
            "subtype": "",
            "aclass": "currency",
            "asset": "YYYYYYYYYYYY",
            "amount": "4000000.0000",
            "fee": "1.7500",
            "balance": "3999998.25"
        }
    },
        "count": 3
    }
    """

    with _patch_ledger(kraken, input_ledger):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        movements = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )

    # withdrawal and first normal deposit should have no problem
    assert len(movements) == 4
    assert movements[0].sequence_index == 0
    assert movements[0].timestamp == TimestampMS(1439994442000)
    assert movements[0].location == LOCATION_KRAKEN
    assert movements[0].location_label == kraken.name
    assert movements[0].asset == A_ETH
    assert movements[0].amount == ONE
    assert movements[0].event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert movements[0].event_subtype == HistoryEventSubType.SPEND
    assert movements[1].group_identifier == movements[0].group_identifier
    assert movements[1].sequence_index == 1
    assert movements[1].timestamp == TimestampMS(1439994442000)
    assert movements[1].location == LOCATION_KRAKEN
    assert movements[1].location_label == kraken.name
    assert movements[1].asset == A_ETH
    assert movements[1].amount == FVal('0.0035')
    assert movements[1].event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert movements[1].event_subtype == HistoryEventSubType.FEE
    assert movements[2].asset == A_EUR
    assert movements[2].amount == FVal('4000000')
    assert movements[2].event_type == HistoryEventType.EXCHANGE_TRANSFER
    assert movements[3].event_subtype == HistoryEventSubType.FEE
    assert [
        message.data['identifier']
        for message in kraken.msg_aggregator.rotki_notifier.messages
        if message.message_type == WSMessageType.EXCHANGE_UNKNOWN_ASSET
    ] == ['YYYYYYYYYYYY']
    assert not any(
        message.message_type == WSMessageType.USER_MESSAGE
        for message in kraken.msg_aggregator.rotki_notifier.messages
    )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_trade_with_spend_receive(kraken):
    """Test that trades based on spend/receive events are correctly processed.
    Also checks the multiple fees are properly handled.
    """
    test_trades = """{
        "ledger": {
            "L2": {
                "refid": "1",
                "time": 1636406000.8555,
                "type": "receive",
                "subtype": "",
                "aclass": "currency",
                "asset": "XETH",
                "amount": "1",
                "fee": "0.000123",
                "balance": "1001"
            },
            "L1": {
                "refid": "1",
                "time": 1636406000.8654,
                "type": "spend",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZEUR",
                "amount": "-100",
                "fee": "0.4500",
                "balance": "30000000"
            }
        },
        "count": 2
    }"""

    with _patch_ledger(kraken, test_trades):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ) == [SwapEvent(
            identifier=1,
            timestamp=(timestamp := TimestampMS(1636406000855)),
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_EUR,
            amount=FVal('100'),
            group_identifier=(group_identifier := create_group_identifier_from_unique_id(
                location=LOCATION_KRAKEN,
                unique_id='11636406000855',
            )),
            location_label=kraken.name,
        ), SwapEvent(
            identifier=2,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('1'),
            group_identifier=group_identifier,
            location_label=kraken.name,
        ), SwapEvent(
            identifier=3,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000123'),
            group_identifier=group_identifier,
            location_label=kraken.name,
        ), SwapEvent(
            identifier=4,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_EUR,
            amount=FVal('0.4500'),
            group_identifier=group_identifier,
            location_label=kraken.name,
            sequence_index=3,
        )]

    errors = consume_errors(kraken.msg_aggregator)
    warnings = consume_warnings(kraken.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_trade_with_same_spend_receive_amount(kraken):
    """Test Kraken trade entries with equal spend/receive amounts are not skipped."""
    test_trades = """{
        "ledger": {
            "FAKE1": {
                "refid": "FAKE-TRADE-0001",
                "time": 1747274044.753901,
                "type": "trade",
                "subtype": "tradespot",
                "aclass": "currency",
                "asset": "XETH",
                "amount": "100.00000",
                "fee": "0.00000",
                "balance": "200.00000"
            },
            "FAKE2": {
                "refid": "FAKE-TRADE-0001",
                "time": 1747274044.753901,
                "type": "trade",
                "subtype": "tradespot",
                "aclass": "currency",
                "asset": "ZUSD",
                "amount": "-100.0000",
                "fee": "0.2500",
                "balance": "102.2018"
            }
        },
        "count": 2
    }"""

    with _patch_ledger(kraken, test_trades):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ) == [SwapEvent(
            identifier=1,
            timestamp=(timestamp := TimestampMS(1747274044753)),
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USD,
            amount=FVal('100.0000'),
            group_identifier=(group_identifier := create_group_identifier_from_unique_id(
                location=LOCATION_KRAKEN,
                unique_id='FAKE-TRADE-00011747274044753',
            )),
            location_label=kraken.name,
        ), SwapEvent(
            identifier=2,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('100.00000'),
            group_identifier=group_identifier,
            location_label=kraken.name,
        ), SwapEvent(
            identifier=3,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_USD,
            amount=FVal('0.2500'),
            group_identifier=group_identifier,
            location_label=kraken.name,
        )]

    errors = consume_errors(kraken.msg_aggregator)
    warnings = consume_warnings(kraken.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_tokenized_asset_trade(kraken):
    """Test that tokenized asset trades with internal settlement legs are processed.

    Kraken reports trades of tokenized assets (aclass: tokenized_asset) as 4 ledger
    entries sharing the same refid: the tokenized asset spend, the fiat receive and
    two internal USD settlement legs of equal amounts that cancel each other out.
    Regression test for https://github.com/rotki/rotki/issues/12564. XXBT stands in
    for the tokenized asset symbol since xStocks are not in the assets db.
    """
    test_trades = """{
        "ledger": {
            "L1": {
                "refid": "TOKTRADE1",
                "time": 1736246000.1234,
                "type": "spend",
                "subtype": "",
                "aclass": "tokenized_asset",
                "asset": "XXBT",
                "amount": "-3.71",
                "fee": "0.000000",
                "balance": "0.000000"
            },
            "L2": {
                "refid": "TOKTRADE1",
                "time": 1736246000.1234,
                "type": "receive",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZEUR",
                "amount": "285.5964",
                "fee": "0.0000",
                "balance": "285.5964"
            },
            "L3": {
                "refid": "TOKTRADE1",
                "time": 1736246000.1234,
                "type": "spend",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZUSD",
                "amount": "-332.9550",
                "fee": "0.0000",
                "balance": "0.0000"
            },
            "L4": {
                "refid": "TOKTRADE1",
                "time": 1736246000.1234,
                "type": "receive",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZUSD",
                "amount": "332.9550",
                "fee": "0.0000",
                "balance": "332.9550"
            }
        },
        "count": 4
    }"""

    with _patch_ledger(kraken, test_trades):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ) == [SwapEvent(
            identifier=1,
            timestamp=(timestamp := TimestampMS(1736246000123)),
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_BTC,
            amount=FVal('3.71'),
            group_identifier=(group_identifier := create_group_identifier_from_unique_id(
                location=LOCATION_KRAKEN,
                unique_id='TOKTRADE11736246000123',
            )),
            location_label=kraken.name,
        ), SwapEvent(
            identifier=2,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_EUR,
            amount=FVal('285.5964'),
            group_identifier=group_identifier,
            location_label=kraken.name,
        )]

    assert len(consume_errors(kraken.msg_aggregator)) == 0
    assert len(consume_warnings(kraken.msg_aggregator)) == 0

    # A group with more than 2 spend/receive legs containing a canceling pair but
    # no tokenized_asset leg is left untouched by the settlement leg removal
    events, skipped, found_unknown = kraken.history_event_from_kraken(
        events=[{
            'refid': 'NORMAL1',
            'time': 1736246100.5,
            'type': 'spend',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': '-1',
            'fee': '0',
        }, {
            'refid': 'NORMAL1',
            'time': 1736246100.5,
            'type': 'receive',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'ZEUR',
            'amount': '100',
            'fee': '0',
        }, {
            'refid': 'NORMAL1',
            'time': 1736246100.5,
            'type': 'spend',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'ZUSD',
            'amount': '-50',
            'fee': '0',
        }, {
            'refid': 'NORMAL1',
            'time': 1736246100.5,
            'type': 'receive',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'ZUSD',
            'amount': '50',
            'fee': '0',
        }],
        save_skipped_events=False,
    )
    assert skipped is False and found_unknown is False
    assert len(events) == 4  # all legs kept


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_trade_with_adjustment(kraken):
    """Test that trades based on adjustment events are processed"""

    test_trades = """{
        "ledger": {
            "L1": {
                "refid": "1",
                "time": 1636406000.8555,
                "type": "adjustment",
                "subtype": "",
                "aclass": "currency",
                "asset": "XDAO",
                "amount": "-0.0008854800",
                "fee": "0.0000000000",
                "balance": "1"
            },
            "L2": {
                "refid": "2",
                "time": 1636406000.8654,
                "type": "adjustment",
                "subtype": "",
                "aclass": "currency",
                "asset": "XETH",
                "amount": "0.0000088548",
                "fee": "0",
                "balance": "1"
            }
        },
        "count": 2
    }"""

    with _patch_ledger(kraken, test_trades):
        kraken.query_history_events()

        with kraken.db.conn.read_ctx() as cursor:
            assert DBHistoryEvents(kraken.db).get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
            ) == [SwapEvent(
                identifier=1,
                timestamp=TimestampMS(1636406000855),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAO,
                amount=FVal('0.0008854800'),
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='adjustment12',
                ),
                location_label=kraken.name,
            ), SwapEvent(
                identifier=2,
                timestamp=TimestampMS(1636406000855),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('0.0000088548'),
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='adjustment12',
                ),
                location_label=kraken.name,
            )]

    errors = consume_errors(kraken.msg_aggregator)
    warnings = consume_warnings(kraken.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_multiple_adjustment_pairs(kraken):
    """Regression test: all adjustment pairs must be converted to SwapEvents.

    process_kraken_trades used to remove() from the adjustments list while iterating it via
    pairwise() (a single shared iterator). Mutating mid-iteration shifted the indices and skipped
    every other pair when there were 4+ adjustments, leaving those pairs as raw ADJUSTMENT events
    instead of swaps.
    """
    ledger = {}
    for idx, (asset, amount) in enumerate(
        [('XDAO', '-0.001'), ('XETH', '0.002'),   # pair 1: spend + receive
         ('XDAO', '-0.003'), ('XETH', '0.004')],  # pair 2: spend + receive
        start=1,
    ):
        ledger[f'L{idx}'] = {
            'refid': str(idx),
            'time': 1636406000.0 + idx / 10,  # increasing so the sort keeps the pairs adjacent
            'type': 'adjustment',
            'subtype': '',
            'aclass': 'currency',
            'asset': asset,
            'amount': amount,
            'fee': '0',
            'balance': '1',
        }

    with _patch_ledger(kraken, json.dumps({'ledger': ledger, 'count': len(ledger)})):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )

    # both pairs must convert: 2 pairs -> 4 SwapEvents, with nothing left as raw adjustments
    assert len([e for e in events if not isinstance(e, SwapEvent)]) == 0
    assert len([e for e in events if isinstance(e, SwapEvent)]) == 4


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_adjustment(kraken):
    """Test that a plain adjustment event (no associated trade) is handled correctly."""
    with _patch_ledger(
        kraken=kraken,
        ledger_data="""{"count": 1, "ledger": {"L1": {
            "aclass": "currency",
            "amount": "283.79600",
            "asset": "SYRUP",
            "balance": "283.79600",
            "fee": "0.00000",
            "refid": "xxxx",
            "time": 1731508592.028446,
            "type": "transfer",
            "subtype": "spotfromfutures"
        }}}""",
    ):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ) == [HistoryEvent(
            identifier=1,
            group_identifier='xxxx',
            sequence_index=0,
            timestamp=TimestampMS(1731508592028),
            location=LOCATION_KRAKEN,
            event_type=HistoryEventType.ADJUSTMENT,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0x643C4E15d7d62Ad0aBeC4a9BD4b001aA3Ef52d66'),
            amount=FVal('283.79600'),
            location_label=kraken.name,
        )]


def test_kraken_futures_spot_ledger_duplicates_and_wallet_transfer(kraken: Kraken) -> None:
    """Futures spot-ledger mirrors must not duplicate canonical account-log history."""
    kraken.set_futures_api_key(
        ApiKey('futures_key'), ApiSecret(base64.b64encode(b'futures_secret')),
    )
    timestamp = 1787580890.337015
    events, processed_refids = kraken.process_kraken_raw_events(
        events=[
            {
                'aclass': 'currency',
                'amount': '-5.0000',
                'asset': 'ZEUR',
                'balance': '15.2564',
                'fee': '0.0000',
                'refid': 'spot-transfer',
                'subtype': '',
                'time': timestamp,
                'type': 'transfer',
            }, {
                'aclass': 'currency',
                'amount': '5.0000',
                'asset': 'ZEUR',
                'balance': '5.0000',
                'fee': '0.0000',
                'refid': 'Unknown',
                'subtype': '',
                'time': timestamp,
                'type': 'derivativescrossexchangetransfer',
            }, {
                'aclass': 'currency',
                'amount': '0.0005',
                'asset': 'ZUSD',
                'balance': '0.0005',
                'fee': '0.0000',
                'refid': 'Unknown',
                'subtype': '',
                'time': timestamp + 107,
                'type': 'derivativesflexconversion',
            }, {
                'aclass': 'currency',
                'amount': '0.0000',
                'asset': 'ZUSD',
                'balance': '0.0000',
                'fee': '0.0005',
                'refid': 'Unknown',
                'subtype': '',
                'time': timestamp + 107,
                'type': 'derivativesfuturestrade',
            },
        ],
        events_source='test',
        save_skipped_events=False,
    )

    assert processed_refids == {'spot-transfer'}
    assert events == [HistoryEvent(
        group_identifier='spot-transfer',
        sequence_index=0,
        timestamp=TimestampMS(1787580890337),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.TRANSFER,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_EUR,
        amount=FVal(5),
        location_label=kraken.name,
        notes='Transfer from Kraken spot to Futures wallet',
    )]


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_trade_no_counterpart(kraken):
    """Test that trades with no counterpart are processed properly"""
    test_trades = """{
        "ledger": {
            "L1": {
                "refid": "1",
                "time": 1636406000.8555,
                "type": "trade",
                "subtype": "",
                "aclass": "currency",
                "asset": "XETH",
                "amount": "-0.000001",
                "fee": "0.0000000000",
                "balance": "1"
            },
            "L2": {
                "refid": "2",
                "time": 1636406000.8654,
                "type": "trade",
                "subtype": "",
                "aclass": "currency",
                "asset": "XXBT",
                "amount": "0.0000001",
                "fee": "0",
                "balance": "1"
            }
        },
        "count": 2
    }"""

    with _patch_ledger(kraken, test_trades):
        kraken.query_history_events()

        with kraken.db.conn.read_ctx() as cursor:
            assert DBHistoryEvents(kraken.db).get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
            ) == [SwapEvent(
                identifier=1,
                timestamp=TimestampMS(1636406000855),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('0.000001'),
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='11636406000855',
                ),
                location_label=kraken.name,
            ), SwapEvent(
                identifier=2,
                timestamp=TimestampMS(1636406000855),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USD,
                amount=ZERO,
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='11636406000855',
                ),
                location_label=kraken.name,
            ), SwapEvent(
                identifier=3,
                timestamp=TimestampMS(1636406000865),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_USD,
                amount=ZERO,
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='21636406000865',
                ),
                location_label=kraken.name,
            ), SwapEvent(
                identifier=4,
                timestamp=TimestampMS(1636406000865),
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                amount=FVal('0.0000001'),
                group_identifier=create_group_identifier_from_unique_id(
                    location=LOCATION_KRAKEN,
                    unique_id='21636406000865',
                ),
                location_label=kraken.name,
            )]

    errors = consume_errors(kraken.msg_aggregator)
    warnings = consume_warnings(kraken.msg_aggregator)
    assert len(errors) == 0
    assert len(warnings) == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_trade_no_counterpart_resolves_pair(kraken):
    """A dust fill whose fiat side rounds to zero has a single ledger leg. The trade
    record still names the pair, so the zero counterpart should be that asset (EUR here)
    instead of the USD placeholder"""
    kraken.query_trades_data = {
        'TA77LG-JIAOO-JB2W2I': {
            'ordertxid': 'OFKLZU-ZNKCZ-3CSR3G',
            'postxid': 'TKH2SE-M7IF5-CFI7LT',
            'pair': 'ICPEUR',
            'aclass': 'forex',
            'time': 1788327992.033597,
            'type': 'sell',
            'ordertype': 'limit',
            'price': '2.23000',
            'cost': '0.00000',
            'fee': '0.00000',
            'vol': '0.00000106',
            'margin': '0.00000',
            'leverage': '0',
            'misc': '',
            'trade_id': 766788,
            'maker': True,
        },
    }
    kraken.extra_asset_pairs = {
        'ICPEUR': {
            'altname': 'ICPEUR',
            'wsname': 'ICP/EUR',
            'aclass_base': 'currency',
            'base': 'ICP',
            'aclass_quote': 'currency',
            'quote': 'ZEUR',
        },
    }
    with _patch_ledger(kraken, """{
        "ledger": {
            "LQRVRS-ZWE6Z-3DANHE": {
                "aclass": "currency",
                "amount": "-0.00000106",
                "asset": "ICP",
                "balance": "8561.90851429",
                "fee": "0.00000000",
                "refid": "TA77LG-JIAOO-JB2W2I",
                "time": 1788327992.033597,
                "type": "trade",
                "subtype": "tradespot"
            }
        },
        "count": 1
    }"""):
        kraken.query_history_events()

    with kraken.db.conn.read_ctx() as cursor:
        assert DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ) == [SwapEvent(
            identifier=1,
            timestamp=(timestamp := TimestampMS(1788327992033)),
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('ICP'),
            amount=FVal('0.00000106'),
            group_identifier=(group_identifier := create_group_identifier_from_unique_id(
                location=LOCATION_KRAKEN,
                unique_id='TA77LG-JIAOO-JB2W2I1788327992033',
            )),
            location_label=kraken.name,
        ), SwapEvent(
            identifier=2,
            timestamp=timestamp,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_EUR,
            amount=ZERO,
            group_identifier=group_identifier,
            location_label=kraken.name,
        )]
    assert len(consume_errors(kraken.msg_aggregator)) == 0
    assert len(consume_warnings(kraken.msg_aggregator)) == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_failed_withdrawals(kraken):
    """Test that failed withdrawals are processed properly"""
    test_events = """{
        "ledger": {
            "W1": {
                "refid": "1",
                "time": 1636406000.8555,
                "type": "withdrawal",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZEUR",
                "amount": "-1000.0",
                "fee": "1.0",
                "balance": "1"
            },
            "W2": {
                "refid": "1",
                "time": 1636508000.8555,
                "type": "withdrawal",
                "subtype": "",
                "aclass": "currency",
                "asset": "ZEUR",
                "amount": "1000",
                "fee": "-1.0",
                "balance": "1"
            }
        },
        "count": 2
    }"""

    with _patch_ledger(kraken, test_events):
        kraken.query_history_events()
    with kraken.db.conn.read_ctx() as cursor:
        withdrawals = DBHistoryEvents(kraken.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        )
    assert len(withdrawals) == 0


@pytest.mark.parametrize('raw_type', ['receive', 'spend'])
@pytest.mark.parametrize(('first_fee', 'second_fee'), [('0', '0'), ('0.1', '-0.1')])
def test_kraken_failed_receive_spend_events(kraken, raw_type, first_fee, second_fee):
    """Check cancellation detection independently of the generated event collections."""
    first_amount = '1' if raw_type == 'receive' else '-1'
    events, skipped, found_unknown = kraken.history_event_from_kraken(
        events=[{
            'refid': '1',
            'time': 1636406000.8555,
            'type': raw_type,
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': first_amount,
            'fee': first_fee,
        }, {
            'refid': '1',
            'time': 1636508000.8555,
            'type': raw_type,
            'subtype': '',
            'aclass': 'currency',
            'asset': 'ZEUR',
            'amount': str(-FVal(first_amount)),
            'fee': second_fee,
        }],
        save_skipped_events=False,
    )

    assert events == []
    assert skipped is False
    assert found_unknown is False


@pytest.mark.parametrize(('raw_type', 'amount', 'expected_type'), [
    ('receive', '1', HistoryEventType.RECEIVE),
    ('spend', '-1', HistoryEventType.SPEND),
])
def test_kraken_same_type_events_are_not_trades(kraken, raw_type, amount, expected_type):
    """Two same-type entries with a shared refid are not necessarily a trade or cancellation."""
    events, skipped, found_unknown = kraken.history_event_from_kraken(
        events=[{
            'refid': '1',
            'time': 1636406000.8555,
            'type': raw_type,
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': amount,
            'fee': '0',
        }, {
            'refid': '1',
            'time': 1636508000.8555,
            'type': raw_type,
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': str(FVal(amount) * 2),
            'fee': '0',
        }],
        save_skipped_events=False,
    )

    assert [event.event_type for event in events] == [expected_type, expected_type]
    assert skipped is False
    assert found_unknown is False
    processed_events, _ = kraken.process_kraken_trades(
        trade_events=[event for event in events if isinstance(event, HistoryEvent)],
        adjustments=[],
    )
    assert processed_events == events


@pytest.mark.parametrize(('first_asset', 'first_amount'), [('XETH', '0'), ('KFEE', '1')])
def test_kraken_pair_with_omitted_first_event(kraken, first_asset, first_amount):
    """A raw entry may intentionally generate no event, leaving group_events empty."""
    events, skipped, found_unknown = kraken.history_event_from_kraken(
        events=[{
            'refid': '1',
            'time': 1636406000.8555,
            'type': 'adjustment',
            'subtype': '',
            'aclass': 'currency',
            'asset': first_asset,
            'amount': first_amount,
            'fee': '0',
        }, {
            'refid': '1',
            'time': 1636508000.8555,
            'type': 'adjustment',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': '2',
            'fee': '0',
        }],
        save_skipped_events=False,
    )

    assert len(events) == 1
    assert events[0].amount == FVal(2)
    assert skipped is False
    assert found_unknown is False


def test_kraken_same_sign_events_do_not_cancel(kraken):
    """Equal absolute amounts only cancel when their signs are opposite."""
    events, skipped, found_unknown = kraken.history_event_from_kraken(
        events=[{
            'refid': '1',
            'time': 1636406000.8555,
            'type': 'adjustment',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': '1',
            'fee': '0',
        }, {
            'refid': '1',
            'time': 1636508000.8555,
            'type': 'adjustment',
            'subtype': '',
            'aclass': 'currency',
            'asset': 'XETH',
            'amount': '1',
            'fee': '0',
        }],
        save_skipped_events=False,
    )

    assert len(events) == 2
    assert skipped is False
    assert found_unknown is False


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_trade_from_kraken_unexpected_data(kraken):
    """Test that getting unexpected data from kraken leads to skipping the trade
    and does not lead to a crash"""
    # Important: Testing with a time floating point that has other than zero after decimal
    test_trades = """{
    "ledger": {
        "L343242342": {
            "refid": "1",
            "time": 1458994442.064,
            "type": "trade",
            "subtype": "",
            "aclass": "currency",
            "asset": "XXBT",
            "amount": "1",
            "fee": "0.0000000000",
            "balance": "0.0437477300"
            },
        "L5354645643": {
            "refid": "1",
            "time": 1458994442.063,
            "type": "trade",
            "subtype": "",
            "aclass": "currency",
            "asset": "ZEUR",
            "amount": "-100",
            "fee": "0.1",
            "balance": "200"
        }
    },
    "count": 2
}"""

    def query_kraken_and_test(
            input_trades,
            expected_warnings_num,
            expected_errors_num,
            expected_unknown_assets=0,
    ):
        # delete kraken history entries so they get requeried
        with kraken.history_events_db.db.user_write() as cursor:
            location = LOCATION_KRAKEN
            cursor.execute(
                'DELETE FROM history_events WHERE location=?',
                (location,),
            )
            cursor.execute(
                'DELETE FROM used_query_ranges WHERE name=?',
                (connection_range_name(kraken.connection_identifier, 'history_events'),),
            )

        with (
            _patch_ledger(kraken, input_trades),
            patch.object(kraken, 'send_unknown_asset_message') as unknown_asset_message,
        ):
            kraken.query_history_events()

        with kraken.db.conn.read_ctx() as cursor:
            events = DBHistoryEvents(kraken.db).get_history_events_internal(
                cursor=cursor,
                filter_query=HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
            )

        assert unknown_asset_message.call_count == expected_unknown_assets
        if expected_warnings_num == expected_errors_num == expected_unknown_assets == 0:
            assert len(events) == 3
            assert events[0].asset == A_EUR
            assert events[1].asset == A_BTC
            assert events[2].asset == A_EUR
        else:
            assert len(events) == 0
        errors = consume_errors(kraken.msg_aggregator)
        warnings = consume_warnings(kraken.msg_aggregator)
        assert len(errors) == expected_errors_num
        assert len(warnings) == expected_warnings_num

    # First a normal trade should have no problems
    query_kraken_and_test(test_trades, expected_warnings_num=0, expected_errors_num=0)

    # Kraken also uses strings for timestamps, this should also work
    input_trades = test_trades
    input_trades = input_trades.replace('"time": 1458994442.063', '"time": "1458994442.063"')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=0)

    # From here and on let's check trades with unexpected data
    input_trades = test_trades
    input_trades = input_trades.replace('"asset": "XXBT"', '"asset": "lefty"')
    query_kraken_and_test(
        input_trades,
        expected_warnings_num=0,
        expected_errors_num=0,
        expected_unknown_assets=1,
    )

    input_trades = test_trades
    input_trades = input_trades.replace('"time": 1458994442.063', '"time": "dsdsad"')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=1)

    input_trades = test_trades
    input_trades = input_trades.replace('"amount": "1"', '"amount": "dsdsad"')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=1)

    input_trades = test_trades
    input_trades = input_trades.replace('"amount": "-100"', '"amount": null')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=2)

    input_trades = test_trades
    input_trades = input_trades.replace('"fee": "0.1"', '"fee": "dsdsad"')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=2)

    # Also test key error
    input_trades = test_trades
    input_trades = input_trades.replace('"amount": "-100",', '')
    query_kraken_and_test(input_trades, expected_warnings_num=0, expected_errors_num=2)


def test_empty_kraken_balance_response():
    """Balance api query returns a response without a result

    Regression test for: https://github.com/rotki/rotki/issues/2443
    """
    kraken = Kraken('kraken1', 'a', b'YW55IGNhcm5hbCBwbGVhc3VyZS4=', object(), object())

    def mock_post(url, data, **kwargs):  # pylint: disable=unused-argument
        return MockResponse(200, '{"error":[]}')

    with patch.object(kraken.session, 'post', wraps=mock_post):
        result, msg, _ = kraken.query_balances()
        assert msg == ''
        assert result == {}


def test_timestamp_deserialization():
    """Test the function that allows to deserialize timestamp from different types"""
    assert deserialize_timestamp_from_floatstr('1458994442.2353') == 1458994442
    assert deserialize_timestamp_from_floatstr(1458994442.2353) == 1458994442
    assert deserialize_timestamp_from_floatstr(1458994442) == 1458994442
    assert deserialize_timestamp_from_floatstr(FVal(1458994442.2353)) == 1458994442
    with pytest.raises(DeserializationError):
        deserialize_timestamp_from_floatstr('234a')
    with pytest.raises(DeserializationError):
        deserialize_timestamp_from_floatstr('')


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_KRAKEN,)])
@pytest.mark.parametrize('mocked_price_queries', [prices])
@pytest.mark.parametrize('start_with_valid_premium', [False, True])
@pytest.mark.parametrize('db_settings', [{  # to count the kraken ETH staking events in accounting
    'eth_staking_taxable_after_withdrawal_enabled': False,
}])
def test_kraken_staking(rotkehlchen_api_server_with_exchanges, start_with_valid_premium):
    """Test that kraken staking events are processed correctly"""
    server = rotkehlchen_api_server_with_exchanges
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    # The input has extra information to test that the filters work correctly.
    # The events related to staking are AAA, BBB and CCC, DDD
    input_ledger = """
    {
    "ledger":{
        "WWW": {
            "refid": "WWWWWWW",
            "time": 1640493376.4008,
            "type": "staking",
            "subtype": "",
            "aclass": "currency",
            "asset": "XTZ",
            "amount": "0.0000100000",
            "fee": "0.0000000000",
            "balance": "0.0000100000"
        },
        "AAA": {
            "refid": "XXXXXX",
            "time": 1640493374.4008,
            "type": "staking",
            "subtype": "",
            "aclass": "currency",
            "asset": "ETH2",
            "amount": "0.0000538620",
            "fee": "0.0000000000",
            "balance": "0.0003349820"
        },
        "BBB": {
            "refid": "YYYYYYYY",
            "time": 1636740198.9674,
            "type": "transfer",
            "subtype": "stakingfromspot",
            "aclass": "currency",
            "asset": "ETH2.S",
            "amount": "0.0600000000",
            "fee": "0.0000000000",
            "balance": "0.0600000000"
        },
        "CCC": {
            "refid": "ZZZZZZZZZ",
            "time": 1636738550.7562,
            "type": "transfer",
            "subtype": "spottostaking",
            "aclass": "currency",
            "asset": "XETH",
            "amount": "-0.0600000000",
            "fee": "0.0000000000",
            "balance": "0.0250477300"
        },
        "L12382343902": {
            "refid": "0",
            "time": 1458994441.396,
            "type": "deposit",
            "subtype": "",
            "aclass": "currency",
            "asset": "EUR.HOLD",
            "amount": "4000000.0000",
            "fee": "1.7500",
            "balance": "3999998.25"
        },
        "DDD": {
            "refid": "DDDDD",
            "time": 1628994441.4008,
            "type": "staking",
            "subtype": "",
            "aclass": "currency",
            "asset": "ETH2",
            "amount": "12",
            "fee": "0",
            "balance": "0.1000538620"
        }
    },
    "count": 6
    }
    """
    # Test that before populating we don't have any event
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result['entries']) == 0

    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.purge_exchange_data(write_cursor, LOCATION_KRAKEN)
    kraken = try_get_first_exchange(rotki.exchange_manager, LOCATION_KRAKEN, Kraken)
    with _patch_ledger(kraken, input_ledger):
        kraken.query_history_events()

    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1636538550,
            'to_timestamp': 1640493378,
        },
    )

    result = assert_proper_sync_response_with_result(response)
    events = result['entries']

    assert len(events) == 3
    assert len(events) == result['entries_found']
    assert events[0]['event_type'] == 'reward'
    assert events[1]['event_type'] == 'reward'
    assert events[2]['event_type'] == 'deposit asset'
    assert events[0]['asset'] == 'XTZ'
    assert events[1]['asset'] == 'ETH2'
    assert events[2]['asset'] == 'ETH'
    if start_with_valid_premium:
        assert result['entries_limit'] == TEST_PREMIUM_HISTORY_EVENTS_LIMIT
    else:
        assert result['entries_limit'] == FREE_HISTORY_EVENTS_LIMIT
    assert result['entries_total'] == 4
    assert result['received'] == [
        {'asset': 'XTZ', 'amount': '0.00001', 'value': '0.0000699'},
        {'asset': 'ETH2', 'amount': '0.000053862', 'value': '0.21935353362'},
    ]

    # test that the correct number of entries is returned with pagination
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1636738551,
            'to_timestamp': 1640493375,
            'limit': 1,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['entries_found'] == 1
    assert set(result['assets']) == {'ETH', 'ETH2', 'XTZ'}

    # assert that filter by asset is working properly
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1628994442,
            'to_timestamp': 1640493377,
            'asset': 'ETH2',
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result['entries']) == 1
    assert len(result['received']) == 1

    # test that we can correctly query subtypes
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1458994441,
            'to_timestamp': 1640493377,
            'event_subtypes': ['reward'],
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result['entries']) == 3

    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1458994441,
            'to_timestamp': 1640493377,
            'event_subtypes': [
                'reward',
                'deposit asset',
            ],
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result['entries']) == 4

    # test that sorting for a non-existing column is handled correctly
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'ascending': [False],
            'async_query': False,
            'limit': 10,
            'offset': 0,
            'only_cache': True,
            'order_by_attributes': ['random_column'],
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Database query error retrieving missing prices no such column',
        status_code=HTTPStatus.CONFLICT,
    )

    # test that the event_type filter for order attribute
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'ascending': [False],
            'async_query': False,
            'limit': 10,
            'offset': 0,
            'only_cache': True,
            'order_by_attributes': ['event_type'],
        },
    )
    assert_proper_sync_response_with_result(response)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_event_serialization_with_custom_asset(database):
    """Regression test for https://github.com/rotki/rotki/issues/9200"""
    custom_asset = CustomAsset.initialize(
        identifier=str(uuid4()),
        name='Gold Bar',
        custom_asset_type='inheritance',
    )
    DBCustomAssets(database).add_custom_asset(custom_asset)

    swap_events = create_swap_events(
        timestamp=TimestampMS(10000000000),
        location=LOCATION_KRAKEN,
        spend=AssetAmount(asset=custom_asset, amount=ONE),
        receive=AssetAmount(asset=custom_asset, amount=ONE),
        fee=AssetAmount(asset=custom_asset, amount=ONE),
        group_identifier=create_group_identifier_from_unique_id(
            location=LOCATION_KRAKEN,
            unique_id='UNIQUE_ID',
        ),
    )
    for idx, expected_notes in enumerate((
        'Swap 1 Gold Bar in Kraken',
        'Receive 1 Gold Bar after a swap in Kraken',
        'Spend 1 Gold Bar as Kraken swap fee',
    )):
        assert swap_events[idx].serialize()['auto_notes'] == expected_notes

    for movement_subtype in {HistoryEventSubType.RECEIVE, HistoryEventSubType.SPEND}:
        asset_movements = create_asset_movement_with_fee(
            timestamp=TimestampMS(10000000000),
            location=LOCATION_KRAKEN,
            event_subtype=movement_subtype,
            asset=custom_asset,
            amount=ONE,
            fee=AssetAmount(asset=custom_asset, amount=ONE),
        )
        if movement_subtype == HistoryEventSubType.RECEIVE:
            assert asset_movements[0].serialize()['auto_notes'] == 'Deposit 1 Gold Bar to Kraken'
        else:
            assert asset_movements[0].serialize()['auto_notes'] == 'Withdraw 1 Gold Bar from Kraken'  # noqa: E501
        assert asset_movements[1].serialize()['auto_notes'] == 'Pay 1 Gold Bar as Kraken exchange transfer fee'  # noqa: E501

    for event_type, event_subtype, expected_notes in (
            (HistoryEventType.STAKING, HistoryEventSubType.REWARD, 'Gain 1 Gold Bar from Kraken staking'),  # noqa: E501
            (HistoryEventType.STAKING, HistoryEventSubType.FEE, 'Spend 1 Gold Bar as Kraken staking fee'),  # noqa: E501
    ):
        event = HistoryEvent(
            group_identifier='foo',
            sequence_index=1,
            timestamp=TimestampMS(10000000000),
            location=LOCATION_KRAKEN,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=custom_asset,
            amount=ONE,
            location_label='my kraken',
        )
        assert event.serialize()['auto_notes'] == expected_notes


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_KRAKEN,)])
def test_margin_trading_events(rotkehlchen_api_server_with_exchanges: APIServer):
    """Test that we correctly handle margin trade events"""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    with _patch_ledger(
        kraken=(kraken := cast('MockKraken', try_get_first_exchange(rotki.exchange_manager, LOCATION_KRAKEN, Kraken))),  # noqa: E501
        ledger_data="""{"ledger":{"x1": {
            "aclass": "currency",
            "amount": "1.0000",
            "asset": "ZEUR",
            "balance": "25",
            "fee": "0.0710",
            "refid": "xyz1",
            "time": 1636738100.0000,
            "type": "margin",
            "subtype": ""
        }, "x2": {
            "aclass": "currency",
            "amount": "0.0000000000",
            "asset": "XETH",
            "balance": "1.2345",
            "fee": "0.0003987600",
            "refid": "xyz2",
            "time": 1636738200.0000,
            "type": "rollover",
            "subtype": ""
        }, "x3": {
            "aclass": "currency",
            "amount": "-0.123",
            "asset": "XETH",
            "balance": "1.1115",
            "fee": "0.0710",
            "refid": "xyz3",
            "time": 1636738300.0000,
            "type": "settled",
            "subtype": ""
        }},
        "count": 3}""",
    ):
        kraken.query_history_events()

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            aggregate_by_group_ids=False,
        )

    assert events == [HistoryEvent(
        identifier=1,
        group_identifier='xyz1',
        sequence_index=0,
        timestamp=TimestampMS(1636738100000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.PROFIT,
        asset=A_EUR,
        amount=FVal('1.0000'),
        location_label='mockkraken',
        notes='Margin trade',
    ), HistoryEvent(
        identifier=2,
        group_identifier='xyz1',
        sequence_index=1,
        timestamp=TimestampMS(1636738100000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_EUR,
        amount=FVal('0.0710'),
        location_label='mockkraken',
        notes='Margin trade',
    ), HistoryEvent(
        identifier=3,
        group_identifier='xyz2',
        sequence_index=1,
        timestamp=TimestampMS(1636738200000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.0003987600'),
        location_label='mockkraken',
        notes='Margin rollover',
    ), HistoryEvent(
        identifier=4,
        group_identifier='xyz3',
        sequence_index=0,
        timestamp=TimestampMS(1636738300000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.LOSS,
        asset=A_ETH,
        amount=FVal('0.123'),
        location_label='mockkraken',
        notes='Margin settlement',
    ), HistoryEvent(
        identifier=5,
        group_identifier='xyz3',
        sequence_index=1,
        timestamp=TimestampMS(1636738300000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.MARGIN,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.0710'),
        location_label='mockkraken',
        notes='Margin settlement',
    )]


def test_kraken_validate_key(kraken):
    """Test that validate api key works for a correct api key"""
    result, msg, _ = kraken._validate_single_api_key_action('accounts')
    assert result is True
    assert msg == ''


def test_kraken_futures_wrong_formatting_on_secret(kraken):
    """Test that giving wrong api secret is detected"""
    with pytest.raises(binascii.Error) as exc_info:
        kraken.set_futures_api_key('Qjqs', b'Wqz')
    assert 'Incorrect padding' in str(exc_info.value)


def test_querying_futures_balances(kraken):
    """Test that querying futures balances works. Uses a mocked futures response"""
    kraken.set_futures_api_key('QjqM', b'Wqdz')
    balances, _, _ = kraken.query_balances()
    assert isinstance(balances, dict)
    for asset, entry in balances.items():
        assert isinstance(asset, Asset)
        assert isinstance(entry, Balance)

    assert balances[A_USD].amount == FVal('10076.53008268181')
    assert balances[A_EUR].amount == FVal('10000')
    assert balances[A_GBP].amount == FVal('3791.9006')
    assert balances[A_ETH].amount == FVal('4.7153945058')
    assert balances[A_LTC].amount == FVal('104.3821723602')
    assert balances[A_BTC].amount == FVal('0.1574971479')
    assert balances[A_BCH].amount == FVal('20.0369882804')
    assert balances[A_XRP].amount == FVal('4427.7371164')
    assert balances[A_USDC.identifier].amount == FVal('5000.65008452')
    assert balances[A_USDT.identifier].amount == FVal('5003.96313881')


@pytest.mark.parametrize(('spot', 'futures', 'expected_cause'), [
    (
        (None, 'spot down.', FailureCause.NETWORK),
        ExchangeQueryBalances({}, ''),
        FailureCause.NETWORK,
    ),
    (
        ({}, '', None),
        ExchangeQueryBalances(None, 'futures refused.', FailureCause.AUTH),
        FailureCause.AUTH,
    ),
    (
        (None, 'spot down.', FailureCause.NETWORK),
        ExchangeQueryBalances(None, 'futures refused.', FailureCause.AUTH),
        FailureCause.AUTH,
    ),
])
def test_query_balances_fails_when_either_side_of_the_account_fails(
        kraken,
        spot,
        futures,
        expected_cause,
):
    """Half an account as a success would understate the holdings"""
    with (
        patch.object(kraken, '_has_futures_keys', return_value=True),
        patch.object(kraken, 'query_balances_method', return_value=spot),
        patch.object(kraken, 'query_futures_balances', return_value=futures),
    ):
        balances, _, cause = kraken.query_balances(ignore_cache=True)

    assert balances is None
    assert cause == expected_cause


def test_parse_single_collateral_futures_margin(kraken):
    no_bch_future = jsonloads_dict("""{"cash": "unrelated_field"}""")
    assert kraken._parse_single_collateral_futures_margin(no_bch_future) == defaultdict()

    no_currency_under_future = jsonloads_dict("""{"fi_bchusd":{"balances":{"bch":10.0184941402}}}""")  # noqa: E501
    assert kraken._parse_single_collateral_futures_margin(
        no_currency_under_future,
    ) == defaultdict()

    balances_missing = jsonloads_dict("""{"fi_bchusd":{"currency":"bch"}}""")
    assert kraken._parse_single_collateral_futures_margin(balances_missing) == defaultdict()

    buggy_response_currency_mismatch = jsonloads_dict("""{"fi_bchusd":{"balances":{"btc":10.0184941402},"currency":"bch"}}""")  # noqa: E501
    assert kraken._parse_single_collateral_futures_margin(
        buggy_response_currency_mismatch,
    ) == defaultdict()

    proper_kraken_futures_balances_response = jsonloads_dict("""{"fi_bchusd":{"balances":{"bch":10.0184941402},"currency":"bch"}}""")  # noqa: E501
    parsed_margin = kraken._parse_single_collateral_futures_margin(
        proper_kraken_futures_balances_response,
    )
    assert parsed_margin == {'bch': 10.0184941402}


def test_kraken_futures_history(rotkehlchen_api_server_with_exchanges: APIServer) -> None:
    """Futures history must contain only the collateral changes that really occurred."""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    kraken = cast('MockKraken', try_get_first_exchange(rotki.exchange_manager, LOCATION_KRAKEN, Kraken))  # noqa: E501
    kraken.set_futures_api_key(
        ApiKey('futures_key'), ApiSecret(base64.b64encode(b'futures_secret')),
    )
    start_ts = Timestamp(1771000000)
    end_ts = Timestamp(1771800000)

    with patch(
            'rotkehlchen.db.ranges.DBQueryRanges.get_location_query_ranges',
            return_value=[(start_ts, end_ts)],
    ):
        kraken.query_history_events()

    with rotki.data.db.conn.read_ctx() as cursor:
        events = DBHistoryEvents(rotki.data.db).get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
            aggregate_by_group_ids=False,
        )

    actual_events = set()
    events_by_booking_uid: defaultdict[str, list[HistoryEvent]] = defaultdict(list)
    for event in events:
        assert isinstance(event, HistoryEvent)
        assert event.extra_data is not None
        actual_events.add((
            event.timestamp,
            event.event_type,
            event.event_subtype,
            event.asset,
            event.amount,
            event.extra_data['component'],
        ))
        events_by_booking_uid[event.extra_data['booking_uid']].append(event)

    assert len(events) == 9
    assert {event.asset for event in events} == {A_ETH, A_USD}
    assert actual_events == {
        (TimestampMS(1771068124000), HistoryEventType.MARGIN, HistoryEventSubType.LOSS, A_USD, FVal('0.14005'), 'realized_pnl'),  # noqa: E501
        (TimestampMS(1771068124000), HistoryEventType.SPEND, HistoryEventSubType.FEE, A_USD, FVal('0.0035521'), 'fee'),  # noqa: E501
        (TimestampMS(1771068124000), HistoryEventType.MARGIN, HistoryEventSubType.LOSS, A_USD, FVal('2.1714'), 'realized_pnl'),  # noqa: E501
        (TimestampMS(1771068124000), HistoryEventType.SPEND, HistoryEventSubType.FEE, A_USD, FVal('0.0985838'), 'fee'),  # noqa: E501
        (TimestampMS(1771068124000), HistoryEventType.SPEND, HistoryEventSubType.FEE, A_USD, FVal('1.00980175'), 'liquidation_fee'),  # noqa: E501
        (TimestampMS(1771304400000), HistoryEventType.MARGIN, HistoryEventSubType.PROFIT, A_ETH, FVal('3.1E-10'), 'realized_funding'),  # noqa: E501
        (TimestampMS(1771748093000), HistoryEventType.MARGIN, HistoryEventSubType.LOSS, A_ETH, FVal('0.00011406889'), 'realized_pnl'),  # noqa: E501
        (TimestampMS(1771748093000), HistoryEventType.MARGIN, HistoryEventSubType.LOSS, A_ETH, FVal('1E-11'), 'realized_funding'),  # noqa: E501
        (TimestampMS(1771748093000), HistoryEventType.SPEND, HistoryEventSubType.FEE, A_ETH, FVal('7.59E-7'), 'fee'),  # noqa: E501
    }

    expected_deltas = {
        '2bb781e4-7017-4a1b-a9c7-b04501b398d7': FVal('-3.27978555'),
        '5c731408-03ad-4b41-ad37-392dc0eeb4a9': FVal('-0.1436021'),
        '7cb41fd7-1fce-42c5-9433-657b107ed10a': FVal('-0.00011482790'),
        '7de6e258-acc2-48b2-966a-3693577e84c6': FVal('3.1E-10'),
    }
    assert set(events_by_booking_uid) == set(expected_deltas)
    for booking_uid, booking_events in events_by_booking_uid.items():
        assert _get_events_balance_delta(booking_events) == expected_deltas[booking_uid]

    trade_events = events_by_booking_uid['7cb41fd7-1fce-42c5-9433-657b107ed10a']
    for event in trade_events:
        assert event.extra_data is not None
        assert event.extra_data['position_changes'] == [{
            'booking_uid': '70d4c68d-463b-49cb-a17b-2f8337a8c566',
            'new_average_entry_price': 2136.875,
            'new_size': '0',
            'old_average_entry_price': 2136.875,
            'old_size': '3',
            'trade_price': 1976.3,
        }]


def test_kraken_futures_account_log_pagination(kraken: Kraken) -> None:
    """The inclusive ID boundary must be decremented when requesting the next page."""
    first_page = {
        'accountUid': 'account-1',
        'logs': [
            {'booking_uid': 'booking-3', 'id': 3},
            {'booking_uid': 'booking-2', 'id': 2},
        ],
    }
    last_page = {
        'accountUid': 'account-1',
        'logs': [{'booking_uid': 'booking-1', 'id': 1}],
    }
    with (
        patch('rotkehlchen.exchanges.kraken.KRAKEN_FUTURES_ACCOUNT_LOG_PAGE_SIZE', 2),
        patch.object(kraken, 'api_query', side_effect=[first_page, last_page]) as api_query,
    ):
        logs, account_uid = kraken._query_futures_account_log(
            start_ts=Timestamp(10),
            end_ts=Timestamp(20),
        )

    assert account_uid == 'account-1'
    assert [entry['id'] for entry in logs] == [3, 2, 1]
    assert api_query.call_args_list[0].args == ('account-log', {
        'before': TimestampMS(20000),
        'count': 2,
        'since': TimestampMS(10000),
        'sort': 'desc',
    })
    assert api_query.call_args_list[1].args == ('account-log', {
        'before': TimestampMS(20000),
        'count': 2,
        'since': TimestampMS(10000),
        'sort': 'desc',
        'to': 1,
    })


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_kraken_futures_conversion_and_cross_exchange_transfer(kraken: Kraken) -> None:
    """Decode collateral conversion legs and avoid duplicating the spot-side wallet transfer."""
    events, skipped_logs = kraken.process_futures_account_log(
        logs=[
            _make_futures_account_log_entry(
                asset='usd',
                booking_uid='conversion-receive',
                id=4,
                new_balance=0.0005,
                old_balance=0,
            ),
            _make_futures_account_log_entry(
                asset='eur',
                booking_uid='conversion-spend',
                conversion_spread_percentage=0,
                id=3,
                new_balance=4.9996,
                old_balance=5,
            ),
            _make_futures_account_log_entry(
                asset='eur',
                booking_uid='wallet-transfer',
                date='2026-08-24T14:14:50.337Z',
                fee=0,
                id=1,
                info='cross-exchange transfer',
                new_balance=5,
                old_balance=0,
            ),
        ],
        account_uid='account-1',
    )

    assert skipped_logs == []
    assert len(events) == 2
    assert all(isinstance(event, SwapEvent) for event in events)
    assert all(event.entry_type == HistoryBaseEntryType.SWAP_EVENT for event in events)
    assert events[0].group_identifier == events[1].group_identifier
    assert [(
        event.sequence_index,
        event.event_type,
        event.event_subtype,
        event.asset,
        event.amount,
        event.extra_data['component'] if event.extra_data is not None else None,
    ) for event in events] == [
        (0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_EUR, FVal('0.0004'), 'conversion'),  # noqa: E501
        (1, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, FVal('0.0005'), 'conversion'),  # noqa: E501
    ]


def test_kraken_futures_history_skips_unreconciled_collateral(kraken: Kraken) -> None:
    """Never persist a partial interpretation of an execution's collateral changes."""
    raw_logs = jsonloads_dict(KRAKEN_FUTURES_ACCOUNT_LOG_RESPONSE)['logs']
    valid_log = raw_logs[2].copy()
    valid_log['execution'] = 'shared-execution'
    invalid_log = raw_logs[0].copy()
    invalid_log['execution'] = 'shared-execution'
    invalid_log['new_balance'] = invalid_log['old_balance']

    events, skipped_logs = kraken.process_futures_account_log(
        logs=[valid_log, invalid_log],
        account_uid='account-1',
    )

    assert events == []
    assert skipped_logs == [valid_log, invalid_log]


def test_kraken_futures_history_group_is_account_scoped(kraken: Kraken) -> None:
    """The same account-log identifiers from different accounts must not collide."""
    raw_log = jsonloads_dict(KRAKEN_FUTURES_ACCOUNT_LOG_RESPONSE)['logs'][2]
    first_events, first_skipped = kraken.process_futures_account_log(
        logs=[raw_log],
        account_uid='account-1',
    )
    second_events, second_skipped = kraken.process_futures_account_log(
        logs=[raw_log],
        account_uid='account-2',
    )

    assert first_skipped == second_skipped == []
    assert len(first_events) == len(second_events) == 1
    assert first_events[0].group_identifier != second_events[0].group_identifier


def test_kraken_futures_history_uses_independent_query_range(kraken: Kraken) -> None:
    """A futures failure must neither block spot progress nor leave a futures history gap."""
    kraken.set_futures_api_key(
        ApiKey('futures_key'), ApiSecret(base64.b64encode(b'futures_secret')),
    )
    end_ts = Timestamp(100)
    with (
        patch('rotkehlchen.exchanges.kraken.ts_now', return_value=end_ts),
        patch.object(
            kraken,
            'query_online_history_events_into_queue',
            return_value=end_ts,
        ) as spot_query,
        patch.object(
            kraken,
            'query_futures_history_into_queue',
            return_value=Timestamp(0),
        ) as futures_query,
    ):
        kraken.query_history_events()

    spot_range_name = connection_range_name(kraken.connection_identifier, 'history_events')
    futures_range_name = connection_range_name(kraken.connection_identifier, 'history_events_futures')  # noqa: E501
    with kraken.db.conn.read_ctx() as cursor:
        assert kraken.db.get_used_query_range(cursor, spot_range_name) == (Timestamp(0), end_ts)
        assert kraken.db.get_used_query_range(cursor, futures_range_name) is None

    spot_query.assert_called_once()
    futures_query.assert_called_once()

    with (
        patch('rotkehlchen.exchanges.kraken.ts_now', return_value=end_ts),
        patch.object(kraken, 'query_online_history_events_into_queue') as spot_query,
        patch.object(
            kraken,
            'query_futures_history_into_queue',
            return_value=end_ts,
        ) as futures_query,
    ):
        kraken.query_history_events()

    spot_query.assert_not_called()
    futures_query.assert_called_once()
    with kraken.db.conn.read_ctx() as cursor:
        assert kraken.db.get_used_query_range(cursor, futures_range_name) == (Timestamp(0), end_ts)


@pytest.mark.parametrize(('error', 'expected_balances', 'expected_check'), [
    ('EAPI:Invalid key', FailureCause.AUTH, FailureCause.AUTH),
    ('EGeneral:Permission denied', FailureCause.AUTH, FailureCause.AUTH),
    ('EGeneral:Internal error', FailureCause.REMOTE_REJECTED, FailureCause.AUTH),
])
def test_rejected_query_causes(error, expected_balances, expected_check):
    kraken = Kraken('kraken1', 'a', b'YW55IGNhcm5hbCBwbGVhc3VyZS4=', object(), object())
    response = MockResponse(200, json.dumps({'error': [error]}))
    with patch.object(kraken.session, 'post', return_value=response):
        balances, _, balances_cause = kraken.query_balances()
        valid, _, check_cause = kraken.validate_api_key()

    assert balances is None
    assert balances_cause == expected_balances
    assert valid is False
    assert check_cause == expected_check


def test_key_check_unreachable_is_network():
    kraken = Kraken('kraken1', 'a', b'YW55IGNhcm5hbCBwbGVhc3VyZS4=', object(), object())
    with patch.object(kraken.session, 'post', side_effect=requests.exceptions.ConnectionError):
        balances, _, balances_cause = kraken.query_balances()
        valid, _, check_cause = kraken.validate_api_key()

    assert balances is None
    assert balances_cause == FailureCause.NETWORK
    assert valid is False
    assert check_cause == FailureCause.NETWORK


def test_secret_that_cannot_be_decoded_is_auth():
    kraken = Kraken('kraken1', 'a', b'YW55IGNhcm5hbCBwbGVhc3VyZS4=', object(), object())
    with patch.object(kraken, 'api_query', side_effect=ValueError('Incorrect padding')):
        valid, _, cause = kraken.validate_api_key()

    assert valid is False
    assert cause == FailureCause.AUTH
