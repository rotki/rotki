import csv
import json
import os
import string
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.accounting.export.csv import FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV
from rotkehlchen.assets.asset import CryptoAsset
from rotkehlchen.assets.types import AssetType
from rotkehlchen.constants import ONE
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.exchanges.kraken import Kraken
from rotkehlchen.history.skipped import reprocess_skipped_external_events
from rotkehlchen.locations.constants import (
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.exchanges import try_get_first_exchange
from rotkehlchen.tests.utils.kraken import (
    KRAKEN_FUTURES_ACCOUNT_LOG_RESPONSE,
    KRAKEN_GENERAL_LEDGER_RESPONSE,
    MockKraken,
)
from rotkehlchen.types import Timestamp
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.globaldb.handler import GlobalDBHandler


def test_empty_skipped_export_replaces_stale_data(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    path = tmp_path / FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV
    path.write_bytes(b'previous')
    assert_simple_ok_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'historyskippedexternaleventresource'),
        json={'directory_path': str(tmp_path)},
    ))
    assert path.read_bytes() == b''


@pytest.mark.skipif(
    os.name == 'nt' or os.geteuid() == 0,
    reason='Requires non-root POSIX directory permissions',
)
def test_skipped_export_to_read_only_directory(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    """Check that an export that can't replace the file fails cleanly and keeps the old one"""
    path = tmp_path / FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV
    path.write_bytes(b'previous')
    tmp_path.chmod(0o500)  # the file can be written, but not replaced
    try:
        response = requests.put(
            api_url_for(rotkehlchen_api_server, 'historyskippedexternaleventresource'),
            json={'directory_path': str(tmp_path)},
        )
    finally:
        tmp_path.chmod(0o700)

    assert_error_response(response, 'Permission denied', status_code=HTTPStatus.CONFLICT)
    assert response.json()['cause'] == FailureCause.LOCAL_DB
    assert path.read_bytes() == b'previous'
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('added_exchanges', [(LOCATION_KRAKEN,)])
def test_reprocess_skipped_kraken_futures_event(
        rotkehlchen_api_server_with_exchanges: APIServer,
) -> None:
    """Skipped Futures rows must use the Futures parser when they are retried."""
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    raw_log = jsonloads_dict(KRAKEN_FUTURES_ACCOUNT_LOG_RESPONSE)['logs'][2]
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.add_skipped_external_event(
            write_cursor=write_cursor,
            location=LOCATION_KRAKEN,
            data=raw_log,
            extra_data={
                'account_uid': 'account-1',
                'location_label': 'mockkraken',
                'source': 'futures_account_log',
            },
        )

    assert reprocess_skipped_external_events(rotki) == (1, 1)
    with rotki.data.db.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM skipped_external_events').fetchone()[0] == 0
        extra_data = cursor.execute('SELECT extra_data FROM history_events').fetchone()[0]

    assert json.loads(extra_data)['component'] == 'realized_funding'


@pytest.mark.parametrize('default_mock_price_value', [ONE])
@pytest.mark.parametrize('added_exchanges', [(LOCATION_KRAKEN,)])
def test_skipped_external_events(
        rotkehlchen_api_server_with_exchanges: APIServer,
        globaldb: GlobalDBHandler,
        tmpdir_factory: pytest.TempdirFactory,
    ) -> None:
    server = rotkehlchen_api_server_with_exchanges
    rotki = rotkehlchen_api_server_with_exchanges.rest_api.rotkehlchen
    # The input has extra information to test that the filters work correctly.
    # The events related to staking are AAA, BBB and CCC, DDD
    input_ledger = """
    {
    "ledger":{
        "WWW": {
            "refid": "WWWWWWW",
            "time": 1640493376.4008,
            "type": "staking",
            "subtype": "",
            "aclass": "currency",
            "asset": "XTZ",
            "amount": "0.0000100000",
            "fee": "0.0000000000",
            "balance": "0.0000100000"
        },
        "AAA": {
            "refid": "XXXXXX",
            "time": 1640493374.4008,
            "type": "staking",
            "subtype": "",
            "aclass": "currency",
            "asset": "NEWASSET",
            "amount": "0.0000538620",
            "fee": "0.0000000000",
            "balance": "0.0003349820"
        },
        "BBB": {
            "refid": "YYYYYYYY",
            "time": 1636740198.9674,
            "type": "staking",
            "subtype": "stakingfromspot",
            "aclass": "currency",
            "asset": "ETH2.S",
            "amount": "0.0600000000",
            "fee": "0.0000000000",
            "balance": "0.0600000000"
        },
        "CCC": {
            "refid": "YYYYYYYY",
            "time": 1636740198.9674,
            "type": "staking",
            "subtype": "stakingfromspot",
            "aclass": "currency",
            "asset": "NEWASSET",
            "amount": "0.0600000000",
            "fee": "0.0000000000",
            "balance": "0.0600000000"
        },
        "DDD": {
            "refid": "ZZZZZZZZZ",
            "time": 1636750198.9674,
            "type": "staking",
            "subtype": "stakingtospot",
            "aclass": "currency",
            "asset": "NEWASSET",
            "amount": "0.0600000000",
            "fee": "0.0000000000",
            "balance": "0.0600000000"
        }
    },
    "count": 5
    }
    """
    # Test that before populating we don't have any event
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
    )
    result = assert_proper_sync_response_with_result(response)
    assert len(result['entries']) == 0

    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.purge_exchange_data(write_cursor, LOCATION_KRAKEN)
    target = 'rotkehlchen.tests.utils.kraken.KRAKEN_GENERAL_LEDGER_RESPONSE'
    kraken: MockKraken = cast('MockKraken', try_get_first_exchange(
        exchange_manager=rotki.exchange_manager,
        location=LOCATION_KRAKEN,
        exchange_class=Kraken,
    ))
    assert kraken is not None
    kraken.random_ledgers_data = False
    with patch(target, new=input_ledger):
        kraken.query_history_events()

    # check staking events
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1636538550,
            'to_timestamp': 1640493378,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    events = result['entries']
    assert len(events) == 1, 'only 1 event should have been found now and rest written to skipped'

    # now check that we have populated skipped events
    response = requests.get(
        api_url_for(server, 'historyskippedexternaleventresource'),
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['total'] == 6  # 5 is due to +2 unknown assets set up during fixture
    assert result['locations']['kraken'] == 6
    assert len(result['locations']) == 1

    # now let's test the export skipped external events endpoint
    flat_general = KRAKEN_GENERAL_LEDGER_RESPONSE.translate({ord(c): None for c in string.whitespace})  # noqa: E501
    flat_stake = input_ledger.translate({ord(c): None for c in string.whitespace})

    export_dir = Path(tmpdir_factory.mktemp('test_csv_dir'))
    response = requests.put(
        api_url_for(server, 'historyskippedexternaleventresource'),
        json={'directory_path': str(export_dir)},
    )
    assert_simple_ok_response(response)
    with open(export_dir / FILENAME_SKIPPED_EXTERNAL_EVENTS_CSV, newline='', encoding='utf-8') as csvfile:  # noqa: E501
        reader = csv.DictReader(csvfile)
        count = 0
        for row in reader:
            count += 1
            assert row['location'] == 'kraken'
            assert row['extra_data'] == '{"location_label":"mockkraken"}'
            if 'D3' in row['data'] or 'W3' in row['data']:
                assert row['data'] in flat_general
            else:
                assert row['data'] in flat_stake
    assert count == 6

    # now try to reprocess the skipped events after adding the asset to the kraken mapping
    globaldb.add_asset(CryptoAsset.initialize(
        identifier='NEWASSET',
        asset_type=AssetType.OWN_CHAIN,
        name='NEWASSET_NAME',
        symbol='NEWASSET',
        started=Timestamp(0),
    ))
    with rotki.data.db.user_write() as write_cursor:
        rotki.data.db.add_asset_identifiers(write_cursor=write_cursor, asset_identifiers=['NEWASSET'])  # noqa: E501
    response = requests.post(
        api_url_for(server, 'historyskippedexternaleventresource'),
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['total'] == 6
    assert result['successful'] == 4
    response = requests.get(
        api_url_for(server, 'historyskippedexternaleventresource'),
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['total'] == 2, 'only 2 skipped events should be left'
    assert result['locations']['kraken'] == 2, 'only 2 skipped events should be left'
    assert len(result['locations']) == 1

    # and finally check that the staking events have increased
    response = requests.post(
        api_url_for(
            server,
            'stakingresource',
        ),
        json={
            'from_timestamp': 1636538550,
            'to_timestamp': 1640493378,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    events = result['entries']
    assert len(events) == 5
