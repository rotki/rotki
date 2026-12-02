import json
from typing import TYPE_CHECKING

from rotkehlchen.accounting.export.explorers import DEFAULT_TRANSACTION_EXPLORERS
from rotkehlchen.accounting.mixins.event import AccountingEventType
from rotkehlchen.accounting.pnl import PNL, PnlTotals
from rotkehlchen.accounting.structures.processed_event import (
    AccountingEventExportType,
    ProcessedAccountingEvent,
)
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_DAI, A_ETH
from rotkehlchen.db.filtering import ReportDataFilterQuery
from rotkehlchen.db.reports import DBAccountingReports
from rotkehlchen.db.settings import DBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tests.utils.constants import (
    A_GBP,
    TEST_PREMIUM_PNL_EVENTS_LIMIT,
    TEST_PREMIUM_PNL_REPORTS_LOOKUP_LIMIT,
)
from rotkehlchen.types import Price, Timestamp
from rotkehlchen.utils.misc import create_order_by_rules_list, timestamp_to_date

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def setup_db_account_settings(database: DBHandler) -> tuple[DBAccountingReports, DBSettings]:
    """Setup accounting reports and settings db"""
    dbreport = DBAccountingReports(database)

    settings = DBSettings(
        main_currency=A_GBP,
        calculate_past_cost_basis=False,
        include_gas_costs=False,
        pnl_csv_have_summary=False,
        pnl_csv_with_formulas=True,
        taxfree_after_period=15,
    )

    return dbreport, settings


def test_report_settings(database):
    dbreport, settings = setup_db_account_settings(database)

    start_ts = 1
    first_processed_timestamp = 4
    last_processed_timestamp = 9
    end_ts = 10
    report_id = dbreport.add_report(
        first_processed_timestamp=first_processed_timestamp,
        start_ts=start_ts,
        end_ts=end_ts,
        settings=settings,
    )
    total_actions = 10
    processed_actions = 2
    dbreport.add_report_overview(
        report_id=report_id,
        last_processed_timestamp=last_processed_timestamp,
        processed_actions=processed_actions,
        total_actions=total_actions,
        pnls=PnlTotals(),
    )
    data, entries_num = dbreport.get_reports(
        report_id=report_id,
        limit=TEST_PREMIUM_PNL_REPORTS_LOOKUP_LIMIT,
    )
    assert len(data) == 1
    assert entries_num == 1
    report = data[0]
    assert report['identifier'] == report_id
    assert report['start_ts'] == start_ts
    assert report['first_processed_timestamp'] == first_processed_timestamp
    assert report['last_processed_timestamp'] == last_processed_timestamp
    assert report['processed_actions'] == processed_actions
    assert report['total_actions'] == total_actions

    returned_settings = report['settings']
    assert len(returned_settings) == 8
    for x in ('calculate_past_cost_basis', 'include_crypto2crypto', 'include_gas_costs', 'profit_currency', 'taxfree_after_period', 'cost_basis_method', 'eth_staking_taxable_after_withdrawal_enabled', 'include_fees_in_cost_basis'):  # noqa: E501
        setting_name = 'main_currency' if x == 'profit_currency' else x
        if setting_name == 'cost_basis_method':
            value = settings.cost_basis_method.serialize()
        else:
            value = getattr(settings, setting_name)
        assert returned_settings[x] == value


def test_report_events_sort_by_columns(database):
    """Test that sorting by asset, pnl_taxable and timestamp works correctly"""
    timestamp_1_secs, timestamp_2_secs, eth_price_ts_1, eth_price_ts_2, half_amount, hundred, forty = Timestamp(1741634066), Timestamp(1741634100), FVal('2000'), FVal('2200'), FVal(0.5), FVal('100'), FVal('40')  # noqa: E501

    dbreport, settings = setup_db_account_settings(database)

    report_id = dbreport.add_report(
        first_processed_timestamp=timestamp_1_secs,
        start_ts=timestamp_1_secs,
        end_ts=timestamp_2_secs,
        settings=settings,
    )

    events = [
        ProcessedAccountingEvent(
            event_type=AccountingEventType.TRANSACTION_EVENT,
            notes='Received 1 ETH',
            location=LOCATION_ETHEREUM,
            timestamp=timestamp_1_secs,
            asset=A_ETH,
            free_amount=ONE,
            taxable_amount=ZERO,
            price=Price(eth_price_ts_1),
            pnl=PNL(free=ZERO, taxable=eth_price_ts_1),
            cost_basis=None,
            index=0,
            extra_data={},
        ), ProcessedAccountingEvent(
            event_type=AccountingEventType.TRANSACTION_EVENT,
            notes='Send 0.5 ETH to 0xABC',
            location=LOCATION_ETHEREUM,
            timestamp=timestamp_2_secs,
            asset=A_ETH,
            free_amount=ZERO,
            taxable_amount=half_amount,
            price=Price(eth_price_ts_2),
            pnl=PNL(taxable=half_amount, free=ONE),
            cost_basis=None,
            index=1,
            extra_data={},
        ), ProcessedAccountingEvent(
            event_type=AccountingEventType.TRANSACTION_EVENT,
            notes='Received 100 DAI',
            location=LOCATION_ETHEREUM,
            timestamp=timestamp_2_secs,
            asset=A_DAI,
            free_amount=hundred,
            taxable_amount=ZERO,
            price=Price(ONE),
            pnl=PNL(taxable=ZERO, free=hundred),
            cost_basis=None,
            index=0,
            extra_data={},
        ), ProcessedAccountingEvent(
            event_type=AccountingEventType.TRANSACTION_EVENT,
            notes='Send 40 DAI to 0xABC',
            location=LOCATION_ETHEREUM,
            timestamp=timestamp_2_secs,
            asset=A_DAI,
            free_amount=ZERO,
            taxable_amount=forty,
            price=Price(ONE),
            pnl=PNL(taxable=forty, free=ZERO),
            cost_basis=None,
            index=0,
            extra_data={},
        ),
    ]

    for event in events:
        dbreport.add_report_data(
            report_id=report_id,
            time=event.timestamp,
            ts_converter=timestamp_to_date,
            event=event,
        )

    test_cases = [
        {
            'column': 'asset',
            'expected_values': [A_DAI, A_DAI, A_ETH, A_ETH],
            'check_field': lambda event: event.asset,
        }, {
            'column': 'pnl_free',
            'expected_values': [ZERO, ZERO, ONE, hundred],
            'check_field': lambda event: event.pnl.free,
        }, {
            'column': 'pnl_taxable',
            'expected_values': [ZERO, half_amount, forty, eth_price_ts_1],
            'check_field': lambda event: event.pnl.taxable,
        }, {
            'column': 'timestamp',
            'expected_values': [timestamp_1_secs, timestamp_2_secs, timestamp_2_secs, timestamp_2_secs],  # noqa: E501
            'check_field': lambda event: event.timestamp,
        },
    ]

    for test_case in test_cases:
        for is_ascending in (True, False):
            filter_query = ReportDataFilterQuery.make(
                order_by_rules=create_order_by_rules_list(
                    data={
                        'order_by_attributes': [test_case['column']],
                        'ascending': [is_ascending],
                    },
                    default_order_by_fields=['timestamp'],
                    default_ascending=[False],
                ),
                report_id=report_id,
            )

            results, _, _ = dbreport.get_report_data(
                filter_=filter_query,
                limit=TEST_PREMIUM_PNL_EVENTS_LIMIT,
            )
            for idx, event in enumerate(results):
                field_value_fn = test_case['check_field']
                field_value = field_value_fn(event)

                index = idx if is_ascending else len(results) - 1 - idx
                expected_value = test_case['expected_values'][index]
                assert field_value == expected_value


def test_get_report_data_pagination_total_count(database: DBHandler) -> None:
    """Test that entries_total is calculated correctly with and without pagination.

    This is a regression test for https://github.com/rotki/rotki/issues/11108
    where entries_total would always return the total count of all events in
    the table when pagination was used, ignoring any filters applied.
    """
    dbreport, settings = setup_db_account_settings(database)
    report_ids, event_counter = [], 0
    timestamps = [Timestamp(1741634066 + i * 100) for i in range(5)]
    for report_idx in range(2):
        num_events = 3 if report_idx == 0 else 2
        start_ts = timestamps[event_counter]
        end_ts = timestamps[event_counter + num_events - 1]
        report_id = dbreport.add_report(
            first_processed_timestamp=start_ts,
            start_ts=start_ts,
            end_ts=end_ts,
            settings=settings,
        )
        report_ids.append(report_id)

        for event_idx in range(num_events):
            event = ProcessedAccountingEvent(
                event_type=AccountingEventType.TRANSACTION_EVENT,
                notes=f'Report {report_idx + 1} - Event {event_idx + 1}',
                location=LOCATION_ETHEREUM,
                timestamp=timestamps[event_counter],
                asset=A_ETH if event_idx % 2 == 0 else A_DAI,
                free_amount=FVal(event_idx + 1),
                taxable_amount=ZERO,
                price=Price(FVal(2000 + event_counter * 100)),
                pnl=PNL(free=ZERO, taxable=ZERO),
                cost_basis=None,
                index=event_counter,
                extra_data={},
            )
            dbreport.add_report_data(
                report_id=report_id,
                time=event.timestamp,
                ts_converter=timestamp_to_date,
                event=event,
            )
            event_counter += 1

    # Check that first report with pagination returns correct count
    results, entries_found, entries_total = dbreport.get_report_data(
        filter_=ReportDataFilterQuery.make(
            report_id=report_ids[0],
            limit=2,
            offset=0,
        ),
        limit=TEST_PREMIUM_PNL_EVENTS_LIMIT,
    )
    assert len(results) == 2
    assert entries_found == 3
    assert entries_total == 3

    # Check that second report with pagination returns only its events
    results, entries_found, entries_total = dbreport.get_report_data(
        filter_=ReportDataFilterQuery.make(
            report_id=report_ids[1],
            limit=10,
            offset=0,
        ),
        limit=TEST_PREMIUM_PNL_EVENTS_LIMIT,
    )
    assert len(results) == 2
    assert entries_found == 2
    assert entries_total == 2

    # Check that without pagination entries_total equals entries_found
    results, entries_found, entries_total = dbreport.get_report_data(
        filter_=ReportDataFilterQuery.make(
            report_id=report_ids[0],
        ),
        limit=TEST_PREMIUM_PNL_EVENTS_LIMIT,
    )
    assert len(results) == 3
    assert entries_found == 3
    assert entries_total == entries_found

    # Check that timestamp filter with pagination returns filtered count
    results, entries_found, entries_total = dbreport.get_report_data(
        filter_=ReportDataFilterQuery.make(
            report_id=report_ids[0],
            from_ts=timestamps[1],
            to_ts=timestamps[2],
            limit=1,
            offset=0,
        ),
        limit=TEST_PREMIUM_PNL_EVENTS_LIMIT,
    )
    assert len(results) == 1
    assert entries_found == 2
    assert entries_total == 2


def test_deserialize_event_with_null_notes_can_be_csv_exported(database: DBHandler) -> None:
    """Regression test: historic reports may have persisted events with a null notes
    field. The CSV export ran EVM_ADDRESS_REGEX.sub on those notes, which raised
    `TypeError: expected string or bytes-like object, got 'NoneType'` for EVM-location
    events, causing the export endpoint to 500.
    """
    event = ProcessedAccountingEvent(
        event_type=AccountingEventType.TRANSACTION_EVENT,
        notes='placeholder',  # will be overwritten with null in the stored payload
        location=LOCATION_ETHEREUM,
        timestamp=Timestamp(1741634066),
        asset=A_ETH,
        free_amount=ONE,
        taxable_amount=ZERO,
        price=Price(FVal('2000')),
        pnl=PNL(free=ZERO, taxable=ZERO),
        cost_basis=None,
        index=0,
        extra_data={},
    )
    stored = json.loads(event.serialize_for_db(ts_converter=timestamp_to_date))
    stored['notes'] = None  # simulate a historic row saved with null notes

    restored = ProcessedAccountingEvent.deserialize_from_db(
        timestamp=event.timestamp,
        stringified_json=json.dumps(stored),
    )
    # this is what crashed before the fix: EVM_ADDRESS_REGEX.sub on a None string
    exported = restored.to_exported_dict(
        ts_converter=timestamp_to_date,
        export_type=AccountingEventExportType.CSV,
        database=database,
        transaction_explorers=DEFAULT_TRANSACTION_EXPLORERS,
    )
    assert restored.notes == ''
    assert exported['notes'] == ''
