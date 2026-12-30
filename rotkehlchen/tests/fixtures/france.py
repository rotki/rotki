"""Shared fixtures and reserve legs for French cost basis histories."""
from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants.assets import A_EUR, A_WETH
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    make_evm_event,
    run_cost_basis,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent

__all__ = ['french_accounting', 'french_redemption_rules']

A3CRV: Final = Asset('eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900')
ADAI: Final = Asset('eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3')
AWETH: Final = Asset('eip155:1/erc20:0x030bA81f1c18d280636F32af80b9AAd02Cf0854e')
JANUARY: Final = Timestamp(1704067200)
FEBRUARY: Final = Timestamp(1706745600)
MARCH: Final = Timestamp(1709251200)
AUGUST: Final = Timestamp(1722470400)
NEXT_YEAR: Final = Timestamp(1740787200)


@pytest.fixture
def french_accounting(database: DBHandler) -> None:
    add_accounting_rule(
        database, HistoryEventType.TRADE, HistoryEventSubType.SPEND,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    run_cost_basis(
        database,
        method=CostBasisMethod.FRANCE,
        main_currency=A_EUR,
        wallet_based_cost_tracking=True,
        include_crypto2crypto=True,
        include_fees_in_cost_basis=False,
        taxfree_after_period=31536000,
    )


@pytest.fixture
def french_redemption_rules(database: DBHandler) -> None:
    for kind, subtype in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED),
    ):
        add_accounting_rule(
            database, kind, subtype, taxable=False, count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        )
    for protocol in (CPT_AAVE_V2, CPT_WETH, CPT_CURVE):
        add_accounting_rule(
            database, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, protocol,
            taxable=False, count_cost_basis_pnl=False,
        )


def reserve_events(
        timestamp: Timestamp,
        *,
        supply: bool,
        amount: str = '1',
        paired: bool = True,
        second_wallet: bool = False,
        asset: Asset = A_WETH,
        token_asset: Asset = AWETH,
) -> list[EvmEvent]:
    account = TEST_ADDR2 if second_wallet else TEST_ADDR1
    tx = make_evm_tx_hash()
    cash = make_evm_event(
        timestamp, HistoryEventType.DEPOSIT if supply else HistoryEventType.WITHDRAWAL, amount,
        HistoryEventSubType.DEPOSIT_FOR_WRAPPED if supply else HistoryEventSubType.REDEEM_WRAPPED,
        asset=asset, counterparty=CPT_AAVE_V2, tx_ref=tx, location_label=account,
        sequence_index=int(paired and not supply),
    )
    if not paired:
        return [cash]

    token = make_evm_event(
        timestamp, HistoryEventType.RECEIVE if supply else HistoryEventType.SPEND, amount,
        HistoryEventSubType.RECEIVE_WRAPPED if supply else HistoryEventSubType.RETURN_WRAPPED,
        asset=token_asset, counterparty=CPT_AAVE_V2, tx_ref=tx, location_label=account,
        sequence_index=int(supply),
    )
    return [cash, token] if supply else [token, cash]
