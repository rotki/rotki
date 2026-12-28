from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

import pytest
import requests

from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_OPTIMISM
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    insert_data_issue,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.types import Price, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.assets.asset import Asset


JAN_10_2024: Final[Timestamp] = Timestamp(1704844800)
FEB_20_2025: Final[Timestamp] = Timestamp(1740009600)


def test_legacy_report_routes_removed(rotkehlchen_api_server: APIServer) -> None:
    client = rotkehlchen_api_server.flask_app.test_client()
    for path in (
        'history', 'history/debug', 'history/status', 'history/actionable_items',
        'reports', 'reports/1', 'reports/1/data', 'reports/1/export', 'reports/1/download',
    ):
        assert client.get(f'/api/1/{path}').status_code == HTTPStatus.NOT_FOUND, path


@pytest.fixture(name='materialized_summary_pnl')
def fixture_materialized_summary_pnl(rotkehlchen_api_server: APIServer) -> list[int]:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    prices = {JAN_10_2024: 1000, FEB_20_2025: 50}

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(prices.get(timestamp, 100)))

    return run_cost_basis(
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
        'net_fee_pnl': '0',
    }
    assert set(full['settings'].keys()) == set(COST_BASIS_SETTINGS)
    assert full['unruled_events_count'] == 0
    assert full['unruled_event_groups'] == []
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
        'net_fee_pnl': '0',
    }
    assert [row['key'] for row in filtered_2025['breakdowns']['by_asset']] == ['BTC']
    assert [row['key'] for row in filtered_2025['breakdowns']['by_location']] == ['optimism']

    # HTTP smoke check: `to_timestamp` (seconds) bounds post-window open data issues
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    insert_data_issue(
        database=database,
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=FEB_20_2025,
    )
    bounded_2024 = _query_summary(
        rotkehlchen_api_server,
        from_timestamp=JAN_10_2024 - 10,
        to_timestamp=JAN_10_2024 + 10,
    )
    assert bounded_2024['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}
    unbounded = _query_summary(rotkehlchen_api_server)
    assert unbounded['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.REBASING_TOKEN.value: 1},
    }


def test_pnl_report_unruled_events(rotkehlchen_api_server: APIServer) -> None:
    """Adding a rule from a filtered report only resolves matching events after processing."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    prices = {(A_ETH, JAN_10_2024): 10, (A_ETH, FEB_20_2025): 100}
    _, first, second, unrelated = run_cost_basis(
        database=database,
        events=[
            make_evm_event(
                timestamp=ts,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.AIRDROP,
                counterparty=counterparty,
                amount=amount,
            ) for ts, counterparty, amount in (
                (JAN_10_2024, 'uniswap-v3', '4'),
                (FEB_20_2025, 'uniswap-v3', '2'),
                (FEB_20_2025, 'uniswap-v3', '0.5'),
                (FEB_20_2025, None, '1'),
            )
        ],
        price_map=prices,
    )
    period = {'from_timestamp': FEB_20_2025, 'to_timestamp': FEB_20_2025}
    before = _query_summary(rotkehlchen_api_server, **period)
    assert before['totals']['num_events'] == 0
    assert before['unruled_events_count'] == 3
    assert before['unruled_event_groups'] == [
        {
            'event_type': 'receive',
            'event_subtype': 'airdrop',
            'counterparty': 'uniswap-v3',
            'count': 2,
            'default_rule_count': 3,
            'events': [{
                'event_identifier': event_id,
                'asset': A_ETH.identifier,
                'amount': amount,
                'timestamp': FEB_20_2025 * 1000,
                'location': LOCATION_ETHEREUM,
            } for event_id, amount in ((second, '0.5'), (first, '2'))],
        },
        {
            'event_type': 'receive',
            'event_subtype': 'airdrop',
            'counterparty': None,
            'count': 1,
            'default_rule_count': 3,
            'events': [{
                'event_identifier': unrelated,
                'asset': A_ETH.identifier,
                'amount': '1',
                'timestamp': FEB_20_2025 * 1000,
                'location': LOCATION_ETHEREUM,
            }],
        },
    ]

    group = before['unruled_event_groups'][0]
    assert_simple_ok_response(requests.put(
        api_url_for(rotkehlchen_api_server, 'accountingrulesresource'),
        json={
            'event_type': group['event_type'],
            'event_subtype': group['event_subtype'],
            'counterparty': group['counterparty'],
            'taxable': {'value': True},
            'count_entire_amount_spend': {'value': False},
            'count_cost_basis_pnl': {'value': False},
        },
    ))
    pending = _query_summary(rotkehlchen_api_server, **period)
    assert pending['rules_attribution_complete'] is False
    assert pending['unruled_event_groups'] == []

    run_cost_basis(database=database, price_map=prices)
    after = _query_summary(rotkehlchen_api_server, **period)
    assert after['rules_attribution_complete'] is True
    assert after['unruled_event_groups'] == [
        {**before['unruled_event_groups'][1], 'default_rule_count': 1},
    ]
    assert after['unruled_events_count'] == 1
    assert after['applied_rules'][0]['matched_events'] == 2
    assert after['totals']['total_pnl'] == '250'


def test_pnl_report_summary_filter_schema_wiring(rotkehlchen_api_server: APIServer) -> None:
    """JSON filter deserialization (`asset`, `location`, `location_labels`, `identifiers`,
    `event_types`, `counterparties`, `min_amount`/`max_amount`, and alias filters) wires through
    to `query_pnl_report_summary` without leaking unmatched open data issues."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        counterparty='uniswap-v3',
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    event_ids = run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 600), HistoryEventType.RECEIVE, amount='10'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, amount='1'),
            *make_swap_events(
                Timestamp(JAN_10_2024 + 60),
                spend=(A_ETH, '3'),
                receive=(A_DAI, '600'),
                counterparty='uniswap-v3',
            ),
            make_evm_event(
                Timestamp(FEB_20_2025 - 600),
                HistoryEventType.RECEIVE,
                amount='1',
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
            make_evm_event(
                FEB_20_2025,
                HistoryEventType.SPEND,
                amount='1',
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
                location_label=TEST_ADDR2,
            ),
        ],
        price_map=lambda asset, _to, ts: Price(
            FVal('1') if asset == A_DAI
            else (FVal('100') if ts < FEB_20_2025 else FVal('50')) if asset == A_BTC
            else (FVal('100') if ts < JAN_10_2024 else FVal('200')),
        ),
    )
    spend_id = event_ids[1]
    assert _query_summary(rotkehlchen_api_server, location_labels=[TEST_ADDR1])['spending'] == {
        'assets': [{'asset': 'ETH', 'amount': '1'}],
        'value': '200',
        'priced': 1,
        'unpriced': 0,
    }
    assert not _query_summary(rotkehlchen_api_server, event_types=['trade'])['spending']['assets']

    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_OPTIMISM,
        location_label='0x0000000000000000000000000000000000000099',
        asset=A_BTC.identifier,
        event_identifier=None,
        ts_start=JAN_10_2024,
    )

    for filters, expected_pnl, expected_events in (
        ({'asset': 'ETH'}, '400', 2),
        ({'location': LOCATION_OPTIMISM}, '-50', 1),
        ({'location_labels': [TEST_ADDR1]}, '400', 2),
        ({'identifiers': [spend_id]}, '100', 1),
        ({'event_types': ['trade']}, '300', 1),
        ({'counterparties': ['uniswap-v3']}, '300', 1),
        ({'from_timestamp': JAN_10_2024, 'min_amount': '2', 'max_amount': '4'}, '300', 1),
        ({'state_markers': ['customized']}, '0', 0),
    ):
        result = _query_summary(rotkehlchen_api_server, **filters)
        assert result['totals']['total_pnl'] == expected_pnl, filters
        assert result['totals']['num_events'] == expected_events, filters
        assert result['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}, filters


@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_report_summary_stale_marker_and_empty_period(
        rotkehlchen_api_server: APIServer,
) -> None:
    empty = _query_summary(
        rotkehlchen_api_server,
        from_timestamp=Timestamp(1577836800),  # 2020-01-01
        to_timestamp=Timestamp(1609459199),  # 2020-12-31
    )
    assert empty['totals']['num_events'] == 0
    assert empty['totals']['total_pnl'] == '0'
    assert empty['insights'] == {'top_gainer': None, 'largest_loss': None, 'net_fee_pnl': '0'}
    assert all(len(rows) == 0 for rows in empty['breakdowns'].values())
    assert empty['applied_rules'] == []
    assert empty['health']['stale'] is False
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


@pytest.mark.parametrize('resource', [
    'pnlreportsummaryresource',
    'pnlreportexportresource',
    'realizedpnlresource',
])
@pytest.mark.usefixtures('materialized_summary_pnl')
def test_pnl_validator_filters(rotkehlchen_api_server: APIServer, resource: str) -> None:
    """No PnL endpoint may silently drop a validator when building a transaction filter."""
    url = api_url_for(rotkehlchen_api_server, resource)
    validators = {'validator_indices': [1234567]}
    for field, value in (
        ('addresses', TEST_ADDR1),
        ('tx_refs', '0x' + '12' * 32),
        ('counterparties', 'gas'),
    ):
        assert_error_response(
            response=requests.post(url, json={**validators, field: [value]}),
            contained_in_msg='Validator indices cannot be combined',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    for index in (-1, str(2**63)):
        assert_error_response(
            response=requests.post(url, json={'validator_indices': [index]}),
            contained_in_msg='Must be greater than or equal to 0 and less than or equal to',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    for payload in (
        validators, {**validators, 'counterparties': ['eth2']},
        {'validator_indices': [0, 2**63 - 1]},
    ):
        assert (response := requests.post(url, json=payload)).status_code == HTTPStatus.OK, (
            response.text
        )
