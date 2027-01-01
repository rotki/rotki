"""One EUR acquisition cost for the household's digital assets (CGI article 150 VH bis).

BOI-RPPM-PVBMC-30-20 §§ 50, 70, 100, 110 and 140:
https://bofip.impots.gouv.fr/bofip/11968-PGP.html/identifiant=BOI-RPPM-PVBMC-30-20-20190902
"""
import json
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.french_bridges import bridge_id
from rotkehlchen.accounting.cost_basis.lots import (
    BASIS_DEPENDENCY_EVENT_IDS,
    BasisSource,
    CostBasisDirection,
)
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_KFEE
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.utils.misc import ts_ms_to_sec

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from typing import Protocol

    from rotkehlchen.accounting.cost_basis.claims import ReceiptClaims
    from rotkehlchen.accounting.cost_basis.lots import BucketLots, Eth2ReceiveBreakdown
    from rotkehlchen.accounting.cost_basis.matched_transfers import AssetMovementMatches
    from rotkehlchen.accounting.cost_basis.price_impact import PnlPriceDependencies
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.data_issues.types import MissingPriceDirection
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.tasks.historical_balances import Bucket
    from rotkehlchen.types import Price, Timestamp, TimestampMS

    class FranceCostBasisHost(Protocol):
        """Inventory and historical pricing owned by the materialization pass."""

        claims: ReceiptClaims
        lots: BucketLots[Bucket]
        ignored_asset_ids: set[str]

        def get_price(self, asset: Asset, timestamp: Timestamp) -> Price | None: ...

        def record_missing_price(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                direction: MissingPriceDirection,
                amount: FVal | None = None,
        ) -> None: ...


_CAPITAL: Final = 'france_capital'
_UNPRICED: Final = 'france_unpriced_event_id'
GROSS_PROCEEDS: Final = 'gross_proceeds'
PORTFOLIO_VALUE: Final = 'portfolio_value'


class PortfolioDisposal(NamedTuple):
    basis: FVal | None
    remaining: FVal | None
    spend_value: FVal | None
    realized_pnl: FVal | None
    dependencies: Sequence[int]
    metadata: dict[str, str | int]


class FrancePortfolio:
    """Track remaining investment independently of the lots used for physical inventory.

    All wallets and protocol balances participate in the valuation. A disposal needs one
    quote per other asset held at that instant. No prior lots or market prices are replayed
    to calculate the capital attributable to this sale.
    """

    def __init__(
            self,
            host: FranceCostBasisHost,
            matches: AssetMovementMatches | None,
    ) -> None:
        self.host = host
        self.capital = ZERO
        # A deposit remains part of the portfolio while its receipt is pending. A
        # checkpoint cannot cut through a transfer, so these claims are transient.
        self.pending_pool: dict[int, tuple[str, FVal]] = {}
        # A standalone bridge or exchange transfer leaves the wallet before its arrival.
        self.in_transit: dict[str, FVal] = {}
        # Identified deposits cannot be settled by an unrelated anonymous receipt.
        self.unmatched_bridges: dict[str, FVal] = {}
        self.conflicting_receipts = matches.conflicting_receipts if matches else frozenset()
        self.taxed_returns: set[int] = set()
        self.quote_timestamp: Timestamp | None = None
        self.unpriced_event_id: int | None = None
        self.retained: dict[int, tuple[FVal, int | None]] = {}
        # A same-pool match keeps a copy in transit for attribution only. Other matches
        # actually move the source units out of the wallet while the receipt is pending.
        self.transit_assets: dict[Bucket, str] = {}

    def serialize(self) -> dict[str, str | int]:
        """Checkpoint the investment and the first price gap that prevents valuing it."""
        result: dict[str, str | int] = {_CAPITAL: str(self.capital)}
        if self.unpriced_event_id is not None:
            result[_UNPRICED] = self.unpriced_event_id
        return result

    def checkpoint(self) -> dict[str, Any]:
        """Persist pending quantities only in checkpoints. Retained rows replay both legs."""
        return {
            **self.serialize(),
            'france_in_transit': {asset: str(amount) for asset, amount in self.in_transit.items()},
            'france_unmatched_bridges': {
                asset: str(amount) for asset, amount in self.unmatched_bridges.items()
            },
        }

    def restore(self, state: Mapping[str, Any]) -> None:
        try:
            self.in_transit = {
                asset: FVal(amount) for asset, amount in state['france_in_transit'].items()
            }
            self.unmatched_bridges = {
                asset: FVal(amount) for asset, amount in state['france_unmatched_bridges'].items()
            }
            self.capital = FVal(state[_CAPITAL])
            self.unpriced_event_id = state.get(_UNPRICED)
        except (KeyError, TypeError, ValueError) as e:
            raise DeserializationError('Invalid French portfolio checkpoint') from e
        if not self.capital.num.is_finite() or self.capital < ZERO or (
            self.unpriced_event_id is not None and not isinstance(self.unpriced_event_id, int)
        ):
            raise DeserializationError('Invalid French portfolio capital or price dependency')

    def load_retained_rows(
            self,
            cursor: DBCursor,
            start_ts: TimestampMS,
            from_ts: TimestampMS,
    ) -> None:
        """Replay the capital saved on unchanged rows between the checkpoint and stale range."""
        for event_id, raw in cursor.execute(
            'SELECT event_identifier, lots_consumed_json FROM event_cost_basis '
            'WHERE timestamp >= ? AND timestamp < ? AND lots_consumed_json LIKE ? ORDER BY id',
            (start_ts, from_ts, f'%"{_CAPITAL}"%'),
        ):
            metadata = json.loads(raw)
            if isinstance(metadata, list):
                metadata = metadata[0]
            self.retained[event_id] = FVal(metadata[_CAPITAL]), metadata.get(_UNPRICED)

    def replay(self, event_id: int) -> None:
        if (state := self.retained.pop(event_id, None)) is not None:
            self.capital, self.unpriced_event_id = state

    def acquire(
            self,
            event: HistoryBaseEntry,
            basis_per_unit: FVal,
            basis_source: BasisSource,
            total: FVal | None,
            breakdown: Eth2ReceiveBreakdown | None,
            dependencies: Sequence[int],
    ) -> FVal | None:
        """Add the contribution once and return the total to persist for the overlay and CSV."""
        if basis_source == BasisSource.FREE_ACQUISITION or event.asset == A_KFEE:
            return ZERO

        if event.identifier in self.taxed_returns:
            # The burn rule disposed of principal, so its reacquisition adds cost too.
            total = event.amount * basis_per_unit

        if basis_source == BasisSource.ZERO_COST:
            if self.unpriced_event_id is None:
                self.unpriced_event_id = dependencies[0] if dependencies else event.identifier
            return None  # Neither a partial fee total nor a missing quote is a known zero.

        if breakdown is not None and total is None:
            total = breakdown.reward_amount * breakdown.reward_basis_per_unit

        self.capital += total if total is not None else event.amount * basis_per_unit
        return total

    def transfer_out(self, event: HistoryBaseEntry, asset: str, amount: FVal) -> None:
        if amount <= ZERO:
            return

        balances = self.in_transit if bridge_id(event) is None else self.unmatched_bridges
        balances[asset] = balances.get(asset, ZERO) + amount

    def transfer_in(self, event: HistoryBaseEntry, asset: str) -> None:
        """Only anonymous movements can draw on the unidentified transit balance."""
        if bridge_id(event) is None and (pending := self.in_transit.pop(asset, ZERO)) > event.amount:  # noqa: E501
            self.in_transit[asset] = pending - event.amount

    def _positions(self) -> Iterator[tuple[str, FVal]]:
        """Include pending claims but skip transit copies used only for lot attribution."""
        yield from self.in_transit.items()
        yield from self.unmatched_bridges.items()
        yield from self.pending_pool.values()
        for claim, amount in self.host.claims.accrued.items():
            if claim.asset not in self.host.ignored_asset_ids:
                yield claim.asset, amount
        for bucket, amount in self.host.lots.active_balances():
            if bucket.location == ASSET_MOVEMENT_TRANSIT_LOCATION:
                if (asset := self.transit_assets.get(bucket)) is None:
                    continue
            else:
                asset = bucket.asset
            if asset == A_KFEE.identifier or asset in self.host.ignored_asset_ids:
                continue
            yield asset, amount

    def _holdings(self) -> dict[str, FVal]:
        """Sum current bucket quantities without traversing the acquisition heaps."""
        holdings: defaultdict[str, FVal] = defaultdict(lambda: ZERO)
        for asset, amount in self._positions():
            holdings[asset] += amount
        return holdings

    @property
    def remaining(self) -> FVal | None:
        return self.capital if self.unpriced_event_id is None else None

    def finish_expense(self, bucket: Bucket) -> dict[str, str | int]:
        """A non-transfer debit can consume the last units without realizing a gain."""
        if (
            self.host.lots.amount_remaining(bucket) != ZERO or
            next(self._positions(), None) is not None
        ):
            return {}

        self.capital = ZERO
        self.unpriced_event_id = None
        return self.serialize()

    def _value_before_sale(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            amount: FVal,
            gross: FVal | None,
            holdings: Mapping[str, FVal],
            sale_rates: Mapping[Asset, FVal] | None,
    ) -> FVal | None:
        """Add back the sold units and value the remaining units at the same execution price."""
        value = gross
        for asset, quantity in holdings.items():
            if asset == bucket.asset:
                if value is not None and gross is not None:
                    value += quantity * gross / amount
                continue
            # Value other legs sold together at the same gross execution rates throughout.
            held_asset = Asset(asset)
            price = sale_rates.get(held_asset) if sale_rates is not None else None
            if price is None:
                price = self.host.get_price(held_asset, ts_ms_to_sec(event.timestamp))
            if price is None:
                self.host.record_missing_price(
                    event=event,
                    bucket=bucket._replace(asset=asset),
                    direction='spend',
                    amount=quantity,
                )
                value = None
            elif value is not None:
                value += quantity * price
        return value

    def dispose(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            amount: FVal,
            gross: FVal | None,
            net: FVal | None,
            sale_rates: Mapping[Asset, FVal] | None,
            expense: bool,
            taxable: bool,
            lots: list[dict[str, str | int | bool]],
            dependencies: Sequence[int],
    ) -> PortfolioDisposal:
        """Allocate capital using the gross consideration before deducting disposal fees.

        The inventory has already been debited. A missing valuation also invalidates later
        allocations until all holdings are gone or the missing price is supplied.
        """
        assert event.identifier is not None
        if not taxable and gross is None:
            # BOFiP §100 includes the market value of gifts in earlier disposals.
            if (price := self.host.get_price(event.asset, ts_ms_to_sec(event.timestamp))) is None:
                self.host.record_missing_price(event, bucket, 'spend')
            else:
                gross = price * amount

        if isinstance(event, EthWithdrawalEvent):
            # A validator exit can move principal and realize a loss on different units.
            amount = sum((
                FVal(lot.get('amount_consumed', lot.get('uncovered_amount', '0')))
                for lot in lots if not lot.get('moved')
            ), start=ZERO)

        holdings = self._holdings()
        value = self._value_before_sale(event, bucket, amount, gross, holdings, sale_rates)
        basis = None
        if self.unpriced_event_id is not None:
            if self.unpriced_event_id != event.identifier:
                dependencies = (*dependencies, self.unpriced_event_id)
        elif value is None or value <= ZERO or gross is None:
            self.unpriced_event_id = event.identifier
        else:
            basis = self.capital if gross == value else self.capital * gross / value
            self.capital -= basis

        if len(holdings) == 0:
            self.capital = ZERO
            self.unpriced_event_id = None

        metadata = self.serialize()
        if gross is not None:
            metadata[GROSS_PROCEEDS] = str(gross)
        if value is not None:
            metadata[PORTFOLIO_VALUE] = str(value)
        if basis is not None:
            # Exports split a disposal by physical lot. Attribute the portfolio allocation
            # pro rata so that the original FIFO prices never determine a realized gain.
            unit_basis = str(basis / amount)
            for lot in lots:
                if 'lot_id' in lot and not lot.get('moved'):
                    lot['basis_per_unit'] = unit_basis
                    lot['taxable'] = taxable

        return PortfolioDisposal(
            basis=basis,
            remaining=self.remaining,
            spend_value=net if taxable else gross,
            realized_pnl=ZERO if not taxable else (
                None if basis is None or net is None else (ZERO if expense else net) - basis
            ),
            dependencies=dependencies,
            metadata=metadata,
        )


def trace_portfolio_prices(
        cursor: DBCursor,
        dependencies: PnlPriceDependencies,
        last_row_id: int,
) -> None:
    """Link every price gap to affected sales, including sales after a checkpoint.

    Walk capital changes backwards. Negative row IDs form a shared chain of unpriced
    sales, so each missing purchase needs one edge regardless of the number of sales.
    Liquidation ends the chain but the closing sale still depends on earlier prices.
    """
    targets = dependencies.unpriced_event_ids & dependencies.basis_spend_ids
    if not targets:
        return

    later: int | None = None
    for row_id, event_id, direction, source, raw in cursor.execute(
        'SELECT id, event_identifier, direction, basis_source, lots_consumed_json '
        'FROM event_cost_basis WHERE id<=? AND lots_consumed_json LIKE ? ORDER BY id DESC',
        (last_row_id, f'%"{_CAPITAL}"%'),
    ):
        data = json.loads(raw)
        metadata = data[0] if isinstance(data, list) else data
        if _UNPRICED not in metadata:
            if not targets:
                break
            later = None
        if direction == CostBasisDirection.SPEND.value:
            if later is not None:
                dependencies.price_consumers[event_id].add(later)
            if event_id in targets:
                targets.remove(event_id)
                node = -row_id
                dependencies.lot_consumers[node].add(event_id)
                if later is not None:
                    dependencies.lot_consumers[node].add(later)
                later = node
        elif later is not None and source == BasisSource.ZERO_COST.value:
            for price_id in metadata.get(BASIS_DEPENDENCY_EVENT_IDS, ()) or (event_id,):
                dependencies.price_consumers[price_id].add(later)
