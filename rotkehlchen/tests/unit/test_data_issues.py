import threading
from itertools import count
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_GLM
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import InputError, NotFoundError, StaleHistoryError
from rotkehlchen.history.data_issues.actions import build_suggested_actions
from rotkehlchen.history.data_issues.constants import (
    ALLOWED_STATE_TRANSITIONS,
    IssueKind,
    IssueSeverity,
    IssueState,
)
from rotkehlchen.history.data_issues.manager import (
    MAX_REMEDIATION_ATTEMPTS,
    DataIssuesManager,
    _validate_state_transition,
)
from rotkehlchen.history.data_issues.types import DataIssueFilters, DataIssuePayload
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.locations.types import LocationIdentifier

_EVENT_COUNTER = count(1)


def _add_history_event(
        database: DBHandler,
        group_identifier: str | None = None,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: str | None = '0x0000000000000000000000000000000000000001',
        asset: Asset = A_ETH,
        ts: int = 1000,
        event_type: HistoryEventType = HistoryEventType.SPEND,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        sequence_index: int = 0,
) -> int:
    with database.user_write() as write_cursor:
        event_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier=group_identifier or f'test-event-{next(_EVENT_COUNTER)}',
                sequence_index=sequence_index,
                timestamp=TimestampMS(ts),
                location=location,
                location_label=location_label,
                asset=asset,
                amount=ONE,
                event_type=event_type,
                event_subtype=event_subtype,
            ),
        )
    assert event_id is not None
    return event_id


def _write_negative_balance_issue(
        manager: DataIssuesManager,
        event_identifier: int | None = None,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: str = '0x0000000000000000000000000000000000000001',
        protocol: str | None = None,
        asset: str = 'ETH',
        ts: int = 1000,
        balance_before: str = '1',
        negative_amount: str = '-1',
) -> int:
    if event_identifier is None:
        event_identifier = _add_history_event(
            database=manager.db,
            location=location,
            location_label=location_label,
            ts=ts,
        )
    return manager.write_issue(
        IssueKind.NEGATIVE_BALANCE,
        location=location,
        location_label=location_label,
        protocol=protocol,
        asset=asset,
        payload={
            'event_identifier': event_identifier,
            'in_memory_negative_amount': negative_amount,
            'derived_balance_before_event': balance_before,
        },
        ts_start=ts,
        ts_end=ts,
    )


def _write_current_balance_mismatch_issue(
        manager: DataIssuesManager,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: str = '0x0000000000000000000000000000000000000001',
        asset: str = 'ETH',
        derived_balance: str = '1',
        observed_balance: str = '2',
        delta: str = '1',
        latest_event_identifier: int | None = 1,
) -> int:
    return manager.write_issue(
        IssueKind.CURRENT_BALANCE_MISMATCH,
        location=location,
        location_label=location_label,
        protocol=None,
        asset=asset,
        payload={
            'derived_balance': derived_balance,
            'observed_balance': observed_balance,
            'delta': delta,
            'queried_at_ts': 2000,
            'latest_event_identifier': latest_event_identifier,
        },
        ts_start=1000,
        ts_end=2000,
    )


def _write_rebasing_issue(
        manager: DataIssuesManager,
        event_identifier: int | None = None,
) -> int:
    if event_identifier is None:
        event_identifier = _add_history_event(database=manager.db)
    return manager.write_issue(
        IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84',
        payload={
            'event_identifier': event_identifier,
            'block_number': 1,
            'reason': 'archive_node_unavailable',
        },
        ts_start=1000,
        ts_end=1000,
    )


def test_write_and_list_issues(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)

    issues = manager.list_issues()
    assert len(issues) == 1
    issue = issues[0]
    assert issue.id == issue_id
    assert issue.kind == IssueKind.NEGATIVE_BALANCE
    assert issue.state == IssueState.OPEN
    assert issue.severity == IssueSeverity.WARNING
    assert issue.payload['event_identifier'] == event_id
    assert issue.payload['derived_balance_before_event'] == '1'
    assert issue.payload['in_memory_negative_amount'] == '-1'

    filtered = manager.list_issues(DataIssueFilters(
        kind=IssueKind.NEGATIVE_BALANCE,
        state=IssueState.OPEN,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        asset='ETH',
    ))
    assert len(filtered) == 1
    assert filtered[0].id == issue_id


def test_invalid_amount_cleanup_keeps_issues_with_a_balance_stop(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database, ts=1000)
    issue_ids = [manager.write_issue(
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        location=LOCATION_ETHEREUM,
        location_label=label,
        protocol=None,
        asset='ETH',
        payload={'event_identifier': event_id, 'amount': '-1'},
        ts_start=1000,
        ts_end=1000,
    ) for label in ('wallet with stop', 'wallet without stop')]
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO bucket_processing_stops(location, location_label, asset, '
            'event_identifier, event_timestamp, derived_balance_before_event, negative_amount, '
            'issue_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (LOCATION_ETHEREUM, 'wallet with stop', 'ETH', event_id, 1000, '0', '-1',
             IssueKind.INVALID_EVENT_AMOUNT),
        )

    manager.resolve_event_issues_except(
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        still_active_ids=set(),
    )

    assert [manager.get_issue(issue_id).state for issue_id in issue_ids] == [
        IssueState.OPEN, IssueState.RESOLVED,
    ]


def test_get_issue(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    issue = manager.get_issue(issue_id)
    assert issue.id == issue_id

    with pytest.raises(NotFoundError):
        manager.get_issue(issue_id + 1)


def test_state_transitions(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)

    issue = manager.update_state(issue_id, IssueState.AUTO_REMEDIATING, attempt={'step': 1})
    assert issue.state == IssueState.AUTO_REMEDIATING
    assert issue.auto_remediation_attempts == [{'step': 1}]
    assert issue.resolved_at is None

    issue = manager.update_state(issue_id, IssueState.RESOLVED, resolution={'result': 'ok'})
    assert issue.state == IssueState.RESOLVED
    assert issue.resolved_at is not None
    assert issue.payload['resolution'] == {'result': 'ok'}

    issue_id = _write_negative_balance_issue(manager)
    issue = manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
    issue = manager.update_state(issue_id, IssueState.UNRESOLVED)
    assert issue.state == IssueState.UNRESOLVED
    issue = manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
    assert issue.state == IssueState.AUTO_REMEDIATING
    # a run that attempted nothing hands the issue back to open
    issue = manager.update_state(issue_id, IssueState.OPEN)
    assert issue.state == IssueState.OPEN

    with pytest.raises(InputError):
        manager.update_state(issue_id, IssueState.UNRESOLVED)


def test_update_state_rejects_unexpected_state(database: DBHandler) -> None:
    """An update conditional on the state must not act on an issue that left that state."""
    manager = DataIssuesManager(database)
    manager.update_state(
        issue_id := _write_negative_balance_issue(manager),
        IssueState.AUTO_REMEDIATING,
        expected_state=IssueState.OPEN,
    )
    manager.resolve_manually(issue_id, note='done')

    with pytest.raises(InputError):  # resolved -> open is an allowed transition by itself
        manager.update_state(
            issue_id, IssueState.OPEN, expected_state=IssueState.AUTO_REMEDIATING,
        )
    assert (issue := manager.get_issue(issue_id)).state == IssueState.RESOLVED
    assert issue.payload['resolution'] == {'manual': True, 'note': 'done'}


def test_update_state_does_not_overwrite_concurrent_dismissal(database: DBHandler) -> None:
    """A dismissal attempted after update_state read the row, but before it wrote, must win.

    The dismissal is started from inside update_state, right after its read, and given
    time to land in that window. The issue must end up dismissed, never flipped back
    to resolved by the update's write.
    """
    manager = DataIssuesManager(database)
    manager.update_state(
        issue_id := _write_negative_balance_issue(manager),
        IssueState.AUTO_REMEDIATING,
    )
    dismissal_started = threading.Event()

    def dismiss() -> None:
        dismissal_started.set()
        manager.dismiss(issue_id)

    dismissal = threading.Thread(target=dismiss)

    def dismiss_after_read(current_state: str | IssueState, new_state: IssueState) -> None:
        if dismissal.ident is None:  # only the update's own validation opens the window
            dismissal.start()
            assert dismissal_started.wait(5)
            dismissal.join(0.5)
        _validate_state_transition(current_state, new_state)

    with patch(
        'rotkehlchen.history.data_issues.manager._validate_state_transition',
        side_effect=dismiss_after_read,
    ):
        manager.update_state(issue_id, IssueState.RESOLVED, resolution={'result': 'ok'})
        dismissal.join(5)

    assert dismissal.is_alive() is False
    assert (issue := manager.get_issue(issue_id)).state == IssueState.DISMISSED
    assert 'resolution' not in issue.payload


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('use_update_state', [True, False])
def test_only_latest_attempt_keeps_comparison(database: DBHandler, use_update_state: bool) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    old_attempt = {
        'strategy': 'test',
        'changed_transaction_count': 1,
        'transactions': [{'tx_hash': 'old'}],
    }
    manager.update_state(issue_id, IssueState.AUTO_REMEDIATING, attempt=old_attempt)
    new_attempt = {'strategy': 'test', 'transactions': [{'tx_hash': 'new'}]}
    if use_update_state:
        manager.update_state(issue_id, IssueState.UNRESOLVED, attempt=new_attempt)
    else:
        manager.append_auto_remediation_attempt(issue_id, attempt=new_attempt)
    assert manager.get_issue(issue_id).auto_remediation_attempts == [
        {'strategy': 'test', 'changed_transaction_count': 1}, new_attempt,
    ]
    manager.append_auto_remediation_attempt(issue_id, attempt={'strategy': 'balance_divergence'})
    assert manager.get_issue(issue_id).auto_remediation_attempts[1] == new_attempt
    manager.append_auto_remediation_attempt(issue_id, attempt={'strategy': 'test'})
    assert all(
        'transactions' not in attempt
        for attempt in manager.get_issue(issue_id).auto_remediation_attempts
    )


def test_append_auto_remediation_attempt_caps_history(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    attempts = [{'step': step} for step in range(MAX_REMEDIATION_ATTEMPTS + 5)]

    for attempt in attempts:
        issue = manager.append_auto_remediation_attempt(issue_id, attempt=attempt)

    assert issue.auto_remediation_attempts == attempts[-MAX_REMEDIATION_ATTEMPTS:]
    assert manager.get_issue(issue_id).auto_remediation_attempts == (
        attempts[-MAX_REMEDIATION_ATTEMPTS:]
    )


def test_update_state_caps_remediation_history(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    attempts = [{'step': step} for step in range(MAX_REMEDIATION_ATTEMPTS + 5)]

    issue = manager.update_state(issue_id, IssueState.AUTO_REMEDIATING, attempt=attempts[0])
    for step, attempt in enumerate(attempts[1:], start=1):
        state = IssueState.UNRESOLVED if step % 2 == 1 else IssueState.AUTO_REMEDIATING
        issue = manager.update_state(issue_id, state, attempt=attempt)

    assert issue.auto_remediation_attempts == attempts[-MAX_REMEDIATION_ATTEMPTS:]


def test_retry_auto_remediation(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_rebasing_issue(manager)

    issue, should_schedule = manager.retry_auto_remediation(issue_id)
    assert should_schedule is True
    assert issue.state == IssueState.AUTO_REMEDIATING

    issue, should_schedule = manager.retry_auto_remediation(issue_id)
    assert should_schedule is False
    assert issue.state == IssueState.AUTO_REMEDIATING

    issue = manager.update_state(issue_id, IssueState.UNRESOLVED)
    issue, should_schedule = manager.retry_auto_remediation(issue.id)
    assert should_schedule is True
    assert issue.state == IssueState.AUTO_REMEDIATING

    issue = manager.append_auto_remediation_attempt(
        issue_id=issue_id,
        attempt={'strategy': 'test'},
        resolution={'reason': 'fixed'},
    )
    assert issue.auto_remediation_attempts == [{'strategy': 'test'}]
    assert issue.payload['resolution'] == {'reason': 'fixed'}

    unsupported_issue_id = _write_negative_balance_issue(manager)
    with pytest.raises(InputError, match='Auto-remediation is not supported'):
        manager.retry_auto_remediation(unsupported_issue_id)

    manager.update_state(unsupported_issue_id, IssueState.AUTO_REMEDIATING)
    with pytest.raises(InputError, match='Auto-remediation is not supported'):
        manager.retry_auto_remediation(unsupported_issue_id)


def test_reset_orphaned_remediations(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_rebasing_issue(manager)
    manager.retry_auto_remediation(issue_id)
    with database.conn.read_ctx() as cursor:
        last_write = database.get_setting(cursor, 'last_write_ts')

    with patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=Timestamp(last_write + 1)):
        manager.reset_orphaned_remediations()
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write + 1

    # A subsequent login has nothing to recover and must not trigger another backup.
    with patch('rotkehlchen.db.drivers.sqlite.ts_now', return_value=Timestamp(last_write + 2)):
        manager.reset_orphaned_remediations()
    with database.conn.read_ctx() as cursor:
        assert database.get_setting(cursor, 'last_write_ts') == last_write + 1

    issue, should_schedule = manager.retry_auto_remediation(issue_id)
    assert should_schedule is True
    assert issue.state == IssueState.AUTO_REMEDIATING


def test_resolve_superseded_negative_balance_issues(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    superseded_id = _write_negative_balance_issue(manager)
    unaffected_id = _write_negative_balance_issue(manager)
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE data_issues SET asset=? WHERE id=?',
            ('OTHER_ASSET', unaffected_id),
        )

    manager.resolve_superseded_negative_balance_issues(assets=frozenset({'ETH'}))

    assert manager.get_issue(superseded_id).state == IssueState.RESOLVED
    assert manager.get_issue(unaffected_id).state == IssueState.OPEN


def test_dismiss_and_resolve_manually(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)

    issue = manager.dismiss(issue_id)
    assert issue.state == IssueState.DISMISSED

    with pytest.raises(InputError):
        manager.resolve_manually(issue_id, note='ignored')

    issue_id = _write_negative_balance_issue(manager)
    issue = manager.resolve_manually(issue_id, note='fixed manually')
    assert issue.state == IssueState.RESOLVED
    assert issue.payload['resolution'] == {'manual': True, 'note': 'fixed manually'}

    with pytest.raises(InputError):
        manager.resolve_manually(issue_id, note='updated')

    issue = manager.dismiss(issue_id)
    assert issue.state == IssueState.DISMISSED
    assert issue.resolved_at is None
    assert 'resolution' not in issue.payload


def test_write_issue_idempotency(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    same_id = _write_negative_balance_issue(
        manager,
        event_identifier=event_id,
        balance_before='2',
        negative_amount='-2',
    )
    assert same_id == issue_id
    assert len(manager.list_issues()) == 1
    assert manager.get_issue(issue_id).payload['derived_balance_before_event'] == '2'


def test_write_bucket_scoped_issue_idempotency(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_current_balance_mismatch_issue(manager)
    same_id = _write_current_balance_mismatch_issue(
        manager=manager,
        observed_balance='3',
        delta='2',
        latest_event_identifier=2,
    )
    assert same_id == issue_id
    assert len(manager.list_issues()) == 1
    assert manager.get_issue(issue_id).payload['observed_balance'] == '3'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT event_identifier FROM data_issues WHERE id = ?',
            (issue_id,),
        ).fetchone()[0] is None


def test_event_scoped_issue_uniqueness_uses_event_identifier(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(
        manager,
        event_identifier=_add_history_event(database),
    )
    other_id = _write_negative_balance_issue(
        manager,
        event_identifier=_add_history_event(database),
    )
    assert other_id != issue_id
    assert len(manager.list_issues()) == 2


@pytest.mark.parametrize(('same_group', 'same_time'), [(True, False), (False, True), (True, True)])
def test_missing_price_ignores_reused_history_id(
        database: DBHandler,
        same_group: bool,
        same_time: bool,
) -> None:
    """Re-decoding can reuse a history ID for a different leg in the very same transaction."""
    event = make_evm_event(
        Timestamp(200),
        HistoryEventType.RECEIVE,
        asset=A_DAI if same_group and same_time else Asset(
            'eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d',  # GNT became GLM
        ),
    )
    with database.user_write() as cursor:
        event_id = DBHistoryEvents(database).add_history_event(write_cursor=cursor, event=event)
    assert event_id is not None
    old_group = event.group_identifier if same_group else 'original-group'
    old_timestamp = event.timestamp if same_time else event.timestamp - 1
    manager = DataIssuesManager(database)
    issue = manager.get_issue(manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=event.location,
        location_label=event.location_label,
        protocol=None,
        asset=A_GLM.identifier,
        payload={
            'event_identifier': event_id,
            'group_identifier': old_group,
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'receive',
        },
        ts_start=old_timestamp,
        ts_end=old_timestamp,
    ))
    assert issue.price_asset is None
    assert issue.group_identifier == old_group
    assert build_suggested_actions(issue)[0]['params']['from_asset'] == A_GLM.identifier


def test_missing_price_null_payload_group_keeps_price_asset(database: DBHandler) -> None:
    """An explicit null group_identifier in payload must not mask a valid migrated price_asset."""
    gnt = Asset('eip155:1/erc20:0xa74476443119A942dE498590Fe1f2454d7D4aC0d')
    event = make_evm_event(Timestamp(1_736_899_200), HistoryEventType.RECEIVE, asset=gnt)
    with database.user_write() as cursor:
        event_id = DBHistoryEvents(database).add_history_event(write_cursor=cursor, event=event)
    assert event_id is not None
    manager = DataIssuesManager(database)
    payload: dict[str, object] = {
        'event_identifier': event_id,
        'group_identifier': None,
        'to_asset': 'USD',
        'amount': '1',
        'direction': 'receive',
    }
    issue = manager.get_issue(manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=event.location,
        location_label=event.location_label,
        protocol=None,
        asset=A_GLM.identifier,
        payload=payload,  # type: ignore[arg-type]  # simulates legacy/malformed null JSON value
        ts_start=event.timestamp,
        ts_end=event.timestamp,
    ))
    assert issue.price_asset == gnt.identifier
    assert issue.group_identifier == event.group_identifier
    assert build_suggested_actions(issue)[0]['params']['from_asset'] == gnt.identifier


def test_write_issue_dismissed_not_reopened(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    manager.dismiss(issue_id)

    same_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    assert same_id == issue_id
    assert manager.get_issue(issue_id).state == IssueState.DISMISSED


def test_write_issue_unchanged_candidate_keeps_manual_resolution(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    manager.resolve_manually(issue_id, note='checked')

    same_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    assert same_id == issue_id
    issue = manager.get_issue(issue_id)
    assert issue.state == IssueState.RESOLVED
    assert issue.resolved_at is not None
    assert issue.payload['resolution'] == {'manual': True, 'note': 'checked'}


def test_write_issue_unchanged_candidate_reopens_automatic_resolution(
        database: DBHandler,
) -> None:
    """An automatically resolved issue must reopen when its candidate is rediscovered."""
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
    manager.update_state(
        issue_id,
        IssueState.RESOLVED,
        resolution={'attribution': 'system', 'strategy': 'redecode', 'notes': 'matched'},
    )

    same_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    assert same_id == issue_id
    issue = manager.get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert issue.resolved_at is None
    assert 'resolution' not in issue.payload


def test_write_issue_unchanged_candidate_reopens_system_resolution(database: DBHandler) -> None:
    """A system resolution (no resolution payload) must reopen when rediscovered."""
    manager = DataIssuesManager(database)
    location = LOCATION_ETHEREUM
    event_id = _add_history_event(database, location=location)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id, location=location)
    manager.resolve_event_issues(
        kind=IssueKind.NEGATIVE_BALANCE,
        issues=[(location, '0x0000000000000000000000000000000000000001', None, 'ETH', event_id)],
    )
    assert manager.get_issue(issue_id).state == IssueState.RESOLVED

    same_id = _write_negative_balance_issue(manager, event_identifier=event_id, location=location)
    assert same_id == issue_id
    assert manager.get_issue(issue_id).state == IssueState.OPEN


def test_write_issue_changed_candidate_reopens_resolved(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    event_id = _add_history_event(database)
    issue_id = _write_negative_balance_issue(manager, event_identifier=event_id)
    manager.resolve_manually(issue_id, note='checked')

    same_id = _write_negative_balance_issue(
        manager,
        event_identifier=event_id,
        balance_before='5',
        negative_amount='-5',
    )
    assert same_id == issue_id
    issue = manager.get_issue(issue_id)
    assert issue.state == IssueState.OPEN
    assert issue.resolved_at is None
    assert issue.payload['in_memory_negative_amount'] == '-5'
    assert 'resolution' not in issue.payload


def test_dismiss_not_found(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    with pytest.raises(NotFoundError):
        manager.dismiss(999)


def test_bulk_resolvers_only_touch_states_the_table_allows(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    open_id = _write_negative_balance_issue(manager)
    unresolved_id = _write_negative_balance_issue(manager)
    manager.update_state(unresolved_id, IssueState.AUTO_REMEDIATING)
    manager.update_state(unresolved_id, IssueState.UNRESOLVED)
    dismissed_id = _write_negative_balance_issue(manager)
    manager.dismiss(dismissed_id)

    manager.resolve_superseded_negative_balance_issues(frozenset({'ETH'}))

    assert manager.get_issue(open_id).state == IssueState.RESOLVED
    assert manager.get_issue(open_id).resolved_at is not None
    assert manager.get_issue(unresolved_id).state == IssueState.RESOLVED
    assert manager.get_issue(dismissed_id).state == IssueState.DISMISSED
    assert manager.get_issue(dismissed_id).resolved_at is None


def test_resolved_issue_reopens_through_the_table(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    manager.resolve_manually(issue_id)
    assert manager.get_issue(issue_id).resolved_at is not None

    assert manager.update_state(issue_id, IssueState.OPEN).resolved_at is None
    with pytest.raises(InputError):
        manager.update_state(issue_id, IssueState.UNRESOLVED)


def test_dismissed_only_reopens_to_open_and_dismiss_is_idempotent(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    dismissed = manager.dismiss(issue_id)

    assert manager.dismiss(issue_id) == dismissed
    assert ALLOWED_STATE_TRANSITIONS[IssueState.DISMISSED] == frozenset({IssueState.OPEN})
    for state in IssueState:
        if state == IssueState.OPEN:
            continue
        with pytest.raises(InputError):
            manager.update_state(issue_id, state)

    reopened = manager.reopen(issue_id)
    assert reopened.state == IssueState.OPEN
    assert reopened.resolved_at is None
    assert 'resolution' not in reopened.payload

    manager.dismiss(issue_id)
    with (
        patch.dict(ALLOWED_STATE_TRANSITIONS, {IssueState.DISMISSED: frozenset()}),
        pytest.raises(InputError, match='Invalid data issue state transition'),
    ):
        manager.reopen(issue_id)
    assert manager.get_issue(issue_id).state == IssueState.DISMISSED


def test_resolve_unmatched_bridge_issues_except_keeps_unmatched_and_dismissed(
        database: DBHandler,
) -> None:
    manager = DataIssuesManager(database)
    ids = {}
    event_ids = {}
    for idx in (1, 2, 3):
        event_id = _add_history_event(database, group_identifier=f'group-{idx}', ts=1000 + idx)
        event_ids[idx] = event_id
        ids[idx] = manager.write_issue(
            IssueKind.UNMATCHED_BRIDGE,
            location=LOCATION_ETHEREUM,
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='ETH',
            payload={
                'event_identifier': event_id,
                'group_identifier': f'group-{idx}',
                'direction': 'deposit',
            },
            ts_start=1000,
            ts_end=1000,
        )
    manager.dismiss(ids[3])

    manager.resolve_unmatched_bridge_issues_except(still_unmatched_ids={event_ids[1]})

    assert manager.get_issue(ids[1]).state == IssueState.OPEN
    assert manager.get_issue(ids[2]).state == IssueState.RESOLVED
    assert manager.get_issue(ids[3]).state == IssueState.DISMISSED


def test_delete_issues_for_assets(database: DBHandler) -> None:
    """Deleting issues by asset removes every state/scope for those assets and leaves others."""
    manager = DataIssuesManager(database)
    spam_asset = 'eip155:1/erc20:0x1111111111111111111111111111111111111111'
    kept_asset = 'ETH'
    spam_event_id = _add_history_event(database, location_label='0x1', ts=1_000)
    kept_event_id = _add_history_event(database, location_label='0x1', ts=3_000)

    open_id = manager.write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label='0x1',
        protocol=None,
        asset=spam_asset,
        ts_start=TimestampMS(1_000),
        ts_end=TimestampMS(1_000),
        payload={
            'derived_balance_before_event': '1',
            'event_identifier': spam_event_id,
            'in_memory_negative_amount': '-1',
        },
    )
    dismissed_id = manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label='0x1',
        protocol=None,
        asset=spam_asset,
        ts_start=TimestampMS(2_000),
        ts_end=TimestampMS(2_000),
        payload={
            'delta': '1',
            'derived_balance': '0',
            'latest_event_identifier': None,
            'observed_balance': '1',
            'queried_at_ts': 2,
        },
    )
    manager.dismiss(dismissed_id)
    kept_id = manager.write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label='0x1',
        protocol=None,
        asset=kept_asset,
        ts_start=TimestampMS(3_000),
        ts_end=TimestampMS(3_000),
        payload={
            'derived_balance_before_event': '1',
            'event_identifier': kept_event_id,
            'in_memory_negative_amount': '-1',
        },
    )

    assert manager.delete_issues_for_assets([]) == 0
    assert manager.delete_issues_for_assets([spam_asset, spam_asset]) == 2
    remaining = manager.list_issues()
    assert [issue.id for issue in remaining] == [kept_id]
    assert open_id not in {issue.id for issue in remaining}

    with database.user_write() as write_cursor:
        deleted = manager.delete_issues_for_assets([kept_asset], write_cursor=write_cursor)
    assert deleted == 1
    assert manager.list_issues() == []


def test_add_to_ignored_assets_deletes_data_issues(database: DBHandler) -> None:
    """Plainly ignoring an asset deletes its persisted data issues while keeping others."""
    manager = DataIssuesManager(database)
    ignored_asset = 'eip155:1/erc20:0x1111111111111111111111111111111111111111'
    kept_asset = 'ETH'

    _write_negative_balance_issue(
        manager=manager,
        asset=ignored_asset,
        ts=1_000,
    )
    dismissed_id = _write_current_balance_mismatch_issue(
        manager=manager,
        asset=ignored_asset,
    )
    manager.dismiss(dismissed_id)
    kept_id = _write_negative_balance_issue(
        manager=manager,
        asset=kept_asset,
        ts=3_000,
    )

    with database.user_write() as write_cursor:
        deleted = database.add_to_ignored_assets(
            write_cursor=write_cursor,
            asset=Asset(ignored_asset),
        )

    assert deleted == 2
    assert [issue.id for issue in manager.list_issues()] == [kept_id]
    with database.conn.read_ctx() as cursor:
        assert ignored_asset in database.get_ignored_asset_ids(cursor)


def test_reopen_manual_filter_disposition_and_from_ts_scoping(database: DBHandler) -> None:
    from rotkehlchen.db.cache import DBCacheStatic
    from rotkehlchen.db.filtering import DataIssuesFilterQuery
    from rotkehlchen.history.data_issues.diagnostics import (
        explain_data_issue,
        serialize_issue,
    )

    manager = DataIssuesManager(database)
    mp_event_id = _add_history_event(database, group_identifier='grp-mp', ts=100_000)
    mcb_event_id = _add_history_event(database, group_identifier='grp-mcb', ts=200_000)
    swap_event_id = _add_history_event(database, group_identifier='grp-swap', ts=300_000)
    swap_event_id_2 = _add_history_event(
        database, group_identifier='grp-swap', sequence_index=1, ts=300_000,
    )
    uet_event_id = _add_history_event(
        database,
        group_identifier='grp-uet',
        location=LOCATION_KRAKEN,
        location_label='Kraken',
        ts=400_000,
    )
    mp_id = manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': mp_event_id,
            'group_identifier': 'grp-mp',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'spend',
        },
        ts_start=100_000,
        ts_end=100_000,
    )
    mcb_id = manager.write_issue(
        kind=IssueKind.MISSING_COST_BASIS,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': mcb_event_id,
            'group_identifier': 'grp-mcb',
            'requested_amount': '3',
            'covered_amount': '1',
            'uncovered_amount': '2',
            'fallback_basis': '0',
        },
        ts_start=200_000,
        ts_end=200_000,
    )
    swap_id = manager.write_issue(
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': swap_event_id,
            'group_identifier': 'grp-swap',
            'event_identifiers': [swap_event_id, swap_event_id_2],
            'present_legs': [{
                'event_identifier': swap_event_id,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['DAI'],
        },
        ts_start=300_000,
        ts_end=300_000,
    )
    uet_id = manager.write_issue(
        kind=IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
        location='kraken',
        location_label='Kraken',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': uet_event_id,
            'group_identifier': 'grp-uet',
            'subtype': 'spend',
            'amount': '1',
        },
        ts_start=400_000,
        ts_end=400_000,
    )

    # Top-level event_identifier, joined group_identifier, and dynamic suggested_actions.
    mp_issue = manager.get_issue(mp_id)
    assert mp_issue.event_identifier == mp_event_id
    assert mp_issue.group_identifier == 'grp-mp'
    assert [a['action'] for a in build_suggested_actions(mp_issue)] == [
        'set_manual_price', 'ignore_asset', 'ignore_action',
    ]
    mcb_actions = build_suggested_actions(manager.get_issue(mcb_id))
    assert [a['action'] for a in mcb_actions] == [
        'add_acquisition', 'match_transfer', 'confirm_zero_basis',
    ]
    assert mcb_actions[0]['params']['timestamp'] == 200_000  # milliseconds for CreateHistoryEvent
    assert 'entry_type' in mcb_actions[0]['requires_input']
    assert mcb_actions[1]['params'] == {'external': False}
    assert mcb_actions[2]['params'] == {'disposition': 'confirm_zero_basis'}
    swap_actions = build_suggested_actions(manager.get_issue(swap_id))
    assert [a['action'] for a in swap_actions] == [
        'ignore_group', 'unignore_asset', 'edit_event', 'dismiss_as_standalone',
    ]
    assert swap_actions[2]['params'] == {
        'identifier': swap_event_id,
        'group_identifier': 'grp-swap',
    }
    assert swap_actions[3]['params'] == {'disposition': 'dismiss_as_standalone'}
    uet_actions = build_suggested_actions(manager.get_issue(uet_id))
    assert [a['action'] for a in uet_actions] == [
        'auto_match_exchange_transfer', 'manual_match_event', 'resolve_as_external',
    ]
    assert uet_actions[0]['params'] == {}
    assert uet_actions[1]['params'] == {'asset_movement': uet_event_id, 'external': False}
    assert len(serialize_issue(mp_issue)['suggested_actions']) == 3
    assert explain_data_issue(database, mcb_id)['facts']['uncovered_amount'] == '2'
    assert explain_data_issue(database, swap_id)['facts']['excluded_assets'] == ['DAI']
    assert explain_data_issue(database, uet_id)['facts']['subtype'] == 'spend'

    # retry_auto_remediation accepts UNMATCHED_EXCHANGE_TRANSFER.
    retrying, scheduled = manager.retry_auto_remediation(uet_id)
    assert scheduled is True
    assert retrying.state == IssueState.AUTO_REMEDIATING

    # resolve_manually with disposition + manual_only filter.
    confirmed = manager.resolve_manually(
        mcb_id,
        note='zero cost airdrop',
        disposition='confirm_zero_basis',
    )
    assert confirmed.payload['resolution'] == {
        'manual': True,
        'disposition': 'confirm_zero_basis',
        'note': 'zero cost airdrop',
    }
    assert build_suggested_actions(confirmed) == []

    # Auto-resolved issue must NOT appear in manual_only=True.
    manager.resolve_event_issues_except(
        kind=IssueKind.MISSING_PRICE,
        still_active_ids=set(),
        from_ts=200_000,  # mp_id is at 100_000 -> untouched!
    )
    assert manager.get_issue(mp_id).state == IssueState.OPEN
    manager.resolve_event_issues_except(
        kind=IssueKind.MISSING_PRICE,
        still_active_ids=set(),
        from_ts=100_000,  # now resolved automatically
    )
    assert manager.get_issue(mp_id).state == IssueState.RESOLVED

    manual_only_rows = manager.list_issues(DataIssuesFilterQuery.make(manual_only=True))
    assert [row.id for row in manual_only_rows] == [mcb_id]

    # Reopen from RESOLVED and DISMISSED, and confirm cost-basis staleness on INCOMPLETE_SWAP.
    reopened_mcb = manager.reopen(mcb_id)
    assert reopened_mcb.state == IssueState.OPEN
    assert reopened_mcb.resolved_at is None
    assert 'resolution' not in reopened_mcb.payload
    with pytest.raises(InputError):
        manager.reopen(mcb_id)

    manager.dismiss(swap_id)
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    reopened_swap = manager.reopen(swap_id)
    assert reopened_swap.state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == '300000'


def test_dismiss_standalone_incomplete_swap_marks_cost_basis_stale(database: DBHandler) -> None:
    """Dismissing an INCOMPLETE_SWAP previously resolved with `dismiss_as_standalone` must mark
    cost basis stale at `ts_start`, whereas dismissing an OPEN one does not."""
    from rotkehlchen.db.cache import DBCacheStatic

    manager = DataIssuesManager(database)
    swap_event_id = _add_history_event(database, group_identifier='grp-swap-dismiss', ts=300_000)
    swap_event_id_2 = _add_history_event(
        database, group_identifier='grp-swap-dismiss', sequence_index=1, ts=300_000,
    )
    swap_id = manager.write_issue(
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': swap_event_id,
            'group_identifier': 'grp-swap-dismiss',
            'event_identifiers': [swap_event_id, swap_event_id_2],
            'present_legs': [{
                'event_identifier': swap_event_id,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['DAI'],
        },
        ts_start=300_000,
        ts_end=300_000,
    )
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )

    # Dismissing an OPEN INCOMPLETE_SWAP does not mark cost basis stale.
    manager.dismiss(swap_id)
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) is None

    # Resolving as standalone then dismissing strips the disposition and marks cost basis stale.
    manager.reopen(swap_id)
    manager.resolve_manually(swap_id, disposition='dismiss_as_standalone')
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    dismissed = manager.dismiss(swap_id)
    assert dismissed.state == IssueState.DISMISSED
    assert 'resolution' not in dismissed.payload
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == '300000'


def test_resolve_event_issues_except_with_to_ts_and_natural_keys(database: DBHandler) -> None:
    """`resolve_event_issues_except` supports exclusive `to_ts` bounds (#12.2) and matches on
    full natural keys via `still_active_keys` (#12.5)."""
    from rotkehlchen.history.data_issues.manager import event_issue_key

    manager = DataIssuesManager(database)
    event_42 = _add_history_event(database, group_identifier='grp-42', ts=100_000)
    event_99 = _add_history_event(database, group_identifier='grp-99', ts=200_000)
    old_asset_id = manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='BTC',
        payload={
            'event_identifier': event_42,
            'group_identifier': 'grp-42',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'receive',
        },
        ts_start=100_000,
        ts_end=100_000,
    )
    new_asset_id = manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='SOL',
        payload={
            'event_identifier': event_42,
            'group_identifier': 'grp-42',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'receive',
        },
        ts_start=100_000,
        ts_end=100_000,
    )
    later_id = manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': event_99,
            'group_identifier': 'grp-99',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'receive',
        },
        ts_start=200_000,
        ts_end=200_000,
    )

    # Resolve [100_000, 200_000) keeping only the new SOL natural key for event 42.
    manager.resolve_event_issues_except(
        kind=IssueKind.MISSING_PRICE,
        still_active_keys={event_issue_key(
            location=LOCATION_ETHEREUM,
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='SOL',
            event_identifier=event_42,
        )},
        from_ts=100_000,
        to_ts=200_000,
    )
    assert manager.get_issue(old_asset_id).state == IssueState.RESOLVED
    assert manager.get_issue(new_asset_id).state == IssueState.OPEN
    assert manager.get_issue(later_id).state == IssueState.OPEN


def test_resolve_manually_rejects_invalid_or_mismatched_disposition(database: DBHandler) -> None:
    """`resolve_manually` must reject unknown dispositions and kind mismatches without mutating
    issue state or cost-basis staleness (#14.4)."""
    from rotkehlchen.db.cache import DBCacheStatic

    manager = DataIssuesManager(database)
    mcb_event_id = _add_history_event(database, group_identifier='grp-mcb-disp', ts=100_000)
    swap_event_id = _add_history_event(database, group_identifier='grp-swap-disp', ts=200_000)
    swap_event_id_2 = _add_history_event(
        database, group_identifier='grp-swap-disp', sequence_index=1, ts=200_000,
    )
    mcb_id = manager.write_issue(
        kind=IssueKind.MISSING_COST_BASIS,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': mcb_event_id,
            'group_identifier': 'grp-mcb-disp',
            'requested_amount': '1',
            'covered_amount': '0',
            'uncovered_amount': '1',
            'fallback_basis': '0',
        },
        ts_start=100_000,
        ts_end=100_000,
    )
    swap_id = manager.write_issue(
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': swap_event_id,
            'group_identifier': 'grp-swap-disp',
            'event_identifiers': [swap_event_id, swap_event_id_2],
            'present_legs': [{
                'event_identifier': swap_event_id,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['DAI'],
        },
        ts_start=200_000,
        ts_end=200_000,
    )
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )

    with pytest.raises(InputError, match='not valid for incomplete_swap'):
        manager.resolve_manually(swap_id, disposition='standalone')
    with pytest.raises(InputError, match='not valid for missing_cost_basis'):
        manager.resolve_manually(mcb_id, disposition='dismiss_as_standalone')
    with pytest.raises(InputError, match='not valid for incomplete_swap'):
        manager.resolve_manually(swap_id, disposition='confirm_zero_basis')

    assert manager.get_issue(mcb_id).state == IssueState.OPEN
    assert manager.get_issue(swap_id).state == IssueState.OPEN
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) is None


def test_reopen_auto_resolved_and_dismissed_cost_basis_issues_marks_stale(
        database: DBHandler,
) -> None:
    """Reopening auto-resolved or dismissed cost-basis issues marks cost basis stale so the
    next pass re-evaluates them; reopening a manually confirmed non-swap issue or a
    non-cost-basis issue does not."""
    from rotkehlchen.db.cache import DBCacheStatic

    manager = DataIssuesManager(database)

    def _clear_stale_markers() -> None:
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name IN (?, ?)',
                (
                    DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,
                    DBCacheStatic.STALE_BALANCES_FROM_TS.value,
                ),
            )

    def _get_stale_markers() -> tuple[str | None, str | None]:
        with database.conn.read_ctx() as cursor:
            return (
                database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS),
                database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS),
            )

    addr = '0x0000000000000000000000000000000000000001'
    auto_resolved_cases: list[tuple[IssueKind, DataIssuePayload, int]] = [
        (
            IssueKind.MISSING_PRICE,
            {
                'event_identifier': _add_history_event(
                    database, group_identifier='grp-mp', ts=100_000,
                ),
                'group_identifier': 'grp-mp',
                'to_asset': 'USD',
                'amount': '1',
                'direction': 'receive',
            },
            100_000,
        ),
        (
            IssueKind.MISSING_COST_BASIS,
            {
                'event_identifier': _add_history_event(
                    database, group_identifier='grp-mcb', ts=200_000,
                ),
                'group_identifier': 'grp-mcb',
                'requested_amount': '1',
                'covered_amount': '0',
                'uncovered_amount': '1',
                'fallback_basis': '0',
            },
            200_000,
        ),
        (
            IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
            {
                'event_identifier': _add_history_event(
                    database, group_identifier='grp-uet', ts=300_000,
                ),
                'group_identifier': 'grp-uet',
                'subtype': 'spend',
                'amount': '1',
            },
            300_000,
        ),
        (
            IssueKind.INVALID_EVENT_AMOUNT,
            {
                'event_identifier': _add_history_event(database, ts=400_000),
                'amount': '-1',
            },
            400_000,
        ),
    ]
    for kind, payload, ts in auto_resolved_cases:
        issue_id = manager.write_issue(
            kind=kind,
            location=LOCATION_ETHEREUM,
            location_label=addr,
            protocol=None,
            asset='ETH',
            payload=payload,
            ts_start=ts,
            ts_end=ts,
        )
        manager.resolve_event_issues_except(kind=kind, still_active_ids=set())
        assert manager.get_issue(issue_id).state == IssueState.RESOLVED

        _clear_stale_markers()
        reopened = manager.reopen(issue_id)
        assert reopened.state == IssueState.OPEN
        assert _get_stale_markers() == (str(ts), None)

    # Dismissing then reopening a non-swap cost-basis issue also marks cost basis stale.
    dismissed_mp_id = manager.write_issue(
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=addr,
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': _add_history_event(
                database, group_identifier='grp-mp-dismiss', ts=500_000,
            ),
            'group_identifier': 'grp-mp-dismiss',
            'to_asset': 'USD',
            'amount': '1',
            'direction': 'receive',
        },
        ts_start=500_000,
        ts_end=500_000,
    )
    manager.dismiss(dismissed_mp_id)
    _clear_stale_markers()
    assert manager.reopen(dismissed_mp_id).state == IssueState.OPEN
    assert _get_stale_markers() == ('500000', None)

    # Reopening a manually resolved non-swap cost-basis issue does NOT mark cost basis stale.
    manual_mcb_id = manager.write_issue(
        kind=IssueKind.MISSING_COST_BASIS,
        location=LOCATION_ETHEREUM,
        location_label=addr,
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': _add_history_event(
                database, group_identifier='grp-mcb-manual', ts=600_000,
            ),
            'group_identifier': 'grp-mcb-manual',
            'requested_amount': '1',
            'covered_amount': '0',
            'uncovered_amount': '1',
            'fallback_basis': '0',
        },
        ts_start=600_000,
        ts_end=600_000,
    )
    manager.resolve_manually(manual_mcb_id, disposition='confirm_zero_basis')
    _clear_stale_markers()
    assert manager.reopen(manual_mcb_id).state == IssueState.OPEN
    assert _get_stale_markers() == (None, None)

    # Reopening a manually resolved standalone INCOMPLETE_SWAP DOES mark cost basis stale.
    manual_swap_event_id = _add_history_event(
        database, group_identifier='grp-swap-manual', ts=700_000,
    )
    manual_swap_event_id_2 = _add_history_event(
        database, group_identifier='grp-swap-manual', sequence_index=1, ts=700_000,
    )
    manual_swap_id = manager.write_issue(
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label=addr,
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': manual_swap_event_id,
            'group_identifier': 'grp-swap-manual',
            'event_identifiers': [manual_swap_event_id, manual_swap_event_id_2],
            'present_legs': [{
                'event_identifier': manual_swap_event_id,
                'subtype': 'spend',
                'asset': 'ETH',
                'amount': '1',
            }],
            'missing_or_excluded_reason': 'ignored_asset',
            'excluded_assets': ['DAI'],
        },
        ts_start=700_000,
        ts_end=700_000,
    )
    manager.resolve_manually(manual_swap_id, disposition='dismiss_as_standalone')
    _clear_stale_markers()
    assert manager.reopen(manual_swap_id).state == IssueState.OPEN
    assert _get_stale_markers() == ('700000', None)

    # Reopening an auto-resolved non-cost-basis issue does NOT mark cost basis stale.
    neg_bal_id = _write_negative_balance_issue(manager, ts=800_000)
    manager.update_state(neg_bal_id, IssueState.RESOLVED)
    _clear_stale_markers()
    assert manager.reopen(neg_bal_id).state == IssueState.OPEN
    assert _get_stale_markers() == (None, None)


def test_deleting_highest_event_cascades_issue_and_never_reuses_identifier(
        database: DBHandler,
) -> None:
    """Deleting the highest event (or all events, or after duplicate INSERT OR IGNORE) cascades
    its issue away and still gives subsequent inserts strictly greater identifiers."""
    events_db = DBHistoryEvents(database)
    manager = DataIssuesManager(database)

    earlier_event_id = _add_history_event(database, group_identifier='eth-earlier', ts=1_000)
    eth_event_id = _add_history_event(
        database, group_identifier='eth-highest', asset=A_ETH, ts=2_000,
    )
    assert eth_event_id > earlier_event_id
    eth_issue_id = _write_negative_balance_issue(
        manager, event_identifier=eth_event_id, asset='ETH', ts=2_000,
    )

    with database.user_write() as write_cursor:
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(eth_event_id,),
        ) == 1

    assert manager.list_issues() == []
    with pytest.raises(NotFoundError):
        manager.get_issue(eth_issue_id)

    dai_event_id = _add_history_event(
        database, group_identifier='dai-replacement', asset=A_DAI, ts=3_000,
    )
    assert dai_event_id > eth_event_id
    assert manager.list_issues() == []

    # Repeat after deleting ALL history events.
    dai_issue_id = _write_negative_balance_issue(
        manager, event_identifier=dai_event_id, asset='DAI', ts=3_000,
    )
    with database.user_write() as write_cursor:
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='',
            where_bindings=(),
        ) == 2

    assert manager.list_issues() == []
    with pytest.raises(NotFoundError):
        manager.get_issue(dai_issue_id)

    after_clear_id = _add_history_event(
        database, group_identifier='dai-after-clear', asset=A_DAI, ts=4_000,
    )
    assert after_clear_id > dai_event_id
    assert manager.list_issues() == []

    # Duplicate INSERT OR IGNORE between inserts must not regress monotonic identifier assignment.
    duplicate_event = HistoryEvent(
        group_identifier='dai-after-clear',
        sequence_index=0,
        timestamp=TimestampMS(4_000),
        location=LOCATION_ETHEREUM,
        location_label='0x0000000000000000000000000000000000000001',
        asset=A_DAI,
        amount=ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
    )
    with database.user_write() as write_cursor:
        assert events_db.add_history_event(write_cursor, duplicate_event) is None
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(after_clear_id,),
        ) == 1

    after_dup_id = _add_history_event(
        database, group_identifier='eth-after-dup', asset=A_ETH, ts=5_000,
    )
    assert after_dup_id > after_clear_id
    assert manager.list_issues() == []


def test_delete_event_cascades_all_issue_states_and_preserves_bucket_issues(
        database: DBHandler,
) -> None:
    """ON DELETE CASCADE removes event-scoped issues in every state while keeping bucket-scoped
    (event_identifier IS NULL) issues intact."""
    events_db = DBHistoryEvents(database)
    manager = DataIssuesManager(database)

    event_ids: list[int] = []
    event_issue_ids: dict[IssueState, int] = {}
    for idx, state in enumerate(IssueState):
        event_id = _add_history_event(database, ts=1_000 + idx)
        event_ids.append(event_id)
        issue_id = _write_negative_balance_issue(
            manager,
            event_identifier=event_id,
            ts=1_000 + idx,
        )
        if state == IssueState.AUTO_REMEDIATING:
            manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
        elif state == IssueState.UNRESOLVED:
            manager.update_state(issue_id, IssueState.AUTO_REMEDIATING)
            manager.update_state(issue_id, IssueState.UNRESOLVED)
        elif state == IssueState.RESOLVED:
            manager.resolve_manually(issue_id, note='checked')
        elif state == IssueState.DISMISSED:
            manager.dismiss(issue_id)
        assert manager.get_issue(issue_id).state == state
        event_issue_ids[state] = issue_id

    bucket_open_id = _write_current_balance_mismatch_issue(manager, asset='ETH')
    bucket_dismissed_id = _write_current_balance_mismatch_issue(manager, asset='DAI')
    manager.dismiss(bucket_dismissed_id)

    with database.user_write() as write_cursor:
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause=f'WHERE identifier IN ({",".join("?" * len(event_ids))})',
            where_bindings=tuple(event_ids),
        ) == len(event_ids)

    for issue_id in event_issue_ids.values():
        with pytest.raises(NotFoundError):
            manager.get_issue(issue_id)

    assert manager.get_issue(bucket_open_id).state == IssueState.OPEN
    assert manager.get_issue(bucket_dismissed_id).state == IssueState.DISMISSED
    assert {issue.id for issue in manager.list_issues()} == {bucket_open_id, bucket_dismissed_id}


def test_raw_sql_and_tracked_delete_cascade_identically_and_rollback_restores(
        database: DBHandler,
) -> None:
    """Raw SQL DELETE and delete_events_and_track cascade identically, and rolling back a
    transaction restores both the deleted history event and its cascaded data issue."""
    events_db = DBHistoryEvents(database)
    manager = DataIssuesManager(database)

    raw_event_id = _add_history_event(database, ts=1_000)
    tracked_event_id = _add_history_event(database, ts=2_000)
    rollback_event_id = _add_history_event(database, ts=3_000)

    raw_issue_id = _write_negative_balance_issue(manager, event_identifier=raw_event_id, ts=1_000)
    tracked_issue_id = _write_negative_balance_issue(
        manager, event_identifier=tracked_event_id, ts=2_000,
    )
    rollback_issue_id = _write_negative_balance_issue(
        manager, event_identifier=rollback_event_id, ts=3_000,
    )

    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM history_events WHERE identifier = ?', (raw_event_id,))
    with pytest.raises(NotFoundError):
        manager.get_issue(raw_issue_id)
    assert manager.get_issue(tracked_issue_id).state == IssueState.OPEN
    assert manager.get_issue(rollback_issue_id).state == IssueState.OPEN

    with database.user_write() as write_cursor:
        assert events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(tracked_event_id,),
        ) == 1
    with pytest.raises(NotFoundError):
        manager.get_issue(tracked_issue_id)
    assert manager.get_issue(rollback_issue_id).state == IssueState.OPEN

    class _RollbackSentinelError(Exception):
        pass

    def _delete_and_abort() -> None:
        with database.user_write() as write_cursor:
            write_cursor.execute(
                'DELETE FROM history_events WHERE identifier = ?',
                (rollback_event_id,),
            )
            assert write_cursor.execute(
                'SELECT 1 FROM data_issues WHERE id = ?',
                (rollback_issue_id,),
            ).fetchone() is None
            raise _RollbackSentinelError

    with pytest.raises(_RollbackSentinelError):
        _delete_and_abort()

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM history_events WHERE identifier = ?',
            (rollback_event_id,),
        ).fetchone() == (rollback_event_id,)
    restored_issue = manager.get_issue(rollback_issue_id)
    assert restored_issue.event_identifier == rollback_event_id
    assert restored_issue.state == IssueState.OPEN


def test_data_issues_id_autoincrement_is_strictly_monotonic_after_cascade(
        database: DBHandler,
) -> None:
    """Deleting an event+issue and inserting a new issue assigns a strictly greater data_issues.id."""  # noqa: E501
    events_db = DBHistoryEvents(database)
    manager = DataIssuesManager(database)

    first_event_id = _add_history_event(database, ts=1_000)
    first_issue_id = _write_negative_balance_issue(
        manager, event_identifier=first_event_id, ts=1_000,
    )

    with database.user_write() as write_cursor:
        events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(first_event_id,),
        )

    second_event_id = _add_history_event(database, ts=2_000)
    second_issue_id = _write_negative_balance_issue(
        manager, event_identifier=second_event_id, ts=2_000,
    )

    assert second_event_id > first_event_id
    assert second_issue_id > first_issue_id
    with pytest.raises(NotFoundError):
        manager.get_issue(first_issue_id)
    assert manager.get_issue(second_issue_id).event_identifier == second_event_id


def test_write_issue_with_state_missing_parent_raises_stale_history_other_fk_propagates(
        database: DBHandler,
) -> None:
    """Missing parent history_events row raises StaleHistoryError, while unrelated FK
    IntegrityErrors (such as an invalid location) still propagate as IntegrityError."""
    manager = DataIssuesManager(database)
    events_db = DBHistoryEvents(database)

    # Nonexistent event_identifier -> StaleHistoryError wrapping SQLITE_CONSTRAINT_FOREIGNKEY.
    with pytest.raises(StaleHistoryError) as missing_exc:
        manager.write_issue_with_state(
            kind=IssueKind.NEGATIVE_BALANCE,
            location=LOCATION_ETHEREUM,
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='ETH',
            payload={
                'event_identifier': 999_999,
                'in_memory_negative_amount': '-1',
                'derived_balance_before_event': '0',
            },
            ts_start=1_000,
            ts_end=1_000,
        )
    assert isinstance(missing_exc.value.__cause__, sqlcipher.IntegrityError)  # pylint: disable=no-member
    assert (
        getattr(missing_exc.value.__cause__, 'sqlite_errorcode', None)
        == sqlcipher.SQLITE_CONSTRAINT_FOREIGNKEY  # pylint: disable=no-member
    )

    # Deleted event_identifier -> StaleHistoryError.
    deleted_event_id = _add_history_event(database, ts=1_500)
    with database.user_write() as write_cursor:
        events_db.delete_events_and_track(
            write_cursor=write_cursor,
            where_clause='WHERE identifier = ?',
            where_bindings=(deleted_event_id,),
        )
    with pytest.raises(StaleHistoryError):
        manager.write_issue_with_state(
            kind=IssueKind.NEGATIVE_BALANCE,
            location=LOCATION_ETHEREUM,
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='ETH',
            payload={
                'event_identifier': deleted_event_id,
                'in_memory_negative_amount': '-1',
                'derived_balance_before_event': '0',
            },
            ts_start=1_500,
            ts_end=1_500,
        )

    # Valid existing parent event but invalid location FK -> propagates IntegrityError.
    existing_event_id = _add_history_event(database, ts=2_000)
    with pytest.raises(sqlcipher.IntegrityError) as location_exc:  # pylint: disable=no-member
        manager.write_issue_with_state(
            kind=IssueKind.NEGATIVE_BALANCE,
            location='nonexistent_location',
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='ETH',
            payload={
                'event_identifier': existing_event_id,
                'in_memory_negative_amount': '-1',
                'derived_balance_before_event': '0',
            },
            ts_start=2_000,
            ts_end=2_000,
        )
    assert (
        getattr(location_exc.value, 'sqlite_errorcode', None)
        == sqlcipher.SQLITE_CONSTRAINT_FOREIGNKEY  # pylint: disable=no-member
    )

    # Bucket-scoped issue (event_identifier IS NULL) with invalid location FK -> IntegrityError.
    with pytest.raises(sqlcipher.IntegrityError):  # pylint: disable=no-member
        manager.write_issue_with_state(
            kind=IssueKind.CURRENT_BALANCE_MISMATCH,
            location='nonexistent_location',
            location_label='0x0000000000000000000000000000000000000001',
            protocol=None,
            asset='ETH',
            payload={
                'derived_balance': '1',
                'observed_balance': '2',
                'delta': '1',
                'queried_at_ts': 2_000,
                'latest_event_identifier': None,
            },
            ts_start=1_000,
            ts_end=2_000,
        )


def test_balance_retries_preserve_transaction_comparison(database: DBHandler) -> None:
    manager = DataIssuesManager(database)
    issue_id = _write_negative_balance_issue(manager)
    comparison = {'strategy': 'redecode_customized_transactions', 'transactions': [{'id': 1}]}
    manager.append_auto_remediation_attempt(issue_id, comparison)
    for timestamp in range(MAX_REMEDIATION_ATTEMPTS + 1):
        manager.append_auto_remediation_attempt(issue_id, {
            'strategy': 'balance_divergence', 'timestamp': timestamp, 'success': False,
        })

    attempts = manager.get_issue(issue_id).auto_remediation_attempts
    assert len(attempts) == MAX_REMEDIATION_ATTEMPTS
    assert attempts[0] == comparison
    assert [a['timestamp'] for a in attempts[1:]] == list(range(2, MAX_REMEDIATION_ATTEMPTS + 1))
