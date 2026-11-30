import json
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.lots import CostBasisDirection
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    PnlEventCategory,
    PnlRuleScope,
    RuleResolver,
    classify_pnl_event_category,
    format_rule_label,
    get_missing_lot_remainder,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.export.explorers import (
    DEFAULT_TRANSACTION_EXPLORERS,
    build_explorer_tx_url,
    get_explorer_tx_base_url,
    get_transaction_explorers,
)
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_USD
from rotkehlchen.constants.timing import YEAR_IN_SECONDS
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueSeverity, IssueState
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Price, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress

pytestmark = pytest.mark.accounting_update

# 2023-06-01T00:00:00Z, 2025-01-15T00:00:00Z, 2025-02-15T00:00:00Z
TS_2023_JUN: Final = Timestamp(1685577600)
TS_2025_JAN: Final = Timestamp(1736899200)
TS_2025_FEB: Final = Timestamp(1739577600)


def _evm_event(
        timestamp: Timestamp,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        asset: Asset = A_ETH,
        amount: str = '1',
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: str = TEST_ADDR1,
        counterparty: str | None = None,
        sequence_index: int = 0,
        address: ChecksumEvmAddress | None = None,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=sequence_index,
        timestamp=TimestampMS(timestamp * 1000),
        location=location,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        location_label=location_label,
        counterparty=counterparty,
        address=address,
    )


def _insert_data_issue(
        database: DBHandler,
        *,
        kind: IssueKind,
        location: str,
        location_label: str = '',
        protocol: str = '',
        asset: str = '',
        event_identifier: int | None = None,
        state: IssueState = IssueState.OPEN,
) -> None:
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO data_issues('
            'kind, location, location_label, protocol, asset, event_identifier, '
            'ts_start, ts_end, severity, state, payload_json, created_at'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                kind.value,
                location,
                location_label,
                protocol,
                asset,
                event_identifier,
                TS_2025_JAN * 1000,
                TS_2025_FEB * 1000,
                IssueSeverity.WARNING.value,
                state.value,
                '{}',
                TS_2025_JAN,
            ),
        )


def test_explorer_url_helpers() -> None:
    defaults = get_transaction_explorers('')
    assert defaults == DEFAULT_TRANSACTION_EXPLORERS
    assert defaults is not DEFAULT_TRANSACTION_EXPLORERS

    custom_settings = json.dumps({
        'explorers': {
            SupportedBlockchain.ETHEREUM.serialize(): {'transaction': 'https://eth.blockscout.com/tx/'},
            SupportedBlockchain.OPTIMISM.serialize(): {'transaction': ''},  # ignored when empty
        },
    })
    overridden = get_transaction_explorers(custom_settings)
    assert overridden[SupportedBlockchain.ETHEREUM] == 'https://eth.blockscout.com/tx/'
    assert (
        overridden[SupportedBlockchain.OPTIMISM] ==
        DEFAULT_TRANSACTION_EXPLORERS[SupportedBlockchain.OPTIMISM]
    )

    assert get_transaction_explorers('{not-json') == DEFAULT_TRANSACTION_EXPLORERS
    assert get_explorer_tx_base_url(LOCATION_ETHEREUM, overridden) == 'https://eth.blockscout.com/tx/'
    assert get_explorer_tx_base_url(LOCATION_KRAKEN, overridden) is None
    assert get_explorer_tx_base_url(LOCATION_BITCOIN, overridden) is None

    assert (
        build_explorer_tx_url(LOCATION_ETHEREUM, '0xabc', overridden) ==
        'https://eth.blockscout.com/tx/0xabc'
    )
    assert build_explorer_tx_url(LOCATION_ETHEREUM, None, overridden) == ''
    assert build_explorer_tx_url(LOCATION_ETHEREUM, '', overridden) == ''
    assert build_explorer_tx_url(LOCATION_KRAKEN, 'trade-1', overridden) == ''


def test_classify_pnl_event_category() -> None:
    disposal_rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=False,
        count_cost_basis_pnl=True,
    )
    fee_rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=True,
        count_cost_basis_pnl=True,
    )

    assert classify_pnl_event_category(
        direction=CostBasisDirection.RECEIVE,
        event_type=HistoryEventType.STAKING,
        event_subtype=HistoryEventSubType.REWARD,
        entry_type=HistoryBaseEntryType.HISTORY_EVENT,
        rule=None,
    ) == PnlEventCategory.STAKING_REWARD
    assert classify_pnl_event_category(
        direction=CostBasisDirection.RECEIVE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.BLOCK_PRODUCTION,
        entry_type=HistoryBaseEntryType.ETH_BLOCK_EVENT,
        rule=None,
    ) == PnlEventCategory.STAKING_REWARD
    assert classify_pnl_event_category(
        direction=CostBasisDirection.RECEIVE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP,
        entry_type=HistoryBaseEntryType.EVM_EVENT,
        rule=None,
    ) == PnlEventCategory.INCOME
    assert classify_pnl_event_category(
        direction=CostBasisDirection.SPEND,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        entry_type=HistoryBaseEntryType.EVM_EVENT,
        rule=disposal_rule,
    ) == PnlEventCategory.FEE
    assert classify_pnl_event_category(
        direction=CostBasisDirection.SPEND,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        entry_type=HistoryBaseEntryType.EVM_EVENT,
        rule=fee_rule,
    ) == PnlEventCategory.FEE
    assert classify_pnl_event_category(
        direction=CostBasisDirection.SPEND,
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        entry_type=HistoryBaseEntryType.EVM_EVENT,
        rule=disposal_rule,
    ) == PnlEventCategory.DISPOSAL


def test_summary_aggregation_parity_and_fval_exactness(database: DBHandler) -> None:
    """All 4 breakdowns reconcile exactly to totals with FVal precision across categories."""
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
    rules_db.add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=True,
            count_cost_basis_pnl=True,
        ),
        links={},
    )
    rules_db.add_accounting_rule(
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
        ),
        links={},
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            # Acquisitions (pre-period or earlier):
            # 1) Long-term BTC acquired in 2023 (> 1 year before 2025-02 -> tax-free!)
            _evm_event(
                timestamp=TS_2023_JUN,
                event_type=HistoryEventType.RECEIVE,
                asset=A_BTC,
                amount='0.1',
                location=LOCATION_OPTIMISM,
            ),
            # 2) Short-term ETH acquired in 2025-01 at 1000.1 -> spent 0.2 at 2000.2
            #    and 0.1 as a fee at 2000.2
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN - 600),
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                amount='0.5',
                location=LOCATION_ETHEREUM,
            ),
            # 3) Short-term DAI acquired at 1.5 -> sold at 1.0 (loss)
            _evm_event(
                timestamp=Timestamp(TS_2025_FEB - 600),
                event_type=HistoryEventType.RECEIVE,
                asset=A_DAI,
                amount='100',
                location=LOCATION_ETHEREUM,
            ),
            # Realized events in 2025:
            # A) ETH disposal in Jan 2025: proceeds = 0.2 * 2000.2 = 400.04,
            #    basis = 0.2 * 1000.1 = 200.02, taxable_pnl = 200.02
            _evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                amount='0.2',
                location=LOCATION_ETHEREUM,
            ),
            # B) ETH fee in Jan 2025: proceeds = 0.1 * 2000.2 = 200.02,
            #    basis = 0.1 * 1000.1 = 100.01,
            #    realized_pnl = -200.02 + (200.02 - 100.01) = -100.01
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN + 60),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount='0.1',
                location=LOCATION_ETHEREUM,
            ),
            # C) Kraken staking reward in Jan 2025: 0.3 ETH at 2000.2 = 600.06
            HistoryEvent(
                group_identifier='kraken-stake-1',
                sequence_index=0,
                timestamp=TimestampMS((TS_2025_JAN + 120) * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_type=HistoryEventType.STAKING,
                event_subtype=HistoryEventSubType.REWARD,
                asset=A_ETH,
                amount=FVal('0.3'),
            ),
            # D) Tax-free BTC disposal in Feb 2025: proceeds = 0.1 * 50000.3 = 5000.03,
            #    basis = 0.1 * 20000.1 = 2000.01, taxfree_pnl = 3000.02
            _evm_event(
                timestamp=TS_2025_FEB,
                event_type=HistoryEventType.SPEND,
                asset=A_BTC,
                amount='0.1',
                location=LOCATION_OPTIMISM,
            ),
            # E) Taxable DAI disposal at a loss in Feb 2025: proceeds = 100 * 1.0 = 100,
            #    basis = 100 * 1.5 = 150, taxable_pnl = -50
            _evm_event(
                timestamp=Timestamp(TS_2025_FEB + 60),
                event_type=HistoryEventType.SPEND,
                asset=A_DAI,
                amount='100',
                location=LOCATION_ETHEREUM,
            ),
            # F) Taxable airdrop income in Feb 2025: 10 DAI at 1.0 = 10
            _evm_event(
                timestamp=Timestamp(TS_2025_FEB + 120),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_DAI,
                amount='10',
                location=LOCATION_ETHEREUM,
            ),
            # G) Non-taxable internal transfer of 0.1 ETH between owned addresses (excluded from PnL)  # noqa: E501
            _evm_event(
                timestamp=Timestamp(TS_2025_FEB + 180),
                event_type=HistoryEventType.TRANSFER,
                asset=A_ETH,
                amount='0.1',
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ),
        ])

    prices: dict[tuple[Asset, Timestamp], FVal] = {
        (A_BTC, TS_2023_JUN): FVal('20000.1'),
        (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1000.1'),
        (A_DAI, Timestamp(TS_2025_FEB - 600)): FVal('1.5'),
        (A_ETH, TS_2025_JAN): FVal('2000.2'),
        (A_ETH, Timestamp(TS_2025_JAN + 60)): FVal('2000.2'),
        (A_ETH, Timestamp(TS_2025_JAN + 120)): FVal('2000.2'),
        (A_BTC, TS_2025_FEB): FVal('50000.3'),
        (A_DAI, Timestamp(TS_2025_FEB + 60)): FVal('1'),
        (A_DAI, Timestamp(TS_2025_FEB + 120)): FVal('1'),
    }

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(prices[from_asset, timestamp])

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Query 2025 only (excludes 2023 acquisition)
    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(TS_2025_JAN - 1000),
            to_ts=Timestamp(TS_2025_FEB + 1000),
        ),
    )

    assert summary['profit_currency'] == 'EUR'
    assert summary['method'] == 'fifo'
    assert summary['health'] == {
        'stale': False,
        'unprocessed_from_ts': None,
        'open_data_issues': {'total': 0, 'by_kind': {}},
    }
    assert set(summary['settings'].keys()) == set(COST_BASIS_SETTINGS)
    assert summary['settings']['main_currency'] == 'EUR'
    assert summary['settings']['cost_basis_method'] == 'fifo'
    assert summary['settings']['taxfree_after_period'] == YEAR_IN_SECONDS

    totals = summary['totals']
    # Disposals taxable: +200.02 (ETH) - 50 (DAI) = +150.02
    # Income taxable: +600.06 (staking) + 10 (airdrop) = +610.06
    # Fees taxable: -100.01 (ETH fee)
    # Total taxable: 150.02 + 610.06 - 100.01 = 660.07
    # Total taxfree: 3000.02 (BTC)
    # Total PnL: 3660.09
    assert totals['disposals_taxable_pnl'] == '150.02'
    assert totals['income_taxable_pnl'] == '610.06'
    assert totals['fees_taxable_pnl'] == '-100.01'
    assert totals['taxable_pnl'] == '660.07'
    assert totals['taxfree_pnl'] == '3000.02'
    assert totals['total_pnl'] == '3660.09'
    assert (
        FVal(totals['disposals_taxable_pnl']) +
        FVal(totals['income_taxable_pnl']) +
        FVal(totals['fees_taxable_pnl']) == FVal(totals['taxable_pnl'])
    )
    assert totals['proceeds'] == '6310.15'
    assert totals['basis_removed'] == '2450.04'
    assert totals['num_events'] == 6
    assert totals['num_unpriced_events'] == 0
    assert totals['lots_consumed_count'] == 4
    assert totals['taxfree_lots_count'] == 1

    # Insights
    assert summary['insights'] == {
        'top_gainer': {'asset': A_BTC.identifier, 'total_pnl': '3000.02'},
        'largest_loss': {'asset': A_DAI.identifier, 'total_pnl': '-40'},  # -50 disposal + 10 airdrop  # noqa: E501
        'deductible_fees': '-100.01',
    }

    # Exact aggregation parity across all 4 breakdowns
    for name in ('by_category', 'by_asset', 'by_location', 'by_month'):
        rows = summary['breakdowns'][name]
        assert sum((FVal(r['realized_pnl']) for r in rows), start=ZERO) == FVal(totals['taxable_pnl']), name  # noqa: E501
        assert sum((FVal(r['taxfree_pnl']) for r in rows), start=ZERO) == FVal(totals['taxfree_pnl']), name  # noqa: E501
        assert sum((FVal(r['total_pnl']) for r in rows), start=ZERO) == FVal(totals['total_pnl']), name  # noqa: E501
        assert sum((FVal(r['proceeds']) for r in rows), start=ZERO) == FVal(totals['proceeds']), name  # noqa: E501
        assert sum((FVal(r['basis_removed']) for r in rows), start=ZERO) == FVal(totals['basis_removed']), name  # noqa: E501
        assert sum(r['num_events'] for r in rows) == totals['num_events'], name

    assert [r['key'] for r in summary['breakdowns']['by_category']] == [
        'disposal',
        'staking_reward',
        'income',
        'fee',
    ]
    assert [r['key'] for r in summary['breakdowns']['by_month']] == ['2025-01', '2025-02']

    # Export counts match expected rows
    assert summary['export_counts']['pnl_events'] == 6
    assert summary['export_counts']['lot_disposals'] == 4
    expected_summary_rows = sum(
        len(summary['breakdowns'][k])
        for k in ('by_category', 'by_asset', 'by_location', 'by_month')
    ) + 1
    assert summary['export_counts']['summary'] == expected_summary_rows
    assert summary['export_counts']['rules_and_settings'] == (
        5 + len(COST_BASIS_SETTINGS) + 4 + len(summary['applied_rules'])
    )
    assert len(DEFAULT_PNL_EXPORT_FILES) == 4


def test_summary_rule_attribution(database: DBHandler) -> None:
    """Verify default, protocol, event override, and unruled event attribution."""
    rules_db = DBAccountingRules(database)
    recv_rule_id = rules_db.add_accounting_rule(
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
    default_spend_rule_id = rules_db.add_accounting_rule(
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
    protocol_rule_id = rules_db.add_accounting_rule(
        event_type=HistoryEventType.TRADE,
        event_subtype=HistoryEventSubType.SPEND,
        counterparty='uniswap-v3',
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
        links={},
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=Timestamp(TS_2025_JAN - 1000),
                event_type=HistoryEventType.RECEIVE,
                amount='10',
            ),
        )
        default_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                amount='1',
            ),
        )
        protocol_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 60),
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                counterparty='uniswap-v3',
                amount='2',
            ),
        )
        override_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 120),
                event_type=HistoryEventType.SPEND,
                amount='1',
            ),
        )
        unruled_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 180),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.DONATE,
                amount='1',
            ),
        )
    assert all(
        eid is not None
        for eid in (default_ev_id, protocol_ev_id, override_ev_id, unruled_ev_id)
    )
    assert override_ev_id is not None

    override_rule_id = rules_db.add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
        ),
        links={},
        event_ids=[override_ev_id],
    )

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(100) if timestamp < TS_2025_JAN else FVal(500))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Verify RuleResolver and format_rule_label directly
    resolver = RuleResolver(database)
    assert format_rule_label(None) == 'none'
    assert format_rule_label(
        resolver.resolve(default_ev_id, HistoryEventType.SPEND, HistoryEventSubType.NONE, None),  # type: ignore[arg-type]
    ) == 'spend/none'
    assert format_rule_label(
        resolver.resolve(
            protocol_ev_id,  # type: ignore[arg-type]
            HistoryEventType.TRADE,
            HistoryEventSubType.SPEND,
            'uniswap-v3',
        ),
    ) == 'trade/spend (uniswap-v3)'
    assert format_rule_label(
        resolver.resolve(override_ev_id, HistoryEventType.SPEND, HistoryEventSubType.NONE, None),
    ) == f'override #{override_rule_id}'

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['unruled_events_count'] == 1

    rules_by_id: dict[int, dict[str, Any]] = {
        rule['identifier']: rule for rule in summary['applied_rules']
    }
    assert set(rules_by_id.keys()) == {
        default_spend_rule_id,
        protocol_rule_id,
        override_rule_id,
    }
    assert recv_rule_id not in rules_by_id  # acquisition was before from_ts

    assert rules_by_id[default_spend_rule_id] == {
        'identifier': default_spend_rule_id,
        'scope': PnlRuleScope.DEFAULT.value,
        'event_type': 'spend',
        'event_subtype': 'none',
        'counterparty': None,
        'event_ids': None,
        'taxable': True,
        'count_cost_basis_pnl': True,
        'count_entire_amount_spend': False,
        'accounting_treatment': None,
        'matched_events': 1,
        'pnl_impact': '400',
    }
    assert rules_by_id[protocol_rule_id] == {
        'identifier': protocol_rule_id,
        'scope': PnlRuleScope.PROTOCOL.value,
        'event_type': 'trade',
        'event_subtype': 'spend',
        'counterparty': 'uniswap-v3',
        'event_ids': None,
        'taxable': True,
        'count_cost_basis_pnl': True,
        'count_entire_amount_spend': False,
        'accounting_treatment': 'swap',
        'matched_events': 1,
        'pnl_impact': '800',
    }
    assert rules_by_id[override_rule_id] == {
        'identifier': override_rule_id,
        'scope': PnlRuleScope.EVENT_OVERRIDE.value,
        'event_type': 'spend',
        'event_subtype': 'none',
        'counterparty': None,
        'event_ids': [override_ev_id],
        'taxable': False,
        'count_cost_basis_pnl': False,
        'count_entire_amount_spend': False,
        'accounting_treatment': None,
        'matched_events': 1,
        'pnl_impact': '0',
    }


def test_summary_data_health(database: DBHandler) -> None:
    """Verify staleness, unprocessed_from_ts, unpriced counts, and scoped open data issues."""
    # Never processed -> stale=True, unprocessed_from_ts=0
    initial = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert initial['health'] == {
        'stale': True,
        'unprocessed_from_ts': 0,
        'open_data_issues': {'total': 0, 'by_kind': {}},
    }

    rules_db = DBAccountingRules(database)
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
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN - 100),
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            _evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN + 60),
                event_type=HistoryEventType.RECEIVE,
                asset=A_BTC,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN + 120),
                event_type=HistoryEventType.SPEND,
                asset=A_BTC,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
        ])
        skipped_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 180),
                event_type=HistoryEventType.SPEND,
                asset=A_DAI,
                amount='0',
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
        )
    assert skipped_ev_id is not None

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH and timestamp == TS_2025_JAN:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        return Price(FVal(1000) if timestamp > TS_2025_JAN else FVal(100))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    # Open issues on active bucket (OPEN + UNRESOLVED + AUTO_REMEDIATING)
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        state=IssueState.OPEN,
    )
    _insert_data_issue(
        database,
        kind=IssueKind.UNMATCHED_BRIDGE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_BTC.identifier,
        state=IssueState.UNRESOLVED,
    )
    _insert_data_issue(
        database,
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        state=IssueState.AUTO_REMEDIATING,
    )
    # Event-scoped open issue on an event in period without an event_cost_basis row
    _insert_data_issue(
        database,
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_DAI.identifier,
        event_identifier=skipped_ev_id,
        state=IssueState.OPEN,
    )
    # Excluded: resolved and dismissed issues on active bucket
    _insert_data_issue(
        database,
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        state=IssueState.RESOLVED,
    )
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_BTC.identifier,
        state=IssueState.DISMISSED,
    )
    # Excluded: open issue on an inactive bucket (different address / chain)
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR2,
        asset=A_ETH.identifier,
        state=IssueState.OPEN,
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_unpriced_events'] == 1
    assert summary['totals']['num_events'] == 2
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset['ETH']['num_unpriced_events'] == 1
    assert by_asset['BTC']['num_unpriced_events'] == 0
    assert summary['health'] == {
        'stale': False,
        'unprocessed_from_ts': None,
        'open_data_issues': {
            'total': 4,
            'by_kind': {
                IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
                IssueKind.INVALID_EVENT_AMOUNT.value: 1,
                IssueKind.NEGATIVE_BALANCE.value: 1,
                IssueKind.UNMATCHED_BRIDGE.value: 1,
            },
        },
    }

    # Mark cost basis stale from a specific timestamp
    stale_ts_ms = TS_2025_JAN * 1000
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(stale_ts_ms),
        )

    stale_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert stale_summary['health']['stale'] is True
    assert stale_summary['health']['unprocessed_from_ts'] == stale_ts_ms


def test_summary_basis_transfer_rule_attribution(database: DBHandler) -> None:
    """BASIS_TRANSFER rules appear in applied_rules even though they write transfer rows."""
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
    basis_transfer_rule_id = rules_db.add_accounting_rule(
        event_type=HistoryEventType.MIGRATE,
        event_subtype=HistoryEventSubType.SPEND,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        ),
        links={},
    )

    tx_hash = make_evm_tx_hash()
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN - 600),
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                amount='2',
            ),
            EvmEvent(
                tx_ref=tx_hash,
                sequence_index=0,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.MIGRATE,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
            EvmEvent(
                tx_ref=tx_hash,
                sequence_index=1,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.MIGRATE,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                amount=FVal('2'),
                location_label=TEST_ADDR1,
            ),
        ])

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        return Price(FVal(1000))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 0
    assert summary['unruled_events_count'] == 0
    assert summary['export_counts']['acquisitions_and_transfers'] == 2
    assert summary['applied_rules'] == [{
        'identifier': basis_transfer_rule_id,
        'scope': PnlRuleScope.DEFAULT.value,
        'event_type': 'migrate',
        'event_subtype': 'spend',
        'counterparty': None,
        'event_ids': None,
        'taxable': False,
        'count_cost_basis_pnl': False,
        'count_entire_amount_spend': False,
        'accounting_treatment': 'basis transfer',
        'matched_events': 1,
        'pnl_impact': '0',
    }]


def test_summary_lot_disposals_missing_lot_and_fiat_fee(database: DBHandler) -> None:
    """Missing-lot crypto disposals add a remainder row, while fiat fees do not."""
    cost_basis_rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=False,
        count_cost_basis_pnl=True,
    )
    expense_only_rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=True,
        count_cost_basis_pnl=False,
    )
    assert get_missing_lot_remainder(
        asset_identifier=A_ETH.identifier,
        event_amount=FVal('2'),
        consumed_lots=[{'amount_consumed': '1'}],
        rule=cost_basis_rule,
    ) == FVal('1')
    assert get_missing_lot_remainder(
        asset_identifier=A_USD.identifier,
        event_amount=FVal('5'),
        consumed_lots=[],
        rule=cost_basis_rule,
    ) == ZERO
    assert get_missing_lot_remainder(
        asset_identifier=A_ETH.identifier,
        event_amount=FVal('2'),
        consumed_lots=[{'amount_consumed': '1'}],
        rule=expense_only_rule,
    ) == ZERO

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
        rule=cost_basis_rule,
        links={},
    )
    rules_db.add_accounting_rule(
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=True,
            count_cost_basis_pnl=True,
        ),
        links={},
    )

    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _evm_event(
                timestamp=Timestamp(TS_2025_JAN - 600),
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                amount='1',
            ),
            # Dispose 2 ETH when only 1 ETH lot exists -> 1 consumed lot + 1 missing_lot row
            _evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                amount='2',
            ),
            # Taxable fiat fee -> no lot disposal row should be counted
            HistoryEvent(
                group_identifier='fiat-fee-1',
                sequence_index=0,
                timestamp=TimestampMS((TS_2025_JAN + 60) * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USD,
                amount=FVal('5'),
            ),
        ])

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_USD:
            return Price(FVal('1'))
        return Price(FVal('100') if timestamp < TS_2025_JAN else FVal('200'))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 2
    assert summary['totals']['lots_consumed_count'] == 1
    assert summary['totals']['fees_taxable_pnl'] == '-5'
    assert summary['export_counts']['pnl_events'] == 2
    assert summary['export_counts']['lot_disposals'] == 2  # 1 consumed + 1 missing_lot; 0 for fiat


def test_summary_prior_period_blocked_bucket_surfaces_open_data_issue(
        database: DBHandler,
) -> None:
    """An open issue blocking a bucket before the queried period still surfaces in health."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        prior_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=TS_2023_JUN,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                asset=A_ETH,
                location=LOCATION_ETHEREUM,
                location_label=TEST_ADDR1,
            ),
        )
    assert prior_ev_id is not None

    # Open negative balance issue recorded in 2023; no event_cost_basis rows exist for 2025
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        event_identifier=prior_ev_id,
        state=IssueState.OPEN,
    )
    # Unrelated open issue on another bucket must stay excluded
    _insert_data_issue(
        database,
        kind=IssueKind.UNMATCHED_BRIDGE,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR2,
        asset=A_BTC.identifier,
        state=IssueState.OPEN,
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 0
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.NEGATIVE_BALANCE.value: 1},
    }
