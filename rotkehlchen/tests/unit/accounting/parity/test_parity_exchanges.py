"""Old-vs-new PnL parity tests for exchange special cases and matched asset movements."""
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.accounting.cost_basis.report import query_pnl_report_summary
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.ethereum.constants import SHAPPELA_TIMESTAMP
from rotkehlchen.connections.types import ConnectorIdentifier
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_BTC,
    A_ETH,
    A_ETH2,
    A_EUR,
    A_KFEE,
    A_KSM,
    A_LINK,
    A_MKR,
    A_USD,
    A_USDC,
    A_USDT,
    A_WETH,
)
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.upgrades.v53_v54 import _convert_margin_positions
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BLOCKCHAIN,
    LOCATION_COINBASE,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.events import (
    SKY_ASSET,
    resolve_asset_movement_external,
    update_asset_movement_matched_event,
)
from rotkehlchen.tests.unit.accounting.parity.harness import (
    DEFAULT_EVM_ADDRESS,
    ONE_DAY_SECS,
    ONE_YEAR_SECS,
    SECOND_EVM_ADDRESS,
    TAXFREE_DISABLED,
    ParityScenario,
    RuleSpec,
    asset_movement,
    evm_event,
    history_event,
    run_parity_scenario,
    swap_group,
    ts,
    ts_ms,
)
from rotkehlchen.tests.utils.constants import A_GBP
from rotkehlchen.types import (
    ApiKey,
    CostBasisMethod,
    Price,
    SupportedBlockchain,
    Timestamp,
)

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

pytestmark = pytest.mark.accounting_update

A_BNB = Asset('BNB')
A_ETHW = Asset('ETHW')


@pytest.mark.parametrize(
    ('include_fees_in_cost_basis', 'expected_bnb', 'expected_usdc'),
    [
        (True, ZERO, FVal('-20')),
        (False, FVal('-20'), ZERO),
    ],
)
def test_binance_third_asset_bnb_fee(
        database: DBHandler,
        include_fees_in_cost_basis: bool,
        expected_bnb: FVal,
        expected_usdc: FVal,
) -> None:
    """Buy BNB and ETH, swap ETH->USDC on Binance paying fee in BNB, then sell half the USDC.

    Tests third-asset fee handling: with `include_fees_in_cost_basis=True`, the $40 BNB fee
    folds into USDC basis (BNB=0, USDC=-20 on half-sell); with `False`, the BNB fee realizes
    disposal gain (+20) minus expense (-40) = -20 on BNB while USDC basis stays $1 (USDC=0).
    """
    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=100,
            group_id='bnb-buy',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_USD, '200'),
            receive=(A_BNB, '1'),
        ),
        *swap_group(
            at=200,
            group_id='eth-buy',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_USD, '2000'),
            receive=(A_ETH, '1'),
        ),
        *swap_group(
            at=300,
            group_id='eth-to-usdc-bnb-fee',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_ETH, '1'),
            receive=(A_USDC, '3000'),
            fee=(A_BNB, '0.1'),
        ),
        *swap_group(
            at=400,
            group_id='usdc-partial-sell',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_USDC, '1500'),
            receive=(A_USD, '1500'),
        ),
    ]
    scenario = ParityScenario(
        id=f'binance_third_asset_bnb_fee_fold_{include_fees_in_cost_basis}',
        events=events,
        prices={
            (A_BNB, ts(100)): Price(FVal('200')),
            (A_ETH, ts(200)): Price(FVal('2000')),
            (A_ETH, ts(300)): Price(FVal('3000')),
            (A_USDC, ts(300)): Price(ONE),
            (A_BNB, ts(300)): Price(FVal('400')),
            (A_USDC, ts(400)): Price(ONE),
        },
        settings={'include_fees_in_cost_basis': include_fees_in_cost_basis},
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=FVal('980'), expected_free=ZERO)
    assert diff.per_asset[A_BNB.identifier].old_taxable == expected_bnb
    assert diff.per_asset[A_USDC.identifier].old_taxable == expected_usdc


@pytest.mark.parametrize(
    ('pair_kind', 'include_fees_in_cost_basis', 'expected_taxable'),
    [
        ('fiat_to_crypto', True, FVal('475.2')),
        ('fiat_to_crypto', False, FVal('475')),
        ('crypto_to_crypto', True, FVal('2500') - FVal('1490') * FVal('10') / FVal('1500')),
        ('crypto_to_crypto', False, FVal('2490')),
    ],
)
def test_exchange_fee_in_received_asset(
        database: DBHandler,
        pair_kind: str,
        include_fees_in_cost_basis: bool,
        expected_taxable: FVal,
) -> None:
    """Swap where the fee leg is denominated in the received asset, then sell the net amount."""
    if pair_kind == 'fiat_to_crypto':
        events: list[HistoryBaseEntry] = [
            *swap_group(
                at=100,
                group_id='usd-to-eth-eth-fee',
                location=LOCATION_BINANCE,
                location_label='binance',
                spend=(A_USD, '2000'),
                receive=(A_ETH, '1'),
                fee=(A_ETH, '0.01'),
            ),
            *swap_group(
                at=200,
                group_id='sell-net-eth',
                location=LOCATION_BINANCE,
                location_label='binance',
                spend=(A_ETH, '0.99'),
                receive=(A_USD, '2475'),
            ),
        ]
        prices = {
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_ETH, ts(200)): Price(FVal('2500')),
        }
    else:
        events = [
            history_event(
                at=50,
                location=LOCATION_BINANCE,
                location_label='binance',
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount='1',
            ),
            *swap_group(
                at=100,
                group_id='eth-to-usdt-usdt-fee',
                location=LOCATION_BINANCE,
                location_label='binance',
                spend=(A_ETH, '0.5'),
                receive=(A_USDT, '1500'),
                fee=(A_USDT, '10'),
            ),
            *swap_group(
                at=200,
                group_id='sell-net-usdt',
                location=LOCATION_BINANCE,
                location_label='binance',
                spend=(A_USDT, '1490'),
                receive=(A_USD, '1490'),
            ),
        ]
        prices = {
            (A_ETH, ts(50)): Price(FVal('2000')),
            (A_ETH, ts(100)): Price(FVal('3000')),
            (A_USDT, ts(100)): Price(ONE),
            (A_USDT, ts(200)): Price(ONE),
        }

    scenario = ParityScenario(
        id=f'exchange_fee_in_received_asset_{pair_kind}_fold_{include_fees_in_cost_basis}',
        events=events,
        prices=prices,
        settings={'include_fees_in_cost_basis': include_fees_in_cost_basis},
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_free=ZERO)
    assert diff.old_taxable.is_close(expected_taxable)


def test_coinbase_income_and_expense(database: DBHandler) -> None:
    """Coinbase RECEIVE/REWARD (learn/earn), SPEND/FEE, and spot trades."""
    events: list[HistoryBaseEntry] = [
        history_event(
            at=100,
            location=LOCATION_COINBASE,
            location_label='coinbase',
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_ETH,
            amount='1',
            notes='Coinbase Earn reward',
        ),
        history_event(
            at=200,
            location=LOCATION_COINBASE,
            location_label='coinbase',
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount='0.05',
            notes='Coinbase expense fee',
        ),
        *swap_group(
            at=300,
            group_id='cb-buy-btc',
            location=LOCATION_COINBASE,
            location_label='coinbase',
            spend=(A_USD, '20000'),
            receive=(A_BTC, '0.5'),
            fee=(A_USD, '50'),
        ),
        *swap_group(
            at=400,
            group_id='cb-sell-eth',
            location=LOCATION_COINBASE,
            location_label='coinbase',
            spend=(A_ETH, '0.5'),
            receive=(A_USD, '1500'),
            fee=(A_USD, '10'),
        ),
        *swap_group(
            at=500,
            group_id='cb-sell-btc',
            location=LOCATION_COINBASE,
            location_label='coinbase',
            spend=(A_BTC, '0.5'),
            receive=(A_USD, '25000'),
            fee=(A_USD, '25'),
        ),
    ]
    scenario = ParityScenario(
        id='coinbase_income_and_expense',
        events=events,
        prices={
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_ETH, ts(200)): Price(FVal('2400')),
            (A_BTC, ts(300)): Price(FVal('40000')),
            (A_ETH, ts(400)): Price(FVal('3000')),
            (A_BTC, ts(500)): Price(FVal('50000')),
        },
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    # 2000 (reward) - 100 (0.05 ETH fee: -120 expense + 20 disposal gain)
    # + 490 (0.5 ETH sell: 1500 - 1000 - 10) + 4925 (0.5 BTC sell: 25000 - 20050 - 25) = 7315
    diff.assert_parity(expected_taxable=FVal('7315'), expected_free=ZERO)


@pytest.mark.parametrize('treat_eth2_as_eth', [False, True])
def test_kraken_staking_and_ledger_events(
        database: DBHandler,
        treat_eth2_as_eth: bool,
) -> None:
    """Kraken staking rewards (non-ETH2 + pre/post-Shapella ETH2), ADJUSTMENT, A_KFEE, fiat trades.

    With `treat_eth2_as_eth=False`, both pipelines match identically on realized PnL.
    With `treat_eth2_as_eth=True` (default), the new pipeline deliberately folds Kraken `A_ETH2`
    lots into the `A_ETH` bucket while legacy `AccountingPot` ignores `treat_eth2_as_eth`.
    """
    pre_shapella = Timestamp(SHAPPELA_TIMESTAMP - ONE_DAY_SECS)
    post_shapella = Timestamp(SHAPPELA_TIMESTAMP + ONE_DAY_SECS)
    trade_ts = Timestamp(SHAPPELA_TIMESTAMP + 2 * ONE_DAY_SECS)
    sell_ts = Timestamp(SHAPPELA_TIMESTAMP + 3 * ONE_DAY_SECS)

    events: list[HistoryBaseEntry] = [
        history_event(
            at=pre_shapella,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_KSM,
            amount='2',
            notes='Kraken KSM staking reward',
        ),
        history_event(
            at=pre_shapella,
            sequence_index=1,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_ETH2,
            amount='0.1',
            notes='Pre-Shapella Kraken ETH2 staking reward',
        ),
        history_event(
            at=post_shapella,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_ETH2,
            amount='0.2',
            notes='Post-Shapella Kraken ETH2 staking reward',
        ),
        history_event(
            at=post_shapella,
            sequence_index=1,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.ADJUSTMENT,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETHW,
            amount='1',
            notes='Receive forked asset',
        ),
        history_event(
            at=post_shapella,
            sequence_index=2,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_KFEE,
            amount='100',
            notes='Kraken fee credit',
        ),
        history_event(
            at=post_shapella,
            sequence_index=3,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_BTC,
            amount='1',
            notes='Neutral BTC deposit on Kraken',
        ),
        *swap_group(
            at=trade_ts,
            group_id='kraken-fiat-buy-eth',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_EUR, '1800'),
            receive=(A_ETH, '1'),
            fee=(A_KFEE, '30'),
        ),
        *swap_group(
            at=sell_ts,
            group_id='kraken-sell-eth-eur',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_ETH, '1'),
            receive=(A_EUR, '2200'),
            fee=(A_KFEE, '20'),
        ),
        *swap_group(
            at=sell_ts,
            sequence_offset=10,
            group_id='kraken-sell-ksm',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_KSM, '1'),
            receive=(A_USD, '40'),
        ),
    ]
    scenario = ParityScenario(
        id=f'kraken_staking_and_ledger_events_eth2_as_eth_{treat_eth2_as_eth}',
        events=events,
        settings={'treat_eth2_as_eth': treat_eth2_as_eth},
        prices={
            (A_KSM, pre_shapella): Price(FVal('30')),
            (A_ETH2, pre_shapella): Price(FVal('1800')),
            (A_ETH2, post_shapella): Price(FVal('2100')),
            (A_ETHW, post_shapella): Price(FVal('3')),
            (A_KFEE, post_shapella): Price(FVal('0.01')),
            (A_BTC, post_shapella): Price(FVal('30000')),
            (A_EUR, trade_ts): Price(FVal('1.10')),
            (A_ETH, trade_ts): Price(FVal('1980')),
            (A_KFEE, trade_ts): Price(FVal('0.01')),
            (A_EUR, sell_ts): Price(FVal('1.10')),
            (A_ETH, sell_ts): Price(FVal('2420')),
            (A_KFEE, sell_ts): Price(FVal('0.01')),
            (A_KSM, sell_ts): Price(FVal('40')),
        },
        use_default_rules=True,
        rules=[
            RuleSpec(
                event_type=HistoryEventType.ADJUSTMENT,
                event_subtype=HistoryEventSubType.RECEIVE,
                taxable=True,
                count_entire_amount_spend=True,
                count_cost_basis_pnl=True,
            ),
        ],
    )
    diff = run_parity_scenario(database, scenario)
    if treat_eth2_as_eth:
        diff.assert_expected_divergence(
            reason=(
                'DELIBERATE: new pipeline respects treat_eth2_as_eth=True by merging Kraken '
                'A_ETH2 staking lots into the A_ETH bucket (cost_basis.py:1352 -> '
                'Bucket.from_event), whereas legacy AccountingPot ignores treat_eth2_as_eth '
                'and tracks A_ETH2 separately'
            ),
            old_taxable=FVal('933.5'),
            new_taxable=FVal('909.56'),
            per_asset={
                A_ETH.identifier: (FVal('439.5'), ZERO, FVal('835.56'), ZERO),
                A_ETH2.identifier: (FVal('420'), ZERO, ZERO, ZERO),
                A_KSM.identifier: (FVal('70'), ZERO, FVal('70'), ZERO),
                A_ETHW.identifier: (FVal('3'), ZERO, FVal('3'), ZERO),
                A_KFEE.identifier: (FVal('1'), ZERO, FVal('1'), ZERO),
            },
        )
    else:
        diff.assert_parity(
            expected_taxable=FVal('933.5'),
            expected_free=ZERO,
            check_remaining_lots=False,
            remaining_lots_reason=(
                'New per-bucket engine creates a 1 BTC lot for neutral DEPOSIT/DEPOSIT_ASSET '
                '(legacy skips it) and consumes the 50 KFEE fee lots (legacy leaves 100 KFEE)'
            ),
        )
        assert diff.remaining_lots[A_KFEE.identifier].new_qty == FVal('50')
        assert diff.remaining_lots[A_KSM.identifier].matches()
        assert diff.remaining_lots[A_ETH2.identifier].matches()
        assert diff.remaining_lots[A_ETHW.identifier].matches()


def test_kraken_margin_positions(database: DBHandler) -> None:
    """Upgraded margin profits and losses share the Kraken spot inventory."""
    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=100,
            group_id='kraken-spot-buy',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_USD, '2000'),
            receive=(A_ETH, '1'),
        ),
        *swap_group(
            at=400,
            group_id='kraken-spot-sell',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_ETH, '1'),
            receive=(A_USD, '2500'),
        ),
    ]
    margin_positions = [
        MarginPosition(
            location=LOCATION_KRAKEN,
            open_time=ts(150),
            close_time=ts(200),
            profit_loss=FVal('0.5'),
            pl_currency=A_ETH,
            fee=FVal('0.01'),
            fee_currency=A_ETH,
            link='margin-profit-1',
            notes='Winning ETH margin position',
        ),
        MarginPosition(
            location=LOCATION_KRAKEN,
            open_time=ts(250),
            close_time=ts(300),
            profit_loss=FVal('-0.2'),
            pl_currency=A_ETH,
            fee=FVal('0.01'),
            fee_currency=A_ETH,
            link='margin-loss-2',
            notes='Losing ETH margin position',
        ),
    ]
    with database.user_write() as cursor:
        DBConnections.add(
            write_cursor=cursor,
            name='kraken',
            connector=ConnectorIdentifier(LOCATION_KRAKEN),
            location=LOCATION_KRAKEN,
            api_key=ApiKey('test'),
            api_secret=None,
        )
        database.add_margin_positions(cursor, margin_positions)
        _convert_margin_positions(database, cursor)
    scenario = ParityScenario(
        id='kraken_margin_positions',
        events=events,
        prices={
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_ETH, ts(200)): Price(FVal('2400')),
            (A_ETH, ts(300)): Price(FVal('2600')),
            (A_ETH, ts(400)): Price(FVal('2500')),
        },
        use_default_rules=True,
        run_balance_pass=True,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable='1172')
    with database.user_write() as cursor:
        DBHistoryEvents(database).mark_events_stale_by_query(
            write_cursor=cursor,
            query="SELECT timestamp FROM history_events WHERE type='margin'",
            bindings=(),
        )
    replay = run_parity_scenario(database, replace(scenario, events=[], use_default_rules=False))
    replay.assert_parity(expected_taxable='1172')
    assert replay.new_cost_basis_rows == diff.new_cost_basis_rows
    summary = query_pnl_report_summary(database, HistoryEventFilterQuery.make())
    assert summary['totals']['total_pnl'] == '1172'
    assert summary['unruled_events_count'] == 0
    assert diff.remaining_lots[A_ETH.identifier].new_qty == FVal('0.28')
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            "SELECT metric_value FROM event_metrics WHERE asset='ETH' ORDER BY timestamp DESC, "
            'sequence_index DESC LIMIT 1',
        ).fetchone() == ('0.28',)


@pytest.mark.parametrize(
    ('resolved_external', 'expected_taxable'),
    [
        (False, FVal('-100')),
        (True, FVal('-5100')),
    ],
    ids=['unresolved_withdrawal', 'resolved_external'],
)
def test_asset_movement_unresolved_vs_resolved_external(
        database: DBHandler,
        resolved_external: bool,
        expected_taxable: FVal,
) -> None:
    """Unresolved exchange withdrawal vs one explicitly resolved as an external spend."""
    withdrawal = AssetMovement(
        timestamp=ts_ms(200),
        location=LOCATION_COINBASE,
        location_label='coinbase',
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BTC,
        amount=FVal('0.5'),
        group_identifier='cb-btc-withdraw',
    )
    fee_movement = AssetMovement(
        timestamp=ts_ms(200),
        location=LOCATION_COINBASE,
        location_label='coinbase',
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BTC,
        amount=FVal('0.01'),
        group_identifier='cb-btc-withdraw',
    )

    def _resolve_hook(db: DBHandler) -> None:
        assert resolve_asset_movement_external(events_db=DBHistoryEvents(db), event=withdrawal)

    scenario = ParityScenario(
        id=f'asset_movement_external_{resolved_external}',
        events=[
            *swap_group(
                at=100,
                group_id='cb-buy-btc',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '10000'),
                receive=(A_BTC, '1'),
            ),
            withdrawal,
            fee_movement,
        ],
        prices={
            (A_BTC, ts(100)): Price(FVal('10000')),
            (A_BTC, ts(200)): Price(FVal('15000')),
        },
        use_default_rules=True,
        post_insert_hook=_resolve_hook if resolved_external else None,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(
        expected_taxable=expected_taxable,
        expected_free=ZERO,
        check_remaining_lots=resolved_external,
        remaining_lots_reason=(
            'Unmatched AssetMovement(SPEND) removes 0.5 BTC from Coinbase bucket in new '
            'per-bucket engine (0.49 BTC left) while legacy global pot ignores it (0.99 BTC left)'
        ),
    )
    if not resolved_external:
        assert diff.remaining_lots[A_BTC.identifier].new_qty == FVal('0.49')


@pytest.mark.parametrize(
    ('fee_mode', 'expected_taxable'),
    [
        ('eth_fee', FVal('-20')),
        ('fiat_fee', FVal('-25')),
        ('non_taxable_rule', ZERO),
    ],
)
def test_asset_movement_fee_in_different_asset(
        database: DBHandler,
        fee_mode: str,
        expected_taxable: FVal,
) -> None:
    """Withdraw ERC-20 token from exchange with ETH or fiat fee, plus rule handling."""
    fee_asset = A_USD if fee_mode == 'fiat_fee' else A_ETH
    fee_amount = FVal('25') if fee_mode == 'fiat_fee' else FVal('0.01')
    rules: list[RuleSpec] = []
    if fee_mode == 'non_taxable_rule':
        rules.append(
            RuleSpec(
                event_type=HistoryEventType.EXCHANGE_TRANSFER,
                event_subtype=HistoryEventSubType.FEE,
                taxable=False,
                count_entire_amount_spend=False,
                count_cost_basis_pnl=False,
            ),
        )

    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=100,
            group_id='buy-eth',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_USD, '2000'),
            receive=(A_ETH, '1'),
        ),
        *swap_group(
            at=150,
            group_id='buy-link',
            location=LOCATION_BINANCE,
            location_label='binance',
            spend=(A_USD, '1000'),
            receive=(A_LINK, '100'),
        ),
        *asset_movement(
            at=200,
            location=LOCATION_BINANCE,
            location_label='binance',
            subtype=HistoryEventSubType.SPEND,
            asset=A_LINK,
            amount='100',
            fee=(fee_asset, fee_amount),
            group_id='withdraw-link',
        ),
    ]
    scenario = ParityScenario(
        id=f'asset_movement_fee_in_different_asset_{fee_mode}',
        events=events,
        prices={
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_LINK, ts(150)): Price(FVal('10')),
            (A_LINK, ts(200)): Price(FVal('15')),
            (A_ETH, ts(200)): Price(FVal('3000')),
        },
        use_default_rules=True,
        rules=rules,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(
        expected_taxable=expected_taxable,
        expected_free=ZERO,
        check_remaining_lots=False,
        remaining_lots_reason=(
            'Unmatched LINK withdrawal removes 100 LINK from Binance bucket in new engine '
            '(legacy global pot ignores it); non_taxable_rule also consumes 0.01 ETH lot in new'
        ),
    )
    expected_new_eth = FVal('1') if fee_mode == 'fiat_fee' else FVal('0.99')
    assert diff.remaining_lots[A_ETH.identifier].new_qty == expected_new_eth


@pytest.mark.parametrize(
    ('main_currency', 'quote_fiat', 'quote_rate_t1', 'quote_rate_t2', 'expected_taxable'),
    [
        # Buy 1 ETH for 2000+10 USD @ 0.90 EUR/USD = 1809 EUR
        # Sell 1 ETH for 2500-15 USD @ 0.95 EUR/USD = 2360.75 EUR => trade PnL = +551.75
        # Withdraw fee 5 USD @ 0.95 EUR/USD = -4.75 EUR => total = 547.00 EUR
        (A_EUR, A_USD, FVal('0.90'), FVal('0.95'), FVal('547')),
        # Buy 1 ETH for 2010 EUR @ 1.10 = 2211; sell for 2485 EUR @ 1.15 = 2857.75 => +646.75
        # Withdraw fee 5 EUR @ 1.15 = -5.75 => total = 641.00 USD
        (A_USD, A_EUR, FVal('1.10'), FVal('1.15'), FVal('641')),
        # Buy 1 ETH for 2010 USD @ 0.75 = 1507.5; sell for 2485 USD @ 0.80 = 1988 => +480.5
        # Withdraw fee 5 USD @ 0.80 = -4 => total = 476.5 GBP
        (A_GBP, A_USD, FVal('0.75'), FVal('0.80'), FVal('476.5')),
    ],
)
def test_non_profit_currency_fiat_trades(
        database: DBHandler,
        main_currency: Asset,
        quote_fiat: Asset,
        quote_rate_t1: FVal,
        quote_rate_t2: FVal,
        expected_taxable: FVal,
) -> None:
    """Non-profit-currency fiat trades, deposits/withdrawals, and fees."""
    events: list[HistoryBaseEntry] = [
        *asset_movement(
            at=50,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            subtype=HistoryEventSubType.RECEIVE,
            asset=quote_fiat,
            amount='5000',
            group_id='fiat-deposit',
        ),
        *swap_group(
            at=100,
            group_id='buy-eth-non-profit-fiat',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(quote_fiat, '2000'),
            receive=(A_ETH, '1'),
            fee=(quote_fiat, '10'),
        ),
        *swap_group(
            at=200,
            group_id='sell-eth-non-profit-fiat',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_ETH, '1'),
            receive=(quote_fiat, '2500'),
            fee=(quote_fiat, '15'),
        ),
        *asset_movement(
            at=300,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            subtype=HistoryEventSubType.SPEND,
            asset=quote_fiat,
            amount='1000',
            fee=(quote_fiat, '5'),
            group_id='fiat-withdraw',
        ),
    ]
    scenario = ParityScenario(
        id=(
            f'non_profit_currency_fiat_trades_{main_currency.identifier}'
            f'_quote_{quote_fiat.identifier}'
        ),
        events=events,
        settings={'main_currency': main_currency},
        prices={
            (quote_fiat, ts(50)): Price(quote_rate_t1),
            (quote_fiat, ts(100)): Price(quote_rate_t1),
            (A_ETH, ts(100)): Price(FVal('2000') * quote_rate_t1),
            (quote_fiat, ts(200)): Price(quote_rate_t2),
            (A_ETH, ts(200)): Price(FVal('2500') * quote_rate_t2),
            (quote_fiat, ts(300)): Price(quote_rate_t2),
        },
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=expected_taxable, expected_free=ZERO)


@pytest.mark.parametrize(
    ('method', 'expected_taxable'),
    [
        (CostBasisMethod.FIFO, FVal('1500')),
        (CostBasisMethod.LIFO, FVal('500')),
    ],
)
def test_duplicate_timestamp_events(
        database: DBHandler,
        method: CostBasisMethod,
        expected_taxable: FVal,
) -> None:
    """Multiple swaps/movements at the same timestamp verifying deterministic tie-breaking."""
    events: list[HistoryBaseEntry] = [
        *asset_movement(
            at=100,
            location=LOCATION_KRAKEN,
            location_label='kraken',
            subtype=HistoryEventSubType.RECEIVE,
            asset=A_USD,
            amount='5000',
            group_id='0-deposit',
        ),
        *swap_group(
            at=200,
            group_id='1-buy-low',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_USD, '1000'),
            receive=(A_ETH, '1'),
            sequence_offset=0,
        ),
        *swap_group(
            at=200,
            group_id='2-buy-high',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_USD, '2000'),
            receive=(A_ETH, '1'),
            sequence_offset=10,
        ),
        *swap_group(
            at=200,
            group_id='3-sell-one',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_ETH, '1'),
            receive=(A_USD, '2500'),
            sequence_offset=20,
        ),
    ]
    scenario = ParityScenario(
        id=f'duplicate_timestamp_events_{method.name.lower()}',
        events=events,
        method=method,
        prices={(A_ETH, ts(200)): Price(FVal('2500'))},
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=expected_taxable, expected_free=ZERO)


@pytest.mark.parametrize('subcase', ['fiat_income', 'deposit_neutrality'])
def test_fiat_income_and_deposit_neutrality(
        database: DBHandler,
        subcase: str,
) -> None:
    """Taxable fiat income (RECEIVE/REWARD & RECEIVE/NONE) and neutral DEPOSIT/DEPOSIT_ASSET."""
    if subcase == 'fiat_income':
        events: list[HistoryBaseEntry] = [
            history_event(
                at=100,
                location=LOCATION_EXTERNAL,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_USD,
                amount='100',
                notes='Fiat income in profit currency',
            ),
            history_event(
                at=200,
                location=LOCATION_COINBASE,
                location_label='coinbase',
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.REWARD,
                asset=A_EUR,
                amount='50',
                notes='Fiat reward in non-profit currency',
            ),
            history_event(
                at=300,
                location=LOCATION_COINBASE,
                location_label='coinbase',
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
                asset=A_USD,
                amount='500',
                notes='Neutral fiat deposit',
            ),
        ]
        scenario = ParityScenario(
            id='fiat_income_and_deposit_neutrality_income',
            events=events,
            prices={(A_EUR, ts(200)): Price(FVal('1.10'))},
            use_default_rules=True,
        )
        diff = run_parity_scenario(database, scenario)
        diff.assert_parity(expected_taxable=FVal('155'), expected_free=ZERO)
        return

    # Deposit neutrality: receive ETH -> unmatched withdrawal -> DEPOSIT/DEPOSIT_ASSET -> swap
    events = [
        history_event(
            at=100,
            location=LOCATION_EXTERNAL,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount='0.5',
            group_identifier='eth-receive',
        ),
        *asset_movement(
            at=100,
            location=LOCATION_EXTERNAL,
            location_label=None,
            subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount='0.5',
            group_id='eth-withdraw',
        ),
        history_event(
            at=200,
            location=LOCATION_BLOCKCHAIN,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_ETH,
            amount='0.5',
            group_identifier='eth-deposit-neutral',
        ),
        *swap_group(
            at=300,
            group_id='eth-to-usdt',
            location=LOCATION_BLOCKCHAIN,
            location_label=None,
            spend=(A_ETH, '0.5'),
            receive=(A_USDT, '1500'),
        ),
    ]
    scenario = ParityScenario(
        id='fiat_income_and_deposit_neutrality_deposit',
        events=events,
        prices={
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_ETH, ts(200)): Price(FVal('2500')),
            (A_ETH, ts(300)): Price(FVal('3000')),
            (A_USDT, ts(300)): Price(ONE),
        },
        use_default_rules=True,
    )
    diff = run_parity_scenario(database, scenario)
    deposit_rows = [
        row for row in diff.new_cost_basis_rows
        if row['group_identifier'] == 'eth-deposit-neutral'
    ]
    assert len(deposit_rows) == 1
    assert deposit_rows[0]['is_taxable'] is False
    assert deposit_rows[0]['realized_pnl'] is None
    diff.assert_expected_divergence(
        reason=(
            'DELIBERATE: per-bucket lot isolation on unmatched cross-location '
            'AssetMovement(SPEND) + DEPOSIT/DEPOSIT_ASSET re-prices the destination bucket '
            'at oracle price (cost_basis.py:963-965 via Bucket.from_event), whereas legacy '
            'global pot skips neutral DEPOSIT/DEPOSIT_ASSET (history_base_entries.py:73-75)'
        ),
        old_taxable=FVal('1500'),
        new_taxable=FVal('1250'),
        per_asset={A_ETH.identifier: (FVal('1500'), ZERO, FVal('1250'), ZERO)},
    )


# ---------------------------------------------------------------------------
# Matched asset movements (directions, fees, reverse-ts, splits, unequal, cross-asset)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('direction', 'fee_eth', 'taxfree_after_period', 'expected_taxable', 'expected_free'),
    [
        ('wallet_to_exchange', None, TAXFREE_DISABLED, FVal('1000'), ZERO),
        ('wallet_to_exchange', None, ONE_YEAR_SECS, ZERO, FVal('1000')),
        ('exchange_to_wallet', None, ONE_YEAR_SECS, ZERO, FVal('1000')),
        # 0.01 ETH withdrawal fee @ 2500 (basis 2000): +5 disposal - 25 expense = -20;
        # sell 0.99 ETH @ 3000 (basis 1980) = +990 -> total +970 taxable.
        ('exchange_to_wallet', FVal('0.01'), TAXFREE_DISABLED, FVal('970'), ZERO),
        ('exchange_to_exchange', None, ONE_YEAR_SECS, ZERO, FVal('1000')),
    ],
    ids=[
        'wallet_to_exchange_taxable',
        'wallet_to_exchange_taxfree',
        'exchange_to_wallet_taxfree',
        'exchange_to_wallet_with_fee',
        'exchange_to_exchange_taxfree',
    ],
)
def test_asset_movement_matched_directions_and_holding_period(
        database: DBHandler,
        direction: str,
        fee_eth: FVal | None,
        taxfree_after_period: int,
        expected_taxable: FVal,
        expected_free: FVal,
) -> None:
    """Matched transfers preserve basis & acquisition age across all directions (with/without fee)."""  # noqa: E501
    t_buy = 100
    t_move = t_buy + 300 * ONE_DAY_SECS
    t_arrive = t_move + 60
    t_sell = t_buy + 400 * ONE_DAY_SECS
    net_amount = FVal('1') - (fee_eth or ZERO)

    endpoints = {
        'wallet_to_exchange': (
            LOCATION_ETHEREUM, DEFAULT_EVM_ADDRESS, LOCATION_COINBASE, 'coinbase', True, A_USD,
        ),
        'exchange_to_wallet': (
            LOCATION_COINBASE, 'coinbase', LOCATION_ETHEREUM, DEFAULT_EVM_ADDRESS, False, A_USDC,
        ),
        'exchange_to_exchange': (
            LOCATION_COINBASE, 'coinbase', LOCATION_BINANCE, 'binance', False, A_USD,
        ),
    }
    src_loc, src_label, dst_loc, dst_label, is_deposit, sell_quote = endpoints[direction]

    buy_events = swap_group(
        at=t_buy,
        group_id='matched-buy-eth',
        location=src_loc,
        location_label=src_label,
        spend=(A_USD, '2000'),
        receive=(A_ETH, '1'),
    )
    fee_event: AssetMovement | None = None
    if is_deposit:
        src_event: HistoryBaseEntry = evm_event(
            at=t_move,
            event_type=HistoryEventType.SPEND,
            asset=A_ETH,
            amount=net_amount,
        )
        dst_event: HistoryBaseEntry = AssetMovement(
            timestamp=ts_ms(t_arrive),
            location=dst_loc,
            location_label=dst_label,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=net_amount,
            group_identifier='matched-deposit',
        )
        movement_arg = dst_event
        matched_arg = src_event
    else:
        src_event = AssetMovement(
            timestamp=ts_ms(t_move),
            location=src_loc,
            location_label=src_label,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=net_amount,
            group_identifier='matched-withdraw',
        )
        if fee_eth is not None:
            fee_event = AssetMovement(
                timestamp=ts_ms(t_move),
                location=src_loc,
                location_label=src_label,
                event_subtype=HistoryEventSubType.FEE,
                asset=A_ETH,
                amount=fee_eth,
                group_identifier='matched-withdraw',
            )
        dst_event = (
            evm_event(
                at=t_arrive,
                event_type=HistoryEventType.RECEIVE,
                asset=A_ETH,
                amount=net_amount,
            )
            if dst_loc == LOCATION_ETHEREUM
            else AssetMovement(
                timestamp=ts_ms(t_arrive),
                location=dst_loc,
                location_label=dst_label,
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=net_amount,
                group_identifier='matched-exchange-deposit',
            )
        )
        movement_arg = src_event
        matched_arg = dst_event

    sell_events = swap_group(
        at=t_sell,
        group_id='matched-sell-eth',
        location=dst_loc,
        location_label=dst_label,
        spend=(A_ETH, net_amount),
        receive=(sell_quote, net_amount * FVal('3000')),
    )

    events: list[HistoryBaseEntry] = [*buy_events, src_event]
    if fee_event is not None:
        events.append(fee_event)
    events.extend([dst_event, *sell_events])

    def _link(db: DBHandler) -> None:
        assert isinstance(movement_arg, AssetMovement)
        update_asset_movement_matched_event(
            events_db=DBHistoryEvents(db),
            asset_movement=movement_arg,
            fee_event=fee_event,
            matched_event=matched_arg,
            is_deposit=is_deposit,
        )

    scenario = ParityScenario(
        id=f'asset_movement_matched_{direction}_fee_{fee_eth}_tf_{taxfree_after_period}',
        events=events,
        blockchain_accounts=[
            BlockchainAccountData(
                address=DEFAULT_EVM_ADDRESS,
                chain=SupportedBlockchain.ETHEREUM,
            ),
        ],
        prices={
            (A_ETH, ts(t_buy)): Price(FVal('2000')),
            (A_ETH, ts(t_move)): Price(FVal('2500')),
            (A_ETH, ts(t_arrive)): Price(FVal('2500')),
            (A_ETH, ts(t_sell)): Price(FVal('3000')),
            (A_USDC, ts(t_sell)): Price(ONE),
        },
        settings={'taxfree_after_period': taxfree_after_period},
        use_default_rules=True,
        post_insert_hook=_link,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=expected_taxable, expected_free=expected_free)


def test_asset_movement_matched_reverse_timestamp(database: DBHandler) -> None:
    """Matched transfer where destination receipt precedes source withdrawal timestamp."""
    t_buy = 100
    t_arrive = t_buy + 300 * ONE_DAY_SECS
    t_withdraw = t_arrive + 120
    t_sell = t_buy + 400 * ONE_DAY_SECS

    withdrawal = AssetMovement(
        timestamp=ts_ms(t_withdraw),
        location=LOCATION_COINBASE,
        location_label='coinbase',
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('1'),
        group_identifier='cb-reverse-withdraw',
    )
    wallet_receive = evm_event(
        at=t_arrive,
        event_type=HistoryEventType.RECEIVE,
        asset=A_ETH,
        amount='1',
    )

    def _link(db: DBHandler) -> None:
        update_asset_movement_matched_event(
            events_db=DBHistoryEvents(db),
            asset_movement=withdrawal,
            fee_event=None,
            matched_event=wallet_receive,
            is_deposit=False,
        )

    scenario = ParityScenario(
        id='asset_movement_matched_reverse_timestamp',
        events=[
            *swap_group(
                at=t_buy,
                group_id='cb-buy-eth',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '2000'),
                receive=(A_ETH, '1'),
            ),
            wallet_receive,
            withdrawal,
            *swap_group(
                at=t_sell,
                group_id='wallet-sell-eth',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_USD, '3200'),
            ),
        ],
        blockchain_accounts=[
            BlockchainAccountData(
                address=DEFAULT_EVM_ADDRESS,
                chain=SupportedBlockchain.ETHEREUM,
            ),
        ],
        prices={
            (A_ETH, ts(t_buy)): Price(FVal('2000')),
            (A_ETH, ts(t_arrive)): Price(FVal('2500')),
            (A_ETH, ts(t_withdraw)): Price(FVal('2500')),
            (A_ETH, ts(t_sell)): Price(FVal('3200')),
        },
        settings={'taxfree_after_period': ONE_YEAR_SECS},
        use_default_rules=True,
        post_insert_hook=_link,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=ZERO, expected_free=FVal('1200'))


@pytest.mark.parametrize('split_kind', ['one_to_many', 'many_to_one'])
def test_asset_movement_matched_splits(database: DBHandler, split_kind: str) -> None:
    """1-to-many withdrawal split and many-to-1 deposit consolidation preserve lots & holding age."""  # noqa: E501
    t_buy1 = 0
    t_buy2 = 200 * ONE_DAY_SECS
    t_move = 300 * ONE_DAY_SECS
    t_arrive = t_move + 60
    t_sell = 400 * ONE_DAY_SECS

    if split_kind == 'one_to_many':
        withdrawal = AssetMovement(
            timestamp=ts_ms(t_move),
            location=LOCATION_COINBASE,
            location_label='coinbase',
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('2'),
            group_identifier='cb-split-withdraw',
        )
        recv_1 = evm_event(
            at=t_arrive,
            event_type=HistoryEventType.RECEIVE,
            asset=A_ETH,
            amount='1',
            location_label=DEFAULT_EVM_ADDRESS,
        )
        recv_2 = evm_event(
            at=t_arrive + 10,
            event_type=HistoryEventType.RECEIVE,
            asset=A_ETH,
            amount='1',
            location_label=SECOND_EVM_ADDRESS,
        )
        events: list[HistoryBaseEntry] = [
            *swap_group(
                at=t_buy1,
                group_id='cb-buy-old',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '1000'),
                receive=(A_ETH, '1'),
            ),
            *swap_group(
                at=t_buy2,
                group_id='cb-buy-recent',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '2000'),
                receive=(A_ETH, '1'),
            ),
            withdrawal,
            recv_1,
            recv_2,
            *swap_group(
                at=t_sell,
                group_id='sell-wallet-1',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_USD, '3000'),
            ),
            *swap_group(
                at=t_sell + 10,
                group_id='sell-wallet-2',
                location=LOCATION_ETHEREUM,
                location_label=SECOND_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_USD, '3000'),
            ),
        ]

        def _link(db: DBHandler) -> None:
            dbevents = DBHistoryEvents(db)
            update_asset_movement_matched_event(
                events_db=dbevents,
                asset_movement=withdrawal,
                fee_event=None,
                matched_event=recv_1,
                is_deposit=False,
                allow_adding_adjustments=False,
            )
            update_asset_movement_matched_event(
                events_db=dbevents,
                asset_movement=withdrawal,
                fee_event=None,
                matched_event=recv_2,
                is_deposit=False,
                allow_adding_adjustments=False,
            )

        expected_taxable, expected_free = FVal('1000'), FVal('2000')
    else:
        send_1 = evm_event(
            at=t_move,
            event_type=HistoryEventType.SPEND,
            asset=A_ETH,
            amount='1',
            location_label=DEFAULT_EVM_ADDRESS,
        )
        send_2 = evm_event(
            at=t_move + 10,
            event_type=HistoryEventType.SPEND,
            asset=A_ETH,
            amount='1',
            location_label=SECOND_EVM_ADDRESS,
        )
        deposit = AssetMovement(
            timestamp=ts_ms(t_arrive),
            location=LOCATION_COINBASE,
            location_label='coinbase',
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_ETH,
            amount=FVal('2'),
            group_identifier='cb-consolidated-deposit',
        )
        events = [
            *swap_group(
                at=t_buy1,
                group_id='wallet1-buy-old',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_USD, '1000'),
                receive=(A_ETH, '1'),
            ),
            *swap_group(
                at=t_buy2,
                group_id='wallet2-buy-recent',
                location=LOCATION_ETHEREUM,
                location_label=SECOND_EVM_ADDRESS,
                spend=(A_USD, '2000'),
                receive=(A_ETH, '1'),
            ),
            send_1,
            send_2,
            deposit,
            *swap_group(
                at=t_sell,
                group_id='cb-sell-partial',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_ETH, '1.5'),
                receive=(A_USD, '4500'),
            ),
        ]

        def _link(db: DBHandler) -> None:
            dbevents = DBHistoryEvents(db)
            update_asset_movement_matched_event(
                events_db=dbevents,
                asset_movement=deposit,
                fee_event=None,
                matched_event=send_1,
                is_deposit=True,
                allow_adding_adjustments=False,
            )
            update_asset_movement_matched_event(
                events_db=dbevents,
                asset_movement=deposit,
                fee_event=None,
                matched_event=send_2,
                is_deposit=True,
                allow_adding_adjustments=False,
            )

        # 1 ETH @ 1000 (>1yr -> +2000 free) + 0.5 ETH @ 2000 (<1yr -> +500 taxable); 0.5 ETH left
        expected_taxable, expected_free = FVal('500'), FVal('2000')

    scenario = ParityScenario(
        id=f'asset_movement_matched_split_{split_kind}',
        events=events,
        blockchain_accounts=[
            BlockchainAccountData(address=DEFAULT_EVM_ADDRESS, chain=SupportedBlockchain.ETHEREUM),
            BlockchainAccountData(address=SECOND_EVM_ADDRESS, chain=SupportedBlockchain.ETHEREUM),
        ],
        prices={
            (A_ETH, ts(t_buy1)): Price(FVal('1000')),
            (A_ETH, ts(t_buy2)): Price(FVal('2000')),
            (A_ETH, ts(t_move)): Price(FVal('2500')),
            (A_ETH, ts(t_move + 10)): Price(FVal('2500')),
            (A_ETH, ts(t_arrive)): Price(FVal('2500')),
            (A_ETH, ts(t_arrive + 10)): Price(FVal('2500')),
            (A_ETH, ts(t_sell)): Price(FVal('3000')),
            (A_ETH, ts(t_sell + 10)): Price(FVal('3000')),
        },
        settings={'taxfree_after_period': ONE_YEAR_SECS},
        use_default_rules=True,
        post_insert_hook=_link,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=expected_taxable, expected_free=expected_free)


@pytest.mark.parametrize(
    'method',
    [CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.ACB],
)
def test_asset_movement_matched_same_asset_unequal_in_gt_out(
        database: DBHandler,
        method: CostBasisMethod,
) -> None:
    """Same-asset matched transfer with in_total > out_total (1 ETH -> 2 ETH) does not stretch lot.

    Verifies that selling the 1st ETH realizes +1000 tax-free (original holding age) and selling
    the 2nd ETH hits missing acquisition (+2500 taxable), matching legacy across FIFO/LIFO/ACB.
    """
    t_buy = 0
    t_move = 300 * ONE_DAY_SECS
    t_arrive = t_move + 60
    t_sell1 = 400 * ONE_DAY_SECS
    t_sell2 = 410 * ONE_DAY_SECS

    withdrawal = AssetMovement(
        timestamp=ts_ms(t_move),
        location=LOCATION_COINBASE,
        location_label='coinbase',
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal('1'),
        group_identifier='cb-unequal-withdraw',
    )
    wallet_receive = evm_event(
        at=t_arrive,
        event_type=HistoryEventType.RECEIVE,
        asset=A_ETH,
        amount='2',
    )

    def _link(db: DBHandler) -> None:
        update_asset_movement_matched_event(
            events_db=DBHistoryEvents(db),
            asset_movement=withdrawal,
            fee_event=None,
            matched_event=wallet_receive,
            is_deposit=False,
            allow_adding_adjustments=False,
        )

    scenario = ParityScenario(
        id=f'asset_movement_same_asset_unequal_{method.name.lower()}',
        events=[
            *swap_group(
                at=t_buy,
                group_id='cb-buy-1-eth',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '1000'),
                receive=(A_ETH, '1'),
            ),
            withdrawal,
            wallet_receive,
            *swap_group(
                at=t_sell1,
                group_id='wallet-sell-1st-eth',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_USD, '2000'),
            ),
            *swap_group(
                at=t_sell2,
                group_id='wallet-sell-2nd-eth',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_ETH, '1'),
                receive=(A_USD, '2500'),
            ),
        ],
        blockchain_accounts=[
            BlockchainAccountData(address=DEFAULT_EVM_ADDRESS, chain=SupportedBlockchain.ETHEREUM),
        ],
        prices={
            (A_ETH, ts(t_buy)): Price(FVal('1000')),
            (A_ETH, ts(t_move)): Price(FVal('1500')),
            (A_ETH, ts(t_arrive)): Price(FVal('1500')),
            (A_ETH, ts(t_sell1)): Price(FVal('2000')),
            (A_ETH, ts(t_sell2)): Price(FVal('2500')),
        },
        method=method,
        settings={'taxfree_after_period': ONE_YEAR_SECS},
        use_default_rules=True,
        post_insert_hook=_link,
    )
    diff = run_parity_scenario(database, scenario)
    diff.assert_parity(expected_taxable=FVal('2500'), expected_free=FVal('1000'))


@pytest.mark.parametrize(
    ('pair_name', 'src_asset', 'dst_asset', 'out_amt', 'in_amt', 'sell_price'),
    [
        ('eth_to_weth', A_ETH, A_WETH, FVal('1'), FVal('1'), FVal('2500')),
        ('mkr_to_sky', A_MKR, SKY_ASSET, FVal('1'), FVal('24000'), FVal('0.1')),
    ],
    ids=['eth_to_weth', 'mkr_to_sky'],
)
def test_asset_movement_matched_cross_asset(
        database: DBHandler,
        pair_name: str,
        src_asset: Asset,
        dst_asset: Asset,
        out_amt: FVal,
        in_amt: FVal,
        sell_price: FVal,
) -> None:
    """Cross-asset matched transfer (ETH->WETH 1:1, MKR->SKY 1:24000) carries basis & age."""
    t_buy = 0
    t_move = 300 * ONE_DAY_SECS
    t_arrive = t_move + 60
    t_sell = 400 * ONE_DAY_SECS

    withdrawal = AssetMovement(
        timestamp=ts_ms(t_move),
        location=LOCATION_COINBASE,
        location_label='coinbase',
        event_subtype=HistoryEventSubType.SPEND,
        asset=src_asset,
        amount=out_amt,
        group_identifier=f'cb-cross-withdraw-{pair_name}',
    )
    wallet_receive = evm_event(
        at=t_arrive,
        event_type=HistoryEventType.RECEIVE,
        asset=dst_asset,
        amount=in_amt,
    )

    def _link(db: DBHandler) -> None:
        update_asset_movement_matched_event(
            events_db=DBHistoryEvents(db),
            asset_movement=withdrawal,
            fee_event=None,
            matched_event=wallet_receive,
            is_deposit=False,
            allow_adding_adjustments=False,
        )

    sell_proceeds = in_amt * sell_price
    scenario = ParityScenario(
        id=f'asset_movement_cross_asset_{pair_name}',
        events=[
            *swap_group(
                at=t_buy,
                group_id=f'cb-buy-{pair_name}',
                location=LOCATION_COINBASE,
                location_label='coinbase',
                spend=(A_USD, '1000'),
                receive=(src_asset, out_amt),
            ),
            withdrawal,
            wallet_receive,
            *swap_group(
                at=t_sell,
                group_id=f'wallet-sell-{pair_name}',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(dst_asset, in_amt),
                receive=(A_USD, sell_proceeds),
            ),
        ],
        blockchain_accounts=[
            BlockchainAccountData(address=DEFAULT_EVM_ADDRESS, chain=SupportedBlockchain.ETHEREUM),
        ],
        prices={
            (src_asset, ts(t_buy)): Price(FVal('1000')),
            (src_asset, ts(t_move)): Price(FVal('1500')),
            (dst_asset, ts(t_arrive)): Price(FVal('1500') / in_amt),
            (dst_asset, ts(t_sell)): Price(sell_price),
        },
        settings={'taxfree_after_period': ONE_YEAR_SECS},
        use_default_rules=True,
        post_insert_hook=_link,
    )
    diff = run_parity_scenario(database, scenario)
    if pair_name == 'eth_to_weth':
        # Legacy resolves WETH->ETH in CostBasisCalculator, so both carry $1000 basis & >1yr age.
        diff.assert_parity(expected_taxable=ZERO, expected_free=FVal('1500'))
    else:
        # New engine scales MKR->SKY 1:24000 carrying $1000 basis & >1yr age (+1400 tax-free);
        # legacy global pot skips matched EXCHANGE_TRANSFER without asset-collection mapping
        # for SKY, so SKY sells with 0 basis as taxable (+2400).
        diff.assert_expected_divergence(
            reason=(
                'DELIBERATE: new engine carries scaled 1:24000 MKR->SKY basis and holding age '
                'across matched transfers, whereas legacy does not link MKR->SKY on matched '
                'EXCHANGE_TRANSFER and treats SKY as missing acquisition'
            ),
            old_taxable=FVal('2400'),
            old_free=ZERO,
            new_taxable=ZERO,
            new_free=FVal('1400'),
            per_asset={SKY_ASSET.identifier: (FVal('2400'), ZERO, ZERO, FVal('1400'))},
        )
