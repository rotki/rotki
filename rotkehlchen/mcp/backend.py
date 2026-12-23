from __future__ import annotations

import time
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Literal

import requests
from mcp.server.auth.middleware.auth_context import get_access_token

from rotkehlchen.api.session_token import MCP_BACKEND_PROOF_HEADER, create_mcp_backend_proof

if TYPE_CHECKING:
    from rotkehlchen.mcp.constants import PrivacyMode

DEFAULT_BACKEND_HOST: Final = '127.0.0.1'
DEFAULT_BACKEND_PORT: Final = 4242
DEFAULT_BACKEND_URL: Final = f'http://{DEFAULT_BACKEND_HOST}:{DEFAULT_BACKEND_PORT}/api/1'
DEFAULT_PRIVACY_MODE: Final[PrivacyMode] = 'balanced'
# Floor for the balances endpoint only -- see balances_timeout().
BALANCES_MIN_TIMEOUT_SECONDS: Final = 60


@dataclass(frozen=True)
class BackendConfig:
    base_url: str
    timeout: int
    session_key: bytes | None = None
    privacy_mode: PrivacyMode = DEFAULT_PRIVACY_MODE
    # Optional cap on how many history events a single analytics load pulls in. None means
    # no cap (load the complete set) so users get complete data by default; set it only to
    # bound load time/cost on a very large history.
    max_events: int | None = None


_backend_config = BackendConfig(base_url=DEFAULT_BACKEND_URL, timeout=5)


class BackendQueryError(Exception):
    """Raised when the local rotki backend cannot be queried."""


class BackendTimeoutError(BackendQueryError):
    """The backend did not respond within the request timeout."""


def configure_backend(
        base_url: str,
        timeout: int,
        session_key: bytes | None = None,
        privacy_mode: PrivacyMode = DEFAULT_PRIVACY_MODE,
        max_events: int | None = None,
) -> None:
    global _backend_config  # noqa: PLW0603  -- MCP server startup config for registered tools
    _backend_config = BackendConfig(
        base_url=base_url,
        timeout=timeout,
        session_key=session_key,
        privacy_mode=privacy_mode,
        max_events=max_events,
    )


def get_backend_config() -> BackendConfig:
    return _backend_config


def set_privacy_mode(privacy_mode: PrivacyMode) -> bool:
    """Update the live privacy mode and report whether it changed."""
    global _backend_config  # noqa: PLW0603  -- live MCP configuration
    if _backend_config.privacy_mode == privacy_mode:
        return False

    _backend_config = replace(_backend_config, privacy_mode=privacy_mode)
    return True


def _api_url(base_url: str, endpoint: str) -> str:
    return f'{base_url.rstrip("/")}/{endpoint.lstrip("/")}'


def request_api(
        base_url: str,
        endpoint: str,
        timeout: int,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        method: Literal['GET', 'POST', 'PATCH', 'DELETE'] = 'GET',
) -> dict[str, Any]:
    """Query the local rotki REST API and return its decoded ``{result, message}`` payload.

    ``method`` selects the verb: plain reads use ``GET`` (with ``params`` for the query
    string), while endpoints that take a filter body (e.g. ``/history/events``) use
    ``POST`` with ``json_data``. Any failure to reach, or make sense of, the backend is
    surfaced as a ``BackendQueryError`` so tools can fail closed.
    """
    status_code, payload, url = _request_api_with_status(
        base_url=base_url,
        endpoint=endpoint,
        timeout=timeout,
        params=params,
        json_data=json_data,
        method=method,
    )
    if status_code != HTTPStatus.OK:
        raise BackendQueryError(
            f'rotki backend returned HTTP {status_code} for {url}: {payload.get("message")}',
        )
    if 'result' not in payload:
        raise BackendQueryError(f'rotki backend returned an unexpected response for {url}')

    return payload


def _request_api_with_status(
        base_url: str,
        endpoint: str,
        timeout: int,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        method: Literal['GET', 'POST', 'PATCH', 'DELETE'] = 'GET',
) -> tuple[int, dict[str, Any], str]:
    """Query the API and return the status code, the decoded payload and the URL.

    Raises BackendQueryError only when the backend can't be reached or answers without a
    JSON object, so an endpoint's own error response stays available to the caller.
    """
    url = _api_url(base_url=base_url, endpoint=endpoint)
    request = (
        requests.get if method == 'GET' else
        requests.post if method == 'POST' else
        requests.patch if method == 'PATCH' else requests.delete
    )
    headers: dict[str, str] | None = None
    if (
        (access_token := get_access_token()) is not None and
        (session_key := get_backend_config().session_key) is not None
    ):
        headers = {
            'Authorization': f'Bearer {access_token.token}',
            MCP_BACKEND_PROOF_HEADER: create_mcp_backend_proof(
                key=session_key,
                token=access_token.token,
            ),
        }
    try:
        response = request(
            url=url,
            params=params,
            json=json_data,
            timeout=timeout,
            headers=headers,
        )
    except requests.exceptions.Timeout as e:
        raise BackendTimeoutError(f'Timed out querying {url}') from e
    except requests.exceptions.RequestException as e:
        raise BackendQueryError(f'Could not connect to rotki backend at {url}: {e!s}') from e

    try:
        payload = response.json()
    except ValueError as e:
        if response.status_code != HTTPStatus.OK:
            raise BackendQueryError(
                f'rotki backend returned HTTP {response.status_code} for {url}: {response.text}',
            ) from e
        raise BackendQueryError(f'rotki backend returned invalid JSON for {url}: {e!s}') from e

    if not isinstance(payload, dict):
        raise BackendQueryError(f'rotki backend returned an unexpected response for {url}')

    return response.status_code, payload, url


@dataclass(frozen=True)
class BackendOutcome:
    """The outcome of an endpoint that may legitimately fail, such as applying a stale plan.

    ``ok`` is False for the endpoint's own error responses (``message`` says why and
    ``result`` may carry a machine readable ``code``). ``pending_task_id`` is set when an
    asynchronous task had not finished within the wait. When it finishes during the wait,
    ``completed_task_id`` lets the caller retain its one-time result until delivery.
    """
    ok: bool
    result: Any
    message: str
    status_code: int
    pending_task_id: int | None = None
    completed_task_id: int | None = None


def query_backend(
        endpoint: str,
        method: Literal['GET', 'POST', 'PATCH', 'DELETE'] = 'GET',
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        timeout: int | None = None,
) -> BackendOutcome:
    """Query an endpoint and return its outcome, including its own error responses."""
    backend_config = get_backend_config()
    status_code, payload, _ = _request_api_with_status(
        base_url=backend_config.base_url,
        endpoint=endpoint,
        timeout=backend_config.timeout if timeout is None else timeout,
        params=params,
        json_data=json_data,
        method=method,
    )
    return BackendOutcome(
        ok=status_code == HTTPStatus.OK,
        result=payload.get('result'),
        message=str(payload.get('message') or ''),
        status_code=status_code,
    )


def run_backend_task(
        endpoint: str,
        json_data: dict[str, Any],
        wait_seconds: int,
        poll_interval: float = 1.0,
) -> BackendOutcome:
    """Start an asynchronous backend task and wait up to wait_seconds for its outcome.

    A task still running after the wait is returned with pending_task_id set, so the caller
    can report it instead of blocking the agent indefinitely.
    """
    started = query_backend(endpoint=endpoint, method='POST', json_data=json_data | {'async_query': True})  # noqa: E501
    if not started.ok or not isinstance(started.result, dict) or not isinstance(
        task_id := started.result.get('task_id'), int,
    ):
        return started

    deadline = time.monotonic() + wait_seconds
    while True:
        if (polled := poll_backend_task(task_id)).pending_task_id is None:
            return replace(polled, completed_task_id=task_id)
        if time.monotonic() >= deadline:
            return polled
        time.sleep(poll_interval)


def poll_backend_task(task_id: int) -> BackendOutcome:
    """The outcome of a finished task, or pending_task_id set while it still runs.

    A finished task's outcome is handed out once: the backend forgets it after this.
    """
    polled = query_backend(endpoint=f'tasks/{task_id}')
    if not polled.ok:
        return polled
    if isinstance(polled.result, dict) and polled.result.get('status') == 'completed':
        outcome = polled.result.get('outcome') or {}
        status_code = int(polled.result.get('status_code') or HTTPStatus.OK)
        return BackendOutcome(
            ok=status_code == HTTPStatus.OK,
            result=outcome.get('result'),
            message=str(outcome.get('message') or ''),
            status_code=status_code,
        )
    return BackendOutcome(
        ok=False,
        result=None,
        message='The backend task is still running',
        status_code=HTTPStatus.ACCEPTED,
        pending_task_id=task_id,
    )


def query_history_events_page(
        limit: int,
        offset: int,
        from_timestamp: int | None = None,
        to_timestamp: int | None = None,
        exclude_ignored_assets: bool = True,
        aggregate_by_group_ids: bool = False,
) -> dict[str, Any]:
    """Fetch one page of decoded history events. Used by the analytics loader to page the
    full (time-scoped) set into a local frame. Returns the backend ``result`` dict.

    ``aggregate_by_group_ids`` collapses each group to its first event plus a
    ``grouped_events_num`` count; it is only sent when set, so the default request body is
    unchanged.
    """
    backend_config = get_backend_config()
    body: dict[str, Any] = {
        'limit': limit,
        'offset': offset,
        'exclude_ignored_assets': exclude_ignored_assets,
    }
    if aggregate_by_group_ids:
        body['aggregate_by_group_ids'] = True
    if from_timestamp is not None:
        body['from_timestamp'] = from_timestamp
    if to_timestamp is not None:
        body['to_timestamp'] = to_timestamp

    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='history/events',
        timeout=backend_config.timeout,
        json_data=body,
        method='POST',
    )
    return payload['result']


def query_settings() -> dict[str, Any]:
    """Return the user's settings. The analytics layer reads ``main_currency`` from here so
    that valued events are denominated the same way the rest of rotki denominates them.
    """
    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='settings',
        timeout=backend_config.timeout,
    )
    if not isinstance(result := payload['result'], dict):
        raise BackendQueryError('rotki backend returned an unexpected settings response')

    return result


def query_frontend_settings() -> dict[str, Any]:
    """Return the frontend settings object, which holds the Sigil client id."""
    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='settings/frontend',
        timeout=backend_config.timeout,
    )
    if not isinstance(result := payload['result'], dict):
        raise BackendQueryError('rotki backend returned an unexpected frontend settings response')

    return result


def query_logged_in_user() -> str | None:
    """The name of the user whose database is unlocked, None if none is."""
    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='users',
        timeout=backend_config.timeout,
    )
    if not isinstance(users := payload['result'], dict):
        raise BackendQueryError('rotki backend returned an unexpected users response')

    return next((name for name, status in users.items() if status == 'loggedin'), None)


def balances_timeout() -> int:
    """The read timeout to give the balances endpoint.

    It aggregates every connected exchange and chain, so it is in a different cost class
    from an ordinary call: on a first, uncached load it routinely blew through the global
    default and made the analytics ``balances`` table fail on a fresh agent's first attempt
    (an immediate retry then succeeded). It gets its own floor rather than raising the
    global default, which exists to keep the ordinary calls responsive. An explicitly
    configured timeout above the floor still wins.
    """
    return max(get_backend_config().timeout, BALANCES_MIN_TIMEOUT_SECONDS)


def query_all_balances(refresh: bool, timeout: int) -> dict[str, Any]:
    """Return the current balances snapshot. ``refresh=True`` forces a slow live query of
    every exchange and chain; otherwise the cached snapshot is returned. Read-only: never
    persists. Returns the backend ``result`` dict.
    """
    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='balances',
        timeout=timeout,
        params={'ignore_cache': 'true'} if refresh else None,
    )
    return payload['result']


def query_asset_details(identifiers: list[str]) -> dict[str, Any]:
    """Return GlobalDB details for the requested asset identifiers."""
    if len(identifiers) == 0:
        raise ValueError('At least one asset identifier is required')

    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='assets/details',
        timeout=backend_config.timeout,
        json_data={'identifiers': identifiers},
        method='POST',
    )
    if not isinstance(result := payload['result'], dict) or not isinstance(
            result.get('entries'),
            list,
    ):
        raise BackendQueryError('rotki backend returned an unexpected assets response')

    return result


def query_historical_prices(
        asset_timestamps: list[tuple[str, int]],
        target_asset: str,
        max_seconds_distance: int,
) -> dict[str, Any]:
    """Return prices stored in GlobalDB near the requested timestamps."""
    if len(asset_timestamps) == 0:
        raise ValueError('At least one asset and timestamp pair is required')
    if max_seconds_distance <= 0:
        raise ValueError('Maximum seconds distance must be positive')

    backend_config = get_backend_config()
    payload = request_api(
        base_url=backend_config.base_url,
        endpoint='assets/prices/historical',
        timeout=backend_config.timeout,
        json_data={
            'assets_timestamp': asset_timestamps,
            'target_asset': target_asset,
            'only_cache_period': max_seconds_distance,
        },
        method='POST',
    )
    if (
        not isinstance(result := payload['result'], dict) or
        not isinstance(result.get('assets'), dict) or
        not isinstance(result.get('target_asset'), str)
    ):
        raise BackendQueryError(
            'rotki backend returned an unexpected historical prices response',
        )

    return result
