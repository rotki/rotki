from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import requests

from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_EUR, A_USD
from rotkehlchen.fval import FVal
from rotkehlchen.inquirer import CurrentPriceOracle, Inquirer
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.constants import A_GNO

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


def _query_usd_prices(server: APIServer) -> dict[str, list]:
    return assert_proper_sync_response_with_result(requests.post(
        api_url_for(server, 'latestassetspriceresource'),
        json={
            'assets': [A_GNO.identifier, A_ETH.identifier],
            'target_asset': A_USD.identifier,
            'ignore_cache': True,  # GNO is priced afresh, so through the current price of ETH
        },
    ))['assets']


@pytest.mark.parametrize('should_mock_current_price_queries', [False])
def test_valuation_excluded_assets(rotkehlchen_api_server: APIServer) -> None:
    """Excluding an asset from current valuation zeroes its current price without a query, while
    an asset priced through it still gets its value. Including it again restores its price, and
    the choice survives a reload of the Inquirer, as at login."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    for from_asset, to_asset, price in ((A_GNO, A_ETH, '2'), (A_ETH, A_USD, '10')):
        assert_proper_response(requests.put(
            api_url_for(rotkehlchen_api_server, 'latestassetspriceresource'),
            json={'from_asset': from_asset.identifier, 'to_asset': to_asset.identifier, 'price': price},  # noqa: E501
        ))

    assert _query_usd_prices(rotkehlchen_api_server) == {
        A_GNO.identifier: ['20', (manual := CurrentPriceOracle.MANUALCURRENT.value)],
        A_ETH.identifier: ['10', manual],
    }

    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
        json={'assets': [A_ETH.identifier]},
    ))
    assert result == {'successful': [A_ETH.identifier], 'no_action': []}
    assert assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
    )) == [A_ETH.identifier]
    # GNO is priced in ETH, and ETH is still valued as the component of the GNO price
    assert _query_usd_prices(rotkehlchen_api_server) == {
        A_GNO.identifier: ['20', manual],
        A_ETH.identifier: ['0', CurrentPriceOracle.BLOCKCHAIN.value],
    }
    # only valuing ETH as a holding is skipped, so a price quoted in ETH, as an NFT's, still works
    assert Inquirer.find_holding_prices([A_ETH, A_GNO]) == {
        A_ETH: ZERO,
        A_GNO: 2 * Inquirer.find_main_currency_price(A_ETH),
    }
    assert Inquirer.find_usd_price(A_ETH) == FVal(10)

    # the exclusion is read back from the DB, as the login does after Inquirer.clear()
    Inquirer.valuation_excluded_ids = frozenset()
    rotki.data.load_valuation_excluded_assets()
    assert Inquirer.valuation_excluded_ids == {A_ETH.identifier}

    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
        json={'assets': [A_ETH.identifier, A_GNO.identifier]},
    ))
    assert result == {'successful': [A_GNO.identifier], 'no_action': [A_ETH.identifier]}
    assert _query_usd_prices(rotkehlchen_api_server) == {
        A_GNO.identifier: ['0', (blockchain := CurrentPriceOracle.BLOCKCHAIN.value)],
        A_ETH.identifier: ['0', blockchain],
    }

    result = assert_proper_sync_response_with_result(requests.delete(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
        json={'assets': [A_ETH.identifier, A_GNO.identifier]},
    ))
    assert set(result['successful']) == {A_ETH.identifier, A_GNO.identifier}
    assert result['no_action'] == []
    assert _query_usd_prices(rotkehlchen_api_server) == {
        A_GNO.identifier: ['20', manual],
        A_ETH.identifier: ['10', manual],
    }
    with rotki.data.db.conn.read_ctx() as cursor:
        assert rotki.data.db.get_valuation_excluded_asset_ids(cursor) == set()
    assert Inquirer.valuation_excluded_ids == frozenset()
    assert Inquirer.find_usd_price(A_ETH) == FVal(10)


def test_valuation_excluded_assets_errors(rotkehlchen_api_server: APIServer) -> None:
    """Fiat assets price everything else, so they can't be excluded, and unknown assets fail"""
    for assets, error in (
            ([A_ETH.identifier, A_EUR.identifier], 'Fiat assets can not be excluded from current valuation: EUR'),  # noqa: E501
            (['NOTANASSET'], 'Unknown asset NOTANASSET'),
    ):
        assert_error_response(
            response=requests.put(
                api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
                json={'assets': assets},
            ),
            contained_in_msg=error,
            status_code=HTTPStatus.BAD_REQUEST,
        )
    with rotkehlchen_api_server.rest_api.rotkehlchen.data.db.conn.read_ctx() as cursor:
        assert rotkehlchen_api_server.rest_api.rotkehlchen.data.db.get_valuation_excluded_asset_ids(cursor) == set()  # noqa: E501


def test_remove_exclusion_of_deleted_asset(rotkehlchen_api_server: APIServer) -> None:
    """An exclusion that outlived its deleted asset can still be removed by its identifier"""
    with (db := rotkehlchen_api_server.rest_api.rotkehlchen.data.db).user_write() as write_cursor:
        db.add_valuation_excluded_assets(write_cursor, [(deleted_id := 'a-deleted-custom-asset')])

    result = assert_proper_sync_response_with_result(requests.delete(
        api_url_for(rotkehlchen_api_server, 'valuationexcludedassetsresource'),
        json={'assets': [deleted_id]},
    ))
    assert result == {'successful': [deleted_id], 'no_action': []}
    with db.conn.read_ctx() as cursor:
        assert db.get_valuation_excluded_asset_ids(cursor) == set()
