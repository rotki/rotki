import contextlib
import contextvars
import datetime
import json
import threading
import time
from http import HTTPStatus
from unittest.mock import ANY, Mock, patch
from urllib.parse import quote

import pytest
import requests
from flask import Flask
from google.auth.exceptions import RefreshError

from rotkehlchen.api.rest import RestAPI
from rotkehlchen.api.result import FailResult, OkResult
from rotkehlchen.api.services.integrations import IntegrationsService
from rotkehlchen.api.v1.resources import GoogleCalendarResource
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
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.externalapis.google_calendar import (
    CALENDAR_404_RETRY_BASE_DELAY,
    GOOGLE_CALENDAR_API_BASE,
    ROTKI_EVENT_ID_PROPERTY,
    GoogleCalendarAPI,
    GoogleCalendarSyncInProgressError,
    _BearerAuth,
    _fallback_rotki_event_id,
    _normalize_start_datetime,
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


def _rotki_event_item(event_id, rotki_id, summary, start_dt, *, entry=None):
    """Build a mocked Google Calendar event item tagged with rotki's private property."""
    canonical_start = _normalize_start_datetime(start_dt)
    entry_stub = entry if entry is not None else _calendar_entry(rotki_id, summary, Timestamp(0))
    return {
        'id': event_id,
        'etag': '"tagged-v1"',
        'summary': summary,
        'start': {'dateTime': start_dt},
        'extendedProperties': {
            'private': {
                ROTKI_EVENT_ID_PROPERTY: _fallback_rotki_event_id(entry_stub, canonical_start),
            },
        },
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


def _legacy_selection(preview, index=0):
    entry = preview['unresolved_legacy_events'][index]
    candidate = entry['candidates'][0]
    return {
        'google_event_id': candidate['google_event_id'],
        'etag': candidate['etag'],
        'entry_revision': entry['entry_revision'],
    }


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
    events = [
        _calendar_entry(1, 'Updated Event', first_ts),
        _calendar_entry(2, 'Created Event', second_ts),
    ]

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_1',
                1,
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
        result = google_calendar_api.sync_events(events)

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
    result = google_calendar_api.sync_events([])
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
    events = [
        _calendar_entry(
            identifier=1,
            name='ENS Renewal',
            timestamp=ens_timestamp,
            description='Renew ENS domain',
            counterparty='ENS',
            address=string_to_evm_address('0xc37b40ABdB939635068d3c5f13E7faF686F03B65'),
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
        _calendar_entry(
            identifier=2,
            name='CRV Unlock',
            timestamp=crv_timestamp,
            description='CRV tokens unlock',
            counterparty='Curve',
        ),
    ]

    routes = {
        ('GET', _events_url(calendar_id)): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event',
                1,
                'ENS Renewal',
                datetime.datetime.fromtimestamp(ens_timestamp, tz=datetime.UTC).isoformat(),
                entry=events[0],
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
        result = google_calendar_api.sync_events(events)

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
            'location,attendees,attendeesOmitted,organizer,visibility,recurrence,'
            'recurringEventId),nextPageToken'
        ),
    }
    assert update_call.kwargs['method'] == 'PATCH'
    assert update_call.kwargs['headers'] == {'If-Match': '"tagged-v1"'}
    assert update_call.kwargs['json']['summary'] == 'ENS Renewal'
    assert update_call.kwargs['json']['extendedProperties'] == {
        'private': {
            ROTKI_EVENT_ID_PROPERTY: _fallback_rotki_event_id(
                events[0],
                datetime.datetime.fromtimestamp(ens_timestamp, tz=datetime.UTC).isoformat(),
            ),
        },
    }
    assert 'Counterparty: ENS' in update_call.kwargs['json']['description']
    assert 'Blockchain: ETH' in update_call.kwargs['json']['description']
    assert 'Address: 0xc37b40ABdB939635068d3c5f13E7faF686F03B65' in update_call.kwargs['json']['description']  # noqa: E501
    assert create_call.kwargs['method'] == 'POST'
    assert create_call.kwargs['json']['summary'] == 'CRV Unlock'
    assert create_call.kwargs['json']['extendedProperties'] == {
        'private': {
            ROTKI_EVENT_ID_PROPERTY: _fallback_rotki_event_id(
                events[1],
                datetime.datetime.fromtimestamp(crv_timestamp, tz=datetime.UTC).isoformat(),
            ),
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
    events = [
        _calendar_entry(1, 'Recurring Reminder', first_timestamp, description='First reminder'),
        _calendar_entry(2, 'Recurring Reminder', second_timestamp, description='Second reminder'),
    ]

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event_1',
                1,
                'Recurring Reminder',
                datetime.datetime.fromtimestamp(first_timestamp, tz=datetime.UTC).isoformat(),
            ),
            _rotki_event_item(
                'existing_event_2',
                2,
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
        result = google_calendar_api.sync_events(events)

    assert result['events_processed'] == 2
    assert result['events_created'] == 0
    assert result['events_updated'] == 2


def test_sync_events_with_errors(google_calendar_api, database):
    """Test sync_events handles individual event errors gracefully."""
    _store_credentials(database)
    mock_creds = _create_mock_credentials()

    events = [_calendar_entry(
        identifier=1,
        name='Invalid Event',
        timestamp=Timestamp(999999999999999),  # Invalid timestamp
        description='This has invalid timestamp',
        counterparty='Test',
    )]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Failing Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'New Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_created'] == 1
    assert 'errors' not in result
    assert _stored_credentials(database)['calendar_id'] == 'fresh_cal'


def test_sync_events_insert_404_recreates_calendar(google_calendar_api, database):
    """A 404 on event creation recreates the calendar and retries the event there."""
    _store_credentials(database, calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    events = [_calendar_entry(1, 'New Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Missing Event', timestamp)]

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'deleted_event',
                1,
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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Existing Event', timestamp)]

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_event',
                1,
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
        result = google_calendar_api.sync_events(events)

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
    events = [
        _calendar_entry(1, 'Doomed Event', first_ts),
        _calendar_entry(2, 'Second Event', second_ts),
    ]

    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'existing_1',
                1,
                'Doomed Event',
                datetime.datetime.fromtimestamp(first_ts, tz=datetime.UTC).isoformat(),
            ),
            _rotki_event_item(
                'existing_2',
                2,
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
        result = google_calendar_api.sync_events(events)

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
    events = [
        _calendar_entry(1, 'First Event', first_ts),
        _calendar_entry(2, 'Second Event', second_ts),
    ]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Shared Event', timestamp)]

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
            results.append(api.sync_events(events))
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
    events = [
        _calendar_entry(1, 'Z Event', first_ts),
        _calendar_entry(2, 'Offset Event', second_ts),
    ]
    first_dt = datetime.datetime.fromtimestamp(first_ts, tz=datetime.UTC)
    second_dt = datetime.datetime.fromtimestamp(
        second_ts,
        tz=datetime.timezone(datetime.timedelta(hours=2)),
    )

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item(
                'event_z',
                1,
                'Z Event',
                first_dt.isoformat().replace('+00:00', 'Z'),
            ),
            _rotki_event_item(
                'event_offset',
                2,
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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Queued Event', timestamp)]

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
            api_one.sync_events(events)

    def run_second() -> None:
        try:
            api_two.sync_events(events)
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
    events = [_calendar_entry(1, 'Cancelled Event', timestamp)]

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
            run_cancellable(token, api_two.sync_events, events)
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
        t1 = threading.Thread(target=api_one.sync_events, args=(events,))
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
    events = [
        _calendar_entry(1, 'First Event', Timestamp(base_ts + DAY_IN_SECONDS)),
        _calendar_entry(2, 'Second Event', Timestamp(base_ts + 2 * DAY_IN_SECONDS)),
    ]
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
            events,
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
    events = [_calendar_entry(1, 'Shared Event', timestamp)]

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
                    1,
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
        result = google_calendar_api.sync_events(events)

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
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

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
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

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
    events = [
        _calendar_entry(1, 'First Event', first_timestamp),
        _calendar_entry(2, 'Second Event', second_timestamp),
    ]

    def handler(method, url, **kwargs):
        if method == 'GET':
            assert url == _events_url('rotki_cal')
            if 'pageToken' not in kwargs['params']:
                return _calendar_response(json_data={
                    'items': [
                        _rotki_event_item(
                            'event_1',
                            1,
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
                    2,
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
        result = google_calendar_api.sync_events(events)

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

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=500, text='boom'),
        ),
        pytest.raises(RemoteError, match='Failed to list existing calendar events') as excinfo,
    ):
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

    assert excinfo.value.cause == FailureCause.REMOTE_REJECTED


def test_sync_events_list_unauthorized(google_calendar_api, database):
    """A 401 while listing events aborts the sync with FailureCause.AUTH."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(status_code=401, text='Invalid Credentials'),
        ),
        pytest.raises(RemoteError, match='authentication failed') as excinfo,
    ):
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

    assert excinfo.value.cause == FailureCause.AUTH


def test_sync_events_write_unauthorized_aborts(google_calendar_api, database):
    """A 401 while writing an event aborts sync immediately with FailureCause.AUTH."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    events = [
        _calendar_entry(1, 'First Event', Timestamp(base_ts + DAY_IN_SECONDS)),
        _calendar_entry(2, 'Second Event', Timestamp(base_ts + 2 * DAY_IN_SECONDS)),
    ]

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
        google_calendar_api.sync_events(events)

    assert excinfo.value.cause == FailureCause.AUTH
    assert request_mock.call_count == 2


def test_sync_events_list_undecodable_body(google_calendar_api, database):
    """A successful events listing with a non-JSON body raises a BAD_DATA RemoteError."""
    _store_credentials(database, calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            return_value=_calendar_response(text='<html>'),
        ),
        pytest.raises(RemoteError, match='undecodable calendar events') as excinfo,
    ):
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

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


def test_sync_events_does_not_overwrite_manual_google_event(google_calendar_api, database):
    """A manual Google event sharing summary and UTC instant is never overwritten; on dismissal a new tagged event is created."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    events = [_calendar_entry(1, 'Manual Collision', ts, description='Rotki description')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [{
            'id': 'manual_event_id',
            'summary': 'Manual Collision',
            'description': 'User manual notes',
            'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        }]}),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={'id': 'rotki_event'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as pending_mock,
    ):
        pending_result = google_calendar_api.sync_events(events)

    assert pending_result['events_processed'] == 1
    assert pending_result['events_created'] == 0
    assert pending_result['events_updated'] == 0
    assert pending_result['unresolved_legacy_events'] == [{
        'entry_name': 'Manual Collision',
        'entry_revision': ANY,
        'entry_description': 'Rotki description',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'manual_event_id',
            'is_shared': False,
            'etag': None,
            'summary': 'Manual Collision',
            'description': 'User manual notes',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    assert [c for c in pending_mock.call_args_list if c.kwargs['method'] != 'GET'] == []

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            dismissed_events={
                expected_sync_id: pending_result['unresolved_legacy_events'][0]['entry_revision'],
            },
        )

    assert result['events_processed'] == 1
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert 'unresolved_legacy_events' not in result
    patch_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert patch_calls == []
    post_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'POST']
    assert len(post_calls) == 1
    assert post_calls[0].kwargs['json']['extendedProperties'] == {
        'private': {
            ROTKI_EVENT_ID_PROPERTY: expected_sync_id,
        },
    }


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
        google_calendar_api.sync_events([_calendar_entry(1, 'Event', timestamp)])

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
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        result = google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        t1 = threading.Thread(target=api_one.sync_events, args=(events,))
        t1.start()
        assert first_holding_lock.wait(timeout=5)

        with pytest.raises(GoogleCalendarSyncInProgressError, match='already in progress'):
            api_two.sync_events(events, wait_for_lock=False)

        second_request_mock.assert_not_called()
        release_first.set()
        t1.join(timeout=5)


def test_integrations_service_sync_google_calendar_returns_conflict_when_in_progress(database):
    """Manual REST sync returns 409 Conflict instead of waiting behind a running sync."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    bg_api = GoogleCalendarAPI(database)
    mock_creds = _create_mock_credentials()
    timestamp = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    events = [_calendar_entry(1, 'Event', timestamp)]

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
        t1 = threading.Thread(target=bg_api.sync_events, args=(events,))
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
    events = [_calendar_entry(1, 'Event', timestamp)]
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
            events,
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
        first_result = google_calendar_api.sync_events(first_entries)
        assert first_result['events_created'] == 1

        # Delete the only local entry and create an unrelated one; SQLite reuses the rowid
        with database.user_write() as write_cursor:
            write_cursor.execute('DELETE FROM calendar WHERE identifier=?', (first_id,))
        second_id = db_calendar.create_calendar_entry(
            _calendar_entry(0, 'Unrelated New Event', second_ts, description='Brand new event'),
        )
        assert second_id == first_id
        second_entries = db_calendar.query_calendar_entry(CalendarFilterQuery.make())['entries']

        second_result = google_calendar_api.sync_events(second_entries)

    assert second_result['events_created'] == 1
    assert second_result['events_updated'] == 0
    assert [e['summary'] for e in remote_events] == ['Original Event', 'Unrelated New Event']


def test_sync_events_adopts_legacy_rotki_event_without_duplicating(
        google_calendar_api,
        database,
):
    """An untagged legacy candidate requires explicit confirmation before tagging via PATCH."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [
        _calendar_entry(
            identifier=1,
            name='ENS Renewal',
            timestamp=ts,
            description='Renew ENS domain',
            counterparty='ENS',
        ),
    ]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    legacy_event = {
        'id': 'legacy_google_event',
        'etag': '"etag-legacy-1"',
        'summary': 'ENS Renewal',
        'description': 'Renew ENS domain\n\nCounterparty: ENS',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    routes_unconfirmed = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [legacy_event]}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_unconfirmed),
        ) as unconfirmed_mock,
    ):
        unconfirmed = google_calendar_api.sync_events(events)

    assert unconfirmed['events_processed'] == 1
    assert unconfirmed['events_updated'] == 0
    assert unconfirmed['events_created'] == 0
    assert unconfirmed['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Renew ENS domain\n\nCounterparty: ENS',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'legacy_google_event',
            'is_shared': False,
            'etag': '"etag-legacy-1"',
            'summary': 'ENS Renewal',
            'description': 'Renew ENS domain\n\nCounterparty: ENS',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    assert [c for c in unconfirmed_mock.call_args_list if c.kwargs['method'] != 'GET'] == []
    stored_before = google_calendar_api._load_external_credentials()
    assert stored_before is not None
    assert 'tagged_events_only' not in stored_before

    routes_confirmed = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [legacy_event]}),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_google_event'): _calendar_response(
            json_data={},
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_confirmed),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(unconfirmed),
            },
        )

    assert result['events_processed'] == 1
    assert result['events_updated'] == 1
    assert result['events_created'] == 0
    assert 'unresolved_legacy_events' not in result
    post_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'POST']
    assert post_calls == []
    patch_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs['headers'] == {'If-Match': '"etag-legacy-1"'}
    assert patch_calls[0].kwargs['json'] == {
        'extendedProperties': {
            'private': {
                ROTKI_EVENT_ID_PROPERTY: expected_sync_id,
            },
        },
    }
    stored_after = google_calendar_api._load_external_credentials()
    assert stored_after is not None
    assert stored_after['tagged_events_only'] is True


def test_sync_events_does_not_adopt_manual_event_with_default_reminders(
        google_calendar_api,
        database,
):
    """An untagged event with matching summary/start and default reminders stays pending until dismissed."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [_calendar_entry(1, 'Standup', ts, description='')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    manual_event = {
        'id': 'manual_event',
        'summary': 'Standup',
        'description': '',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {'useDefault': True},
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [manual_event]}),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={'id': 'rotki_event'}),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as pending_mock,
    ):
        pending = google_calendar_api.sync_events(events)

    assert pending['events_created'] == 0
    assert pending['events_updated'] == 0
    assert pending['unresolved_legacy_events'] == [{
        'entry_name': 'Standup',
        'entry_revision': ANY,
        'entry_description': '',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'manual_event',
            'is_shared': False,
            'etag': None,
            'summary': 'Standup',
            'description': '',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    assert [c for c in pending_mock.call_args_list if c.kwargs['method'] != 'GET'] == []

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as request_mock,
    ):
        result = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            dismissed_events={
                expected_sync_id: pending['unresolved_legacy_events'][0]['entry_revision'],
            },
        )

    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    patch_calls = [c for c in request_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert patch_calls == []


def test_sync_events_transient_update_404_retries_put_without_duplicating(
        google_calendar_api,
        database,
):
    """A transient 404 on PUT followed by a 200 event confirmation retries PUT instead of inserting a duplicate."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    events = [_calendar_entry(1, 'Existing Event', ts)]

    event_url = f'{_events_url("rotki_cal")}/existing_event'
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item('existing_event', 1, 'Existing Event', event_dt.isoformat()),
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
        result = google_calendar_api.sync_events(events)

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
        entries = db_calendar.query_calendar_entry(CalendarFilterQuery.make())['entries']
        first_result = google_calendar_api.sync_events(entries)
        assert first_result['events_created'] == 2
        assert first_result['events_updated'] == 0
        tags = {
            e['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]
            for e in remote_events.values()
        }
        assert len(tags) == 2

        # Second sync with unchanged entries skips no-op PATCH writes
        second_result = google_calendar_api.sync_events(entries)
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
        updated_entries = db_calendar.query_calendar_entry(CalendarFilterQuery.make())['entries']
        third_result = google_calendar_api.sync_events(updated_entries)
        assert third_result['events_created'] == 0
        assert third_result['events_updated'] == 1
        assert patch_targets == ['g_event_1']
        assert len(remote_events) == 2
        assert {e['summary'] for e in remote_events.values()} == {
            'ENS Renewal Renamed',
            'ENS Renewal',
        }


def test_sync_events_does_not_adopt_manual_event_with_location(
        google_calendar_api,
        database,
):
    """An untagged event matching managed fields plus a location is neither adopted nor duplicated, and keeps migration open."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [
        _calendar_entry(
            identifier=1,
            name='ENS Renewal',
            timestamp=ts,
            description='Renew ENS domain',
        ),
    ]

    manual_event_with_location = {
        'id': 'manual_event_with_loc',
        'summary': 'ENS Renewal',
        'description': 'Renew ENS domain',
        'location': 'Conference Room B',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data={'items': [manual_event_with_location]},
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
        result = google_calendar_api.sync_events(events)

    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert result['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Renew ENS domain',
        'sync_id': _fallback_rotki_event_id(events[0], event_dt.isoformat()),
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'manual_event_with_loc',
            'is_shared': False,
            'etag': None,
            'summary': 'ENS Renewal',
            'description': 'Renew ENS domain',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': 'Conference Room B',
        }],
    }]
    assert [c for c in request_mock.call_args_list if c.kwargs['method'] != 'GET'] == []
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert 'tagged_events_only' not in stored


def test_sync_events_retried_patch_404_recovers_deleted_calendar(
        google_calendar_api,
        database,
):
    """If a retried PATCH also returns 404 after the calendar was deleted, sync confirms and recovers the calendar."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='stale_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    events = [_calendar_entry(1, 'Existing Event', ts)]

    event_url = f'{_events_url("stale_cal")}/existing_event'
    routes = {
        ('GET', _events_url('stale_cal')): _calendar_response(json_data={'items': [
            _rotki_event_item('existing_event', 1, 'Existing Event', event_dt.isoformat()),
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
        result = google_calendar_api.sync_events(events)

    assert result['calendar_id'] == 'fresh_cal'
    assert result['events_processed'] == 1
    assert result['events_created'] == 1
    assert result['events_updated'] == 0
    assert 'errors' not in result
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert stored['calendar_id'] == 'fresh_cal'
    assert stored['tagged_events_only'] is True


def test_sync_events_stops_legacy_adoption_after_migration_completes(
        google_calendar_api,
        database,
):
    """After a clean legacy migration sync, subsequent syncs never adopt untagged manual events."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    first_event = _calendar_entry(1, 'ENS Renewal', ts, description='Renew ENS')
    second_event = _calendar_entry(2, 'Manual Match', ts, description='Exact match')

    legacy_item = {
        'id': 'legacy_ev',
        'etag': '"etag-legacy-ev"',
        'summary': 'ENS Renewal',
        'description': 'Renew ENS',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    manual_item = {
        'id': 'manual_ev',
        'summary': 'Manual Match',
        'description': 'Exact match',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    routes_first = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [legacy_item]}),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev'): _calendar_response(json_data={}),
    }
    routes_second = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [manual_item]}),
        ('POST', _events_url('rotki_cal')): _calendar_response(json_data={'id': 'new_rotki_ev'}),
    }

    first_sync_id = _fallback_rotki_event_id(first_event, event_dt.isoformat())
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_first),
        ),
    ):
        preview = google_calendar_api.sync_events([first_event])
        first_result = google_calendar_api.sync_events(
            [first_event],
            expected_calendar_id='rotki_cal',
            adopted_events={
                first_sync_id: _legacy_selection(preview),
            },
        )
    assert first_result['events_updated'] == 1
    assert first_result['events_created'] == 0

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_second),
        ) as second_mock,
    ):
        second_result = google_calendar_api.sync_events([second_event])
    assert second_result['events_created'] == 1
    assert second_result['events_updated'] == 0
    assert 'unresolved_legacy_events' not in second_result
    assert [c for c in second_mock.call_args_list if c.kwargs['method'] == 'PATCH'] == []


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
    original_entry, original_sync_id = first_entries_with_ids[0]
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
        result = google_calendar_api.sync_events([original_entry])

    assert result['events_created'] == 1
    assert len(posted_bodies) == 1
    assert posted_bodies[0]['summary'] == 'Deleted Entry'
    assert (
        posted_bodies[0]['extendedProperties']['private'][ROTKI_EVENT_ID_PROPERTY]
        == original_sync_id
    )
    assert replacement_sync_id != original_sync_id

    # Passing the already-stale entry after rowid reuse skips it completely
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request') as stale_request_mock,
    ):
        stale_result = google_calendar_api.sync_events([original_entry])

    assert stale_result['events_processed'] == 0
    assert stale_result['events_created'] == 0
    stale_request_mock.assert_not_called()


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
    sync_id = _fallback_rotki_event_id(entry, event_dt.isoformat())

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
        result = google_calendar_api.sync_events([entry])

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
    events = [_calendar_entry(1, 'Event', ts)]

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
        google_calendar_api.sync_events(events)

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
    events = [_calendar_entry(1, 'Event', ts)]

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
        result = google_calendar_api.sync_events(events)

    assert result['events_created'] == 1
    assert result['events_updated'] == 0


def test_sync_events_reads_fresh_snapshot_under_profile_lock(database):
    """Waiting syncs load/revalidate the DB snapshot under the lock so stale data never overwrites a newer sync."""  # noqa: E501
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

        # Also test revalidation of an already-loaded stale (entry, sync_id) tuple
        revalidated_result = bg_api.sync_events(stale_snapshot)

    assert len(bg_result_holder) == 1
    assert bg_result_holder[0]['events_updated'] == 0
    assert revalidated_result['events_updated'] == 0
    assert bg_patch_bodies == []


def test_sync_events_keeps_legacy_match_pending_when_description_changed(
        google_calendar_api,
        database,
):
    """Editing local description before upgrade still surfaces the untagged legacy event for review."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [_calendar_entry(1, 'ENS Renewal', ts, description='Updated local description')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    legacy_google_event = {
        'id': 'legacy_ev_1',
        'etag': '"etag-ev-1"',
        'summary': 'ENS Renewal',
        'description': 'Old synced description',
        'location': 'Home Office',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    routes_pending = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data={'items': [legacy_google_event]},
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_pending),
        ) as pending_mock,
    ):
        pending = google_calendar_api.sync_events(events)

    assert pending['events_created'] == 0
    assert pending['events_updated'] == 0
    assert pending['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Updated local description',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'legacy_ev_1',
            'is_shared': False,
            'etag': '"etag-ev-1"',
            'summary': 'ENS Renewal',
            'description': 'Old synced description',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': 'Home Office',
        }],
    }]
    assert [c for c in pending_mock.call_args_list if c.kwargs['method'] != 'GET'] == []
    stored_before = google_calendar_api._load_external_credentials()
    assert stored_before is not None
    assert 'tagged_events_only' not in stored_before

    # Explicit confirmation tags AND updates the changed managed description via PATCH
    routes_confirm = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data={'items': [legacy_google_event]},
        ),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev_1'): _calendar_response(json_data={}),
    }
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_confirm),
        ) as confirm_mock,
    ):
        confirmed = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(pending),
            },
        )

    assert confirmed['events_updated'] == 1
    assert confirmed['events_created'] == 0
    assert 'unresolved_legacy_events' not in confirmed
    patch_calls = [c for c in confirm_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs['headers'] == {'If-Match': '"etag-ev-1"'}
    assert patch_calls[0].kwargs['json']['description'] == 'Updated local description'
    assert patch_calls[0].kwargs['json']['extendedProperties'] == {
        'private': {ROTKI_EVENT_ID_PROPERTY: expected_sync_id},
    }
    stored_after = google_calendar_api._load_external_credentials()
    assert stored_after is not None
    assert stored_after['tagged_events_only'] is True


def test_sync_events_validates_legacy_confirmations_and_service_forwarding(database):
    """IntegrationsService forwards confirmation/dismissal inputs and rejects invalid ones."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    db_calendar.create_calendar_entry(_calendar_entry(0, 'ENS Renewal', ts, description='Renew'))
    entries_with_ids = db_calendar.query_calendar_entries_with_sync_ids(CalendarFilterQuery.make())
    _, sync_id = entries_with_ids[0]

    fake_rotki = Mock()
    fake_rotki.data.db = database
    service = IntegrationsService(fake_rotki)

    selection = {'google_event_id': 'g1', 'etag': '"e1"', 'entry_revision': 'rev'}
    # 0. Missing calendar_id with confirmation/dismissal rejected with INVALID_INPUT
    missing_cal = service.sync_google_calendar(
        adopted_events={sync_id: selection},
    )
    assert isinstance(missing_cal, FailResult)
    assert missing_cal.status == HTTPStatus.BAD_REQUEST
    assert missing_cal.cause == FailureCause.INVALID_INPUT

    # 1. Overlapping adopt & dismiss rejected with INVALID_INPUT
    overlap = service.sync_google_calendar(
        calendar_id='rotki_cal',
        adopted_events={sync_id: selection},
        dismissed_events={sync_id: 'rev'},
    )
    assert isinstance(overlap, FailResult)
    assert overlap.status == HTTPStatus.BAD_REQUEST
    assert overlap.cause == FailureCause.INVALID_INPUT

    # 2. Mismatched calendar_id rejected with INVALID_INPUT before any Google requests
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('rotkehlchen.externalapis.google_calendar.requests.Session.request') as req_mock,
    ):
        wrong_cal = service.sync_google_calendar(
            calendar_id='other_cal',
            adopted_events={sync_id: selection},
        )
    assert isinstance(wrong_cal, FailResult)
    assert wrong_cal.cause == FailureCause.INVALID_INPUT
    req_mock.assert_not_called()

    # 3. Confirming a non-matching google_event_id is rejected and does NOT tag it
    untagged_item = {
        'id': 'real_candidate',
        'etag': '"etag-real"',
        'summary': 'ENS Renewal',
        'description': 'Renew',
        'start': {'dateTime': event_dt.isoformat()},
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data={'items': [untagged_item]},
        ),
        ('PATCH', f'{_events_url("rotki_cal")}/real_candidate'): _calendar_response(json_data={}),
    }
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch(
            'rotkehlchen.externalapis.google_calendar.requests.Session.request',
            side_effect=_route_request(routes),
        ) as bad_candidate_mock,
    ):
        bad_candidate = service.sync_google_calendar(
            calendar_id='rotki_cal',
            adopted_events={
                sync_id: {**selection, 'google_event_id': 'wrong_google_id'},
            },
        )
    assert bad_candidate.result is not None
    assert bad_candidate.result['events_updated'] == 0
    assert len(bad_candidate.result['errors']) == 1
    assert len(bad_candidate.result['unresolved_legacy_events']) == 1
    assert [c for c in bad_candidate_mock.call_args_list if c.kwargs['method'] != 'GET'] == []

    # 3b. Confirming an unknown/stale sync_id records an error and keeps migration open
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch(
            'rotkehlchen.externalapis.google_calendar.requests.Session.request',
            side_effect=_route_request(routes),
        ),
    ):
        stale_sync_id_res = service.sync_google_calendar(
            calendar_id='rotki_cal',
            adopted_events={
                'deleted_or_unknown_sync_id': {
                    'google_event_id': 'real_candidate',
                    'etag': '"etag-real"',
                    'entry_revision': 'rev',
                },
            },
        )
    assert stale_sync_id_res.result is not None
    assert any(
        'deleted_or_unknown_sync_id' in err for err in stale_sync_id_res.result['errors']
    )
    stored_mid = GoogleCalendarAPI(database)._load_external_credentials()
    assert stored_mid is not None
    assert 'tagged_events_only' not in stored_mid

    # 4. Valid confirmation succeeds via IntegrationsService
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch(
            'rotkehlchen.externalapis.google_calendar.requests.Session.request',
            side_effect=_route_request(routes),
        ),
    ):
        valid_confirm = service.sync_google_calendar(
            calendar_id='rotki_cal',
            adopted_events={sync_id: _legacy_selection(bad_candidate.result)},
        )
    assert valid_confirm.result is not None
    assert valid_confirm.result['events_updated'] == 1
    assert 'unresolved_legacy_events' not in valid_confirm.result


def test_sync_events_indexed_legacy_matching_scales_linearly(google_calendar_api, database):
    """Untagged candidate matching indexes once by (summary, start) instead of O(N*M) scanning."""
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    base_ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS
    count = 1500
    events = [
        _calendar_entry(i + 1, f'Event {i}', Timestamp(base_ts + i * 60))
        for i in range(count)
    ]
    untagged_items = [
        {
            'id': f'legacy_{i}',
            'summary': f'Event {i}',
            'description': '',
            'start': {
                'dateTime': datetime.datetime.fromtimestamp(
                    base_ts + i * 60,
                    tz=datetime.UTC,
                ).isoformat(),
            },
        }
        for i in range(count)
    ]
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(
            json_data={'items': untagged_items},
        ),
    }

    start = time.monotonic()
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ),
    ):
        result = google_calendar_api.sync_events(events)
    elapsed = time.monotonic() - start

    assert result['events_processed'] == count
    assert len(result['unresolved_legacy_events']) == count
    assert elapsed < 1.0


def test_sync_events_revalidation_omits_deleted_entry_when_table_becomes_empty(
        google_calendar_api,
        database,
):
    """Deleting the only DB entry before lock acquisition omits it instead of syncing a deleted row."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    entry_id = db_calendar.create_calendar_entry(
        _calendar_entry(0, 'Only Entry', ts, description='Will be deleted'),
    )
    stale_snapshot = db_calendar.query_calendar_entries_with_sync_ids(CalendarFilterQuery.make())
    assert len(stale_snapshot) == 1

    db_calendar.delete_entry(identifier=entry_id, entry_type='calendar')

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(google_calendar_api._session, 'request') as request_mock,
    ):
        result = google_calendar_api.sync_events(stale_snapshot)

    assert result['events_processed'] == 0
    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    request_mock.assert_not_called()


def test_sync_events_stale_confirmation_after_reconnect_does_not_create_calendar(database):
    """A legacy confirmation sent after reconnect (no stored calendar_id) rejects without POST /calendars."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com')  # no calendar_id stored yet
    mock_creds = _create_mock_credentials()
    db_calendar = DBCalendar(database)
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    db_calendar.create_calendar_entry(_calendar_entry(0, 'ENS Renewal', ts))
    entries_with_ids = db_calendar.query_calendar_entries_with_sync_ids(CalendarFilterQuery.make())
    _, sync_id = entries_with_ids[0]

    fake_rotki = Mock()
    fake_rotki.data.db = database
    service = IntegrationsService(fake_rotki)

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch('rotkehlchen.externalapis.google_calendar.requests.Session.request') as req_mock,
    ):
        api_result = service.sync_google_calendar(
            calendar_id='stale_cal',
            adopted_events={sync_id: {
                'google_event_id': 'legacy_ev', 'etag': '"e1"', 'entry_revision': 'rev',
            }},
        )

    assert isinstance(api_result, FailResult)
    assert api_result.status == HTTPStatus.BAD_REQUEST
    assert api_result.cause == FailureCause.INVALID_INPUT
    req_mock.assert_not_called()
    stored = GoogleCalendarAPI(database)._load_external_credentials()
    assert stored is not None
    assert 'calendar_id' not in stored


def test_sync_events_legacy_adoption_rejects_stale_etag_and_refreshes_preview(
        google_calendar_api,
        database,
):
    """If Google's event description changes after preview loads, confirmation is rejected and refreshed."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [_calendar_entry(1, 'ENS Renewal', ts, description='Rotki description')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    event_v1 = {
        'id': 'legacy_ev_1',
        'etag': '"etag-v1"',
        'summary': 'ENS Renewal',
        'description': 'Rotki description',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    event_v2 = {
        **event_v1,
        'etag': '"etag-v2"',
        'description': 'User added new Google notes',
    }

    # 1. Preview returns etag v1
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request({
                ('GET', _events_url('rotki_cal')): _calendar_response(
                    json_data={'items': [event_v1]},
                ),
            }),
        ),
    ):
        preview = google_calendar_api.sync_events(events)

    assert preview['unresolved_legacy_events'][0]['candidates'][0]['etag'] == '"etag-v1"'

    # 2. Confirming with stale etag v1 after Google moved to v2 skips PATCH and refreshes preview
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request({
                ('GET', _events_url('rotki_cal')): _calendar_response(
                    json_data={'items': [event_v2]},
                ),
            }),
        ) as stale_mock,
    ):
        stale_res = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(preview),
            },
        )

    assert stale_res['events_updated'] == 0
    assert stale_res['events_created'] == 0
    assert len(stale_res['errors']) == 1
    assert 'changed since preview' in stale_res['errors'][0]
    assert stale_res['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Rotki description',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'legacy_ev_1',
            'is_shared': False,
            'etag': '"etag-v2"',
            'summary': 'ENS Renewal',
            'description': 'User added new Google notes',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    assert [c for c in stale_mock.call_args_list if c.kwargs['method'] != 'GET'] == []
    stored_mid = google_calendar_api._load_external_credentials()
    assert stored_mid is not None
    assert 'tagged_events_only' not in stored_mid

    # 3. Re-confirming with refreshed etag v2 sends If-Match: "etag-v2" and succeeds
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request({
                ('GET', _events_url('rotki_cal')): _calendar_response(
                    json_data={'items': [event_v2]},
                ),
                ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev_1'): _calendar_response(
                    json_data={},
                ),
            }),
        ) as confirm_mock,
    ):
        confirmed = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(stale_res),
            },
        )

    assert confirmed['events_updated'] == 1
    assert 'unresolved_legacy_events' not in confirmed
    patch_calls = [c for c in confirm_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs['headers'] == {'If-Match': '"etag-v2"'}


def test_sync_events_legacy_adoption_refreshes_candidate_on_412_precondition_failed(
        google_calendar_api,
        database,
):
    """When PATCH with If-Match returns 412, sync refreshes the event for the user to review again."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [_calendar_entry(1, 'ENS Renewal', ts, description='Rotki description')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    event_v1 = {
        'id': 'legacy_ev_1',
        'etag': '"etag-v1"',
        'summary': 'ENS Renewal',
        'description': 'Rotki description',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    event_v2 = {
        **event_v1,
        'etag': '"etag-v2"',
        'description': 'Edited concurrently on Google',
    }

    routes_412 = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [event_v1]}),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev_1'): _calendar_response(
            status_code=412,
            text='Precondition Failed',
        ),
        ('GET', f'{_events_url("rotki_cal")}/legacy_ev_1'): _calendar_response(
            json_data=event_v2,
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes_412),
        ) as req_mock,
    ):
        preview = google_calendar_api.sync_events(events)
        result = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(preview),
            },
        )

    assert result['events_updated'] == 0
    assert result['events_created'] == 0
    assert len(result['errors']) == 1
    assert 'changed since preview' in result['errors'][0]
    assert result['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Rotki description',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'legacy_ev_1',
            'is_shared': False,
            'etag': '"etag-v2"',
            'summary': 'ENS Renewal',
            'description': 'Edited concurrently on Google',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    patch_calls = [c for c in req_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs['headers'] == {'If-Match': '"etag-v1"'}
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert 'tagged_events_only' not in stored


def test_sync_events_keeps_legacy_event_with_unrelated_extended_properties_pending(
        google_calendar_api,
        database,
):
    """Legacy events carrying unrelated extendedProperties stay pending and preserve them on link."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    events = [_calendar_entry(1, 'ENS Renewal', ts, description='Renew ENS domain')]
    expected_sync_id = _fallback_rotki_event_id(events[0], event_dt.isoformat())

    legacy_with_other_props = {
        'id': 'legacy_with_props',
        'etag': '"etag-props-1"',
        'summary': 'ENS Renewal',
        'description': 'Renew ENS domain',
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
            'shared': {'other_integration': 'abc123'},
            'private': {'other_private_key': 'keep_me'},
        },
    }

    # 1. Sync keeps the candidate pending instead of duplicating and setting tagged_events_only
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request({
                ('GET', _events_url('rotki_cal')): _calendar_response(
                    json_data={'items': [legacy_with_other_props]},
                ),
            }),
        ) as pending_mock,
    ):
        pending = google_calendar_api.sync_events(events)

    assert pending['events_created'] == 0
    assert pending['events_updated'] == 0
    assert pending['unresolved_legacy_events'] == [{
        'entry_name': 'ENS Renewal',
        'entry_revision': ANY,
        'entry_description': 'Renew ENS domain',
        'sync_id': expected_sync_id,
        'start': event_dt.isoformat(),
        'end': ANY,
        'candidates': [{
            'google_event_id': 'legacy_with_props',
            'is_shared': False,
            'etag': '"etag-props-1"',
            'summary': 'ENS Renewal',
            'description': 'Renew ENS domain',
            'start': event_dt.isoformat(),
            'end': ANY,
            'location': None,
        }],
    }]
    assert [c for c in pending_mock.call_args_list if c.kwargs['method'] != 'GET'] == []
    stored_before = google_calendar_api._load_external_credentials()
    assert stored_before is not None
    assert 'tagged_events_only' not in stored_before

    # 2. Confirming link sends PATCH with only rotki's private property key so Google merges it
    # and preserves both shared and unrelated private extended properties
    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request({
                ('GET', _events_url('rotki_cal')): _calendar_response(
                    json_data={'items': [legacy_with_other_props]},
                ),
                ('PATCH', f'{_events_url("rotki_cal")}/legacy_with_props'): _calendar_response(
                    json_data={},
                ),
            }),
        ) as link_mock,
    ):
        linked = google_calendar_api.sync_events(
            events,
            expected_calendar_id='rotki_cal',
            adopted_events={
                expected_sync_id: _legacy_selection(pending),
            },
        )

    assert linked['events_updated'] == 1
    assert linked['events_created'] == 0
    assert 'unresolved_legacy_events' not in linked
    patch_calls = [c for c in link_mock.call_args_list if c.kwargs['method'] == 'PATCH']
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs['headers'] == {'If-Match': '"etag-props-1"'}
    assert patch_calls[0].kwargs['json'] == {
        'extendedProperties': {
            'private': {ROTKI_EVENT_ID_PROPERTY: expected_sync_id},
        },
    }
    assert 'shared' not in patch_calls[0].kwargs['json']['extendedProperties']
    stored_after = google_calendar_api._load_external_credentials()
    assert stored_after is not None
    assert stored_after['tagged_events_only'] is True


@pytest.mark.parametrize('refresh_mode', ['503_error', 'linked_to_second_entry'])
def test_sync_events_stops_writes_after_legacy_link_412_conflict(
        google_calendar_api,
        database,
        refresh_mode,
):
    """After a 412 conflict on legacy linking, stop further writes so a sibling entry cannot duplicate."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    first_entry = _calendar_entry(1, 'ENS Renewal', ts, description='Wallet A')
    second_entry = _calendar_entry(2, 'ENS Renewal', ts, description='Wallet B')
    first_sync_id = _fallback_rotki_event_id(first_entry, event_dt.isoformat())
    second_sync_id = _fallback_rotki_event_id(second_entry, event_dt.isoformat())

    legacy_v1 = {
        'id': 'legacy_ev_shared',
        'etag': '"etag-v1"',
        'summary': 'ENS Renewal',
        'description': 'Wallet A',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    if refresh_mode == '503_error':
        refresh_response = _calendar_response(status_code=503, text='Service Unavailable')
    else:
        refresh_response = _calendar_response(json_data={
            **legacy_v1,
            'etag': '"etag-v2"',
            'extendedProperties': {
                'private': {ROTKI_EVENT_ID_PROPERTY: second_sync_id},
            },
        })

    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [legacy_v1]}),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev_shared'): _calendar_response(
            status_code=412,
            text='Precondition Failed',
        ),
        ('GET', f'{_events_url("rotki_cal")}/legacy_ev_shared'): refresh_response,
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as req_mock,
    ):
        preview = google_calendar_api.sync_events([first_entry, second_entry])
        result = google_calendar_api.sync_events(
            [first_entry, second_entry],
            expected_calendar_id='rotki_cal',
            adopted_events={
                first_sync_id: _legacy_selection(preview),
            },
        )

    assert result['events_processed'] == 1
    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert len(result['errors']) == 1
    assert 'changed since preview' in result['errors'][0]
    assert [c for c in req_mock.call_args_list if c.kwargs['method'] == 'POST'] == []
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert 'tagged_events_only' not in stored


@pytest.mark.parametrize(
    ('status_code', 'reason'),
    [(429, 'Too Many Requests'), (500, 'Server Error')],
)
def test_sync_events_stops_writes_after_legacy_link_failure(
        google_calendar_api,
        database,
        status_code,
        reason,
):
    """When a legacy link PATCH fails (e.g. 429), end the pass so a sibling entry cannot POST a duplicate."""  # noqa: E501
    _store_credentials(database, user_email='user@example.com', calendar_id='rotki_cal')
    mock_creds = _create_mock_credentials()
    ts = Timestamp(int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + DAY_IN_SECONDS)
    event_dt = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
    end_dt = event_dt + datetime.timedelta(hours=1)
    first_entry = _calendar_entry(1, 'ENS Renewal', ts, description='Wallet A')
    second_entry = _calendar_entry(2, 'ENS Renewal', ts, description='Wallet B')
    first_sync_id = _fallback_rotki_event_id(first_entry, event_dt.isoformat())
    second_sync_id = _fallback_rotki_event_id(second_entry, event_dt.isoformat())

    legacy_v1 = {
        'id': 'legacy_ev_shared',
        'etag': '"etag-v1"',
        'summary': 'ENS Renewal',
        'description': 'Wallet A',
        'start': {'dateTime': event_dt.isoformat().replace('+00:00', 'Z')},
        'end': {'dateTime': end_dt.isoformat().replace('+00:00', 'Z')},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 60},
                {'method': 'popup', 'minutes': 24 * 60},
            ],
        },
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [legacy_v1]}),
        ('PATCH', f'{_events_url("rotki_cal")}/legacy_ev_shared'): _calendar_response(
            status_code=status_code,
            text=reason,
        ),
    }

    with (
        patch('rotkehlchen.externalapis.google_calendar.Credentials', return_value=mock_creds),
        patch.object(
            google_calendar_api._session,
            'request',
            side_effect=_route_request(routes),
        ) as req_mock,
    ):
        preview = google_calendar_api.sync_events([first_entry, second_entry])
        result = google_calendar_api.sync_events(
            [first_entry, second_entry],
            expected_calendar_id='rotki_cal',
            adopted_events={
                first_sync_id: _legacy_selection(preview),
                second_sync_id: {
                    **_legacy_selection(preview, 1),
                    'google_event_id': 'legacy_ev_other',
                },
            },
        )

    assert result['events_processed'] == 1
    assert result['events_created'] == 0
    assert result['events_updated'] == 0
    assert len(result['errors']) == 1
    assert f'HTTP {status_code}' in result['errors'][0]
    assert reason not in result['errors'][0]
    assert [c for c in req_mock.call_args_list if c.kwargs['method'] == 'POST'] == []
    stored = google_calendar_api._load_external_credentials()
    assert stored is not None
    assert 'tagged_events_only' not in stored


def test_legacy_confirmation_requires_current_local_payload(google_calendar_api, database):
    """A local edit after preview must be reviewed before it can replace Google notes."""
    _store_credentials(database, calendar_id='rotki_cal')
    calendar = DBCalendar(database)
    ts = Timestamp(1800000000)
    entry = _calendar_entry(0, 'Renewal', ts, description='Original')
    identifier = calendar.create_calendar_entry(entry)
    url = _events_url('rotki_cal')
    routes = {
        ('GET', url): _calendar_response(json_data={'items': [{
            'id': 'legacy',
            'etag': '"v1"',
            'summary': entry.name,
            'start': {'dateTime': datetime.datetime.fromtimestamp(ts, datetime.UTC).isoformat()},
            'description': 'Google notes',
        }]}),
        ('PATCH', f'{url}/legacy'): _calendar_response(json_data={}),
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
        preview = google_calendar_api.sync_events()
        sync_id = preview['unresolved_legacy_events'][0]['sync_id']
        selection = _legacy_selection(preview)
        calendar.update_calendar_entry(entry._replace(identifier=identifier, description='Edited'))
        refreshed = google_calendar_api.sync_events(
            expected_calendar_id='rotki_cal',
            adopted_events={sync_id: selection},
        )
        assert 'changed since preview' in refreshed['errors'][0]
        assert refreshed['unresolved_legacy_events'][0]['entry_description'] == 'Edited'
        assert _legacy_selection(refreshed)['entry_revision'] != selection['entry_revision']
        assert all(call.kwargs['method'] == 'GET' for call in request_mock.call_args_list)

        confirmed = google_calendar_api.sync_events(
            expected_calendar_id='rotki_cal',
            adopted_events={sync_id: _legacy_selection(refreshed)},
        )
        assert confirmed['events_updated'] == 1
        assert request_mock.call_args.kwargs['json']['description'] == 'Edited'


@pytest.mark.parametrize('recurring', [
    {'recurrence': ['RRULE:FREQ=WEEKLY']},
    {'recurringEventId': 'series'},
])
def test_legacy_confirmation_excludes_recurring_events(google_calendar_api, database, recurring):
    """Revalidate eligibility even if the same Google ID is now part of a series."""
    _store_credentials(database, calendar_id='rotki_cal')
    entry = _calendar_entry(1, 'Renewal', Timestamp(1800000000))
    event = {
        'id': 'legacy',
        'etag': '"v1"',
        'summary': entry.name,
        'start': {
            'dateTime': datetime.datetime.fromtimestamp(entry.timestamp, datetime.UTC).isoformat(),
        },
    }
    with (
        patch(
            'rotkehlchen.externalapis.google_calendar.Credentials',
            return_value=_create_mock_credentials(),
        ),
        patch.object(google_calendar_api._session, 'request', side_effect=[
            _calendar_response(json_data={'items': [event]}),
            _calendar_response(json_data={'items': [{**event, **recurring}]}),
        ]) as request_mock,
    ):
        preview = google_calendar_api.sync_events([entry])
        result = google_calendar_api.sync_events(
            [entry],
            expected_calendar_id='rotki_cal',
            adopted_events={
                preview['unresolved_legacy_events'][0]['sync_id']: _legacy_selection(preview),
            },
        )
    assert 'no longer a valid match' in result['errors'][0]
    assert 'unresolved_legacy_events' not in result
    assert all(call.kwargs['method'] == 'GET' for call in request_mock.call_args_list)


@pytest.mark.parametrize('outcome', ['linked', 'alternative', 'conflict'])
def test_legacy_link_updates_earlier_shared_previews(google_calendar_api, database, outcome):
    _store_credentials(database, calendar_id='rotki_cal')
    ts = Timestamp(1800000000)
    entries = [_calendar_entry(i, 'Renewal', ts, description=f'Wallet {i}') for i in (1, 2)]
    event = {
        'id': 'shared',
        'etag': '"v1"',
        'summary': 'Renewal',
        'start': {'dateTime': datetime.datetime.fromtimestamp(ts, datetime.UTC).isoformat()},
    }
    items = [event]
    if outcome == 'alternative':
        items.append({**event, 'id': 'other'})
    url = _events_url('rotki_cal')
    routes = {
        ('GET', url): _calendar_response(json_data={'items': items}),
        ('PATCH', f'{url}/shared'): _calendar_response(
            status_code=412 if outcome == 'conflict' else 200,
        ),
        ('GET', f'{url}/shared'): _calendar_response(json_data={
            **event, 'etag': '"v2"', 'description': 'New notes',
        }),
    }
    with (
        patch(
            'rotkehlchen.externalapis.google_calendar.Credentials',
            return_value=_create_mock_credentials(),
        ),
        patch.object(google_calendar_api._session, 'request', side_effect=_route_request(routes)),
    ):
        preview = google_calendar_api.sync_events(entries)
        first, second = preview['unresolved_legacy_events']
        result = google_calendar_api.sync_events(
            entries,
            expected_calendar_id='rotki_cal',
            adopted_events={second['sync_id']: _legacy_selection(preview, 1)},
        )

    if outcome == 'conflict':
        assert 'changed since preview' in result['errors'][0]
        pending = result['unresolved_legacy_events']
        assert len(pending) == 2
        for match in pending:
            assert match['candidates'][0]['etag'] == '"v2"'
            assert match['candidates'][0]['description'] == 'New notes'
    elif outcome == 'alternative':
        assert result['unresolved_legacy_events'] == [{
            **first, 'candidates': first['candidates'][1:],
        }]
    else:
        assert result['events_updated'] == 1
        assert 'unresolved_legacy_events' not in result


def test_manual_calendar_preview_redacted_from_api_logs():
    rest = Mock(spec=RestAPI, integrations_service=Mock(spec=IntegrationsService))
    preview = {'unresolved_legacy_events': [{'entry_description': 'Private notes'}]}
    rest.integrations_service.sync_google_calendar.return_value = OkResult(preview)
    with Flask(__name__).app_context():
        response = RestAPI.sync_google_calendar(rest)
    assert response.json['result'] == preview
    assert response.headers['rotki-log-result'] == 'False'


def test_calendar_confirmation_schema_requires_entry_revision():
    selection = {'google_event_id': 'event', 'etag': '"v1"'}
    payload = {'calendar_id': 'cal', 'adopted_events': {'sync': selection}}
    schema = GoogleCalendarResource.post_schema()
    assert 'entry_revision' in schema.validate(payload)['adopted_events']['sync']['value']
    selection['entry_revision'] = 'revision'
    assert schema.load(payload)['adopted_events'] == payload['adopted_events']


@pytest.fixture(name='legacy_preview')
def fixture_legacy_preview(database, google_calendar_api):
    """Use a real DB-backed entry and a read-only listing until a test authorizes writes."""
    _store_credentials(database, calendar_id='rotki_cal')
    entry = _calendar_entry(0, 'Renewal', Timestamp(1800000000), description='Wallet notes')
    identifier = DBCalendar(database).create_calendar_entry(entry)
    event = {
        'id': 'original',
        'etag': '"v1"',
        'summary': entry.name,
        'start': {
            'dateTime': datetime.datetime.fromtimestamp(entry.timestamp, datetime.UTC).isoformat(),
        },
        'description': 'Google notes',
    }
    routes = {
        ('GET', _events_url('rotki_cal')): _calendar_response(json_data={'items': [event]}),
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
        yield entry._replace(identifier=identifier), event, routes, request_mock


@pytest.mark.parametrize('sharing', [
    {'attendees': [{'email': 'guest@example.org'}]},
    {'attendeesOmitted': True},
    {'visibility': 'public'},
    {'organizer': {'self': False}},
    {'organizer': {'email': 'guest@example.org'}},
])
def test_shared_candidate_blocks_link_but_allows_separate_event(
        google_calendar_api,
        legacy_preview,
        sharing,
):
    _, event, routes, requests_mock = legacy_preview
    preview = google_calendar_api.sync_events()
    match = preview['unresolved_legacy_events'][0]
    event.update(sharing)
    url = _events_url('rotki_cal')
    routes['PATCH', f'{url}/original'] = _calendar_response(json_data={})
    result = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        adopted_events={match['sync_id']: _legacy_selection(preview)},
    )
    assert all(call.kwargs['method'] == 'GET' for call in requests_mock.call_args_list)
    assert 'shared' in result['errors'][0]
    candidate = result['unresolved_legacy_events'][0]['candidates'][0]
    assert candidate['is_shared'] is True
    assert 'guest@example.org' not in str(result)
    assert 'attendees' not in candidate

    routes['POST', url] = _calendar_response(json_data={'id': 'separate'})
    created = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        dismissed_events={match['sync_id']: match['entry_revision']},
    )
    assert created['events_created'] == 1
    assert 'attendees' not in requests_mock.call_args.kwargs['json']


def test_shared_tagged_event_cannot_receive_new_notes(google_calendar_api, legacy_preview):
    _, event, routes, requests_mock = legacy_preview
    preview = google_calendar_api.sync_events()
    sync_id = preview['unresolved_legacy_events'][0]['sync_id']
    event['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}}
    event['attendees'] = [{'email': 'guest@example.org'}]
    routes['PATCH', f'{_events_url("rotki_cal")}/original'] = _calendar_response(json_data={})
    result = google_calendar_api.sync_events()
    assert all(call.kwargs['method'] == 'GET' for call in requests_mock.call_args_list)
    assert 'shared' in result['errors'][0]


@pytest.mark.parametrize('recurrence', [
    {'recurrence': ['RRULE:FREQ=WEEKLY']},
    {'recurringEventId': 'series'},
])
def test_recurring_tagged_event_cannot_receive_new_notes(
        google_calendar_api,
        legacy_preview,
        recurrence,
):
    _, event, routes, requests_mock = legacy_preview
    sync_id = google_calendar_api.sync_events()['unresolved_legacy_events'][0]['sync_id']
    event['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}}
    event.update(recurrence)
    routes['PATCH', f'{_events_url("rotki_cal")}/original'] = _calendar_response(json_data={})
    result = google_calendar_api.sync_events()

    assert all(call.kwargs['method'] == 'GET' for call in requests_mock.call_args_list)
    assert result['errors'] == ['Skipped recurring Google Calendar event "Renewal".']


def test_legacy_preview_shows_current_and_proposed_end(google_calendar_api, legacy_preview):
    entry, event, routes, requests_mock = legacy_preview
    start = datetime.datetime.fromtimestamp(entry.timestamp, datetime.UTC)
    event['end'] = {'dateTime': (start + datetime.timedelta(hours=3)).isoformat()}
    preview = google_calendar_api.sync_events()
    match, = preview['unresolved_legacy_events']

    assert match['end'] == (start + datetime.timedelta(hours=1)).isoformat()
    assert match['candidates'][0]['end'] == event['end']['dateTime']
    routes['PATCH', f'{_events_url("rotki_cal")}/original'] = _calendar_response(json_data={})
    result = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        adopted_events={match['sync_id']: _legacy_selection(preview)},
    )
    assert result['events_updated'] == 1
    assert requests_mock.call_args.kwargs['json']['end']['dateTime'] == match['end']


@pytest.mark.parametrize('kind', ['tentative', 'restored'])
def test_review_active_legacy_matches_before_inserting(google_calendar_api, legacy_preview, kind):
    _, event, routes, requests_mock = legacy_preview
    url = _events_url('rotki_cal')
    if kind == 'tentative':
        event.update(status='tentative', organizer={'self': True}, attendees=[])
    else:
        # A second upgrade of the same v53 backup assigned a new local UUID.
        event['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: 'a' * 32}}
    routes['POST', url] = _calendar_response(json_data={'id': 'duplicate'})
    preview = google_calendar_api.sync_events()
    assert preview['events_created'] == 0
    assert 'tagged_events_only' not in _stored_credentials(google_calendar_api.db)
    match = preview['unresolved_legacy_events'][0]
    assert match['candidates'][0]['google_event_id'] == 'original'
    routes['PATCH', f'{url}/original'] = _calendar_response(json_data={})
    linked = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        adopted_events={match['sync_id']: _legacy_selection(preview)},
    )
    assert linked['events_updated'] == 1
    patch_call = requests_mock.call_args.kwargs
    assert patch_call['headers'] == {'If-Match': '"v1"'}
    assert 'status' not in patch_call['json']
    properties = patch_call['json']['extendedProperties']['private']
    assert properties[ROTKI_EVENT_ID_PROPERTY] == match['sync_id']


def test_restore_never_offers_another_live_entry_as_a_match(
        google_calendar_api,
        legacy_preview,
        database,
):
    entry, event, routes, _ = legacy_preview
    sync_id = google_calendar_api.sync_events()['unresolved_legacy_events'][0]['sync_id']
    event['extendedProperties'] = {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}}
    DBCalendar(database).create_calendar_entry(entry._replace(identifier=0, description='Other'))
    url = _events_url('rotki_cal')
    routes['PATCH', f'{url}/original'] = _calendar_response(json_data={})
    routes['POST', url] = _calendar_response(json_data={'id': 'other'})
    result = google_calendar_api.sync_events()
    assert result['events_created'] == result['events_updated'] == 1
    assert 'unresolved_legacy_events' not in result


@pytest.mark.parametrize('deleted_at', ['listing', 'link', 'create'])
def test_deleted_calendar_rejects_preview_without_recovery(
        google_calendar_api,
        legacy_preview,
        deleted_at,
):
    _, _, routes, requests_mock = legacy_preview
    preview = google_calendar_api.sync_events()
    match = preview['unresolved_legacy_events'][0]
    url = _events_url('rotki_cal')
    missing = _calendar_response(status_code=404)
    routes['GET', _calendar_url('rotki_cal')] = missing
    routes['POST', f'{GOOGLE_CALENDAR_API_BASE}/calendars'] = _calendar_response(
        json_data={'id': 'replacement'},
    )
    routes['POST', _events_url('replacement')] = _calendar_response(json_data={'id': 'wrong'})
    if deleted_at == 'listing':
        routes['GET', url] = missing
    elif deleted_at == 'link':
        routes['PATCH', f'{url}/original'] = routes['GET', f'{url}/original'] = missing
    else:
        routes['POST', url] = missing

    with pytest.raises(InputError, match='changed since'):
        google_calendar_api.sync_events(
            expected_calendar_id='rotki_cal',
            adopted_events=(
                None if deleted_at == 'create' else {match['sync_id']: _legacy_selection(preview)}
            ),
            dismissed_events=(
                {match['sync_id']: match['entry_revision']} if deleted_at == 'create' else None
            ),
        )
    assert _stored_credentials(google_calendar_api.db)['calendar_id'] == 'rotki_cal'
    assert all(
        call.kwargs['url'].startswith(_calendar_url('rotki_cal'))
        for call in requests_mock.call_args_list
    )


def test_create_new_requires_reviewed_revision_and_only_writes_selection(
        google_calendar_api,
        database,
        legacy_preview,
):
    entry, _, routes, requests_mock = legacy_preview
    preview = google_calendar_api.sync_events()
    match = preview['unresolved_legacy_events'][0]
    calendar = DBCalendar(database)
    calendar.update_calendar_entry(entry._replace(description='Edited after preview'))
    calendar.create_calendar_entry(entry._replace(identifier=0, name='Unrelated'))
    routes['POST', _events_url('rotki_cal')] = _calendar_response(json_data={'id': 'new'})
    refreshed = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        dismissed_events={match['sync_id']: match['entry_revision']},
    )
    assert 'changed since preview' in refreshed['errors'][0]
    assert all(call.kwargs['method'] == 'GET' for call in requests_mock.call_args_list)
    current = refreshed['unresolved_legacy_events'][0]
    assert current['entry_description'] == 'Edited after preview'
    created = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        dismissed_events={current['sync_id']: current['entry_revision']},
    )
    assert created['events_created'] == 1
    assert requests_mock.call_args.kwargs['json']['description'] == current['entry_description']


def test_create_new_schema_rejects_unversioned_decisions():
    schema = GoogleCalendarResource.post_schema()
    assert schema.validate({'calendar_id': 'cal', 'dismissed_sync_ids': ['sync']})
    assert schema.validate({'calendar_id': 'cal', 'dismissed_events': ['sync']})
    payload = {'calendar_id': 'cal', 'dismissed_events': {'sync': 'revision'}}
    assert schema.load(payload)['dismissed_events'] == payload['dismissed_events']


def test_guest_added_during_link_refreshes_as_shared(google_calendar_api, legacy_preview):
    _, event, routes, requests_mock = legacy_preview
    preview = google_calendar_api.sync_events()
    match, = preview['unresolved_legacy_events']
    url = f'{_events_url("rotki_cal")}/original'
    routes['PATCH', url] = _calendar_response(status_code=412)
    routes['GET', url] = _calendar_response(json_data={
        **event, 'etag': '"v2"', 'attendees': [{'email': 'guest@example.org'}],
    })
    result = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        adopted_events={match['sync_id']: _legacy_selection(preview)},
    )
    assert requests_mock.call_args_list[-2].kwargs['headers'] == {'If-Match': '"v1"'}
    assert result['events_updated'] == 0
    assert result['unresolved_legacy_events'][0]['candidates'][0]['is_shared'] is True
    assert 'guest@example.org' not in str(result)


def test_create_new_rejects_missing_candidate(google_calendar_api, legacy_preview):
    _, _, routes, requests_mock = legacy_preview
    match, = google_calendar_api.sync_events()['unresolved_legacy_events']
    routes['GET', _events_url('rotki_cal')] = _calendar_response(json_data={'items': []})
    result = google_calendar_api.sync_events(
        expected_calendar_id='rotki_cal',
        dismissed_events={match['sync_id']: match['entry_revision']},
    )
    assert 'changed since' in result['errors'][0]
    assert all(call.kwargs['method'] == 'GET' for call in requests_mock.call_args_list)
