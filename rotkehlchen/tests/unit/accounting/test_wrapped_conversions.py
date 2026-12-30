"""Conversions under the published rules, across every cost basis method."""
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from rotkehlchen.accounting.cost_basis.pnl import query_realized_pnl
from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
from rotkehlchen.assets.asset import Asset, UnderlyingToken
from rotkehlchen.assets.receipt_tokens import BALANCE_ACCRUING_PROTOCOLS
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_3CRV, A_DAI, A_ETH, A_EUR, A_STETH, A_USDC, A_WETH
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.updates import RotkiDataUpdater
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.fixtures.accounting import _ensure_accounting_rules, _read_rules_from_file
from rotkehlchen.tests.fixtures.france import AUGUST, FEBRUARY, JANUARY, MARCH
from rotkehlchen.tests.unit.test_cost_basis_materialization import (
    _check_cost_basis_on_login_or_restore,
    _rows,
    _rows_by_id,
    _spend_row,
)
from rotkehlchen.tests.unit.test_wrapped_redemptions import _default_rules
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.wrapped import AWETH, reserve_events
from rotkehlchen.types import ChainID, CostBasisMethod, TokenKind

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


@pytest.fixture(name='wrapped_updates', scope='session')
def fixture_wrapped_updates() -> list[tuple[int, list[dict[str, Any]]]]:
    """The common fixture stops at v5. The published cash-leg transfers arrived in v10."""
    return [
        (version, _read_rules_from_file(_ensure_accounting_rules(version)))
        for version in range(1, 13)
    ]


@pytest.fixture
def published_rules(
        database: DBHandler,
        wrapped_updates: list[tuple[int, list[dict[str, Any]]]],
) -> None:
    updater = RotkiDataUpdater(msg_aggregator=database.msg_aggregator, user_db=database)
    for version, data in wrapped_updates:
        if wrapped := [
            rule for rule in data if 'wrapped' in rule['event_subtype'] and
            rule['counterparty'] in (None, CPT_WETH, CPT_AAVE_V2, CPT_CURVE)
        ]:
            updater.update_accounting_rules(data=wrapped, version=version)
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )


@pytest.mark.parametrize('protocol', [CPT_WETH, CPT_AAVE_V2])
def test_synthetic_wrapper_rules(database: DBHandler, protocol: str) -> None:
    """The synthetic vault fixture relies on a generic burn for both protocols."""
    _default_rules(database, protocol)
    info = CostBasisRules(database).resolve_info(
        None, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
    )
    assert info is not None and info.event_key[2] is None
    assert info.rule.accounting_treatment is None


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('protocol', [CPT_WETH, CPT_AAVE_V2])
def test_published_wrapper_rules(database: DBHandler, protocol: str) -> None:
    """The generic-only synthetic fixture misses the more specific, equivalent burn."""
    rules = CostBasisRules(database)
    for kind, subtype, treatment in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, True),
        (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, False),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, True),
    ):
        info = rules.resolve_info(None, kind, subtype, protocol)
        generic = rules.resolve_info(None, kind, subtype)
        assert info is not None and generic is not None
        assert info.event_key[2] == (None if treatment else protocol)
        assert info.rule.serialize_for_db() == generic.rule.serialize_for_db()
        assert info.rule.accounting_treatment == (
            TxAccountingTreatment.BASIS_TRANSFER if treatment else None
        )
        assert not info.links and not info.rule.taxable and not info.rule.count_cost_basis_pnl


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('protocol', [CPT_WETH, CPT_AAVE_V2])
@pytest.mark.parametrize('scope', ['published', 'event', 'protocol'])
def test_wrapped_conversion(
        database: DBHandler,
        method: CostBasisMethod,
        protocol: str,
        scope: str,
) -> None:
    """Two receipt-first pairs keep the purchase lot. Only newly accrued interest needs a price."""
    cash, token = (A_ETH, A_WETH) if protocol == CPT_WETH else (A_WETH, AWETH)
    deposit, mint = reserve_events(
        FEBRUARY, supply=True, asset=cash, token_asset=token, protocol=protocol,
    )
    address = token.resolve_to_evm_token().evm_address
    deposit.address = address
    mint.address = ZERO_ADDRESS if protocol == CPT_AAVE_V2 else address
    tx = make_evm_tx_hash()
    returns = []
    for i, amount in enumerate(('0.5', '0.5' if protocol == CPT_WETH else '0.7')):
        burn, receipt = reserve_events(
            MARCH, supply=False, asset=cash, token_asset=token, amount=amount,
            tx_ref=tx, protocol=protocol,
        )
        for j, leg in enumerate((receipt, burn)):
            leg.sequence_index = 2 * i + j
            leg.address = ZERO_ADDRESS if leg is burn and protocol == CPT_AAVE_V2 else address
            returns.append(leg)
    prices = {(cash, MARCH): 125} if protocol == CPT_AAVE_V2 else {}
    if scope == 'protocol':
        add_accounting_rule(
            database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, protocol,
            taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        _, purchase, _, minted = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(cash, '1')),
            deposit, mint,
        ], method=method, main_currency=A_EUR, wallet_based_cost_tracking=False)
        first, first_burn, second, _ = run_cost_basis(database, returns, prices)
        if scope == 'event':
            add_accounting_rule(
                database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
                taxable=False, count_cost_basis_pnl=False, event_ids=[first_burn],
            )
            add_accounting_rule(
                database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
                protocol, taxable=False, count_cost_basis_pnl=False, event_ids=[second],
                accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
            )
        sale, _ = run_cost_basis(database, make_swap_events(
            AUGUST, spend=(cash, '1' if protocol == CPT_WETH else '1.2'), receive=(A_EUR, '200'),
        ), prices)
    rows = _rows_by_id(database, 'lot_created_id, basis_source, realized_pnl')
    assert rows[minted][:2] == rows[first][:2] == (str(purchase), 'transfer_in')
    if protocol == CPT_WETH:
        assert rows[second][:2] == rows[first][:2]
    else:
        assert FVal(rows[second][2]) == 25
    _, gain, basis, remaining = _spend_row(database, str(sale))
    assert basis.is_close(100 if protocol == CPT_WETH else 125)
    assert (basis + gain).is_close(200) and remaining == 0
    expected = _rows(database)
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert _rows(database) == expected


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('conflict', [
    'wallet', 'amount', 'reserve', 'duplicate', 'wrap', 'wrong mint', 'duplicate mint',
])
def test_conflicting_conversion(
        database: DBHandler,
        method: CostBasisMethod,
        conflict: str,
) -> None:
    """Conflicting legs cannot consume an unrelated reserve, even under a transfer rule."""
    if conflict in ('wrong mint', 'duplicate mint'):
        legs = reserve_events(MARCH, supply=True)
        if conflict == 'wrong mint':
            legs[1].amount = FVal('1.2')
        else:
            legs.append(reserve_events(
                MARCH, supply=True, tx_ref=legs[0].tx_ref, sequence_start=1,
            )[1])
    elif conflict == 'wrap':
        legs = reserve_events(
            MARCH, supply=True, asset=A_ETH, token_asset=A_USDC, protocol=CPT_WETH,
        )
    else:
        legs = reserve_events(MARCH, supply=False)
        if conflict == 'wallet':
            legs[1].location_label = TEST_ADDR2
        elif conflict == 'amount':
            legs[1].amount = FVal('1.2')
        elif conflict == 'reserve':
            legs[1].asset = A_DAI
        else:
            legs.append(make_evm_event(
                MARCH, HistoryEventType.WITHDRAWAL, '1', HistoryEventSubType.REDEEM_WRAPPED,
                asset=A_WETH, counterparty=CPT_AAVE_V2, tx_ref=legs[0].tx_ref, sequence_index=2,
            ))
    ids = run_cost_basis(database, legs, method=method, main_currency=A_EUR)
    issues = DataIssuesManager(database).list_issues(
        DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
    )
    assert len(issues) == 1
    assert issues[0].payload['event_identifiers'] == ids
    assert _rows(database) == []


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('transfer_burn', [False, True])
def test_curve_conversion(
        database: DBHandler,
        method: CostBasisMethod,
        transfer_burn: bool,
) -> None:
    """Carry both payouts only while every effective rule allows the transfer."""
    if transfer_burn:
        DBAccountingRules(database).add_accounting_rule(
            event_type=HistoryEventType.SPEND, event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            counterparty=CPT_CURVE, links={}, force_update=True,
            rule=BaseEventSettings(False, False, False, TxAccountingTreatment.BASIS_TRANSFER),
        )
    tx = make_evm_tx_hash()
    prices = {(A_DAI, MARCH): 2, (A_USDC, MARCH): 2}
    _, purchase, _, dai, usdc = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '200'), receive=(A_3CRV, '100')),
        make_evm_event(
            MARCH, HistoryEventType.SPEND, '100', HistoryEventSubType.RETURN_WRAPPED,
            asset=A_3CRV, counterparty=CPT_CURVE, tx_ref=tx,
        ),
        *(make_evm_event(
            MARCH, HistoryEventType.WITHDRAWAL, '100', HistoryEventSubType.REDEEM_WRAPPED,
            asset=asset, counterparty=CPT_CURVE, tx_ref=tx, sequence_index=i,
        ) for i, asset in enumerate((A_DAI, A_USDC), start=1)),
    ], prices, method=method, main_currency=A_EUR, auto_create_profit_events=False)
    expected = _rows(database)
    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, CPT_CURVE,
        taxable=False, count_cost_basis_pnl=False, event_ids=[usdc],
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    run_cost_basis(database, price_map=prices)
    assert _rows(database) == expected
    rows = _rows_by_id(database, 'lot_created_id, basis_source, basis_per_unit')
    assert rows[dai] == rows[usdc] == (str(purchase), 'transfer_in', '1')

    add_accounting_rule(
        database, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, CPT_CURVE,
        taxable=True, count_cost_basis_pnl=False, event_ids=[dai],
    )
    run_cost_basis(database, price_map=prices)
    assert _rows_by_id(database, 'realized_pnl')[dai] == ('200',)


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('action', ['wrap', 'unwrap', 'beneficiary'])
def test_taxable_wrapper_override(
        database: DBHandler,
        method: CostBasisMethod,
        action: str,
) -> None:
    """A taxable receipt cannot be claimed by the other leg's transfer default."""
    if action == 'beneficiary':
        outgoing, incoming = reserve_events(MARCH, supply=True)
        incoming.event_subtype = HistoryEventSubType.NONE
        incoming.counterparty = None
        incoming.address = ZERO_ADDRESS
        incoming.location_label = TEST_ADDR2
    else:
        outgoing, incoming = reserve_events(
            MARCH, supply=action == 'wrap', asset=A_ETH, token_asset=A_WETH, protocol=CPT_WETH,
        )
    prices = {(outgoing.asset, MARCH): 125, (incoming.asset, MARCH): 125}
    *_, receipt = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(outgoing.asset, '1')),
        outgoing, incoming,
    ], prices, method=method, main_currency=A_EUR)
    add_accounting_rule(
        database, incoming.event_type, incoming.event_subtype, incoming.counterparty,
        taxable=True, count_cost_basis_pnl=False, event_ids=[receipt],
    )
    run_cost_basis(database, price_map=prices)
    rows = _rows_by_id(database, 'basis_source, basis_per_unit, realized_pnl')
    assert rows[receipt] == ('price_oracle', '125', '125')


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('paired', [True, False])
@pytest.mark.parametrize('separate_by', ['wallet', 'protocol'])
def test_independent_principal(
        database: DBHandler,
        method: CostBasisMethod,
        paired: bool,
        separate_by: str,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interest on one position must leave the other intact, even in a pooled book."""
    other_wallet = separate_by == 'wallet'
    if other_wallet:
        protocol, token = CPT_AAVE_V2, AWETH
    else:
        protocol = 'test-lender'
        monkeypatch.setitem(BALANCE_ACCRUING_PROTOCOLS, protocol, {})
        token = get_or_create_evm_token(
            userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
            symbol='tWETH', name='Test WETH receipt', decimals=18, protocol=protocol,
            underlying_tokens=[UnderlyingToken(
                address=A_WETH.resolve_to_evm_token().evm_address,
                token_kind=TokenKind.ERC20, weight=ONE,
            )],
        )
    supply, redeem = make_evm_tx_hash(), make_evm_tx_hash()
    prices = {(A_WETH, MARCH): 125}
    with patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1):
        run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *make_swap_events(
                JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2 if other_wallet else TEST_ADDR1,
            ),
            *reserve_events(FEBRUARY, supply=True, tx_ref=supply, second_wallet=other_wallet),
            *reserve_events(
                FEBRUARY, supply=True, paired=paired, token_asset=token, protocol=protocol,
                tx_ref=supply, sequence_start=2,
            ),
        ], method=method, main_currency=A_EUR, wallet_based_cost_tracking=False)
        *_, first, _, second = run_cost_basis(database, [
            *reserve_events(
                MARCH, supply=False, paired=paired or other_wallet, token_asset=token,
                protocol=protocol, tx_ref=redeem, amount='1.2',
            ),
            *reserve_events(
                MARCH, supply=False, tx_ref=redeem, second_wallet=other_wallet, sequence_start=2,
            ),
        ], prices)
    rows = _rows_by_id(database, 'basis_source, basis_per_unit, realized_pnl')
    assert FVal(rows[first][2]) == 25
    assert rows[second][:2] == ('transfer_in', '100')
    expected = _rows(database)
    with database.user_write() as cursor:
        database.wipe_cost_basis(cursor)
    run_cost_basis(database, price_map=prices)
    assert _rows(database) == expected


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('contract_known', [True, False])
def test_supply_without_underlying(
        database: DBHandler,
        method: CostBasisMethod,
        contract_known: bool,
) -> None:
    """A plain aSTETH mint is evidence against an implicit claim, even without metadata."""
    token = Asset('eip155:1/erc20:0x1982b2F5814301d4e9a8b0201555376e62F82428')
    deposit, mint = reserve_events(FEBRUARY, supply=True, asset=A_STETH, token_asset=token)
    deposit.address = token.resolve_to_evm_token().evm_address if contract_known else None
    mint.event_subtype = HistoryEventSubType.NONE
    mint.counterparty = None
    mint.address = ZERO_ADDRESS
    prices = {(A_STETH, FEBRUARY): 125, (token, FEBRUARY): 125}
    _, purchase, payment, receipt = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_STETH, '1')),
        deposit, mint,
    ], prices, method=method, main_currency=A_EUR)
    rows = _rows_by_id(database, 'lot_created_id, basis_source, basis_per_unit')
    if not contract_known:
        issues = DataIssuesManager(database).list_issues(
            DataIssueFilters(kind=IssueKind.INCOMPLETE_SWAP),
        )
        assert len(issues) == 1 and issues[0].payload['event_identifiers'] == [payment, receipt]
        assert payment not in rows and receipt not in rows
        return

    assert rows[receipt] == (str(purchase), 'transfer_in', '100')
    sale, _ = run_cost_basis(database, make_swap_events(
        AUGUST, spend=(token, '1'), receive=(A_EUR, '200'),
    ), prices)
    assert _spend_row(database, str(sale))[1] == 100


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('protocol', [CPT_WETH, CPT_AAVE_V2])
def test_taxable_supply_override(
        database: DBHandler,
        method: CostBasisMethod,
        protocol: str,
) -> None:
    """A taxable payment takes precedence over its retained transfer treatment."""
    cash, token = (A_ETH, A_WETH) if protocol == CPT_WETH else (A_WETH, AWETH)
    prices = {(cash, MARCH): 125, (token, MARCH): 125}
    _, _, deposit, mint = run_cost_basis(database, [
        *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(cash, '1')),
        *reserve_events(MARCH, supply=True, asset=cash, token_asset=token, protocol=protocol),
    ], prices, method=method, main_currency=A_EUR)
    add_accounting_rule(
        database, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, protocol,
        taxable=True, count_cost_basis_pnl=True, event_ids=[deposit],
        accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
    )
    run_cost_basis(database, price_map=prices)
    assert _spend_row(database, str(deposit))[1] == 25
    assert _rows_by_id(database, 'basis_per_unit')[mint] == ('125',)


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('method', list(CostBasisMethod))
@pytest.mark.parametrize('fee', [False, True])
def test_taxable_redemption_swap(database: DBHandler, method: CostBasisMethod, fee: bool) -> None:
    """A taxable principal swap must still realize the interest exactly once."""
    prices = {(A_WETH, MARCH): 125, (AWETH, MARCH): 125}
    redemption = reserve_events(MARCH, supply=False, amount='1.2')
    if fee:
        redemption.append(make_evm_event(
            MARCH, HistoryEventType.SPEND, '6', HistoryEventSubType.FEE, asset=A_EUR,
            tx_ref=redemption[0].tx_ref, sequence_index=2,
        ))
    run_cost_basis(
        database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(FEBRUARY, supply=True),
        ], method=method, main_currency=A_EUR,
        include_crypto2crypto=True, include_fees_in_cost_basis=True,
    )
    burn, receipt, *_ = run_cost_basis(database, redemption, prices)
    add_accounting_rule(
        database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, CPT_AAVE_V2,
        taxable=True, count_cost_basis_pnl=True, event_ids=[burn],
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    sale, _ = run_cost_basis(database, make_swap_events(
        AUGUST, spend=(A_WETH, '1.2'), receive=(A_EUR, '200'),
    ), prices)
    rows = _rows_by_id(database, 'realized_pnl')
    assert FVal(rows[receipt][0]) == 25
    deferred = method == CostBasisMethod.FRANCE
    disposal_fee = 3 if fee and method == CostBasisMethod.UK else 0
    assert FVal(rows[burn][0]) == (0 if deferred else 25 - disposal_fee)
    assert FVal(rows[sale][0]) == (75 if deferred else 44 + disposal_fee if fee else 50)
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert FVal(report['total_realized_pnl']) == (94 if fee and not deferred else 100)


@pytest.mark.usefixtures('published_rules')
@pytest.mark.parametrize('via_backup', [False, True], ids=['login', 'backup_restore'])
def test_wrapped_upgrade_without_new_events(database: DBHandler, via_backup: bool) -> None:
    """Old WETH sales need recalculation even when replay has no stale events to process."""
    database.invalidate_outdated_cost_basis()
    prices = {(A_ETH, MARCH): 125}
    with patch(
        'rotkehlchen.tasks.cost_basis._CostBasisPass._carry_conversion', return_value=False,
    ):
        *_, sale, _ = run_cost_basis(database, [
            *make_swap_events(JANUARY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
            *reserve_events(
                MARCH, supply=False, protocol=CPT_WETH, asset=A_ETH, token_asset=A_WETH,
            ),
            *make_swap_events(AUGUST, spend=(A_ETH, '1'), receive=(A_EUR, '200')),
        ], prices, method=CostBasisMethod.FIFO, main_currency=A_EUR)
    assert _spend_row(database, str(sale))[1] == 75
    with database.conn.write_ctx() as cursor:
        cursor.execute(
            'DELETE FROM key_value_cache WHERE name=?',
            (DBCacheStatic.WRAPPED_CONVERSIONS_MIGRATION_TS.value,),
        )
        if via_backup:
            cursor.execute('DELETE FROM cost_basis_checkpoints')
        else:
            cursor.execute(
                "UPDATE cost_basis_checkpoints SET state=json_remove(state,'$.receipt_positions')",
            )
    _check_cost_basis_on_login_or_restore(database, via_backup)
    run_cost_basis(database, price_map=prices)
    assert _spend_row(database, str(sale))[1] == 100
    database.invalidate_outdated_cost_basis()
    assert _spend_row(database, str(sale))[1] == 100
