from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.feature_flags import ROTKI_ACCOUNTING_UPDATE
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer

pytestmark = pytest.mark.accounting_update


def test_liquidity_pools(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'liquiditypoolsresource')
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    address = make_evm_address()
    data = {'chain_id': 1, 'address': str(address).lower()}
    eth = assert_proper_sync_response_with_result(requests.put(url, json=data | {'label': 'LP'}))
    assert eth['created_at'] > 0
    assert eth == {
        'chain_id': 1,
        'address': address,
        'lp_token_address': None,
        'label': 'LP',
        'created_at': eth['created_at'],
    }
    assert_error_response(
        requests.put(url, json=data),
        contained_in_msg='already exists',
        status_code=HTTPStatus.CONFLICT,
    )
    share_token = make_evm_address()
    base = assert_proper_sync_response_with_result(requests.put(
        url, json=data | {'chain_id': 8453, 'lp_token_address': str(share_token).lower()},
    ))
    assert base['label'] is None
    assert base['lp_token_address'] == share_token
    assert assert_proper_sync_response_with_result(requests.get(url)) == [eth, base]
    filtered = requests.get(url, params={'chain_id': 1})
    assert assert_proper_sync_response_with_result(filtered) == [eth]
    assert_simple_ok_response(requests.delete(url, json=data))
    assert_error_response(
        requests.delete(url, json=data),
        contained_in_msg='not found',
        status_code=HTTPStatus.NOT_FOUND,
    )
    assert assert_proper_sync_response_with_result(requests.get(url)) == [base]


def test_pool_validation(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'liquiditypoolsresource')
    for chain_id in (True, 1.5, 987654, 'ethereum'):
        assert_error_response(
            requests.put(url, json={'chain_id': chain_id, 'address': make_evm_address()}),
            contained_in_msg='Unsupported EVM chain ID',
        )

    assert_error_response(
        requests.put(url, json={'chain_id': 1, 'address': 'invalid'}),
        contained_in_msg='not an ethereum address',
    )
    assert_error_response(
        requests.put(url, json={
            'chain_id': 1,
            'address': make_evm_address(),
            'lp_token_address': 'invalid',
        }),
        contained_in_msg='not an ethereum address',
    )
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


def test_lp_profit_method(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    key = 'lp_profit_calculation_method'
    assert assert_proper_sync_response_with_result(requests.get(url))[key] == 'value'
    for method in ('token', 'hybrid', 'value'):
        response = requests.put(url, json={'settings': {key: method}})
        assert assert_proper_sync_response_with_result(response)[key] == method
        assert assert_proper_sync_response_with_result(requests.get(url))[key] == method

    assert_error_response(
        requests.put(url, json={'settings': {key: 'invalid'}}),
        contained_in_msg=key,
    )


def test_trigger_pool_profit_processing(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'triggertaskresource')
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    task = {'task': 'liquidity_pool_profit_processing', 'async_query': False}
    address = make_evm_address()
    filters = {'protocol': 'uniswap-v2', 'chain_id': 1, 'pool_address': str(address).lower()}
    with patch.object(
        task_manager, 'trigger_liquidity_pool_profit_processing', return_value=True,
    ) as trigger:
        assert assert_proper_response_with_result(
            requests.post(url, json=task | filters | {'async_query': True}),
            rotkehlchen_api_server,
            async_query=True,
        ) is True
        trigger.assert_called_once_with(
            protocol='uniswap-v2', chain_id=ChainID.ETHEREUM, pool_address=address,
        )
        trigger.reset_mock()
        assert_simple_ok_response(requests.post(url, json=task))
        trigger.assert_called_once_with(protocol=None, chain_id=None, pool_address=None)

    for name, value in filters.items():
        assert_error_response(
            requests.post(url, json={'task': 'cost_basis_reprocessing', name: value}),
            contained_in_msg='Pool filters require liquidity pool profit processing',
        )


def test_liquidity_pool_feature_gate(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ROTKI_ACCOUNTING_UPDATE)
    url = api_url_for(rotkehlchen_api_server, 'liquiditypoolsresource')
    data = {'chain_id': 1, 'address': make_evm_address()}
    for response in (
        requests.get(url), requests.put(url, json=data), requests.delete(url, json=data),
    ):
        assert_error_response(
            response,
            contained_in_msg='Liquidity pools are disabled',
            status_code=HTTPStatus.NOT_FOUND,
        )

    assert_error_response(
        requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={'task': 'liquidity_pool_profit_processing', 'async_query': False},
        ),
        contained_in_msg='Liquidity pool profit processing is disabled',
        status_code=HTTPStatus.NOT_FOUND,
    )
