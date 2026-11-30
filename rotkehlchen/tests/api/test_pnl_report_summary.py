from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
from rotkehlchen.constants.assets import A_BTC, A_ETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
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
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress

pytestmark = pytest.mark.accounting_update

JAN_10_2024: Timestamp = Timestamp(1704844800)
FEB_20_2025: Timestamp = Timestamp(1740009600)


def _event(
        timestamp: Timestamp,
        event_type: HistoryEventType,
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(timestamp * 1000),
        location=location,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=asset,
        amount=FVal(1),
        location_label=location_label,
    )


@pytest.fixture(name='materialized_summary_pnl')
def fixture_materialized_summary_pnl(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    rules_db = DBAccountingRules(database)
    rules_db.add_accounting_rule(
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
        ),
        links={},
    )
    rules_db.add_accounting_rule(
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
        DBHistoryEvents(database).add_history_events(write_cursor=write_cursor, history=[
            _event(
                timestamp=Timestamp(JAN_10_2024 - 100),
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            _event(
                timestamp=JAN_10_2024,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            _event(
                timestamp=Timestamp(FEB_20_2025 - 100),
                event_type=HistoryEventType.RECEIVE,
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
            _event(
                timestamp=FEB_20_2025,
                event_type=HistoryEventType.SPEND,
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
        ])

    prices = {JAN_10_2024: 1000, FEB_20_2025: 50}

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(prices.get(timestamp, 100)))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True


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


@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_report_summary_empty_period(rotkehlchen_api_server: APIServer) -> None:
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


def test_pnl_report_summary_validation_errors(rotkehlchen_api_server: APIServer) -> None:
    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={'from_timestamp': 'not_a_timestamp'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='from_timestamp',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={'min_amount': '10', 'max_amount': '5'},
    )
    assert_error_response(
        response=response,
        contained_in_msg='min_amount',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'pnlreportsummaryresource'),
        json={'event_types': ['not_a_real_event_type']},
    )
    assert_error_response(
        response=response,
        contained_in_msg='event_types',
        status_code=HTTPStatus.BAD_REQUEST,
    )
