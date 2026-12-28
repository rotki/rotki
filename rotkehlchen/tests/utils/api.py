import asyncio
import platform
import sys
import threading
import time
import traceback
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests
import uvicorn
from flask import url_for

from rotkehlchen.api.rest import RestAPI
from rotkehlchen.api.server import APIServer
from rotkehlchen.errors.cause import FailureCause

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from socket import socket

    from rotkehlchen.rotkehlchen import Rotkehlchen

if platform.system() == 'Darwin':
    ASYNC_TASK_WAIT_TIMEOUT = 60
else:
    ASYNC_TASK_WAIT_TIMEOUT = 50


class _FixtureServer(uvicorn.Server):
    """Keep Uvicorn's regular ticks, but let fixture teardown wake the loop immediately."""

    loop: asyncio.AbstractEventLoop | None = None

    async def main_loop(self) -> None:
        self.wake = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        counter = 0
        try:
            while not await self.on_tick(counter):
                try:
                    async with asyncio.timeout(0.1):
                        await self.wake.wait()
                except TimeoutError:
                    counter = (counter + 1) % 864000  # same daily rollover as Uvicorn
                else:
                    return
        finally:
            self.loop = None

    async def shutdown(self, sockets: list[socket] | None = None) -> None:
        """Skip Uvicorn's unconditional 100ms grace sleep only for fully idle listeners."""
        for server in self.servers:
            server.close()
        await asyncio.sleep(0)  # let any already queued connection callbacks register
        if sockets or len(self.server_state.connections) != 0:
            await super().shutdown(sockets)
            return

        # A transport accepted just before close may not yet be registered with Uvicorn.
        # wait_closed returns immediately for idle listeners. Otherwise allow registration
        # before Uvicorn takes its single snapshot of connections to shut down.
        try:
            async with asyncio.timeout(0.1):
                for server in self.servers:
                    await server.wait_closed()
        except TimeoutError:
            await super().shutdown(sockets)
            return

        # A request task can outlive its transport.
        if len(self.server_state.tasks) != 0:
            await super().shutdown(sockets)
        elif not self.force_exit:
            await self.lifespan.shutdown()


class _FixtureAPIServer(APIServer):
    _server_class = _FixtureServer

    def stop(self, timeout: int = 5) -> None:
        if isinstance(server := self.uvicorn_server, _FixtureServer) and (loop := server.loop):
            server.should_exit = True
            try:
                loop.call_soon_threadsafe(server.wake.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        super().stop(timeout)


def create_api_server(
        rotki: Rotkehlchen,
        rest_port_number: int,
) -> APIServer:
    api_server = _FixtureAPIServer(RestAPI(rotkehlchen=rotki), rotki.rotki_notifier)
    api_server.flask_app.config['SERVER_NAME'] = f'127.0.0.1:{rest_port_number}'
    api_server.start(
        host='127.0.0.1',
        rest_port=rest_port_number,
        # No keepalive pings under pytest: freezegun patches time.monotonic, so a
        # test jumping frozen time fires the ping timer and then the pong-timeout
        # timer early, spuriously closing the test websocket with 1011 mid-test.
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
    return api_server


def api_url_for(api_server: APIServer, endpoint: str, **kwargs) -> str:
    with api_server.flask_app.app_context():
        return url_for(f'v1_resources.{endpoint}', **kwargs)


def assert_proper_response(
        response: requests.Response | None,
        status_code: HTTPStatus | None = HTTPStatus.OK,
) -> None:
    assert (
        response is not None and
        response.headers['Content-Type'] == 'application/json'
    )
    if status_code:
        assert response.status_code == status_code, f'Response contains unexpected status code. Details {response.json()}'  # noqa: E501


def assert_simple_ok_response(response: requests.Response) -> None:
    assert_proper_response(response)
    data = response.json()
    assert data['result'] is True
    assert data['message'] == ''


def assert_proper_sync_response_with_result(
        response: requests.Response | None,
        message: str | None = None,
        status_code: HTTPStatus = HTTPStatus.OK,
) -> Any:
    assert_proper_response(response, status_code)
    data = response.json()  # type: ignore
    assert data['result'] is not None
    if message:
        assert message in data['message']
    else:
        assert data['message'] == ''
    return data['result']


def assert_proper_response_with_result(
        response: requests.Response,
        rotkehlchen_api_server: APIServer,
        async_query: bool = False,
        timeout: int = ASYNC_TASK_WAIT_TIMEOUT,
) -> Any:
    """Asserts that the response (sync or async) is okay and returns the result."""
    return wait_for_async_task_with_result(
        server=rotkehlchen_api_server,
        task_id=assert_ok_async_response(response),
        timeout=timeout,
    ) if async_query else assert_proper_sync_response_with_result(response)


def _check_error_response_properties(
        response_data: dict[str, Any],
        contained_in_msg: str | list[str] | tuple[str] | None,
        status_code: HTTPStatus | None,
        result_exists: bool,
):
    """Every failure the API sends carries a valid cause, so a path that drops it fails
    whichever test happens to hit it."""
    assert FailureCause(response_data['cause']), 'a failure response must carry a cause'
    if status_code != HTTPStatus.INTERNAL_SERVER_ERROR:
        if result_exists:
            assert response_data['result'] is not None
        else:
            assert response_data['result'] in (None, False)
    if contained_in_msg:
        if isinstance(contained_in_msg, str):
            assert contained_in_msg in response_data['message']
        elif isinstance(contained_in_msg, list):
            msg = f'Response: {response_data["message"]} does not match what we expected'
            assert any(x in response_data['message'] for x in contained_in_msg), msg


def assert_error_response(
        response: requests.Response | None,
        contained_in_msg: str | list[str] | tuple[str] | None = None,
        status_code: HTTPStatus = HTTPStatus.BAD_REQUEST,
        result_exists: bool = False,
):
    assert (
        response is not None and
        response.status_code == status_code and
        response.headers['Content-Type'] == 'application/json'
    )
    _check_error_response_properties(
        response_data=response.json(),
        contained_in_msg=contained_in_msg,
        status_code=status_code,
        result_exists=result_exists,
    )


def assert_error_async_response(
        response_data: dict[str, Any] | None,
        contained_in_msg: str | list[str] | None = None,
        status_code: HTTPStatus | None = HTTPStatus.BAD_REQUEST,
        result_exists: bool = False,
):
    assert response_data is not None and response_data.get('status_code') == status_code
    _check_error_response_properties(
        response_data=response_data,
        contained_in_msg=contained_in_msg,
        status_code=status_code,
        result_exists=result_exists,
    )


def assert_ok_async_response(response: requests.Response) -> int:
    """Asserts that the response is okay and contains an async task id"""
    assert_proper_response(response)
    data = response.json()
    assert data['message'] == ''
    assert len(data['result']) == 1
    return int(data['result']['task_id'])


def _async_task_timeout_message(server: APIServer, task_id: int) -> str:
    """Capture task state and thread stacks only after polling times out.

    Reads the tasks from a copy without taking task_lock, since a thread stuck holding
    that lock may be the reason for the timeout and waiting on it would hang the test."""
    tasks = [
        f'{task.task_name!r} (dead={task.dead})'
        for task in list(server.rest_api.rotkehlchen.api_tasks)
        if task.task_id == task_id
    ]
    details = [
        f'Timed out waiting for task id {task_id}',
        f'Tracked task: {", ".join(tasks) if tasks else "not tracked"}',
    ]
    threads = {thread.ident: thread.name for thread in threading.enumerate()}
    for ident, frame in sys._current_frames().items():
        details.append(
            f'Thread {threads.get(ident, "unknown")!r} (ident={ident}):\n'
            f'{"".join(traceback.format_stack(frame))}',
        )
    return '\n'.join(details)


def _task_poll_attempts(timeout: float) -> Iterator[None]:
    """Poll immediately, then back off from 10 ms to 250 ms while the task is pending."""
    deadline = time.monotonic() + timeout
    delay = 0.01
    while time.monotonic() < deadline:
        yield
        if (remaining := deadline - time.monotonic()) <= 0:
            return

        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.25)


def wait_for_async_task(
        server: APIServer,
        task_id: int,
        timeout=ASYNC_TASK_WAIT_TIMEOUT,
) -> dict[str, Any]:
    """Waits until an async task is ready and when it is returns the response's outcome

    If the task's outcome is not ready within timeout seconds then the test fails
    with its tracked task state and thread stacks."""
    for _ in _task_poll_attempts(timeout):
        response = requests.get(
            api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
        )
        json_data = response.json()
        data = json_data['result']
        if data is None:
            error_msg = json_data.get('message')
            if error_msg:
                error_msg = f'Error message: {error_msg}'
            raise AssertionError(
                f'Tried to wait for task id {task_id} but got no result. {error_msg}',
            )
        status = json_data['result']['status']
        if status == 'completed':
            # Move status code to the outcome dict for easier checking
            status_code = json_data['result'].get('status_code')
            json_data['result']['outcome']['status_code'] = status_code
            return json_data['result']['outcome']
        if status == 'not-found':
            raise AssertionError(f'Tried to wait for task id {task_id} but it is not found')
        if status != 'pending':
            raise AssertionError(
                f'Waiting for task id {task_id} returned unexpected status {status}',
            )

    raise AssertionError(_async_task_timeout_message(server, task_id))


def wait_for_async_tasks(
        server: APIServer,
        task_ids: Sequence[int],
        timeout=ASYNC_TASK_WAIT_TIMEOUT,
        headers: dict[str, str] | None = None,
) -> None:
    """Waits until a number of async tasks are ready. Pass the headers of the
    client that spawned them, since a client only sees its own tasks."""
    searching_set = set(task_ids)
    for _ in _task_poll_attempts(timeout):
        response = requests.get(
            api_url_for(server, 'asynctasksresource', task_id=None),
            headers=headers,
        )
        json_data = response.json()
        data = json_data['result']
        if searching_set.issubset(data['completed']):
            return

    raise AssertionError(f'Timed out waiting for task ids {task_ids}')


def wait_for_async_task_with_result(
        server: APIServer,
        task_id: int,
        timeout=ASYNC_TASK_WAIT_TIMEOUT,
) -> Any:
    """Same as wait_for_async_task but returns the result part of the dict"""
    result = wait_for_async_task(server=server, task_id=task_id, timeout=timeout)
    assert result['message'] == ''
    return result['result']
