import csv
import io
import zipfile
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_OPTIMISM
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.locations.types import LocationIdentifier

pytestmark = pytest.mark.accounting_update

JAN_01_2024: Final = Timestamp(1_704_067_200)
DEC_31_2024: Final = Timestamp(1_735_689_599)
JAN_10_2024: Final = Timestamp(1_704_844_800)
FEB_15_2024: Final = Timestamp(1_707_955_200)


def _evm_event(
        timestamp: Timestamp,
        event_type: HistoryEventType,
        location: LocationIdentifier = LOCATION_ETHEREUM,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(timestamp * 1000),
        location=location,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(1),
        location_label=TEST_ADDR1,
    )


@pytest.fixture(name='materialized_export_pnl')
def fixture_materialized_export_pnl(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
        ),
        links={},
    )
    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_events(
            write_cursor=write_cursor,
            history=[
                _evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, LOCATION_ETHEREUM),  # noqa: E501
                _evm_event(JAN_10_2024, HistoryEventType.SPEND, LOCATION_ETHEREUM),
                _evm_event(Timestamp(FEB_15_2024 - 100), HistoryEventType.RECEIVE, LOCATION_OPTIMISM),  # noqa: E501
                _evm_event(FEB_15_2024, HistoryEventType.SPEND, LOCATION_OPTIMISM),
            ],
        )

    prices = {JAN_10_2024: 2000, FEB_15_2024: 3000}

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(prices.get(timestamp, 1000)))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True


def _post_export(server: APIServer, payload: dict[str, Any] | None = None) -> requests.Response:
    return requests.post(
        api_url_for(server, 'pnlreportexportresource'),
        json={} if payload is None else payload,
    )


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_web_zip_and_single_csv_download(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Web mode streams a ZIP archive for >1 file and a single CSV for 1 file."""
    resp = _post_export(
        rotkehlchen_api_server,
        {'from_timestamp': JAN_01_2024, 'to_timestamp': DEC_31_2024},
    )
    assert resp.status_code == HTTPStatus.OK
    assert 'application/zip' in resp.headers['Content-Type']
    assert 'rotki_pnl_2024_eur_fifo.zip' in resp.headers['Content-Disposition']

    with zipfile.ZipFile(io.BytesIO(resp.content), 'r') as zf:
        assert zf.namelist() == [
            'pnl_events.csv',
            'lot_disposals.csv',
            'summary.csv',
            'rules_and_settings.csv',
        ]
        pnl_rows = list(csv.DictReader(io.StringIO(zf.read('pnl_events.csv').decode('utf-8'))))
        assert len(pnl_rows) == 2

    # Single file with location filter
    single_resp = _post_export(
        rotkehlchen_api_server,
        {'files': ['pnl_events'], 'location': 'optimism'},
    )
    assert single_resp.status_code == HTTPStatus.OK
    assert 'text/csv' in single_resp.headers['Content-Type']
    assert 'pnl_events.csv' in single_resp.headers['Content-Disposition']
    rows = list(csv.DictReader(io.StringIO(single_resp.content.decode('utf-8'))))
    assert len(rows) == 1
    assert rows[0]['location'] == 'optimism'
    assert rows[0]['total_pnl_eur'] == '2000'


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_directory_mode(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    """Electron directory mode writes CSV files directly and returns their paths."""
    result = assert_proper_sync_response_with_result(_post_export(
        rotkehlchen_api_server,
        {
            'directory_path': str(tmp_path),
            'files': ['pnl_events', 'summary', 'acquisitions_and_transfers'],
        },
    ))
    assert result == {
        'files': [
            str(tmp_path / 'pnl_events.csv'),
            str(tmp_path / 'summary.csv'),
            str(tmp_path / 'acquisitions_and_transfers.csv'),
        ],
    }
    assert (tmp_path / 'pnl_events.csv').exists()
    assert (tmp_path / 'summary.csv').exists()
    assert (tmp_path / 'acquisitions_and_transfers.csv').exists()


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_validation_and_feature_flag_errors(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Reject empty/invalid files with 400 and return 404 when feature flag is disabled."""
    assert_error_response(
        response=_post_export(rotkehlchen_api_server, {'files': []}),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert_error_response(
        response=_post_export(rotkehlchen_api_server, {'files': ['nonexistent']}),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    assert_error_response(
        response=_post_export(
            rotkehlchen_api_server,
            {'directory_path': '/nonexistent/path/for/rotki_export_test'},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
    )

    with patch('rotkehlchen.api.rest.is_accounting_update_enabled', return_value=False):
        assert_error_response(
            response=_post_export(rotkehlchen_api_server, {}),
            contained_in_msg='PnL report export from history events is disabled',
            status_code=HTTPStatus.NOT_FOUND,
        )


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_rejects_stale_cost_basis(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Return 409 Conflict when cost basis is stale."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    assert_error_response(
        response=_post_export(rotkehlchen_api_server, {}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='stale',
    )
