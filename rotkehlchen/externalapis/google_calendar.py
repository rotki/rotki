"""Google Calendar integration for syncing rotki calendar events using OAuth 2.0 desktop flow."""

import datetime
import json
import logging
import threading
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from rotkehlchen.errors.api import AuthenticationError
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_credential_check
from rotkehlchen.logging import RotkehlchenLogsAdapter

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.calendar import CalendarEntry
    from rotkehlchen.db.dbhandler import DBHandler

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Google Calendar API scope - need full calendar access to read calendar list and create calendars
GOOGLE_CALENDAR_SCOPES = ['https://www.googleapis.com/auth/calendar.app.created']
ROTKI_CALENDAR_NAME = 'Rotki Events'
GOOGLE_CALENDAR_API_BASE: Final = 'https://www.googleapis.com/calendar/v3'


class GoogleCalendarAPI:
    """Interface for Google Calendar API operations using OAuth 2.0 desktop flow."""

    def __init__(self, database: DBHandler) -> None:
        self.db = database
        self._session = requests.Session()
        self._credentials: Credentials | None = None
        self._auth_code: str | None = None
        self._auth_error: str | None = None
        self._auth_complete = threading.Event()

    def _get_credentials(self) -> Credentials | None:
        """Get stored OAuth2 credentials."""
        if self._credentials and self._credentials.valid:
            return self._credentials

        try:
            creds_data = self._load_external_credentials()
            if creds_data is None:
                return self._credentials

            log.info('Loading OAuth credentials')
            self._credentials = Credentials(  # type: ignore[no-untyped-call]
                token=creds_data['token'],
                refresh_token=creds_data['refresh_token'],
                scopes=GOOGLE_CALENDAR_SCOPES,
            )

            # Refresh if expired
            if (
                self._credentials and self._credentials.expired and
                self._credentials.refresh_token
            ):
                log.debug('Refreshing expired Google Calendar credentials')
                self._credentials.refresh(Request())  # type: ignore[no-untyped-call]
                self._store_external_credentials(
                    self._credentials.token or '',
                    self._credentials.refresh_token,
                    creds_data.get('user_email', None),
                )

        except (json.JSONDecodeError, KeyError) as e:
            log.error(f'Failed to parse stored credentials: {e}')
            return None
        except RefreshError as e:
            log.error(f'Failed to refresh expired credentials: {e}')
            return None
        else:
            return self._credentials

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
    ) -> requests.Response:
        """Send an authenticated request to the Google Calendar v3 REST API.

        `path` is relative to GOOGLE_CALENDAR_API_BASE with all path segments already
        quoted. The response is returned as-is, including error statuses, so callers
        can branch on them.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated
        - RemoteError if the request could not reach Google
        """
        credentials = self._get_credentials()
        if credentials is None or not credentials.valid or not credentials.token:
            raise AuthenticationError('Google Calendar not authenticated')

        try:
            return self._session.request(
                method=method,
                url=f'{GOOGLE_CALENDAR_API_BASE}{path}',
                headers={'Authorization': f'Bearer {credentials.token}'},
                params=params,
                json=json_body,
                timeout=30,
            )
        except requests.RequestException as e:
            raise RemoteError(
                f'Failed to connect to Google Calendar API: {e}',
                cause=FailureCause.NETWORK,
            ) from e

    @staticmethod
    def _raise_for_auth_error(response: requests.Response, context: str) -> None:
        """Raise RemoteError with FailureCause.AUTH on 401 or insufficient-scope 403."""
        if response.status_code == 401:
            raise RemoteError(
                f'Google Calendar authentication failed while {context}: '
                f'{response.status_code} {response.text}',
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

    def _invalidate_calendar_id(self) -> None:
        """Forget the stored calendar ID so the next _get_or_create_calendar creates a new one.

        Needed when Google answers 404 for the stored calendar: without dropping the ID,
        _get_or_create_calendar would keep returning the deleted calendar.
        """
        if (cred_data := self._load_external_credentials()) is not None:
            self._store_external_credentials(
                cred_data['token'],
                cred_data['refresh_token'],
                cred_data.get('user_email', None),
            )

    def _get_or_create_calendar(self) -> str:
        """Get or create the Rotki calendar and return its ID.

        May raise:
        - AuthenticationError if Google Calendar is not authenticated
        - RemoteError if insufficient permissions or API errors occur
        """
        credentials = self._get_credentials()
        if credentials is None or not credentials.valid or not credentials.token:
            raise AuthenticationError('Google Calendar not authenticated')

        cred_data = self._load_external_credentials()

        if cred_data is None:
            raise ValueError('Google Calendar credentials must be stored in DB')

        if cred_data.get('calendar_id') is not None:
            return cred_data['calendar_id']

        calendar_body = {
            'summary': ROTKI_CALENDAR_NAME,
            'description': (
                'Automated calendar for rotki events like ENS expirations, CRV locks, '
                'and airdrops'
            ),
            'timeZone': 'UTC',
        }
        response = self._calendar_request('POST', '/calendars', json_body=calendar_body)
        self._raise_for_auth_error(response, 'creating calendar')
        if not response.ok:
            raise RemoteError(
                f'Failed to get or create Rotki calendar: {response.status_code} {response.text}',
                cause=FailureCause.REMOTE_REJECTED,
            )

        calendar_data = self._decoded_body(response, 'created calendar')
        calendar_id = calendar_data.get('id')
        if not isinstance(calendar_id, str) or not calendar_id:
            raise RemoteError(
                f'Google returned created calendar without a valid ID: {calendar_data}',
                cause=FailureCause.BAD_DATA,
            )
        log.info('Created new Rotki calendar with ID: %s', calendar_id)

        # Store the calendar ID in credentials
        self._store_external_credentials(
            cred_data['token'],
            cred_data['refresh_token'],
            cred_data.get('user_email', None),
            calendar_id,
        )
        return calendar_id

    def sync_events(self, events: Sequence[CalendarEntry]) -> dict[str, Any]:
        """Sync rotki calendar events to Google Calendar."""
        log.debug('Syncing %s calendar entries to Google Calendar', len(events))

        if len(events) == 0:
            log.info('No calendar events found in rotki to sync')
            return {
                'success': True,
                'calendar_id': '',
                'events_processed': 0,
                'events_created': 0,
                'events_updated': 0,
                'message': 'No calendar events found to sync',
            }
        calendar_id = self._get_or_create_calendar()

        events_processed = 0
        events_created = 0
        events_updated = 0
        errors = []

        # Get existing events from Google Calendar indexed by (summary, start)
        # API resource for calendar event
        # https://developers.google.com/workspace/calendar/api/v3/reference/events#resource
        existing_events: dict[tuple[str, str | None], dict[str, Any]] = {}
        page_token = None
        while True:
            params: dict[str, Any] = {
                'maxResults': 2500,  # Max allowed by Google
                'fields': 'items(id,summary,description,start,end),nextPageToken',
            }
            if page_token is not None:
                params['pageToken'] = page_token

            response = self._calendar_request(
                'GET',
                f'/calendars/{quote(calendar_id, safe="")}/events',
                params=params,
            )
            self._raise_for_auth_error(response, 'listing calendar events')
            if response.status_code == 404:
                log.warning(f'Calendar {calendar_id} not found, creating new calendar')
                self._invalidate_calendar_id()
                calendar_id = self._get_or_create_calendar()
                existing_events = {}
                break
            if not response.ok:
                raise RemoteError(
                    'Failed to list existing calendar events: '
                    f'{response.status_code} {response.text}',
                    cause=FailureCause.REMOTE_REJECTED,
                )

            events_result = self._decoded_body(response, 'calendar events')
            for event in events_result.get('items', []):
                start_info = event.get('start', {})
                start_value = start_info.get('dateTime') or start_info.get('date')
                key = (event.get('summary', ''), start_value)
                existing_events[key] = event

            page_token = events_result.get('nextPageToken')
            if not page_token:
                break

        # Sync each rotki event
        for entry in events:
            events_processed += 1

            log.debug(
                f'Processing event: {entry.name}, timestamp: {entry.timestamp}, '
                f'type: {type(entry.timestamp)}',
            )

            # Convert timestamp to datetime
            try:
                # Check if timestamp is in milliseconds (common issue)
                if isinstance(entry.timestamp, int | float) and entry.timestamp > 1e10:
                    # Timestamp is likely in milliseconds, convert to seconds
                    timestamp_seconds = entry.timestamp / 1000
                    log.debug(
                        f'Converting milliseconds timestamp {entry.timestamp} to seconds '
                        f'{timestamp_seconds}',
                    )
                else:
                    timestamp_seconds = entry.timestamp

                event_date = datetime.datetime.fromtimestamp(
                    timestamp_seconds,
                    tz=datetime.UTC,
                )
                log.debug(f'Event date: {event_date}')
            except (ValueError, OSError) as e:
                log.error(
                    f'Failed to convert timestamp {entry.timestamp} for event {entry.name}: {e}',
                )
                errors.append(f'Failed to convert timestamp for event "{entry.name}": {e}')
                continue

            # Create event data
            description = entry.description or ''
            event_start_iso = event_date.isoformat()

            # Add additional details to description
            details = []
            if entry.counterparty:
                details.append(f'Counterparty: {entry.counterparty}')
            if entry.blockchain:
                details.append(f'Blockchain: {entry.blockchain.value}')
            if hasattr(entry, 'address') and entry.address:
                details.append(f'Address: {entry.address}')

            # Combine description with details
            if details:
                if description:
                    description += '\n\n' + '\n'.join(details)
                else:
                    description = '\n'.join(details)
            event_data = {
                'summary': entry.name,
                'description': description.strip(),
                'start': {
                    'dateTime': event_date.isoformat(),
                    'timeZone': 'UTC',
                },
                'end': {
                    'dateTime': (event_date + datetime.timedelta(hours=1)).isoformat(),
                    'timeZone': 'UTC',
                },
                'reminders': {
                    'useDefault': False,
                    'overrides': [
                        {'method': 'popup', 'minutes': 24 * 60},  # 1 day before
                        {'method': 'popup', 'minutes': 60},       # 1 hour before
                    ],
                },
            }

            # Check if event already exists
            existing_event = existing_events.get((entry.name, event_start_iso))
            events_path = f'/calendars/{quote(calendar_id, safe="")}/events'
            was_update = False
            if existing_event is not None:
                response = self._calendar_request(
                    'PUT',
                    f'{events_path}/{quote(existing_event["id"], safe="")}',
                    json_body=event_data,
                )
                if response.status_code == 404:
                    # PUT returns 404 both when the calendar is deleted and when just
                    # this single event is missing. Retry POST on the same calendar first.
                    response = self._calendar_request('POST', events_path, json_body=event_data)
                else:
                    was_update = True
            else:
                response = self._calendar_request('POST', events_path, json_body=event_data)

            self._raise_for_auth_error(response, f'syncing event "{entry.name}"')

            if response.status_code == 404:
                # Calendar was deleted, recreate and retry the event
                log.warning('Calendar %s not found during event sync, recreating', calendar_id)
                self._invalidate_calendar_id()
                calendar_id = self._get_or_create_calendar()
                existing_events = {}  # the new calendar has no known events
                retry_response = self._calendar_request(
                    'POST',
                    f'/calendars/{quote(calendar_id, safe="")}/events',
                    json_body=event_data,
                )
                self._raise_for_auth_error(
                    retry_response,
                    f'syncing event "{entry.name}" after calendar recreation',
                )
                if retry_response.ok:
                    events_created += 1
                    log.debug('Created event: %s (after calendar recreation)', entry.name)
                else:
                    error_msg = (
                        f'Failed sync for "{entry.name}" after recreation: '
                        f'{retry_response.status_code} {retry_response.text}'
                    )
                    log.error(error_msg)
                    errors.append(error_msg)
            elif response.ok:
                if was_update:
                    events_updated += 1
                    log.debug('Updated event: %s', entry.name)
                else:
                    events_created += 1
                    log.debug('Created event: %s', entry.name)
            else:
                error_msg = (
                    f'Failed to sync event "{entry.name}": '
                    f'{response.status_code} {response.text}'
                )
                log.error(error_msg)
                errors.append(error_msg)

        result = {
            'events_processed': events_processed,
            'events_created': events_created,
            'events_updated': events_updated,
            'calendar_id': calendar_id,
        }

        if errors:
            result['errors'] = errors

        log.info(
            f'Calendar sync completed: {events_created} created, '
            f'{events_updated} updated out of {events_processed} total events',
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
                f'Google returned undecodable {what}: {response.text}',
                cause=FailureCause.BAD_DATA,
            ) from e
        if not isinstance(body, dict):
            raise RemoteError(
                f'Google returned unexpected {what} payload: {response.text}',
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
                f'Invalid access token: {response.status_code} {response.text}',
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

    def _load_external_credentials(self) -> dict[str, str] | None:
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
    ) -> None:
        """Store external OAuth credentials in database."""
        credentials_data = {
            'token': access_token,
            'refresh_token': refresh_token,
        }

        if user_email:
            credentials_data['user_email'] = user_email

        if calendar_id:
            credentials_data['calendar_id'] = calendar_id

        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                ('google_calendar_credentials', json.dumps(credentials_data)),
           )
