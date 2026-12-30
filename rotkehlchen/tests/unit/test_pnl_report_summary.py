import json
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Final, Literal
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis import pnl as pnl_module
from rotkehlchen.accounting.cost_basis.lots import CostBasisDirection
from rotkehlchen.accounting.cost_basis.pnl import RealizedPnlGroupBy, query_realized_pnl
from rotkehlchen.accounting.cost_basis.pools import pool_key_for
from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
from rotkehlchen.accounting.cost_basis.report import (
    DEFAULT_PNL_EXPORT_FILES,
    MAX_UNRULED_EVENT_GROUPS,
    MAX_UNRULED_EVENTS_PER_GROUP,
    RULES_AND_SETTINGS_STATIC_ROWS,
    UNKNOWN_MONTH_KEY,
    PnlEventCategory,
    PnlRuleScope,
    _acb_pool_query,
    _month_key_utc,
    classify_pnl_event_category,
    format_rule_label,
    get_missing_lot_remainder,
    includes_lot_disposals,
    is_acquisition_or_transfer_row,
    is_pnl_event_row,
    load_cost_basis_event_rows,
    query_pnl_report_open_issue_ids,
    query_pnl_report_summary,
)
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.modules.eth2.constants import CPT_ETH2
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import (
    A_BTC,
    A_DAI,
    A_ETH,
    A_ETH2,
    A_EUR,
    A_KFEE,
    A_USD,
    A_USDC,
    A_WETH,
)
from rotkehlchen.constants.timing import YEAR_IN_SECONDS
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import (
    COST_BASIS_SETTINGS,
    HistoryEventLinkType,
    HistoryMappingState,
)
from rotkehlchen.db.filtering import (
    DataIssuesFilterQuery,
    HistoryEventFilterQuery,
    HistoryEventWithCounterpartyFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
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
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.unit.test_cost_basis_materialization import (
    run_balancer_exit,
    run_curve_lifecycle,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_eth2_validators,
    add_nontaxable_receive_rule,
    assert_preloaded_parity,
    insert_data_issue,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.types import (
    BTCAddress,
    CostBasisMethod,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import ChecksumEvmAddress


# 2023-06-01T00:00:00Z, 2024-06-01T00:00:00Z, 2025-01-15T00:00:00Z, 2025-02-15T00:00:00Z
TS_2023_JUN: Final = Timestamp(1685577600)
TS_2024_JUN: Final = Timestamp(1717200000)
TS_2025_JAN: Final = Timestamp(1736899200)
TS_2025_FEB: Final = Timestamp(1739577600)

_D = CostBasisDirection
_T = HistoryEventType
_S = HistoryEventSubType
_E = HistoryBaseEntryType
_C = PnlEventCategory

_DISPOSAL_RULE: Final = BaseEventSettings(
    taxable=True,
    count_entire_amount_spend=False,
    count_cost_basis_pnl=True,
)
_EXPENSE_ONLY_RULE: Final = BaseEventSettings(
    taxable=True,
    count_entire_amount_spend=True,
    count_cost_basis_pnl=False,
)
_NON_TAXABLE_RULE: Final = BaseEventSettings(
    taxable=False,
    count_entire_amount_spend=False,
    count_cost_basis_pnl=False,
)
_ZERO_TOTALS: Final[dict[str, Any]] = {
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


def _add_swap_rule(
        database: DBHandler,
        event_type: HistoryEventType = HistoryEventType.TRADE,
        event_subtype: HistoryEventSubType = HistoryEventSubType.SPEND,
        counterparty: str | None = None,
) -> int:
    return add_accounting_rule(
        database,
        event_type,
        event_subtype,
        counterparty=counterparty,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )


def _add_expense_fee_rule(
        database: DBHandler,
        event_type: HistoryEventType = HistoryEventType.TRADE,
) -> int:
    return add_accounting_rule(
        database,
        event_type,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )


def _eth_deposit(
        ts: Timestamp,
        amount: str,
        validator_index: int = 42,
        *,
        depositor: ChecksumEvmAddress = TEST_ADDR1,
) -> EthDepositEvent:
    return EthDepositEvent(
        tx_ref=make_evm_tx_hash(),
        validator_index=validator_index,
        sequence_index=0,
        timestamp=TimestampMS(ts * 1000),
        amount=FVal(amount),
        depositor=depositor,
    )


def _eth_withdrawal(
        ts: Timestamp,
        amount: str,
        *,
        validator_index: int = 42,
        is_exit: bool = False,
) -> EthWithdrawalEvent:
    return EthWithdrawalEvent(
        validator_index=validator_index,
        timestamp=TimestampMS(ts * 1000),
        amount=FVal(amount),
        withdrawal_address=TEST_ADDR1,
        is_exit=is_exit,
    )


def _eth_block(
        ts: Timestamp,
        amount: str,
        *,
        block_number: int,
        fee_recipient_tracked: bool = True,
        validator_index: int = 42,
) -> EthBlockEvent:
    return EthBlockEvent(
        validator_index=validator_index,
        timestamp=TimestampMS(ts * 1000),
        amount=FVal(amount),
        fee_recipient=TEST_ADDR1,
        fee_recipient_tracked=fee_recipient_tracked,
        block_number=block_number,
        is_mev_reward=False,
    )


def _kraken_event(
        ts: Timestamp,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        asset: Asset,
        amount: str,
        group_id: str,
) -> HistoryEvent:
    return HistoryEvent(
        group_identifier=group_id,
        sequence_index=0,
        timestamp=TimestampMS(ts * 1000),
        location=LOCATION_KRAKEN,
        location_label='kraken',
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
    )


def _kraken_movement(
        ts: Timestamp,
        subtype: Literal[
            HistoryEventSubType.RECEIVE,
            HistoryEventSubType.SPEND,
            HistoryEventSubType.FEE,
        ],
        asset: Asset,
        amount: str,
        group_id: str,
) -> AssetMovement:
    return AssetMovement(
        location=LOCATION_KRAKEN,
        event_subtype=subtype,
        asset=asset,
        amount=FVal(amount),
        timestamp=TimestampMS(ts * 1000),
        group_identifier=group_id,
        location_label='kraken',
    )


def _insert_issues(database: DBHandler, specs: Sequence[dict[str, Any]]) -> None:
    """Batch-insert `data_issues` rows defaulting to Ethereum / `TEST_ADDR1` / `TS_2025_JAN`."""
    for spec in specs:
        insert_data_issue(
            database=database,
            location=spec.get('location', LOCATION_ETHEREUM),
            location_label=spec.get('location_label', TEST_ADDR1),
            ts_start=spec.get('ts_start', TS_2025_JAN),
            **{
                k: v for k, v in spec.items()
                if k not in ('location', 'location_label', 'ts_start')
            },
        )


def _assert_breakdowns_reconcile(summary: dict[str, Any]) -> None:
    totals = summary['totals']
    for name in ('by_category', 'by_asset', 'by_location', 'by_account', 'by_month'):
        rows = summary['breakdowns'][name]
        assert sum(
            (FVal(r['realized_pnl']) for r in rows),
            start=ZERO,
        ) == FVal(totals['taxable_pnl']), name
        assert sum(
            (FVal(r['taxfree_pnl']) for r in rows),
            start=ZERO,
        ) == FVal(totals['taxfree_pnl']), name
        assert sum(
            (FVal(r['total_pnl']) for r in rows),
            start=ZERO,
        ) == FVal(totals['total_pnl']), name
        assert sum(
            (FVal(r['proceeds']) for r in rows),
            start=ZERO,
        ) == FVal(totals['proceeds']), name
        assert sum(
            (FVal(r['basis_removed']) for r in rows),
            start=ZERO,
        ) == FVal(totals['basis_removed']), name
        assert sum(r['num_events'] for r in rows) == totals['num_events'], name


@pytest.mark.parametrize(
    ('direction', 'event_type', 'event_subtype', 'entry_type', 'expected'),
    [
        (_D.RECEIVE, _T.STAKING, _S.REWARD, _E.HISTORY_EVENT, _C.STAKING_REWARD),
        (_D.RECEIVE, _T.RECEIVE, _S.BLOCK_PRODUCTION, _E.ETH_BLOCK_EVENT, _C.STAKING_REWARD),
        (_D.RECEIVE, _T.STAKING, _S.REWARD, _E.ETH_WITHDRAWAL_EVENT, _C.STAKING_REWARD),
        (_D.RECEIVE, _T.RECEIVE, _S.AIRDROP, _E.EVM_EVENT, _C.INCOME),
        (_D.SPEND, _T.SPEND, _S.FEE, _E.EVM_EVENT, _C.FEE),
        (_D.SPEND, _T.TRADE, _S.FEE, _E.EVM_EVENT, _C.FEE),
        (_D.SPEND, _T.WITHDRAWAL, _S.FEE, _E.ASSET_MOVEMENT_EVENT, _C.FEE),
        (_D.SPEND, _T.TRADE, _S.SPEND, _E.EVM_EVENT, _C.DISPOSAL),
        (_D.SPEND, _T.STAKING, _S.REMOVE_ASSET, _E.ETH_WITHDRAWAL_EVENT, _C.DISPOSAL),
        (_D.SPEND, _T.SPEND, _S.NONE, _E.EVM_EVENT, _C.DISPOSAL),
    ],
)
def test_classify_pnl_event_category(
        direction: CostBasisDirection,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        entry_type: HistoryBaseEntryType,
        expected: PnlEventCategory,
) -> None:
    assert classify_pnl_event_category(
        direction=direction,
        event_type=event_type,
        event_subtype=event_subtype,
        entry_type=entry_type,
    ) == expected


@pytest.mark.parametrize(
    ('asset_identifier', 'event_amount', 'consumed_lots', 'rule', 'counts_cost_basis', 'expected'),
    [
        (A_ETH.identifier, FVal('2'), [{'amount_consumed': '1'}], _DISPOSAL_RULE, None, FVal('1')),
        (A_USD.identifier, FVal('5'), [], _DISPOSAL_RULE, None, ZERO),
        (A_ETH.identifier, FVal('2'), [{'amount_consumed': '1'}], _EXPENSE_ONLY_RULE, None, ZERO),
        (
            A_ETH.identifier,
            FVal('2'),
            [{'amount_consumed': '1'}],
            _EXPENSE_ONLY_RULE,
            True,
            FVal('1'),
        ),
    ],
)
def test_get_missing_lot_remainder(
        asset_identifier: str,
        event_amount: FVal,
        consumed_lots: list[dict[str, Any]],
        rule: BaseEventSettings,
        counts_cost_basis: bool | None,
        expected: FVal,
) -> None:
    assert get_missing_lot_remainder(
        asset_identifier=asset_identifier,
        event_amount=event_amount,
        consumed_lots=consumed_lots,
        rule=rule,
        counts_cost_basis=counts_cost_basis,
    ) == expected


@pytest.mark.parametrize(
    ('rule', 'proceeds', 'realized_pnl', 'override', 'counts_cost_basis', 'expected'),
    [
        (_EXPENSE_ONLY_RULE, '100', '-100', False, None, False),
        (_EXPENSE_ONLY_RULE, '100', '-40', False, None, False),
        (_EXPENSE_ONLY_RULE, None, '-100', False, True, False),
        (_EXPENSE_ONLY_RULE, '100', None, False, True, False),
        (_NON_TAXABLE_RULE, '5', '-5', False, None, True),
        (_EXPENSE_ONLY_RULE, '5', '-5', True, None, True),
        (_EXPENSE_ONLY_RULE, '100', '-100', False, True, True),
        (_EXPENSE_ONLY_RULE, '100', '-40', False, False, False),
        (None, '100', '-100', False, None, True),
    ],
)
def test_includes_lot_disposals(
        rule: BaseEventSettings | None,
        proceeds: FVal | str | None,
        realized_pnl: FVal | str | None,
        override: bool,
        counts_cost_basis: bool | None,
        expected: bool,
) -> None:
    assert includes_lot_disposals(
        rule=rule,
        proceeds=proceeds,
        realized_pnl=realized_pnl,
        is_swap_fee_override=override,
        counts_cost_basis=counts_cost_basis,
    ) is expected


def test_summary_aggregation_parity_and_fval_exactness(database: DBHandler) -> None:
    """All 4 breakdowns reconcile exactly to totals with FVal precision across categories."""
    add_nontaxable_receive_rule(database)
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
            _kraken_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.STAKING,
                HistoryEventSubType.REWARD,
                A_ETH,
                '0.3',
                'kraken-stake-1',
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
    assert_preloaded_parity(database, filter_query, summary)

    assert summary['profit_currency'] == 'EUR'
    assert summary['method'] == 'fifo'
    assert summary['health'] == {
        'stale': False,
        'unprocessed_from_ts': None,
        'open_data_issues': {'total': 0, 'by_kind': {}},
    }
    assert summary['spending']['value'] == '5700.09'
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
        'proceeds': '6110.13',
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
        'net_fee_pnl': '-100.01',
    }

    for account in summary['breakdowns']['by_account']:
        assert 'event_ids' not in account
        for key in ('basis_removed', 'proceeds', 'total_pnl'):
            assert sum(FVal(asset[key]) for asset in account['assets']) == FVal(account[key])
    mixed, = [a for a in summary['breakdowns']['by_account'] if len(a['assets']) == 2]
    eth, dai = mixed['assets']
    assert eth == {
        'asset': A_ETH.identifier,
        'event_asset': A_ETH.identifier,
        'event_location_label': TEST_ADDR1,
        'amount_disposed': '0.3',
        'basis_removed': '300.03',
        'proceeds': '400.04',
        'total_pnl': '100.01',
        'unpriced': False,
    }
    assert dai['asset'] == A_DAI.identifier
    assert dai['amount_disposed'] == '100'
    assert dai['total_pnl'] == '-40'
    _assert_breakdowns_reconcile(summary)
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
        for k in ('by_category', 'by_asset', 'by_location', 'by_account', 'by_month')
    ) + 1  # grand_total
    assert summary['export_counts']['summary'] == expected_summary_rows
    assert summary['export_counts']['rules_and_settings'] == (
        RULES_AND_SETTINGS_STATIC_ROWS + len(summary['applied_rules'])
    )
    assert len(DEFAULT_PNL_EXPORT_FILES) == 5


def test_account_assets_with_imported_exchange_events(database: DBHandler) -> None:
    """A single Kraken account includes older events missing its label in history."""
    add_accounting_rule(database, HistoryEventType.RECEIVE)
    imported = _kraken_event(
        TS_2025_JAN, _T.RECEIVE, HistoryEventSubType.NONE, A_ETH, '1', 'imported',
    )
    imported.location_label = None
    run_cost_basis(
        database=database,
        events=[
            imported,
            _kraken_event(TS_2025_FEB, _T.RECEIVE, HistoryEventSubType.NONE, A_ETH, '2', 'api'),
        ],
        price_map={(A_ETH, TS_2025_JAN): 1000, (A_ETH, TS_2025_FEB): 1500},
    )
    query = HistoryEventFilterQuery.make()
    summary = query_pnl_report_summary(database, query)
    assert_preloaded_parity(database, query, summary)
    account, = summary['breakdowns']['by_account']
    assert account['location_label'] == 'kraken'
    asset, = account['assets']
    assert asset['event_location_label'] is None
    assert asset['total_pnl'] == '4000'
    assert asset['amount_disposed'] == '0'


def test_summary_rule_attribution(database: DBHandler) -> None:
    """Verify default, protocol, event override, and unruled event attribution."""
    recv_rule_id = add_nontaxable_receive_rule(database)
    default_spend_rule_id = add_accounting_rule(database, HistoryEventType.SPEND)
    protocol_rule_id = _add_swap_rule(database, counterparty='uniswap-v3')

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

    resolver = CostBasisRules(database)
    assert format_rule_label(None) == 'none'
    assert format_rule_label(
        resolver.resolve_info(
            default_ev_id,
            HistoryEventType.SPEND,
            HistoryEventSubType.NONE,
            None,
        ),
    ) == 'spend/none'
    assert format_rule_label(
        resolver.resolve_info(
            protocol_ev_id,
            HistoryEventType.TRADE,
            HistoryEventSubType.SPEND,
            'uniswap-v3',
        ),
    ) == 'trade/spend (uniswap-v3)'
    assert format_rule_label(
        resolver.resolve_info(
            override_ev_id,
            HistoryEventType.SPEND,
            HistoryEventSubType.NONE,
            None,
        ),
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


def test_unruled_event_override_preserves_linked_setting(database: DBHandler) -> None:
    """A fixed non-taxable override cannot absorb another event's linked taxable setting."""
    prices = {(A_ETH, TS_2025_JAN): 100}
    fixed, first, second = run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, amount=amount)
            for amount in ('1', '2', '3')
        ],
        price_map=prices,
        include_crypto2crypto=True,
    )
    fixed_rule = add_accounting_rule(
        database, HistoryEventType.RECEIVE, taxable=False, count_cost_basis_pnl=False,
        event_ids=[fixed],
    )
    rules = DBAccountingRules(database)
    first_rule, second_rule = [
        rules.add_accounting_rule(
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            counterparty=None,
            event_ids=[event_id],
            rule=_NON_TAXABLE_RULE,
            links={'taxable': 'include_crypto2crypto'},
        ) for event_id in (first, second)
    ]

    run_cost_basis(database=database, price_map=prices)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '500'
    assert first_rule == second_rule != fixed_rule
    assert {rule['identifier']: rule['event_ids'] for rule in summary['applied_rules']} == {
        fixed_rule: [fixed],
        first_rule: [first, second],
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

    _insert_issues(database, [
        # Open issues on active bucket (OPEN + UNRESOLVED + AUTO_REMEDIATING)
        {'kind': IssueKind.NEGATIVE_BALANCE, 'asset': A_ETH.identifier, 'ts_end': TS_2025_FEB},
        {
            'kind': IssueKind.UNMATCHED_BRIDGE,
            'asset': A_BTC.identifier,
            'state': IssueState.UNRESOLVED,
            'ts_end': TS_2025_FEB,
        },
        {
            'kind': IssueKind.CURRENT_BALANCE_MISMATCH,
            'asset': A_ETH.identifier,
            'state': IssueState.AUTO_REMEDIATING,
            'ts_end': TS_2025_FEB,
        },
        # Event-scoped open issue on an event in period without an event_cost_basis row
        {
            'kind': IssueKind.INVALID_EVENT_AMOUNT,
            'asset': A_USDC.identifier,
            'event_identifier': skipped_ev_id,
            'ts_end': TS_2025_FEB,
        },
        # Bucket-wide (asset == '') open issue on active wallet prefix
        {'kind': IssueKind.REBASING_TOKEN, 'asset': '', 'ts_end': TS_2025_FEB},
        # Excluded: resolved, dismissed, and inactive bucket issues
        {
            'kind': IssueKind.REBASING_TOKEN,
            'asset': A_ETH.identifier,
            'state': IssueState.RESOLVED,
            'ts_end': TS_2025_FEB,
        },
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'asset': A_BTC.identifier,
            'state': IssueState.DISMISSED,
            'ts_end': TS_2025_FEB,
        },
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_ETH.identifier,
            'ts_end': TS_2025_FEB,
        },
    ])

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['spending']['priced'] == 1
    assert summary['spending']['unpriced'] == 1
    assert summary['totals']['num_unpriced_events'] == 2
    assert summary['totals']['num_events'] == 3
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset['ETH']['num_unpriced_events'] == 1
    assert by_asset[A_DAI.identifier]['num_unpriced_events'] == 1
    assert by_asset['BTC']['num_unpriced_events'] == 0
    account, = summary['breakdowns']['by_account']
    assets = {row['asset']: row for row in account['assets']}
    assert assets['ETH']['unpriced'] is True
    assert assets['ETH']['amount_disposed'] == '1'
    assert assets[A_DAI.identifier]['amount_disposed'] == '0'
    assert assets['BTC']['unpriced'] is False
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


def test_summary_lot_disposals_missing_lot_fiat_fee_and_swap_fee_override(
        database: DBHandler,
) -> None:
    """Missing-lot crypto disposals (including swap-fee overrides) count a remainder row, while
    fiat fees and plain expense-only spends do not."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        count_entire_amount_spend=True,
    )
    _add_swap_rule(database)
    # Expense-only rule on trade fee; swap-fee pricing overrides it when fees are excluded
    # from cost basis
    _add_expense_fee_rule(database)

    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            # Dispose 2 ETH when only 1 ETH lot exists -> 1 consumed lot + 1 missing_lot row
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='2'),
            # Taxable fiat fee -> 0 lot disposal rows
            _kraken_event(
                Timestamp(TS_2025_JAN + 60),
                HistoryEventType.SPEND,
                HistoryEventSubType.FEE,
                A_USD,
                '5',
                'fiat-fee-1',
            ),
            # Swap with crypto fee leg whose lots are missing -> swap-fee override counts
            # 1 missing_lot row
            *make_swap_events(
                Timestamp(TS_2025_JAN + 120),
                spend=(A_DAI, '10'),
                receive=(A_BTC, '1'),
                fee=(A_ETH, '0.5'),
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
    # -5 USD fiat fee + 0 ETH swap fee (missing basis)
    assert summary['totals']['fees_taxable_pnl'] == '-5'
    assert summary['export_counts']['pnl_events'] == 4
    # 2 (ETH spend: 1 consumed + 1 missing) + 0 (fiat fee) + 1 (DAI swap spend missing)
    # + 1 (ETH swap fee missing)
    assert summary['export_counts']['lot_disposals'] == 4
    assert summary['unruled_events_count'] == 0


def test_summary_prior_period_blocked_bucket_and_protocol_issues(
        database: DBHandler,
) -> None:
    """Open issues on prior-period blocked buckets (wallet, protocol, asset-wide prefix, and
    `eth2` validator bucket) surface in health while unrelated buckets/protocols stay excluded."""
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        prior_ev_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(TS_2023_JUN, HistoryEventType.SPEND),
        )
        events_db.add_history_events(write_cursor=write_cursor, history=[
            _eth_withdrawal(TS_2025_JAN, '0.5'),
            make_evm_event(Timestamp(TS_2025_JAN + 60), HistoryEventType.SPEND),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_DAI,
                counterparty='aave-v3',
            ),
        ])
    assert prior_ev_id is not None

    _insert_issues(database, [
        # 1) Prior-period wallet bucket issue (no event_cost_basis rows in 2025)
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'asset': A_ETH.identifier,
            'event_identifier': prior_ev_id,
        },
        # 2) Protocol-scoped issue matching filtered event counterparty
        {
            'kind': IssueKind.CURRENT_BALANCE_MISMATCH,
            'protocol': 'aave-v3',
            'asset': A_DAI.identifier,
        },
        # 3) Asset-wide (asset == '') protocol prefix issue matching filtered counterparty
        {'kind': IssueKind.REBASING_TOKEN, 'protocol': 'aave-v3', 'asset': ''},
        # 4) Prior-period eth2 validator bucket issue matched via EthWithdrawalEvent entry_type
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'protocol': CPT_ETH2,
            'asset': A_ETH.identifier,
            'ts_start': TS_2023_JUN,
        },
        # Excluded: unrelated protocol on same address/asset + unrelated chain/address
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'protocol': 'compound-v3',
            'asset': A_DAI.identifier,
        },
        {
            'kind': IssueKind.CURRENT_BALANCE_MISMATCH,
            'protocol': 'compound-v3',
            'asset': A_ETH.identifier,
            'ts_start': TS_2023_JUN,
        },
        {
            'kind': IssueKind.UNMATCHED_BRIDGE,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_BTC.identifier,
        },
    ])

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['num_events'] == 0
    assert summary['health']['open_data_issues'] == {
        'total': 4,
        'by_kind': {
            IssueKind.CURRENT_BALANCE_MISMATCH.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 2,
            IssueKind.REBASING_TOKEN.value: 1,
        },
    }

    # Narrowed strictly to the EthWithdrawalEvent timestamp: wallet + eth2 issues match,
    # compound-v3 stays excluded
    eth2_only = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=TS_2025_JAN),
    )
    assert eth2_only['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {IssueKind.NEGATIVE_BALANCE.value: 2},
    }


def test_summary_spending_with_zero_price(database: DBHandler) -> None:
    """A known zero price is not a missing quote."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND),
        ],
        price_map={(A_ETH, TS_2025_JAN): 100, (A_ETH, TS_2025_FEB): 0},
    )
    assert query_pnl_report_summary(database, HistoryEventFilterQuery.make())['spending'] == {
        'assets': [{'asset': 'ETH', 'amount': '1'}],
        'value': '0',
        'priced': 1,
        'unpriced': 0,
    }


def test_summary_insights_tie_breaking_positive_only_and_zero_pnl(database: DBHandler) -> None:
    """Insights break equal top-gainer/largest-loss ties alphabetically, leave `largest_loss` as
    `None` when only gains exist, and leave both `None` for break-even (`0` PnL) summaries."""
    add_nontaxable_receive_rule(database)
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
            # Both DAI and USDC lose -50 -> alphabetical tie-break on identifier
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_USDC),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_DAI),
            # Break-even (0 PnL) disposal in Feb
            make_evm_event(Timestamp(TS_2025_FEB - 600), HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, asset=A_DAI),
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
            (A_DAI, Timestamp(TS_2025_FEB - 600)): 1,
            (A_DAI, TS_2025_FEB): 1,
        },
    )

    jan_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=TS_2025_JAN),
    )
    assert jan_summary['insights']['top_gainer'] == {'asset': 'BTC', 'total_pnl': '100'}
    expected_loser = min(A_DAI.identifier, A_USDC.identifier)
    assert jan_summary['insights']['largest_loss'] == {'asset': expected_loser, 'total_pnl': '-50'}
    assert [row['key'] for row in jan_summary['breakdowns']['by_asset']] == [
        'BTC',
        'ETH',
        *sorted([A_DAI.identifier, A_USDC.identifier]),
    ]

    positive_only = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=TS_2025_JAN,
            to_ts=TS_2025_JAN,
            assets=(A_ETH,),
        ),
    )
    assert positive_only['insights'] == {
        'top_gainer': {'asset': A_ETH.identifier, 'total_pnl': '100'},
        'largest_loss': None,
        'net_fee_pnl': '0',
    }

    zero_pnl = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_FEB),
    )
    assert zero_pnl['totals']['num_events'] == 1
    assert zero_pnl['totals']['total_pnl'] == '0'
    assert zero_pnl['insights'] == {
        'top_gainer': None,
        'largest_loss': None,
        'net_fee_pnl': '0',
    }


def test_summary_open_data_issues_with_alias_filters(database: DBHandler) -> None:
    """`_count_open_data_issues` handles filters referencing `history_events_identifier`
    (`state_markers`, `identifiers`, `ignored_ids`, Bitcoin `addresses`) and Step 2 `and_op=False`
    (`OR`) filters without leaking unrelated open data issues."""
    add_nontaxable_receive_rule(database)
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

    _insert_issues(database, [
        {
            'kind': IssueKind.INVALID_EVENT_AMOUNT,
            'asset': A_USDC.identifier,
            'event_identifier': zero_spend_id,
        },
        # Unmatched open bucket-scoped issue on an unrelated wallet/chain so fallback bucket
        # query always runs
        {
            'kind': IssueKind.NEGATIVE_BALANCE,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_BTC.identifier,
            'event_identifier': None,
        },
    ])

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
        # and_op=False ORs entry_type filter with addresses
        (HistoryEventWithCounterpartyFilterQuery.make(and_op=False, addresses=[btc_addr]), 1),
    ):
        summary = query_pnl_report_summary(database=database, filter_query=filter_query)
        assert summary['health']['open_data_issues']['total'] == expected_issues, filter_query

    # Step 2 OR-filter verification: multi-branch OR matches only its target event-scoped issues
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        ev_eth = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(Timestamp(TS_2025_JAN + 120), HistoryEventType.SPEND, amount='0'),
        )
        ev_btc = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN + 180),
                HistoryEventType.SPEND,
                amount='0',
                asset=A_BTC,
            ),
        )
        ev_dai = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(TS_2025_JAN + 240),
                HistoryEventType.SPEND,
                amount='0',
                asset=A_DAI,
            ),
        )
    assert ev_eth is not None
    assert ev_btc is not None
    assert ev_dai is not None
    _insert_issues(database, [
        {
            'kind': IssueKind.INVALID_EVENT_AMOUNT,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_ETH.identifier,
            'event_identifier': ev_eth,
        },
        {
            'kind': IssueKind.UNMATCHED_BRIDGE,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_BTC.identifier,
            'event_identifier': ev_btc,
        },
        {
            'kind': IssueKind.REBASING_TOKEN,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR2,
            'asset': A_DAI.identifier,
            'event_identifier': ev_dai,
        },
    ])

    or_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            and_op=False,
            identifiers=[ev_eth],
            assets=(A_BTC,),
        ),
    )
    assert or_summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.INVALID_EVENT_AMOUNT.value: 1,
            IssueKind.UNMATCHED_BRIDGE.value: 1,
        },
    }


@pytest.mark.parametrize(
    (
        'validator_indices',
        'events',
        'price_map',
        'expected_totals',
        'expected_lot_disposals',
        'check_preloaded',
    ),
    [
        pytest.param(
            (42,),
            [
                make_evm_event(
                    Timestamp(TS_2025_JAN - 1200),
                    HistoryEventType.RECEIVE,
                    amount='32',
                ),
                _eth_deposit(Timestamp(TS_2025_JAN - 600), '32'),
                # Slashed exit: 30 ETH returned -> 2 ETH lost at 1000 EUR/ETH
                _eth_withdrawal(TS_2025_JAN, '30', is_exit=True),
            ],
            {
                (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1000'),
                (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1000'),
                (A_ETH, TS_2025_JAN): FVal('2500'),
            },
            {
                'proceeds': '0',
                'basis_removed': '2000',
                'taxable_pnl': '-2000',
                'total_pnl': '-2000',
                'num_events': 1,
                'num_unpriced_events': 0,
                'lots_consumed_count': 1,
                'taxfree_lots_count': 0,
            },
            1,
            True,
            id='priced_standard',
        ),
        pytest.param(
            (42,),
            [
                # Validator holds 2 ETH across 2 lots: 1 ETH @ 2000 + 1 ETH @ 0
                make_evm_event(
                    Timestamp(TS_2025_JAN - 1200),
                    HistoryEventType.RECEIVE,
                    amount='1',
                ),
                make_evm_event(
                    Timestamp(TS_2025_JAN - 900),
                    HistoryEventType.RECEIVE,
                    amount='1',
                ),
                _eth_deposit(Timestamp(TS_2025_JAN - 600), '2'),
                # Slashed exit: 28 ETH returned -> 4 ETH lost, moved=[], drained=None
                _eth_withdrawal(TS_2025_JAN, '28', is_exit=True),
            ],
            {
                (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('2000'),
                (A_ETH, Timestamp(TS_2025_JAN - 900)): FVal('0'),
                (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('2000'),
                (A_ETH, TS_2025_JAN): FVal('2500'),
            },
            {
                'basis_removed': '2000',
                'taxable_pnl': '-2000',
                'num_events': 1,
                'num_unpriced_events': 0,
                'lots_consumed_count': 2,
                'taxfree_lots_count': 0,
            },
            3,
            False,
            id='priced_partial_missing_zero_basis',
        ),
        pytest.param(
            (42,),
            [
                # 1 ETH long-term (> 1y -> tax-free) @ 1000 + 31 ETH short-term @ 1500
                make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='1'),
                make_evm_event(
                    Timestamp(TS_2025_JAN - 1200),
                    HistoryEventType.RECEIVE,
                    amount='31',
                ),
                _eth_deposit(Timestamp(TS_2025_JAN - 600), '32'),
                # Unpriced slashed exit: 2 ETH lost (1 tax-free @ 1000 + 1 taxable @ 1500)
                _eth_withdrawal(TS_2025_JAN, '30', is_exit=True),
            ],
            {
                (A_ETH, TS_2023_JUN): FVal('1000'),
                (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1500'),
                (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1500'),
            },
            {
                'basis_removed': '2500',
                'num_events': 1,
                'num_unpriced_events': 1,
                'lots_consumed_count': 2,
                'taxfree_lots_count': 1,
            },
            0,
            False,
            id='unpriced_taxfree_split',
        ),
        pytest.param(
            (43, 44),
            [
                # 56 ETH wallet: 20 ETH into validator 43 (missing 12) + 36 ETH into 44 (4 extra)
                make_evm_event(
                    Timestamp(TS_2025_JAN - 1200),
                    HistoryEventType.RECEIVE,
                    amount='56',
                ),
                _eth_deposit(Timestamp(TS_2025_JAN - 600), '20', validator_index=43),
                _eth_deposit(Timestamp(TS_2025_JAN - 590), '36', validator_index=44),
                # Validator 43: loss=2, moved=18; Validator 44: loss=2, moved=30, drained=4
                _eth_withdrawal(TS_2025_JAN, '30', validator_index=43, is_exit=True),
                _eth_withdrawal(
                    Timestamp(TS_2025_JAN + 60),
                    '30',
                    validator_index=44,
                    is_exit=True,
                ),
            ],
            {
                (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('1000'),
                (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1000'),
                (A_ETH, Timestamp(TS_2025_JAN - 590)): FVal('1000'),
            },
            {
                'basis_removed': '4000',
                'num_events': 2,
                'num_unpriced_events': 2,
                'lots_consumed_count': 2,
                'taxfree_lots_count': 0,
            },
            0,
            False,
            id='unpriced_missing_basis_and_drained',
        ),
    ],
)
def test_summary_eth2_slashing_exit_lot_accounting(
        database: DBHandler,
        validator_indices: tuple[int, ...],
        events: list[Any],
        price_map: dict[tuple[Asset, Timestamp], FVal],
        expected_totals: dict[str, Any],
        expected_lot_disposals: int,
        check_preloaded: bool,
) -> None:
    """ETH2 slashing exits count only lost-lot cost basis and lots (including trailing 0-basis
    lots when `moved == []`), excluding moved principal and drained leftover lots."""
    add_nontaxable_receive_rule(database)
    add_eth2_validators(database, validator_indices=validator_indices)

    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=events,
        price_map=price_map,
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    if check_preloaded:
        assert_preloaded_parity(database, filter_query, summary)

    for key, value in expected_totals.items():
        assert summary['totals'][key] == value, key
    assert summary['export_counts']['lot_disposals'] == expected_lot_disposals
    by_asset = {row['key']: row for row in summary['breakdowns']['by_asset']}
    assert by_asset[A_ETH.identifier]['basis_removed'] == expected_totals['basis_removed']
    assert (
        by_asset[A_ETH.identifier]['num_unpriced_events'] ==
        expected_totals['num_unpriced_events']
    )


def test_summary_excludes_non_taxable_spends_and_builtin_unruled(database: DBHandler) -> None:
    """Non-taxable spends and built-in cost-basis mechanics (swap receive/fee legs, fiat buys,
    MULTI_TRADE swaps, AssetMovement CEX transfers, KFEE spends, and taxable=False overrides)
    stay out of PnL totals/breakdowns/pnl_events and do not inflate `unruled_events_count`, while
    genuinely unruled spends/receives still do."""
    assert is_acquisition_or_transfer_row(0) is True
    assert is_acquisition_or_transfer_row(1) is False
    assert is_pnl_event_row(0) is False
    assert is_pnl_event_row(1) is True

    add_nontaxable_receive_rule(database)
    spend_rule_id = add_accounting_rule(database, HistoryEventType.SPEND)
    swap_rule_id = _add_swap_rule(database)
    multi_swap_rule_id = _add_swap_rule(database, event_type=HistoryEventType.MULTI_TRADE)

    events_db = DBHistoryEvents(database)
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
                amount='20',
                asset=A_DAI,
            ),
            # 1) Taxable ETH disposal: proceeds=200, basis=100, pnl=+100
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='1', asset=A_ETH),
            # 2) Crypto swap with fee leg folded into cost basis (fee_taxable=False)
            *make_swap_events(
                Timestamp(TS_2025_JAN + 30),
                spend=(A_DAI, '5'),
                receive=(A_BTC, '0.01'),
                fee=(A_ETH, '0.5'),
            ),
            # 3) Fiat-to-crypto buy (spend leg is fiat -> only TRADE/RECEIVE in event_cost_basis)
            *make_swap_events(
                Timestamp(TS_2025_JAN + 60),
                spend=(A_USD, '100'),
                receive=(A_ETH, '0.5'),
            ),
            # 4) MULTI_TRADE swap with receive + fee folded into basis
            *make_swap_events(
                Timestamp(TS_2025_JAN + 90),
                spend=(A_DAI, '5'),
                receive=(A_USDC, '1'),
                fee=(A_ETH, '0.1'),
                event_type=HistoryEventType.MULTI_TRADE,
            ),
            # 5) Unmatched CEX AssetMovement deposit + withdrawal (non-taxable, built-in)
            _kraken_movement(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventSubType.RECEIVE,
                A_ETH,
                '1',
                'cex-dep-non-taxable',
            ),
            _kraken_movement(
                Timestamp(TS_2025_JAN + 180),
                HistoryEventSubType.SPEND,
                A_ETH,
                '0.5',
                'cex-wd-non-taxable',
            ),
            # 6) Kraken KFEE spend (hardcoded non-taxable, built-in)
            _kraken_event(
                Timestamp(TS_2025_JAN + 240),
                HistoryEventType.SPEND,
                HistoryEventSubType.FEE,
                A_KFEE,
                '10',
                'kraken-kfee-non-taxable',
            ),
            # 7) Two genuinely unruled events (must be counted as unruled)
            make_evm_event(
                Timestamp(TS_2025_JAN + 300),
                HistoryEventType.SPEND,
                amount='1',
                event_subtype=HistoryEventSubType.DONATE,
                asset=A_ETH,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 330),
                HistoryEventType.RECEIVE,
                amount='5',
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_DAI,
            ),
        ])
        # 8) Event-specific taxable=False spend override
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
            FVal('1') if asset in (A_KFEE, A_USD, A_USDC)
            else FVal('1000') if asset == A_BTC
            else (FVal('1') if ts < TS_2025_JAN else FVal('2')) if asset == A_DAI
            else (FVal('100') if ts < TS_2025_JAN else FVal('200')),
        ),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    # Only the 1 ETH disposal (200/100) and the two 5 DAI swap spends (10/5 each) enter PnL
    assert summary['totals'] == {
        'taxable_pnl': '110',
        'taxfree_pnl': '0',
        'total_pnl': '110',
        'proceeds': '220',
        'basis_removed': '110',
        'disposals_taxable_pnl': '110',
        'income_taxable_pnl': '0',
        'fees_taxable_pnl': '0',
        'num_events': 3,
        'num_unpriced_events': 0,
        'lots_consumed_count': 3,
        'taxfree_lots_count': 0,
    }
    assert [r['key'] for r in summary['breakdowns']['by_category']] == ['disposal']
    assert {r['key'] for r in summary['breakdowns']['by_asset']} == {
        A_ETH.identifier,
        A_DAI.identifier,
    }
    assert [r['key'] for r in summary['breakdowns']['by_location']] == [LOCATION_ETHEREUM]
    assert [r['key'] for r in summary['breakdowns']['by_month']] == ['2025-01']
    _assert_breakdowns_reconcile(summary)

    assert summary['export_counts']['pnl_events'] == 3
    assert summary['export_counts']['lot_disposals'] == 3
    # swap receive + swap fee + fiat buy receive + multi receive + multi fee + CEX dep + CEX wd
    # + KFEE + unruled spend + unruled airdrop + override spend
    assert summary['export_counts']['acquisitions_and_transfers'] == 11
    assert summary['unruled_events_count'] == 2
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN), group_by=None,
    )['num_unruled_events'] == 2

    rules_by_id = {rule['identifier']: rule for rule in summary['applied_rules']}
    assert set(rules_by_id.keys()) == {
        spend_rule_id,
        swap_rule_id,
        multi_swap_rule_id,
        override_rule_id,
    }
    assert rules_by_id[spend_rule_id]['pnl_impact'] == '100'
    assert rules_by_id[swap_rule_id]['pnl_impact'] == '5'
    assert rules_by_id[multi_swap_rule_id]['pnl_impact'] == '5'
    assert rules_by_id[override_rule_id]['matched_events'] == 1
    assert rules_by_id[override_rule_id]['pnl_impact'] == '0'
    assert rules_by_id[override_rule_id]['event_ids'] == [override_ev_id]


def test_summary_excludes_non_taxable_crypto2crypto_swap_spends(database: DBHandler) -> None:
    """When include_crypto2crypto=False, non-taxable crypto swap spends do not inflate PnL totals,
    breakdowns, or pnl_events, while remaining attributed in applied_rules and
    acquisitions_and_transfers."""
    add_nontaxable_receive_rule(database)
    swap_rule_id = _add_swap_rule(database)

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
            *make_swap_events(TS_2025_JAN, spend=(A_ETH, '1'), receive=(A_BTC, '1')),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2025_JAN else FVal('500')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals'] == _ZERO_TOTALS
    assert summary['breakdowns'] == {
        'by_category': [],
        'by_asset': [],
        'by_location': [],
        'by_account': [],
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
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2024_JUN - 600), HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(TS_2024_JUN, HistoryEventType.SPEND, amount='1'),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2024_JUN else FVal('200')),
    )

    _insert_issues(database, [
        {'kind': IssueKind.NEGATIVE_BALANCE, 'asset': A_ETH.identifier, 'ts_start': TS_2023_JUN},
        {
            'kind': IssueKind.CURRENT_BALANCE_MISMATCH,
            'asset': A_ETH.identifier,
            'ts_start': TS_2024_JUN,
        },
        {'kind': IssueKind.REBASING_TOKEN, 'asset': A_ETH.identifier, 'ts_start': TS_2025_JAN},
    ])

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


def test_summary_unruled_events_eth2_non_taxable_rewards_and_blocks(database: DBHandler) -> None:
    """Non-taxable EthWithdrawalEvent consensus rewards and EthBlockEvent rows are built-in
    rule-free events and do not inflate `unruled_events_count`."""
    add_eth2_validators(database)

    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=False,
        events=[
            _eth_withdrawal(TS_2025_JAN, '0.5'),
            _eth_block(Timestamp(TS_2025_JAN + 60), '0.2', block_number=19_000_000),
            _eth_block(
                Timestamp(TS_2025_JAN + 120),
                '0.1',
                block_number=19_000_001,
                fee_recipient_tracked=False,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('2000')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['unruled_events_count'] == 0
    assert summary['totals']['num_events'] == 2
    assert summary['totals']['income_taxable_pnl'] == '600'
    assert summary['export_counts']['pnl_events'] == 2
    assert summary['export_counts']['acquisitions_and_transfers'] == 1
    assert summary['applied_rules'] == []


def test_summary_unruled_events_use_history_asset(database: DBHandler) -> None:
    """A rule review must identify the original event, even when its lot uses another asset."""
    event_id, = run_cost_basis(
        database=database,
        events=[make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, asset=A_ETH2)],
        price_map={(A_ETH, TS_2025_JAN): 100, (A_ETH2, TS_2025_JAN): 100},
        treat_eth2_as_eth=True,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT asset FROM event_cost_basis WHERE event_identifier = ?',
            (event_id,),
        ).fetchone() == (A_ETH.identifier,)

    summary = query_pnl_report_summary(database, filter_query := HistoryEventFilterQuery.make())
    assert_preloaded_parity(database, filter_query, summary)
    assert summary['unruled_event_groups'] == [{
        'event_type': 'receive',
        'event_subtype': 'none',
        'counterparty': None,
        'count': 1,
        'default_rule_count': 1,
        'events': [{
            'event_identifier': event_id,
            'asset': A_ETH2.identifier,
            'amount': '1',
            'timestamp': TS_2025_JAN * 1000,
            'location': LOCATION_ETHEREUM,
        }],
    }]


def test_summary_unruled_event_groups_are_bounded(database: DBHandler) -> None:
    """Summary caps unruled groups and per-group sample events while keeping exact counts."""
    large_group_total = MAX_UNRULED_EVENTS_PER_GROUP + 5
    events = [
        make_evm_event(
            Timestamp(TS_2025_JAN + i),
            HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP,
            counterparty='uniswap-v3',
        )
        for i in range(large_group_total)
    ]
    price_map = {(A_ETH, Timestamp(TS_2025_JAN + i)): 100 for i in range(large_group_total)}
    events.extend(
        make_evm_event(
            TS_2025_JAN,
            HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP,
            counterparty=f'proto-{idx:03d}',
        )
        for idx in range(MAX_UNRULED_EVENT_GROUPS - 1)
        for _ in range(2)
    )
    events.append(make_evm_event(
        TS_2025_JAN,
        HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.AIRDROP,
        counterparty='proto-tail',
    ))

    inserted_ids = run_cost_basis(database=database, events=events, price_map=price_map)
    expected_total = len(events)
    start = large_group_total - MAX_UNRULED_EVENTS_PER_GROUP
    expected_newest_ids = list(reversed(inserted_ids[start:large_group_total]))

    summary = query_pnl_report_summary(database, filter_query := HistoryEventFilterQuery.make())
    assert_preloaded_parity(database, filter_query, summary)
    assert summary['unruled_events_count'] == expected_total
    groups = summary['unruled_event_groups']
    assert len(groups) == MAX_UNRULED_EVENT_GROUPS
    assert groups[0]['counterparty'] == 'uniswap-v3'
    assert groups[0]['count'] == large_group_total
    assert all(group['default_rule_count'] == expected_total for group in groups)
    assert [e['event_identifier'] for e in groups[0]['events']] == expected_newest_ids
    assert all(group['counterparty'] != 'proto-tail' for group in groups)


def test_summary_unruled_events_group_companion_resolution(database: DBHandler) -> None:
    """Group-based companion resolution covers non-TRADE swaps (even when filtered to the received
    asset), counts standalone unpaired TRADE/RECEIVE as unruled, and never lets a swap mask an
    unruled RECEIVE/AIRDROP in the same transaction."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL)
    _add_swap_rule(database)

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
            *make_swap_events(
                Timestamp(TS_2025_JAN + 120),
                spend=(A_ETH, '1'),
                receive=(A_DAI, '100'),
                tx_ref=swap_with_airdrop_tx,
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

    unpaired_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(
            from_ts=Timestamp(TS_2025_JAN + 60),
            to_ts=Timestamp(TS_2025_JAN + 60),
        ),
    )
    assert unpaired_summary['unruled_events_count'] == 1

    airdrop_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=Timestamp(TS_2025_JAN + 120)),
    )
    assert airdrop_summary['unruled_events_count'] == 1

    full_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert full_summary['unruled_events_count'] == 2
    realized = query_realized_pnl(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN), group_by=None,
    )
    assert realized['num_unruled_events'] == 2
    assert realized['report_readiness']['num_unruled_events'] == 2


def test_summary_builtin_rule_ignored_events_bypass_matching_user_rules(
        database: DBHandler,
) -> None:
    """Built-in rule-ignored events (ETH2 withdrawals/blocks/deposits, Kraken staking rewards,
    CEX AssetMovement receives, and KFEE spends) do not pick up unrelated user rules for
    categorization, lot disposals, or `applied_rules` attribution."""
    add_nontaxable_receive_rule(database)
    # Unrelated user rules sharing `(event_type, event_subtype, counterparty=None)`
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

    add_eth2_validators(database)

    deposit_ts = Timestamp(TS_2025_JAN - 600)
    run_cost_basis(
        database=database,
        eth_staking_taxable_after_withdrawal_enabled=True,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='32'),
            _eth_deposit(deposit_ts, '32'),
            # Slashed exit: 2 ETH lost @ 1000 basis, 2500 spot
            _eth_withdrawal(TS_2025_JAN, '30', is_exit=True),
            # Tracked ETH2 block reward (+1250)
            _eth_block(Timestamp(TS_2025_JAN + 60), '0.5', block_number=19_000_002),
            # Kraken STAKING/REWARD (+1250; hardcoded taxable despite taxable=False user rule)
            _kraken_event(
                Timestamp(TS_2025_JAN + 90),
                HistoryEventType.STAKING,
                HistoryEventSubType.REWARD,
                A_ETH,
                '0.5',
                'kraken-stake-builtin',
            ),
            # CEX AssetMovement receive
            _kraken_movement(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventSubType.RECEIVE,
                A_ETH,
                '1',
                'cex-dep-builtin',
            ),
            # Kraken KFEE spend
            _kraken_event(
                Timestamp(TS_2025_JAN + 180),
                HistoryEventType.SPEND,
                HistoryEventSubType.FEE,
                A_KFEE,
                '10',
                'kraken-kfee-builtin',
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
    # Slashing exit stays disposal (not fee), Kraken + ETH2 block rewards sum to +2500 income
    assert summary['totals']['disposals_taxable_pnl'] == '-2000'
    assert summary['totals']['income_taxable_pnl'] == '2500'
    assert summary['totals']['fees_taxable_pnl'] == '0'
    assert summary['insights']['net_fee_pnl'] == '0'
    assert summary['export_counts']['lot_disposals'] == 1
    assert summary['unruled_events_count'] == 0
    applied_rule_ids = {rule['identifier'] for rule in summary['applied_rules']}
    assert applied_rule_ids.isdisjoint({
        unstake_rule_id,
        staking_reward_rule_id,
        deposit_rule_id,
        fee_rule_id,
    })


@pytest.mark.parametrize(
    (
        'method',
        'settings',
        'events',
        'price_map',
        'from_ts',
        'expected_lot_disposals',
        'expected_taxfree_lots',
        'extra_asset_filter',
        'expected_filtered_disposals',
    ),
    [
        pytest.param(
            CostBasisMethod.FIFO,
            {},
            [
                make_evm_event(
                    Timestamp(TS_2025_JAN - 600),
                    HistoryEventType.RECEIVE,
                    amount='10',
                    asset=A_DAI,
                ),
                make_evm_event(
                    Timestamp(TS_2025_JAN - 600),
                    HistoryEventType.RECEIVE,
                    amount='20',
                    asset=A_USDC,
                ),
                # Swap with USDC fee where basis == proceeds (5 == 5)
                *make_swap_events(
                    TS_2025_JAN,
                    spend=(A_DAI, '10'),
                    receive=(A_BTC, '1'),
                    fee=(A_USDC, '5'),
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
            lambda asset, _to, _ts: Price(FVal('10') if asset == A_BTC else FVal('1')),
            TS_2025_JAN,
            2,
            0,
            A_USDC,
            1,
            id='basis_equals_proceeds',
        ),
        pytest.param(
            CostBasisMethod.ACB,
            {},
            [
                make_evm_event(
                    Timestamp(TS_2025_JAN - 600),
                    HistoryEventType.RECEIVE,
                    amount='7',
                    asset=A_ETH,
                ),
                make_evm_event(
                    Timestamp(TS_2025_JAN - 600),
                    HistoryEventType.RECEIVE,
                    amount='10',
                    asset=A_DAI,
                ),
                *make_swap_events(
                    TS_2025_JAN,
                    spend=(A_DAI, '10'),
                    receive=(A_BTC, '1'),
                    fee=(A_ETH, '7'),
                ),
            ],
            {
                (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal(1) / FVal(49),
                (A_DAI, Timestamp(TS_2025_JAN - 600)): FVal('1'),
                (A_DAI, TS_2025_JAN): FVal('1'),
                (A_BTC, TS_2025_JAN): FVal('10'),
                (A_ETH, TS_2025_JAN): FVal(10_000) / FVal(17),
            },
            TS_2025_JAN,
            2,
            0,
            None,
            None,
            id='repeating_decimal_acb',
        ),
        pytest.param(
            CostBasisMethod.FIFO,
            {'taxfree_after_period': YEAR_IN_SECONDS},
            [
                make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='0.2', asset=A_ETH),
                make_evm_event(
                    Timestamp(TS_2025_FEB - 600),
                    HistoryEventType.RECEIVE,
                    amount='0.5',
                    asset=A_ETH,
                ),
                make_evm_event(
                    Timestamp(TS_2025_FEB - 600),
                    HistoryEventType.RECEIVE,
                    amount='10',
                    asset=A_DAI,
                ),
                *make_swap_events(
                    TS_2025_FEB,
                    spend=(A_DAI, '10'),
                    receive=(A_BTC, '1'),
                    fee=(A_ETH, '0.5'),
                ),
            ],
            {
                (A_ETH, TS_2023_JUN): FVal('100'),
                (A_ETH, Timestamp(TS_2025_FEB - 600)): FVal('100'),
                (A_DAI, Timestamp(TS_2025_FEB - 600)): FVal('1'),
                (A_DAI, TS_2025_FEB): FVal('1'),
                (A_BTC, TS_2025_FEB): FVal('10'),
                (A_ETH, TS_2025_FEB): FVal('300'),
            },
            TS_2025_FEB,
            3,
            1,
            None,
            None,
            id='taxfree_split',
        ),
    ],
)
def test_summary_swap_fee_override_lot_disposals(
        database: DBHandler,
        method: CostBasisMethod,
        settings: dict[str, Any],
        events: list[Any],
        price_map: Any,
        from_ts: Timestamp,
        expected_lot_disposals: int,
        expected_taxfree_lots: int,
        extra_asset_filter: Asset | None,
        expected_filtered_disposals: int | None,
) -> None:
    """Overridden expense-only swap fees count toward `lot_disposals` even when
    `basis_removed == proceeds`, under repeating-decimal ACB basis/rates, and under
    `taxfree_after_period` splits, while standalone expense-only fees remain excluded."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    _add_expense_fee_rule(database, HistoryEventType.TRADE)
    _add_expense_fee_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        method=method,
        include_fees_in_cost_basis=False,
        events=events,
        price_map=price_map,
        **settings,
    )

    full = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=from_ts),
    )
    assert full['export_counts']['lot_disposals'] == expected_lot_disposals
    assert full['totals']['taxfree_lots_count'] == expected_taxfree_lots

    if extra_asset_filter is not None:
        filtered = query_pnl_report_summary(
            database=database,
            filter_query=HistoryEventFilterQuery.make(
                from_ts=from_ts,
                assets=(extra_asset_filter,),
            ),
        )
        assert filtered['export_counts']['lot_disposals'] == expected_filtered_disposals


def test_summary_basis_transfer_rule_attribution_and_non_masking(database: DBHandler) -> None:
    """`BASIS_TRANSFER` rules appear in `applied_rules` only when the pass actually paired the
    legs (covered or uncovered), not when `ASSET_MOVEMENT_MATCH` carried the lots independently,
    and a `BASIS_TRANSFER` pair does not suppress an unrelated unruled non-transfer receive
    sharing the same `group_identifier`."""
    basis_transfer_rule_id = add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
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
    ts_matched = Timestamp(TS_2025_JAN + 60)
    ts_uncovered = Timestamp(TS_2025_JAN + 120)
    with database.user_write() as write_cursor:
        matched_out_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                ts_matched, _T.DEPOSIT, amount='1', event_subtype=_S.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH, location_label=TEST_ADDR1,
            ),
        )
        matched_in_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                Timestamp(ts_matched + 10), _T.RECEIVE, amount='1',
                asset=A_ETH, location_label=TEST_ADDR2,
            ),
        )
        assert matched_out_id is not None and matched_in_id is not None
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (matched_out_id, matched_in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),  # noqa: E501
        )

    tx_ref = make_evm_tx_hash()
    uncovered_tx = make_evm_tx_hash()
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
            # Unrelated unruled receive in the same transaction (not TRANSFER_IN)
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.RECEIVE,
                amount='5',
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USDC,
                tx_ref=tx_ref,
                sequence_index=2,
            ),
            # Uncovered same-group basis transfer (moved=[] still persists pairing metadata)
            make_evm_event(
                ts_uncovered, _T.DEPOSIT, amount='1', event_subtype=_S.DEPOSIT_TO_PROTOCOL,
                asset=A_BTC, tx_ref=uncovered_tx, sequence_index=0,
            ),
            make_evm_event(
                ts_uncovered, _T.RECEIVE, amount='1', event_subtype=_S.RECEIVE_WRAPPED,
                asset=A_WETH, tx_ref=uncovered_tx, sequence_index=1,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('100')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert_preloaded_parity(database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN), summary)
    assert summary['totals']['num_events'] == 0
    assert summary['unruled_events_count'] == 1
    assert summary['export_counts']['acquisitions_and_transfers'] == 7
    assert summary['applied_rules'] == [{
        'identifier': basis_transfer_rule_id,
        'scope': PnlRuleScope.DEFAULT.value,
        'event_type': 'deposit',
        'event_subtype': 'deposit to protocol',
        'counterparty': None,
        'event_ids': None,
        'taxable': False,
        'count_cost_basis_pnl': False,
        'count_entire_amount_spend': False,
        'accounting_treatment': 'basis transfer',
        'matched_events': 2,
        'pnl_impact': '0',
    }]

    matched_filter = HistoryEventFilterQuery.make(
        from_ts=ts_matched, to_ts=Timestamp(ts_matched + 10),
    )
    matched_summary = query_pnl_report_summary(database, matched_filter)
    assert_preloaded_parity(database, matched_filter, matched_summary)
    assert matched_summary['applied_rules'] == []
    assert matched_summary['unruled_events_count'] == 0
    assert query_realized_pnl(database, matched_filter, group_by=None)['num_unruled_events'] == 0

    dai_summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_DAI,)),
    )
    assert dai_summary['unruled_events_count'] == 0

    usdc_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,))
    usdc_summary = query_pnl_report_summary(database, usdc_filter)
    assert usdc_summary['unruled_events_count'] == 1
    assert query_realized_pnl(database, usdc_filter, group_by=None)['num_unruled_events'] == 1


def test_summary_swap_groups_ignore_ignored_zero_amount_and_receive_swap_rules(
        database: DBHandler,
) -> None:
    """An ignored OUT, a zero OUT, or an IN with a SWAP rule cannot start a pair."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    _add_expense_fee_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.AIRDROP,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    ignored_swap_tx = make_evm_tx_hash()
    zero_swap_tx = make_evm_tx_hash()
    receive_swap_tx = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        events=[
            make_evm_event(
                Timestamp(TS_2025_JAN - 600),
                HistoryEventType.RECEIVE,
                amount='20',
                asset=A_USDC,
            ),
            # 1) Companions of an ignored TRADE/SPEND leg (inserted with ignored=1 below)
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=ignored_swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='2',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USDC,
                tx_ref=ignored_swap_tx,
                sequence_index=2,
            ),
            # 2) Zero-amount TRADE/SPEND + active TRADE/RECEIVE
            *make_swap_events(
                Timestamp(TS_2025_JAN + 60),
                spend=(A_DAI, '0'),
                receive=(A_BTC, '1'),
                tx_ref=zero_swap_tx,
            ),
            # 3) RECEIVE/AIRDROP with a SWAP rule sharing tx_ref with unruled TRADE/RECEIVE
            #    and expense-only TRADE/FEE (basis == proceeds)
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.RECEIVE,
                amount='1',
                event_subtype=HistoryEventSubType.AIRDROP,
                asset=A_ETH,
                tx_ref=receive_swap_tx,
                sequence_index=0,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_BTC,
                tx_ref=receive_swap_tx,
                sequence_index=1,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 120),
                HistoryEventType.TRADE,
                amount='2',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USDC,
                tx_ref=receive_swap_tx,
                sequence_index=2,
            ),
        ],
        price_map=lambda _asset, _to, _ts: Price(FVal('1')),
    )

    # Insert the ignored TRADE/SPEND leg (no event_cost_basis row, history_events.ignored = 1)
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        ignored_spend_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRADE,
                amount='5',
                event_subtype=HistoryEventSubType.SPEND,
                asset=A_DAI,
                tx_ref=ignored_swap_tx,
                sequence_index=0,
            ),
        )
        assert ignored_spend_id is not None
        write_cursor.execute(
            'UPDATE history_events SET ignored = 1 WHERE identifier = ?',
            (ignored_spend_id,),
        )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
        # The synthetic ignored row cannot affect the saved results. Ignore the stale marker
        # set by inserting it so this test isolates pair detection, not stale attribution.
        unprocessed_from_ts=None,
    )
    # All 3 companion TRADE/RECEIVE events remain unruled and neither expense-only fee is
    # misclassified as a swap-fee override
    assert summary['unruled_events_count'] == 3
    assert summary['export_counts']['lot_disposals'] == 0


def test_summary_non_fifo_method_and_custom_profit_currency(database: DBHandler) -> None:
    """Non-FIFO cost basis method (`ACB`) and custom `main_currency` (`USD`) propagate into
    summary metadata, settings, and totals."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        main_currency=A_USD,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 1200), HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='1'),
        ],
        price_map={
            (A_ETH, Timestamp(TS_2025_JAN - 1200)): FVal('100'),
            (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('250'),
            (A_ETH, TS_2025_JAN): FVal('300'),
        },
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['method'] == 'acb'
    assert summary['profit_currency'] == 'USD'
    assert summary['settings']['cost_basis_method'] == 'acb'
    assert summary['settings']['main_currency'] == 'USD'
    assert summary['totals']['basis_removed'] == '175'
    assert summary['totals']['taxable_pnl'] == '125'
    assert summary['totals']['total_pnl'] == '125'


def test_summary_mixed_long_term_and_short_term_single_disposal(database: DBHandler) -> None:
    """A single priced disposal splitting across a long-term (tax-free) lot and a short-term
    (taxable) lot reports exact lot counts, split PnL, and reconciled breakdowns."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    run_cost_basis(
        database=database,
        taxfree_after_period=YEAR_IN_SECONDS,
        events=[
            make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='2'),
        ],
        price_map={
            (A_ETH, TS_2023_JUN): FVal('1000'),
            (A_ETH, Timestamp(TS_2025_JAN - 600)): FVal('1500'),
            (A_ETH, TS_2025_JAN): FVal('2000'),
        },
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['proceeds'] == '4000'
    assert summary['totals']['basis_removed'] == '2500'
    assert summary['totals']['taxfree_pnl'] == '1000'
    assert summary['totals']['taxable_pnl'] == '500'
    assert summary['totals']['total_pnl'] == '1500'
    assert summary['totals']['num_events'] == 1
    assert summary['totals']['lots_consumed_count'] == 2
    assert summary['totals']['taxfree_lots_count'] == 1
    assert summary['export_counts']['lot_disposals'] == 2
    _assert_breakdowns_reconcile(summary)


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_open_data_issues_follows_transferred_lot_lineage(database: DBHandler) -> None:
    """Open issues on an acquiring bucket or sibling leg surface when its lot is transferred
    across owned addresses (single- or multi-hop), created by an unpriced swap, or created by a
    basis transfer with missing lots, while unrelated buckets stay excluded."""
    addr3 = make_evm_address()
    swap_addr = make_evm_address()
    wrap_addr = make_evm_address()
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=addr3),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=swap_addr),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=wrap_addr),
            ],
        )

    ts_swap_2023 = Timestamp(TS_2023_JUN + 300)
    ts_wrap_2023 = Timestamp(TS_2023_JUN + 600)
    ts_swap_spend_2025 = TS_2025_FEB
    ts_wrap_spend_2025 = Timestamp(TS_2025_FEB + 86400)
    wrap_tx_ref = make_evm_tx_hash()

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if (
            (from_asset == A_ETH and timestamp == TS_2023_JUN) or
            timestamp == ts_swap_2023
        ):
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if from_asset == A_DAI:
            return Price(FVal('1'))
        return Price(FVal('2000'))

    run_cost_basis(
        database=database,
        events=[
            # 2023: TEST_ADDR1 receives 2 ETH with no price -> missing_price issue + zero-basis lot
            make_evm_event(
                timestamp=TS_2023_JUN,
                event_type=HistoryEventType.RECEIVE,
                amount='2',
                location_label=TEST_ADDR1,
            ),
            # 2023: internal transfer 1 ETH TEST_ADDR1 -> TEST_ADDR2
            make_evm_event(
                timestamp=Timestamp(TS_2023_JUN + 60),
                event_type=HistoryEventType.TRANSFER,
                amount='1',
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ),
            # 2023: multi-hop internal transfer 1 ETH TEST_ADDR1 -> TEST_ADDR2 -> addr3
            make_evm_event(
                timestamp=Timestamp(TS_2023_JUN + 120),
                event_type=HistoryEventType.TRANSFER,
                amount='1',
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ),
            make_evm_event(
                timestamp=Timestamp(TS_2023_JUN + 180),
                event_type=HistoryEventType.TRANSFER,
                amount='1',
                location_label=TEST_ADDR2,
                address=addr3,
            ),
            # 2023: swap_addr receives 1 ETH with price, then swaps 1 ETH -> 1000 DAI with no price
            # on either side (missing_price is recorded on the ETH spend leg, DAI lot gets 0 basis)
            make_evm_event(
                timestamp=Timestamp(TS_2023_JUN - 600),
                event_type=HistoryEventType.RECEIVE,
                amount='1',
                location_label=swap_addr,
            ),
            *make_swap_events(
                timestamp=ts_swap_2023,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '1000'),
                location_label=swap_addr,
            ),
            # 2023: wrap_addr performs a basis transfer of 1 ETH -> 1 USDC with no ETH lots
            # (missing_cost_basis is recorded on the ETH deposit leg, USDC lot gets 0 basis)
            make_evm_event(
                timestamp=ts_wrap_2023,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                amount='1',
                asset=A_ETH,
                location_label=wrap_addr,
                tx_ref=wrap_tx_ref,
                sequence_index=0,
            ),
            make_evm_event(
                timestamp=ts_wrap_2023,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                amount='1',
                asset=A_USDC,
                location_label=wrap_addr,
                tx_ref=wrap_tx_ref,
                sequence_index=1,
            ),
            # 2024: TEST_ADDR2 spends 1 ETH (single-hop lineage from TEST_ADDR1)
            make_evm_event(
                timestamp=TS_2024_JUN,
                event_type=HistoryEventType.SPEND,
                amount='1',
                location_label=TEST_ADDR2,
            ),
            # 2025: addr3 spends 1 ETH (multi-hop lineage from TEST_ADDR1)
            make_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                amount='1',
                location_label=addr3,
            ),
            # 2025: swap_addr spends 1000 DAI at price 1 (sibling-leg lineage to ETH spend leg)
            make_evm_event(
                timestamp=ts_swap_spend_2025,
                event_type=HistoryEventType.SPEND,
                amount='1000',
                asset=A_DAI,
                location_label=swap_addr,
            ),
            # 2025: wrap_addr spends 1 USDC at price 2000 (sibling-leg lineage to ETH deposit leg)
            make_evm_event(
                timestamp=ts_wrap_spend_2025,
                event_type=HistoryEventType.SPEND,
                amount='1',
                asset=A_USDC,
                location_label=wrap_addr,
            ),
        ],
        price_map=query_historical_price,
    )

    # Unrelated issue on a different asset/chain must stay excluded
    _insert_issues(
        database=database,
        specs=[{
            'kind': IssueKind.NEGATIVE_BALANCE,
            'location': LOCATION_OPTIMISM,
            'location_label': TEST_ADDR1,
            'asset': A_BTC.identifier,
            'ts_start': TS_2023_JUN,
        }],
    )

    # 2024 report: single-hop disposal on TEST_ADDR2 surfaces TEST_ADDR1's missing_price issue
    filter_2024 = HistoryEventFilterQuery.make(
        from_ts=Timestamp(TS_2024_JUN - 3600),
        to_ts=Timestamp(TS_2024_JUN + 3600),
    )
    summary_2024 = query_pnl_report_summary(database=database, filter_query=filter_2024)
    assert_preloaded_parity(database, filter_2024, summary_2024)
    assert summary_2024['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # Parity with query_realized_pnl on the same ETH/Ethereum scope (counts both ETH missing_price
    # issues and the ETH missing_cost_basis issue across all owned Ethereum addresses)
    eth_2024 = HistoryEventFilterQuery.make(
        from_ts=Timestamp(TS_2024_JUN - 3600),
        to_ts=Timestamp(TS_2024_JUN + 3600),
        assets=(A_ETH,),
        location=LOCATION_ETHEREUM,
    )
    realized_2024 = query_realized_pnl(
        database=database,
        filter_query=eth_2024,
        group_by=RealizedPnlGroupBy.ASSET,
    )
    assert realized_2024['report_readiness']['ready'] is False
    assert realized_2024['report_readiness']['open_issues_count'] >= 1
    assert (
        query_pnl_report_summary(
            database=database,
            filter_query=eth_2024,
        )['health']['open_data_issues'] ==
        {'total': 1, 'by_kind': {IssueKind.MISSING_PRICE.value: 1}}
    )

    # Bucket-level (event_identifier=None) issue on the acquiring bucket also surfaces via lineage
    _insert_issues(
        database=database,
        specs=[{
            'kind': IssueKind.NEGATIVE_BALANCE,
            'location': LOCATION_ETHEREUM,
            'location_label': TEST_ADDR1,
            'asset': A_ETH.identifier,
            'ts_start': TS_2023_JUN,
        }],
    )

    # 2025 report (Jan): multi-hop disposal on addr3 surfaces both TEST_ADDR1 issues
    filter_2025 = HistoryEventFilterQuery.make(
        from_ts=Timestamp(TS_2025_JAN - 3600),
        to_ts=Timestamp(TS_2025_JAN + 3600),
    )
    summary_2025 = query_pnl_report_summary(database=database, filter_query=filter_2025)
    assert_preloaded_parity(database, filter_2025, summary_2025)
    assert summary_2025['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.MISSING_PRICE.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
        },
    }

    # 2025 report (Feb): spending DAI from an unpriced swap surfaces the ETH spend leg's
    # missing_price issue via the recorded acquisition dependency
    filter_swap = HistoryEventFilterQuery.make(
        from_ts=Timestamp(ts_swap_spend_2025 - 3600),
        to_ts=Timestamp(ts_swap_spend_2025 + 3600),
    )
    summary_swap = query_pnl_report_summary(database=database, filter_query=filter_swap)
    assert_preloaded_parity(database, filter_swap, summary_swap)
    assert summary_swap['totals']['total_pnl'] == '1000'
    assert summary_swap['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # 2025 report (Feb + 1d): spending wrapped asset from a basis transfer with missing ETH lots
    # surfaces the ETH deposit leg's missing_cost_basis issue via the recorded dependency
    filter_wrap = HistoryEventFilterQuery.make(
        from_ts=Timestamp(ts_wrap_spend_2025 - 3600),
        to_ts=Timestamp(ts_wrap_spend_2025 + 3600),
    )
    summary_wrap = query_pnl_report_summary(database=database, filter_query=filter_wrap)
    assert_preloaded_parity(database, filter_wrap, summary_wrap)
    assert summary_wrap['totals']['total_pnl'] == '2000'
    assert summary_wrap['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }


def test_summary_default_spend_rule_stays_disposal_while_fee_subtypes_classify_as_fee(
        database: DBHandler,
) -> None:
    """Default-style `spend/none` rules with `count_entire_amount_spend=True` and
    `count_cost_basis_pnl=True` keep plain spends in `disposal` (`disposals_taxable_pnl`), while
    `HistoryEventSubType.FEE` spends and asset-movement fees classify as `fee`."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='3'),
            _kraken_movement(
                ts=Timestamp(TS_2025_JAN - 600),
                subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount='1',
                group_id='kraken-dep-1',
            ),
            # Plain spend with default-style rule: basis=100, proceeds=200, realized_pnl=-100
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='1'),
            # Explicit SPEND/FEE: basis=100, proceeds=200, realized_pnl=-100
            make_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 60),
                event_type=HistoryEventType.SPEND,
                amount='1',
                event_subtype=HistoryEventSubType.FEE,
            ),
            # AssetMovement withdrawal fee: basis=100, proceeds=200, realized_pnl=-100
            _kraken_movement(
                ts=Timestamp(TS_2025_JAN + 120),
                subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount='1',
                group_id='kraken-wd-fee-1',
            ),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2025_JAN else FVal('200')),
    )

    summary = query_pnl_report_summary(
        database=database,
        filter_query=HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert summary['totals']['disposals_taxable_pnl'] == '-100'
    assert summary['totals']['fees_taxable_pnl'] == '-200'
    assert summary['totals']['taxable_pnl'] == '-300'
    assert summary['insights']['net_fee_pnl'] == '-200'
    by_category = {row['key']: row for row in summary['breakdowns']['by_category']}
    assert set(by_category.keys()) == {'disposal', 'fee'}
    assert by_category['disposal']['num_events'] == 1
    assert by_category['disposal']['proceeds'] == '0'
    assert by_category['disposal']['realized_pnl'] == '-100'
    assert by_category['fee']['num_events'] == 2
    assert by_category['fee']['proceeds'] == '0'
    assert by_category['fee']['realized_pnl'] == '-200'
    assert summary['totals']['proceeds'] == '0'
    _assert_breakdowns_reconcile(summary)


def test_event_cost_basis_holding_period_snapshot(database: DBHandler) -> None:
    """A concurrent switch to the tax exemption cannot give a tax-free lot a holding term."""
    add_accounting_rule(database, HistoryEventType.SPEND)
    prices = {(A_ETH, TS_2024_JUN): '100', (A_ETH, TS_2025_JAN): '200'}
    _, sale = run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2024_JUN, HistoryEventType.RECEIVE),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
        ],
        price_map=prices, taxfree_after_period=-1, holding_period_enabled=True,
    )
    get_unprocessed = pnl_module.get_unprocessed_from_ts

    def switch_to_exemption(cursor: DBCursor, database: DBHandler) -> TimestampMS | None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(
                run_cost_basis, database, price_map=prices,
                taxfree_after_period=86400, holding_period_enabled=False,
            ).result(timeout=10)
        return get_unprocessed(cursor=cursor, database=database)

    with patch.object(pnl_module, 'get_unprocessed_from_ts', side_effect=switch_to_exemption):
        entry, = pnl_module.query_events_cost_basis(database, [sale])['entries'][str(sale)]
    lot, = entry['lots']
    assert lot['taxable'] is True
    assert lot['holding_period'] == 'short_term'
    updated, = pnl_module.query_events_cost_basis(database, [sale])['entries'][str(sale)]
    taxfree, = updated['lots']
    assert taxfree['taxable'] is False
    assert 'holding_period' not in taxfree


@pytest.mark.parametrize('query', ['summary', 'realized', 'cost_basis'])
def test_pnl_snapshot_isolates_concurrent_reset(
        database: DBHandler,
        query: Literal['summary', 'realized', 'cost_basis'],
) -> None:
    """A reset between the stale check and the row reads must not show empty, current data."""
    from rotkehlchen.accounting.cost_basis import pnl, report

    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    purchase, sale = run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, amount='1'),
        ],
        price_map=lambda _asset, _to, ts: Price(FVal('100') if ts < TS_2025_JAN else FVal('200')),
    )

    module = report if query == 'summary' else pnl
    original_get_unprocessed = module.get_unprocessed_from_ts
    reset_done = False
    worker_errors: list[BaseException] = []

    def get_unprocessed_then_concurrent_reset(cursor: Any, database: DBHandler) -> Any:
        nonlocal reset_done
        result = original_get_unprocessed(cursor=cursor, database=database)
        if not reset_done:
            reset_done = True

            def _reset_in_other_thread() -> None:
                try:
                    with database.user_write() as write_cursor:
                        database.wipe_cost_basis(write_cursor)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = threading.Thread(target=_reset_in_other_thread)
            worker.start()
            worker.join(timeout=10)
            assert not worker.is_alive()
        return result

    filters = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    with patch.object(
        module, 'get_unprocessed_from_ts', side_effect=get_unprocessed_then_concurrent_reset,
    ):
        if query == 'summary':
            summary = query_pnl_report_summary(database, filters)
            assert summary['health']['stale'] is False
            assert summary['totals']['taxable_pnl'] == '100'
            assert summary['totals']['num_events'] == 1
        elif query == 'realized':
            realized = query_realized_pnl(database, filters, group_by=None)
            assert realized['stale'] is False
            assert realized['total_realized_pnl'] == '100'
            assert realized['breakdown'][0]['num_events'] == 1
        else:
            basis = pnl.query_events_cost_basis(database, [sale])
            assert basis['stale'] == []
            disposal, = basis['entries'][str(sale)]
            assert disposal['realized_pnl'] == '100'
            assert disposal['lots'][0]['acquisition']['identifier'] == purchase

    assert worker_errors == []
    assert reset_done is True
    assert pnl.query_events_cost_basis(database, [sale])['stale'] == [sale]


def test_summary_open_data_issues_follows_fiat_swap_leg_and_matched_movement_links(
        database: DBHandler,
) -> None:
    """Lot lineage includes sibling history events without `event_cost_basis` rows (e.g. a fiat
    spend leg in an unpriced USD->DAI swap) and matched `ASSET_MOVEMENT_MATCH` OUT legs (e.g. an
    exchange withdrawal with missing source lots linked to a wallet receipt)."""
    wallet_addr = make_evm_address()
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=wallet_addr),
            ],
        )

    ts_fiat_swap = Timestamp(TS_2025_JAN - 1200)
    ts_move_out = Timestamp(TS_2025_JAN - 900)
    ts_move_in = Timestamp(TS_2025_JAN - 840)
    ts_dai_spend = TS_2025_JAN
    ts_eth_spend = TS_2025_FEB

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if timestamp == ts_fiat_swap:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if from_asset == A_DAI:
            return Price(FVal('1'))
        return Price(FVal('500'))

    kraken_wd = _kraken_movement(
        ts=ts_move_out,
        subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount='1',
        group_id='kraken-wd-missing-1',
    )
    wallet_recv = make_evm_event(
        timestamp=ts_move_in,
        event_type=HistoryEventType.RECEIVE,
        amount='1',
        asset=A_ETH,
        location_label=wallet_addr,
    )
    events = [
        # Unpriced USD -> DAI swap: USD spend produces no event_cost_basis row, missing_price is
        # recorded on the USD event_id, and DAI gets a zero-basis lot
        *make_swap_events(
            timestamp=ts_fiat_swap,
            spend=(A_USD, '100'),
            receive=(A_DAI, '100'),
            location_label=TEST_ADDR1,
        ),
        # Kraken withdrawal with missing ETH lots -> matched to wallet_recv
        kraken_wd,
        wallet_recv,
        # Later DAI disposal (100 EUR taxable PnL)
        make_evm_event(
            timestamp=ts_dai_spend,
            event_type=HistoryEventType.SPEND,
            amount='100',
            asset=A_DAI,
            location_label=TEST_ADDR1,
        ),
        # Later wallet ETH disposal (500 EUR taxable PnL)
        make_evm_event(
            timestamp=ts_eth_spend,
            event_type=HistoryEventType.SPEND,
            amount='1',
            asset=A_ETH,
            location_label=wallet_addr,
        ),
    ]
    db_events = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        db_events.add_history_events(write_cursor=write_cursor, history=events)
        kraken_wd_id = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier = ?',
            (kraken_wd.group_identifier,),
        ).fetchone()[0]
        wallet_recv_id = write_cursor.execute(
            'SELECT identifier FROM history_events WHERE group_identifier = ?',
            (wallet_recv.group_identifier,),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (
                kraken_wd_id,
                wallet_recv_id,
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
            ),
        )

    run_cost_basis(
        database=database,
        events=(),
        price_map=query_historical_price,
    )

    # DAI disposal surfaces missing_price from the fiat USD spend leg
    dai_filter = HistoryEventFilterQuery.make(
        from_ts=Timestamp(ts_dai_spend - 60),
        to_ts=Timestamp(ts_dai_spend + 60),
    )
    dai_summary = query_pnl_report_summary(database=database, filter_query=dai_filter)
    assert_preloaded_parity(database, dai_filter, dai_summary)
    assert dai_summary['totals']['taxable_pnl'] == '100'
    assert dai_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # Wallet ETH disposal surfaces missing_cost_basis from the matched Kraken withdrawal leg
    eth_filter = HistoryEventFilterQuery.make(
        from_ts=Timestamp(ts_eth_spend - 60),
        to_ts=Timestamp(ts_eth_spend + 60),
    )
    eth_summary = query_pnl_report_summary(database=database, filter_query=eth_filter)
    assert_preloaded_parity(database, eth_filter, eth_summary)
    assert eth_summary['totals']['taxable_pnl'] == '500'
    assert eth_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }


def test_summary_excludes_bypassed_swap_receive_rule_from_applied_rules(
        database: DBHandler,
) -> None:
    """Filtering to the received asset of a swap excludes a taxable `trade/receive` rule that
    the cost-basis pass bypassed by pricing the receive from the swap."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    trade_receive_rule_id = add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.RECEIVE,
        taxable=True,
        count_cost_basis_pnl=False,
    )

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            *make_swap_events(
                timestamp=TS_2025_JAN,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '1000'),
            ),
        ],
        price_map=lambda asset, _to, _ts: Price(FVal('1') if asset == A_DAI else FVal('1000')),
    )

    dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_DAI,))
    summary = query_pnl_report_summary(database=database, filter_query=dai_filter)
    assert_preloaded_parity(database, dai_filter, summary)
    assert [rule['identifier'] for rule in summary['applied_rules']] == []
    assert trade_receive_rule_id not in {rule['identifier'] for rule in summary['applied_rules']}
    assert summary['unruled_events_count'] == 0


def test_summary_attributes_fee_rule_only_to_standalone_fee(database: DBHandler) -> None:
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    fee_rule_id = add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
    )
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        events=[
            make_evm_event(
                Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='10', asset=A_DAI,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='20', asset=A_USDC,
            ),
            *make_swap_events(
                TS_2025_JAN, spend=(A_DAI, '10'), receive=(A_BTC, '1'), fee=(A_USDC, '5'),
            ),
            make_evm_event(
                TS_2025_FEB,
                HistoryEventType.TRADE,
                amount='2',
                event_subtype=HistoryEventSubType.FEE,
                asset=A_USDC,
            ),
        ],
        price_map=lambda *_: Price(FVal('1')),
    )

    swap_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN, to_ts=TS_2025_JAN, assets=(A_USDC,),
    )
    swap = query_pnl_report_summary(database, swap_filter)
    assert_preloaded_parity(database, swap_filter, swap)
    assert swap['totals']['num_events'] == 1
    assert swap['export_counts']['lot_disposals'] == 1
    assert swap['applied_rules'] == []

    full = query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,)),
    )
    assert full['totals']['num_events'] == 2
    assert len(full['applied_rules']) == 1
    assert full['applied_rules'][0]['identifier'] == fee_rule_id
    assert full['applied_rules'][0]['matched_events'] == 1
    assert full['applied_rules'][0]['pnl_impact'] == '-2'


def test_summary_unpaired_receive_sharing_swap_group_remains_unruled(
        database: DBHandler,
) -> None:
    """An unruled receive at sequence 0 in the same group as a swap at sequences 1 and 2 is not
    paired by the swap and must still be counted in `unruled_events_count`."""
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    swap_tx_ref = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='1'),
            # Sequence 0: independent unruled USDC receive in the same tx/group
            make_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.RECEIVE,
                amount='10',
                asset=A_USDC,
                tx_ref=swap_tx_ref,
                sequence_index=0,
            ),
            # Sequences 1 & 2: valid swap ETH -> DAI
            make_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                amount='1',
                asset=A_ETH,
                tx_ref=swap_tx_ref,
                sequence_index=1,
            ),
            make_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.RECEIVE,
                amount='1000',
                asset=A_DAI,
                tx_ref=swap_tx_ref,
                sequence_index=2,
            ),
        ],
        price_map=lambda asset, _to, _ts: Price(
            FVal('1') if asset in (A_DAI, A_USDC) else FVal('1000'),
        ),
    )

    usdc_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,))
    usdc_summary = query_pnl_report_summary(database=database, filter_query=usdc_filter)
    assert_preloaded_parity(database, usdc_filter, usdc_summary)
    assert usdc_summary['unruled_events_count'] == 1
    assert query_realized_pnl(database, usdc_filter, group_by=None)['num_unruled_events'] == 1

    dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_DAI,))
    dai_summary = query_pnl_report_summary(database=database, filter_query=dai_filter)
    assert_preloaded_parity(database, dai_filter, dai_summary)
    assert dai_summary['unruled_events_count'] == 0
    assert query_realized_pnl(database, dai_filter, group_by=None)['num_unruled_events'] == 0

    with database.user_write() as write_cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE),
        )
    stale_summary = query_pnl_report_summary(database, usdc_filter)
    assert stale_summary['health']['unprocessed_from_ts'] == TS_2025_JAN * 1000
    assert stale_summary['unruled_events_count'] == 0
    stale = query_realized_pnl(database, usdc_filter, group_by=None)
    assert stale['num_unruled_events'] == stale['report_readiness']['num_unruled_events'] == 0
    # The earlier ETH receipt is still processed and has no rule.
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(), group_by=None,
    )['num_unruled_events'] == 1


@pytest.mark.parametrize(('method', 'funding'), [
    (CostBasisMethod.FIFO, 'uncovered'),
    (CostBasisMethod.FIFO, 'funded'),
    (CostBasisMethod.ACB, 'uncovered'),
    (CostBasisMethod.ACB, 'funded'),
    (CostBasisMethod.ACB, 'averaged'),
])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_matched_movement_issues_follow_the_uncovered_receipt(
        database: DBHandler,
        method: CostBasisMethod,
        funding: Literal['uncovered', 'funded', 'averaged'],
) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    wallet_receipt_is_funded = funding != 'uncovered'
    withdrawal = _kraken_movement(
        Timestamp(TS_2025_JAN - 600), HistoryEventSubType.SPEND, A_ETH, '1', 'kraken-out',
    )
    deposit = _kraken_movement(
        Timestamp(TS_2025_JAN - (240 if wallet_receipt_is_funded else 300)),
        HistoryEventSubType.RECEIVE, A_ETH, '1', 'kraken-in',
    )
    wallet_receipt = make_evm_event(
        Timestamp(TS_2025_JAN - (300 if wallet_receipt_is_funded else 240)),
        HistoryEventType.RECEIVE, location_label=TEST_ADDR1,
    )
    wallet_spend = make_evm_event(
        Timestamp(TS_2025_JAN - 500), HistoryEventType.SPEND, location_label=TEST_ADDR2,
    )
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        database.add_blockchain_accounts(cursor, account_data=[
            BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=address)
            for address in (TEST_ADDR1, TEST_ADDR2)
        ])
        withdrawal_id, deposit_id, receipt_id, source_id = [
            events_db.add_history_event(write_cursor=cursor, event=event)
            for event in (withdrawal, deposit, wallet_receipt, wallet_spend)
        ]
        assert None not in (withdrawal_id, deposit_id, receipt_id, source_id)
        link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
        cursor.executemany(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (
                (withdrawal_id, deposit_id, link_type),
                (deposit_id, withdrawal_id, link_type),
                (withdrawal_id, receipt_id, link_type),
                (deposit_id, source_id, link_type),
            ),
        )

    acquisition_ts, unpriced_ts = Timestamp(TS_2025_JAN - 800), Timestamp(TS_2025_JAN - 700)
    events: list[HistoryBaseEntry] = [
        _kraken_event(
            acquisition_ts, HistoryEventType.RECEIVE,
            HistoryEventSubType.NONE, A_ETH, '1', 'funded',
        ),
        make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, location_label=TEST_ADDR1),
    ]
    if funding == 'averaged':
        _add_swap_rule(database)
        events.extend((
            make_evm_event(acquisition_ts, HistoryEventType.RECEIVE, location_label=TEST_ADDR2),
            *make_swap_events(
                unpriced_ts, spend=(A_USD, '1'), receive=(A_ETH, '1'), location_label=TEST_ADDR2,
            ),
        ))

    run_cost_basis(
        database=database,
        method=method,
        events=events,
        price_map={(A_ETH, acquisition_ts): 500, (A_ETH, TS_2025_JAN): 500},
    )
    if funding != 'averaged':
        with database.conn.read_ctx() as cursor:
            assert cursor.execute('SELECT kind, event_identifier FROM data_issues').fetchall() == [
                (IssueKind.MISSING_COST_BASIS.value, source_id),
            ]
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    expected_basis, expected_pnl, expected_issue = {
        'uncovered': ('0', '500', IssueKind.MISSING_COST_BASIS),
        'funded': ('500', '0', None),
        'averaged': ('375', '125', IssueKind.MISSING_PRICE),
    }[funding]
    assert summary['totals']['basis_removed'] == expected_basis
    assert summary['totals']['taxable_pnl'] == expected_pnl
    assert summary['health']['open_data_issues'] == (
        {'total': 0, 'by_kind': {}} if expected_issue is None else
        {'total': 1, 'by_kind': {expected_issue.value: 1}}
    )


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize('exit_amount', ['30', '33'])
def test_price_impact_separates_validator_principal_from_realized_pnl(
        database: DBHandler,
        method: CostBasisMethod,
        exit_amount: str,
) -> None:
    """The first priced 2 ETH cover the loss under FIFO. The remaining 30 ETH are moved
    principal. Neither slice sets the price of an exit reward, which shares the event ID."""
    add_nontaxable_receive_rule(database)
    add_eth2_validators(database)
    add_accounting_rule(database, _T.SPEND)
    _, unpriced, _, withdrawal, sold = run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2023_JUN, _T.RECEIVE, amount='2'),
            make_evm_event(Timestamp(TS_2023_JUN + 60), _T.RECEIVE, amount='30'),
            _eth_deposit(TS_2024_JUN, '32'),
            _eth_withdrawal(TS_2025_JAN, exit_amount, is_exit=True),
            make_evm_event(TS_2025_FEB, _T.SPEND, amount='5'),
        ],
        price_map={
            (A_ETH, TS_2023_JUN): 1000,
            (A_ETH, TS_2024_JUN): 1200,
            (A_ETH, TS_2025_FEB): 1500,
        },
        method=method,
        eth_staking_taxable_after_withdrawal_enabled=True,
    )
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
        price_dependencies=dependencies,
    )) == 2
    expected = (
        [withdrawal, sold] if exit_amount == '30' and method == CostBasisMethod.ACB else [sold]
    )
    assert dependencies.impact(unpriced) == {
        'direct': False,
        'affected_event_ids': expected,
        'affected_events_count': len(expected),
    }
    # The reward's own price affects the later sale under ACB. A slashing price never does.
    expected = (
        [withdrawal, sold]
        if exit_amount == '33' and method == CostBasisMethod.ACB else [withdrawal]
    )
    assert dependencies.impact(withdrawal) == {
        'direct': True,
        'affected_event_ids': expected,
        'affected_events_count': len(expected),
    }


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
def test_price_impact_stops_at_independently_priced_swap(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """The earlier swap sets ETH basis. An expense-only fee ignores that basis and the second
    swap prices its DAI independently. Only the ETH disposal is affected in this period."""
    _add_swap_rule(database)
    _add_expense_fee_rule(database, _T.SPEND)
    add_accounting_rule(database, _T.SPEND)
    missing, _, _, sale, _, _ = run_cost_basis(
        database=database,
        method=method,
        events=[
            *make_swap_events(TS_2023_JUN, spend=(A_USD, '2000'), receive=(A_ETH, '2')),
            make_evm_event(TS_2024_JUN, _T.SPEND, event_subtype=_S.FEE),
            *make_swap_events(TS_2025_JAN, spend=(A_ETH, '1'), receive=(A_DAI, '1000')),
            make_evm_event(TS_2025_FEB, _T.SPEND, amount='1000', asset=A_DAI),
        ],
        price_map={
            (A_ETH, TS_2024_JUN): 1500,
            (A_ETH, TS_2025_JAN): 1000,
            (A_DAI, TS_2025_FEB): 1,
        },
    )
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=TS_2024_JUN),
        price_dependencies=dependencies,
    )) == 1
    assert dependencies.impact(missing) == {
        'direct': False,
        'affected_event_ids': [sale],
        'affected_events_count': 1,
    }


@pytest.mark.parametrize('wallet_based', [False, True])
def test_acb_price_impact_across_wallets(database: DBHandler, wallet_based: bool) -> None:
    """An unpriced second wallet affects the first wallet's average only in global mode."""
    add_accounting_rule(database, _T.SPEND)
    _, missing, sale = run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        wallet_based_cost_tracking=wallet_based,
        events=[
            make_evm_event(TS_2023_JUN, _T.RECEIVE),
            make_evm_event(TS_2024_JUN, _T.RECEIVE, location_label=TEST_ADDR2),
            make_evm_event(TS_2025_JAN, _T.SPEND),
        ],
        price_map={(A_ETH, TS_2023_JUN): 100, (A_ETH, TS_2025_JAN): 200},
    )
    dependencies = PnlPriceDependencies()
    issue_ids = query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
        price_dependencies=dependencies,
    )
    accounts = query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )['breakdowns']['by_account']
    assert len(accounts) == 1
    assert accounts[0]['location_label'] == TEST_ADDR1
    assert 'event_ids' not in accounts[0]
    assert accounts[0]['assets'][0]['amount_disposed'] == '1'
    assert len(issue_ids) == (0 if wallet_based else 1)
    assert dependencies.impact(missing) == (None if wallet_based else {
        'direct': False,
        'affected_events_count': 1,
        'affected_event_ids': [sale],
    })


def _canada_loss_chain(
        database: DBHandler,
        length: int,
        final_amount: str = '1',
) -> tuple[list[int], int]:
    """Each unpriced sell-out can change the next purchase's basis through a deferred loss."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, _T.SPEND)
    trades = [Timestamp(TS_2024_JUN + i) for i in range(length * 2 + 1)]
    *ids, final = run_cost_basis(
        database=database,
        method=CostBasisMethod.CANADA,
        events=[
            *(make_evm_event(t, _T.SPEND if i % 2 else _T.RECEIVE) for i, t in enumerate(trades)),
            make_evm_event(TS_2025_JAN, _T.SPEND, final_amount),
        ],
        price_map={(A_ETH, t): 10 for t in (*trades[::2], TS_2025_JAN)},
    )
    return ids[1::2], final


def test_canada_loss_chain_batches_prior_sales(database: DBHandler) -> None:
    """Tracing the final sale should read earlier sales in batches, not per repurchase."""
    missing, final = _canada_loss_chain(database, 64)
    dependencies = PnlPriceDependencies()
    with (
        database.conn.read_snapshot_ctx() as cursor,
        patch.object(cursor, 'execute', wraps=cursor.execute) as execute,
    ):
        issue_ids = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN), cursor,
            price_dependencies=dependencies,
        )
    assert len(issue_ids) == len(missing)
    for event_id in missing:
        assert dependencies.impact(event_id) == {
            'direct': False, 'affected_events_count': 1, 'affected_event_ids': [final],
        }
    assert sum('FROM event_cost_basis' in call.args[0] for call in execute.call_args_list) <= 8


def _canada_fee_chain(
        database: DBHandler,
        length: int,
        final_amount: str = '1',
) -> tuple[list[int], list[int], int]:
    """Each priced sale has one USD fee with no CAD quote, followed by a buyback."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, _T.SPEND)
    add_accounting_rule(
        database, _T.TRADE, _S.SPEND, accounting_treatment=TxAccountingTreatment.SWAP,
    )
    cad = Asset('CAD').resolve_to_fiat_asset()
    events = [make_evm_event(TS_2024_JUN, _T.RECEIVE)]
    prices = {(A_ETH, TS_2024_JUN): 10, (A_ETH, TS_2025_JAN): 15}
    for i in range(length):
        events.extend(make_swap_events(
            Timestamp(TS_2024_JUN + 2 * i + 1), spend=(A_ETH, '1'), receive=(cad, '6'),
            fee=(A_USD, '1'),
        ))
        events.append(make_evm_event(buy := Timestamp(TS_2024_JUN + 2 * i + 2), _T.RECEIVE))
        prices[A_ETH, buy] = 10
    events.append(make_evm_event(TS_2025_JAN, _T.SPEND, final_amount))
    _, *ids, final = run_cost_basis(
        database, events, prices, method=CostBasisMethod.CANADA, main_currency=cad,
        include_fees_in_cost_basis=True,
    )
    return ids[2::4], ids[::4], final


@pytest.mark.parametrize('with_fee', [True, False])
@pytest.mark.parametrize(('filtered', 'split'), [(True, False), (False, False), (True, True)])
def test_canada_loss_chain_ranking_shares_downstream_spends(
        database: DBHandler,
        filtered: bool,
        split: bool,
        with_fee: bool,
) -> None:
    """Ranking before pagination should visit each link a bounded number of times."""
    class CountingEdges(defaultdict[int, set[int]]):
        lookups = 0

        def get(self, key: int, default: Any = None, /) -> Any:
            self.lookups += 1
            return super().get(key, default)

    amount = '0.5' if split else '1'
    if with_fee:
        missing, disposals, final = _canada_fee_chain(database, 128, amount)
    else:
        missing, final = _canada_loss_chain(database, 128, amount)
        disposals = missing
    sales = [final]
    if split:
        sales.extend(run_cost_basis(database, [
            make_evm_event(TS_2025_FEB, _T.SPEND, '0.5'),
        ], price_map={(A_ETH, TS_2025_FEB): 10}))
    edges = CountingEdges(set)
    dependencies = PnlPriceDependencies(lot_consumers=edges)
    with database.conn.read_snapshot_ctx() as cursor:
        issue_ids = query_pnl_report_open_issue_ids(
            database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN if filtered else None),
            cursor, price_dependencies=dependencies,
        )
        edges.lookups = 0
        page, count, impacts = DataIssuesManager(database).list_report_issues(
            dependencies, cursor, DataIssuesFilterQuery.make(
                issue_ids=issue_ids, kinds=[IssueKind.MISSING_PRICE], limit=10, offset=0,
            ),
        )
    assert len(impacts) == count == len(missing)
    assert [issue.event_identifier for issue in page] == (
        missing[:-11:-1] if filtered else missing[:10]
    )
    for index, issue in enumerate(page):
        expected = sales if filtered else [*disposals[index:], *sales]
        assert impacts[issue.id] == {
            'direct': not filtered and not with_fee, 'affected_events_count': len(expected),
            'affected_event_ids': expected[:100],
        }
    assert edges.lookups <= 10 * len(missing)


def test_canada_fee_price_cycle() -> None:
    """A fee that is itself a disposal must not be its own indirect consumer."""
    dependencies = PnlPriceDependencies(deferred_sales={9}, basis_spend_ids={7, 9, 12})
    dependencies.price_consumers[7].add(9)
    dependencies.lot_consumers[9].update((7, 12))
    assert dependencies.impact(7) == {
        'direct': False, 'affected_events_count': 2, 'affected_event_ids': [9, 12],
    }


def test_canada_deferred_impact_cycle_across_report_boundary() -> None:
    """A transfer back to an earlier sale must not cache that sale as its own consumer."""
    dependencies = PnlPriceDependencies(deferred_sales={9, 11}, basis_spend_ids={9, 12})
    dependencies.lot_consumers[9].add(10)
    dependencies.lot_consumers[10].add(11)
    dependencies.lot_consumers[11].add(-1)
    dependencies.lot_consumers[-1].update((9, 12))
    assert dependencies.impact(11) == {
        'direct': False, 'affected_events_count': 2, 'affected_event_ids': [9, 12],
    }
    assert dependencies.impact(9) == {
        'direct': False, 'affected_events_count': 1, 'affected_event_ids': [12],
    }


def test_price_impact_acb_preview_and_pool_drain(database: DBHandler) -> None:
    """Each ACB input affects only later spends through the drain, with a bounded ID preview."""
    add_accounting_rule(database, _T.RECEIVE)
    add_accounting_rule(database, _T.SPEND)
    spends = [Timestamp(TS_2024_JUN + i * 60) for i in range(102)]
    first, second, *sales = run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=[
            make_evm_event(TS_2023_JUN, _T.RECEIVE, amount='101'),
            make_evm_event(Timestamp(spends[3] + 30), _T.RECEIVE),
            *(make_evm_event(ts, _T.SPEND) for ts in spends),
            make_evm_event(TS_2025_JAN, _T.RECEIVE),
            make_evm_event(TS_2025_FEB, _T.SPEND),
        ],
        price_map={(A_ETH, ts): 100 for ts in (*spends, TS_2025_JAN, TS_2025_FEB)},
    )
    dependencies = PnlPriceDependencies()
    assert len(query_pnl_report_open_issue_ids(
        database, HistoryEventFilterQuery.make(), price_dependencies=dependencies,
    )) == 2
    assert dependencies.impact(first) == {
        'direct': True,
        'affected_event_ids': [first, *sales[:99]],
        'affected_events_count': 103,
    }
    assert dependencies.impact(second) == {
        'direct': True,
        'affected_event_ids': [second, *sales[4:102]],
        'affected_events_count': 99,
    }


@pytest.mark.parametrize('incremental', [False, True])
@pytest.mark.parametrize('exit_kind', ['plain', 'consolidated', 'slashed'])
def test_summary_acb_pool_lineage_survives_validator_exit(
        database: DBHandler,
        incremental: bool,
        exit_kind: Literal['plain', 'consolidated', 'slashed'],
) -> None:
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    exit_validator = 43 if exit_kind == 'consolidated' else 42
    add_eth2_validators(
        database,
        validator_indices=(42, 43) if exit_validator == 43 else (42,),
        withdrawal_address=TEST_ADDR2,
    )

    acquisitions = [
        make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, amount='32'),
        *make_swap_events(
            Timestamp(TS_2025_JAN + 60), spend=(A_USD, '1'), receive=(A_ETH, '1'),
        ),
        _eth_deposit(Timestamp(TS_2025_JAN + 120), '32'),
    ]
    if exit_validator == 43:
        consolidation = make_evm_event(
            Timestamp(TS_2025_JAN + 180),
            HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.CONSOLIDATE,
            amount='0',
            counterparty=CPT_ETH2,
        )
        consolidation.extra_data = {'source_validator_index': 42, 'target_validator_index': 43}
        acquisitions.append(consolidation)

    exit_ts = Timestamp(TS_2025_JAN + 240)
    disposals = [
        EthWithdrawalEvent(
            validator_index=exit_validator,
            timestamp=TimestampMS(exit_ts * 1000),
            amount=FVal('28' if exit_kind == 'slashed' else '32'),
            withdrawal_address=TEST_ADDR2,
            is_exit=True,
        ),
        make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, location_label=TEST_ADDR2),
    ]
    price_map = {(A_ETH, TS_2025_JAN): 3300, (A_ETH, exit_ts): 3500, (A_ETH, TS_2025_FEB): 4000}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        if incremental:
            run_cost_basis(
                database=database,
                events=acquisitions,
                price_map=price_map,
                method=CostBasisMethod.ACB,
                eth_staking_taxable_after_withdrawal_enabled=True,
            )
            run_cost_basis(database, disposals, price_map=price_map)
        else:
            run_cost_basis(
                database=database,
                events=[*acquisitions, *disposals],
                price_map=price_map,
                method=CostBasisMethod.ACB,
                eth_staking_taxable_after_withdrawal_enabled=True,
            )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['basis_removed'] == '3200'
    assert summary['totals']['taxable_pnl'] == '800'
    expected_issues = {'total': 1, 'by_kind': {IssueKind.MISSING_PRICE.value: 1}}
    assert summary['health']['open_data_issues'] == expected_issues

    if exit_kind == 'slashed':
        exit_filter = HistoryEventFilterQuery.make(from_ts=exit_ts, to_ts=exit_ts)
        exit_summary = query_pnl_report_summary(database, exit_filter)
        assert_preloaded_parity(database, exit_filter, exit_summary)
        assert exit_summary['totals']['taxable_pnl'] == '-12800'
        assert exit_summary['health']['open_data_issues'] == expected_issues


@pytest.mark.parametrize('fully_funded', [True, False])
def test_summary_acb_validator_lineage_includes_deposit_buckets(
        database: DBHandler,
        fully_funded: bool,
) -> None:
    add_accounting_rule(database, _T.SPEND)
    add_eth2_validators(database, withdrawal_address=TEST_ADDR2)
    funded_wallet = TEST_ADDR1 if fully_funded else make_evm_address()
    funded_amount = '32' if fully_funded else '16'
    events: list[HistoryBaseEntry] = [
        make_evm_event(
            TS_2025_JAN, _T.RECEIVE, amount=funded_amount, location_label=funded_wallet,
        ),
        _eth_deposit(Timestamp(TS_2025_JAN + 60), funded_amount, depositor=funded_wallet),
    ]
    if not fully_funded:
        events.append(_eth_deposit(Timestamp(TS_2025_JAN + 120), '16'))
    events.extend((
        EthWithdrawalEvent(
            validator_index=42,
            timestamp=TimestampMS((TS_2025_JAN + 180) * 1000),
            amount=FVal('32'),
            withdrawal_address=TEST_ADDR2,
            is_exit=True,
        ),
        make_evm_event(TS_2025_FEB, _T.SPEND, location_label=TEST_ADDR2),
    ))
    run_cost_basis(
        database=database,
        events=events,
        price_map={(A_ETH, TS_2025_JAN): 100, (A_ETH, TS_2025_FEB): 300},
        method=CostBasisMethod.ACB,
    )
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        protocol=CPT_ETH2 if fully_funded else '',
        asset=A_ETH.identifier,
        ts_start=TS_2025_JAN,
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, location_labels=[TEST_ADDR2])
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['basis_removed'] == ('100' if fully_funded else '50')
    assert summary['health']['open_data_issues'] == {
        'total': 1 if fully_funded else 2,
        'by_kind': {IssueKind.NEGATIVE_BALANCE.value: 1} if fully_funded else {
            IssueKind.NEGATIVE_BALANCE.value: 1,
            IssueKind.MISSING_COST_BASIS.value: 1,
        },
    }


def test_summary_lineage_excludes_an_independent_swap_in_the_same_group(
        database: DBHandler,
) -> None:
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    swap_ts = Timestamp(TS_2025_JAN - 300)
    tx_ref = make_evm_tx_hash()

    def price(asset: Asset, currency: Asset, timestamp: Timestamp) -> Price:
        if timestamp == swap_ts and asset in (A_ETH, A_BTC):
            raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=currency, time=timestamp)
        return Price(FVal('1'))

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_ETH),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_DAI),
            *make_swap_events(swap_ts, spend=(A_ETH, '1'), receive=(A_BTC, '1'), tx_ref=tx_ref),
            *make_swap_events(
                swap_ts,
                spend=(A_DAI, '1'),
                receive=(A_USDC, '1'),
                tx_ref=tx_ref,
                sequence_start=2,
            ),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_USDC),
        ],
        price_map=price,
    )
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT kind FROM data_issues').fetchall() == [
            (IssueKind.MISSING_PRICE.value,),
        ]
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,))
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['basis_removed'] == '1'
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


@pytest.mark.parametrize(('counts_expense', 'net_fee_pnl'), [(True, '-20'), (False, '80')])
def test_summary_labels_fee_gains_and_losses_as_net_pnl(
        database: DBHandler,
        counts_expense: bool,
        net_fee_pnl: str,
) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.FEE,
        count_entire_amount_spend=counts_expense,
    )
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE),
            make_evm_event(
                TS_2025_JAN, HistoryEventType.SPEND, event_subtype=HistoryEventSubType.FEE,
            ),
        ],
        price_map=lambda _asset, _currency, ts: Price(FVal('100' if ts == TS_2025_JAN else '20')),
    )
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make(from_ts=TS_2025_JAN))
    assert summary['totals']['fees_taxable_pnl'] == net_fee_pnl
    assert summary['insights']['net_fee_pnl'] == net_fee_pnl
    assert 'deductible_fees' not in summary['insights']


def test_summary_omits_rule_attribution_for_rows_awaiting_recomputation(
        database: DBHandler,
) -> None:
    add_nontaxable_receive_rule(database)
    spend_rule = add_accounting_rule(database, HistoryEventType.SPEND)
    *_, late_spend_id = run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='2'),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND),
        ],
        price_map=lambda _asset, _currency, ts: Price(FVal('20' if ts < TS_2025_JAN else '100')),
    )
    add_accounting_rule(
        database, HistoryEventType.SPEND, taxable=False, count_cost_basis_pnl=False,
        event_ids=[late_spend_id],
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    combined = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(
        database, report_filter, combined, unprocessed_from_ts=TimestampMS(TS_2025_FEB * 1000),
    )
    assert combined['totals']['taxable_pnl'] == '160'
    assert combined['health']['stale'] is True
    assert combined['rules_attribution_complete'] is False
    assert [(rule['identifier'], rule['pnl_impact']) for rule in combined['applied_rules']] == [
        (spend_rule, '80'),
    ]
    january = query_pnl_report_summary(database, HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN, to_ts=Timestamp(TS_2025_FEB - 1),
    ))
    assert january['rules_attribution_complete'] is True
    assert january['applied_rules'] == combined['applied_rules']


@pytest.mark.parametrize('capitalize_fees', [True, False])
def test_summary_lineage_follows_only_fees_that_contributed_to_basis(
        database: DBHandler,
        capitalize_fees: bool,
) -> None:
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    swap_ts = Timestamp(TS_2025_JAN - 300)
    _, _, _, _, fee_id, _ = run_cost_basis(
        database=database,
        include_fees_in_cost_basis=capitalize_fees,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_ETH),
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, asset=A_DAI),
            *make_swap_events(
                swap_ts, spend=(A_DAI, '1'), receive=(A_USDC, '1'), fee=(A_ETH, '1'),
            ),
            make_evm_event(TS_2025_JAN, HistoryEventType.SPEND, asset=A_USDC),
        ],
        price_map=lambda *_: Price(FVal('1')),
    )
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=swap_ts,
        event_identifier=fee_id,
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_USDC,))
    summary = query_pnl_report_summary(database, report_filter)
    assert summary['totals']['basis_removed'] == ('2' if capitalize_fees else '1')
    # Balance issues on the fee asset do not affect the capitalized fee price.
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    insert_data_issue(
        database=database,
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=swap_ts,
        event_identifier=fee_id,
    )
    summary = query_pnl_report_summary(database, report_filter)
    assert summary['health']['open_data_issues'] == (
        {'total': 1, 'by_kind': {IssueKind.INVALID_EVENT_AMOUNT.value: 1}} if capitalize_fees else
        {'total': 0, 'by_kind': {}}
    )


@pytest.mark.parametrize('transfer', [None, 'wallet', 'basis'])
def test_summary_acb_pool_lineage_surfaces_unpriced_swap_issues(
        database: DBHandler,
        transfer: Literal['wallet', 'basis'] | None,
) -> None:
    """Under ACB, a disposal's basis depends on every acquisition that fed the pool, even when
    only an earlier priced lot appears in `lots_consumed_json` or after a transfer."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    events = [
        make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, amount='1', asset=A_DAI),
        *make_swap_events(
            Timestamp(TS_2025_JAN + 60),
            spend=(A_USD, '1'),
            receive=(A_DAI, '1'),
        ),
    ]
    if transfer == 'wallet':
        events.append(make_evm_event(
            Timestamp(TS_2025_JAN + 120),
            HistoryEventType.TRANSFER,
            amount='1',
            asset=A_DAI,
            location_label=TEST_ADDR1,
            address=TEST_ADDR2,
        ))
    elif transfer == 'basis':
        add_accounting_rule(
            database,
            HistoryEventType.DEPOSIT,
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            taxable=False,
            count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
        tx_hash = make_evm_tx_hash()
        transfer_ts = Timestamp(TS_2025_JAN + 120)
        events.extend((
            make_evm_event(
                transfer_ts,
                HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_DAI,
                tx_ref=tx_hash,
            ),
            make_evm_event(
                transfer_ts,
                HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                asset=A_WETH,
                tx_ref=tx_hash,
                sequence_index=1,
            ),
        ))

    disposed_asset = A_WETH if transfer == 'basis' else A_DAI
    events.append(make_evm_event(
        TS_2025_FEB,
        HistoryEventType.SPEND,
        amount='1',
        asset=disposed_asset,
        location_label=TEST_ADDR2 if transfer == 'wallet' else TEST_ADDR1,
    ))

    def price_map(asset: Asset, _to: Asset, ts: Timestamp) -> Price:
        if ts == TS_2025_JAN and asset == A_DAI:
            return Price(FVal('100'))
        if ts == TS_2025_FEB and asset == disposed_asset:
            return Price(FVal('150'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=A_EUR, time=ts)

    event_ids = run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=events,
        price_map=price_map,
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['taxable_pnl'] == '100'
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }
    dependencies = PnlPriceDependencies()
    query_pnl_report_open_issue_ids(database, report_filter, price_dependencies=dependencies)
    assert dependencies.impact(event_ids[1]) == {
        'direct': False,
        'affected_events_count': 1,
        'affected_event_ids': [event_ids[-1]],
    }


@pytest.mark.parametrize('restart_pool', [False, True])
def test_summary_acb_lineage_uses_current_pool_in_processing_order(
        database: DBHandler,
        restart_pool: bool,
) -> None:
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    tx_hash = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=[
            *make_swap_events(TS_2023_JUN, spend=(A_USD, '1'), receive=(A_DAI, '1')),
            make_evm_event(
                TS_2024_JUN, HistoryEventType.SPEND, asset=A_DAI,
                amount='1' if restart_pool else '0.5',
            ),
            make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, asset=A_DAI),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, asset=A_DAI, tx_ref=tx_hash),
            *make_swap_events(
                TS_2025_FEB, spend=(A_USD, '1'), receive=(A_DAI, '1'),
                tx_ref=tx_hash, sequence_start=1,
            ),
        ],
        price_map={
            (A_DAI, TS_2024_JUN): 100,
            (A_DAI, TS_2025_JAN): 100,
        },
    )
    report_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_FEB,
        event_types=[HistoryEventType.SPEND],
    )
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['health']['open_data_issues']['by_kind'] == (
        {IssueKind.MISSING_PRICE.value: 1} if restart_pool else {IssueKind.MISSING_PRICE.value: 2}
    )


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_acb_revisits_lot_origin_as_upstream_transfer(database: DBHandler) -> None:
    addr3 = make_evm_address()
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=[
            make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, asset=A_DAI),
            *make_swap_events(
                Timestamp(TS_2023_JUN + 60), spend=(A_USD, '1'), receive=(A_DAI, '1'),
            ),
            make_evm_event(
                TS_2024_JUN, HistoryEventType.TRANSFER,
                asset=A_DAI, amount='3', address=TEST_ADDR2,
            ),
            make_evm_event(
                Timestamp(TS_2024_JUN + 60), HistoryEventType.SPEND, asset=A_DAI,
                amount='2', location_label=TEST_ADDR2,
            ),
            make_evm_event(
                TS_2025_JAN, HistoryEventType.TRANSFER, asset=A_DAI,
                location_label=TEST_ADDR2, address=addr3,
            ),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, asset=A_DAI, location_label=addr3),
        ],
        price_map={
            (A_DAI, TS_2023_JUN): 100,
            (A_DAI, Timestamp(TS_2024_JUN + 60)): 100,
            (A_DAI, TS_2025_FEB): 150,
        },
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, location_labels=[addr3])
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1, IssueKind.MISSING_COST_BASIS.value: 1},
    }


@pytest.mark.parametrize(('amount', 'expected_issues'), [('1', 1), ('0', 0)])
def test_summary_skipped_transfer_surfaces_destination_blocked_bucket_issue(
        database: DBHandler,
        amount: str,
        expected_issues: int,
) -> None:
    """A blocked destination affects nonzero transfers, not zero-amount no-ops."""
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(
                TS_2023_JUN,
                HistoryEventType.RECEIVE,
                amount='-1',
                asset=A_ETH,
                location_label=TEST_ADDR2,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.TRANSFER,
                amount=amount,
                asset=A_ETH,
                location_label=TEST_ADDR1,
                address=TEST_ADDR2,
            ),
        ],
        price_map=lambda *_: Price(FVal('100')),
    )

    report_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN,
        location_labels=[TEST_ADDR1],
    )
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['num_events'] == 0
    assert summary['health']['open_data_issues'] == {
        'total': expected_issues,
        'by_kind': {IssueKind.INVALID_EVENT_AMOUNT.value: 1} if expected_issues else {},
    }


def test_summary_rejected_basis_transfer_attributes_standalone_receive_rule(
        database: DBHandler,
) -> None:
    """When a blocked source bucket causes `_maybe_transfer_basis()` to reject a basis transfer,
    the cost-basis pass books the receive leg independently under its own rule, and the summary
    attributes that rule instead of suppressing it as paired."""
    add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    weth_receive_rule_id = add_accounting_rule(
        database,
        HistoryEventType.RECEIVE,
        HistoryEventSubType.RECEIVE_WRAPPED,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    tx_hash = make_evm_tx_hash()
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='-1', asset=A_ETH),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                amount='1',
                asset=A_ETH,
                tx_ref=tx_hash,
                sequence_index=0,
            ),
            make_evm_event(
                TS_2025_JAN,
                HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                amount='1',
                asset=A_WETH,
                tx_ref=tx_hash,
                sequence_index=1,
            ),
        ],
        price_map=lambda *_: Price(FVal('2000')),
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert [(rule['identifier'], rule['matched_events']) for rule in summary['applied_rules']] == [
        (weth_receive_rule_id, 1),
    ]


def test_summary_fiat_swap_out_leg_attributes_swap_rule_and_deduplicates(
        database: DBHandler,
) -> None:
    """A fiat-to-crypto purchase writes only the receive row, yet the pass used the swap rule on
    the fiat OUT leg. An unfiltered report attributes that rule to the in-scope OUT leg,
    deduplicates when another swap's OUT leg has a materialized row, and omits it when the fiat
    OUT leg is filtered out."""
    add_nontaxable_receive_rule(database)
    swap_rule_id = _add_swap_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.RECEIVE,
        taxable=False,
        count_cost_basis_pnl=False,
    )
    run_cost_basis(
        database=database,
        events=[
            *make_swap_events(
                TS_2025_JAN,
                spend=(A_EUR, '100'),
                receive=(A_DAI, '120'),
            ),
        ],
        price_map=lambda asset, _to, _ts: Price(FVal('1') if asset == A_EUR else FVal('0.8')),
    )

    unfiltered = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert_preloaded_parity(database, HistoryEventFilterQuery.make(), unfiltered)
    assert [
        (rule['identifier'], rule['matched_events'], rule['pnl_impact'])
        for rule in unfiltered['applied_rules']
    ] == [(swap_rule_id, 1, '0')]

    dai_only_filter = HistoryEventFilterQuery.make(assets=(A_DAI,))
    dai_only = query_pnl_report_summary(database, dai_only_filter)
    assert_preloaded_parity(database, dai_only_filter, dai_only)
    assert dai_only['applied_rules'] == []

    eur_only_filter = HistoryEventFilterQuery.make(assets=(A_EUR,))
    eur_only = query_pnl_report_summary(database, eur_only_filter)
    assert_preloaded_parity(database, eur_only_filter, eur_only)
    assert [
        (rule['identifier'], rule['matched_events'], rule['pnl_impact'])
        for rule in eur_only['applied_rules']
    ] == [(swap_rule_id, 1, '0')]

    # Add a crypto-to-crypto swap (materialized OUT leg) and verify deduplication
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(
                Timestamp(TS_2025_JAN - 600),
                HistoryEventType.RECEIVE,
                amount='1',
                asset=A_ETH,
            ),
            *make_swap_events(
                Timestamp(TS_2025_JAN + 60),
                spend=(A_ETH, '1'),
                receive=(A_DAI, '120'),
            ),
        ],
        price_map=lambda asset, _to, ts: Price(
            FVal('1') if asset == A_EUR
            else FVal('100') if asset == A_ETH and ts < TS_2025_JAN
            else FVal('150') if asset == A_ETH
            else FVal('1'),
        ),
    )
    both = query_pnl_report_summary(
        database,
        HistoryEventFilterQuery.make(from_ts=TS_2025_JAN),
    )
    assert [
        (rule['identifier'], rule['matched_events'], rule['pnl_impact'])
        for rule in both['applied_rules']
    ] == [(swap_rule_id, 2, '50')]


def test_summary_skips_history_deserialization_for_single_event_groups(
        database: DBHandler,
) -> None:
    """Standalone receives never trigger pair-detection queries, and single-event fee groups are
    filtered out in SQL before loading or deserializing history events."""
    receive_rule_id = add_nontaxable_receive_rule(database)
    fee_rule_id = add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(
                Timestamp(TS_2025_JAN + i * 60),
                HistoryEventType.RECEIVE,
                amount='1',
                asset=A_ETH,
            )
            for i in range(5)
        ] + [
            make_evm_event(
                Timestamp(TS_2025_JAN + 600 + i * 60),
                HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                amount='0.1',
                asset=A_ETH,
            )
            for i in range(3)
        ],
        price_map=lambda *_: Price(FVal('100')),
    )

    with patch.object(
        DBHistoryEvents,
        'get_history_events_internal',
        wraps=DBHistoryEvents.get_history_events_internal,
    ) as get_events_spy:
        summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())

    assert get_events_spy.call_count == 0
    rules_by_id = {rule['identifier']: rule for rule in summary['applied_rules']}
    assert rules_by_id[receive_rule_id]['matched_events'] == 5
    assert rules_by_id[fee_rule_id]['matched_events'] == 3


def test_summary_acb_lineage_does_not_crawl_across_priced_swaps(
        database: DBHandler,
) -> None:
    """Under ACB, a swap's acquired basis comes from market price, not the spent asset's ACB pool.
    A later disposal of DAI acquired via a priced ETH->DAI swap must not pull in an unrelated
    earlier unpriced BTC->ETH swap issue."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)

    def price_map(asset: Asset, _to: Asset, ts: Timestamp) -> Price:
        if ts == TS_2023_JUN:
            return Price(FVal('1000'))
        if ts == Timestamp(TS_2023_JUN + 60):
            raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=A_EUR, time=ts)
        if ts == TS_2025_JAN:
            return Price(FVal('2000') if asset == A_ETH else FVal('1'))
        if ts == TS_2025_FEB and asset == A_DAI:
            return Price(FVal('1.25'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=A_EUR, time=ts)

    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=[
            make_evm_event(TS_2023_JUN, HistoryEventType.RECEIVE, amount='1', asset=A_BTC),
            *make_swap_events(
                Timestamp(TS_2023_JUN + 60),
                spend=(A_BTC, '1'),
                receive=(A_ETH, '1'),
            ),
            *make_swap_events(
                TS_2025_JAN,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '2000'),
            ),
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, amount='2000', asset=A_DAI),
        ],
        price_map=price_map,
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['taxable_pnl'] == '500'
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


def test_summary_ignored_transfer_does_not_surface_destination_blocked_bucket_issue(
        database: DBHandler,
) -> None:
    """An ignored transfer from wallet A to a blocked wallet B is skipped by the cost-basis pass
    and must not surface wallet B's open issue in wallet A's report."""
    ignored_transfer = make_evm_event(
        TS_2025_JAN,
        HistoryEventType.TRANSFER,
        amount='1',
        asset=A_ETH,
        location_label=TEST_ADDR1,
        address=TEST_ADDR2,
    )
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(
                TS_2023_JUN,
                HistoryEventType.RECEIVE,
                amount='-1',
                asset=A_ETH,
                location_label=TEST_ADDR2,
            ),
            ignored_transfer,
        ],
        price_map=lambda *_: Price(FVal('100')),
    )
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'UPDATE history_events SET ignored = 1 WHERE group_identifier = ?',
            (ignored_transfer.group_identifier,),
        )

    report_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN,
        location_labels=[TEST_ADDR1],
    )
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


def test_summary_ignored_asset_with_unset_event_flag_does_not_surface_destination_issue(
        database: DBHandler,
) -> None:
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_DAI)
        transfer_id = DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=make_evm_event(
                TS_2025_JAN, _T.TRANSFER, asset=A_DAI, address=TEST_ADDR2,
            ),
            ignored_assets=set(),  # Model a stale per-event flag despite the asset-wide setting.
        )
    assert transfer_id is not None
    run_cost_basis(database)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT ignored FROM history_events WHERE identifier = ?', (transfer_id,),
        ).fetchone() == (0,)
        assert cursor.execute(
            'SELECT 1 FROM event_cost_basis WHERE event_identifier = ?', (transfer_id,),
        ).fetchone() is None

    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR2,
        ts_start=TS_2023_JUN,
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, location_labels=[TEST_ADDR1])
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_cutoff_keeps_issues_on_reverse_dated_movement_dependencies(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    add_accounting_rule(database, HistoryEventType.SPEND)
    out_ts = Timestamp(TS_2025_JAN + 60)
    kraken_out = _kraken_movement(out_ts, _S.SPEND, A_ETH, '1', 'kraken-out')
    wallet_in = make_evm_event(Timestamp(TS_2025_JAN - 60), _T.RECEIVE)
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        database.add_blockchain_accounts(cursor, account_data=[BlockchainAccountData(
            chain=SupportedBlockchain.ETHEREUM,
            address=TEST_ADDR1,
        )])
        out_id = events_db.add_history_event(cursor, kraken_out)
        in_id = events_db.add_history_event(cursor, wallet_in)
        cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )

    _, unrelated_id = run_cost_basis(
        database=database,
        events=[make_evm_event(TS_2025_JAN, _T.SPEND), make_evm_event(out_ts, _T.RECEIVE)],
        price_map={(A_ETH, TS_2025_JAN): 500, (A_ETH, out_ts): 500},
        method=method,
    )
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=out_ts,
        event_identifier=unrelated_id,
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=TS_2025_JAN)
    fetched_issue_rows: list[tuple[str, list[tuple[Any, ...]]]] = []

    class _TracingCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()) -> Any:
            result = self._inner.execute(sql, params)
            if 'FROM data_issues' in sql and 'SELECT 1' not in sql:
                rows = result.fetchall()
                fetched_issue_rows.append((sql, rows))
                return iter(rows)
            return result

        def __iter__(self) -> Any:
            return iter(self._inner)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    with database.conn.read_ctx() as read_cursor:
        summary = query_pnl_report_summary(
            database, report_filter, cursor=_TracingCursor(read_cursor),  # type: ignore[arg-type]
        )
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['taxable_pnl'] == '500'
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }
    # Post-cutoff lookup restricts non-incomplete-swap rows to known lineage IDs in SQL.
    assert not any(
        'ts_start <= ' in sql and 'event_identifier IS NOT NULL' in sql
        for sql, _ in fetched_issue_rows
    )
    post_cutoff_queries = [
        rows for sql, rows in fetched_issue_rows
        if 'ts_start > ' in sql and 'event_identifier IN (' in sql
    ]
    assert len(post_cutoff_queries) == 1
    assert all(row[1] != unrelated_id for row in post_cutoff_queries[0])

    # Post-cutoff INCOMPLETE_SWAP anchored on an unrelated event still matches via `present_legs`,
    # while an unrelated incomplete swap does not.
    assert out_id is not None
    insert_data_issue(
        database=database,
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_BTC.identifier,
        ts_start=out_ts,
        event_identifier=unrelated_id,
        payload_json=json.dumps({
            'present_legs': [{'event_identifier': unrelated_id}, {'event_identifier': out_id}],
        }),
    )
    with database.user_write() as cursor:
        unrelated_swap_id = events_db.add_history_event(
            cursor,
            make_evm_event(Timestamp(out_ts + 1), _T.RECEIVE, asset=A_USDC),
            skip_tracking=True,
        )
    assert unrelated_swap_id is not None
    insert_data_issue(
        database=database,
        kind=IssueKind.INCOMPLETE_SWAP,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_USDC.identifier,
        ts_start=out_ts,
        event_identifier=unrelated_swap_id,
        payload_json=json.dumps({'present_legs': [{'event_identifier': unrelated_swap_id}]}),
    )
    summary_with_swap = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary_with_swap)
    assert summary_with_swap['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.INCOMPLETE_SWAP.value: 1,
            IssueKind.MISSING_COST_BASIS.value: 1,
        },
    }


@pytest.mark.parametrize(('fee_asset', 'funded', 'fee_pnl', 'lot_disposals'), [
    (A_ETH, True, '-20', 1),
    (A_ETH, False, '0', 1),
    (A_EUR, False, '-1', 0),
])
def test_summary_attributes_fiat_swap_out_rule_from_its_fee(
        database: DBHandler,
        fee_asset: Asset,
        funded: bool,
        fee_pnl: str,
        lot_disposals: int,
) -> None:
    swap_rule_id = _add_swap_rule(database)
    add_accounting_rule(database, _T.TRADE, _S.RECEIVE)
    add_accounting_rule(database, _T.TRADE, _S.FEE, taxable=False)
    run_cost_basis(
        database=database,
        events=[
            *([make_evm_event(TS_2025_JAN, _T.RECEIVE)] if funded else []),
            *make_swap_events(
                TS_2025_FEB, spend=(A_EUR, '100'), receive=(A_USD, '120'), fee=(fee_asset, '1'),
            ),
        ],
        price_map={
            (A_ETH, TS_2025_JAN): 20, (A_ETH, TS_2025_FEB): 50,
            (A_EUR, TS_2025_FEB): 1, (A_USD, TS_2025_FEB): '0.8',
        },
        include_fees_in_cost_basis=False,
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['num_events'] == 1
    assert summary['totals']['taxable_pnl'] == fee_pnl
    assert summary['export_counts']['lot_disposals'] == lot_disposals
    assert summary['rules_attribution_complete'] is True
    assert [
        (rule['identifier'], rule['matched_events'], rule['pnl_impact'])
        for rule in summary['applied_rules']
    ] == [(swap_rule_id, 1, fee_pnl)]

    fee_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, event_subtypes=[_S.FEE])
    fee_summary = query_pnl_report_summary(database, fee_filter)
    assert_preloaded_parity(database, fee_filter, fee_summary)
    assert fee_summary['totals']['taxable_pnl'] == fee_pnl
    assert fee_summary['applied_rules'] == []


@pytest.mark.parametrize(('selling', 'fee_quote', 'expected'), [
    (True, None, '1960'), (True, 2100, '1958'), (True, 0, '2000'),
    (False, None, '480'), (False, 2100, '479'), (False, 0, '500'),
])
def test_swap_fee_uses_trade_value_when_its_own_quote_is_missing(
        database: DBHandler,
        selling: bool,
        fee_quote: int | None,
        expected: str,
) -> None:
    """A 0.02 ETH fee on a 2 ETH trade for $4000 has an implied value of $40."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, _T.SPEND)
    trade = make_swap_events(
        timestamp=TS_2025_JAN,
        spend=(A_ETH, '2') if selling else (A_USD, '4000'),
        receive=(A_USD, '4000') if selling else (A_ETH, '2'),
        fee=(A_ETH, '0.02'),
    )
    if selling:
        trade.insert(0, make_evm_event(TS_2024_JUN, _T.RECEIVE, amount='3'))
    else:
        trade.append(make_evm_event(TS_2025_FEB, _T.SPEND))

    run_cost_basis(
        database=database,
        events=trade,
        main_currency=A_USD,
        include_fees_in_cost_basis=True,
        price_map={
            (A_ETH, TS_2024_JUN): 1000,
            (A_ETH, TS_2025_JAN): fee_quote,
            (A_ETH, TS_2025_FEB): 2500,
        },
    )
    fee_filter = HistoryEventFilterQuery.make(event_subtypes=[_S.FEE])
    fees = query_pnl_report_summary(database, fee_filter)
    assert_preloaded_parity(database, fee_filter, fees)
    assert fees['spending'] == {
        'assets': [{'asset': 'ETH', 'amount': '0.02'}],
        'value': str(FVal('0.02') * (2000 if fee_quote is None else fee_quote)),
        'priced': 1,
        'unpriced': 0,
    }
    filters = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN if selling else TS_2025_FEB)
    summary = query_pnl_report_summary(database, filters)
    assert_preloaded_parity(database, filters, summary)
    assert summary['totals']['taxable_pnl'] == expected
    assert summary['health']['open_data_issues']['total'] == 0


@pytest.mark.parametrize(('fee_asset', 'amount'), [(A_ETH, '0.01'), (A_DAI, '20')])
def test_unquoted_swap_fee_uses_the_other_crypto_leg(
        database: DBHandler,
        fee_asset: Asset,
        amount: str,
) -> None:
    """One external quote values both the swap and the fee. The later spend uses half the lot."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, _T.SPEND)
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2024_JUN, _T.RECEIVE, amount='2'),
            *make_swap_events(
                timestamp=TS_2025_JAN,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '2000'),
                fee=(fee_asset, amount),
            ),
            make_evm_event(TS_2025_FEB, _T.SPEND, amount='1000', asset=A_DAI),
        ],
        include_fees_in_cost_basis=True,
        price_map={
            (A_ETH, TS_2024_JUN): 1000,
            (A_ETH, TS_2025_JAN): None if fee_asset == A_ETH else 2000,
            (A_DAI, TS_2025_JAN): None if fee_asset == A_DAI else 1,
            (A_DAI, TS_2025_FEB): '1.5',
        },
    )
    filters = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, filters)
    assert_preloaded_parity(database, filters, summary)
    assert summary['totals']['taxable_pnl'] == '490'
    assert summary['health']['open_data_issues']['total'] == 0


def test_summary_capitalized_unpriced_swap_fee_flags_missing_price_and_follows_lot(
        database: DBHandler,
) -> None:
    """An unpriced fee on a swap with `include_fees_in_cost_basis=True` records a
    `missing_price` issue and stays linked as a basis dependency of the acquired lot."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, _T.SPEND)

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH and timestamp == TS_2025_JAN:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if from_asset == A_ETH:
            return Price(FVal('2000'))
        if from_asset == A_EUR:
            return Price(FVal('1'))
        if from_asset == A_DAI and timestamp == TS_2025_FEB:
            return Price(FVal('1.5'))
        return Price(FVal('1'))

    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=True,
        events=[
            make_evm_event(
                timestamp=Timestamp(TS_2025_JAN - 600),
                event_type=_T.RECEIVE,
                amount='1',
                asset=A_ETH,
            ),
            *make_swap_events(
                timestamp=TS_2025_JAN,
                spend=(A_EUR, '100'),
                receive=(A_DAI, '100'),
                fee=(A_ETH, '0.01'),
            ),
            make_evm_event(
                timestamp=TS_2025_FEB,
                event_type=_T.SPEND,
                amount='100',
                asset=A_DAI,
            ),
        ],
        price_map=query_historical_price,
    )

    sale_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, to_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, sale_filter)
    assert_preloaded_parity(database, sale_filter, summary)
    assert summary['totals']['taxable_pnl'] == '50'
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }


@pytest.mark.parametrize(('funded', 'expected_pnl', 'expected_lots_consumed', 'expected_issues'), [
    (
        True,
        '50',
        1,
        {'total': 1, 'by_kind': {IssueKind.MISSING_PRICE.value: 1}},
    ),
    (
        False,
        '150',
        0,
        {
            'total': 2,
            'by_kind': {
                IssueKind.MISSING_COST_BASIS.value: 1,
                IssueKind.MISSING_PRICE.value: 1,
            },
        },
    ),
])
def test_summary_fiat_sale_with_unpriced_capitalized_fee_keeps_issue_under_asset_filter(
        database: DBHandler,
        funded: bool,
        expected_pnl: str,
        expected_lots_consumed: int,
        expected_issues: dict[str, Any],
) -> None:
    """An unpriced fee capitalized into a crypto-to-fiat sale is a dependency of the sale's
    proceeds, so its `missing_price` issue survives a filter on the sold asset even though
    the fiat receipt has no cost-basis row, whether or not the sale consumes prior lots."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)

    def query_historical_price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        if from_asset == A_ETH and timestamp == TS_2025_FEB:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
            )
        if from_asset == A_ETH:
            return Price(FVal('2000'))
        return Price(FVal('1'))

    *_, sale_id, _, fee_id = run_cost_basis(
        database=database,
        include_fees_in_cost_basis=True,
        events=[
            make_evm_event(
                timestamp=Timestamp(TS_2025_JAN - 600),
                event_type=_T.RECEIVE,
                amount='1',
                asset=A_ETH,
            ),
            *(
                make_swap_events(
                    timestamp=TS_2025_JAN,
                    spend=(A_EUR, '100'),
                    receive=(A_DAI, '100'),
                ) if funded else []
            ),
            *make_swap_events(
                timestamp=TS_2025_FEB,
                spend=(A_DAI, '100'),
                receive=(A_EUR, '150'),
                fee=(A_ETH, '0.01'),
            ),
        ],
        price_map=query_historical_price,
    )

    for filter_query in (
        HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, to_ts=TS_2025_FEB),
        HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, to_ts=TS_2025_FEB, assets=(A_DAI,)),
    ):
        summary = query_pnl_report_summary(database, filter_query)
        assert_preloaded_parity(database, filter_query, summary)
        assert summary['health']['open_data_issues'] == expected_issues
        assert summary['totals']['taxable_pnl'] == expected_pnl
        assert summary['totals']['lots_consumed_count'] == expected_lots_consumed
        assert summary['export_counts']['lot_disposals'] == 1
        dependencies = PnlPriceDependencies()
        query_pnl_report_open_issue_ids(database, filter_query, price_dependencies=dependencies)
        assert dependencies.impact(fee_id) == {
            'direct': False,
            'affected_events_count': 1,
            'affected_event_ids': [sale_id],
        }


def test_summary_open_data_issues_follows_in_scope_acquisition_basis_dependencies(
        database: DBHandler,
) -> None:
    """Filtering to an acquired asset with no later disposal still surfaces open issues
    on the receipt's recorded basis dependencies (e.g. an unpriced USD->DAI swap)."""
    _add_swap_rule(database)

    def no_prices(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
        raise NoPriceForGivenTimestamp(
            from_asset=from_asset,
            to_asset=to_asset,
            time=timestamp,
        )

    run_cost_basis(
        database=database,
        events=make_swap_events(
            timestamp=TS_2025_JAN,
            spend=(A_USD, '100'),
            receive=(A_DAI, '100'),
        ),
        price_map=no_prices,
    )

    dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_DAI,))
    summary = query_pnl_report_summary(database, dai_filter)
    assert_preloaded_parity(database, dai_filter, summary)
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }


def test_summary_open_data_issues_matches_incomplete_swap_against_all_present_legs(
        database: DBHandler,
) -> None:
    """An `incomplete_swap` issue anchored to one leg matches filters targeting any active
    leg recorded in `present_legs` and is counted once when multiple legs match."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    with database.user_write() as write_cursor:
        database.add_to_ignored_assets(write_cursor, A_USDC)

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), _T.RECEIVE, amount='1', asset=A_ETH),
            *make_swap_events(
                timestamp=TS_2025_JAN,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '1000'),
                fee=(A_USDC, '5'),
            ),
        ],
        price_map=lambda asset, _to, _ts: Price(FVal('1') if asset == A_DAI else FVal('1000')),
    )

    full_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    full_summary = query_pnl_report_summary(database, full_filter)
    assert_preloaded_parity(database, full_filter, full_summary)
    assert full_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.INCOMPLETE_SWAP.value: 1},
    }

    dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, assets=(A_DAI,))
    dai_summary = query_pnl_report_summary(database, dai_filter)
    assert_preloaded_parity(database, dai_filter, dai_summary)
    assert dai_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.INCOMPLETE_SWAP.value: 1},
    }


@pytest.mark.parametrize('transfer_kind', ['matched', 'basis', 'single'])
def test_summary_acb_transfer_receipt_in_scope_follows_source_pool(
        database: DBHandler,
        transfer_kind: Literal['matched', 'basis', 'single'],
) -> None:
    """Under ACB, a report filtered to the destination wallet (including only the transfer's
    receive row) still walks the source wallet's pool to surface its unpriced swap issue."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    transfer_ts = Timestamp(TS_2025_JAN + 120)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events: list[HistoryBaseEntry] = [
        make_evm_event(
            TS_2025_JAN, HistoryEventType.RECEIVE, amount='1', asset=A_DAI,
            location_label=TEST_ADDR1,
        ),
        *make_swap_events(
            Timestamp(TS_2025_JAN + 60),
            spend=(A_USD, '1'),
            receive=(A_DAI, '1'),
            location_label=TEST_ADDR1,
        ),
    ]
    if transfer_kind == 'matched':
        events_db = DBHistoryEvents(database)
        with database.user_write() as write_cursor:
            out_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    transfer_ts, HistoryEventType.SPEND, amount='1', asset=A_DAI,
                    location_label=TEST_ADDR1,
                ),
            )
            in_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    Timestamp(transfer_ts + 60), HistoryEventType.RECEIVE, amount='1', asset=A_DAI,
                    location_label=TEST_ADDR2,
                ),
            )
            assert out_id is not None and in_id is not None
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )
    elif transfer_kind == 'single':
        events.append(make_evm_event(
            transfer_ts,
            HistoryEventType.TRANSFER,
            amount='1',
            asset=A_DAI,
            location_label=TEST_ADDR1,
            address=TEST_ADDR2,
        ))
    else:
        add_accounting_rule(
            database,
            HistoryEventType.DEPOSIT,
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            taxable=False,
            count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
        tx_hash = make_evm_tx_hash()
        events.extend((
            make_evm_event(
                transfer_ts,
                HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                amount='1',
                asset=A_DAI,
                location_label=TEST_ADDR1,
                tx_ref=tx_hash,
            ),
            make_evm_event(
                transfer_ts,
                HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                amount='1',
                asset=A_DAI,
                location_label=TEST_ADDR2,
                tx_ref=tx_hash,
                sequence_index=1,
            ),
        ))

    def price_map(asset: Asset, _to: Asset, ts: Timestamp) -> Price:
        if ts == TS_2025_JAN and asset == A_DAI:
            return Price(FVal('100'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=A_EUR, time=ts)

    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=events,
        price_map=price_map,
    )

    with database.conn.read_ctx() as cursor:
        dest_basis = cursor.execute(
            'SELECT basis_per_unit FROM event_cost_basis '
            "WHERE location_label = ? AND direction = 'receive'",
            (TEST_ADDR2,),
        ).fetchall()
    assert dest_basis == [('50',)]

    if transfer_kind == 'single':
        # Single-event transfers share one event_identifier; pass only the destination receive
        # row to verify the receive-only ACB fallback reaches the source spend row.
        transfer_filter = HistoryEventFilterQuery.make(from_ts=transfer_ts)
        with database.conn.read_ctx() as cursor:
            receive_only = [
                row for row in load_cost_basis_event_rows(cursor, transfer_filter)
                if row.location_label == TEST_ADDR2
            ]
        assert len(receive_only) == 1
        summary = query_pnl_report_summary(database, transfer_filter, rows=receive_only)
    else:
        dest_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR2])
        summary = query_pnl_report_summary(database, dest_filter)
        assert_preloaded_parity(database, dest_filter, summary)
    assert summary['export_counts']['acquisitions_and_transfers'] == 1
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }


@pytest.mark.parametrize(('funded', 'expected_pnl', 'expected_lots_consumed'), [
    (True, '-100', 1),
    (False, '100', 0),
])
def test_summary_swap_outgoing_leg_effective_treatment_counts_lot_disposals(
        database: DBHandler,
        funded: bool,
        expected_pnl: str,
        expected_lots_consumed: int,
) -> None:
    """A taxable SWAP rule with `count_cost_basis_pnl=False` and `count_entire_amount_spend=True`
    still counts lot disposals on paired swap outgoing legs (even when loss equals -proceeds or
    lots are missing), while unpaired standalone spends matching the same rule remain excluded."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )

    events: list[HistoryBaseEntry] = [
        *(
            [make_evm_event(
                TS_2025_JAN, HistoryEventType.RECEIVE, amount='1', asset=A_DAI,
            )] if funded else []
        ),
        *make_swap_events(
            TS_2025_FEB,
            spend=(A_DAI, '1'),
            receive=(A_EUR, '100'),
        ),
    ]
    run_cost_basis(
        database=database,
        events=events,
        price_map={
            (A_DAI, TS_2025_JAN): 200,
            (A_DAI, TS_2025_FEB): 100,
            (A_EUR, TS_2025_FEB): 1,
        },
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['proceeds'] == '100'
    assert summary['totals']['taxable_pnl'] == expected_pnl
    assert summary['totals']['lots_consumed_count'] == expected_lots_consumed
    assert summary['export_counts']['lot_disposals'] == 1


def test_summary_unpaired_spend_under_expense_swap_rule_excludes_lot_disposals(
        database: DBHandler,
) -> None:
    """An unpaired spend matching a SWAP rule with `count_cost_basis_pnl=False` and
    `count_entire_amount_spend=True` runs as an expense-only spend and emits 0 lot disposals."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.TRADE,
        HistoryEventSubType.SPEND,
        taxable=True,
        count_cost_basis_pnl=False,
        count_entire_amount_spend=True,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2025_JAN, HistoryEventType.RECEIVE, amount='1', asset=A_DAI),
            make_evm_event(
                TS_2025_FEB,
                HistoryEventType.TRADE,
                event_subtype=HistoryEventSubType.SPEND,
                amount='1',
                asset=A_DAI,
            ),
        ],
        price_map={(A_DAI, TS_2025_JAN): 200, (A_DAI, TS_2025_FEB): 100},
    )

    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(database, report_filter, summary)
    assert summary['totals']['proceeds'] == '0'
    assert summary['totals']['taxable_pnl'] == '-100'
    assert summary['export_counts']['lot_disposals'] == 0


def test_summary_priced_swap_excludes_outgoing_missing_cost_basis_and_keeps_rule_attribution(
        database: DBHandler,
) -> None:
    """A priced ETH->DAI swap with missing ETH acquisition lots must not pull ETH's
    `missing_cost_basis` issue into a DAI-only report covering a later disposal, while an
    unpriced swap still surfaces only `missing_price` and fiat swaps priced by the receive leg
    still attribute the outgoing SWAP rule."""
    swap_rule_id = _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    ts_usdc_swap = Timestamp(TS_2025_FEB + 3600)
    ts_btc_swap = Timestamp(ts_usdc_swap + 60)
    ts_btc_spend = Timestamp(ts_usdc_swap + 120)

    def price_map(asset: Asset, to_asset: Asset, ts: Timestamp) -> Price:
        if ts == TS_2025_JAN:
            if asset == A_ETH:
                return Price(FVal('100'))
            if asset == A_DAI:
                return Price(FVal('1'))
        if ts == TS_2025_FEB and asset == A_DAI:
            return Price(FVal('1.5'))
        # Fiat-to-crypto swap priced solely by the incoming asset (USD has no price)
        if ts == ts_usdc_swap and asset == A_USDC:
            return Price(FVal('1'))
        if ts == ts_btc_spend and asset == A_BTC:
            return Price(FVal('200'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=to_asset, time=ts)

    event_ids = run_cost_basis(
        database=database,
        events=[
            # Priced ETH -> DAI swap with missing ETH lots
            *make_swap_events(TS_2025_JAN, spend=(A_ETH, '1'), receive=(A_DAI, '100')),
            # Later DAI disposal: €150 proceeds - €100 basis = €50 PnL
            make_evm_event(TS_2025_FEB, HistoryEventType.SPEND, amount='100', asset=A_DAI),
            # USD -> USDC swap priced only by USDC (out_priced_receipt=False)
            *make_swap_events(ts_usdc_swap, spend=(A_USD, '50'), receive=(A_USDC, '50')),
            # Unpriced ETH -> BTC swap ALSO missing ETH lots, followed by BTC disposal
            *make_swap_events(ts_btc_swap, spend=(A_ETH, '1'), receive=(A_BTC, '1')),
            make_evm_event(ts_btc_spend, HistoryEventType.SPEND, amount='1', asset=A_BTC),
        ],
        price_map=price_map,
    )
    eth_out_id = event_ids[0]
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2025_JAN,
        event_identifier=eth_out_id,
    )
    usd_out_id = event_ids[3]
    insert_data_issue(
        database=database,
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_USD.identifier,
        ts_start=ts_usdc_swap,
        event_identifier=usd_out_id,
    )

    # DAI-only report covering later disposal: €50 PnL and 0 open issues (ETH missing_cost_basis
    # and negative_balance affect only ETH, not DAI's complete €100 swap-priced basis).
    dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB, assets=(A_DAI,))
    dai_summary = query_pnl_report_summary(database, dai_filter)
    assert_preloaded_parity(database, dai_filter, dai_summary)
    assert dai_summary['totals']['taxable_pnl'] == '50'
    assert dai_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    # Unfiltered report covering the ETH->DAI swap itself still surfaces both ETH issues.
    swap_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=TS_2025_JAN)
    swap_summary = query_pnl_report_summary(database, swap_filter)
    assert_preloaded_parity(database, swap_filter, swap_summary)
    assert swap_summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.MISSING_COST_BASIS.value: 1,
            IssueKind.NEGATIVE_BALANCE.value: 1,
        },
    }

    # Unpriced ETH->BTC swap missing ETH lots: BTC-only report surfaces only missing_price, not
    # ETH's missing_cost_basis.
    btc_filter = HistoryEventFilterQuery.make(from_ts=ts_btc_spend, assets=(A_BTC,))
    btc_summary = query_pnl_report_summary(database, btc_filter)
    assert_preloaded_parity(database, btc_filter, btc_summary)
    assert btc_summary['totals']['taxable_pnl'] == '200'
    assert btc_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # Fiat-to-crypto swap priced solely by USDC: swap rule still attributed via swap_out_event_id,
    # while USDC-only report does not pull issues from the unused USD leg.
    usdc_swap_filter = HistoryEventFilterQuery.make(from_ts=ts_usdc_swap, to_ts=ts_usdc_swap)
    usdc_swap_summary = query_pnl_report_summary(database, usdc_swap_filter)
    assert_preloaded_parity(database, usdc_swap_filter, usdc_swap_summary)
    assert [
        (r['identifier'], r['matched_events']) for r in usdc_swap_summary['applied_rules']
    ] == [(swap_rule_id, 1)]
    assert usdc_swap_summary['unruled_events_count'] == 0

    usdc_only_filter = HistoryEventFilterQuery.make(
        from_ts=ts_usdc_swap, to_ts=ts_usdc_swap, assets=(A_USDC,),
    )
    usdc_only_summary = query_pnl_report_summary(database, usdc_only_filter)
    assert_preloaded_parity(database, usdc_only_filter, usdc_only_summary)
    assert usdc_only_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}
    assert usdc_only_summary['unruled_events_count'] == 0


@pytest.mark.parametrize(
    'method',
    [CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO],
)
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_non_acb_transfer_receipts_surface_origin_issues_without_disposal(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """Under FIFO/LIFO/HIFO, destination-filtered reports with only `TRANSFER_IN` receipts (no
    disposals) still surface upstream issues across CEX matched transfers, wallet transfers
    (including single-event `rows=` receive-only), and multi-hop wallet -> basis transfers,
    without leaking unrelated `missing_cost_basis` from a priced swap."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(
        database,
        HistoryEventType.DEPOSIT,
        HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
        taxable=False,
        count_cost_basis_pnl=False,
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    wallet_c = make_evm_address()
    wallet_d = make_evm_address()
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=wallet_c),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=wallet_d),
            ],
        )

    events_db = DBHistoryEvents(database)
    ts_cex_in = Timestamp(TS_2025_JAN + 60)
    ts_dai_xfer = Timestamp(TS_2025_JAN + 120)
    ts_eth_xfer = Timestamp(TS_2025_JAN + 180)
    ts_weth_wrap = Timestamp(TS_2025_JAN + 240)
    ts_priced_swap = Timestamp(TS_2025_JAN + 300)
    ts_usdc_xfer = Timestamp(TS_2025_JAN + 360)

    def link_pair(out_event: HistoryBaseEntry, in_event: HistoryBaseEntry) -> None:
        with database.user_write() as write_cursor:
            out_id = events_db.add_history_event(write_cursor=write_cursor, event=out_event)
            in_id = events_db.add_history_event(write_cursor=write_cursor, event=in_event)
            assert out_id is not None and in_id is not None
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )

    # 1a: Kraken 0.5 unpriced ETH -> 1.0 ETH matched transfer to Ethereum wallet_d
    #     (0.5 from unpriced lot + 0.5 shortfall -> both missing_price and missing_cost_basis)
    link_pair(
        _kraken_movement(ts_cex_in, _S.SPEND, A_ETH, '1', 'kraken-out-eth'),
        make_evm_event(
            Timestamp(ts_cex_in + 10), _T.RECEIVE, amount='1', asset=A_ETH,
            location_label=wallet_d,
        ),
    )
    # 1b: Wallet A unpriced DAI -> matched transfer to Wallet B
    link_pair(
        make_evm_event(ts_dai_xfer, _T.SPEND, amount='10', asset=A_DAI, location_label=TEST_ADDR1),
        make_evm_event(
            Timestamp(ts_dai_xfer + 10), _T.RECEIVE, amount='10', asset=A_DAI,
            location_label=TEST_ADDR2,
        ),
    )
    # 1c: Wallet A unpriced ETH -> matched transfer to Wallet C -> basis transfer ETH -> WETH
    link_pair(
        make_evm_event(ts_eth_xfer, _T.SPEND, amount='1', asset=A_ETH, location_label=TEST_ADDR1),
        make_evm_event(
            Timestamp(ts_eth_xfer + 10), _T.RECEIVE, amount='1', asset=A_ETH,
            location_label=wallet_c,
        ),
    )
    # Guard against #25 regression: priced BTC(no lots) -> USDC swap on Wallet A -> Wallet C
    link_pair(
        make_evm_event(
            ts_usdc_xfer, _T.SPEND, amount='50', asset=A_USDC, location_label=TEST_ADDR1,
        ),
        make_evm_event(
            Timestamp(ts_usdc_xfer + 10), _T.RECEIVE, amount='50', asset=A_USDC,
            location_label=wallet_c,
        ),
    )

    wrap_tx = make_evm_tx_hash()
    events: list[HistoryBaseEntry] = [
        HistoryEvent(
            group_identifier='kraken-in-eth',
            sequence_index=0,
            timestamp=TimestampMS(TS_2025_JAN * 1000),
            location=LOCATION_KRAKEN,
            event_type=_T.RECEIVE,
            event_subtype=_S.NONE,
            asset=A_ETH,
            amount=FVal('0.5'),
            location_label='kraken',
        ),
        make_evm_event(
            TS_2025_JAN, _T.RECEIVE, amount='10', asset=A_DAI, location_label=TEST_ADDR1,
        ),
        make_evm_event(
            TS_2025_JAN, _T.RECEIVE, amount='1', asset=A_ETH, location_label=TEST_ADDR1,
        ),
        make_evm_event(
            ts_weth_wrap,
            _T.DEPOSIT,
            event_subtype=_S.DEPOSIT_TO_PROTOCOL,
            amount='1',
            asset=A_ETH,
            location_label=wallet_c,
            tx_ref=wrap_tx,
        ),
        make_evm_event(
            ts_weth_wrap,
            _T.RECEIVE,
            event_subtype=_S.RECEIVE_WRAPPED,
            amount='1',
            asset=A_WETH,
            location_label=wallet_c,
            tx_ref=wrap_tx,
            sequence_index=1,
        ),
        *make_swap_events(
            ts_priced_swap,
            spend=(A_BTC, '1'),
            receive=(A_USDC, '50'),
            location_label=TEST_ADDR1,
        ),
    ]

    def price_map(asset: Asset, to_asset: Asset, ts: Timestamp) -> Price:
        if ts == ts_priced_swap:
            if asset == A_BTC:
                return Price(FVal('50'))
            if asset == A_USDC:
                return Price(FVal('1'))
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=to_asset, time=ts)

    run_cost_basis(
        database=database,
        method=method,
        events=events,
        price_map=price_map,
    )

    # 1a: Kraken -> Ethereum matched transfer (filtered to wallet_d, no disposal)
    cex_dest_filter = HistoryEventFilterQuery.make(
        location=LOCATION_ETHEREUM,
        location_labels=[wallet_d],
    )
    cex_summary = query_pnl_report_summary(database, cex_dest_filter)
    assert_preloaded_parity(database, cex_dest_filter, cex_summary)
    assert cex_summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {
            IssueKind.MISSING_COST_BASIS.value: 1,
            IssueKind.MISSING_PRICE.value: 1,
        },
    }

    # 1b: Wallet A -> Wallet B matched transfer (filtered to Wallet B, no disposal)
    wallet_b_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR2])
    wallet_b_summary = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_summary)
    assert wallet_b_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # 1c: Wallet A unpriced ETH -> Wallet C -> basis transfer ETH->WETH (filtered to WETH only)
    weth_filter = HistoryEventFilterQuery.make(assets=(A_WETH,))
    weth_summary = query_pnl_report_summary(database, weth_filter)
    assert_preloaded_parity(database, weth_filter, weth_summary)
    assert weth_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # Priced swap BTC(no lots) -> USDC transferred to Wallet C must NOT leak BTC missing_cost_basis
    usdc_dest_filter = HistoryEventFilterQuery.make(
        location_labels=[wallet_c],
        assets=(A_USDC,),
    )
    usdc_summary = query_pnl_report_summary(database, usdc_dest_filter)
    assert_preloaded_parity(database, usdc_dest_filter, usdc_summary)
    assert usdc_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


def test_summary_fifo_single_event_transfer_receive_only_rows_parity(
        database: DBHandler,
) -> None:
    """Under FIFO, passing only the destination RECEIVE row of a single-event wallet transfer
    still follows `lot_created_id` back to the unpriced source acquisition."""
    add_nontaxable_receive_rule(database)
    transfer_ts = Timestamp(TS_2025_JAN + 120)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    def no_prices(asset: Asset, to_asset: Asset, ts: Timestamp) -> Price:
        raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=to_asset, time=ts)

    run_cost_basis(
        database=database,
        method=CostBasisMethod.FIFO,
        events=[
            make_evm_event(
                TS_2025_JAN, _T.RECEIVE, amount='10', asset=A_DAI, location_label=TEST_ADDR1,
            ),
            make_evm_event(
                transfer_ts, _T.TRANSFER, amount='10', asset=A_DAI,
                location_label=TEST_ADDR1, address=TEST_ADDR2,
            ),
        ],
        price_map=no_prices,
    )

    transfer_filter = HistoryEventFilterQuery.make(from_ts=transfer_ts)
    with database.conn.read_ctx() as cursor:
        receive_only = [
            row for row in load_cost_basis_event_rows(cursor, transfer_filter)
            if row.location_label == TEST_ADDR2
        ]
    assert len(receive_only) == 1
    summary = query_pnl_report_summary(database, transfer_filter, rows=receive_only)
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }


def test_summary_step3_excludes_ignored_actions_in_sql(database: DBHandler) -> None:
    """Unmaterialized events belonging to an ignored action must not surface bucket issues in
    the Step 3 fallback."""
    add_nontaxable_receive_rule(database)
    events_db = DBHistoryEvents(database)
    ignored_event = make_evm_event(
        TS_2025_JAN, _T.RECEIVE, amount='5', asset=A_DAI, location_label=TEST_ADDR1,
    )
    with database.user_write() as write_cursor:
        event_id = events_db.add_history_event(write_cursor=write_cursor, event=ignored_event)
        assert event_id is not None
        write_cursor.execute(
            'INSERT INTO ignored_actions(identifier) VALUES (?)',
            (ignored_event.group_identifier,),
        )
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_DAI.identifier,
        ts_start=TS_2025_JAN,
    )

    report_filter = HistoryEventFilterQuery.make(assets=(A_DAI,))
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(
        database,
        report_filter,
        summary,
        unprocessed_from_ts=summary['health']['unprocessed_from_ts'],
    )
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}


@pytest.mark.parametrize(
    ('initial_counts_cost_basis', 'funded', 'expected_pnl', 'expected_disposals'),
    [
        (True, True, '-100', 1),
        (True, False, '100', 1),
        (False, True, '-100', 0),
    ],
)
def test_summary_ordinary_spend_persists_counts_cost_basis_across_stale_rule_edits(
        database: DBHandler,
        initial_counts_cost_basis: bool,
        funded: bool,
        expected_pnl: str,
        expected_disposals: int,
) -> None:
    """Editing an ordinary spend rule without rerunning cost basis must not flip the stale
    lot-disposal preview count away from the materialized PnL calculation."""
    add_nontaxable_receive_rule(database)
    rule_id = add_accounting_rule(
        database,
        HistoryEventType.SPEND,
        taxable=True,
        count_cost_basis_pnl=initial_counts_cost_basis,
        count_entire_amount_spend=not initial_counts_cost_basis,
    )
    events: list[HistoryBaseEntry] = [
        *([make_evm_event(TS_2025_JAN, _T.RECEIVE, amount='100', asset=A_DAI)] if funded else []),
        make_evm_event(TS_2025_FEB, _T.SPEND, amount='100', asset=A_DAI),
    ]
    run_cost_basis(
        database=database,
        events=events,
        price_map={(A_DAI, TS_2025_JAN): 2, (A_DAI, TS_2025_FEB): 1},
    )
    DBAccountingRules(database).update_accounting_rule(
        identifier=rule_id,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True,
            count_cost_basis_pnl=not initial_counts_cost_basis,
            count_entire_amount_spend=initial_counts_cost_basis,
        ),
        links={},
    )
    report_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    summary = query_pnl_report_summary(database, report_filter)
    assert_preloaded_parity(
        database,
        report_filter,
        summary,
        unprocessed_from_ts=summary['health']['unprocessed_from_ts'],
    )
    assert summary['health']['stale'] is True
    assert summary['totals']['taxable_pnl'] == expected_pnl
    assert summary['export_counts']['lot_disposals'] == expected_disposals


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_post_cutoff_pricing_dependency_restricts_issue_kinds(database: DBHandler) -> None:
    """Across a cutoff, pricing dependencies on a reverse-dated swap only surface pricing issues,
    never outgoing-asset balance/cost-basis issues."""
    add_nontaxable_receive_rule(database)
    _add_swap_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events_db = DBHistoryEvents(database)
    ts_spend = Timestamp(TS_2025_JAN + 60)
    with database.user_write() as write_cursor:
        in_id = events_db.add_history_event(
            write_cursor,
            make_evm_event(TS_2025_JAN, _T.RECEIVE, amount='100', asset=A_DAI, location_label=TEST_ADDR2),  # noqa: E501
        )
        out_id = events_db.add_history_event(
            write_cursor,
            make_evm_event(
                Timestamp(TS_2025_FEB + 60), _T.SPEND, amount='100',
                asset=A_DAI, location_label=TEST_ADDR1,
            ),
        )
        assert in_id is not None and out_id is not None
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )

    _, eth_out_id, _ = run_cost_basis(
        database=database,
        events=[
            make_evm_event(ts_spend, _T.SPEND, amount='100', asset=A_DAI, location_label=TEST_ADDR2),  # noqa: E501
            *make_swap_events(
                TS_2025_FEB, spend=(A_ETH, '1'), receive=(A_DAI, '100'), location_label=TEST_ADDR1,
            ),
        ],
        price_map={(A_DAI, ts_spend): FVal('1.5'), (A_ETH, TS_2025_FEB): 100, (A_DAI, TS_2025_FEB): 1},  # noqa: E501
    )
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2025_FEB,
        event_identifier=eth_out_id,
    )
    jan_dai_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=ts_spend, assets=(A_DAI,))  # noqa: E501
    summary = query_pnl_report_summary(database, jan_dai_filter)
    assert_preloaded_parity(database, jan_dai_filter, summary)
    assert summary['totals']['taxable_pnl'] == '50'
    assert summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    insert_data_issue(
        database=database,
        kind=IssueKind.MISSING_PRICE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_ETH.identifier,
        ts_start=TS_2025_FEB,
        event_identifier=eth_out_id,
    )
    summary = query_pnl_report_summary(database, jan_dai_filter)
    assert_preloaded_parity(database, jan_dai_filter, summary)
    assert summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }


def test_summary_event_specific_missing_price_uses_exact_lineage(database: DBHandler) -> None:
    """Event-specific `missing_price` issues only surface when their event is in scope or in the
    exact acquisition lineage, while bucket-wide issues on upstream buckets still surface."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    ts_transfer = Timestamp(TS_2025_JAN + 60)
    ts_unpriced_dai = Timestamp(TS_2025_JAN + 120)
    ts_unpriced_eth = Timestamp(TS_2023_JUN + 60)

    def price_map(asset: Asset, to_asset: Asset, ts: Timestamp) -> Price:
        if (
            (asset == A_DAI and ts == ts_unpriced_dai) or
            (asset == A_ETH and ts == ts_unpriced_eth)
        ):
            raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=to_asset, time=ts)
        if ts == TS_2025_FEB:
            return Price(FVal('150'))
        return Price(FVal('100'))

    run_cost_basis(
        database=database,
        events=[
            # FIFO transfer case: buy 1 DAI for 100 in wallet A, transfer to wallet B,
            # receive an unrelated unpriced DAI deposit in wallet A, sell transferred DAI in B.
            make_evm_event(TS_2025_JAN, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1),  # noqa: E501
            make_evm_event(
                ts_transfer, _T.TRANSFER, amount='1', asset=A_DAI,
                location_label=TEST_ADDR1, address=TEST_ADDR2,
            ),
            make_evm_event(
                ts_unpriced_dai, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
            ),
            make_evm_event(TS_2025_FEB, _T.SPEND, amount='1', asset=A_DAI, location_label=TEST_ADDR2),  # noqa: E501
            # Same-wallet time-filtered FIFO case: priced ETH lot consumed in 2025 while an
            # unconsumed 2023 unpriced ETH deposit sits in the same bucket.
            make_evm_event(TS_2023_JUN, _T.RECEIVE, amount='1', asset=A_ETH, location_label=TEST_ADDR1),  # noqa: E501
            make_evm_event(
                ts_unpriced_eth, _T.RECEIVE, amount='1', asset=A_ETH, location_label=TEST_ADDR1,
            ),
            make_evm_event(TS_2025_FEB, _T.SPEND, amount='1', asset=A_ETH, location_label=TEST_ADDR1),  # noqa: E501
        ],
        price_map=price_map,
    )

    wallet_b_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR2])
    wallet_b_summary = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_summary)
    assert wallet_b_summary['totals']['taxable_pnl'] == '50'
    assert wallet_b_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    # Same-wallet narrowed period excludes the unconsumed prior unpriced ETH deposit, while an
    # unfiltered report that includes the deposit itself still surfaces its `missing_price`.
    eth_2025_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_FEB,
        location_labels=[TEST_ADDR1],
        assets=(A_ETH,),
    )
    eth_2025_summary = query_pnl_report_summary(database, eth_2025_filter)
    assert_preloaded_parity(database, eth_2025_filter, eth_2025_summary)
    assert eth_2025_summary['totals']['total_pnl'] == '50'
    assert eth_2025_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    eth_all_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR1], assets=(A_ETH,))
    eth_all_summary = query_pnl_report_summary(database, eth_all_filter)
    assert_preloaded_parity(database, eth_all_filter, eth_all_summary)
    assert eth_all_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_PRICE.value: 1},
    }

    # Bucket-wide issues on the upstream wallet-A DAI bucket still surface in the wallet-B report.
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_DAI.identifier,
        ts_start=TS_2025_JAN,
    )
    wallet_b_with_bucket_issue = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_with_bucket_issue)
    assert wallet_b_with_bucket_issue['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.NEGATIVE_BALANCE.value: 1},
    }


@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_post_cutoff_dependency_lookup_uses_single_json_each_pass(
        database: DBHandler,
) -> None:
    """Post-cutoff lineage dependency matching scans `data_issues` in one `json_each` query."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    events_db = DBHistoryEvents(database)
    ts_spend = Timestamp(TS_2025_JAN + 60)
    ts_acq_1 = Timestamp(TS_2025_FEB)
    ts_acq_2 = Timestamp(TS_2025_FEB + 30)
    ts_out = Timestamp(TS_2025_FEB + 60)
    with database.user_write() as write_cursor:
        in_id = events_db.add_history_event(
            write_cursor,
            make_evm_event(TS_2025_JAN, _T.RECEIVE, amount='2', asset=A_DAI, location_label=TEST_ADDR2),  # noqa: E501
        )
        out_id = events_db.add_history_event(
            write_cursor,
            make_evm_event(ts_out, _T.SPEND, amount='2', asset=A_DAI, location_label=TEST_ADDR1),
        )
        assert in_id is not None and out_id is not None
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )

    def price_map(asset: Asset, to_asset: Asset, ts: Timestamp) -> Price:
        if ts in (ts_acq_1, ts_acq_2):
            raise NoPriceForGivenTimestamp(from_asset=asset, to_asset=to_asset, time=ts)
        return Price(FVal('100'))

    sale_id, *acquisition_ids = run_cost_basis(
        database=database,
        events=[
            make_evm_event(ts_spend, _T.SPEND, amount='2', asset=A_DAI, location_label=TEST_ADDR2),
            make_evm_event(ts_acq_1, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1),  # noqa: E501
            make_evm_event(ts_acq_2, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1),  # noqa: E501
        ],
        price_map=price_map,
    )

    executed_post_cutoff_sql: list[str] = []

    class _TracingCursor:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()) -> Any:
            if 'FROM data_issues' in sql and 'ts_start > ?' in sql and 'kind != ?' in sql:
                executed_post_cutoff_sql.append(sql)
            return self._inner.execute(sql, params)

        def __iter__(self) -> Any:
            return iter(self._inner)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    jan_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN, to_ts=ts_spend)
    with database.conn.read_snapshot_ctx() as read_cursor:
        summary = query_pnl_report_summary(
            database=database,
            filter_query=jan_filter,
            cursor=_TracingCursor(read_cursor),  # type: ignore[arg-type]
        )

    assert_preloaded_parity(database, jan_filter, summary)
    assert summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {IssueKind.MISSING_PRICE.value: 2},
    }
    assert len(executed_post_cutoff_sql) == 1
    assert 'json_each(?)' in executed_post_cutoff_sql[0]
    dependencies = PnlPriceDependencies()
    query_pnl_report_open_issue_ids(database, jan_filter, price_dependencies=dependencies)
    for event_id in acquisition_ids:
        assert dependencies.impact(event_id) == {
            'direct': False,
            'affected_events_count': 1,
            'affected_event_ids': [sale_id],
        }


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize('transfer_kind', ['single_event', 'matched'])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_upstream_missing_cost_basis_requires_exact_lineage(
        database: DBHandler,
        method: CostBasisMethod,
        transfer_kind: Literal['single_event', 'matched'],
) -> None:
    """An unrelated unfunded spend on an upstream bucket outside the report must not leak its
    `missing_cost_basis` into a downstream report, while bucket-wide warnings on the upstream
    bucket and in-report checks on the upstream wallet still surface."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    ts_transfer = Timestamp(TS_2025_JAN + 60)
    ts_unfunded_spend = Timestamp(TS_2025_JAN + 120)
    events: list[HistoryBaseEntry] = [
        make_evm_event(
            TS_2025_JAN, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
        ),
        make_evm_event(
            ts_unfunded_spend, _T.SPEND, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
        ),
        make_evm_event(TS_2025_FEB, _T.SPEND, amount='1', asset=A_DAI, location_label=TEST_ADDR2),
    ]
    if transfer_kind == 'single_event':
        events.append(
            make_evm_event(
                ts_transfer, _T.TRANSFER, amount='1', asset=A_DAI,
                location_label=TEST_ADDR1, address=TEST_ADDR2,
            ),
        )
    else:
        events_db = DBHistoryEvents(database)
        with database.user_write() as write_cursor:
            out_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    ts_transfer, _T.SPEND, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
                ),
            )
            in_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    Timestamp(ts_transfer + 10), _T.RECEIVE, amount='1', asset=A_DAI,
                    location_label=TEST_ADDR2,
                ),
            )
            assert out_id is not None and in_id is not None
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )

    run_cost_basis(
        database=database,
        method=method,
        events=events,
        price_map=lambda _asset, _to, ts: Price(FVal('150') if ts == TS_2025_FEB else FVal('100')),
    )

    wallet_b_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR2])
    wallet_b_summary = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_summary)
    assert wallet_b_summary['totals']['taxable_pnl'] == '50'
    assert wallet_b_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    feb_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    feb_summary = query_pnl_report_summary(database, feb_filter)
    assert_preloaded_parity(database, feb_filter, feb_summary)
    assert feb_summary['totals']['taxable_pnl'] == '50'
    assert feb_summary['health']['open_data_issues'] == {'total': 0, 'by_kind': {}}

    wallet_a_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR1])
    wallet_a_summary = query_pnl_report_summary(database, wallet_a_filter)
    assert_preloaded_parity(database, wallet_a_filter, wallet_a_summary)
    assert wallet_a_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }

    # Bucket-wide warnings on the upstream wallet-A bucket still surface in the wallet-B report.
    insert_data_issue(
        database=database,
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset=A_DAI.identifier,
        ts_start=TS_2025_JAN,
    )
    wallet_b_with_bucket_issue = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_with_bucket_issue)
    assert wallet_b_with_bucket_issue['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.NEGATIVE_BALANCE.value: 1},
    }


@pytest.mark.parametrize('method', [CostBasisMethod.FIFO, CostBasisMethod.ACB])
@pytest.mark.parametrize('transfer_kind', ['single_event', 'matched'])
@pytest.mark.parametrize('db_settings', [{'wallet_based_cost_tracking': True}])
def test_summary_upstream_transfer_shortfall_matches_only_funding_event(
        database: DBHandler,
        method: CostBasisMethod,
        transfer_kind: Literal['single_event', 'matched'],
) -> None:
    """A transfer shortfall on an upstream bucket still surfaces via the funding transfer event,
    without also pulling in an unrelated unfunded spend on the same upstream bucket."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as write_cursor:
        database.add_blockchain_accounts(
            write_cursor=write_cursor,
            account_data=[
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR1),
                BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=TEST_ADDR2),
            ],
        )

    ts_transfer = Timestamp(TS_2025_JAN + 60)
    ts_unfunded_spend = Timestamp(TS_2025_JAN + 120)
    events: list[HistoryBaseEntry] = [
        make_evm_event(
            TS_2025_JAN, _T.RECEIVE, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
        ),
        make_evm_event(
            ts_unfunded_spend, _T.SPEND, amount='1', asset=A_DAI, location_label=TEST_ADDR1,
        ),
        make_evm_event(TS_2025_FEB, _T.SPEND, amount='2', asset=A_DAI, location_label=TEST_ADDR2),
    ]
    if transfer_kind == 'single_event':
        events.append(
            make_evm_event(
                ts_transfer, _T.TRANSFER, amount='2', asset=A_DAI,
                location_label=TEST_ADDR1, address=TEST_ADDR2,
            ),
        )
    else:
        events_db = DBHistoryEvents(database)
        with database.user_write() as write_cursor:
            out_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    ts_transfer, _T.SPEND, amount='2', asset=A_DAI, location_label=TEST_ADDR1,
                ),
            )
            in_id = events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    Timestamp(ts_transfer + 10), _T.RECEIVE, amount='2', asset=A_DAI,
                    location_label=TEST_ADDR2,
                ),
            )
            assert out_id is not None and in_id is not None
            write_cursor.execute(
                'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
                'VALUES (?, ?, ?)',
                (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
            )

    run_cost_basis(
        database=database,
        method=method,
        events=events,
        price_map=lambda _asset, _to, ts: Price(FVal('150') if ts == TS_2025_FEB else FVal('100')),
    )

    wallet_b_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR2])
    wallet_b_summary = query_pnl_report_summary(database, wallet_b_filter)
    assert_preloaded_parity(database, wallet_b_filter, wallet_b_summary)
    assert wallet_b_summary['totals']['taxable_pnl'] == '200'
    assert wallet_b_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }

    feb_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_FEB)
    feb_summary = query_pnl_report_summary(database, feb_filter)
    assert_preloaded_parity(database, feb_filter, feb_summary)
    assert feb_summary['totals']['taxable_pnl'] == '200'
    assert feb_summary['health']['open_data_issues'] == {
        'total': 1,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 1},
    }

    wallet_a_filter = HistoryEventFilterQuery.make(location_labels=[TEST_ADDR1])
    wallet_a_summary = query_pnl_report_summary(database, wallet_a_filter)
    assert_preloaded_parity(database, wallet_a_filter, wallet_a_summary)
    assert wallet_a_summary['health']['open_data_issues'] == {
        'total': 2,
        'by_kind': {IssueKind.MISSING_COST_BASIS.value: 2},
    }


def test_summary_credits_paired_swap_fee_pnl_to_outgoing_swap_rule(
        database: DBHandler,
) -> None:
    """Paired uncapitalized swap fees credit their full PnL (taxable + taxfree) to the outgoing
    swap rule without inflating `matched_events` or `event_ids` when both legs are in scope."""
    add_nontaxable_receive_rule(database)
    swap_rule_id = _add_swap_rule(database)
    # Intentionally omit a standalone TRADE/FEE rule to verify crediting does not require one.
    tx_crypto_swap = make_evm_tx_hash()
    tx_multi_fee = make_evm_tx_hash()
    tx_override = make_evm_tx_hash()

    # Pre-insert the override swap's OUT event so we can attach an event-specific SWAP override.
    override_out = make_evm_event(
        TS_2025_FEB, _T.TRADE, amount='100', event_subtype=_S.SPEND, asset=A_EUR,
        tx_ref=tx_override, sequence_index=0,
    )
    with database.user_write() as write_cursor:
        override_out_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor, event=override_out,
        )
        assert override_out_id is not None
    override_rule_id = add_accounting_rule(
        database=database,
        event_type=_T.TRADE,
        event_subtype=_S.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
        event_ids=[override_out_id],
    )

    ts_old = Timestamp(TS_2025_JAN - YEAR_IN_SECONDS - 3600)
    run_cost_basis(
        database=database,
        include_fees_in_cost_basis=False,
        include_crypto2crypto=False,
        taxfree_after_period=YEAR_IN_SECONDS,
        events=[
            # Lots: 2 ETH held >1y at 100 EUR (tax-free disposal), 10 DAI at 1 EUR
            make_evm_event(ts_old, _T.RECEIVE, amount='2', asset=A_ETH),
            make_evm_event(Timestamp(TS_2025_JAN - 600), _T.RECEIVE, amount='10', asset=A_DAI),
            # 1) Crypto -> Fiat taxable swap (1 ETH @ 150 vs 100 taxfree -> +50 taxfree)
            #    with an uncapitalized €3 EUR fee (-3 taxable) -> swap net total_pnl = +47
            *make_swap_events(
                TS_2025_JAN, spend=(A_ETH, '1'), receive=(A_EUR, '150'), fee=(A_EUR, '3'),
                tx_ref=tx_crypto_swap,
            ),
            # 2) Crypto -> Crypto non-taxable swap (include_crypto2crypto=False, OUT pnl=0)
            #    with TWO uncapitalized fees: €2 EUR (-2 taxable) + 0.1 ETH from >1y lot
            #    (cost 10, val 20 -> +10 taxfree gain, -20 taxable expense -> net -10) -> total -12
            *make_swap_events(
                Timestamp(TS_2025_JAN + 60), spend=(A_DAI, '10'), receive=(A_USDC, '10'),
                fee=(A_EUR, '2'), tx_ref=tx_multi_fee,
            ),
            make_evm_event(
                Timestamp(TS_2025_JAN + 60), _T.TRADE, amount='0.1', event_subtype=_S.FEE,
                asset=A_ETH, tx_ref=tx_multi_fee, sequence_index=3,
            ),
            # 3) Fiat -> Fiat swap using event-specific SWAP override on `override_out_id`
            #    with an uncapitalized €4 fee (-4 taxable)
            make_evm_event(
                TS_2025_FEB, _T.TRADE, amount='120', event_subtype=_S.RECEIVE, asset=A_USD,
                tx_ref=tx_override, sequence_index=1,
            ),
            make_evm_event(
                TS_2025_FEB, _T.TRADE, amount='4', event_subtype=_S.FEE, asset=A_EUR,
                tx_ref=tx_override, sequence_index=2,
            ),
        ],
        price_map=lambda asset, _to, ts: Price(
            FVal('1') if asset in (A_EUR, A_DAI, A_USDC)
            else FVal('0.8') if asset == A_USD
            else FVal('100') if ts < TS_2025_JAN
            else FVal('150') if ts == TS_2025_JAN
            else FVal('200'),
        ),
    )

    # Full period: both swaps under default swap rule (matched_events=2, pnl=47 + (-12) = 35)
    # and override swap under override rule (matched_events=1, event_ids=[override_out_id], pnl=-4)
    full_filter = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    full = query_pnl_report_summary(database, full_filter)
    assert_preloaded_parity(database, full_filter, full)
    assert full['rules_attribution_complete'] is True
    assert full['totals']['taxable_pnl'] == '-29'
    assert full['totals']['taxfree_pnl'] == '60'
    assert full['totals']['total_pnl'] == '31'
    rules_by_id = {rule['identifier']: rule for rule in full['applied_rules']}
    assert set(rules_by_id) == {swap_rule_id, override_rule_id}
    assert rules_by_id[swap_rule_id]['matched_events'] == 2
    assert rules_by_id[swap_rule_id]['pnl_impact'] == '35'
    assert rules_by_id[override_rule_id]['matched_events'] == 1
    assert rules_by_id[override_rule_id]['event_ids'] == [override_out_id]
    assert rules_by_id[override_rule_id]['pnl_impact'] == '-4'

    # Only OUT legs in scope -> fees are out of scope and excluded from swap rule pnl_impact
    out_only_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN, event_subtypes=[_S.SPEND],
    )
    out_only = query_pnl_report_summary(database, out_only_filter)
    assert_preloaded_parity(database, out_only_filter, out_only)
    out_rules = {rule['identifier']: rule for rule in out_only['applied_rules']}
    assert out_rules[swap_rule_id]['matched_events'] == 2
    assert out_rules[swap_rule_id]['pnl_impact'] == '50'
    assert out_rules[override_rule_id]['matched_events'] == 1
    assert out_rules[override_rule_id]['pnl_impact'] == '0'

    # Only FEE legs in scope -> outgoing swap rules are NOT emitted
    fee_only_filter = HistoryEventFilterQuery.make(
        from_ts=TS_2025_JAN, event_subtypes=[_S.FEE],
    )
    fee_only = query_pnl_report_summary(database, fee_only_filter)
    assert_preloaded_parity(database, fee_only_filter, fee_only)
    assert fee_only['applied_rules'] == []

    # Stale boundary before TS_2025_FEB excludes the Feb override swap and its fee
    stale_ts_ms = TimestampMS(TS_2025_FEB * 1000)
    with database.user_write() as write_cursor:
        database.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_COST_BASIS_FROM_TS,
            value=str(stale_ts_ms),
        )
    stale_full = query_pnl_report_summary(database, full_filter)
    assert_preloaded_parity(database, full_filter, stale_full, unprocessed_from_ts=stale_ts_ms)
    assert stale_full['rules_attribution_complete'] is False
    assert [
        (rule['identifier'], rule['matched_events'], rule['pnl_impact'])
        for rule in stale_full['applied_rules']
    ] == [(swap_rule_id, 2, '35')]


def test_summary_out_of_range_timestamps_use_fallback_month_key(database: DBHandler) -> None:
    """Timestamps outside the supported `datetime.fromtimestamp` range fall back to
    `UNKNOWN_MONTH_KEY` instead of crashing `by_month` aggregation, while keeping totals and
    breakdowns consistent."""
    assert _month_key_utc(TimestampMS(0)) == '1970-01'
    assert _month_key_utc(TimestampMS(-1)) == '1969-12'
    assert _month_key_utc(TimestampMS(32535215999999)) == '3000-12'
    assert _month_key_utc(TimestampMS(-62135596800001)) == UNKNOWN_MONTH_KEY
    assert _month_key_utc(TimestampMS(253402300800000)) == UNKNOWN_MONTH_KEY
    assert _month_key_utc(TimestampMS(10**18)) == UNKNOWN_MONTH_KEY
    assert _month_key_utc(TimestampMS(2**63 - 1)) == UNKNOWN_MONTH_KEY
    assert _month_key_utc(TimestampMS(-(2**63))) == UNKNOWN_MONTH_KEY

    add_accounting_rule(database, _T.RECEIVE, taxable=True)
    run_cost_basis(
        database=database,
        events=[
            make_evm_event(TS_2025_JAN, _T.RECEIVE, amount='10', asset=A_EUR),
            make_evm_event(Timestamp(253402300800), _T.RECEIVE, amount='25', asset=A_EUR),
            HistoryEvent(
                group_identifier='huge-ts-group',
                sequence_index=0,
                timestamp=TimestampMS(10**18),
                location=LOCATION_ETHEREUM,
                event_type=_T.RECEIVE,
                event_subtype=_S.NONE,
                asset=A_EUR,
                amount=FVal('5'),
                location_label=TEST_ADDR1,
            ),
        ],
        price_map=lambda *_: Price(FVal('1')),
    )

    unfiltered = HistoryEventFilterQuery.make()
    summary = query_pnl_report_summary(database, unfiltered)
    assert_preloaded_parity(database, unfiltered, summary)
    assert summary['totals']['taxable_pnl'] == '40'
    assert summary['totals']['num_events'] == 3
    assert [
        (row['key'], row['realized_pnl'], row['num_events'])
        for row in summary['breakdowns']['by_month']
    ] == [
        ('2025-01', '10', 1),
        (UNKNOWN_MONTH_KEY, '30', 2),
    ]
    assert summary['export_counts']['summary'] == (
        sum(
            len(summary['breakdowns'][k])
            for k in ('by_category', 'by_asset', 'by_location', 'by_account', 'by_month')
        ) + 1  # grand_total
    )


def test_summary_entire_amount_spend_zeroes_proceeds_and_preserves_identity(
        database: DBHandler,
) -> None:
    """`count_entire_amount_spend=True` spends (such as fees and zero-proceeds losses) must not
    add their FMV to summary `proceeds`, while FMV disposal payments
    (`count_entire_amount_spend=False`) preserve `proceeds - basis_removed == total_pnl`."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.PAYMENT,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=False,
    )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )

    run_cost_basis(
        database=database,
        events=[
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='100', asset=A_DAI),  # noqa: E501
            make_evm_event(Timestamp(TS_2025_JAN - 600), HistoryEventType.RECEIVE, amount='2', asset=A_ETH),  # noqa: E501
            # 1) Payment spend at 1:1 -> proceeds=31.31, basis=31.31, realized_pnl=0
            make_evm_event(
                timestamp=TS_2025_JAN,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYMENT,
                amount='31.31',
                asset=A_DAI,
            ),
            # 2) Entire-amount spend (loss) -> proceeds=0 in summary, basis=100, realized_pnl=-100
            make_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 60),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                amount='1',
                asset=A_ETH,
            ),
            # 3) Gas/fee spend -> proceeds=0 in summary, basis=100, realized_pnl=-100
            make_evm_event(
                timestamp=Timestamp(TS_2025_JAN + 120),
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.FEE,
                amount='1',
                asset=A_ETH,
            ),
        ],
        price_map=lambda asset, _to, ts: Price(
            FVal('1') if asset == A_DAI else (FVal('100') if ts < TS_2025_JAN else FVal('200')),
        ),
    )

    filter_query = HistoryEventFilterQuery.make(from_ts=TS_2025_JAN)
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)
    assert_preloaded_parity(database, filter_query, summary)

    totals = summary['totals']
    assert totals['proceeds'] == '31.31'
    assert totals['basis_removed'] == '231.31'
    assert totals['total_pnl'] == '-200'
    assert FVal(totals['proceeds']) - FVal(totals['basis_removed']) == FVal(totals['total_pnl'])

    by_category = {row['key']: row for row in summary['breakdowns']['by_category']}
    assert by_category['disposal']['proceeds'] == '31.31'
    assert by_category['disposal']['basis_removed'] == '131.31'
    assert by_category['disposal']['realized_pnl'] == '-100'
    assert by_category['fee']['proceeds'] == '0'
    assert by_category['fee']['basis_removed'] == '100'
    assert by_category['fee']['realized_pnl'] == '-100'
    for cat_row in by_category.values():
        assert (
            FVal(cat_row['proceeds']) - FVal(cat_row['basis_removed']) ==
            FVal(cat_row['total_pnl'])
        )
    _assert_breakdowns_reconcile(summary)


@pytest.mark.parametrize(('treatment', 'taxable', 'pnl'), [
    (TxAccountingTreatment.SWAP, False, '-101'),
    (TxAccountingTreatment.BASIS_TRANSFER, False, '-76'),
    (TxAccountingTreatment.LIQUIDITY_POOL, False, '-76'),
    (TxAccountingTreatment.LIQUIDITY_POOL, True, '49'),
])
def test_lp_summary(
        database: DBHandler,
        treatment: TxAccountingTreatment,
        taxable: bool,
        pnl: str,
) -> None:
    run_balancer_exit(database, treatment=treatment, taxable=taxable)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['settings']['lp_profit_calculation_method'] == 'hybrid'
    assert summary['totals']['total_pnl'] == pnl
    assert summary['totals']['num_events'] == (2 if taxable else 1)
    assert summary['export_counts']['lot_disposals'] == (3 if taxable else 2)
    assert [
        (r['matched_events'], r['pnl_impact']) for r in summary['applied_rules']
        if r['accounting_treatment'] == treatment.serialize()
    ] == [(1, '150' if taxable else '0')]
    _assert_breakdowns_reconcile(summary)


def test_lp_curve_summary_2025(database: DBHandler) -> None:
    run_curve_lifecycle(database)
    summary = query_pnl_report_summary(
        database, HistoryEventFilterQuery.make(from_ts=Timestamp(1735689600)),
    )
    assert summary['settings']['lp_profit_calculation_method'] == 'value'
    assert summary['totals']['total_pnl'] == '0.200097216543448681'
    assert summary['totals']['basis_removed'] == '300.05247'
    assert summary['export_counts']['lot_disposals'] == 3
    _assert_breakdowns_reconcile(summary)


@pytest.mark.parametrize(('drain', 'received'), [(True, '1'), (True, '0.99'), (False, '1')])
def test_global_acb_pooled_receipt_does_not_reconnect_price_dependency_after_drain(
        database: DBHandler,
        drain: bool,
        received: str,
) -> None:
    """Draining the pool by sale or by the final transfer fee ends old price dependencies."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, _T.SPEND)

    t1, t2, t3, t4, t5, t6 = (Timestamp(TS_2025_JAN + i * 60) for i in range(6))
    events_db = DBHistoryEvents(database)
    with database.user_write() as write_cursor:
        unpriced_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(t1, _T.RECEIVE, amount='1', asset=A_ETH, location_label=TEST_ADDR1),  # noqa: E501
        )
        out_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=AssetMovement(
                timestamp=TimestampMS(t2 * 1000),
                location=LOCATION_KRAKEN,
                location_label='kraken',
                event_subtype=_S.SPEND,
                asset=A_ETH,
                amount=FVal(1),
                group_identifier='acb-drain-out',
            ),
        )
        if drain:
            events_db.add_history_event(
                write_cursor=write_cursor,
                event=make_evm_event(
                    t3, _T.SPEND, amount=received, asset=A_ETH, location_label=TEST_ADDR1,
                ),
            )
        in_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(t4, _T.RECEIVE, amount=received, asset=A_ETH, location_label=TEST_ADDR2),  # noqa: E501
        )
        events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(t5, _T.RECEIVE, amount='1', asset=A_ETH, location_label=TEST_ADDR2),  # noqa: E501
        )
        final_sale_id = events_db.add_history_event(
            write_cursor=write_cursor,
            event=make_evm_event(t6, _T.SPEND, amount='1', asset=A_ETH, location_label=TEST_ADDR2),
        )
        assert (
            unpriced_id is not None and out_id is not None and
            in_id is not None and final_sale_id is not None
        )
        write_cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES (?, ?, ?)',
            (out_id, in_id, HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()),
        )

    def price_fn(_asset: Any, _to: Any, ts: Timestamp) -> Price:
        if ts == t1:
            raise NoPriceForGivenTimestamp(A_ETH, A_USD, ts)
        if ts == t5:
            return Price(FVal(1000))
        return Price(FVal(2000))

    run_cost_basis(
        database=database,
        method=CostBasisMethod.ACB,
        events=[],
        price_map=price_fn,
    )

    sale_filter = HistoryEventFilterQuery.make(from_ts=t6)
    dependencies = PnlPriceDependencies()
    issue_ids = query_pnl_report_open_issue_ids(
        database=database,
        filter_query=sale_filter,
        price_dependencies=dependencies,
    )
    summary = query_pnl_report_summary(database, sale_filter)
    assert_preloaded_parity(database, sale_filter, summary)
    if drain:
        assert summary['totals']['basis_removed'] == '1000'
        assert summary['totals']['taxable_pnl'] == '1000'
        assert issue_ids == set()
        assert dependencies.impact(unpriced_id) is None

        # Even in an unfiltered report containing the pooled receipt itself, the drain still
        # prevents the old missing price from reaching the post-drain sale.
        full_dependencies = PnlPriceDependencies()
        query_pnl_report_open_issue_ids(
            database=database,
            filter_query=HistoryEventFilterQuery.make(),
            price_dependencies=full_dependencies,
        )
        full_impact = full_dependencies.impact(unpriced_id)
        assert full_impact is not None
        assert final_sale_id not in full_impact['affected_event_ids']
    else:
        assert len(issue_ids) == 1
        assert dependencies.impact(unpriced_id) == {
            'direct': False,
            'affected_events_count': 1,
            'affected_event_ids': [final_sale_id],
        }


@pytest.mark.parametrize('method', [CostBasisMethod.ACB, CostBasisMethod.CANADA])
def test_global_acb_lookup_uses_asset_method_index(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """Global ACB lineage walks must seek via the asset-leading index rather than scanning
    unrelated assets by method."""
    pool = pool_key_for(wallet_based=False)(Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, 'ETH'))
    query, bindings = _acb_pool_query(pool, last_row_id=1000, method=method)
    with database.conn.read_ctx() as cursor:
        plan = ' '.join(
            row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {query}', bindings)
        )
    assert 'idx_event_cost_basis_asset_method' in plan
