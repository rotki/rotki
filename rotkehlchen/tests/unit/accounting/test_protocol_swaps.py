from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.ethereum.modules.digixdao.constants import A_DGD, CPT_DIGIXDAO
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.constants.assets import A_DAI, A_ETH
from rotkehlchen.db.accounting_rules import DBAccountingRules, query_missing_accounting_rules
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_nontaxable_receive_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

_BUY: Final = Timestamp(1700000000)
_SWAP: Final = Timestamp(1700100000)


@pytest.mark.parametrize(('tagged', 'same_owner', 'override'), [
    (True, True, False), (False, True, False), (True, False, False), (True, True, True),
])
def test_compound_liquidation(
        database: DBHandler,
        tagged: bool,
        same_owner: bool,
        override: bool,
) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.PAYBACK_DEBT, CPT_COMPOUND,
        taxable=False, count_cost_basis_pnl=False,
    )
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.LIQUIDATE, CPT_COMPOUND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    tx_ref = make_evm_tx_hash()
    spend = make_evm_event(
        _SWAP, HistoryEventType.SPEND, event_subtype=HistoryEventSubType.PAYBACK_DEBT,
        counterparty=CPT_COMPOUND, tx_ref=tx_ref,
    )
    if tagged:
        spend.extra_data = {'in_liquidation': True}
    prices = {(A_ETH, _BUY): 100, (A_ETH, _SWAP): 150, (A_DAI, _SWAP): 1}
    receipt = make_evm_event(
        _SWAP, HistoryEventType.RECEIVE, amount='160', asset=A_DAI, sequence_index=4,
        event_subtype=HistoryEventSubType.LIQUIDATE, counterparty=CPT_COMPOUND,
        tx_ref=tx_ref, location_label=TEST_ADDR1 if same_owner else TEST_ADDR2,
    )
    ids = run_cost_basis(database, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE), spend, receipt,
    ], price_map=prices)
    spend.identifier, receipt.identifier = ids[-2:]
    if override:
        add_accounting_rule(
            database, HistoryEventType.RECEIVE, HistoryEventSubType.LIQUIDATE, CPT_COMPOUND,
            event_ids=[ids[-1]], taxable=True,
        )
        run_cost_basis(database, price_map=prices)

    paired = tagged and same_owner and not override
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == ('50' if paired else '160' if override else '0')
    assert summary['unruled_events_count'] == int(not paired and not override)
    expected = (
        EventAccountingRuleStatus.PROCESSED if paired else
        EventAccountingRuleStatus.HAS_RULE if override else EventAccountingRuleStatus.NOT_PROCESSED
    )
    assert query_missing_accounting_rules(database, [receipt]) == [expected]
    assert query_missing_accounting_rules(database, [spend, receipt]) == [
        EventAccountingRuleStatus.HAS_RULE, expected,
    ]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_per_unit FROM event_cost_basis WHERE event_identifier=?', (ids[-1],),
        ).fetchone() == ('0.9375' if paired else '1',)


@pytest.mark.parametrize('redeemed', [True, False])
def test_digixdao_burn(database: DBHandler, redeemed: bool) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.BURN, CPT_DIGIXDAO,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REFUND)
    tx_ref = make_evm_tx_hash()
    run_cost_basis(database, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_DGD),
        make_evm_event(
            _SWAP, HistoryEventType.SPEND, asset=A_DGD, counterparty=CPT_DIGIXDAO,
            event_subtype=HistoryEventSubType.BURN, tx_ref=tx_ref,
        ),
        make_evm_event(
            _SWAP, HistoryEventType.RECEIVE, tx_ref=tx_ref, sequence_index=1,
            event_subtype=HistoryEventSubType.REFUND,
            counterparty=CPT_DIGIXDAO if redeemed else None,
        ),
    ], price_map={(A_DGD, _BUY): 100, (A_DGD, _SWAP): 150, (A_ETH, _SWAP): 150})
    with database.conn.read_ctx() as cursor:
        assert list(cursor.execute(
            'SELECT realized_pnl FROM event_cost_basis WHERE timestamp=? ORDER BY sequence_index',
            (_SWAP * 1000,),
        )) == ([('50',), (None,)] if redeemed else [('0',), ('150',)])


@pytest.mark.parametrize('event_specific', [True, False])
@pytest.mark.parametrize('taxable', [True, False])
def test_digixdao_explicit_refund_rule(
        database: DBHandler,
        event_specific: bool,
        taxable: bool,
) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.BURN, CPT_DIGIXDAO,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(database, HistoryEventType.RECEIVE, HistoryEventSubType.REFUND)
    tx_ref = make_evm_tx_hash()
    refund = make_evm_event(
        _SWAP, HistoryEventType.RECEIVE, tx_ref=tx_ref, sequence_index=1,
        event_subtype=HistoryEventSubType.REFUND, counterparty=CPT_DIGIXDAO,
    )
    prices = {(A_DGD, _BUY): 100, (A_DGD, _SWAP): 150, (A_ETH, _SWAP): 160}
    ids = run_cost_basis(database, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE, asset=A_DGD),
        make_evm_event(
            _SWAP, HistoryEventType.SPEND, asset=A_DGD, counterparty=CPT_DIGIXDAO,
            event_subtype=HistoryEventSubType.BURN, tx_ref=tx_ref,
        ),
        refund,
    ], price_map=prices)
    refund.identifier = ids[-1]
    rule_id = add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REFUND, CPT_DIGIXDAO,
        taxable=taxable, event_ids=[ids[-1]] if event_specific else None,
    )
    run_cost_basis(database, price_map=prices)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == ('160' if taxable else '0')
    assert summary['health']['open_data_issues']['by_kind'] == {'incomplete_swap': 1}
    assert query_missing_accounting_rules(database, [refund]) == [
        EventAccountingRuleStatus.HAS_RULE,
    ]
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_per_unit FROM event_cost_basis WHERE event_identifier=?', (ids[-1],),
        ).fetchone() == ('160',)

    DBAccountingRules(database).remove_accounting_rule(rule_id)
    database.invalidate_rule_status_cache()  # The API invalidates it after the DB write.
    run_cost_basis(database, price_map=prices)
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '50'
    assert summary['health']['open_data_issues']['total'] == 0
    assert query_missing_accounting_rules(database, [refund]) == [
        EventAccountingRuleStatus.PROCESSED,
    ]


def test_other_unmatched_burn_keeps_custom_treatment(database: DBHandler) -> None:
    add_nontaxable_receive_rule(database)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.BURN,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    run_cost_basis(database, [
        make_evm_event(_BUY, HistoryEventType.RECEIVE),
        make_evm_event(_SWAP, HistoryEventType.SPEND, event_subtype=HistoryEventSubType.BURN),
    ], price_map={(A_ETH, _BUY): 100, (A_ETH, _SWAP): 150})
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '50'
