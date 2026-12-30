"""French portfolio basis through the history, reporting and export pipelines."""
import csv
import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from rotkehlchen.accounting.cost_basis.export import export_pnl_report
from rotkehlchen.accounting.cost_basis.france import FrancePortfolio
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis, query_realized_pnl
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    PnlExportFile,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.assets.asset import Asset, CustomAsset
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import (
    CPT_HARVEST_FINANCE,
    FARM_TOKEN_ID,
    HARVEST_AUTO_STAKE,
)
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_ETH2, A_EUR, A_USD, A_USDC, A_WETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.custom_assets import DBCustomAssets
from rotkehlchen.db.filtering import DataIssuesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tasks import cost_basis
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.fixtures.france import (
    AUGUST,
    FEBRUARY,
    JANUARY,
    MARCH,
    NEXT_YEAR,
)
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Price, Timestamp

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = pytest.mark.usefixtures('french_accounting')


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO, CostBasisMethod.ACB,
])
def test_french_issue_decisions(database: DBHandler, method: CostBasisMethod) -> None:
    """The same sale has different shortfalls with and without wallet pooling."""
    sale, payment = make_swap_events(
        AUGUST, spend=(A_ETH, '2'), receive=(A_EUR, '300'), location_label=TEST_ADDR2,
    )
    *_, sale.identifier, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        sale, payment,
    ], method=method, wallet_based_cost_tracking=True)
    filters = HistoryEventFilterQuery.make()
    manager = DataIssuesManager(database)
    issue_id, = query_pnl_report_open_issue_ids(database, filters)
    original = manager.resolve_manually(issue_id, note='airdrop', disposition='confirm_zero_basis')
    assert original.payload['uncovered_amount'] == '2'
    run_cost_basis(database, method=CostBasisMethod.FRANCE)
    assert query_pnl_report_open_issue_ids(database, filters) == {issue_id}
    dismissed = manager.dismiss(issue_id)
    assert dismissed.payload['uncovered_amount'] == '1'

    run_cost_basis(database, method=method)
    restored = manager.get_issue(issue_id)
    assert restored.state == IssueState.RESOLVED
    assert restored.payload == original.payload
    assert query_realized_pnl(database, filters, None)['report_readiness']['ready'] is True
    run_cost_basis(database, method=CostBasisMethod.FRANCE)
    assert manager.get_issue(issue_id).state == IssueState.DISMISSED

    # An edit while the original decision is inactive invalidates its fingerprint.
    sale.amount = FVal(3)
    with database.user_write() as cursor:
        DBHistoryEvents(database).edit_history_event(cursor, sale, mapping_state=None)
    run_cost_basis(database, method=method)
    edited = manager.get_issue(issue_id)
    assert edited.state == IssueState.OPEN
    assert edited.payload['uncovered_amount'] == '3'
    assert 'resolution' not in edited.payload

    run_cost_basis(database, method=CostBasisMethod.FRANCE)
    assert manager.get_issue(issue_id).state == IssueState.DISMISSED


def test_french_dismissal_does_not_hide_fifo_shortfall(database: DBHandler) -> None:
    run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        *make_swap_events(
            AUGUST, spend=(A_ETH, '2'), receive=(A_EUR, '300'), location_label=TEST_ADDR2,
        ),
    ])
    filters = HistoryEventFilterQuery.make()
    issue_id, = query_pnl_report_open_issue_ids(database, filters)
    manager = DataIssuesManager(database)
    assert manager.dismiss(issue_id).payload['uncovered_amount'] == '1'
    run_cost_basis(database, method=CostBasisMethod.FIFO)
    assert query_pnl_report_open_issue_ids(database, filters) == {issue_id}
    assert manager.get_issue(issue_id).payload['uncovered_amount'] == '2'


def test_bofip_purchase_and_barter(database: DBHandler) -> None:
    """BOI-RPPM-PVBMC-30-20 §70. EUR 500 plus goods worth EUR 200 and another EUR 100.

    https://bofip.impots.gouv.fr/bofip/11968-PGP.html/identifiant=BOI-RPPM-PVBMC-30-20-20190902
    """
    add_nontaxable_receive_rule(database)
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '500'), receive=(A_ETH, '5')),
        make_evm_event(MARCH, HistoryEventType.RECEIVE, '2', asset=A_BTC),
        *make_swap_events(Timestamp(MARCH + 1), spend=(A_EUR, '100'), receive=(A_BTC, '1')),
        *make_swap_events(AUGUST, spend=(A_BTC, '2'), receive=(A_EUR, '500')),
    ], price_map={(A_BTC, MARCH): '100', (A_ETH, AUGUST): '50'})
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['portfolio_value'] == '1000'
    assert entry['basis_removed'] == entry['basis_remaining'] == '400'
    assert entry['realized_pnl'] == '100'


@pytest.mark.parametrize(('fee', 'gain', 'total'), [(None, '75', '750'), ('10', '65', '740')])
def test_bofip_successive_disposals(
        database: DBHandler,
        fee: str | None,
        gain: str,
        total: str,
) -> None:
    """BOI-RPPM-PVBMC-30-20 §110, also form 2086. Add a fee per §50 in the second case.

    https://bofip.impots.gouv.fr/bofip/11968-PGP.html/identifiant=BOI-RPPM-PVBMC-30-20-20190902
    https://www.impots.gouv.fr/sites/default/files/formulaires/2086/2026/2086_5515.pdf
    """
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_ETH, '8')),
        *make_swap_events(
            MARCH, spend=(A_ETH, '3'), receive=(A_EUR, '450'),
            fee=None if fee is None else (A_EUR, fee),
        ),
        *make_swap_events(AUGUST, spend=(A_ETH, '5'), receive=(A_EUR, '1300')),
    ])
    overlay = query_events_cost_basis(database, ids)
    assert overlay['method'] == 'france'
    sale, exit_sale = (overlay['entries'][str(i)][0] for i in (ids[2], ids[-2]))
    assert sale['portfolio_value'] == '1200'
    assert sale['gross_proceeds'] == '450'
    assert sale['proceeds'] == ('450' if fee is None else '440')
    assert sale['basis_removed'] == '375'
    assert sale['basis_remaining'] == '625'
    assert sale['realized_pnl'] == gain
    assert exit_sale['portfolio_value'] == '1300'
    assert exit_sale['basis_removed'] == '625'
    assert exit_sale['basis_remaining'] == '0'
    assert exit_sale['realized_pnl'] == '675'
    filters = HistoryEventFilterQuery.make()
    realized = query_realized_pnl(database, filters, None)
    assert realized['total_realized_pnl'] == total
    assert realized['breakdown'][0]['basis_removed'] == '1000'
    summary = query_pnl_report_summary(database, filters)
    assert summary['profit_currency'] == 'EUR'
    assert summary['method'] == 'france'
    assert summary['totals']['basis_removed'] == '1000'
    assert summary['totals']['taxable_pnl'] == total
    assert summary['settings']['wallet_based_cost_tracking'] is False
    assert summary['settings']['include_crypto2crypto'] is False
    assert summary['settings']['include_fees_in_cost_basis'] is True
    assert summary['settings']['taxfree_after_period'] is None
    with database.conn.read_ctx() as cursor:
        saved = database.get_settings(cursor)
    assert saved.wallet_based_cost_tracking is True
    assert saved.include_crypto2crypto is True
    assert saved.include_fees_in_cost_basis is False
    assert saved.taxfree_after_period == 31536000


def test_bofip_exchange_with_cash_consideration(database: DBHandler) -> None:
    """BOI-RPPM-PVBMC-30-20 §120. Record the EUR 750 sale and EUR 600 reinvestment explicitly.

    https://bofip.impots.gouv.fr/bofip/11968-PGP.html/identifiant=BOI-RPPM-PVBMC-30-20-20190902
    """
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '500'), receive=(A_ETH, '1')),
        *make_swap_events(MARCH, spend=(A_ETH, '1'), receive=(A_EUR, '750')),
        *make_swap_events(Timestamp(MARCH + 1), spend=(A_EUR, '600'), receive=(A_BTC, '1')),
        *make_swap_events(Timestamp(1727740800), spend=(A_BTC, '1'), receive=(A_EUR, '800')),
    ])
    entries = query_events_cost_basis(database, ids)['entries']
    sale, exit_sale = (entries[str(i)][0] for i in (ids[2], ids[-2]))
    assert sale['basis_removed'] == '500'
    assert sale['realized_pnl'] == '250'
    assert exit_sale['basis_removed'] == '600'
    assert exit_sale['realized_pnl'] == '200'


def test_non_digital_consideration(database: DBHandler) -> None:
    """A custom stock is outside the digital portfolio. Exchanging crypto for it is a sale."""
    stock = CustomAsset.initialize(
        identifier=str(uuid4()), name='Shares', custom_asset_type='stocks',
    )
    DBCustomAssets(database).add_custom_asset(stock)
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '800'), receive=(stock, '1')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '300'), receive=(A_ETH, '2')),
        *make_swap_events(MARCH, spend=(A_ETH, '1'), receive=(stock, '1')),
        *make_swap_events(AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '300')),
    ], price_map={(stock, MARCH): '200'})
    entries = query_events_cost_basis(database, ids)['entries']
    first, last = (entries[str(i)][0] for i in (ids[4], ids[6]))
    assert first['realized_pnl'] == '50'
    assert first['portfolio_value'] == '400'
    assert last['basis_removed'] == '150'
    assert last['realized_pnl'] == '150'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def test_foreign_currency_and_in_kind_fees(database: DBHandler) -> None:
    """A crypto fee withheld on acquisition reduces units. Sale fees reduce only proceeds."""
    ids = run_cost_basis(database, [
        *make_swap_events(
            JANUARY, spend=(A_USD, '1250'), receive=(A_ETH, '8.1'), fee=(A_ETH, '0.1'),
        ),
        *make_swap_events(MARCH, spend=(A_ETH, '3'), receive=(A_USD, '500'), fee=(A_ETH, '0.1')),
        *make_swap_events(AUGUST, spend=(A_ETH, '4.9'), receive=(A_EUR, '1300')),
    ], price_map={
        (A_USD, JANUARY): '0.8', (A_USD, MARCH): '0.9',
        (A_ETH, MARCH): '200',  # Execution at EUR 150 also values the fee in the sold asset.
    })
    entries = query_events_cost_basis(database, ids)['entries']
    sale, exit_sale = (entries[str(i)][0] for i in (ids[3], ids[-2]))
    assert sale['portfolio_value'] == '1200'
    assert sale['gross_proceeds'] == '450'
    assert sale['proceeds'] == '435'
    assert sale['basis_removed'] == '375'
    assert sale['realized_pnl'] == '60'
    assert exit_sale['basis_removed'] == '625'
    assert exit_sale['realized_pnl'] == '675'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('missing_fee', [True, False])
def test_unpriced_purchase_cost(database: DBHandler, tmp_path: Path, missing_fee: bool) -> None:
    """A missing payment or fee quote leaves the entire contribution unknown."""
    payment, buy, *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(
            JANUARY, spend=(A_EUR if missing_fee else A_USD, '100'), receive=(A_ETH, '1'),
            fee=(A_USD, '5') if missing_fee else None,
        ),
        *make_swap_events(FEBRUARY, spend=(A_ETH, '1'), receive=(A_EUR, '150')),
    ])
    assert query_events_cost_basis(database, [buy])['entries'][str(buy)][0][
        'portfolio_cost_added'
    ] is None
    export = export_pnl_report(
        database=database, filter_query=HistoryEventFilterQuery.make(),
        files=(PnlExportFile.ACQUISITIONS_AND_TRANSFERS,), directory_path=tmp_path,
    )
    with export.paths[0].open(encoding='utf-8') as file:
        row, = (r for r in csv.DictReader(file) if r['event_id'] == str(buy))
    assert row['basis_per_unit_eur'] == row['total_basis_eur'] == ''

    run_cost_basis(database, [
        *make_swap_events(MARCH, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
    ])
    dependencies = PnlPriceDependencies()
    with patch('rotkehlchen.accounting.cost_basis.france.json', wraps=json) as decoder:
        issues = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(identifiers=[sale], to_ts=FEBRUARY),
            price_dependencies=dependencies,
        )
    assert len(issues) == 1
    assert decoder.loads.call_count == 2  # Only the sale and the purchase preceding it.
    if not missing_fee:
        assert (impact := dependencies.impact(payment)) is not None
        assert impact['affected_event_ids'] == [sale]


@pytest.mark.parametrize('missing_leg', ['buy', 'sale', 'fee'])
def test_unpriced_fiat_conversion(database: DBHandler, missing_leg: str) -> None:
    """A crypto quote must not replace a missing exchange rate on the actual consideration."""
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_USD, '1250'), receive=(A_ETH, '8')),
        *make_swap_events(
            MARCH, spend=(A_ETH, '3'),
            receive=(A_EUR, '450') if missing_leg == 'fee' else (A_USD, '500'),
            fee=(A_USD, '10'),
        ),
        *make_swap_events(AUGUST, spend=(A_ETH, '5'), receive=(A_EUR, '1300')),
    ], price_map={
        (A_USD, JANUARY): None if missing_leg == 'buy' else '0.8',
        (A_USD, MARCH): '0.9' if missing_leg == 'buy' else None,
        (A_ETH, JANUARY): '125',
        (A_ETH, MARCH): '150',
    })
    entries = query_events_cost_basis(database, ids)['entries']
    sale, exit_sale = (entries[str(i)][0] for i in (ids[2], ids[-2]))
    assert sale['realized_pnl'] is None
    if missing_leg == 'fee':
        # The gross fraction is still known, so only this sale is unpriced.
        assert sale['basis_removed'] == '375'
        assert exit_sale['realized_pnl'] == '675'
    else:
        assert sale['basis_removed'] is None
        assert exit_sale['realized_pnl'] is None
        # A missing USD quote at the first sale affects both the proceeds and its fee.
        filters = HistoryEventFilterQuery.make(identifiers=[ids[-2]])
        expected = 2 if missing_leg == 'sale' else 1
        assert len(query_pnl_report_open_issue_ids(database, filters)) == expected
        assert query_realized_pnl(database, filters, None)['report_readiness'][
            'open_issues_by_kind'
        ] == {'missing_price': expected}


def test_cross_wallet_portfolio_and_reinvestment(database: DBHandler) -> None:
    """§140 includes the BTC held elsewhere. The ETH cost alone would be only EUR 200."""
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '190'), receive=(A_ETH, '3'), fee=(A_EUR, '10')),
        *make_swap_events(
            FEBRUARY, spend=(A_EUR, '800'), receive=(A_BTC, '1'), location_label=TEST_ADDR2,
        ),
        *make_swap_events(MARCH, spend=(A_ETH, '3'), receive=(A_EUR, '450')),
        *make_swap_events(AUGUST, spend=(A_EUR, '75'), receive=(A_BTC, '0.1')),
        *make_swap_events(NEXT_YEAR, spend=(A_BTC, '1.1'), receive=(A_EUR, '1300')),
    ], price_map={(A_BTC, MARCH): '750'})
    entries = query_events_cost_basis(database, ids)['entries']
    sale, exit_sale = (entries[str(i)][0] for i in (ids[5], ids[-2]))
    assert sale['portfolio_value'] == '1200'
    assert sale['basis_removed'] == '375'
    assert sale['basis_remaining'] == '625'
    assert exit_sale['basis_removed'] == '700'
    assert exit_sale['realized_pnl'] == '600'
    assert exit_sale['taxfree_pnl'] == '0'
    assert exit_sale['basis_remaining'] == '0'


def test_deferred_swap_and_transfer(database: DBHandler) -> None:
    """Only the final sale is taxable. Neither a crypto exchange nor a move needs a quote.

    https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000050366751/2026-09-28
    """
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '500'), receive=(A_ETH, '2.1')),
        make_evm_event(FEBRUARY, HistoryEventType.TRANSFER, '2.1', address=TEST_ADDR2),
        *make_swap_events(
            MARCH, spend=(A_ETH, '2'), receive=(A_BTC, '1'), fee=(A_ETH, '0.1'),
            location_label=TEST_ADDR2,
        ),
        *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '800')),
    ])
    entries = query_events_cost_basis(database, ids)['entries']
    for identifier in (ids[2], ids[3], ids[5]):
        assert entries[str(identifier)][0]['realized_pnl'] == '0'
    assert entries[str(ids[4])][0]['basis_source'] == 'transfer_in'
    assert entries[str(ids[6])][0]['basis_removed'] == '500'
    assert entries[str(ids[6])][0]['realized_pnl'] == '300'
    filters = HistoryEventFilterQuery.make()
    assert query_pnl_report_open_issue_ids(database, filters) == set()
    realized = query_realized_pnl(database, filters, None)
    assert realized['total_realized_pnl'] == '300'
    assert realized['breakdown'][0]['basis_removed'] == '500'
    assert query_pnl_report_summary(database, filters)['totals']['num_events'] == 1


@pytest.mark.parametrize('gift_amount', ['1', '2'])
@pytest.mark.parametrize('with_rule', [True, False])
def test_gift_reduces_acquisition_cost(
        database: DBHandler,
        gift_amount: str,
        with_rule: bool,
) -> None:
    """Gifts withdraw capital without realizing gains (BOI-RPPM-PVBMC-30-20 §100).

    https://bofip.impots.gouv.fr/bofip/11968-PGP.html/identifiant=BOI-RPPM-PVBMC-30-20-20190902
    """
    if with_rule:
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.DONATE,
            taxable=False, count_cost_basis_pnl=False,
        )
    full = gift_amount == '2'
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_ETH, '2')),
        make_evm_event(FEBRUARY, HistoryEventType.SPEND, gift_amount, HistoryEventSubType.DONATE),
        *(make_swap_events(MARCH, spend=(A_EUR, '400'), receive=(A_ETH, '1')) if full else ()),
        *make_swap_events(AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '800')),
    ], price_map={(A_ETH, FEBRUARY): '600'})
    entries = query_events_cost_basis(database, ids)['entries']
    gift, sale = entries[str(ids[2])][0], entries[str(ids[-2])][0]
    assert gift['proceeds'] is None
    assert gift['gross_proceeds'] == ('1200' if full else '600')
    assert gift['realized_pnl'] == '0'
    assert gift['basis_removed'] == ('1000' if full else '500')
    assert gift['basis_remaining'] == ('0' if full else '500')
    assert sale['basis_removed'] == ('400' if full else '500')
    assert sale['realized_pnl'] == ('400' if full else '300')
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['spending']['value'] == gift['gross_proceeds']
    assert summary['spending']['unpriced'] == 0
    totals = summary['totals']
    assert totals['num_events'] == 1
    assert totals['taxable_pnl'] == sale['realized_pnl']
    assert totals['basis_removed'] == sale['basis_removed']


@pytest.mark.parametrize('unpriced', [A_ETH, A_BTC])
def test_gift_requires_portfolio_prices(database: DBHandler, unpriced: Asset) -> None:
    """A missing gift or other holding's price leaves later sales unpriced."""
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.DONATE,
        taxable=False, count_cost_basis_pnl=False,
    )
    *_, gift, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_ETH, '1')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '800'), receive=(A_BTC, '1')),
        make_evm_event(MARCH, HistoryEventType.SPEND, '1', HistoryEventSubType.DONATE),
        *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1300')),
    ], price_map={(asset, MARCH): '600' for asset in (A_ETH, A_BTC) if asset != unpriced})
    entries = query_events_cost_basis(database, [gift, sale])['entries']
    assert entries[str(gift)][0]['basis_removed'] is None
    assert entries[str(sale)][0]['realized_pnl'] is None
    filters = HistoryEventFilterQuery.make(identifiers=[sale])
    assert query_realized_pnl(database, filters, None)['report_readiness'][
        'open_issues_by_kind'
    ] == {'missing_price': 1}


@pytest.mark.parametrize('treatment', list(TxAccountingTreatment))
def test_crypto_pool_join(database: DBHandler, treatment: TxAccountingTreatment) -> None:
    """Converting multiple tokens into pool shares does not add the deposits to capital again."""
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        accounting_treatment=treatment,
    )
    tx = make_evm_tx_hash()
    *_, receipt, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '500'), receive=(A_DAI, '500')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '500'), receive=(A_USDC, '500')),
        *(make_evm_event(
            MARCH, HistoryEventType.DEPOSIT, '500', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=asset, tx_ref=tx, sequence_index=i, counterparty='curve',
        ) for i, asset in enumerate((A_DAI, A_USDC))),
        make_evm_event(
            MARCH, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_WETH, tx_ref=tx, sequence_index=2, counterparty='curve',
        ),
        *make_swap_events(AUGUST, spend=(A_WETH, '1'), receive=(A_EUR, '1300')),
    ], price_map={(A_DAI, MARCH): '1', (A_USDC, MARCH): '1'})
    entries = query_events_cost_basis(database, [receipt, sale])['entries']
    assert entries[str(receipt)][0]['basis_source'] == 'transfer_in'
    assert entries[str(sale)][0]['realized_pnl'] == '300'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('treatment', list(TxAccountingTreatment))
@pytest.mark.parametrize('priced_exit', [True, False])
def test_crypto_pool_exit(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        priced_exit: bool,
) -> None:
    """A deferred exchange needs no quotes to count both received tokens in a later sale."""
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
        accounting_treatment=treatment,
    )
    tx = make_evm_tx_hash()
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_WETH, '1')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '1000'), receive=(A_ETH, '1')),
        make_evm_event(
            MARCH, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
            asset=A_WETH, tx_ref=tx, counterparty='curve',
        ),
        *(make_evm_event(
            MARCH, HistoryEventType.WITHDRAWAL, '500', HistoryEventSubType.REDEEM_WRAPPED,
            asset=asset, tx_ref=tx, sequence_index=i, counterparty='curve',
        ) for i, asset in enumerate((A_DAI, A_USDC), start=1)),
        *make_swap_events(AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '1000')),
    ], price_map={
        (A_DAI, MARCH): '1' if priced_exit else None, (A_USDC, MARCH): '1',
        (A_DAI, AUGUST): '1', (A_USDC, AUGUST): '1',
    })
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['portfolio_value'] == '2000'
    assert entry['basis_removed'] == entry['basis_remaining'] == '1000'
    assert entry['realized_pnl'] == '0'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def test_portfolio_quote_repair(database: DBHandler) -> None:
    """An absent BTC/EUR quote prevents valuing an ETH sale and all dependent allocations."""
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_ETH, '3')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '800'), receive=(A_BTC, '1')),
        *make_swap_events(MARCH, spend=(A_ETH, '3'), receive=(A_EUR, '450')),
    ])
    sale = ids[-2]
    first = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert first['gross_proceeds'] == first['proceeds'] == '450'
    assert first['portfolio_value'] is first['basis_removed'] is first['basis_remaining'] is None
    assert first['realized_pnl'] is None
    filtered = query_realized_pnl(database, HistoryEventFilterQuery.make(assets=(A_ETH,)), None)
    assert filtered['report_readiness']['ready'] is False
    assert filtered['report_readiness']['open_issues_by_kind'] == {'missing_price': 1}
    with database.conn.read_ctx() as cursor:
        issue, = cursor.execute(
            'SELECT id FROM data_issues WHERE kind=? AND asset=? AND event_identifier=?',
            (IssueKind.MISSING_PRICE.value, 'BTC', sale),
        ).fetchone()
    exit_sale, _ = run_cost_basis(
        database, make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1300')),
    )
    filters = HistoryEventFilterQuery.make(identifiers=[exit_sale])
    assert query_pnl_report_open_issue_ids(database, filters) == {issue}
    assert query_pnl_report_summary(database, filters)['totals']['num_unpriced_events'] == 1
    assert query_realized_pnl(database, filters, None)['num_unpriced_events'] == 1

    # An empty portfolio starts a new independent investment even before the quote is repaired.
    *_, new_sale, _ = run_cost_basis(database, [
        *make_swap_events(Timestamp(AUGUST + 1), spend=(A_EUR, '400'), receive=(A_ETH, '1')),
        *make_swap_events(NEXT_YEAR, spend=(A_ETH, '1'), receive=(A_EUR, '300')),
    ])
    assert query_events_cost_basis(database, [new_sale])['entries'][str(new_sale)][0][
        'realized_pnl'
    ] == '-100'
    price = HistoricalPrice(
        from_asset=A_BTC, to_asset=A_EUR, timestamp=MARCH, source=HistoricalPriceOracle.MANUAL,
        price=Price(FVal(750)),
    )
    history = DBHistoryEvents(database)
    assert GlobalDBHandler.add_single_historical_price(price) is True
    history.apply_manual_price_changes()
    assert query_events_cost_basis(database, ids)['stale'] == ids[-2:]
    run_cost_basis(database, price_map={(A_BTC, MARCH): '750'})
    assert query_pnl_report_open_issue_ids(database, filters) == set()
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '675'
    assert GlobalDBHandler.edit_manual_price(price._replace(price=Price(FVal(450)))) is True
    history.apply_manual_price_changes()
    run_cost_basis(database, price_map={(A_BTC, MARCH): '450'})
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '800'
    assert GlobalDBHandler.delete_historical_price(
        from_asset=A_BTC, to_asset=A_EUR, timestamp=MARCH,
        source_type=HistoricalPriceOracle.MANUAL,
    ) is True
    history.apply_manual_price_changes()
    run_cost_basis(database, price_map={(A_BTC, MARCH): '0'})
    assert query_realized_pnl(database, filters, None)['num_unpriced_events'] == 1


def test_fx_rate_change_reprices_earlier_purchase_on_same_day(database: DBHandler) -> None:
    """The historical fiat cache can use a rate six hours after a midnight purchase."""
    price = HistoricalPrice(
        from_asset=A_USD, to_asset=A_EUR, timestamp=Timestamp(JANUARY + 6 * 3600),
        source=HistoricalPriceOracle.MANUAL, price=Price(FVal('0.8')),
    )
    assert GlobalDBHandler.add_single_historical_price(price) is True

    def quote(asset: Asset, currency: Asset, timestamp: Timestamp) -> Price:
        assert (asset, currency) == (A_USD, A_EUR)
        with patch('rotkehlchen.inquirer.Inquirer'):
            value = Inquirer.query_historical_fiat_exchange_rates(
                A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset(), timestamp,
            )
        assert value is not None
        return value

    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_USD, '1000'), receive=(A_ETH, '1')),
        *make_swap_events(MARCH, spend=(A_ETH, '1'), receive=(A_EUR, '1000')),
    ], price_map=quote)
    filters = HistoryEventFilterQuery.make(identifiers=[ids[2]])
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '200'
    assert GlobalDBHandler.edit_manual_price(price._replace(price=Price(FVal('0.9')))) is True
    DBHistoryEvents(database).apply_manual_price_changes()
    assert query_events_cost_basis(database, ids)['stale'] == ids
    run_cost_basis(database, price_map=quote)
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '100'
    run_cost_basis(database, method=CostBasisMethod.FIFO, price_map=quote)
    run_cost_basis(database, method=CostBasisMethod.FRANCE, price_map=quote)
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '100'


@pytest.mark.parametrize('keep_checkpoint', [True, False])
def test_resume_after_portfolio_sale(database: DBHandler, keep_checkpoint: bool) -> None:
    """Resume from a saved balance or unchanged rows without requoting a prior disposal."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_ETH, '3')),
            *make_swap_events(FEBRUARY, spend=(A_EUR, '800'), receive=(A_BTC, '1')),
            *make_swap_events(MARCH, spend=(A_ETH, '3'), receive=(A_EUR, '450')),
        ], price_map={(A_BTC, MARCH): '750'})
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT json_extract(state, '$.france_capital') FROM cost_basis_checkpoints "
            'ORDER BY timestamp DESC LIMIT 1',
        ).fetchone() == ('625',)
    if not keep_checkpoint:
        with database.user_write() as cursor:
            cursor.execute('DELETE FROM cost_basis_checkpoints')

    def no_price(asset: Asset, currency: Asset, timestamp: Timestamp) -> Price:
        pytest.fail(f'Unexpected quote for {asset}/{currency} at {timestamp}')

    sale, _ = run_cost_basis(database, make_swap_events(
        AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1300'),
    ), price_map=no_price)
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['basis_removed'] == '625'
    assert entry['realized_pnl'] == '675'


@pytest.mark.parametrize('interval', [1, 10000])
def test_late_events_and_rebuild(database: DBHandler, interval: int) -> None:
    """A retained prefix between checkpoints and a per-day checkpoint yield identical results."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, make_swap_events(
            JANUARY, spend=(A_EUR, '200'), receive=(A_ETH, '3'),
        ))
        sale, _ = run_cost_basis(database, make_swap_events(
            MARCH, spend=(A_ETH, '3'), receive=(A_EUR, '450'),
        ))
        filters = HistoryEventFilterQuery.make(identifiers=[sale])
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '250'
        future = make_swap_events(NEXT_YEAR, spend=(A_EUR, '500'), receive=(A_BTC, '2'))
        run_cost_basis(database, future)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '250'

        late = make_swap_events(FEBRUARY, spend=(A_EUR, '800'), receive=(A_BTC, '1'))
        prices = {(A_BTC, MARCH): '750'}
        late_ids = run_cost_basis(database, late, price_map=prices)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '75'
        history = DBHistoryEvents(database)
        with database.user_write() as cursor:
            late[0].identifier = late_ids[0]
            late[0].amount = FVal(600)
            history.edit_history_event(cursor, late[0], mapping_state=None)
        assert query_events_cost_basis(database, [sale])['stale'] == [sale]
        run_cost_basis(database, price_map=prices)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '150'
        run_cost_basis(database, method=CostBasisMethod.FIFO)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '250'
        run_cost_basis(database, method=CostBasisMethod.FRANCE, price_map=prices)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '150'
        assert history.delete_history_events_by_identifier(late_ids, force_delete=True) is None
        run_cost_basis(database)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '250'


def test_fee_empties_portfolio_before_new_purchase(database: DBHandler) -> None:
    """The last units pay the disposal fee and cannot carry old cost into a fresh investment."""
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '1100'), receive=(A_ETH, '11')),
        *make_swap_events(MARCH, spend=(A_ETH, '10'), receive=(A_EUR, '2000'), fee=(A_ETH, '1')),
        *make_swap_events(AUGUST, spend=(A_EUR, '400'), receive=(A_BTC, '1')),
        *make_swap_events(NEXT_YEAR, spend=(A_BTC, '1'), receive=(A_EUR, '500')),
    ])
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['basis_removed'] == '400'
    assert entry['realized_pnl'] == '100'


def test_expense_only_does_not_remove_capital(database: DBHandler) -> None:
    """An expense-only rule deducts its EUR value once, independently of portfolio cost."""
    add_accounting_rule(
        database, HistoryEventType.SPEND,
        count_entire_amount_spend=True, count_cost_basis_pnl=False,
    )
    ids = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '5')),
        make_evm_event(FEBRUARY, HistoryEventType.SPEND, '1'),
        *make_swap_events(MARCH, spend=(A_ETH, '4'), receive=(A_EUR, '120')),
    ], price_map={(A_ETH, FEBRUARY): '10'})
    entries = query_events_cost_basis(database, ids)['entries']
    assert entries[str(ids[2])][0]['realized_pnl'] == '-10'
    assert entries[str(ids[2])][0]['basis_removed'] == '0'
    assert entries[str(ids[3])][0]['basis_removed'] == '100'
    filters = HistoryEventFilterQuery.make()
    assert query_realized_pnl(database, filters, None)['breakdown'][0]['basis_removed'] == '100'
    totals = query_pnl_report_summary(database, filters)['totals']
    assert totals['basis_removed'] == '100'
    assert totals['taxable_pnl'] == '10'


def test_portfolio_valuation_at_payment_and_oracle_change(database: DBHandler) -> None:
    """A payment realizes its market value and a new oracle order reprices the whole portfolio."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    calls: list[Asset] = []

    def price(asset: Asset, currency: Asset, timestamp: Timestamp) -> Price:
        assert currency == A_EUR
        assert timestamp == MARCH
        calls.append(asset)
        return Price(FVal('150' if asset == A_ETH else '750'))

    *_, sale = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_ETH, '3')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '400'), receive=(A_BTC, '0.5')),
        *make_swap_events(
            Timestamp(FEBRUARY + 1), spend=(A_EUR, '400'), receive=(A_BTC, '0.5'),
            location_label=TEST_ADDR2,
        ),
        make_evm_event(MARCH, HistoryEventType.SPEND, '3'),
    ], price_map=price)
    assert calls == [A_ETH, A_BTC]
    filters = HistoryEventFilterQuery.make(identifiers=[sale])
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '75'
    run_cost_basis(
        database, historical_price_oracles=[HistoricalPriceOracle.COINGECKO],
        price_map={(A_ETH, MARCH): '150', (A_BTC, MARCH): '450'},
    )
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '-50'


@pytest.mark.parametrize('redeemed', [A_ETH, A_WETH])
@pytest.mark.parametrize('withdrawals', [(100,), (40, 60), (40, 65), (105,)])
def test_aave_supply_claim(
        database: DBHandler,
        redeemed: Asset,
        withdrawals: tuple[int, ...],
) -> None:
    """An unpaired V2 supply still belongs to the owner. Only interest adds new capital."""
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_ETH, '100')),
            *make_swap_events(FEBRUARY, spend=(A_EUR, '1000'), receive=(A_BTC, '1')),
            make_evm_event(
                MARCH, HistoryEventType.DEPOSIT, '100', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                counterparty=CPT_AAVE_V2,
            ),
        ])
        total = sum(withdrawals)
        prices = {(A_ETH, AUGUST): 15}
        if total > 100:
            prices[redeemed, Timestamp(AUGUST + len(withdrawals))] = 12
        sold, _, *_, final, _ = run_cost_basis(database, [
            *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1500')),
            *(make_evm_event(
                Timestamp(AUGUST + i), HistoryEventType.WITHDRAWAL, str(amount),
                HistoryEventSubType.REDEEM_WRAPPED, asset=redeemed, counterparty=CPT_AAVE_V2,
            ) for i, amount in enumerate(withdrawals, start=1)),
            *make_swap_events(NEXT_YEAR, spend=(redeemed, str(total)), receive=(A_EUR, '1500')),
        ], prices)

    entries = query_events_cost_basis(database, [sold, final])['entries']
    assert entries[str(sold)][0]['portfolio_value'] == '3000'
    assert entries[str(sold)][0]['basis_removed'] == '1000'
    assert entries[str(final)][0]['basis_removed'] == str(1000 + (total - 100) * 12)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('quote', [100, None])
@pytest.mark.parametrize('repaid', [False, True])
def test_debt_marker_is_not_an_asset(database: DBHandler, quote: int | None, repaid: bool) -> None:
    """The borrowed tokens are held, but the liability minted alongside them has no value here."""
    debt = Asset('eip155:1/erc20:0xF63B34710400CAd3e044cFfDcAb00a0f32E33eCf')
    draw, repay = make_evm_tx_hash(), make_evm_tx_hash()
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        taxable=False, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    events = [
        *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_BTC, '1')),
        make_evm_event(
            FEBRUARY, HistoryEventType.RECEIVE, '10', HistoryEventSubType.RECEIVE_WRAPPED,
            asset=debt, counterparty=CPT_AAVE_V2, tx_ref=draw,
        ),
        make_evm_event(
            FEBRUARY, HistoryEventType.RECEIVE, '10', HistoryEventSubType.GENERATE_DEBT,
            counterparty=CPT_AAVE_V2, tx_ref=draw, sequence_index=1,
        ),
    ]
    if repaid:
        events.extend((
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '10', HistoryEventSubType.RETURN_WRAPPED,
                asset=debt, counterparty=CPT_AAVE_V2, tx_ref=repay,
            ),
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '10', HistoryEventSubType.PAYBACK_DEBT,
                counterparty=CPT_AAVE_V2, tx_ref=repay, sequence_index=1,
            ),
        ))
    events.extend(make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1500')))
    *_, sale, _ = run_cost_basis(database, events, {
        (A_ETH, FEBRUARY): 100, (A_ETH, MARCH): 100, (A_ETH, AUGUST): 100,
        (debt, FEBRUARY): quote, (debt, MARCH): quote, (debt, AUGUST): quote,
    })
    entry = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert entry['portfolio_value'] == ('1500' if repaid else '2500')
    assert entry['basis_removed'] == ('1000' if repaid else '600')
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('fee', [False, True])
@pytest.mark.parametrize('exiting', [False, True])
def test_pending_pool_holdings(database: DBHandler, fee: bool, exiting: bool) -> None:
    """Preserve capital through a fee and value both sides of a partly settled LP transfer."""
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, accounting_treatment=TxAccountingTreatment.LIQUIDITY_POOL,
        )
    add_accounting_rule(database, HistoryEventType.SPEND)
    tx = make_evm_tx_hash()
    events = make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1'))
    assets = (A_DAI, A_USDC)
    if exiting:
        events.extend(make_swap_events(FEBRUARY, spend=(A_EUR, '1000'), receive=(A_WETH, '1')))
        events.extend((
            make_evm_event(
                MARCH, HistoryEventType.SPEND, '1', HistoryEventSubType.RETURN_WRAPPED,
                asset=A_WETH, tx_ref=tx, counterparty='curve',
            ),
            *(make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, '500', HistoryEventSubType.REDEEM_WRAPPED,
                asset=asset, tx_ref=tx, sequence_index=idx, counterparty='curve',
            ) for idx, asset in zip((1, 3), assets, strict=True)),
        ))
    else:
        for i, asset in enumerate(assets):
            events.extend(make_swap_events(
                Timestamp(FEBRUARY + i), spend=(A_EUR, '500'), receive=(asset, '500'),
            ))
        events.extend((
            *(make_evm_event(
                MARCH, HistoryEventType.DEPOSIT, '500', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                asset=asset, tx_ref=tx, sequence_index=i, counterparty='curve',
            ) for i, asset in enumerate(assets)),
            make_evm_event(
                MARCH, HistoryEventType.RECEIVE, '1', HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_WETH, tx_ref=tx, sequence_index=3, counterparty='curve',
            ),
        ))
    events.insert(-1, make_evm_event(
        MARCH, HistoryEventType.SPEND, '1',
        HistoryEventSubType.FEE if fee else HistoryEventSubType.NONE,
        tx_ref=tx, sequence_index=2, counterparty='curve' if fee else None,
    ))
    events.extend(make_swap_events(
        AUGUST, spend=(A_DAI, '500') if exiting else (A_WETH, '1'), receive=(A_EUR, '1500'),
    ))
    *_, middle, _, sale, _ = run_cost_basis(database, events, {
        (A_ETH, MARCH): 100, (A_DAI, MARCH): 1, (A_USDC, MARCH): 1, (A_USDC, AUGUST): 3,
    })
    entries = query_events_cost_basis(database, [middle, sale])['entries']
    if not fee:
        assert entries[str(middle)][0]['portfolio_value'] == '1100'
    expected = 1100 if fee else 1000
    assert entries[str(sale)][0]['basis_removed'] == str(expected // 2 if exiting else expected)
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


def test_portfolio_eth2_uses_eth_price(database: DBHandler) -> None:
    """The quote repair form needs the ETH pair even when the disposal itself is in BTC."""
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '500'), receive=(A_ETH2, '1')),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '1000'), receive=(A_BTC, '1')),
        *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '1500')),
    ], treat_eth2_as_eth=False)
    issue_id, = query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make())
    issue = DataIssuesManager(database).get_issue(issue_id)
    assert issue.event_identifier == sale
    assert issue.asset == A_ETH2.identifier
    assert issue.price_asset == A_ETH.identifier


@pytest.mark.parametrize('interval', [1, 10000])
def test_portfolio_multiple_price_gaps(database: DBHandler, interval: int) -> None:
    """Every missing acquisition affects subsequent sales until the portfolio is empty."""
    add_nontaxable_receive_rule(database)
    prices = {
        (A_BTC, MARCH): 200, (A_ETH, MARCH): 100, (A_DAI, MARCH): 1,
        (A_BTC, AUGUST): 200, (A_ETH, AUGUST): 100,
        (A_ETH, NEXT_YEAR): 120,
    }
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        first, second, *_ = run_cost_basis(database, [
            make_evm_event(JANUARY, HistoryEventType.RECEIVE, asset=A_BTC),
            make_evm_event(FEBRUARY, HistoryEventType.RECEIVE, asset=A_ETH),
            *make_swap_events(
                Timestamp(FEBRUARY + 1), spend=(A_EUR, '100'), receive=(A_DAI, '100'),
            ),
        ], prices)
        sale, _, last, _, btc, _, eth, _, _, _, fresh, _ = run_cost_basis(database, [
            *make_swap_events(MARCH, spend=(A_DAI, '50'), receive=(A_EUR, '60')),
            *make_swap_events(AUGUST, spend=(A_DAI, '50'), receive=(A_EUR, '65')),
            *make_swap_events(NEXT_YEAR, spend=(A_BTC, '1'), receive=(A_EUR, '210')),
            *make_swap_events(
                Timestamp(NEXT_YEAR + 1), spend=(A_ETH, '1'), receive=(A_EUR, '130'),
            ),
            *make_swap_events(Timestamp(NEXT_YEAR + 2), spend=(A_EUR, '1'), receive=(A_DAI, '1')),
            *make_swap_events(Timestamp(NEXT_YEAR + 3), spend=(A_DAI, '1'), receive=(A_EUR, '2')),
        ], prices)
    for selected, affected in (
        ([sale], [sale]), ([last], [last]),
        ([sale, last, btc, eth, fresh], [sale, last, btc, eth]),
    ):
        dependencies = PnlPriceDependencies()
        issues = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(identifiers=selected),
            price_dependencies=dependencies,
        )
        assert len(issues) == 2
        assert dependencies.impact(first) == dependencies.impact(second) == {
            'direct': False,
            'affected_events_count': len(affected),
            'affected_event_ids': affected,
        }


@pytest.mark.parametrize('price', [5, None])
def test_mixed_portfolio_receipt(database: DBHandler, price: int | None) -> None:
    """Only the two new FARM units add cost. The three returned units already cost €6."""
    farm = Asset(FARM_TOKEN_ID)
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_HARVEST_FINANCE,
    )
    stake = make_evm_event(
        FEBRUARY, HistoryEventType.STAKING, '3', HistoryEventSubType.DEPOSIT_ASSET, farm,
        counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
    )
    stake.extra_data = {'harvest_shares_before': '0', 'harvest_shares_after': str(3 * 10**18)}
    *_, returned, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '6'), receive=(farm, '3')),
        stake,
        make_evm_event(
            MARCH, HistoryEventType.STAKING, '5', HistoryEventSubType.REMOVE_ASSET, farm,
            counterparty=CPT_HARVEST_FINANCE, address=HARVEST_AUTO_STAKE,
        ),
        *make_swap_events(AUGUST, spend=(farm, '5'), receive=(A_EUR, '35')),
    ], {(farm, MARCH): price}, auto_create_profit_events=False)
    entries = query_events_cost_basis(database, [returned, sale])['entries']
    receipt, = (row for row in entries[str(returned)] if row['direction'] == 'receive')
    assert receipt['portfolio_cost_added'] == ('10' if price else None)
    assert entries[str(sale)][0]['basis_removed'] == ('16' if price else None)
    assert entries[str(sale)][0]['realized_pnl'] == ('19' if price else None)


@pytest.mark.parametrize('bridge', [True, False])
@pytest.mark.parametrize('quote', [125, None])
def test_french_standalone_transfer(database: DBHandler, bridge: bool, quote: int | None) -> None:
    """Unlinked transfer legs cannot establish a second purchase at the arrival price."""
    outgoing, incoming = (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
    ) if bridge else (
        (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.SPEND),
        (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.RECEIVE),
    )
    *_, receipt, sale, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        make_evm_event(FEBRUARY, outgoing[0], event_subtype=outgoing[1]),
        make_evm_event(
            MARCH, incoming[0], event_subtype=incoming[1], location_label=TEST_ADDR2,
        ),
        *make_swap_events(
            AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '150'), location_label=TEST_ADDR2,
        ),
    ], {(A_ETH, MARCH): quote})
    rows = query_events_cost_basis(database, [receipt, sale])['entries']
    assert rows[str(sale)][0]['basis_removed'] == '100'
    assert rows[str(sale)][0]['realized_pnl'] == '50'
    assert rows[str(receipt)][0]['portfolio_cost_added'] == '0'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('priced', [False, True])
@pytest.mark.parametrize('gas', [False, True, None])
def test_french_expensed_final_units(database: DBHandler, gas: bool | None, priced: bool) -> None:
    """A new investment starts with a clean capital total even when gas costs are disabled."""
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE,
        counterparty=CPT_GAS,
        rule=BaseEventSettings(
            taxable=True, count_entire_amount_spend=True, count_cost_basis_pnl=True,
        ),
        links={'taxable': 'include_gas_costs', 'count_entire_amount_spend': 'include_gas_costs'},
    )
    add_nontaxable_receive_rule(database)
    run_cost_basis(database, [
        *(make_swap_events(JANUARY, spend=(A_EUR, '10'), receive=(A_ETH, '0.01')) if priced else
          [make_evm_event(JANUARY, HistoryEventType.RECEIVE, '0.01')]),
        make_evm_event(
            FEBRUARY, HistoryEventType.SPEND, '0.01',
            HistoryEventSubType.FEE if gas is not None else HistoryEventSubType.NONE,
            counterparty=CPT_GAS if gas is not None else None,
        ),
    ], {(A_ETH, FEBRUARY): 1000}, include_gas_costs=bool(gas))
    _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(MARCH, spend=(A_EUR, '200'), receive=(A_BTC, '1')),
        *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '250')),
    ])
    disposal = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert disposal['basis_removed'] == '200'
    assert disposal['realized_pnl'] == '50'


@pytest.mark.parametrize('missing_payment', [False, True])
def test_french_multiple_unpriced_fees(database: DBHandler, missing_payment: bool) -> None:
    """Both fee quotes on an earlier purchase can change the same filtered BTC sale."""
    payment = Asset('CHF') if missing_payment else A_EUR
    tx = make_evm_tx_hash()
    paid, _, usd, gbp, _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(
            JANUARY, spend=(payment, '100'), receive=(A_ETH, '1'), fee=(A_USD, '1'),
            tx_ref=tx,
        ),
        make_evm_event(
            JANUARY, HistoryEventType.TRADE, '2', HistoryEventSubType.FEE,
            asset=A_GBP, tx_ref=tx, sequence_index=3,
        ),
        *make_swap_events(FEBRUARY, spend=(A_EUR, '100'), receive=(A_BTC, '1')),
        *make_swap_events(AUGUST, spend=(A_BTC, '1'), receive=(A_EUR, '200')),
    ], {(A_ETH, AUGUST): 150})
    dependencies = PnlPriceDependencies()
    issue_ids = query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(identifiers=[sale]),
        price_dependencies=dependencies,
    )
    expected = {usd, gbp, paid} if missing_payment else {usd, gbp}
    with database.conn.read_snapshot_ctx() as cursor:
        issues, count, impacts = DataIssuesManager(database).list_report_issues(
            dependencies, cursor, DataIssuesFilterQuery.make(
                issue_ids=issue_ids, kinds=[IssueKind.MISSING_PRICE.value], limit=10, offset=0,
            ),
        )
    assert count == len(expected)
    assert {issue.event_identifier for issue in issues} == expected
    assert {
        issue.event_identifier: impacts[issue.id]['affected_event_ids'] for issue in issues
    } == {event_id: [sale] for event_id in expected}


def test_french_active_holdings(database: DBHandler) -> None:
    """Closed positions retain their history without slowing every later valuation."""
    with database.conn.read_ctx() as cursor:
        lots = BucketLots[Bucket](database.get_settings(cursor))
    portfolio = FrancePortfolio(MagicMock(lots=lots, ignored_asset_ids=set()), None)
    with patch.object(lots, 'amount_remaining', wraps=lots.amount_remaining) as lookups:
        for i in range(64):
            bucket = Bucket('ethereum', None, None, f'asset{i}')
            lots.obtain(bucket, str(i), ONE, ONE, JANUARY)
            lots.spend(bucket, A_ETH, ONE, FEBRUARY)
            assert lots.has_bucket(bucket)
            assert portfolio._holdings() == {}
        assert lookups.call_count <= 128

    reopened = Bucket('ethereum', None, None, 'asset0')
    lots.obtain(reopened, '64', ONE, ONE, MARCH)
    assert portfolio._holdings() == {'asset0': ONE}
    fork = reopened._replace(asset='fork')
    assert lots.inherit_lots(reopened, fork, JANUARY)
    assert portfolio._holdings() == {'asset0': ONE, 'fork': ONE}
    state = lots.serialize_state()
    lots.spend(reopened, A_ETH, ONE, AUGUST)
    assert portfolio._holdings() == {'fork': ONE}
    lots.drop_bucket(fork)
    assert portfolio._holdings() == {}
    lots.restore_state(*state)
    assert portfolio._holdings() == {'asset0': ONE, 'fork': ONE}


@pytest.mark.parametrize('receipt', [HistoryEventSubType.GENERATE_DEBT, HistoryEventSubType.NONE])
def test_french_receipt_quote_timing(database: DBHandler, receipt: HistoryEventSubType) -> None:
    """A loan needs a quote at sale. An external acquisition needs one on receipt as well."""
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, receipt, taxable=False, count_cost_basis_pnl=False,
    )
    _, _, received, sold, _ = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '1000'), receive=(A_BTC, '1')),
        make_evm_event(FEBRUARY, HistoryEventType.RECEIVE, '10', receipt),
        *make_swap_events(MARCH, spend=(A_BTC, '1'), receive=(A_EUR, '1500')),
    ])
    loan = receipt == HistoryEventSubType.GENERATE_DEBT
    rows = query_events_cost_basis(database, [received, sold])['entries']
    assert rows[str(received)][0]['basis_source'] == ('free_acquisition' if loan else 'zero_cost')
    assert rows[str(sold)][0]['basis_removed'] is None
    status = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)['report_readiness']
    assert status['ready'] is False
    assert status['open_issues_by_kind'] == {'missing_price': 1 if loan else 2}


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('bridge', [True, False])
@pytest.mark.parametrize('fee_order', ['before', 'between', 'after'])
def test_french_transfer_gap(
        database: DBHandler,
        interval: int,
        bridge: bool,
        fee_order: str,
) -> None:
    outgoing, incoming = (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
    ) if bridge else (
        (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.SPEND),
        (HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.RECEIVE),
    )
    fee_time = {'before': FEBRUARY - 1, 'between': FEBRUARY + 1, 'after': MARCH + 1}
    fee = make_evm_event(
        Timestamp(fee_time[fee_order]), HistoryEventType.SPEND, '0.01',
        HistoryEventSubType.FEE, counterparty=CPT_GAS,
    )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '101'), receive=(A_ETH, '1.01')),
            make_evm_event(FEBRUARY, outgoing[0], event_subtype=outgoing[1]),
            *([fee] if fee_order != 'after' else []),
        ], include_gas_costs=False)
        *_, sale, _ = run_cost_basis(database, [
            make_evm_event(
                MARCH, incoming[0], event_subtype=incoming[1], location_label=TEST_ADDR2,
            ),
            *([fee] if fee_order == 'after' else []),
            *make_swap_events(
                AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '150'), location_label=TEST_ADDR2,
            ),
        ])
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['realized_pnl'] == '49'
    assert sold['basis_removed'] == '101'
    assert query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make()) == set()


@pytest.mark.parametrize('interval', [1, 10000])
@pytest.mark.parametrize('repaid', [False, True])
@pytest.mark.parametrize('known_cost', [False, True])
def test_french_final_debit(
        database: DBHandler,
        interval: int,
        repaid: bool,
        known_cost: bool,
) -> None:
    """A repayment or a loss empties the portfolio including stale price dependencies."""
    add_nontaxable_receive_rule(database)
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', interval):
        run_cost_basis(database, [
            *(make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_BTC, '1')) if known_cost
              else [make_evm_event(JANUARY, HistoryEventType.RECEIVE, asset=A_BTC)]),
            make_evm_event(
                FEBRUARY, HistoryEventType.RECEIVE, '1', HistoryEventSubType.GENERATE_DEBT,
                counterparty=CPT_AAVE_V2,
            ),
            *make_swap_events(MARCH, spend=(A_BTC, '1'), receive=(A_EUR, '200')),
            make_evm_event(
                AUGUST, HistoryEventType.SPEND if repaid else HistoryEventType.LOSS,
                event_subtype=HistoryEventSubType.PAYBACK_DEBT if repaid else HistoryEventSubType.NONE,  # noqa: E501
                counterparty=CPT_AAVE_V2 if repaid else None,
            ),
        ], {(A_ETH, MARCH): 200})
        _, _, sale, _ = run_cost_basis(database, [
            *make_swap_events(NEXT_YEAR, spend=(A_EUR, '200'), receive=(A_BTC, '1')),
            *make_swap_events(
                Timestamp(NEXT_YEAR + 1), spend=(A_BTC, '1'), receive=(A_EUR, '250'),
            ),
        ])
    sold = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert sold['basis_removed'] == '200'
    assert sold['realized_pnl'] == '50'


@pytest.mark.parametrize('method', [CostBasisMethod.FRANCE, CostBasisMethod.FIFO])
def test_cost_basis_switch_before_issue_write(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """Switch back after calculating a different shortfall but before flushing it."""
    other = CostBasisMethod.FIFO if method == CostBasisMethod.FRANCE else CostBasisMethod.FRANCE
    run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        *make_swap_events(
            AUGUST, spend=(A_ETH, '2'), receive=(A_EUR, '300'), location_label=TEST_ADDR2,
        ),
    ], method=method, wallet_based_cost_tracking=True)
    manager = DataIssuesManager(database)
    issue_id, = query_pnl_report_open_issue_ids(database, HistoryEventFilterQuery.make())
    original = manager.resolve_manually(issue_id, note='airdrop', disposition='confirm_zero_basis')
    write = cost_basis._write_cost_basis_issues

    def switch_back() -> None:
        with database.user_write() as cursor:
            database.set_settings(cursor, ModifiableDBSettings(cost_basis_method=method))

    def interleave(db: DBHandler, context: cost_basis._CostBasisPass) -> None:
        if context.pending_issues and context.settings.cost_basis_method == other:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(switch_back).result(timeout=8)
        write(db, context)

    with patch.object(cost_basis, '_write_cost_basis_issues', interleave):
        run_cost_basis(database, method=other)
    restored = manager.get_issue(issue_id)
    assert restored.state == original.state
    assert restored.payload == original.payload
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
