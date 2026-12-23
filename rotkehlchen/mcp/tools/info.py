import asyncio
from typing import Any

from rotkehlchen.mcp.analytics import sync_privacy_mode
from rotkehlchen.mcp.backend import BackendQueryError, get_backend_config, request_api
from rotkehlchen.mcp.registry import register_tool
from rotkehlchen.utils.version_check import get_current_version


def _extract_backend_version(payload: dict[str, Any]) -> str | None:
    if not isinstance(result := payload.get('result'), dict):
        return None
    if not isinstance(version := result.get('version'), dict):
        return None
    if (our_version := version.get('our_version')) is None:
        return None
    return str(our_version)


def _get_backend_status() -> dict[str, Any]:
    backend_config = get_backend_config()
    status: dict[str, Any] = {
        'url': backend_config.base_url,
        'connected': False,
        'unlocked': False,
        'message': None,
    }

    try:
        request_api(
            base_url=backend_config.base_url,
            endpoint='ping',
            timeout=backend_config.timeout,
        )
        status['connected'] = True

        users_payload = request_api(
            base_url=backend_config.base_url,
            endpoint='users',
            timeout=backend_config.timeout,
        )
        users = users_payload['result']
        if not isinstance(users, dict):
            raise BackendQueryError('rotki backend returned an unexpected users response')

        status['unlocked'] = any(user_status == 'loggedin' for user_status in users.values())
        if status['unlocked'] is False:
            status['message'] = 'rotki backend is reachable but no user database is unlocked'

        info_payload = request_api(
            base_url=backend_config.base_url,
            endpoint='info',
            timeout=backend_config.timeout,
            params={'check_for_updates': False},
        )
        status['version'] = _extract_backend_version(info_payload)
    except BackendQueryError:
        status['message'] = 'Could not connect to rotki backend or read its status'

    return status


def get_info() -> dict[str, Any]:
    """Return the MCP version and unlocked backend connectivity status."""
    backend = _get_backend_status()
    mode = None
    if backend['unlocked']:
        try:
            sync_privacy_mode()
        except BackendQueryError:
            backend['message'] = 'Cannot verify the active privacy mode. Check rotki and retry.'
        else:
            mode = get_backend_config().privacy_mode
    return {
        'mcp': {'version': str(get_current_version().our_version)},
        'backend': backend,
        'privacy_mode': mode,
    }


@register_tool(name='info', premium=False)
async def info() -> dict[str, Any]:
    """Return rotki version, connectivity and the active privacy_mode, null if unverified."""
    return await asyncio.to_thread(get_info)
