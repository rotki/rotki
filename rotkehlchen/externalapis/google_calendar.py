"""Google Calendar integration for syncing rotki calendar events using OAuth 2.0 desktop flow."""

import datetime
import json
import logging
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

import requests
import requests.auth
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from rotkehlchen.concurrency.cancellation import checkpoint
from rotkehlchen.db.calendar import CalendarFilterQuery, DBCalendar
from rotkehlchen.errors.api import AuthenticationError
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_credential_check
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.db.calendar import CalendarEntry
    from rotkehlchen.db.dbhandler import DBHandler

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Google Calendar API scope - need full calendar access to read calendar list and create calendars
GOOGLE_CALENDAR_SCOPES = ['https://www.googleapis.com/auth/calendar.app.created']
ROTKI_CALENDAR_NAME = 'Rotki Events'
GOOGLE_CALENDAR_API_BASE: Final = 'https://www.googleapis.com/calendar/v3'
MAX_CALENDAR_RECREATIONS: Final = 1
PROFILE_LOCK_POLL_INTERVAL: Final = 0.1
CALENDAR_404_CONFIRM_RETRIES: Final = 2
CALENDAR_404_RETRY_BASE_DELAY: Final = 0.5
ROTKI_EVENT_ID_PROPERTY: Final = 'rotki_event_id'
LEGACY_EVENTS_MIGRATED_KEY: Final = 'tagged_events_only'
GOOGLE_CALENDAR_EVENT_FIELDS: Final = (
    'id,etag,status,summary,description,start,end,reminders,extendedProperties,'
    'attendees,attendeesOmitted,organizer,visibility,recurrence,'
    'recurringEventId'
)
ROTKI_DEFAULT_REMINDER_OVERRIDES: Final = frozenset({
    ('popup', 24 * 60),
    ('popup', 60),
})
_NEW_CONNECTION_ID: Final = object()

type _ConnectionIdentity = tuple[str, str] | tuple[str, str, str | None]


class GoogleCalendarSyncInProgressError(Exception):
    """Raised when a non-blocking calendar sync finds another sync already running."""


class _BearerAuth(requests.auth.AuthBase):
    """Requests auth hook setting an OAuth2 Bearer header without .netrc overrides."""

    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers['Authorization'] = f'Bearer {self.token}'
        return r

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _BearerAuth) and self.token == other.token

    def __hash__(self) -> int:
        return hash(self.token)


class _ProfileLock:
    """Weak-referenceable reentrant lock wrapper for per-profile calendar coordination."""

    def __init__(self) -> None:
        self.lock = threading.RLock()

    @contextmanager
    def acquire_cancellable(
            self,
            poll_interval: float = PROFILE_LOCK_POLL_INTERVAL,
            *,
            blocking: bool = True,
    ) -> Generator[None]:
        """Acquire the profile lock while honoring cooperative task cancellation.

        When ``blocking`` is ``False``, raises ``GoogleCalendarSyncInProgressError``
        immediately if another sync already holds the lock.
        """
        if not blocking:
            checkpoint()
            if not self.lock.acquire(blocking=False):
                raise GoogleCalendarSyncInProgressError(
                    'Google Calendar sync is already in progress',
                )
        else:
            while True:
                checkpoint()
                if self.lock.acquire(timeout=poll_interval):
                    break
        try:
            checkpoint()
            yield
        finally:
            self.lock.release()


_PROFILE_LOCKS_GUARD: Final = threading.Lock()
_PROFILE_LOCKS: weakref.WeakValueDictionary[str | int, _ProfileLock] = (
    weakref.WeakValueDictionary()
)


def _get_profile_lock(database: DBHandler) -> _ProfileLock:
    profile_key: str | int = (
        str(user_data_dir)
        if (user_data_dir := getattr(database, 'user_data_dir', None)) is not None
        else id(database)
    )
    with _PROFILE_LOCKS_GUARD:
        profile_lock = _PROFILE_LOCKS.get(profile_key)
        if profile_lock is None:
            profile_lock = _ProfileLock()
            _PROFILE_LOCKS[profile_key] = profile_lock
        return profile_lock


def _connection_identity(cred_data: dict[str, Any]) -> _ConnectionIdentity:
    """Identify the completed OAuth connection for a stored credentials payload."""
    if isinstance(connection_id := cred_data.get('connection_id'), str) and connection_id:
        return ('connection', connection_id)
    return ('legacy', cred_data['refresh_token'], cred_data.get('user_email'))


def _normalize_start_datetime(value: str) -> str:
    """Normalize an RFC 3339 / ISO 8601 datetime string to canonical UTC ISO format."""
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(datetime.UTC)
    return parsed.isoformat()


def _event_data(entry: CalendarEntry, sync_id: str) -> dict[str, Any]:
    """Build the same managed fields for matching and writing a calendar entry."""
    timestamp = entry.timestamp / 1000 if entry.timestamp > 1e10 else entry.timestamp
    start = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    details = []
    if entry.counterparty:
        details.append(f'Counterparty: {entry.counterparty}')
    if entry.blockchain:
        details.append(f'Blockchain: {entry.blockchain.value}')
    if entry.address:
        details.append(f'Address: {entry.address}')

    description = entry.description or ''
    if details:
        description += '\n\n' + '\n'.join(details)
    return {
        'summary': entry.name,
        'description': description.strip(),
        'start': {'dateTime': start.isoformat(), 'timeZone': 'UTC'},
        'end': {'dateTime': (start + datetime.timedelta(hours=1)).isoformat(), 'timeZone': 'UTC'},
        'extendedProperties': {'private': {ROTKI_EVENT_ID_PROPERTY: sync_id}},
        'reminders': {
            'useDefault': False,
            'overrides': [
                {'method': 'popup', 'minutes': 24 * 60},
                {'method': 'popup', 'minutes': 60},
            ],
        },
    }


def _has_rotki_reminders(event: dict[str, Any]) -> bool:
    """Return True if a Google Calendar event carries rotki's exact reminder overrides."""
    reminders = event.get('reminders')
    if not isinstance(reminders, dict) or reminders.get('useDefault') is not False:
        return False
    overrides = reminders.get('overrides')
    if not isinstance(overrides, list) or len(overrides) != len(ROTKI_DEFAULT_REMINDER_OVERRIDES):
        return False
    parsed: set[tuple[str, int]] = set()
    for override in overrides:
        if not isinstance(override, dict):
            return False
        method = override.get('method')
        minutes = override.get('minutes')
        if (
            not isinstance(method, str)
            or not isinstance(minutes, int)
            or isinstance(minutes, bool)
        ):
            return False
        parsed.add((method, minutes))
    return frozenset(parsed) == ROTKI_DEFAULT_REMINDER_OVERRIDES


def _event_matches_managed_fields(event: dict[str, Any], event_data: dict[str, Any]) -> bool:
    """Return True if a Google Calendar event already matches every field rotki manages."""
    if event.get('summary') != event_data['summary']:
        return False
    if (event.get('description') or '').strip() != event_data['description']:
        return False
    start_info = event.get('start')
    end_info = event.get('end')
    if not isinstance(start_info, dict) or not isinstance(end_info, dict):
        return False
    start_dt = start_info.get('dateTime')
    end_dt = end_info.get('dateTime')
    if not isinstance(start_dt, str) or not isinstance(end_dt, str):
        return False
    if _normalize_start_datetime(start_dt) != event_data['start']['dateTime']:
        return False
    if _normalize_start_datetime(end_dt) != event_data['end']['dateTime']:
        return False
    return _has_rotki_reminders(event)


def _is_shared_event(event: dict[str, Any]) -> bool:
    """Never write private notes to an invitation, public event or incomplete guest list."""
    organizer = event.get('organizer')
    return (
        event.get('attendees', []) != []
        or event.get('attendeesOmitted', False) is not False
        or event.get('visibility', 'default') not in ('default', 'private', 'confidential')
        or (
            organizer is not None and
            (not isinstance(organizer, dict) or organizer.get('self') is not True)
        )
    )


def _validate_calendar_event(event: Any, field: str) -> dict[str, Any]:
    """Report the offending field without including the event or its neighbours."""
    if not isinstance(event, dict):
        raise RemoteError(f'Google returned invalid {field}', cause=FailureCause.BAD_DATA)
    if not isinstance(event.get('id'), str) or not event['id']:
        raise RemoteError(f'Google returned invalid {field}.id', cause=FailureCause.BAD_DATA)
    for name in ('summary', 'description'):
        if not isinstance(event.get(name, ''), str):
            raise RemoteError(
                f'Google returned invalid {field}.{name}', cause=FailureCause.BAD_DATA,
            )
    for name in ('start', 'end'):
        if not isinstance(time_info := event.get(name, {}), dict) or any(
            key in time_info and not isinstance(time_info[key], str)
            for key in ('dateTime', 'date')
        ):
            raise RemoteError(
                f'Google returned invalid {field}.{name}', cause=FailureCause.BAD_DATA,
            )
    return event


def _event_sync_id(event: dict[str, Any]) -> str | None:
    properties = event.get('extendedProperties', {})
    private = properties.get('private', {}) if isinstance(properties, dict) else None
    if not isinstance(private, dict):
        raise RemoteError(
            'Google returned invalid calendar event extendedProperties.private',
            cause=FailureCause.BAD_DATA,
        )
    sync_id = private.get(ROTKI_EVENT_ID_PROPERTY)
    if sync_id is not None and (not isinstance(sync_id, str) or not sync_id):
        raise RemoteError(
            'Google returned an invalid calendar event sync ID',
            cause=FailureCause.BAD_DATA,
        )
    return sync_id


def _legacy_event_key(event: dict[str, Any]) -> tuple[str, str] | None:
    """Only migrate private, active, standalone timed events."""
    if _is_shared_event(event) or 'recurrence' in event or 'recurringEventId' in event:
        return None
    if event.get('status') not in (None, 'confirmed', 'tentative'):
        return None
    summary = event.get('summary')
    start_info = event.get('start')
    if not isinstance(summary, str) or not isinstance(start_info, dict):
        return None
    start_dt = start_info.get('dateTime')
    if not isinstance(start_dt, str):
        return None
    return (summary, _normalize_start_datetime(start_dt))


def _match_legacy_events(
        payloads: dict[str, dict[str, Any]],
        existing_events: dict[str, dict[str, Any]],
        candidates: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Reserve exact matches before pairing any remaining one-to-one matches.

    Within a title and start time, only the description (including wallet details)
    varies among local payloads. Index by it to avoid scanning every pair.
    """
    by_key: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for event in candidates:
        if (key := _legacy_event_key(event)) is not None:
            by_key.setdefault(key, {})[event['id']] = event

    local: dict[tuple[str, str], set[str]] = {}
    for sync_id, payload in payloads.items():
        key = (payload['summary'], payload['start']['dateTime'])
        if key in by_key:
            local.setdefault(key, set()).add(sync_id)

    matches = {}
    for key, local_ids in local.items():
        group = by_key[key]
        if len(local_ids) == len(group) == 1:
            if (sync_id := local_ids.pop()) not in existing_events:
                matches[sync_id] = next(iter(group.values()))
            continue

        # A previous attempt may have linked one copy before another wallet's write failed.
        # Its exact copies must still be reserved, even though the link needs no retry.
        remaining = {sync_id for sync_id in local_ids if sync_id not in existing_events}
        if not remaining:
            continue

        by_description: dict[str, list[str]] = {}
        for sync_id in local_ids:
            by_description.setdefault(payloads[sync_id]['description'], []).append(sync_id)

        exact: dict[str, list[str]] = {}
        for event_id, candidate in group.items():
            description = candidate.get('description', '').strip()
            if (ids := by_description.get(description)) and _event_matches_managed_fields(
                candidate, payloads[ids[0]],
            ):
                exact.setdefault(description, []).append(event_id)

        for description, event_ids in exact.items():
            if len(pending := remaining.intersection(by_description[description])) == 1:
                sync_id = pending.pop()
                matches[sync_id] = group[min(event_ids)]
                remaining.remove(sync_id)
            # Keep all exact copies out of the fallback, even when their owners are linked.
            for event_id in event_ids:
                del group[event_id]

        if len(remaining) == len(group) == 1:
            matches[remaining.pop()] = next(iter(group.values()))

    return matches


def _sleep_cancellable(delay: float) -> None:
    """Sleep for ``delay`` seconds while honoring cooperative task cancellation."""
    checkpoint()
    if delay <= 0:
        return
    deadline = time.monotonic() + delay
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(remaining, PROFILE_LOCK_POLL_INTERVAL))
        checkpoint()


class GoogleCalendarAPI:
    """Interface for Google Calendar API operations using OAuth 2.0 desktop flow."""

    def __init__(self, database: DBHandler) -> None:
        self.db = database
        self._session = requests.Session()
        self._profile_lock = _get_profile_lock(database)
        self._credentials: Credentials | None = None
        self._auth_code: str | None = None
        self._auth_error: str | None = None
        self._auth_complete = threading.Event()

    def _credentials_from_data(self, creds_data: dict[str, Any]) -> Credentials | None:
        """Build or reuse OAuth2 credentials from an already-loaded DB snapshot."""
        try:
            token = creds_data['token']
            refresh_token = creds_data['refresh_token']
            if (
                self._credentials is not None
                and self._credentials.valid
                and self._credentials.token == token
                and self._credentials.refresh_token == refresh_token
            ):
                return self._credentials

            log.info('Loading OAuth credentials')
            self._credentials = Credentials(  # type: ignore[no-untyped-call]
                token=token,
                refresh_token=refresh_token,
                scopes=GOOGLE_CALENDAR_SCOPES,
            )

            # Refresh if expired
            if (
                self._credentials and self._credentials.expired and
                self._credentials.refresh_token
            ):
                expected_connection = _connection_identity(creds_data)
                log.debug('Refreshing expired Google Calendar credentials')
                self._credentials.refresh(Request())  # type: ignore[no-untyped-call]
                checkpoint()
                if not self._save_refreshed_tokens_for_connection(
                    expected_connection=expected_connection,
                    access_token=self._credentials.token or '',
                    refresh_token=self._credentials.refresh_token,
                ):
                    self._credentials = None
                    return None

        except KeyError as e:
            log.error('Failed to parse stored credentials: %s', e)
            return None
        except RefreshError as e:
            log.error('Failed to refresh expired credentials: %s', e)
            return None
        else:
            return self._credentials

    def _get_credentials(self) -> Credentials | None:
        """Get stored OAuth2 credentials."""
        try:
            creds_data = self._load_external_credentials()
        except json.JSONDecodeError as e:
            log.error('Failed to parse stored credentials: %s', e)
            return None

        if creds_data is None:
            self._credentials = None
            return None

        return self._credentials_from_data(creds_data)

    def is_authenticated(self) -> bool:
        """Check if user has valid Google Calendar credentials."""
        credentials = self._get_credentials()
        if credentials is None:
            return False

        # Check if credentials are valid and have the correct scope
        if not credentials.valid:
            return False

        # Verify we have the correct scope
        if (scopes := credentials.scopes) is None or GOOGLE_CALENDAR_SCOPES[0] not in scopes:
            log.debug('Google Calendar credentials have wrong scope, need to re-authorize')
            return False

        return True

    def get_connected_user_email(self) -> str | None:
        """Get the email of the connected Google account."""
        try:
            creds_data = self._load_external_credentials()
            # Try to get email from stored credentials first
            if creds_data is not None and 'user_email' in creds_data:
                return creds_data['user_email']

            # If no email in stored credentials, try to get it from Google API
            credentials = self._get_credentials()
            if credentials and credentials.valid:
                headers = {'Authorization': f'Bearer {credentials.token}'}
                response = requests.get(
                    'https://www.googleapis.com/oauth2/v2/userinfo',
                    headers=headers,
                    timeout=30,
                )

                if response.status_code == 200:
                    user_info = response.json()
                    return user_info.get('email')
                else:
                    return None
            else:
                return None
        except (json.JSONDecodeError, KeyError) as e:
            msg = str(e)
            if isinstance(e, KeyError):
                msg = f'Missing key {e}'
            log.error(f'Failed to parse stored credentials: {msg}')
            return None
        except (requests.RequestException, requests.Timeout) as e:
            log.error(f'Failed to connect to Google API: {e}')
            return None
        except RefreshError as e:
            log.error(f'Failed to refresh credentials: {e}')
            return None

    def disconnect(self) -> dict[str, Any]:
        """Disconnect Google Calendar by removing stored credentials."""
        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'DELETE FROM key_value_cache WHERE name = ?',
                ('google_calendar_credentials',),
            )

        self._credentials = None
        self._flow = None

        log.info('Google Calendar disconnected')
        return {'success': True}

    def _calendar_request(
            self,
            method: str,
            path: str,
            params: dict[str, Any] | None = None,
            json_body: dict[str, Any] | None = None,
            expected_connection: _ConnectionIdentity | None = None,
            etag: str | None = None,
    ) -> requests.Response:
        """Send an authenticated request to the Google Calendar v3 REST API.

        `path` is relative to GOOGLE_CALENDAR_API_BASE with all path segments already
        quoted. The response is returned as-is, including error statuses, so callers
        can branch on them. Redirects are disabled for write methods so event payloads
        are never forwarded to another host.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated or the connected
          account changed
        - RemoteError if the request could not reach Google
        - TaskCancelledError if the current task was cancelled
        """
        checkpoint()
        try:
            creds_data = self._load_external_credentials()
        except json.JSONDecodeError as e:
            log.error('Failed to parse stored credentials: %s', e)
            raise AuthenticationError('Google Calendar not authenticated') from e

        if creds_data is None:
            self._credentials = None
            if expected_connection is not None:
                raise AuthenticationError('Google Calendar account changed during sync')
            raise AuthenticationError('Google Calendar not authenticated')

        if expected_connection is not None:
            try:
                current_connection = _connection_identity(creds_data)
            except KeyError as e:
                log.error('Failed to parse stored credentials: %s', e)
                raise AuthenticationError('Google Calendar not authenticated') from e
            if current_connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

        credentials = self._credentials_from_data(creds_data)
        if credentials is None or not credentials.valid or not credentials.token:
            raise AuthenticationError('Google Calendar not authenticated')

        checkpoint()
        try:
            response = self._session.request(
                method=method,
                url=f'{GOOGLE_CALENDAR_API_BASE}{path}',
                auth=_BearerAuth(credentials.token),
                params=params,
                json=json_body,
                allow_redirects=method == 'GET',
                timeout=30,
                headers={'If-Match': etag} if etag is not None else None,
            )
        except requests.RequestException as e:
            raise RemoteError(
                f'Failed to connect to Google Calendar API: {e}',
                cause=FailureCause.NETWORK,
            ) from e
        checkpoint()
        return response

    @staticmethod
    def _is_success(response: requests.Response) -> bool:
        """Return True only for 2xx responses (unlike Response.ok, which accepts 3xx)."""
        return 200 <= response.status_code < 300

    @staticmethod
    def _raise_for_auth_error(response: requests.Response, context: str) -> None:
        """Raise RemoteError with FailureCause.AUTH on 401 or insufficient-scope 403."""
        if response.status_code == 401:
            raise RemoteError(
                f'Google Calendar authentication failed while {context}: '
                f'HTTP {response.status_code}',
                cause=FailureCause.AUTH,
            )
        if (
            response.status_code == 403 and
            'insufficient authentication scopes' in response.text.lower()
        ):
            raise RemoteError(
                'Insufficient permissions for Google Calendar. Please disconnect and '
                'reconnect to grant the necessary permissions.',
                cause=FailureCause.AUTH,
            )

    def _save_refreshed_tokens_for_connection(
            self,
            expected_connection: _ConnectionIdentity,
            access_token: str,
            refresh_token: str,
    ) -> bool:
        """Atomically persist refreshed tokens only if the stored connection still matches."""
        checkpoint()
        with self.db.conn.write_ctx() as write_cursor:
            row = write_cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?',
                ('google_calendar_credentials',),
            ).fetchone()
            if row is None:
                return False

            try:
                cred_data = json.loads(row[0])
                current_connection = _connection_identity(cred_data)
            except (json.JSONDecodeError, KeyError):
                return False

            if current_connection != expected_connection:
                return False

            cred_data['token'] = access_token
            cred_data['refresh_token'] = refresh_token
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                ('google_calendar_credentials', json.dumps(cred_data)),
            )
            return True

    def _save_calendar_id_for_connection(
            self,
            expected_connection: _ConnectionIdentity,
            calendar_id: str | None,
            expected_calendar_id: str | None = None,
    ) -> bool:
        """Save a new or fully migrated calendar, or clear a deleted calendar.

        Only update the stored calendar ID if the connection still matches.

        When `expected_calendar_id` is provided, the update only runs if the stored
        `calendar_id` still equals `expected_calendar_id`.

        May raise:
        - AuthenticationError if credentials were removed or switched to another account
        - TaskCancelledError if the current task was cancelled
        """
        checkpoint()
        with self.db.conn.write_ctx() as write_cursor:
            row = write_cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?',
                ('google_calendar_credentials',),
            ).fetchone()
            if row is None:
                raise AuthenticationError('Google Calendar account changed during sync')

            try:
                cred_data = json.loads(row[0])
                current_connection = _connection_identity(cred_data)
            except (json.JSONDecodeError, KeyError) as e:
                raise AuthenticationError('Google Calendar credentials are invalid') from e

            if current_connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

            if (
                expected_calendar_id is not None
                and cred_data.get('calendar_id') != expected_calendar_id
            ):
                return False

            if calendar_id is not None:
                cred_data['calendar_id'] = calendar_id
                cred_data[LEGACY_EVENTS_MIGRATED_KEY] = True
            else:
                cred_data.pop('calendar_id', None)
                cred_data.pop(LEGACY_EVENTS_MIGRATED_KEY, None)

            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                ('google_calendar_credentials', json.dumps(cred_data)),
            )
            return True

    def _create_calendar(self, expected_connection: _ConnectionIdentity) -> str:
        """Create a new Rotki calendar in Google Calendar and return its ID."""
        calendar_body = {
            'summary': ROTKI_CALENDAR_NAME,
            'description': (
                'Automated calendar for rotki events like ENS expirations, CRV locks, '
                'and airdrops'
            ),
            'timeZone': 'UTC',
        }
        response = self._calendar_request(
            'POST',
            '/calendars',
            json_body=calendar_body,
            expected_connection=expected_connection,
        )
        self._raise_for_auth_error(response, 'creating calendar')
        if not self._is_success(response):
            raise RemoteError(
                f'Failed to get or create Rotki calendar: HTTP {response.status_code}',
                cause=FailureCause.REMOTE_REJECTED,
            )

        calendar_data = self._decoded_body(response, 'created calendar')
        calendar_id = calendar_data.get('id')
        if not isinstance(calendar_id, str) or not calendar_id:
            raise RemoteError(
                'Google returned created calendar without a valid ID',
                cause=FailureCause.BAD_DATA,
            )
        log.info('Created new Rotki calendar with ID: %s', calendar_id)
        return calendar_id

    def _load_connection_identity(self) -> _ConnectionIdentity:
        """Load the currently connected Google account identity from DB.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated or credentials are invalid
        """
        try:
            cred_data = self._load_external_credentials()
        except json.JSONDecodeError as e:
            log.error('Failed to parse stored credentials: %s', e)
            raise AuthenticationError('Google Calendar not authenticated') from e

        if cred_data is None:
            self._credentials = None
            raise AuthenticationError('Google Calendar not authenticated')

        try:
            return _connection_identity(cred_data)
        except KeyError as e:
            log.error('Failed to parse stored credentials: %s', e)
            raise AuthenticationError('Google Calendar not authenticated') from e

    def _get_or_create_calendar_with_connection(
            self,
            expected_connection: _ConnectionIdentity | None = None,
    ) -> tuple[str, _ConnectionIdentity, bool]:
        """Get or create the Rotki calendar and return ``(calendar_id, connection_id, allow_legacy_adoption)``.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated or account changed
        - RemoteError if insufficient permissions or API errors occur
        - TaskCancelledError if the current task was cancelled
        """  # noqa: E501
        if expected_connection is None:
            expected_connection = self._load_connection_identity()

        with self._profile_lock.acquire_cancellable():
            try:
                cred_data = self._load_external_credentials()
            except json.JSONDecodeError as e:
                log.error('Failed to parse stored credentials: %s', e)
                raise AuthenticationError('Google Calendar not authenticated') from e

            if cred_data is None:
                self._credentials = None
                raise AuthenticationError('Google Calendar account changed during sync')

            try:
                connection = _connection_identity(cred_data)
            except KeyError as e:
                log.error('Failed to parse stored credentials: %s', e)
                raise AuthenticationError('Google Calendar not authenticated') from e

            if connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

            credentials = self._credentials_from_data(cred_data)
            if credentials is None or not credentials.valid or not credentials.token:
                raise AuthenticationError('Google Calendar not authenticated')

            if (existing_id := cred_data.get('calendar_id')) is not None:
                allow_legacy_adoption = cred_data.get(LEGACY_EVENTS_MIGRATED_KEY) is not True
                return existing_id, connection, allow_legacy_adoption

            calendar_id = self._create_calendar(connection)
            self._save_calendar_id_for_connection(
                expected_connection=connection,
                calendar_id=calendar_id,
            )
            return calendar_id, connection, False

    def _get_or_create_calendar(self) -> str:
        """Get or create the Rotki calendar and return its ID.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated
        - RemoteError if insufficient permissions or API errors occur
        """
        return self._get_or_create_calendar_with_connection()[0]

    def _recover_deleted_calendar(
            self,
            failed_calendar_id: str,
            expected_connection: _ConnectionIdentity,
    ) -> tuple[str, bool]:
        """Recover from a 404 on `failed_calendar_id` for `expected_connection`.

        Serialized per profile: aborts if the account changed or disconnected, adopts
        the replacement ID if another sync already recovered, and otherwise clears the
        stale ID, creates a new calendar, and saves it only for the matching account.

        Returns ``(calendar_id, created)`` where ``created`` is ``True`` only when a
        brand-new empty calendar was created by this call (and ``False`` when an
        existing replacement calendar was adopted).
        """
        with self._profile_lock.acquire_cancellable():
            try:
                cred_data = self._load_external_credentials()
            except json.JSONDecodeError as e:
                raise AuthenticationError('Google Calendar credentials are invalid') from e

            if cred_data is None:
                raise AuthenticationError('Google Calendar account changed during sync')
            try:
                current_connection = _connection_identity(cred_data)
            except KeyError as e:
                raise AuthenticationError('Google Calendar credentials are invalid') from e
            if current_connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

            stored_calendar_id = cred_data.get('calendar_id')
            if stored_calendar_id is not None and stored_calendar_id != failed_calendar_id:
                log.info(
                    'Calendar %s already replaced with %s by another sync',
                    failed_calendar_id,
                    stored_calendar_id,
                )
                return stored_calendar_id, False

            if stored_calendar_id == failed_calendar_id:
                self._save_calendar_id_for_connection(
                    expected_connection=expected_connection,
                    calendar_id=None,
                    expected_calendar_id=failed_calendar_id,
                )

            new_calendar_id = self._create_calendar(expected_connection)
            self._save_calendar_id_for_connection(
                expected_connection=expected_connection,
                calendar_id=new_calendar_id,
            )
            return new_calendar_id, True

    def _confirm_calendar_deleted(
            self,
            calendar_id: str,
            expected_connection: _ConnectionIdentity,
    ) -> bool:
        """Confirm that ``calendar_id`` is genuinely deleted via bounded-backoff GET retries.

        Returns ``True`` only when every confirmation read returns 404, and ``False``
        if the calendar responds with 2xx (indicating the earlier 404 was transient).
        """
        calendar_path = f'/calendars/{quote(calendar_id, safe="")}'
        for attempt in range(CALENDAR_404_CONFIRM_RETRIES):
            try:
                current_connection = self._load_connection_identity()
            except AuthenticationError as e:
                raise AuthenticationError('Google Calendar account changed during sync') from e
            if current_connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

            _sleep_cancellable(CALENDAR_404_RETRY_BASE_DELAY * (2 ** attempt))
            response = self._calendar_request(
                'GET',
                calendar_path,
                params={'fields': 'id'},
                expected_connection=expected_connection,
            )
            self._raise_for_auth_error(response, 'confirming calendar existence')
            if self._is_success(response):
                log.info(
                    'Calendar %s still exists on confirmation retry %s; keeping saved ID',
                    calendar_id,
                    attempt + 1,
                )
                return False
            if response.status_code != 404:
                raise RemoteError(
                    f'Failed to confirm Google Calendar {calendar_id} existence: '
                    f'HTTP {response.status_code}',
                    cause=FailureCause.REMOTE_REJECTED,
                )
        return True

    def _confirm_event_deleted(
            self,
            calendar_id: str,
            event_id: str,
            expected_connection: _ConnectionIdentity,
    ) -> bool:
        """Confirm that ``event_id`` is genuinely missing via bounded-backoff GET retries.

        Returns ``True`` only when every confirmation read reports 404/410 or a
        cancelled event, and ``False`` if the event still exists (transient 404).
        """
        event_path = (
            f'/calendars/{quote(calendar_id, safe="")}/events/{quote(event_id, safe="")}'
        )
        for attempt in range(CALENDAR_404_CONFIRM_RETRIES):
            try:
                current_connection = self._load_connection_identity()
            except AuthenticationError as e:
                raise AuthenticationError('Google Calendar account changed during sync') from e
            if current_connection != expected_connection:
                raise AuthenticationError('Google Calendar account changed during sync')

            _sleep_cancellable(CALENDAR_404_RETRY_BASE_DELAY * (2 ** attempt))
            response = self._calendar_request(
                'GET',
                event_path,
                params={'fields': 'id,status'},
                expected_connection=expected_connection,
            )
            self._raise_for_auth_error(response, 'confirming calendar event existence')
            if self._is_success(response):
                event_data = self._decoded_body(response, 'calendar event')
                if event_data.get('status') != 'cancelled':
                    log.info(
                        'Event %s on calendar %s still exists on confirmation retry %s',
                        event_id,
                        calendar_id,
                        attempt + 1,
                    )
                    return False
                continue
            if response.status_code not in {404, 410}:
                raise RemoteError(
                    f'Failed to confirm Google Calendar event {event_id} existence: '
                    f'HTTP {response.status_code}',
                    cause=FailureCause.REMOTE_REJECTED,
                )
        return True

    def _list_existing_events(
            self,
            calendar_id: str,
            expected_connection: _ConnectionIdentity,
            local_ids: set[str] | None,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None:
        """Split owned events from legacy candidates, including orphaned tags after restore."""
        # API resource for calendar event
        # https://developers.google.com/workspace/calendar/api/v3/reference/events#resource
        existing_events: dict[str, dict[str, Any]] = {}
        legacy_events: list[dict[str, Any]] = []
        page_token = None
        while True:
            params: dict[str, Any] = {
                'maxResults': 2500,  # Max allowed by Google
                'fields': f'items({GOOGLE_CALENDAR_EVENT_FIELDS}),nextPageToken',
            }
            if page_token is not None:
                params['pageToken'] = page_token

            response = self._calendar_request(
                'GET',
                f'/calendars/{quote(calendar_id, safe="")}/events',
                params=params,
                expected_connection=expected_connection,
            )
            self._raise_for_auth_error(response, 'listing calendar events')
            if response.status_code == 404:
                return None
            if not self._is_success(response):
                raise RemoteError(
                    'Failed to list existing calendar events: '
                    f'HTTP {response.status_code}',
                    cause=FailureCause.REMOTE_REJECTED,
                )

            events_result = self._decoded_body(response, 'calendar events')
            if 'items' in events_result:
                raw_items = events_result['items']
                if not isinstance(raw_items, list):
                    raise RemoteError(
                        'Google returned invalid calendar events field items (expected a list)',
                        cause=FailureCause.BAD_DATA,
                    )
            else:
                raw_items = []

            for position, item in enumerate(raw_items):
                event = _validate_calendar_event(item, f'calendar events items[{position}]')
                rotki_id = _event_sync_id(event)
                if rotki_id is not None and (local_ids is None or rotki_id in local_ids):
                    existing_events[rotki_id] = event
                elif local_ids is not None:
                    legacy_events.append(event)

            page_token = events_result.get('nextPageToken')
            if page_token is not None and not isinstance(page_token, str):
                raise RemoteError(
                    'Google returned invalid calendar events nextPageToken',
                    cause=FailureCause.BAD_DATA,
                )
            if not page_token:
                return existing_events, legacy_events

    def sync_events(self, *, wait_for_lock: bool = True) -> dict[str, Any]:
        """Sync a fresh snapshot of all rotki calendar entries under the profile lock."""
        checkpoint()
        intended_connection = self._load_connection_identity()

        with self._profile_lock.acquire_cancellable(blocking=wait_for_lock):
            resolved_entries = DBCalendar(self.db).query_calendar_entries_with_sync_ids(
                CalendarFilterQuery.make(),
            )
            if len(resolved_entries) == 0:
                log.info('No current calendar events remain in rotki to sync')
                return {
                    'success': True,
                    'calendar_id': '',
                    'events_processed': 0,
                    'events_created': 0,
                    'events_updated': 0,
                    'message': 'No calendar events found to sync',
                }

            calendar_id, sync_connection, allow_legacy_adoption = (
                self._get_or_create_calendar_with_connection(expected_connection=intended_connection)
            )
            payloads = {}
            payload_errors = []
            for entry, sync_id in resolved_entries:
                try:
                    payloads[sync_id] = _event_data(entry, sync_id)
                except (ValueError, OSError, OverflowError) as e:
                    payload_errors.append(
                        f'Failed to convert timestamp for event "{entry.name}": {e}',
                    )

            # A restored v53 backup gets fresh IDs. Only unowned tags can be reassigned.
            local_ids = (
                {sync_id for _, sync_id in resolved_entries} if allow_legacy_adoption else None
            )
            recreations = 0
            existing_events: dict[str, dict[str, Any]] | None = None
            legacy_events: list[dict[str, Any]] = []

            # Sync each rotki event; restart from the first entry if the calendar is replaced
            while True:
                if existing_events is None:
                    listed = self._list_existing_events(calendar_id, sync_connection, local_ids)
                    if listed is None:
                        if not self._confirm_calendar_deleted(calendar_id, sync_connection):
                            listed = self._list_existing_events(
                                calendar_id,
                                sync_connection,
                                local_ids,
                            )
                            if listed is None:
                                raise RemoteError(
                                    f'Failed to list existing calendar events for {calendar_id}: '
                                    '404 Not Found',
                                    cause=FailureCause.REMOTE_REJECTED,
                                )
                        else:
                            if recreations >= MAX_CALENDAR_RECREATIONS:
                                raise RemoteError(
                                    f'Calendar {calendar_id} was repeatedly not found '
                                    'during event sync',
                                    cause=FailureCause.REMOTE_REJECTED,
                                )
                            log.warning(
                                'Calendar %s not found, creating new calendar',
                                calendar_id,
                            )
                            calendar_id, created = self._recover_deleted_calendar(
                                calendar_id,
                                sync_connection,
                            )
                            recreations += 1
                            existing_events = {} if created else None
                            legacy_events = []
                            local_ids = None
                            continue
                    existing_events, legacy_events = listed

                matches = (
                    _match_legacy_events(payloads, existing_events, legacy_events)
                    if legacy_events else {}
                )
                events_created = 0
                events_updated = 0
                errors = payload_errors.copy()
                restarted = False
                events_path = f'/calendars/{quote(calendar_id, safe="")}/events'
                for sync_id, event_data in payloads.items():
                    name = event_data['summary']
                    method, path, etag = 'POST', events_path, None
                    body = event_data
                    existing_event = existing_events.get(sync_id)
                    if existing_event is None:
                        existing_event = matches.get(sync_id)
                    if existing_event is not None:
                        if _event_matches_managed_fields(existing_event, event_data):
                            if sync_id in existing_events:
                                continue
                            body = {'extendedProperties': event_data['extendedProperties']}
                        if _is_shared_event(existing_event):
                            errors.append(f'Skipped shared Google Calendar event "{name}".')
                            continue
                        if 'recurrence' in existing_event or 'recurringEventId' in existing_event:
                            errors.append(f'Skipped recurring Google Calendar event "{name}".')
                            continue
                        etag = existing_event.get('etag')
                        if not isinstance(etag, str) or not etag:
                            errors.append(f'Missing Google Calendar revision for "{name}".')
                            continue
                        method = 'PATCH'
                        path = f'{events_path}/{quote(existing_event["id"], safe="")}'

                    response = self._calendar_request(
                        method, path, json_body=body, expected_connection=sync_connection,
                        etag=etag,
                    )
                    if response.status_code == 404 and existing_event is not None:
                        if self._confirm_event_deleted(
                            calendar_id, existing_event['id'], sync_connection,
                        ):
                            method, path, etag = 'POST', events_path, None
                            body = event_data
                        response = self._calendar_request(
                            method, path, json_body=body,
                            expected_connection=sync_connection, etag=etag,
                        )

                    self._raise_for_auth_error(response, 'syncing event')
                    calendar_deleted = (
                        response.status_code == 404 and
                        self._confirm_calendar_deleted(calendar_id, sync_connection)
                    )
                    if response.status_code == 404 and not calendar_deleted:
                        response = self._calendar_request(
                            method, path, json_body=body,
                            expected_connection=sync_connection, etag=etag,
                        )
                        self._raise_for_auth_error(response, 'syncing event')

                        calendar_deleted = (
                            response.status_code == 404 and
                            self._confirm_calendar_deleted(calendar_id, sync_connection)
                        )

                    if calendar_deleted:
                        if recreations >= MAX_CALENDAR_RECREATIONS:
                            raise RemoteError(
                                f'Calendar {calendar_id} was repeatedly not found '
                                'during event sync',
                                cause=FailureCause.REMOTE_REJECTED,
                            )
                        calendar_id, created = self._recover_deleted_calendar(
                            calendar_id, sync_connection,
                        )
                        recreations += 1
                        existing_events = {} if created else None
                        legacy_events = []
                        local_ids = None
                        restarted = True
                        break
                    if self._is_success(response):
                        if method == 'PATCH':
                            events_updated += 1
                            log.debug('Updated event: %s', name)
                        else:
                            events_created += 1
                            log.debug('Created event: %s', name)
                    else:
                        error_msg = (
                            f'Failed to sync event "{name}": '
                            f'HTTP {response.status_code}'
                        )
                        log.error(error_msg)
                        errors.append(error_msg)

                if not restarted:
                    if local_ids is not None and len(errors) == 0:
                        self._save_calendar_id_for_connection(
                            expected_connection=sync_connection,
                            calendar_id=calendar_id,
                            expected_calendar_id=calendar_id,
                        )
                    break

        result: dict[str, Any] = {
            'events_processed': len(resolved_entries),
            'events_created': events_created,
            'events_updated': events_updated,
            'calendar_id': calendar_id,
        }

        if errors:
            result['errors'] = errors

        log.info(
            'Calendar sync completed: %s created, %s updated out of %s total events',
            events_created,
            events_updated,
            len(resolved_entries),
        )

        return result

    def complete_oauth_with_token(self, access_token: str, refresh_token: str) -> dict[str, Any]:
        """Complete OAuth flow using tokens from external OAuth flow.

        Args:
            access_token: The access token received from the external OAuth flow
            refresh_token: The refresh token received from the external OAuth flow

        Returns:
            dict with success status and message
        """
        try:

            # Validate token and get user info
            user_info = self._validate_access_token(access_token)
            self._verify_token_scopes(access_token)

            # Create credentials
            credentials = self._create_credentials(access_token, refresh_token)

            # Store credentials and update instance state
            email_address = user_info.get('email', 'Unknown')
            self._store_external_credentials(access_token, refresh_token, email_address)
            self._credentials = credentials

        except RemoteError as e:
            error_msg = f'Failed to validate tokens or access calendar: {e}'
            log.error(error_msg)
            return {
                'success': False,
                'message': error_msg,
            }
        except (requests.RequestException, requests.Timeout) as e:
            error_msg = f'Network error during OAuth completion: {e}'
            log.error(error_msg)
            return {
                'success': False,
                'message': error_msg,
            }

        else:
            log.info('Google Calendar OAuth completed successfully with external tokens')
            return {
                'success': True,
                'message': 'Successfully authenticated with Google Calendar',
                'user_email': email_address,
            }

    @staticmethod
    def _decoded_body(response: requests.Response, what: str) -> dict[str, Any]:
        """The JSON body of a successful Google response.

        May raise:
        - RemoteError if the body is not JSON, which no retry or other key would change
        """
        try:
            body = response.json()
        except requests.exceptions.JSONDecodeError as e:
            raise RemoteError(
                f'Google returned undecodable {what}',
                cause=FailureCause.BAD_DATA,
            ) from e
        if not isinstance(body, dict):
            raise RemoteError(
                f'Google returned unexpected {what} payload',
                cause=FailureCause.BAD_DATA,
            )
        return body

    def _validate_access_token(self, access_token: str) -> dict[str, Any]:
        """Validate access token and return user info.

        May raise:
        - RemoteError if the access token is invalid or the answer is not JSON
        """
        headers = {'Authorization': f'Bearer {access_token}'}
        response = requests.get(
            'https://www.googleapis.com/oauth2/v2/userinfo',
            headers=headers,
            timeout=30,
        )

        if response.status_code != 200:
            raise RemoteError(
                f'Invalid access token: HTTP {response.status_code}',
                cause=cause_for_credential_check(response.status_code),
            )

        user_info = self._decoded_body(response, 'user info')
        log.info(f'Access token validated for user: {user_info.get("email", "unknown")}')
        return user_info

    def _verify_token_scopes(self, access_token: str) -> None:
        """Verify that the token has required scopes.

        May raise:
        - RemoteError if the token is missing required scopes or the answer is not JSON
        """
        response = requests.get(
            f'https://www.googleapis.com/oauth2/v1/tokeninfo?access_token={access_token}',
            timeout=30,
        )

        if response.status_code != 200:
            log.warning(f'Could not verify token scopes: {response.status_code}')
            return

        token_info = self._decoded_body(response, 'token info')
        actual_scopes = token_info.get('scope', '').split(' ')
        log.debug(f'Token has scopes: {actual_scopes}')

        required_scope = GOOGLE_CALENDAR_SCOPES[0]
        if required_scope not in actual_scopes:
            raise RemoteError(
                f'Access token is missing required scope: {required_scope}. '
                f'Token has scopes: {actual_scopes}',
                cause=FailureCause.AUTH,
            )

    def _create_credentials(self, access_token: str, refresh_token: str) -> Credentials:
        """Create Google credentials object with refresh capability."""
        return Credentials(  # type: ignore[no-untyped-call]
            token=access_token,
            refresh_token=refresh_token,
            token_uri='https://oauth2.googleapis.com/token',
            scopes=GOOGLE_CALENDAR_SCOPES,
        )

    def _load_external_credentials(self) -> dict[str, Any] | None:
        with self.db.conn.read_ctx() as cursor:
            result = cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?',
                ('google_calendar_credentials',),
            ).fetchone()

            if result is None:
                return None

            return json.loads(result[0])

    def _store_external_credentials(
            self,
            access_token: str,
            refresh_token: str,
            user_email: str | None = None,
            calendar_id: str | None = None,
            connection_id: str | object | None = _NEW_CONNECTION_ID,
    ) -> None:
        """Store external OAuth credentials in database."""
        credentials_data = {
            'token': access_token,
            'refresh_token': refresh_token,
        }

        if connection_id is _NEW_CONNECTION_ID:
            credentials_data['connection_id'] = uuid.uuid4().hex
        elif isinstance(connection_id, str) and connection_id:
            credentials_data['connection_id'] = connection_id

        if user_email:
            credentials_data['user_email'] = user_email

        if calendar_id:
            credentials_data['calendar_id'] = calendar_id

        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                ('google_calendar_credentials', json.dumps(credentials_data)),
           )
