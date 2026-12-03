from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.constants.assets import A_BTC
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueSeverity, IssueState
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.locations.constants import LOCATION_OPTIMISM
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
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.types import Price, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset

pytestmark = pytest.mark.accounting_update

JAN_10_2024: Final[Timestamp] = Timestamp(1704844800)
FEB_20_2025: Final[Timestamp] = Timestamp(1740009600)


@pytest.fixture(name='materialized_summary_pnl')
def fixture_materialized_summary_pnl(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)

    prices = {JAN_10_2024: 1000, FEB_20_2025: 50}

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(prices.get(timestamp, 100)))

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND),
            make_evm_event(
                Timestamp(FEB_20_2025 - 100),
                HistoryEventType.RECEIVE,
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
            make_evm_event(
                FEB_20_2025,
                HistoryEventType.SPEND,
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
        ],
        price_map=query_historical_price,
    )


def _query_summary(server: APIServer, **payload: Any) -> dict[str, Any]:
    return assert_proper_sync_response_with_result(requests.post(
        api_url_for(server, 'pnlreportsummaryresource'),
        json=payload,
    ))


@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_report_summary_endpoint_full_and_filtered(
        rotkehlchen_api_server: APIServer,
) -> None:
    full = _query_summary(rotkehlchen_api_server)
    assert full['profit_currency'] == 'EUR'
    assert full['method'] == 'fifo'
    assert full['totals'] == {
        'taxable_pnl': '850',
        'taxfree_pnl': '0',
        'total_pnl': '850',
        'proceeds': '1050',
        'basis_removed': '200',
        'disposals_taxable_pnl': '850',
        'income_taxable_pnl': '0',
        'fees_taxable_pnl': '0',
        'num_events': 2,
        'num_unpriced_events': 0,
        'lots_consumed_count': 2,
        'taxfree_lots_count': 0,
    }
    assert full['insights'] == {
        'top_gainer': {'asset': 'ETH', 'total_pnl': '900'},
        'largest_loss': {'asset': 'BTC', 'total_pnl': '-50'},
        'deductible_fees': '0',
    }
    assert set(full['settings'].keys()) == set(COST_BASIS_SETTINGS)
    assert full['unruled_events_count'] == 0
    assert full['health'] == {
        'stale': False,
        'unprocessed_from_ts': None,
        'open_data_issues': {'total': 0, 'by_kind': {}},
    }
    assert [row['key'] for row in full['breakdowns']['by_month']] == ['2024-01', '2025-02']
    assert full['export_counts']['pnl_events'] == 2
    assert full['export_counts']['lot_disposals'] == 2
    assert full['export_counts']['acquisitions_and_transfers'] == 2

    # Filtered to 2025 only
    filtered_2025 = _query_summary(
        rotkehlchen_api_server,
        from_timestamp=FEB_20_2025 - 10,
        to_timestamp=FEB_20_2025 + 10,
    )
    assert filtered_2025['totals']['total_pnl'] == '-50'
    assert filtered_2025['totals']['num_events'] == 1
    assert filtered_2025['insights'] == {
        'top_gainer': None,
        'largest_loss': {'asset': 'BTC', 'total_pnl': '-50'},
        'deductible_fees': '0',
    }
    assert [row['key'] for row in filtered_2025['breakdowns']['by_asset']] == ['BTC']
    assert [row['key'] for row in filtered_2025['breakdowns']['by_location']] == ['optimism']


@pytest.mark.parametrize(('filters', 'expected_pnl', 'expected_events'), [
    ({'asset': 'ETH'}, '900', 1),
    ({'location': LOCATION_OPTIMISM}, '-50', 1),
    ({'location_labels': [TEST_ADDR1]}, '900', 1),
    ({'state_markers': ['customized']}, '0', 0),
    ({'state_markers': ['matched']}, '0', 0),
    ({'identifiers': [999_999]}, '0', 0),
    ({'addresses': ['1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa']}, '0', 0),
])
@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_report_summary_filter_clauses(
        rotkehlchen_api_server: APIServer,
        filters: dict[str, Any],
        expected_pnl: str,
        expected_events: int,
) -> None:
    """Asset, location, location_label, and `history_events_identifier`-alias filters scope the
    summary cleanly even when unmatched open data issues exist."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO data_issues('
            'kind, location, location_label, protocol, asset, event_identifier, '
            'ts_start, ts_end, severity, state, payload_json, created_at'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                IssueKind.NEGATIVE_BALANCE.value,
                LOCATION_OPTIMISM,
                '0x0000000000000000000000000000000000000099',
                '',
                A_BTC.identifier,
                999_999,
                JAN_10_2024 * 1000,
                JAN_10_2024 * 1000,
                IssueSeverity.WARNING.value,
                IssueState.OPEN.value,
                '{}',
                JAN_10_2024,
            ),
        )

    result = _query_summary(rotkehlchen_api_server, **filters)
    assert result['totals']['total_pnl'] == expected_pnl
    assert result['totals']['num_events'] == expected_events


@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_report_summary_stale_marker_and_empty_period(
        rotkehlchen_api_server: APIServer,
) -> None:
    empty = _query_summary(
        rotkehlchen_api_server,
        from_timestamp=Timestamp(1577836800),  # 2020-01-01
        to_timestamp=Timestamp(1609459199),  # 2020-12-31
    )
    assert empty['totals'] == {
        'taxable_pnl': '0',
        'taxfree_pnl': '0',
        'total_pnl': '0',
        'proceeds': '0',
        'basis_removed': '0',
        'disposals_taxable_pnl': '0',
        'income_taxable_pnl': '0',
        'fees_taxable_pnl': '0',
        'num_events': 0,
        'num_unpriced_events': 0,
        'lots_consumed_count': 0,
        'taxfree_lots_count': 0,
    }
    assert empty['insights'] == {
        'top_gainer': None,
        'largest_loss': None,
        'deductible_fees': '0',
    }
    assert empty['breakdowns'] == {
        'by_category': [],
        'by_asset': [],
        'by_location': [],
        'by_month': [],
    }
    assert empty['applied_rules'] == []
    assert empty['unruled_events_count'] == 0
    assert empty['health']['stale'] is False
    assert empty['export_counts']['pnl_events'] == 0
    assert empty['export_counts']['summary'] == 0

    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    stale_ts_ms = JAN_10_2024 * 1000
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(stale_ts_ms),
        )
    stale = _query_summary(rotkehlchen_api_server)
    assert stale['health']['stale'] is True
    assert stale['health']['unprocessed_from_ts'] == stale_ts_ms


def test_pnl_report_summary_feature_flag_disabled(rotkehlchen_api_server: APIServer) -> None:
    with patch('rotkehlchen.api.rest.is_accounting_update_enabled', return_value=False):
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
            json={},
        )
    assert_error_response(
        response=response,
        contained_in_msg='PnL report summary from history events is disabled',
        status_code=HTTPStatus.NOT_FOUND,
    )


@pytest.mark.parametrize(('payload', 'expected_field'), [
    ({'from_timestamp': 'not_a_timestamp'}, 'from_timestamp'),
    ({'min_amount': '10', 'max_amount': '5'}, 'min_amount'),
    ({'event_types': ['not_a_real_event_type']}, 'event_types'),
])
def test_pnl_report_summary_validation_errors(
        rotkehlchen_api_server: APIServer,
        payload: dict[str, Any],
        expected_field: str,
) -> None:
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json=payload,
    )
    assert_error_response(
        response=response,
        contained_in_msg=expected_field,
        status_code=HTTPStatus.BAD_REQUEST,
    )


def test_trigger_cost_basis_reprocessing_endpoint(rotkehlchen_api_server: APIServer) -> None:
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None
    with patch.object(
        task_manager,
        'trigger_cost_basis_reprocessing',
        return_value=True,
    ) as trigger:
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={'task': 'cost_basis_reprocessing'},
        )
    assert assert_proper_sync_response_with_result(response) is True
    trigger.assert_called_once_with()

    with patch('rotkehlchen.api.rest.is_accounting_update_enabled', return_value=False):
        disabled_response = requests.post(
            api_url_for(rotkehlchen_api_server, 'triggertaskresource'),
            json={'task': 'cost_basis_reprocessing'},
        )
    assert_error_response(
        response=disabled_response,
        contained_in_msg='Cost basis reprocessing is disabled',
        status_code=HTTPStatus.NOT_FOUND,
    )
