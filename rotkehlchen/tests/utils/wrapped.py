"""Decoded supply and redemption legs shared by the cost basis tests."""
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants.assets import A_WETH
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    make_swap_events,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EVMTxHash

ADAI: Final = Asset('eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3')
AWETH: Final = Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')


def reserve_events(
        timestamp: Timestamp,
        *,
        supply: bool,
        amount: str = '1',
        paired: bool = True,
        second_wallet: bool = False,
        asset: Asset = A_WETH,
        token_asset: Asset = AWETH,
        protocol: str = CPT_AAVE_V2,
        tx_ref: EVMTxHash | None = None,
        sequence_start: int = 0,
) -> list[EvmEvent]:
    account = TEST_ADDR2 if second_wallet else TEST_ADDR1
    tx = tx_ref or make_evm_tx_hash()
    cash = make_evm_event(
        timestamp, HistoryEventType.DEPOSIT if supply else HistoryEventType.WITHDRAWAL, amount,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if supply else HistoryEventSubType.REDEEM_WRAPPED,
        asset=asset, counterparty=protocol, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(paired and not supply),
    )
    if not paired:
        return [cash]

    token = make_evm_event(
        timestamp, HistoryEventType.RECEIVE if supply else HistoryEventType.SPEND, amount,
        HistoryEventSubType.RECEIVE_WRAPPED if supply else HistoryEventSubType.RETURN_WRAPPED,
        asset=token_asset, counterparty=protocol, tx_ref=tx, location_label=account,
        sequence_index=sequence_start + int(supply),
    )
    return [cash, token] if supply else [token, cash]


def run_reserve_principal(
        database: DBHandler,
        currency: Asset,
        *,
        purchase: Timestamp,
        supply: Timestamp,
        redemption: Timestamp,
        sale_time: Timestamp,
        first_return: str,
        other_wallet: bool,
) -> tuple[int, int]:
    """Redeem a one-unit supply in one or two passes, optionally keeping a second wallet open."""
    run_cost_basis(database, [
        *make_swap_events(purchase, spend=(currency, '100'), receive=(A_WETH, '1')),
        *reserve_events(supply, supply=True),
    ])
    if other_wallet:
        run_cost_basis(database, [
            *make_swap_events(
                Timestamp(supply + 1), spend=(currency, '100'), receive=(A_WETH, '1'),
                location_label=TEST_ADDR2,
            ),
            *reserve_events(Timestamp(supply + 2), supply=True, second_wallet=True),
        ])
    if first_return != '0':
        run_cost_basis(database, reserve_events(
            Timestamp(redemption - 1), supply=False, amount=first_return,
        ))

    _, receipt, sale, _ = run_cost_basis(database, [
        *reserve_events(redemption, supply=False, amount=str(FVal('1.2') - FVal(first_return))),
        *make_swap_events(sale_time, spend=(A_WETH, '1.2'), receive=(currency, '240')),
    ], {(A_WETH, redemption): 125, (AWETH, sale_time): 200})
    return receipt, sale


def run_reserve_credit(
        database: DBHandler,
        currency: Asset,
        *,
        purchase: Timestamp,
        supply: Timestamp,
        redemption: Timestamp,
        sale_time: Timestamp,
        paired_supply: bool,
        paired_return: bool,
        credit: str,
) -> tuple[int, int]:
    """Redeem principal and an independently bought or rewarded receipt-token balance."""
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_AAVE_V2,
    )
    credited = Timestamp(supply - 1 if credit == 'buy_first' else supply + 1)
    events = [
        *make_swap_events(purchase, spend=(currency, '100'), receive=(A_WETH, '1')),
        *reserve_events(supply, supply=True, paired=paired_supply),
    ]
    if credit == 'reward':
        events.append(make_evm_event(
            credited, HistoryEventType.RECEIVE, '0.2', HistoryEventSubType.REWARD,
            asset=AWETH, counterparty=CPT_AAVE_V2,
        ))
    else:
        events.extend(make_swap_events(credited, spend=(currency, '25'), receive=(AWETH, '0.2')))

    prices = {(AWETH, credited): 125, (A_WETH, redemption): 125, (AWETH, sale_time): 200}
    run_cost_basis(database, events, prices)
    *_, returned, sale, _ = run_cost_basis(database, [
        *reserve_events(redemption, supply=False, amount='1.2', paired=paired_return),
        *make_swap_events(sale_time, spend=(A_WETH, '1.2'), receive=(currency, '240')),
    ], prices)
    return returned, sale
