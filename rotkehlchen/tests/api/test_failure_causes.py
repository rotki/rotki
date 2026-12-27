import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch

import pytest
import requests

from rotkehlchen.api.result import FailResult
from rotkehlchen.concurrency.cancellation import TaskCancelledError
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    wait_for_async_task,
)

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


def test_request_validation_failure_is_invalid_input(
        rotkehlchen_api_server: APIServer,
) -> None:
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'taxfree_after_period': -5}},
    )
    assert_error_response(response=response, status_code=HTTPStatus.BAD_REQUEST)
    assert response.json()['cause'] == FailureCause.INVALID_INPUT


def test_unknown_endpoint_is_not_found(rotkehlchen_api_server: APIServer) -> None:
    settings_url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    response = requests.get(settings_url.replace('/settings', '/no_such_endpoint'))
    assert_error_response(response=response, status_code=HTTPStatus.NOT_FOUND)
    assert response.json()['cause'] == FailureCause.NOT_FOUND


def test_unhandled_exception_is_internal(rotkehlchen_api_server: APIServer) -> None:
    with patch.object(
        rotkehlchen_api_server.rest_api.settings_service,
        'get_settings',
        side_effect=ValueError('boom'),
    ):
        response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))

    assert_error_response(
        response=response,
        contained_in_msg='boom',
        status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
    )
    assert response.json()['cause'] == FailureCause.INTERNAL


def test_finished_task_failures_carry_their_cause(rotkehlchen_api_server: APIServer) -> None:
    """A cancelled task is not a failure to show, a task that died is a bug to report."""
    rest_api = rotkehlchen_api_server.rest_api
    cancelled = MagicMock(
        task_id=9001,
        client_id=None,  # spawned without a client id, like the request reading it below
        redact_api_payload=False,
        exception=TaskCancelledError(),
        cancellation_token=None,
    )
    died = MagicMock(
        task_id=9002,
        client_id=None,
        redact_api_payload=False,
        exception=(error := ValueError('boom')),
        exc_info=(ValueError, error, None),
        cancellation_token=None,
    )
    with rest_api.task_lock:
        rest_api.rotkehlchen.api_tasks.extend((cancelled, died))
    try:
        rest_api._handle_task_death(cancelled)
        rest_api._handle_task_death(died)
        assert rest_api.task_results[9001] == FailResult(
            '',
            HTTPStatus.OK,
            FailureCause.CANCELLED,
        )
        assert rest_api.task_results[9002] == FailResult(
            'The backend query task died unexpectedly: boom',
            HTTPStatus.INTERNAL_SERVER_ERROR,
            FailureCause.INTERNAL,
        )

        response = requests.get(
            api_url_for(rotkehlchen_api_server, 'specific_async_tasks_resource', task_id=9002),
        )
        assert response.status_code == HTTPStatus.OK
        assert (data := response.json()['result'])['status_code'] == HTTPStatus.INTERNAL_SERVER_ERROR  # noqa: E501
        assert data['outcome']['cause'] == FailureCause.INTERNAL
    finally:
        with rest_api.task_lock:
            rest_api.rotkehlchen.api_tasks[:] = [
                x for x in rest_api.rotkehlchen.api_tasks if x not in (cancelled, died)
            ]
            rest_api.task_results.pop(9001, None)


def test_not_found_task_is_not_found(rotkehlchen_api_server: APIServer) -> None:
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'specific_async_tasks_resource', task_id=424242),
    )
    assert_error_response(
        response=response,
        status_code=HTTPStatus.NOT_FOUND,
        result_exists=True,  # the not-found task status
    )
    assert response.json()['cause'] == FailureCause.NOT_FOUND


ENS_LOOKUP: Final = 'rotkehlchen.chain.ethereum.node_inquirer.EthereumInquirer.ens_lookup'


@pytest.mark.parametrize('blockchain', ['BTC', 'eth'])
def test_remote_failure_validating_a_name_keeps_its_cause(
        rotkehlchen_api_server: APIServer,
        blockchain: str,
) -> None:
    """An unreachable node says nothing about the name, so a retry can still resolve it"""
    with patch(
        ENS_LOOKUP,
        side_effect=RemoteError('all nodes failed', cause=FailureCause.NETWORK),
    ):
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'blockchainsaccountsresource',
                blockchain=blockchain,
            ),
            json={'accounts': [{'address': 'rotki.eth'}]},
        )

    assert_error_response(
        response=response,
        contained_in_msg='could not be resolved',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert response.json()['cause'] == FailureCause.NETWORK
    assert list(json.loads(response.json()['message'])) == ['address']


def test_remote_failure_validating_a_name_in_a_task_keeps_its_cause(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Accounts validate inside the task when async, which is a separate error path"""
    with patch(
        ENS_LOOKUP,
        side_effect=RemoteError('all nodes failed', cause=FailureCause.NETWORK),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'blockchainsaccountsresource', blockchain='eth'),
            json={'accounts': [{'address': 'rotki.eth'}], 'async_query': True},
        )
        outcome = wait_for_async_task(
            rotkehlchen_api_server,
            assert_ok_async_response(response),
        )

    assert outcome['status_code'] == HTTPStatus.BAD_REQUEST
    assert outcome['cause'] == FailureCause.NETWORK
    assert 'could not be resolved' in outcome['message']


def test_unreachable_node_resolving_a_name_is_not_a_missing_name(
        rotkehlchen_api_server: APIServer,
) -> None:
    with patch(
        ENS_LOOKUP,
        side_effect=RemoteError('all nodes failed', cause=FailureCause.NETWORK),
    ):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'resolveensresource'),
            json={'name': 'rotki.eth'},
        )

    assert_error_response(response=response, status_code=HTTPStatus.NOT_FOUND)
    assert response.json()['cause'] == FailureCause.NETWORK


def test_unreachable_oracle_validating_an_asset_keeps_its_cause(
        rotkehlchen_api_server: APIServer,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    with patch.object(
        rotki.coingecko,
        'all_coins',
        side_effect=RemoteError('coingecko is down', cause=FailureCause.NETWORK),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'allassetsresource'),
            json={
                'asset_type': 'own chain',
                'name': 'Some token',
                'symbol': 'SMT',
                'coingecko': 'some-token',
            },
        )

    assert_error_response(
        response=response,
        contained_in_msg='problem communicating with coingecko',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert response.json()['cause'] == FailureCause.NETWORK


@pytest.mark.parametrize('ethereum_modules', [['eth2']])
def test_unreachable_beacon_node_in_settings_keeps_its_cause(
        rotkehlchen_api_server: APIServer,
) -> None:
    eth2 = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.get_module('eth2')
    assert eth2 is not None
    with patch.object(
        eth2.beacon_inquirer,
        'set_rpc_endpoint',
        side_effect=RemoteError('connection refused', cause=FailureCause.NETWORK),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'beacon_rpc_endpoint': 'http://lighthouse.example:6969'}},
        )

    assert_error_response(
        response=response,
        contained_in_msg='connection refused',
        status_code=HTTPStatus.CONFLICT,
    )
    assert response.json()['cause'] == FailureCause.NETWORK
