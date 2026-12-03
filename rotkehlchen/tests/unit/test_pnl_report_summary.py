from typing import TYPE_CHECKING, Any, Final

import pytest

from rotkehlchen.accounting.cost_basis.lots import CostBasisDirection
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    RULES_AND_SETTINGS_STATIC_ROWS,
    PnlEventCategory,
    PnlRuleScope,
    RuleResolver,
    classify_pnl_event_category,
    format_rule_label,
    get_disposal_lots_and_amount,
    get_missing_lot_remainder,
    includes_lot_disposals,
    is_acquisition_or_transfer_row,
    is_pnl_event_row,
    load_cost_basis_event_rows,
    query_pnl_report_summary,
)
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_KFEE, A_USD, A_USDC
from rotkehlchen.constants.timing import YEAR_IN_SECONDS
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import COST_BASIS_SETTINGS, HistoryMappingState
from rotkehlchen.db.filtering import (
    HistoryEventFilterQuery,
    HistoryEventWithCounterpartyFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueSeverity, IssueState
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType, HistoryEvent
from rotkehlchen.history.events.structures.eth2 import (
    EthBlockEvent,
    EthDepositEvent,
    EthWithdrawalEvent,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import BTCAddress, Price, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = pytest.mark.accounting_update

# 2023-06-01T00:00:00Z, 2024-06-01T00:00:00Z, 2025-01-15T00:00:00Z, 2025-02-15T00:00:00Z
TS_2023_JUN: Final = Timestamp(1685577600)
TS_2024_JUN: Final = Timestamp(1717200000)
TS_2025_JAN: Final = Timestamp(1736899200)
TS_2025_FEB: Final = Timestamp(1739577600)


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
        ts_start: Timestamp = TS_2025_JAN,
        ts_end: Timestamp | None = None,
) -> None:
    resolved_ts_end = (
        TS_2025_FEB if ts_end is None and ts_start == TS_2025_JAN
        else ts_start if ts_end is None
        else ts_end
    )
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
                ts_start * 1000,
                resolved_ts_end * 1000,
                IssueSeverity.WARNING.value,
                state.value,
                '{}',
                ts_start,
            ),
        )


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
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.AIRDROP,
        count_cost_basis_pnl=False,
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    run_cost_basis(
        database=database,
        events=[
            # Acquisitions (1: long-term BTC > 1y -> tax-free; 2: ETH; 3: DAI)
            make_evm_event(
                TS_2023_JUN,
                HistoryEventType.RECEIVE,
                amount='0.1',
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
            ),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='0.5'),
            make_evm_event(
                Timestamp(TS_2025_FEB - 600),
                HistoryEventType.RECEIVE,
                amount='100',
                asset=A_DAI,
            ),
            # Realized events in 2025:
            # A) ETH disposal: proceeds=400.04, basis=200.02, taxable_pnl=+200.02
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='0.2'),
            # B) ETH fee: proceeds=200.02, basis=100.01, realized_pnl=-100.01
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.SPEND,
                amount='0.1',
                event_subtype=HistoryEventSubType.FEE,
            ),
            # C) Kraken staking reward: 0.3 ETH at 2000.2 = +600.06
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
            # D) Tax-free BTC disposal: proceeds=5000.03, basis=2000.01, taxfree_pnl=+3000.02
            make_evm_event(
                TS_2025_FEB,
                HistoryEventType.SPEND,
                amount='0.1',
                asset=A_BTC,
                location=LOCATION_OPTIMISM,
            ),
            # E) Taxable DAI loss: proceeds=100, basis=150, taxable_pnl=-50
            make_evm_event(
                Timestamp(TS_2025_FEB + 60),
                HistoryEventType.SPEND,
                amount='100',
                asset=A_DAI,
            ),
            # F) Taxable DAI airdrop: 10 DAI at 1.0 = +10
            make_evm_event(
                Timestamp(TS_2025_FEB + 120),
                HistoryEventType.RECEIVE,
                amount='10',
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_DAI,
            ),
            # G) Non-taxable internal transfer between owned addresses (excluded from PnL)
            make_evm_event(
                Timestamp(TS_2025_FEB + 180),
                HistoryEventType.TRANSFER,
                amount='0.1',
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ),
        ],
        price_map={
            (A_BTC, TS_2023_JUN): FVal('20000.1'),
            (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1000.1'),
            (A_DAI, Timestamp(TS_2025_FEB - 600)): FVal('1.5'),
            (A_ETH, TS_2025_JAN): FVal('2000.2'),
            (A_ETH, Timestamp(TS_2025_JAN + 60)): FVal('2000.2'),
            (A_ETH, Timestamp(TS_2025_JAN + 120)): FVal('2000.2'),
            (A_BTC, TS_2025_FEB): FVal('50000.3'),
            (A_DAI, Timestamp(TS_2025_FEB + 60)): FVal('1'),
            (A_DAI, Timestamp(TS_2025_FEB + 120)): FVal('1'),
        },
    )

    filter_query = HistoryEventFilterQuery.make(
        from_ts=Timestamp(TS_2025_JAN - 1000),
        to_ts=Timestamp(TS_2025_FEB + 1000),
    )
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)

    # Preloaded rows/settings/rule_resolver path must match standalone query verbatim
    with database.conn.read_ctx() as cursor:
        preloaded_summary = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
            settings=database.get_settings(cursor),
            rule_resolver=RuleResolver(database, cursor=cursor),
            rows=load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query),
            unprocessed_from_ts=None,
        )
    assert preloaded_summary == summary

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
    assert totals == {
        'disposals_taxable_pnl': '150.02',
        'income_taxable_pnl': '610.06',
        'fees_taxable_pnl': '-100.01',
        'taxable_pnl': '660.07',
        'taxfree_pnl': '3000.02',
        'total_pnl': '3660.09',
        'proceeds': '6310.15',
        'basis_removed': '2450.04',
        'num_events': 6,
        'num_unpriced_events': 0,
        'lots_consumed_count': 4,
        'taxfree_lots_count': 1,
    }
    assert (
        FVal(totals['disposals_taxable_pnl']) +
        FVal(totals['income_taxable_pnl']) +
        FVal(totals['fees_taxable_pnl']) == FVal(totals['taxable_pnl'])
    )

    assert summary['insights'] == {
        'top_gainer': {'asset': A_BTC.identifier, 'total_pnl': '3000.02'},
        'largest_loss': {'asset': A_DAI.identifier, 'total_pnl': '-40'},
        'deductible_fees': '-100.01',
    }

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

    assert summary['export_counts']['pnl_events'] == 6
    assert summary['export_counts']['lot_disposals'] == 4
    expected_summary_rows = sum(
        len(summary['breakdowns'][k])
        for k in ('by_category', 'by_asset', 'by_location', 'by_month')
    ) + 1
    assert summary['export_counts']['summary'] == expected_summary_rows
    assert summary['export_counts']['rules_and_settings'] == (
        RULES_AND_SETTINGS_STATIC_ROWS + len(summary['applied_rules'])
    )
    assert len(DEFAULT_PNL_EXPORT_FILES) == 4


def test_summary_rule_attribution(database: DBHandler) -> None:
    """Verify default, protocol, event override, and unruled event attribution."""
    recv_rule_id = add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    default_spend_rule_id = add_accounting_rule(database, HistoryEventType.SPEND)
    protocol_rule_id = add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        counterparty='uniswap-v3',
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN - 1000),
                HistoryEventType.RECEIVE,
                amount='10',
            ),
        )
        default_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
        )
        protocol_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.TRADE,
                amount='2',
                event_subtype=HistoryEventSubType.SPEND,
                counterparty='uniswap-v3',
            ),
        )
        override_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(Timestamp(TS_2025_JAN + 120), HistoryEventType.SPEND),
        )
        unruled_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN + 180),
                HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.DONATE,
            ),
        )
    assert default_ev_id is not None
    assert protocol_ev_id is not None
    assert override_ev_id is not None
    assert unruled_ev_id is not None

    override_rule_id = add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        taxable=False,
        count_cost_basis_pnl=False,
        event_ids=[override_ev_id],
    )

    run_cost_basis(
        database=database,
        price_map=lambda _from, _to, ts: Price(FVal(100) if ts < TS_2025_JAN else FVal(500)),
    )

    resolver = RuleResolver(database)
    assert format_rule_label(None) == 'none'
    assert format_rule_label(
        resolver.resolve(default_ev_id, HistoryEventType.SPEND, HistoryEventSubType.NONE, None),
    ) == 'spend/none'
    assert format_rule_label(
        resolver.resolve(
            protocol_ev_id,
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
    assert summary['totals']['num_events'] == 2
    assert summary['totals']['proceeds'] == '1500'
    assert summary['totals']['basis_removed'] == '300'
    assert summary['totals']['total_pnl'] == '1200'
    assert summary['export_counts']['pnl_events'] == 2
    assert summary['export_counts']['acquisitions_and_transfers'] == 2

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
    initial = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert initial['health'] == {
        'stale': True,
        'unprocessed_from_ts': 0,
        'open_data_issues': {'total': 0, 'by_kind': {}},
    }

    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.AIRDROP,
        count_cost_basis_pnl=False,
    )

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (from_asset == A_ETH and timestamp == TS_2025_JAN) or (
            from_asset == A_DAI and timestamp == TS_2025_JAN + 240
        ):
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        return Price(FVal(1000) if timestamp > TS_2025_JAN else FVal(100))

    ids = run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 100), HistoryEventType.RECEIVE),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
            make_evm_event(Timestamp(TS_2025_JAN + 60), HistoryEventType.RECEIVE, asset=A_BTC),
            make_evm_event(Timestamp(TS_2025_JAN + 120), HistoryEventType.SPEND, asset=A_BTC),
            # Amount=0 event has no event_cost_basis row; used for event-scoped issue check
            make_evm_event(
                Timestamp(TS_2025_JAN + 180),
                HistoryEventType.SPEND,
                amount='0',
                asset=A_USDC,
            ),
            # Unpriced taxable receive (airdrop)
            make_evm_event(
                Timestamp(TS_2025_JAN + 240),
                HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_DAI,
            ),
        ],
        price_map=query_historical_price,
    )
    skipped_ev_id = ids[4]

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
        asset=A_USDC.identifier,
        event_identifier=skipped_ev_id,
        state=IssueState.OPEN,
    )
    # Bucket-wide (asset == '') open issue on active wallet prefix
    _insert_data_issue(
        database,
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset='',
        state=IssueState.OPEN,
    )
    # Excluded: resolved, dismissed, and inactive bucket issues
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
    assert summary['totals']['num_unpriced_events'] == 2
    assert summary['totals']['num_events'] == 3
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset['ETH']['num_unpriced_events'] == 1
    assert by_asset[A_DAI.identifier]['num_unpriced_events'] == 1
    assert by_asset['BTC']['num_unpriced_events'] == 0
    assert summary['health'] == {
        'stale': False,
        'unprocessed_from_ts': None,
        'open_data_issues': {
            'total': 7,
            'by_kind': {
                IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
                IssueKind.INVALID_EVENT_AMOUNT.value: 1,
                IssueKind.MISSING_PRICE.value: 2,
                IssueKind.NEGATIVE_BALANCE.value: 1,
                IssueKind.REBASING_TOKEN.value: 1,
                IssueKind.UNMATCHED_BRIDGE.value: 1,
            },
        },
    }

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
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    basis_transfer_rule_id = add_accounting_rule(
        database,
        HistoryEventType.MIGRATE,
        HistoryEventSubType.SPEND,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )

    tx_hash = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.MIGRATE,
                amount='2',
                event_subtype=HistoryEventSubType.SPEND,
                tx_ref=tx_hash,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.MIGRATE,
                amount='2',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=tx_hash,
                sequence_index=1,
            ),
        ],
        price_map=lambda _from, _to, _ts: Price(FVal(1000)),
    )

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


def test_summary_lot_disposals_missing_lot_fiat_fee_and_swap_fee_override(
        database: DBHandler,
) -> None:
    """Missing-lot crypto disposals (including swap-fee overrides) count a remainder row, while
    fiat fees and plain expense-only spends do not."""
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
    assert get_missing_lot_remainder(
        asset_identifier=A_ETH.identifier,
        event_amount=FVal('2'),
        consumed_lots=[{'amount_consumed': '1'}],
        rule=expense_only_rule,
        counts_cost_basis=True,
    ) == FVal('1')
    assert includes_lot_disposals(
        rule=expense_only_rule,
        proceeds='100',
        realized_pnl='-100',
        taxfree_pnl='0',
        basis_removed='40',
    ) is False
    assert includes_lot_disposals(
        rule=expense_only_rule,
        proceeds='100',
        realized_pnl='-40',
        taxfree_pnl='0',
        basis_removed='40',
    ) is True

    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    # Expense-only rule on trade fee; swap-fee pricing overrides it when include_fees_in_cost_basis=False  # noqa: E501
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.FEE,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )

    swap_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            # Dispose 2 ETH when only 1 ETH lot exists -> 1 consumed lot + 1 missing_lot row
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='2'),
            # Taxable fiat fee -> 0 lot disposal rows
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
            # Swap with crypto fee leg whose lots are missing -> swap-fee override counts 1 missing_lot row  # noqa: E501
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='10',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='0.5',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                tx_ref=swap_tx,
                sequence_index=2,
            ),
        ],
        price_map=lambda from_asset, _to, ts: Price(
            FVal('1') if from_asset in (A_USD, A_DAI)
            else FVal('100') if ts < TS_2025_JAN else FVal('200'),
        ),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 4
    assert summary['totals']['lots_consumed_count'] == 1
    assert summary['totals']['fees_taxable_pnl'] == '-5'  # -5 USD fiat fee + 0 ETH swap fee (missing basis)  # noqa: E501
    assert summary['export_counts']['pnl_events'] == 4
    # 2 (ETH spend: 1 consumed + 1 missing) + 0 (fiat fee) + 1 (DAI swap spend missing) + 1 (ETH swap fee missing)  # noqa: E501
    assert summary['export_counts']['lot_disposals'] == 4
    assert summary['unruled_events_count'] == 0


def test_summary_prior_period_blocked_bucket_and_protocol_issues(
        database: DBHandler,
) -> None:
    """Open issues on prior-period blocked buckets (wallet, protocol, and asset-wide prefix)
    surface in health while unrelated buckets/protocols stay excluded."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        prior_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(TS_2023_JUN, HistoryEventType.SPEND),
        )
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_DAI,
                counterparty='aave-v3',
            ),
        ])
    assert prior_ev_id is not None

    # 1) Prior-period wallet bucket issue (no event_cost_basis rows in 2025)
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        event_identifier=prior_ev_id,
    )
    # 2) Protocol-scoped issue matching filtered event counterparty
    _insert_data_issue(
        database,
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol='aave-v3',
        asset=A_DAI.identifier,
    )
    # 3) Asset-wide (asset == '') protocol prefix issue matching filtered counterparty
    _insert_data_issue(
        database,
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol='aave-v3',
        asset='',
    )
    # Excluded: unrelated protocol on same address/asset + unrelated chain/address
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol='compound-v3',
        asset=A_DAI.identifier,
    )
    _insert_data_issue(
        database,
        kind=IssueKind.UNMATCHED_BRIDGE,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR2,
        asset=A_BTC.identifier,
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 0
    assert summary['health']['open_data_issues'] == {
        'total': 3,
        'by_kind': {
            IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
            IssueKind.REBASING_TOKEN.value: 1,
        },
    }


def test_summary_insights_alphabetical_tie_breaking(database: DBHandler) -> None:
    """Equal top-gainer or largest-loss totals break ties alphabetically by asset key."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_ETH),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_BTC),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_USDC),
            # Both BTC and ETH gain +100 -> BTC wins alphabetically
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_ETH),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_BTC),
            # Both DAI and USDC lose -50 -> DAI's identifier sorts vs USDC's deterministically
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_USDC),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_DAI),
        ],
        price_map={
            (A_ETH, Timestamp(TS_2025_JAN - 600)): 100,
            (A_BTC, Timestamp(TS_2025_JAN - 600)): 100,
            (A_DAI, Timestamp(TS_2025_JAN - 600)): 100,
            (A_USDC, Timestamp(TS_2025_JAN - 600)): 100,
            (A_ETH, TS_2025_JAN): 200,
            (A_BTC, TS_2025_JAN): 200,
            (A_DAI, TS_2025_JAN): 50,
            (A_USDC, TS_2025_JAN): 50,
        },
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['insights']['top_gainer'] == {'asset': 'BTC', 'total_pnl': '100'}
    expected_loser = min(A_DAI.identifier, A_USDC.identifier)
    assert summary['insights']['largest_loss'] == {'asset': expected_loser, 'total_pnl': '-50'}
    assert [row['key'] for row in summary['breakdowns']['by_asset']] == [
        'BTC',
        'ETH',
        *sorted([A_DAI.identifier, A_USDC.identifier]),
    ]


def test_summary_open_data_issues_with_alias_filters(database: DBHandler) -> None:
    """`_count_open_data_issues` handles filters referencing `history_events_identifier`
    (`state_markers`, `identifiers`, `ignored_ids`, Bitcoin `addresses`) for both
    `and_op=True` and `and_op=False` when unmatched open data issues exist."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)

    event_ids = run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
            # Amount=0 event has no event_cost_basis row so it exercises event_identifier matching
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.SPEND,
                amount='0',
                asset=A_USDC,
            ),
        ],
        price_map=lambda _f, _t, ts: Price(FVal(100) if ts < TS_2025_JAN else FVal(200)),
    )
    spend_id, zero_spend_id = event_ids[1], event_ids[2]

    # Event-scoped open issue on an event without an event_cost_basis row
    _insert_data_issue(
        database,
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_USDC.identifier,
        event_identifier=zero_spend_id,
    )
    # Unmatched open issue on an unrelated wallet/chain so the fallback bucket query always runs
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR2,
        asset=A_BTC.identifier,
        event_identifier=999_999,
    )

    btc_addr = BTCAddress('1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa')
    for filter_query, expected_issues in (
        (HistoryEventFilterQuery.make(state_markers=[HistoryMappingState.CUSTOMIZED]), 0),
        (HistoryEventFilterQuery.make(state_markers=[HistoryMappingState.MATCHED]), 0),
        (HistoryEventFilterQuery.make(identifiers=[zero_spend_id]), 1),
        (HistoryEventFilterQuery.make(and_op=False, identifiers=[zero_spend_id]), 1),
        (HistoryEventFilterQuery.make(and_op=False, identifiers=[spend_id]), 0),
        (HistoryEventFilterQuery.make(ignored_ids=[zero_spend_id]), 0),
        (HistoryEventFilterQuery.make(and_op=False, ignored_ids=[spend_id]), 1),
        (HistoryEventWithCounterpartyFilterQuery.make(addresses=[btc_addr]), 0),
        # and_op=False ORs HistoryEventWithCounterpartyFilterQuery's entry_type filter with addresses  # noqa: E501
        (HistoryEventWithCounterpartyFilterQuery.make(and_op=False, addresses=[btc_addr]), 1),
    ):
        summary = query_pnl_report_summary(database=database, filter_query=filter_query)
        assert summary['health']['open_data_issues']['total'] == expected_issues, filter_query


def test_summary_eth2_slashing_exit_excludes_moved_principal_basis(database: DBHandler) -> None:
    """ETH2 slashing exits count only lost-lot cost basis in summary totals and breakdowns,
    not the principal basis moved back to the withdrawal wallet."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
            ],
        )
        write_cursor.execute(
            'INSERT INTO eth2_validators('
            'validator_index, public_key, ownership_proportion, withdrawal_address, validator_type'
            ') VALUES (?, ?, ?, ?, ?)',
            (42, '0x' + 'aa' * 48, '1', TEST_ADDR1, ValidatorType.DISTRIBUTING.serialize_for_db()),
        )

    deposit_ts = Timestamp(TS_2025_JAN - 600)
    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='32'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=TimestampMS(deposit_ts * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            # Slashed exit: 30 ETH returned out of 32 ETH principal -> 2 ETH lost at 1000 EUR/ETH
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        ],
        price_map={
            (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1000'),
            (A_ETH, deposit_ts): FVal('1000'),
            (A_ETH, TS_2025_JAN): FVal('2500'),
        },
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    with database.conn.read_ctx() as cursor:
        preloaded = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
            settings=database.get_settings(cursor),
            rule_resolver=RuleResolver(database, cursor=cursor),
            rows=load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query),
            unprocessed_from_ts=None,
        )
    assert preloaded == summary

    assert summary['totals']['proceeds'] == '5000'
    assert summary['totals']['basis_removed'] == '2000'
    assert summary['totals']['taxable_pnl'] == '-2000'
    assert summary['totals']['total_pnl'] == '-2000'
    assert summary['totals']['lots_consumed_count'] == 1
    assert summary['export_counts']['lot_disposals'] == 1
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset[A_ETH.identifier]['basis_removed'] == '2000'


def test_summary_unruled_events_excludes_builtin_mechanics(database: DBHandler) -> None:
    """Built-in cost-basis events (swap receive/fee legs, AssetMovement CEX transfers, and KFEE)
    do not inflate `unruled_events_count`, while genuinely unruled events still do."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database,
        HistoryEventType.MULTI_TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    swap_tx = make_evm_tx_hash()
    multi_tx = make_evm_tx_hash()
    fiat_buy_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=True,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='10', asset=A_DAI),  # noqa: E501
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='2', asset=A_ETH),  # noqa: E501
            # 1) Standard crypto-to-crypto swap with fee folded into basis (no TRADE/RECEIVE or TRADE/FEE rule)  # noqa: E501
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='0.1',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                tx_ref=swap_tx,
                sequence_index=2,
            ),
            # 2) Fiat-to-crypto buy (spend leg is fiat -> only TRADE/RECEIVE in event_cost_basis)
            make_evm_event(
                Timestamp(TS_2025_JAN + 30),
                HistoryEventType.TRADE,
                amount='100',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_USD,
                tx_ref=fiat_buy_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 30),
                HistoryEventType.TRADE,
                amount='0.5',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                tx_ref=fiat_buy_tx,
                sequence_index=1,
            ),
            # 3) MULTI_TRADE swap with receive + fee legs
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.MULTI_TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=multi_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.MULTI_TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_USDC,
                tx_ref=multi_tx,
                sequence_index=1,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.MULTI_TRADE,
                amount='0.1',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                tx_ref=multi_tx,
                sequence_index=2,
            ),
            # 4) CEX AssetMovement deposit and unmatched withdrawal (no EXCHANGE_TRANSFER rules)
            AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('1'),
                timestamp=TimestampMS((TS_2025_JAN + 120) * 1000),
                group_identifier='cex-dep-1',
                location_label='kraken',
            ),
            AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('0.5'),
                timestamp=TimestampMS((TS_2025_JAN + 180) * 1000),
                group_identifier='cex-wd-1',
                location_label='kraken',
            ),
            # 5) Kraken KFEE spend (hardcoded non-taxable in cost basis regardless of rules)
            HistoryEvent(
                group_identifier='kraken-kfee-1',
                sequence_index=0,
                timestamp=TimestampMS((TS_2025_JAN + 240) * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_KFEE,
                amount=FVal('10'),
            ),
            # 6) Two genuinely unruled events (must still be counted)
            make_evm_event(
                Timestamp(TS_2025_JAN + 300),
                HistoryEventType.SPEND,
                amount='0.2',
                event_subtype=HistoryEventSubType.DONATE,
                asset=A_ETH,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 360),
                HistoryEventType.RECEIVE,
                amount='5',
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_DAI,
            ),
        ],
        price_map=lambda _f, _t, _ts: Price(FVal('100')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['unruled_events_count'] == 2
    # Only the two taxable swap spends (TRADE/SPEND + MULTI_TRADE/SPEND) enter PnL events
    assert summary['totals']['num_events'] == 2
    assert summary['export_counts']['pnl_events'] == 2


def test_summary_excludes_non_taxable_spends_from_pnl(database: DBHandler) -> None:
    """Non-taxable spend rows (swap fees with include_fees_in_cost_basis=True, taxable=False
    overrides, unmatched AssetMovement withdrawals, KFEE spends, and unruled spends) stay out of
    PnL totals/breakdowns/pnl_events while preserving acquisitions_and_transfers, applied_rules,
    and unruled_events_count."""
    assert is_acquisition_or_transfer_row(0) is True
    assert is_acquisition_or_transfer_row(1) is False
    assert is_pnl_event_row(0) is False
    assert is_pnl_event_row(1) is True

    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    spend_rule_id = add_accounting_rule(database, HistoryEventType.SPEND)
    swap_rule_id = add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    events_db = DBHistoryEvents(database)
    swap_tx = make_evm_tx_hash()
    with database.user_write() as write_cursor:
        events_db.add_history_events(write_cursor=write_cursor, history=[
            make_evm_event(
                Timestamp(TS_2025_JAN - 600),
                HistoryEventType.RECEIVE,
                amount='10',
                asset=A_ETH,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN - 600),
                HistoryEventType.RECEIVE,
                amount='10',
                asset=A_DAI,
            ),
            # 1) Taxable ETH disposal: proceeds=200, basis=100, pnl=+100
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='1', asset=A_ETH),
            # 2) Crypto swap with fee leg folded into cost basis (fee_taxable=False)
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.TRADE,
                amount='0.01',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.TRADE,
                amount='0.5',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                tx_ref=swap_tx,
                sequence_index=2,
            ),
            # 3) Unmatched CEX AssetMovement deposit + withdrawal (non-taxable spend, built-in)
            AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('1'),
                timestamp=TimestampMS((TS_2025_JAN + 120) * 1000),
                group_identifier='cex-dep-non-taxable',
                location_label='kraken',
            ),
            AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                amount=FVal('0.5'),
                timestamp=TimestampMS((TS_2025_JAN + 180) * 1000),
                group_identifier='cex-wd-non-taxable',
                location_label='kraken',
            ),
            # 4) Kraken KFEE spend (non-taxable spend, built-in)
            HistoryEvent(
                group_identifier='kraken-kfee-non-taxable',
                sequence_index=0,
                timestamp=TimestampMS((TS_2025_JAN + 240) * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_KFEE,
                amount=FVal('10'),
            ),
            # 5) Unruled spend (non-taxable spend, must be counted as unruled)
            make_evm_event(
                Timestamp(TS_2025_JAN + 300),
                HistoryEventType.SPEND,
                amount='1',
                event_subtype=HistoryEventSubType.DONATE,
                asset=A_ETH,
            ),
        ])
        # 6) Event-specific taxable=False spend override
        override_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN + 360),
                HistoryEventType.SPEND,
                amount='1',
                asset=A_ETH,
            ),
        )
    assert override_ev_id is not None
    override_rule_id = add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        taxable=False,
        count_cost_basis_pnl=False,
        event_ids=[override_ev_id],
    )

    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=True,
        price_map=lambda asset, _to, ts: Price(
            FVal('1') if asset == A_KFEE
            else FVal('1000') if asset == A_BTC
            else (FVal('1') if ts < TS_2025_JAN else FVal('2')) if asset == A_DAI
            else (FVal('100') if ts < TS_2025_JAN else FVal('200')),
        ),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    # Only the 1 ETH disposal (proceeds=200, basis=100) and 5 DAI swap spend (proceeds=10, basis=5)
    assert summary['totals'] == {
        'taxable_pnl': '105',
        'taxfree_pnl': '0',
        'total_pnl': '105',
        'proceeds': '210',
        'basis_removed': '105',
        'disposals_taxable_pnl': '105',
        'income_taxable_pnl': '0',
        'fees_taxable_pnl': '0',
        'num_events': 2,
        'num_unpriced_events': 0,
        'lots_consumed_count': 2,
        'taxfree_lots_count': 0,
    }
    assert [r['key'] for r in summary['breakdowns']['by_category']] == ['disposal']
    assert {r['key'] for r in summary['breakdowns']['by_asset']} == {
        A_ETH.identifier,
        A_DAI.identifier,
    }
    assert [r['key'] for r in summary['breakdowns']['by_location']] == [LOCATION_ETHEREUM]
    assert [r['key'] for r in summary['breakdowns']['by_month']] == ['2025-01']
    for name in ('by_category', 'by_asset', 'by_location', 'by_month'):
        rows = summary['breakdowns'][name]
        assert sum((FVal(r['proceeds']) for r in rows), start=ZERO) == FVal('210'), name
        assert sum((FVal(r['basis_removed']) for r in rows), start=ZERO) == FVal('105'), name
        assert sum(r['num_events'] for r in rows) == 2, name

    assert summary['export_counts']['pnl_events'] == 2
    assert summary['export_counts']['lot_disposals'] == 2
    # swap receive + swap fee + CEX deposit + CEX withdrawal + KFEE spend + unruled spend + override spend  # noqa: E501
    assert summary['export_counts']['acquisitions_and_transfers'] == 7
    assert summary['unruled_events_count'] == 1

    rules_by_id = {rule['identifier']: rule for rule in summary['applied_rules']}
    assert set(rules_by_id.keys()) == {spend_rule_id, swap_rule_id, override_rule_id}
    assert rules_by_id[spend_rule_id]['pnl_impact'] == '100'
    assert rules_by_id[swap_rule_id]['pnl_impact'] == '5'
    assert rules_by_id[override_rule_id]['matched_events'] == 1
    assert rules_by_id[override_rule_id]['pnl_impact'] == '0'
    assert rules_by_id[override_rule_id]['event_ids'] == [override_ev_id]


def test_summary_excludes_non_taxable_crypto2crypto_swap_spends(database: DBHandler) -> None:
    """When include_crypto2crypto=False, non-taxable crypto swap spends do not inflate PnL totals,
    breakdowns, or pnl_events, while remaining attributed in applied_rules and
    acquisitions_and_transfers."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    swap_rule_id = add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    swap_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        include_crypto2crypto=False,
        events=[
            make_evm_event(
                Timestamp(TS_2025_JAN - 600),
                HistoryEventType.RECEIVE,
                amount='2',
                asset=A_ETH,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2025_JAN else FVal('500')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals'] == {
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
    assert summary['breakdowns'] == {
        'by_category': [],
        'by_asset': [],
        'by_location': [],
        'by_month': [],
    }
    assert summary['export_counts']['pnl_events'] == 0
    assert summary['export_counts']['lot_disposals'] == 0
    assert summary['export_counts']['acquisitions_and_transfers'] == 2
    assert summary['unruled_events_count'] == 0
    assert summary['applied_rules'] == [{
        'identifier': swap_rule_id,
        'scope': PnlRuleScope.DEFAULT.value,
        'event_type': 'trade',
        'event_subtype': 'spend',
        'counterparty': None,
        'event_ids': None,
        'taxable': True,
        'count_cost_basis_pnl': True,
        'count_entire_amount_spend': False,
        'accounting_treatment': 'swap',
        'matched_events': 1,
        'pnl_impact': '0',
    }]


def test_summary_open_data_issues_bounded_by_to_ts(database: DBHandler) -> None:
    """Open data issues after `to_ts` on an active bucket are excluded when `and_op=True`, while
    pre-window, in-window, and boundary issues are included, and unbounded or `and_op=False`
    queries keep all matching issues."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2024_JUN - 600), HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(TS_2024_JUN, HistoryEventType.SPEND, amount='1'),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2024_JUN else FVal('200')),
    )

    # Pre-window open issue (2023) on active bucket
    _insert_data_issue(
        database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2023_JUN,
    )
    # In-window open issue (2024) on active bucket
    _insert_data_issue(
        database,
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2024_JUN,
    )
    # Post-window open issue (2025) on the same active bucket
    _insert_data_issue(
        database,
        kind=IssueKind.REBASING_TOKEN,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2025_JAN,
    )

    bounded_2024 = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(TS_2024_JUN - 3600),
            to_ts=Timestamp(TS_2024_JUN + 3600),
        ),
    )
    assert bounded_2024['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
        },
    }

    # Exact ts_start == to_ts boundary is inclusive
    boundary_2025 = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(TS_2024_JUN - 3600),
            to_ts=TS_2025_JAN,
        ),
    )
    assert boundary_2025['health']['open_data_issues'] == {
        'total': 3,
        'by_kind': {
            IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
            IssueKind.REBASING_TOKEN.value: 1,
        },
    }

    # Unbounded query (no to_ts) includes post-window issues
    unbounded = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=Timestamp(TS_2024_JUN - 3600)),
    )
    assert unbounded['health']['open_data_issues'] == boundary_2025['health']['open_data_issues']

    # and_op=False ORs to_ts with other filters, so ts_start <= to_ts is not applied
    or_query = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            and_op=False,
            to_ts=Timestamp(TS_2024_JUN + 3600),
            location=LOCATION_ETHEREUM,
        ),
    )
    assert or_query['health']['open_data_issues'] == boundary_2025['health']['open_data_issues']


def test_summary_unpriced_eth2_slashing_exit_excludes_moved_principal_basis(
        database: DBHandler,
) -> None:
    """Unpriced taxable ETH2 slashing exits exclude moved principal lots and basis from totals,
    breakdowns, and lot counts (matching preloaded rows), while missing-basis fallback holds."""
    assert get_disposal_lots_and_amount(
        entry_type=HistoryBaseEntryType.ETH_WITHDRAWAL_EVENT,
        direction=CostBasisDirection.SPEND.value,
        is_taxable=1,
        realized_pnl=None,
        taxfree_pnl=None,
        amount=FVal('30'),
        lots_consumed=[],
    ) == ([], FVal('30'))

    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
            ],
        )
        write_cursor.execute(
            'INSERT INTO eth2_validators('
            'validator_index, public_key, ownership_proportion, withdrawal_address, validator_type'
            ') VALUES (?, ?, ?, ?, ?)',
            (42, '0x' + 'bb' * 48, '1', TEST_ADDR1, ValidatorType.DISTRIBUTING.serialize_for_db()),
        )

    deposit_ts = Timestamp(TS_2025_JAN - 600)
    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=[
            # 1 ETH long-term (> 1y -> tax-free) @ 1000 + 31 ETH short-term (taxable) @ 1500
            make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='31'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=TimestampMS(deposit_ts * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            # Slashed exit: 30 ETH returned -> 2 ETH lost (1 tax-free @ 1000 + 1 taxable @ 1500)
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        ],
        price_map={
            (A_ETH, TS_2023_JUN): FVal('1000'),
            (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1500'),
            (A_ETH, deposit_ts): FVal('1500'),
            # No price at TS_2025_JAN -> unpriced slashing exit
        },
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    with database.conn.read_ctx() as cursor:
        preloaded = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
            settings=database.get_settings(cursor),
            rule_resolver=RuleResolver(database, cursor=cursor),
            rows=load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query),
            unprocessed_from_ts=None,
        )
    assert preloaded == summary

    assert summary['totals']['num_events'] == 1
    assert summary['totals']['num_unpriced_events'] == 1
    assert summary['totals']['basis_removed'] == '2500'
    assert summary['totals']['lots_consumed_count'] == 2
    assert summary['totals']['taxfree_lots_count'] == 1
    assert summary['export_counts']['lot_disposals'] == 0
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset[A_ETH.identifier]['basis_removed'] == '2500'
    assert by_asset[A_ETH.identifier]['num_unpriced_events'] == 1


def test_summary_unruled_events_eth2_non_taxable_rewards_and_blocks(database: DBHandler) -> None:
    """Non-taxable EthWithdrawalEvent consensus rewards and EthBlockEvent rows are built-in
    rule-free events and do not inflate `unruled_events_count`."""
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
            ],
        )
        write_cursor.execute(
            'INSERT INTO eth2_validators('
            'validator_index, public_key, ownership_proportion, withdrawal_address, validator_type'
            ') VALUES (?, ?, ?, ?, ?)',
            (42, '0x' + 'cc' * 48, '1', TEST_ADDR1, ValidatorType.DISTRIBUTING.serialize_for_db()),
        )

    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=False,
        events=[
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                amount=FVal('0.5'),
                withdrawal_address=TEST_ADDR1,
                is_exit=False,
            ),
            EthBlockEvent(
                validator_index=42,
                timestamp=TimestampMS((TS_2025_JAN + 60) * 1000),
                amount=FVal('0.2'),
                fee_recipient=TEST_ADDR1,
                fee_recipient_tracked=True,
                block_number=19_000_000,
                is_mev_reward=False,
            ),
            EthBlockEvent(
                validator_index=42,
                timestamp=TimestampMS((TS_2025_JAN + 120) * 1000),
                amount=FVal('0.1'),
                fee_recipient=TEST_ADDR1,
                fee_recipient_tracked=False,
                block_number=19_000_001,
                is_mev_reward=False,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('2000')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['unruled_events_count'] == 0
    assert summary['export_counts']['acquisitions_and_transfers'] >= 1


def test_summary_unruled_events_group_companion_resolution(database: DBHandler) -> None:
    """Group-based companion resolution covers non-TRADE swaps (even when filtered to the received
    asset), counts standalone unpaired TRADE/RECEIVE as unruled, and never lets a swap mask an
    unruled RECEIVE/AIRDROP in the same transaction."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    wrap_tx = make_evm_tx_hash()
    swap_with_airdrop_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='5'),
            # 1) Non-TRADE swap: DEPOSIT/DEPOSIT_TO_PROTOCOL (SWAP rule) -> RECEIVE/RECEIVE_WRAPPED
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.DEPOSIT,
                amount='1',
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                tx_ref=wrap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.RECEIVE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_BTC,
                tx_ref=wrap_tx,
                sequence_index=1,
            ),
            # 2) Standalone unpaired TRADE/RECEIVE (no spend leg in group) -> must be unruled
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.TRADE,
                amount='10',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
            ),
            # 3) Ruled swap + unruled RECEIVE/AIRDROP sharing the same tx_ref -> airdrop is unruled
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_ETH,
                tx_ref=swap_with_airdrop_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='100',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_DAI,
                tx_ref=swap_with_airdrop_tx,
                sequence_index=1,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.RECEIVE,
                amount='5',
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_USDC,
                tx_ref=swap_with_airdrop_tx,
                sequence_index=2,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('100')),
    )

    # Non-TRADE swap: 0 unruled both unfiltered (narrowed to its window) and filtered to BTC only
    non_trade_unfiltered = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=TS_2025_JAN),
    )
    assert non_trade_unfiltered['unruled_events_count'] == 0

    non_trade_filtered_asset = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_BTC,)),
    )
    assert non_trade_filtered_asset['unruled_events_count'] == 0
    assert non_trade_filtered_asset['export_counts']['acquisitions_and_transfers'] == 1

    # Standalone unpaired TRADE/RECEIVE -> 1 unruled
    unpaired_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(TS_2025_JAN + 60),
            to_ts=Timestamp(TS_2025_JAN + 60),
        ),
    )
    assert unpaired_summary['unruled_events_count'] == 1

    # Ruled swap sharing tx_ref with unruled RECEIVE/AIRDROP -> 1 unruled (airdrop not masked)
    airdrop_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=Timestamp(TS_2025_JAN + 120)),
    )
    assert airdrop_summary['unruled_events_count'] == 1

    # Full period combines standalone TRADE/RECEIVE + unruled RECEIVE/AIRDROP = 2 unruled
    full_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert full_summary['unruled_events_count'] == 2


def test_summary_builtin_rule_ignored_events_bypass_matching_user_rules(
        database: DBHandler,
) -> None:
    """Built-in rule-ignored events (ETH2 withdrawals/blocks/deposits, CEX AssetMovement receives,
    and KFEE spends) do not pick up unrelated user rules for categorization, lot disposals, or
    `applied_rules` attribution."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    # Unrelated user rules that share `(event_type, event_subtype, counterparty=None)`
    unstake_rule_id = add_accounting_rule(
        database,
        HistoryEventType.STAKING,
        HistoryEventSubType.REMOVE_ASSET,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    staking_reward_rule_id = add_accounting_rule(
        database,
        HistoryEventType.STAKING,
        HistoryEventSubType.REWARD,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    deposit_rule_id = add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    fee_rule_id = add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
            ],
        )
        write_cursor.execute(
            'INSERT INTO eth2_validators('
            'validator_index, public_key, ownership_proportion, withdrawal_address, validator_type'
            ') VALUES (?, ?, ?, ?, ?)',
            (42, '0x' + 'dd' * 48, '1', TEST_ADDR1, ValidatorType.DISTRIBUTING.serialize_for_db()),
        )

    deposit_ts = Timestamp(TS_2025_JAN - 600)
    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='32'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=TimestampMS(deposit_ts * 1000),
                amount=FVal('32'),
                depositor=TEST_ADDR1,
            ),
            # Slashed exit: 2 ETH lost @ 1000 basis, 2500 spot
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
            # Tracked ETH2 block reward
            EthBlockEvent(
                validator_index=42,
                timestamp=TimestampMS((TS_2025_JAN + 60) * 1000),
                amount=FVal('0.5'),
                fee_recipient=TEST_ADDR1,
                fee_recipient_tracked=True,
                block_number=19_000_002,
                is_mev_reward=False,
            ),
            # CEX AssetMovement receive
            AssetMovement(
                location=LOCATION_KRAKEN,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('1'),
                timestamp=TimestampMS((TS_2025_JAN + 120) * 1000),
                group_identifier='cex-dep-builtin',
                location_label='kraken',
            ),
            # Kraken KFEE spend
            HistoryEvent(
                group_identifier='kraken-kfee-builtin',
                sequence_index=0,
                timestamp=TimestampMS((TS_2025_JAN + 180) * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_KFEE,
                amount=FVal('10'),
            ),
        ],
        price_map=lambda _asset, _to, ts: Price(
            FVal('1000') if ts < TS_2025_JAN else FVal('2500'),
        ),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    # Slashing exit stays categorized as disposal (not fee) and counts 1 lot disposal
    assert summary['totals']['disposals_taxable_pnl'] == '-2000'
    assert summary['totals']['income_taxable_pnl'] == '1250'
    assert summary['totals']['fees_taxable_pnl'] == '0'
    assert summary['insights']['deductible_fees'] == '0'
    assert summary['export_counts']['lot_disposals'] == 1
    assert summary['unruled_events_count'] == 0
    applied_rule_ids = {rule['identifier'] for rule in summary['applied_rules']}
    assert applied_rule_ids.isdisjoint({
        unstake_rule_id,
        staking_reward_rule_id,
        deposit_rule_id,
        fee_rule_id,
    })


def test_summary_unpriced_eth2_slashing_exit_missing_basis_and_drained_lots(
        database: DBHandler,
) -> None:
    """Unpriced ETH2 slashing exits exclude moved principal and drained leftover lots even when
    the validator bucket has partial missing cost basis or excess deposited lots."""
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
            ],
        )
        for v_idx, pk_byte in ((43, 'ee'), (44, 'ff')):
            write_cursor.execute(
                'INSERT INTO eth2_validators('
                'validator_index, public_key, ownership_proportion, '
                'withdrawal_address, validator_type'
                ') VALUES (?, ?, ?, ?, ?)',
                (
                    v_idx,
                    '0x' + pk_byte * 48,
                    '1',
                    TEST_ADDR1,
                    ValidatorType.DISTRIBUTING.serialize_for_db(),
                ),
            )

    deposit_ts = Timestamp(TS_2025_JAN - 600)
    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=[
            # 56 ETH wallet balance: 20 ETH into validator 43 (missing 12 ETH) + 36 ETH into 44 (4 ETH extra)  # noqa: E501
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='56'),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=43,
                sequence_index=0,
                timestamp=TimestampMS(deposit_ts * 1000),
                amount=FVal('20'),
                depositor=TEST_ADDR1,
            ),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=44,
                sequence_index=0,
                timestamp=TimestampMS((deposit_ts + 10) * 1000),
                amount=FVal('36'),
                depositor=TEST_ADDR1,
            ),
            # Validator 43: 20 ETH lots, exits at 30 ETH -> loss=2 ETH, moved=18 ETH (12 ETH missing)  # noqa: E501
            EthWithdrawalEvent(
                validator_index=43,
                timestamp=TimestampMS(TS_2025_JAN * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
            # Validator 44: 36 ETH lots, exits at 30 ETH -> loss=2 ETH, moved=30 ETH, drained=4 ETH
            EthWithdrawalEvent(
                validator_index=44,
                timestamp=TimestampMS((TS_2025_JAN + 60) * 1000),
                amount=FVal('30'),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ),
        ],
        price_map={
            (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1000'),
            (A_ETH, deposit_ts): FVal('1000'),
            (A_ETH, Timestamp(deposit_ts + 10)): FVal('1000'),
            # Unpriced at both exit timestamps
        },
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    with database.conn.read_ctx() as cursor:
        preloaded = query_pnl_report_summary(
            database=database,
            filter_query=filter_query,
            cursor=cursor,
            settings=database.get_settings(cursor),
            rule_resolver=RuleResolver(database, cursor=cursor),
            rows=load_cost_basis_event_rows(cursor=cursor, filter_query=filter_query),
            unprocessed_from_ts=None,
        )
    assert preloaded == summary

    # Each validator lost 2 ETH @ 1000 = 2000 basis -> 4000 total across 2 lost lots
    assert summary['totals']['num_events'] == 2
    assert summary['totals']['num_unpriced_events'] == 2
    assert summary['totals']['basis_removed'] == '4000'
    assert summary['totals']['lots_consumed_count'] == 2
    assert summary['totals']['taxfree_lots_count'] == 0
    assert summary['export_counts']['lot_disposals'] == 0


def test_summary_swap_fee_override_lot_disposals_when_basis_equals_proceeds(
        database: DBHandler,
) -> None:
    """Overridden swap fees with a `count_cost_basis_pnl=False` rule count toward `lot_disposals`
    even when `basis_removed == proceeds` (e.g., stablecoin fee), while non-swap expense-only fees
    with `basis_removed == proceeds` remain excluded."""
    non_taxable_rule = BaseEventSettings(
        taxable=False,
        count_entire_amount_spend=False,
        count_cost_basis_pnl=False,
    )
    assert includes_lot_disposals(
        rule=non_taxable_rule,
        proceeds='5',
        realized_pnl='-5',
        taxfree_pnl='0',
        basis_removed='5',
    ) is True
    expense_only_rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=True,
        count_cost_basis_pnl=False,
    )
    assert includes_lot_disposals(
        rule=expense_only_rule,
        proceeds='5',
        realized_pnl='-5',
        taxfree_pnl='0',
        basis_removed='5',
        is_swap_fee_override=True,
    ) is True

    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.FEE,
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

    swap_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='10', asset=A_DAI),  # noqa: E501
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='20', asset=A_USDC),  # noqa: E501
            # Swap with USDC fee where cost basis == proceeds (5 EUR == 5 EUR)
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='10',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USDC,
                tx_ref=swap_tx,
                sequence_index=2,
            ),
            # Standalone non-swap expense-only USDC fee with basis == proceeds -> excluded
            make_evm_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.SPEND,
                amount='5',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USDC,
            ),
        ],
        price_map=lambda asset, _to, _ts: Price(FVal('10') if asset == A_BTC else FVal('1')),
    )

    # Unfiltered: 1 DAI swap spend + 1 USDC swap fee override (standalone USDC fee excluded)
    full = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert full['export_counts']['lot_disposals'] == 2

    # Filtered to USDC only (spend leg outside filter): sibling lookup resolves swap fee override
    usdc_only = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,)),
    )
    assert usdc_only['export_counts']['lot_disposals'] == 1


def test_summary_basis_transfer_group_does_not_mask_unruled_receive(database: DBHandler) -> None:
    """A `BASIS_TRANSFER` pair in a transaction does not suppress an unrelated unruled non-transfer
    receive sharing the same `group_identifier`."""
    add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )

    tx_ref = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='2'),
            # Basis transfer pair: DEPOSIT -> RECEIVE_WRAPPED (basis_source=TRANSFER_IN)
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.DEPOSIT,
                amount='1',
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                tx_ref=tx_ref,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.RECEIVE,
                amount='1',
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_DAI,
                tx_ref=tx_ref,
                sequence_index=1,
            ),
            # Unrelated unruled receive in the same transaction (not TRANSFER_IN) -> must be unruled  # noqa: E501
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.RECEIVE,
                amount='5',
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                tx_ref=tx_ref,
                sequence_index=2,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('100')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['unruled_events_count'] == 1
