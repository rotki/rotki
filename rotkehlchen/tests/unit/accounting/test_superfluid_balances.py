"""Historical reads between and at wallet stream settlements."""
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.constants import DAY_IN_SECONDS
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tests.unit.accounting.test_superfluid import _flow, _index, _replay, _setup
from rotkehlchen.tests.unit.decoders.test_superfluid_archive import USDC
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('gap', ['deleted', 'ignored', 'customized'])
def test_pending_stream_edit(database: DBHandler, gap: str) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    change, update = _flow(token, 1700000010, '2')
    stop, closing = _flow(token, 1700000020, '0')
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        history.add_history_events(cursor, [start, stop])
        change.identifier = history.add_history_event(cursor, change)
    _index(database, TEST_ADDR2, [opening, update, closing])
    _replay(database)
    manager = HistoricalBalancesManager(database)
    query = HistoricalBalancesFilterQuery.make(
        from_timestamp=Timestamp(1700000012), timestamp=Timestamp(1700000015),
        asset=token, location_label=TEST_ADDR2,
    )
    stale, entries = manager.get_balance_series(query)
    assert not stale and entries and entries[0].values == [14, 20]
    with database.user_write() as cursor:
        if gap == 'deleted':
            history.delete_events_and_track(cursor, 'WHERE identifier=?', (change.identifier,))
        elif gap == 'ignored':
            database.add_to_ignored_action_ids(cursor, [change.group_identifier])
        else:
            change.notes = 'Edited change'
            history.edit_history_event(cursor, change, HistoryMappingState.CUSTOMIZED)
    assert manager.get_balance_series(query)[0] is True
    assert manager.get_balance_series(HistoricalBalancesFilterQuery.make())[0] is True
    assert manager.get_balance_series(HistoricalBalancesFilterQuery.make(
        timestamp=Timestamp(1700000009), asset=token,
    ))[0] is False
    _replay(database, change.timestamp)
    assert manager.get_balance_series(query) == (False, None)


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('outgoing', [True, False])
def test_stream_balance_at_approval(database: DBHandler, outgoing: bool) -> None:
    token = _setup(database, synthetic=True)
    endpoints = (TEST_ADDR2, USDC) if outgoing else (USDC, TEST_ADDR2)
    start, opening = _flow(token, 1700000000, '1', *endpoints)
    stop, closing = _flow(token, 1700000100, '0', *endpoints)
    start.location_label = stop.location_label = TEST_ADDR2
    history = DBHistoryEvents(database)
    ids = []
    with database.user_write() as cursor:
        if outgoing:
            history.add_history_event(cursor, make_evm_event(
                timestamp=Timestamp(1699999999), event_type=HistoryEventType.RECEIVE,
                location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
                asset=token, amount='100',
            ))
        history.add_history_events(cursor, [start, stop])
        for offset in (25, 50):
            identifier = history.add_history_event(cursor, make_evm_event(
                timestamp=Timestamp(1700000000 + offset),
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.APPROVE, asset=token, amount='0',
                location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
            ))
            assert identifier is not None
            ids.append(identifier)
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    manager = HistoricalBalancesManager(database)
    pending, balances, stops = manager.get_balances_at_events(ids)
    assert pending == set() and stops == {}
    assert [[b.amount for b in balances[i]] for i in ids] == [[75 if outgoing else 25], [50]]
    with database.user_write() as cursor:
        database.add_to_ignored_action_ids(cursor, [start.group_identifier])
    assert manager.get_balances_at_events(ids)[0] == set(ids)


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize(('offset', 'expected'), [(9, 11), (10, 10), (11, 8)])
def test_stream_window(database: DBHandler, offset: int, expected: int) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    change, update = _flow(token, 1700000010, '2')
    stop, closing = _flow(token, 1700000020, '0')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [start, change, stop])
    _index(database, TEST_ADDR2, [opening, update, closing])
    _replay(database)
    manager = HistoricalBalancesManager(database)
    lower, upper = Timestamp(1700000000 + offset), Timestamp(1700000015)
    amounts, negative = manager.get_assets_amounts((token,), lower, upper)
    stale, metrics = manager.get_assets_amounts_event_metrics((token,), lower, upper)
    assert negative is None and not stale
    assert metrics == amounts
    assert amounts[upper] == expected


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_outgoing_stream_chart(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1', TEST_ADDR2, USDC)
    stop, closing = _flow(token, 1700000100, '0', TEST_ADDR2, USDC)
    start.location_label = stop.location_label = TEST_ADDR2
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [start, stop, make_evm_event(
            timestamp=Timestamp(1699999999), event_type=HistoryEventType.RECEIVE, amount='100',
            location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2, asset=token,
        )])
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    manager = HistoricalBalancesManager(database)
    lower, upper = Timestamp(1700000025), Timestamp(1700000100)
    assert manager.get_assets_amounts((token,), lower, upper) == ({upper: -75}, None)
    assert manager.get_assets_amounts_event_metrics((token,), lower, upper) == (
        False, {upper: -75},
    )


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_daily_stream_balances(database: DBHandler) -> None:
    """Project from settled balances across quiet days and unrelated wallet changes."""
    token = _setup(database, synthetic=True)
    day = 1700006400
    start, opening = _flow(token, day, '1')
    end = Timestamp(day + 3 * DAY_IN_SECONDS)
    stop, closing = _flow(token, end, '0')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [start, stop, *(
            make_evm_event(
                timestamp=Timestamp(day + offset), event_type=HistoryEventType.RECEIVE,
                location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2, asset=asset, amount='5',
            ) for offset, asset in [(-1, token), (DAY_IN_SECONDS + 1, A_ETH)]
        )])
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    manager = HistoricalBalancesManager(database)
    expected = {
        Timestamp(day + i * DAY_IN_SECONDS): {token.identifier: 5 + (i + 1) * DAY_IN_SECONDS - 1}
        for i in range(3)
    }
    expected[Timestamp(day + DAY_IN_SECONDS)]['ETH'] = 5
    expected[end] = {token.identifier: 5 + 3 * DAY_IN_SECONDS}
    assert manager.get_historical_netvalue(Timestamp(day), end, changes_only=True).balances == expected  # noqa: E501
    expected[Timestamp(day + 2 * DAY_IN_SECONDS)]['ETH'] = expected[end]['ETH'] = 5
    assert manager.get_historical_netvalue(Timestamp(day), end).balances == expected
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, token)
    assert manager.get_historical_netvalue(Timestamp(day), end, changes_only=True).balances == {
        Timestamp(day + DAY_IN_SECONDS): {'ETH': 5},
    }
