import json
import random
import tempfile
from copy import deepcopy
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import requests

from rotkehlchen.accounting.structures.balance import BalanceType
from rotkehlchen.api.rest_helpers.downloads import (
    current_download_session,
    discard_pending_downloads,
    register_pending_download,
)
from rotkehlchen.assets.asset import Asset, CustomAsset, EvmToken, SolanaToken
from rotkehlchen.assets.types import ASSET_TYPES_EXCLUDED_FOR_USERS, AssetType
from rotkehlchen.balances.manual import ManuallyTrackedBalance
from rotkehlchen.chain.evm.decoding.constants import ERC1155_DECIMALS
from rotkehlchen.constants.assets import A_BCH, A_BTC, A_DAI, A_DOT, A_EUR, A_USDC
from rotkehlchen.constants.misc import ONE
from rotkehlchen.constants.resolver import (
    ChainID,
    ethaddress_to_identifier,
    evm_address_to_identifier,
    solana_address_to_identifier,
    strethaddress_to_identifier,
)
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GLOBAL_DB_VERSION, GlobalDBHandler
from rotkehlchen.locations.constants import (
    LOCATION_EXTERNAL,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.factories import make_evm_address, make_solana_address
from rotkehlchen.tests.utils.messages import consume_errors
from rotkehlchen.types import TokenKind

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('coingecko_cache_coinlist', [{
    'internet-computer': {'symbol': 'ICP', 'name': 'Internet computer'},
}])
@pytest.mark.parametrize('cryptocompare_cache_coinlist', [{'ICP': {}}])
def test_add_user_assets(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        cache_coinlist: list[dict[str, dict]],
) -> None:  # pylint: disable=unused-argument
    """Test that the endpoint for adding a user asset works"""

    user_asset1 = {
        'asset_type': 'own chain',
        'name': 'foo token',
        'symbol': 'FOO',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset1_id = result['identifier']

    data = globaldb.get_asset_data(identifier=user_asset1_id, form_with_incomplete_data=False)
    assert data is not None
    assert data.identifier == user_asset1_id
    assert data.asset_type == AssetType.OWN_CHAIN
    assert data.name == user_asset1['name']
    assert data.symbol == user_asset1['symbol']
    assert data.started == user_asset1['started']

    user_asset2 = {
        'asset_type': 'stellar token',
        'name': 'goo token',
        'symbol': 'GOO',
        'started': 6,
        'forked': user_asset1_id,
        'swapped_for': 'ETH',
        'coingecko': 'internet-computer',
        'cryptocompare': 'ICP',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset2,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset2_id = result['identifier']

    data = globaldb.get_asset_data(identifier=user_asset2_id, form_with_incomplete_data=False)
    assert data is not None
    assert data.identifier == user_asset2_id
    assert data.asset_type == AssetType.STELLAR_TOKEN
    assert data.name == user_asset2['name']
    assert data.symbol == user_asset2['symbol']
    assert data.started == user_asset2['started']
    assert data.forked == user_asset2['forked']
    assert data.swapped_for == user_asset2['swapped_for']
    assert data.coingecko == user_asset2['coingecko']
    assert data.cryptocompare == user_asset2['cryptocompare']

    # Add a fiat asset with the user asset endpoint
    fiat_asset_data = {
        'identifier': 'new-fiat-asset',
        'asset_type': 'fiat',
        'name': 'Awesome new fiat asset',
        'symbol': 'NEWFIAT',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=fiat_asset_data,
    )
    assert_proper_response(response)
    resolved_eur = Asset('new-fiat-asset').resolve_to_fiat_asset()
    assert resolved_eur.name == 'Awesome new fiat asset'
    assert resolved_eur.symbol == 'NEWFIAT'

    # Add an evm token with the user asset endpoint
    new_evm_token_address = make_evm_address()
    new_evm_token_data = {
        'asset_type': 'evm token',
        'name': 'New ERC20 token',
        'symbol': 'NEWTOKEN',
        'token_kind': 'ERC20',
        'address': new_evm_token_address,
        'decimals': 18,
        'evm_chain': 'ethereum',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=new_evm_token_data,
    )
    new_token = EvmToken(evm_address_to_identifier(
        address=new_evm_token_address,
        chain_id=ChainID.ETHEREUM,
        token_type=TokenKind.ERC20,
    ))
    assert new_token.name == 'New ERC20 token'
    assert new_token.symbol == 'NEWTOKEN'

    # try to add a token type/name/symbol combo that exists
    bad_asset = {
        'asset_type': 'fiat',
        'name': 'Euro',
        'symbol': 'EUR',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = 'Failed to add fiat Euro since it already exists. Existing ids: EUR'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.CONFLICT,
    )
    # try to add non existing forked and swapped for
    bad_asset = {
        'asset_type': 'omni token',
        'name': 'Euro',
        'symbol': 'EUR',
        'forked': 'dsadsadsadasd',
        'swapped_for': 'asdsadsad',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = 'Unknown asset'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # try to add invalid coingecko
    bad_id = 'dsadsad'
    bad_asset = {
        'asset_type': 'omni token',
        'name': 'Euro',
        'symbol': 'EUR',
        'coingecko': bad_id,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = f'Given coingecko identifier {bad_id} is not valid'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # try to add invalid cryptocompare with an API key configured
    bad_id = 'dsadsad'
    bad_asset = {
        'asset_type': 'omni token',
        'name': 'Euro',
        'symbol': 'EUR',
        'cryptocompare': bad_id,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    assert_error_response(
        response=response,
        contained_in_msg=f'Given cryptocompare identifier {bad_id} is not valid',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('include_cryptocompare_key', [False])
@pytest.mark.parametrize('coingecko_cache_coinlist', [{
    'internet-computer': {'symbol': 'ICP', 'name': 'Internet computer'},
}])
def test_editing_user_assets(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        cache_coinlist: list[dict[str, dict]],
) -> None:  # pylint: disable=unused-argument
    """Test that the endpoint for editing user assets works"""

    user_asset1 = {
        'asset_type': 'own chain',
        'name': 'foo token',
        'symbol': 'FOO',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset1_id = result['identifier']

    data = globaldb.get_asset_data(identifier=user_asset1_id, form_with_incomplete_data=False)
    assert data is not None
    assert data.identifier == user_asset1_id
    assert data.asset_type == AssetType.OWN_CHAIN
    assert data.name == user_asset1['name']
    assert data.symbol == user_asset1['symbol']
    assert data.started == user_asset1['started']

    user_asset1_v2 = {
        'identifier': user_asset1_id,
        'asset_type': 'stellar token',
        'name': 'goo token',
        'symbol': 'GOO',
        'started': 6,
        'forked': user_asset1_id,
        'swapped_for': 'ETH',
        'coingecko': 'internet-computer',
        'cryptocompare': 'ICP',
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1_v2,
    )
    result = assert_proper_sync_response_with_result(response)
    assert result is True

    data = globaldb.get_asset_data(identifier=user_asset1_id, form_with_incomplete_data=False)
    assert data is not None
    assert data.identifier == user_asset1_id
    assert data.asset_type == AssetType.STELLAR_TOKEN
    assert data.name == user_asset1_v2['name']
    assert data.symbol == user_asset1_v2['symbol']
    assert data.started == user_asset1_v2['started']
    assert data.forked == user_asset1_v2['forked']
    assert data.swapped_for == user_asset1_v2['swapped_for']
    assert data.coingecko == user_asset1_v2['coingecko']
    assert data.cryptocompare == user_asset1_v2['cryptocompare']

    # Edit an evm token with the user asset endpoint
    evm_token_data = {
        'asset_type': 'evm token',
        'name': 'Edited DAI',
        'symbol': 'NEWDAI',
        'token_kind': 'ERC20',
        'address': '0x6B175474E89094C44Da98b954EedeAC495271d0F',  # DAI
        'decimals': 18,
        'evm_chain': 'ethereum',
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=evm_token_data,
    )
    assert_proper_response(response)
    resolved_dai = A_DAI.resolve_to_evm_token()
    assert resolved_dai.name == 'Edited DAI'
    assert resolved_dai.symbol == 'NEWDAI'

    # Edit a fiat asset with the user asset endpoint
    fiat_asset_data = {
        'identifier': 'EUR',
        'asset_type': 'fiat',
        'name': 'Edited EUR',
        'symbol': 'NEWEUR',
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=fiat_asset_data,
    )
    assert_proper_response(response)
    resolved_eur = A_EUR.resolve_to_fiat_asset()
    assert resolved_eur.name == 'Edited EUR'
    assert resolved_eur.symbol == 'NEWEUR'

    # try to edit an asset with a non-existing identifier
    bad_asset = {
        'identifier': 'notexisting',
        'asset_type': 'own chain',
        'name': 'Euro',
        'symbol': 'EUR',
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = 'Tried to edit non existing asset with identifier notexisting'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.CONFLICT,
    )

    # try to edit non existing forked and swapped for
    bad_asset = {
        'identifier': 'EUR',
        'asset_type': 'omni token',
        'name': 'Euro',
        'symbol': 'EUR',
        'forked': 'dsadsadsadasd',
        'swapped_for': 'asdsadsad',
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = 'Unknown asset'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # try to edit invalid coingecko
    bad_id = 'dsadsad'
    bad_asset = {
        'identifier': 'EUR',
        'asset_type': 'omni token',
        'name': 'Euro',
        'symbol': 'EUR',
        'coingecko': bad_id,
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=bad_asset,
    )
    expected_msg = f'Given coingecko identifier {bad_id} is not valid'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # cryptocompare identifiers are accepted without remote validation since its coin list API
    # requires an API key
    cryptocompare_id = 'dsadsad'
    edited_asset = {
        'identifier': user_asset1_id,
        'asset_type': 'own chain',
        'name': user_asset1['name'],
        'symbol': user_asset1['symbol'],
        'cryptocompare': cryptocompare_id,
    }
    response = requests.patch(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=edited_asset,
    )
    assert_proper_response(response)
    data = globaldb.get_asset_data(identifier=user_asset1_id, form_with_incomplete_data=False)
    assert data is not None
    assert data.cryptocompare == cryptocompare_id


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('coingecko_cache_coinlist', [{
    'internet-computer': {'symbol': 'ICP', 'name': 'Internet computer'},
}])
@pytest.mark.parametrize('cryptocompare_cache_coinlist', [{'ICP': {}}])
def test_deleting_user_assets(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        cache_coinlist: list[dict[str, dict]],
) -> None:  # pylint: disable=unused-argument
    """Test that the endpoint for deleting a user asset works"""
    user_asset1 = {
        'asset_type': 'own chain',
        'name': 'foo token',
        'symbol': 'FOO',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset1_id = result['identifier']

    user_asset2 = {
        'asset_type': 'stellar token',
        'name': 'goo token',
        'symbol': 'GOO',
        'started': 6,
        'forked': user_asset1_id,
        'swapped_for': 'ETH',
        'coingecko': 'internet-computer',
        'cryptocompare': 'ICP',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset2,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset2_id = result['identifier']

    user_asset3 = {
        'asset_type': 'own chain',
        'name': 'boo token',
        'symbol': 'BOO',
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset3,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset3_id = result['identifier']

    # Delete user asset 3 and assert it works. Resolve it first so the resolver
    # caches are warm and we can check deletion also cleans them
    Asset(user_asset3_id).check_existence()
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json={'identifier': user_asset3_id},
    )
    assert_proper_response(response)
    assert globaldb.get_asset_data(identifier=user_asset3_id, form_with_incomplete_data=False) is None  # noqa: E501
    with pytest.raises(UnknownAsset):  # the existence cache entry is also gone
        Asset(user_asset3_id).check_existence()

    # Delete user_asset1 and assert it works
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json={'identifier': user_asset1_id},
    )
    assert_proper_response(response)
    assert globaldb.get_asset_data(identifier=user_asset1_id, form_with_incomplete_data=False) is None  # noqa: E501
    # Also check that `forked` was updated

    assert (asset_data := globaldb.get_asset_data(identifier=user_asset2_id, form_with_incomplete_data=False)) is not None  # noqa: E501
    assert asset_data.forked is None

    # Delete user asset 2 and assert it works
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json={'identifier': user_asset2_id},
    )
    assert_proper_response(response)
    assert globaldb.get_asset_data(identifier=user_asset2_id, form_with_incomplete_data=False) is None  # noqa: E501

    # Make sure that deleting unknown asset is detected
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json={'identifier': 'notexisting'},
    )
    expected_msg = 'Tried to delete asset with identifier notexisting but it was not found in the DB'  # noqa: E501
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.CONFLICT,
    )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_user_asset_delete_guard(rotkehlchen_api_server: APIServer) -> None:
    """Test that deleting an owned asset is guarded against"""
    user_db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    user_asset1 = {
        'asset_type': 'own chain',
        'name': 'foo token',
        'symbol': 'FOO',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset1_id = result['identifier']
    with user_db.user_write() as cursor:
        user_db.add_manually_tracked_balances(cursor, [ManuallyTrackedBalance(
            identifier=-1,
            asset=Asset(user_asset1_id),
            label='manual1',
            amount=ONE,
            location=LOCATION_EXTERNAL,
            tags=None,
            balance_type=BalanceType.ASSET,
        )])

    # Try to delete the asset and see it fails because a user owns it
    response = requests.delete(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json={'identifier': user_asset1_id},
    )
    expected_msg = 'Failed to delete asset with id'
    assert_error_response(
        response=response,
        contained_in_msg=expected_msg,
        status_code=HTTPStatus.CONFLICT,
    )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [False])
def test_query_asset_types(rotkehlchen_api_server: APIServer) -> None:
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'assetstypesresource',
        ),
    )
    result = assert_proper_sync_response_with_result(response)
    assert result == [str(x) for x in AssetType if x not in ASSET_TYPES_EXCLUDED_FOR_USERS]
    assert all(isinstance(AssetType.deserialize(x), AssetType) for x in result)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('only_in_globaldb', [True, False])
def test_replace_asset(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        only_in_globaldb: bool,
) -> None:
    """Test that the endpoint for replacing an asset identifier works

    Test for both an asset owned by the user and not (the only_in_globaldb case)
    """
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    cursor = rotki.data.db.conn.cursor()
    user_asset1 = {
        'asset_type': 'own chain',
        'name': 'Dfinity token',
        'symbol': 'ICP',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset1,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset1_id = result['identifier']

    if only_in_globaldb:
        cursor.execute('DELETE FROM assets where identifier=?', (user_asset1_id,))

    balances = [{
        'asset': user_asset1_id,
        'label': 'ICP account',
        'amount': '50.315',
        'location': 'blockchain',
        'balance_type': 'asset',
    }]
    expected_balances = deepcopy(balances)
    expected_balances[0]['value'] = str(FVal(balances[0]['amount']) * FVal('1.5'))
    expected_balances[0]['tags'] = None
    expected_balances[0]['identifier'] = 1
    expected_api_balances = expected_balances

    if not only_in_globaldb:
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'manuallytrackedbalancesresource',
            ), json={'async_query': False, 'balances': balances},
        )
        assert_proper_sync_response_with_result(response)

    # before the replacement. Check that we got a globaldb entry in owned assets
    global_cursor = globaldb.conn.cursor()
    if not only_in_globaldb:
        assert global_cursor.execute(
            'SELECT COUNT(*) FROM user_owned_assets WHERE asset_id=?', (user_asset1_id,),
        ).fetchone()[0] == 1
        # check the user asset is in user db
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', (user_asset1_id,),
        ).fetchone()[0] == 1
        # Check that the manual balance is returned
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'manuallytrackedbalancesresource',
            ), json={'async_query': False},
        )
        result = assert_proper_sync_response_with_result(response)
        assert len(expected_balances) == 1
        expected_api_balances = [{**expected_balances[0], 'asset_is_missing': False}]
        assert result['balances'] == expected_api_balances
        assert cursor.execute(
            'SELECT COUNT(*) from manually_tracked_balances WHERE asset=?;',
            (user_asset1_id,),
        ).fetchone()[0] == 1

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': user_asset1_id, 'target_asset': 'ICP'},
    )
    assert_simple_ok_response(response)

    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': 'etc', 'target_asset': 'ETC'},
    )
    assert_error_response(response)  # same identifier with different casing, not allowed

    # after the replacement. Check that the manual balance is changed
    if not only_in_globaldb:
        response = requests.get(
            api_url_for(
                rotkehlchen_api_server,
                'manuallytrackedbalancesresource',
            ), json={'async_query': False},
        )
        result = assert_proper_sync_response_with_result(response)
        expected_api_balances[0]['asset'] = 'ICP'
        assert result['balances'] == expected_api_balances
        # check the previous asset is not in userdb anymore
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', (user_asset1_id,),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', ('ICP',),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) from manually_tracked_balances WHERE asset=?;',
            (user_asset1_id,),
        ).fetchone()[0] == 0
        assert cursor.execute(
            'SELECT COUNT(*) from manually_tracked_balances WHERE asset=?;',
            ('ICP',),
        ).fetchone()[0] == 1

    # check the previous asset is not in globaldb owned assets
    assert global_cursor.execute(
        'SELECT COUNT(*) FROM user_owned_assets WHERE asset_id=?', (user_asset1_id,),
    ).fetchone()[0] == 0
    # check the previous asset is not in globaldb
    assert global_cursor.execute(
        'SELECT COUNT(*) FROM assets WHERE identifier=?', (user_asset1_id,),
    ).fetchone()[0] == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_replace_asset_not_in_globaldb(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that the endpoint for replacing an asset identifier works even if
    the source asset identifier is not in the global DB"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # Emulate some custom state that can be reached if somehow you end up with a user
    # DB asset that is not in the global DB
    unknown_id = 'foo-boo-goo-doo'
    cursor = rotki.data.db.conn.cursor()
    cursor.execute('INSERT INTO assets VALUES(?)', (unknown_id,))
    cursor.execute(
        'INSERT INTO manually_tracked_balances(asset, label, amount, location) '
        'VALUES (?, ?, ?, ?)',
        (unknown_id, 'forgotten balance', '1', 'external'),
    )
    assert cursor.execute(
        'SELECT COUNT(*) FROM assets WHERE identifier=?', (unknown_id,),
    ).fetchone()[0] == 1
    # Check that the manual balance is there -- can't query normally due to unknown asset
    assert cursor.execute(
        'SELECT COUNT(*) FROM manually_tracked_balances WHERE asset=?', (unknown_id,),
    ).fetchone()[0] == 1

    # now do the replacement
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': unknown_id, 'target_asset': 'ICP'},
    )
    assert_simple_ok_response(response)

    # after the replacement. Check that the manual balance is changed and is now queriable
    response = requests.get(
        api_url_for(
            rotkehlchen_api_server,
            'manuallytrackedbalancesresource',
        ), json={'async_query': False},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['balances'] == [{
        'identifier': 1,
        'asset': 'ICP',
        'label': 'forgotten balance',
        'amount': '1',
        'value': '1.5',
        'tags': None,
        'location': 'external',
        'balance_type': 'asset',
        'asset_is_missing': False,
    }]
    # check the previous asset is not in globaldb owned assets
    global_cursor = globaldb.conn.cursor()
    assert global_cursor.execute(
        'SELECT COUNT(*) FROM user_owned_assets WHERE asset_id=?', (unknown_id,),
    ).fetchone()[0] == 0
    # check the previous asset is not in globaldb
    assert global_cursor.execute(
        'SELECT COUNT(*) FROM assets WHERE identifier=?', (unknown_id,),
    ).fetchone()[0] == 0
    # check the previous asset is not in userdb anymore
    assert cursor.execute(
        'SELECT COUNT(*) FROM assets WHERE identifier=?', (unknown_id,),
    ).fetchone()[0] == 0


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_replace_asset_edge_cases(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Test that the edge cases/errors are treated properly in the replace assets endpoint"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    cursor = rotki.data.db.conn.cursor()

    # Test that completely unknown source asset returns error
    notexisting_id = 'boo-boo-ga-ga'
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': notexisting_id, 'target_asset': 'ICP'},
    )
    assert_error_response(
        response=response,
        contained_in_msg=f'Unknown asset {notexisting_id} provided',
        status_code=HTTPStatus.CONFLICT,
    )

    # add a user asset
    user_asset = {
        'asset_type': 'own chain',
        'name': 'My token',
        'symbol': 'DYM',
        'started': 5,
    }
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'allassetsresource',
        ),
        json=user_asset,
    )
    result = assert_proper_sync_response_with_result(response)
    user_asset_id = result['identifier']

    # Test that trying to replace an asset that's used as a foreign key elsewhere in
    # the global DB does not work, error is returned and no changes happen
    # in the global DB and in the user DB
    glm_id = strethaddress_to_identifier('0x7DD9c5Cba05E151C895FDe1CF355C9A1D5DA6429')
    balances = [{
        'asset': glm_id,
        'label': 'ICP account',
        'amount': '50.315',
        'location': 'blockchain',
    }]
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'manuallytrackedbalancesresource',
        ), json={'async_query': False, 'balances': balances},
    )
    assert_proper_sync_response_with_result(response)
    global_cursor = globaldb.conn.cursor()

    def assert_db() -> None:
        assert global_cursor.execute(
            'SELECT COUNT(*) FROM user_owned_assets WHERE asset_id=?', (glm_id,),
        ).fetchone()[0] == 1
        assert global_cursor.execute(
            'SELECT COUNT(*) FROM common_asset_details WHERE swapped_for=?', (glm_id,),
        ).fetchone()[0] == 1
        assert cursor.execute(
            'SELECT COUNT(*) FROM assets WHERE identifier=?', (glm_id,),
        ).fetchone()[0] == 1

    assert_db()

    # Test non-string source identifier
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': 55.1, 'target_asset': 'ICP'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Not a valid string',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test unknown target asset
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': 'ETH', 'target_asset': 'bobobobobo'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset bobobobobo provided',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test invalid target asset
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'assetsreplaceresource',
        ),
        json={'source_identifier': 'ETH', 'target_asset': 55},
    )
    assert_error_response(
        response=response,
        contained_in_msg='Tried to initialize an asset out of a non-string identifier',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # try to merge combinations of EVM tokens/other assets. When the source is a evm token it
    # should fail to avoid users from breaking assets in history events and other places
    for asset_a, asset_b, maybe_error in (
        (A_DAI.identifier, A_USDC.identifier, "Can't replace an evm token"),  # evm -> evm
        (A_DAI.identifier, A_BTC.identifier, "Can't replace an evm token"),  # evm -> normal
        (A_DOT.identifier, A_USDC.identifier, ''),  # normal -> evm
        (A_BTC.identifier, A_BCH.identifier, ''),  # normal -> normal
        (user_asset_id, user_asset_id, "Can't merge the same asset to itself"),  # Same user asset as source and target  # noqa: E501
        (A_BCH.identifier, A_BCH.identifier, "Can't merge the same asset to itself"),  # Same asset as source and target  # noqa: E501
    ):
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'assetsreplaceresource',
            ),
            json={'source_identifier': asset_a, 'target_asset': asset_b},
        )
        if not maybe_error:
            assert_proper_response(response)
        else:
            assert_error_response(
                response=response,
                contained_in_msg=maybe_error,
                status_code=HTTPStatus.BAD_REQUEST,
            )


@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_download_user_assets_path_traversal(rotkehlchen_api_server: APIServer) -> None:
    """The download endpoint only serves files that an export registered.

    A path pointing elsewhere must be rejected as invalid input, and the file it
    points to must be left untouched (not served and not deleted by the cleanup).
    """
    # sentinel lives outside the system temp dir (next to this test file)
    sentinel = Path(__file__).parent / 'traversal_sentinel.txt'
    sentinel.write_text('do-not-delete', encoding='utf-8')
    try:
        for path in (str(sentinel), '/root/config.json'):
            response = requests.get(
                api_url_for(rotkehlchen_api_server, 'userassetsexportdownloadresource'),
                json={'file_path': path},
            )
            assert_error_response(
                response=response,
                contained_in_msg='Invalid file path',
                status_code=HTTPStatus.BAD_REQUEST,
            )
        # the rejected path must not have been deleted by the cleanup hook
        assert sentinel.exists()
    finally:
        sentinel.unlink(missing_ok=True)


@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_download_user_assets_only_serves_registered_exports(
        rotkehlchen_api_server: APIServer,
) -> None:
    """The download endpoint serves a file only if an export created it, and only once.

    A file elsewhere under the temp directory must not be served or deleted, since a
    cross-site page can send this GET and name any path.
    """
    other_dir = Path(tempfile.mkdtemp())
    other_file = other_dir / 'state.json'
    other_file.write_text('not a rotki export', encoding='utf-8')
    download_url = api_url_for(rotkehlchen_api_server, 'userassetsexportdownloadresource')
    try:
        response = requests.get(download_url, json={'file_path': str(other_file)})
        assert_error_response(
            response=response,
            contained_in_msg='Invalid file path',
            status_code=HTTPStatus.BAD_REQUEST,
        )
        assert other_file.exists()
    finally:
        other_file.unlink(missing_ok=True)
        other_dir.rmdir()

    response = requests.put(api_url_for(rotkehlchen_api_server, 'userassetsresource'), json={})
    file_path = assert_proper_sync_response_with_result(response)['file_path']
    response = requests.get(download_url, json={'file_path': file_path})
    assert response.status_code == HTTPStatus.OK
    assert response.content[:2] == b'PK'  # a zip archive

    response = requests.get(download_url, json={'file_path': file_path})  # already served
    assert_error_response(
        response=response,
        contained_in_msg='Invalid file path',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_logout_discards_undownloaded_user_assets_export(
        rotkehlchen_api_server: APIServer,
        username: str,
) -> None:
    """An export that was never downloaded is deleted at logout instead of lingering."""
    response = requests.put(api_url_for(rotkehlchen_api_server, 'userassetsresource'), json={})
    assert (
        export_path := Path(assert_proper_sync_response_with_result(response)['file_path'])
    ).exists()

    response = requests.patch(
        api_url_for(rotkehlchen_api_server, 'usersbynameresource', name=username),
        json={'action': 'logout'},
    )
    assert_proper_response(response)
    assert not export_path.exists()
    assert not export_path.parent.exists()


@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_shutdown_discards_undownloaded_user_assets_export(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Closing rotki without logging out first also deletes an undownloaded export."""
    response = requests.put(api_url_for(rotkehlchen_api_server, 'userassetsresource'), json={})
    assert (
        export_path := Path(assert_proper_sync_response_with_result(response)['file_path'])
    ).exists()

    rotkehlchen_api_server.rest_api.rotkehlchen.shutdown()  # what RestAPI.stop() runs
    assert not export_path.exists()
    assert not export_path.parent.exists()


def test_export_finishing_after_its_session_ended_is_discarded(tmp_path: Path) -> None:
    """An api task abandoned at logout may finish its export later. The file must be
    deleted, not registered for download in whatever session comes next."""
    (export_dir := tmp_path / 'export').mkdir()
    (late_export := export_dir / 'assets.zip').write_bytes(b'zip')
    session = current_download_session()
    discard_pending_downloads()  # the session ends while the export is still running

    register_pending_download(late_export, session=session)
    assert not late_export.exists()
    assert not export_dir.exists()

    (export_dir := tmp_path / 'fresh').mkdir()  # an export of the new session still works
    (fresh_export := export_dir / 'assets.zip').write_bytes(b'zip')
    register_pending_download(fresh_export, session=current_download_session())
    assert fresh_export.exists()
    discard_pending_downloads()
    assert not fresh_export.exists()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('with_custom_path', [False, True])
def test_exporting_user_assets_list(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
        with_custom_path: bool,
) -> None:
    """Test that the endpoint for exporting user assets works correctly"""
    eth_address = make_evm_address()
    identifier = ethaddress_to_identifier(eth_address)
    globaldb.add_asset(EvmToken.initialize(
        address=eth_address,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='yabirtoken',
        symbol='YAB',
        coingecko='YAB',
        cryptocompare='YAB',
    ))
    globaldb.add_asset(CustomAsset.initialize(
        identifier='my_custom_id',
        name='my house',
        custom_asset_type='property',
    ))
    solana_address = make_solana_address()
    globaldb.add_asset(SolanaToken.initialize(
        address=solana_address,
        token_kind=TokenKind.SPL_TOKEN,
        decimals=9,
        name='My Solana Token',
        symbol='MST',
        coingecko='my-solana-token',
        cryptocompare='MST',
    ))
    with tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,  # needed on windows, see https://tinyurl.com/tmp-win-err
    ) as path:
        if with_custom_path:
            response = requests.put(
                api_url_for(
                    rotkehlchen_api_server,
                    'userassetsresource',
                ), json={'destination': path},
            )
        else:
            response = requests.put(
                api_url_for(
                    rotkehlchen_api_server,
                    'userassetsresource',
                ), json={},
            )

        result = assert_proper_sync_response_with_result(response)
        assert 'file_path' in result
        zip_path = Path(result['file_path'])
        if with_custom_path:
            assert path in result['file_path']

        with ZipFile(zip_path) as zip_file:
            data = json.loads(zip_file.read('assets.json'))
        assert int(data['version']) == GLOBAL_DB_VERSION
        assert len(data['assets']) == 3
        assert {
            'identifier': identifier,
            'name': 'yabirtoken',
            'evm_chain': 'ethereum',
            'asset_type': 'evm token',
            'decimals': 18,
            'symbol': 'YAB',
            'started': None,
            'forked': None,
            'swapped_for': None,
            'cryptocompare': 'YAB',
            'coingecko': 'YAB',
            'protocol': None,
            'token_kind': 'erc20',
            'underlying_tokens': None,
            'address': eth_address,
        } in data['assets']
        assert {
            'identifier': 'my_custom_id',
            'asset_type': 'custom asset',
            'name': 'my house',
            'custom_asset_type': 'property',
            'notes': None,
        } in data['assets']
        assert {
            'identifier': solana_address_to_identifier(
                address=solana_address,
                token_type=TokenKind.SPL_TOKEN,
            ),
            'asset_type': 'solana token',
            'name': 'My Solana Token',
            'symbol': 'MST',
            'started': None,
            'forked': None,
            'swapped_for': None,
            'cryptocompare': 'MST',
            'coingecko': 'my-solana-token',
            'address': solana_address,
            'token_kind': TokenKind.SPL_TOKEN.serialize(),
            'decimals': 9,
            'protocol': None,
        } in data['assets']

        # try to download again to see if the database is properly detached
        response = requests.put(
            api_url_for(
                rotkehlchen_api_server,
                'userassetsresource',
            ), json={'destination': path},
        )
        result = assert_proper_sync_response_with_result(response)
        assert 'file_path' in result


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('file_type', ['zip', 'json'])
def test_importing_user_assets_list(
        rotkehlchen_api_server: APIServer,
        file_type: str,
) -> None:
    """Test that the endpoint for importing user assets works correctly"""
    async_query = random.choice((True, False))
    filepath = Path(__file__).resolve().parent.parent / 'data' / f'exported_assets.{file_type}'

    with open(filepath, 'rb') as infile:
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'userassetsresource',
            ), data={'async_query': async_query},
            files={'file': infile},
        )

    if async_query is True:
        task_id = assert_ok_async_response(response)
        outcome = wait_for_async_task(rotkehlchen_api_server, task_id)
        assert outcome['message'] == ''
        assert outcome['result'] is True
    else:
        assert_simple_ok_response(response)

    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    errors = consume_errors(rotki.msg_aggregator)
    assert len(errors) == 0

    assert_proper_sync_response_with_result(response)
    stinch = EvmToken('eip155:1/erc20:0xA0446D8804611944F1B527eCD37d7dcbE442caba')
    assert stinch.symbol == 'st1INCH'
    underlying_tokens = stinch.underlying_tokens
    assert len(underlying_tokens) == 1
    assert stinch.decimals == 18


@pytest.mark.parametrize('token_kind', ['erc721', 'erc1155'])
def test_add_edit_nft_token(rotkehlchen_api_server: APIServer, token_kind: str) -> None:
    """Test collectible ID validation, addition and editing of ERC721 and ERC1155 tokens"""
    valid_token_data = {
        'asset_type': 'evm token',
        'address': '0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D',
        'evm_chain': 'ethereum',
        'token_kind': token_kind,
        'name': 'Bored Ape Yacht Club',
        'symbol': 'BAYC',
        'collectible_id': '1234',
        'decimals': 0,
    }

    # collectible_id should be rejected for fungible tokens
    token_with_invalid_token_kind = valid_token_data.copy()
    token_with_invalid_token_kind['token_kind'] = 'erc20'
    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'allassetsresource'),
            json=token_with_invalid_token_kind,
        ),
        contained_in_msg='collectible_id can only be specified for ERC721 and ERC1155 tokens',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # collectible_id that is not the plain form of a uint256 should be rejected
    for invalid_collectible_id in ('invalid123', '-1', '007', '²', str(2 ** 256), '1' * 5000):
        assert_error_response(
            response=requests.put(
                api_url_for(rotkehlchen_api_server, 'allassetsresource'),
                json=valid_token_data | {'collectible_id': invalid_collectible_id},
            ),
            contained_in_msg='collectible_id must be a valid positive integer',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    # token without collectible_id should be rejected
    token_without_collectible_id = valid_token_data.copy()
    del token_without_collectible_id['collectible_id']
    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'allassetsresource'),
            json=token_without_collectible_id,
        ),
        contained_in_msg='collectible_id is required for ERC721 and ERC1155 tokens',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test adding the token with collectible ID
    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=valid_token_data,
    ))
    assert (asset_id := result['identifier']) == f'eip155:1/{token_kind}:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1234'  # noqa: E501
    token_dict = EvmToken(asset_id).to_dict()
    assert token_dict['collectible_id'] == valid_token_data['collectible_id']
    assert token_dict['token_kind'] == valid_token_data['token_kind']

    # The biggest possible id is accepted, and decimals are always 0 for a collectible
    result = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=valid_token_data | {'collectible_id': (max_id := str(2 ** 256 - 1)), 'decimals': 18},
    ))
    max_id_token = EvmToken(result['identifier'])
    assert max_id_token.identifier.endswith(f'/{max_id}')
    assert max_id_token.decimals == 0

    # Test editing the same token
    edited_token_data = valid_token_data.copy()
    edited_token_data['identifier'] = asset_id
    edited_token_data['name'] = 'Bored Ape Yacht Club Updated'
    assert assert_proper_sync_response_with_result(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=edited_token_data,
    ))
    updated_token = EvmToken(asset_id)
    updated_dict = updated_token.to_dict()
    assert updated_dict['collectible_id'] == edited_token_data['collectible_id']
    assert updated_dict['name'] == edited_token_data['name']


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
def test_import_and_edit_legacy_collectible_ids(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    """Test that ERC721 tokens with ids that are no longer accepted for new tokens can still be
    imported and edited, and that they are not merged with the token of the canonical id.
    """
    nft = {
        'asset_type': 'evm token',
        'address': (nft_address := make_evm_address()),
        'evm_chain': 'ethereum',
        'token_kind': 'erc721',
        'name': 'Canonical',
        'symbol': 'NFT',
        'decimals': 0,
        'collectible_id': '7',
    }
    canonical_id = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=nft,
    ))['identifier']
    legacy_id = f'eip155:1/erc721:{nft_address}/007'
    legacy_nft = nft | {'identifier': legacy_id, 'name': 'Legacy', 'collectible_id': '007'}
    erc20_id = f'eip155:1/erc20:{(erc20_address := make_evm_address())}'
    (filepath := tmp_path / 'assets.json').write_text(json.dumps({
        'version': str(GLOBAL_DB_VERSION),
        'assets': [legacy_nft, {
            'identifier': erc20_id,
            'asset_type': 'evm token',
            'address': erc20_address,
            'evm_chain': 'ethereum',
            'token_kind': 'erc20',
            'name': 'Fungible',
            'symbol': 'FUN',
            'decimals': 18,
        }],
    }), encoding='utf8')
    with open(filepath, 'rb') as infile:
        assert_simple_ok_response(requests.post(
            api_url_for(rotkehlchen_api_server, 'userassetsresource'),
            files={'file': infile},
        ))
    assert EvmToken(erc20_id).name == 'Fungible'
    assert EvmToken(legacy_id).name == 'Legacy'

    assert assert_proper_sync_response_with_result(requests.patch(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json=legacy_nft | {'name': 'Legacy edited'},
    ))
    assert EvmToken(legacy_id).name == 'Legacy edited'
    assert EvmToken(canonical_id).name == 'Canonical'

    assert_error_response(  # ERC1155 is new, so there are no old ids to keep working
        response=requests.patch(
            api_url_for(rotkehlchen_api_server, 'allassetsresource'),
            json=legacy_nft | {'token_kind': 'erc1155'},
        ),
        contained_in_msg='collectible_id must be a valid positive integer',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('saved_kind', ['erc721', 'erc1155'])
def test_underlying_token_is_found_by_kind(
        rotkehlchen_api_server: APIServer,
        saved_kind: str,
) -> None:
    """Test that an ERC20 underlying token is not linked to a collectible that is already saved
    with the same address.
    """
    token = {
        'asset_type': 'evm token',
        'address': (address := make_evm_address()),
        'evm_chain': 'ethereum',
        'token_kind': saved_kind,
        'name': 'Collectible',
        'symbol': 'COL',
        'decimals': 0,
        'collectible_id': '7',
    }
    url = api_url_for(rotkehlchen_api_server, 'allassetsresource')
    assert_proper_sync_response_with_result(requests.put(url, json=token))
    parent_id = assert_proper_sync_response_with_result(requests.put(url, json={
        'asset_type': 'evm token',
        'address': make_evm_address(),
        'evm_chain': 'ethereum',
        'token_kind': 'erc20',
        'name': 'Parent',
        'symbol': 'PAR',
        'decimals': 18,
        'underlying_tokens': [{'address': address, 'token_kind': 'erc20', 'weight': '100'}],
    }))['identifier']
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT identifier FROM underlying_tokens_list WHERE parent_token_entry=?',
            (parent_id,),
        ).fetchall() == [(f'eip155:1/erc20:{address}',)]
    assert EvmToken(parent_id).underlying_tokens[0].token_kind == TokenKind.ERC20


def test_circles_token_decimals(rotkehlchen_api_server: APIServer) -> None:
    """Adding or renaming a Circles token must use the same units as decoded transfers."""
    (chain_id, circles), = ERC1155_DECIMALS
    data = {
        'asset_type': 'evm token',
        'address': circles,
        'evm_chain': chain_id.to_name(),
        'token_kind': 'erc1155',
        'name': 'Circles',
        'symbol': 'CRC',
        'decimals': 0,
        'collectible_id': '7',
    }
    url = api_url_for(rotkehlchen_api_server, 'allassetsresource')
    token_id = assert_proper_sync_response_with_result(requests.put(url, json=data))['identifier']
    assert EvmToken(token_id).decimals == 18
    assert_simple_ok_response(requests.patch(url, json=data | {
        'identifier': token_id, 'name': 'Renamed Circles',
    }))
    with patch.object(
        rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.gnosis.node_inquirer,
        'call_contract',
        return_value=15 * 10 ** 17,
    ):
        assert assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'accounttokenbalanceresource'),
            json={'address': make_evm_address(), 'evm_chain': 'gnosis', 'asset': token_id},
        )) == '1.5'


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_erc1155_balance_and_transfer(rotkehlchen_api_server: APIServer) -> None:
    """Test that the balance endpoints query the balance of the token id, and that sending is
    rejected without querying a node, since only the ERC20 transfer is supported.
    """
    token_id = assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'allassetsresource'),
        json={
            'asset_type': 'evm token',
            'address': (contract := make_evm_address()),
            'evm_chain': 'ethereum',
            'token_kind': 'erc1155',
            'name': 'Multi',
            'symbol': 'MUL',
            'decimals': 0,
            'collectible_id': '7',
        },
    ))['identifier']
    node_inquirer = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.ethereum.node_inquirer  # noqa: E501
    balance_args = {'address': (address := make_evm_address()), 'evm_chain': 'ethereum', 'asset': token_id}  # noqa: E501
    with (
        patch.object(node_inquirer, 'call_contract', return_value=12) as call_mock,
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'get_archive_call_order', return_value=[object()]),
        patch.object(node_inquirer, 'get_blocknumber_by_time', return_value=11565019),
    ):
        assert assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'accounttokenbalanceresource'),
            json=balance_args,
        )) == '12'
        assert assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalanceresource'),
            json=balance_args | {'timestamp': 1609459200},
        )) == {token_id: '12'}
        assert [
            (x.kwargs['contract_address'], x.kwargs['arguments'], x.kwargs['block_identifier'])
            for x in call_mock.call_args_list
        ] == [(contract, [address, 7], 'latest'), (contract, [address, 7], 11565019)]

    with patch.object(node_inquirer, '_query') as query_mock:
        assert_error_response(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'preparetokentransferresource'),
                json={
                    'from_address': address,
                    'to_address': make_evm_address(),
                    'token': token_id,
                    'amount': '1',
                },
            ),
            contained_in_msg='Sending ERC1155 tokens is not supported',
            status_code=HTTPStatus.BAD_REQUEST,
        )
    query_mock.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('start_with_logged_in_user', [True])
@pytest.mark.parametrize('saved_kind', [None, 'erc20', 'erc1155'])
def test_export_import_erc721_underlying_token(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
        saved_kind: str | None,
) -> None:
    """Test that a token with an ERC721 underlying token survives an export and import, both when
    the address of the underlying token is unknown and when it is saved as another kind.
    """
    url = api_url_for(rotkehlchen_api_server, 'allassetsresource')
    underlying_address, identifiers = make_evm_address(), []
    if saved_kind is not None:
        identifiers.append(assert_proper_sync_response_with_result(requests.put(url, json={
            'asset_type': 'evm token',
            'address': underlying_address,
            'evm_chain': 'ethereum',
            'token_kind': saved_kind,
            'name': 'Saved',
            'symbol': 'SVD',
            'decimals': 0,
        } | ({'collectible_id': '7'} if saved_kind == 'erc1155' else {})))['identifier'])

    identifiers.append(parent_id := assert_proper_sync_response_with_result(requests.put(url, json={  # noqa: E501
        'asset_type': 'evm token',
        'address': make_evm_address(),
        'evm_chain': 'ethereum',
        'token_kind': 'erc20',
        'name': 'Parent',
        'symbol': 'PAR',
        'decimals': 18,
        'underlying_tokens': [{
            'address': underlying_address,
            'token_kind': 'erc721',
            'weight': '100',
        }],
    }))['identifier'])
    placeholder_id = f'eip155:1/erc721:{underlying_address}'
    expected_underlying = EvmToken(parent_id).underlying_tokens
    assert [token.token_kind for token in expected_underlying] == [TokenKind.ERC721]

    zip_path = Path(assert_proper_sync_response_with_result(requests.put(
        api_url_for(rotkehlchen_api_server, 'userassetsresource'),
        json={'destination': str(tmp_path)},
    ))['file_path'])
    with ZipFile(zip_path) as assets_zip:
        exported = {x['identifier'] for x in json.loads(assets_zip.read('assets.json'))['assets']}
    assert exported.issuperset(identifiers)
    assert placeholder_id not in exported

    for identifier in (parent_id, placeholder_id, *identifiers[:-1]):
        assert_proper_sync_response_with_result(requests.delete(
            url,
            json={'identifier': identifier},
        ))
    with open(zip_path, 'rb') as infile:
        assert_simple_ok_response(requests.post(
            api_url_for(rotkehlchen_api_server, 'userassetsresource'),
            files={'file': infile},
        ))
    assert EvmToken(parent_id).underlying_tokens == expected_underlying
    for identifier in identifiers:
        assert Asset(identifier).exists()
