import contextlib
import contextvars
import datetime
import json
import threading
import time
from http import HTTPStatus
from unittest.mock import Mock, patch
from urllib.parse import quote

import pytest
import requests
from google.auth.exceptions import RefreshError

from rotkehlchen.api.result import FailResult
from rotkehlchen.api.services.integrations import IntegrationsService
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency.cancellation import (
    CancellationToken,
    TaskCancelledError,
    run_cancellable,
)
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.calendar import CalendarEntry, CalendarFilterQuery, DBCalendar
from rotkehlchen.errors.api import AuthenticationError
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.google_calendar import (
    CALENDAR_404_RETRY_BASE_DELAY,
    GOOGLE_CALENDAR_API_BASE,
    ROTKI_EVENT_ID_PROPERTY,
    GoogleCalendarAPI,
    GoogleCalendarSyncInProgressError,
    _BearerAuth,
)
from rotkehlchen.types import SupportedBlockchain, Timestamp


@pytest.fixture(autouse=True)
def _no_404_retry_delay(monkeypatch):
    """Avoid real backoff sleeps across 404 tests unless explicitly asserted."""
    monkeypatch.setattr(
        'rotkehlchen.externalapis.google_calendar.CALENDAR_404_RETRY_BASE_DELAY',
        0.0,
    )


@pytest.fixture(name='google_calendar_api')
def fixture_google_calendar_api(database):
    """Create a GoogleCalendarAPI instance for testing."""
    return GoogleCalendarAPI(database)


def _store_credentials(
        database,
        token='mock_token',  # noqa: S107
        refresh_token='mock_refresh_token',  # noqa: S107
        user_email=None,
        calendar_id=None,
        connection_id=None,
):
    """Helper to store credentials in database."""
    creds_data = {
        'token': token,
        'refresh_token': refresh_token,
    }
    if connection_id:
        creds_data['connection_id'] = connection_id
    if user_email:
        creds_data['user_email'] = user_email
    if calendar_id:
        creds_data['calendar_id'] = calendar_id

    with database.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT INTO key_value_cache (name, value) VALUES (?, ?)',
            ('google_calendar_credentials', json.dumps(creds_data)),
        )


def _stored_credentials(database):
    with database.conn.read_ctx() as cursor:
        row = cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            ('google_calendar_credentials',),
        ).fetchone()
    return json.loads(row[0]) if row is not None else None


def _create_mock_credentials(
        valid=True,
        expired=False,
        token='mock_token',  # noqa: S107
        refresh_token='mock_refresh_token',  # noqa: S107
        scopes=None,
):
    """Helper to create mock credentials."""
    mock_creds = Mock()
    mock_creds.valid = valid
    mock_creds.expired = expired
    mock_creds.token = token
    mock_creds.refresh_token = refresh_token
    mock_creds.scopes = scopes or ['https://www.googleapis.com/auth/calendar.app.created']
    return mock_creds


def _calendar_response(status_code=200, json_data=None, text=''):
    """Helper to create a mock Calendar API response."""
    response = Mock(spec=requests.Response)
    response.status_code = status_code
    response.ok = status_code < 400
    response.text = text
    if json_data is not None:
        response.json.return_value = json_data
    else:
        response.json.side_effect = requests.exceptions.JSONDecodeError('bad', text, 0)
    return response


def _calendar_url(calendar_id):
    return f'{GOOGLE_CALENDAR_API_BASE}/calendars/{quote(calendar_id, safe="")}'


def _events_url(calendar_id):
    return f'{_calendar_url(calendar_id)}/events'


def _store_entries(database, entries):
    """Persist test entries and return their actual sync IDs in insertion order."""
    calendar = DBCalendar(database)
    identifiers = [calendar.create_calendar_entry(entry) for entry in entries]
    ids = {
        entry.identifier: sync_id for entry, sync_id in
        calendar.query_calendar_entries_with_sync_ids(CalendarFilterQuery.make())
    }
    return [ids[identifier] for identifier in identifiers]


def _rotki_event_item(event_id, sync_id, summary, start_dt):
    """Build a mocked Google Calendar event item tagged with rotki's private property."""
    return {
        'id': event_id,
        'etag': '"tagged-v1"',
        'summary': summary,
        'start': {'dateTime': start_dt},
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
    }


def _route_request(routes):
    """Build a Session.request side effect serving (method, url) -> response(s).

    A list value is consumed one response per matching call, in order.
    """
    def handler(method, url, **_kwargs):
        key = (method, url)
        assert key in routes, f'Unexpected calendar request: {method} {url}'
        value = routes[key]
        return value.pop(0) if isinstance(value, list) else value

    return handler


def _calendar_entry(
        identifier,
        name,
        timestamp,
        description='',
        counterparty=None,
        address=None,
        blockchain=None,
):
    return CalendarEntry(
        identifier=identifier,
        name=name,
        description=description,
        timestamp=timestamp,
        counterparty=counterparty,
        address=address,
        blockchain=blockchain,
        color=None,
        auto_delete=False,
    )


def _create_mock_response(status_code=200, json_data=None, text=''):
    """Helper to create mock HTTP response for the OAuth endpoints."""
    mock_response = Mock()
    mock_response.status_code = status_code
    mock_response.text = text
    if json_data:
        mock_response.json.return_value = json_data
    return mock_response


def test_init(google_calendar_api, database):
    """Test initialization of GoogleCalendarAPI."""
    assert google_calendar_api.db == database
    assert isinstance(google_calendar_api._session, requests.Session)
    assert google_calendar_api._credentials is None


def test_is_authenticated_no_credentials(google_calendar_api):
    """Test is_authenticated when no credentials are stored."""
    assert google_calendar_api.is_authenticated() is False


def test_is_authenticated_with_valid_credentials(google_calendar_api, database):
    """Test is_authenticated with valid stored credentials."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds):
        assert google_calendar_api.is_authenticated() is True


def test_is_authenticated_wrong_scope(google_calendar_api, database):
    """Test is_authenticated when credentials have wrong scope."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials(scopes=['https://www.googleapis.com/auth/gmail.readonly'])

    with patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds):
        assert google_calendar_api.is_authenticated() is False


def test_get_credentials_refresh_error(google_calendar_api, database):
    """Test _get_credentials when refresh fails."""
    _store_credentials(database, token='old_token', refresh_token='bad_refresh_token')

    mock_creds = _create_mock_credentials(valid=False, expired=True)
    mock_creds.refresh.side_effect = RefreshError('Token refresh failed')

    with patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds):
        result = google_calendar_api._get_credentials()
        assert result is None


def test_get_credentials_json_error(google_calendar_api, database):
    """Test _get_credentials with invalid JSON in database."""
    with database.conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT INTO key_value_cache (name, value) VALUES (?, ?)',
            ('google_calendar_credentials', 'invalid json'),
        )

    result = google_calendar_api._get_credentials()
    assert result is None


def test_get_connected_user_email_success(google_calendar_api, database):
    """Test get_connected_user_email successful retrieval from stored data."""
    _store_credentials(database, user_email='test@example.com')

    email = google_calendar_api.get_connected_user_email()
    assert email == 'test@example.com'


def test_get_connected_user_email_from_api(google_calendar_api, database):
    """Test get_connected_user_email when email not in stored credentials."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()
    mock_response = _create_mock_response(json_data={'email': 'api@example.com'})

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('requests.get', return_value=mock_response),
    ):
        email = google_calendar_api.get_connected_user_email()
        assert email == 'api@example.com'


def test_get_connected_user_email_api_error(google_calendar_api, database):
    """Test get_connected_user_email when API call fails."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()
    mock_response = _create_mock_response(status_code=401)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('requests.get', return_value=mock_response),
    ):
        email = google_calendar_api.get_connected_user_email()
        assert email is None


def test_disconnect(google_calendar_api, database):
    """Test disconnect removes stored credentials."""
    # Store some data first
    _store_credentials(database)

    result = google_calendar_api.disconnect()
    assert result == {'success': True}

    # Verify data was deleted
    with database.conn.read_ctx() as cursor:
        count = cursor.execute(
            'SELECT COUNT(*) FROM key_value_cache WHERE name IN (?, ?)',
            ('google_calendar_credentials', 'google_calendar_client_config'),
        ).fetchone()[0]
        assert count == 0


def test_calendar_request_not_authenticated(google_calendar_api):
    """Test _calendar_request raises AuthenticationError when not authenticated."""
    with pytest.raises(AuthenticationError, match='Google Calendar not authenticated'):
        google_calendar_api._calendar_request('GET', '/calendars/cal/events')


@pytest.mark.parametrize(
    ('valid', 'token'),
    [
        (False, 'mock_token'),
        (True, ''),
        (True, None),
    ],
)
def test_calendar_request_invalid_or_empty_credentials(
        google_calendar_api,
        database,
        valid,
        token,
):
    """Invalid or empty credentials raise AuthenticationError without sending a request."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials(valid=valid, token=token)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request') as request_mock,
    ):
        with pytest.raises(AuthenticationError, match='Google Calendar not authenticated'):
            google_calendar_api._calendar_request('GET', '/calendars/cal/events')
        with pytest.raises(AuthenticationError, match='Google Calendar not authenticated'):
            google_calendar_api._get_or_create_calendar()

    request_mock.assert_not_called()


def test_calendar_request_sends_authenticated_request(google_calendar_api, database):
    """Test _calendar_request sends method, URL, bearer auth hook, params, body, and redirect policy."""  # noqa: E501
    _store_credentials(database)
    mock_creds = _create_mock_credentials()
    response = _calendar_response(json_data={'id': 'cal'})

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=response,
        ) as request_mock,
    ):
        result = google_calendar_api._calendar_request(
            'POST',
            '/calendars',
            params={'fields': 'id'},
            json_body={'summary': 'Rotki Events'},
        )

    assert result is response
    request_mock.assert_called_once_with(
        method='POST',
        url=f'{GOOGLE_CALENDAR_API_BASE}/calendars',
        auth=_BearerAuth('mock_token'),
        params={'fields': 'id'},
        json={'summary': 'Rotki Events'},
        allow_redirects=False,
        timeout=30,
        headers=None,
    )


def test_calendar_request_preserves_bearer_auth_with_netrc(
        google_calendar_api,
        database,
        tmp_path,
        monkeypatch,
):
    """A matching .netrc entry for www.googleapis.com must not override Bearer auth."""
    netrc_path = tmp_path / '.netrc'
    netrc_path.write_text('machine www.googleapis.com login netrc_user password netrc_pass\n')
    netrc_path.chmod(0o600)
    monkeypatch.setenv('NETRC', str(netrc_path))

    _store_credentials(database)
    mock_creds = _create_mock_credentials(token='oauth_bearer_token')
    captured_requests: list[requests.PreparedRequest] = []

    def fake_send(prepared_request, **_kwargs):
        captured_requests.append(prepared_request)
        return _calendar_response(json_data={'items': []})

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'send', side_effect=fake_send),
    ):
        google_calendar_api._calendar_request('GET', '/calendars/cal/events')

    assert google_calendar_api._session.trust_env is True
    assert len(captured_requests) == 1
    assert captured_requests[0].headers['Authorization'] == 'Bearer oauth_bearer_token'


def test_get_or_create_calendar_rejects_redirect(google_calendar_api, database):
    """A 307 redirect on POST /calendars is not followed and fails with REMOTE_REJECTED."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=307, text='Temporary Redirect'),
        ) as request_mock,
        pytest.raises(RemoteError, match='Failed to get or create Rotki calendar') as excinfo,
    ):
        google_calendar_api._get_or_create_calendar()

    assert excinfo.value.cause == FailureCause.REMOTE_REJECTED
    assert request_mock.call_args.kwargs['allow_redirects'] is False


def test_sync_events_write_redirect_not_counted_as_success(google_calendar_api, database):
    """A 307 redirect on event POST/PUT is not followed and is recorded as an error."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [
        _calendar_entry(1, 'Updated Event', first_ts),
        _calendar_entry(2, 'Created Event', second_ts),
    ])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_1',
                sync_ids[0],
                'Updated Event',
                datetime.datetime.fromtimestamp(first_ts, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("rotki_cal")}/existing_1'): _calendar_response(
            status_code=307,
            text='Temporary Redirect',
        ),
        ('POST', _events_url('rotki_cal')): _calendar_response(
            status_code=307,
            text='Temporary Redirect',
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 2
    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert len(result['errors']) == 2
    write_calls = [
        c for c in request_mock.call_args_list if c.kwargs['method'] in {'POST', 'PATCH'}
    ]
    assert len(write_calls) == 2
    assert all(c.kwargs['allow_redirects'] is False for c in write_calls)


def test_calendar_request_network_error(google_calendar_api, database):
    """Test _calendar_request wraps network failures in RemoteError."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=requests.ConnectionError('no route'),
        ),
        pytest.raises(RemoteError, match='Failed to connect to Google Calendar API') as excinfo,
    ):
        google_calendar_api._calendar_request('GET', '/calendars/cal/events')

    assert excinfo.value.cause == FailureCause.NETWORK


def test_get_or_create_calendar_not_authenticated(google_calendar_api):
    """Test _get_or_create_calendar raises AuthenticationError when not authenticated."""
    with pytest.raises(AuthenticationError, match='Google Calendar not authenticated'):
        google_calendar_api._get_or_create_calendar()


def test_get_or_create_calendar_existing(google_calendar_api, database):
    """Test _get_or_create_calendar returns existing calendar_id without any API call."""
    _store_credentials(database, user_email='test@example.com', calendar_id='existing_rotki_cal')
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request') as request_mock,
    ):
        calendar_id = google_calendar_api._get_or_create_calendar()
        assert calendar_id == 'existing_rotki_cal'
        request_mock.assert_not_called()


def test_get_or_create_calendar_create_new(google_calendar_api, database):
    """Test _get_or_create_calendar creates and stores a new calendar."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(json_data={'id': 'new_rotki_cal'}),
        ) as request_mock,
    ):
        calendar_id = google_calendar_api._get_or_create_calendar()

    assert calendar_id == 'new_rotki_cal'
    assert _stored_credentials(database)['calendar_id'] == 'new_rotki_cal'
    assert request_mock.call_args.kwargs['method'] == 'POST'
    assert request_mock.call_args.kwargs['url'] == f'{GOOGLE_CALENDAR_API_BASE}/calendars'
    assert request_mock.call_args.kwargs['json']['summary'] == 'Rotki Events'
    assert request_mock.call_args.kwargs['json']['timeZone'] == 'UTC'


@pytest.mark.parametrize('payload', [{}, {'id': ''}, {'id': 123}])
def test_get_or_create_calendar_missing_id(google_calendar_api, database, payload):
    """Missing or non-string calendar id in POST /calendars raises BAD_DATA RemoteError."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(json_data=payload),
        ),
        pytest.raises(RemoteError, match='without a valid ID') as excinfo,
    ):
        google_calendar_api._get_or_create_calendar()

    assert excinfo.value.cause == FailureCause.BAD_DATA


def test_get_or_create_calendar_unauthorized(google_calendar_api, database):
    """Test _get_or_create_calendar classifies 401 as FailureCause.AUTH."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=401, text='Invalid Credentials'),
        ),
        pytest.raises(RemoteError, match='authentication failed') as excinfo,
    ):
        google_calendar_api._get_or_create_calendar()

    assert excinfo.value.cause == FailureCause.AUTH


def test_get_or_create_calendar_insufficient_permissions(google_calendar_api, database):
    """Test _get_or_create_calendar handles insufficient permissions."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(
                status_code=403,
                text='Request had insufficient authentication scopes.',
            ),
        ),
        pytest.raises(RemoteError, match='Insufficient permissions') as excinfo,
    ):
        google_calendar_api._get_or_create_calendar()

    assert excinfo.value.cause == FailureCause.AUTH


def test_get_or_create_calendar_remote_error(google_calendar_api, database):
    """Test _get_or_create_calendar surfaces other API errors as RemoteError."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=500, text='backend error'),
        ),
        pytest.raises(RemoteError, match='Failed to get or create Rotki calendar') as excinfo,
    ):
        google_calendar_api._get_or_create_calendar()

    assert excinfo.value.cause == FailureCause.REMOTE_REJECTED


def test_sync_events_empty_list(google_calendar_api):
    """Test sync_events with empty event list."""
    _store_credentials(google_calendar_api.db)
    result = google_calendar_api.sync_events()
    assert result == {
        'success': True,
        'calendar_id': '',
        'events_processed': 0,
        'events_created': 0,
        'events_updated': 0,
        'message': 'No calendar events found to sync',
    }


def test_sync_events_success(google_calendar_api, database):
    """Test sync_events creates and updates events successfully."""
    # A real calendar ID contains '@', which must be percent-escaped in the URL path
    calendar_id = 'rotki_cal@group.calendar.google.com'
    _store_credentials(database, user_email='test@example.com', calendar_id=calendar_id)
    mock_creds = _create_mock_credentials()

    ens_timestamp = Timestamp(int(
        datetime.datetime.now(tz=datetime.UTC).timestamp() + DAY_IN_SECONDS,
    ))
    crv_timestamp = Timestamp(int(
        datetime.datetime.now(tz=datetime.UTC).timestamp() + 2 * DAY_IN_SECONDS,
    ))
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT OR IGNORE INTO blockchain_accounts (blockchain, account) VALUES (?, ?)',
            ('ETH', (address := string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65'))),  # noqa: E501
        )
    sync_ids = _store_entries(database, [
        _calendar_entry(
            identifier=1,
            name='ENS Renewal',
            timestamp=ens_timestamp,
            description='Renew ENS domain',
            counterparty='ENS',
            address=address,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
        _calendar_entry(
            identifier=2,
            name='CRV Unlock',
            timestamp=crv_timestamp,
            description='CRV tokens unlock',
            counterparty='Curve',
        ),
    ])

    routes = {
        ('GET', _events_url(calendar_id)): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event',
                sync_ids[0],
                'ENS Renewal',
                datetime.datetime.fromtimestamp(ens_timestamp, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url(calendar_id)}/existing_event'): _calendar_response(json_data={}),
        ('POST', _events_url(calendar_id)): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 2
    assert result['events_created'] == 1  # CRV Unlock
    assert result['events_updated'] == 1  # ENS Renewal
    assert result['calendar_id'] == calendar_id
    assert 'errors' not in result

    list_call, update_call, create_call = request_mock.call_args_list
    assert list_call.kwargs['params'] == {
        'maxResults': 2500,
        'fields': (
            'items(id,etag,status,summary,description,start,end,reminders,extendedProperties,'
            'attendees,attendeesOmitted,organizer,visibility,recurrence,'
            'recurringEventId),nextPageToken'
        ),
    }
    assert update_call.kwargs['method'] == 'PATCH'
    assert update_call.kwargs['headers'] == {'If-Match': '"tagged-v1"'}
    assert update_call.kwargs['json']['summary'] == 'ENS Renewal'
    assert update_call.kwargs['json']['extendedProperties'] == {
        'private': {
            ROTKI_EVENT_ID_PROPERTY: sync_ids[0],
        },
    }
    assert 'Counterparty: ENS' in update_call.kwargs['json']['description']
    assert 'Blockchain: ETH' in update_call.kwargs['json']['description']
    assert f'Address: {address}' in update_call.kwargs['json']['description']
    assert create_call.kwargs['method'] == 'POST'
    assert create_call.kwargs['json']['summary'] == 'CRV Unlock'
    assert create_call.kwargs['json']['extendedProperties'] == {
        'private': {
            ROTKI_EVENT_ID_PROPERTY: sync_ids[1],
        },
    }
    assert create_call.kwargs['json']['start'] == {
        'dateTime': datetime.datetime.fromtimestamp(crv_timestamp, tz=datetime.UTC).isoformat(),
        'timeZone': 'UTC',
    }


def test_sync_events_same_summary_different_times(google_calendar_api, database):
    """Events sharing the same name but different timestamps should both sync."""
    _store_credentials(database, user_email='test@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()

    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_timestamp = Timestamp(base_ts + DAY_IN_SECONDS)
    second_timestamp = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [
        _calendar_entry(1, 'Recurring Reminder', first_timestamp, description='First reminder'),
        _calendar_entry(2, 'Recurring Reminder', second_timestamp, description='Second reminder'),
    ])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event_1',
                sync_ids[0],
                'Recurring Reminder',
                datetime.datetime.fromtimestamp(first_timestamp, tz=datetime.UTC).isoformat(),
            ),
            _rotki_event_item(
                'existing_event_2',
                sync_ids[1],
                'Recurring Reminder',
                datetime.datetime.fromtimestamp(second_timestamp, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("rotki_cal")}/existing_event_1'): _calendar_response(
            json_data={},
        ),
        ('PATCH', f'{_events_url("rotki_cal")}/existing_event_2'): _calendar_response(
            json_data={},
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 2
    assert result['events_created'] == 0
    assert result['events_updated'] == 2


def test_sync_events_with_errors(google_calendar_api, database):
    """Test sync_events handles individual event errors gracefully."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    _store_entries(database, [_calendar_entry(
        identifier=1,
        name='Invalid Event',
        timestamp=Timestamp(999999999999999),  # Invalid timestamp
        description='This has invalid timestamp',
        counterparty='Test',
    )])

    routes = {
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'new_rotki_cal'},
        ),
        ('GET', _events_url('new_rotki_cal')): _calendar_response(json_data={'items': []}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 1
    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert 'errors' in result
    assert len(result['errors']) == 1


def test_sync_events_event_http_error(google_calendar_api, database):
    """A non-404 error on event creation is reported per event without aborting the sync."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Failing Event', timestamp)])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('rotki_cal')): _calendar_response(status_code=500, text='boom'),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert len(result['errors']) == 1
    assert 'Failed to sync event "Failing Event"' in result['errors'][0]
    assert '500' in result['errors'][0]
    assert 'boom' not in result['errors'][0]


def test_sync_events_list_404_recreates_calendar(google_calendar_api, database):
    """A 404 while listing events drops the stale calendar ID and creates a new calendar."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'New Event', timestamp)])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'fresh_cal'},
        ),
        ('POST', _events_url('fresh_cal')): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_created'] == 1
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'fresh_cal'


def test_sync_events_insert_404_recreates_calendar(google_calendar_api, database):
    """A 404 on event creation recreates the calendar and retries the event there."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'New Event', timestamp)])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'fresh_cal'},
        ),
        ('POST', _events_url('fresh_cal')): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_created'] == 1
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'fresh_cal'


def test_sync_events_single_event_update_404_creates_without_recreating_calendar(
        google_calendar_api,
        database,
):
    """A 404 on PUT followed by 200 on POST recreates only the event, not the calendar."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [_calendar_entry(1, 'Missing Event', timestamp)])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'deleted_event',
                sync_ids[0],
                'Missing Event',
                datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("rotki_cal")}/deleted_event'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('GET', f'{_events_url("rotki_cal")}/deleted_event'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'rotki_cal'
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'rotki_cal'


def test_sync_events_update_404_recreates_calendar(google_calendar_api, database):
    """A 404 on PUT and fallback POST recreates the calendar and inserts the event there."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [_calendar_entry(1, 'Existing Event', timestamp)])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event',
                sync_ids[0],
                'Existing Event',
                datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("stale_cal")}/existing_event'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('GET', f'{_events_url("stale_cal")}/existing_event'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('POST', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'fresh_cal'},
        ),
        ('POST', _events_url('fresh_cal')): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert 'errors' not in result


def test_sync_events_recreation_retry_failure(google_calendar_api, database):
    """A failing retry after calendar recreation clears stale events so later events use POST."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [
        _calendar_entry(1, 'Doomed Event', first_ts),
        _calendar_entry(2, 'Second Event', second_ts),
    ])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_1',
                sync_ids[0],
                'Doomed Event',
                datetime.datetime.fromtimestamp(first_ts, tz=datetime.UTC).isoformat(),
            ),
            _rotki_event_item(
                'existing_2',
                sync_ids[1],
                'Second Event',
                datetime.datetime.fromtimestamp(second_ts, tz=datetime.UTC).isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("stale_cal")}/existing_1'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('GET', f'{_events_url("stale_cal")}/existing_1'): _calendar_response(
            status_code=404,
            text='Not Found',
        ),
        ('POST', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): [
            _calendar_response(json_data={'id': 'fresh_cal'}),
        ],
        ('POST', _events_url('fresh_cal')): [
            _calendar_response(status_code=500, text='boom'),
            _calendar_response(json_data={}),
        ],
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_processed'] == 2
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert len(result['errors']) == 1
    assert 'Failed to sync event "Doomed Event"' in result['errors'][0]

    create_cal_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST'
        and c.kwargs['url'] == f'{GOOGLE_CALENDAR_API_BASE}/calendars'
    ]
    assert len(create_cal_calls) == 1
    last_call = request_mock.call_args_list[-1]
    assert last_call.kwargs['method'] == 'POST'
    assert last_call.kwargs['url'] == _events_url('fresh_cal')
    assert last_call.kwargs['json']['summary'] == 'Second Event'


def test_sync_events_mid_sync_deletion_restarts_from_first_entry(google_calendar_api, database):
    """If the calendar is deleted after an earlier event succeeds, restart from entry 0."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    _store_entries(database, [
        _calendar_entry(1, 'First Event', first_ts),
        _calendar_entry(2, 'Second Event', second_ts),
    ])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('stale_cal')): [
            _calendar_response(json_data={}),  # First Event succeeds before deletion
            _calendar_response(status_code=404, text='Not Found'),  # Second Event sees deletion
        ],
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): [
            _calendar_response(json_data={'id': 'fresh_cal'}),
        ],
        ('POST', _events_url('fresh_cal')): [
            _calendar_response(json_data={}),  # First Event re-created on replacement
            _calendar_response(json_data={}),  # Second Event created on replacement
        ],
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_processed'] == 2
    assert result['events_created'] == 2
    assert result['events_updated'] == 0
    assert 'errors' not in result

    fresh_posts = [
        c.kwargs['json']['summary']
        for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST' and c.kwargs['url'] == _events_url('fresh_cal')
    ]
    assert fresh_posts == ['First Event', 'Second Event']


def test_sync_events_repeated_calendar_deletion_is_bounded(google_calendar_api, database):
    """Repeated 404s across replacement calendars abort with RemoteError instead of looping."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): [
            _calendar_response(json_data={'id': 'fresh_cal'}),
        ],
        ('POST', _events_url('fresh_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('fresh_cal')): _calendar_response(status_code=404, text='Not Found'),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
        pytest.raises(RemoteError, match='repeatedly not found') as excinfo,
    ):
        google_calendar_api.sync_events()

    assert excinfo.value.cause == FailureCause.REMOTE_REJECTED
    create_cal_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST'
        and c.kwargs['url'] == f'{GOOGLE_CALENDAR_API_BASE}/calendars'
    ]
    assert len(create_cal_calls) == 1


def test_sync_events_concurrent_404_creates_single_replacement_calendar(database):
    """Two concurrent syncs on a deleted calendar serialize, create one calendar, and avoid duplicate inserts."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='stale_cal')
    api_one = GoogleCalendarAPI(database)
    api_two = GoogleCalendarAPI(database)
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Shared Event', timestamp)])

    first_sync_in_flight = threading.Event()
    create_calls = 0
    insert_calls = 0
    update_calls = 0
    stored_events: list[dict] = []
    state_lock = threading.Lock()

    def handler(method, url, **kwargs):
        nonlocal create_calls, insert_calls, update_calls
        if method == 'GET' and url == _events_url('stale_cal'):
            first_sync_in_flight.set()
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'GET' and url == _calendar_url('stale_cal'):
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'POST' and url == f'{GOOGLE_CALENDAR_API_BASE}/calendars':
            with state_lock:
                create_calls += 1
            return _calendar_response(json_data={'id': 'fresh_cal'})
        if method == 'GET' and url == _events_url('fresh_cal'):
            with state_lock:
                return _calendar_response(json_data={'items': list(stored_events)})
        if method == 'POST' and url == _events_url('fresh_cal'):
            with state_lock:
                insert_calls += 1
                event_body = kwargs['json']
                stored_start = dict(event_body['start'])
                stored_start['dateTime'] = stored_start['dateTime'].replace('+00:00', 'Z')
                stored_events.append({
                    'id': f'event_{insert_calls}',
                    'etag': '"inserted"',
                    'summary': event_body['summary'],
                    'start': stored_start,
                    'extendedProperties': event_body['extendedProperties'],
                })
            return _calendar_response(json_data={'id': f'event_{insert_calls}'})
        if method == 'PATCH' and url.startswith(f'{_events_url("fresh_cal")}/'):
            with state_lock:
                update_calls += 1
            return _calendar_response(json_data={})
        raise AssertionError(f'Unexpected calendar request: {method} {url}')

    results: list[dict] = []
    errors: list[BaseException] = []

    def run_sync(api: GoogleCalendarAPI, wait_for_first: bool = False) -> None:
        try:
            if wait_for_first:
                assert first_sync_in_flight.wait(timeout=5)
            results.append(api.sync_events())
        except BaseException as exc:
            errors.append(exc)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(api_one._session, 'request', side_effect=handler),
        patch.object(api_two._session, 'request', side_effect=handler),
    ):
        t1 = threading.Thread(target=run_sync, args=(api_one,))
        t2 = threading.Thread(target=run_sync, args=(api_two, True))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert errors == []
    assert len(results) == 2
    assert create_calls == 1
    assert insert_calls == 1
    assert update_calls == 1
    assert all(r['calendar_id'] == 'fresh_cal' for r in results)
    assert _stored_credentials(database)['calendar_id'] == 'fresh_cal'


def test_sync_events_reconciles_equivalent_rfc3339_start_timestamps(
        google_calendar_api,
        database,
):
    """Events returned with Z or non-UTC offsets for the same UTC instant update instead of duplicating."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [
        _calendar_entry(1, 'Z Event', first_ts),
        _calendar_entry(2, 'Offset Event', second_ts),
    ])
    first_dt = datetime.datetime.fromtimestamp(first_ts, tz=datetime.UTC)
    second_dt = datetime.datetime.fromtimestamp(
        second_ts,
        tz=datetime.timezone(datetime.timedelta(hours=2)),
    )

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'event_z',
                sync_ids[0],
                'Z Event',
                first_dt.isoformat().replace('+00:00', 'Z'),
            ),
            _rotki_event_item(
                'event_offset',
                sync_ids[1],
                'Offset Event',
                second_dt.isoformat(),
            ),
        ]}),
        ('PATCH', f'{_events_url("rotki_cal")}/event_z'): _calendar_response(json_data={}),
        ('PATCH', f'{_events_url("rotki_cal")}/event_offset'): _calendar_response(json_data={}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 2
    assert result['events_created'] == 0
    assert result['events_updated'] == 2
    assert 'errors' not in result
    post_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'POST']
    assert post_calls == []


def test_sync_events_queued_sync_aborts_if_account_switches_while_waiting_for_lock(database):
    """A sync queued while account A is connected must abort if account B is connected before it runs."""  # noqa: E501
    _store_credentials(
        database,
        token='token_a',
        refresh_token='refresh_a',
        user_email='a@example.com',
        calendar_id='cal_a',
    )
    api_one = GoogleCalendarAPI(database)
    api_two = GoogleCalendarAPI(database)
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Queued Event', timestamp)])

    first_holding_lock = threading.Event()
    second_captured_identity = threading.Event()
    release_first = threading.Event()

    def make_creds(*, token, refresh_token, scopes):
        return _create_mock_credentials(
            token=token,
            refresh_token=refresh_token,
            scopes=scopes,
        )

    def first_handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('cal_a'):
            first_holding_lock.set()
            assert release_first.wait(timeout=5)
            return _calendar_response(json_data={'items': []})
        return _calendar_response(json_data={})

    real_load_identity = api_two._load_connection_identity

    def capture_identity_then_signal():
        identity = real_load_identity()
        second_captured_identity.set()
        return identity

    second_errors: list[BaseException] = []

    def run_first() -> None:
        with contextlib.suppress(AuthenticationError):
            api_one.sync_events()

    def run_second() -> None:
        try:
            api_two.sync_events()
        except BaseException as exc:
            second_errors.append(exc)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', side_effect=make_creds),
        patch.object(api_one._session, 'request', side_effect=first_handler),
        patch.object(api_two._session, 'request') as second_request_mock,
        patch.object(
            api_two,
            '_load_connection_identity',
            side_effect=capture_identity_then_signal,
        ),
    ):
        t1 = threading.Thread(target=run_first)
        t2 = threading.Thread(target=run_second)
        t1.start()
        assert first_holding_lock.wait(timeout=5)
        t2.start()
        assert second_captured_identity.wait(timeout=5)
        # Switch connected account from A to B while t2 is waiting on the profile lock
        api_one._store_external_credentials(
            'token_b',
            'refresh_b',
            'b@example.com',
            calendar_id='cal_b',
        )
        release_first.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert len(second_errors) == 1
    assert isinstance(second_errors[0], AuthenticationError)
    assert 'account changed' in str(second_errors[0])
    second_request_mock.assert_not_called()


def test_sync_events_cancelled_while_waiting_for_profile_lock(database):
    """Cancelling a task waiting for the profile lock exits promptly without sending Calendar requests."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    api_one = GoogleCalendarAPI(database)
    api_two = GoogleCalendarAPI(database)
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Cancelled Event', timestamp)])

    first_holding_lock = threading.Event()
    second_entering_wait = threading.Event()
    release_first = threading.Event()
    token = CancellationToken()

    def first_handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            first_holding_lock.set()
            assert release_first.wait(timeout=5)
            return _calendar_response(json_data={'items': []})
        return _calendar_response(json_data={})

    real_load_identity = api_two._load_connection_identity

    def capture_identity_then_signal():
        identity = real_load_identity()
        second_entering_wait.set()
        return identity

    second_errors: list[BaseException] = []

    def run_second() -> None:
        try:
            run_cancellable(token, api_two.sync_events)
        except BaseException as exc:
            second_errors.append(exc)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(api_one._session, 'request', side_effect=first_handler),
        patch.object(api_two._session, 'request') as second_request_mock,
        patch.object(
            api_two,
            '_load_connection_identity',
            side_effect=capture_identity_then_signal,
        ),
    ):
        t1 = threading.Thread(target=api_one.sync_events)
        t2 = threading.Thread(target=run_second)
        t1.start()
        assert first_holding_lock.wait(timeout=5)
        t2.start()
        assert second_entering_wait.wait(timeout=5)

        # Cancel t2 while t1 still holds the profile lock; t2 must exit before t1 finishes
        token.cancel('logout')
        t2.join(timeout=2)
        assert not t2.is_alive()

        release_first.set()
        t1.join(timeout=5)

    assert len(second_errors) == 1
    assert isinstance(second_errors[0], TaskCancelledError)
    second_request_mock.assert_not_called()


def test_sync_events_cancelled_during_http_request_stops_subsequent_writes(
        google_calendar_api,
        database,
):
    """Cancellation arriving during an HTTP request stops subsequent Calendar writes."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    _store_entries(database, [
        _calendar_entry(1, 'First Event', Timestamp(base_ts + DAY_IN_SECONDS)),
        _calendar_entry(2, 'Second Event', Timestamp(base_ts + 2 * DAY_IN_SECONDS)),
    ])
    token = CancellationToken()

    def handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            return _calendar_response(json_data={'items': []})
        if method == 'POST' and url == _events_url('rotki_cal'):
            token.cancel('logout')
            return _calendar_response(json_data={'id': 'event_1'})
        raise AssertionError(f'Unexpected calendar request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=handler,
        ) as request_mock,
        pytest.raises(TaskCancelledError),
    ):
        contextvars.copy_context().run(
            run_cancellable,
            token,
            google_calendar_api.sync_events,
        )

    post_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'POST']
    assert len(post_calls) == 1


@pytest.mark.parametrize('fail_during_write', [False, True])
def test_sync_events_adopted_replacement_calendar_reconciles_existing_events(
        google_calendar_api,
        database,
        fail_during_write,
):
    """Adopting a replacement calendar re-lists it so already-present events are updated, not duplicated."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_start_iso = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC).isoformat()
    sync_ids = _store_entries(database, [_calendar_entry(1, 'Shared Event', timestamp)])

    def handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('stale_cal'):
            if fail_during_write:
                return _calendar_response(json_data={'items': []})
            # Another sync on the same connection already replaced the calendar and populated it
            google_calendar_api._store_external_credentials(
                'mock_token',
                'mock_refresh_token',
                'user@example.com',
                calendar_id='fresh_cal',
                connection_id=_stored_credentials(database).get('connection_id'),
            )
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'POST' and url == _events_url('stale_cal'):
            google_calendar_api._store_external_credentials(
                'mock_token',
                'mock_refresh_token',
                'user@example.com',
                calendar_id='fresh_cal',
                connection_id=_stored_credentials(database).get('connection_id'),
            )
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'GET' and url == _calendar_url('stale_cal'):
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'GET' and url == _events_url('fresh_cal'):
            return _calendar_response(json_data={'items': [
                _rotki_event_item(
                    'existing_fresh_event',
                    sync_ids[0],
                    'Shared Event',
                    event_start_iso,
                ),
            ]})
        if method == 'PATCH' and url == f'{_events_url("fresh_cal")}/existing_fresh_event':
            return _calendar_response(json_data={})
        raise AssertionError(f'Unexpected calendar request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=handler,
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_processed'] == 1
    assert result['events_created'] == 0
    assert result['events_updated'] == 1
    assert 'errors' not in result
    post_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST' and c.kwargs['url'] == _events_url('fresh_cal')
    ]
    assert post_calls == []


def test_calendar_request_uses_single_credential_snapshot_when_account_switches(
        google_calendar_api,
        database,
):
    """_calendar_request must authorize from the same DB snapshot it validated."""
    _store_credentials(
        database,
        token='old_token',
        refresh_token='old_refresh',
        user_email='old@example.com',
        calendar_id='old_cal',
    )
    real_load = google_calendar_api._load_external_credentials
    load_count = 0

    def load_then_switch():
        nonlocal load_count
        load_count += 1
        data = real_load()
        if load_count == 1:
            # Simulate user reconnecting a different account right after the snapshot is read
            google_calendar_api._store_external_credentials(
                'new_token',
                'new_refresh',
                'new@example.com',
            )
        return data

    def make_creds(*, token, refresh_token, scopes):
        return _create_mock_credentials(
            token=token,
            refresh_token=refresh_token,
            scopes=scopes,
        )

    with (
        patch.object(google_calendar_api, '_load_external_credentials', side_effect=load_then_switch),  # noqa: E501
        patch('rotkehlchen.externalapis.google_calendar.Credentials', side_effect=make_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(json_data={'id': 'cal'}),
        ) as request_mock,
    ):
        google_calendar_api._calendar_request(
            'POST',
            '/calendars',
            expected_connection=('legacy', 'old_refresh', 'old@example.com'),
        )

    assert load_count == 1
    assert request_mock.call_args.kwargs['auth'] == _BearerAuth('old_token')


def test_sync_events_404_aborts_if_account_changed_in_flight(google_calendar_api, database):
    """If another Google account is connected while a request is in flight, 404 recovery aborts."""
    _store_credentials(
        database,
        token='old_token',
        refresh_token='old_refresh',
        user_email='old@example.com',
        calendar_id='old_cal',
    )
    old_creds = _create_mock_credentials(token='old_token', refresh_token='old_refresh')
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    def handler(method, url, **_kwargs):
        assert method == 'GET'
        assert url == _events_url('old_cal')
        # Simulate user reconnecting a different Google account while GET is in flight
        google_calendar_api._store_external_credentials(
            'new_token',
            'new_refresh',
            'new@example.com',
        )
        return _calendar_response(status_code=404, text='Not Found')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=old_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=handler,
        ) as request_mock,
        pytest.raises(AuthenticationError, match='account changed'),
    ):
        google_calendar_api.sync_events()

    assert request_mock.call_count == 1
    stored = _stored_credentials(database)
    assert stored['token'] == 'new_token'
    assert stored['refresh_token'] == 'new_refresh'
    assert stored['user_email'] == 'new@example.com'
    assert 'calendar_id' not in stored
    assert stored.get('connection_id')


def test_sync_events_404_does_not_save_replacement_if_account_changes_during_create(
        google_calendar_api,
        database,
):
    """If the user switches accounts while POST /calendars is in flight, don't save the new ID."""
    _store_credentials(
        database,
        token='old_token',
        refresh_token='old_refresh',
        user_email='old@example.com',
        calendar_id='old_cal',
    )
    old_creds = _create_mock_credentials(token='old_token', refresh_token='old_refresh')
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    def handler(method, url, **_kwargs):
        if method == 'GET' and url in {_events_url('old_cal'), _calendar_url('old_cal')}:
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'POST' and url == f'{GOOGLE_CALENDAR_API_BASE}/calendars':
            # Simulate account switch while POST /calendars is in flight
            google_calendar_api._store_external_credentials(
                'new_token',
                'new_refresh',
                'new@example.com',
            )
            return _calendar_response(json_data={'id': 'orphan_old_account_cal'})
        raise AssertionError(f'Unexpected request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=old_creds),
        patch.object(google_calendar_api._session, 'request', side_effect=handler),
        pytest.raises(AuthenticationError, match='account changed'),
    ):
        google_calendar_api.sync_events()

    stored = _stored_credentials(database)
    assert stored['token'] == 'new_token'
    assert stored['refresh_token'] == 'new_refresh'
    assert stored['user_email'] == 'new@example.com'
    assert 'calendar_id' not in stored
    assert stored.get('connection_id')


def test_sync_events_pagination(google_calendar_api, database):
    """Events on later pages are fetched via nextPageToken and matched for updates."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_timestamp = Timestamp(base_ts + DAY_IN_SECONDS)
    second_timestamp = Timestamp(base_ts + 2 * DAY_IN_SECONDS)
    sync_ids = _store_entries(database, [
        _calendar_entry(1, 'First Event', first_timestamp),
        _calendar_entry(2, 'Second Event', second_timestamp),
    ])

    def handler(method, url, **kwargs):
        if method == 'GET':
            assert url == _events_url('rotki_cal')
            if 'pageToken' not in kwargs['params']:
                return _calendar_response(json_data={
                    'items': [
                        _rotki_event_item(
                            'event_1',
                            sync_ids[0],
                            'First Event',
                            datetime.datetime.fromtimestamp(first_timestamp, tz=datetime.UTC).isoformat(),  # noqa: E501
                        ),
                    ],
                    'nextPageToken': 'page2',
                })
            assert kwargs['params']['pageToken'] == 'page2'
            return _calendar_response(json_data={'items': [
                _rotki_event_item(
                    'event_2',
                    sync_ids[1],
                    'Second Event',
                    datetime.datetime.fromtimestamp(second_timestamp, tz=datetime.UTC).isoformat(),
                ),
            ]})

        assert method == 'PATCH'
        assert url in {
            f'{_events_url("rotki_cal")}/event_1',
            f'{_events_url("rotki_cal")}/event_2',
        }
        return _calendar_response(json_data={})

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=handler,
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 2
    assert result['events_created'] == 0
    assert result['events_updated'] == 2
    list_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'GET']
    assert len(list_calls) == 2
    assert 'pageToken' not in list_calls[0].kwargs['params']
    assert list_calls[1].kwargs['params']['pageToken'] == 'page2'


def test_sync_events_list_remote_error(google_calendar_api, database):
    """A non-404 error while listing events aborts the sync with RemoteError."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=500, text='boom'),
        ),
        pytest.raises(RemoteError, match='Failed to list existing calendar events') as excinfo,
    ):
        google_calendar_api.sync_events()

    assert excinfo.value.cause == FailureCause.REMOTE_REJECTED


def test_sync_events_list_unauthorized(google_calendar_api, database):
    """A 401 while listing events aborts the sync with FailureCause.AUTH."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=401, text='Invalid Credentials'),
        ),
        pytest.raises(RemoteError, match='authentication failed') as excinfo,
    ):
        google_calendar_api.sync_events()

    assert excinfo.value.cause == FailureCause.AUTH


def test_sync_events_write_unauthorized_aborts(google_calendar_api, database):
    """A 401 while writing an event aborts sync immediately with FailureCause.AUTH."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    _store_entries(database, [
        _calendar_entry(1, 'First Event', Timestamp(base_ts + DAY_IN_SECONDS)),
        _calendar_entry(2, 'Second Event', Timestamp(base_ts + 2 * DAY_IN_SECONDS)),
    ])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('rotki_cal')): [
            _calendar_response(status_code=401, text='Invalid Credentials'),
        ],
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
        pytest.raises(RemoteError, match='authentication failed') as excinfo,
    ):
        google_calendar_api.sync_events()

    assert excinfo.value.cause == FailureCause.AUTH
    assert request_mock.call_count == 2


def test_sync_events_list_undecodable_body(google_calendar_api, database):
    """A successful events listing with a non-JSON body raises a BAD_DATA RemoteError."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(text='<html>'),
        ),
        pytest.raises(RemoteError, match='undecodable calendar events') as excinfo,
    ):
        google_calendar_api.sync_events()

    assert excinfo.value.cause == FailureCause.BAD_DATA
    assert '<html>' not in str(excinfo.value)


def test_complete_oauth_with_token_success(google_calendar_api, database):
    """Test complete_oauth_with_token succeeds with valid tokens."""
    access_token = 'valid_access_token'
    refresh_token = 'valid_refresh_token'

    # Mock responses
    user_response = _create_mock_response(json_data={'email': 'user@example.com'})
    token_response = _create_mock_response(
        json_data={'scope': 'https://www.googleapis.com/auth/calendar.app.created openid email'},
    )

    with patch('requests.get', side_effect=[user_response, token_response]):
        result = google_calendar_api.complete_oauth_with_token(access_token, refresh_token)

    assert result['success'] is True
    assert result['user_email'] == 'user@example.com'
    assert 'Successfully authenticated' in result['message']

    # Verify credentials were stored
    creds = _stored_credentials(database)
    assert creds['token'] == access_token
    assert creds['refresh_token'] == refresh_token
    assert creds['user_email'] == 'user@example.com'


def test_complete_oauth_with_token_invalid_token(google_calendar_api):
    """Test complete_oauth_with_token fails with invalid token."""
    mock_response = _create_mock_response(status_code=401, text='Invalid token')

    with patch('requests.get', return_value=mock_response):
        result = google_calendar_api.complete_oauth_with_token('invalid_token', 'refresh_token')

    assert result['success'] is False
    assert 'Failed to validate tokens' in result['message']


def test_complete_oauth_with_token_missing_scope(google_calendar_api):
    """Test complete_oauth_with_token fails with missing scope."""
    # Mock responses
    user_response = _create_mock_response(json_data={'email': 'user@example.com'})
    # Missing calendar scope
    token_response = _create_mock_response(json_data={'scope': 'openid email'})

    with patch('requests.get', side_effect=[user_response, token_response]):
        result = google_calendar_api.complete_oauth_with_token(
            'token_without_scope',
            'refresh_token',
        )

    assert result['success'] is False
    assert 'missing required scope' in result['message']


def test_complete_oauth_with_token_network_error(google_calendar_api):
    """Test complete_oauth_with_token reports network failures without raising."""
    with patch('requests.get', side_effect=requests.ConnectionError('no route')):
        result = google_calendar_api.complete_oauth_with_token('token', 'refresh_token')

    assert result['success'] is False
    assert 'Network error during OAuth completion' in result['message']


def test_validate_access_token_success(google_calendar_api):
    """Test _validate_access_token with valid token."""
    mock_response = _create_mock_response(
        json_data={'email': 'test@example.com', 'verified_email': True},
    )

    with patch('requests.get', return_value=mock_response):
        user_info = google_calendar_api._validate_access_token('valid_token')

    assert user_info['email'] == 'test@example.com'


def test_validate_access_token_invalid(google_calendar_api):
    """Test _validate_access_token with invalid token."""
    mock_response = _create_mock_response(status_code=401, text='Invalid token')

    with (
        patch('requests.get', return_value=mock_response),
        pytest.raises(RemoteError, match='Invalid access token'),
    ):
        google_calendar_api._validate_access_token('invalid_token')


def test_verify_token_scopes_success(google_calendar_api):
    """Test _verify_token_scopes with correct scope."""
    mock_response = _create_mock_response(
        json_data={'scope': 'https://www.googleapis.com/auth/calendar.app.created openid email'},
    )

    with patch('requests.get', return_value=mock_response):
        # Should not raise
        google_calendar_api._verify_token_scopes('valid_token')


def test_verify_token_scopes_missing_scope(google_calendar_api):
    """Test _verify_token_scopes with missing scope."""
    # Missing calendar scope
    mock_response = _create_mock_response(json_data={'scope': 'openid email'})

    with (
        patch('requests.get', return_value=mock_response),
        pytest.raises(RemoteError, match='missing required scope'),
    ):
        google_calendar_api._verify_token_scopes('token_without_scope')


def test_validate_access_token_names_an_undecodable_body(google_calendar_api):
    response = Mock(status_code=200, text='<html>')
    response.json.side_effect = requests.exceptions.JSONDecodeError('bad', '<html>', 0)
    with (
        patch('rotkehlchen.externalapis.google_calendar.requests.get', return_value=response),
        pytest.raises(RemoteError, match='undecodable user info') as excinfo,
    ):
        google_calendar_api._validate_access_token('token')

    assert excinfo.value.cause == FailureCause.BAD_DATA


def test_sync_events_aborts_on_reconnect_same_account_same_refresh_token(
        google_calendar_api,
        database,
):
    """Disconnecting and reconnecting the same account with the same refresh token aborts stale sync."""  # noqa: E501
    user_info_response = _create_mock_response(json_data={'email': 'user@example.com'})
    token_info_response = _create_mock_response(
        json_data={'scope': 'https://www.googleapis.com/auth/calendar.app.created'},
    )
    with patch('requests.get', side_effect=[user_info_response, token_info_response]):
        first_oauth = google_calendar_api.complete_oauth_with_token('token_1', 'same_refresh')
    assert first_oauth['success'] is True
    first_conn_id = _stored_credentials(database)['connection_id']
    google_calendar_api._save_calendar_id_for_connection(
        expected_connection=('connection', first_conn_id),
        calendar_id='old_cal',
    )

    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    def make_creds(*, token, refresh_token, scopes, **_extra):
        return _create_mock_credentials(token=token, refresh_token=refresh_token, scopes=scopes)

    def handler(method, url, **_kwargs):
        assert method == 'GET'
        assert url == _events_url('old_cal')
        # Disconnect and reconnect the exact same account with a new access token & same refresh
        google_calendar_api.disconnect()
        with patch('requests.get', side_effect=[user_info_response, token_info_response]):
            second_oauth = google_calendar_api.complete_oauth_with_token('token_2', 'same_refresh')
        assert second_oauth['success'] is True
        return _calendar_response(status_code=404, text='Not Found')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', side_effect=make_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=handler,
        ) as request_mock,
        pytest.raises(AuthenticationError, match='account changed'),
    ):
        google_calendar_api.sync_events()

    assert request_mock.call_count == 1
    stored = _stored_credentials(database)
    assert stored['token'] == 'token_2'
    assert stored['refresh_token'] == 'same_refresh'
    assert stored['connection_id'] != first_conn_id
    assert 'calendar_id' not in stored


def test_token_refresh_preserves_connection_id(google_calendar_api, database):
    """Refreshing an expired token preserves the connection_id so in-flight syncs stay valid."""
    _store_credentials(
        database,
        token='expired_token',
        refresh_token='refresh_token',
        user_email='user@example.com',
        calendar_id='rotki_cal',
        connection_id='conn-stable-123',
    )
    mock_creds = _create_mock_credentials(
        valid=True,
        expired=True,
        token='expired_token',
        refresh_token='refresh_token',
    )

    def do_refresh(_request):
        mock_creds.token = 'refreshed_token'
        mock_creds.expired = False

    mock_creds.refresh.side_effect = do_refresh

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('rotkehlchen.externalapis.google_calendar.Request'),
    ):
        creds = google_calendar_api._get_credentials()

    assert creds is mock_creds
    stored = _stored_credentials(database)
    assert stored['token'] == 'refreshed_token'
    assert stored['connection_id'] == 'conn-stable-123'
    assert stored['calendar_id'] == 'rotki_cal'


def test_token_refresh_does_not_overwrite_reconnected_account(google_calendar_api, database):
    """If the user reconnects during token refresh, the stale refresh must not overwrite the new credentials."""  # noqa: E501
    _store_credentials(
        database,
        token='expired_old_token',
        refresh_token='old_refresh',
        user_email='old@example.com',
        calendar_id='old_cal',
        connection_id='conn-old',
    )
    mock_creds = _create_mock_credentials(
        valid=True,
        expired=True,
        token='expired_old_token',
        refresh_token='old_refresh',
    )

    def refresh_while_reconnecting(_request):
        google_calendar_api._store_external_credentials(
            'new_account_token',
            'new_refresh',
            'new@example.com',
        )
        mock_creds.token = 'stale_refreshed_token'
        mock_creds.expired = False

    mock_creds.refresh.side_effect = refresh_while_reconnecting

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('rotkehlchen.externalapis.google_calendar.Request'),
    ):
        creds = google_calendar_api._get_credentials()

    assert creds is None
    stored = _stored_credentials(database)
    assert stored['token'] == 'new_account_token'
    assert stored['refresh_token'] == 'new_refresh'
    assert stored['user_email'] == 'new@example.com'
    assert stored['connection_id'] != 'conn-old'


def test_sync_events_transient_list_404_keeps_saved_calendar_id(google_calendar_api, database):
    """A transient 404 on list followed by a 200 calendar confirmation does not replace the calendar."""  # noqa: E501
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    routes = {
        ('GET', _events_url('rotki_cal')): [
            _calendar_response(status_code=404, text='Not Found'),
            _calendar_response(json_data={'items': []}),
        ],
        ('GET', _calendar_url('rotki_cal')): _calendar_response(json_data={'id': 'rotki_cal'}),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={'id': 'event_1'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'rotki_cal'
    assert result['events_created'] == 1
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'rotki_cal'
    create_cal_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST'
        and c.kwargs['url'] == f'{GOOGLE_CALENDAR_API_BASE}/calendars'
    ]
    assert create_cal_calls == []


def test_sync_events_transient_write_404_keeps_saved_calendar_id(google_calendar_api, database):
    """A transient 404 on event POST followed by a 200 calendar confirmation retries without replacing the calendar."""  # noqa: E501
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': []}),
        ('POST', _events_url('rotki_cal')): [
            _calendar_response(status_code=404, text='Not Found'),
            _calendar_response(json_data={'id': 'event_1'}),
        ],
        ('GET', _calendar_url('rotki_cal')): _calendar_response(json_data={'id': 'rotki_cal'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'rotki_cal'
    assert result['events_created'] == 1
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'rotki_cal'
    create_cal_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'POST'
        and c.kwargs['url'] == f'{GOOGLE_CALENDAR_API_BASE}/calendars'
    ]
    assert create_cal_calls == []


def test_sync_events_404_confirmation_uses_bounded_backoff(
        google_calendar_api,
        database,
        monkeypatch,
):
    """Confirming a 404 performs bounded GET retries with exponential backoff before replacing."""
    monkeypatch.setattr(
        'rotkehlchen.externalapis.google_calendar.CALENDAR_404_RETRY_BASE_DELAY',
        CALENDAR_404_RETRY_BASE_DELAY,
    )
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('GET', _calendar_url('stale_cal')): _calendar_response(status_code=404, text='Not Found'),
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'fresh_cal'},
        ),
        ('POST', _events_url('fresh_cal')): _calendar_response(json_data={'id': 'event_1'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('rotkehlchen.externalapis.google_calendar._sleep_cancellable') as sleep_mock,
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert [c.args[0] for c in sleep_mock.call_args_list] == [
        CALENDAR_404_RETRY_BASE_DELAY,
        CALENDAR_404_RETRY_BASE_DELAY * 2,
    ]
    confirm_calls = [
        c for c in request_mock.call_args_list
        if c.kwargs['method'] == 'GET' and c.kwargs['url'] == _calendar_url('stale_cal')
    ]
    assert len(confirm_calls) == 2


def test_sync_events_non_blocking_raises_when_sync_already_in_progress(database):
    """A non-blocking sync returns immediately with GoogleCalendarSyncInProgressError when locked."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    api_one = GoogleCalendarAPI(database)
    api_two = GoogleCalendarAPI(database)
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    first_holding_lock = threading.Event()
    release_first = threading.Event()

    def first_handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            first_holding_lock.set()
            assert release_first.wait(timeout=5)
            return _calendar_response(json_data={'items': []})
        return _calendar_response(json_data={})

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(api_one._session, 'request', side_effect=first_handler),
        patch.object(api_two._session, 'request') as second_request_mock,
    ):
        t1 = threading.Thread(target=api_one.sync_events)
        t1.start()
        assert first_holding_lock.wait(timeout=5)

        with pytest.raises(GoogleCalendarSyncInProgressError, match='already in progress'):
            api_two.sync_events(wait_for_lock=False)

        second_request_mock.assert_not_called()
        release_first.set()
        t1.join(timeout=5)


def test_integrations_service_sync_google_calendar_returns_conflict_when_in_progress(database):
    """Manual REST sync returns 409 Conflict instead of waiting behind a running sync."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    bg_api = GoogleCalendarAPI(database)
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])

    first_holding_lock = threading.Event()
    release_first = threading.Event()

    def bg_handler(method, url, **_kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            first_holding_lock.set()
            assert release_first.wait(timeout=5)
            return _calendar_response(json_data={'items': []})
        return _calendar_response(json_data={})

    fake_rotki = Mock()
    fake_rotki.data.db = database
    service = IntegrationsService(fake_rotki)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(bg_api._session, 'request', side_effect=bg_handler),
    ):
        t1 = threading.Thread(target=bg_api.sync_events)
        t1.start()
        assert first_holding_lock.wait(timeout=5)

        api_result = service.sync_google_calendar()

        release_first.set()
        t1.join(timeout=5)

    assert isinstance(api_result, FailResult)
    assert api_result.status == HTTPStatus.CONFLICT
    assert api_result.cause == FailureCause.CONFLICT
    assert 'already in progress' in api_result.message


@pytest.mark.parametrize('is_recovery', [False, True])
def test_sync_events_cancelled_during_calendar_create_skips_db_write(
        google_calendar_api,
        database,
        is_recovery,
):
    """Cancelling and disconnecting the DB while POST /calendars is in flight raises TaskCancelledError without touching the closed DB."""  # noqa: E501
    _store_credentials(
        database,
        user_email='user@example.com',
        calendar_id='stale_cal' if is_recovery else None,
    )
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', timestamp)])
    token = CancellationToken()

    def handler(method, url, **_kwargs):
        if is_recovery and method == 'GET' and url in {
            _events_url('stale_cal'),
            _calendar_url('stale_cal'),
        }:
            return _calendar_response(status_code=404, text='Not Found')
        if method == 'POST' and url == f'{GOOGLE_CALENDAR_API_BASE}/calendars':
            token.cancel('logout')
            database.disconnect()
            return _calendar_response(json_data={'id': 'fresh_cal'})
        raise AssertionError(f'Unexpected request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request', side_effect=handler),
        pytest.raises(TaskCancelledError),
    ):
        contextvars.copy_context().run(
            run_cancellable,
            token,
            google_calendar_api.sync_events,
        )


def test_sync_events_reused_sqlite_identifier_does_not_overwrite_previous_event(
        google_calendar_api,
        database,
):
    """Deleting a local calendar entry and inserting a new one that reuses its SQLite ID must not PUT over the old Google event."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)

    first_id = db_calendar.create_calendar_entry(
        _calendar_entry(0, 'Original Event', first_ts, description='First local event'),
    )
    first_entries = db_calendar.query_calendar_entry(CalendarFilterQuery.make())['entries']
    assert [e.identifier for e in first_entries] == [first_id]

    remote_events: list[dict] = []

    def handler(method, url, **kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            return _calendar_response(json_data={'items': list(remote_events)})
        if method == 'POST' and url == _events_url('rotki_cal'):
            body = kwargs['json']
            new_id = f'g_event_{len(remote_events) + 1}'
            remote_events.append({
                'id': new_id,
                'summary': body['summary'],
                'description': body['description'],
                'start': body['start'],
                'end': body['end'],
                'reminders': body['reminders'],
                'extendedProperties': body['extendedProperties'],
            })
            return _calendar_response(json_data={'id': new_id})
        raise AssertionError(f'Unexpected request (should not PUT over deleted event): {method} {url}')  # noqa: E501

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request', side_effect=handler),
    ):
        first_result = google_calendar_api.sync_events()
        assert first_result['events_created'] == 1

        # Delete the only local entry and create an unrelated one; SQLite reuses the rowid
        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM calendar WHERE identifier=?', (first_id,))
        second_id = db_calendar.create_calendar_entry(
            _calendar_entry(0, 'Unrelated New Event', second_ts, description='Brand new event'),
        )
        assert second_id == first_id

        second_result = google_calendar_api.sync_events()

    assert second_result['events_created'] == 1
    assert second_result['events_updated'] == 0
    assert [e['summary'] for e in remote_events] == ['Original Event', 'Unrelated New Event']


def test_sync_events_transient_update_404_retries_patch_without_duplicating(
        google_calendar_api,
        database,
):
    """A transient 404 on PUT followed by a 200 event confirmation retries PUT instead of inserting a duplicate."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    sync_ids = _store_entries(database, [_calendar_entry(1, 'Existing Event', ts)])

    event_url = f'{_events_url("rotki_cal")}/existing_event'
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event', sync_ids[0], 'Existing Event', event_dt.isoformat(),
            ),
        ]}),
        ('PATCH', event_url): [
            _calendar_response(status_code=404, text='Not Found'),
            _calendar_response(json_data={'id': 'existing_event'}),
        ],
        ('GET', event_url): _calendar_response(
            json_data={'id': 'existing_event', 'status': 'confirmed'},
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'rotki_cal'
    assert result['events_updated'] == 1
    assert result['events_created'] == 0
    assert 'errors' not in result
    post_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'POST']
    assert post_calls == []


def test_sync_events_distinct_wallets_same_title_and_start_and_rename(
        google_calendar_api,
        database,
):
    """Two DB entries sharing title/start for different wallets get distinct persistent sync IDs that survive renames."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    addr_a = string_to_evm_address('0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12')
    addr_b = string_to_evm_address('0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c')
    with database.user_write() as write_cursor:
        for addr in (addr_a, addr_b):
            write_cursor.execute(
                'INSERT OR IGNORE INTO blockchain_accounts (blockchain, account) VALUES (?, ?)',
                (SupportedBlockchain.ETHEREUM.value, addr),
            )

    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    id_a = db_calendar.create_calendar_entry(
        _calendar_entry(
            0,
            'ENS Renewal',
            ts,
            description='Wallet A',
            address=addr_a,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
    )
    id_b = db_calendar.create_calendar_entry(
        _calendar_entry(
            0,
            'ENS Renewal',
            ts,
            description='Wallet B',
            address=addr_b,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
    )
    assert id_a != id_b

    remote_events: dict[str, dict] = {}
    patch_targets: list[str] = []

    def handler(method, url, **kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            return _calendar_response(json_data={'items': list(remote_events.values())})
        if method == 'POST' and url == _events_url('rotki_cal'):
            body = kwargs['json']
            new_id = f'g_event_{len(remote_events) + 1}'
            remote_events[new_id] = {'id': new_id, 'etag': '"v1"', **body}
            return _calendar_response(json_data={'id': new_id})
        if method == 'PATCH' and url.startswith(f'{_events_url("rotki_cal")}/'):
            event_id = url.rsplit('/', maxsplit=1)[-1]
            patch_targets.append(event_id)
            remote_events[event_id].update(kwargs['json'])
            return _calendar_response(json_data={'id': event_id})
        raise AssertionError(f'Unexpected request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request', side_effect=handler),
    ):
        first_result = google_calendar_api.sync_events()
        assert first_result['events_created'] == 2
        assert first_result['events_updated'] == 0
        tags = {
            e['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]
            for e in remote_events.values()
        }
        assert len(tags) == 2

        # Second sync with unchanged entries skips no-op PATCH writes
        second_result = google_calendar_api.sync_events()
        assert second_result['events_created'] == 0
        assert second_result['events_updated'] == 0
        assert patch_targets == []

        # Renaming and rescheduling entry A updates only entry A's Google event in place
        db_calendar.update_calendar_entry(
            _calendar_entry(
                id_a,
                'ENS Renewal Renamed',
                Timestamp(ts + DAY_IN_SECONDS),
                description='Wallet A updated',
                address=addr_a,
                blockchain=SupportedBlockchain.ETHEREUM,
            ),
        )
        third_result = google_calendar_api.sync_events()
        assert third_result['events_created'] == 0
        assert third_result['events_updated'] == 1
        assert patch_targets == ['g_event_1']
        assert len(remote_events) == 2
        assert {e['summary'] for e in remote_events.values()} == {
            'ENS Renewal Renamed',
            'ENS Renewal',
        }


def test_sync_events_retried_patch_404_recovers_deleted_calendar(
        google_calendar_api,
        database,
):
    """If a retried PATCH also returns 404 after the calendar was deleted, sync confirms and recovers the calendar."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    sync_ids = _store_entries(database, [_calendar_entry(1, 'Existing Event', ts)])

    event_url = f'{_events_url("stale_cal")}/existing_event'
    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event', sync_ids[0], 'Existing Event', event_dt.isoformat(),
            ),
        ]}),
        ('PATCH', event_url): [
            _calendar_response(status_code=404, text='Not Found'),
            _calendar_response(status_code=404, text='Not Found'),
        ],
        ('GET', event_url): _calendar_response(
            json_data={'id': 'existing_event', 'status': 'confirmed'},
        ),
        ('GET', _calendar_url('stale_cal')): [
            _calendar_response(status_code=404, text='Not Found'),
            _calendar_response(status_code=404, text='Not Found'),
        ],
        ('POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'): _calendar_response(
            json_data={'id': 'fresh_cal'},
        ),
        ('POST', _events_url('fresh_cal')): _calendar_response(json_data={'id': 'new_event_1'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_processed'] == 1
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert 'errors' not in result
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert stored['calendar_id'] == 'fresh_cal'
    assert stored['tagged_events_only'] is True


def test_sync_events_snapshot_prevents_reused_rowid_uuid_mismatch(
        google_calendar_api,
        database,
):
    """Deleting and replacing an entry during POST /calendars or before sync never pairs a stale payload with the replacement's UUID."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com')
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    first_ts = Timestamp(base_ts + DAY_IN_SECONDS)
    second_ts = Timestamp(base_ts + 2 * DAY_IN_SECONDS)

    first_id = db_calendar.create_calendar_entry(
        _calendar_entry(0, 'Deleted Entry', first_ts, description='Old payload'),
    )
    first_entries_with_ids = db_calendar.query_calendar_entries_with_sync_ids(
        CalendarFilterQuery.make(),
    )
    assert len(first_entries_with_ids) == 1
    _, original_sync_id = first_entries_with_ids[0]
    replacement_sync_id = ''
    posted_bodies: list[dict] = []

    def handler(method, url, **kwargs):
        nonlocal replacement_sync_id
        if method == 'POST' and url == f'{GOOGLE_CALENDAR_API_BASE}/calendars':
            # Delete entry 1 and insert a replacement reusing its SQLite rowid while POST is in flight  # noqa: E501
            with database.user_write() as write_cursor:
                write_cursor.execute('DELETE FROM calendar WHERE identifier=?', (first_id,))
            second_id = db_calendar.create_calendar_entry(
                _calendar_entry(0, 'Replacement Entry', second_ts, description='New payload'),
            )
            assert second_id == first_id
            replacement_pairs = db_calendar.query_calendar_entries_with_sync_ids(
                CalendarFilterQuery.make(),
            )
            replacement_sync_id = replacement_pairs[0][1]
            assert replacement_sync_id != original_sync_id
            return _calendar_response(json_data={'id': 'fresh_cal'})
        if method == 'GET' and url == _events_url('fresh_cal'):
            return _calendar_response(json_data={'items': []})
        if method == 'POST' and url == _events_url('fresh_cal'):
            posted_bodies.append(kwargs['json'])
            return _calendar_response(json_data={'id': 'g_ev_1'})
        raise AssertionError(f'Unexpected request: {method} {url}')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request', side_effect=handler),
    ):
        result = google_calendar_api.sync_events()

    assert result['events_created'] == 1
    assert len(posted_bodies) == 1
    assert posted_bodies[0]['summary'] == 'Deleted Entry'
    assert (
        posted_bodies[0]['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]
        == original_sync_id
    )
    assert replacement_sync_id != original_sync_id


def test_sync_events_skips_unchanged_tagged_events_no_op_patch(
        google_calendar_api,
        database,
):
    """Consecutive syncs skip PATCH when normalized managed fields already match."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    entry = _calendar_entry(1, 'Unchanged Event', ts, description='Same notes')
    sync_id, = _store_entries(database, [entry])

    remote_item = {
        'id': 'g_ev_unchanged',
        'summary': 'Unchanged Event',
        'description': 'Same notes',
        'location': 'User Added Location',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
        'extendedProperties': {
            'private': {ROTKI_EVENT_ID_PROPERTY: sync_id},
        },
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [remote_item]}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events()

    assert result['events_processed'] == 1
    assert result['events_updated'] == 0
    assert result['events_created'] == 0
    assert [c for c in request_mock.call_args_list if c.kwargs['method'] != 'GET'] == []


@pytest.mark.parametrize('invalid_payload', [
    {'items': {'bad': 'object'}},
    {'items': 'not-a-list'},
    {'items': 123},
    {'items': None},
    {'items': [{'id': 'valid', 'description': 'private note'}, 'not-a-dict']},
    {'items': [{'id': 'g', 'description': ['private note']}]},
    {'items': [{'id': 'g', 'summary': ['private note']}]},
    {'items': [{'id': 'g', 'start': 'private note'}]},
    {'items': [{'id': 'g', 'start': {'dateTime': ['private note']}}]},
    {'items': [{'id': 'g', 'end': {'dateTime': ['private note']}}]},
    {'items': [{'description': 'private note'}]},
    {'items': [], 'nextPageToken': 42},
])
def test_sync_events_invalid_items_collection_returns_bad_data(
        google_calendar_api,
        database,
        invalid_payload,
):
    """Malformed `items` or `nextPageToken` in events/list raises BAD_DATA before any writes."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', ts)])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data=invalid_payload,
            text='private note',
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
        pytest.raises(RemoteError) as exc_info,
    ):
        google_calendar_api.sync_events()

    assert 'private note' not in str(exc_info.value)
    field = 'nextPageToken' if 'nextPageToken' in invalid_payload else 'items'
    assert field in str(exc_info.value)
    assert exc_info.value.cause == FailureCause.BAD_DATA
    assert [c for c in request_mock.call_args_list if c.kwargs['method'] != 'GET'] == []


def test_sync_events_omitted_items_treated_as_empty_calendar(google_calendar_api, database):
    """An events/list response with omitted `items` is valid and treated as an empty calendar."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    _store_entries(database, [_calendar_entry(1, 'Event', ts)])

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={}),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={'id': 'created_1'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events()

    assert result['events_created'] == 1
    assert result['events_updated'] == 0


def test_sync_events_reads_fresh_snapshot_under_profile_lock(database):
    """Waiting syncs load the DB snapshot under the lock so stale data never overwrites a newer sync."""  # noqa: E501
    _store_credentials(
        database,
        user_email='user@example.com',
        calendar_id='rotki_cal',
    )
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    entry_id = db_calendar.create_calendar_entry(
        _calendar_entry(0, 'Tax Filing', ts, description='Old description'),
    )
    stale_snapshot = db_calendar.query_calendar_entries_with_sync_ids(CalendarFilterQuery.make())
    assert len(stale_snapshot) == 1
    _, sync_id = stale_snapshot[0]

    # Simulate another sync updating the DB entry while holding the lock
    manual_api = GoogleCalendarAPI(database)
    bg_api = GoogleCalendarAPI(database)
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    remote_description = 'Old description'
    bg_patch_bodies: list[dict] = []

    def bg_handler(method, url, **kwargs):
        if method == 'GET' and url == _events_url('rotki_cal'):
            return _calendar_response(json_data={'items': [{
                'id': 'g_ev_1',
                'summary': 'Tax Filing',
                'description': remote_description,
                'start': {'dateTime': event_dt.isoformat()},
                'end': {'dateTime': end_dt.isoformat()},
                'reminders': {
                    'useDefault': False,
                    'overrides': [
                        {'method': 'popup', 'minutes': 60},
                        {'method': 'popup', 'minutes': 24 * 60},
                    ],
                },
                'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
            }]})
        if method == 'PATCH':
            bg_patch_bodies.append(kwargs['json'])
            return _calendar_response(json_data={})
        raise AssertionError(f'Unexpected request: {method} {url}')

    def hold_lock_and_update():
        nonlocal remote_description
        with manual_api._profile_lock.acquire_cancellable():
            lock_acquired.set()
            assert release_lock.wait(timeout=5)
            db_calendar.update_calendar_entry(
                _calendar_entry(entry_id, 'Tax Filing', ts, description='Revised description'),
            )
            remote_description = 'Revised description'

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(bg_api._session, 'request', side_effect=bg_handler),
    ):
        holder = threading.Thread(target=hold_lock_and_update)
        holder.start()
        assert lock_acquired.wait(timeout=5)

        # Start waiting background sync (default DB-backed path) while lock is held
        bg_result_holder: list[dict] = []
        bg_thread = threading.Thread(target=lambda: bg_result_holder.append(bg_api.sync_events()))
        bg_thread.start()
        time.sleep(0.05)
        release_lock.set()
        holder.join(timeout=5)
        bg_thread.join(timeout=5)

    assert len(bg_result_holder) == 1
    assert bg_result_holder[0]['events_updated'] == 0
    assert bg_patch_bodies == []


@pytest.fixture(name='legacy_calendar')
def fixture_legacy_calendar(google_calendar_api, database):
    """Serve a pre-upgrade Google calendar with one exact match and record all writes."""
    _store_credentials(database, calendar_id='rotki_cal')
    entry = _calendar_entry(0, 'Renewal', Timestamp(1800000000), description='Wallet notes')
    start = datetime.datetime.fromtimestamp(entry.timestamp, datetime.UTC)
    items = [{
        'id': 'original',
        'etag': '"v1"',
        'summary': entry.name,
        'description': entry.description,
        'start': {'dateTime': start.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': (start + datetime.timedelta(hours=1)).isoformat()},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 1440},
            ],
        },
        'location': 'User location',
        'extendedProperties': {'private': {'other': 'unrelated'}},
    }]
    url = _events_url('rotki_cal')
    routes = {
        ('GET', url): _calendar_response(json_data={'items': items}),
        ('PATCH', f'{url}/original'): _calendar_response(json_data={}),
        ('POST', url): _calendar_response(json_data={}),
    }
    with (
        patch(
            'rotkehlchen.externalapis.google_calendar.Credentials',
            return_value=_create_mock_credentials(),
        ),
        patch.object(
            google_calendar_api._session, 'request', side_effect=_route_request(routes),
        ) as request_mock,
    ):
        yield entry, items, routes, request_mock


def test_sync_events_links_exact_match_once(google_calendar_api, database, legacy_calendar):
    entry, items, _, request = legacy_calendar
    sync_id, = _store_entries(database, [entry])
    assert google_calendar_api.sync_events() == {
        'calendar_id': 'rotki_cal',
        'events_processed': 1,
        'events_updated': 1,
        'events_created': 0,
    }
    listing, update = request.call_args_list
    assert listing.kwargs['method'] == 'GET'
    assert update.kwargs['method'] == 'PATCH'
    assert update.kwargs['headers'] == {'If-Match': '"v1"'}
    assert update.kwargs['json'] == {
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
    }
    assert _stored_credentials(database)['tagged_events_only'] is True

    # Later untagged events must never be claimed, even for an identical new local entry.
    items.append({**items[0], 'id': 'manual'})
    items[0].update(update.kwargs['json'])
    new_id, = _store_entries(database, [entry])
    request.reset_mock()
    result = google_calendar_api.sync_events()
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert [call.kwargs['method'] for call in request.call_args_list] == ['GET', 'POST']
    assert request.call_args.kwargs['json']['extendedProperties']['private'] == {
        ROTKI_EVENT_ID_PROPERTY: new_id,
    }


@pytest.mark.parametrize('change', [
    {'description': 'Old notes', 'status': 'tentative'},
    {'reminders': {'useDefault': True}},
    {'end': {'dateTime': '2027-01-15T12:00:00Z'}},
    {
        'description': 'Old notes',
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: 'old'}},
    },
])
def test_sync_events_updates_unique_legacy_match(
        google_calendar_api, database, legacy_calendar, change,
):
    entry, items, _, request = legacy_calendar
    items[0].update(change)
    sync_id, = _store_entries(database, [entry])
    result = google_calendar_api.sync_events()
    assert result['events_updated'] == 1
    assert result['events_created'] == 0
    assert [call.kwargs['method'] for call in request.call_args_list] == ['GET', 'PATCH']
    assert request.call_args.kwargs['headers'] == {'If-Match': '"v1"'}
    body = request.call_args.kwargs['json']
    assert body['extendedProperties']['private'] == {ROTKI_EVENT_ID_PROPERTY: sync_id}
    assert body['description'] == entry.description
    assert body['reminders']['useDefault'] is False
    assert body['end']['dateTime'] == datetime.datetime.fromtimestamp(
        entry.timestamp + 3600, datetime.UTC,
    ).isoformat()
    assert 'location' not in body
    assert 'status' not in body
    assert _stored_credentials(database)['tagged_events_only'] is True


@pytest.mark.parametrize('restriction', [
    {'attendees': [{'email': 'guest@example.org'}]},
    {'attendeesOmitted': True},
    {'visibility': 'public'},
    {'organizer': {'self': False}},
    {'organizer': {'email': 'guest@example.org'}},
    {'recurrence': ['RRULE:FREQ=WEEKLY']},
    {'recurringEventId': 'series'},
    {'status': 'cancelled'},
])
def test_sync_events_creates_separate_event_for_protected_match(
        google_calendar_api, database, legacy_calendar, restriction,
):
    entry, items, _, request = legacy_calendar
    items[0].update(restriction)
    sync_id, = _store_entries(database, [entry])
    result = google_calendar_api.sync_events()
    assert result['events_created'] == 1
    assert [call.kwargs['method'] for call in request.call_args_list] == ['GET', 'POST']
    assert request.call_args.kwargs['json']['extendedProperties']['private'] == {
        ROTKI_EVENT_ID_PROPERTY: sync_id,
    }
    assert _stored_credentials(database)['tagged_events_only'] is True


@pytest.mark.parametrize(('restriction', 'reason'), [
    ({'attendees': [{'email': 'guest@example.org'}]}, 'shared'),
    ({'recurrence': ['RRULE:FREQ=WEEKLY']}, 'recurring'),
    ({'recurringEventId': 'series'}, 'recurring'),
])
def test_sync_events_protects_already_linked_events(
        google_calendar_api, database, legacy_calendar, restriction, reason,
):
    entry, items, _, request = legacy_calendar
    sync_id, = _store_entries(database, [entry._replace(description='Private revision')])
    items[0].update(restriction)
    items[0]['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}}
    result = google_calendar_api.sync_events()
    assert result['errors'] == [f'Skipped {reason} Google Calendar event "Renewal".']
    assert [call.kwargs['method'] for call in request.call_args_list] == ['GET']


@pytest.mark.parametrize('duplicate_first', [False, True])
def test_sync_events_links_lowest_id_among_duplicate_exact_matches(
        google_calendar_api, database, legacy_calendar, duplicate_first,
):
    entry, items, _, request = legacy_calendar
    sync_id, = _store_entries(database, [entry])
    items.insert(0 if duplicate_first else 1, {**items[0], 'id': 'second', 'etag': '"v2"'})

    result = google_calendar_api.sync_events()
    assert result['events_created'] == 0
    assert result['events_updated'] == 1
    listing, update = request.call_args_list
    assert listing.kwargs['method'] == 'GET'
    assert update.kwargs['method'] == 'PATCH'
    assert update.kwargs['url'] == f'{_events_url("rotki_cal")}/original'
    assert update.kwargs['headers'] == {'If-Match': '"v1"'}
    assert update.kwargs['json'] == {
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
    }


@pytest.mark.parametrize(('descriptions', 'copies'), [
    (['Different'], 2),
    (['Wallet notes', 'Wallet notes'], 1),
    (['First', 'Second'], 1),
    (['First', 'Second'], 2),
])
def test_sync_events_never_overwrites_ambiguous_matches(
        google_calendar_api, database, legacy_calendar, descriptions, copies,
):
    entry, items, _, request = legacy_calendar
    ids = _store_entries(database, [entry._replace(description=text) for text in descriptions])
    if copies == 2:
        items.append({**items[0], 'id': 'second'})
    result = google_calendar_api.sync_events()
    assert result['events_created'] == len(ids)
    assert result['events_updated'] == 0
    methods = [call.kwargs['method'] for call in request.call_args_list]
    assert methods == ['GET'] + ['POST'] * len(ids)
    assert {
        call.kwargs['json']['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]
        for call in request.call_args_list[1:]
    } == set(ids)
    assert _stored_credentials(database)['tagged_events_only'] is True


@pytest.mark.parametrize('duplicate', [False, True])
@pytest.mark.parametrize('other_candidate', [False, True])
def test_sync_events_reserves_exact_match_before_fallback(
        google_calendar_api, database, legacy_calendar, other_candidate, duplicate,
):
    entry, items, routes, request = legacy_calendar
    first, second = _store_entries(database, [entry._replace(description='New notes'), entry])
    if duplicate:
        items.append({**items[0], 'id': 'second'})
    if other_candidate:
        items.append({**items[0], 'id': 'other', 'description': 'Old notes', 'etag': '"v2"'})
        routes['PATCH', f'{_events_url("rotki_cal")}/other'] = _calendar_response(json_data={})

    result = google_calendar_api.sync_events()
    assert result['events_updated'] == (2 if other_candidate else 1)
    assert result['events_created'] == (0 if other_candidate else 1)
    writes = {
        call.kwargs['json']['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]: call.kwargs
        for call in request.call_args_list[1:]
    }
    assert writes[second]['url'].endswith('/original')
    assert writes[second]['json'] == {
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: second}},
    }
    assert writes[first]['json']['description'] == 'New notes'
    if other_candidate:
        assert writes[first]['url'].endswith('/other')
        assert writes[first]['headers'] == {'If-Match': '"v2"'}
    else:
        assert writes[first]['method'] == 'POST'


@pytest.mark.parametrize('other_candidate', [False, True])
def test_sync_events_keeps_duplicate_reserved_on_retry(
        google_calendar_api, database, legacy_calendar, other_candidate,
):
    """A successful link must still protect its other copies when a sibling write failed."""
    entry, items, routes, request = legacy_calendar
    owner, pending = _store_entries(database, [entry, entry._replace(description='New notes')])
    items.append({**items[0], 'id': 'second'})
    events_url = _events_url('rotki_cal')
    routes['PATCH', f'{events_url}/second'] = _calendar_response(json_data={})
    if other_candidate:
        items.append({**items[0], 'id': 'other', 'description': 'Old notes'})
        target = ('PATCH', f'{events_url}/other')
    else:
        target = ('POST', events_url)
    routes[target] = [_calendar_response(status_code=500), _calendar_response(json_data={})]

    failed = google_calendar_api.sync_events()
    assert failed['errors'] == ['Failed to sync event "Renewal": HTTP 500']
    assert failed['events_updated'] == 1
    items[0]['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: owner}}
    request.reset_mock()

    retried = google_calendar_api.sync_events()
    assert 'errors' not in retried
    listing, write = request.call_args_list
    assert listing.kwargs['method'] == 'GET'
    assert (write.kwargs['method'], write.kwargs['url']) == target
    assert write.kwargs['json']['extendedProperties']['private'] == {
        ROTKI_EVENT_ID_PROPERTY: pending,
    }
    assert write.kwargs['json']['description'] == 'New notes'
    assert _stored_credentials(database)['tagged_events_only'] is True


@pytest.mark.parametrize(('description', 'has_other', 'method', 'suffix'), [
    ('New notes', False, 'POST', ''),
    ('New notes', True, 'PATCH', '/other'),
    ('Wallet notes', True, 'PATCH', '/original'),
])
def test_sync_events_reserves_copies_shared_by_linked_entries(
        google_calendar_api, database, legacy_calendar, description, has_other, method, suffix,
):
    """Only a pending reminder with the same notes can claim a copy of linked reminders."""
    entry, items, routes, request = legacy_calendar
    first, second, pending = _store_entries(database, [
        entry, entry, entry._replace(description=description),
    ])
    for sync_id in (first, second):
        items.append({
            **items[0],
            'id': sync_id,
            'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
        })

    events_url = _events_url('rotki_cal')
    if has_other:
        items.append({**items[0], 'id': 'other', 'description': 'Old notes'})
        routes['PATCH', f'{events_url}/other'] = _calendar_response(json_data={})

    assert 'errors' not in google_calendar_api.sync_events()
    listing, write = request.call_args_list
    assert listing.kwargs['method'] == 'GET'
    assert write.kwargs['method'] == method
    assert write.kwargs['url'] == events_url + suffix
    assert write.kwargs['json']['extendedProperties']['private'] == {
        ROTKI_EVENT_ID_PROPERTY: pending,
    }
    if suffix == '/original':
        assert set(write.kwargs['json']) == {'extendedProperties'}
    else:
        assert write.kwargs['json']['description'] == description


def test_sync_events_respects_live_tag_over_exact_match(
        google_calendar_api, database, legacy_calendar,
):
    entry, items, _, request = legacy_calendar
    owner, other = _store_entries(database, [entry._replace(description='Revised'), entry])
    items[0]['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: owner}}
    result = google_calendar_api.sync_events()
    assert result['events_created'] == result['events_updated'] == 1
    writes = {
        call.kwargs['method']: call.kwargs['json']['extendedProperties']['private']
        for call in request.call_args_list[1:]
    }
    assert writes == {
        'PATCH': {ROTKI_EVENT_ID_PROPERTY: owner},
        'POST': {ROTKI_EVENT_ID_PROPERTY: other},
    }


@pytest.mark.parametrize('status', [412, 500])
def test_sync_events_retries_legacy_link_on_next_sync(
        google_calendar_api, database, legacy_calendar, status,
):
    entry, items, routes, request = legacy_calendar
    _store_entries(database, [entry])
    routes['PATCH', f'{_events_url("rotki_cal")}/original'] = [
        _calendar_response(status_code=status),
        _calendar_response(json_data={}),
    ]
    failed = google_calendar_api.sync_events()
    assert failed['errors'] == [f'Failed to sync event "Renewal": HTTP {status}']
    assert 'tagged_events_only' not in _stored_credentials(database)
    items[0]['etag'] = '"v2"'
    assert google_calendar_api.sync_events()['events_updated'] == 1
    assert [call.kwargs['method'] for call in request.call_args_list] == [
        'GET', 'PATCH', 'GET', 'PATCH',
    ]
    assert request.call_args.kwargs['headers'] == {'If-Match': '"v2"'}
    assert _stored_credentials(database)['tagged_events_only'] is True


def test_sync_events_missing_legacy_etag_blocks_migration(
        google_calendar_api, database, legacy_calendar,
):
    entry, items, _, request = legacy_calendar
    _store_entries(database, [entry])
    del items[0]['etag']
    result = google_calendar_api.sync_events()
    assert result['errors'] == ['Missing Google Calendar revision for "Renewal".']
    assert [call.kwargs['method'] for call in request.call_args_list] == ['GET']
    assert 'tagged_events_only' not in _stored_credentials(database)


def test_sync_events_migrates_colliding_entries_in_one_pass(
        google_calendar_api, database, legacy_calendar,
):
    """Match a whole group by description even when Google lists events in reverse order."""
    entry, items, routes, request = legacy_calendar
    entries = [entry._replace(description=f'Wallet {i}') for i in range(100)]
    sync_ids = _store_entries(database, entries)
    template = items.pop()
    for i, local in reversed(list(enumerate(entries))):
        items.append({**template, 'id': str(i), 'description': local.description})
        routes['PATCH', f'{_events_url("rotki_cal")}/{i}'] = _calendar_response(json_data={})

    result = google_calendar_api.sync_events()
    assert result['events_updated'] == len(entries)
    assert result['events_created'] == 0
    assert request.call_count == len(entries) + 1
    assert request.call_args_list[0].kwargs['method'] == 'GET'
    for call in request.call_args_list[1:]:
        assert call.kwargs['method'] == 'PATCH'
        index = int(call.kwargs['url'].rsplit('/', 1)[1])
        assert call.kwargs['json'] == {
            'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_ids[index]}},
        }


def test_sync_events_recreates_deleted_legacy_match_with_full_payload(
        google_calendar_api, database, legacy_calendar,
):
    entry, _, routes, request = legacy_calendar
    sync_id, = _store_entries(database, [entry])
    event_url = f'{_events_url("rotki_cal")}/original'
    routes['PATCH', event_url] = _calendar_response(status_code=404)
    routes['GET', event_url] = _calendar_response(status_code=410)
    result = google_calendar_api.sync_events()
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert request.call_args_list[1].kwargs['json'] == {
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
    }
    create = request.call_args.kwargs
    assert create['method'] == 'POST'
    assert create['headers'] is None
    assert create['json']['description'] == entry.description
    assert create['json']['extendedProperties']['private'] == {ROTKI_EVENT_ID_PROPERTY: sync_id}
