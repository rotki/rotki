from typing import TYPE_CHECKING

import requests

from rotkehlchen.tests.utils.api import api_url_for, assert_proper_sync_response_with_result

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset


def toggle_ignore_an_asset(
        rotkehlchen_api_server: APIServer,
        asset_to_ignore: Asset,
) -> None:
    """Utility function to add/remove an ignored asset"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    # check if the asset is already ignored
    with rotki.data.db.conn.read_ctx() as cursor:
        ignored_assets = rotki.data.db.get_ignored_asset_ids(cursor)
    already_ignored = asset_to_ignore.identifier in ignored_assets

    if already_ignored:
        # remove the asset from the ignored list
        response = requests.delete(
            api_url_for(
                rotkehlchen_api_server,
                'ignoredassetsresource',
            ), json={'assets': [asset_to_ignore.identifier]},
        )
        result = assert_proper_sync_response_with_result(response)
        assert asset_to_ignore.identifier not in result

        with rotki.data.db.conn.read_ctx() as cursor:
            result = rotki.data.db.get_ignored_asset_ids(cursor)
        assert asset_to_ignore.identifier not in result
        return

    # else add the asset to the ignored list
    response = requests.put(
        api_url_for(
            rotkehlchen_api_server,
            'ignoredassetsresource',
        ), json={'assets': [asset_to_ignore.identifier]},
    )
    assert response.status_code == 200
    result = assert_proper_sync_response_with_result(response)
    assert asset_to_ignore.identifier in result['successful']

    with rotki.data.db.conn.read_ctx() as cursor:
        result = rotki.data.db.get_ignored_asset_ids(cursor)
    assert asset_to_ignore.identifier in result
