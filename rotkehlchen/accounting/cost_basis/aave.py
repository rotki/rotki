"""Wallet claims on Aave V2 reserves, independent of the owner's tax lot pool."""
from collections import defaultdict
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.assets.asset import Asset, is_liability_token
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.ethereum.modules.aave.v2.constants import ETH_GATEWAYS
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_WETH
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Any

    from rotkehlchen.accounting.cost_basis.lots import BucketLots
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import EVMTxHash, TimestampMS


def is_aave_gateway_return(burn: EvmEvent, receipt: EvmEvent) -> bool:
    """A native-token gateway can forward the payout to another tracked wallet."""
    return (
        burn.counterparty == CPT_AAVE_V2 and receipt.location == LOCATION_ETHEREUM and
        receipt.asset == A_ETH and burn.amount == receipt.amount and
        burn.address in ETH_GATEWAYS and burn.address == receipt.address
    )


def aave_reserve(bucket: Bucket, source: Bucket | None = None) -> Bucket:
    """Use the burn wallet for principal and the wrapped reserve for native payouts."""
    if source is not None:
        bucket = bucket._replace(location_label=source.location_label)

    chain = location_to_chain(bucket.location)
    if (
        bucket.asset == chain.get_native_token_id() and
        (wrapped := CHAIN_TO_WRAPPED_TOKEN.get(chain)) is not None
    ):
        return bucket._replace(asset=wrapped.identifier)
    return bucket


class _Position(NamedTuple):
    claim: Bucket
    amount: FVal
    supplied: bool  # An aToken purchase alone cannot establish an opening supply.


class AaveV2Claims:
    """Track redeemable units even when a decoder omits the corresponding aToken leg."""

    def __init__(self, lots: BucketLots[Bucket]) -> None:
        self.lots = lots
        self.positions: dict[Bucket, _Position] = {}
        # A transfer can reveal more units than supplied. Their value belongs to the
        # portfolio immediately, but only a withdrawal recognizes the income.
        self.accrued: dict[Bucket, FVal] = {}
        self.paired_supplies: dict[int, EvmEvent] = {}
        self.custom_returns: dict[int, HistoryBaseEntry] = {}
        self.interest: dict[int, FVal] = {}
        self._underlyings: dict[str, str | None] = {}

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
        if claim.protocol != CPT_AAVE_V2:
            self._underlyings[claim.asset] = reserve.asset

        if (previous := self.positions.get(reserve)) is not None:
            if claim.protocol == CPT_AAVE_V2:
                claim = previous.claim
            elif previous.claim != claim and previous.amount > ZERO:
                # A separately decoded aToken now identifies a previously implicit claim.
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

    def gateway(self, event: HistoryBaseEntry) -> str | None:
        """Only native payouts and known aWETH burns can cross wallets via this gateway."""
        if (
            not isinstance(event, EvmEvent) or event.counterparty != CPT_AAVE_V2 or
            event.location != LOCATION_ETHEREUM or event.address not in ETH_GATEWAYS
        ):
            return None

        if (
            event.event_subtype == HistoryEventSubType.RETURN_WRAPPED and
            self._underlying(event.asset.identifier) == A_WETH.identifier
        ) or (
            event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED and event.asset == A_ETH
        ):
            return event.address
        return None

    def compatible_return(
            self,
            burn: HistoryBaseEntry,
            receipt: HistoryBaseEntry,
            require_reserve: bool,
    ) -> bool:
        """A known aToken cannot redeem another reserve, even in a partial transaction."""
        if not isinstance(burn, EvmEvent) or burn.counterparty != CPT_AAVE_V2:
            return not require_reserve

        reserve = aave_reserve(Bucket(
            receipt.location, burn.location_label, None, receipt.asset.identifier,
        ))
        if (underlying := self._underlying(burn.asset.identifier)) is None:
            return not require_reserve and burn.location_label == receipt.location_label
        return underlying == reserve.asset

    def _pair_supply(self, deposit: EvmEvent, mint: EvmEvent) -> None:
        assert deposit.identifier is not None and mint.identifier is not None
        self.paired_supplies[deposit.identifier] = mint
        self.paired_supplies[mint.identifier] = deposit

    def index_supplies(self, events: Sequence[HistoryBaseEntry]) -> list[HistoryBaseEntry]:
        """Pair decoded mints first and return any conflicting on-behalf-of supplies.

        For a supply on behalf of another account the decoder leaves a plain receive
        from zero. Equal deposits are interchangeable only with one payer and one
        recipient. A transfer from an existing holder cannot establish a supply.
        """
        type SupplyKey = tuple[EVMTxHash, TimestampMS, Bucket, FVal]
        deposits: defaultdict[SupplyKey, list[EvmEvent]] = defaultdict(list)
        mints: defaultdict[SupplyKey, list[EvmEvent]] = defaultdict(list)
        plain: defaultdict[SupplyKey, list[EvmEvent]] = defaultdict(list)
        unmatched: defaultdict[SupplyKey, list[EvmEvent]] = defaultdict(list)
        for event in events:
            if (
                not isinstance(event, EvmEvent) or
                (event.counterparty != CPT_AAVE_V2 and event.address != ZERO_ADDRESS) or
                not event.location_label or event.amount <= ZERO
            ):
                continue

            bucket = Bucket(event.location, event.location_label, None, event.asset.identifier)
            if (
                event.counterparty == CPT_AAVE_V2 and
                event.event_type == HistoryEventType.DEPOSIT and
                event.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
            ):
                reserve = aave_reserve(bucket)
                deposits[event.tx_ref, event.timestamp, reserve, event.amount].append(event)
            elif (
                event.event_type == HistoryEventType.RECEIVE and
                (underlying := self._underlying(bucket.asset)) is not None
            ):
                reserve = bucket._replace(asset=underlying)
                if (
                    event.counterparty == CPT_AAVE_V2 and
                    event.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED
                ):
                    mints[event.tx_ref, event.timestamp, reserve, event.amount].append(event)
                elif (
                    event.counterparty is None and event.address == ZERO_ADDRESS and
                    event.event_subtype == HistoryEventSubType.NONE
                ):
                    reserve = reserve._replace(location_label=None)
                    plain[event.tx_ref, event.timestamp, reserve, event.amount].append(event)

        for key, payments in deposits.items():
            receipts = mints[key]
            for payment, credit in zip(payments, receipts, strict=False):
                self._pair_supply(payment, credit)
            if len(plain) != 0 and len(payments) > len(receipts):
                tx, timestamp, reserve, amount = key
                unmatched[tx, timestamp, reserve._replace(location_label=None), amount].extend(
                    payments[len(receipts):],
                )

        unresolved: list[HistoryBaseEntry] = []
        for key, payments in unmatched.items():
            if (plain_mints := plain.get(key)) is None:
                continue
            if (
                len(payments) != len(plain_mints) or
                len({payment.location_label for payment in payments}) != 1 or
                len({credit.location_label for credit in plain_mints}) != 1
            ):
                unresolved.extend(payments)
                unresolved.extend(plain_mints)
                continue
            for payment, credit in zip(payments, plain_mints, strict=True):
                self._pair_supply(payment, credit)
        return unresolved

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
                supplied=event.identifier in self.paired_supplies,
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
            if position.claim.protocol == CPT_AAVE_V2:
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
            return token or reserve._replace(protocol=CPT_AAVE_V2), ZERO, ZERO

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

    def checkpoint(self) -> dict[str, Any]:
        return {
            'aave_v2_positions': [
                [reserve, claim, str(amount), supplied]
                for reserve, (claim, amount, supplied) in self.positions.items()
            ],
            'aave_v2_accrued': [[bucket, str(amount)] for bucket, amount in self.accrued.items()],
        }

    def restore(self, state: Mapping[str, Any]) -> None:
        if 'aave_v2_positions' not in state or 'aave_v2_accrued' not in state:
            raise DeserializationError('Checkpoint predates wallet-level aToken accrual')
        self.accrued = {Bucket(*k): FVal(v) for k, v in state['aave_v2_accrued']}
        self.positions.clear()
        self._underlyings.clear()
        for reserve, claim, amount, supplied in state['aave_v2_positions']:
            bucket = Bucket(*claim)
            key = Bucket(*reserve)
            self.positions[key] = _Position(bucket, FVal(amount), supplied)
            if bucket.protocol != CPT_AAVE_V2:
                self._underlyings[bucket.asset] = key.asset
