import base64
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import time
from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from contextlib import suppress
from enum import Enum
from http import HTTPStatus
from json import JSONDecodeError
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, TypedDict, cast
from urllib.parse import urlencode
from uuid import uuid4

import machineid
import requests
from packaging.version import InvalidVersion, Version

from rotkehlchen.accounting.constants import FREE_PNL_EVENTS_LIMIT, FREE_REPORTS_LOOKUP_LIMIT
from rotkehlchen.api.websockets.typedefs import (
    DBUploadStatusStep,
    UserMessageRecord,
    WSMessageType,
)
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants import ROTKEHLCHEN_SERVER_TIMEOUT
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.constants.timing import ROTKEHLCHEN_SERVER_BACKUP_TIMEOUT
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.errors.api import (
    IncorrectApiKeyFormat,
    PremiumApiError,
    PremiumAuthenticationError,
    PremiumPermissionError,
)
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    BackupTooLargeError,
    InputError,
    RemoteError,
    cause_for_status,
    cause_for_undecodable_body,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import Timestamp
from rotkehlchen.user_messages import BadData
from rotkehlchen.utils.misc import is_production, set_user_agent
from rotkehlchen.utils.network import create_session
from rotkehlchen.utils.serialization import jsonloads_dict
from rotkehlchen.utils.version_check import get_system_spec

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.user_messages import MessagesAggregator

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

DOCKER_PLATFORM_KEY: Final = 'docker'
DOCKER_SHORT_ID_HASH_LENGTH: Final = 12
KUBERNETES_PLATFORM_KEY: Final = 'kubernetes'
CONTAINER_FALLBACK_ID_FILE: Final = Path('/opt/rotki/.container-id')
DOCKER_SUPERVISOR_PATH: Final = '/opt/rotki/starling'
UNKNOWN_CONTAINER_FALLBACK_ID_PREFIX: Final = 'unknown-container'
ASSET_MOVEMENT_MATCHING_CAPABILITY: Final = 'asset_movement_matching'
GNOSIS_PAY_CAPABILITY: Final = 'gnosispay'
MONERIUM_CAPABILITY: Final = 'monerium'
MCP_CAPABILITY: Final = 'mcp'


class RemoteMetadata(NamedTuple):
    # This is the last upload timestamp of the remote DB data
    upload_ts: Timestamp
    # This is the last modify timestamp of the remote DB data
    last_modify_ts: Timestamp
    # This is the size in bytes of the remote DB data
    data_size: int
    # The hash the uploading client sent with the remote DB data. Deleting the remote backup
    # names it, so that a backup uploaded after the user confirmed the deletion is kept.
    # Empty if there is no remote backup.
    data_hash: str


class UserLimits(TypedDict):
    """User limits for rotki premium subscription."""
    # User's current subscription tier name
    current_tier: str
    # Maximum number of devices that can be registered with the premium account
    limit_of_devices: int
    # Maximum number of profit and loss events that can be processed
    pnl_events_limit: int
    # Maximum size in megabytes for database backups stored on rotki servers
    max_backup_size_mb: int
    # Maximum number of history events that can be stored and processed
    history_events_limit: int
    # Maximum number of report lookups that can be performed
    reports_lookup_limit: int
    # Maximum amount of ETH that can be staked (validator balance limit)
    eth_staked_limit: int
    # tier capabilities
    eth_staking_view: bool
    graphs_view: bool
    event_analysis_view: bool
    asset_movement_matching: bool
    gnosispay: bool
    monerium: bool
    mcp: bool
    # minimum tier required to unlock each capability
    unlocks: dict[str, str]


class PremiumFeatureCapability(TypedDict):
    enabled: bool
    minimum_tier: str | None


class PremiumCapabilities(TypedDict):
    """Capabilities and limits shown to premium clients."""
    current_tier: str
    limit_of_devices: int
    pnl_events_limit: int
    max_backup_size_mb: int
    history_events_limit: int
    reports_lookup_limit: int
    eth_staked_limit: int
    eth_staking_view: PremiumFeatureCapability
    graphs_view: PremiumFeatureCapability
    event_analysis_view: PremiumFeatureCapability
    asset_movement_matching: PremiumFeatureCapability
    gnosispay: PremiumFeatureCapability
    monerium: PremiumFeatureCapability
    mcp: PremiumFeatureCapability


class UserLimitType(Enum):
    """Enum of the different limits enforced by tiers"""
    HISTORY_EVENTS = 'history_events_limit'
    PNL_EVENTS = 'pnl_events_limit'
    PNL_REPORTS_LOOKUP = 'reports_lookup_limit'
    ETH_STAKED = 'eth_staked_limit'

    def get_free_limit(self) -> int:
        """Get the free limit for a specific limit type
        May raise:
        - NotImplementedError if the type is not yet supported.
        """
        if self == UserLimitType.HISTORY_EVENTS:
            return FREE_HISTORY_EVENTS_LIMIT
        if self == UserLimitType.PNL_EVENTS:
            return FREE_PNL_EVENTS_LIMIT
        if self == UserLimitType.PNL_REPORTS_LOOKUP:
            return FREE_REPORTS_LOOKUP_LIMIT
        if self == UserLimitType.ETH_STAKED:
            return 0  # ETH staking is not available on free tier

        raise NotImplementedError(f'Unknown limit type: {self}. This indicates a bug in the code.')


COMPONENTS_VERSION: Final = 17
DEFAULT_ERROR_MSG: Final = 'Failed to contact rotki server. Check logs for more details'
KNOWN_STATUS_CODES: Final = (
    HTTPStatus.OK,
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.BAD_REQUEST,
    HTTPStatus.CREATED,
)
NEST_API_ENDPOINTS: Final = ('backup', 'backup/range', 'devices', 'limits')
UPLOAD_CHUNK_SIZE: Final = 10_000_000  # 10 MB, the size an upload starts with
# The proxy buffers a whole chunk before nest sees it, so a chunk cut off by a timeout leaves
# nothing to resume from. A cut off chunk is sent again at half the size, down to this one.
MIN_UPLOAD_CHUNK_SIZE: Final = 1_000_000  # 1 MB
# Statuses of a chunk cut off before it arrived: 408 and the 499 the proxy answers with when
# its read timeout ends a slow upload. They are retried like a dropped connection.
CUT_OFF_STATUS_CODES: Final = (HTTPStatus.REQUEST_TIMEOUT, 499)
# Requests one upload may make beyond twice the chunks it needs at MIN_UPLOAD_CHUNK_SIZE, so
# that a server whose answers move the offset back and forth can't keep it going forever
UPLOAD_EXTRA_REQUESTS: Final = 10
# Immediate retries of a chunk the server refused for a reason other than the ones below
MAX_UPLOAD_CHUNK_RETRIES: Final = 1
# Seconds to wait before each retry of a chunk that failed in a way waiting can fix: a dropped
# connection, a timeout, a 408, a 499, a 5xx or a 429. Its length is how many such retries a
# chunk gets. Retries that shrink a cut off chunk don't count towards it.
UPLOAD_CHUNK_RETRY_DELAYS: Final = (2, 5, 10)
# The longest Retry-After of a 429 that is honoured, so a bad header can't stall the upload
MAX_UPLOAD_RETRY_AFTER: Final = 60
# The error_code of the 416 nest sends when a chunk does not start where the upload it holds
# ends. Its body says in expected_start how many bytes the server has.
RANGE_MISMATCH_ERROR_CODE: Final = 'range_mismatch'
# Sent with every backup upload and download. The server stores the compression value as is
# and only serves a backup in a format newer than zlib to clients that send the header.
BACKUP_COMPRESSION: Final = 'rkpbak1'
BACKUP_FORMAT_HEADERS: Final = {'Backup-Format': '1'}
# The error_code the server sends when it refuses a backup for exceeding the tier's size
BACKUP_SIZE_LIMIT_ERROR_CODE: Final = 'backup_size_limit_exceeded'
# The error_code values nest sends when it refuses to delete the remote backup, with the
# message shown to the user and the cause the frontend reads to decide what to offer.
DELETE_BACKUP_ERRORS: Final = {
    'backup_not_found': (
        'There is no backup on the rotki server to delete.',
        FailureCause.NOT_FOUND,
    ),
    'backup_changed': (
        (
            'The backup on the rotki server changed since it was reviewed, so it was kept. '
            'Review the current backup and try again.'
        ),
        FailureCause.CONFLICT,
    ),
    'backup_busy': (
        'The backup on the rotki server is being updated. Try again in a moment.',
        FailureCause.RATE_LIMITED,
    ),
    'stale_request': (
        (
            'The rotki server refused the request as expired. Check that the clock of this '
            'device is correct.'
        ),
        FailureCause.REMOTE_REJECTED,
    ),
}


def check_response_status_code(
        response: requests.Response,
        status_codes: Sequence[HTTPStatus],
        user_msg: str = DEFAULT_ERROR_MSG,
) -> None:
    """
    Check the rotki.com response and if status code is not in the expected list
    log the error and raise RemoteError
    """
    if response.status_code not in status_codes:
        log.error(
            f'rotki server responded with an error response to {response.url} '
            f'{response.status_code=} and {response.text=}',
        )
        raise RemoteError(user_msg, cause=cause_for_status(response.status_code))


def _process_dict_response(
        response: requests.Response,
        status_codes: Sequence[HTTPStatus] = KNOWN_STATUS_CODES,
        user_msg: str = DEFAULT_ERROR_MSG,
) -> dict:
    """Processes a dict response returned from the Rotkehlchen server and returns
    the result for success or raises RemoteError if an error happened"""
    check_response_status_code(
        response=response,
        status_codes=status_codes,
        user_msg=user_msg,
    )
    try:
        result_dict = jsonloads_dict(response.text)
    except JSONDecodeError as e:
        log.error(f'Could not decode rotki response {response.text} as json due to {e}')
        raise RemoteError(
            'Could not decode rotki server response as json. Check logs',
            cause=FailureCause.BAD_DATA,
        ) from e

    if response.status_code == HTTPStatus.UNAUTHORIZED:
        raise PremiumAuthenticationError(result_dict.get('error', 'no message given'))

    if 'error' in result_dict:
        raise RemoteError(result_dict['error'], cause=FailureCause.REMOTE_REJECTED)

    return result_dict


def _extract_error_reason(response: requests.Response) -> str | None:
    """Returns the reason the server gave in its json body ('msg' or 'error'), or None if
    the body is not a json object with one of those."""
    try:
        body = jsonloads_dict(response.text)
    except JSONDecodeError:
        return None

    for key in ('msg', 'error'):
        if isinstance(reason := body.get(key), str) and reason.strip() != '':
            return reason

    return None


def _extract_error_msg(response: requests.Response) -> str:
    """Returns the reason the server gave, or the raw response text if it gave none."""
    return _extract_error_reason(response) or response.text


def _key_rejected_error(response: requests.Response) -> RemoteError:
    """The error for a 401 from the rotki server at device check or registration.

    The server rejected the API key, so the message gives its reason instead of the
    generic "Failed to contact rotki server", which reads like a network problem. It stays
    a RemoteError so the periodic premium check keeps retrying before it deactivates. The
    error code lets callers tell it apart from a connection failure.
    """
    log.error(
        'rotki server rejected the premium API key at %s with status %s and text %r',
        response.url,
        response.status_code,
        response.text,
    )
    message = 'The rotki server rejected the premium API key'
    if (reason := _extract_error_reason(response)) is not None:
        message += f': {reason}'

    return RemoteError(
        message=message,
        error_code=response.status_code,
        cause=FailureCause.AUTH,
    )


def _extract_error_code(response: requests.Response) -> str | None:
    """The error_code nest sends in its json body to say why it refused a request"""
    try:
        error_code = jsonloads_dict(response.text).get('error_code')
    except JSONDecodeError:
        return None

    return error_code if isinstance(error_code, str) else None


def _is_backup_size_limit_rejection(response: requests.Response) -> bool:
    """Whether the server refused an upload because the backup exceeds the tier's size. Nest
    answers that with the same 400 as other bad requests, so only the error_code tells."""
    return _extract_error_code(response) == BACKUP_SIZE_LIMIT_ERROR_CODE


def _range_mismatch_resume(
        response: requests.Response,
        total_size: int,
) -> tuple[int, str | int | None] | None:
    """The offset to continue a chunked upload from, and the upload_id it belongs to, when
    nest answers a chunk with a 416 that says how many bytes of the upload it holds.

    None when the response is not such a 416, which includes every 416 of nest versions
    that do not report expected_start, or when the offset is outside the backup."""
    if response.status_code != HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
        return None

    try:
        body = jsonloads_dict(response.text)
    except JSONDecodeError:
        return None

    expected_start = body.get('expected_start')
    if (
        body.get('error_code') != RANGE_MISMATCH_ERROR_CODE or
        type(expected_start) is not int or  # bool is an int subclass, so no isinstance
        not 0 <= expected_start < total_size
    ):
        return None

    upload_id = body.get('upload_id')
    if type(upload_id) not in (str, int) or upload_id == '':  # no isinstance, as for bool
        upload_id = None

    return expected_start, upload_id


def _is_backup_stored(response: requests.Response) -> bool:
    """Whether a 200 to a backup chunk is nest saying it holds the whole backup. Nest answers
    with a json object, so a page such as a captive portal's is not, and neither is a body
    that reports a failure."""
    try:
        body = jsonloads_dict(response.text)
    except JSONDecodeError:
        return False

    return body.get('success') is not False and 'error' not in body


def _retry_after_seconds(response: requests.Response) -> float | None:
    """The seconds a 429 asks to wait in its Retry-After header, capped at
    MAX_UPLOAD_RETRY_AFTER. None when the header is missing or not a number of seconds."""
    try:
        seconds = float(response.headers.get('Retry-After', ''))
    except ValueError:
        return None

    return min(seconds, MAX_UPLOAD_RETRY_AFTER) if seconds >= 0 else None  # False for nan


def _get_rotki_base_url() -> str:
    rotki_base_url = 'rotki.com'
    if is_production() is False and os.environ.get('ROTKI_API_ENVIRONMENT') == 'staging':
        rotki_base_url = 'staging.rotki.com'

    return rotki_base_url


def fetch_capability_unlocks() -> dict[str, str]:
    """Fetch capability unlock tiers from the public nest endpoint."""
    try:
        response = requests.get(
            f'https://{_get_rotki_base_url()}/nest/1/limits/unlocks',
            timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
        )
    except requests.exceptions.RequestException as e:
        msg = f'Could not connect to rotki server due to {e!s}'
        log.error(msg)
        raise RemoteError(msg, cause=FailureCause.NETWORK) from e

    result = _process_dict_response(
        response=response,
        status_codes=(HTTPStatus.OK,),
    )
    if not isinstance(unlocks := result.get('unlocks'), dict):
        msg = 'Problem connecting to rotki server. limits/unlocks response missing unlocks key'
        log.error(f'{msg}. Response was {result}')
        raise RemoteError(msg, cause=FailureCause.BAD_DATA)

    return cast('dict[str, str]', unlocks)


def get_free_capabilities() -> PremiumCapabilities:
    """Get capabilities payload for free users."""
    unlocks = fetch_capability_unlocks()
    return PremiumCapabilities(
        current_tier='Free',
        limit_of_devices=0,
        pnl_events_limit=FREE_PNL_EVENTS_LIMIT,
        max_backup_size_mb=0,
        history_events_limit=FREE_HISTORY_EVENTS_LIMIT,
        reports_lookup_limit=FREE_REPORTS_LOOKUP_LIMIT,
        eth_staked_limit=UserLimitType.ETH_STAKED.get_free_limit(),
        eth_staking_view=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get('eth_staking_view'),
        ),
        graphs_view=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get('graphs_view'),
        ),
        event_analysis_view=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get('event_analysis_view'),
        ),
        asset_movement_matching=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get('asset_movement_matching'),
        ),
        gnosispay=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get(GNOSIS_PAY_CAPABILITY),
        ),
        monerium=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get(MONERIUM_CAPABILITY),
        ),
        mcp=PremiumFeatureCapability(
            enabled=False,
            minimum_tier=unlocks.get(MCP_CAPABILITY),
        ),
    )


def get_kubernetes_pod_name() -> str | None:
    """Get the pod name by reading /etc/hostname. Returns None if it can't be read"""
    if 'KUBERNETES_SERVICE_HOST' not in os.environ:
        return None

    try:
        return Path('/etc/hostname').read_text(encoding='utf-8').strip()
    except OSError as e:
        log.error(f'Failed at open hostname due to {e}')

    return None


def get_podman_container_id(mountinfo: str) -> str | None:
    """Gets the container ID created by postman when running the rotki image.

    mountinfo has the contents of /proc/self/mountinfo
    """
    if (match := re.search(r'(?<=/overlay-containers/)[a-f0-9]{64}(?=/)', mountinfo)):
        return match.group(0)

    log.debug('No container ID found in /proc/self/mountinfo')
    return None


def get_docker_container_id(mountinfo: str) -> str | None:
    """Gets a docker container ID from /proc/self/mountinfo.

    Supports both regular docker mountinfo paths (`.../docker/containers/<id>/hostname`)
    and Unraid-style paths (`.../containers/<id>/hostname`).
    """
    if (match := re.search(r'/(?:docker/)?containers/([a-f0-9]{12,64})/hostname(?:\s|$)', mountinfo)):  # noqa: E501
        return match.group(1)

    log.debug('No docker container ID found in /proc/self/mountinfo')
    return None


def is_running_in_rotki_docker_image() -> bool:
    """Return whether rotki appears to run in the official docker image.

    In the official image the `starling` supervisor is PID 1 (it replaced the old
    `entrypoint.py`), so we look for its path in PID 1's cmdline, or the parent's,
    since starling is what spawns the backend.
    """
    try:
        init_cmdline = Path('/proc/1/cmdline').read_bytes().decode('utf-8', errors='ignore')
    except OSError:
        init_cmdline = ''

    if DOCKER_SUPERVISOR_PATH in init_cmdline:
        return True

    try:
        parent_cmdline = Path(f'/proc/{os.getppid()}/cmdline').read_bytes().decode('utf-8', errors='ignore')  # noqa: E501
    except OSError:
        return False

    return DOCKER_SUPERVISOR_PATH in parent_cmdline


def get_or_create_fallback_container_id() -> str | None:
    """Get a persistent container-local identifier or create one if needed."""
    try:
        with open(CONTAINER_FALLBACK_ID_FILE, mode='x', encoding='utf-8') as write_file:
            fallback_id = f'{UNKNOWN_CONTAINER_FALLBACK_ID_PREFIX}-{secrets.token_hex(4)}'
            write_file.write(fallback_id)
            return fallback_id
    except FileExistsError:
        with suppress(OSError):
            return CONTAINER_FALLBACK_ID_FILE.read_text(encoding='utf-8').strip() or None
    except OSError as e:
        log.error(
            f'Failed to persist fallback container identifier at {CONTAINER_FALLBACK_ID_FILE} due to {e}',  # noqa: E501
        )
        return None

    return None


def extended_get_machine_id(username: str) -> str:
    """Wrapper around machineid.hashed_id that checks the hostname in the case of
    kubernetes being detected in the environment.

    May raise:
        - MachineIdNotFound
        - FileNotFoundError
    """
    try:
        return machineid.hashed_id(username)
    except (machineid.MachineIdNotFound, FileNotFoundError):
        if (container_info := check_docker_container()) is not None:
            container_identifier, _ = container_info
            return hmac.new(
                key=bytes(username.encode()),
                msg=container_identifier.encode(),
                digestmod=hashlib.sha256,
            ).hexdigest()

        raise


def check_docker_container() -> tuple[str, str] | None:
    """This function checks if the user is running inside a docker container.
    Returns the container platform (docker/kubernetes) and container identifier
    (12-char container ID or pod ID).

    In case of a bad error this function logs and returns None.
    """
    if (pod_name := get_kubernetes_pod_name()) is not None:
        return (pod_name, KUBERNETES_PLATFORM_KEY)

    mountinfo = ''
    try:
        mountinfo = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
    except OSError as e:
        log.error(f'Failed to read /proc/self/mountinfo due to {e}')

    if mountinfo != '':
        if (podman_container_id := get_podman_container_id(mountinfo)) is not None:
            return (podman_container_id[:DOCKER_SHORT_ID_HASH_LENGTH], DOCKER_PLATFORM_KEY)

        if (docker_container_id := get_docker_container_id(mountinfo)) is not None:
            return (docker_container_id[:DOCKER_SHORT_ID_HASH_LENGTH], DOCKER_PLATFORM_KEY)

    if (
        is_running_in_rotki_docker_image() and
        (fallback_container_id := get_or_create_fallback_container_id()) is not None
    ):
        return (fallback_container_id, DOCKER_PLATFORM_KEY)

    return None


class SubscriptionStatus(Enum):
    UNKNOWN = 1
    ACTIVE = 2
    INACTIVE = 3


class PremiumCredentials:
    """Represents properly encoded premium credentials

    Constructor can raise IncorrectApiKeyFormat
    """

    def __init__(self, given_api_key: str, given_api_secret: str) -> None:
        self.api_key = given_api_key
        try:
            self.api_secret = b64decode(given_api_secret)
        except ValueError as e:  # BinasciiError, or a non-ASCII secret
            raise IncorrectApiKeyFormat(
                'rotki api secret is not in the correct format',
            ) from e

    def serialize_key(self) -> str:
        """Turn the API key into the format to send outside rotki (network, DB e.t.c.)"""
        return self.api_key

    def serialize_secret(self) -> str:
        """Turn the API secret into the format to send outside rotki (network, DB e.t.c.)"""
        return b64encode(self.api_secret).decode()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PremiumCredentials):
            return NotImplemented
        return self.api_key == other.api_key and self.api_secret == other.api_secret

    def __hash__(self) -> int:
        return hash(self.api_key + str(self.api_secret))


def _decode_response_json(response: requests.Response) -> Any:
    """Decodes a python requests response to json and returns it.

    May raise:
    - RemoteError if the response does not contain valid json
    """
    try:
        json_response = response.json()
    except ValueError as e:
        raise RemoteError(
            f'Could not decode json from {response.text} to {response.request.method} '
            f'query {response.url}',
            cause=cause_for_undecodable_body(response.status_code),
        ) from e

    return json_response


def _decode_premium_json(response: requests.Response) -> Any:
    """Decodes a python requests response to the premium server to json and returns it.

    May raise:
    - RemoteError if the response does not contain valid json
    - PremiumApiError if there is an error in the returned json
    """
    json_data = _decode_response_json(response)
    if 'error' in json_data:
        raise PremiumApiError(json_data['error'])
    return json_data


class Premium:

    def __init__(
            self,
            credentials: PremiumCredentials,
            username: str,
            msg_aggregator: MessagesAggregator,
            db: DBHandler,
    ) -> None:
        self.status = SubscriptionStatus.UNKNOWN
        self.session = create_session()
        self.apiversion = '1'
        self.is_production = is_production()
        rotki_base_url = _get_rotki_base_url()

        self.rotki_api = f'https://{rotki_base_url}/api/{self.apiversion}/'
        self.rotki_web = f'https://{rotki_base_url}/webapi/{self.apiversion}/'
        self.rotki_nest = f'https://{rotki_base_url}/nest/{self.apiversion}/'
        self.reset_credentials(credentials)
        self.username = username
        # Cache user limits to avoid repeated API calls during the session
        self._cached_limits: UserLimits | None = None
        self.msg_aggregator = msg_aggregator
        self.db = db
        # The device id this object registered at the server. None if the device was already
        # registered, so that undoing a failed account creation never removes an existing one.
        self.newly_registered_device_id: str | None = None

    def reset_credentials(self, credentials: PremiumCredentials) -> None:
        self.credentials = credentials
        self.session.headers.update({'API-KEY': self.credentials.serialize_key()})
        set_user_agent(self.session)
        # Clear cached limits when credentials change
        self._cached_limits = None

    def set_credentials(self, credentials: PremiumCredentials) -> None:
        """Try to set the credentials for a premium rotkehlchen subscription

        Raises PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        """
        old_credentials = self.credentials

        # Forget the last active value since we are trying new credentials
        self.status = SubscriptionStatus.UNKNOWN

        # If what's given is not even valid b64 encoding then stop here
        try:
            self.reset_credentials(credentials)
        except BinasciiError as e:
            raise IncorrectApiKeyFormat(f'Secret Key formatting error: {e!s}') from e

        active = self.is_active()
        if not active:
            self.reset_credentials(old_credentials)
            raise PremiumAuthenticationError('rotki API key was rejected by server')

    def get_remote_devices_information(self) -> dict:
        """Get the list of devices for the current user"""
        try:
            response = self.session.get(
                f'{self.rotki_nest}{(method := "devices")}',
                params=self.sign(method=method),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        result = _process_dict_response(response)
        result['current_device_id'] = extended_get_machine_id(self.username)
        return result

    def authenticate_device(self) -> None:
        """
        Check if the device is in the list of the devices and if it isn't add it when possible.
        May raise:
        - RemoteError
        - PremiumAuthenticationError: when the device can't be registered
        """
        try:
            device_id = extended_get_machine_id(self.username)
        except machineid.MachineIdNotFound as e:
            raise PremiumAuthenticationError(
                'Failed to identify the current device. Please contact the rotki team.',
            ) from e

        # Check if device is already registered
        try:
            response = self.session.post(
                url=f'{self.rotki_nest}devices/check',
                json=self.sign(
                    method='devices',
                    device_identifier=device_id,
                ),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Failed to check device registration due to: {e}',
                cause=FailureCause.NETWORK,
            ) from e

        match response.status_code:
            case HTTPStatus.OK:
                return None  # Device is already registered
            case HTTPStatus.FORBIDDEN:
                raise PremiumAuthenticationError('Premium credentials not valid')
            case HTTPStatus.UNAUTHORIZED:
                raise _key_rejected_error(response)
            case HTTPStatus.NOT_FOUND:
                # Device is not registered, try to register it
                return self._register_new_device(device_id)
            case _:
                return check_response_status_code(
                    response=response,
                    status_codes=[HTTPStatus.OK],
                )

    def _maybe_register_docker_device(
            self,
            device_id: str,
            device_name: str,
            system_platform: str,
    ) -> bool:
        """Try to upgrade docker device remotely. This happens when a new container is created
        with a version newer than the one running before.

        Returns false if the device can't be upgraded and true if it was upgraded
        """
        # Device limit reached for Docker. Check if it's a version update
        if (cached_info := self._get_docker_device_info()) is None:
            return False  # No cached info, can't auto-update

        cached_device_id, cached_version = cached_info
        try:  # If current version is not newer, don't auto-delete
            if Version(current_version := get_system_spec()['rotkehlchen']) <= Version(cached_version):  # noqa: E501
                return False
        except (InvalidVersion, TypeError):
            log.error(f'Invalid docker container version found in the db {cached_version}')
            return False

        log.info(
            f'Docker container version update detected. '
            f'Deleting old device {cached_device_id} and registering new one',
        )
        try:
            # Delete the old device from remote
            response = self.session.delete(
                url=f'{self.rotki_nest}devices',
                json=self.sign(method='devices', device_identifier=cached_device_id),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
            if response.status_code == HTTPStatus.OK:
                # Try registering again
                response = self.session.put(
                    url=f'{self.rotki_nest}devices',
                    json=self.sign(
                        method='devices',
                        device_identifier=device_id,
                        device_name=device_name,
                        platform=system_platform,
                    ),
                    timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
                )
                if response.status_code in (HTTPStatus.CREATED, HTTPStatus.CONFLICT):
                    # Update cache with new device info
                    self._set_docker_device_info(device_id, current_version)
                    if response.status_code == HTTPStatus.CREATED:
                        self.newly_registered_device_id = device_id
                    return True

        except requests.exceptions.RequestException as e:
            log.error(f'Failed to update Docker device registration: {e}')

        return False

    def _register_new_device(self, device_id: str) -> None:
        """
        Register a new device at the rotki server using the provided id.
        May raise:
        - RemoteError: also when the server rejects the API key with a 401
        - PremiumPermissionError: if the device limit is exceeded
        """
        log.debug(f'Registering new device {device_id}')
        if (
            (system_platform := platform.system()) == 'Linux' and
            (container_info := check_docker_container()) is not None
        ):  # in the case of docker where we always run under linux, get the container id
            device_name, system_platform = container_info
        else:
            device_name = str(uuid4())  # can be edited later.

        try:
            response = self.session.put(
                url=f'{self.rotki_nest}{(method := "devices")}',
                json=self.sign(
                    method=method,
                    device_identifier=device_id,
                    device_name=device_name,
                    platform=system_platform,
                ),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Failed to register device due to: {e}',
                cause=FailureCause.NETWORK,
            ) from e

        if response.status_code in (HTTPStatus.CREATED, HTTPStatus.CONFLICT):
            # Cache Docker device info on successful registration
            if system_platform in (DOCKER_PLATFORM_KEY, KUBERNETES_PLATFORM_KEY):
                self._set_docker_device_info(device_id, get_system_spec()['rotkehlchen'])

            if response.status_code == HTTPStatus.CREATED:  # conflict: it was registered already
                self.newly_registered_device_id = device_id
            return None  # device was created or it already exists

        if response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY:  # device limit is exceeded
            if (  # for Docker/Kubernetes platforms, try to upgrade existing device
                system_platform in (DOCKER_PLATFORM_KEY, KUBERNETES_PLATFORM_KEY) and
                self._maybe_register_docker_device(
                    device_id=device_id,
                    device_name=device_name,
                    system_platform=system_platform,
                )
            ):
                return None  # success upgrading the docker device

            try:
                error_msg = response.json()['error']
            except (KeyError, JSONDecodeError):
                error_msg = response.text
            raise PremiumPermissionError(error_msg)

        if response.status_code == HTTPStatus.UNAUTHORIZED:
            raise _key_rejected_error(response)

        check_response_status_code(response=response, status_codes=[HTTPStatus.CREATED])

    def delete_device(self, device_id: str) -> None:
        """Deletes a device for the user from the rotki server
        May raise:
        - InputError
        - RemoteError
        """
        if device_id == extended_get_machine_id(self.username):
            raise InputError('Cannot delete the current device')

        self._delete_device_at_server(device_id)

    def deregister_new_device(self) -> None:
        """Removes the device registration this object created, if any. Used to undo a failed
        account creation so the dead registration doesn't take one of the plan's devices.

        May raise:
        - RemoteError
        """
        if (device_id := self.newly_registered_device_id) is None:
            return

        self._delete_device_at_server(device_id)
        self.newly_registered_device_id = None

    def _delete_device_at_server(self, device_id: str) -> None:
        """May raise:
        - RemoteError
        """
        log.debug(f'Deleting premium registered {device_id=}')
        try:
            response = self.session.delete(
                url=f'{self.rotki_nest}{(method := "devices")}',
                json=self.sign(
                    method=method,
                    device_identifier=device_id,
                ),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Failed to delete device due to: {e}',
                cause=FailureCause.NETWORK,
            ) from e

        check_response_status_code(response=response, status_codes=[HTTPStatus.OK])

    def _get_docker_device_info(self) -> tuple[str, str] | None:
        """Get cached Docker device ID and version from database.

        Returns:
            Tuple of (device_id, version) if found, None otherwise
        """
        with self.db.conn.read_ctx() as cursor:
            if (device_info := self.db.get_static_cache(
                cursor=cursor,
                name=DBCacheStatic.DOCKER_DEVICE_INFO,
            )) is None:
                return None

        # Format is device_id:version
        if len(parts := device_info.split(':')) != 2:
            log.error(f'Invalid Docker device info format in cache: {device_info}')
            return None

        return tuple(parts)  # type: ignore # it has two elements as it is ensured by the if above

    def _set_docker_device_info(self, device_id: str, version: str) -> None:
        """Save Docker device ID and version to database cache."""
        with self.db.user_write() as write_cursor:
            self.db.set_static_cache(
                write_cursor=write_cursor,
                name=DBCacheStatic.DOCKER_DEVICE_INFO,
                value=f'{device_id}:{version}',  # Store as device_id:version
            )

    def edit_device(self, device_id: str, device_name: str) -> None:
        """Edit device name for the authenticated user
        May raise:
        - RemoteError
        """
        log.debug(f'Editing premium registered {device_id=} to name {device_name}')
        try:
            response = self.session.patch(
                url=f'{self.rotki_nest}{(method := "devices")}',
                json=self.sign(
                    method=method,
                    device_identifier=device_id,
                    device_name=device_name,
                ),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Failed to edit device due to: {e}',
                cause=FailureCause.NETWORK,
            ) from e

        check_response_status_code(response=response, status_codes=[HTTPStatus.OK])

    def is_active(self) -> bool:
        if self.status == SubscriptionStatus.ACTIVE:
            return True

        try:
            self.query_last_data_metadata()
        except RemoteError:
            self.status = SubscriptionStatus.INACTIVE
            return False
        except PremiumAuthenticationError:
            self.status = SubscriptionStatus.INACTIVE
            return False
        else:
            self.status = SubscriptionStatus.ACTIVE
            return True

    def sign(
            self,
            method: str,
            **kwargs: Any,
    ) -> dict:
        """
        Create payload for signed requests. It sets the signature headers
        for the current session
        """
        urlpath = f'/api/{self.apiversion}/{method}'

        req = kwargs
        if method != 'watchers':
            # the watchers endpoint accepts json and not url query data
            # and since that endpoint we don't send nonces
            req['nonce'] = int(1000 * time.time())
        post_data = urlencode(req)
        hashable = post_data.encode()
        if method in NEST_API_ENDPOINTS:
            # nest uses hex for generating the signature since digest returns a string with the \x
            # format in python.
            message = urlpath.encode() + hashlib.sha256(hashable).hexdigest().encode()
        else:
            message = urlpath.encode() + hashlib.sha256(hashable).digest()
        signature = hmac.new(
            self.credentials.api_secret,
            message,
            hashlib.sha512,
        )
        self.session.headers.update({'API-SIGN': base64.b64encode(signature.digest())})
        return req

    def upload_data(
            self,
            data_blob: bytes | bytearray,
            our_hash: str,
            last_modify_ts: Timestamp,
    ) -> None:
        """Uploads data to the server. We upload the encrypted database in chunks via an http form.

        A chunk that fails in a way waiting can fix (a dropped connection, a timeout, a 408,
        a 499, a 5xx or a 429) is sent again with the same upload_id, after the delays of
        UPLOAD_CHUNK_RETRY_DELAYS. A chunk cut off before it arrived is sent again at half the
        size, down to MIN_UPLOAD_CHUNK_SIZE, and the rest of the upload keeps the smaller size.
        A 416 range mismatch that says how many bytes the server holds continues the upload
        from there. Every attempt is signed again, as nest refuses a reused nonce.

        May raise:
        - RemoteError if there are problems reaching the server or if
        there is an error returned by the server
        - PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        - BackupTooLargeError if the server refuses the backup for exceeding the tier's size
        """
        total_size, upload_id, chunk_size = len(data_blob), None, UPLOAD_CHUNK_SIZE
        max_requests = 2 * -(-total_size // MIN_UPLOAD_CHUNK_SIZE) + UPLOAD_EXTRA_REQUESTS
        offset = failed_attempts = refused_attempts = sent_requests = done_chunks = 0
        restarts = 0  # of the whole upload, when the server names another one
        reported_range: tuple[int, int] | None = None
        while offset < total_size:
            if sent_requests == max_requests:
                log.error('Gave up on the backup upload after too many requests', offset=offset)
                raise RemoteError(
                    'Could not upload database backup: the rotki server did not accept it '
                    f'after {sent_requests} requests',
                    cause=FailureCause.REMOTE_REJECTED,
                )

            chunk_end = min(offset + chunk_size, total_size)
            if (offset, chunk_end) != reported_range:  # once per range, not per attempt
                reported_range = (offset, chunk_end)
                self.msg_aggregator.add_message(
                    message_type=WSMessageType.DATABASE_UPLOAD_PROGRESS,
                    data={
                        'type': str(DBUploadStatusStep.UPLOADING),
                        'current_chunk': done_chunks + 1,
                        # a smaller chunk size or a resume changes how many are left
                        'total_chunks': done_chunks + -(-(total_size - offset) // chunk_size),
                    },
                )

            form_kwargs: Any = {
                'file_hash': our_hash,
                'last_modify_ts': last_modify_ts,
                'compression': BACKUP_COMPRESSION,
                'total_size': total_size,
            }
            if upload_id is not None:  # add upload_id if present
                form_kwargs['upload_id'] = upload_id

            is_last_chunk = chunk_end == total_size
            # requests only takes bytes, and a memoryview slice copies the chunk just once
            chunk = memoryview(data_blob)[offset:chunk_end].tobytes()
            sent_requests += 1
            response: requests.Response | None = None
            request_error: requests.exceptions.RequestException | None = None
            try:
                response = self.session.post(
                    self.rotki_nest + 'backup/range',
                    files={'chunk_data': ('chunk', chunk)},
                    data=self.sign(method='backup/range', **form_kwargs),
                    headers={
                        'Content-Range': f'bytes {offset}-{chunk_end - 1}/{total_size}',
                        **BACKUP_FORMAT_HEADERS,
                    },
                    timeout=ROTKEHLCHEN_SERVER_BACKUP_TIMEOUT,
                )
            except requests.exceptions.RequestException as e:
                request_error = e

            if response is not None and response.status_code == HTTPStatus.OK:
                # Nest answers 200 only once it holds the whole backup. A chunk that is not
                # the last gets it when the last one was stored but its answer was lost, and
                # the retry of that chunk was made smaller after the cut off. Nest versions
                # that only recognize a retry reaching the end answer it with a 416 to start
                # over instead, which uploads it again. The body tells a 200 apart from one
                # of something else, such as a captive portal.
                if _is_backup_stored(response):
                    return

                log.error(
                    'Got a 200 that is not from the rotki server during the backup upload',
                    offset=offset,
                    response=response.text,
                )
                raise RemoteError(
                    'Could not upload database backup: got an unexpected answer instead of '
                    "the rotki server's. Check that nothing on the network intercepts it",
                    cause=FailureCause.BAD_DATA,
                )

            expected_status = HTTPStatus.OK if is_last_chunk else HTTPStatus.PARTIAL_CONTENT
            if response is not None and response.status_code == expected_status:
                if not is_last_chunk and upload_id is None:
                    try:  # Get upload_id from response for subsequent chunks
                        upload_id = response.json()['upload_id']
                    except (json.JSONDecodeError, KeyError) as e:
                        log.error(msg := f'Invalid response from server during chunked upload: {e!s}')  # noqa: E501
                        raise RemoteError(msg, cause=FailureCause.BAD_DATA) from e

                offset, done_chunks = chunk_end, done_chunks + 1
                failed_attempts = refused_attempts = 0
                continue

            if response is not None and _is_backup_size_limit_rejection(response):
                log.error(  # retrying can't make it fit
                    'rotki server refused the backup for exceeding the tier size limit',
                    status_code=response.status_code,
                    response=response.text,
                )
                raise BackupTooLargeError(
                    'The rotki server refused the backup because it is bigger than '
                    'your plan allows.',
                )

            if (
                response is not None and
                (resume := _range_mismatch_resume(response, total_size)) is not None
            ):
                expected_start, server_upload_id = resume
                # str() as one body may send the id as a number and the other as a string
                other_upload = (
                    server_upload_id is not None and upload_id is not None and
                    str(upload_id) != str(server_upload_id)
                )
                if other_upload:
                    log.warning(  # not the upload we sent to, so start a new one
                        'rotki server named another upload in a range mismatch',
                        upload_id=upload_id,
                        server_upload_id=server_upload_id,
                        restarts=restarts,
                    )
                    # Restarts back off like a failed chunk and have as many attempts, but
                    # for the whole upload, so a server or proxy that keeps doing it is not
                    # sent the backup back to back and fails it instead
                    if restarts < len(UPLOAD_CHUNK_RETRY_DELAYS):
                        cancellable_sleep(UPLOAD_CHUNK_RETRY_DELAYS[restarts])
                        restarts, failed_attempts, refused_attempts = restarts + 1, 0, 0
                        offset, upload_id, done_chunks = 0, None, 0
                        continue

                elif 0 < expected_start < offset:
                    log.error(
                        'rotki server lost part of the backup upload it had accepted',
                        offset=offset,
                        expected_start=expected_start,
                    )
                    raise RemoteError(
                        'Could not upload database backup: the rotki server reported less '
                        'of the upload than it had already accepted',
                        cause=FailureCause.BAD_DATA,
                    )

                if upload_id is None:
                    upload_id = server_upload_id
                progressed = expected_start > offset  # the server got more than we knew
                # A server that keeps asking for what we sent uses up the attempts, so it
                # can't loop forever. Without an upload_id only a new upload can start.
                if not other_upload and (upload_id is not None or expected_start == 0) and (
                    progressed or failed_attempts < len(UPLOAD_CHUNK_RETRY_DELAYS)
                ):
                    log.info(
                        'Resuming backup upload from where the server says it stopped',
                        offset=offset,
                        expected_start=expected_start,
                    )
                    if progressed:
                        failed_attempts = refused_attempts = 0
                    else:
                        cancellable_sleep(UPLOAD_CHUNK_RETRY_DELAYS[failed_attempts])
                        failed_attempts += 1

                    if expected_start == 0:
                        done_chunks = 0
                    offset = expected_start
                    continue

                refused_attempts = MAX_UPLOAD_CHUNK_RETRIES  # its retries are used up, fail

            status_code = None if response is None else response.status_code
            # Only a request that ran out of time while it was being sent shrinks the chunk.
            # A refused connection, a DNS failure or a lost answer is not about its size.
            cut_off = status_code in CUT_OFF_STATUS_CODES or (
                isinstance(request_error, requests.exceptions.Timeout) and
                not isinstance(request_error, requests.exceptions.ConnectTimeout)
            )
            if response is None or cut_off or status_code == HTTPStatus.TOO_MANY_REQUESTS or (
                status_code is not None and status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
            ):
                if failed_attempts < len(UPLOAD_CHUNK_RETRY_DELAYS):
                    delay: float = UPLOAD_CHUNK_RETRY_DELAYS[failed_attempts]
                    if (
                        response is not None and
                        status_code == HTTPStatus.TOO_MANY_REQUESTS and
                        (retry_after := _retry_after_seconds(response)) is not None
                    ):
                        delay = retry_after
                    if cut_off and chunk_end - offset > MIN_UPLOAD_CHUNK_SIZE:
                        # a smaller chunk is a new try, so it keeps the attempts
                        chunk_size = max((chunk_end - offset) // 2, MIN_UPLOAD_CHUNK_SIZE)
                    else:
                        failed_attempts += 1
                    log.warning(
                        'Backup chunk upload failed. Retrying',
                        status_code=status_code,
                        error=str(request_error) if response is None else response.text,
                        offset=offset,
                        delay=delay,
                        chunk_size=chunk_size,
                    )
                    cancellable_sleep(delay)
                    continue

            elif (
                status_code != HTTPStatus.REQUEST_ENTITY_TOO_LARGE and
                refused_attempts < MAX_UPLOAD_CHUNK_RETRIES
            ):
                refused_attempts += 1
                continue

            if response is None:
                log.error(msg := f'Could not connect to rotki server due to {request_error!s}')
                raise RemoteError(msg, cause=FailureCause.NETWORK) from request_error

            if cut_off:
                log.error(
                    'The rotki server kept cutting off the backup upload',
                    status_code=response.status_code,
                    chunk_size=chunk_end - offset,
                )
                raise RemoteError(
                    'Could not upload database backup: the connection to the rotki server is '
                    'too slow to send it in time',
                    cause=FailureCause.NETWORK,
                )

            _process_dict_response(
                response=response,
                status_codes=(expected_status,),
                user_msg='Size limit reached' if response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE else f'Could not upload database backup due to: {_extract_error_msg(response)}',  # noqa: E501
            )
            return

    def pull_data(self) -> bytes | None:
        """Pulls data from the server and returns the binary file with the database encrypted

        Returns None if there is no DB saved in the server.

        May raise:
        - RemoteError if there are problems reaching the server or if
        there is an error returned by the server
        - PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        """
        data = self.sign('backup')

        try:
            response = self.session.get(
                self.rotki_nest + 'backup',
                params=data,
                headers=BACKUP_FORMAT_HEADERS,
                timeout=ROTKEHLCHEN_SERVER_BACKUP_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        check_response_status_code(response, (HTTPStatus.OK, HTTPStatus.NOT_FOUND))
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None

        return response.content

    def delete_backup(self, data_hash: str) -> None:
        """Deletes the user's backup from the rotki server, but only if the stored backup
        still has the given hash.

        May raise:
        - RemoteError if the server can't be reached or refuses the deletion. The cause says
        why: NOT_FOUND if there is no backup, CONFLICT if the backup changed since its hash
        was read and RATE_LIMITED if an upload to it is in progress.
        - PremiumAuthenticationError if the given key is rejected by the server
        """
        try:
            response = self.session.delete(
                url=f'{self.rotki_nest}{(method := "backup")}',
                json=self.sign(method=method, data_hash=data_hash),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        if response.status_code == HTTPStatus.OK:
            return

        log.error(
            'rotki server refused to delete the backup with status %s and body %s',
            response.status_code,
            response.text,
        )
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            raise PremiumAuthenticationError(_extract_error_msg(response))

        if (error_code := _extract_error_code(response)) in DELETE_BACKUP_ERRORS:
            msg, cause = DELETE_BACKUP_ERRORS[error_code]
            raise RemoteError(msg, cause=cause)

        raise RemoteError(
            f'Could not delete the backup due to: {_extract_error_msg(response)}',
            cause=cause_for_status(response.status_code),
        )

    def query_last_data_metadata(self) -> RemoteMetadata:
        """Queries last metadata from the server and returns the response
        as a RemoteMetadata object.

        May raise:
        - RemoteError if there are problems reaching the server or if
        there is an error returned by the server
        - PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        """
        data = self.sign('last_data_metadata')

        try:
            response = self.session.get(
                self.rotki_api + 'last_data_metadata',
                data=data,
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        result = _process_dict_response(response)
        try:
            metadata = RemoteMetadata(
                upload_ts=Timestamp(result['upload_ts']),
                last_modify_ts=Timestamp(result['last_modify_ts']),
                data_size=result['data_size'],
                data_hash=str(result.get('data_hash') or '').strip(),
            )
        except KeyError as e:
            msg = f'Problem connecting to rotki server. last_data_metadata response missing {e!s} key'  # noqa: E501
            log.error(f'{msg}. Response was {result}')
            raise RemoteError(msg, cause=FailureCause.BAD_DATA) from e

        return metadata

    def query_premium_components(self) -> str:
        """Queries for the source code of the premium components from the server

        May raise:
        - RemoteError if there are problems reaching the server or if
        there is an error returned by the server
        - Raises PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        """
        data = self.sign(
            'statistics_rendererv2',
            version=COMPONENTS_VERSION if self.is_production else int(os.environ.get('ROTKI_COMPONENTS_VERSION', COMPONENTS_VERSION)),  # noqa: E501
        )

        try:
            response = self.session.get(
                self.rotki_api + 'statistics_rendererv2',
                data=data,
                headers={} if self.is_production else {'ROTKI_DEV': 'true'},
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        result = _process_dict_response(response)
        if 'data' not in result:
            msg = 'Problem connecting to rotki server. statistics_rendererv2 response missing data key'  # noqa: E501
            log.error(f'{msg}. Response was {result}')
            raise RemoteError(msg, cause=FailureCause.BAD_DATA)

        return result['data']

    def fetch_limits(self) -> UserLimits:
        """Fetch user limits from the rotki server.

        Retrieves the current limits for the premium subscription from the server.
        The limits are cached during the session to avoid repeated API calls.

        May raise:
        - RemoteError: If there are problems connecting to the server
        - PremiumAuthenticationError if the given key is rejected by the Rotkehlchen server
        """
        if self._cached_limits is not None:
            return self._cached_limits

        try:
            response = self.session.get(
                f'{self.rotki_nest}{(method := "limits")}',
                params=self.sign(method=method),
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        self._cached_limits = cast('UserLimits', _process_dict_response(response))
        log.debug(f'Fetched user limits from server: {self._cached_limits}')
        return self._cached_limits

    def get_capabilities(self) -> PremiumCapabilities:
        limits = self.fetch_limits()
        unlocks = limits.get('unlocks', {})
        return PremiumCapabilities(
            current_tier=limits.get('current_tier', 'Free'),
            limit_of_devices=limits.get('limit_of_devices', 0),
            pnl_events_limit=limits.get('pnl_events_limit', 0),
            max_backup_size_mb=limits.get('max_backup_size_mb', 0),
            history_events_limit=limits.get('history_events_limit', 0),
            reports_lookup_limit=limits.get('reports_lookup_limit', 0),
            eth_staked_limit=limits.get('eth_staked_limit', 0),
            eth_staking_view=PremiumFeatureCapability(
                enabled=limits.get('eth_staking_view', False),
                minimum_tier=unlocks.get('eth_staking_view'),
            ),
            graphs_view=PremiumFeatureCapability(
                enabled=limits.get('graphs_view', False),
                minimum_tier=unlocks.get('graphs_view'),
            ),
            event_analysis_view=PremiumFeatureCapability(
                enabled=limits.get('event_analysis_view', False),
                minimum_tier=unlocks.get('event_analysis_view'),
            ),
            asset_movement_matching=PremiumFeatureCapability(
                enabled=limits.get('asset_movement_matching', False),
                minimum_tier=unlocks.get('asset_movement_matching'),
            ),
            gnosispay=PremiumFeatureCapability(
                enabled=limits.get(GNOSIS_PAY_CAPABILITY, False),
                minimum_tier=unlocks.get(GNOSIS_PAY_CAPABILITY),
            ),
            monerium=PremiumFeatureCapability(
                enabled=limits.get(MONERIUM_CAPABILITY, False),
                minimum_tier=unlocks.get(MONERIUM_CAPABILITY),
            ),
            mcp=PremiumFeatureCapability(
                enabled=limits.get(MCP_CAPABILITY, False),
                minimum_tier=unlocks.get(MCP_CAPABILITY),
            ),
        )

    def watcher_query(
            self,
            method: Literal['GET', 'PUT', 'PATCH', 'DELETE'],
            data: dict[str, Any] | None,
    ) -> Any:
        if data is None:
            data = {}

        self.sign('watchers', **data)
        try:
            response = self.session.request(
                method=method,
                url=self.rotki_api + 'watchers',
                json=data,
                timeout=ROTKEHLCHEN_SERVER_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            msg = f'Could not connect to rotki server due to {e!s}'
            log.error(msg)
            raise RemoteError(msg, cause=FailureCause.NETWORK) from e

        check_response_status_code(
            response=response,
            status_codes=(HTTPStatus.OK, HTTPStatus.UNAUTHORIZED, HTTPStatus.BAD_REQUEST),
        )
        return _decode_premium_json(response)


def premium_create_and_verify(
        credentials: PremiumCredentials,
        username: str,
        msg_aggregator: MessagesAggregator,
        db: DBHandler,
) -> Premium:
    """Create a Premium object with the key pairs and verify them.

    Returns the created premium object

    May Raise:
    - PremiumAuthenticationError if the given key is rejected by the server
    - PremiumPermissionError if the device limit is exceeded
    - RemoteError if there are problems reaching the server
    """
    premium = Premium(
        credentials=credentials,
        username=username,
        msg_aggregator=msg_aggregator,
        db=db,
    )
    premium.authenticate_device()
    return premium


def has_premium_check(premium: Premium | None) -> bool:
    """Helper function to check if we have premium"""
    return premium is not None and premium.is_active()


def get_user_limit(premium: Premium | None, limit_type: UserLimitType) -> tuple[int, bool]:
    """Helper function to get a specific user limit and premium status

    Returns:
        tuple[int, bool]: (limit_value, has_premium)
    """
    if premium is None or premium.is_active() is False:
        log.debug(f'No premium subscription or inactive, returning free limit for {limit_type}')
        return limit_type.get_free_limit(), False

    try:
        limits = premium.fetch_limits()
        return limits[limit_type.value], True
    except (RemoteError, PremiumAuthenticationError, KeyError) as e:
        msg = str(e)
        if isinstance(e, KeyError):  # that's a bad error that needs action on our side
            msg = f'missing key {msg} from the premium limits response. Report this to rotki devs.'
            premium.msg_aggregator.add_error(  # make sure users see this error
                msg,
                classification=BadData(record=UserMessageRecord.PREMIUM_LIMITS, error=msg),
            )

        log.error(f'Failed to fetch limits from server: {e}. Falling back to free limits')
        return limit_type.get_free_limit(), False


def has_premium_capability(premium: Premium | None, capability_name: str) -> bool:
    """Helper function to check if an active premium user has a specific capability."""
    if premium is None or premium.is_active() is False:
        return False

    try:
        limits = premium.fetch_limits()
        return bool(limits.get(capability_name, False))
    except (RemoteError, PremiumAuthenticationError) as e:
        log.error(f'Failed to fetch capabilities from server: {e}. Falling back to free tier')
        return False
