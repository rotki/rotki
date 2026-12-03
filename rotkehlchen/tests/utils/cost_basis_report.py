"""Shared test builders for history-based PnL report summary and export tests."""
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.timing import DAY_IN_SECONDS
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import CostBasisMethod, Price, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash

DAY: Final = DAY_IN_SECONDS


def make_evm_event(
        timestamp: Timestamp,
        event_type: HistoryEventType,
        amount: str = '1',
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: ChecksumEvmAddress = TEST_ADDR1,
        counterparty: str | None = None,
        notes: str | None = None,
        tx_ref: EVMTxHash | None = None,
        sequence_index: int = 0,
        address: ChecksumEvmAddress | None = None,
) -> EvmEvent:
    """Create an `EvmEvent` with sensible defaults for cost-basis report tests."""
    return EvmEvent(
        tx_ref=make_evm_tx_hash() if tx_ref is None else tx_ref,
        sequence_index=sequence_index,
        timestamp=TimestampMS(timestamp * 1000),
        location=location,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
        location_label=location_label,
        counterparty=counterparty,
        notes=notes,
        address=address,
    )


def add_accounting_rule(
        database: DBHandler,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        counterparty: str | None = None,
        taxable: bool = True,
        count_cost_basis_pnl: bool = True,
        count_entire_amount_spend: bool = False,
        accounting_treatment: TxAccountingTreatment | None = None,
        event_ids: list[int] | None = None,
) -> int:
    """Insert an accounting rule with no linked settings and return its rule id."""
    return DBAccountingRules(database).add_accounting_rule(
        event_type=event_type,
        event_subtype=event_subtype,
        counterparty=counterparty,
        event_ids=event_ids,
        rule=BaseEventSettings(
            taxable=taxable,
            count_cost_basis_pnl=count_cost_basis_pnl,
            count_entire_amount_spend=count_entire_amount_spend,
            accounting_treatment=accounting_treatment,
        ),
        links={},
    )


def run_cost_basis(
        database: DBHandler,
        events: Sequence[HistoryBaseEntry] = (),
        price_map: (
            Mapping[tuple[Asset, Timestamp], int | str | FVal | None] |
            Callable[[Asset, Asset, Timestamp], Price] |
            None
        ) = None,
        method: CostBasisMethod | None = None,
        **settings: Any,
) -> list[int]:
    """Optionally update settings, insert `events`, and run cost basis with mocked prices.

    `price_map` may be either a `(asset, timestamp) -> price | None` mapping (where missing/`None`
    raises `NoPriceForGivenTimestamp`) or a direct `query_historical_price` callable.
    Settings are updated only when `method` or `**settings` are provided.
    """
    if method is not None:
        settings['cost_basis_method'] = method

    ids: list[int] = []
    if len(settings) > 0 or len(events) > 0:
        with database.user_write() as write_cursor:
            if len(settings) > 0:
                database.set_settings(write_cursor, ModifiableDBSettings(**settings))
            events_db = DBHistoryEvents(database)
            for event in events:
                eid = events_db.add_history_event(write_cursor=write_cursor, event=event)
                assert eid is not None
                ids.append(eid)

    if callable(price_map):
        def query_historical_price(
                from_asset: Asset,
                to_asset: Asset,
                timestamp: Timestamp,
        ) -> Price:
            return price_map(from_asset, to_asset, timestamp)
    else:
        prices = {} if price_map is None else dict(price_map)

        def query_historical_price(
                from_asset: Asset,
                to_asset: Asset,
                timestamp: Timestamp,
        ) -> Price:
            val = prices.get((from_asset, timestamp))
            if val is None:
                raise NoPriceForGivenTimestamp(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    time=timestamp,
                )
            return Price(FVal(val))

    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as historian:
        historian.return_value.query_historical_price = query_historical_price
        assert process_cost_basis(database, database.msg_aggregator) is True

    return ids
