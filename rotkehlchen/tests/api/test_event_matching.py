from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.api.services.history import _split_matched_group
from rotkehlchen.api.v1.types import IncludeExcludeFilterData, TaskName
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.constants import CPT_KRAKEN
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.constants import HOUR_IN_SECONDS
from rotkehlchen.constants.assets import A_BAT, A_BTC, A_ETH, A_WETH
from rotkehlchen.db.constants import (
    HISTORY_MAPPING_KEY_STATE,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import (
    AssetMovement,
    AssetMovementExtraData,
    AssetMovementTransferSubtype,
)
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BINANCE,
    LOCATION_BITSTAMP,
    LOCATION_COINBASE,
    LOCATION_COINBASEPRO,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.events import get_unmatched_asset_movements, match_asset_movements
from rotkehlchen.tests.unit.test_eth2 import HOUR_IN_MILLISECONDS
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_async_response,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response_with_result,
    assert_simple_ok_response,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


def _check_all_unlinked(
        dbevents: DBHistoryEvents,
        original_events: list[HistoryBaseEntry],
) -> None:
    """Check that all asset movements are unlinked with the matched events restored
    to their original state.
    """
    with dbevents.db.conn.read_ctx() as cursor:
        # Check that all modified events have been restored to their original state and the
        # adjustment event has been removed.
        assert dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('history_events_identifier', True)],
            ),
        ) == original_events
        # Check that no events remain in the backup table
        assert cursor.execute('SELECT COUNT(*) FROM history_events_backup').fetchone()[0] == 0
        # Check that the auto-matched mapping states have been removed.
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events_mappings WHERE name=? AND value=?',
            (HISTORY_MAPPING_KEY_STATE, HistoryMappingState.MATCHED.serialize_for_db()),
        ).fetchone()[0] == 0


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_match_asset_movements(rotkehlchen_api_server: APIServer) -> None:
    """Test manually matching asset movements with corresponding onchain events."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(asset_movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
                location_label='Kraken 1',
            )), (matched_event := EvmEvent(
                identifier=2,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1510000000001),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.1'),
                location_label=(user_address := make_evm_address()),
            ))],
        )

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': 1, 'matched_events': [2]},
    ))
    assert asset_movement.identifier is not None
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT right_event_id FROM history_event_links '
            'WHERE left_event_id=? AND link_type=?',
            (asset_movement.identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
        ).fetchone()[0] == matched_event.identifier
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(),
        )

    # Check that the matched event was properly updated
    matched_event.event_type = HistoryEventType.EXCHANGE_TRANSFER
    matched_event.event_subtype = HistoryEventSubType.RECEIVE
    matched_event.counterparty = 'kraken'
    matched_event.notes = f'Receive 0.1 ETH in {user_address} from Kraken'
    matched_event.extra_data = {'matched_asset_movement': {
        'group_identifier': asset_movement.group_identifier,
        'exchange': 'kraken',
    }}
    assert events == [asset_movement, matched_event]


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_match_asset_movements_errors(rotkehlchen_api_server: APIServer) -> None:
    """Test error cases when matching asset movements."""
    assert_error_response(
        response=requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': 1, 'matched_events': [2]},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='No asset movement event found in the DB for identifier 1',
    )

    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)

    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )],
        )

    assert_error_response(
        response=requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': 1, 'matched_events': [2]},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='Some of the specified matched event identifiers [2] are missing from the DB.',  # noqa: E501
    )


def test_match_asset_movements_requires_premium(rotkehlchen_api_server: APIServer) -> None:
    assert_error_response(
        response=requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': 1, 'matched_events': [2]},
        ),
        status_code=HTTPStatus.FORBIDDEN,
        contained_in_msg='does not have a premium subscription',
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_multi_match_asset_movements(rotkehlchen_api_server: APIServer) -> None:
    """Test manually matching an asset movement with multiple onchain events."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=(original_events := [(before_event := HistoryEvent(
                identifier=1,
                group_identifier='xyz1',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1500000000000),
                asset=A_BTC,
                amount=FVal('0.01'),
            )), (asset_movement := AssetMovement(
                identifier=2,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.3'),
                unique_id='1',
                location_label='Kraken 1',
            )), EvmEvent(
                identifier=3,
                tx_ref=(tx_hash1 := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1510000000001),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.0001'),
                counterparty=CPT_GAS,
                location_label=(user_address := make_evm_address()),
            ), (matched_event1 := EvmEvent(
                identifier=4,
                tx_ref=tx_hash1,
                sequence_index=1,
                timestamp=TimestampMS(1510000000001),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.1'),
                location_label=user_address,
            )), EvmEvent(
                identifier=5,
                tx_ref=(tx_hash2 := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1510000000002),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.0001'),
                counterparty=CPT_GAS,
                location_label=(user_address := make_evm_address()),
            ), (matched_event2 := EvmEvent(
                identifier=6,
                tx_ref=tx_hash2,
                sequence_index=1,
                timestamp=TimestampMS(1510000000002),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.2'),
                location_label=user_address,
            )), (after_event := HistoryEvent(
                identifier=7,
                group_identifier='xyz2',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1510000000003),
                asset=A_BTC,
                amount=FVal('0.01'),
            ))]),
        )

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={
            'asset_movement': asset_movement.identifier,
            'matched_events': [matched_event1.identifier, matched_event2.identifier],
        },
    ))
    with rotki.data.db.conn.read_ctx() as cursor:
        # Check that the matched events were properly linked
        assert cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall() == [
            (asset_movement.identifier, matched_event1.identifier),
            (asset_movement.identifier, matched_event2.identifier),
        ]
        # Check that the matched events were properly updated
        assert len(events := dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                entry_types=IncludeExcludeFilterData([HistoryBaseEntryType.EVM_EVENT]),
                event_types=[HistoryEventType.EXCHANGE_TRANSFER],
                event_subtypes=[HistoryEventSubType.RECEIVE],
            ),
        )) == 2  # the two matched events
        assert all(
            x.extra_data is not None and 'matched_asset_movement' in x.extra_data
            for x in events
        )
        assert events[0].group_identifier == matched_event1.group_identifier
        assert events[1].group_identifier == matched_event2.group_identifier

    # Check aggregating by group
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    assert len(result) == 3  # before event + multi match group + after event
    assert result[0]['entry']['group_identifier'] == after_event.group_identifier
    assert result[1]['entry']['group_identifier'] == asset_movement.group_identifier
    assert result[2]['entry']['group_identifier'] == before_event.group_identifier

    # Check filtering by group_identifiers without aggregating gets the proper results for any
    # group id in the joined group.
    for group_identifier in [
        asset_movement.group_identifier,
        matched_event1.group_identifier,
        matched_event2.group_identifier,
    ]:
        result = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': False, 'group_identifiers': [group_identifier]},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )['entries']
        assert len(result) == 3  # two gas events and the matched pair sublist
        assert all(x['entry']['group_identifier'] == asset_movement.group_identifier for x in result[:2])  # noqa: E501
        assert result[0]['entry']['actual_group_identifier'] == matched_event1.group_identifier
        assert result[0]['entry']['counterparty'] == CPT_GAS
        assert result[1]['entry']['actual_group_identifier'] == matched_event2.group_identifier
        assert result[1]['entry']['counterparty'] == CPT_GAS
        assert len(sublist := result[2]) == 3  # movement and two matched events
        assert all(x['entry']['group_identifier'] == asset_movement.group_identifier for x in sublist)  # noqa: E501
        assert sublist[0]['entry']['event_type'] == HistoryEventType.EXCHANGE_TRANSFER.serialize()
        assert sublist[0]['entry']['event_subtype'] == HistoryEventSubType.SPEND.serialize()
        assert sublist[0]['entry']['actual_group_identifier'] == asset_movement.group_identifier
        assert sublist[1]['entry']['event_type'] == HistoryEventType.EXCHANGE_TRANSFER.serialize()
        assert sublist[1]['entry']['event_subtype'] == HistoryEventSubType.RECEIVE.serialize()
        assert sublist[1]['entry']['actual_group_identifier'] == matched_event1.group_identifier
        assert sublist[2]['entry']['event_type'] == HistoryEventType.EXCHANGE_TRANSFER.serialize()
        assert sublist[2]['entry']['event_subtype'] == HistoryEventSubType.RECEIVE.serialize()
        assert sublist[2]['entry']['actual_group_identifier'] == matched_event2.group_identifier

    # Check that non-aggregating with no filter works properly including the surrounding events.
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': False},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    assert len(result) == 5  # before event + two gas events + matched pair sublist + after event
    assert result[0]['entry']['group_identifier'] == after_event.group_identifier
    assert result[1]['entry']['actual_group_identifier'] == matched_event2.group_identifier
    assert result[2]['entry']['actual_group_identifier'] == matched_event1.group_identifier
    assert len(result[3]) == 3  # movement and two matched events
    assert result[4]['entry']['group_identifier'] == before_event.group_identifier

    # Regression test: non-aggregated filtering that returns several of the movement's matched
    # events but not the movement itself must not duplicate the movement. Filtering by the
    # ethereum location returns both matched onchain events but excludes the Kraken movement,
    # which the join then pulls back in - previously once per matched event (i.e. twice).
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': False, 'location': LOCATION_ETHEREUM},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    flattened = [
        sub for entry in result for sub in (entry if isinstance(entry, list) else [entry])
    ]
    assert sum(
        1 for x in flattened if x['entry']['identifier'] == asset_movement.identifier
    ) == 1, 'the matched movement must appear exactly once, not once per matched event on the page'

    # Check that unlinking a multi-match works properly
    assert_simple_ok_response(requests.delete(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'identifier': asset_movement.identifier},
    ))
    _check_all_unlinked(dbevents=dbevents, original_events=original_events)


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_mark_asset_movement_no_match(rotkehlchen_api_server: APIServer) -> None:
    """Test that marking an asset movement as not matching works as expected, and also that
    this ignored movement can also be converted to a matched pair properly.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(asset_movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )), HistoryEvent(
                identifier=(matched_event_id := 2),
                group_identifier='xyz',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1510000000001),
                asset=A_ETH,
                amount=FVal('0.01'),
            )],
        )

    movements, _ = get_unmatched_asset_movements(database=rotki.data.db)
    assert len(movements) == 1
    assert asset_movement.identifier is not None
    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': asset_movement.identifier},
    ))

    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_event_link_ignores '
            'WHERE event_id=? AND link_type=?',
            (asset_movement.identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
        ).fetchone()[0] == 1

    movements, _ = get_unmatched_asset_movements(database=rotki.data.db)
    assert len(movements) == 0

    # Also check that converting from an ignored movement to matched pair works properly
    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': asset_movement.identifier, 'matched_events': [matched_event_id]},
    ))
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_event_link_ignores '
            'WHERE event_id=? AND link_type=?',
            (asset_movement.identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall() == [(asset_movement.identifier, matched_event_id)]


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize(('movement_subtype', 'expected_type', 'expected_direction', 'expected_notes'), [  # noqa: E501
    (
        HistoryEventSubType.SPEND,
        HistoryEventType.SPEND,
        'withdrawal',
        'Send 0.1 ETH from Kraken to an untracked address',
    ), (
        HistoryEventSubType.RECEIVE,
        HistoryEventType.RECEIVE,
        'deposit',
        'Receive 0.1 ETH in Kraken from an untracked address',
    ),
])
def test_resolve_asset_movement_as_external(
        rotkehlchen_api_server: APIServer,
        movement_subtype: AssetMovementTransferSubtype,
        expected_type: HistoryEventType,
        expected_direction: str,
        expected_notes: str,
) -> None:
    """Resolving an asset movement as external turns a withdrawal into a payment
    (SPEND/PAYMENT) and a deposit into income (RECEIVE/PAYMENT) so the whole amount is
    accounted instead of only the fee. The movement stops being an asset movement, keeps
    its extra data, gets stamped with the resolution and its original direction and is
    ignored; the group's fee is rewritten alongside it as a plain spend fee, and unlink
    restores both.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=movement_subtype,
                timestamp=(timestamp := TimestampMS(1510000000000)),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
                location_label='Kraken 1',
                extra_data=AssetMovementExtraData(address=(address := make_evm_address())),
            )), (fee_event := AssetMovement(
                identifier=2,
                group_identifier=movement.group_identifier,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=timestamp,
                asset=A_ETH,
                amount=FVal('0.001'),
                location_label='Kraken 1',
            ))],
        )

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': 1, 'matched_events': [], 'external': True},
    ))
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall() == [(1,)]
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events_mappings '
            'WHERE parent_identifier=? AND name=? AND value=?',
            (1, HISTORY_MAPPING_KEY_STATE, HistoryMappingState.MATCHED.serialize_for_db()),
        ).fetchone()[0] == 1
        events = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                order_by_rules=[('history_events_identifier', True)],
            ),
        )

    assert events == [HistoryEvent(
        identifier=1,
        group_identifier=movement.group_identifier,
        sequence_index=0,
        timestamp=timestamp,
        location=LOCATION_KRAKEN,
        location_label='Kraken 1',
        asset=A_ETH,
        amount=FVal('0.1'),
        notes=expected_notes,
        event_type=expected_type,
        event_subtype=HistoryEventSubType.PAYMENT,
        extra_data={
            'address': address,
            'matched_asset_movement': {
                'resolution': 'external',
                'direction': expected_direction,
            },
        },
    ), HistoryEvent(  # the fee is rewritten alongside it, so the group stays one kind of event
        identifier=2,
        group_identifier=movement.group_identifier,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_KRAKEN,
        location_label='Kraken 1',
        asset=A_ETH,
        amount=FVal('0.001'),
        notes=f'Pay 0.001 ETH as Kraken {expected_direction} fee',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
    )]

    # the movement is no longer listed as unmatched
    movements, _ = get_unmatched_asset_movements(database=rotki.data.db)
    assert len(movements) == 0

    # unlinking restores the original movement and clears the ignore marker
    assert_simple_ok_response(requests.delete(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'identifier': 1},
    ))
    _check_all_unlinked(dbevents=dbevents, original_events=[movement, fee_event])
    movements, _ = get_unmatched_asset_movements(database=rotki.data.db)
    assert len(movements) == 1


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_resolve_asset_movement_as_external_errors(rotkehlchen_api_server: APIServer) -> None:
    """Only an asset movement deposit or withdrawal can be resolved as external, and the
    resolution cannot be combined with a match.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with rotki.data.db.conn.write_ctx() as write_cursor:
        DBHistoryEvents(rotki.data.db).add_history_events(
            write_cursor=write_cursor,
            history=[AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.001'),
                unique_id='1',
            ), HistoryEvent(
                identifier=2,
                group_identifier='xyz',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1510000000001),
                asset=A_ETH,
                amount=FVal('0.1'),
            )],
        )

    for identifier in (1, 2):  # a fee event and a plain history event are both rejected
        assert_error_response(
            response=requests.put(
                url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
                json={'asset_movement': identifier, 'external': True},
            ),
            contained_in_msg=f'Event with identifier {identifier} is not an asset movement deposit or withdrawal',  # noqa: E501
            status_code=HTTPStatus.BAD_REQUEST,
        )

    assert_error_response(
        response=requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': 42, 'external': True},
        ),
        contained_in_msg='No event found in the DB for identifier 42',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert_error_response(
        response=requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': 1, 'matched_events': [2], 'external': True},
        ),
        contained_in_msg='external cannot be combined with matched_events',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_unlink_matched_asset_movements(rotkehlchen_api_server: APIServer) -> None:
    """Test that unlinking matched asset movements works as expected."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=(original_events := [(movement1 := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )), (movement2 := AssetMovement(
                identifier=2,
                location=LOCATION_BINANCE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=movement1.timestamp,
                asset=movement1.asset,
                amount=movement1.amount + FVal('0.0001'),  # different amount - will make an adjustment event.  # noqa: E501
                unique_id='2',
            )), (movement3 := AssetMovement(
                identifier=3,
                location=LOCATION_BITSTAMP,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1600000000000),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='3',
            )), (movement3_match := EvmEvent(
                identifier=4,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=movement3.timestamp,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location=LOCATION_ETHEREUM,
                asset=movement3.asset,
                amount=movement3.amount,
            )), (movement4 := AssetMovement(
                identifier=5,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='4',
            ))]),
        )

    match_asset_movements(database=rotki.data.db)

    with rotki.data.db.conn.read_ctx() as cursor:
        # Check that we have backups of the three matched events (movement3_match,
        # and both movement1 and movement2 since they are the matches for eachother).
        assert cursor.execute('SELECT group_identifier FROM history_events_backup').fetchall() == [
            (movement2.group_identifier,),
            (movement3_match.group_identifier,),
            (movement1.group_identifier,),
        ]
        # Check that we have an exchange adjustment event.
        assert len(dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                event_types=[HistoryEventType.EXCHANGE_ADJUSTMENT],
            ),
        )) == 1
        # Check that the auto-matched mapping states have been set.
        assert cursor.execute(
            'SELECT COUNT(*) FROM history_events_mappings WHERE name=? AND value=?',
            (HISTORY_MAPPING_KEY_STATE, HistoryMappingState.MATCHED.serialize_for_db()),
        ).fetchone()[0] == 4  # 3 matched events + 1 adjustment event

    for method, key, value, expected_links, expected_ignored in [
        (  # First mark movement4 as having no match.
            'put',
            'asset_movement',
            movement4.identifier,
            [
                (movement3.identifier, movement3_match.identifier),
                (movement1.identifier, movement2.identifier),
                (movement2.identifier, movement1.identifier),
            ],
            [movement4.identifier],
        ),
        ('delete', 'identifier', movement1.identifier, [  # unlink movement1
            (movement3.identifier, movement3_match.identifier),
        ], [movement4.identifier]),
        # unlink movement3 via its match's identifier
        ('delete', 'identifier', movement3_match.identifier, [], [movement4.identifier]),
        ('delete', 'identifier', movement4.identifier, [], []),  # unlink movement4 ignore
    ]:
        assert_simple_ok_response(requests.request(
            method=method,
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={key: value},
        ))
        with rotki.data.db.conn.read_ctx() as cursor:
            assert set(cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
                (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
            ).fetchall()) == set(expected_links)
            assert set(cursor.execute(
                'SELECT event_id FROM history_event_link_ignores WHERE link_type=?',
                (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
            ).fetchall()) == {(identifier,) for identifier in expected_ignored}

    _check_all_unlinked(dbevents=dbevents, original_events=original_events)

    # Re-link after unlinking should not fail due to duplicated key_value_cache entries.
    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={
            'asset_movement': movement3.identifier,
            'matched_events': [movement3_match.identifier],
        },
    ))


def test_get_unmatched_asset_movements(rotkehlchen_api_server: APIServer) -> None:
    """Test getting unmatched asset movements"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(matched_movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )), (unmatched_movement := AssetMovement(
                identifier=2,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='2',
            )), (no_match_movement := AssetMovement(
                identifier=3,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='3',
            )), HistoryEvent(
                identifier=(match_identifier := 4),
                group_identifier='dummy',
                sequence_index=0,
                timestamp=TimestampMS(1510000000000),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location=LOCATION_EXTERNAL,
                asset=A_ETH,
                amount=FVal('0.1'),
            )],
        )
        assert matched_movement.identifier is not None
        assert no_match_movement.identifier is not None
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES(?, ?, ?)',
            (
                matched_movement.identifier,
                match_identifier,
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
            ),
        )
        write_cursor.execute(
            'INSERT INTO history_event_link_ignores(event_id, link_type) VALUES(?, ?)',
            (no_match_movement.identifier, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
        )

    result = assert_proper_response_with_result(
        response=requests.get(api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource')),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result == [unmatched_movement.group_identifier]

    result = assert_proper_response_with_result(
        response=requests.get(
            api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            params={'only_ignored': True},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result == [no_match_movement.group_identifier]


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_unmatched_excludes_right_match(
        rotkehlchen_api_server: APIServer,
) -> None:
    """
    Regression: right-side matches were still returned because only left_event_id was checked.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(left_movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1510000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )), (right_movement := AssetMovement(
                identifier=2,
                location=LOCATION_BINANCE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1510000000001),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='2',
            ))],
        )

    assert set(assert_proper_response_with_result(
        response=requests.get(api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource')),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )) == {left_movement.group_identifier, right_movement.group_identifier}

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={
            'asset_movement': left_movement.identifier,
            'matched_events': [right_movement.identifier],
        },
    ))

    assert assert_proper_response_with_result(
        response=requests.get(api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource')),
        rotkehlchen_api_server=rotkehlchen_api_server,
    ) == []


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_possible_matches(rotkehlchen_api_server: APIServer) -> None:
    """Test getting possible matches for an asset movement"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)

    matched_movement = AssetMovement(
        identifier=1,
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=TimestampMS(1510000000000),
        asset=A_ETH,
        amount=FVal('0.1'),
        location_label='Kraken 1',
    )
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[matched_movement, *[EvmEvent(
                identifier=idx,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(timestamp),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(amount),
            ) for idx, (timestamp, asset, amount) in enumerate([
                (matched_movement.timestamp - HOUR_IN_MILLISECONDS * 2, A_ETH, '0.1'),  # ID 2 - More than the tolerance before the movement, but within full range. Not a close match, but included in possible matches.  # noqa: E501
                (matched_movement.timestamp + 1, A_ETH, '0.1'),  # ID 3 - After the movement, within the time range. Close match.  # noqa: E501
                (matched_movement.timestamp + 2, A_ETH, '0.1'),  # ID 4 - After the movement, within the time range. Second close match.  # noqa: E501
                (matched_movement.timestamp + 3, A_ETH, '0.5'),  # ID 5 - Wrong amount, not a match.  # noqa: E501
                (matched_movement.timestamp + 4, A_WETH, '0.1'),  # ID 6 - Asset is different, but in the same collection. Third close match.  # noqa: E501
                (matched_movement.timestamp + HOUR_IN_MILLISECONDS * 3, A_ETH, '0.1'),  # ID 7 - Outside the time range, not matched or included in the other events list.  # noqa: E501
            ], start=2)], SwapEvent(  # Also add an unrelated swap event from the same exchange which should not be included in the possible matches  # noqa: E501
                identifier=8,
                timestamp=matched_movement.timestamp,
                location=matched_movement.location,
                event_subtype=HistoryEventSubType.SPEND,
                asset=matched_movement.asset,
                amount=matched_movement.amount,
                group_identifier='xyz1',
                location_label=matched_movement.location_label,
            ), HistoryEvent(
                identifier=9,
                group_identifier='xyz2',
                sequence_index=0,
                timestamp=TimestampMS(matched_movement.timestamp - 5),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location=LOCATION_EXTERNAL,
                asset=A_BTC,  # asset not in the same collection as the movement.
                amount=matched_movement.amount,
            ), EthWithdrawalEvent(  # ETH staking event that should be ignored.
                identifier=10,
                validator_index=12345,
                timestamp=matched_movement.timestamp,
                amount=FVal('0.1'),
                withdrawal_address=make_evm_address(),
                is_exit=False,
            ), EvmEvent(  # INFO/APPROVE event that should be ignored.
                identifier=11,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=matched_movement.timestamp,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.APPROVE,
                asset=matched_movement.asset,
                amount=matched_movement.amount,
            ), EvmEvent(  # A send to Kraken cannot match a withdrawal.
                identifier=12,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=matched_movement.timestamp,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                counterparty=CPT_KRAKEN,
                asset=A_ETH,
                amount=matched_movement.amount,
            )],
        )

    for only_expected_assets, expected_other_events in [
        (True, [5, 2]),  # skips the BTC event (9)
        (False, [5, 9, 2]),  # BTC event included. ids are ordered by ts distance from the movement
    ]:
        assert assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
                json={
                    'asset_movement': matched_movement.group_identifier,
                    'time_range': HOUR_IN_SECONDS * 2,
                    'only_expected_assets': only_expected_assets,
                    'tolerance': '0.002',
                },
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        ) == {  # Returns DB identifiers. These ids are set above with the enumeration index.
            'close_matches': [3, 4, 6],
            'other_events': expected_other_events,
        }

    with rotki.data.db.conn.write_ctx() as write_cursor:
        for idx, value in enumerate(already_matched_ids := [5, 3]):
            link_left_id = dbevents.add_history_event(
                write_cursor=write_cursor,
                event=AssetMovement(
                    group_identifier=f'dummy-{idx}',
                    timestamp=matched_movement.timestamp,
                    event_subtype=HistoryEventSubType.RECEIVE,
                    location=LOCATION_EXTERNAL,
                    asset=A_ETH,
                    amount=FVal('0.1'),
                ),
            )
            assert link_left_id is not None
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES(?, ?, ?)',
                (
                    link_left_id,  # simulate matching with some other movement's id
                    value,
                    HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
                ),
            )

    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={
                'asset_movement': matched_movement.group_identifier,
                'time_range': HOUR_IN_SECONDS * 2,
                'tolerance': '0.002',
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    for already_matched_id in already_matched_ids:
        assert already_matched_id not in result['close_matches']
        assert already_matched_id not in result['other_events']


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_protocol_counterparty_in_other_events_only(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Protocol counterparty events should not appear in close_matches (which mirrors
    auto-matching) but should be included in other_events for manual matching."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700003101000),
                asset=A_ETH,
                amount=FVal('1'),
                unique_id='kraken_deposit_1',
                location_label='Kraken 1',
            ), EvmEvent(
                identifier=2,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1700003100000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_ETH,
                amount=FVal('1'),
                counterparty=CPT_AAVE_V3,
                location_label=make_evm_address(),
            ), EvmEvent(  # A receipt from Kraken cannot match a deposit.
                identifier=3,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=movement.timestamp,
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                counterparty=CPT_KRAKEN,
                asset=A_ETH,
                amount=movement.amount,
            )],
        )

    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={
                'asset_movement': movement.group_identifier,
                'time_range': HOUR_IN_SECONDS,
                'tolerance': '0.002',
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result['close_matches'] == []
    assert result['other_events'] == [2]


def test_get_possible_matches_requires_premium(rotkehlchen_api_server: APIServer) -> None:
    assert_error_response(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={
                'asset_movement': 'dummy',
                'time_range': HOUR_IN_SECONDS,
                'tolerance': '0.002',
            },
        ),
        status_code=HTTPStatus.FORBIDDEN,
        contained_in_msg='does not have a premium subscription',
    )


def test_unlink_matched_asset_movements_requires_premium(
        rotkehlchen_api_server: APIServer,
) -> None:
    assert_error_response(
        response=requests.delete(
            api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'identifier': 1},
        ),
        status_code=HTTPStatus.FORBIDDEN,
        contained_in_msg='does not have a premium subscription',
    )


def test_get_history_events_with_matched_asset_movements(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that getting history events with matched asset movements works as expected with
    asset movements grouped with their matched events. Checks both the case where a movement
    is matched with an evm event and also where two movements are matched with each other.
    The matched events (including any asset movement fee events) are grouped in a sublist to
    make them easier to identify in the frontend.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(movement1 := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
            )), AssetMovement(
                identifier=2,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=movement1.timestamp,
                asset=A_ETH,
                amount=FVal('0.001'),
                unique_id='1',
            ), (movement2 := AssetMovement(
                identifier=3,
                location=LOCATION_BINANCE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1500000000001),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='2',
            )), AssetMovement(
                identifier=4,
                location=LOCATION_BINANCE,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=movement2.timestamp,
                asset=A_ETH,
                amount=FVal('0.001'),
                unique_id='2',
            ), (movement3 := AssetMovement(
                identifier=5,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000003),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='3',
            )), EvmEvent(  # event in tx but unrelated to the movement. Could be gas fee, etc.
                identifier=6,
                tx_ref=(tx_ref := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1500000000002),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.01'),
                location_label=(user_address := make_evm_address()),
            ), (evm_event_1 := EvmEvent(
                identifier=7,
                tx_ref=tx_ref,
                sequence_index=1,
                timestamp=TimestampMS(1500000000002),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=user_address,
            ))],
        )

    match_asset_movements(database=rotki.data.db)

    # Check aggregating by group with several filters that should all get the same groups.
    # Also check that the group with an evm event returns only the associated asset movement
    # even when the group_identifier specified is for the evm event.
    for filters in (
        {},
        {'entry_types': {'values': [HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize()]}},
        {'group_identifiers': [evm_event_1.group_identifier, movement2.group_identifier]},
    ):
        filters['aggregate_by_group_ids'] = True  # type: ignore[assignment]
        result = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json=filters,
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert result['entries_found'] == result['entries_found_total'] == result['entries_total'] == 2  # noqa: E501
        assert len(result['entries']) == 2
        assert result['entries'][0]['grouped_events_num'] == 3  # includes both evm events and the matched asset movement  # noqa: E501
        assert result['entries'][0]['entry']['group_identifier'] == movement3.group_identifier
        assert result['entries'][0]['entry']['entry_type'] == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize()  # noqa: E501
        assert result['entries'][1]['grouped_events_num'] == 4  # the two matched movements and their fees  # noqa: E501
        assert result['entries'][1]['entry']['group_identifier'] == movement1.group_identifier

    # Then query the evm event group and the matched asset movement should be included
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': False,
                'group_identifiers': [evm_event_1.group_identifier],
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    # The events returned should all have the group_identifier of the evm event, but should also
    # have the actual_group_identifier set to preserve the real group_identifier of each event.
    # The presence of this field also notifies frontend that this group is a combination of
    # several groups and may need special handling.
    assert len(result) == 2
    # The first event in the tx isn't related to the asset movement
    assert (unrelated_event_entry := result[0])['entry']['event_type'] == 'spend'
    assert unrelated_event_entry['entry']['group_identifier'] == movement3.group_identifier
    assert unrelated_event_entry['entry']['actual_group_identifier'] == evm_event_1.group_identifier  # noqa: E501
    # matched events are in a sublist so frontend can easily group them
    assert len(match1_sublist := result[1]) == 2
    assert match1_sublist[0]['entry']['event_type'] == 'exchange transfer'
    assert match1_sublist[0]['entry']['event_subtype'] == 'spend'
    assert match1_sublist[0]['entry']['group_identifier'] == movement3.group_identifier
    assert match1_sublist[0]['entry']['actual_group_identifier'] == movement3.group_identifier
    assert match1_sublist[1]['entry']['event_type'] == 'exchange transfer'
    assert match1_sublist[1]['entry']['event_subtype'] == 'receive'
    assert match1_sublist[1]['entry']['group_identifier'] == movement3.group_identifier
    assert match1_sublist[1]['entry']['actual_group_identifier'] == evm_event_1.group_identifier

    # Then check the events for the second matched event (movement2)
    result = assert_proper_response_with_result(
        response=requests.post(api_url_for(rotkehlchen_api_server, 'historyeventresource'), json={
            'aggregate_by_group_ids': False,
            'group_identifiers': [movement2.group_identifier],
        }),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    assert len(result) == 1
    assert len(match2_sublist := result[0]) == 4
    assert all(x['entry']['group_identifier'] == movement1.group_identifier for x in match2_sublist)  # noqa: E501
    assert match2_sublist[0]['entry']['event_type'] == 'exchange transfer'
    assert match2_sublist[0]['entry']['event_subtype'] == 'spend'
    assert match2_sublist[0]['entry']['actual_group_identifier'] == movement1.group_identifier
    assert match2_sublist[1]['entry']['event_subtype'] == 'fee'
    assert match2_sublist[1]['entry']['actual_group_identifier'] == movement1.group_identifier
    assert match2_sublist[2]['entry']['event_type'] == 'exchange transfer'
    assert match2_sublist[2]['entry']['event_subtype'] == 'receive'
    assert match2_sublist[2]['entry']['actual_group_identifier'] == movement2.group_identifier
    assert match2_sublist[3]['entry']['event_subtype'] == 'fee'
    assert match2_sublist[3]['entry']['actual_group_identifier'] == movement2.group_identifier

    # Check that querying both groups at once works correctly
    assert assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': False,
                'group_identifiers': [movement2.group_identifier, evm_event_1.group_identifier],
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries'] == [unrelated_event_entry, match1_sublist, match2_sublist]


def test_get_history_events_with_two_movements_matched_in_one_tx(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Two exchange deposits sent in a single transaction are matched with different events
    of that transaction. Check they are shown as one group with a separate subgroup per
    matched pair, instead of one movement absorbing both onchain legs.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(gas_event := EvmEvent(
                identifier=1,
                tx_ref=(tx_ref := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.001'),
                location_label=(user_address := make_evm_address()),
                counterparty=CPT_GAS,
            )), (eth_send := EvmEvent(
                identifier=2,
                tx_ref=tx_ref,
                sequence_index=1,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=user_address,
            )), (bat_send := EvmEvent(
                identifier=3,
                tx_ref=tx_ref,
                sequence_index=2,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('100'),
                location_label=user_address,
            )), (eth_deposit := AssetMovement(
                identifier=4,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1500000060000),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='1',
            )), (bat_deposit := AssetMovement(
                identifier=5,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1500000120000),
                asset=A_BAT,
                amount=FVal('100'),
                unique_id='2',
            ))],
        )

    match_asset_movements(database=rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert set(cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()) == {
            (eth_deposit.identifier, eth_send.identifier),
            (bat_deposit.identifier, bat_send.identifier),
        }

    # Both movements and the transaction are joined into a single group
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result['entries_found'] == result['entries_total'] == 1
    assert len(result['entries']) == 1
    assert result['entries'][0]['grouped_events_num'] == 5
    assert result['entries'][0]['entry']['entry_type'] == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize()  # noqa: E501
    joined_group_id = result['entries'][0]['entry']['group_identifier']

    # The count covers all the joined groups also when filtering, paginating, or when the
    # joined groups are split across query chunks (duplicating their link rows).
    for filters in (
        {'location': LOCATION_ETHEREUM},
        {'location': LOCATION_KRAKEN, 'asset': A_ETH.identifier},
        {'location': LOCATION_KRAKEN, 'asset': A_BAT.identifier},
        {'asset': A_BAT.identifier},
        {'limit': 1, 'offset': 0},
    ):
        filtered_result = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': True} | filters,
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert filtered_result['entries_found'] == filtered_result['entries_total'] == 1
        assert [x['grouped_events_num'] for x in filtered_result['entries']] == [5]

    # Paginating past the single joined group must not emit a duplicate row for the second movement
    page2 = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True, 'limit': 1, 'offset': 1},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert page2['entries_found'] == 1
    assert page2['entries_total'] == 1
    assert page2['entries'] == []

    with patch(
        'rotkehlchen.db.history_events.get_query_chunks',
        new=partial(get_query_chunks, chunk_size=1),
    ):
        result = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': True},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
    assert result['entries_total'] == 1
    assert [x['grouped_events_num'] for x in result['entries']] == [5]

    # Expanding the group returns all its events, with one subgroup per matched pair
    for group_identifiers in (
        [joined_group_id],
        [eth_deposit.group_identifier],
        [bat_deposit.group_identifier],
        [gas_event.group_identifier],
    ):
        entries = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': False, 'group_identifiers': group_identifiers},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )['entries']
        assert len(entries) == 3
        assert entries[0]['entry']['identifier'] == gas_event.identifier
        assert [[x['entry']['identifier'] for x in sublist] for sublist in entries[1:]] == [
            [eth_send.identifier, eth_deposit.identifier],
            [bat_send.identifier, bat_deposit.identifier],
        ]
        assert all(
            x['entry']['group_identifier'] == joined_group_id
            for x in (entries[0], *entries[1], *entries[2])
        )


@pytest.mark.parametrize('insert_later_deposit_first', [False, True])
def test_get_history_events_with_two_movements_matched_in_one_tx_pagination(
        rotkehlchen_api_server: APIServer,
        insert_later_deposit_first: bool,
) -> None:
    """Pagination across two movements matched to one transaction with an intervening event
    between their timestamps must not duplicate the joined group across pages, must keep
    entries_total constant across pages and filters, and must place the joined group at the
    latest movement's timestamp regardless of insertion order.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    eth_deposit = AssetMovement(
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1500000060000),
        asset=A_ETH,
        amount=FVal('0.5'),
        unique_id='1',
    )
    middle_event = HistoryEvent(
        group_identifier='middle_group',
        sequence_index=0,
        location=LOCATION_EXTERNAL,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        timestamp=TimestampMS(1500000090000),
        asset=A_BTC,
        amount=FVal('0.01'),
    )
    bat_deposit = AssetMovement(
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=TimestampMS(1500000120000),
        asset=A_BAT,
        amount=FVal('100'),
        unique_id='2',
    )
    tail_events = (
        [bat_deposit, middle_event, eth_deposit]
        if insert_later_deposit_first else
        [eth_deposit, middle_event, bat_deposit]
    )
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=(tx_ref := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.001'),
                location_label=(user_address := make_evm_address()),
                counterparty=CPT_GAS,
            ), EvmEvent(
                tx_ref=tx_ref,
                sequence_index=1,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=user_address,
            ), EvmEvent(
                tx_ref=tx_ref,
                sequence_index=2,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('100'),
                location_label=user_address,
            ), *tail_events],
        )

    match_asset_movements(database=rotki.data.db)

    expected_joined_group_id = bat_deposit.group_identifier

    # 2 logical groups: the joined group (placed at bat_deposit's latest timestamp)
    # followed by middle_event. entries_found and entries_total must stay (2, 2) on every page.
    all_group_ids: list[str] = []
    for offset in range(3):
        page = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': True, 'limit': 1, 'offset': offset},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert page['entries_found'] == 2, f'wrong entries_found at offset={offset}'
        assert page['entries_total'] == 2, f'wrong entries_total at offset={offset}'
        if offset == 2:
            assert page['entries'] == []
            continue

        assert len(page['entries']) == 1, f'wrong page size at offset={offset}'
        if offset == 0:
            assert page['entries'][0]['grouped_events_num'] == 5
            assert page['entries'][0]['entry']['timestamp'] == bat_deposit.timestamp
        all_group_ids.append(page['entries'][0]['entry']['group_identifier'])

    assert all_group_ids == [expected_joined_group_id, middle_event.group_identifier]
    assert dbevents.get_history_event_group_position(
        group_identifier=expected_joined_group_id,
        filter_query=HistoryEventFilterQuery.make(),
    ) == 0

    # Filtering by location=kraken matches both movements; only one logical group must exist
    # and entries_total must still report all 2 logical groups in the DB.
    kraken_page0 = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': True,
                'location': LOCATION_KRAKEN,
                'limit': 1,
                'offset': 0,
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert kraken_page0['entries_found'] == 1
    assert kraken_page0['entries_total'] == 2
    assert [x['grouped_events_num'] for x in kraken_page0['entries']] == [5]
    kraken_page1 = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': True,
                'location': LOCATION_KRAKEN,
                'limit': 1,
                'offset': 1,
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert kraken_page1['entries_found'] == 1
    assert kraken_page1['entries_total'] == 2
    assert kraken_page1['entries'] == []

    # Filtering to only the unrelated event must still report entries_total == 2.
    external_only = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': True,
                'location': LOCATION_EXTERNAL,
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert external_only['entries_found'] == 1
    assert external_only['entries_total'] == 2


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('eth_time', [1, 3, 5])
def test_overlapping_matched_movements(
        rotkehlchen_api_server: APIServer,
        eth_time: int,
) -> None:
    """The first two transactions fund one ETH deposit. The first and third fund
    a BAT deposit, and the second also funds a separate BAT deposit. Paginating
    from either side must expose all eight events exactly once.
    """
    events_db = DBHistoryEvents(rotkehlchen_api_server.rest_api.rotkehlchen.data.db)
    sender = make_evm_address()
    events: list[HistoryBaseEntry] = []
    for amount, assets in ((1, (A_ETH, A_BAT)), (2, (A_ETH, A_BAT)), (3, (A_BAT,))):
        tx_ref = make_evm_tx_hash()
        for index, asset in enumerate(assets):
            events.append(EvmEvent(
                identifier=len(events) + 1,
                tx_ref=tx_ref,
                sequence_index=index,
                timestamp=TimestampMS(1500000000000 + amount * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=asset,
                amount=FVal(amount),
                location_label=sender,
            ))

    for identifier, asset, amount, delay in (
        (6, A_ETH, 3, eth_time), (7, A_BAT, 4, 4), (8, A_BAT, 2, 2),
    ):
        events.append(AssetMovement(
            identifier=identifier,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1500000100000 + delay * 1000),
            asset=asset,
            amount=FVal(amount),
            unique_id=str(identifier),
        ))
    with events_db.db.conn.write_ctx() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=events)

    for movement, matches in ((6, [1, 3]), (7, [2, 5]), (8, [4])):
        assert_simple_ok_response(requests.put(
            url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
            json={'asset_movement': movement, 'matched_events': matches},
        ))

    url = api_url_for(rotkehlchen_api_server, 'historyeventresource')
    expected_header = events[5 if eth_time > 4 else 6]
    for filters in ({}, {'location': LOCATION_ETHEREUM}, {'location': LOCATION_KRAKEN}):
        for offset in (0, 1):
            page = assert_proper_response_with_result(
                response=requests.post(url, json={
                    'aggregate_by_group_ids': True, 'limit': 1, 'offset': offset, **filters,
                }),
                rotkehlchen_api_server=rotkehlchen_api_server,
            )
            assert page['entries_found'] == page['entries_total'] == 1
            if offset == 1:
                assert page['entries'] == []
                continue

            header, = page['entries']
            assert header['grouped_events_num'] == 8
            assert header['entry']['group_identifier'] == expected_header.group_identifier
            assert header['entry']['identifier'] == expected_header.identifier

    details = assert_proper_response_with_result(
        response=requests.post(url, json={
            'aggregate_by_group_ids': False,
            'group_identifiers': [expected_header.group_identifier],
        }),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert sorted(
        sorted(entry['entry']['identifier'] for entry in pair) for pair in details['entries']
    ) == [[1, 3, 6], [2, 5, 7], [4, 8]]


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_mixed_deposit_pagination(rotkehlchen_api_server: APIServer) -> None:
    """A withdrawal can be both a movement and one of the inputs to a deposit."""
    events_db = DBHistoryEvents(rotkehlchen_api_server.rest_api.rotkehlchen.data.db)
    with events_db.db.conn.write_ctx() as cursor:
        events_db.add_history_events(write_cursor=cursor, history=[AssetMovement(
            identifier=1,
            location=LOCATION_COINBASE,
            event_subtype=HistoryEventSubType.SPEND,
            timestamp=TimestampMS(1500000001000),
            asset=A_ETH,
            amount=FVal(2),
            unique_id='withdrawal',
        ), EvmEvent(
            identifier=2,
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(1500000000000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(1),
            location_label=make_evm_address(),
        ), AssetMovement(
            identifier=3,
            location=LOCATION_KRAKEN,
            event_subtype=HistoryEventSubType.RECEIVE,
            timestamp=TimestampMS(1500000100000),
            asset=A_ETH,
            amount=FVal(3),
            unique_id='deposit',
        )])

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': 3, 'matched_events': [1, 2]},
    ))
    url = api_url_for(rotkehlchen_api_server, 'historyeventresource')
    for identifiers in ([1, 2, 3], [1, 2], [2, 3], [1]):
        page = assert_proper_response_with_result(
            response=requests.post(url, json={
                'aggregate_by_group_ids': True, 'identifiers': identifiers, 'limit': 1,
            }),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert page['entries_found'] == page['entries_total'] == 1
        entry, = page['entries']
        assert entry['grouped_events_num'] == 3
        assert events_db.get_history_event_group_position(
            group_identifier=(header := entry['entry']['group_identifier']),
            filter_query=HistoryEventFilterQuery.make(),
        ) == 0

    details = assert_proper_response_with_result(
        response=requests.post(url, json={
            'aggregate_by_group_ids': False, 'group_identifiers': [header],
        }),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    pair, = details['entries']
    assert sorted(event['entry']['identifier'] for event in pair) == [1, 2, 3]


def test_get_history_events_equal_timestamp_same_tx_movements_and_single_pair_counts(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Two movements with identical timestamps matched to one transaction must still collapse
    to a single pagination slot via tie-breaker, and entries_total must remain constant across
    pages even when a page only contains an unrelated event.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                identifier=1,
                tx_ref=(tx_ref := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=(user_address := make_evm_address()),
            ), EvmEvent(
                identifier=2,
                tx_ref=tx_ref,
                sequence_index=1,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('100'),
                location_label=user_address,
            ), AssetMovement(
                identifier=3,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=(same_ts := TimestampMS(1500000060000)),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='eq1',
            ), AssetMovement(
                identifier=4,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=same_ts,
                asset=A_BAT,
                amount=FVal('100'),
                unique_id='eq2',
            ), HistoryEvent(
                identifier=5,
                group_identifier='newer_unrelated',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1500000120000),
                asset=A_BTC,
                amount=FVal('0.01'),
            )],
        )

    match_asset_movements(database=rotki.data.db)

    for offset, expected_len in ((0, 1), (1, 1), (2, 0)):
        page = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': True, 'limit': 1, 'offset': offset},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert page['entries_found'] == 2
        assert page['entries_total'] == 2
        assert len(page['entries']) == expected_len
        if offset == 1:
            assert page['entries'][0]['grouped_events_num'] == 4
            assert dbevents.get_history_event_group_position(
                group_identifier=page['entries'][0]['entry']['group_identifier'],
                filter_query=HistoryEventFilterQuery.make(),
            ) == 1


def test_matched_movement_exclusion_query_plan_and_reduction_cache(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Aggregated history queries must not emit correlated subqueries for matched movement
    exclusion, and get_matched_joined_group_reduction must invalidate its cache on DB writes.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert dbevents.get_matched_joined_group_reduction(cursor=cursor) == 0
        for filter_query in (
            HistoryEventFilterQuery.make(),
            HistoryEventFilterQuery.make(location=LOCATION_KRAKEN),
        ):
            for sql, bindings in (
                dbevents._create_history_events_query(
                    filter_query=filter_query,
                    entries_limit=None,
                    aggregate_by_group_ids=True,
                ),
                dbevents._create_history_events_count_query(
                    filter_query=filter_query,
                    entries_limit=None,
                    aggregate_by_group_ids=True,
                ),
            ):
                plan_lines = [
                    row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {sql}', bindings)
                ]
                assert not any('CORRELATED' in line for line in plan_lines), plan_lines

    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                identifier=1,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1500000000000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=make_evm_address(),
            ), AssetMovement(
                identifier=2,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1500000060000),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='cache_test',
            )],
        )
    match_asset_movements(database=rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert dbevents.get_matched_joined_group_reduction(cursor=cursor) == 1
        assert dbevents.get_matched_joined_group_reduction(cursor=cursor) == 1  # cached hit


def test_get_history_events_with_two_withdrawals_with_fees_matched_in_one_tx(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Two exchange withdrawals with fee legs (and an exchange adjustment) matched to one
    EVM receive transaction must split into one subgroup per withdrawal rather than collapsing
    into a single merged sublist.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(eth_withdrawal := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000000),
                asset=A_ETH,
                amount=FVal('0.5'),
                unique_id='w1',
            )), (eth_withdrawal_fee := AssetMovement(
                identifier=2,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=eth_withdrawal.timestamp,
                asset=A_ETH,
                amount=FVal('0.001'),
                unique_id='w1',
            )), (bat_withdrawal := AssetMovement(
                identifier=3,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000001000),
                asset=A_BAT,
                amount=FVal('100'),
                unique_id='w2',
            )), (bat_withdrawal_fee := AssetMovement(
                identifier=4,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.FEE,
                timestamp=bat_withdrawal.timestamp,
                asset=A_BAT,
                amount=FVal('1'),
                unique_id='w2',
            )), (gas_event := EvmEvent(
                identifier=5,
                tx_ref=(tx_ref := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=TimestampMS(1500000060000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=FVal('0.001'),
                location_label=(user_address := make_evm_address()),
                counterparty=CPT_GAS,
            )), (eth_receive := EvmEvent(
                identifier=6,
                tx_ref=tx_ref,
                sequence_index=1,
                timestamp=TimestampMS(1500000060000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.5'),
                location_label=user_address,
            )), (bat_receive := EvmEvent(
                identifier=7,
                tx_ref=tx_ref,
                sequence_index=2,
                timestamp=TimestampMS(1500000060000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('99.99'),  # slight diff triggers an EXCHANGE_ADJUSTMENT on w2
                location_label=user_address,
            ))],
        )

    match_asset_movements(database=rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        adjustments = dbevents.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                event_types=[HistoryEventType.EXCHANGE_ADJUSTMENT],
            ),
        )
    assert len(adjustments) == 1
    bat_adjustment = adjustments[0]

    # Aggregated view returns 1 joined group covering all 8 events (7 initial + 1 adjustment)
    agg = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert agg['entries_found'] == agg['entries_total'] == 1
    assert len(agg['entries']) == 1
    assert agg['entries'][0]['grouped_events_num'] == 8
    joined_group_id = agg['entries'][0]['entry']['group_identifier']

    # Expanding the group splits into gas_event + one subgroup per withdrawal (including fee & adj)
    entries = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': False, 'group_identifiers': [joined_group_id]},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    assert len(entries) == 3
    assert entries[0]['entry']['identifier'] == gas_event.identifier
    assert [[x['entry']['identifier'] for x in sublist] for sublist in entries[1:]] == [
        [eth_withdrawal.identifier, eth_withdrawal_fee.identifier, eth_receive.identifier],
        [
            bat_withdrawal.identifier,
            bat_withdrawal_fee.identifier,
            bat_adjustment.identifier,
            bat_receive.identifier,
        ],
    ]
    assert all(
        x['entry']['group_identifier'] == joined_group_id
        for x in (entries[0], *entries[1], *entries[2])
    )


def test_split_matched_group_ambiguous_group_falls_back_to_merged() -> None:
    """An unlinked event sharing actual_group_identifier with linked events from multiple
    pairs cannot be unambiguously attributed and must fall back to the merged sublist.
    """
    matched_events_group = [
        {'entry': {
            'identifier': 1,
            'actual_group_identifier': 'mov_1',
            'event_type': HistoryEventType.EXCHANGE_TRANSFER.serialize(),
            'event_subtype': HistoryEventSubType.SPEND.serialize(),
        }},
        {'entry': {
            'identifier': 2,
            'actual_group_identifier': 'mov_2',
            'event_type': HistoryEventType.EXCHANGE_TRANSFER.serialize(),
            'event_subtype': HistoryEventSubType.SPEND.serialize(),
        }},
        {'entry': {
            'identifier': 3,
            'actual_group_identifier': 'shared_tx',
            'event_type': HistoryEventType.EXCHANGE_TRANSFER.serialize(),
            'event_subtype': HistoryEventSubType.RECEIVE.serialize(),
        }},
        {'entry': {
            'identifier': 4,
            'actual_group_identifier': 'shared_tx',
            'event_type': HistoryEventType.EXCHANGE_TRANSFER.serialize(),
            'event_subtype': HistoryEventSubType.RECEIVE.serialize(),
        }},
        {'entry': {
            'identifier': 5,  # unlinked event inside the ambiguous shared_tx group
            'actual_group_identifier': 'shared_tx',
            'event_type': HistoryEventType.EXCHANGE_ADJUSTMENT.serialize(),
            'event_subtype': HistoryEventSubType.RECEIVE.serialize(),
        }},
    ]
    result = _split_matched_group(
        matched_events_group=matched_events_group,
        event_to_pair={1: 1, 3: 1, 2: 2, 4: 2},
    )
    assert len(result) == 1
    assert [x['entry']['identifier'] for x in result[0]] == [1, 2, 3, 4, 5]


def test_coinbase_chain_two_groups(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Regression reproducer for Coinbase/CoinbasePro/EVM chain grouping with ignores."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(coinbase_deposit := AssetMovement(
                identifier=1,  # oldest
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.RECEIVE,
                timestamp=TimestampMS(1700000000000),
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='cb_deposit_1',
                location_label='Coinbase 1',
                notes='Transfer funds from CoinbasePro',
            )), (coinbasepro_withdrawal := AssetMovement(
                identifier=2,
                location=LOCATION_COINBASEPRO,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700000001000),
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='cbpro_withdrawal_1',
                location_label='Coinbase Pro 1',
                notes='Withdraw 5.49 from Coinbase Pro',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash := make_evm_tx_hash()),
                    address=make_evm_address(),
                ),
            )), (coinbase_withdrawal := AssetMovement(
                identifier=3,
                location=LOCATION_COINBASE,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1700000002000),
                asset=A_BAT,
                amount=FVal('5.49'),
                unique_id='cb_withdrawal_1',
                location_label='Coinbase 1',
                notes='Withdraw 5.49 BAT from Coinbase',
                extra_data=AssetMovementExtraData(
                    transaction_id=str(tx_hash)[2:],  # same hash but without 0x prefix
                    address=make_evm_address(),
                ),
            )), (evm_receive := EvmEvent(
                identifier=4,  # newest
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(1700000003000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_BAT,
                amount=FVal('5.49'),
                location_label=make_evm_address(),
            ))],
        )

    match_asset_movements(database=rotki.data.db)

    with rotki.data.db.conn.read_ctx() as cursor:
        links = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
            (HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),),
        ).fetchall()

    assert coinbase_deposit.identifier is not None
    assert coinbasepro_withdrawal.identifier is not None
    assert coinbase_withdrawal.identifier is not None
    assert evm_receive.identifier is not None
    logical_matches = {tuple(sorted(link)) for link in links}
    assert logical_matches == {
        tuple(sorted((coinbase_withdrawal.identifier, evm_receive.identifier))),
    }

    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={
                'aggregate_by_group_ids': True,
                'group_identifiers': [
                    coinbase_deposit.group_identifier,
                    coinbasepro_withdrawal.group_identifier,
                    coinbase_withdrawal.group_identifier,
                    evm_receive.group_identifier,
                ],
            },
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result['entries_found'] == 3
    assert len(result['entries']) == 3


def test_group_header_event(rotkehlchen_api_server: APIServer) -> None:
    """Test that we get the asset movement as the header event even when filtering for an
    adjustment event or an evm event in the same tx other than the matched event.
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    events_db = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        events_db.add_history_events(
            write_cursor=write_cursor,
            history=[(movement_event := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1520000000000),
                asset=A_BTC,
                amount=FVal('0.2'),
                unique_id='xyz',
                location_label='Kraken 1',
            )), EvmEvent(
                identifier=(other_evm_event_id := 2),
                tx_ref=(tx_hash := make_evm_tx_hash()),
                sequence_index=0,
                timestamp=movement_event.timestamp,
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.001'),
                location_label=make_evm_address(),
            ), EvmEvent(
                identifier=3,
                tx_ref=tx_hash,
                sequence_index=1,
                timestamp=movement_event.timestamp,
                location=LOCATION_ARBITRUM_ONE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=movement_event.asset,
                amount=FVal('0.19999'),
                location_label=make_evm_address(),
            )],
        )

    match_asset_movements(database=rotki.data.db)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert len(events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                event_types=[HistoryEventType.EXCHANGE_ADJUSTMENT],
            ),
        )) == 1

    for filters in (
        {'event_types': [HistoryEventType.EXCHANGE_ADJUSTMENT.serialize()]},
        {'identifiers': [other_evm_event_id]},
    ):
        assert len(result := assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={**filters, 'aggregate_by_group_ids': True},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )['entries']) == 1
        assert result[0]['entry']['entry_type'] == HistoryBaseEntryType.ASSET_MOVEMENT_EVENT.serialize()  # noqa: E501

    # Also verify the non-aggregated view: the adjustment event should appear inside the matched
    # group sublist, not as a standalone entry.
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': False},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )['entries']
    assert len(result) == 2  # other evm event + matched group sublist
    sublists = [entry for entry in result if isinstance(entry, list)]
    assert len(sublists) == 1
    sublist = sublists[0]
    assert len(sublist) == 3  # movement + matched event + adjustment
    assert any(
        x['entry']['event_type'] == HistoryEventType.EXCHANGE_ADJUSTMENT.serialize()
        for x in sublist
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_history_events_with_matched_asset_movements_pagination_no_duplicates(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Regression test for matched movement groups duplicating across adjacent pages.

    The non-movement side of matched groups is excluded at the SQL level via a conditional
    NOT IN subquery so each matched pair occupies a single pagination slot. Tests that:
    - paginating one-by-one never produces duplicate groups
    - entries_found reflects logical groups (matched pairs count as one)
    - filtering by a location that only the non-movement side matches still shows results
    - filtering by a location that only the movement side matches works correctly
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    dbevents = DBHistoryEvents(rotki.data.db)
    with rotki.data.db.conn.write_ctx() as write_cursor:
        dbevents.add_history_events(
            write_cursor=write_cursor,
            history=[(movement := AssetMovement(
                identifier=1,
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                timestamp=TimestampMS(1500000000000),
                asset=A_ETH,
                amount=FVal('0.1'),
                unique_id='1',
                location_label='Kraken 1',
            )), (matched_event := EvmEvent(
                identifier=2,
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(1500000000002),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('0.1'),
                location_label=make_evm_address(),
            )), (older_event := HistoryEvent(
                identifier=3,
                group_identifier='older_group',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1500000000000 - HOUR_IN_MILLISECONDS),
                asset=A_BTC,
                amount=FVal('0.01'),
            )), HistoryEvent(
                identifier=4,
                group_identifier='oldest_group',
                sequence_index=0,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                timestamp=TimestampMS(1500000000000 - 2 * HOUR_IN_MILLISECONDS),
                asset=A_BTC,
                amount=FVal('0.02'),
            )],
        )

    assert_simple_ok_response(requests.put(
        url=api_url_for(rotkehlchen_api_server, 'matchassetmovementsresource'),
        json={'asset_movement': movement.identifier, 'matched_events': [matched_event.identifier]},
    ))

    # 4 events / 4 SQL groups, but 3 logical groups (matched pair = 1).
    # Paginate one-by-one: entries_found must be 3 on every page with no duplicates.
    all_group_ids: list[str] = []
    for offset in range(3):
        result = assert_proper_response_with_result(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historyeventresource'),
                json={'aggregate_by_group_ids': True, 'limit': 1, 'offset': offset},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        )
        assert result['entries_found'] == 3, f'wrong entries_found at offset={offset}'
        assert len(result['entries']) == 1, f'wrong page size at offset={offset}'
        all_group_ids.append(result['entries'][0]['entry']['group_identifier'])

    assert len(all_group_ids) == len(set(all_group_ids)), 'duplicate groups across pages'
    assert all_group_ids[0] == movement.group_identifier
    assert all_group_ids[1] == older_event.group_identifier

    # Filter by location=ethereum. The movement (location=kraken) doesn't pass the filter,
    # so the EvmEvent side must NOT be excluded. It stays visible as the entry point.
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True, 'location': LOCATION_ETHEREUM},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result['entries_found'] == 1
    assert len(result['entries']) == 1
    assert result['entries'][0]['entry']['group_identifier'] == movement.group_identifier

    # Filter by location=kraken. The movement matches, so the EvmEvent side IS excluded.
    result = assert_proper_response_with_result(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'historyeventresource'),
            json={'aggregate_by_group_ids': True, 'location': LOCATION_KRAKEN},
        ),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert result['entries_found'] == 1
    assert len(result['entries']) == 1
    assert result['entries'][0]['entry']['group_identifier'] == movement.group_identifier


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_trigger_matching_task(rotkehlchen_api_server: APIServer) -> None:
    """Test that triggering matching task requires capability and calls processing when allowed."""
    with (
        patch('rotkehlchen.api.rest.has_premium_capability', return_value=False),
        patch('rotkehlchen.api.rest.process_asset_movements') as match_mock,
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={
                'async_query': True,
                'task': TaskName.ASSET_MOVEMENT_MATCHING.serialize(),
            },
        )
        outcome = wait_for_async_task(
            server=rotkehlchen_api_server,
            task_id=assert_ok_async_response(response),
        )
        assert_error_async_response(
            response_data=outcome,
            contained_in_msg='not available for your current premium tier',
            status_code=HTTPStatus.FORBIDDEN,
        )
        assert match_mock.call_count == 0

    with (
        patch('rotkehlchen.api.rest.has_premium_capability', return_value=True),
        patch('rotkehlchen.api.rest.process_asset_movements') as match_mock,
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={
                'async_query': False,
                'task': TaskName.ASSET_MOVEMENT_MATCHING.serialize(),
            },
        )
        assert_simple_ok_response(response)
        assert match_mock.call_count == 1
        assert match_mock.call_args.kwargs['should_auto_match'] is True


def test_scheduler_endpoint(rotkehlchen_api_server: APIServer) -> None:
    """Test that the scheduler endpoint can enable and disable the task scheduler."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    assert rotki.task_manager is not None

    for enabled in (True, False):
        assert assert_proper_response_with_result(
            response=requests.put(
                api_url_for(rotkehlchen_api_server, 'schedulerresource'),
                json={'enabled': enabled},
            ),
            rotkehlchen_api_server=rotkehlchen_api_server,
        ) == {'enabled': enabled}
        assert rotki.task_manager.should_schedule is enabled
