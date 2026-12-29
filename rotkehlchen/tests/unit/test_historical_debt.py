from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import is_liability_token
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.balances.historical_debt import daily_loan_balances
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.morpho_blue.constants import CPT_MORPHO_BLUE
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.constants.assets import A_ETH, A_USDC, A_WETH_OPT
from rotkehlchen.constants.timing import DAY_IN_MILLISECONDS, DAY_IN_SECONDS
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_OPTIMISM
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.user_messages import MessagesAggregator


@pytest.mark.parametrize(('protocol', 'symbol', 'expected'), [
    (CPT_AAVE_V2, 'variableDebtUSDC', True),
    (CPT_AAVE_V2, 'stableDebtWETH', True),
    (CPT_AAVE_V3, 'variableDebtEthUSDC', True),
    (CPT_SPARK, 'variableDebtUSDC.e', True),
    (CPT_SPARK, 'stableDebtUSDC.e', True),
    (CPT_SPARK, 'spUSDC.e', False),
    (CPT_AAVE_V2, 'aUSDC', False),
    (None, 'variableDebtUSDC', False),
])
def test_netvalue_debt_token_classification(
        protocol: str | None,
        symbol: str,
        expected: bool,
) -> None:
    assert is_liability_token(protocol, symbol) is expected


def test_principal_by_market(database: DBHandler, messages_aggregator: MessagesAggregator) -> None:
    """An excess payment on one market must not reduce principal owed on another."""
    events = [
        EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS(day * DAY_IN_MILLISECONDS),
            location=LOCATION_ETHEREUM,
            location_label=TEST_ADDR1,
            event_type=HistoryEventType.RECEIVE if amount > 0 else HistoryEventType.SPEND,
            event_subtype=(
                HistoryEventSubType.GENERATE_DEBT if amount > 0 else
                HistoryEventSubType.PAYBACK_DEBT
            ),
            asset=A_USDC,
            amount=FVal(abs(amount)),
            counterparty=CPT_MORPHO_BLUE,
            extra_data={'market_id': market},
        )
        for day, market, amount in [(1, 'a', 100), (2, 'b', 40), (3, 'a', -102), (4, 'b', -20)]
    ]
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=events)
    assert process_historical_balances(database, messages_aggregator)
    with database.conn.read_ctx() as cursor:
        assert daily_loan_balances(
            cursor=cursor,
            opening_day=Timestamp(2 * DAY_IN_SECONDS),
            end_ms=TimestampMS(4 * DAY_IN_MILLISECONDS),
            excluded="SELECT value FROM multisettings WHERE name='ignored_asset'",
            bindings=(),
        ) == {
            2 * DAY_IN_SECONDS: {A_USDC.identifier: FVal(140)},
            3 * DAY_IN_SECONDS: {A_USDC.identifier: FVal(40)},
        }


@pytest.mark.parametrize('native_borrow', [True, False])
def test_compound_native_debt(database: DBHandler, native_borrow: bool) -> None:
    """The bulker pays ETH, but the same Comet loan can settle in WETH."""
    borrowed, repaid = (A_ETH, A_WETH_OPT) if native_borrow else (A_WETH_OPT, A_ETH)
    events = [
        make_evm_event(
            timestamp=Timestamp(day * DAY_IN_SECONDS), location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND if day > 2 else HistoryEventType.RECEIVE,
            event_subtype=subtype, asset=asset, amount=amount,
            counterparty=CPT_COMPOUND_V3 if day != 2 else None,
        ) for day, asset, amount, subtype in (
            (1, borrowed, '2', HistoryEventSubType.GENERATE_DEBT),
            (2, repaid, '1', HistoryEventSubType.NONE),
            (3, repaid, '1', HistoryEventSubType.PAYBACK_DEBT),
            (4, A_WETH_OPT, '1', HistoryEventSubType.PAYBACK_DEBT),
        )
    ]
    events[-1].extra_data = {'is_liquidation': True}
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, events)
    assert process_historical_balances(database, database.msg_aggregator)
    result = HistoricalBalancesManager(database).get_historical_netvalue(
        Timestamp(0), Timestamp(4 * DAY_IN_SECONDS), changes_only=True,
    )
    assert result.processing_stops == 0
    assert result.debts == {
        day * DAY_IN_SECONDS: {borrowed.identifier: amount}
        for day, amount in [(1, 2), (3, 1), (4, 0)]
    }
    assert result.balances[Timestamp(3 * DAY_IN_SECONDS)] == {repaid.identifier: 0}
    assert result.balances[Timestamp(4 * DAY_IN_SECONDS)] == {}
