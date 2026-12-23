from typing import TYPE_CHECKING

import pytest
import requests

from rotkehlchen.chain.evm.types import NodeName, WeightedNode
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_POLONIEX,
)
from rotkehlchen.tasks.cost_basis import COST_BASIS_RATE_LIMIT_RETRY
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_proper_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.rotkehlchen import setup_balances
from rotkehlchen.types import SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


@pytest.mark.freeze_time('2026-06-05 04:27:20 GMT', tick=True)
@pytest.mark.vcr
@pytest.mark.parametrize('number_of_eth_accounts', [0])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_BINANCE, LOCATION_POLONIEX)])
def test_query_periodic(rotkehlchen_api_server_with_exchanges: APIServer) -> None:
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    rotki.chains_aggregator.cache_ttl_secs = 0
    setup = setup_balances(rotki, ethereum_accounts=[], btc_accounts=[])
    start_ts = ts_now()
    assert setup.binance_patch is not None
    assert setup.poloniex_patch is not None
    # Query trades of an exchange to get them saved in the DB
    with setup.binance_patch, setup.poloniex_patch:
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server_with_exchanges,
                'allbalancesresource',
            ), json={'save_data': True},
        )
    assert_proper_response(response)

    response = requests.get(
        periodic_url := api_url_for(rotkehlchen_api_server_with_exchanges, 'periodicdataresource'),
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result) == 4
    assert result['running_tasks'] == rotki.task_supervisor.running_tasks_info()
    assert result[DBCacheStatic.LAST_BALANCE_SAVE.value] >= start_ts
    assert 'failed_to_connect' not in result
    connected_nodes = result['connected_nodes']
    assert len(connected_nodes) == len(list(rotki.chains_aggregator.iterate_chain_managers_with_nodes()))  # noqa: E501
    for chain_manager in rotki.chains_aggregator.iterate_chain_managers_with_nodes():
        assert connected_nodes[chain_manager.node_inquirer.blockchain.serialize()] == []
    # Non -1 value tests for these exist in test_history.py::test_query_history_timerange
    assert result[DBCacheStatic.LAST_DATA_UPLOAD_TS.value] == 0

    rotki.data.db.add_rpc_node(WeightedNode(
        identifier=100,
        node_info=NodeName(
            name='rate_limited_node',
            endpoint='https://rate-limited.example.com',
            owned=False,
            blockchain=SupportedBlockchain.ETHEREUM,
        ),
        weight=FVal('0.3'),
        active=True,
    ))
    rotki.chains_aggregator.ethereum.node_inquirer.invalidate_nodes_cache()
    rotki.chains_aggregator.ethereum.node_inquirer.failed_to_connect_nodes.add('custom node')
    rotki.chains_aggregator.ethereum.node_inquirer.mark_node_rate_limited(
        next(
            iter(rotki.chains_aggregator.ethereum.node_inquirer._get_configured_nodes()),
        ).node_info,
        '429',
    )
    response = requests.get(periodic_url)
    result = assert_proper_sync_response_with_result(response)
    assert result['failed_to_connect'] == {'eth': ['custom node']}
    assert len(result['cooling_down_nodes']['eth']) == 1
    assert 'cost_basis_stalled' not in result

    stalled_since = Timestamp(start_ts - 600)
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS, '1000')  # noqa: E501
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.COST_BASIS_STALLED_REASON, 'rate_limited')  # noqa: E501
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.COST_BASIS_STALLED_SINCE, stalled_since)  # noqa: E501
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.LAST_COST_BASIS_PROCESSING_TS, start_ts)  # noqa: E501

    response = requests.get(periodic_url)
    result = assert_proper_sync_response_with_result(response)
    assert result['cost_basis_stalled'] == {
        'reason': 'rate_limited',
        'since': stalled_since,
        'retry_at': start_ts + COST_BASIS_RATE_LIMIT_RETRY,
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('db_settings', [{'premium_should_sync': True}])
def test_query_periodic_premium_backup_failure(rotkehlchen_api_server: APIServer) -> None:
    """The failure streak of automatic backups is reported once this session attempted one"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    periodic_url = api_url_for(rotkehlchen_api_server, 'periodicdataresource')
    with rotki.data.db.conn.write_ctx() as write_cursor:
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_TS, Timestamp(1000))  # noqa: E501
        rotki.data.db.set_static_cache(write_cursor, DBCacheStatic.LAST_DATA_UPLOAD_FAILURE_REASON, 'backup_too_large')  # noqa: E501

    rotki.premium_sync_manager.upload_attempted = False
    result = assert_proper_sync_response_with_result(requests.get(periodic_url))
    assert 'premium_backup_failure' not in result

    rotki.premium_sync_manager.upload_attempted = True
    result = assert_proper_sync_response_with_result(requests.get(periodic_url))
    assert result['premium_backup_failure'] == {'since': 1000, 'reason': 'backup_too_large'}
