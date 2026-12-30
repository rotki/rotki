"""Shared fixtures for French cost basis histories."""
from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants.assets import A_EUR
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    run_cost_basis,
)
from rotkehlchen.types import CostBasisMethod, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

__all__ = ['french_accounting', 'french_redemption_rules']

A3CRV: Final = Asset('eip155:1/erc20:0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900')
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
