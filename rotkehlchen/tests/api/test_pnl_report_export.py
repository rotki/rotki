import csv
import io
import zipfile
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.accounting.export.csv import CSVWriteError
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_OPTIMISM
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.api.server import APIServer

pytestmark = pytest.mark.accounting_update

JAN_01_2024: Final = Timestamp(1_704_067_200)
DEC_31_2024: Final = Timestamp(1_735_689_599)
JAN_10_2024: Final = Timestamp(1_704_844_800)
FEB_15_2024: Final = Timestamp(1_707_955_200)


@pytest.fixture(name='materialized_export_pnl')
def fixture_materialized_export_pnl(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_accounting_rule(database, HistoryEventType.SPEND, HistoryEventSubType.NONE)
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, location=LOCATION_ETHEREUM),  # noqa: E501
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, location=LOCATION_ETHEREUM),
            make_evm_event(Timestamp(FEB_15_2024 - 100), HistoryEventType.RECEIVE, location=LOCATION_OPTIMISM),  # noqa: E501
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, location=LOCATION_OPTIMISM),
        ],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): 1000,
            (A_ETH, JAN_10_2024): 2000,
            (A_ETH, Timestamp(FEB_15_2024 - 100)): 1000,
            (A_ETH, FEB_15_2024): 3000,
        },
    )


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
            'acquisitions_and_transfers.csv',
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
    """Electron directory mode publishes each export into a fresh subdirectory."""
    result = assert_proper_sync_response_with_result(_post_export(
        rotkehlchen_api_server,
        {
            'directory_path': str(tmp_path),
            'files': ['pnl_events', 'summary', 'acquisitions_and_transfers'],
        },
    ))
    export_dir = tmp_path / 'rotki_pnl_all_time_eur_fifo'
    assert result == {
        'files': [
            str(export_dir / 'pnl_events.csv'),
            str(export_dir / 'summary.csv'),
            str(export_dir / 'acquisitions_and_transfers.csv'),
        ],
    }
    pnl_rows = list(csv.DictReader(io.StringIO((export_dir / 'pnl_events.csv').read_text(encoding='utf-8'))))  # noqa: E501
    sum_rows = list(csv.DictReader(io.StringIO((export_dir / 'summary.csv').read_text(encoding='utf-8'))))  # noqa: E501
    acq_rows = list(csv.DictReader(io.StringIO((export_dir / 'acquisitions_and_transfers.csv').read_text(encoding='utf-8'))))  # noqa: E501
    assert len(pnl_rows) == 2
    assert any(r['section'] == 'grand_total' and r['total_pnl_eur'] == '3000' for r in sum_rows)
    assert len(acq_rows) == 2

    # Second export into the same directory must not overwrite or mix with the first
    second = assert_proper_sync_response_with_result(_post_export(
        rotkehlchen_api_server,
        {
            'directory_path': str(tmp_path),
            'files': ['pnl_events'],
        },
    ))
    second_dir = tmp_path / 'rotki_pnl_all_time_eur_fifo_1'
    assert second == {'files': [str(second_dir / 'pnl_events.csv')]}
    assert sorted(p.name for p in second_dir.iterdir()) == ['pnl_events.csv']
    assert sorted(p.name for p in export_dir.iterdir()) == [
        'acquisitions_and_transfers.csv',
        'pnl_events.csv',
        'summary.csv',
    ]


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_validation_and_error_responses(
        rotkehlchen_api_server: APIServer,
        tmp_path: Path,
) -> None:
    """Reject empty/invalid files, non-string directory_path, and bad delimiter with 400,
    CSVWriteError with 409, and disabled flag with 404."""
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
    assert_error_response(
        response=_post_export(rotkehlchen_api_server, {'directory_path': []}),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Settings endpoint rejects multi-char CSV delimiter with 400 (nested under 'settings')
    assert_error_response(
        response=requests.put(
            api_url_for(rotkehlchen_api_server, 'settingsresource'),
            json={'settings': {'csv_export_delimiter': ';;'}},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='CSV export delimiter must be a single character',
    )
    # Existing profile with a bad persisted delimiter fails cleanly with 400 without touching disk
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as write_cursor:
        write_cursor.execute(
            "INSERT OR REPLACE INTO settings (name, value) VALUES ('csv_export_delimiter', ';;')",
        )
    try:
        assert_error_response(
            response=_post_export(rotkehlchen_api_server, {'directory_path': str(tmp_path)}),
            status_code=HTTPStatus.BAD_REQUEST,
            contained_in_msg='csv_export_delimiter',
        )
        assert list(tmp_path.iterdir()) == []
    finally:
        with database.user_write() as write_cursor:
            write_cursor.execute(
                "INSERT OR REPLACE INTO settings (name, value) VALUES ('csv_export_delimiter', ',')",  # noqa: E501
            )

    with patch(
        'rotkehlchen.api.rest.run_pnl_report_export',
        side_effect=CSVWriteError('disk full'),
    ):
        assert_error_response(
            response=_post_export(rotkehlchen_api_server, {}),
            contained_in_msg='disk full',
            status_code=HTTPStatus.CONFLICT,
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


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_unbounded_and_one_sided_period_ranges(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Omitted timestamp bounds stay None so all_time/from_/until_ slugs and metadata work over HTTP."""  # noqa: E501
    cases = [
        ({}, 'rotki_pnl_all_time_eur_fifo.zip', '', ''),
        (
            {'from_timestamp': JAN_10_2024},
            'rotki_pnl_from_20240110_eur_fifo.zip',
            '2024-01-10T00:00:00Z',
            '',
        ),
        (
            {'to_timestamp': FEB_15_2024},
            'rotki_pnl_until_20240215_eur_fifo.zip',
            '',
            '2024-02-15T00:00:00Z',
        ),
    ]
    for payload, expected_filename, expected_start, expected_end in cases:
        resp = _post_export(rotkehlchen_api_server, payload)
        assert resp.status_code == HTTPStatus.OK
        assert expected_filename in resp.headers['Content-Disposition']
        with zipfile.ZipFile(io.BytesIO(resp.content), 'r') as zf:
            rs_rows = list(csv.DictReader(
                io.StringIO(zf.read('rules_and_settings.csv').decode('utf-8')),
            ))
        metadata = {row['key']: row['value'] for row in rs_rows if row['section'] == 'metadata'}
        assert metadata['period_start_utc'] == expected_start
        assert metadata['period_end_utc'] == expected_end

    assert_error_response(
        response=_post_export(
            rotkehlchen_api_server,
            {'from_timestamp': FEB_15_2024, 'to_timestamp': JAN_10_2024},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
    )
    # Out-of-range timestamps that would overflow SQLite's signed 64-bit ms integer return 400
    assert_error_response(
        response=_post_export(
            rotkehlchen_api_server,
            {'to_timestamp': 9223372036854775},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='to_timestamp',
    )
    assert_error_response(
        response=_post_export(
            rotkehlchen_api_server,
            {'from_timestamp': 9223372036854776},
        ),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='from_timestamp',
    )


@pytest.mark.usefixtures('materialized_export_pnl')
def test_pnl_export_preserves_solana_tx_ref_in_filter_scope(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Filtering by a base58 Solana signature records the same base58 signature in `filter_scope`
    so submitting it back as `tx_refs` succeeds with HTTP 200."""
    sol_sig_str = str(Signature.from_bytes(bytes(range(1, 65))))
    resp = _post_export(
        rotkehlchen_api_server,
        {'files': ['rules_and_settings'], 'tx_refs': [sol_sig_str]},
    )
    assert resp.status_code == HTTPStatus.OK
    rs_rows = list(csv.DictReader(io.StringIO(resp.text)))
    metadata = {row['key']: row['value'] for row in rs_rows if row['section'] == 'metadata'}
    assert f'tx_ref={sol_sig_str}' in metadata['filter_scope']

    # Re-submitting the recorded tx_ref value must be accepted by the endpoint
    tx_ref_part = next(
        part for part in metadata['filter_scope'].split('; ') if part.startswith('tx_ref=')
    )
    recorded_ref = tx_ref_part.removeprefix('tx_ref=')
    replay_resp = _post_export(
        rotkehlchen_api_server,
        {'files': ['rules_and_settings'], 'tx_refs': [recorded_ref]},
    )
    assert replay_resp.status_code == HTTPStatus.OK
