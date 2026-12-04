import time
from http import HTTPStatus
from threading import Event
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.api.rest import CLIENT_ID_HEADER, UNREAD_TASK_RESULT_TTL_SECONDS
from rotkehlchen.api.result import OkResult
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.exchanges.binance import Binance
from rotkehlchen.exchanges.exchange import ExchangeQueryBalances
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.utils.api import (
    ASYNC_TASK_WAIT_TIMEOUT,
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.exchanges import try_get_first_exchange

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_async_tasks(
        rotkehlchen_api_server_with_exchanges: APIServer,
        request: pytest.FixtureRequest,
) -> None:
    """Test that querying the outcomes of async tasks works as expected."""
    server = rotkehlchen_api_server_with_exchanges
    entered, release, written = Event(), Event(), Event()
    rest_api = server.rest_api
    write_task_result = rest_api._write_task_result
    request.addfinalizer(release.set)  # never leave the task blocked if an assertion fails

    def blocked_query(**_kwargs: Any) -> OkResult:
        entered.set()
        assert release.wait(timeout=10)
        return OkResult({})

    def signal_result_written(task_id: int, result: Any) -> None:
        write_task_result(task_id, result)
        written.set()

    # Check querying the async task resource when no async task is scheduled
    response = requests.get(api_url_for(server, 'asynctasksresource'))
    result = assert_proper_sync_response_with_result(response)
    assert result == {'completed': [], 'pending': []}

    # Create an async task
    with (
        patch.object(rest_api.exchanges_service, 'query_exchange_balances', side_effect=blocked_query),  # noqa: E501
        patch.object(rest_api, '_write_task_result', side_effect=signal_result_written),
    ):
        response = requests.get(api_url_for(
            server,
            'named_exchanges_balances_resource',
            location='binance',
        ), json={'async_query': True})
        task_id = assert_ok_async_response(response)
        assert entered.wait(timeout=10)

        # now check that there is a task
        response = requests.get(api_url_for(server, 'asynctasksresource'))
        result = assert_proper_sync_response_with_result(response)
        assert result == {'completed': [], 'pending': [task_id]}

        # now query for the task result and see it's still pending (test for task lists)
        response = requests.get(
            api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
        )
        assert_proper_response(response)
        json_data = response.json()
        assert json_data['message'] == 'The task with id 0 is still pending'
        assert json_data['result'] == {'status': 'pending', 'outcome': None}
        release.set()
        assert written.wait(timeout=10)

        # and now query for the task result and assert on it
        response = requests.get(
            api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
        )
        assert_proper_response(response)
        json_data = response.json()

    assert json_data['message'] == ''
    assert json_data['result']['status'] == 'completed'
    # assert that there is an outcome
    assert json_data['result']['outcome'] is not None
    assert json_data['result']['outcome']['result'] is not None
    assert json_data['result']['outcome']['message'] == ''

    # Finally try to query an unknown task id and check proper error is returned
    response = requests.get(
        api_url_for(server, 'specific_async_tasks_resource', task_id=568),
    )
    assert_error_response(
        response=response,
        contained_in_msg='No task with id 568 found',
        status_code=HTTPStatus.NOT_FOUND,
        result_exists=True,
    )
    json_data = response.json()
    assert json_data['result'] == {'status': 'not-found', 'outcome': None}


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE,)])
def test_query_async_task_that_died(rotkehlchen_api_server_with_exchanges: APIServer) -> None:
    """If an async task dies with an exception check that it's properly handled"""

    # async query balances of one specific exchange
    server = rotkehlchen_api_server_with_exchanges
    binance = try_get_first_exchange(server.rest_api.rotkehlchen.exchange_manager, LOCATION_BINANCE, Binance)  # noqa: E501
    assert binance is not None

    def mock_binance_asset_return(*args: Any, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        raise ValueError('BOOM!')

    binance_patch = patch.object(binance.session, 'request', side_effect=mock_binance_asset_return)

    # Create an async task. The patch has to stay installed for the entire lifetime of the
    # task since the response returns as soon as its thread is spawned -- letting it expire
    # earlier makes the task run unpatched and hit the live binance API.
    with binance_patch:
        response = requests.get(api_url_for(
            server,
            'named_exchanges_balances_resource',
            location='binance',
        ), json={'async_query': True})
        task_id = assert_ok_async_response(response)

        # now check that there is a task, waiting out the moment it is still running
        deadline = time.monotonic() + 10
        while True:
            response = requests.get(api_url_for(server, 'asynctasksresource'))
            result = assert_proper_sync_response_with_result(response)
            if result == {'completed': [task_id], 'pending': []}:
                break
            assert time.monotonic() < deadline, f'the task did not complete in time. Last state: {result}'  # noqa: E501
            time.sleep(0.1)

        while True:
            # and now query for the task result and assert on it
            response = requests.get(
                api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
            )
            result = assert_proper_sync_response_with_result(response)
            if result['status'] == 'pending':
                time.sleep(1)
            elif result['status'] == 'completed':
                break
            else:
                raise AssertionError(f"Unexpected status: {result['status']}")

    assert result['status'] == 'completed'
    # assert that the backend task query died and we detect it
    assert result['outcome'] is not None
    assert result['outcome']['result'] is None
    msg = 'The backend query task died unexpectedly: BOOM!'
    assert result['outcome']['message'] == msg


def test_cancel_async_task(rotkehlchen_api_server_with_exchanges: APIServer) -> None:
    """Test that canceling an ongoing async task works fine"""
    # async query balances of one specific exchange
    server = rotkehlchen_api_server_with_exchanges
    binance = try_get_first_exchange(server.rest_api.rotkehlchen.exchange_manager, LOCATION_BINANCE, Binance)  # noqa: E501
    assert binance is not None

    def mock_binance_asset_return(*args: Any, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        while True:  # infinite loop so we can cancel it
            cancellable_sleep(1)  # dies here with TaskCancelledError when cancelled

    binance_patch = patch.object(binance.session, 'request', side_effect=mock_binance_asset_return)

    # Create an async task. The patch has to stay installed until the task is cancelled: the
    # response returns as soon as its thread is spawned, and if the patch expires before the
    # thread reaches it the query completes instead of parking in the infinite loop.
    with binance_patch:
        response = requests.get(api_url_for(
            server,
            'named_exchanges_balances_resource',
            location='binance',
        ), json={'async_query': True})
        task_id = assert_ok_async_response(response)

        # now check that there is a task
        response = requests.get(api_url_for(server, 'asynctasksresource'))
        result = assert_proper_sync_response_with_result(response)
        assert result == {'completed': [], 'pending': [task_id]}

        response = requests.delete(api_url_for(server, 'specific_async_tasks_resource', task_id=666))  # noqa: E501
        assert_error_response(
            response=response,
            contained_in_msg='Did not cancel task with id 666',
            status_code=HTTPStatus.NOT_FOUND,
        )
        response = requests.delete(api_url_for(server, 'specific_async_tasks_resource', task_id=task_id))  # noqa: E501
        assert_simple_ok_response(response)

    # now check that there is no task left
    response = requests.get(api_url_for(server, 'asynctasksresource'))
    result = assert_proper_sync_response_with_result(response)
    assert result == {'completed': [], 'pending': []}


def _spawn_and_wait_for_binance_balances(server: APIServer, headers: dict[str, str]) -> int:
    """Spawn an async binance balances query as the given client and wait until
    that client sees it completed. Returns its task id"""
    task_id = assert_ok_async_response(requests.get(
        api_url_for(server, 'named_exchanges_balances_resource', location='binance'),
        json={'async_query': True},
        headers=headers,
    ))
    deadline = time.monotonic() + ASYNC_TASK_WAIT_TIMEOUT
    while task_id not in assert_proper_sync_response_with_result(
        requests.get(api_url_for(server, 'asynctasksresource'), headers=headers),
    )['completed']:
        assert time.monotonic() < deadline, f'Timed out waiting for task id {task_id}'
        time.sleep(0.5)
    return task_id


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE,)])
def test_async_tasks_are_scoped_to_their_client(
        rotkehlchen_api_server_with_exchanges: APIServer,
) -> None:
    """A client only sees and consumes the async tasks it spawned, so a second
    browser or device using the same backend cannot take a task's result from the first"""
    server = rotkehlchen_api_server_with_exchanges
    binance = try_get_first_exchange(server.rest_api.rotkehlchen.exchange_manager, LOCATION_BINANCE, Binance)  # noqa: E501
    owner, other = {CLIENT_ID_HEADER: 'client-a'}, {CLIENT_ID_HEADER: 'client-b'}
    with patch.object(binance, 'query_balances', return_value=ExchangeQueryBalances({}, '')):
        task_id = _spawn_and_wait_for_binance_balances(server, owner)

    for headers in (other, {}):  # another client, and a client that sends no id
        result = assert_proper_sync_response_with_result(
            requests.get(api_url_for(server, 'asynctasksresource'), headers=headers),
        )
        assert result == {'completed': [], 'pending': []}
        assert_error_response(
            response=requests.get(
                api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
                headers=headers,
            ),
            contained_in_msg=f'No task with id {task_id} found',
            status_code=HTTPStatus.NOT_FOUND,
            result_exists=True,
        )

    response = requests.get(
        api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
        headers=owner,
    )
    assert_proper_response(response)
    assert response.json()['result']['status'] == 'completed'
    assert (outcome := response.json()['result']['outcome'])['message'] == ''  # not a task death
    assert 'per_account' in outcome['result']

    def park(*args: Any, **kwargs: Any) -> None:  # pylint: disable=unused-argument
        while True:  # runs until cancelled, so only a pending task can be deleted
            cancellable_sleep(1)

    with patch.object(binance, 'query_balances', side_effect=park):
        task_id = assert_ok_async_response(requests.get(
            api_url_for(server, 'named_exchanges_balances_resource', location='binance'),
            json={'async_query': True},
            headers=owner,
        ))
        for headers in (other, {}):
            assert_error_response(
                response=requests.delete(
                    api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
                    headers=headers,
                ),
                contained_in_msg=f'Did not cancel task with id {task_id}',
                status_code=HTTPStatus.NOT_FOUND,
            )
        assert_simple_ok_response(requests.delete(
            api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
            headers=owner,
        ))


@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE,)])
def test_unread_task_results_are_dropped(
        rotkehlchen_api_server_with_exchanges: APIServer,
) -> None:
    """A completed result its client never reads is dropped once it waited longer
    than the TTL, when any client lists the tasks, so it does not stay in memory"""
    server = rotkehlchen_api_server_with_exchanges
    rest_api = server.rest_api
    binance = try_get_first_exchange(rest_api.rotkehlchen.exchange_manager, LOCATION_BINANCE, Binance)  # noqa: E501
    owner, other = {CLIENT_ID_HEADER: 'client-a'}, {CLIENT_ID_HEADER: 'client-b'}
    with patch.object(binance, 'query_balances', return_value=ExchangeQueryBalances({}, '')):
        task_id = _spawn_and_wait_for_binance_balances(server, owner)

    task = next(x for x in rest_api.rotkehlchen.api_tasks if x.task_id == task_id)
    assert (completed_at := task.completed_at) is not None
    tasks_url = api_url_for(server, 'asynctasksresource')
    with patch('rotkehlchen.api.rest.ts_now', return_value=completed_at + UNREAD_TASK_RESULT_TTL_SECONDS):  # noqa: E501
        requests.get(tasks_url, headers=other)  # at the TTL itself it is kept
        assert assert_proper_sync_response_with_result(
            requests.get(tasks_url, headers=owner),
        )['completed'] == [task_id]

    with patch('rotkehlchen.api.rest.ts_now', return_value=completed_at + UNREAD_TASK_RESULT_TTL_SECONDS + 1):  # noqa: E501
        # any client's listing drops it, not only its owner's
        assert assert_proper_sync_response_with_result(
            requests.get(tasks_url, headers=other),
        ) == {'completed': [], 'pending': []}

    assert task_id not in rest_api.task_results
    assert assert_proper_sync_response_with_result(
        requests.get(tasks_url, headers=owner),
    ) == {'completed': [], 'pending': []}
    assert_error_response(
        response=requests.get(
            api_url_for(server, 'specific_async_tasks_resource', task_id=task_id),
            headers=owner,
        ),
        contained_in_msg=f'No task with id {task_id} found',
        status_code=HTTPStatus.NOT_FOUND,
        result_exists=True,
    )
