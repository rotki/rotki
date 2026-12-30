"""Wallet claims on Aave V2 reserves, independent of the owner's tax lot pool."""
from collections import deque
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.assets.asset import Asset, is_liability_token
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.ethereum.modules.aave.v2.constants import ETH_GATEWAYS
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_WETH
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import Any

    from rotkehlchen.accounting.cost_basis.lots import BucketLots
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import EVMTxHash, TimestampMS

    type _Supply = tuple[EVMTxHash, TimestampMS, Bucket, FVal]


# An unobserved aToken claim is distinct from a plain DEPOSIT_TO_PROTOCOL of the asset.
AAVE_V2_CLAIM: Final = f'{CPT_AAVE_V2}:claim'


def aave_reserve(bucket: Bucket) -> Bucket:
    """The native gateway supplies and redeems the chain's wrapped reserve."""
    chain = location_to_chain(bucket.location)
    if (
        bucket.asset == chain.get_native_token_id() and
        (wrapped := CHAIN_TO_WRAPPED_TOKEN.get(chain)) is not None
    ):
        return bucket._replace(asset=wrapped.identifier)
    return bucket


class ClaimTransfer(NamedTuple):
    source: Bucket
    destination: Bucket
    covered: FVal
    interest: FVal


class _Position(NamedTuple):
    claim: Bucket
    amount: FVal
    supplied: bool  # An aToken purchase alone cannot establish an opening supply.


class AaveV2Claims:
    """Track redeemable units even when a decoder omits the corresponding aToken leg."""

    def __init__(self, lots: BucketLots[Bucket]) -> None:
        self.lots = lots
        self._index_move: Callable[[HistoryBaseEntry, Bucket, Bucket, FVal], None] | None = None
        self.positions: dict[Bucket, _Position] = {}
        self.inherited_receipts: dict[int, list[int]] = {}
        self._underlyings: dict[str, str | None] = {}
        self.accrued: dict[Bucket, FVal] = {}
        self.interest: dict[int, FVal] = {}
        self.repriced_returns: set[int] = set()
        self.exchanges: dict[int, HistoryBaseEntry | None] = {}
        self.supply_mints: dict[int, int] = {}
        self._early_mints: dict[int, int] = {}

    def for_index(
            self,
            record_move: Callable[[HistoryBaseEntry, Bucket, Bucket, FVal], None],
    ) -> AaveV2Claims:
        """Project quantities from this checkpoint without moving or pricing the real lots."""
        result = AaveV2Claims(self.lots)
        result._index_move = record_move
        result.accrued = self.accrued.copy()
        result.positions = self.positions.copy()
        result._underlyings = self._underlyings.copy()
        result.supply_mints = self.supply_mints
        return result

    @staticmethod
    def _index_token(identifier: str) -> str | None:
        if '/erc20:' not in identifier:
            return None

        try:
            token = Asset(identifier).resolve_to_evm_token()
        except (UnknownAsset, WrongAssetType):
            return None  # An unidentified asset cannot establish a reserve relationship.

        if (
            token.protocol != CPT_AAVE_V2 or is_liability_token(token.protocol, token.symbol) or
            not token.underlying_tokens or len(token.underlying_tokens) != 1
        ):
            return None

        return token.underlying_tokens[0].get_identifier(token.chain_id)

    def credit(
            self,
            event: HistoryBaseEntry,
            reserve: Bucket,
            claim: Bucket,
            amount: FVal,
            supplied: bool,
    ) -> Bucket:
        """Combine deposits, purchases, rewards and wallet transfers without realizing income."""
        if claim.protocol != AAVE_V2_CLAIM:
            self._underlyings[claim.asset] = reserve.asset

        if (previous := self.positions.get(reserve)) is not None:
            if claim.protocol == AAVE_V2_CLAIM:
                claim = previous.claim
            elif previous.claim != claim and previous.amount > ZERO:
                # A separately decoded aToken now identifies a previously implicit claim.
                if self._index_move is not None:
                    self._index_move(event, previous.claim, claim, previous.amount)
                else:
                    # The move has no row of its own. Anchor the reserve's price inputs
                    # on the event that first exposes the real aToken, before the drain.
                    if sources := self.lots.acb_sources(previous.claim):
                        assert event.identifier is not None
                        self.inherited_receipts.setdefault(event.identifier, []).extend(sources)
                    self.lots.transfer(
                        source=previous.claim, destination=claim,
                        asset=Asset(previous.claim.asset), amount=previous.amount, event=event,
                    )
            amount += previous.amount
            supplied |= previous.supplied
        self.positions[reserve] = _Position(claim, amount, supplied)
        return claim

    def _underlying(self, asset: str) -> str | None:
        if asset not in self._underlyings:
            self._underlyings[asset] = self._index_token(asset)
        return self._underlyings[asset]

    def native_gateway(self, leg: HistoryBaseEntry) -> str | None:
        """Only a known aWETH burn or ETH payout can bridge two tracked wallets."""
        if (
            isinstance(leg, EvmEvent) and leg.counterparty == CPT_AAVE_V2 and
            leg.location == LOCATION_ETHEREUM and leg.address in ETH_GATEWAYS and (
                (leg.event_subtype == HistoryEventSubType.REDEEM_WRAPPED and leg.asset == A_ETH) or
                (leg.event_subtype == HistoryEventSubType.RETURN_WRAPPED and
                 self._underlying(leg.asset.identifier) == A_WETH.identifier)
            )
        ):
            return leg.address
        return None

    def matches_redemption(self, burn: EvmEvent, receipt: EvmEvent) -> bool:
        """A gateway can pay a different tracked wallet for the burn wallet's reserve."""
        if burn.amount != receipt.amount:
            return False

        reserve = aave_reserve(Bucket(
            receipt.location, burn.location_label, None, receipt.asset.identifier,
        ))
        underlying = self._underlying(burn.asset.identifier)
        if underlying != reserve.asset:
            return False
        if burn.location_label == receipt.location_label:
            return True

        return (
            (gateway := self.native_gateway(burn)) is not None and
            gateway == self.native_gateway(receipt)
        )

    def index_supply_mints(
            self,
            group: list[HistoryBaseEntry],
            reserved: set[int],
            rules: CostBasisRules,
            ignored_asset_ids: set[str],
    ) -> tuple[set[int], list[HistoryBaseEntry]]:
        """Associate physical mints before inferring missing legs, independently of pricing.

        A supply on behalf of another wallet can leave a plain aToken mint from the zero
        address. Only the mint credits the beneficiary. Its actual quantity enters both
        the lookahead and the priced replay through receive(). Return deposits without
        a visible mint separately from legs with conflicting assignments.
        """
        supplies: dict[_Supply, dict[str, deque[int]]] = {}
        for event in group:
            if (
                event.event_subtype != HistoryEventSubType.DEPOSIT_FOR_WRAPPED or
                event.event_type != HistoryEventType.DEPOSIT or
                not isinstance(event, EvmEvent) or event.counterparty != CPT_AAVE_V2 or
                not event.location_label or event.amount <= ZERO or event.identifier is None or
                event.identifier in reserved
            ):
                continue
            reserve = aave_reserve(Bucket(event.location, None, None, event.asset.identifier))
            key = (event.tx_ref, event.timestamp, reserve, event.amount)
            deposits = supplies.setdefault(key, {})
            deposits.setdefault(event.location_label, deque()).append(event.identifier)

        if len(supplies) == 0:
            return set(), []
        mints: dict[_Supply, list[tuple[int, str, bool]]] = {}
        for event in group:
            if (
                event.event_type != HistoryEventType.RECEIVE or
                not isinstance(event, EvmEvent) or not event.location_label or
                event.identifier is None or event.identifier in reserved
            ):
                continue
            tagged = (
                event.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED and
                event.counterparty == CPT_AAVE_V2
            )
            if not tagged and (
                event.event_subtype != HistoryEventSubType.NONE or
                event.address != ZERO_ADDRESS or event.counterparty is not None
            ):
                continue
            if (underlying := self._underlying(event.asset.identifier)) is not None:
                reserve = Bucket(event.location, None, None, underlying)
                key = (event.tx_ref, event.timestamp, reserve, event.amount)
                mints.setdefault(key, []).append((event.identifier, event.location_label, tagged))

        previous_matches = len(self.supply_mints)
        implicit: set[int] = set()
        ambiguous: set[int] = set()
        for key, by_wallet in supplies.items():
            candidates = mints.pop(key, [])
            tagged_ids = [identifier for identifier, _, tagged in candidates if tagged]
            if len(tagged_ids) > sum(map(len, by_wallet.values())):
                # A duplicate decoded mint cannot be treated as an independent purchase.
                ambiguous.update(tagged_ids)
                for deposit_ids in by_wallet.values():
                    ambiguous.update(deposit_ids)
                continue

            unmatched: list[tuple[int, str]] = []
            for mint_id, wallet, tagged in candidates:
                if tagged and (matches := by_wallet.get(wallet)):
                    self.supply_mints[mint_id] = matches.popleft()
                else:
                    unmatched.append((mint_id, wallet))
            remaining = [deposits for deposits in by_wallet.values() if deposits]
            if len(unmatched) == 0:
                for unmatched_deposits in remaining:
                    implicit.update(unmatched_deposits)
            elif (
                len(remaining) == 1 and len(unmatched) == len(remaining[0]) and
                len({wallet for _, wallet in unmatched}) == 1
            ):
                # Equal repeated quantities remain interchangeable for a single payer
                # and beneficiary. Preserve their order within this reserve.
                for (mint_id, _), deposit_id in zip(unmatched, remaining[0], strict=True):
                    self.supply_mints[mint_id] = deposit_id
            elif remaining:
                ambiguous.update(mint_id for mint_id, _ in unmatched)
                for unmatched_deposits in remaining:
                    ambiguous.update(unmatched_deposits)

        # A plain transfer of another reserve or amount can be an unrelated acquisition.
        # A decoded supply mint contradicts the inference that no mint was emitted.
        if implicit and (unassigned := [
            identifier for group_mints in mints.values() for identifier, _, tagged in group_mints
            if tagged
        ]):
            ambiguous.update(unassigned)
            ambiguous.update(implicit)
            implicit.clear()

        if len(self.supply_mints) > previous_matches:
            self._schedule_early_mints(group, rules, ignored_asset_ids, ambiguous)
        return implicit, [event for event in group if event.identifier in ambiguous]

    def _schedule_early_mints(
            self,
            group: list[HistoryBaseEntry],
            rules: CostBasisRules,
            ignored_asset_ids: set[str],
            ambiguous: set[int],
    ) -> None:
        """Only defer a mint if doing so cannot change an intervening debit's pooled basis."""
        seen: dict[int, int] = {}
        last_debit: dict[str, int] = {}
        last_withdrawal: dict[str, int] = {}
        for idx, event in enumerate(group):
            if event.identifier is None or event.amount <= ZERO:
                continue
            if (payment := self.supply_mints.get(event.identifier)) is not None:
                seen[payment] = idx
                continue

            if (
                (mint_idx := seen.pop(event.identifier, None)) is not None and
                (rule := rules.get(event)) is not None and
                rule.accounting_treatment in (
                    TxAccountingTreatment.BASIS_TRANSFER, TxAccountingTreatment.SWAP,
                )
            ):
                mint = group[mint_idx]
                underlying = self._underlying(mint.asset.identifier)
                assert mint.identifier is not None and underlying is not None
                if (
                    event.asset.identifier not in ignored_asset_ids and
                    mint.asset.identifier not in ignored_asset_ids and
                    max(
                        last_debit.get(mint.asset.identifier, -1),
                        last_withdrawal.get(underlying, -1),
                    ) > mint_idx
                ):
                    ambiguous.update((mint.identifier, event.identifier))
                    del self.supply_mints[mint.identifier]
                else:
                    self._early_mints[mint.identifier] = event.identifier

            # All wallets share the asset's cost. An unpaired withdrawal can debit the
            # same claim even if there is no visible aToken burn.
            if event.maybe_get_direction(for_balance_tracking=True) == EventDirection.OUT:
                last_debit[event.asset.identifier] = idx
            elif (
                event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED and
                isinstance(event, EvmEvent) and event.counterparty == CPT_AAVE_V2
            ):
                reserve = aave_reserve(Bucket(event.location, None, None, event.asset.identifier))
                last_withdrawal[reserve.asset] = idx

        self.order_supply_mints(group)

    def order_supply_mints(self, events: list[HistoryBaseEntry]) -> None:
        """Delay early mints until their payments. Never advance a debit across another event."""
        if len(self._early_mints) == 0:
            return

        pending: dict[int, HistoryBaseEntry] = {}
        ordered: list[HistoryBaseEntry] = []
        for event in events:
            if event.identifier is not None and (
                deposit_id := self._early_mints.get(event.identifier)
            ) is not None:
                pending[deposit_id] = event
                continue
            ordered.append(event)
            if event.identifier is not None and (
                mint := pending.pop(event.identifier, None)
            ) is not None:
                ordered.append(mint)
        events[:] = ordered

    def receive(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            amount: FVal | None = None,
    ) -> None:
        """Credit independently acquired aTokens so their later burn is not interest."""
        if not bucket.location_label:
            return

        if (underlying := self._underlying(bucket.asset)) is not None:
            self.credit(
                event, bucket._replace(asset=underlying), bucket,
                event.amount if amount is None else amount,
                supplied=event.identifier in self.supply_mints,
            )

    def _remove_accrual(self, claim: Bucket, amount: FVal) -> None:
        """Only units above the principal can reduce the wallet's observed accrual."""
        if ZERO < amount < (known := self.accrued.pop(claim, ZERO)):
            self.accrued[claim] = known - amount

    def debit(
            self,
            event: HistoryBaseEntry,
            source: Bucket,
            destination: Bucket | None = None,
            *,
            amount: FVal | None = None,
    ) -> tuple[FVal, FVal]:
        """Return the wallet's covered units and the quantity that needs a basis.

        A sale needs basis for every unit sold. An owned transfer of a known supply
        moves only principal, leaving uncredited interest to the eventual redemption.
        Without evidence of supply an excess is missing history, even on a transfer.
        """
        if amount is None:
            amount = event.amount
        if (
            not source.location_label or (len(self.positions) == 0 and destination is None) or
            (underlying := self._underlying(source.asset)) is None
        ):
            return amount, amount

        reserve = source._replace(asset=underlying)
        if (position := self.positions.get(reserve)) is None:
            moved, supplied = ZERO, False
        else:
            if position.claim.protocol == AAVE_V2_CLAIM:
                self.credit(event, reserve, source, ZERO, supplied=False)
                position = self.positions[reserve]
            moved, supplied = min(amount, position.amount), position.supplied
            self.positions[reserve] = position._replace(amount=position.amount - moved)
            self._remove_accrual(position.claim, amount - moved)

        requested = amount
        if destination is not None:
            if supplied:
                requested = moved
                if (excess := amount - moved) > ZERO:
                    self.accrued[destination] = self.accrued.get(destination, ZERO) + excess
            self.credit(
                event, destination._replace(asset=underlying), destination,
                requested, supplied,
            )
        return moved, requested

    def redeem(
            self,
            reserve: Bucket,
            amount: FVal,
            token: Bucket | None = None,
    ) -> tuple[Bucket, FVal, FVal]:
        """Return the physical claim, covered units and interest. Keep unknown units unpriced."""
        if (position := self.positions.get(reserve)) is None or (
            token is None and not position.supplied
        ):
            return token or reserve._replace(protocol=AAVE_V2_CLAIM), ZERO, ZERO

        covered = min(amount, position.amount)
        self.positions[reserve] = position._replace(amount=position.amount - covered)
        self._remove_accrual(position.claim, amount - covered)
        return position.claim, covered, amount - covered if position.supplied else ZERO

    def custom_return(
            self,
            receipt: HistoryBaseEntry,
            reserve: Bucket,
            token: Bucket | None = None,
    ) -> tuple[Bucket, FVal, FVal]:
        """Debit principal separately from the rule that values the withdrawal.

        A complete split may have zero interest. For an unknown opening balance,
        leave the split unspecified so a taxable receipt keeps its ordinary treatment.
        """
        claim, covered, reward = self.redeem(reserve, receipt.amount, token)
        principal = receipt.amount - reward
        if covered == principal:
            assert receipt.identifier is not None
            self.interest[receipt.identifier] = reward
        return claim, covered, principal

    def exchange(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            receipt: HistoryBaseEntry | None = None,
            destination: Bucket | None = None,
    ) -> ClaimTransfer:
        """Apply the same wallet principal cap during lookahead and priced replay."""
        if event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED:
            claim = self.credit(
                event, aave_reserve(bucket), bucket._replace(protocol=AAVE_V2_CLAIM),
                event.amount, supplied=True,
            )
            if self._index_move is None and claim.protocol == AAVE_V2_CLAIM:
                assert event.identifier is not None
                self.lots.add_acb_sources(claim, (event.identifier,))
            return ClaimTransfer(bucket, claim, event.amount, ZERO)

        payout = destination or bucket
        source, covered, interest = self.redeem(
            aave_reserve(payout._replace(location_label=bucket.location_label)),
            (receipt or event).amount, bucket if receipt else None,
        )
        return ClaimTransfer(source, payout, covered, interest)

    def checkpoint(self) -> dict[str, Any]:
        return {
            'aave_v2_positions': [
                [reserve, claim, str(amount), supplied]
                for reserve, (claim, amount, supplied) in self.positions.items()
            ],
            'aave_v2_wallet_accruals': [
                [bucket, str(amount)] for bucket, amount in self.accrued.items()
            ],
        }

    def restore(self, state: Mapping[str, Any]) -> None:
        if 'aave_v2_positions' not in state or 'aave_v2_wallet_accruals' not in state:
            raise DeserializationError('Checkpoint predates wallet-level aToken accrual')
        self.accrued = {Bucket(*k): FVal(v) for k, v in state['aave_v2_wallet_accruals']}
        self.positions.clear()
        self._underlyings.clear()
        for reserve, claim, amount, supplied in state['aave_v2_positions']:
            bucket = Bucket(*claim)
            key = Bucket(*reserve)
            self.positions[key] = _Position(bucket, FVal(amount), supplied)
            if (
                self.lots.settings.cost_basis_method.uses_average_cost and
                bucket.protocol == AAVE_V2_CLAIM and self.positions[key].amount > ZERO and
                not self.lots.acb_sources(bucket)
            ):
                raise DeserializationError('Checkpoint lacks implicit Aave V2 claim sources')
            if bucket.protocol != AAVE_V2_CLAIM:
                self._underlyings[bucket.asset] = key.asset
