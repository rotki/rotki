import dataclasses
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import fields
from http import HTTPStatus
from threading import Event
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.chain.evm.types import EvmIndexer
from rotkehlchen.constants import HOUR_IN_SECONDS
from rotkehlchen.constants.assets import A_ETH2, A_USD
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.settings import (
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_QUERY_RETRY_LIMIT,
    DEFAULT_READ_TIMEOUT,
    ROTKEHLCHEN_DB_VERSION,
    CachedSettings,
    DBSettings,
    ModifiableDBSettings,
)
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.oracles.structures import CurrentPriceOracle
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.constants import A_JPY
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.mock import MockWeb3
from rotkehlchen.types import (
    ApiKey,
    ChainID,
    ChecksumEvmAddress,
    CostBasisMethod,
    ExternalService,
    ExternalServiceApiCredentials,
    LiquidityPoolProfitCalculationMethod,
    ModuleName,
    SupportedBlockchain,
    Timestamp,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.drivers.sqlite import DBCursor


@pytest.mark.parametrize('should_mock_settings', [False])
def test_cached_settings(
        rotkehlchen_api_server: APIServer,
        username: str,
        db_password: str,
    ) -> None:
    """Make sure that querying cached settings works"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen

    # Make sure that the initialized cached settings match the database settings
    with rotki.data.db.conn.read_ctx() as cursor:
        db_settings = rotki.data.db.get_settings(cursor)

    cached_settings = CachedSettings().get_settings()
    for field in fields(cached_settings):
        if field.name == 'last_write_ts':  # last_write_ts is not cached
            continue
        assert getattr(cached_settings, field.name) == getattr(db_settings, field.name)

    # Make sure that the cached settings are initialized with the default values
    assert CachedSettings().get_query_retry_limit() == DEFAULT_QUERY_RETRY_LIMIT
    assert CachedSettings().get_timeout_tuple() == (DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT)

    # update a few settings
    data: dict[str, Any] = {
        'settings': {
            'query_retry_limit': 3,
            'connect_timeout': 45,
            'read_timeout': 45,
            'submit_usage_analytics': True,
            'mcp_privacy_mode': 'strict',
        },
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_proper_response(response)
    json_data = response.json()

    # Make sure the settings in the database were updated
    assert json_data['result']['query_retry_limit'] == 3
    assert json_data['result']['connect_timeout'] == 45
    assert json_data['result']['read_timeout'] == 45
    assert json_data['result']['submit_usage_analytics'] is True
    assert json_data['result']['mcp_privacy_mode'] == 'strict'

    # Now make sure that the cached settings are also updated
    assert CachedSettings().get_query_retry_limit() == 3
    assert CachedSettings().get_timeout_tuple() == (45, 45)
    assert CachedSettings().get_entry('submit_usage_analytics') is True
    assert CachedSettings().get_entry('mcp_privacy_mode') == 'strict'

    # log the user out and make sure cached settings are reset to default values
    data = {'action': 'logout'}
    response = requests.patch(
        api_url_for(rotkehlchen_api_server, 'usersbynameresource', name=username),
        json=data,
    )
    assert_simple_ok_response(response)
    assert rotki.user_is_logged_in is False

    # Make sure that the cached settings are reset after logout
    assert CachedSettings().get_settings() == DBSettings()

    # Login again, we'd expect settings to remain updated
    data = {'password': db_password, 'sync_approval': 'unknown', 'resume_from_backup': False}
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'usersbynameresource', name=username),
        json=data,
    )
    assert_proper_response(response)
    assert rotki.user_is_logged_in is True

    # Cached settings and DBSettings match
    with rotki.data.db.conn.read_ctx() as cursor:  # type: ignore
        db_settings = rotki.data.db.get_settings(cursor)

    cached_settings = CachedSettings().get_settings()
    for field in fields(cached_settings):
        if field.name == 'last_write_ts':  # last_write_ts is not cached
            continue
        assert getattr(cached_settings, field.name) == getattr(db_settings, field.name)

    # API gives us the expected (updated) settings
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_proper_response(response)
    json_data = response.json()

    assert json_data['result']['query_retry_limit'] == 3
    assert json_data['result']['connect_timeout'] == 45
    assert json_data['result']['read_timeout'] == 45
    assert json_data['result']['submit_usage_analytics'] is True


def test_uk_cost_basis_setting(rotkehlchen_api_server: APIServer) -> None:
    """UK is opt-in. Accounting overrides must leave the saved preferences untouched."""
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    original = requests.get(url).json()['result']
    assert original['cost_basis_method'] == 'fifo'
    for method in ('uk', 'fifo'):
        response = requests.put(url, json={'settings': {'cost_basis_method': method}})
        assert_proper_response(response)
        settings = requests.get(url).json()['result']
        assert settings['cost_basis_method'] == method
        assert settings['wallet_based_cost_tracking'] == original['wallet_based_cost_tracking']
        assert settings['taxfree_after_period'] == original['taxfree_after_period']


def test_querying_settings(rotkehlchen_api_server: APIServer, username: str) -> None:
    """Make sure that querying settings works for logged in user"""
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_proper_response(response)
    json_data = response.json()

    result = json_data['result']
    assert json_data['message'] == ''
    assert result['version'] == ROTKEHLCHEN_DB_VERSION
    for setting in dataclasses.fields(DBSettings):
        if setting.name == 'frontend_settings':
            assert setting.name not in result
            continue
        assert setting.name in result

    # Logout of the active user
    data = {'action': 'logout'}
    response = requests.patch(
        api_url_for(rotkehlchen_api_server, 'usersbynameresource', name=username),
        json=data,
    )
    assert_simple_ok_response(response)

    # and now with no logged in user it should fail
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_error_response(
        response=response,
        contained_in_msg='No user is currently logged in',
        status_code=HTTPStatus.UNAUTHORIZED,
    )


def test_france_cost_basis_settings(rotkehlchen_api_server: APIServer) -> None:
    """Validate partial updates against the other saved setting in both directions."""
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    assert_proper_sync_response_with_result(requests.put(url, json={
        'settings': {'main_currency': 'USD', 'cost_basis_method': 'fifo'},
    }))
    assert_error_response(
        requests.put(url, json={'settings': {'cost_basis_method': 'france'}}),
        contained_in_msg='France cost basis method requires EUR',
        status_code=HTTPStatus.CONFLICT,
    )
    result = assert_proper_sync_response_with_result(requests.put(url, json={
        'settings': {'main_currency': 'EUR', 'cost_basis_method': 'france'},
    }))
    assert result['cost_basis_method'] == 'france'
    assert result['main_currency'] == 'EUR'
    assert_error_response(
        requests.put(url, json={'settings': {'main_currency': 'USD'}}),
        contained_in_msg='Select another cost basis method before switching',
        status_code=HTTPStatus.CONFLICT,
    )
    saved = assert_proper_sync_response_with_result(requests.get(url))
    assert saved['cost_basis_method'] == 'france'
    assert saved['main_currency'] == 'EUR'
    result = assert_proper_sync_response_with_result(requests.put(url, json={
        'settings': {'main_currency': 'USD', 'cost_basis_method': 'fifo'},
    }))
    assert result['cost_basis_method'] == 'fifo'


@pytest.mark.parametrize('currency_first', [False, True])
def test_france_parallel_settings(
        rotkehlchen_api_server: APIServer,
        currency_first: bool,
) -> None:
    """A concurrent save can change the other half of the EUR requirement before commit."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    assert_proper_sync_response_with_result(requests.put(url, json={
        'settings': {'main_currency': 'EUR', 'cost_basis_method': 'fifo'},
    }))
    write = db.user_write

    @contextmanager
    def interleaved_write() -> Generator[DBCursor]:
        with write() as cursor:
            db.set_settings(cursor, (
                ModifiableDBSettings(main_currency=A_USD.resolve_to_asset_with_oracles())
                if currency_first else
                ModifiableDBSettings(cost_basis_method=CostBasisMethod.FRANCE)
            ))
        with write() as cursor:
            yield cursor

    with patch.object(db, 'user_write', interleaved_write):
        response = requests.put(url, json={'settings': (
            {'cost_basis_method': 'france'} if currency_first else {'main_currency': 'USD'}
        )})
    assert_error_response(response, contained_in_msg='EUR', status_code=HTTPStatus.CONFLICT)
    saved = assert_proper_sync_response_with_result(requests.get(url))
    assert saved['cost_basis_method'] == ('fifo' if currency_first else 'france')
    assert saved['main_currency'] == ('USD' if currency_first else 'EUR')


def test_obsolete_report_settings_in_existing_profile(rotkehlchen_api_server: APIServer) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    obsolete = {
        'pnl_csv_with_formulas', 'pnl_csv_have_summary',
        'calculate_past_cost_basis', 'use_asset_collections_in_cost_basis',
    }
    with db.user_write() as cursor:
        cursor.executemany(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            [(key, 'True') for key in obsolete],
        )

    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
    ))
    assert obsolete.isdisjoint(result)
    assert 'cost_basis_method' in result


def test_canada_cost_basis_setting(rotkehlchen_api_server: APIServer) -> None:
    """Selecting Canada leaves the preferences for other methods intact."""
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    initial = assert_proper_sync_response_with_result(requests.get(url))
    assert initial['cost_basis_method'] == 'fifo'
    preferences = {'wallet_based_cost_tracking': True, 'taxfree_after_period': 86400}
    for method in ('canada', 'acb'):
        settings = {'cost_basis_method': method, **preferences}
        saved = assert_proper_sync_response_with_result(requests.put(
            url, json={'settings': settings},
        ))
        loaded = assert_proper_sync_response_with_result(requests.get(url))
        for key, value in settings.items():
            assert saved[key] == loaded[key] == value


def test_set_settings(rotkehlchen_api_server: APIServer) -> None:
    """Happy case settings modification test"""
    # Get the starting settings
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_proper_response(response)
    json_data = response.json()
    original_settings = {
        name: value
        for name, value in json_data['result'].items()
        if name in ModifiableDBSettings._fields
    }
    assert json_data['message'] == ''
    # Create new settings which modify all of the original ones
    new_settings = {}
    unmodifiable_settings = (
        'version',
        'last_write_ts',
        'have_premium',
        'last_data_migration',
    )
    for setting, raw_value in original_settings.items():
        if setting in unmodifiable_settings:
            continue
        value: str | list[str | dict] | dict[str, list[str]] | int | None = None
        if setting == 'date_display_format':
            value = '%d/%m/%Y-%H:%M:%S'
        elif setting == 'holding_period_unit':
            value = 'months'
        elif setting == 'holding_period_enabled':
            continue  # exercised separately, incompatible with the active tax-free period
        elif setting == 'main_currency':
            value = 'JPY'
        elif type(raw_value) is bool:  # pylint: disable=unidiomatic-typecheck
            # here and below we HAVE to use type() equality checks since
            # isinstance of a bool succeeds for both bool and int (due to inheritance)
            value = not raw_value
        elif type(raw_value) is int:  # pylint: disable=unidiomatic-typecheck
            value = raw_value + 1
        elif setting == 'active_modules':
            value = ['makerdao_vaults']
        elif setting == 'ksm_rpc_endpoint':
            value = 'http://kusama.node.com:9933'
        elif setting == 'dot_rpc_endpoint':
            value = 'http://polkadot.node.com:9934'
        elif setting == 'beacon_rpc_endpoint':
            value = 'http://lighthouse.mynode.com:6969'
        elif setting == 'btc_mempool_api':
            value = 'http://localhost:4080'
        elif setting == 'current_price_oracles':
            value = ['coingecko', 'cryptocompare', 'uniswapv2', 'uniswapv3']
        elif setting == 'historical_price_oracles':
            value = ['coingecko', 'cryptocompare']
        elif setting == 'evm_indexers_order':
            value = {'ethereum': ['routescan', 'blockscout', 'etherscan'], 'optimism': ['etherscan', 'blockscout', 'routescan'], 'polygon_pos': ['etherscan', 'blockscout', 'routescan'], 'arbitrum_one': ['etherscan', 'blockscout', 'routescan'], 'base': ['etherscan', 'blockscout', 'routescan'], 'gnosis': ['etherscan', 'blockscout', 'routescan'], 'scroll': ['etherscan', 'blockscout', 'routescan'], 'binance_sc': ['etherscan', 'blockscout', 'routescan']}  # noqa: E501
        elif setting == 'default_evm_indexer_order':
            value = ['etherscan', 'blockscout', 'routescan']
        elif setting == 'non_syncing_exchanges':
            value = ['a-connection-identifier']
        elif setting == 'evmchains_to_skip_detection':
            value = [x.serialize() for x in (SupportedBlockchain.POLYGON_POS, SupportedBlockchain.BASE, SupportedBlockchain.ETHEREUM, SupportedBlockchain.AVALANCHE)]  # noqa: E501
        elif setting == 'disabled_chain_queries':
            value = {
                SupportedBlockchain.GNOSIS.serialize(): [],
                SupportedBlockchain.ETHEREUM.serialize(): ['0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c'],  # noqa: E501
            }
        elif setting == 'cost_basis_method':
            value = CostBasisMethod.LIFO.serialize()
        elif setting == 'lp_profit_calculation_method':
            value = LiquidityPoolProfitCalculationMethod.TOKEN.serialize()
        elif setting == 'address_name_priority':
            value = ['hardcoded_mappings', 'ethereum_tokens']
        elif setting == 'csv_export_delimiter':
            value = ';'
        elif setting == 'events_processing_frequency':
            value = HOUR_IN_SECONDS
        elif setting in (
            'asset_movement_amount_tolerance',
            'bridge_match_amount_tolerance',
            'negative_balance_dust_threshold',
        ):
            value = '0.0001'
        elif setting in ('asset_movement_time_range', 'bridge_match_time_range'):
            value = HOUR_IN_SECONDS * 2
        elif setting == 'suppress_missing_key_msg_services':
            value = [ExternalService.ETHERSCAN.serialize()]
        elif setting == 'mcp_privacy_mode':
            value = 'strict'
        elif setting == 'ipfs_gateway':
            value = 'https://my.ipfs.node'
        elif setting == 'nft_media_policy':
            value = 'all'
        elif setting == 'nft_media_whitelist':
            value = ['example.com', 'opensea.io']
        else:
            raise AssertionError(f'Unexpected setting {setting} encountered')

        new_settings[setting] = value

    mock_web3 = patch('rotkehlchen.chain.ethereum.node_inquirer.Web3', MockWeb3)
    ksm_connect_node = patch(
        'rotkehlchen.chain.substrate.manager.SubstrateManager._connect_node_or_raise',
        return_value=None,
    )
    btc_connect_node = patch(
        'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
        return_value=None,
    )
    with mock_web3, ksm_connect_node, btc_connect_node:
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': new_settings},
        )
    # Check that new settings are returned in the response
    assert_proper_response(response)
    json_data = response.json()
    assert json_data['message'] == ''
    result = json_data['result']
    assert result['version'] == ROTKEHLCHEN_DB_VERSION
    for setting, value in new_settings.items():
        msg = f'Error for {setting} setting. Expected: {value}. Got: {result[setting]}'
        assert result[setting] == value, msg

    # now check that the same settings are returned in a settings query
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_proper_response(response)
    json_data = response.json()
    result = json_data['result']
    assert json_data['message'] == ''
    for setting, value in new_settings.items():
        assert result[setting] == value


@pytest.mark.parametrize(('rpc_setting', 'error_msg'), [
    (
        'ksm_rpc_endpoint',
        'kusama failed to connect to own node at endpoint',
    ),
])
def test_set_rpc_endpoint_fail_not_set_others(
        rotkehlchen_api_server: APIServer,
        rpc_setting: tuple[str, str],
        error_msg: str,
) -> None:
    """Test that setting a non-existing eth rpc along with other settings does not modify them"""
    rpc_endpoint = 'http://working.nodes.com:8545'
    main_currency = A_JPY
    data = {'settings': {
        rpc_setting: rpc_endpoint,
        'main_currency': main_currency.identifier,
    }}

    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg=f'{error_msg} {rpc_endpoint}',
        status_code=HTTPStatus.CONFLICT,
    )

    # Get settings and make sure they have not been modified
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource'))
    assert_proper_response(response)
    json_data = response.json()
    result = json_data['result']
    assert json_data['message'] == ''
    assert result['main_currency'] != 'JPY'
    assert result[rpc_setting] != rpc_endpoint


def test_set_mempool_api_failure_keeps_its_cause(rotkehlchen_api_server: APIServer) -> None:
    """A node that refused the connection says why, rather than every failure reading as a
    conflict in the settings."""
    with patch(
        'rotkehlchen.chain.bitcoin.btc.manager.query_blockstream_like_blockheight',
        side_effect=RemoteError('slow down', cause=FailureCause.RATE_LIMITED),
    ):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'btc_mempool_api': 'https://mempool.example'}},
        )

    assert_error_response(
        response=response,
        contained_in_msg='failed to connect to https://mempool.example/api',
        status_code=HTTPStatus.CONFLICT,
    )
    assert response.json()['cause'] == FailureCause.RATE_LIMITED


def test_default_evm_indexers_orders(rotkehlchen_api_server: APIServer) -> None:
    settings = assert_proper_response_with_result(
        response=requests.get(settings_url := api_url_for(rotkehlchen_api_server, 'settingsresource')),  # noqa: E501
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert settings['default_evm_indexer_order'] == ['etherscan', 'blockscout', 'routescan']

    assert_proper_response_with_result(
        requests.put(settings_url, json={
            'settings': {'default_evm_indexer_order': ['blockscout', 'routescan']},
        }),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    settings = assert_proper_response_with_result(
        response=requests.get(settings_url),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert settings['default_evm_indexer_order'] == ['blockscout', 'routescan']


@pytest.mark.parametrize(('rpc_setting', 'initial_value'), [
    ('ksm_rpc_endpoint', 'http://kusama.example:9933'),
    ('dot_rpc_endpoint', 'http://polkadot.example:9934'),
    ('beacon_rpc_endpoint', 'http://lighthouse.mynode.com:6969'),
    ('btc_mempool_api', 'http://localhost:4080'),
    ('ipfs_gateway', 'https://my.ipfs.node/ipfs/'),
])
def test_unset_rpc_endpoint(
        rotkehlchen_api_server: APIServer,
        rpc_setting: str,
        initial_value: str,
) -> None:
    """Sending an empty string for these endpoint settings should remove the
    DB row and revert the value to the dataclass default (which itself is
    the empty string for ksm/dot/btc and the public node for beacon)."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    settings_url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    default_value = getattr(DBSettings(), rpc_setting)

    ksm_connect_node = patch(
        'rotkehlchen.chain.substrate.manager.SubstrateManager._connect_node_or_raise',
        return_value=None,
    )
    btc_connect_node = patch(
        'rotkehlchen.chain.bitcoin.btc.manager.BitcoinManager._connect_node',
        return_value=None,
    )
    beacon_set_endpoint = patch(
        'rotkehlchen.chain.ethereum.modules.eth2.beacon.BeaconInquirer.set_rpc_endpoint',
        return_value=None,
    )
    with ksm_connect_node, btc_connect_node, beacon_set_endpoint:
        response = requests.put(settings_url, json={'settings': {rpc_setting: initial_value}})
        assert_proper_response(response)
        assert response.json()['result'][rpc_setting] == initial_value

        # Sanity check: the row exists in the DB now.
        with rotki.data.db.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT value FROM settings WHERE name=?', (rpc_setting,),
            ).fetchone() == (initial_value,)

        # Now unset by sending an empty string.
        response = requests.put(settings_url, json={'settings': {rpc_setting: ''}})

    assert_proper_response(response)
    json_data = response.json()
    assert json_data['message'] == ''
    # Response reflects the dataclass default, not an empty string.
    assert json_data['result'][rpc_setting] == default_value

    # The DB row must have been removed entirely.
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM settings WHERE name=?', (rpc_setting,),
        ).fetchone() is None

    # Cached settings must also reflect the default.
    assert getattr(CachedSettings().get_settings(), rpc_setting) == default_value


@pytest.mark.parametrize('rpc_setting', [
    'ksm_rpc_endpoint',
    'dot_rpc_endpoint',
    'beacon_rpc_endpoint',
    'btc_mempool_api',
    'ipfs_gateway',
])
def test_empty_rpc_endpoint_in_db_treated_as_default(
        rotkehlchen_api_server: APIServer,
        rpc_setting: str,
) -> None:
    """An empty string already present in the DB (legacy state) must be
    deserialized as if the entry was missing, i.e. the dataclass default
    is applied."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    default_value = getattr(DBSettings(), rpc_setting)

    with rotki.data.db.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)',
            (rpc_setting, ''),
        )

    with rotki.data.db.conn.read_ctx() as cursor:
        settings = rotki.data.db.get_settings(cursor)

    assert getattr(settings, rpc_setting) == default_value


@pytest.mark.parametrize(('gateway', 'error'), [
    ('ipfs://not-a-gateway', 'must be an http(s) url'),
    ('https://user:secret@gateway.example', 'must not contain credentials'),
])
def test_invalid_ipfs_gateway(
        rotkehlchen_api_server: APIServer,
        gateway: str,
        error: str,
) -> None:
    """The custom ipfs gateway must use HTTP(S) and cannot contain credentials."""
    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'ipfs_gateway': gateway}},
        ),
        contained_in_msg=error,
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('start_with_logged_in_user', [False])
def test_new_user_conflicting_periods(rotkehlchen_api_server: APIServer) -> None:
    assert_error_response(
        requests.put(api_url_for(rotkehlchen_api_server, 'usersresource'), json={
            'name': 'conflicting-periods',
            'password': 'test',
            'initial_settings': {'holding_period_enabled': True},
        }),
        contained_in_msg='Disable the tax-free period',
    )


def test_holding_period_settings(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    defaults = assert_proper_response_with_result(requests.get(url), rotkehlchen_api_server)
    assert defaults['holding_period_enabled'] is False
    gap_limit = defaults['btc_derivation_gap_limit']
    for settings, error in (
        (
            {'holding_period_enabled': True, 'btc_derivation_gap_limit': gap_limit + 1},
            'Disable the tax-free period',
        ),
        ({'holding_period_unit': 'weeks'}, 'Must be one of'),
        ({'holding_period_length': 0}, 'Must be greater than'),
    ):
        assert_error_response(
            requests.put(url, json={'settings': settings}),
            contained_in_msg=error, status_code=HTTPStatus.BAD_REQUEST,
        )
    assert rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.btc_derivation_gap_limit == gap_limit  # noqa: E501
    result = assert_proper_response_with_result(requests.put(url, json={'settings': {
        'holding_period_enabled': True,
        'taxfree_after_period': -1,
        'holding_period_length': 12,
        'holding_period_unit': 'months',
    }}), rotkehlchen_api_server)
    assert result['btc_derivation_gap_limit'] == gap_limit
    assert result['holding_period_enabled'] is True
    assert result['holding_period_length'] == 12
    assert result['holding_period_unit'] == 'months'
    assert result['taxfree_after_period'] is None
    assert_error_response(
        requests.put(url, json={'settings': {'taxfree_after_period': 100}}),
        contained_in_msg='Disable the tax-free period', status_code=HTTPStatus.BAD_REQUEST,
    )


def test_concurrent_holding_period_settings(rotkehlchen_api_server: APIServer) -> None:
    """A competing update must validate against the first write before changing live settings."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    initial = assert_proper_response_with_result(
        requests.put(url, json={'settings': {'taxfree_after_period': -1}}),
        rotkehlchen_api_server,
    )
    gap = initial['btc_derivation_gap_limit']
    started, competing = Event(), Event()
    validate = rotki._validate_and_set_oracles
    set_settings = rotki.set_settings

    def track_request(settings: ModifiableDBSettings) -> tuple[bool, str]:
        if settings.btc_derivation_gap_limit is not None:
            competing.set()
        return set_settings(settings)

    def pause_first_request(**kwargs: Any) -> tuple[bool, str]:
        if not started.is_set():
            started.set()
            assert competing.wait(timeout=10)
        return validate(**kwargs)

    with (
        patch.object(rotki, 'set_settings', side_effect=track_request),
        patch.object(rotki, '_validate_and_set_oracles', side_effect=pause_first_request),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = pool.submit(requests.put, url, json={'settings': {'holding_period_enabled': True}})
        assert started.wait(timeout=10)
        second = requests.put(url, json={'settings': {
            'taxfree_after_period': 86400, 'btc_derivation_gap_limit': gap + 1,
        }})
        assert_proper_response(first.result(timeout=10))
        assert_error_response(
            second, contained_in_msg='Disable the tax-free period',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    assert rotki.chains_aggregator.btc_derivation_gap_limit == gap
    assert assert_proper_response_with_result(
        requests.get(url), rotkehlchen_api_server,
    )['btc_derivation_gap_limit'] == gap


def test_disable_taxfree_after_period(rotkehlchen_api_server: APIServer) -> None:
    """Test that providing -1 for the taxfree_after_period setting disables it """
    data = {
        'settings': {'taxfree_after_period': -1},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_proper_response(response)
    json_data = response.json()
    assert json_data['result']['taxfree_after_period'] is None

    # Test that any other negative value is refused
    data = {
        'settings': {'taxfree_after_period': -5},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='The taxfree_after_period value can not be negative',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Test that zero value is refused
    data = {
        'settings': {'taxfree_after_period': 0},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='The taxfree_after_period value can not be set to zero',
        status_code=HTTPStatus.BAD_REQUEST,
    )


def test_set_unknown_settings(rotkehlchen_api_server: APIServer) -> None:
    """Test that setting an unknown setting results in an error

    This is the only test for unknown arguments in marshmallow schemas after
    https://github.com/rotki/rotki/issues/532 was implemented"""
    # Unknown setting
    data = {
        'settings': {'invalid_setting': 5555},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='{"invalid_setting": ["Unknown field."',
        status_code=HTTPStatus.BAD_REQUEST,
    )


def test_set_settings_errors(rotkehlchen_api_server: APIServer) -> None:
    """set settings errors and edge cases test"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # set timeout to 1 second to timeout faster
    rotki.chains_aggregator.ethereum.node_inquirer.rpc_timeout = 1

    # Invalid type for premium_should_sync
    data: dict[str, Any] = {
        'settings': {'premium_should_sync': 444},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid type for include_crypto2crypto
    data = {
        'settings': {'include_crypto2crypto': 'ffdsdasd'},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid range for ui_floating_precision
    data = {
        'settings': {'ui_floating_precision': -1},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Floating numbers precision in the UI must be between 0 and 8',
        status_code=HTTPStatus.BAD_REQUEST,
    )
    data = {
        'settings': {'ui_floating_precision': 9},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Floating numbers precision in the UI must be between 0 and 8',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid type for ui_floating_precision
    data = {
        'settings': {'ui_floating_precision': 'dasdsds'},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid integer',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid range for taxfree_after_period
    data = {
        'settings': {'taxfree_after_period': -2},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='The taxfree_after_period value can not be negative, except',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid type for taxfree_after_period
    data = {
        'settings': {'taxfree_after_period': 'dsad'},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='dsad is not a valid integer',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid range for balance_save_frequency
    data = {
        'settings': {'balance_save_frequency': 0},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='The number of hours after which balances should be saved should be >= 1',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid range for balance_save_frequency
    data = {
        'settings': {'balance_save_frequency': 'dasdsd'},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid integer',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid type for include_gas_cost
    data = {
        'settings': {'include_gas_costs': 55.1},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid boolean',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Invalid asset for main currency
    data = {
        'settings': {'main_currency': 'DSDSDSAD'},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset DSDSDSAD',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # invalid type main currency
    data = {
        'settings': {'main_currency': 243243},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Tried to initialize an asset out of a non-string identifier',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # invalid type date_display_format
    data = {
        'settings': {'date_display_format': 124.1},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid string',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # invalid type for active modules
    data = {
        'settings': {'active_modules': 55},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='"active_modules": ["Not a valid list."',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # invalid module for active modules
    data = {
        'settings': {'active_modules': ['makerdao_dsr', 'foo']},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='"active_modules": ["foo is not a valid module"]',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # setting illegal oracle in the current price oracles is an error
    for oracle in (CurrentPriceOracle.MANUALCURRENT, CurrentPriceOracle.FIAT, CurrentPriceOracle.BLOCKCHAIN):  # noqa: E501
        data = {
            'settings': {'current_price_oracles': ['coingecko', str(oracle)]},
        }
        response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
        assert_error_response(
            response=response,
            contained_in_msg=f'"current_price_oracles": ["Invalid current price oracles given: {oracle!s}. ',  # noqa: E501
            status_code=HTTPStatus.BAD_REQUEST,
        )

    for order in (['etherscan', 'etherscan'], []):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'evm_indexers_order': {'ethereum': order}}},
        )
        assert_error_response(
            response=response,
            contained_in_msg='"evm_indexers_order": ["List of indexers has to contain unique elements and be non empty"]',  # noqa: E501
            status_code=HTTPStatus.BAD_REQUEST,
        )

    for order in (['etherscan', 'etherscan'], []):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'default_evm_indexer_order': order}},
        )
        assert_error_response(
            response=response,
            contained_in_msg='List of indexers has to contain unique elements and be non empty',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    data = {
        'settings': {'evm_indexers_order': {'unknown': ['etherscan', 'etherscan']}},
    }
    response = requests.put(api_url_for(rotkehlchen_api_server, 'settingsresource'), json=data)
    assert_error_response(
        response=response,
        contained_in_msg='"evm_indexers_order": ["Failed to deserialize evm chain value unknown"]',
        status_code=HTTPStatus.BAD_REQUEST,
    )


def test_set_evm_indexers_order(rotkehlchen_api_server: APIServer) -> None:
    settings_url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    settings = assert_proper_response_with_result(
        response=requests.get(settings_url),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert settings['evm_indexers_order'][ChainID.OPTIMISM.to_name()] == ['blockscout', 'etherscan']  # noqa: E501
    assert settings['evm_indexers_order'][ChainID.BASE.to_name()] == ['blockscout', 'etherscan']
    # etherscan only serves gnosis to paid keys, so blockscout leads and it stays as fallback
    assert settings['evm_indexers_order'][ChainID.GNOSIS.to_name()] == ['blockscout', 'etherscan']

    # try editing the order of ethereum
    assert_proper_response(
        response=requests.put(
            url=settings_url,
            json={
                'settings': {'evm_indexers_order': {'ethereum': ['blockscout', 'etherscan']}},
            },
        ),
    )

    # cached settings should be updated
    indexers = CachedSettings().get_evm_indexers_order_for_chain(ChainID.ETHEREUM)
    assert indexers == (EvmIndexer.BLOCKSCOUT, EvmIndexer.ETHERSCAN)
    # and also settings endpoint
    settings = assert_proper_response_with_result(
        response=requests.get(settings_url),
        rotkehlchen_api_server=rotkehlchen_api_server,
    )
    assert settings['evm_indexers_order'][ChainID.ETHEREUM.to_name()] == ['blockscout', 'etherscan']  # noqa: E501

    # try editing an unsupported chain
    assert_error_response(
        response=requests.put(
            url=settings_url,
            json={
                'settings': {'evm_indexers_order': {'celo': ['blockscout', 'etherscan']}},
            },
        ),
        contained_in_msg='celo does not use indexers to query transactions',
    )


def assert_queried_addresses_match(
        result: dict[ModuleName, list[ChecksumEvmAddress]],
        expected: dict[ModuleName, list[ChecksumEvmAddress]],
) -> None:
    assert len(result) == len(expected)
    for key, value in expected.items():
        assert key in result, f'Was expecting module {key} but did not find it'
        assert set(value) == set(result[key])


def test_queried_addresses_per_protocol(rotkehlchen_api_server: APIServer) -> None:
    # First add some queried addresses per protocol
    address1 = make_evm_address()
    data = {'module': 'eth2', 'address': address1}
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result == {'eth2': [address1]}

    address2 = make_evm_address()
    data = {'module': 'makerdao_vaults', 'address': address2}
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert_queried_addresses_match(result, {
        'eth2': [address1],
        'makerdao_vaults': [address2],
    })

    # add same address to another module/protocol
    data = {'module': 'eth2', 'address': address2}
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert_queried_addresses_match(result, {
        'eth2': [address1, address2],
        'makerdao_vaults': [address2],
    })

    # try to add an address that already exists for a module/protocol and assert we get an error
    data = {'module': 'eth2', 'address': address1}
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    assert_error_response(
        response=response,
        contained_in_msg=f'{address1} is already in the queried addresses for eth2',
        status_code=HTTPStatus.CONFLICT,
    )

    # add an address and then remove it
    address3 = make_evm_address()
    data = {'module': 'makerdao_dsr', 'address': address3}
    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert_queried_addresses_match(result, {
        'eth2': [address1, address2],
        'makerdao_vaults': [address2],
        'makerdao_dsr': [address3],
    })

    response = requests.delete(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    result = assert_proper_sync_response_with_result(response)
    assert_queried_addresses_match(result, {
        'eth2': [address1, address2],
        'makerdao_vaults': [address2],
    })

    # try to remove a non-existing address and module combination and assert we get an error
    data = {'module': 'makerdao_vaults', 'address': address1}
    response = requests.delete(
        api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'), json=data,
    )
    assert_error_response(
        response=response,
        contained_in_msg=f'{address1} is not in the queried addresses for makerdao_vaults',
        status_code=HTTPStatus.CONFLICT,
    )

    # test that getting the queried addresses per module works
    response = requests.get(api_url_for(rotkehlchen_api_server, 'queriedaddressesresource'))
    result = assert_proper_sync_response_with_result(response)
    assert_queried_addresses_match(result, {
        'eth2': [address1, address2],
        'makerdao_vaults': [address2],
    })


def test_excluded_exchanges_settings(rotkehlchen_api_server: APIServer) -> None:
    exchanges_input = {
        'settings': {
            'non_syncing_exchanges': ['connection-2', 'connection-1'],
        },
    }
    exchanges_expected = ['connection-1', 'connection-2']

    exchanges_bad_input = {
        'settings': {
            'non_syncing_exchanges': ['connection-1', 'connection-1'],
        },
    }

    requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json=exchanges_input,
    )
    response = requests.get(api_url_for(rotkehlchen_api_server, 'settingsresource')).json()
    assert response['result']['non_syncing_exchanges'] == exchanges_expected

    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json=exchanges_bad_input,
    )
    assert response.status_code == 400


def test_internal_fiat_oracles_rejected(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'settingsresource')
    setting = 'historical_price_oracles'
    original = assert_proper_sync_response_with_result(requests.get(url))[setting]
    for source in ('ecb', 'xratescom'):
        assert_error_response(
            response=requests.put(url, json={'settings': {setting: [source]}}),
            contained_in_msg=f'Invalid historical price oracles in: {source}',
            status_code=HTTPStatus.BAD_REQUEST,
        )
        assert assert_proper_sync_response_with_result(requests.get(url))[setting] == original


def test_update_oracles_order_settings(rotkehlchen_api_server: APIServer) -> None:
    for oracles_setting in ('historical_price_oracles', 'current_price_oracles'):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {oracles_setting: ['alchemy']}},
        )
        assert_error_response(
            response=response,
            contained_in_msg='You have enabled the Alchemy price oracle but you do not have an API key set',  # noqa: E501
            status_code=HTTPStatus.CONFLICT,
        )

    # add the api key and see that it passes.
    with rotkehlchen_api_server.rest_api.rotkehlchen.data.db.user_write() as write_cursor:
        rotkehlchen_api_server.rest_api.rotkehlchen.data.db.add_external_service_credentials(
            write_cursor=write_cursor,
            credentials=[ExternalServiceApiCredentials(
                service=ExternalService.ALCHEMY,
                api_key=ApiKey('123totallyrealapikey123'),
            )],
        )
    for oracles_setting in ('historical_price_oracles', 'current_price_oracles'):
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {oracles_setting: ['alchemy']}},
        )
        result = assert_proper_sync_response_with_result(response=response)
        assert result[oracles_setting] == ['alchemy']

    response = requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'current_price_oracles': ['defillama', 'coingecko']}},
    )
    result = assert_proper_sync_response_with_result(response=response)
    assert result['current_price_oracles'] == ['defillama', 'coingecko']


def test_suppress_missing_key_msg_services_not_overwritten(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that suppress_missing_key_msg_services is not
    overwritten when updating other settings."""
    assert assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'suppress_missing_key_msg_services': ['etherscan']}},
    ))['suppress_missing_key_msg_services'] == ['etherscan']

    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'ui_floating_precision': 4}},
    ))
    assert result['ui_floating_precision'] == 4
    assert result['suppress_missing_key_msg_services'] == ['etherscan']
    assert CachedSettings().get_settings().suppress_missing_key_msg_services == [ExternalService.ETHERSCAN]  # noqa: E501


def test_patch_frontend_settings(rotkehlchen_api_server: APIServer) -> None:
    """Test the partial update of the frontend settings blob"""
    def read_frontend() -> dict[str, Any]:
        return assert_proper_sync_response_with_result(requests.get(
            api_url_for(rotkehlchen_api_server, 'frontendsettingsresource'),
        ))

    def patch_frontend(**kwargs: Any) -> dict[str, Any]:
        """Patch, then read the persisted blob back"""
        assert assert_proper_sync_response_with_result(requests.patch(
            api_url_for(rotkehlchen_api_server, 'frontendsettingsresource'),
            json=kwargs,
        )) is True
        return read_frontend()

    # the blob starts out as the empty string, or with no row at all
    assert patch_frontend(patch={'items_per_page': 10}) == {'items_per_page': 10}
    assert patch_frontend() == {'items_per_page': 10}  # sending neither member is a no-op

    # a record valued key is replaced wholesale, not merged into
    assert patch_frontend(patch={'explorers': {
        'eth': {'address': 'https://etherscan.io/address/', 'transaction': 'https://etherscan.io/tx/'},
    }})['explorers']['eth']['address'] == 'https://etherscan.io/address/'
    assert patch_frontend(patch={'explorers': {'eth': {'transaction': 'https://myexplorer.eth/'}}})['explorers'] == {  # noqa: E501
        'eth': {'transaction': 'https://myexplorer.eth/'},
    }

    assert 'items_per_page' not in patch_frontend(remove=['items_per_page'])
    assert patch_frontend(remove=['never_was_there']) == patch_frontend()  # removing an absent key

    # a key the writing client does not know survives a write of another key
    assert patch_frontend(patch={'a_key_from_the_future': {'nested': [1, 2]}, 'scramble_data': True})['a_key_from_the_future'] == {'nested': [1, 2]}  # noqa: E501
    merged = patch_frontend(patch={'scramble_data': False})
    assert merged['a_key_from_the_future'] == {'nested': [1, 2]}
    assert merged['scramble_data'] is False

    # GET reads from the DB, so check the cache separately
    assert json.loads(CachedSettings().get_entry('frontend_settings')) == merged  # type: ignore[arg-type]  # it's a str

    # a blob that is not a JSON object is reset by the patch. No endpoint writes one, so use the DB
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    for blob in ('null', '[1, 2]', 'not json at all', ''):
        with db.user_write() as write_cursor:
            write_cursor.execute(
                "INSERT INTO settings(name, value) VALUES('frontend_settings', ?) "
                'ON CONFLICT(name) DO UPDATE SET value=?', (blob, blob),
            )

        assert read_frontend() == {}
        assert patch_frontend(patch={'items_per_page': 25}) == {'items_per_page': 25}


def test_patch_frontend_settings_key_validation(rotkehlchen_api_server: APIServer) -> None:
    """Keys with characters that would change a json path are rejected"""
    for payload in (
        {'patch': {'has.a.dot': 1}},
        {'patch': {'has"a"quote': 1}},
        {'patch': {'has[0]': 1}},
        {'patch': {'': 1}},
        {'remove': ['has.a.dot']},
    ):
        assert_error_response(
            response=requests.patch(
                api_url_for(rotkehlchen_api_server, 'frontendsettingsresource'),
                json=payload,
            ),
            status_code=HTTPStatus.BAD_REQUEST,
        )


def test_disabling_chain_queries_removes_balances_query_ts(
        rotkehlchen_api_server: APIServer,
) -> None:
    """A chain left with no active address loses its last balances query timestamp, whether
    it is disabled entirely or all its tracked addresses are. A chain with an enabled address
    keeps it since those addresses are still refreshed."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    fully_disabled, all_addresses_disabled, partially_disabled, enabled = (
        SupportedBlockchain.ETHEREUM,
        SupportedBlockchain.GNOSIS,
        SupportedBlockchain.OPTIMISM,
        SupportedBlockchain.BITCOIN,
    )
    keys = {chain: DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS.get_db_key(
        blockchain=chain.serialize(),
    ) for chain in (fully_disabled, all_addresses_disabled, partially_disabled, enabled)}
    addresses = ('0x9531C059098e3d194fF87FebB587aB07B30B1306', '0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c')  # noqa: E501
    with database.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO blockchain_accounts(blockchain, account) VALUES(?, ?)',
            [(chain.value, address) for chain in (all_addresses_disabled, partially_disabled) for address in addresses],  # noqa: E501
        )
        write_cursor.executemany(
            'INSERT INTO key_value_cache(name, value) VALUES(?, ?)',
            [(key, 1) for key in keys.values()],
        )
        write_cursor.executemany(
            'INSERT INTO blockchain_balances_cache(blockchain, address, asset, label, category, amount) '  # noqa: E501
            'VALUES(?, ?, ?, ?, ?, ?)',
            [(chain.serialize(), addresses[0], chain.get_native_token_id(), '', BalanceType.ASSET.serialize_for_db(), '1') for chain in keys],  # noqa: E501
        )

    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'disabled_chain_queries': {
            fully_disabled.serialize(): [],
            all_addresses_disabled.serialize(): list(addresses),
            partially_disabled.serialize(): [addresses[0]],
        }}},
    ))

    with database.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute(
            "SELECT name FROM key_value_cache WHERE name LIKE '%_last_balances_query_ts'",
        )} == {keys[partially_disabled], keys[enabled]}
        assert {row[0] for row in cursor.execute(
            'SELECT blockchain FROM blockchain_balances_cache',
        )} == {partially_disabled.serialize(), enabled.serialize()}

    # re-enabling must not bring back unpriced cached balances without their timestamp
    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'disabled_chain_queries': {}}},
    ))
    with database.conn.read_ctx() as cursor:
        assert {row[0] for row in cursor.execute(
            'SELECT DISTINCT blockchain FROM blockchain_balances_cache',
        )} == {partially_disabled.serialize(), enabled.serialize()}


@pytest.mark.parametrize('disabled_validator_indices', [[], [0], [0, 1], [2]])
def test_disabling_eth2_queries_preserves_enabled_validators(
        rotkehlchen_api_server: APIServer,
        disabled_validator_indices: list[int],
) -> None:
    """Validator exclusions must not clear the cache while any tracked validator is enabled."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    chain = SupportedBlockchain.ETHEREUM_BEACONCHAIN
    pubkeys = [f'0x{index:096x}' for index in range(3)]
    with database.user_write() as write_cursor:
        write_cursor.executemany(
            'INSERT INTO eth2_validators(public_key, validator_type, ownership_proportion) '
            'VALUES(?, 0, ?)',
            [(pubkey, '1') for pubkey in pubkeys[:2]],
        )
        database.set_dynamic_cache(
            write_cursor=write_cursor,
            name=DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS,
            blockchain=chain.serialize(),
            value=Timestamp(1),
        )
        write_cursor.executemany(
            'INSERT INTO blockchain_balances_cache(blockchain, address, asset, label, category, amount) '  # noqa: E501
            'VALUES(?, ?, ?, ?, ?, ?)',
            [(chain.serialize(), pubkey, A_ETH2.identifier, '', BalanceType.ASSET.serialize_for_db(), '32') for pubkey in pubkeys[:2]],  # noqa: E501
        )

    assert_proper_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'settingsresource'),
        json={'settings': {'disabled_chain_queries': {
            chain.serialize(): [pubkeys[index] for index in disabled_validator_indices],
        }}},
    ))
    result = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'blockchainbalancesresource'),
        params={'only_cache': True},
    ))
    expected_pubkeys = (
        {pubkeys[index] for index in (0, 1) if index not in disabled_validator_indices}
        if disabled_validator_indices else set()
    )
    assert {
        pubkey: balances['assets'][A_ETH2.identifier]['']['amount']
        for pubkey, balances in result['per_account'].get(chain.serialize(), {}).items()
    } == dict.fromkeys(expected_pubkeys, '32')
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            (DBCacheDynamic.LAST_BLOCKCHAIN_BALANCES_QUERY_TS.get_db_key(
                blockchain=chain.serialize(),
            ),),
        ).fetchone() == (('1',) if expected_pubkeys else None)


def test_negative_balance_dust_threshold_setting(rotkehlchen_api_server: APIServer) -> None:
    """Validate negative_balance_dust_threshold bounds, serialization, and stale marking."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    settings_url = api_url_for(rotkehlchen_api_server, 'settingsresource')

    response = requests.get(settings_url)
    assert_proper_response(response)
    assert response.json()['result']['negative_balance_dust_threshold'] == '0.000000000000000001'

    for invalid_value in (
        '-1',
        '-0.000000000000000001',
        '1.000000000000000001',
        '2',
        '1e1000000',
        '1e-79',
        '2.5e-78',
        '1e-999999',
        f"0.{'1' * 79}",
        'NaN',
        'Infinity',
        '-Infinity',
        'invalid',
    ):
        response = requests.put(
            settings_url,
            json={'settings': {'negative_balance_dust_threshold': invalid_value}},
        )
        assert_error_response(response=response, status_code=HTTPStatus.BAD_REQUEST)

    for raw_value, expected in (
        ('0', '0'),
        ('0e-999999', '0'),
        ('1', '1'),
        ('1e-8', '0.00000001'),
        ('1e-18', '0.000000000000000001'),
        ('2.5e-76', f"0.{'0' * 75}25"),
        ('1e-78', f"0.{'0' * 77}1"),
        ('0.000000000000000001', '0.000000000000000001'),
    ):
        response = requests.put(
            settings_url,
            json={'settings': {'negative_balance_dust_threshold': raw_value}},
        )
        assert_proper_response(response)
        assert response.json()['result']['negative_balance_dust_threshold'] == expected

    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT value FROM key_value_cache WHERE name=?',
            ('stale_balances_from_ts',),
        ).fetchone() == ('0',)


@pytest.mark.parametrize('setting', [
    {'nft_media_policy': 'none'},
    {'nft_media_whitelist': ['https://opensea.io']},
    {'nft_media_whitelist': ['opensea.io/path']},
    {'nft_media_whitelist': ['OpenSea.io']},
    {'nft_media_whitelist': ['io']},
    {'nft_media_whitelist': ['']},
])
def test_invalid_nft_media_settings(
        rotkehlchen_api_server: APIServer,
        setting: dict[str, Any],
) -> None:
    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': setting},
        ),
        contained_in_msg=next(iter(setting)),
        status_code=HTTPStatus.BAD_REQUEST,
    )
