"""Parity tests verifying `query_pnl_report_summary` against legacy Accountant and
`query_realized_pnl`."""
from typing import TYPE_CHECKING, Any

import pytest

from rotkehlchen.accounting.cost_basis.pnl import RealizedPnlGroupBy, query_realized_pnl
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.constants import SHAPPELA_TIMESTAMP
from rotkehlchen.chain.ethereum.modules.eth2.constants import MIN_EFFECTIVE_BALANCE
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH
from rotkehlchen.constants.timing import YEAR_IN_SECONDS
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tests.unit.accounting.parity.harness import (
    DEFAULT_EVM_ADDRESS,
    ParityScenario,
    RuleSpec,
    evm_event,
    run_parity_scenario,
    swap_group,
)
from rotkehlchen.tests.utils.cost_basis_report import add_eth2_validators, insert_data_issue
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Price, SupportedBlockchain, Timestamp
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

pytestmark = pytest.mark.accounting_update


def _shappela(offset: int) -> Timestamp:
    return Timestamp(SHAPPELA_TIMESTAMP + offset)


def _add_distributing_validator(database: DBHandler) -> None:
    add_eth2_validators(
        database=database,
        validator_indices=(42,),
        withdrawal_address=DEFAULT_EVM_ADDRESS,
        activation_timestamp=Timestamp(SHAPPELA_TIMESTAMP - 10_000),
        add_account=False,
    )


def _run_and_assert_parity(
        database: DBHandler,
        *,
        scenario_id: str,
        start_ts: Timestamp,
        end_ts: Timestamp,
        events: Sequence[HistoryBaseEntry],
        prices: Mapping[tuple[Asset, Timestamp], Price],
        rules: Sequence[RuleSpec],
        settings: Mapping[str, Any],
        expected_taxable: FVal,
        expected_free: FVal,
        method: CostBasisMethod = CostBasisMethod.FIFO,
        expected_unpriced: int = 0,
        expected_old_missing_prices: int | None = None,
        check_remaining_lots: bool = True,
        remaining_lots_reason: str = '',
        exact_events_and_basis: bool = False,
        post_parity_hook: Callable[[DBHandler], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run legacy + new pipelines, assert parity, then verify `query_pnl_report_summary` matches
    both legacy Accountant and `query_realized_pnl` (including per-asset breakdowns)."""
    scenario = ParityScenario(
        id=scenario_id,
        start_ts=start_ts,
        end_ts=end_ts,
        method=method,
        blockchain_accounts=[
            BlockchainAccountData(chain=SupportedBlockchain.ETHEREUM, address=DEFAULT_EVM_ADDRESS),
        ],
        post_insert_hook=_add_distributing_validator,
        settings=dict(settings),
        rules=list(rules),
        events=list(events),
        prices=dict(prices),
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(
        expected_taxable=expected_taxable,
        expected_free=expected_free,
        expected_unpriced=expected_unpriced,
        expected_old_missing_prices=expected_old_missing_prices,
        check_remaining_lots=check_remaining_lots,
        remaining_lots_reason=remaining_lots_reason,
    )
    if post_parity_hook is not None:
        post_parity_hook(database)

    filter_query = HistoryEventFilterQuery.make(
        from_ts=start_ts,
        to_ts=end_ts,
        exclude_ignored_assets=True,
        exclude_ignored_actions=True,
        exclude_untracked_withdrawals=True,
    )
    realized_pnl = query_realized_pnl(
        database=database,
        filter_query=filter_query,
        group_by=RealizedPnlGroupBy.ASSET,
    )
    summary = query_pnl_report_summary(database=database, filter_query=filter_query)

    assert (
        FVal(summary['totals']['taxable_pnl']) ==
        diff.old_taxable ==
        FVal(realized_pnl['total_realized_pnl']) ==
        expected_taxable
    )
    assert (
        FVal(summary['totals']['taxfree_pnl']) ==
        diff.old_free ==
        FVal(realized_pnl['total_taxfree_pnl']) ==
        expected_free
    )
    assert summary['unruled_events_count'] == 0 == realized_pnl['num_unruled_events']

    keys: tuple[str, ...] = ('realized_pnl', 'taxfree_pnl', 'num_unpriced_events')
    if exact_events_and_basis:
        keys = (*keys, 'basis_removed', 'num_events')
    summary_by_asset = {
        row['key']: {k: row[k] for k in keys}
        for row in summary['breakdowns']['by_asset']
    }
    realized_by_asset = {
        row['group_key']: {k: row[k] for k in keys}
        for row in realized_pnl['breakdown']
    }
    if exact_events_and_basis:
        assert summary_by_asset == realized_by_asset
    else:
        for asset_key, summary_row in summary_by_asset.items():
            assert realized_by_asset[asset_key] == summary_row
        for asset_key, realized_row in realized_by_asset.items():
            if asset_key not in summary_by_asset:
                assert realized_row == {
                    'realized_pnl': '0',
                    'taxfree_pnl': '0',
                    'num_unpriced_events': 0,
                }
    return summary, realized_pnl


def test_pnl_report_summary_correctness_parity(database: DBHandler) -> None:
    """`query_pnl_report_summary` matches legacy Accountant and `query_realized_pnl` while
    excluding non-taxable spends, bounding open data issues by `to_ts`, and resolving non-TRADE
    swap companion legs and ETH2 rewards without false unruled counts."""
    start_ts, end_ts = _shappela(0), _shappela(1000)
    t_buy, t_swap, t_donate, t_wrap, t_wd = (
        _shappela(10), _shappela(100), _shappela(200), _shappela(300), _shappela(400),
    )
    wrap_tx = make_evm_tx_hash()
    summary, realized_pnl = _run_and_assert_parity(
        database,
        scenario_id='report_summary_correctness_parity',
        start_ts=start_ts,
        end_ts=end_ts,
        settings={
            'include_fees_in_cost_basis': True,
            'eth_staking_taxable_after_withdrawal_enabled': False,
        },
        rules=[
            RuleSpec(HistoryEventType.RECEIVE, taxable=False),
            RuleSpec(
                HistoryEventType.TRADE,
                HistoryEventSubType.SPEND,
                accounting_treatment=TxAccountingTreatment.SWAP,
            ),
            RuleSpec(HistoryEventType.SPEND, HistoryEventSubType.DONATE, taxable=False),
            RuleSpec(
                HistoryEventType.DEPOSIT,
                HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                accounting_treatment=TxAccountingTreatment.SWAP,
            ),
        ],
        events=[
            evm_event(at=t_buy, amount='3', event_type=HistoryEventType.RECEIVE),
            *swap_group(
                at=t_swap,
                group_id=None,
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '1500'),
                fee=(A_ETH, '0.1'),
            ),
            evm_event(
                at=t_donate,
                amount='0.5',
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.DONATE,
            ),
            evm_event(
                at=t_wrap,
                amount='1',
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                tx_ref=wrap_tx,
                sequence_index=0,
            ),
            evm_event(
                at=t_wrap,
                amount='1500',
                asset=A_DAI,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                tx_ref=wrap_tx,
                sequence_index=1,
            ),
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=ts_sec_to_ms(t_wd),
                amount=FVal('0.2'),
                withdrawal_address=DEFAULT_EVM_ADDRESS,
                is_exit=False,
            ),
        ],
        prices={
            (A_ETH, t_buy): Price(FVal(1000)),
            (A_ETH, t_swap): Price(FVal(1500)),
            (A_DAI, t_swap): Price(FVal(1)),
            (A_ETH, t_donate): Price(FVal(1500)),
            (A_ETH, t_wrap): Price(FVal(1500)),
            (A_DAI, t_wrap): Price(FVal(1)),
            (A_ETH, t_wd): Price(FVal(1500)),
        },
        expected_taxable=FVal(1000),
        expected_free=ZERO,
        post_parity_hook=lambda db: insert_data_issue(
            database=db,
            kind=IssueKind.REBASING_TOKEN,
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            asset=A_ETH.identifier,
            ts_start=Timestamp(end_ts + 100),
        ),
    )
    assert summary['totals']['num_events'] == 2
    assert summary['totals']['proceeds'] == '3000'
    assert summary['totals']['basis_removed'] == '2000'
    assert (
        summary['health']['open_data_issues']['total'] ==
        0 ==
        realized_pnl['report_readiness']['open_issues_count']
    )


@pytest.mark.parametrize('taxable_after_withdrawal', [True, False])
def test_pnl_report_summary_unpriced_eth2_slashing_parity(
        database: DBHandler,
        taxable_after_withdrawal: bool,
) -> None:
    """Unpriced ETH2 slashing exits exclude moved principal lots and basis from
    `query_pnl_report_summary` whether staking withdrawals are taxable or not."""
    start_ts, end_ts = _shappela(0), _shappela(1000)
    t_buy, t_dep, t_exit = _shappela(10), _shappela(20), _shappela(200)
    expected_events = 1 if taxable_after_withdrawal else 0
    summary, realized_pnl = _run_and_assert_parity(
        database,
        scenario_id=f'report_summary_unpriced_eth2_slashing_{taxable_after_withdrawal}',
        start_ts=start_ts,
        end_ts=end_ts,
        settings={'eth_staking_taxable_after_withdrawal_enabled': taxable_after_withdrawal},
        rules=[RuleSpec(HistoryEventType.RECEIVE, taxable=False)],
        events=[
            evm_event(at=t_buy, amount=MIN_EFFECTIVE_BALANCE, event_type=HistoryEventType.RECEIVE),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(),
                validator_index=42,
                sequence_index=0,
                timestamp=ts_sec_to_ms(t_dep),
                amount=MIN_EFFECTIVE_BALANCE,
                depositor=DEFAULT_EVM_ADDRESS,
            ),
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=ts_sec_to_ms(t_exit),
                amount=FVal('30'),
                withdrawal_address=DEFAULT_EVM_ADDRESS,
                is_exit=True,
            ),
        ],
        prices={
            (A_ETH, t_buy): Price(FVal(1000)),
            (A_ETH, t_dep): Price(FVal(1000)),
        },
        expected_taxable=ZERO,
        expected_free=ZERO,
        expected_unpriced=expected_events,
        expected_old_missing_prices=1,
        check_remaining_lots=False,
        remaining_lots_reason=(
            'Legacy skips unpriced slashing exit while new pipeline consumes the 2 lost ETH lots'
        ),
    )
    assert summary['totals']['proceeds'] == '0'
    assert summary['totals']['num_events'] == expected_events
    assert summary['totals']['basis_removed'] == ('2000' if taxable_after_withdrawal else '0')
    assert summary['totals']['lots_consumed_count'] == expected_events
    assert (
        summary['totals']['num_unpriced_events'] ==
        expected_events ==
        realized_pnl['num_unpriced_events']
    )


@pytest.mark.parametrize(('method', 'expected_taxable', 'expected_fees_pnl'), [
    (CostBasisMethod.LIFO, FVal('900'), FVal('-100')),
    (CostBasisMethod.ACB, FVal('1350'), FVal('-150')),
])
def test_pnl_report_summary_methods_taxfree_fees_and_eth2_rewards_parity(
        database: DBHandler,
        method: CostBasisMethod,
        expected_taxable: FVal,
        expected_fees_pnl: FVal,
) -> None:
    """`query_pnl_report_summary` matches legacy Accountant and `query_realized_pnl` (including
    per-asset breakdowns) under non-FIFO methods (`LIFO`/`ACB`) with tax-free long-term gains,
    deductible fees (`include_fees_in_cost_basis=False`), and taxable ETH2 rewards."""
    start_ts, end_ts = _shappela(0), _shappela(1000)
    t_btc_lt = Timestamp(SHAPPELA_TIMESTAMP - YEAR_IN_SECONDS - 1000)
    t_buy1, t_buy2, t_swap, t_btc_sell, t_wd = (
        _shappela(10), _shappela(20), _shappela(100), _shappela(200), _shappela(300),
    )
    summary, _ = _run_and_assert_parity(
        database,
        scenario_id=f'report_summary_parity_{method.value}',
        start_ts=start_ts,
        end_ts=end_ts,
        method=method,
        settings={
            'taxfree_after_period': YEAR_IN_SECONDS,
            'include_fees_in_cost_basis': False,
            'eth_staking_taxable_after_withdrawal_enabled': True,
        },
        rules=[
            RuleSpec(HistoryEventType.RECEIVE, taxable=False),
            RuleSpec(HistoryEventType.SPEND),
            RuleSpec(
                HistoryEventType.TRADE,
                HistoryEventSubType.SPEND,
                accounting_treatment=TxAccountingTreatment.SWAP,
            ),
            RuleSpec(
                HistoryEventType.TRADE,
                HistoryEventSubType.FEE,
                count_entire_amount_spend=True,
            ),
        ],
        events=[
            evm_event(at=t_btc_lt, asset=A_BTC, amount='1', event_type=HistoryEventType.RECEIVE),
            evm_event(at=t_buy1, amount='1', event_type=HistoryEventType.RECEIVE),
            evm_event(at=t_buy2, amount='1', event_type=HistoryEventType.RECEIVE),
            *swap_group(
                at=t_swap,
                group_id=None,
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_DAI, '2500'),
                fee=(A_ETH, '0.1'),
            ),
            evm_event(at=t_btc_sell, asset=A_BTC, amount='1', event_type=HistoryEventType.SPEND),
            EthWithdrawalEvent(
                validator_index=42,
                timestamp=ts_sec_to_ms(t_wd),
                amount=FVal('0.2'),
                withdrawal_address=DEFAULT_EVM_ADDRESS,
                is_exit=False,
            ),
        ],
        prices={
            (A_BTC, t_btc_lt): Price(FVal(10_000)),
            (A_ETH, t_buy1): Price(FVal(1000)),
            (A_ETH, t_buy2): Price(FVal(2000)),
            (A_ETH, t_swap): Price(FVal(2500)),
            (A_DAI, t_swap): Price(FVal(1)),
            (A_BTC, t_btc_sell): Price(FVal(15_000)),
            (A_ETH, t_wd): Price(FVal(2500)),
        },
        expected_taxable=expected_taxable,
        expected_free=FVal(5000),
        exact_events_and_basis=True,
    )
    assert summary['method'] == str(method)
    assert FVal(summary['totals']['fees_taxable_pnl']) == expected_fees_pnl
    assert summary['totals']['income_taxable_pnl'] == '500'
    assert summary['totals']['taxfree_lots_count'] == 1
