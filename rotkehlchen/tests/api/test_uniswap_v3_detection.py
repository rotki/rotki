from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V3
from rotkehlchen.chain.evm.decoding.uniswap.v3.constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES
from rotkehlchen.constants.assets import A_WETH_BASE
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_sync_response_with_result,
    wait_for_async_task_with_result,
)
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import ChainID, SupportedBlockchain

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
def test_detect_uniswap_v3_positions(
        rotkehlchen_api_server: APIServer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    """Discover positions without events and keep them through ordinary token detection."""
    tokens = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.base.tokens
    url = api_url_for(
        rotkehlchen_api_server,
        'detectuniswapv3positionsresource',
        blockchain='base',
    )
    with tokens.db.user_write() as cursor:
        tokens.db.save_tokens_for_address(
            write_cursor=cursor,
            address=(address := base_accounts[0]),
            blockchain=SupportedBlockchain.BASE,
            tokens=[A_WETH_BASE],
        )

    _, timestamp = tokens.detect_tokens(only_cache=True, addresses=base_accounts)[address]
    with (
        patch.object(tokens.evm_inquirer, 'call_contract', return_value=2) as balance_of,
        patch.object(tokens.evm_inquirer, 'multicall', side_effect=[
            [(123).to_bytes(32), (456).to_bytes(32)],
            [(2).to_bytes(32), *([bytes.fromhex(address[2:]).rjust(32, b'\x00')] * 2)],
        ]) as multicall,
    ):
        task_id = assert_ok_async_response(requests.post(
            url,
            json={'address': address, 'async_query': True},
        ))
        assert wait_for_async_task_with_result(rotkehlchen_api_server, task_id) == {'count': 2}

    assert balance_of.call_args.kwargs['contract_address'] == UNISWAP_V3_NFT_MANAGER_ADDRESSES[ChainID.BASE]  # noqa: E501
    assert balance_of.call_args.kwargs['method_name'] == 'balanceOf'
    assert balance_of.call_args.kwargs['arguments'] == [address]
    assert len(multicall.call_args_list[0].args[0]) == 2
    assert len(multicall.call_args.kwargs['calls']) == 3
    cached, updated = tokens.detect_tokens(only_cache=True, addresses=base_accounts)[address]
    assert updated == timestamp
    assert cached is not None and A_WETH_BASE in cached
    positions = [t for t in cached if t.protocol == CPT_UNISWAP_V3]
    assert {t.symbol for t in positions} == {'UNI-V3-POS-123', 'UNI-V3-POS-456'}

    with (
        patch.object(tokens, '_detect_tokens', return_value=({address: [A_WETH_BASE]}, set(), {})),
        patch.object(tokens.evm_inquirer, 'multicall_2', return_value=[
            (True, bytes.fromhex(address[2:]).rjust(32, b'\x00')),
        ] * 2),
        patch.object(tokens.evm_inquirer, 'multicall_specific') as enumerate_positions,
    ):
        redetected, _ = tokens.detect_tokens(only_cache=False, addresses=base_accounts)[address]
        enumerate_positions.assert_not_called()
        assert set(redetected or []) == set(cached)

    with (
        patch.object(tokens.evm_inquirer, 'call_contract', return_value=2),
        patch.object(tokens.evm_inquirer, 'multicall_specific', return_value=[(123,), (123,)]),
    ):
        assert_error_response(
            requests.post(url, json={'address': address}),
            contained_in_msg='Incomplete Uniswap V3',
            status_code=HTTPStatus.BAD_GATEWAY,
        )
        assert set(tokens.detect_tokens(True, base_accounts)[address][0] or []) == set(cached)

    def disable_during_query(**_kwargs: object) -> int:
        CachedSettings().update_entry(
            'disabled_chain_queries',
            {SupportedBlockchain.BASE: frozenset()},
        )
        return 0

    with patch.object(tokens.evm_inquirer, 'call_contract', side_effect=disable_during_query):
        try:
            assert_error_response(
                requests.post(url, json={'address': address}),
                status_code=HTTPStatus.CONFLICT,
            )
        finally:
            CachedSettings().update_entry('disabled_chain_queries', {})
        assert set(tokens.detect_tokens(True, base_accounts)[address][0] or []) == set(cached)

    with (
        patch.object(tokens.evm_inquirer, 'call_contract', return_value=0),
        patch.object(tokens.evm_inquirer, 'multicall_specific') as enumerate_positions,
    ):
        assert assert_proper_sync_response_with_result(
            requests.post(url, json={'address': address}),
        ) == {'count': 0}
        enumerate_positions.assert_not_called()
        assert tokens.detect_tokens(True, base_accounts)[address][0] == [A_WETH_BASE]


@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
def test_uniswap_v3_detection_errors(
        rotkehlchen_api_server: APIServer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    """Reject unsupported scopes before RPC and report failures without caching partial batches."""
    tokens = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.base.tokens
    url = api_url_for(
        rotkehlchen_api_server,
        'detectuniswapv3positionsresource',
        blockchain='base',
    )
    with patch.object(tokens.evm_inquirer, 'call_contract', return_value=101) as balance_of:
        assert_error_response(requests.post(url, json={}))
        assert_error_response(requests.post(
            url.replace('/base/', '/gnosis/'),
            json={'address': (address := base_accounts[0])},
        ))
        assert_error_response(
            requests.post(url, json={'address': make_evm_address()}),
            status_code=HTTPStatus.CONFLICT,
        )
        CachedSettings().update_entry(
            'disabled_chain_queries',
            {SupportedBlockchain.BASE: frozenset({address})},
        )
        try:
            assert_error_response(
                requests.post(url, json={'address': address}),
                status_code=HTTPStatus.CONFLICT,
            )
        finally:
            CachedSettings().update_entry('disabled_chain_queries', {})

        balance_of.assert_not_called()
        with patch.object(
            tokens.evm_inquirer,
            'multicall_specific',
            side_effect=[
                [(i,) for i in range(100)],
                RemoteError('Failed batch', cause=FailureCause.BAD_DATA),
            ],
        ) as query:
            assert_error_response(
                requests.post(url, json={'address': address}),
                contained_in_msg='Failed batch',
                status_code=HTTPStatus.BAD_GATEWAY,
            )
            assert query.call_args.kwargs['arguments'] == [[address, 100]]
            assert tokens.detect_tokens(True, base_accounts)[address] == (None, None)
