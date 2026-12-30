"""Wallet principal and accrued units for one-to-one receipt tokens."""
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.accounting.cost_basis.receipt_matching import ReceiptTokenMatcher, claim_reserve
from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ZERO
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import Any

    from rotkehlchen.accounting.cost_basis.lots import BucketLots
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


# An implicit claim must stay separate from a DEPOSIT_TO_PROTOCOL of the same asset.
CLAIM_PREFIX: Final = 'receipt-claim:'


def _implicit(claim: Bucket) -> bool:
    return claim.protocol is not None and claim.protocol.startswith(CLAIM_PREFIX)


class ClaimTransfer(NamedTuple):
    source: Bucket
    destination: Bucket
    covered: FVal
    interest: FVal


class _Position(NamedTuple):
    claim: Bucket
    amount: FVal
    supplied: bool  # A receipt token purchase alone cannot establish an opening supply.


class ReceiptClaims:
    """Track redeemable units even when a decoder omits the corresponding token leg."""

    def __init__(self, lots: BucketLots[Bucket], tokens: ReceiptTokenMatcher) -> None:
        self.tokens = tokens
        self.lots = lots
        self._index_move: Callable[[HistoryBaseEntry, Bucket, Bucket, FVal], None] | None = None
        self.positions: dict[Bucket, _Position] = {}
        self.inherited_receipts: dict[int, list[int]] = {}
        self.accrued: dict[Bucket, FVal] = {}
        self.interest: dict[int, FVal] = {}
        self.repriced_returns: set[int] = set()
        self.exchanges: dict[int, HistoryBaseEntry | None] = {}

    def for_index(
            self,
            record_move: Callable[[HistoryBaseEntry, Bucket, Bucket, FVal], None],
    ) -> ReceiptClaims:
        """Project quantities from this checkpoint without moving or pricing the real lots."""
        result = ReceiptClaims(self.lots, self.tokens)
        result._index_move = record_move
        result.accrued = self.accrued.copy()
        result.positions = self.positions.copy()
        return result

    def credit(
            self,
            event: HistoryBaseEntry,
            reserve: Bucket,
            claim: Bucket,
            amount: FVal,
            supplied: bool,
    ) -> Bucket:
        """Combine deposits, purchases, rewards and wallet transfers without realizing income."""
        if (previous := self.positions.get(reserve)) is not None:
            if _implicit(claim):
                claim = previous.claim
            elif previous.claim != claim and previous.amount > ZERO:
                # A separately decoded token now identifies a previously implicit claim.
                if self._index_move is not None:
                    self._index_move(event, previous.claim, claim, previous.amount)
                else:
                    # The move has no row of its own. Anchor the reserve's price inputs
                    # on the event that first exposes the real token, before the drain.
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

    def receive(
            self,
            event: HistoryBaseEntry,
            bucket: Bucket,
            amount: FVal | None = None,
    ) -> None:
        """Credit independently acquired tokens so their later burn is not interest."""
        if not bucket.location_label:
            return

        if (reserve := self.tokens.token_reserve(bucket)) is not None:
            self.credit(
                event, reserve, bucket,
                event.amount if amount is None else amount,
                supplied=event.identifier in self.tokens.supply_mints,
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
            (reserve := self.tokens.token_reserve(source)) is None
        ):
            return amount, amount

        if (position := self.positions.get(reserve)) is None:
            moved, supplied = ZERO, False
        else:
            if _implicit(position.claim):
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
                event, destination._replace(protocol=reserve.protocol, asset=reserve.asset),
                destination, requested, supplied,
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
            claim = token or reserve._replace(protocol=f'{CLAIM_PREFIX}{reserve.protocol}')
            return claim, ZERO, ZERO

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
            reserve = claim_reserve(event, bucket)
            claim = self.credit(
                event, reserve, bucket._replace(protocol=f'{CLAIM_PREFIX}{reserve.protocol}'),
                event.amount, supplied=True,
            )
            if self._index_move is None and _implicit(claim):
                assert event.identifier is not None
                self.lots.add_acb_sources(claim, (event.identifier,))
            return ClaimTransfer(bucket, claim, event.amount, ZERO)

        payout = destination or bucket
        source, covered, interest = self.redeem(
            claim_reserve(event, payout._replace(location_label=bucket.location_label)),
            (receipt or event).amount, bucket if receipt else None,
        )
        return ClaimTransfer(source, payout, covered, interest)

    def checkpoint(self) -> dict[str, Any]:
        return {
            'receipt_positions': [
                [reserve, claim, str(amount), supplied]
                for reserve, (claim, amount, supplied) in self.positions.items()
            ],
            'receipt_accruals': [
                [bucket, str(amount)] for bucket, amount in self.accrued.items()
            ],
        }

    def restore(self, state: Mapping[str, Any]) -> None:
        if 'receipt_positions' not in state or 'receipt_accruals' not in state:
            raise DeserializationError('Checkpoint predates wallet-level receipt claims')
        self.accrued = {Bucket(*k): FVal(v) for k, v in state['receipt_accruals']}
        self.positions.clear()
        for reserve, claim, amount, supplied in state['receipt_positions']:
            bucket = Bucket(*claim)
            key = Bucket(*reserve)
            self.positions[key] = _Position(bucket, FVal(amount), supplied)
            if (
                self.lots.settings.cost_basis_method.uses_average_cost and
                _implicit(bucket) and self.positions[key].amount > ZERO and
                not self.lots.acb_sources(bucket)
            ):
                raise DeserializationError('Checkpoint lacks implicit claim sources')
