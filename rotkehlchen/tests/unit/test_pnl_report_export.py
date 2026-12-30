import csv
import io
import json
import shutil
import zipfile
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
from marshmallow.exceptions import ValidationError

from rotkehlchen.accounting.cost_basis.disposals import HoldingPeriod, HoldingTerm
from rotkehlchen.accounting.cost_basis.export import (
    _NARROW_ISSUE_EVENT_ID_LIMIT,
    StaleCostBasisError,
    _decode_tx_hash,
    _format_filter_scope,
    _format_period_slug,
    _format_utc_ts_and_date,
    _load_open_event_data_issues,
    _sanitize_filename_token,
    export_pnl_report,
)
from rotkehlchen.accounting.cost_basis.pnl import (
    query_events_cost_basis,
    query_realized_pnl,
    with_pnl_timestamp_bounds,
)
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    _FULL_COST_BASIS_COLUMNS,
    _SUMMARY_COST_BASIS_COLUMNS,
    PnlExportFile,
    _build_cost_basis_rows_query,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.export.csv import CSVWriteError
from rotkehlchen.api.v1.schemas import (
    EventGroupPositionSchema,
    ExportHistoryEventSchema,
    HistoryEventFilterSchema,
    HistoryEventSchema,
    HistoryEventsDeletionSchema,
    PnlReportExportSchema,
    PnlReportSummarySchema,
    RealizedPnlSchema,
)
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorDetails, ValidatorType
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_AUTO_STAKE,
)
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import (
    A_BTC,
    A_CRV_3CRV,
    A_DAI,
    A_ETH,
    A_EUR,
    A_GRT,
    A_KFEE,
    A_USD,
    A_USDC,
)
from rotkehlchen.constants.timing import DAY_IN_SECONDS as DAY
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import COST_BASIS_CALCULATION_VERSION, COST_BASIS_SETTINGS
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.filtering import (
    DataIssuesFilterQuery,
    DBTimestampFilter,
    HistoricalBalancesFilterQuery,
    HistoryEventFilterQuery,
    HistoryEventWithTxRefFilterQuery,
    SolanaEventFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueSeverity, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.bridges import (
    match_bridge_transactions,
    resolve_bridge_event_external,
    update_bridge_matched_event,
)
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.events import update_asset_movement_matched_event
from rotkehlchen.tests.unit.accounting.parity.harness import (
    asset_movement,
    evm_event,
    history_event,
    ts,
)
from rotkehlchen.tests.unit.test_cost_basis_materialization import (
    run_balancer_exit,
    run_curve_lifecycle,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    AddressbookEntry,
    CostBasisMethod,
    Eth2PubKey,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)
from rotkehlchen.utils.misc import create_timestamp

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.filtering import HistoryBaseEntryFilterQuery
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


JAN_01_2024: Final = Timestamp(1_704_067_200)  # 2024-01-01T00:00:00Z
DEC_31_2024: Final = Timestamp(1_735_689_599)  # 2024-12-31T23:59:59Z
JAN_10_2024: Final = Timestamp(JAN_01_2024 + 9 * DAY)
FEB_15_2024: Final = Timestamp(JAN_01_2024 + 45 * DAY)
MAR_20_2024: Final = Timestamp(JAN_01_2024 + 79 * DAY)
JUN_01_2024: Final = Timestamp(JAN_01_2024 + 152 * DAY)


def _run_usd_cost_basis(
        database: DBHandler,
        events: list[Any],
        price_map: Mapping[tuple[Any, Timestamp], int | str | None],
        method: CostBasisMethod = CostBasisMethod.FIFO,
        **settings: Any,
) -> list[int]:
    settings.setdefault('main_currency', A_USD)
    return run_cost_basis(
        database=database,
        events=events,
        price_map=price_map,
        method=method,
        **settings,
    )


def _parse_csv(content: str, delimiter: str = ',') -> tuple[list[str], list[dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
    assert reader.fieldnames is not None
    return list(reader.fieldnames), list(reader)


def _export_and_parse(
        database: DBHandler,
        tmp_path: Path,
        files: Collection[PnlExportFile],
        *,
        filter_query: HistoryBaseEntryFilterQuery | None = None,
        delimiter: str = ',',
) -> dict[PnlExportFile, tuple[list[str], list[dict[str, str]]]]:
    result = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make() if filter_query is None else filter_query,
        files=files,
        directory_path=tmp_path,
    )
    paths_by_name = {path.stem: path for path in result.paths}
    return {
        file_kind: _parse_csv(
            paths_by_name[file_kind.value].read_text(encoding='utf-8'),
            delimiter=delimiter,
        )
        for file_kind in files
    }


def test_french_portfolio_export(database: DBHandler, tmp_path: Path) -> None:
    """A two-lot disposal reconciles with the event and the effective rules in EUR."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    *_, sale, _, _ = run_cost_basis(
        database, [
            *make_swap_events(JAN_01_2024, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
            *make_swap_events(JAN_10_2024, spend=(A_EUR, '900'), receive=(A_ETH, '7')),
            *make_swap_events(
                MAR_20_2024, spend=(A_ETH, '3'), receive=(A_EUR, '450'), fee=(A_EUR, '10'),
            ),
        ], method=CostBasisMethod.FRANCE, main_currency=A_EUR, wallet_based_cost_tracking=True,
        include_fees_in_cost_basis=False, include_crypto2crypto=True,
    )
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile))
    _, (disposal,) = parsed[PnlExportFile.PNL_EVENTS]
    assert disposal['event_id'] == str(sale)
    assert disposal['proceeds_eur'] == '440'
    assert disposal['cost_basis_eur'] == '375'
    assert disposal['taxable_pnl_eur'] == '65'
    _, lots = parsed[PnlExportFile.LOT_DISPOSALS]
    assert [row['cost_basis_eur'] for row in lots] == ['125', '250']
    assert all(row['method'] == 'france' and row['holding_days'] == '' for row in lots)
    assert sum(FVal(row['taxable_pnl_eur']) for row in lots) == FVal(65)
    _, rows = parsed[PnlExportFile.RULES_AND_SETTINGS]
    settings = {row['key']: row['value'] for row in rows if row['section'] == 'setting'}
    assert settings['cost_basis_method'] == 'france'
    assert settings['wallet_based_cost_tracking'] == settings['include_crypto2crypto'] == 'false'
    assert settings['include_fees_in_cost_basis'] == 'true'


def test_french_filtered_report_includes_portfolio_issues(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Uncovered BTC from another wallet affects the capital available for a later ETH sale."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    ids = run_cost_basis(database, [
        *make_swap_events(JAN_01_2024, spend=(A_EUR, '1000'), receive=(A_ETH, '2')),
        *make_swap_events(
            FEB_15_2024, spend=(A_BTC, '1'), receive=(A_EUR, '500'), location_label=TEST_ADDR2,
        ),
        *make_swap_events(MAR_20_2024, spend=(A_ETH, '2'), receive=(A_EUR, '800')),
        *make_swap_events(JUN_01_2024, spend=(A_BTC, '2'), receive=(A_EUR, '600')),
    ], price_map={(A_ETH, FEB_15_2024): '250'}, method=CostBasisMethod.FRANCE, main_currency=A_EUR)
    with database.conn.read_ctx() as cursor:
        issue_id, = cursor.execute(
            'SELECT id FROM data_issues WHERE kind=? AND event_identifier=?',
            (IssueKind.MISSING_COST_BASIS.value, ids[2]),
        ).fetchone()
    filters = HistoryEventFilterQuery.make(
        from_ts=MAR_20_2024, to_ts=MAR_20_2024, assets=(A_ETH,),
    )
    readiness = query_realized_pnl(database, filters, None)['report_readiness']
    assert readiness['ready'] is False
    assert readiness['open_issues_by_kind'] == {'missing_cost_basis': 1}
    summary = query_pnl_report_summary(database, filters)
    assert summary['totals']['taxable_pnl'] == '300'
    assert summary['health']['open_data_issues'] == {
        'total': 1, 'by_kind': {'missing_cost_basis': 1},
    }
    assert query_pnl_report_open_issue_ids(database, filters) == {issue_id}
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile), filter_query=filters)
    _, rows = parsed[PnlExportFile.RULES_AND_SETTINGS]
    health = next(row for row in rows if row['key'] == 'open_data_issues')
    assert health['value'] == '1'
    assert health['notes'] == 'missing_cost_basis=1'
    _, (sale,) = parsed[PnlExportFile.PNL_EVENTS]
    assert sale['data_issues'] == 'missing_cost_basis'


@pytest.mark.parametrize('partial', [True, False])
def test_french_export_missing_inventory(
        database: DBHandler,
        tmp_path: Path,
        partial: bool,
) -> None:
    """Untracked units add no capital, but the sale still draws from the whole portfolio."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    events = make_swap_events(
        JAN_01_2024, spend=(A_EUR, '300' if partial else '600'), receive=(A_BTC, '1'),
    )
    if partial:
        events.extend(make_swap_events(JAN_10_2024, spend=(A_EUR, '300'), receive=(A_ETH, '1')))
    events.extend(make_swap_events(MAR_20_2024, spend=(A_ETH, '2'), receive=(A_EUR, '400')))
    run_cost_basis(
        database, events, method=CostBasisMethod.FRANCE, main_currency=A_EUR,
        price_map={(A_BTC, MAR_20_2024): '800'},
    )
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile))
    _, (sale,) = parsed[PnlExportFile.PNL_EVENTS]
    assert sale['cost_basis_eur'] == sale['taxable_pnl_eur'] == '200'
    _, lots = parsed[PnlExportFile.LOT_DISPOSALS]
    assert lots[-1]['tax_status'] == 'missing_basis'
    assert all(lot['basis_per_unit_eur'] == '100' for lot in lots)
    assert sum(FVal(lot['cost_basis_eur']) for lot in lots) == FVal(200)
    assert sum(FVal(lot['taxable_pnl_eur']) for lot in lots) == FVal(200)


@pytest.mark.parametrize('method', [
    CostBasisMethod.FRANCE, CostBasisMethod.CANADA, CostBasisMethod.UK,
])
def test_method_preserves_holding_period(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
) -> None:
    """The saved split resumes in FIFO, including the individual lots and the CSV columns."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    prices = {(A_ETH, JAN_01_2024): 10, (A_ETH, MAR_20_2024): 15}
    _, sale = run_cost_basis(
        database,
        [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND),
        ],
        prices, method=method, main_currency=A_EUR,
        taxfree_after_period=-1, holding_period_enabled=True,
        holding_period_length=2, holding_period_unit='months',
    )
    query = HistoryEventFilterQuery.make(identifiers=[sale])
    for enabled in (False, True):
        if enabled:
            run_cost_basis(database, price_map=prices, method=CostBasisMethod.FIFO)
        with database.conn.read_ctx() as cursor:
            settings = database.get_settings(cursor)
        assert settings.holding_period_enabled is True
        assert settings.holding_period_length == 2
        assert settings.holding_period_unit == 'months'
        summary = query_pnl_report_summary(database, query)
        assert ('by_holding_period' in summary['breakdowns']) is enabled
        assert summary['totals']['taxable_pnl'] == '5'
        lot = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]['lots'][0]
        assert lot.get('holding_period') == ('long_term' if enabled else None)
        files = _export_and_parse(database, tmp_path, list(PnlExportFile), filter_query=query)
        assert ('holding_period' in files[PnlExportFile.LOT_DISPOSALS][0]) is enabled
        assert ('long_term_gain_eur' in files[PnlExportFile.PNL_EVENTS][0]) is enabled


def test_holding_period_boundaries() -> None:
    period = HoldingPeriod(1, 'years')
    lot = {'acquired_at': JAN_01_2024}
    anniversary = (JAN_01_2024 + 366 * DAY) * 1000
    assert period.classify(lot, anniversary + DAY * 1000 - 1) == HoldingTerm.SHORT
    assert period.classify(lot, anniversary + DAY * 1000) == HoldingTerm.LONG
    assert HoldingPeriod(365, 'days').classify(lot, anniversary) == HoldingTerm.LONG
    leap_day = {'acquired_at': JAN_01_2024 + 59 * DAY}
    assert period.classify(leap_day, anniversary + 58 * DAY * 1000) == HoldingTerm.SHORT
    assert period.classify(leap_day, anniversary + 59 * DAY * 1000) == HoldingTerm.LONG
    jan_31 = {'acquired_at': JAN_01_2024 + 30 * DAY}
    monthly = HoldingPeriod(1, 'months')
    assert monthly.classify(jan_31, (JAN_01_2024 + 59 * DAY) * 1000) == HoldingTerm.SHORT
    assert monthly.classify(jan_31, (JAN_01_2024 + 60 * DAY) * 1000) == HoldingTerm.LONG
    assert period.classify(None, anniversary) == HoldingTerm.UNKNOWN
    placeholder = {**lot, 'basis_source': 'zero_cost'}
    assert period.classify(placeholder, anniversary) == HoldingTerm.UNKNOWN
    assert period.classify(lot, 0) == HoldingTerm.UNKNOWN


@pytest.mark.parametrize(('purchase', 'sale', 'amount', 'basis', 'proceeds', 'term', 'gain'), [
    # Taxpayer Advocate Service gives two sale prices for Mary's 5 BTC bought for $50,000.
    # Only April and July are specified, so use the first of each month in 2024.
    # https://www.taxpayeradvocate.irs.gov/get-help/general/digital-assets/
    pytest.param(
        '2024-04-01', '2024-07-01', '5', '50000', '52000', 'short_term', '2000',
        id='taxpayer-advocate-short-term-gain',
    ),
    pytest.param(
        '2024-04-01', '2024-07-01', '5', '50000', '48000', 'short_term', '-2000',
        id='taxpayer-advocate-short-term-loss',
    ),
    # IRS Nationwide Tax Forum 2022, slide 21. Buy 1,000 BTC at $0.10 and sell at $53,530.26.
    # https://www.irs.gov/pub/irs-npl/2022ntf-09.pdf#page=21
    pytest.param(
        '2010-10-20', '2021-04-21', '1000', '100', '53530260', 'long_term', '53530160',
        id='irs-tax-forum-long-term-gain',
    ),
])
def test_holding_period_irs_bitcoin_sales(
        database: DBHandler,
        tmp_path: Path,
        purchase: str,
        sale: str,
        amount: str,
        basis: str,
        proceeds: str,
        term: str,
        gain: str,
) -> None:
    """Check the published Bitcoin sales against the report and both disposal exports."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    sold_at = create_timestamp(sale, '%Y-%m-%d')
    _run_usd_cost_basis(
        database, [
            *make_swap_events(
                create_timestamp(purchase, '%Y-%m-%d'),
                spend=(A_USD, basis), receive=(A_BTC, amount),
            ),
            *make_swap_events(sold_at, spend=(A_BTC, amount), receive=(A_USD, proceeds)),
        ],
        price_map={}, holding_period_enabled=True, taxfree_after_period=-1,
    )
    query = HistoryEventFilterQuery.make(from_ts=sold_at, assets=(A_BTC,))
    summary = query_pnl_report_summary(database, query)
    row, = summary['breakdowns']['by_holding_period']
    _assert_subset(row, {
        'key': term, 'proceeds': proceeds, 'basis_removed': basis, 'realized_pnl': gain,
    })
    assert summary['totals']['disposals_taxable_pnl'] == gain
    files = {PnlExportFile.LOT_DISPOSALS, PnlExportFile.PNL_EVENTS}
    parsed = _export_and_parse(database, tmp_path, files, filter_query=query)
    lot, = parsed[PnlExportFile.LOT_DISPOSALS][1]
    _assert_subset(lot, {
        'holding_period': term, 'amount_disposed': amount, 'cost_basis_usd': basis,
        'proceeds_usd': proceeds, 'taxable_pnl_usd': gain,
    })
    event, = parsed[PnlExportFile.PNL_EVENTS][1]
    assert event[f'{term}_gain_usd'] == gain


def test_holding_period_mixed_average_basis(database: DBHandler, tmp_path: Path) -> None:
    """Use the share quantities and prices from 26 CFR 1.1012-1(e)(7)(vi), Example 2.
    https://www.law.cornell.edu/cfr/text/26/1.1012-1#e_7

    ETH stands in for the fund shares. Four $200 purchases yield 89 shares. Selling 40
    for $400 consumes 25 long-term shares and 15 short-term shares. The example rounds
    $800/89 to $8.99 per share, giving $25.25 long-term and $15.15 short-term gains.
    Rotki retains the full average, so the gain per unit is $90/89 instead of $1.01.
    """
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    events = []
    for month, amount in enumerate(('25', '24', '20', '20'), start=1):
        events.extend(make_swap_events(
            create_timestamp(f'2010-{month:02}-08', '%Y-%m-%d'),
            spend=(A_USD, '200'), receive=(A_ETH, amount),
        ))
    sold_at = create_timestamp('2011-01-15', '%Y-%m-%d')
    events.extend(make_swap_events(sold_at, spend=(A_ETH, '40'), receive=(A_USD, '400')))
    _run_usd_cost_basis(
        database, events, price_map={}, method=CostBasisMethod.ACB,
        holding_period_enabled=True, taxfree_after_period=-1,
    )
    query = HistoryEventFilterQuery.make(from_ts=sold_at, assets=(A_ETH,))
    summary = query_pnl_report_summary(database, query)
    terms = {row['key']: row for row in summary['breakdowns']['by_holding_period']}
    assert terms.keys() == {'long_term', 'short_term'}
    assert terms['long_term']['proceeds'] == '250'
    assert terms['short_term']['proceeds'] == '150'
    long_gain = FVal(terms['long_term']['realized_pnl'])
    short_gain = FVal(terms['short_term']['realized_pnl'])
    assert long_gain.is_close(FVal(90) * 25 / 89)
    assert short_gain.is_close(FVal(90) * 15 / 89)
    assert round(long_gain / 25, 2) * 25 == FVal('25.25')
    assert round(short_gain / 15, 2) * 15 == FVal('15.15')
    assert long_gain + short_gain == FVal(summary['totals']['disposals_taxable_pnl'])
    kind = PnlExportFile.LOT_DISPOSALS
    _, lots = _export_and_parse(database, tmp_path, {kind}, filter_query=query)[kind]
    assert [(lot['holding_period'], lot['amount_disposed']) for lot in lots] == [
        ('long_term', '25'), ('short_term', '15'),
    ]


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_holding_period_report(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
) -> None:
    """One spend spans two acquisition dates and a shortfall. No setting edit rematches lots."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    old = Timestamp(JAN_01_2024 - 400 * DAY)
    _, _, spend = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(old, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, amount='3'),
        ],
        price_map={
            (A_ETH, old): '1000',
            (A_ETH, JAN_01_2024): '3500',
            (A_ETH, JAN_10_2024): '3000',
        },
        method=method, taxfree_after_period=-1,
    )
    query = HistoryEventFilterQuery.make(from_ts=JAN_10_2024)
    before = query_pnl_report_summary(database, query)
    assert 'by_holding_period' not in before['breakdowns']
    files = {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY,
             PnlExportFile.RULES_AND_SETTINGS}
    original = _export_and_parse(database, tmp_path, files, filter_query=query)
    assert 'holding_period' not in original[PnlExportFile.LOT_DISPOSALS][0]
    assert 'short_term_gain_usd' not in original[PnlExportFile.PNL_EVENTS][0]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(holding_period_enabled=True))

    summary = query_pnl_report_summary(database, query)
    assert summary['totals'] == before['totals']
    assert summary['health']['stale'] is False
    expected = {
        'short_term': '-500' if method == CostBasisMethod.FIFO else '750',
        'long_term': '2000' if method == CostBasisMethod.FIFO else '750',
        'unclassified': '3000',
    }
    assert {row['key']: row['realized_pnl'] for row in summary['breakdowns']['by_holding_period']} == expected  # noqa: E501
    parsed = _export_and_parse(database, tmp_path, files, filter_query=query)
    for kind, (_, rows) in parsed.items():
        assert len(rows) == summary['export_counts'][kind.value]
    assert [row['holding_period'] for row in parsed[PnlExportFile.LOT_DISPOSALS][1]] == [
        'long_term', 'short_term', 'unclassified',
    ]
    assert {row['key']: row['taxable_pnl_usd'] for row in parsed[PnlExportFile.SUMMARY][1]
            if row['section'] == 'by_holding_period'} == expected
    for term, gain in expected.items():
        assert parsed[PnlExportFile.PNL_EVENTS][1][0][f'{term}_gain_usd'] == gain
    lots = query_events_cost_basis(database, [spend])['entries'][str(spend)][0]['lots']
    assert [lot['holding_period'] for lot in lots] == ['long_term', 'short_term']
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            holding_period_length=18, holding_period_unit='months',
        ))
    changed = query_pnl_report_summary(database, query)
    assert changed['totals'] == before['totals']
    assert changed['breakdowns']['by_holding_period'][0]['realized_pnl'] == '1500'
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(holding_period_enabled=False))
    assert query_pnl_report_summary(database, query) == before
    restored = _export_and_parse(database, tmp_path, files, filter_query=query)
    for kind in (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY):
        assert restored[kind] == original[kind]


def test_holding_period_unmatched_deposit(database: DBHandler, tmp_path: Path) -> None:
    """An exchange deposit with a market price has no acquisition date until matched."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    deposit, = asset_movement(
        at=JAN_10_2024, location=LOCATION_KRAKEN, location_label='kraken',
        subtype=HistoryEventSubType.RECEIVE, asset=A_ETH, amount='1',
    )
    _run_usd_cost_basis(
        database, [deposit], {(A_ETH, JAN_10_2024): '1000'}, taxfree_after_period=-1,
    )
    sale, = run_cost_basis(
        database, [history_event(
            at=MAR_20_2024, location=LOCATION_KRAKEN, location_label='kraken',
            event_type=HistoryEventType.SPEND, amount='1',
        )], price_map={(A_ETH, MAR_20_2024): '3000'}, holding_period_enabled=True,
    )
    query = HistoryEventFilterQuery.make(identifiers=[sale])
    term, = query_pnl_report_summary(database, query)['breakdowns']['by_holding_period']
    assert (term['key'], term['realized_pnl']) == ('unclassified', '2000')
    lots = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]['lots']
    assert lots[0]['holding_period'] == 'unclassified'
    files = {PnlExportFile.LOT_DISPOSALS, PnlExportFile.PNL_EVENTS}
    parsed = _export_and_parse(database, tmp_path, files, filter_query=query)
    assert parsed[PnlExportFile.LOT_DISPOSALS][1][0]['holding_period'] == 'unclassified'
    assert parsed[PnlExportFile.PNL_EVENTS][1][0]['unclassified_gain_usd'] == '2000'


@pytest.mark.parametrize(('received', 'unmatched_gain', 'gain'), [
    ('1', '1000', '2000'),
    ('0.8', '800', '1400'),  # The bridge kept 0.2 ETH. The whole cost carries to the receipt.
])
@pytest.mark.parametrize('wallet_based', [True, False])
def test_holding_period_bridge(
        database: DBHandler,
        tmp_path: Path,
        wallet_based: bool,
        received: str,
        unmatched_gain: str,
        gain: str,
) -> None:
    """Matching two already decoded legs must replay both sides, including checkpointed lots."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    bought = Timestamp(JAN_01_2024 - 400 * DAY)
    arrived = Timestamp(JAN_01_2024 + 300)
    deposit = make_evm_event(
        JAN_01_2024, HistoryEventType.DEPOSIT, event_subtype=HistoryEventSubType.BRIDGE,
        counterparty=CPT_ACROSS,
    )
    receipt = make_evm_event(
        arrived, HistoryEventType.WITHDRAWAL, event_subtype=HistoryEventSubType.BRIDGE,
        counterparty=CPT_ACROSS, location=LOCATION_ARBITRUM_ONE, amount=received,
    )
    for leg in (deposit, receipt):
        leg.extra_data = {'bridge': {'transfer_id': '4024312'}}
    prices = {
        (A_ETH, bought): '1000', (A_ETH, JAN_01_2024): '2000',
        (A_ETH, arrived): '2000', (A_ETH, JAN_10_2024): '3000',
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        buy, deposit.identifier, receipt.identifier, sale = _run_usd_cost_basis(
            database, [
                make_evm_event(bought, HistoryEventType.RECEIVE), deposit, receipt,
                make_evm_event(
                    JAN_10_2024, HistoryEventType.SPEND,
                    location=LOCATION_ARBITRUM_ONE, amount=received,
                ),
            ], prices, taxfree_after_period=-1, holding_period_enabled=True,
            wallet_based_cost_tracking=wallet_based,
        )
    query = HistoryEventFilterQuery.make(identifiers=[sale])
    term, = query_pnl_report_summary(database, query)['breakdowns']['by_holding_period']
    assert (term['key'], term['realized_pnl']) == ('unclassified', unmatched_gain)

    match_bridge_transactions(database)
    assert query_events_cost_basis(database, [deposit.identifier])['stale'] == [deposit.identifier]
    run_cost_basis(database, price_map=prices)
    term, = query_pnl_report_summary(database, query)['breakdowns']['by_holding_period']
    assert (term['key'], term['realized_pnl']) == ('long_term', gain)
    lot, = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]['lots']
    assert (lot['lot_id'], lot['acquired_at'], lot['holding_period']) == (
        str(buy), bought, 'long_term',
    )
    files = {PnlExportFile.LOT_DISPOSALS, PnlExportFile.PNL_EVENTS}
    parsed = _export_and_parse(database, tmp_path, files, filter_query=query)
    assert parsed[PnlExportFile.LOT_DISPOSALS][1][0]['holding_period'] == 'long_term'
    assert parsed[PnlExportFile.PNL_EVENTS][1][0]['long_term_gain_usd'] == gain

    with database.user_write() as cursor:
        database.add_to_ignored_action_ids(cursor, [receipt.group_identifier])
    assert query_events_cost_basis(database, [deposit.identifier])['stale'] == [deposit.identifier]


def test_holding_period_external_bridge_receipt(database: DBHandler) -> None:
    """An explicitly external bridge receipt is an acquisition at arrival."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    receipt = make_evm_event(
        JAN_01_2024, HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.BRIDGE, counterparty=CPT_ACROSS,
    )
    prices = {(A_ETH, JAN_01_2024): '1000', (A_ETH, JAN_10_2024): '3000'}
    receipt.identifier, sale = _run_usd_cost_basis(
        database, [receipt, make_evm_event(JAN_10_2024, HistoryEventType.SPEND)],
        prices, taxfree_after_period=-1, holding_period_enabled=True,
    )
    assert resolve_bridge_event_external(DBHistoryEvents(database), receipt)
    run_cost_basis(database, price_map=prices)
    lot, = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]['lots']
    assert lot['holding_period'] == 'short_term'


@pytest.mark.parametrize('kind', [
    'deposit', 'exchange_receipt', 'bridge', 'matched_bridge', 'exit',
])
def test_holding_period_legacy_receipts(database: DBHandler, kind: str) -> None:
    """Replay once from the first transfer with changed date provenance or unpriced exit reward."""
    database.invalidate_outdated_cost_basis()
    if kind == 'exit':
        _run_eth2_exit(database, deposit_amount='32', exit_amount='33', exit_price=None)
        expected = FEB_15_2024
    else:
        events: list[HistoryBaseEntry] = [make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE)]
        if kind == 'deposit':
            events.extend(asset_movement(
                at=JAN_10_2024, location=LOCATION_KRAKEN, location_label='kraken',
                subtype=HistoryEventSubType.RECEIVE, asset=A_ETH, amount='1',
            ))
        elif kind == 'exchange_receipt':
            events.append(make_evm_event(
                JAN_10_2024, HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.RECEIVE,
            ))
        else:
            if kind == 'matched_bridge':
                events.append(make_evm_event(
                    JAN_10_2024, HistoryEventType.DEPOSIT,
                    event_subtype=HistoryEventSubType.BRIDGE,
                ))
            events.append(make_evm_event(
                FEB_15_2024, HistoryEventType.WITHDRAWAL, event_subtype=HistoryEventSubType.BRIDGE,
                location=LOCATION_ARBITRUM_ONE,
            ))
        prices = {
            (A_ETH, JAN_01_2024): '900',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '1200',
        }
        ids = _run_usd_cost_basis(database, events, prices)
        if kind == 'matched_bridge':
            events[1].identifier, events[2].identifier = ids[1:]
            update_bridge_matched_event(DBHistoryEvents(database), events[1], events[2])
            run_cost_basis(database, price_map=prices)
        expected = FEB_15_2024 if kind == 'bridge' else JAN_10_2024

    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.LOT_DATES_MIGRATION_TS.value,),
        )
    database.invalidate_outdated_cost_basis()
    with database.user_write() as cursor:
        assert database.get_static_cache(
            cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
        ) == str(expected * 1000)
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    database.invalidate_outdated_cost_basis()
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS) is None


def test_holding_period_capital_component(database: DBHandler, tmp_path: Path) -> None:
    """Only the disposal component of a fee contributes, even when the fee is expensed."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.FEE,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.PAYMENT,
        count_cost_basis_pnl=False, count_entire_amount_spend=True,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    _, fee, payment, unpriced = _run_usd_cost_basis(
        database,
        [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, amount='3'),
            make_evm_event(
                JAN_10_2024, HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE,
                amount='1',
            ),
            make_evm_event(
                FEB_15_2024, HistoryEventType.SPEND, event_subtype=HistoryEventSubType.PAYMENT,
                amount='1',
            ),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='1'),
        ],
        {(A_ETH, JAN_01_2024): '10', (A_ETH, JAN_10_2024): '15', (A_ETH, FEB_15_2024): '20'},
        holding_period_enabled=True, taxfree_after_period=-1,
    )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['income_taxable_pnl'] == '30'
    assert summary['totals']['num_unpriced_events'] == 1
    term, = summary['breakdowns']['by_holding_period']
    assert (term['key'], term['proceeds'], term['basis_removed'], term['total_pnl']) == (
        'short_term', '15', '10', '5',
    )
    parsed = _export_and_parse(database, tmp_path, {PnlExportFile.PNL_EVENTS})
    rows = {int(row['event_id']): row for row in parsed[PnlExportFile.PNL_EVENTS][1]}
    assert rows[fee]['total_pnl_usd'] == '-10'
    assert rows[fee]['short_term_gain_usd'] == '5'
    assert rows[payment]['short_term_gain_usd'] == rows[unpriced]['short_term_gain_usd'] == ''
    detail = query_events_cost_basis(database, [fee, payment, unpriced])['entries']
    assert detail[str(fee)][0]['lots'][0]['holding_period'] == 'short_term'
    for event_id in (payment, unpriced):
        assert 'holding_period' not in detail[str(event_id)][0]['lots'][0]


@pytest.mark.parametrize('wallet_based', [False, True])
def test_wallet_based_cost_tracking_export(
        database: DBHandler,
        tmp_path: Path,
        wallet_based: bool,
) -> None:
    _run_usd_cost_basis(
        database=database,
        events=[make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE)],
        price_map={(A_ETH, JAN_10_2024): 100},
        wallet_based_cost_tracking=wallet_based,
    )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['settings']['wallet_based_cost_tracking'] is wallet_based
    kind = PnlExportFile.RULES_AND_SETTINGS
    _, rows = _export_and_parse(database, tmp_path, [kind])[kind]
    assert len(rows) == summary['export_counts'][kind.value]
    settings = {row['key']: row['value'] for row in rows if row['section'] == 'setting'}
    assert settings['wallet_based_cost_tracking'] == str(wallet_based).lower()


def _assert_subset(row: Mapping[str, str], expected: Mapping[str, str]) -> None:
    assert {k: row[k] for k in expected} == dict(expected)


def _assert_no_formulas(rows: list[dict[str, str]]) -> None:
    for row in rows:
        for col, val in row.items():
            assert not val.lstrip(' \t\r\n').startswith('='), (
                f'Found spreadsheet formula in column {col}: {val!r}'
            )


def _setup_eth2_validator(
        database: DBHandler,
        validator_index: int = 42,
        *,
        validator_type: ValidatorType = ValidatorType.DISTRIBUTING,
        add_account: bool = True,
) -> None:
    with database.user_write() as write_cursor:
        if add_account:
            database.add_blockchain_accounts(
                write_cursor=write_cursor,
                account_data=[
                    BlockchainAccountData(address=TEST_ADDR1, chain=SupportedBlockchain.ETHEREUM),
                ],
            )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=[ValidatorDetails(
                validator_index=validator_index,
                public_key=Eth2PubKey(f'0x{validator_index:096x}'),
                validator_type=validator_type,
                ownership_proportion=FVal(1),
                withdrawal_address=TEST_ADDR1,
                activation_timestamp=Timestamp(JAN_10_2024 - 10_000),
            )],
        )


def _run_eth2_exit(
        database: DBHandler,
        *,
        deposit_amount: str,
        exit_amount: str,
        exit_price: str | None,
        taxable_after_withdrawal: bool = True,
        validator_index: int = 42,
        **settings: Any,
) -> list[int]:
    _setup_eth2_validator(database, validator_index=validator_index)
    events: list[Any] = []
    if FVal(deposit_amount) > ZERO:
        events.extend((
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, amount=deposit_amount),  # noqa: E501
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=validator_index,
                sequence_index=0,
                timestamp=TimestampMS(JAN_10_2024 * 1000),
                amount=FVal(deposit_amount),
                depositor=TEST_ADDR1,
            ),
        ))
    events.append(EthWithdrawalEvent(
        validator_index=validator_index,
        timestamp=TimestampMS(FEB_15_2024 * 1000),
        amount=FVal(exit_amount),
        withdrawal_address=TEST_ADDR1,
        is_exit=True,
    ))
    return _run_usd_cost_basis(
        database=database,
        events=events,
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): exit_price,
        },
        eth_staking_taxable_after_withdrawal_enabled=taxable_after_withdrawal,
        **settings,
    )


def _assert_lot_totals_reconcile(
        pnl_row: Mapping[str, str],
        lot_rows: list[dict[str, str]],
        *,
        total_pnl_tol: FVal = ZERO,
) -> None:
    assert sum(FVal(r['amount_disposed']) for r in lot_rows) == FVal(pnl_row['amount'])
    assert sum(FVal(r['proceeds_usd']) for r in lot_rows) == FVal(pnl_row['proceeds_usd'])
    assert sum(FVal(r['cost_basis_usd']) for r in lot_rows) == FVal(pnl_row['cost_basis_usd'])
    assert sum(FVal(r['expense_usd']) for r in lot_rows) == FVal(pnl_row['expense_usd'])
    assert sum(FVal(r['taxable_pnl_usd']) for r in lot_rows) == FVal(pnl_row['taxable_pnl_usd'])
    assert sum(FVal(r['taxfree_pnl_usd']) for r in lot_rows) == FVal(pnl_row['taxfree_pnl_usd'])
    if total_pnl_tol == ZERO:
        assert sum(FVal(r['total_pnl_usd']) for r in lot_rows) == FVal(pnl_row['total_pnl_usd'])
    else:
        assert abs(
            sum(FVal(r['total_pnl_usd']) for r in lot_rows) - FVal(pnl_row['total_pnl_usd']),
        ) <= total_pnl_tol
    for r in lot_rows:
        if total_pnl_tol == ZERO:
            assert (
                FVal(r['proceeds_usd']) - FVal(r['cost_basis_usd']) - FVal(r['expense_usd']) ==
                FVal(r['total_pnl_usd'])
            )
        assert FVal(r['taxable_pnl_usd']) + FVal(r['taxfree_pnl_usd']) == FVal(r['total_pnl_usd'])


def test_export_all_five_csvs_columns_values_and_enrichment(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Verify exact headers, enriched metadata, explorer URLs, formula-free numbers, and
    row-count parity across all 5 exported CSV files."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database,
        HistoryEventType.STAKING,
        HistoryEventSubType.REWARD,
        taxable=True,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.AIRDROP,
        taxable=True,
        count_cost_basis_pnl=False,
    )

    with database.user_write() as write_cursor:
        DBAddressbook(database).add_or_update_addressbook_entries(
            write_cursor=write_cursor,
            entries=[
                AddressbookEntry(
                    address=TEST_ADDR1,
                    name='Ledger',
                    blockchain=SupportedBlockchain.ETHEREUM,
                ),
                AddressbookEntry(
                    address=TEST_ADDR2,
                    name='Multichain Safe',
                    blockchain=None,
                ),
            ],
        )

    tx_buy = make_evm_tx_hash()
    tx_sell = make_evm_tx_hash()
    tx_fee = make_evm_tx_hash()
    tx_stake = make_evm_tx_hash()
    tx_airdrop = make_evm_tx_hash()

    buy_id, sell_id, fee_id, stake_id, airdrop_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='2', tx_ref=tx_buy, notes='Initial purchase'),  # noqa: E501
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1.5', counterparty='uniswap-v3', tx_ref=tx_sell, notes='Swap on Uniswap'),  # noqa: E501
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='0.1', event_subtype=HistoryEventSubType.FEE, tx_ref=tx_fee, notes='Gas fee'),  # noqa: E501
            make_evm_event(Timestamp(MAR_20_2024 + 60), HistoryEventType.STAKING, amount='0.25', event_subtype=HistoryEventSubType.REWARD, location_label=TEST_ADDR2, tx_ref=tx_stake, notes='Validator reward'),  # noqa: E501
            make_evm_event(JUN_01_2024, HistoryEventType.RECEIVE, amount='0.01', event_subtype=HistoryEventSubType.AIRDROP, asset=A_BTC, tx_ref=tx_airdrop, notes='Unpriced airdrop'),  # noqa: E501
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2500',
            (A_ETH, MAR_20_2024): '3000',
            (A_ETH, Timestamp(MAR_20_2024 + 60)): '3200',
            (A_BTC, JUN_01_2024): None,
        },
        frontend_settings=json.dumps({
            'explorers': {
                SupportedBlockchain.ETHEREUM.serialize(): {
                    'transaction': 'https://custom.etherscan.example/tx/',
                },
            },
        }),
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    result = export_pnl_report(
        database=database,
        filter_query=filter_query,
        files=set(PnlExportFile),
        directory_path=tmp_path,
    )
    assert result.download_path is None
    assert [p.name for p in result.paths] == [
        'pnl_events.csv',
        'lot_disposals.csv',
        'summary.csv',
        'rules_and_settings.csv',
        'acquisitions_and_transfers.csv',
    ]

    paths_by_name = {p.stem: p for p in result.paths}
    parsed = {
        fk: _parse_csv(paths_by_name[fk.value].read_text(encoding='utf-8'))
        for fk in PnlExportFile
    }
    for _, rows in parsed.values():
        _assert_no_formulas(rows)

    # 1. pnl_events.csv
    pnl_headers, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    assert pnl_headers == [
        'event_id', 'group_id', 'timestamp_utc', 'date', 'category', 'event_type',
        'event_subtype', 'counterparty', 'location', 'location_path', 'account_label',
        'protocol', 'asset_symbol', 'asset_id', 'direction', 'amount', 'unit_price_usd',
        'proceeds_usd', 'basis_consumed_usd', 'cost_basis_usd', 'expense_usd',
        'taxable_pnl_usd', 'taxfree_pnl_usd', 'total_pnl_usd', 'tax_status', 'lots_count',
        'basis_source', 'rule_applied', 'data_issues', 'tx_hash', 'explorer_url', 'notes',
        'basis_status', 'unpriced_basis_amount', 'unpriced_basis_event_ids',
    ]
    assert len(pnl_rows) == summary['export_counts']['pnl_events'] == 4
    by_id = {row['event_id']: row for row in pnl_rows}

    _assert_subset(by_id[str(sell_id)], {
        'category': 'disposal',
        'timestamp_utc': '2024-02-15T00:00:00.000Z',
        'date': '2024-02-15',
        'location': 'ethereum',
        'location_path': 'Blockchains > EVM Chains > Ethereum Mainnet',
        'account_label': f'{TEST_ADDR1} [Ledger]',
        'asset_symbol': 'ETH',
        'amount': '1.5',
        'unit_price_usd': '2500',
        'proceeds_usd': '3750',
        'cost_basis_usd': '1500',
        'expense_usd': '0',
        'taxable_pnl_usd': '2250',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '2250',
        'tax_status': 'taxable',
        'lots_count': '1',
        'basis_source': '',
        'data_issues': '',
        'tx_hash': str(tx_sell),
        'explorer_url': f'https://custom.etherscan.example/tx/{tx_sell}',
        'notes': 'Swap on Uniswap',
    })
    _assert_subset(by_id[str(fee_id)], {
        'category': 'fee',
        'proceeds_usd': '300',
        'cost_basis_usd': '100',
        'expense_usd': '300',
        'taxable_pnl_usd': '-100',
        'total_pnl_usd': '-100',
    })
    _assert_subset(by_id[str(stake_id)], {
        'category': 'staking_reward',
        'direction': 'receive',
        'account_label': f'{TEST_ADDR2} [Multichain Safe]',  # ecosystem-key fallback
        'unit_price_usd': '3200',
        'proceeds_usd': '800',
        'cost_basis_usd': '0',
        'expense_usd': '0',
        'taxable_pnl_usd': '800',
        'basis_source': 'price_oracle',
        'lots_count': '0',
    })
    _assert_subset(by_id[str(airdrop_id)], {
        'category': 'income',
        'tax_status': 'unpriced',
        'unit_price_usd': '',
        'proceeds_usd': '',
        'expense_usd': '',
        'taxable_pnl_usd': '',
        'taxfree_pnl_usd': '',
        'total_pnl_usd': '',
        'data_issues': 'missing_price',
    })

    # 2. lot_disposals.csv
    lot_headers, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    assert lot_headers == [
        'disposal_event_id', 'group_id', 'disposal_timestamp_utc', 'disposal_date',
        'category', 'location', 'account_label', 'protocol', 'asset_symbol', 'asset_id',
        'amount_disposed', 'acquired_event_id', 'acquired_timestamp_utc', 'acquired_date',
        'acquired_location', 'acquired_account_label', 'acquired_basis_source',
        'holding_days',
        'basis_per_unit_usd', 'cost_basis_usd', 'proceeds_usd', 'expense_usd',
        'taxable_pnl_usd', 'taxfree_pnl_usd', 'total_pnl_usd',
        'tax_status', 'method', 'basis_status',
    ]
    assert len(lot_rows) == summary['export_counts']['lot_disposals'] == 2
    lot_by_disp = {row['disposal_event_id']: row for row in lot_rows}
    _assert_subset(lot_by_disp[str(sell_id)], {
        'category': 'disposal',
        'acquired_event_id': str(buy_id),
        'acquired_date': '2024-01-10',
        'acquired_location': 'ethereum',
        'acquired_account_label': f'{TEST_ADDR1} [Ledger]',
        'acquired_basis_source': 'price_oracle',
        'holding_days': '36',
        'basis_per_unit_usd': '1000',
        'cost_basis_usd': '1500',
        'proceeds_usd': '3750',
        'expense_usd': '0',
        'taxable_pnl_usd': '2250',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '2250',
        'tax_status': 'taxable',
        'method': 'fifo',
    })
    _assert_subset(lot_by_disp[str(fee_id)], {
        'category': 'fee',
        'acquired_basis_source': 'price_oracle',
        'cost_basis_usd': '100',
        'proceeds_usd': '300',
        'expense_usd': '300',
        'taxable_pnl_usd': '-100',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '-100',
        'tax_status': 'taxable',
    })

    # 3. summary.csv
    sum_headers, sum_rows = parsed[PnlExportFile.SUMMARY]
    assert sum_headers == [
        'section', 'key', 'label', 'events', 'unpriced_events', 'proceeds_usd',
        'basis_consumed_usd', 'taxable_pnl_usd', 'taxfree_pnl_usd', 'total_pnl_usd',
    ]
    assert len(sum_rows) == summary['export_counts']['summary']
    assert not any(row['section'] == 'by_tax_schedule' for row in sum_rows)
    by_section_key = {(row['section'], row['key']): row for row in sum_rows}
    assert by_section_key['by_asset', A_ETH.identifier]['label'] == 'ETH'
    accounts = {
        tuple(json.loads(row['key'])): row for row in sum_rows if row['section'] == 'by_account'
    }
    assert accounts['ethereum', TEST_ADDR1]['label'].endswith(f' > {TEST_ADDR1}')
    assert accounts['ethereum', TEST_ADDR2]['taxable_pnl_usd'] == '800'
    assert by_section_key['by_location', 'ethereum']['label'] == 'Blockchains > EVM Chains > Ethereum Mainnet'  # noqa: E501
    assert by_section_key['by_category', 'staking_reward']['label'] == 'Staking Reward'
    grand = [row for row in sum_rows if row['section'] == 'grand_total']
    assert len(grand) == 1
    _assert_subset(grand[0], {
        'key': 'total',
        'label': 'Grand Total',
        'total_pnl_usd': summary['totals']['total_pnl'],
        'taxable_pnl_usd': summary['totals']['taxable_pnl'],
        'proceeds_usd': summary['totals']['proceeds'],
        'basis_consumed_usd': summary['totals']['basis_removed'],
    })

    # 4. rules_and_settings.csv
    rs_headers, rs_rows = parsed[PnlExportFile.RULES_AND_SETTINGS]
    assert rs_headers == [
        'section', 'key', 'value', 'scope', 'matched_events', 'pnl_impact_usd', 'notes',
    ]
    metadata_map = {r['key']: r['value'] for r in rs_rows if r['section'] == 'metadata'}
    assert set(metadata_map) == {
        'period_start_utc', 'period_end_utc', 'filter_scope', 'exported_at_utc',
        'rotki_version', 'profit_currency',
    }
    assert metadata_map['filter_scope'] == 'all_events'
    assert {r['key'] for r in rs_rows if r['section'] == 'setting'} == set(COST_BASIS_SETTINGS)
    assert {r['key'] for r in rs_rows if r['section'] == 'data_health'} == {
        'stale', 'unpriced_events', 'open_data_issues', 'unruled_events',
    }
    rule_rows = [row for row in rs_rows if row['section'] == 'rule']
    assert len(rule_rows) == len(summary['applied_rules'])
    assert len(rs_rows) == summary['export_counts']['rules_and_settings']
    assert all(row['scope'] in {'type', 'protocol', 'event_override'} for row in rule_rows)

    # 5. acquisitions_and_transfers.csv
    acq_headers, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    assert acq_headers == [
        'event_id', 'group_id', 'timestamp_utc', 'date', 'movement_type', 'event_type',
        'event_subtype', 'counterparty', 'location', 'location_path', 'account_label', 'protocol',
        'asset_symbol', 'asset_id', 'direction', 'amount', 'basis_per_unit_usd',
        'total_basis_usd', 'basis_source', 'lot_ids', 'rule_applied',
        'data_issues', 'tx_hash', 'explorer_url', 'notes',
    ]
    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers'] == 1
    _assert_subset(acq_rows[0], {
        'event_id': str(buy_id),
        'movement_type': 'acquisition',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '2000',
        'basis_source': 'price_oracle',
        'lot_ids': str(buy_id),
        'rule_applied': 'none',  # no receive/none rule configured -> matches unruled_events=1
        'data_issues': '',
    })
    health_map = {r['key']: r['value'] for r in rs_rows if r['section'] == 'data_health'}
    assert health_map['unruled_events'] == '1'


@pytest.mark.parametrize(('method', 'expected_lot_order', 'expected_cost_basis', 'expected_pnl'), [
    (CostBasisMethod.FIFO, [0, 1], ['1000', '1500'], ['3000', '500']),
    (CostBasisMethod.LIFO, [2, 1], ['2000', '1500'], ['2000', '500']),
    (CostBasisMethod.HIFO, [1, 2], ['3000', '1000'], ['1000', '1000']),
])
def test_multi_lot_split_fifo_lifo_hifo_reconciles(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
        expected_lot_order: list[int],
        expected_cost_basis: list[str],
        expected_pnl: list[str],
) -> None:
    """Multi-lot disposal under FIFO, LIFO, and HIFO emits exact lot rows reconciling with pnl_events."""  # noqa: E501
    add_accounting_rule(database, HistoryEventType.SPEND)
    t1, t2, t3, t_sell = (
        JAN_10_2024,
        Timestamp(JAN_10_2024 + 10 * DAY),
        Timestamp(JAN_10_2024 + 20 * DAY),
        Timestamp(JAN_10_2024 + 30 * DAY),
    )
    ids = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(t1, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(t2, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(t3, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(t_sell, HistoryEventType.SPEND, amount='1.5'),
        ],
        price_map={
            (A_ETH, t1): '1000',
            (A_ETH, t2): '3000',
            (A_ETH, t3): '2000',
            (A_ETH, t_sell): '4000',
        },
        method=method,
    )

    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    assert len(pnl_rows) == 1
    assert len(lot_rows) == 2
    assert [row['acquired_event_id'] for row in lot_rows] == [
        str(ids[idx]) for idx in expected_lot_order
    ]
    assert [row['cost_basis_usd'] for row in lot_rows] == expected_cost_basis
    assert [row['total_pnl_usd'] for row in lot_rows] == expected_pnl
    assert all(row['method'] == method.serialize() for row in lot_rows)

    _assert_lot_totals_reconcile(pnl_rows[0], lot_rows)


def _scaled_lot_events(
        database: DBHandler,
        source: Asset,
        destination: Asset,
        received: str,
) -> list[EvmEvent]:
    """Add three equal scaled lots to an existing holding of ten destination units."""
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    return [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '10', asset=destination),
        *(make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, asset=source) for _ in range(3)),
        make_evm_event(
            FEB_15_2024, HistoryEventType.DEPOSIT, '3', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=source, tx_ref=(tx_ref := make_evm_tx_hash()),
        ), make_evm_event(
            FEB_15_2024, HistoryEventType.RECEIVE, received, HistoryEventSubType.RECEIVE_WRAPPED,
            asset=destination, tx_ref=tx_ref, sequence_index=1,
        ),
    ]


@pytest.mark.parametrize(('amount', 'missing'), [('11', []), ('11.000001', ['0.000001'])])
@pytest.mark.parametrize('holding_period_enabled', [False, True])
def test_export_scaled_lot_remainder(
        database: DBHandler,
        tmp_path: Path,
        amount: str,
        missing: list[str],
        holding_period_enabled: bool,
) -> None:
    """Adding three one-third lots to ten units must preserve their exact coverage."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    ids = _run_usd_cost_basis(
        database=database,
        events=[
            *_scaled_lot_events(database, A_ETH, A_USDC, '1'),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount, asset=A_USDC),
        ],
        price_map={
            (A_USDC, JAN_01_2024): '1',
            (A_ETH, JAN_10_2024): '1',
            (A_USDC, MAR_20_2024): '2',
        },
        taxfree_after_period=-1 if holding_period_enabled else DAY,
        holding_period_enabled=holding_period_enabled,
    )
    query = HistoryEventFilterQuery.make(identifiers=[ids[-1]])
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        filter_query=query,
    )
    lots = parsed[PnlExportFile.LOT_DISPOSALS][1]
    assert [
        row['amount_disposed'] for row in lots if row['acquired_event_id'] == 'missing_lot'
    ] == missing
    assert len(lots) == 4 + len(missing)
    assert query_pnl_report_summary(database, query)['export_counts']['lot_disposals'] == len(lots)
    pnl = parsed[PnlExportFile.PNL_EVENTS][1][0]
    for field in ('proceeds_usd', 'cost_basis_usd', 'taxable_pnl_usd', 'taxfree_pnl_usd'):
        assert sum(FVal(lot[field]) for lot in lots) == FVal(pnl[field])
    if not holding_period_enabled:
        if not missing:
            assert pnl['tax_status'] == 'tax_free'
        return

    terms = query_pnl_report_summary(database, query)['breakdowns']['by_holding_period']
    assert [term['key'] for term in terms] == (
        ['short_term', 'unclassified'] if missing else ['short_term']
    )
    assert [lot['holding_period'] for lot in lots] == ['short_term'] * 4 + [
        'unclassified' for _ in missing
    ]
    assert pnl['unclassified_gain_usd'] == ('0.000002' if missing else '')


def test_missing_lot_remainder_reconciles_with_pnl_events(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """When spend exceeds available lots, emit explicit missing_lot row so sums match 100%."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy_id, sell_id, naked_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='2.5'),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='0.5'),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_ETH, MAR_20_2024): '3000',
        },
    )

    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    sell_lots = [r for r in lot_rows if r['disposal_event_id'] == str(sell_id)]
    assert len(sell_lots) == 2
    _assert_subset(sell_lots[0], {
        'acquired_event_id': str(buy_id),
        'amount_disposed': '1',
        'tax_status': 'taxable',
        'cost_basis_usd': '1000',
        'proceeds_usd': '2000',
        'total_pnl_usd': '1000',
    })
    _assert_subset(sell_lots[1], {
        'acquired_event_id': 'missing_lot',
        'acquired_timestamp_utc': '',
        'acquired_date': '',
        'acquired_location': '',
        'acquired_account_label': '',
        'acquired_basis_source': '',
        'holding_days': '',
        'tax_status': 'missing_basis',
        'basis_per_unit_usd': '0',
        'cost_basis_usd': '0',
        'amount_disposed': '1.5',
        'proceeds_usd': '3000',
        'expense_usd': '0',
        'taxable_pnl_usd': '3000',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '3000',
    })

    naked_lots = [r for r in lot_rows if r['disposal_event_id'] == str(naked_id)]
    assert len(naked_lots) == 1
    _assert_subset(naked_lots[0], {
        'acquired_event_id': 'missing_lot',
        'proceeds_usd': '1500',
        'total_pnl_usd': '1500',
    })
    assert all(r['data_issues'] == 'missing_cost_basis' for r in pnl_rows)

    assert sum(FVal(r['proceeds_usd']) for r in lot_rows) == sum(FVal(r['proceeds_usd']) for r in pnl_rows)  # noqa: E501
    assert sum(FVal(r['cost_basis_usd']) for r in lot_rows) == sum(FVal(r['cost_basis_usd']) for r in pnl_rows)  # noqa: E501
    assert sum(FVal(r['total_pnl_usd']) for r in lot_rows) == sum(FVal(r['total_pnl_usd']) for r in pnl_rows)  # noqa: E501


def test_canada_superficial_loss_export(database: DBHandler, tmp_path: Path) -> None:
    """Reconcile a loss on two lots, a replacement across the report boundary and its sale."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    repurchase = Timestamp(JAN_10_2024 + DAY)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 90 * DAY), HistoryEventType.RECEIVE, '4'),
            make_evm_event(Timestamp(JAN_10_2024 - 80 * DAY), HistoryEventType.RECEIVE, '6'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, '10'),
            make_evm_event(repurchase, HistoryEventType.RECEIVE, '5'),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, '5'),
        ],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 90 * DAY)): 7,
            (A_ETH, Timestamp(JAN_10_2024 - 80 * DAY)): 12,
            (A_ETH, JAN_10_2024): 6,
            (A_ETH, repurchase): 8,
            (A_ETH, MAR_20_2024): 15,
        },
        method=CostBasisMethod.CANADA,
        wallet_based_cost_tracking=True,
        taxfree_after_period=DAY,
    )
    sale = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=JAN_10_2024)
    summary = query_pnl_report_summary(database, sale)
    assert summary['method'] == 'canada'
    assert summary['settings']['wallet_based_cost_tracking'] is False
    assert summary['settings']['taxfree_after_period'] is None
    assert summary['totals']['taxable_pnl'] == '-20'
    assert summary['totals']['basis_removed'] == '100'
    assert summary['totals']['superficial_loss'] == '20'
    assert summary['breakdowns']['by_asset'][0]['superficial_loss'] == '20'
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile))
    _, pnl = parsed[PnlExportFile.PNL_EVENTS]
    _, lots = parsed[PnlExportFile.LOT_DISPOSALS]
    _, purchases = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    _, breakdowns = parsed[PnlExportFile.SUMMARY]
    assert all(r['method'] == 'canada' for r in lots)
    _assert_subset(pnl[0], {
        'proceeds_usd': '60',
        'cost_basis_usd': '100',
        'superficial_loss_usd': '20',
        'taxable_pnl_usd': '-20',
    })
    assert [
        (r['superficial_loss_usd'], r['taxable_pnl_usd'], r['holding_days']) for r in lots
    ] == [
        ('8', '-8', ''), ('12', '-12', ''), ('0', '15', ''),
    ]
    _assert_subset(purchases[-1], {'basis_per_unit_usd': '12', 'total_basis_usd': '60'})
    _assert_subset(pnl[1], {'cost_basis_usd': '60', 'taxable_pnl_usd': '15'})
    assert [r['superficial_loss_usd'] for r in breakdowns if r['section'] == 'by_month'] == [
        '20', '0',
    ]
    _assert_subset(breakdowns[-1], {'superficial_loss_usd': '20', 'total_pnl_usd': '-5'})
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['taxable_pnl'] == '-5'
    assert summary['totals']['superficial_loss'] == '20'  # Never count the replacement twice.


def _canada_transfer_with_fee(
        database: DBHandler,
        staked: bool,
        sold: str,
        sale_at: int = 50,
) -> int:
    """Match a 1 ETH withdrawal to a 0.99 ETH receipt at time 60."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    withdrawal, = asset_movement(
        at=40, location=LOCATION_KRAKEN, location_label='kraken',
        subtype=HistoryEventSubType.SPEND, asset=A_ETH, amount='1',
    )
    arrival = evm_event(at=60, amount='0.99', event_type=HistoryEventType.RECEIVE)
    events = DBHistoryEvents(database)
    with database.user_write() as cursor:
        initial = events.add_history_event(cursor, evm_event(10, '32', HistoryEventType.RECEIVE))
        assert initial is not None
        events.add_history_event(cursor, (
            evm_event(
                20, '32', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                counterparty=CPT_AAVE_V2,
            ) if staked else evm_event(20, '32', HistoryEventType.SPEND)
        ))
        events.add_history_event(cursor, history_event(
            at=30, location=LOCATION_KRAKEN, location_label='kraken',
            event_type=HistoryEventType.RECEIVE, amount='1',
        ))
        withdrawal.identifier = events.add_history_event(cursor, withdrawal)
        events.add_history_event(cursor, evm_event(sale_at, sold, HistoryEventType.SPEND))
        arrival.identifier = events.add_history_event(cursor, arrival)
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None,
        matched_event=arrival, is_deposit=False,
    )
    return initial


@pytest.mark.parametrize(('sale_at', 'sold', 'remaining'), [
    (50, '0.99', '32'), (50, '0.90', '32.09'), (65, '0.99', '32'),
])
def test_canada_transfer_fee_preserves_pool_cost(
        database: DBHandler,
        tmp_path: Path,
        sale_at: int,
        sold: str,
        remaining: str,
) -> None:
    """Capitalizing a transfer fee changes quantity, not the cost of the surviving pool."""
    _canada_transfer_with_fee(database, staked=True, sold=sold, sale_at=sale_at)
    prices = {(A_ETH, ts(at)): 1000 for at in (10, 20, 30, 70)}
    prices[A_ETH, ts(sale_at)] = prices[A_ETH, ts(80)] = 1200
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(
            database, price_map=prices, method=CostBasisMethod.CANADA,
            main_currency=Asset('CAD').resolve_to_fiat_asset(),
        )
        run_cost_basis(database, [
            evm_event(
                70, '32', HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
                counterparty=CPT_AAVE_V2,
            ),
            evm_event(80, remaining, HistoryEventType.SPEND),
        ], price_map=prices)
    for rebuild in (False, True):
        if rebuild:
            with database.user_write() as cursor:
                database.wipe_cost_basis(cursor)
            run_cost_basis(database, price_map=prices)
        _, (first, last) = _export_and_parse(
            database, tmp_path, [PnlExportFile.PNL_EVENTS],
        )[PnlExportFile.PNL_EVENTS]
        assert (FVal(first['cost_basis_cad']) + FVal(last['cost_basis_cad'])).is_close(
            33000, max_diff='1e-70',
        )
        if sale_at == 50 and sold == '0.99':
            assert first['cost_basis_cad'] == '990'
            assert last['cost_basis_cad'] == '32010'
        assert query_realized_pnl(database, HistoryEventFilterQuery.make(), None)[
            'report_readiness'
        ]['ready']


@pytest.mark.parametrize(('staked', 'sold'), [(True, '0.99'), (True, '0.90'), (False, '0.99')])
def test_canada_transfer_fee_preserves_pool_prices(
        database: DBHandler,
        tmp_path: Path,
        staked: bool,
        sold: str,
) -> None:
    """A transfer fee can empty the wallet while other custodians still hold the asset."""
    missing = _canada_transfer_with_fee(database, staked=staked, sold=sold)
    prices = {(A_ETH, ts(at)): 10 for at in (20, 30, 50, 70, 80)}
    _, sale = _run_usd_cost_basis(database, [
        evm_event(70, '1', HistoryEventType.RECEIVE),
        evm_event(80, '1', HistoryEventType.SPEND),
    ], prices, CostBasisMethod.CANADA)
    query = HistoryEventFilterQuery.make(from_ts=ts(80))
    for corrected in (False, True):
        if corrected:
            prices[A_ETH, ts(10)] = 10
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(ts(10) * 1000), include_balances=False)
            run_cost_basis(database, price_map=prices)
        provisional = staked and not corrected
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == int(provisional)
        assert dependencies.impact(missing) == ({
            'direct': False, 'affected_event_ids': [sale], 'affected_events_count': 1,
        } if provisional else None)
        files = _export_and_parse(
            database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
            filter_query=query,
        )
        _, (disposal,) = files[PnlExportFile.PNL_EVENTS]
        _, lots = files[PnlExportFile.LOT_DISPOSALS]
        assert {row['basis_status'] for row in [disposal, *lots]} == {
            'provisional_pool' if provisional else '',
        }
        if sold == '0.99':
            # The sale consumes 0.99/33 of the initial cost. The fee keeps its share.
            cost = FVal(10 if provisional else 330)
            expected = (cost * FVal('32.01') / 33 + 10) / 33 if staked else FVal(10)
            assert FVal(disposal['cost_basis_usd']).is_close(
                expected, max_diff='1e-70',
            )


def _canada_unpriced_join(database: DBHandler) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )


def _canada_curve_join(timestamp: Timestamp) -> list[EvmEvent]:
    tx = make_evm_tx_hash()
    return [
        make_evm_event(
            timestamp, kind, units, subtype, asset=asset, tx_ref=tx,
            counterparty=CPT_CURVE, sequence_index=i,
        ) for i, (kind, subtype, asset, units) in enumerate((
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_DAI, '7'),
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_USDC, '5'),
            (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_CRV_3CRV, '1'),
        ))
    ]


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('lag', 'rate'), [(14, 6), (35, 6), (35, 15)])
def test_canada_prior_pool_price(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        lag: int,
        rate: int,
) -> None:
    """A missing earlier receipt can affect both cost and the quantity reacquired."""
    _canada_unpriced_join(database)
    sale_ts = Timestamp(FEB_15_2024 + 17 * 3600)
    joined = Timestamp(sale_ts - lag * DAY)
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
        (A_DAI, joined): 1, (A_CRV_3CRV, sale_ts): rate,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, priced, missing, _ = run_cost_basis(
            database, [
                make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
                make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '7', asset=A_DAI),
                make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5', asset=A_USDC),
                *_canada_curve_join(joined),
            ], prices, method=CostBasisMethod.CANADA,
            main_currency=Asset('CAD').resolve_to_fiat_asset(),
        )
        sale, = run_cost_basis(database, [
            make_evm_event(sale_ts, HistoryEventType.SPEND, asset=A_CRV_3CRV),
        ], prices)
    query = HistoryEventFilterQuery.make(from_ts=sale_ts, to_ts=sale_ts, assets=(A_CRV_3CRV,))
    for step in ('append', 'rebuild', 'correct'):
        if step != 'append':
            with database.user_write() as cursor:
                if step == 'correct':
                    prices[A_USDC, joined] = 1
                    mark_stale_from_ts(cursor, TimestampMS(joined * 1000), include_balances=False)
                else:
                    database.wipe_cost_basis(cursor)
            run_cost_basis(database, price_map=prices)
        provisional = step != 'correct'
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == int(provisional)
        assert dependencies.impact(missing) == ({
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
        } if provisional else None)
        assert dependencies.impact(priced) is None
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['ready'] is not provisional
        deferred = 5 if not provisional and lag == 14 else 0
        cost = 10 if provisional else 11
        assert report['total_realized_pnl'] == str(rate - cost + deferred)
        files = _export_and_parse(
            database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
            filter_query=query,
        )
        _, (disposal,) = files[PnlExportFile.PNL_EVENTS]
        _, lots = files[PnlExportFile.LOT_DISPOSALS]
        assert disposal['superficial_loss_cad'] == str(deferred)
        assert {row['basis_status'] for row in [disposal, *lots]} == {
            'provisional_pool' if provisional else '',
        }


@pytest.mark.parametrize('count', [128, 256, 512])
def test_canada_shared_pool_prices(database: DBHandler, count: int) -> None:
    """Same-window losses share unresolved quotes in storage and the reverse price graph."""
    _canada_unpriced_join(database)
    at = Timestamp(FEB_15_2024 + 17 * 3600)
    later = Timestamp(at + 3 * DAY)
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
        (A_CRV_3CRV, at): 6, (A_DAI, later): 1,
    }
    ids = run_cost_basis(database, [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(count), asset=A_CRV_3CRV),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(7 * count), asset=A_DAI),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(5 * count), asset=A_USDC),
        *(make_evm_event(at, HistoryEventType.SPEND, asset=A_CRV_3CRV) for _ in range(count)),
        *(event for _ in range(count) for event in _canada_curve_join(later)),
    ], prices, method=CostBasisMethod.CANADA, main_currency=Asset('CAD').resolve_to_fiat_asset())
    sales, priced, missing = ids[3:3 + count], ids[3 + count::3], ids[4 + count::3]
    query = HistoryEventFilterQuery.make(from_ts=at, to_ts=at, assets=(A_CRV_3CRV,))
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, query, price_dependencies=dependencies,
    )) == count
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT sum(coalesce(json_array_length(lots_consumed_json, "
            "'$[0].pending_pool_prices'), 0)) FROM event_cost_basis",
        ).fetchone()[0] == 0
        assert {
            eid: json.loads(payload)['pool_receipts'] for eid, payload in cursor.execute(
                'SELECT event_identifier, payload_json FROM data_issues '
                "WHERE kind='missing_price'",
            )
        } == {quote: {A_CRV_3CRV.identifier: 'purchase'} for quote in missing}
    assert sum(map(len, dependencies.price_consumers.values())) <= count * 2
    assert sum(map(len, dependencies.lot_consumers.values())) <= count * 6
    preview = sorted(sales)[:100]
    for quote in missing:
        assert dependencies.impact(quote) == {
            'direct': False, 'affected_events_count': count,
            'affected_event_ids': preview,
        }
    for quote in priced:
        assert dependencies.impact(quote) is None
    limited = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=[sales[-1]]),
        price_dependencies=limited,
    )) == count
    assert limited.impact(missing[-1]) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sales[-1]],
    }
    prices[A_USDC, later] = 1
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(later * 1000), include_balances=False)
    run_cost_basis(database, price_map=prices)
    assert query_pnl_report_open_issue_ids(database, query) == set()
    assert query_realized_pnl(database, query, None)['total_realized_pnl'] == '0'


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('join_first', 'rate'), [(True, 20), (False, 20), (False, 6)])
def test_canada_same_timestamp_pool_price(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        join_first: bool,
        rate: int,
) -> None:
    """A later join can change a replacement quantity but cannot reprice an earlier gain."""
    _canada_unpriced_join(database)
    at = Timestamp(FEB_15_2024 + 17 * 3600)
    legs = _canada_curve_join(at)
    for i, leg in enumerate(legs, start=int(not join_first)):
        leg.sequence_index = i
    spend = make_evm_event(
        at, HistoryEventType.SPEND, asset=A_CRV_3CRV,
        sequence_index=3 if join_first else 0, tx_ref=legs[0].tx_ref,
    )
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
        (A_CRV_3CRV, at): rate, (A_DAI, at): 1,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, sale, _, missing, _ = run_cost_basis(database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '7', asset=A_DAI),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5', asset=A_USDC),
            spend, *legs,
        ], prices, method=CostBasisMethod.CANADA)
    query = HistoryEventFilterQuery.make(from_ts=at, to_ts=at, assets=(A_CRV_3CRV,))
    for corrected in (False, True):
        if corrected:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(at * 1000), include_balances=False)
            prices[A_USDC, at] = 1
            run_cost_basis(database, price_map=prices)
        provisional = not corrected and (join_first or rate < 10)
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == int(provisional)
        assert dependencies.impact(missing) == ({
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
        } if provisional else None)
        rows = query_events_cost_basis(database, [sale])['entries']
        cost = 11 if join_first and corrected else 10
        assert rows[str(sale)][0]['basis_removed'] == str(cost)
        assert rows[str(sale)][0]['realized_pnl'] == str(
            0 if corrected and rate < 10 else rate - cost,
        )
        files = _export_and_parse(
            database, tmp_path, (PnlExportFile.LOT_DISPOSALS,), filter_query=query,
        )
        _, lots = files[PnlExportFile.LOT_DISPOSALS]
        assert {row['basis_status'] for row in lots} == {'provisional_pool' if provisional else ''}


@pytest.mark.parametrize('count', [128, 256, 512])
def test_canada_alternating_pool_prices(database: DBHandler, count: int) -> None:
    """Each unpriced join affects a different suffix of the profitable sales."""
    class CountingEdges(defaultdict[int, set[int]]):
        lookups = 0

        def get(self, key: int, default: Any = None, /) -> Any:
            self.lookups += 1
            return super().get(key, default)

    _canada_unpriced_join(database)
    at = Timestamp(FEB_15_2024 + 17 * 3600)
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
    }
    events = [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(count), asset=A_CRV_3CRV),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(7 * count), asset=A_DAI),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, str(5 * count), asset=A_USDC),
    ]
    for i in range(count):
        joined, sold = Timestamp(at + i * 2), Timestamp(at + i * 2 + 1)
        prices[A_DAI, joined], prices[A_CRV_3CRV, sold] = 1, 20
        events.extend(_canada_curve_join(joined))
        events.append(make_evm_event(sold, HistoryEventType.SPEND, asset=A_CRV_3CRV))
    ids = run_cost_basis(database, events, prices, method=CostBasisMethod.CANADA)
    missing, sales = ids[4::4], ids[6::4]
    edges = CountingEdges(set)
    dependencies = PnlPriceDependencies(lot_consumers=edges)
    with database.conn.read_snapshot_ctx() as cursor:
        issue_ids = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(from_ts=at, assets=(A_CRV_3CRV,)),
            cursor, price_dependencies=dependencies,
        )
        edges.lookups = 0
        page, total, impacts = DataIssuesManager(database).list_report_issues(
            dependencies, cursor, DataIssuesFilterQuery.make(
                issue_ids=issue_ids, kinds=[IssueKind.MISSING_PRICE], limit=10, offset=0,
            ),
        )
    assert total == len(impacts) == count
    assert [issue.event_identifier for issue in page] == missing[:10]
    for i, issue in enumerate(page):
        assert impacts[issue.id] == {
            'direct': False, 'affected_events_count': count - i,
            'affected_event_ids': sales[i:i + 100],
        }
    assert edges.lookups <= 10 * count
    assert dependencies.impact(missing[-1]) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sales[-1]],
    }


def test_canada_pool_price_previews() -> None:
    """Keep distinct counts and sorted previews when a group branches through a transfer."""
    dependencies = PnlPriceDependencies(basis_spend_ids=set(range(1, 202)))
    last = dependencies.share_price_consumers(set(range(1, 152)), None)
    earlier = dependencies.share_price_consumers({150, 152, 153}, last)
    first = dependencies.share_price_consumers({300, 301}, earlier)
    dependencies.lot_consumers[300].update((153, 200))
    dependencies.lot_consumers[301].update((200, 201))
    for event_id, group in ((501, last), (502, earlier), (503, first)):
        dependencies.price_consumers[event_id].add(group)
    for event_id, count in ((503, 155), (502, 153), (501, 151)):
        assert dependencies.impact(event_id) == {
            'direct': False, 'affected_events_count': count,
            'affected_event_ids': list(range(1, 101)),
        }


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('skipped_join', [True, False])
def test_canada_missing_pool_transfer(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        skipped_join: bool,
) -> None:
    """Follow a missing allocation through both payouts, even with no LP lot to extract."""
    _canada_unpriced_join(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    joined = Timestamp(JAN_01_2024 + DAY)
    exited = Timestamp(FEB_15_2024 + 17 * 3600)
    sold = Timestamp(exited + 35 * DAY)
    missing_at = joined if skipped_join else exited
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 24, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
        (A_DAI, joined): 1, (A_DAI, exited): 1, (A_DAI, sold): 3, (A_USDC, sold): 3,
    }
    initial = [
        make_evm_event(
            JAN_01_2024, HistoryEventType.RECEIVE, '14' if skipped_join else '7', asset=A_DAI,
        ),
        make_evm_event(
            JAN_01_2024, HistoryEventType.RECEIVE, '10' if skipped_join else '5', asset=A_USDC,
        ),
    ]
    if skipped_join:
        prices[A_USDC, exited] = 1
        initial.extend(_canada_curve_join(joined))
    else:
        initial.append(make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_CRV_3CRV))
    tx = make_evm_tx_hash()
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        ids = run_cost_basis(database, initial, prices, method=CostBasisMethod.CANADA)
        *_, usdc = run_cost_basis(database, [
            make_evm_event(
                exited, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
                asset=A_CRV_3CRV, counterparty=CPT_CURVE, tx_ref=tx,
            ),
            *(make_evm_event(
                exited, HistoryEventType.WITHDRAWAL, amount, HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, counterparty=CPT_CURVE, tx_ref=tx, sequence_index=i,
            ) for i, (asset, amount) in enumerate(((A_DAI, '7'), (A_USDC, '5')), start=1)),
        ], prices)
        sales = run_cost_basis(database, [
            make_evm_event(sold, HistoryEventType.SPEND, '7', asset=A_DAI),
            make_evm_event(sold, HistoryEventType.SPEND, '5', asset=A_USDC),
        ], prices)

    missing = ids[-2] if skipped_join else usdc
    for corrected in (False, True):
        if corrected:
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(missing_at * 1000), include_balances=False)
            prices[A_USDC, missing_at] = 1
            run_cost_basis(database, price_map=prices)
        for sale, quantity in zip(sales, (7, 5), strict=True):
            query = HistoryEventFilterQuery.make(identifiers=[sale])
            dependencies = PnlPriceDependencies()
            issues = query_pnl_report_open_issue_ids(
                database, query, price_dependencies=dependencies,
            )
            assert len(issues) == (0 if corrected else 1 + int(skipped_join))
            assert dependencies.impact(missing) == (None if corrected else {
                'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
            })
            rows = query_events_cost_basis(database, [sale])['entries']
            assert FVal(rows[str(sale)][0]['basis_removed']) == (
                FVal(quantity) * (2 + int(corrected) - int(skipped_join)) / 2
            )
            files = _export_and_parse(
                database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
                filter_query=query,
            )
            _, (pnl,) = files[PnlExportFile.PNL_EVENTS]
            _, lots = files[PnlExportFile.LOT_DISPOSALS]
            assert {row['basis_status'] for row in [pnl, *lots]} == {
                '' if corrected else 'provisional_pool',
            }


def _canada_carried_join_rules(database: DBHandler) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        taxable=False, count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize(('lag', 'recent', 'funded', 'unit_price'), [
    (-5, True, 3, 1),
    (-60, False, 3, 1),
    (5, True, 3, 1),
    (5, False, 3, 1),
    (-60, False, 5, 0),
    (-60, False, 5, 1),
])
def test_canada_carried_join(
        database: DBHandler,
        tmp_path: Path,
        interval: int,
        lag: int,
        recent: bool,
        funded: int,
        unit_price: int,
) -> None:
    """Only materialized transfer shares count at closing, even after a full rebuild."""
    _canada_carried_join_rules(database)
    sold = Timestamp(FEB_15_2024 + 17 * 3600)
    initial, earlier = Timestamp(sold - 125 * DAY), Timestamp(sold - 15 * DAY)
    joined = Timestamp(sold + lag * DAY)
    prices = {
        (A_CRV_3CRV, initial): 24, (A_CRV_3CRV, earlier): 24, (A_CRV_3CRV, sold): 20,
        (A_DAI, initial): 1, (A_USDC, initial): unit_price, (A_DAI, joined): 1,
    }
    opening = [
        make_evm_event(initial, HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
        make_evm_event(initial, HistoryEventType.RECEIVE, '7', asset=A_DAI),
        make_evm_event(initial, HistoryEventType.RECEIVE, str(funded), asset=A_USDC),
    ]
    if recent:
        opening.append(make_evm_event(earlier, HistoryEventType.RECEIVE, asset=A_CRV_3CRV))
    quantity = 1 + int(recent)
    sale_event = make_evm_event(sold, HistoryEventType.SPEND, str(quantity), asset=A_CRV_3CRV)
    join = _canada_curve_join(joined)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        first, second = (join, [sale_event]) if lag < 0 else ([sale_event], join)
        ids = run_cost_basis(
            database, [*opening, *first], prices, method=CostBasisMethod.CANADA,
            main_currency=Asset('CAD').resolve_to_fiat_asset(),
        )
        ids.extend(run_cost_basis(database, second, prices))
        missing, mint, sale = ids[-3:] if lag < 0 else (ids[-2], ids[-1], ids[-4])
        query = HistoryEventFilterQuery.make(from_ts=sold, to_ts=sold, assets=(A_CRV_3CRV,))
        for step in ('append', 'rebuild', 'correct'):
            if step != 'append':
                with database.user_write() as cursor:
                    if step == 'correct':
                        prices[A_USDC, joined] = 1
                        mark_stale_from_ts(
                            cursor, TimestampMS(joined * 1000), include_balances=False,
                        )
                    else:
                        database.wipe_cost_basis(cursor)
                run_cost_basis(database, price_map=prices)
            minted = step == 'correct' or (funded == 5 and unit_price > 0)
            rows = query_events_cost_basis(database, [mint, sale])['entries']
            assert (str(mint) in rows) is minted
            cost = FVal(quantity * 24)
            if minted and lag < 0:
                cost = (cost + 7 + funded * unit_price) * quantity / (quantity + 1)
            assert FVal(rows[str(sale)][0]['basis_removed']).is_close(cost)
            report = query_realized_pnl(database, query, None)
            denied = 4 if recent and minted and lag > 0 else 0
            assert FVal(report['total_realized_pnl']).is_close(quantity * 20 - cost + denied)
            provisional = not minted and (lag < 0 or recent)
            issues = {}
            if provisional:
                issues['missing_price'] = 1
            elif minted and funded < 5 and lag < 0:
                issues['missing_cost_basis'] = 1  # Two USDC remain uncovered after repricing.
            assert report['report_readiness']['open_issues_by_kind'] == issues
            dependencies = PnlPriceDependencies()
            assert len(query_pnl_report_open_issue_ids(
                database, query, price_dependencies=dependencies,
            )) == len(issues)
            assert dependencies.impact(missing) == ({
                'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
            } if issues else None)
            files = _export_and_parse(
                database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
                filter_query=query,
            )
            _, (pnl,) = files[PnlExportFile.PNL_EVENTS]
            _, lots = files[PnlExportFile.LOT_DISPOSALS]
            assert pnl['superficial_loss_cad'] == str(denied)
            assert {row['basis_status'] for row in [pnl, *lots]} == {
                'provisional_pool' if provisional else '',
            }


@pytest.mark.parametrize('interval', [1, 10000])
def test_canada_carried_join_retry(database: DBHandler, interval: int) -> None:
    """An interrupted mint cannot publish a deferral or reprice every earlier join."""
    _canada_carried_join_rules(database)
    sold = Timestamp(FEB_15_2024 + 17 * 3600)
    first, second, top_up, funded = (Timestamp(sold + lag * DAY) for lag in (5, 10, 44, 45))
    rate_limited = True
    queried: list[tuple[Asset, Timestamp]] = []

    def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        queried.append((from_asset, timestamp))
        if from_asset == A_USDC and timestamp in (first, second):
            if rate_limited:
                assert query_events_cost_basis(database, [sale])['stale'] == [sale]
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset, to_asset=to_asset, time=timestamp,
                rate_limited=rate_limited,
            )
        return Price(FVal(20 if timestamp == sold else 24 if from_asset == A_CRV_3CRV else 1))

    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        *_, sale = run_cost_basis(database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '14', asset=A_DAI),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '3', asset=A_USDC),
            make_evm_event(Timestamp(sold - 15 * DAY), HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
            make_evm_event(sold, HistoryEventType.SPEND, '2', asset=A_CRV_3CRV),
        ], price, method=CostBasisMethod.CANADA)
        with database.user_write() as cursor:
            DBHistoryEvents(database).add_history_events(cursor, [
                *_canada_curve_join(first),
                *_canada_curve_join(second),
                make_evm_event(top_up, HistoryEventType.RECEIVE, '7', asset=A_DAI),
                make_evm_event(top_up, HistoryEventType.RECEIVE, '5', asset=A_USDC),
                *_canada_curve_join(funded),
            ])
        with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
            historian.return_value.query_historical_price = price
            assert process_cost_basis(database, database.msg_aggregator) is False
        assert query_events_cost_basis(database, [sale])['stale'] == [sale]
        with database.conn.read_ctx() as cursor:
            stale = database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS)
            assert stale is not None and int(stale) <= sold * 1000

        rate_limited = False
        queried.clear()
        run_cost_basis(database, price_map=price)
    assert len(queried) == len(set(queried))
    assert {timestamp for asset, timestamp in queried if asset == A_USDC} >= {first, second}
    assert all(timestamp != funded for _, timestamp in queried)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(
        from_ts=sold, to_ts=sold, assets=(A_CRV_3CRV,),
    ), None)
    assert report['total_realized_pnl'] == '-8'
    assert report['report_readiness']['open_issues_by_kind'] == {'missing_price': 2}


def test_canada_overlapping_pool_prices(database: DBHandler) -> None:
    """Only the second sale can depend on the quote 40 days after the first."""
    _canada_unpriced_join(database)
    first = Timestamp(FEB_15_2024 + 17 * 3600)
    second = Timestamp(first + 20 * DAY)
    early, late = Timestamp(first + 3 * DAY), Timestamp(first + 40 * DAY)
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1, (A_USDC, JAN_01_2024): 1,
        (A_CRV_3CRV, first): 6, (A_CRV_3CRV, second): 6, (A_DAI, early): 1, (A_DAI, late): 1,
    }
    *_, sale, _, left, _, last, _, right, _ = run_cost_basis(database, [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '2', asset=A_CRV_3CRV),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '14', asset=A_DAI),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '10', asset=A_USDC),
        make_evm_event(first, HistoryEventType.SPEND, asset=A_CRV_3CRV),
        *_canada_curve_join(early),
        make_evm_event(second, HistoryEventType.SPEND, asset=A_CRV_3CRV),
        *_canada_curve_join(late),
    ], prices, method=CostBasisMethod.CANADA, main_currency=Asset('CAD').resolve_to_fiat_asset())
    for requested in ([sale, last], [sale], [last]):
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(identifiers=requested),
            price_dependencies=dependencies,
        )) == 1 + int(last in requested)
        assert dependencies.impact(left) == {
            'direct': False, 'affected_events_count': len(requested),
            'affected_event_ids': requested,
        }
        assert dependencies.impact(right) == ({
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [last],
        } if last in requested else None)


@pytest.mark.parametrize(('join', 'lag', 'recent', 'sale_price', 'affected'), [
    (True, 0, False, 6, True),
    (True, 14, False, 6, True),
    (True, 30, False, 6, True),
    (True, 31, False, 6, False),
    (True, 14, False, 12, False),  # A gain.
    (True, 14, True, 6, False),  # Already fully replaced.
    (False, 14, True, 6, True),
    (False, 30, True, 6, True),
    (False, 31, True, 6, False),
    (False, 14, False, 6, False),  # A principal return alone cannot replace the sale.
])
def test_canada_future_pool_price(
        database: DBHandler,
        tmp_path: Path,
        join: bool,
        lag: int,
        recent: bool,
        sale_price: int,
        affected: bool,
) -> None:
    """A missing pool weight can change purchases or closing units outside the report."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT if join else HistoryEventType.SPEND,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if join else HistoryEventSubType.RETURN_WRAPPED,
        accounting_treatment=(
            TxAccountingTreatment.SWAP if join else TxAccountingTreatment.BASIS_TRANSFER
        ),
    )
    at = Timestamp(FEB_15_2024 + 17 * 3600)
    earlier, later = Timestamp(at - 15 * DAY), Timestamp(at + lag * DAY + 1)
    asset = A_CRV_3CRV if join else A_DAI
    amount = 2 if not join and recent else 1
    prices = {
        (A_CRV_3CRV, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 1 if join else 10,
        (A_USDC, JAN_01_2024): 1, (asset, earlier): 10, (asset, at): sale_price,
        (A_DAI, later): 1,
    }
    initial = [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_CRV_3CRV),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '7' if join else '1', asset=A_DAI),
    ]
    if join:
        initial.append(make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5', asset=A_USDC))
    if recent:
        initial.append(make_evm_event(earlier, HistoryEventType.RECEIVE, asset=asset))
    initial.append(make_evm_event(at, HistoryEventType.SPEND, str(amount), asset=asset))
    tx = make_evm_tx_hash()
    legs = (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_DAI, '7'),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_USDC, '5'),
        (HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_CRV_3CRV, '1'),
    ) if join else (
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, A_CRV_3CRV, '1'),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_DAI, '1'),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, A_USDC, '1'),
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        *_, sale = run_cost_basis(
            database, initial, prices, method=CostBasisMethod.CANADA,
            main_currency=Asset('CAD').resolve_to_fiat_asset(),
        )
        ids = run_cost_basis(database, [
            make_evm_event(
                later, kind, units, subtype, asset=token, tx_ref=tx,
                counterparty=CPT_CURVE, sequence_index=i,
            ) for i, (kind, subtype, token, units) in enumerate(legs)
        ], price_map=prices)
    missing = ids[1 if join else 2]
    query = HistoryEventFilterQuery.make(from_ts=at, to_ts=at, assets=(asset,))
    for step in ('append', 'rebuild', 'correct'):
        if step != 'append':
            with database.user_write() as cursor:
                if step == 'correct':
                    prices[A_USDC, later] = 1
                    mark_stale_from_ts(cursor, TimestampMS(later * 1000), include_balances=False)
                else:
                    database.wipe_cost_basis(cursor)
            run_cost_basis(database, price_map=prices)
        provisional = affected and step != 'correct'
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == int(provisional)
        assert dependencies.impact(missing) == ({
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [sale],
        } if provisional else None)
        report = query_realized_pnl(database, query, None)
        assert report['report_readiness']['ready'] is not provisional
        deferred = 4 if (join and recent) or (affected and step == 'correct') else 0
        assert report['total_realized_pnl'] == str((sale_price - 10) * amount + deferred)
        files = _export_and_parse(
            database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
            filter_query=query,
        )
        _, (disposal,) = files[PnlExportFile.PNL_EVENTS]
        _, lots = files[PnlExportFile.LOT_DISPOSALS]
        assert disposal['superficial_loss_cad'] == str(deferred)
        assert {row['basis_status'] for row in [disposal, *lots]} == {
            'provisional_pool' if provisional else '',
        }


@pytest.mark.parametrize(('initial_price', 'lag', 'cost', 'status'), [
    (100, 1, '100', 'provisional_pool'),
    (10, 1, '20', 'provisional_pool'),
    (10, 31, '20', ''),
])
def test_canada_deferred_loss_carries_unpriced_basis(
        database: DBHandler,
        tmp_path: Path,
        initial_price: int,
        lag: int,
        cost: str,
        status: str,
) -> None:
    """A missing cost can turn a sell-out gain into a loss and affect its replacement."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    replacement = Timestamp(FEB_15_2024 + lag * DAY)
    prices = {
        (A_ETH, JAN_01_2024): initial_price, (A_ETH, FEB_15_2024): 10,
        (A_ETH, replacement): 10, (A_ETH, JUN_01_2024): 50,
    }
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE),
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, '2'),
        ],
        price_map=prices,
        method=CostBasisMethod.CANADA,
    )
    run_cost_basis(database, [
        make_evm_event(replacement, HistoryEventType.RECEIVE, '2'),
        make_evm_event(JUN_01_2024, HistoryEventType.SPEND, '2'),
    ], price_map=prices)
    for corrected in (False, True):
        if corrected:
            prices[A_ETH, JAN_10_2024] = 50
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(JAN_10_2024 * 1000), include_balances=False)
            run_cost_basis(database, price_map=prices)
        _, (sale,) = _export_and_parse(
            database, tmp_path, [PnlExportFile.PNL_EVENTS],
            filter_query=HistoryEventFilterQuery.make(from_ts=JUN_01_2024),
        )[PnlExportFile.PNL_EVENTS]
        assert sale['cost_basis_usd'] == (
            str(initial_price + 50) if corrected and lag <= 30 else cost
        )
        assert sale['basis_status'] == ('' if corrected else status)


@pytest.mark.parametrize('sale_price', [6, 12])
def test_canada_replacement_retains_transfer_price_sources(
        database: DBHandler,
        tmp_path: Path,
        sale_price: int,
) -> None:
    """A pending loss link, even a zero one, must keep the original transfer's ACB inputs."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    recent, transfer = Timestamp(FEB_15_2024 - DAY), Timestamp(FEB_15_2024 + 5 * DAY)
    prices = {
        (A_ETH, JAN_01_2024): 10, (A_DAI, JAN_01_2024): 10, (A_ETH, recent): 10,
        (A_ETH, FEB_15_2024): sale_price, (A_ETH, JUN_01_2024): 15,
    }
    tx = make_evm_tx_hash()
    ids = _run_usd_cost_basis(database, [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5'),
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5', asset=A_DAI),
        make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, '5', asset=A_DAI),
        make_evm_event(recent, HistoryEventType.RECEIVE, '5'),
        make_evm_event(FEB_15_2024, HistoryEventType.SPEND, '10'),
        make_evm_event(
            transfer, HistoryEventType.DEPOSIT, '5', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_DAI, tx_ref=tx,
        ),
        make_evm_event(
            transfer, HistoryEventType.RECEIVE, '5', HistoryEventSubType.RECEIVE_WRAPPED,
            tx_ref=tx, sequence_index=1,
        ),
        make_evm_event(JUN_01_2024, HistoryEventType.SPEND, '5'),
    ], prices, CostBasisMethod.CANADA)
    query = HistoryEventFilterQuery.make(from_ts=JUN_01_2024, assets=(A_ETH,))
    for corrected in (False, True):
        if corrected:
            prices[A_DAI, JAN_10_2024] = 30
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(JAN_10_2024 * 1000), include_balances=False)
            run_cost_basis(database, price_map=prices)
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == (0 if corrected else 1)
        assert dependencies.impact(ids[2]) == (None if corrected else {
            'direct': False, 'affected_event_ids': [ids[-1]], 'affected_events_count': 1,
        })
        readiness = query_realized_pnl(database, query, None)['report_readiness']
        assert readiness['open_issues_count'] == (0 if corrected else 1)
        assert readiness['ready'] is corrected
        _, (sale,) = _export_and_parse(
            database, tmp_path, [PnlExportFile.PNL_EVENTS], filter_query=query,
        )[PnlExportFile.PNL_EVENTS]
        assert sale['basis_status'] == ('' if corrected else 'provisional_pool')
        basis = (100 if corrected else 25) + max(0, 10 - sale_price) * 5
        assert sale['cost_basis_usd'] == str(basis)


@pytest.mark.parametrize('sell_out', [True, False])
@pytest.mark.parametrize(('gross', 'missing_fee'), [('60', False), ('60', True), ('102', True)])
def test_canada_filtered_loss_price_dependencies(
        database: DBHandler,
        tmp_path: Path,
        gross: str,
        missing_fee: bool,
        sell_out: bool,
) -> None:
    """A missing sale or fee price can change the ACB of a later report's disposal."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_nontaxable_receive_rule(database)
    quantity = '10' if sell_out else '20'
    prices = {
        (A_ETH, JAN_01_2024): '10', (A_DAI, JAN_10_2024): '1',
        (A_ETH, repurchase := Timestamp(FEB_15_2024 + DAY)): '8', (A_ETH, JUN_01_2024): '15',
    }
    ids = _run_usd_cost_basis(database, [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, quantity),
        make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, asset=A_DAI),
        *(make_swap_events(
            FEB_15_2024, spend=(A_ETH, '10'), receive=(A_USD, gross), fee=(A_DAI, '1'),
        ) if missing_fee else [make_evm_event(FEB_15_2024, HistoryEventType.SPEND, '10')]),
    ], prices, CostBasisMethod.CANADA, include_fees_in_cost_basis=True)
    # A late purchase can link a report to the fee even if the sale currently shows a gain.
    ids.extend(run_cost_basis(database, [
        make_evm_event(repurchase, HistoryEventType.RECEIVE, '10'),
        make_evm_event(JUN_01_2024, HistoryEventType.SPEND, quantity),
    ], prices))

    query = HistoryEventFilterQuery.make(from_ts=JUN_01_2024)
    for corrected in (False, True):
        if corrected:
            prices[A_DAI if missing_fee else A_ETH, FEB_15_2024] = '5' if missing_fee else '6'
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(FEB_15_2024 * 1000), include_balances=False)
            run_cost_basis(database, price_map=prices)
        summary = query_pnl_report_summary(database, query)
        assert summary['health']['open_data_issues'] == (
            {'total': 0, 'by_kind': {}} if corrected else
            {'total': 1, 'by_kind': {IssueKind.MISSING_PRICE.value: 1}}
        )
        if not corrected:
            dependencies = PnlPriceDependencies()
            assert len(query_pnl_report_open_issue_ids(
                database, query, price_dependencies=dependencies,
            )) == 1
            assert dependencies.impact(ids[4] if missing_fee else ids[2]) == {
                'direct': False,
                'affected_event_ids': [ids[-1]],
                'affected_events_count': 1,
            }
        files = _export_and_parse(
            database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
            filter_query=query,
        )
        _, (disposal,) = files[PnlExportFile.PNL_EVENTS]
        _, lots = files[PnlExportFile.LOT_DISPOSALS]
        basis = (0 if sell_out else 100) + 80
        if missing_fee:
            basis += max(0, (105 if corrected else 100) - int(gross))
        elif corrected:
            basis += 40
        assert disposal['cost_basis_usd'] == str(basis)
        assert {row['basis_status'] for row in [disposal, *lots]} == {
            '' if corrected else 'provisional_pool',
        }


@pytest.mark.parametrize('recent_purchase', [False, True])
def test_canada_mixed_exit_without_deposit(
        database: DBHandler,
        tmp_path: Path,
        recent_purchase: bool,
) -> None:
    """Untracked principal increases closing holdings, but only the reward is a purchase."""
    _setup_eth2_validator(database)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    second = Timestamp(FEB_15_2024 - (1 if recent_purchase else 35) * DAY)
    withdrawal = Timestamp(FEB_15_2024 + DAY)
    _, _, sale, receipt, final = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '5'),
            make_evm_event(second, HistoryEventType.RECEIVE, '5'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, '10'),
            EthWithdrawalEvent(
                validator_index=42, timestamp=TimestampMS(withdrawal * 1000),
                amount=FVal('32.5'), withdrawal_address=TEST_ADDR1, is_exit=True,
            ),
            make_evm_event(JUN_01_2024, HistoryEventType.SPEND, '32.5'),
        ],
        price_map={
            (A_ETH, JAN_01_2024): 10, (A_ETH, second): 10, (A_ETH, FEB_15_2024): 6,
            (A_ETH, withdrawal): 8, (A_ETH, JUN_01_2024): 14,
        },
        method=CostBasisMethod.CANADA,
        eth_staking_taxable_after_withdrawal_enabled=False,
    )
    acquisitions = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    files = _export_and_parse(database, tmp_path, [PnlExportFile.PNL_EVENTS, acquisitions])
    first, last = files[PnlExportFile.PNL_EVENTS][1]
    denied = 22 if recent_purchase else 2
    _assert_subset(first, {
        'event_id': str(sale), 'superficial_loss_usd': str(denied),
        'total_pnl_usd': str(denied - 40),
    })
    assert last['event_id'] == str(final)
    assert FVal(last['cost_basis_usd']).is_close(4 + denied, max_diff='1e-70')
    principal, reward = [
        row for row in files[acquisitions][1]
        if row['event_id'] == str(receipt) and row['direction'] == 'receive'
    ]
    _assert_subset(principal, {'amount': '32', 'total_basis_usd': '0'})
    _assert_subset(reward, {
        'amount': '0.5', 'basis_per_unit_usd': str(8 + 2 * denied),
        'total_basis_usd': str(4 + denied),
    })


@pytest.mark.parametrize('before_sale', [True, False])
def test_canada_priced_redemption_with_interest(
        database: DBHandler,
        tmp_path: Path,
        before_sale: bool,
) -> None:
    """Aave returns the original 10 units and adds just one unit of income and replacement."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    sale = Timestamp(FEB_15_2024 + (DAY if before_sale else -DAY))
    prices = {
        (A_ETH, JAN_01_2024): 10, (A_ETH, JAN_10_2024): 10,
        (A_ETH, FEB_15_2024): 8, (A_ETH, sale): 6, (A_ETH, JUN_01_2024): 14,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, _, receipt = _run_usd_cost_basis(database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '20'),
            make_evm_event(
                JAN_10_2024, HistoryEventType.DEPOSIT, '10',
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED, counterparty=CPT_AAVE_V2,
            ),
            make_evm_event(
                FEB_15_2024, HistoryEventType.WITHDRAWAL, '11',
                HistoryEventSubType.REDEEM_WRAPPED, counterparty=CPT_AAVE_V2,
            ),
        ], prices, method=CostBasisMethod.CANADA)
        first, final = run_cost_basis(database, [
            make_evm_event(sale, HistoryEventType.SPEND, '10'),
            make_evm_event(JUN_01_2024, HistoryEventType.SPEND, '11'),
        ], prices)
    acquisitions = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    files = _export_and_parse(database, tmp_path, [PnlExportFile.PNL_EVENTS, acquisitions])
    pnl = {row['event_id']: row for row in files[PnlExportFile.PNL_EVENTS][1]}
    assert pnl[str(receipt)]['total_pnl_usd'] == '8'
    unit_cost = FVal(208) / 21 if before_sale else FVal(10)
    denied = unit_cost - 6  # One of the ten sold units is replaced.
    assert FVal(pnl[str(first)]['total_pnl_usd']).is_close(-9 * denied, max_diff='1e-70')
    assert FVal(pnl[str(final)]['cost_basis_usd']).is_close(
        208 - 10 * unit_cost + denied, max_diff='1e-70',
    )
    principal = [r for r in files[acquisitions][1] if r['event_id'] == str(receipt)]
    assert {row['amount'] for row in principal} == {'10'}
    # A pending loss is added when the wallet receives the principal.
    assert {row['direction']: row['total_basis_usd'] for row in principal} == {
        'spend': '100', 'receive': '100' if before_sale else '104',
    }


def test_acb_method_and_taxfree_split(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """ACB uses average basis per unit, leaves holding_days empty, and preserves tax-free split."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    t_old = Timestamp(JAN_01_2024 - 400 * DAY)
    t_recent = Timestamp(JAN_01_2024 - 30 * DAY)

    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(t_old, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(t_recent, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, amount='1.5'),
        ],
        price_map={
            (A_ETH, t_old): '1000',
            (A_ETH, t_recent): '3000',
            (A_ETH, JAN_10_2024): '4000',
        },
        method=CostBasisMethod.ACB,
        taxfree_after_period=365 * DAY,
    )

    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
        filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    assert len(pnl_rows) == 1
    _assert_subset(pnl_rows[0], {
        'tax_status': 'mixed',
        'taxfree_pnl_usd': '2000',
        'taxable_pnl_usd': '1000',
        'total_pnl_usd': '3000',
    })
    assert len(lot_rows) == 2
    assert all(
        r['method'] == 'acb' and r['holding_days'] == '' and r['basis_per_unit_usd'] == '2000'
        for r in lot_rows
    )
    _assert_subset(lot_rows[0], {
        'tax_status': 'tax_free', 'taxable_pnl_usd': '0', 'taxfree_pnl_usd': '2000', 'total_pnl_usd': '2000',  # noqa: E501
    })
    _assert_subset(lot_rows[1], {
        'tax_status': 'taxable', 'taxable_pnl_usd': '1000', 'taxfree_pnl_usd': '0', 'total_pnl_usd': '1000',  # noqa: E501
    })
    _assert_lot_totals_reconcile(pnl_rows[0], lot_rows)


def test_internal_transfer_excluded_from_lot_disposals_and_preserves_origin(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Internal wallet-to-wallet transfers belong in acquisitions_and_transfers.csv, not
    lot_disposals.csv, and subsequent disposal retains original acquired_location."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(address=TEST_ADDR1, chain=SupportedBlockchain.ETHEREUM),
                BlockchainAccountData(address=TEST_ADDR2, chain=SupportedBlockchain.ETHEREUM),
            ],
        )

    buy_id, transfer_id, sell_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1', location_label=TEST_ADDR1),  # noqa: E501
            make_evm_event(FEB_15_2024, HistoryEventType.TRANSFER, amount='1', location_label=TEST_ADDR1, address=TEST_ADDR2),  # noqa: E501
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='1', location_label=TEST_ADDR2),  # noqa: E501
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_ETH, MAR_20_2024): '3000',
        },
    )

    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},  # noqa: E501
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert [r['event_id'] for r in pnl_rows] == [str(sell_id)]
    assert len(lot_rows) == 1
    _assert_subset(lot_rows[0], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(buy_id),
        'acquired_account_label': TEST_ADDR1,
        'account_label': TEST_ADDR2,
    })
    acq_event_dirs = [(r['event_id'], r['direction']) for r in acq_rows]
    assert {(str(buy_id), 'receive'), (str(transfer_id), 'spend'), (str(transfer_id), 'receive')} <= set(acq_event_dirs)  # noqa: E501
    transfer_rows = [r for r in acq_rows if r['event_id'] == str(transfer_id)]
    assert all(r['rule_applied'] == 'built_in' for r in transfer_rows)

    # The holding clock starts in January even after the February transfer.
    run_cost_basis(
        database, taxfree_after_period=-1, holding_period_enabled=True,
        holding_period_length=2, holding_period_unit='months',
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, MAR_20_2024): '3000'},
    )
    detail = query_events_cost_basis(database, [transfer_id, sell_id])['entries']
    assert detail[str(sell_id)][0]['lots'][0]['holding_period'] == 'long_term'
    assert all(
        'holding_period' not in lot
        for row in detail[str(transfer_id)] for lot in row.get('lots', [])
    )


def test_custom_delimiter_rfc4180_quoting_and_currency_suffix(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Honor csv_export_delimiter, RFC 4180 quoting, and lowercase profit currency suffix."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    tricky_note = 'Sold "ETH"; split, across\n2 lines'
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1', notes=tricky_note),
        ],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '1800'},
        csv_export_delimiter=';',
        main_currency=A_EUR,
    )

    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY}, delimiter=';',
    )
    headers, rows = parsed[PnlExportFile.PNL_EVENTS]
    assert 'proceeds_eur' in headers
    assert 'total_pnl_eur' in headers
    assert rows[0]['notes'] == tricky_note


def test_single_file_vs_zip_packaging_and_period_slugs(database: DBHandler) -> None:
    """Web mode returns single .csv for 1 file and rotki_pnl_<period>_<ccy>_<method>.zip for >1."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '2000'},
    )

    assert _format_period_slug(HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)) == '2024'  # noqa: E501
    assert _format_period_slug(HistoryEventFilterQuery.make(from_ts=JAN_10_2024, to_ts=FEB_15_2024)) == '20240110_to_20240215'  # noqa: E501
    assert _format_period_slug(HistoryEventFilterQuery.make(from_ts=JAN_10_2024)) == 'from_20240110'  # noqa: E501
    assert _format_period_slug(HistoryEventFilterQuery.make(to_ts=FEB_15_2024)) == 'until_20240215'
    assert _format_period_slug(HistoryEventFilterQuery.make()) == 'all_time'

    # Out-of-range timestamps fall back cleanly instead of raising OverflowError/ValueError
    huge_ts = Timestamp(10**16)
    assert _format_utc_ts_and_date(huge_ts) == (f'{huge_ts}.000', '')
    assert _format_period_slug(HistoryEventFilterQuery.make(from_ts=huge_ts)) == f'from_{huge_ts}'
    assert _format_period_slug(HistoryEventFilterQuery.make(to_ts=huge_ts)) == f'until_{huge_ts}'
    assert _format_period_slug(HistoryEventFilterQuery.make(from_ts=JAN_10_2024, to_ts=huge_ts)) == f'{JAN_10_2024}_to_{huge_ts}'  # noqa: E501
    assert _sanitize_filename_token('eip155:1/erc20:0xAbC') == 'eip155_1_erc20_0xabc'
    assert _sanitize_filename_token('../evil') == 'evil'

    # Single file skips query_pnl_report_summary completely
    with patch(
        'rotkehlchen.accounting.cost_basis.export.query_pnl_report_summary',
        side_effect=AssertionError('single event export must not compute summary'),
    ):
        single = export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
            files={PnlExportFile.PNL_EVENTS},
            directory_path=None,
        )
    try:
        assert single.download_path is not None
        assert single.download_path.exists()
        assert single.download_name == 'pnl_events.csv'
        assert single.mimetype == 'text/csv'
    finally:
        if single.download_path is not None:
            shutil.rmtree(single.download_path.parent, ignore_errors=True)

    # Multiple files (default 5 files including acquisitions_and_transfers)
    bundle = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
        files=None,
        directory_path=None,
    )
    try:
        assert bundle.download_path is not None
        assert bundle.download_path.exists()
        assert bundle.download_name == 'rotki_pnl_2024_usd_fifo.zip'
        assert bundle.mimetype == 'application/zip'
        with zipfile.ZipFile(bundle.download_path, 'r') as zf:
            assert zf.namelist() == [
                'pnl_events.csv',
                'lot_disposals.csv',
                'summary.csv',
                'rules_and_settings.csv',
                'acquisitions_and_transfers.csv',
            ]
    finally:
        if bundle.download_path is not None:
            shutil.rmtree(bundle.download_path.parent, ignore_errors=True)


def test_export_errors_and_temp_dir_cleanup(database: DBHandler, tmp_path: Path) -> None:
    """Empty files raise InputError; stale raises StaleCostBasisError; OSError cleans temp dir."""
    with pytest.raises(InputError, match='At least one file'):
        export_pnl_report(database=database, filter_query=HistoryEventFilterQuery.make(), files=set())  # noqa: E501

    with pytest.raises(StaleCostBasisError, match='stale'):
        export_pnl_report(database=database, filter_query=HistoryEventFilterQuery.make())

    assert process_cost_basis(database, database.msg_aggregator) is True

    # Simulate OSError mid-write in web mode and verify mkdtemp dir is cleaned up
    fake_temp = tmp_path / 'rotki_pnl_leak_check'
    fake_temp.mkdir()
    with (
        patch('rotkehlchen.accounting.cost_basis.export.mkdtemp', return_value=str(fake_temp)),
        patch(
            'rotkehlchen.accounting.cost_basis.export._write_csv_file',
            side_effect=OSError('no space left'),
        ),
        pytest.raises(CSVWriteError, match='no space left'),
    ):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            files={PnlExportFile.PNL_EVENTS},
            directory_path=None,
        )
    assert not fake_temp.exists()

    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value='0',
        )
    with pytest.raises(StaleCostBasisError, match='stale'):
        export_pnl_report(database=database, filter_query=HistoryEventFilterQuery.make())


def test_empty_report_exports_header_only_csvs(database: DBHandler, tmp_path: Path) -> None:
    """With zero events and fresh cost basis, export emits valid header-only CSVs (no grand_total)."""  # noqa: E501
    _run_usd_cost_basis(database=database, events=[], price_map={})
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile))
    assert parsed[PnlExportFile.PNL_EVENTS][1] == []
    assert parsed[PnlExportFile.LOT_DISPOSALS][1] == []
    assert parsed[PnlExportFile.SUMMARY][1] == []
    assert parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1] == []
    assert len(parsed[PnlExportFile.RULES_AND_SETTINGS][1]) > 0


def test_csv_formula_injection_neutralized_on_text_columns_only(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Formula triggers (including leading whitespace/newline) are prefixed with '; numbers stay raw."""  # noqa: E501
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1', notes='+acquire'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1', counterparty='@evil-dex', notes='=CMD|"/C calc"!A0'),  # noqa: E501
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='0.5', notes='\t=1+1'),
            make_evm_event(JUN_01_2024, HistoryEventType.SPEND, amount='0.5', notes='  =1+1'),
            make_evm_event(Timestamp(JUN_01_2024 + 60), HistoryEventType.SPEND, amount='0.5', notes='\n=1+1'),  # noqa: E501
        ],
        price_map={
            (A_ETH, JAN_10_2024): '2000',
            (A_ETH, FEB_15_2024): '1500',  # -500 negative PnL must NOT be prefixed!
            (A_ETH, MAR_20_2024): '1000',
            (A_ETH, JUN_01_2024): '1000',
            (A_ETH, Timestamp(JUN_01_2024 + 60)): '1000',
        },
    )

    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    _assert_no_formulas(pnl_rows)
    _assert_no_formulas(acq_rows)

    assert pnl_rows[0]['notes'] == '\'=CMD|"/C calc"!A0'
    assert pnl_rows[0]['counterparty'] == "'@evil-dex"
    assert pnl_rows[0]['taxable_pnl_usd'] == '-500'  # numeric negative untouched
    assert pnl_rows[0]['total_pnl_usd'] == '-500'
    assert pnl_rows[1]['notes'] == "'\t=1+1"
    assert pnl_rows[2]['notes'] == "'  =1+1"
    assert pnl_rows[3]['notes'] == "'\n=1+1"
    assert acq_rows[0]['notes'] == "'+acquire"


@pytest.mark.parametrize('taxable', [True, False])
def test_export_eth2_scaled_loss(database: DBHandler, tmp_path: Path, taxable: bool) -> None:
    """A 12 ETH exit loss covered by 10 ETH and three scaled lots must not add dust."""
    _setup_eth2_validator(database, validator_index=42)
    ids = _run_usd_cost_basis(
        database=database,
        events=[
            *_scaled_lot_events(database, A_USDC, A_ETH, '2'),
            make_evm_event(MAR_20_2024, HistoryEventType.RECEIVE, '20'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=TimestampMS((MAR_20_2024 + DAY) * 1000),
                amount=FVal(32),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=TimestampMS(JUN_01_2024 * 1000),
                amount=FVal(20),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        ],
        price_map={
            (A_ETH, JAN_01_2024): '1',
            (A_USDC, JAN_10_2024): '1',
            (A_ETH, MAR_20_2024): '1',
            (A_ETH, Timestamp(MAR_20_2024 + DAY)): '1',
            (A_ETH, JUN_01_2024): '2',
        },
        eth_staking_taxable_after_withdrawal_enabled=taxable,
    )
    query = HistoryEventFilterQuery.make(identifiers=[ids[-1]])
    parsed = _export_and_parse(database, tmp_path, set(PnlExportFile), filter_query=query)
    lots = parsed[PnlExportFile.LOT_DISPOSALS][1]
    assert len(lots) == query_pnl_report_summary(database, query)['export_counts']['lot_disposals']
    if taxable:
        assert len(lots) == 4
        assert all(lot['acquired_event_id'] != 'missing_lot' for lot in lots)
        assert parsed[PnlExportFile.PNL_EVENTS][1][0]['amount'] == '12'
    else:
        assert lots == []
        assert [
            row['amount'] for row in parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1]
            if row['movement_type'] == 'slashing_loss'
        ] == ['12']


def test_eth2_slashing_exit_loss_and_principal_transfer_reconcile(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Taxable 32 -> 30 ETH slashing exit exports only the 2 ETH loss lot in `pnl_events.csv` and
    `lot_disposals.csv` AND both the 30 ETH validator spend + 30 ETH wallet receipt in
    `acquisitions_and_transfers.csv` with exact parity in `export_counts` and partial exports."""
    recv_id, _dep_id, exit_id = _run_eth2_exit(
        database, deposit_amount='32', exit_amount='30', exit_price='2500',
    )
    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    account, = summary['breakdowns']['by_account']
    asset, = account['assets']
    assert asset['event_location_label'] == TEST_ADDR1
    assert asset['amount_disposed'] == '2'
    assert asset['basis_removed'] == '2000'
    parsed = _export_and_parse(
        database,
        tmp_path / 'full',
        {
            PnlExportFile.PNL_EVENTS,
            PnlExportFile.LOT_DISPOSALS,
            PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
        },
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert len(pnl_rows) == summary['export_counts']['pnl_events'] == 1
    _assert_subset(pnl_rows[0], {
        'event_id': str(exit_id),
        'direction': 'spend',
        'amount': '2',
        'unit_price_usd': '2500',
        'proceeds_usd': '5000',
        'basis_consumed_usd': '2000',
        'cost_basis_usd': '2000',
        'taxable_pnl_usd': '-2000',
        'total_pnl_usd': '-2000',
        'lots_count': '1',
    })
    assert len(lot_rows) == 1
    _assert_subset(lot_rows[0], {
        'category': 'disposal',
        'amount_disposed': '2',
        'cost_basis_usd': '2000',
        'proceeds_usd': '5000',
        'expense_usd': '5000',
        'taxable_pnl_usd': '-2000',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '-2000',
        'tax_status': 'taxable',
    })
    assert FVal(pnl_rows[0]['amount']) * FVal(pnl_rows[0]['unit_price_usd']) == FVal(pnl_rows[0]['proceeds_usd'])  # noqa: E501
    _assert_lot_totals_reconcile(pnl_rows[0], lot_rows)

    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers']
    exit_acq_rows = [row for row in acq_rows if row['event_id'] == str(exit_id)]
    assert len(exit_acq_rows) == 2
    val_spend = next(r for r in exit_acq_rows if r['direction'] == 'spend')
    wallet_recv = next(r for r in exit_acq_rows if r['direction'] == 'receive')
    _assert_subset(val_spend, {
        'amount': '30',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '30000',
        'basis_source': '',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })
    _assert_subset(wallet_recv, {
        'amount': '30',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '30000',
        'basis_source': 'transfer_in',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })

    # Acquisitions-only export must also include the validator-side principal spend
    acq_only = _export_and_parse(
        database,
        tmp_path / 'acq_only',
        {PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
    )
    assert acq_only[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1] == acq_rows


@pytest.mark.parametrize(
    ('deposit_amount', 'exit_price', 'expected_lots', 'expected_basis', 'expected_missing_amt'),
    [
        ('1', '2500', 2, '1000', '1'),
        ('0', '2500', 1, '0', '2'),
        ('32', None, 0, '2000', None),
    ],
)
def test_eth2_slashing_uncovered_and_unpriced_match_summary(
        database: DBHandler,
        tmp_path: Path,
        deposit_amount: str,
        exit_price: str | None,
        expected_lots: int,
        expected_basis: str,
        expected_missing_amt: str | None,
) -> None:
    """Uncovered (partial and zero-coverage) ETH2 slashing emits `missing_lot` matching
    `export_counts`, and unpriced slashing reports only disposed loss basis."""
    _run_eth2_exit(
        database, deposit_amount=deposit_amount, exit_amount='30', exit_price=exit_price,
    )
    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY},  # noqa: E501
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    assert len(pnl_rows) == summary['export_counts']['pnl_events'] == 1
    assert pnl_rows[0]['amount'] == '2'
    assert pnl_rows[0]['cost_basis_usd'] == summary['totals']['basis_removed'] == expected_basis
    assert len(lot_rows) == summary['export_counts']['lot_disposals'] == expected_lots
    if exit_price is None:
        assert pnl_rows[0]['tax_status'] == 'unpriced'
    else:
        assert pnl_rows[0]['unit_price_usd'] == '2500'
        assert pnl_rows[0]['proceeds_usd'] == '5000'
        assert pnl_rows[0]['expense_usd'] == '5000'
        assert lot_rows[-1]['acquired_event_id'] == 'missing_lot'
        assert lot_rows[-1]['amount_disposed'] == expected_missing_amt
        assert lot_rows[-1]['tax_status'] == 'missing_basis'
        _assert_lot_totals_reconcile(pnl_rows[0], lot_rows)


def test_ignored_accounting_rules_report_built_in_in_pnl_events(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Events whose user rules are ignored by `_CostBasisPass` (Kraken staking rewards, KFEE
    spends, ETH2 withdrawals) report `rule_applied == 'built_in'` rather than a user rule."""
    add_accounting_rule(
        database,
        HistoryEventType.STAKING,
        HistoryEventSubType.REWARD,
        taxable=True,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    kraken_reward = HistoryEvent(
        group_identifier='kraken_stake',
        sequence_index=0,
        timestamp=TimestampMS(JAN_10_2024 * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.REWARD,
        asset=A_ETH,
        amount=FVal('0.5'),
    )
    kfee_spend = HistoryEvent(
        group_identifier='kraken_kfee',
        sequence_index=0,
        timestamp=TimestampMS(FEB_15_2024 * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_KFEE,
        amount=FVal('10'),
    )
    reward_id, _kfee_id = _run_usd_cost_basis(
        database=database,
        events=[kraken_reward, kfee_spend],
        price_map={(A_ETH, JAN_10_2024): '2000', (A_KFEE, FEB_15_2024): '0.01'},
    )

    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.RULES_AND_SETTINGS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    by_id = {row['event_id']: row for row in pnl_rows}
    assert by_id[str(reward_id)]['rule_applied'] == 'built_in'
    assert summary['applied_rules'] == []


def test_acquisitions_handles_non_lot_metadata_and_unpriced_receive(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Non-lot metadata in `lots_consumed` never raises KeyError, and NULL basis_per_unit emits
    empty basis cells rather than fabricating zero basis."""
    _recv_id, _dep_id, exit_id = _run_eth2_exit(
        database,
        deposit_amount='1',
        exit_amount='30',
        exit_price='2500',
        taxable_after_withdrawal=False,
    )
    # Also insert a non-taxable receive row with NULL basis_per_unit
    with database.user_write() as write_cursor:
        null_basis_ev_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(MAR_20_2024, HistoryEventType.RECEIVE, amount='2'),
        )
        assert null_basis_ev_id is not None
        write_cursor.execute(
            'INSERT INTO event_cost_basis ('
            'event_identifier, location, location_label, protocol, asset, timestamp, '
            'sequence_index, direction, lot_created_id, basis_per_unit, basis_source, '
            'lots_consumed_json, proceeds, realized_pnl, taxfree_pnl, basis_removed, '
            'post_spend_basis_remaining, is_taxable, method'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                null_basis_ev_id, LOCATION_ETHEREUM, TEST_ADDR1, None, A_ETH.identifier,
                MAR_20_2024 * 1000, 0, 'receive', str(null_basis_ev_id), None,
                None, None, None, None, None, None, None, 0, 'fifo',
            ),
        )
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )

    parsed = _export_and_parse(database, tmp_path, {PnlExportFile.ACQUISITIONS_AND_TRANSFERS})
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    null_row = next(r for r in acq_rows if r['event_id'] == str(null_basis_ev_id))
    assert null_row['basis_per_unit_usd'] == ''
    assert null_row['total_basis_usd'] == ''
    assert any(r['event_id'] == str(exit_id) and r['direction'] == 'spend' for r in acq_rows)


def test_decode_tx_hash_solana_bitcoin_and_extra_data() -> None:
    sig = Signature.from_bytes(bytes(range(1, 65)))
    assert _decode_tx_hash(HistoryBaseEntryType.SOLANA_EVENT, sig.to_bytes(), None) == str(sig)
    assert _decode_tx_hash(HistoryBaseEntryType.SOLANA_EVENT, b'short', None) == b'short'.hex()
    assert _decode_tx_hash(HistoryBaseEntryType.BITCOIN_EVENT, bytes.fromhex('abcd1234'), None) == 'abcd1234'  # noqa: E501
    assert _decode_tx_hash(HistoryBaseEntryType.ASSET_MOVEMENT_EVENT, None, json.dumps({'transaction_id': 'tx-1'})) == 'tx-1'  # noqa: E501
    assert _decode_tx_hash(HistoryBaseEntryType.SWAP_EVENT, None, json.dumps({'reference': 'ref-2'})) == 'ref-2'  # noqa: E501
    assert _decode_tx_hash(HistoryBaseEntryType.HISTORY_EVENT, None, '{bad-json') == ''


def test_fiat_fee_does_not_emit_missing_lot_in_lot_disposals(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Taxable fiat fee appears in pnl_events.csv without emitting a phantom missing_lot row."""
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    fiat_fee = HistoryEvent(
        group_identifier='kraken_usd_fee',
        sequence_index=0,
        timestamp=TimestampMS(JAN_10_2024 * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('12.5'),
        notes='Exchange fee',
    )
    _run_usd_cost_basis(database=database, events=[fiat_fee], price_map={})
    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    assert len(pnl_rows) == 1
    _assert_subset(pnl_rows[0], {'category': 'fee', 'total_pnl_usd': '-12.5'})
    assert lot_rows == []
    assert summary['export_counts']['lot_disposals'] == 0


@pytest.mark.parametrize('taxable_after_withdrawal', [True, False])
def test_mixed_eth2_exit_preserves_principal_transfer_and_reward_breakdown(
        database: DBHandler,
        tmp_path: Path,
        taxable_after_withdrawal: bool,
) -> None:
    """Mixed ETH2 exit (32 principal + 1 reward at 2000 USD) preserves separate principal transfer
    and reward breakdown rows in both taxable and non-taxable staking modes, matching summary
    counts and grand totals."""
    recv_id, _dep_id, exit_id = _run_eth2_exit(
        database,
        deposit_amount='32',
        exit_amount='33',
        exit_price='2000',
        taxable_after_withdrawal=taxable_after_withdrawal,
    )
    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},  # noqa: E501
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, sum_rows = parsed[PnlExportFile.SUMMARY]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers']
    exit_acq = [row for row in acq_rows if row['event_id'] == str(exit_id)]
    spend_row = next(r for r in exit_acq if r['direction'] == 'spend')
    transfer_in_row = next(
        r for r in exit_acq if r['direction'] == 'receive' and r['basis_source'] == 'transfer_in'
    )
    _assert_subset(spend_row, {
        'amount': '32',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '32000',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })
    _assert_subset(transfer_in_row, {
        'amount': '32',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '32000',
        'basis_source': 'transfer_in',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })

    if taxable_after_withdrawal:
        grand = next(row for row in sum_rows if row['section'] == 'grand_total')
        assert len(pnl_rows) == summary['export_counts']['pnl_events'] == 1
        _assert_subset(pnl_rows[0], {
            'event_id': str(exit_id),
            'category': 'staking_reward',
            'amount': '1',
            'unit_price_usd': '2000',
            'proceeds_usd': '2000',
            'taxable_pnl_usd': '2000',
            'total_pnl_usd': '2000',
        })
        assert pnl_rows[0]['proceeds_usd'] == grand['proceeds_usd'] == '2000'
        assert len(exit_acq) == 2
    else:
        assert pnl_rows == []
        assert len(exit_acq) == 3
        reward_row = next(
            r for r in exit_acq
            if r['direction'] == 'receive' and r['basis_source'] != 'transfer_in'
        )
        _assert_subset(reward_row, {
            'amount': '1',
            'basis_per_unit_usd': '2000',
            'total_basis_usd': '2000',
            'basis_source': 'price_oracle',
            'lot_ids': str(exit_id),
            'rule_applied': 'built_in',
        })


def test_paired_swap_fee_overrides_fee_rule_and_reconciles_under_non_terminating_rate(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Uncapitalized paired swap fee ignores standalone fee rules (`rule_applied=built_in`
    matching `rules_and_settings.csv`), deducts full proceeds on top of cost basis, and reconciles
    exact Decimal sums even under non-terminating rates."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    # Deliberately configure TRADE/FEE as non-taxable: `_price_swap` must override it.
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.FEE,
        taxable=False, count_cost_basis_pnl=False, count_entire_amount_spend=False,
    )
    t_old = Timestamp(JAN_01_2024 - 400 * DAY)
    t_recent = Timestamp(JAN_01_2024 - 10 * DAY)
    tx_swap = make_evm_tx_hash()

    _, _, _, out_id, _in_id, fee_id = _run_usd_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        taxfree_after_period=365 * DAY,
        events=[
            make_evm_event(t_old, HistoryEventType.RECEIVE, amount='0.7', asset=A_ETH),
            make_evm_event(t_recent, HistoryEventType.RECEIVE, amount='0.3', asset=A_ETH),
            make_evm_event(t_recent, HistoryEventType.RECEIVE, amount='1', asset=A_BTC),
            make_evm_event(JAN_10_2024, HistoryEventType.TRADE, amount='1', event_subtype=HistoryEventSubType.SPEND, asset=A_BTC, tx_ref=tx_swap, sequence_index=0),  # noqa: E501
            make_evm_event(JAN_10_2024, HistoryEventType.TRADE, amount='100', event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD, tx_ref=tx_swap, sequence_index=1),  # noqa: E501
            make_evm_event(JAN_10_2024, HistoryEventType.TRADE, amount='1', event_subtype=HistoryEventSubType.FEE, asset=A_ETH, tx_ref=tx_swap, sequence_index=2),  # noqa: E501
        ],
        price_map={
            (A_ETH, t_old): '20',
            (A_ETH, t_recent): '10',
            (A_BTC, t_recent): '50',
            (A_BTC, JAN_10_2024): '100',
            (A_ETH, JAN_10_2024): str(FVal('1000') / FVal('7')),
        },
    )

    fq = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    summary = query_pnl_report_summary(database=database, filter_query=fq)
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.RULES_AND_SETTINGS},
        filter_query=fq,
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, rs_rows = parsed[PnlExportFile.RULES_AND_SETTINGS]

    pnl_by_id = {row['event_id']: row for row in pnl_rows}
    _assert_subset(pnl_by_id[str(out_id)], {
        'rule_applied': 'trade/spend',
        'total_pnl_usd': '50',
    })
    _assert_subset(pnl_by_id[str(fee_id)], {
        'category': 'fee',
        'rule_applied': 'built_in',
        'tax_status': 'mixed',
        'cost_basis_usd': '17',
    })
    # Summary & rules_and_settings attribute only the swap rule, never the overridden fee rule.
    rule_keys = [row['key'] for row in rs_rows if row['section'] == 'rule']
    assert rule_keys == ['trade/spend']
    assert len(summary['applied_rules']) == 1

    fee_lots = [row for row in lot_rows if row['disposal_event_id'] == str(fee_id)]
    assert len(fee_lots) == 2
    _assert_subset(fee_lots[0], {
        'category': 'fee',
        'amount_disposed': '0.7',
        'holding_days': '409',
        'tax_status': 'mixed',
        'cost_basis_usd': '14',
        'total_pnl_usd': '-14',
    })
    assert FVal(fee_lots[0]['taxable_pnl_usd']) == -FVal(fee_lots[0]['proceeds_usd'])
    assert FVal(fee_lots[0]['taxfree_pnl_usd']) == FVal(fee_lots[0]['proceeds_usd']) - FVal('14')
    _assert_subset(fee_lots[1], {
        'category': 'fee',
        'amount_disposed': '0.3',
        'holding_days': '19',
        'tax_status': 'taxable',
        'cost_basis_usd': '3',
        'taxfree_pnl_usd': '0',
    })
    assert abs(FVal(fee_lots[1]['taxable_pnl_usd']) - FVal('-3')) <= FVal('1e-70')
    assert FVal(fee_lots[1]['taxable_pnl_usd']) == FVal(fee_lots[1]['total_pnl_usd'])
    _assert_lot_totals_reconcile(pnl_by_id[str(fee_id)], fee_lots, total_pnl_tol=FVal('1e-70'))


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize(('purchase_at', 'withdrawal_at', 'deposit_at', 'sale_at'), [
    (10, 20, 30, 40), (30, 40, 10, 20),
])
def test_export_provisional_transfer(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
        purchase_at: int,
        withdrawal_at: int,
        deposit_at: int,
        sale_at: int,
) -> None:
    """A filtered export must still trace the purchase across a match and a checkpoint."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    withdrawal, = asset_movement(
        at=withdrawal_at, location=LOCATION_KRAKEN, location_label='kraken',
        subtype=HistoryEventSubType.SPEND, asset=A_ETH, amount='6',
    )
    deposit = evm_event(at=deposit_at, amount='6', event_type=HistoryEventType.RECEIVE)
    with database.user_write() as cursor:
        events = DBHistoryEvents(database)
        receipt = events.add_history_event(cursor, history_event(
            at=purchase_at, location=LOCATION_KRAKEN, location_label='kraken',
            event_type=HistoryEventType.RECEIVE, amount='10',
        ))
        withdrawal.identifier = events.add_history_event(cursor, withdrawal)
        deposit.identifier = events.add_history_event(cursor, deposit)
        sale = events.add_history_event(cursor, evm_event(
            at=sale_at, amount='4', event_type=HistoryEventType.SPEND,
        ))
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None,
        matched_event=deposit, is_deposit=False,
    )
    prices = {(A_ETH, ts(sale_at)): '7.5'}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _run_usd_cost_basis(
            database, [], prices, method, wallet_based_cost_tracking=True,
            auto_create_profit_events=False,
        )
        # A reverse-dated match has no safe checkpoint until the withdrawal is processed.
        if withdrawal_at < sale_at:
            with database.conn.read_ctx() as cursor:
                assert cursor.execute(
                    'SELECT COUNT(*) FROM cost_basis_checkpoints WHERE timestamp BETWEEN ? AND ?',
                    (ts(withdrawal_at) * 1000, ts(sale_at) * 1000),
                ).fetchone()[0] > 0

        for price, expected in ((None, '30'), ('0', '30'), ('5', '10')):
            if price is not None:
                prices[A_ETH, ts(purchase_at)] = price
            incremental = None
            for earliest in (ts(sale_at) if price is None else ts(purchase_at), 0):
                with database.user_write() as cursor:
                    mark_stale_from_ts(
                        cursor, TimestampMS(earliest * 1000), include_balances=False,
                    )
                run_cost_basis(database, price_map=prices)
                parsed = _export_and_parse(
                    database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
                    filter_query=HistoryEventFilterQuery.make(
                        from_ts=ts(sale_at), to_ts=ts(sale_at),
                    ),
                )
                _, (disposal,) = parsed[PnlExportFile.PNL_EVENTS]
                _, (lot,) = parsed[PnlExportFile.LOT_DISPOSALS]
                assert disposal['event_id'] == lot['disposal_event_id'] == str(sale)
                assert disposal['total_pnl_usd'] == lot['total_pnl_usd'] == expected
                pooled = method == CostBasisMethod.ACB
                status = 'provisional_pool' if pooled else 'provisional'
                assert disposal['basis_status'] == lot['basis_status'] == (
                    status if price is None else ''
                )
                assert disposal['unpriced_basis_amount'] == (
                    '4' if price is None and not pooled else ''
                )
                assert disposal['unpriced_basis_event_ids'] == (
                    str(receipt) if price is None and not pooled else ''
                )
                with database.conn.read_ctx() as cursor:
                    remaining = dict(cursor.execute(
                        'SELECT event_identifier, post_spend_basis_remaining '
                        'FROM event_cost_basis WHERE event_identifier IN (?, ?)',
                        (withdrawal.identifier, sale),
                    ))
                sender, wallet = remaining[withdrawal.identifier], remaining[sale]
                assert FVal(sender) == (20 if price == '5' else 0)
                assert FVal(wallet).is_close(10 if price == '5' else 0, max_diff='1e-70')
                if earliest != 0:
                    incremental = (parsed, sender, wallet)
                else:
                    assert (parsed, sender, wallet) == incremental


@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize(('swap_price', 'fee_price', 'include_fees', 'gain', 'provisional'), [
    (None, None, True, '30', True),
    (None, '2', True, '28', True),
    ('10', None, True, '20', True),
    ('10', None, False, '20', False),
    ('10', '0', True, '20', False),
    ('10', '2', True, '18', False),
])
def test_provisional_swap_basis(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
        swap_price: str | None,
        fee_price: str | None,
        include_fees: bool,
        gain: str,
        provisional: bool,
) -> None:
    """Only prices used for the acquired ETH count, even if the original BTC had no quote."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    *_, receipt, _, sale = _run_usd_cost_basis(
        database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_BTC),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_GRT),
            *make_swap_events(
                JAN_10_2024, spend=(A_BTC, '1'), receive=(A_ETH, '1'), fee=(A_GRT, '1'),
            ),
            make_evm_event(DEC_31_2024, HistoryEventType.SPEND),
        ], {
            (A_GRT, JAN_01_2024): '2',
            (A_BTC, JAN_10_2024): swap_price,
            (A_GRT, JAN_10_2024): fee_price,
            (A_ETH, DEC_31_2024): '30',
        }, method, include_fees_in_cost_basis=include_fees, auto_create_profit_events=False,
    )
    parsed = _export_and_parse(
        database, tmp_path, (PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS),
        filter_query=HistoryEventFilterQuery.make(from_ts=DEC_31_2024),
    )
    _, (disposal,) = parsed[PnlExportFile.PNL_EVENTS]
    if method == CostBasisMethod.FRANCE:
        # The unpriced BTC acquisition affects the whole portfolio even after the swap.
        assert disposal['tax_status'] == 'unpriced'
        assert disposal['total_pnl_eur'] == disposal['cost_basis_eur'] == ''
        assert parsed[PnlExportFile.LOT_DISPOSALS][1] == []
        return
    _, (lot,) = parsed[PnlExportFile.LOT_DISPOSALS]
    assert disposal['event_id'] == lot['disposal_event_id'] == str(sale)
    if method == CostBasisMethod.UK and include_fees and fee_price:
        gain = str(FVal(gain) + FVal(fee_price) / 2)  # Only half the fee goes to the acquisition.
    assert disposal['total_pnl_usd'] == lot['total_pnl_usd'] == gain
    pooled = method.uses_average_cost
    status = 'provisional_pool' if pooled else 'provisional'
    assert disposal['basis_status'] == lot['basis_status'] == (status if provisional else '')
    assert disposal['unpriced_basis_amount'] == ('1' if provisional and not pooled else '')
    assert disposal['unpriced_basis_event_ids'] == (
        str(receipt) if provisional and not pooled else ''
    )


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_provisional_swap_fee_in_batch(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
) -> None:
    """Only the first of two swaps paid the unpriced fee. Backfilling it clears the warning."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    prices = {
        (A_BTC, JAN_01_2024): '10', (A_GRT, JAN_01_2024): '2',
        (A_BTC, JAN_10_2024): '10', (A_ETH, DEC_31_2024): '30', (A_USDC, DEC_31_2024): '1',
    }
    *_, sale, other = _run_usd_cost_basis(
        database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, amount='2', asset=A_BTC),
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, asset=A_GRT),
            *make_swap_events(
                JAN_10_2024, spend=(A_BTC, '1'), receive=(A_ETH, '1'), fee=(A_GRT, '1'),
                tx_ref=(tx_hash := make_evm_tx_hash()),
            ),
            *make_swap_events(
                JAN_10_2024, spend=(A_BTC, '1'), receive=(A_USDC, '10'),
                tx_ref=tx_hash, sequence_start=3,
            ),
            make_evm_event(DEC_31_2024, HistoryEventType.SPEND),
            make_evm_event(DEC_31_2024, HistoryEventType.SPEND, amount='10', asset=A_USDC),
        ], prices, method, include_fees_in_cost_basis=True, auto_create_profit_events=False,
    )
    for corrected in (False, True):
        if corrected:
            prices[A_GRT, JAN_10_2024] = '2'
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(JAN_10_2024 * 1000), include_balances=False)
            run_cost_basis(database, price_map=prices)
        _, rows = _export_and_parse(
            database, tmp_path, (PnlExportFile.PNL_EVENTS,),
            filter_query=HistoryEventFilterQuery.make(from_ts=DEC_31_2024),
        )[PnlExportFile.PNL_EVENTS]
        status = 'provisional_pool' if method == CostBasisMethod.ACB else 'provisional'
        assert {
            int(row['event_id']): (row['total_pnl_usd'], row['basis_status']) for row in rows
        } == {sale: ('18', '') if corrected else ('20', status), other: ('0', '')}


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO,
])
def test_provisional_disposal_mixed_lots(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
) -> None:
    """A missing quote, a known zero price and a shortfall require distinct evidence."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    missing, priced, known_zero, sale = _run_usd_cost_basis(
        database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='3'),
            make_evm_event(FEB_15_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(DEC_31_2024, HistoryEventType.SPEND, amount='7'),
        ], {
            (A_ETH, JAN_10_2024): '5', (A_ETH, FEB_15_2024): '0', (A_ETH, DEC_31_2024): '10',
        }, method,
    )
    for kind in (PnlExportFile.LOT_DISPOSALS, PnlExportFile.PNL_EVENTS):
        _, rows = _export_and_parse(
            database, tmp_path, [kind],
            filter_query=HistoryEventFilterQuery.make(from_ts=DEC_31_2024),
        )[kind]
        if kind == PnlExportFile.PNL_EVENTS:
            assert len(rows) == 1
            _assert_subset(rows[0], {
                'event_id': str(sale), 'total_pnl_usd': '55', 'basis_status': 'provisional',
                'unpriced_basis_amount': '2', 'unpriced_basis_event_ids': str(missing),
            })
        else:
            assert {row['acquired_event_id']: row['basis_status'] for row in rows} == {
                str(missing): 'provisional', str(priced): '', str(known_zero): '',
                'missing_lot': '',
            }


def test_provisional_pool_ends_at_depletion(database: DBHandler, tmp_path: Path) -> None:
    """The first priced lot also uses the unpriced receipt in its average."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database,
        [
            make_evm_event(at, kind, amount='1') for at, kind in (
                (JAN_01_2024, HistoryEventType.RECEIVE),
                (JAN_10_2024, HistoryEventType.RECEIVE),
                (FEB_15_2024, HistoryEventType.SPEND),
                (MAR_20_2024, HistoryEventType.SPEND),
                (JUN_01_2024, HistoryEventType.RECEIVE),
                (DEC_31_2024, HistoryEventType.SPEND),
            )
        ], {
            (A_ETH, JAN_01_2024): '10', (A_ETH, FEB_15_2024): '20', (A_ETH, MAR_20_2024): '20',
            (A_ETH, JUN_01_2024): '10', (A_ETH, DEC_31_2024): '20',
        }, CostBasisMethod.ACB,
    )
    _, rows = _export_and_parse(
        database, tmp_path, [PnlExportFile.PNL_EVENTS],
        filter_query=HistoryEventFilterQuery.make(from_ts=FEB_15_2024),
    )[PnlExportFile.PNL_EVENTS]
    assert [(row['total_pnl_usd'], row['basis_status']) for row in rows] == [
        ('15', 'provisional_pool'), ('15', 'provisional_pool'), ('10', ''),
    ]


@pytest.mark.parametrize('covered', [True, False])
def test_provisional_exit_reward(database: DBHandler, tmp_path: Path, covered: bool) -> None:
    """Principal can share an acquisition ID with the unpriced reward on an uncovered exit."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    *_, exit_id = _run_eth2_exit(
        database, deposit_amount='32' if covered else '0', exit_amount='33', exit_price=None,
        taxfree_after_period=-1, holding_period_enabled=True,
    )
    sale_id, = run_cost_basis(
        database, [make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='33')],
        price_map={(A_ETH, MAR_20_2024): '3000'},
    )
    parsed = _export_and_parse(
        database, tmp_path, [PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS],
        filter_query=HistoryEventFilterQuery.make(from_ts=MAR_20_2024),
    )
    _, (sale,) = parsed[PnlExportFile.PNL_EVENTS]
    _, lots = parsed[PnlExportFile.LOT_DISPOSALS]
    assert sale['basis_status'] == ('provisional' if covered else 'provisional_shared')
    assert sale['unpriced_basis_amount'] == ('1' if covered else '')
    assert sale['unpriced_basis_event_ids'] == str(exit_id)
    assert [row['basis_status'] for row in lots] == (
        ['', 'provisional'] if covered else ['provisional_shared', 'provisional_shared']
    )
    # The unpriced reward has a known acquisition date even when it shares its
    # ID and zero basis with the missing principal.
    expected = ['short_term' if covered else 'unclassified', 'short_term']
    assert [row['holding_period'] for row in lots] == expected
    detail = query_events_cost_basis(database, [sale_id])['entries'][str(sale_id)][0]['lots']
    assert [row['holding_period'] for row in detail] == expected
    assert sale['short_term_gain_usd'] == ('67000' if covered else '3000')


def test_zero_cost_acquisition_surfaces_acquired_basis_source_and_data_issue(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """When an acquisition had no historical price (`zero_cost`), `lot_disposals.csv` exposes
    `acquired_basis_source=zero_cost` and `acquisitions_and_transfers.csv` flags `missing_price`."""  # noqa: E501
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy_id, sell_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): None, (A_ETH, FEB_15_2024): '2500'},
    )
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.LOT_DISPOSALS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},  # noqa: E501
    )
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert len(lot_rows) == 1
    _assert_subset(lot_rows[0], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(buy_id),
        'acquired_basis_source': 'zero_cost',
        'cost_basis_usd': '0',
        'total_pnl_usd': '2500',
    })
    assert len(acq_rows) == 1
    _assert_subset(acq_rows[0], {
        'event_id': str(buy_id),
        'basis_source': 'zero_cost',
        'data_issues': 'missing_price',
    })


def test_expense_only_crypto_spend_excluded_from_lot_disposals_and_taxable(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Expense-only crypto spends (`count_cost_basis_pnl=False`) and fiat fees recognize $0
    disposal proceeds (keeping valuation in `unit_price` and `expense`) across both
    `pnl_events.csv` and `summary.csv`, satisfy `proceeds - cost_basis - expense == total_pnl`,
    and emit zero rows in `lot_disposals.csv`."""
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.PAYMENT,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    t_old = Timestamp(JAN_01_2024 - 400 * DAY)
    fiat_fee_ts = Timestamp(FEB_15_2024 + DAY)
    fiat_fee = HistoryEvent(
        group_identifier='fiat-fee',
        sequence_index=0,
        timestamp=TimestampMS(fiat_fee_ts * 1000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USD,
        amount=FVal('50'),
    )
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(t_old, HistoryEventType.RECEIVE, amount='1.5'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, amount='1', event_subtype=HistoryEventSubType.PAYMENT),  # noqa: E501
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1', event_subtype=HistoryEventSubType.PAYMENT),  # noqa: E501
            fiat_fee,
        ],
        price_map={
            (A_ETH, t_old): '1000',
            (A_ETH, JAN_10_2024): '2000',
            (A_ETH, FEB_15_2024): '2500',
            (A_USD, fiat_fee_ts): '1',
        },
        taxfree_after_period=365 * DAY,
    )

    fq = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    summary = query_pnl_report_summary(database=database, filter_query=fq)
    parsed = _export_and_parse(
        database, tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY},
        filter_query=fq,
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, summary_rows = parsed[PnlExportFile.SUMMARY]

    assert len(pnl_rows) == 3
    _assert_subset(pnl_rows[0], {
        'tax_status': 'taxable',
        'unit_price_usd': '2000',
        'proceeds_usd': '0',
        'basis_consumed_usd': '1000',
        'cost_basis_usd': '0',
        'expense_usd': '2000',
        'taxable_pnl_usd': '-2000',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '-2000',
    })
    _assert_subset(pnl_rows[1], {
        'tax_status': 'taxable',
        'unit_price_usd': '2500',
        'proceeds_usd': '0',
        'basis_consumed_usd': '500',
        'cost_basis_usd': '0',
        'expense_usd': '2500',
        'taxable_pnl_usd': '-2500',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '-2500',
    })
    _assert_subset(pnl_rows[2], {
        'category': 'fee',
        'asset_symbol': 'USD',
        'tax_status': 'taxable',
        'unit_price_usd': '1',
        'proceeds_usd': '0',
        'basis_consumed_usd': '0',
        'cost_basis_usd': '0',
        'expense_usd': '50',
        'taxable_pnl_usd': '-50',
        'taxfree_pnl_usd': '0',
        'total_pnl_usd': '-50',
    })
    for row in pnl_rows:
        assert (
            FVal(row['proceeds_usd']) - FVal(row['cost_basis_usd']) - FVal(row['expense_usd']) ==
            FVal(row['total_pnl_usd'])
        )
    grand_total = next(r for r in summary_rows if r['section'] == 'grand_total')
    assert grand_total['proceeds_usd'] == '0'
    assert grand_total['basis_consumed_usd'] == '1500'
    assert grand_total['total_pnl_usd'] == '-4550'
    assert all(r['proceeds_usd'] == '0' for r in summary_rows)
    assert summary['totals']['proceeds'] == '0'
    assert lot_rows == []
    assert summary['export_counts']['lot_disposals'] == 0


def test_export_uses_single_read_transaction(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """All summary, event, acquisition, and settings reads execute in one read transaction."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '2000'},
    )

    read_ctx_calls = 0
    original_read_ctx = database.conn.read_ctx

    def counting_read_ctx() -> Any:
        nonlocal read_ctx_calls
        read_ctx_calls += 1
        return original_read_ctx()

    with patch.object(database.conn, 'read_ctx', side_effect=counting_read_ctx):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            files=set(PnlExportFile),
            directory_path=tmp_path,
        )

    assert read_ctx_calls == 1


def test_year_end_subsecond_timestamps_included_in_period_and_excluded_from_next(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Events at 23:59:59.000/.500/.999 belong to the ending year in both summary and export,
    preserve stored milliseconds in UTC timestamp columns while keeping `YYYY-MM-DD` date columns,
    and 00:00:00.000 of the next year belongs exclusively to the next year."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    next_year_start = Timestamp(DEC_31_2024 + 1)  # 2025-01-01T00:00:00Z
    dec31_ms_000 = TimestampMS(DEC_31_2024 * 1000)
    dec31_ms_500 = TimestampMS(DEC_31_2024 * 1000 + 500)
    dec31_ms_999 = TimestampMS(DEC_31_2024 * 1000 + 999)
    jan01_next_ms_000 = TimestampMS(next_year_start * 1000)

    ev_buy = make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='10')
    ev_buy.timestamp = TimestampMS(JAN_10_2024 * 1000 + 5)
    ev_000 = make_evm_event(DEC_31_2024, HistoryEventType.SPEND, amount='1', sequence_index=0)
    ev_500 = make_evm_event(DEC_31_2024, HistoryEventType.SPEND, amount='1', sequence_index=1)
    ev_999 = make_evm_event(DEC_31_2024, HistoryEventType.SPEND, amount='1', sequence_index=2)
    ev_next = make_evm_event(next_year_start, HistoryEventType.SPEND, amount='1', sequence_index=0)
    ev_000.timestamp = dec31_ms_000
    ev_500.timestamp = dec31_ms_500
    ev_999.timestamp = dec31_ms_999
    ev_next.timestamp = jan01_next_ms_000

    id_buy, id_000, id_500, id_999, id_next = _run_usd_cost_basis(
        database=database,
        events=[ev_buy, ev_000, ev_500, ev_999, ev_next],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, DEC_31_2024): '2000',
            (A_ETH, next_year_start): '3000',
        },
    )

    fq_2024 = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    fq_2025 = HistoryEventFilterQuery.make(from_ts=next_year_start)
    summary_2024 = query_pnl_report_summary(database=database, filter_query=fq_2024)
    summary_2025 = query_pnl_report_summary(database=database, filter_query=fq_2025)
    parsed_2024 = _export_and_parse(
        database,
        tmp_path / '2024',
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},  # noqa: E501
        filter_query=fq_2024,
    )
    parsed_2025 = _export_and_parse(database, tmp_path / '2025', {PnlExportFile.PNL_EVENTS}, filter_query=fq_2025)  # noqa: E501

    pnl_2024 = parsed_2024[PnlExportFile.PNL_EVENTS][1]
    lots_2024 = parsed_2024[PnlExportFile.LOT_DISPOSALS][1]
    acq_2024 = parsed_2024[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1]

    assert [r['event_id'] for r in pnl_2024] == [str(id_000), str(id_500), str(id_999)]
    expected_dec31_ts = [
        '2024-12-31T23:59:59.000Z',
        '2024-12-31T23:59:59.500Z',
        '2024-12-31T23:59:59.999Z',
    ]
    assert expected_dec31_ts == sorted(expected_dec31_ts)
    assert [r['timestamp_utc'] for r in pnl_2024] == expected_dec31_ts
    assert [r['date'] for r in pnl_2024] == ['2024-12-31', '2024-12-31', '2024-12-31']
    assert [r['disposal_timestamp_utc'] for r in lots_2024] == expected_dec31_ts
    assert [r['disposal_date'] for r in lots_2024] == ['2024-12-31', '2024-12-31', '2024-12-31']
    assert [r['acquired_timestamp_utc'] for r in lots_2024] == ['2024-01-10T00:00:00.005Z'] * 3
    assert [r['acquired_date'] for r in lots_2024] == ['2024-01-10'] * 3
    assert acq_2024[0]['timestamp_utc'] == '2024-01-10T00:00:00.005Z'
    assert acq_2024[0]['date'] == '2024-01-10'
    assert summary_2024['export_counts']['pnl_events'] == 3
    assert summary_2024['totals']['total_pnl'] == '3000'
    assert [r['event_id'] for r in parsed_2025[PnlExportFile.PNL_EVENTS][1]] == [str(id_next)]
    assert parsed_2025[PnlExportFile.PNL_EVENTS][1][0]['timestamp_utc'] == '2025-01-01T00:00:00.000Z'  # noqa: E501
    assert summary_2025['export_counts']['pnl_events'] == 1
    assert summary_2025['totals']['total_pnl'] == '2000'

    # When the origin acquisition event is unavailable, fall back to the lot's stored seconds.
    # Clear the stale marker written by the delete trigger so the fallback path can be exported.
    with database.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM history_events WHERE identifier = ?', (id_buy,))
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.STALE_COST_BASIS_FROM_TS.value,),
        )
    parsed_fallback = _export_and_parse(
        database,
        tmp_path / '2024_fallback',
        {PnlExportFile.LOT_DISPOSALS},
        filter_query=fq_2024,
    )
    lots_fallback = parsed_fallback[PnlExportFile.LOT_DISPOSALS][1]
    assert [r['acquired_timestamp_utc'] for r in lots_fallback] == ['2024-01-10T00:00:00.000Z'] * 3
    assert [r['acquired_date'] for r in lots_fallback] == ['2024-01-10'] * 3


def test_directory_mode_atomic_and_non_overwriting(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Mid-write errors in directory mode leave prior exports intact and remove staging dirs,
    and subsequent exports publish into fresh subdirectories without mixing files."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '2000'},
    )
    fq = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    first = export_pnl_report(
        database=database,
        filter_query=fq,
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY},
        directory_path=tmp_path,
    )
    first_dir = first.paths[0].parent
    assert first_dir == tmp_path / 'rotki_pnl_2024_usd_fifo'
    original_contents = {p.name: p.read_text(encoding='utf-8') for p in first.paths}

    # Fail on the second file write during a retry into the same root directory
    call_count = 0
    real_write = export_pnl_report.__globals__['_write_csv_path']

    def fail_on_second(path: Path, file_kind: PnlExportFile, ctx: Any) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise OSError('simulated disk full on summary.csv')
        real_write(path, file_kind, ctx)

    with (
        patch('rotkehlchen.accounting.cost_basis.export._write_csv_path', side_effect=fail_on_second),  # noqa: E501
        pytest.raises(CSVWriteError, match='simulated disk full'),
    ):
        export_pnl_report(
            database=database,
            filter_query=fq,
            files={PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY},
            directory_path=tmp_path,
        )

    # First export is untouched and no temporary staging directory remains
    assert list(tmp_path.iterdir()) == [first_dir]
    assert {p.name: p.read_text(encoding='utf-8') for p in first_dir.iterdir()} == original_contents  # noqa: E501

    # A subsequent single-file export lands in a fresh subdirectory without mixing with first_dir
    second = export_pnl_report(
        database=database,
        filter_query=fq,
        files={PnlExportFile.PNL_EVENTS},
        directory_path=tmp_path,
    )
    assert second.paths == [tmp_path / 'rotki_pnl_2024_usd_fifo_1' / 'pnl_events.csv']
    assert sorted(p.name for p in first_dir.iterdir()) == ['pnl_events.csv', 'summary.csv']


@pytest.mark.parametrize('entire_spend', [False, True])
@pytest.mark.parametrize(
    'method',
    [CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.ACB],
)
def test_exact_lot_reconciliation_under_non_terminating_rates_and_entire_spend(
        database: DBHandler,
        tmp_path: Path,
        entire_spend: bool,
        method: CostBasisMethod,
) -> None:
    """Per-lot sums reconcile with exact zero-ULP Decimal equality against pnl_events.csv across
    FIFO/LIFO/ACB, mixed taxable/tax-free lots, non-terminating rates, and entire-spend fees."""
    subtype = HistoryEventSubType.FEE if entire_spend else HistoryEventSubType.NONE
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        subtype,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=entire_spend,
    )
    t_old = Timestamp(JAN_01_2024 - 400 * DAY)
    t_recent = Timestamp(JAN_01_2024 - 10 * DAY)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(t_old, HistoryEventType.RECEIVE, amount='0.7'),
            make_evm_event(t_recent, HistoryEventType.RECEIVE, amount='0.3'),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND, amount='1', event_subtype=subtype),
        ],
        price_map={
            (A_ETH, t_old): str(FVal('100') / FVal('3')),
            (A_ETH, t_recent): str(FVal('200') / FVal('7')),
            (A_ETH, JAN_10_2024): str(FVal('1000') / FVal('7')),
        },
        method=method,
        taxfree_after_period=365 * DAY,
    )

    fq = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS}, filter_query=fq,  # noqa: E501
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    assert len(pnl_rows) == 1
    assert len(lot_rows) == 2
    assert pnl_rows[0]['tax_status'] == 'mixed'
    if entire_spend:
        assert pnl_rows[0]['category'] == 'fee'
        if method == CostBasisMethod.FIFO:
            assert lot_rows[0]['category'] == 'fee'
            assert lot_rows[0]['holding_days'] == '409'
            assert lot_rows[0]['tax_status'] == 'mixed'
    _assert_lot_totals_reconcile(pnl_rows[0], lot_rows, total_pnl_tol=FVal('1e-70'))


def test_partial_export_pushes_predicates_to_sql_and_scopes_data_issues(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Partial exports push taxability/direction predicates into SQL and scope
    `_load_open_event_data_issues` to exported event IDs while matching `INCOMPLETE_SWAP` legs."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy_id, sell_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '2000'},
    )
    with database.user_write() as write_cursor:
        unrelated_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(FEB_15_2024 + 60),
                HistoryEventType.RECEIVE,
                amount='1',
            ),
            skip_tracking=True,
        )
        assert unrelated_id is not None
        write_cursor.executemany(
            'INSERT INTO data_issues ('
            'kind, location, location_label, protocol, asset, event_identifier, '
            'ts_start, ts_end, severity, state, payload_json, created_at'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [
                (
                    IssueKind.MISSING_PRICE.value, LOCATION_ETHEREUM, TEST_ADDR1, '',
                    A_ETH.identifier, sell_id, FEB_15_2024 * 1000, FEB_15_2024 * 1000,
                    IssueSeverity.WARNING.value, IssueState.OPEN.value, '{}', FEB_15_2024,
                ),
                (
                    IssueKind.MISSING_COST_BASIS.value, LOCATION_ETHEREUM, TEST_ADDR1, '',
                    A_ETH.identifier, unrelated_id, FEB_15_2024 * 1000, FEB_15_2024 * 1000,
                    IssueSeverity.WARNING.value, IssueState.OPEN.value, '{}', FEB_15_2024,
                ),
                (
                    IssueKind.INCOMPLETE_SWAP.value, LOCATION_ETHEREUM, TEST_ADDR1, '',
                    A_ETH.identifier, None, FEB_15_2024 * 1000, FEB_15_2024 * 1000,
                    IssueSeverity.WARNING.value, IssueState.OPEN.value,
                    json.dumps({'present_legs': [{'event_identifier': sell_id}]}),
                    FEB_15_2024,
                ),
            ],
        )

    class _CountingCursor:
        """Proxy counting rows returned from SQLite per executed query."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.queries: list[tuple[str, int]] = []

        def execute(self, sql: str, params: Any = ()) -> list[Any]:
            rows = list(self._inner.execute(sql, params))
            self.queries.append((sql, len(rows)))
            return rows

    with database.conn.read_ctx() as read_cursor:
        narrow_cursor: Any = _CountingCursor(read_cursor)
        assert _load_open_event_data_issues(cursor=narrow_cursor, event_ids={sell_id}) == {
            sell_id: f'{IssueKind.INCOMPLETE_SWAP.value},{IssueKind.MISSING_PRICE.value}',
        }
        # Narrow path filters event_identifier in SQL (returning only 1 event-scoped row,
        # not the unrelated issue) and resolves incomplete swaps via a separate lookup.
        assert len(narrow_cursor.queries) == 2
        assert 'json_each' in narrow_cursor.queries[0][0]
        assert narrow_cursor.queries[0][1] == 1
        assert narrow_cursor.queries[1][1] == 1

        # Broad path (> threshold) and unfiltered path (None) keep a single scan with parity
        broad_ids = {sell_id, *range(10_000, 10_000 + _NARROW_ISSUE_EVENT_ID_LIMIT)}
        broad_cursor: Any = _CountingCursor(read_cursor)
        assert _load_open_event_data_issues(cursor=broad_cursor, event_ids=broad_ids) == {
            sell_id: f'{IssueKind.INCOMPLETE_SWAP.value},{IssueKind.MISSING_PRICE.value}',
        }
        assert len(broad_cursor.queries) == 1
        assert 'json_each' not in broad_cursor.queries[0][0]
        assert _load_open_event_data_issues(cursor=read_cursor, event_ids=None) == {
            sell_id: f'{IssueKind.INCOMPLETE_SWAP.value},{IssueKind.MISSING_PRICE.value}',
            unrelated_id: IssueKind.MISSING_COST_BASIS.value,
        }

    loaded_counts: list[int] = []
    captured_issue_event_ids: list[Collection[int] | None] = []
    real_loader = export_pnl_report.__globals__['load_cost_basis_event_rows']
    real_issue_loader = _load_open_event_data_issues

    def tracking_loader(*args: Any, **kwargs: Any) -> list[Any]:
        rows = real_loader(*args, **kwargs)
        loaded_counts.append(len(rows))
        return rows

    def tracking_issue_loader(cursor: Any, event_ids: Collection[int] | None = None) -> dict[int, str]:  # noqa: E501
        captured_issue_event_ids.append(event_ids)
        return real_issue_loader(cursor=cursor, event_ids=event_ids)

    with (
        patch('rotkehlchen.accounting.cost_basis.export.load_cost_basis_event_rows', side_effect=tracking_loader),  # noqa: E501
        patch('rotkehlchen.accounting.cost_basis.export._load_open_event_data_issues', side_effect=tracking_issue_loader),  # noqa: E501
    ):
        pnl_only = _export_and_parse(database, tmp_path / 'pnl', {PnlExportFile.PNL_EVENTS})
        lot_only = _export_and_parse(database, tmp_path / 'lot', {PnlExportFile.LOT_DISPOSALS})
        acq_only = _export_and_parse(
            database, tmp_path / 'acq', {PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
        )

    # Each partial export loaded only 1 row from SQL (not both rows) and scoped data issues
    assert loaded_counts == [1, 1, 1]
    assert captured_issue_event_ids == [{sell_id}, {buy_id}]
    assert pnl_only[PnlExportFile.PNL_EVENTS][1][0]['event_id'] == str(sell_id)
    assert pnl_only[PnlExportFile.PNL_EVENTS][1][0]['data_issues'] == (
        f'{IssueKind.INCOMPLETE_SWAP.value},{IssueKind.MISSING_PRICE.value}'
    )
    assert lot_only[PnlExportFile.LOT_DISPOSALS][1][0]['disposal_event_id'] == str(sell_id)
    assert acq_only[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1][0]['event_id'] == str(buy_id)
    assert acq_only[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1][0]['data_issues'] == ''


@pytest.mark.parametrize('bad_delimiter', [';;', '\n', '"'])
def test_invalid_persisted_csv_delimiter_rejected_before_writing(
        database: DBHandler,
        tmp_path: Path,
        bad_delimiter: str,
) -> None:
    """An invalid persisted csv_export_delimiter raises InputError before touching disk."""
    _run_usd_cost_basis(database=database, events=[], price_map={})
    with database.user_write() as write_cursor:
        write_cursor.execute(
            "INSERT OR REPLACE INTO settings (name, value) VALUES ('csv_export_delimiter', ?)",
            (bad_delimiter,),
        )
    target_dir = tmp_path / 'should_not_be_created'
    with pytest.raises(InputError, match='csv_export_delimiter'):
        export_pnl_report(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            files={PnlExportFile.PNL_EVENTS},
            directory_path=target_dir,
        )
    assert not target_dir.exists()


def test_outdated_cost_basis_version_invalidates_legacy_eth2_rows_before_export(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Profiles materialized before `COST_BASIS_CALCULATION_VERSION` are wiped on invalidation,
    rejected as stale by export, and produce exact ETH2 breakdown once rematerialized."""
    _, _, exit_id = _run_eth2_exit(
        database, deposit_amount='32', exit_amount='33', exit_price='2000',
    )
    # Simulate an outdated ETH2 receive row missing the persisted principal/reward breakdown
    with database.conn.write_ctx() as write_cursor:
        write_cursor.execute(
            "UPDATE event_cost_basis SET lots_consumed_json = NULL "
            "WHERE event_identifier = ? AND direction = 'receive'",
            (exit_id,),
        )
        write_cursor.execute(
            'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
            (
                DBCacheStatic.COST_BASIS_CALCULATION_VERSION.value,
                str(COST_BASIS_CALCULATION_VERSION - 1),
            ),
        )

    database.invalidate_outdated_cost_basis()
    with pytest.raises(StaleCostBasisError, match='stale'):
        export_pnl_report(database=database, filter_query=HistoryEventFilterQuery.make())

    run_cost_basis(
        database=database,
        events=[],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
        },
    )

    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    assert len(pnl_rows) == 1
    _assert_subset(pnl_rows[0], {
        'event_id': str(exit_id),
        'amount': '1',
        'unit_price_usd': '2000',
        'proceeds_usd': '2000',
    })


def test_eth2_exit_uncovered_principal_preserves_per_lot_basis_source(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """When an ETH2 exit has uncovered principal (31 ETH recorded principal, 33 ETH exit),
    a subsequent sale preserves `acquired_basis_source=zero_cost` for the 1 ETH uncovered
    principal lot and `acquired_basis_source=price_oracle` for the 1 ETH reward lot."""
    _setup_eth2_validator(database, validator_index=77)
    add_accounting_rule(database, HistoryEventType.SPEND)
    recv_id, _dep_id, exit_id, sell_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, amount='31'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=77,
                sequence_index=0,
                timestamp=TimestampMS(JAN_10_2024 * 1000),
                amount=FVal('31'),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=77,
                timestamp=TimestampMS(FEB_15_2024 * 1000),
                amount=FVal('33'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
            make_evm_event(MAR_20_2024, HistoryEventType.SPEND, amount='33'),
        ],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_ETH, MAR_20_2024): '3000',
        },
        eth_staking_taxable_after_withdrawal_enabled=True,
    )

    parsed = _export_and_parse(database, tmp_path, {PnlExportFile.LOT_DISPOSALS})
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    assert len(lot_rows) == 3, f'ids={(recv_id, exit_id, sell_id)} rows={lot_rows}'

    _assert_subset(lot_rows[0], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(recv_id),
        'amount_disposed': '31',
        'basis_per_unit_usd': '1000',
        'acquired_basis_source': 'price_oracle',
    })
    _assert_subset(lot_rows[1], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(exit_id),
        'amount_disposed': '1',
        'basis_per_unit_usd': '0',
        'acquired_basis_source': 'zero_cost',
    })
    _assert_subset(lot_rows[2], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(exit_id),
        'amount_disposed': '1',
        'basis_per_unit_usd': '2000',
        'acquired_basis_source': 'price_oracle',
    })


def test_end_of_second_boundary_aligned_for_history_events_and_pnl(tmp_path: Path) -> None:
    """`DBTimestampFilter`, `HistoricalBalancesFilterQuery`, `HistoryEventFilterQuery`,
    `HistoryEventsDeletionSchema`, and History Events schemas default to `<= to_ts * 1000`.
    History Events read/export/position/deletion schemas accept an explicit
    `inclusive_end_second=True` opt-in, while PnL schemas and `with_pnl_timestamp_bounds` use
    `< (to_ts + 1) * 1000`."""
    ts_filter = DBTimestampFilter(and_op=True, to_ts=Timestamp(1), scaling_factor=FVal(1000))
    assert ts_filter.prepare() == (['timestamp <= ?'], [Timestamp(1000)])

    hb_query = HistoricalBalancesFilterQuery.make(timestamp=Timestamp(1))
    hb_sql, hb_bindings = hb_query.prepare(with_pagination=False, with_order=False)
    assert 'timestamp <= ?' in hb_sql
    assert hb_bindings == [Timestamp(1000)]
    assert hb_query.unprocessed_where_clause == 'timestamp <= ?'
    assert hb_query.unprocessed_bindings == [1000]

    base_query = HistoryEventFilterQuery.make(to_ts=Timestamp(1))
    assert base_query.timestamp_filter.inclusive_end_second is False
    base_sql, base_bindings = base_query.prepare(with_pagination=False, with_order=False)
    assert 'timestamp <= ?' in base_sql
    assert Timestamp(1000) in base_bindings

    # Existing API schemas preserve exact <= to_ts * 1000 cutoff by default
    for schema, payload in (
        (HistoryEventFilterSchema(), {'to_timestamp': 1}),
        (HistoryEventsDeletionSchema(), {'to_timestamp': 1}),
        (HistoryEventSchema(), {'to_timestamp': 1}),
        (EventGroupPositionSchema(), {'to_timestamp': 1, 'group_identifier': 'g1'}),
        (ExportHistoryEventSchema(), {'to_timestamp': 1, 'directory_path': str(tmp_path)}),
    ):
        exact_query = schema.load(payload)['filter_query']
        assert exact_query.timestamp_filter.inclusive_end_second is False
        exact_sql, exact_bindings = exact_query.prepare(with_pagination=False, with_order=False)
        assert 'timestamp <= ?' in exact_sql
        assert Timestamp(1000) in exact_bindings

    # Explicit opt-in aligns History Events table, export, group position, and deletion with PnL
    for schema, payload in (
        (HistoryEventSchema(), {'to_timestamp': 1, 'inclusive_end_second': True}),
        (HistoryEventsDeletionSchema(), {'to_timestamp': 1, 'inclusive_end_second': True}),
        (
            EventGroupPositionSchema(),
            {'to_timestamp': 1, 'group_identifier': 'g1', 'inclusive_end_second': True},
        ),
        (
            ExportHistoryEventSchema(),
            {'to_timestamp': 1, 'directory_path': str(tmp_path), 'inclusive_end_second': True},
        ),
        (RealizedPnlSchema(), {'to_timestamp': 1}),
        (PnlReportSummarySchema(), {'to_timestamp': 1}),
        (PnlReportExportSchema(), {'to_timestamp': 1}),
    ):
        api_query = schema.load(payload)['filter_query']
        assert api_query.timestamp_filter.inclusive_end_second is True
        api_sql, api_bindings = api_query.prepare(with_pagination=False, with_order=False)
        assert 'timestamp < ?' in api_sql
        assert Timestamp(2000) in api_bindings

    # inclusive_end_second alone is not a filter for deletion (prevents accidental mass deletion)
    with pytest.raises(ValidationError) as del_exc:
        HistoryEventsDeletionSchema().load({'inclusive_end_second': True})
    assert 'identifiers' in del_exc.value.messages

    pnl_query = with_pnl_timestamp_bounds(base_query)
    assert pnl_query.timestamp_filter.inclusive_end_second is True
    pnl_sql, pnl_bindings = pnl_query.prepare(with_pagination=False, with_order=False)
    assert 'timestamp < ?' in pnl_sql
    assert Timestamp(2000) in pnl_bindings

    # SQLite signed 64-bit millisecond bounds are enforced before building queries
    max_sec = ((1 << 63) - 1) // 1000  # 9223372036854775
    for schema, payload in (
        (PnlReportExportSchema(), {'to_timestamp': max_sec}),
        (HistoryEventSchema(), {'to_timestamp': max_sec, 'inclusive_end_second': True}),
        (HistoryEventsDeletionSchema(), {'to_timestamp': max_sec, 'inclusive_end_second': True}),
        (
            ExportHistoryEventSchema(),
            {'to_timestamp': max_sec, 'directory_path': str(tmp_path), 'inclusive_end_second': True},  # noqa: E501
        ),
    ):
        with pytest.raises(ValidationError) as exc_info:
            schema.load(payload)
        assert 'to_timestamp' in exc_info.value.messages
    assert PnlReportExportSchema().load({'to_timestamp': max_sec - 1})['filter_query'].timestamp_filter.to_ts == Timestamp(max_sec - 1)  # noqa: E501

    with pytest.raises(ValidationError) as exc_info:
        PnlReportExportSchema().load({'from_timestamp': max_sec + 1})
    assert 'from_timestamp' in exc_info.value.messages
    # Non-inclusive end second allows max_sec but rejects max_sec + 1
    for schema in (HistoryEventsDeletionSchema(), HistoryEventSchema()):
        assert schema.load({'to_timestamp': max_sec})['filter_query'].timestamp_filter.to_ts == Timestamp(max_sec)  # noqa: E501
        with pytest.raises(ValidationError) as exc_info:
            schema.load({'to_timestamp': max_sec + 1})
        assert 'to_timestamp' in exc_info.value.messages


def test_filter_scope_records_tx_refs_and_nested_location_label_values(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """`filter_scope` records concrete byte values for `tx_refs`, expands nested location and
    address filters, and JSON-encodes string filter values so distinct selections never collide."""
    tx_hash_a = make_evm_tx_hash()
    tx_hash_b = make_evm_tx_hash()
    fq_a = HistoryEventWithTxRefFilterQuery.make(tx_refs=[tx_hash_a])
    fq_b = HistoryEventWithTxRefFilterQuery.make(tx_refs=[tx_hash_b])
    scope_a = _format_filter_scope(fq_a)
    scope_b = _format_filter_scope(fq_b)
    assert 'DBMultiBytesFilter' not in scope_a
    assert f'tx_ref=0x{bytes(tx_hash_a).hex()}' in scope_a
    assert f'tx_ref=0x{bytes(tx_hash_b).hex()}' in scope_b
    assert scope_a != scope_b

    fq_label = HistoryEventWithTxRefFilterQuery.make(location_labels=[TEST_ADDR1])
    label_scope = _format_filter_scope(fq_label)
    assert 'DBNestedFilter' not in label_scope
    assert f'(location_label=["{TEST_ADDR1}"] OR address=["{TEST_ADDR1}"])' in label_scope

    # String values containing commas must stay distinct from multi-element lists
    fq_single_comma = HistoryEventFilterQuery.make(group_identifiers=['one,two'])
    fq_two_values = HistoryEventFilterQuery.make(group_identifiers=['one', 'two'])
    scope_single = _format_filter_scope(fq_single_comma)
    scope_two = _format_filter_scope(fq_two_values)
    assert scope_single == 'group_identifier=["one,two"]'
    assert scope_two == 'group_identifier=["one","two"]'
    assert scope_single != scope_two

    # Solana signatures must be serialized as base58 (accepted by the API), not 128-char hex
    sol_sig = Signature.from_bytes(bytes(range(1, 65)))
    sol_sig_str = str(sol_sig)
    fq_sol = SolanaEventFilterQuery.make(signatures=[sol_sig], exclude_ignored_assets=True)
    sol_scope = _format_filter_scope(fq_sol)
    assert f'tx_ref={sol_sig_str}' in sol_scope
    assert sol_sig.to_bytes().hex() not in sol_scope
    # Round-tripping the recorded tx_ref back through PnlReportExportSchema succeeds
    reloaded = PnlReportExportSchema().load({'tx_refs': [sol_sig_str]})['filter_query']
    assert _format_filter_scope(reloaded) == sol_scope

    # exclude_ignored_assets=True vs False must emit distinct filter_scope values
    scope_excl = _format_filter_scope(
        PnlReportExportSchema().load({'exclude_ignored_assets': True})['filter_query'],
    )
    scope_incl = _format_filter_scope(
        PnlReportExportSchema().load({'exclude_ignored_assets': False})['filter_query'],
    )
    assert scope_excl == 'exclude_ignored_assets=true'
    assert scope_incl == 'all_events'
    assert scope_excl != scope_incl

    # End-to-end check in rules_and_settings.csv (location, asset, and tx_ref constraints)
    _run_usd_cost_basis(
        database=database,
        events=[make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1')],
        price_map={(A_ETH, JAN_10_2024): '2000'},
    )
    filtered_fq = HistoryEventWithTxRefFilterQuery.make(
        from_ts=JAN_01_2024,
        to_ts=DEC_31_2024,
        location=LOCATION_ETHEREUM,
        assets=(A_ETH,),
        tx_refs=[tx_hash_a],
    )
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.RULES_AND_SETTINGS},
        filter_query=filtered_fq,
    )
    _, rules_rows = parsed[PnlExportFile.RULES_AND_SETTINGS]
    scope_row = next(r for r in rules_rows if r['section'] == 'metadata' and r['key'] == 'filter_scope')  # noqa: E501
    assert 'location=ethereum (exact)' in scope_row['value']
    assert f'asset={A_ETH.identifier}' in scope_row['value']
    assert f'tx_ref=0x{bytes(tx_hash_a).hex()}' in scope_row['value']


def test_zip_export_streams_past_zip64_limit(
        database: DBHandler,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streamed CSV members enable `force_zip64=True` so exports crossing `ZIP64_LIMIT` do not
    raise `RuntimeError` when closing the member stream."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={(A_ETH, JAN_10_2024): '2000', (A_ETH, FEB_15_2024): '2500'},
    )
    monkeypatch.setattr(zipfile, 'ZIP64_LIMIT', 64)
    result = export_pnl_report(
        database=database,
        filter_query=HistoryEventFilterQuery.make(),
        files={PnlExportFile.PNL_EVENTS, PnlExportFile.SUMMARY},
        directory_path=None,
    )
    assert result.download_path is not None
    try:
        with zipfile.ZipFile(result.download_path, 'r') as archive:
            assert set(archive.namelist()) == {'pnl_events.csv', 'summary.csv'}
            assert len(archive.read('pnl_events.csv')) > 64
    finally:
        shutil.rmtree(result.download_path.parent, ignore_errors=True)


def test_eth2_nontaxable_slashing_splits_principal_transfer_and_loss(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """With withdrawal taxation disabled, a 32 ETH deposit and 30 ETH exit exports the 30 ETH
    surviving principal at $30,000 transferred basis and the 2 ETH non-taxable loss at $2,000
    basis separately, matching `export_counts`."""
    recv_id, _dep_id, exit_id = _run_eth2_exit(
        database,
        deposit_amount='32',
        exit_amount='30',
        exit_price='2000',
        taxable_after_withdrawal=False,
        validator_index=89,
    )

    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert len(pnl_rows) == 0
    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers']

    exit_acq = [r for r in acq_rows if r['event_id'] == str(exit_id)]
    assert len(exit_acq) == 3
    spend_rows = [r for r in exit_acq if r['direction'] == 'spend']
    recv_rows = [r for r in exit_acq if r['direction'] == 'receive']
    assert len(spend_rows) == 2
    assert len(recv_rows) == 1

    principal_spend = next(r for r in spend_rows if r['amount'] == '30')
    loss_spend = next(r for r in spend_rows if r['amount'] == '2')
    _assert_subset(principal_spend, {
        'movement_type': 'transfer',
        'account_label': 'validator:89',
        'amount': '30',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '30000',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })
    _assert_subset(loss_spend, {
        'movement_type': 'slashing_loss',
        'account_label': 'validator:89',
        'amount': '2',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '2000',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })
    _assert_subset(recv_rows[0], {
        'movement_type': 'transfer',
        'account_label': TEST_ADDR1,
        'amount': '30',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '30000',
        'basis_source': 'transfer_in',
        'lot_ids': str(recv_id),
    })


def test_eth2_validator_identity_and_equal_amount_cleanup_distinction(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Validator-side ETH2 rows export `validator:<index>` as `account_label` while wallet-side
    rows retain the wallet address (even when deposit and exit use different wallets), and equal
    principal-transfer and cleanup spends (62 ETH deposited, 30 ETH exit) remain distinct via
    `movement_type`."""
    _setup_eth2_validator(database, validator_index=91)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(address=TEST_ADDR2, chain=SupportedBlockchain.ETHEREUM),
            ],
        )
    recv_id, dep_id, exit_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, amount='62'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=91,
                sequence_index=0,
                timestamp=TimestampMS(JAN_10_2024 * 1000),
                amount=FVal('62'),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=91,
                timestamp=TimestampMS(FEB_15_2024 * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR2,
                is_exit=True,
            ),
        ],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
        },
        eth_staking_taxable_after_withdrawal_enabled=True,
    )

    parsed = _export_and_parse(
        database,
        tmp_path,
        {
            PnlExportFile.PNL_EVENTS,
            PnlExportFile.LOT_DISPOSALS,
            PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
        },
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    # Taxable 2 ETH slashing loss uses validator identity in both pnl_events and lot_disposals
    assert len(pnl_rows) == 1
    _assert_subset(pnl_rows[0], {
        'event_id': str(exit_id),
        'account_label': 'validator:91',
        'protocol': 'eth2',
        'amount': '2',
    })
    assert len(lot_rows) == 1
    _assert_subset(lot_rows[0], {
        'disposal_event_id': str(exit_id),
        'account_label': 'validator:91',
        'protocol': 'eth2',
        'amount_disposed': '2',
    })

    # Deposit spend retains depositor wallet; deposit receipt uses validator identity
    dep_rows = [r for r in acq_rows if r['event_id'] == str(dep_id)]
    dep_spend = next(r for r in dep_rows if r['direction'] == 'spend')
    dep_recv = next(r for r in dep_rows if r['direction'] == 'receive')
    assert dep_spend['account_label'] == TEST_ADDR1
    assert dep_spend['movement_type'] == 'transfer'
    assert dep_recv['account_label'] == 'validator:91'
    assert dep_recv['movement_type'] == 'transfer'

    # Exit: 30 ETH principal spend and 30 ETH cleanup spend are distinct rows with different
    # movement_type, both carrying validator:91; wallet receipt retains TEST_ADDR2
    exit_acq = [r for r in acq_rows if r['event_id'] == str(exit_id)]
    assert len(exit_acq) == 3
    exit_spends = [r for r in exit_acq if r['direction'] == 'spend']
    assert len(exit_spends) == 2
    assert {r['movement_type'] for r in exit_spends} == {'transfer', 'validator_cleanup'}
    for spend_row in exit_spends:
        _assert_subset(spend_row, {
            'account_label': 'validator:91',
            'amount': '30',
            'basis_per_unit_usd': '1000',
            'total_basis_usd': '30000',
            'lot_ids': str(recv_id),
        })
    # Deduplicating full CSV rows must keep both 30 ETH rows distinct
    assert len({tuple(sorted(r.items())) for r in exit_spends}) == 2

    wallet_recv = next(r for r in exit_acq if r['direction'] == 'receive')
    _assert_subset(wallet_recv, {
        'movement_type': 'transfer',
        'account_label': TEST_ADDR2,
        'amount': '30',
        'total_basis_usd': '30000',
    })

    summary = query_pnl_report_summary(database=database, filter_query=HistoryEventFilterQuery.make())  # noqa: E501
    assert summary['export_counts']['acquisitions_and_transfers'] == len(acq_rows)

    # Acquisitions-only export also includes both principal spend and cleanup adjustment
    acq_only = _export_and_parse(
        database, tmp_path / 'acq_only', {PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
    )
    assert len(acq_only[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1]) == len(acq_rows)


def test_dust_shortfall_taxfree_preserves_proceeds_and_tax_status(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Selling 1.00001 ETH at $2,000/ETH against one 1 ETH tax-free lot with a 0.0001 ETH dust
    threshold preserves tax-free treatment on the 0.00001 ETH remainder: proportional proceeds
    ($2000 and $0.02) and `tax_status=tax_free` on both `pnl_events.csv` and `lot_disposals.csv`."""  # noqa: E501
    add_accounting_rule(database, HistoryEventType.SPEND)
    buy_ts = Timestamp(1_672_531_200)  # 2023-01-01
    sell_ts = Timestamp(1_706_745_600)  # 2024-02-01 (> 365 days later)
    buy_id, sell_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(buy_ts, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(sell_ts, HistoryEventType.SPEND, amount='1.00001'),
        ],
        price_map={(A_ETH, buy_ts): '1000', (A_ETH, sell_ts): '2000'},
        taxfree_after_period=365 * 86_400,
        negative_balance_dust_threshold=FVal('0.0001'),
    )

    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    assert len(pnl_rows) == 1
    _assert_subset(pnl_rows[0], {
        'event_id': str(sell_id),
        'amount': '1.00001',
        'proceeds_usd': '2000.02',
        'cost_basis_usd': '1000',
        'taxable_pnl_usd': '0',
        'taxfree_pnl_usd': '1000.02',
        'total_pnl_usd': '1000.02',
        'tax_status': 'tax_free',
    })

    assert len(lot_rows) == 2
    _assert_subset(lot_rows[0], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': str(buy_id),
        'amount_disposed': '1',
        'cost_basis_usd': '1000',
        'proceeds_usd': '2000',
        'taxable_pnl_usd': '0',
        'taxfree_pnl_usd': '1000',
        'total_pnl_usd': '1000',
        'tax_status': 'tax_free',
    })
    _assert_subset(lot_rows[1], {
        'disposal_event_id': str(sell_id),
        'acquired_event_id': 'missing_lot',
        'amount_disposed': '0.00001',
        'cost_basis_usd': '0',
        'proceeds_usd': '0.02',
        'taxable_pnl_usd': '0',
        'taxfree_pnl_usd': '0.02',
        'total_pnl_usd': '0.02',
        'tax_status': 'tax_free',
    })


def test_notes_filter_and_export_resolve_auto_notes_fallback(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Filtering by auto-generated ETH2 exit notes returns the matching event and the exported
    CSV `notes` cell retains the resolved display note instead of being blank."""
    _recv_id, _dep_id, exit_id = _run_eth2_exit(
        database, deposit_amount='32', exit_amount='33', exit_price='2000', validator_index=42,
    )

    expected_note = 'Exit validator 42 with 33 ETH'
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.ACQUISITIONS_AND_TRANSFERS},
        filter_query=HistoryEventFilterQuery.make(notes_substring=expected_note),
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]

    assert len(pnl_rows) == 1
    assert pnl_rows[0]['event_id'] == str(exit_id)
    assert pnl_rows[0]['notes'] == expected_note
    assert len(acq_rows) >= 1
    assert all(row['notes'] == expected_note for row in acq_rows)


def test_eth2_replay_reuses_persisted_unpriced_reward_basis_and_source(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """When an already processed ETH2 exit with an unpriced 1 ETH reward is replayed during an
    incremental pass after a backdated sale is inserted and the exit price becomes available,
    replay reuses the persisted `$0` / `zero_cost` reward basis instead of repricing only the
    in-memory lot."""
    _setup_eth2_validator(database, validator_index=99)
    add_accounting_rule(database, HistoryEventType.SPEND)
    _recv_id, _dep_id, exit_id, _later_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(JAN_10_2024 - 100), HistoryEventType.RECEIVE, amount='32'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=99,
                sequence_index=0,
                timestamp=TimestampMS(JAN_10_2024 * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=99,
                timestamp=TimestampMS(FEB_15_2024 * 1000),
                amount=FVal('33'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
            # Later event so a backdated sale inserted between FEB_15_2024 and MAR_20_2024 forces
            # incremental replay (`start_ts=0`, `from_ts=sale_ts`) over the exit with
            # `is_stale=False`.
            make_evm_event(MAR_20_2024, HistoryEventType.RECEIVE, amount='1'),
        ],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, MAR_20_2024): '2500',
            # FEB_15_2024 intentionally omitted so the 1 ETH reward is unpriced initially
        },
        eth_staking_taxable_after_withdrawal_enabled=True,
    )

    # Insert a backdated sale after the exit (before MAR_20_2024) while the exit timestamp now has
    # a price available.
    sale_ts = Timestamp(FEB_15_2024 + DAY)
    sale_event = make_evm_event(sale_ts, HistoryEventType.SPEND, amount='33')
    sale_id = _run_usd_cost_basis(
        database=database,
        events=[sale_event],
        price_map={
            (A_ETH, Timestamp(JAN_10_2024 - 100)): '1000',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_ETH, sale_ts): '2500',
            (A_ETH, MAR_20_2024): '2500',
        },
        eth_staking_taxable_after_withdrawal_enabled=True,
    )[0]

    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    exit_pnl = next(r for r in pnl_rows if r['event_id'] == str(exit_id))
    assert exit_pnl['tax_status'] == 'unpriced'
    assert exit_pnl['basis_source'] == 'zero_cost'

    sale_lots = [r for r in lot_rows if r['disposal_event_id'] == str(sale_id)]
    reward_lot = next(r for r in sale_lots if r['acquired_event_id'] == str(exit_id))
    _assert_subset(reward_lot, {
        'amount_disposed': '1',
        'basis_per_unit_usd': '0',
        'cost_basis_usd': '0',
        'acquired_basis_source': 'zero_cost',
    })


def test_eth2_validator_consolidation_exports_both_transfer_legs_and_replay_preserves_ids(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """ETH2 validator consolidations export both the outgoing (`validator:10`) and incoming
    (`validator:20`) transfer legs matching `export_counts`, and incremental replay across a
    prior consolidation preserves pre-`from_ts` consolidation row IDs and validator lots."""
    _setup_eth2_validator(database, validator_index=10)
    _setup_eth2_validator(
        database,
        validator_index=20,
        validator_type=ValidatorType.ACCUMULATING,
        add_account=False,
    )
    t1 = Timestamp(JAN_10_2024 - 100)
    t2 = JAN_10_2024
    t3 = Timestamp(JAN_10_2024 + DAY)
    t4 = Timestamp(JAN_10_2024 + 2 * DAY)
    t5 = FEB_15_2024
    recv_id, _dep_id, consolidation_id, exit_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(t1, HistoryEventType.RECEIVE, amount='32'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=10,
                sequence_index=0,
                timestamp=TimestampMS(t2 * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(t3 * 1000),
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                event_type=HistoryEventType.INFORMATIONAL,
                event_subtype=HistoryEventSubType.CONSOLIDATE,
                asset=A_ETH,
                amount=ZERO,
                counterparty=CPT_ETH2,
                extra_data={'source_validator_index': 10, 'target_validator_index': 20},
            ),
            EthWithdrawalEvent(
                validator_index=20,
                timestamp=TimestampMS(t5 * 1000),
                amount=FVal('33'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        ],
        price_map={(A_ETH, t1): '1000', (A_ETH, t2): '1000', (A_ETH, t5): '2000'},
        eth_staking_taxable_after_withdrawal_enabled=True,
    )

    fq = HistoryEventFilterQuery.make()
    summary = query_pnl_report_summary(database=database, filter_query=fq)
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.ACQUISITIONS_AND_TRANSFERS, PnlExportFile.PNL_EVENTS},
        filter_query=fq,
    )
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    assert len(acq_rows) == summary['export_counts']['acquisitions_and_transfers']

    consolidation_rows = [r for r in acq_rows if r['event_id'] == str(consolidation_id)]
    assert len(consolidation_rows) == 2
    spend_leg = next(r for r in consolidation_rows if r['direction'] == 'spend')
    recv_leg = next(r for r in consolidation_rows if r['direction'] == 'receive')
    _assert_subset(spend_leg, {
        'movement_type': 'transfer',
        'account_label': 'validator:10',
        'protocol': CPT_ETH2,
        'amount': '32',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '32000',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })
    _assert_subset(recv_leg, {
        'movement_type': 'transfer',
        'account_label': 'validator:20',
        'protocol': CPT_ETH2,
        'amount': '32',
        'basis_per_unit_usd': '1000',
        'total_basis_usd': '32000',
        'basis_source': 'transfer_in',
        'lot_ids': str(recv_id),
        'rule_applied': 'built_in',
    })

    # Per-validator net quantity & basis reconcile to 0 across deposit -> consolidation -> exit
    for validator in ('validator:10', 'validator:20'):
        v_rows = [r for r in acq_rows if r['account_label'] == validator]
        net_qty = sum(
            (
                FVal(r['amount']) if r['direction'] == 'receive' else -FVal(r['amount'])
                for r in v_rows
            ),
            start=ZERO,
        )
        net_basis = sum(
            (
                FVal(r['total_basis_usd']) if r['direction'] == 'receive'
                else -FVal(r['total_basis_usd'])
                for r in v_rows
            ),
            start=ZERO,
        )
        assert net_qty == ZERO
        assert net_basis == ZERO

    # Incremental replay across consolidation t3 (`is_stale=False`) must not rewrite its rows
    with database.conn.read_ctx() as cursor:
        before_consolidation = cursor.execute(
            'SELECT id, direction, location_label, basis_removed, lot_created_id '
            'FROM event_cost_basis WHERE event_identifier = ? ORDER BY id',
            (consolidation_id,),
        ).fetchall()
    assert len(before_consolidation) == 2

    dbevents = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        dbevents.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(t4, HistoryEventType.RECEIVE, amount='1'),
        )
    run_cost_basis(
        database=database,
        events=[],
        price_map={(A_ETH, t1): '1000', (A_ETH, t2): '1000', (A_ETH, t4): '1500', (A_ETH, t5): '2000'},  # noqa: E501
        main_currency=A_USD,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    with database.conn.read_ctx() as cursor:
        after_consolidation = cursor.execute(
            'SELECT id, direction, location_label, basis_removed, lot_created_id '
            'FROM event_cost_basis WHERE event_identifier = ? ORDER BY id',
            (consolidation_id,),
        ).fetchall()
        exit_recv = cursor.execute(
            "SELECT basis_per_unit FROM event_cost_basis WHERE event_identifier = ? AND direction = 'receive'",  # noqa: E501
            (exit_id,),
        ).fetchone()
    assert after_consolidation == before_consolidation
    assert exit_recv is not None and FVal(exit_recv[0]) == FVal('34000') / FVal('33')


def test_matched_exchange_transfer_outflows_export_as_transfer(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Matched Kraken-to-wallet and wallet-to-Kraken transfer outflows export as `transfer`
    rather than `nontaxable_spend`, matching their paired receipts."""
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[BlockchainAccountData(
                chain=SupportedBlockchain.ETHEREUM,
                address=TEST_ADDR1,
            )],
        )
    dbevents = DBHistoryEvents(database)
    kraken_buy = HistoryEvent(
        group_identifier='kbuy',
        sequence_index=0,
        timestamp=TimestampMS(JAN_10_2024 * 1000),
        location=LOCATION_KRAKEN,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('2'),
        location_label=None,
        notes=None,
    )
    kraken_wd = AssetMovement(
        group_identifier='kwd',
        timestamp=TimestampMS((JAN_10_2024 + DAY) * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('2'),
        location_label='kraken',
    )
    wallet_in = make_evm_event(
        Timestamp(JAN_10_2024 + DAY + 10), HistoryEventType.RECEIVE, amount='2',
    )
    wallet_out = make_evm_event(Timestamp(FEB_15_2024), HistoryEventType.SPEND, amount='1')
    kraken_dep = AssetMovement(
        group_identifier='kdep',
        timestamp=TimestampMS((FEB_15_2024 + 10) * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal('1'),
        location_label='kraken',
    )
    with database.user_write() as write_cursor:
        for ev in (kraken_buy, kraken_wd, wallet_in, wallet_out, kraken_dep):
            ev.identifier = dbevents.add_history_event(write_cursor=write_cursor, event=ev)
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_wd, fee_event=None,
        matched_event=wallet_in, is_deposit=False,
    )
    update_asset_movement_matched_event(
        events_db=dbevents, asset_movement=kraken_dep, fee_event=None,
        matched_event=wallet_out, is_deposit=True,
    )

    run_cost_basis(
        database=database,
        events=[],
        price_map={(A_ETH, JAN_10_2024): '1000', (A_ETH, FEB_15_2024): '1500'},
        main_currency=A_USD,
    )
    parsed = _export_and_parse(database, tmp_path, {PnlExportFile.ACQUISITIONS_AND_TRANSFERS})
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    by_id = {int(r['event_id']): r for r in acq_rows}
    assert kraken_wd.identifier is not None
    assert wallet_in.identifier is not None
    assert wallet_out.identifier is not None
    assert kraken_dep.identifier is not None
    assert by_id[kraken_wd.identifier]['movement_type'] == 'transfer'
    assert by_id[wallet_in.identifier]['movement_type'] == 'transfer'
    assert by_id[wallet_out.identifier]['movement_type'] == 'transfer'
    assert by_id[kraken_dep.identifier]['movement_type'] == 'transfer'


def test_auto_notes_and_query_plan_invariants(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """`resolve_auto_notes` uses original `history_events` fields (`location_label`, `asset`) and
    unsanitized asset symbols, and `_build_cost_basis_rows_query` avoids correlated subqueries
    and omits the `eth_staking_events_info` join on summary queries."""
    add_accounting_rule(database, HistoryEventType.TRADE, HistoryEventSubType.SPEND)
    add_accounting_rule(database, HistoryEventType.SPEND, HistoryEventSubType.FEE)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    eth_buy = make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='1')
    gas_event = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(FEB_15_2024 * 1000),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.005'),
        counterparty='gas',
        notes=None,
    )
    usdc_buy = make_evm_event(
        JAN_10_2024, HistoryEventType.RECEIVE, amount='100', asset=A_USDC,
    )
    usdc_transfer = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS((JAN_10_2024 + DAY) * 1000),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        address=TEST_ADDR2,
        event_type=HistoryEventType.TRANSFER,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_USDC,
        amount=FVal('50'),
        counterparty=None,
        notes=None,
    )
    swapped_old = Asset('AERO')
    swapped_new = Asset('AM')
    swapped_out = SwapEvent(
        group_identifier='swapped',
        sequence_index=0,
        timestamp=TimestampMS((JAN_10_2024 + 2 * DAY) * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=swapped_old,
        amount=FVal('10'),
        location_label=None,
        notes=None,
    )
    swapped_in = SwapEvent(
        group_identifier='swapped',
        sequence_index=1,
        timestamp=TimestampMS((JAN_10_2024 + 2 * DAY) * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USD,
        amount=FVal('10'),
        location_label=None,
        notes=None,
    )
    formula_swap_out = SwapEvent(
        group_identifier='fswap',
        sequence_index=0,
        timestamp=TimestampMS(FEB_15_2024 * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('10'),
        location_label=None,
        notes=None,
    )
    formula_swap_in = SwapEvent(
        group_identifier='fswap',
        sequence_index=1,
        timestamp=TimestampMS(FEB_15_2024 * 1000),
        location=LOCATION_KRAKEN,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USD,
        amount=FVal('20'),
        location_label=None,
        notes=None,
    )
    (
        _eth_buy_id, gas_id, _buy_id, xfer_id,
        swapped_out_id, _swapped_in_id, swap_out_id, _swap_in_id,
    ) = _run_usd_cost_basis(
        database=database,
        events=[
            eth_buy, gas_event, usdc_buy, usdc_transfer,
            swapped_out, swapped_in, formula_swap_out, formula_swap_in,
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_USDC, JAN_10_2024): '1',
            (swapped_old, Timestamp(JAN_10_2024 + 2 * DAY)): '1',
            (swapped_new, Timestamp(JAN_10_2024 + 2 * DAY)): '1',
            (A_BTC, FEB_15_2024): '2',
        },
    )

    orig_symbol_or_name = Asset.symbol_or_name

    def _patched_symbol_or_name(self: Asset) -> str:
        return '=EVIL' if self == A_BTC else orig_symbol_or_name(self)

    with patch.object(Asset, 'symbol_or_name', _patched_symbol_or_name):
        parsed = _export_and_parse(
            database,
            tmp_path,
            {PnlExportFile.ACQUISITIONS_AND_TRANSFERS, PnlExportFile.PNL_EVENTS},
        )
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]

    gas_row = next(r for r in pnl_rows if r['event_id'] == str(gas_id))
    assert gas_row['notes'] == gas_event.auto_notes() == 'Burn 0.005 ETH for gas'

    xfer_rows = [r for r in acq_rows if r['event_id'] == str(xfer_id)]
    assert len(xfer_rows) == 2
    expected_xfer_note = usdc_transfer.auto_notes()
    assert expected_xfer_note == f'Transfer 50 USDC from {TEST_ADDR1} to {TEST_ADDR2}'
    assert {r['direction'] for r in xfer_rows} == {'spend', 'receive'}
    for xfer_row in xfer_rows:
        assert xfer_row['notes'] == expected_xfer_note

    swapped_row = next(r for r in pnl_rows if r['event_id'] == str(swapped_out_id))
    assert swapped_row['asset_id'] == swapped_new.identifier
    assert swapped_row['notes'] == swapped_out.auto_notes() == 'Swap 10 AERO in Kraken'

    swap_row = next(r for r in pnl_rows if r['event_id'] == str(swap_out_id))
    assert swap_row['asset_symbol'] == "'=EVIL"
    assert swap_row['notes'] == 'Swap 10 =EVIL in Kraken'

    fq = with_pnl_timestamp_bounds(
        HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024),
    )
    filters, bindings = fq.prepare(with_pagination=False, with_order=False)
    full_sql = _build_cost_basis_rows_query(
        columns=_FULL_COST_BASIS_COLUMNS,
        filters=filters,
        ordered=True,
    )
    summary_sql = _build_cost_basis_rows_query(
        columns=_SUMMARY_COST_BASIS_COLUMNS,
        filters=filters,
        ordered=False,
        include_eth_staking_info=False,
    )
    with database.conn.read_ctx() as cursor:
        full_plan = [str(row[3]) for row in cursor.execute(f'EXPLAIN QUERY PLAN {full_sql}', bindings)]  # noqa: E501
        summary_plan = [str(row[3]) for row in cursor.execute(f'EXPLAIN QUERY PLAN {summary_sql}', bindings)]  # noqa: E501
    assert not any('CORRELATED SCALAR SUBQUERY' in line for line in full_plan)
    assert not any('eth_staking_events_info' in line for line in summary_plan)


def test_eth2_unfunded_deposit_lot_provenance_uses_validator_account_label(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """An unfunded ETH2 deposit creates a zero-basis lot in `validator:<index>`. Selling that
    withdrawn principal must report `acquired_account_label='validator:<index>'` in
    `lot_disposals.csv` (matching `acquisitions_and_transfers.csv`), while a wallet-side reward
    lot from the exit retains the withdrawal wallet address."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(address=TEST_ADDR1, chain=SupportedBlockchain.ETHEREUM),
                BlockchainAccountData(address=TEST_ADDR2, chain=SupportedBlockchain.ETHEREUM),
            ],
        )
        DBEth2(database).add_or_update_validators(
            write_cursor=write_cursor,
            validators=[ValidatorDetails(
                validator_index=77,
                public_key=Eth2PubKey(f'0x{77:096x}'),
                validator_type=ValidatorType.DISTRIBUTING,
                ownership_proportion=FVal(1),
            )],
        )

    deposit_ts = JAN_10_2024
    exit_ts = FEB_15_2024
    sale_ts = MAR_20_2024
    dep_id, exit_id, sale_id = _run_usd_cost_basis(
        database=database,
        events=[
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=77,
                sequence_index=0,
                timestamp=TimestampMS(deposit_ts * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            EthWithdrawalEvent(
                validator_index=77,
                timestamp=TimestampMS(exit_ts * 1000),
                amount=FVal('33'),
                withdrawal_address=TEST_ADDR2,
                is_exit=True,
            ),
            make_evm_event(
                sale_ts,
                HistoryEventType.SPEND,
                amount='33',
                location_label=TEST_ADDR2,
            ),
        ],
        price_map={
            (A_ETH, deposit_ts): '1000',
            (A_ETH, exit_ts): '2000',
            (A_ETH, sale_ts): '2500',
        },
        eth_staking_taxable_after_withdrawal_enabled=True,
    )

    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.ACQUISITIONS_AND_TRANSFERS, PnlExportFile.LOT_DISPOSALS},
    )
    _, acq_rows = parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]

    dep_receive = next(
        r for r in acq_rows
        if r['event_id'] == str(dep_id) and r['direction'] == 'receive'
    )
    assert dep_receive['account_label'] == 'validator:77'

    sale_lots = [r for r in lot_rows if r['disposal_event_id'] == str(sale_id)]
    assert len(sale_lots) == 2
    by_acquired_id = {r['acquired_event_id']: r for r in sale_lots}
    _assert_subset(by_acquired_id[str(dep_id)], {
        'amount_disposed': '32',
        'acquired_account_label': 'validator:77',
        'acquired_basis_source': 'zero_cost',
    })
    _assert_subset(by_acquired_id[str(exit_id)], {
        'amount_disposed': '1',
        'acquired_account_label': TEST_ADDR2,
        'acquired_basis_source': 'price_oracle',
    })


def test_entire_amount_spend_summary_proceeds_reconciliation(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """For `count_cost_basis_pnl=True, count_entire_amount_spend=True` spends, `pnl_events.csv`
    and `lot_disposals.csv` retain matching `proceeds` and `expense` (so `proceeds - cost_basis -
    expense == total_pnl`), while `summary.csv` excludes those canceling proceeds so
    `proceeds - basis_consumed == total_pnl` holds on the summary."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.PAYMENT,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    _buy_id, sell_id, spend_id = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND, amount='1'),
            make_evm_event(
                MAR_20_2024,
                HistoryEventType.SPEND,
                amount='1',
                event_subtype=HistoryEventSubType.PAYMENT,
            ),
        ],
        price_map={
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '2000',
            (A_ETH, MAR_20_2024): '2000',
        },
    )

    fq = HistoryEventFilterQuery.make(from_ts=JAN_01_2024, to_ts=DEC_31_2024)
    summary = query_pnl_report_summary(database=database, filter_query=fq)
    parsed = _export_and_parse(
        database,
        tmp_path,
        {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.SUMMARY},
        filter_query=fq,
    )
    _, pnl_rows = parsed[PnlExportFile.PNL_EVENTS]
    _, lot_rows = parsed[PnlExportFile.LOT_DISPOSALS]
    _, sum_rows = parsed[PnlExportFile.SUMMARY]

    by_id = {row['event_id']: row for row in pnl_rows}
    _assert_subset(by_id[str(sell_id)], {
        'proceeds_usd': '2000',
        'cost_basis_usd': '1000',
        'expense_usd': '0',
        'total_pnl_usd': '1000',
    })
    _assert_subset(by_id[str(spend_id)], {
        'proceeds_usd': '2000',
        'cost_basis_usd': '1000',
        'expense_usd': '2000',
        'total_pnl_usd': '-1000',
    })
    for row in pnl_rows:
        assert (
            FVal(row['proceeds_usd']) - FVal(row['cost_basis_usd']) - FVal(row['expense_usd']) ==
            FVal(row['total_pnl_usd'])
        )
        event_lots = [lot for lot in lot_rows if lot['disposal_event_id'] == row['event_id']]
        _assert_lot_totals_reconcile(row, event_lots)

    grand = next(row for row in sum_rows if row['section'] == 'grand_total')
    assert grand['proceeds_usd'] == summary['totals']['proceeds'] == '2000'
    assert grand['basis_consumed_usd'] == summary['totals']['basis_removed'] == '2000'
    assert grand['total_pnl_usd'] == summary['totals']['total_pnl'] == '0'
    assert (
        FVal(grand['proceeds_usd']) ==
        sum((FVal(r['proceeds_usd']) for r in pnl_rows), start=ZERO) -
        sum((FVal(r['expense_usd']) for r in pnl_rows), start=ZERO)
    )
    assert (
        FVal(grand['proceeds_usd']) - FVal(grand['basis_consumed_usd']) ==
        FVal(grand['total_pnl_usd'])
    )


@pytest.mark.parametrize('scenario', ['curve', 'swap', 'carry'])
def test_lp_csv_reconciliation(database: DBHandler, tmp_path: Path, scenario: str) -> None:
    if scenario == 'curve':
        ids = run_curve_lifecycle(database)
        query = HistoryEventFilterQuery.make(from_ts=Timestamp(1735689600))
        payouts = ids[-4:-1]
        payout_basis = '300.226332216543448681'
        pnl = '0.200097216543448681'
    else:
        ids = run_balancer_exit(
            database, treatment=TxAccountingTreatment.LIQUIDITY_POOL, taxable=scenario == 'swap',
        )
        query = HistoryEventFilterQuery.make()
        payouts = ids[3:6]
        payout_basis = '600' if scenario == 'swap' else '450'
        pnl = '49' if scenario == 'swap' else '-76'

    summary = query_pnl_report_summary(database, query)
    parsed = _export_and_parse(database, tmp_path, list(PnlExportFile), filter_query=query)
    for kind, (_, rows) in parsed.items():
        assert len(rows) == summary['export_counts'][kind.value]
    settings = {r['key']: r['value'] for r in parsed[PnlExportFile.RULES_AND_SETTINGS][1]}
    assert settings['lp_profit_calculation_method'] == (
        'value' if scenario == 'curve' else 'hybrid'
    )
    acquisitions = {
        int(r['event_id']): r for r in parsed[PnlExportFile.ACQUISITIONS_AND_TRANSFERS][1]
    }
    assert sum(FVal(acquisitions[i]['total_basis_eur']) for i in payouts) == FVal(payout_basis)
    events = parsed[PnlExportFile.PNL_EVENTS][1]
    lots = parsed[PnlExportFile.LOT_DISPOSALS][1]
    assert sum(FVal(r['total_pnl_eur']) for r in events) == FVal(pnl)
    assert summary['totals']['total_pnl'] == pnl
    assert [r['total_pnl_eur'] for r in parsed[PnlExportFile.SUMMARY][1] if (
        r['section'] == 'grand_total'
    )] == [pnl]
    for event in events:
        matched = [r for r in lots if r['disposal_event_id'] == event['event_id']]
        assert sum(FVal(r['amount_disposed']) for r in matched) == FVal(event['amount'])
        for column in ('cost_basis_eur', 'proceeds_eur', 'expense_eur', 'total_pnl_eur'):
            assert sum(FVal(r[column]) for r in matched) == FVal(event[column])
    if scenario == 'curve':
        assert acquisitions[ids[8]]['total_basis_eur'] == '0.026235'
        assert {int(r['acquired_event_id']) for r in lots if (
            int(r['disposal_event_id']) == ids[-1]
        )} == {ids[6], ids[8]}
    elif scenario == 'carry':
        assert acquisitions[ids[2]]['rule_applied'] == 'spend/return wrapped (balancer-v2)'
        assert {acquisitions[i]['lot_ids'] for i in payouts} == {str(ids[0])}


@pytest.mark.parametrize('price', ['1200', None])
def test_aave_v2_withdrawal_export(
        database: DBHandler,
        tmp_path: Path,
        price: str | None,
) -> None:
    """Only the excess is income, even when the redemption has no price yet."""
    ids = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '10'),
            make_evm_event(
                JAN_10_2024, HistoryEventType.DEPOSIT, '10',
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED, counterparty=CPT_AAVE_V2,
            ), make_evm_event(
                FEB_15_2024, HistoryEventType.WITHDRAWAL, '11',
                HistoryEventSubType.REDEEM_WRAPPED, counterparty=CPT_AAVE_V2,
            ),
        ],
        price_map={
            (A_ETH, JAN_01_2024): '900',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): price,
        },
    )
    query = HistoryEventFilterQuery.make(identifiers=[ids[-1]])
    acquisitions = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, acquisitions}, filter_query=query,
    )
    income, = parsed[PnlExportFile.PNL_EVENTS][1]
    _assert_subset(income, {
        'amount': '1',
        'unit_price_usd': price or '',
        'taxable_pnl_usd': price or '',
        'tax_status': 'taxable' if price else 'unpriced',
    })
    principal, = parsed[acquisitions][1]
    _assert_subset(principal, {
        'movement_type': 'acquisition',
        'amount': '10',
        'basis_per_unit_usd': price or '0',
        'total_basis_usd': '12000' if price else '0',
        'basis_source': 'price_oracle' if price else 'zero_cost',
        'lot_ids': str(ids[-1]),
    })
    assert query_pnl_report_summary(database, query)['export_counts'][acquisitions.value] == 1
    assert _export_and_parse(
        database, tmp_path, {acquisitions}, filter_query=query,
    )[acquisitions][1] == [principal]


def test_borrowing_expense_export(database: DBHandler, tmp_path: Path) -> None:
    """Only the interest is valued at the repayment price in the PnL export."""
    ids = _run_usd_cost_basis(
        database=database,
        events=[
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE),
            make_evm_event(
                JAN_10_2024, HistoryEventType.RECEIVE, '10', HistoryEventSubType.GENERATE_DEBT,
                counterparty=CPT_AAVE_V2,
            ), make_evm_event(
                FEB_15_2024, HistoryEventType.SPEND, '11', HistoryEventSubType.PAYBACK_DEBT,
                counterparty=CPT_AAVE_V2,
            ),
        ],
        price_map={
            (A_ETH, JAN_01_2024): '900',
            (A_ETH, JAN_10_2024): '1000',
            (A_ETH, FEB_15_2024): '1200',
        },
    )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    account, = summary['breakdowns']['by_account']
    assert account['assets'][0]['amount_disposed'] == '0'  # Expense only
    parsed = _export_and_parse(
        database, tmp_path, {PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS},
    )
    assert parsed[PnlExportFile.LOT_DISPOSALS][1] == []
    row, = parsed[PnlExportFile.PNL_EVENTS][1]
    _assert_subset(row, {
        'event_id': str(ids[-1]),
        'amount': '1',
        'unit_price_usd': '1200',
        'expense_usd': '1200',
        'taxable_pnl_usd': '-1200',
    })


@pytest.mark.parametrize('taxable', [True, False])
def test_harvest_profit_sharing_rule(database: DBHandler, tmp_path: Path, taxable: bool) -> None:
    """Show the rule and units of the inferred reward on an unsplit exit."""
    rule_id = add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
        counterparty=CPT_HARVEST_FINANCE, taxable=taxable,
    )
    farm = Asset(FARM_TOKEN_ID)
    stake = make_evm_event(
        FEB_15_2024, HistoryEventType.STAKING, '6', HistoryEventSubType.DEPOSIT_ASSET, farm,
        counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
    )
    stake.extra_data = {'harvest_shares_before': '0', 'harvest_shares_after': str(4 * 10**18)}
    _run_usd_cost_basis(database, [
        make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, '6', asset=farm),
        stake,
        make_evm_event(MAR_20_2024, HistoryEventType.STAKING, '8',
                       HistoryEventSubType.REMOVE_ASSET, farm,
                       counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE),
    ], {(farm, JAN_10_2024): 2, (farm, MAR_20_2024): 5}, auto_create_profit_events=False)
    summary = query_pnl_report_summary(
        database=database, filter_query=HistoryEventFilterQuery.make(),
    )
    assert [(rule['identifier'], rule['matched_events'], rule['pnl_impact'])
            for rule in summary['applied_rules']] == [(rule_id, 1, '10' if taxable else '0')]
    events_file = (
        PnlExportFile.PNL_EVENTS if taxable else PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    )
    parsed = _export_and_parse(database, tmp_path, {events_file})
    assert [
        row['amount'] for row in parsed[events_file][1]
        if row['rule_applied'] == f'receive/reward ({CPT_HARVEST_FINANCE})'
    ] == ['2']
    acquisitions = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    _, rows = _export_and_parse(database, tmp_path, {acquisitions})[acquisitions]
    assert len(rows) == summary['export_counts'][acquisitions.value]
    assert [
        row['amount'] for row in rows
        if row['direction'] == 'receive' and row['event_subtype'] == 'remove asset'
    ] == (['6'] if taxable else ['6', '2'])


@pytest.mark.parametrize('taxable', [True, False])
@pytest.mark.parametrize('migration', [False, True])
def test_thegraph_withdrawal_reward_rule(
        database: DBHandler,
        tmp_path: Path,
        taxable: bool,
        migration: bool,
) -> None:
    """Match the reward rule for both the mixed withdrawal and the subsequent pure reward."""
    rule_id = add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD,
        counterparty=CPT_THEGRAPH, taxable=taxable,
    )
    if migration:
        payout = make_evm_event(
            MAR_20_2024, HistoryEventType.INFORMATIONAL, '105', asset=A_GRT, counterparty=CPT_THEGRAPH,  # noqa: E501
        )
        payout.extra_data = {'delegator_l2': TEST_ADDR2}
    else:
        payout = make_evm_event(
            MAR_20_2024, HistoryEventType.STAKING, '105',
            HistoryEventSubType.REMOVE_ASSET, A_GRT, counterparty=CPT_THEGRAPH,
        )
    _run_usd_cost_basis(database, [
        make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE, '100', asset=A_GRT),
        make_evm_event(FEB_15_2024, HistoryEventType.STAKING, '100',
                       HistoryEventSubType.DEPOSIT_ASSET, A_GRT, counterparty=CPT_THEGRAPH),
        payout,
        make_evm_event(JUN_01_2024, HistoryEventType.STAKING, '3',
                       HistoryEventSubType.REMOVE_ASSET, A_GRT, counterparty=CPT_THEGRAPH),
    ], {(A_GRT, JAN_10_2024): 1, (A_GRT, MAR_20_2024): 2, (A_GRT, JUN_01_2024): 3})
    summary = query_pnl_report_summary(
        database=database, filter_query=HistoryEventFilterQuery.make(),
    )
    assert [(rule['identifier'], rule['matched_events'], rule['pnl_impact'])
            for rule in summary['applied_rules']] == [(rule_id, 2, '19' if taxable else '0')]
    events_file = (
        PnlExportFile.PNL_EVENTS if taxable else PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    )
    parsed = _export_and_parse(database, tmp_path, {events_file, PnlExportFile.RULES_AND_SETTINGS})
    reward_label = f'receive/reward ({CPT_THEGRAPH})'
    assert [
        row['amount'] for row in parsed[events_file][1] if row['rule_applied'] == reward_label
    ] == ['5', '3']
    rule_rows = parsed[PnlExportFile.RULES_AND_SETTINGS][1]
    assert [row['key'] for row in rule_rows if row['section'] == 'rule'] == [reward_label]
    acquisitions = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    standalone = _export_and_parse(database, tmp_path, {acquisitions})[acquisitions]
    assert standalone == _export_and_parse(database, tmp_path, list(PnlExportFile))[acquisitions]


@pytest.mark.parametrize('draw_price', [100, None])
def test_french_loan_principal_export(
        database: DBHandler,
        tmp_path: Path,
        draw_price: int | None,
) -> None:
    """Borrowed ETH has no new EUR acquisition cost, but it counts at the next BTC sale."""
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.GENERATE_DEBT, CPT_AAVE_V2,
        taxable=False, count_cost_basis_pnl=False,
    )
    _, _, draw, sale, _ = run_cost_basis(database, [
        *make_swap_events(JAN_01_2024, spend=(A_EUR, '1000'), receive=(A_BTC, '1')),
        make_evm_event(
            JAN_10_2024, HistoryEventType.RECEIVE, '10', HistoryEventSubType.GENERATE_DEBT,
            counterparty=CPT_AAVE_V2,
        ),
        *make_swap_events(MAR_20_2024, spend=(A_BTC, '1'), receive=(A_EUR, '1500')),
    ], {(A_ETH, JAN_10_2024): draw_price, (A_ETH, MAR_20_2024): 100},
        method=CostBasisMethod.FRANCE, main_currency=A_EUR,
    )
    entries = query_events_cost_basis(database, [draw, sale])['entries']
    assert entries[str(sale)][0]['basis_removed'] == '600'
    assert entries[str(sale)][0]['realized_pnl'] == '900'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    file = PnlExportFile.ACQUISITIONS_AND_TRANSFERS
    _, rows = _export_and_parse(database, tmp_path, (file,))[file]
    receipt, = (r for r in rows if r['event_id'] == str(draw))
    assert receipt['total_basis_eur'] == receipt['basis_per_unit_eur'] == '0'
    assert entries[str(draw)][0]['portfolio_cost_added'] == '0'


@pytest.mark.parametrize('missing_price', [True, False])
def test_uk_future_acquisition_export(
        database: DBHandler,
        tmp_path: Path,
        missing_price: bool,
) -> None:
    """The report ends on the disposal date. Only one of the later receipts is in the
    disposal's lots, but both contribute to its daily rate and price coverage.
    """
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    second = Timestamp(JAN_10_2024 + 3600)
    sale, first, _ = _run_usd_cost_basis(
        database, [
            make_evm_event(JAN_01_2024, HistoryEventType.SPEND),
            make_evm_event(JAN_10_2024, HistoryEventType.RECEIVE),
            make_evm_event(second, HistoryEventType.RECEIVE),
        ], {
            (A_ETH, JAN_01_2024): 30, (A_ETH, JAN_10_2024): 10,
            (A_ETH, second): None if missing_price else 20,
        }, CostBasisMethod.UK, wallet_based_cost_tracking=True, taxfree_after_period=86400,
    )
    query = HistoryEventFilterQuery.make(to_ts=JAN_01_2024)
    summary = query_pnl_report_summary(database, query)
    assert summary['health']['open_data_issues']['total'] == int(missing_price)
    readiness = query_realized_pnl(database, query, None)['report_readiness']
    assert readiness['ready'] is not missing_price
    assert readiness['open_issues_count'] == int(missing_price)
    parsed = _export_and_parse(database, tmp_path, (
        PnlExportFile.PNL_EVENTS, PnlExportFile.LOT_DISPOSALS, PnlExportFile.RULES_AND_SETTINGS,
    ), filter_query=query)
    _, (disposal,) = parsed[PnlExportFile.PNL_EVENTS]
    _, (lot,) = parsed[PnlExportFile.LOT_DISPOSALS]
    _assert_subset(lot, {
        'method': 'uk',
        'disposal_event_id': str(sale),
        'acquired_event_id': str(first),
        'acquired_date': '2024-01-10',
        'holding_days': '',
        'cost_basis_usd': '5' if missing_price else '15',
        'total_pnl_usd': '25' if missing_price else '15',
        'basis_status': 'provisional_pool' if missing_price else '',
    })
    assert lot['total_pnl_usd'] == disposal['total_pnl_usd'] == summary['totals']['total_pnl']
    assert lot['basis_status'] == disposal['basis_status']
    _, rows = parsed[PnlExportFile.RULES_AND_SETTINGS]
    settings = {row['key']: row['value'] for row in rows if row['section'] == 'setting'}
    assert settings['wallet_based_cost_tracking'] == 'false'
    assert settings['taxfree_after_period'] == ''


@pytest.mark.parametrize('missing_in_pool', [True, False])
def test_uk_separate_price_dependencies(
        database: DBHandler,
        tmp_path: Path,
        missing_in_pool: bool,
) -> None:
    """A fully matched buy never contributes to the Section 104 average, or vice versa."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    later = Timestamp(JAN_10_2024 + DAY)
    _, direct, _, pooled = _run_usd_cost_basis(
        database, [
            make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE),
            make_evm_event(JAN_10_2024, HistoryEventType.SPEND),
            make_evm_event(later, HistoryEventType.RECEIVE),
            make_evm_event(FEB_15_2024, HistoryEventType.SPEND),
        ], {
            (A_ETH, JAN_01_2024): None if missing_in_pool else 10,
            (A_ETH, JAN_10_2024): 20, (A_ETH, later): 15 if missing_in_pool else None,
            (A_ETH, FEB_15_2024): 30,
        }, CostBasisMethod.UK,
    )
    kind = PnlExportFile.LOT_DISPOSALS
    _, rows = _export_and_parse(database, tmp_path, (kind,))[kind]
    assert {row['disposal_event_id']: row['basis_status'] for row in rows} == {
        str(direct): '' if missing_in_pool else 'provisional_pool',
        str(pooled): 'provisional_pool' if missing_in_pool else '',
    }


@pytest.mark.parametrize('missing_reward', [False, True])
def test_uk_validator_reward_pricing(
        database: DBHandler,
        tmp_path: Path,
        missing_reward: bool,
) -> None:
    """An exit's direct match uses only the reward price. Principal remains in Section 104."""
    _setup_eth2_validator(database, validator_index=42)
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    bought, sold = Timestamp(FEB_15_2024 - 7 * DAY), Timestamp(FEB_15_2024 - 3 * DAY)
    principal, _, _, sale, reward = _run_usd_cost_basis(database, [
        make_evm_event(JAN_01_2024, HistoryEventType.RECEIVE, '32'),
        EthDepositEvent(
            tx_ref=make_evm_tx_hash(), validator_index=42, sequence_index=0,
            timestamp=TimestampMS(JAN_10_2024 * 1000), amount=FVal(32), depositor=TEST_ADDR1,
        ),
        make_evm_event(bought, HistoryEventType.RECEIVE),
        make_evm_event(sold, HistoryEventType.SPEND),
        EthWithdrawalEvent(
            validator_index=42, timestamp=TimestampMS(FEB_15_2024 * 1000),
            amount=FVal(33), withdrawal_address=TEST_ADDR1, is_exit=True,
        ),
    ], {
        (A_ETH, JAN_01_2024): 5 if missing_reward else None, (A_ETH, JAN_10_2024): 5,
        (A_ETH, bought): 5, (A_ETH, sold): 20,
        (A_ETH, FEB_15_2024): None if missing_reward else 12,
    }, CostBasisMethod.UK, eth_staking_taxable_after_withdrawal_enabled=True)
    for query, issues in (
        (HistoryEventFilterQuery.make(from_ts=sold, to_ts=sold), int(missing_reward)),
        (HistoryEventFilterQuery.make(), 1),
    ):
        dependencies = PnlPriceDependencies()
        assert len(query_pnl_report_open_issue_ids(
            database, query, price_dependencies=dependencies,
        )) == issues
        assert dependencies.impact(principal) is None
        impact = dependencies.impact(reward)
        assert impact is not None and sale in impact['affected_event_ids']
        kind = PnlExportFile.LOT_DISPOSALS
        _, rows = _export_and_parse(database, tmp_path, (kind,), filter_query=query)[kind]
        lot, = (row for row in rows if row['disposal_event_id'] == str(sale))
        assert lot['basis_status'] == ('provisional_pool' if missing_reward else '')
        assert lot['cost_basis_usd'] == ('0' if missing_reward else '12')
