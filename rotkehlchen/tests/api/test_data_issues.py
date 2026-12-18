from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_ETH2, A_GLM
from rotkehlchen.db.filtering import DataIssuesFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import HistoricalOracleState, PriceHistorian
from rotkehlchen.history.types import HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.types import CostBasisMethod, Price, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now

pytestmark = pytest.mark.accounting_update

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.locations.types import LocationIdentifier


@pytest.mark.parametrize('can_schedule', [False, True])
def test_trigger_data_issue_remediation(
        rotkehlchen_api_server: APIServer,
        can_schedule: bool,
) -> None:
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    with patch.object(
        task_manager,
        'trigger_data_issue_remediation',
        return_value=can_schedule,
    ) as schedule:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={'task': 'data_issue_remediation', 'async_query': False},
        )
    schedule.assert_called_once_with()
    if can_schedule:
        assert assert_proper_sync_response_with_result(response) is True
    else:
        assert_error_response(
            response,
            contained_in_msg='Data issue remediation cannot start',
            status_code=HTTPStatus.CONFLICT,
        )


@pytest.mark.parametrize('can_schedule', [False, True])
def test_trigger_current_balance_detection(
        rotkehlchen_api_server: APIServer,
        can_schedule: bool,
) -> None:
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    with patch.object(
        task_manager,
        'trigger_current_balance_detection',
        return_value=[] if can_schedule else None,
    ) as schedule:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={'task': 'current_balance_detection', 'async_query': False},
        )
    schedule.assert_called_once_with()
    if can_schedule:
        assert assert_proper_sync_response_with_result(response) is True
    else:
        assert_error_response(
            response,
            contained_in_msg='Current balance detection cannot start',
            status_code=HTTPStatus.CONFLICT,
        )


def _write_issue(
        server: APIServer,
        event_identifier: int = 1,
        kind: IssueKind = IssueKind.NEGATIVE_BALANCE,
        state: IssueState = IssueState.OPEN,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: str = '0x0000000000000000000000000000000000000001',
        asset: str = 'ETH',
        ts_start: int = 1_000_000,
        ts_end: int | None = None,
) -> int:
    manager = DataIssuesManager(server.rest_api.rotkehlchen.data.db)
    issue_id = manager.write_issue(
        kind,
        location=location,
        location_label=location_label,
        protocol=None,
        asset=asset,
        payload={
            'block_number': 1,
            'event_identifier': event_identifier,
            'reason': 'archive_node_unavailable',
        } if kind == IssueKind.REBASING_TOKEN else {
            'event_identifier': event_identifier,
            'in_memory_negative_amount': '-1',
            'derived_balance_before_event': '1',
        },
        ts_start=ts_start,
        ts_end=ts_start if ts_end is None else ts_end,
    )
    if state == IssueState.AUTO_REMEDIATING:
        manager.update_state(issue_id, IssueState.AUTO_REMEDIATING, attempt={'step': 1})
    elif state == IssueState.UNRESOLVED:
        manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
        manager.update_state(issue_id, IssueState.UNRESOLVED)
    elif state == IssueState.RESOLVED:
        manager.resolve_manually(issue_id, note='done')
    elif state == IssueState.DISMISSED:
        manager.dismiss(issue_id)

    return issue_id


def test_data_issues_list_detail_and_pagination(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    group_identifier = 'negative-balance-group'
    with database.user_write() as write_cursor:
        event_identifier = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=group_identifier,
                sequence_index=0,
                timestamp=TimestampMS(1_000_000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=ONE,
            ),
        )
    assert event_identifier is not None

    first_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=event_identifier,
        ts_start=1_000_000,
    )
    _write_issue(
        rotkehlchen_api_server,
        event_identifier=2,
        state=IssueState.RESOLVED,
        asset='BTC',
        ts_start=2_000_000,
    )
    third_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=3,
        state=IssueState.UNRESOLVED,
        location=LOCATION_OPTIMISM,
        location_label='0x0000000000000000000000000000000000000002',
        ts_start=3_000_000,
    )

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
    ))
    assert result['entries_found'] == 2  # resolved is terminal and filtered out by default
    assert result['entries_limit'] == -1
    assert [entry['id'] for entry in result['entries']] == [third_id, first_id]
    assert [entry['group_identifier'] for entry in result['entries']] == [
        None,
        group_identifier,
    ]

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        json={'limit': 1, 'offset': 1},
    ))
    assert result['entries_found'] == 2
    assert result['entries_limit'] == -1
    assert [entry['id'] for entry in result['entries']] == [first_id]
    assert result['entries'][0]['group_identifier'] == group_identifier

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        json={
            'state': ['unresolved'],
            'kind': ['negative_balance'],
            'location': 'optimism',
            'location_label': '0x0000000000000000000000000000000000000002',
            'asset': 'ETH',
            'from_timestamp': 2500,
            'to_timestamp': 3500,
        },
    ))
    assert result['entries_found'] == 1
    assert result['entries'][0]['id'] == third_id

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        json={'asset': 'BTC'},
    ))
    assert result['entries_found'] == 0
    assert result['entries'] == []

    assert_error_response(
        response=requests.get(
            api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
            json={'from_timestamp': 3000, 'to_timestamp': 2000},
        ),
        contained_in_msg='from_timestamp must be less than or equal to to_timestamp',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissueresource', issue_id=first_id),
    ))
    assert result['event_identifier'] == event_identifier
    assert result['payload']['event_identifier'] == event_identifier
    assert result['group_identifier'] == group_identifier
    assert result['protocol'] is None
    assert result['auto_remediation_attempts'] == []
    assert result['suggested_actions'] == []

    assert_error_response(
        response=requests.get(api_url_for(
            rotkehlchen_api_server,
            'dataissueresource',
            issue_id=999,
        )),
        contained_in_msg='Data issue with id 999 not found',
        status_code=HTTPStatus.NOT_FOUND,
    )


def test_data_issue_write_endpoints(rotkehlchen_api_server: APIServer) -> None:
    issue_id = _write_issue(rotkehlchen_api_server)

    result = assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuedismissresource',
        issue_id=issue_id,
    )))
    assert result['state'] == 'dismissed'

    assert_error_response(
        response=requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'dataissueresolvemanuallyresource',
                issue_id=issue_id,
            ),
            json={'note': 'nope'},
        ),
        contained_in_msg='Current state is dismissed',
        status_code=HTTPStatus.CONFLICT,
    )
    assert_error_response(
        response=requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=issue_id,
        )),
        contained_in_msg='Auto-remediation is not supported for negative_balance data issues',
        status_code=HTTPStatus.CONFLICT,
    )
    assert_error_response(
        response=requests.patch(api_url_for(
            rotkehlchen_api_server,
            'dataissuedismissresource',
            issue_id=999,
        )),
        contained_in_msg='Data issue with id 999 not found',
        status_code=HTTPStatus.NOT_FOUND,
    )

    issue_id = _write_issue(rotkehlchen_api_server, event_identifier=2)
    result = assert_proper_sync_response_with_result(requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'dataissueresolvemanuallyresource',
            issue_id=issue_id,
        ),
        json={'note': 'fixed'},
    ))
    assert result['state'] == 'resolved'
    assert result['payload']['resolution'] == {'manual': True, 'note': 'fixed'}

    assert_error_response(
        response=requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'dataissueresolvemanuallyresource',
                issue_id=issue_id,
            ),
            json={'note': 'updated'},
        ),
        contained_in_msg='Cannot resolve an already resolved data issue',
        status_code=HTTPStatus.CONFLICT,
    )

    assert_error_response(
        response=requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=issue_id,
        )),
        contained_in_msg='Auto-remediation is not supported for negative_balance data issues',
        status_code=HTTPStatus.CONFLICT,
    )

    rebasing_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=4,
        kind=IssueKind.REBASING_TOKEN,
    )
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    with patch.object(
        task_manager,
        'retry_data_issue_auto_remediation',
        return_value=True,
    ) as retry_task:
        result = assert_proper_sync_response_with_result(requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=rebasing_issue_id,
        )))
        assert result['state'] == 'auto_remediating'
        retry_task.assert_called_once_with(
            issue_id=rebasing_issue_id,
            from_ts=TimestampMS(1_000_000),
            kind=IssueKind.REBASING_TOKEN,
        )

        result = assert_proper_sync_response_with_result(requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=rebasing_issue_id,
        )))
        assert result['state'] == 'auto_remediating'
        retry_task.assert_called_once()

    busy_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=5,
        kind=IssueKind.REBASING_TOKEN,
    )
    with patch.object(
        task_manager,
        'retry_data_issue_auto_remediation',
        return_value=False,
    ):
        assert_error_response(
            response=requests.post(api_url_for(
                rotkehlchen_api_server,
                'dataissueretryautoremediationresource',
                issue_id=busy_issue_id,
            )),
            contained_in_msg='Historical balance processing is already running',
            status_code=HTTPStatus.CONFLICT,
        )
    busy_issue = DataIssuesManager(
        rotkehlchen_api_server.rest_api.rotkehlchen.data.db,
    ).get_issue(busy_issue_id)
    assert busy_issue.state == IssueState.UNRESOLVED
    assert busy_issue.auto_remediation_attempts[0]['reason'] == 'processing_already_running'

    resolved_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=3,
        state=IssueState.RESOLVED,
    )
    result = assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuedismissresource',
        issue_id=resolved_issue_id,
    )))
    assert result['state'] == 'dismissed'
    assert result['resolved_at'] is None
    assert 'resolution' not in result['payload']

    assert_error_response(
        response=requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=999,
        )),
        contained_in_msg='Data issue with id 999 not found',
        status_code=HTTPStatus.NOT_FOUND,
    )


def test_pnl_data_issues_actions_confirm_filter_reopen_and_retry(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    manager = DataIssuesManager(database)

    missing_price_id = manager.write_issue(
        IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 11,
            'group_identifier': 'grp-price',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'spend',
        },
        ts_start=1_700_000_000_000,
        ts_end=1_700_000_000_000,
    )
    missing_basis_id = manager.write_issue(
        IssueKind.MISSING_COST_BASIS,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 12,
            'group_identifier': 'grp-basis',
            'requested_amount': '2',
            'covered_amount': '0.5',
            'uncovered_amount': '1.5',
            'fallback_basis': '0',
        },
        ts_start=1_700_001_000_000,
        ts_end=1_700_001_000_000,
    )
    incomplete_swap_id = manager.write_issue(
        IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 13,
            'group_identifier': 'grp-swap',
            'event_identifiers': [13, 14],
            'present_legs': [{
                'event_identifier': 13,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['SPAM'],
        },
        ts_start=1_700_002_000_000,
        ts_end=1_700_002_000_000,
    )
    unmatched_cex_id = manager.write_issue(
        IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
        location=LOCATION_ETHEREUM,
        location_label='kraken',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 15,
            'group_identifier': 'grp-cex',
            'subtype': 'spend',
            'amount': '3',
        },
        ts_start=1_700_003_000_000,
        ts_end=1_700_003_000_000,
    )

    # Top-level event_identifier, payload-fallback group_identifier, and suggested_actions
    listed = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
    ))
    by_id = {entry['id']: entry for entry in listed['entries']}
    assert by_id[missing_price_id]['event_identifier'] == 11
    assert by_id[missing_price_id]['group_identifier'] == 'grp-price'
    assert [a['action'] for a in by_id[missing_price_id]['suggested_actions']] == [
        'set_manual_price', 'ignore_asset', 'ignore_action',
    ]
    assert [a['action'] for a in by_id[missing_basis_id]['suggested_actions']] == [
        'add_acquisition', 'match_transfer', 'confirm_zero_basis',
    ]
    basis_actions = {a['action']: a for a in by_id[missing_basis_id]['suggested_actions']}
    assert basis_actions['add_acquisition']['params']['timestamp'] == 1_700_001_000_000
    assert basis_actions['match_transfer']['params'] == {'external': False}
    assert basis_actions['confirm_zero_basis']['params'] == {'disposition': 'confirm_zero_basis'}
    assert [a['action'] for a in by_id[incomplete_swap_id]['suggested_actions']] == [
        'ignore_group', 'unignore_asset', 'edit_event', 'dismiss_as_standalone',
    ]
    swap_actions = {a['action']: a for a in by_id[incomplete_swap_id]['suggested_actions']}
    assert swap_actions['dismiss_as_standalone']['params'] == {
        'disposition': 'dismiss_as_standalone',
    }
    assert [a['action'] for a in by_id[unmatched_cex_id]['suggested_actions']] == [
        'auto_match_exchange_transfer', 'manual_match_event', 'resolve_as_external',
    ]
    cex_actions = {a['action']: a for a in by_id[unmatched_cex_id]['suggested_actions']}
    assert cex_actions['auto_match_exchange_transfer']['params'] == {}
    assert cex_actions['manual_match_event']['params'] == {
        'asset_movement': 15,
        'external': False,
    }

    # Resolve manually with disposition -> clears suggested_actions and matches manual_only filter
    confirmed = assert_proper_sync_response_with_result(requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'dataissueresolvemanuallyresource',
            issue_id=missing_basis_id,
        ),
        json={'note': 'mined', 'disposition': 'confirm_zero_basis'},
    ))
    assert confirmed['state'] == 'resolved'
    assert confirmed['payload']['resolution'] == {
        'manual': True,
        'disposition': 'confirm_zero_basis',
        'note': 'mined',
    }
    assert confirmed['suggested_actions'] == []

    # Auto-resolved & dismissed issues must NOT appear in manual_only=true
    manager.update_state(missing_price_id, IssueState.RESOLVED)
    assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuedismissresource',
        issue_id=incomplete_swap_id,
    )))

    manual_list = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'manual_only': 'true'},
    ))
    assert manual_list['entries_found'] == 1
    assert [entry['id'] for entry in manual_list['entries']] == [missing_basis_id]

    # Reopen confirmed issue -> back to open, resolution stripped, suggested_actions restored
    reopened = assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuereopenresource',
        issue_id=missing_basis_id,
    )))
    assert reopened['state'] == 'open'
    assert reopened['resolved_at'] is None
    assert 'resolution' not in reopened['payload']
    assert [a['action'] for a in reopened['suggested_actions']] == [
        'add_acquisition', 'match_transfer', 'confirm_zero_basis',
    ]

    # Reopen dismissed issue -> back to open with suggested_actions restored
    reopened_dismissed = assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuereopenresource',
        issue_id=incomplete_swap_id,
    )))
    assert reopened_dismissed['state'] == 'open'
    assert reopened_dismissed['resolved_at'] is None
    assert [a['action'] for a in reopened_dismissed['suggested_actions']] == [
        'ignore_group', 'unignore_asset', 'edit_event', 'dismiss_as_standalone',
    ]

    # Reopen an already open issue -> 409; missing issue -> 404
    assert_error_response(
        response=requests.patch(api_url_for(
            rotkehlchen_api_server,
            'dataissuereopenresource',
            issue_id=missing_basis_id,
        )),
        contained_in_msg='Cannot reopen',
        status_code=HTTPStatus.CONFLICT,
    )
    assert_error_response(
        response=requests.patch(api_url_for(
            rotkehlchen_api_server,
            'dataissuereopenresource',
            issue_id=999,
        )),
        contained_in_msg='Data issue with id 999 not found',
        status_code=HTTPStatus.NOT_FOUND,
    )

    # Retry auto-remediation works for UNMATCHED_EXCHANGE_TRANSFER and forwards kind
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    with patch.object(
        task_manager,
        'retry_data_issue_auto_remediation',
        return_value=True,
    ) as retry_task:
        retried = assert_proper_sync_response_with_result(requests.post(api_url_for(
            rotkehlchen_api_server,
            'dataissueretryautoremediationresource',
            issue_id=unmatched_cex_id,
        )))
        assert retried['state'] == 'auto_remediating'
        retry_task.assert_called_once_with(
            issue_id=unmatched_cex_id,
            from_ts=TimestampMS(1_700_003_000_000),
            kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
        )


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_resolve_manually_rejects_invalid_and_mismatched_disposition_api(
        rotkehlchen_api_server: APIServer,
) -> None:
    """`PATCH /api/1/data_issues/<id>/resolve_manually` must reject unknown dispositions at schema
    validation and mismatched dispositions with 409 while still accepting empty/omitted disposition
    (#14.4)."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    manager = DataIssuesManager(db)
    mcb_id = manager.write_issue(
        kind=IssueKind.MISSING_COST_BASIS,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 60,
            'group_identifier': 'grp-api-mcb',
            'requested_amount': '1',
            'covered_amount': '0',
            'uncovered_amount': '1',
            'fallback_basis': '0',
        },
        ts_start=1_700_001_000_000,
        ts_end=1_700_001_000_000,
    )
    swap_id = manager.write_issue(
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': 61,
            'group_identifier': 'grp-api-swap',
            'event_identifiers': [61, 62],
            'present_legs': [{
                'event_identifier': 61,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['DAI'],
        },
        ts_start=1_700_002_000_000,
        ts_end=1_700_002_000_000,
    )

    assert_error_response(
        response=requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'dataissueresolvemanuallyresource',
                issue_id=swap_id,
            ),
            json={'disposition': 'standalone'},
        ),
        contained_in_msg='Must be one of',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert_error_response(
        response=requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'dataissueresolvemanuallyresource',
                issue_id=mcb_id,
            ),
            json={'disposition': 'dismiss_as_standalone'},
        ),
        contained_in_msg='not valid for missing_cost_basis',
        status_code=HTTPStatus.CONFLICT,
    )
    assert_error_response(
        response=requests.patch(
            api_url_for(
                rotkehlchen_api_server,
                'dataissueresolvemanuallyresource',
                issue_id=swap_id,
            ),
            json={'disposition': 'confirm_zero_basis'},
        ),
        contained_in_msg='not valid for incomplete_swap',
        status_code=HTTPStatus.CONFLICT,
    )
    assert manager.get_issue(mcb_id).state == IssueState.OPEN
    assert manager.get_issue(swap_id).state == IssueState.OPEN

    # Empty string disposition still maps to None for generic manual resolution.
    resolved = assert_proper_sync_response_with_result(requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'dataissueresolvemanuallyresource',
            issue_id=mcb_id,
        ),
        json={'note': 'manual check', 'disposition': ''},
    ))
    assert resolved['state'] == 'resolved'
    assert resolved['payload']['resolution'] == {'manual': True, 'note': 'manual check'}


def test_data_issues_timestamp_range_filters_ms_storage_with_seconds(
        rotkehlchen_api_server: APIServer,
) -> None:
    """`from_timestamp`/`to_timestamp` (Unix seconds) filter `data_issues.ts_start`/`ts_end` (ms)
    using interval overlap (`ts_end >= from_ts * 1000` and `ts_start < (to_ts + 1) * 1000`),
    including events up to +999 ms inside `to_timestamp` and excluding the next second."""
    jan_1_2025 = 1_735_689_600  # 2025-01-01T00:00:00Z
    dec_31_2025 = 1_767_225_599  # 2025-12-31T23:59:59Z

    # Strictly before 2025
    before_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=10,
        asset='BTC',
        ts_start=(jan_1_2025 - 200) * 1000,
        ts_end=(jan_1_2025 - 100) * 1000,
    )
    # Spans into 2025 (ts_start in 2024, ts_end in 2025) -> overlaps
    spanning_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=11,
        asset='DAI',
        ts_start=(jan_1_2025 - 100) * 1000,
        ts_end=(jan_1_2025 + 100) * 1000,
    )
    # Fully inside 2025
    inside_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=12,
        asset='ETH',
        ts_start=(jan_1_2025 + 86_400) * 1000,
        ts_end=(jan_1_2025 + 86_400) * 1000,
    )
    # Final millisecond of 2025 (2025-12-31T23:59:59.999Z) -> included
    final_ms_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=13,
        asset='LINK',
        ts_start=dec_31_2025 * 1000 + 999,
        ts_end=dec_31_2025 * 1000 + 999,
    )
    # First millisecond of 2026 (2026-01-01T00:00:00.000Z) -> excluded
    _write_issue(
        rotkehlchen_api_server,
        event_identifier=14,
        asset='USDC',
        ts_start=(dec_31_2025 + 1) * 1000,
        ts_end=(dec_31_2025 + 1) * 1000,
    )

    # Two-sided filter in Unix seconds
    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'from_timestamp': jan_1_2025, 'to_timestamp': dec_31_2025},
    ))
    assert result['entries_found'] == 3
    assert [entry['id'] for entry in result['entries']] == [final_ms_id, inside_id, spanning_id]

    # End-only filter (matches PnL cutoff links): includes older issues and +999 ms, excludes 2026
    end_only = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'to_timestamp': dec_31_2025},
    ))
    assert end_only['entries_found'] == 4
    assert [entry['id'] for entry in end_only['entries']] == [
        final_ms_id,
        inside_id,
        spanning_id,
        before_id,
    ]


def test_data_issues_pnl_scope_matches_summary_defaults(rotkehlchen_api_server: APIServer) -> None:
    """Only the tracked, non-ignored past receipt belongs in the open-ended report."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    history = DBHistoryEvents(database)
    issue_ids = []
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_DAI)

    for event in (
        make_evm_event(Timestamp(1690000000), HistoryEventType.RECEIVE),
        make_evm_event(Timestamp(1690000001), HistoryEventType.RECEIVE, asset=A_DAI),
        EthWithdrawalEvent(
            validator_index=12345,
            timestamp=TimestampMS(1690000002000),
            amount=ONE,
            withdrawal_address=TEST_ADDR2,
            is_exit=False,
        ),
        make_evm_event(Timestamp(ts_now() + 86400), HistoryEventType.RECEIVE),
    ):
        with database.user_write() as cursor:
            event_id = history.add_history_event(write_cursor=cursor, event=event)
        assert event_id is not None and event.location_label is not None
        issue_ids.append(_write_issue(
            rotkehlchen_api_server,
            event_identifier=event_id,
            kind=IssueKind.MISSING_PRICE,
            asset=event.asset.identifier,
            location_label=event.location_label,
            ts_start=event.timestamp,
        ))

    summary = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={},
    ))
    assert summary['health']['open_data_issues']['total'] == 1
    for resource in ('dataissuesresource', 'dataissuesdiagnosisresource'):
        scoped = assert_proper_sync_response_with_result(requests.get(
            api_url_for(rotkehlchen_api_server, resource),
            params={'pnl_report_scope': 'true'},
        ))
        assert scoped['entries_found'] == 1
        assert [entry['id'] for entry in scoped['entries']] == [issue_ids[0]]


def test_data_issues_timestamp_overflow(rotkehlchen_api_server: APIServer) -> None:
    """An inclusive end needs room for the first millisecond of the next second."""
    max_seconds = ((1 << 63) - 1) // 1000
    for prefix in ('', 'pnl_'):
        for field, limit in (('from_timestamp', max_seconds), ('to_timestamp', max_seconds - 1)):
            assert_error_response(
                response=requests.get(
                    api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
                    params={'pnl_report_scope': 'true', f'{prefix}{field}': str(limit + 1)},
                ),
                contained_in_msg=f'{prefix}{field} must be less than or equal to {limit}',
                status_code=HTTPStatus.BAD_REQUEST,
            )


def _manual_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
    if (stored := GlobalDBHandler.get_historical_price(
        from_asset=from_asset,
        to_asset=to_asset,
        timestamp=timestamp,
        max_seconds_distance=0,
        sources=(HistoricalPriceOracle.MANUAL,),
    )) is None:
        raise NoPriceForGivenTimestamp(from_asset=from_asset, to_asset=to_asset, time=timestamp)
    return stored.price


def test_price_review_reconciles_direct_and_related_fixes(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Reproduce the Q1 case. Nine excluded sales also depend on five earlier acquisitions."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    first_day = Timestamp(1_640_995_200)
    last_day = Timestamp(1_648_771_199)
    event_ids = run_cost_basis(
        database=database,
        price_map=_manual_price,
        events=[
            *(make_evm_event(
                Timestamp(first_day - 86400 * (5 - index)),
                HistoryEventType.RECEIVE,
                amount='5' if index == 0 else '1',
            ) for index in range(5)),
            *(make_evm_event(
                Timestamp(first_day + 86400 * index),
                HistoryEventType.SPEND,
            ) for index in range(9)),
        ],
    )
    issues_url = api_url_for(rotkehlchen_api_server, 'dataissuesresource')
    summary_url = api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource')
    period = {'from_timestamp': first_day, 'to_timestamp': last_day}
    params = {
        'pnl_report_scope': 'true',
        'kind': IssueKind.MISSING_PRICE.value,
        'pnl_from_timestamp': str(first_day),
        'pnl_to_timestamp': str(last_day),
    }
    for open_count, unpriced, pnl, to_fix, price in (
        (14, 9, '0', event_ids[5], '2500'),
        (13, 8, '2500', event_ids[0], '2000'),
        (12, 8, '500', None, None),
    ):
        issues = assert_proper_sync_response_with_result(requests.get(issues_url, params=params))
        report = assert_proper_sync_response_with_result(requests.post(summary_url, json=period))
        assert issues['entries_found'] == report['health']['open_data_issues']['total'] == open_count  # noqa: E501
        assert issues['num_unpriced_events'] == report['totals']['num_unpriced_events'] == unpriced
        assert report['totals']['total_pnl'] == pnl
        if to_fix is None:
            break
        assert issues['entries'][0]['event_identifier'] == event_ids[0]
        assert issues['entries'][0]['missing_price_impact'] == {
            'direct': False,
            'affected_events_count': 5,
            'affected_event_ids': event_ids[5:10],
        }
        issue = next(row for row in issues['entries'] if row['event_identifier'] == to_fix)
        action = next(
            item for item in issue['suggested_actions'] if item['action'] == 'set_manual_price'
        )
        assert_proper_sync_response_with_result(requests.put(
            api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
            json=action['params'] | {'price': price},
        ))
        run_cost_basis(database, price_map=_manual_price)


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_price_issues_prioritize_affected_pnl_events(
        rotkehlchen_api_server: APIServer,
        method: CostBasisMethod,
) -> None:
    """A missing income price excludes the income and can affect several later disposals."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(database, HistoryEventType.SPEND)
    income, first_sale, second_sale, unrelated = run_cost_basis(
        database=database,
        method=method,
        events=[
            make_evm_event(Timestamp(1000), HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(Timestamp(2000), HistoryEventType.SPEND),
            make_evm_event(Timestamp(3000), HistoryEventType.SPEND),
            make_evm_event(Timestamp(4000), HistoryEventType.RECEIVE, asset=A_DAI),
        ],
        price_map={(A_ETH, Timestamp(2000)): 100},
    )
    url = api_url_for(rotkehlchen_api_server, 'dataissuesresource')
    params = {'pnl_report_scope': 'true', 'kind': IssueKind.MISSING_PRICE.value}
    page = assert_proper_sync_response_with_result(requests.get(
        url, params={**params, 'limit': '1', 'offset': '0'},
    ))
    assert page['entries_found'] == 3
    assert page['num_unpriced_events'] == 3
    assert len(page['entries']) == 1
    assert page['entries'][0]['event_identifier'] == income
    assert page['entries'][0]['missing_price_impact'] == {
        'direct': True,
        'affected_event_ids': [income, first_sale, second_sale],
        'affected_events_count': 3,
    }

    next_page = assert_proper_sync_response_with_result(requests.get(
        url, params={**params, 'limit': '2', 'offset': '1'},
    ))
    assert [entry['event_identifier'] for entry in next_page['entries']] == [
        unrelated, second_sale,
    ]
    for entry in next_page['entries']:
        assert entry['missing_price_impact'] == {
            'direct': True,
            'affected_event_ids': [entry['event_identifier']],
            'affected_events_count': 1,
        }
    remaining = assert_proper_sync_response_with_result(requests.get(
        url, params={**params, 'limit': '-1', 'offset': '1'},
    ))
    assert remaining == next_page
    past_end = assert_proper_sync_response_with_result(requests.get(
        url, params={**params, 'limit': '1', 'offset': '3'},
    ))
    assert past_end['entries'] == []
    assert past_end['entries_found'] == past_end['num_unpriced_events'] == 3

    # Restricting the period changes which events depend on the older acquisition, while
    # restricting the inbox to one asset must not change the report-wide unpriced count.
    scoped = assert_proper_sync_response_with_result(requests.get(
        url, params={**params, 'pnl_from_timestamp': '3000', 'asset': A_ETH.identifier},
    ))
    assert scoped['num_unpriced_events'] == 2
    assert scoped['entries_found'] == 2
    assert [entry['event_identifier'] for entry in scoped['entries']] == [second_sale, income]
    assert scoped['entries'][1]['missing_price_impact'] == {
        'direct': False,
        'affected_event_ids': [second_sale],
        'affected_events_count': 1,
    }
    unscoped = assert_proper_sync_response_with_result(requests.get(
        url, params={'kind': IssueKind.MISSING_PRICE.value},
    ))
    assert [entry['event_identifier'] for entry in unscoped['entries']] == [
        unrelated, second_sale, income,
    ]
    assert 'num_unpriced_events' not in unscoped
    assert all('missing_price_impact' not in entry for entry in unscoped['entries'])


def test_data_issues_pnl_report_scope_includes_lineage_and_excludes_unrelated_accounts(
        rotkehlchen_api_server: APIServer,
) -> None:
    """`pnl_report_scope=true` returns the exact open issues counted by
    `POST /history/events/pnl/summary`: an older acquisition feeding a current-period disposal
    is included, while an older issue on an unrelated account with the same kind is excluded."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    jan_1_2023 = Timestamp(1_672_531_200)   # 2023-01-01T00:00:00Z
    dec_31_2023 = Timestamp(1_704_067_199)  # 2023-12-31T23:59:59Z
    jun_15_2022 = Timestamp(1_655_251_200)  # 2022-06-15T00:00:00Z
    jul_15_2023 = Timestamp(1_689_379_200)  # 2023-07-15T00:00:00Z
    feb_15_2024 = Timestamp(1_707_955_200)  # 2024-02-15T00:00:00Z

    event_ids = run_cost_basis(
        database=database,
        events=[
            # Older acquisition on Account A (2022) feeding the 2023 disposal on Account A
            make_evm_event(
                jun_15_2022,
                HistoryEventType.RECEIVE,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            # Older unrelated acquisition on Account B (2022), never disposed in 2023
            make_evm_event(
                Timestamp(jun_15_2022 + 60),
                HistoryEventType.RECEIVE,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR2,
            ),
            # In-period disposal on Account A (2023) consuming the 2022 Account A lot
            make_evm_event(
                jul_15_2023,
                HistoryEventType.SPEND,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            # Post-period receive on Account A (2024)
            make_evm_event(
                feb_15_2024,
                HistoryEventType.RECEIVE,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
        ],
        price_map=lambda _from, _to, _ts: Price(FVal('100')),
    )
    older_lineage_event_id, unrelated_event_id, in_period_event_id, future_event_id = event_ids

    older_lineage_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=older_lineage_event_id,
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=jun_15_2022 * 1000,
        ts_end=jun_15_2022 * 1000,
    )
    # Same kind & same older year, but on an unrelated account -> must be excluded from 2023 scope
    unrelated_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=unrelated_event_id,
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR2,
        asset=A_ETH.identifier,
        ts_start=(jun_15_2022 + 60) * 1000,
        ts_end=(jun_15_2022 + 60) * 1000,
    )
    in_period_issue_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=in_period_event_id,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=jul_15_2023 * 1000,
        ts_end=jul_15_2023 * 1000,
    )
    # Issue in 2024 -> outside 2023 report
    _write_issue(
        rotkehlchen_api_server,
        event_identifier=future_event_id,
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=feb_15_2024 * 1000,
        ts_end=feb_15_2024 * 1000,
    )

    summary = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={'from_timestamp': jan_1_2023, 'to_timestamp': dec_31_2023},
    ))
    assert summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.MISSING_PRICE.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
        },
    }

    # Unscoped cutoff query still sees the unrelated 2022 account issue (control)
    unscoped = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'to_timestamp': dec_31_2023},
    ))
    assert unscoped['entries_found'] == 3
    assert unrelated_issue_id in {entry['id'] for entry in unscoped['entries']}

    # PnL-scoped query matches the report's exact contributing issues
    scoped = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={
            'pnl_report_scope': 'true',
            'pnl_from_timestamp': str(jan_1_2023),
            'pnl_to_timestamp': str(dec_31_2023),
        },
    ))
    assert scoped['entries_found'] == 2
    assert [entry['id'] for entry in scoped['entries']] == [
        in_period_issue_id,
        older_lineage_issue_id,
    ]
    assert scoped['num_unpriced_events'] == 0
    assert 'missing_price_impact' not in scoped['entries'][0]
    assert scoped['entries'][1]['missing_price_impact'] == {
        'direct': False,
        'affected_event_ids': [in_period_event_id],
        'affected_events_count': 1,
    }

    # Composes with kind filter (Review missing prices) and pagination
    scoped_missing_prices = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={
            'pnl_report_scope': 'true',
            'pnl_from_timestamp': str(jan_1_2023),
            'pnl_to_timestamp': str(dec_31_2023),
            'kind': IssueKind.MISSING_PRICE.value,
        },
    ))
    assert scoped_missing_prices['entries_found'] == 1
    assert [entry['id'] for entry in scoped_missing_prices['entries']] == [older_lineage_issue_id]

    paginated = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={
            'pnl_report_scope': 'true',
            'pnl_from_timestamp': str(jan_1_2023),
            'pnl_to_timestamp': str(dec_31_2023),
            'limit': '1',
            'offset': '1',
        },
    ))
    assert paginated['entries_found'] == 2
    assert [entry['id'] for entry in paginated['entries']] == [older_lineage_issue_id]

    # Diagnosis endpoint honors the same PnL report scope
    diagnosis = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesdiagnosisresource'),
        params={
            'pnl_report_scope': 'true',
            'pnl_from_timestamp': str(jan_1_2023),
            'pnl_to_timestamp': str(dec_31_2023),
        },
    ))
    assert diagnosis['entries_found'] == 2
    assert [entry['id'] for entry in diagnosis['entries']] == [
        in_period_issue_id,
        older_lineage_issue_id,
    ]

    # All-time PnL scope (no timestamp bounds) includes all 4 open issues affecting all-time PnL
    all_time_scoped = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'pnl_report_scope': 'true'},
    ))
    assert all_time_scoped['entries_found'] == 4
    # The unrelated price issue has no known PnL consequence yet.
    assert 'missing_price_impact' not in next(
        entry for entry in all_time_scoped['entries'] if entry['id'] == unrelated_issue_id
    )

    # Empty PnL period returns zero rows cleanly
    empty_period = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={
            'pnl_report_scope': 'true',
            'pnl_from_timestamp': '1577836800',  # 2020-01-01
            'pnl_to_timestamp': '1609459199',    # 2020-12-31
        },
    ))
    assert empty_period['entries_found'] == 0
    assert empty_period['entries'] == []

    # Validation errors on invalid PnL scope combinations
    assert_error_response(
        response=requests.get(
            api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
            params={'pnl_from_timestamp': str(jan_1_2023)},
        ),
        contained_in_msg='pnl_from_timestamp and pnl_to_timestamp require pnl_report_scope=true',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert_error_response(
        response=requests.get(
            api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
            params={
                'pnl_report_scope': 'true',
                'pnl_from_timestamp': str(dec_31_2023),
                'pnl_to_timestamp': str(jan_1_2023),
            },
        ),
        contained_in_msg='pnl_from_timestamp must be less than or equal to pnl_to_timestamp',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize(('event_asset', 'bucket_asset', 'fold_eth2'), [
    pytest.param(
        Asset('eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d'), A_GLM, True,
        id='gnt_migrated_to_glm',
    ),
    (A_ETH2, A_ETH2, False),
    (A_ETH2, A_ETH, True),
])
def test_price_review_uses_historical_price_asset(
        rotkehlchen_api_server: APIServer,
        event_asset: Asset,
        bucket_asset: Asset,
        fold_eth2: bool,
) -> None:
    """Price the original token even after migration. ETH2 always uses ETH price history."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    run_cost_basis(
        database=database,
        events=[make_evm_event(
            Timestamp(1736899200), HistoryEventType.RECEIVE, asset=event_asset, amount='2',
        )],
        treat_eth2_as_eth=fold_eth2,
    )
    issues = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesresource'),
        params={'pnl_report_scope': 'true', 'kind': IssueKind.MISSING_PRICE.value},
    ))
    issue, = issues['entries']
    assert issue['asset'] == bucket_asset.identifier
    expected_asset = A_ETH.identifier if event_asset == A_ETH2 else event_asset.identifier
    assert issue.get('price_asset', issue['asset']) == expected_asset
    actions = {action['action']: action['params'] for action in issue['suggested_actions']}
    assert actions['set_manual_price']['from_asset'] == expected_asset
    assert ('ignore_asset' in actions) == (expected_asset == issue['asset'])
    assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
        json=actions['set_manual_price'] | {'price': '100'},
    ))

    # Keep the real special-asset handling and price cache, with external oracles disabled.
    with patch.object(PriceHistorian(), '_oracle_state', HistoricalOracleState((), [])):
        run_cost_basis(database=database, price_map=PriceHistorian.query_historical_price)
    after = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={},
    ))
    assert after['totals']['total_pnl'] == '200'
    assert after['totals']['num_unpriced_events'] == 0
    assert after['health']['open_data_issues']['total'] == 0


def test_eth_price_as_quote_asset_invalidates_eth2_cost_basis(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Updating a price with ETH as to_asset must also mark ETH2 cost basis stale."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    event_ts = Timestamp(1736899200)
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    run_cost_basis(
        database=database,
        events=[make_evm_event(event_ts, HistoryEventType.RECEIVE, asset=A_ETH2, amount='1')],
        price_map={(A_ETH2, event_ts): 2000, (A_ETH, event_ts): 2000},
        treat_eth2_as_eth=False,
    )
    before = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={},
    ))
    assert before['health']['stale'] is False

    assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'historicalassetspriceresource'),
        json={
            'from_asset': 'USD',
            'to_asset': A_ETH.identifier,
            'timestamp': event_ts,
            'price': '0.0005',
            'source_type': 'manual',
        },
    ))
    after = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={},
    ))
    assert after['health']['stale'] is True


def test_data_issues_filter_by_event_identifiers(rotkehlchen_api_server: APIServer) -> None:
    """`event_identifiers` batch-filters event-scoped issues (comma-delimited query string or JSON
    list), composes with `kind` and `state`, excludes bucket-scoped issues, and validates input."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    manager = DataIssuesManager(database)
    address = '0x0000000000000000000000000000000000000001'

    def write_missing_cost_basis(
            event_identifier: int,
            ts_ms: int,
            covered: str = '0',
            uncovered: str = '1',
    ) -> int:
        return manager.write_issue(
            kind=IssueKind.MISSING_COST_BASIS,
            location=LOCATION_ETHEREUM,
            location_label=address,
            protocol=None,
            asset='ETH',
            payload={
                'event_identifier': event_identifier,
                'group_identifier': f'grp-{event_identifier}',
                'requested_amount': '1',
                'covered_amount': covered,
                'uncovered_amount': uncovered,
                'fallback_basis': '0',
            },
            ts_start=ts_ms,
            ts_end=ts_ms,
        )

    open_total_id = write_missing_cost_basis(event_identifier=101, ts_ms=1_700_001_000_000)
    open_partial_id = write_missing_cost_basis(
        event_identifier=102,
        ts_ms=1_700_002_000_000,
        covered='0.4',
        uncovered='0.6',
    )
    # Different kind on event 102 to verify kind + event_identifiers composition
    other_kind_id = _write_issue(
        rotkehlchen_api_server,
        event_identifier=102,
        kind=IssueKind.NEGATIVE_BALANCE,
        ts_start=1_700_002_500_000,
    )
    # Resolved via confirm_zero_basis -> excluded under default open states
    confirmed_zero_id = write_missing_cost_basis(event_identifier=103, ts_ms=1_700_003_000_000)
    assert_proper_sync_response_with_result(requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'dataissueresolvemanuallyresource',
            issue_id=confirmed_zero_id,
        ),
        json={'note': 'confirmed zero', 'disposition': 'confirm_zero_basis'},
    ))
    # Dismissed -> excluded under default open states
    dismissed_id = write_missing_cost_basis(event_identifier=104, ts_ms=1_700_004_000_000)
    assert_proper_sync_response_with_result(requests.patch(api_url_for(
        rotkehlchen_api_server,
        'dataissuedismissresource',
        issue_id=dismissed_id,
    )))
    # Auto-resolved -> excluded under default open states
    auto_resolved_id = write_missing_cost_basis(event_identifier=105, ts_ms=1_700_005_000_000)
    manager.update_state(auto_resolved_id, IssueState.RESOLVED)
    # Bucket-scoped issue (event_identifier IS NULL) -> excluded whenever event_identifiers is set
    bucket_issue_id = manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=address,
        protocol=None,
        asset='ETH',
        payload={
            'delta': '1',
            'derived_balance': '0',
            'latest_event_identifier': None,
            'observed_balance': '1',
            'queried_at_ts': 1_700_006_000,
        },
        ts_start=1_700_006_000_000,
        ts_end=1_700_006_000_000,
    )
    url = api_url_for(rotkehlchen_api_server, 'dataissuesresource')

    # Control: unfiltered open query includes the bucket-scoped issue
    unfiltered = assert_proper_sync_response_with_result(requests.get(url))
    assert bucket_issue_id in {entry['id'] for entry in unfiltered['entries']}

    # Single event_identifier via query string
    single = assert_proper_sync_response_with_result(requests.get(
        url,
        params={'event_identifiers': '101'},
    ))
    assert single['entries_found'] == 1
    assert [entry['id'] for entry in single['entries']] == [open_total_id]
    assert single['entries'][0]['event_identifier'] == 101

    # Multiple event_identifiers via comma-delimited query string (excludes bucket-scoped issue)
    comma = assert_proper_sync_response_with_result(requests.get(
        url,
        params={'event_identifiers': '101,102'},
    ))
    assert comma['entries_found'] == 3
    assert [entry['id'] for entry in comma['entries']] == [
        other_kind_id,
        open_partial_id,
        open_total_id,
    ]
    assert bucket_issue_id not in {entry['id'] for entry in comma['entries']}

    # Multiple event_identifiers via JSON list (deduplicates repeated IDs)
    json_list = assert_proper_sync_response_with_result(requests.get(
        url,
        json={'event_identifiers': [101, 102, 101]},
    ))
    assert json_list['entries_found'] == 3
    assert [entry['id'] for entry in json_list['entries']] == [
        other_kind_id,
        open_partial_id,
        open_total_id,
    ]

    # Combining event_identifiers with kind=missing_cost_basis under default open states:
    # returns only open missing_cost_basis rows, excluding other kinds and resolved/dismissed rows
    open_mcb = assert_proper_sync_response_with_result(requests.get(
        url,
        params={
            'kind': IssueKind.MISSING_COST_BASIS.value,
            'event_identifiers': '101,102,103,104,105',
        },
    ))
    assert open_mcb['entries_found'] == 2
    assert [entry['id'] for entry in open_mcb['entries']] == [open_partial_id, open_total_id]

    # Explicit state=resolved includes confirmed-zero-basis and auto-resolved rows
    resolved_mcb = assert_proper_sync_response_with_result(requests.get(
        url,
        params={
            'kind': IssueKind.MISSING_COST_BASIS.value,
            'state': IssueState.RESOLVED.value,
            'event_identifiers': '101,102,103,104,105',
        },
    ))
    assert resolved_mcb['entries_found'] == 2
    assert [entry['id'] for entry in resolved_mcb['entries']] == [
        auto_resolved_id,
        confirmed_zero_id,
    ]

    # Explicit state=dismissed includes dismissed row only
    dismissed_mcb = assert_proper_sync_response_with_result(requests.get(
        url,
        params={
            'kind': IssueKind.MISSING_COST_BASIS.value,
            'state': IssueState.DISMISSED.value,
            'event_identifiers': '101,102,103,104,105',
        },
    ))
    assert dismissed_mcb['entries_found'] == 1
    assert [entry['id'] for entry in dismissed_mcb['entries']] == [dismissed_id]

    # Non-matching event_identifiers returns empty entries cleanly
    unmatched = assert_proper_sync_response_with_result(requests.get(
        url,
        params={'event_identifiers': '999999'},
    ))
    assert unmatched['entries_found'] == 0
    assert unmatched['entries'] == []

    # Empty collection in DataIssuesFilterQuery returns no rows rather than ignoring the filter
    assert manager.list_issues(DataIssuesFilterQuery.make(event_identifiers=[])) == []

    # Invalid inputs return 400 validation errors
    for invalid_kwargs, expected_msg in (
        ({'params': {'event_identifiers': 'abc'}}, 'Not a valid integer'),
        ({'params': {'event_identifiers': '1,abc'}}, 'Not a valid integer'),
        ({'params': {'event_identifiers': '1.5'}}, 'Not a valid integer'),
        ({'params': {'event_identifiers': '0'}}, 'Must be greater than or equal to 1'),
        ({'params': {'event_identifiers': '-5'}}, 'Must be greater than or equal to 1'),
        ({'json': {'event_identifiers': [0]}}, 'Must be greater than or equal to 1'),
        ({'json': {'event_identifiers': [-1]}}, 'Must be greater than or equal to 1'),
        ({'params': {'event_identifiers': ''}}, 'List cant be empty'),
        ({'json': {'event_identifiers': []}}, 'List cant be empty'),
        (
            {'json': {'event_identifiers': list(range(1, 502))}},
            'Length must be between 1 and 500',
        ),
        (
            {'params': {'event_identifiers': ','.join(str(i) for i in range(1, 502))}},
            'Length must be between 1 and 500',
        ),
    ):
        assert_error_response(
            response=requests.get(url, **invalid_kwargs),
            contained_in_msg=expected_msg,
            status_code=HTTPStatus.BAD_REQUEST,
        )
