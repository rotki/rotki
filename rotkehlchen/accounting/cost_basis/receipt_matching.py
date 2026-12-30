"""Match one-to-one receipt tokens to decoded supplies and withdrawals."""
from collections import defaultdict, deque
from typing import TYPE_CHECKING

from rotkehlchen.assets.receipt_tokens import BALANCE_ACCRUING_PROTOCOLS, ReceiptToken
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.constants import ZERO
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import location_to_chain
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash, TimestampMS

    type _Mint = tuple[EVMTxHash, TimestampMS, str, str, FVal]
    type _Supply = tuple[EVMTxHash, TimestampMS, Bucket, FVal]


def _mint_identity(event: EvmEvent, protocol: str) -> _Mint:
    return event.tx_ref, event.timestamp, event.location, protocol, event.amount


def claim_reserve(event: HistoryBaseEntry, bucket: Bucket | None = None) -> Bucket:
    """A native payout and its wrapped asset share a reserve within one protocol."""
    assert isinstance(event, EvmEvent) and event.counterparty in BALANCE_ACCRUING_PROTOCOLS
    if bucket is None:  # Match on reserve before assigning a wallet to a beneficiary mint.
        bucket = Bucket(event.location, None, None, event.asset.identifier)
    chain = location_to_chain(bucket.location)
    asset = bucket.asset
    if (
        asset == chain.get_native_token_id() and
        (wrapped := CHAIN_TO_WRAPPED_TOKEN.get(chain)) is not None
    ):
        asset = wrapped.identifier
    return bucket._replace(protocol=event.counterparty, asset=asset)


class ReceiptTokenMatcher:
    """Resolve each asset once per pass and share the matches with lookahead and replay."""

    def __init__(self) -> None:
        self._tokens: dict[str, ReceiptToken | None] = {}
        self.supply_mints: dict[int, int] = {}
        self.repriced_returns: set[int] = set()
        self.exchanges: dict[int, HistoryBaseEntry | None] = {}
        self._early_mints: dict[int, int] = {}

    def _token(self, asset: str) -> ReceiptToken | None:
        if asset not in self._tokens:
            self._tokens[asset] = ReceiptToken.resolve(asset)
        return self._tokens[asset]

    def token_reserve(self, bucket: Bucket) -> Bucket | None:
        if (token := self._token(bucket.asset)) is None or token.underlying is None:
            return None
        return bucket._replace(protocol=token.protocol, asset=token.underlying)

    def _token_leg(self, event: HistoryBaseEntry) -> Bucket | None:
        return self.token_reserve(Bucket(event.location, None, None, event.asset.identifier))

    def native_gateway(self, leg: HistoryBaseEntry) -> str | None:
        """Only native payouts and burns of the corresponding receipt token can cross wallets."""
        if (
            not isinstance(leg, EvmEvent) or leg.counterparty is None or leg.address is None or
            (gateways := BALANCE_ACCRUING_PROTOCOLS.get(leg.counterparty)) is None or
            leg.address not in gateways.get(leg.location, ())
        ):
            return None

        chain = location_to_chain(leg.location)
        if leg.event_subtype == HistoryEventSubType.REDEEM_WRAPPED:
            return leg.address if leg.asset.identifier == chain.get_native_token_id() else None
        if (
            leg.event_subtype == HistoryEventSubType.RETURN_WRAPPED and
            (wrapped := CHAIN_TO_WRAPPED_TOKEN.get(chain)) is not None and
            self._token_leg(leg) == Bucket(
                leg.location, None, leg.counterparty, wrapped.identifier,
            )
        ):
            return leg.address
        return None

    def matches_redemption(self, burn: EvmEvent, receipt: EvmEvent) -> bool:
        """A gateway can pay a different tracked wallet for the burn wallet's reserve."""
        if burn.amount != receipt.amount or self._token_leg(burn) != claim_reserve(receipt):
            return False

        return burn.location_label == receipt.location_label or (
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

        A supply on behalf of another wallet can leave a plain receipt token mint from the zero
        address. Only the mint credits the beneficiary. Its actual quantity enters both
        the lookahead and the priced replay through receive(). Return deposits without
        a visible mint separately from legs with conflicting assignments.
        """
        supplies: dict[_Supply, dict[str, deque[int]]] = {}
        contracts: dict[_Mint, dict[ChecksumEvmAddress | None, set[_Supply]]] = {}
        for event in group:
            if (
                event.event_subtype != HistoryEventSubType.DEPOSIT_FOR_WRAPPED or
                event.event_type != HistoryEventType.DEPOSIT or
                not isinstance(event, EvmEvent) or
                event.counterparty is None or
                event.counterparty not in BALANCE_ACCRUING_PROTOCOLS or
                not event.location_label or event.amount <= ZERO or event.identifier is None or
                event.identifier in reserved
            ):
                continue
            reserve = claim_reserve(event)
            key = (event.tx_ref, event.timestamp, reserve, event.amount)
            identity = _mint_identity(event, event.counterparty)
            contracts.setdefault(identity, {}).setdefault(event.address, set()).add(key)
            deposits = supplies.setdefault(key, {})
            deposits.setdefault(event.location_label, deque()).append(event.identifier)

        if len(supplies) == 0:
            return set(), []
        conflicts: set[_Supply] = set()
        ambiguous: set[int] = set()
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
                event.counterparty in BALANCE_ACCRUING_PROTOCOLS
            )
            if not tagged and (
                event.event_subtype != HistoryEventSubType.NONE or
                event.address != ZERO_ADDRESS or event.counterparty is not None
            ):
                continue
            if (token := self._token(event.asset.identifier)) is None or (
                tagged and token.protocol != event.counterparty
            ):
                continue
            if token.underlying is None:
                # The decoder can leave a zero-address mint untagged when the reserve is
                # missing. Only a deposit to this token contract proves the local pairing.
                identity = _mint_identity(event, token.protocol)
                if (addresses := contracts.get(identity)) is None:
                    continue
                if len(proven := addresses.get(token.address, set())) != 1:
                    ambiguous.add(event.identifier)
                    for keys in addresses.values():
                        conflicts.update(keys)
                    continue
                key = next(iter(proven))
            else:
                reserve = Bucket(event.location, None, token.protocol, token.underlying)
                key = (event.tx_ref, event.timestamp, reserve, event.amount)
            mints.setdefault(key, []).append((event.identifier, event.location_label, tagged))

        previous_matches = len(self.supply_mints)
        implicit: defaultdict[str | None, set[int]] = defaultdict(set)
        for key, by_wallet in supplies.items():
            candidates = mints.pop(key, [])
            tagged_ids = [identifier for identifier, _, tagged in candidates if tagged]
            if key in conflicts or len(tagged_ids) > sum(map(len, by_wallet.values())):
                # A conflicting mint cannot be treated as an independent purchase.
                ambiguous.update(identifier for identifier, _, _ in candidates)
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
                    implicit[key[2].protocol].update(unmatched_deposits)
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
        for (_, _, reserve, _), candidates in mints.items():
            if reserve.protocol in implicit and (tagged_ids := [
                identifier for identifier, _, tagged in candidates if tagged
            ]):
                ambiguous.update(tagged_ids)
                ambiguous.update(implicit[reserve.protocol])

        if len(self.supply_mints) > previous_matches:
            self._schedule_early_mints(group, rules, ignored_asset_ids, ambiguous)
        standalone = {i for ids in implicit.values() for i in ids if i not in ambiguous}
        return standalone, [event for event in group if event.identifier in ambiguous]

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
        last_withdrawal: dict[Bucket, int] = {}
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
                reserve = claim_reserve(event)
                assert mint.identifier is not None
                if (
                    event.asset.identifier not in ignored_asset_ids and
                    mint.asset.identifier not in ignored_asset_ids and
                    max(
                        last_debit.get(mint.asset.identifier, -1),
                        last_withdrawal.get(reserve, -1),
                    ) > mint_idx
                ):
                    ambiguous.update((mint.identifier, event.identifier))
                    del self.supply_mints[mint.identifier]
                else:
                    self._early_mints[mint.identifier] = event.identifier

            # All wallets share the asset's cost. An unpaired withdrawal can debit the
            # same claim even if there is no visible token burn.
            if event.maybe_get_direction(for_balance_tracking=True) == EventDirection.OUT:
                last_debit[event.asset.identifier] = idx
            elif (
                event.event_subtype == HistoryEventSubType.REDEEM_WRAPPED and
                isinstance(event, EvmEvent) and event.counterparty in BALANCE_ACCRUING_PROTOCOLS
            ):
                last_withdrawal[claim_reserve(event)] = idx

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
