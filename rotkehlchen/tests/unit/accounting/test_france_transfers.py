"""Transfer principal and open portfolio balances under the French cost basis method."""
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.accounting.cost_basis import matched_transfers
from rotkehlchen.accounting.cost_basis.france import FrancePortfolio
from rotkehlchen.accounting.cost_basis.french_bridges import bridge_route_matches_events
from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.matched_transfers import asset_movement_transit_bucket
from rotkehlchen.accounting.cost_basis.pnl import query_events_cost_basis, query_realized_pnl
from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.chain.ethereum.oracles.constants import A_BASE_USDC
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.across.constants import CPT_ACROSS
from rotkehlchen.chain.evm.decoding.cctp.constants import CPT_CCTP
from rotkehlchen.chain.evm.decoding.lifi.constants import CPT_LIFI
from rotkehlchen.chain.evm.decoding.relay.constants import CPT_RELAY
from rotkehlchen.chain.evm.decoding.utils import set_bridge_extra_data
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_BTC, A_ETH, A_EUR, A_KFEE, A_USD, A_USDC, A_WETH
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import create_asset_movement_with_fee
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE, LOCATION_KRAKEN
from rotkehlchen.tasks.bridges import (
    get_event_bridge_data,
    match_bridge_transactions,
    update_bridge_matched_event,
)
from rotkehlchen.tasks.events import TIMESTAMP_TOLERANCE, update_asset_movement_matched_event
from rotkehlchen.tasks.historical_balances import Bucket, _detect_unmatched_bridge_issues
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.wrapped import AWETH, reserve_events
from rotkehlchen.types import AssetAmount, ChainID, CostBasisMethod, Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

BUY: Final = Timestamp(1704067200)
SEND: Final = Timestamp(1706745580)
ARRIVE: Final = Timestamp(SEND + 45)
SELL: Final = Timestamp(ARRIVE + 1)


@pytest.fixture(autouse=True)
def french_accounting(database: DBHandler) -> None:
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    run_cost_basis(database, method=CostBasisMethod.FRANCE, main_currency=A_EUR)


@pytest.mark.parametrize('with_fee', [False, True])
def test_french_matched_withdrawal_fee(database: DBHandler, with_fee: bool) -> None:
    """Only the net withdrawal has a matching receipt. Its fee is spent on Kraken."""
    movement = create_asset_movement_with_fee(
        timestamp=TimestampMS(SEND * 1000), location=LOCATION_KRAKEN, location_label='Kraken',
        event_subtype=HistoryEventSubType.SPEND, asset=A_ETH, amount=ONE,
        fee=AssetAmount(A_ETH, FVal('0.01')) if with_fee else None,
    )
    receipt = make_evm_event(ARRIVE, HistoryEventType.RECEIVE)
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for event in [*movement, receipt]:
            event.identifier = events_db.add_history_event(cursor, event)
            assert event.identifier is not None
    update_asset_movement_matched_event(
        events_db=events_db, asset_movement=movement[0],
        fee_event=movement[1] if with_fee else None, matched_event=receipt, is_deposit=False,
    )
    *_, sale, _ = run_cost_basis(database, [
        *create_swap_events(
            timestamp=TimestampMS(BUY * 1000), location=LOCATION_KRAKEN, location_label='Kraken',
            group_identifier='kraken-buy',
            spend=AssetAmount(A_EUR, FVal(101 if with_fee else 100)),
            receive=AssetAmount(A_ETH, FVal('1.01') if with_fee else ONE),
        ),
        *make_swap_events(SELL, spend=(A_ETH, '1'), receive=(A_EUR, '150')),
    ], {(A_ETH, SEND): 100})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'
    assert row['basis_remaining'] == '0'
    assert row['realized_pnl'] == '50'
    realized = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert realized['report_readiness']['ready'] is True
    assert realized['total_realized_pnl'] == ('49' if with_fee else '50')


@pytest.mark.parametrize('cross_asset', [False, True])
@pytest.mark.parametrize(('receipt_first', 'sale_time'), [
    (False, SELL), (True, SELL), (True, Timestamp(SEND - 1)),
])
def test_french_exact_bridge(
        database: DBHandler,
        cross_asset: bool,
        receipt_first: bool,
        sale_time: Timestamp,
) -> None:
    """Settle the full source principal even when the receipt is timestamped first."""
    source, target, sent, received, protocol = (
        (A_USDC, A_BASE_USDC, '100', '100', CPT_CCTP) if cross_asset else
        (A_ETH, A_ETH, '1', '0.99', CPT_ACROSS)
    )
    deposit = make_evm_event(
        SEND, HistoryEventType.DEPOSIT, sent, HistoryEventSubType.BRIDGE, asset=source,
        counterparty=protocol,
    )
    withdrawal = make_evm_event(
        Timestamp(SEND - 2) if receipt_first else ARRIVE, HistoryEventType.WITHDRAWAL,
        received, HistoryEventSubType.BRIDGE, asset=target,
        location=LOCATION_BASE, location_label=TEST_ADDR2, counterparty=protocol,
    )
    for event in (deposit, withdrawal):
        set_bridge_extra_data(
            event=event, from_chain=ChainID.ETHEREUM, to_chain=ChainID.BASE, transfer_id='108927',
            from_address=TEST_ADDR1 if event is deposit else None,
            to_address=TEST_ADDR2,
        )
    prices = {(source, sale_time): '1.50' if cross_asset else '150'}
    first, second = (withdrawal, deposit) if receipt_first else (deposit, withdrawal)
    *_, first.identifier = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(source, sent)),
        first,
    ])
    # Matching the second leg invalidates the previously standalone first leg.
    old_checkpoint = first.timestamp + 1
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp=?', (old_checkpoint,),
        ).fetchone() is not None
    restored: list[TimestampMS] = []
    second.identifier, sale, _ = run_cost_basis(database, [
        second,
        *make_swap_events(
            sale_time, spend=(target, received), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], prices, on_checkpoint_restored=restored.append)
    assert restored == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT 1 FROM cost_basis_checkpoints WHERE timestamp=?', (old_checkpoint,),
        ).fetchone() is None
    with patch('rotkehlchen.tasks.historical_balances.ts_now', return_value=SELL):
        _detect_unmatched_bridge_issues(database)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'
    assert row['basis_remaining'] == '0'
    assert row['realized_pnl'] == '50'
    realized = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert realized['report_readiness']['ready'] is True
    assert realized['total_realized_pnl'] == '50'
    update_bridge_matched_event(DBHistoryEvents(database), deposit, withdrawal)
    run_cost_basis(database, price_map=prices)
    linked = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert linked['portfolio_value'] == row['portfolio_value']
    assert linked['basis_removed'] == row['basis_removed']


@pytest.mark.parametrize('conflict', ['nonce', 'chain', 'recipient', 'protocol', 'no_id'])
@pytest.mark.parametrize('receipt_first', [False, True])
def test_french_independent_bridge_receipt(
        database: DBHandler,
        conflict: str,
        receipt_first: bool,
) -> None:
    """A same-amount receipt cannot settle an unrelated transfer still in flight."""
    deposit = make_evm_event(
        SEND, HistoryEventType.DEPOSIT, event_subtype=HistoryEventSubType.BRIDGE,
        counterparty=CPT_ACROSS,
    )
    set_bridge_extra_data(
        event=deposit, from_chain=ChainID.ETHEREUM, to_chain=ChainID.BASE,
        transfer_id='1234', to_address=TEST_ADDR2,
    )
    withdrawal = make_evm_event(
        Timestamp(SEND - 1) if receipt_first else ARRIVE, HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.BRIDGE,
        location=LOCATION_BASE, location_label=TEST_ADDR2,
        counterparty=CPT_CCTP if conflict == 'protocol' else CPT_ACROSS,
    )
    set_bridge_extra_data(
        event=withdrawal,
        from_chain=ChainID.ARBITRUM_ONE if conflict == 'chain' else ChainID.ETHEREUM,
        to_chain=ChainID.BASE, to_address=TEST_ADDR1 if conflict == 'recipient' else TEST_ADDR2,
        transfer_id=None if conflict == 'no_id' else '1235' if conflict == 'nonce' else '1234',
    )
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        deposit, withdrawal,
        *make_swap_events(
            SELL, spend=(A_ETH, '1'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ])
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '300'
    assert row['basis_removed'] == row['basis_remaining'] == '50'


@pytest.mark.parametrize('ambiguous', [False, True])
def test_french_early_bridge_candidates(database: DBHandler, ambiguous: bool) -> None:
    """A receipt can settle one exact deposit. Two indistinguishable receipts settle neither."""
    withdrawals = [
        make_evm_event(
            Timestamp(SEND - 1), HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.BRIDGE, location=LOCATION_BASE,
            location_label=TEST_ADDR2, counterparty=CPT_ACROSS,
        ) for _ in range(2 if ambiguous else 1)
    ]
    deposits = [
        make_evm_event(
            SEND, HistoryEventType.DEPOSIT, event_subtype=HistoryEventSubType.BRIDGE,
            counterparty=CPT_ACROSS,
        ) for _ in range(1 if ambiguous else 2)
    ]
    for event in [*withdrawals, *deposits]:
        set_bridge_extra_data(
            event=event, from_chain=ChainID.ETHEREUM, to_chain=ChainID.BASE, transfer_id='1234',
            to_address=TEST_ADDR2 if event.event_type == HistoryEventType.DEPOSIT else None,
        )
    run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '150'), receive=(A_ETH, str(len(deposits)))),
        *withdrawals,
    ])
    *_, sale, _ = run_cost_basis(database, [
        *deposits,
        *make_swap_events(
            SELL, spend=(A_ETH, str(len(withdrawals))),
            receive=(A_EUR, '300' if ambiguous else '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ])
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == ('450' if ambiguous else '300')
    assert row['basis_removed'] == ('100' if ambiguous else '75')


def _reverse_cctp(sent: Timestamp = SEND) -> tuple[EvmEvent, EvmEvent]:
    deposit = make_evm_event(
        sent, HistoryEventType.DEPOSIT, '100', HistoryEventSubType.BRIDGE,
        asset=A_USDC, counterparty=CPT_CCTP,
    )
    receipt = make_evm_event(
        Timestamp(sent - 2), HistoryEventType.WITHDRAWAL, '100', HistoryEventSubType.BRIDGE,
        asset=A_BASE_USDC, location=LOCATION_BASE, location_label=TEST_ADDR2,
        counterparty=CPT_CCTP,
    )
    for event in (deposit, receipt):
        set_bridge_extra_data(
            event=event, from_chain=ChainID.ETHEREUM, to_chain=ChainID.BASE, transfer_id='108927',
            to_address=TEST_ADDR2,
        )
    return deposit, receipt


def _insert_bridge(
        database: DBHandler,
        deposit: EvmEvent,
        receipt: EvmEvent,
        linked: bool,
) -> None:
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for event in (deposit, receipt):
            event.identifier = history.add_history_event(cursor, event)
            assert event.identifier is not None
    if linked:
        update_bridge_matched_event(history, deposit, receipt)


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('early', [False, True])
def test_french_bridge_conversion(database: DBHandler, linked: bool, early: bool) -> None:
    """An order ID identifies a conversion even without a fixed rate between the assets."""
    deposit, receipt = _reverse_cctp()
    deposit.counterparty = CPT_LIFI
    receipt.counterparty = CPT_RELAY
    receipt.asset = A_ETH
    receipt.amount = FVal('0.05')
    if not early:
        receipt.timestamp = TimestampMS(ARRIVE * 1000)
    _insert_bridge(database, deposit, receipt, linked=False)
    if linked:
        match_bridge_transactions(database=database)
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type=?',
                (HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),),
            ).fetchall() == [(deposit.identifier, receipt.identifier)]
    sale_time = Timestamp(SEND - 1) if early else SELL
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            sale_time, spend=(A_ETH, '0.05'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, sale_time): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'
    assert row['realized_pnl'] == '50'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    assert report['total_realized_pnl'] == '50'
    *_, next_sale, _ = run_cost_basis(database, [
        *make_swap_events(Timestamp(SELL + 1), spend=(A_EUR, '200'), receive=(A_BTC, '1')),
        *make_swap_events(Timestamp(SELL + 2), spend=(A_BTC, '1'), receive=(A_EUR, '250')),
    ], {(A_USDC, Timestamp(SELL + 2)): '1.5'})
    row = query_events_cost_basis(database, [next_sale])['entries'][str(next_sale)][0]
    assert row['basis_removed'] == '200'
    assert row['realized_pnl'] == '50'


@pytest.mark.parametrize('linked', [False, True])
def test_french_bridge_recipient_checksum(database: DBHandler, linked: bool) -> None:
    """The deposit can encode the same EVM recipient without its checksum."""
    deposit, receipt = _reverse_cctp()
    assert deposit.extra_data is not None
    deposit.extra_data['bridge']['to_address'] = str(TEST_ADDR2).lower()
    _insert_bridge(database, deposit, receipt, linked)
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, SELL): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['realized_pnl'] == '50'
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(), None,
    )['report_readiness']['ready'] is True


@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('quantity', [100, 200])
@pytest.mark.parametrize('missing_price', [False, True])
def test_french_sale_before_bridge_funding(
        database: DBHandler,
        linked: bool,
        quantity: int,
        missing_price: bool,
) -> None:
    """An early receipt cannot pull a later acquisition into an unrelated BTC sale."""
    deposit, receipt = _reverse_cctp()
    receipt.timestamp = TimestampMS((SEND - 4) * 1000)
    _insert_bridge(database, deposit, receipt, linked)
    when = Timestamp(SEND - 3)
    *_, sale, _, _, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_BTC, '1')),
        *make_swap_events(when, spend=(A_BTC, '1'), receive=(A_EUR, '150')),
        *make_swap_events(
            Timestamp(SEND - 2), spend=(A_USD if missing_price else A_EUR, str(3 * quantity)),
            receive=(A_USDC, str(quantity)),
        ),
    ], {(A_BASE_USDC, when): '1.5', (A_USDC, when): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'
    assert row['realized_pnl'] == '50'
    filters = HistoryEventFilterQuery.make(to_ts=when)
    assert query_realized_pnl(database, filters, None)['report_readiness']['ready'] is True
    assert query_pnl_report_summary(database, filters)['health']['open_data_issues']['total'] == 0
    assert query_realized_pnl(
        database, HistoryEventFilterQuery.make(), None,
    )['report_readiness']['ready'] is not missing_price


@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('same_asset', [False, True])
def test_french_reverse_bridge_funding(
        database: DBHandler,
        linked: bool,
        same_asset: bool,
) -> None:
    """A source purchase between a receipt and its outbound leg funds that withdrawal."""
    deposit, receipt = _reverse_cctp()
    if same_asset:
        deposit.asset = receipt.asset = A_ETH
        deposit.counterparty = receipt.counterparty = CPT_ACROSS
        receipt.amount = FVal(99)
    _insert_bridge(database, deposit, receipt, linked)
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(
            Timestamp(SEND - 1), spend=(A_EUR, '100'), receive=(deposit.asset, '100'),
        ),
        *make_swap_events(
            SELL, spend=(receipt.asset, str(receipt.amount)), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(deposit.asset, SELL): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'
    assert row['realized_pnl'] == '50'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    assert report['total_realized_pnl'] == '50'


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
def test_french_saved_bridge_conflict(database: DBHandler) -> None:
    """The scanner may persist a link even when both legs name a different recipient."""
    deposit, receipt = _reverse_cctp()
    receipt.location_label = TEST_ADDR1
    _insert_bridge(database, deposit, receipt, linked=False)
    prices = {(A_USDC, SELL): '1.5'}
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'), location=LOCATION_BASE,
        ),
    ], prices)
    before = query_events_cost_basis(database, [sale])['entries']
    match_bridge_transactions(database)
    run_cost_basis(database, price_map=prices)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_event_links').fetchone() == (1,)
    assert query_events_cost_basis(database, [sale])['entries'] == before
    filters = HistoryEventFilterQuery.make(identifiers=[sale])
    status = query_realized_pnl(database, filters, None)['report_readiness']
    assert status['ready'] is False
    assert status['open_issues_by_kind'] == {'missing_cost_basis': 1}

    receipt.location_label = TEST_ADDR2
    with database.user_write() as cursor:
        DBHistoryEvents(database).edit_history_event(cursor, receipt, mapping_state=None)
    run_cost_basis(database, price_map=prices)
    assert query_realized_pnl(database, filters, None)['report_readiness']['ready'] is True


@pytest.mark.usefixtures('french_redemption_rules')
@pytest.mark.parametrize('linked', [False, True])
def test_french_bridge_aave_principal(database: DBHandler, linked: bool) -> None:
    """Bridging into a previously supplied reserve increases redeemable principal."""
    run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_WETH, '1')),
        *reserve_events(Timestamp(BUY + 1), supply=True),
        *make_swap_events(
            Timestamp(BUY + 2), spend=(A_EUR, '100'), receive=(A_BASE_USDC, '100'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ])
    deposit = make_evm_event(
        SEND, HistoryEventType.DEPOSIT, '100', HistoryEventSubType.BRIDGE,
        asset=A_BASE_USDC, location=LOCATION_BASE, location_label=TEST_ADDR2,
        counterparty=CPT_LIFI,
    )
    receipt = make_evm_event(
        ARRIVE, HistoryEventType.WITHDRAWAL, '1', HistoryEventSubType.BRIDGE,
        asset=AWETH, counterparty=CPT_RELAY,
    )
    for event in (deposit, receipt):
        set_bridge_extra_data(
            event, ChainID.BASE, ChainID.ETHEREUM, transfer_id='order', to_address=TEST_ADDR1,
        )
    _insert_bridge(database, deposit, receipt, linked)
    _, redemption, sale, _ = run_cost_basis(database, [
        *reserve_events(SELL, supply=False, amount='2.2'),
        *make_swap_events(Timestamp(SELL + 1), spend=(A_WETH, '2.2'), receive=(A_EUR, '330')),
    ], {(A_WETH, SELL): 125, (AWETH, Timestamp(SELL + 1)): 150})
    rows = query_events_cost_basis(database, [redemption, sale])['entries']
    assert rows[str(redemption)][0]['portfolio_cost_added'] == '25'
    sold = rows[str(sale)][0]
    assert sold['portfolio_value'] == '330'
    assert sold['realized_pnl'] == '105'
    assert sold['basis_remaining'] == '0'


@pytest.mark.usefixtures('french_redemption_rules')
def test_french_bridge_out_of_reserve(database: DBHandler) -> None:
    """A converted aToken cannot cover interest on a subsequent redemption."""
    deposit, receipt = _reverse_cctp()
    deposit.asset, deposit.amount, deposit.counterparty = AWETH, ONE, CPT_LIFI
    receipt.counterparty = CPT_RELAY
    _insert_bridge(database, deposit, receipt, linked=True)
    *_, redemption, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '200'), receive=(A_WETH, '2')),
        *reserve_events(Timestamp(BUY + 1), supply=True, amount='2'),
        *reserve_events(ARRIVE, supply=False, amount='1.2'),
        *make_swap_events(SELL, spend=(A_WETH, '1.2'), receive=(A_EUR, '180')),
    ], {(A_WETH, ARRIVE): 125, (A_BASE_USDC, SELL): '1.5'})
    rows = query_events_cost_basis(database, [redemption, sale])['entries']
    assert rows[str(redemption)][0]['portfolio_cost_added'] == '25'
    assert rows[str(sale)][0]['portfolio_value'] == '330'
    assert query_realized_pnl(database, HistoryEventFilterQuery.make(), None)[
        'report_readiness'
    ]['ready'] is True


@pytest.mark.parametrize('linked', [False, True])
def test_french_incremental_bridge_validation(database: DBHandler, linked: bool) -> None:
    """Appending independent exact pairs validates only the newly completed transfer."""
    snapshots = []
    with (
        patch.object(
            matched_transfers, '_build_validated_match',
            wraps=matched_transfers._build_validated_match,
        ) as validate,
        patch.object(
            matched_transfers, 'xxh3_128_intdigest', wraps=matched_transfers.xxh3_128_intdigest,
        ) as checksum,
    ):
        for i in range(8):
            sent = Timestamp(SEND + 5 * i)
            deposit, receipt = _reverse_cctp(sent)
            for event in (deposit, receipt):
                set_bridge_extra_data(event, ChainID.ETHEREUM, ChainID.BASE, transfer_id=str(i))
            _insert_bridge(database, deposit, receipt, linked)
            *_, sale, _ = run_cost_basis(database, [
                *make_swap_events(
                    Timestamp(sent - 3), spend=(A_EUR, '100'), receive=(A_USDC, '100'),
                ),
                *make_swap_events(
                    Timestamp(sent + 1), spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
                    location=LOCATION_BASE, location_label=TEST_ADDR2,
                ),
            ])
            row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
            assert row['basis_removed'] == '100'
            with database.conn.read_ctx() as cursor:
                snapshots.append(cursor.execute(
                    'SELECT length(CAST(value AS BLOB)) FROM key_value_cache WHERE name=?',
                    (DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT.value,),
                ).fetchone()[0])
    assert validate.call_count == checksum.call_count == 8
    assert 0 < min(snapshots) <= max(snapshots) < 100

    # A cold reader must reconstruct the persisted snapshot without the incremental index.
    with database.conn.read_ctx() as cursor:
        stored = database.get_static_cache(cursor, DBCacheStatic.COST_BASIS_MATCH_SNAPSHOT)
    assert stored is not None
    matched_transfers._MATCH_CACHE.pop(database.conn)
    run_cost_basis(database, make_swap_events(
        Timestamp(SEND + 40), spend=(A_EUR, '100'), receive=(A_ETH, '1'),
    ))
    cold = matched_transfers._MATCH_CACHE[database.conn].matches
    assert len(cold.unique) == 8
    assert cold.earliest_changed_ts(stored) is None


def test_french_reverse_bridge_partial_funding(database: DBHandler) -> None:
    """Only the top-up that funds the transfer should precede an intervening sale."""
    deposit, receipt = _reverse_cctp()
    receipt.timestamp = TimestampMS((SEND - 4) * 1000)
    when = Timestamp(SEND - 2)
    prices = {(A_USDC, when): '1.5', (A_USDC, SELL): '1.5'}
    *_, sale, _, _, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '40'), receive=(A_USDC, '40')),
        receipt,
        *make_swap_events(
            Timestamp(SEND - 3), spend=(A_EUR, '60'), receive=(A_USDC, '60'),
        ),
        *make_swap_events(
            when, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
        *make_swap_events(
            Timestamp(SEND - 1), spend=(A_EUR, '200'), receive=(A_USDC, '100'),
        ),
    ], prices)
    _, later, _ = run_cost_basis(database, [
        deposit,
        *make_swap_events(SELL, spend=(A_USDC, '100'), receive=(A_EUR, '250')),
    ], prices)
    rows = query_events_cost_basis(database, [sale, later])['entries']
    assert rows[str(sale)][0]['portfolio_value'] == '150'
    assert rows[str(sale)][0]['basis_removed'] == '100'
    assert rows[str(later)][0]['basis_removed'] == '200'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    assert report['total_realized_pnl'] == '100'


def test_french_late_bridge_collision(database: DBHandler) -> None:
    """A second receipt reopens its own transfer. Confirming the original resolves it."""
    deposit, receipt = _reverse_cctp()
    _insert_bridge(database, deposit, receipt, linked=False)
    other, arrival = _reverse_cctp(Timestamp(SELL + 10))
    for event in (other, arrival):
        set_bridge_extra_data(event, ChainID.ETHEREUM, ChainID.BASE, transfer_id='other')
    prices = {(A_USDC, SELL): '1.5'}
    _, _, sale, *_ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
        *make_swap_events(Timestamp(SELL + 1), spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        other, arrival,
    ], prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    _, duplicate = _reverse_cctp(Timestamp(SELL + 20))
    with patch.object(
        matched_transfers, '_build_validated_match',
        wraps=matched_transfers._build_validated_match,
    ) as validate:
        run_cost_basis(database, [duplicate], prices)
    validate.assert_not_called()  # The first ID is ambiguous and the second hasn't changed.
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '300'
    assert row['basis_removed'] == '50'
    update_bridge_matched_event(DBHistoryEvents(database), deposit, receipt)
    run_cost_basis(database, price_map=prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    assert row['basis_removed'] == '100'


@pytest.mark.parametrize('late_deposit', [False, True])
@pytest.mark.parametrize('sell_other', [False, True])
def test_french_sale_between_bridge_legs(
        database: DBHandler,
        late_deposit: bool,
        sell_other: bool,
) -> None:
    """A reverse-dated bridge must contribute only once to every intervening valuation."""
    deposit, receipt = _reverse_cctp()
    when = Timestamp(SEND - 1)
    prices = {(A_USDC, when): '1.5', (A_BASE_USDC, when): '1.5'}
    events = [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *(make_swap_events(
            Timestamp(BUY + 1), spend=(A_EUR, '100'), receive=(A_ETH, '1'),
        ) if sell_other else []),
        receipt,
        *make_swap_events(
            when, spend=(A_ETH, '1') if sell_other else (A_BASE_USDC, '100'),
            receive=(A_EUR, '150'), location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ]
    if late_deposit:
        *_, sale, _ = run_cost_basis(database, events, prices)
        run_cost_basis(database, [deposit], prices)
    else:
        *_, sale, _, _ = run_cost_basis(database, [*events, deposit], prices)
    with patch('rotkehlchen.tasks.historical_balances.ts_now', return_value=SELL):
        _detect_unmatched_bridge_issues(database)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == ('300' if sell_other else '150')
    assert row['basis_removed'] == '100'
    assert row['realized_pnl'] == '50'
    assert row['basis_remaining'] == ('100' if sell_other else '0')
    realized = query_realized_pnl(database, HistoryEventFilterQuery.make(to_ts=when), None)
    assert realized['report_readiness']['ready'] is True
    assert realized['total_realized_pnl'] == '50'
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_event_links').fetchone() == (0,)
    *_, next_sale, _ = run_cost_basis(database, [
        *(make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ) if sell_other else []),
        *make_swap_events(Timestamp(SELL + 1), spend=(A_EUR, '200'), receive=(A_BTC, '1')),
        *make_swap_events(Timestamp(SELL + 2), spend=(A_BTC, '1'), receive=(A_EUR, '250')),
    ])
    row = query_events_cost_basis(database, [next_sale])['entries'][str(next_sale)][0]
    assert row['basis_removed'] == '200'
    assert row['realized_pnl'] == '50'


def test_french_reverse_bridge_tax_year(database: DBHandler) -> None:
    """A January deposit changes December's sale after the receipt, never the one before."""
    new_year = Timestamp(1735689600)
    before, between = Timestamp(new_year - 3), Timestamp(new_year - 1)
    deposit, receipt = _reverse_cctp(new_year)
    prices = {(A_USDC, before): '1.5', (A_USDC, between): '1.5'}
    *_, first, _, _, second, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(Timestamp(BUY + 1), spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        *make_swap_events(before, spend=(A_ETH, '1'), receive=(A_EUR, '150')),
        receipt,
        *make_swap_events(
            between, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], prices)
    filters = HistoryEventFilterQuery.make(from_ts=BUY, to_ts=between)
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '150'
    deposit.identifier, = run_cost_basis(database, [deposit], prices)
    rows = query_events_cost_basis(database, [first, second])['entries']
    assert rows[str(first)][0]['portfolio_value'] == '300'
    assert rows[str(second)][0]['portfolio_value'] == '150'
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '100'

    history = DBHistoryEvents(database)
    for transfer_id, expected in (('unrelated', '150'), ('108927', '100')):
        set_bridge_extra_data(deposit, ChainID.ETHEREUM, ChainID.BASE, transfer_id=transfer_id)
        with database.user_write() as cursor:
            history.edit_history_event(cursor, deposit, mapping_state=None)
        run_cost_basis(database, price_map=prices)
        assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == expected

    assert history.delete_history_events_by_identifier([deposit.identifier], force_delete=True) is None  # noqa: E501
    run_cost_basis(database, price_map=prices)
    assert query_realized_pnl(database, filters, None)['total_realized_pnl'] == '150'


def test_fifo_ignores_french_bridge_inference(database: DBHandler) -> None:
    """Outside France, only user or scanner links can move basis across these chains."""
    deposit, receipt = _reverse_cctp()
    with patch(
        'rotkehlchen.accounting.cost_basis.matched_transfers.FrenchTransferIndex',
        side_effect=AssertionError('unexpected bridge scan'),
    ):
        run_cost_basis(database, [
            *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
            receipt, deposit,
        ], method=CostBasisMethod.FIFO)


@pytest.mark.parametrize('denied', ['source', 'destination'])
def test_french_denied_bridge(database: DBHandler, denied: str) -> None:
    """A manual no-match decision prevents inference on either leg."""
    deposit, receipt = _reverse_cctp()
    events_db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for event in (deposit, receipt):
            event.identifier = events_db.add_history_event(cursor, event)
        cursor.execute(
            'INSERT INTO history_event_link_ignores(event_id, link_type) VALUES(?, ?)',
            (
                deposit.identifier if denied == 'source' else receipt.identifier,
                HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
            ),
        )
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, SELL): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '300'
    assert row['basis_removed'] == '50'


def test_french_conflicting_deposits(database: DBHandler) -> None:
    """The same protocol ID on two different principals is not enough to pick one."""
    deposit, receipt = _reverse_cctp()
    other, _ = _reverse_cctp()
    other.amount = FVal(50)
    when = Timestamp(SEND - 1)
    *_, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '150'), receive=(A_USDC, '150')),
        receipt, deposit, other,
        *make_swap_events(
            when, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, when): '1.5'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '375'
    assert row['basis_removed'] == '60'


@pytest.mark.parametrize(('side', 'field'), [
    ('deposit', 'from_chain'), ('receipt', 'to_chain'), ('receipt', 'from_address'),
    ('deposit', 'account'), ('receipt', 'account'),
])
def test_french_bridge_endpoint_edit(database: DBHandler, side: str, field: str) -> None:
    """An edited account or route can contradict an otherwise exact transfer ID."""
    deposit, receipt = _reverse_cctp()
    set_bridge_extra_data(deposit, ChainID.ETHEREUM, ChainID.BASE, from_address=TEST_ADDR1)
    prices = {(A_USDC, SELL): '1.5'}
    *_, receipt.identifier, deposit.identifier, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        receipt, deposit,
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '150'
    event = deposit if side == 'deposit' else receipt
    if field == 'account':
        event.location_label = TEST_ADDR2 if side == 'deposit' else TEST_ADDR1
    else:
        assert event.extra_data is not None
        event.extra_data['bridge'][field] = (
            TEST_ADDR2 if field == 'from_address' else ChainID.ARBITRUM_ONE.serialize()
        )
    with database.user_write() as cursor:
        DBHistoryEvents(database).edit_history_event(cursor, event, mapping_state=None)
    run_cost_basis(database, price_map=prices)
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '300'
    assert row['basis_removed'] == '50'
    assert row['realized_pnl'] == '100'


@pytest.mark.parametrize('function_scope_initialize_mock_rotki_notifier', [True])
@pytest.mark.parametrize('bad_data', [['x'], 'x', 1, {'transfer_id': ['x']}])
@pytest.mark.parametrize('deposit', [False, True])
def test_french_malformed_bridge(
        database: DBHandler,
        caplog: pytest.LogCaptureFixture,
        deposit: bool,
        bad_data: object,
) -> None:
    """A malformed manual bridge must not prevent pricing the rest of the portfolio."""
    bridge = make_evm_event(
        SEND, HistoryEventType.DEPOSIT if deposit else HistoryEventType.WITHDRAWAL,
        '1', HistoryEventSubType.BRIDGE, asset=A_ETH, counterparty=CPT_ACROSS,
    )
    bridge.extra_data = {'bridge': bad_data}
    *_, event_id, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_BTC, '1')),
        *(make_swap_events(
            Timestamp(BUY + 1), spend=(A_EUR, '100'), receive=(A_ETH, '1'),
        ) if deposit else []),
        bridge,
        *make_swap_events(SELL, spend=(A_BTC, '1'), receive=(A_EUR, '150')),
    ], {(A_ETH, SELL): '150'})
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    assert row['portfolio_value'] == '300'
    assert row['realized_pnl'] == ('50' if deposit else '100')
    assert f'Ignoring invalid bridge metadata event_id={event_id}' in caplog.text
    caplog.clear()
    match_bridge_transactions(database)
    assert f'Ignoring invalid bridge metadata event_id={event_id}' in caplog.text


def test_french_unlinked_receipt_backlog(database: DBHandler) -> None:
    """Adding a receipt and spending it does not archive or replay old receipt objects."""
    serialized, deserialized = EvmEvent.serialize, EvmEvent.deserialize
    with (
        patch.object(EvmEvent, 'serialize', autospec=True, side_effect=serialized) as save,
        patch.object(EvmEvent, 'deserialize', side_effect=deserialized) as restore,
    ):
        for i in range(8):
            _, receipt = _reverse_cctp()
            receipt.timestamp = TimestampMS((SEND + i * 2) * 1000)
            set_bridge_extra_data(
                receipt, from_chain=ChainID.ETHEREUM, to_chain=ChainID.BASE, transfer_id=str(i),
            )
            run_cost_basis(database, [
                receipt,
                *make_swap_events(
                    Timestamp(SEND + i * 2 + 1), spend=(A_BASE_USDC, '100'),
                    receive=(A_EUR, '150'), location=LOCATION_BASE, location_label=TEST_ADDR2,
                ),
            ])
    assert save.call_count == restore.call_count == 0
    with database.conn.read_ctx() as cursor:
        state = cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()[0]
    assert 'france_bridge_receipts' not in state


def test_french_pending_balances(database: DBHandler) -> None:
    """Pending claims preserve capital, while duplicate transit and excluded assets do not."""
    with database.conn.read_ctx() as cursor:
        lots = BucketLots[Bucket](database.get_settings(cursor))
    portfolio = FrancePortfolio(MagicMock(lots=lots, ignored_asset_ids={'ignored'}), None)
    portfolio.capital = ONE
    empty = Bucket('ethereum', None, None, A_ETH.identifier)
    transit = asset_movement_transit_bucket('test')
    lots.obtain(transit, '1', ONE, ONE, BUY)
    lots.obtain(empty._replace(asset=A_KFEE.identifier), '2', ONE, ONE, BUY)
    lots.obtain(empty._replace(asset='ignored'), '3', ONE, ONE, BUY)
    portfolio.transit_assets[transit] = A_ETH.identifier
    assert portfolio.finish_expense(empty) == {}
    portfolio.transit_assets.clear()
    portfolio.pending_pool[4] = (A_ETH.identifier, ONE)
    assert portfolio.finish_expense(empty) == {}
    portfolio.pending_pool.clear()
    portfolio.in_transit[A_ETH.identifier] = ONE
    assert portfolio.finish_expense(empty) == {}
    portfolio.in_transit.clear()
    assert portfolio.capital == ONE
    portfolio.finish_expense(empty)
    assert portfolio.capital == ZERO


def test_french_expensing_many_positions(database: DBHandler) -> None:
    """Empty checks after final debits should stop at the first positive balance."""
    with database.conn.read_ctx() as cursor:
        lots = BucketLots[Bucket](database.get_settings(cursor))
    portfolio = FrancePortfolio(MagicMock(lots=lots, ignored_asset_ids=set()), None)
    portfolio.capital = ONE
    buckets = [Bucket('ethereum', None, None, f'asset{i}') for i in range(500)]
    for i, bucket in enumerate(buckets):
        lots.obtain(bucket, str(i), ONE, ONE, BUY)
    with patch.object(lots, 'amount_remaining', wraps=lots.amount_remaining) as lookups:
        for bucket in buckets:
            assert portfolio.capital == ONE
            lots.spend(bucket, A_ETH, ONE, SEND)
            portfolio.finish_expense(bucket)
        assert portfolio.capital == ZERO
        assert lookups.call_count <= 4 * len(buckets)


@pytest.mark.parametrize('linked', [False, True])
def test_french_partial_sale_before_bridge_topup(database: DBHandler, linked: bool) -> None:
    """Only the funded part of a reverse bridge can be sold before the top-up."""
    deposit, receipt = _reverse_cctp()
    receipt.timestamp = TimestampMS((SEND - 5) * 1000)
    _insert_bridge(database, deposit, receipt, linked)
    when = Timestamp(SEND - 4)
    _, _, first, _, _, _, last, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '40'), receive=(A_USDC, '40')),
        *make_swap_events(
            when, spend=(A_BASE_USDC, '40'), receive=(A_EUR, '60'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
        *make_swap_events(Timestamp(SEND - 2), spend=(A_EUR, '60'), receive=(A_USDC, '60')),
        *make_swap_events(
            SELL, spend=(A_BASE_USDC, '60'), receive=(A_EUR, '90'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, when): '1.5', (A_BASE_USDC, when): '1.5', (A_USDC, SELL): '1.5'})
    rows = query_events_cost_basis(database, [first, last])['entries']
    assert rows[str(first)][0]['basis_removed'] == '40'
    assert rows[str(last)][0]['portfolio_value'] == '90'
    assert rows[str(last)][0]['basis_removed'] == '60'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    assert report['total_realized_pnl'] == '50'


@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
def test_french_overlapping_bridge_receipts(
        database: DBHandler,
        linked: bool,
        reverse: bool,
) -> None:
    """Overlapping conversions draw on shared funding once, in receipt order."""
    first_out, first_in = _reverse_cctp(Timestamp(SEND + int(reverse)))
    second_out, second_in = _reverse_cctp(Timestamp(SEND + int(not reverse)))
    first_in.timestamp = TimestampMS((SEND - 6) * 1000)
    second_in.timestamp = TimestampMS((SEND - 5) * 1000)
    second_out.counterparty, second_in.counterparty = CPT_LIFI, CPT_RELAY
    second_in.asset, second_in.amount = A_ETH, FVal('0.05')
    for leg in (second_out, second_in):
        set_bridge_extra_data(leg, ChainID.ETHEREUM, ChainID.BASE, transfer_id='second')
    _insert_bridge(database, first_out, first_in, linked)
    _insert_bridge(database, second_out, second_in, linked)
    when = Timestamp(SEND - 3)
    _, _, first, _, _, _, last, _ = run_cost_basis(database, [
        *make_swap_events(Timestamp(SEND - 4), spend=(A_EUR, '100'), receive=(A_USDC, '100')),
        *make_swap_events(
            when, spend=(A_BASE_USDC, '100'), receive=(A_EUR, '150'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
        *make_swap_events(Timestamp(SEND - 2), spend=(A_EUR, '200'), receive=(A_USDC, '100')),
        *make_swap_events(
            SELL, spend=(A_ETH, '0.05'), receive=(A_EUR, '250'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, when): '1.5', (A_BASE_USDC, when): '1.5', (A_ETH, when): '3000'})
    rows = query_events_cost_basis(database, [first, last])['entries']
    assert rows[str(first)][0]['basis_removed'] == '100'
    assert rows[str(last)][0]['basis_removed'] == '200'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['ready'] is True
    assert report['total_realized_pnl'] == '100'


@pytest.mark.parametrize(('destination', 'matches'), [
    (ChainID.BASE, True), (ChainID.ARBITRUM_ONE, False),
])
def test_invalid_bridge_id_preserves_route(destination: ChainID, matches: bool) -> None:
    """Losing an invalid transfer ID must not erase a conflicting chain on an existing link."""
    deposit, receipt = _reverse_cctp()
    assert deposit.extra_data is not None
    route = deposit.extra_data['bridge']
    route.update(transfer_id=123, to_chain=destination.serialize())
    expected = {
        'from_chain': ChainID.ETHEREUM.serialize(), 'to_chain': destination.serialize(),
        'to_address': TEST_ADDR2,
    }
    assert get_event_bridge_data(deposit) == expected
    assert bridge_route_matches_events(deposit, receipt) is matches


def test_french_underfunded_conversion(database: DBHandler) -> None:
    """Retain the covered lot and expose the outstanding source shortfall at the debit."""
    deposit, receipt = _reverse_cctp()
    deposit.counterparty, receipt.counterparty = CPT_LIFI, CPT_RELAY
    receipt.asset, receipt.amount = A_ETH, FVal('0.05')
    _insert_bridge(database, deposit, receipt, linked=True)
    when = Timestamp(SEND - 1)
    _, _, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '40'), receive=(A_USDC, '40')),
        *make_swap_events(
            when, spend=(A_ETH, '0.02'), receive=(A_EUR, '60'),
            location=LOCATION_BASE, location_label=TEST_ADDR2,
        ),
    ], {(A_USDC, when): '1.5'})
    assert deposit.identifier is not None and receipt.identifier is not None
    rows = query_events_cost_basis(
        database, [sale, deposit.identifier, receipt.identifier],
    )['entries']
    assert rows[str(sale)][0]['basis_removed'] == '40'
    assert rows[str(deposit.identifier)][0]['basis_removed'] == '40'
    assert rows[str(receipt.identifier)][0]['basis_per_unit'] == '800'
    report = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert report['report_readiness']['open_issues_by_kind'] == {'missing_cost_basis': 1}


@pytest.mark.parametrize('incremental', [False, True])
@pytest.mark.parametrize('case', ['reverse', 'between', 'expired', 'same_wallet', 'ambiguous'])
def test_french_early_exchange_receipt(
        database: DBHandler,
        incremental: bool,
        case: str,
) -> None:
    """Only an isolated transfer across accounts can explain a receipt dated before its debit."""
    start = [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        make_evm_event(
            SEND, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.RECEIVE,
            location_label=TEST_ADDR1 if case == 'same_wallet' else TEST_ADDR2,
        ),
    ]
    if case == 'ambiguous':
        start.append(make_evm_event(
            SEND, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.RECEIVE,
            location_label=TEST_ADDR2,
        ))
    if incremental:
        run_cost_basis(database, start)
        start = []

    delay = TIMESTAMP_TOLERANCE + 1 if case == 'expired' else 2 if case == 'between' else 1
    *_, sale, _ = run_cost_basis(database, [
        *start,
        make_evm_event(
            Timestamp(SEND + delay), HistoryEventType.EXCHANGE_TRANSFER,
            event_subtype=HistoryEventSubType.SPEND,
        ),
        *make_swap_events(
            Timestamp(SEND + 1 if case == 'between' else SELL + delay),
            spend=(A_ETH, '1'), receive=(A_EUR, '150'), location_label=TEST_ADDR2,
        ),
    ])
    row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
    if case in ('reverse', 'between'):
        assert row['portfolio_value'] == '150'
        assert row['basis_removed'] == '100'
        assert row['basis_remaining'] == '0'
        assert row['realized_pnl'] == '50'
        assert query_realized_pnl(database, HistoryEventFilterQuery.make(), None)[
            'report_readiness'
        ]['ready'] is True
    else:
        assert row['portfolio_value'] == ('450' if case == 'ambiguous' else '300')


def test_french_exchange_receipt_edit(database: DBHandler) -> None:
    """Changing only the transaction ID can invalidate an inferred exchange transfer."""
    receipt = make_evm_event(
        SEND, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.RECEIVE,
        location_label=TEST_ADDR2,
    )
    debit = make_evm_event(
        ARRIVE, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.SPEND,
    )
    receipt.extra_data = {'transaction_id': 'incoming'}
    debit.extra_data = {'transaction_id': 'outgoing'}
    *_, debit.identifier, sale, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        receipt, debit,
        *make_swap_events(
            SELL, spend=(A_ETH, '1'), receive=(A_EUR, '150'), location_label=TEST_ADDR2,
        ),
    ])
    history = DBHistoryEvents(database)
    for tx_id, expected in (('incoming', '100'), ('outgoing', '50')):
        debit.extra_data = {'transaction_id': tx_id}
        with database.user_write() as cursor:
            history.edit_history_event(cursor, debit, mapping_state=None)
        run_cost_basis(database)
        row = query_events_cost_basis(database, [sale])['entries'][str(sale)][0]
        assert row['basis_removed'] == expected


def test_french_taxable_exchange_receipt(database: DBHandler) -> None:
    """A taxable receipt cannot be reclassified as a transfer based on timestamps alone."""
    _, _, receipt, _ = run_cost_basis(database, [
        *make_swap_events(BUY, spend=(A_EUR, '100'), receive=(A_ETH, '1')),
        make_evm_event(
            SEND, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.RECEIVE,
            location_label=TEST_ADDR2,
        ),
        make_evm_event(
            ARRIVE, HistoryEventType.EXCHANGE_TRANSFER, event_subtype=HistoryEventSubType.SPEND,
        ),
    ])
    add_accounting_rule(
        database, HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.RECEIVE,
        taxable=True, event_ids=[receipt],
    )
    run_cost_basis(database, price_map={(A_ETH, SEND): 125})
    result = query_realized_pnl(database, HistoryEventFilterQuery.make(), None)
    assert result['total_realized_pnl'] == '125'
