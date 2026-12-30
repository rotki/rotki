"""ETH2 staking state and cost-basis mechanics for deposits, consolidations, and exits."""
from typing import TYPE_CHECKING, Any

from rotkehlchen.accounting.cost_basis.lots import (
    BasisSource,
    CostBasisDirection,
    Eth2ReceiveBreakdown,
    Eth2TransferSlice,
    sum_lot_amounts,
)
from rotkehlchen.chain.ethereum.modules.eth2.constants import (
    CPT_ETH2,
    MAX_EFFECTIVE_BALANCE,
    MIN_EFFECTIVE_BALANCE,
    UNKNOWN_VALIDATOR_INDEX,
)
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Protocol

    from rotkehlchen.accounting.cost_basis.lots import BucketLots, ConsumedLot, SpendResult
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.data_issues.types import MissingPriceDirection
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import Price, Timestamp

    class Eth2CostBasisHost(Protocol):
        """Cost-basis pass primitives used by `Eth2StakingCostBasis`."""

        settings: DBSettings
        lots: BucketLots[Bucket]
        blocked_buckets: set[Bucket]

        def obtain_acquisition(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                amount: FVal,
                basis: FVal,
                timestamp: Timestamp,
                basis_source: BasisSource | None = None,
        ) -> None: ...

        def get_price(self, asset: Asset, timestamp: Timestamp) -> Price | None: ...

        def record_missing_price(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                direction: MissingPriceDirection,
                amount: FVal | None = None,
        ) -> None: ...

        def record_missing_cost_basis(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                requested_amount: FVal,
                covered_amount: FVal,
        ) -> None: ...

        def add_row(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                direction: CostBasisDirection,
                lot_created_id: str | None = None,
                basis_per_unit: FVal | None = None,
                basis_source: BasisSource | None = None,
                lots_consumed: list[dict[str, str | int | bool]] | None = None,
                proceeds: FVal | None = None,
                realized_pnl: FVal | None = None,
                taxfree_pnl: FVal | None = None,
                basis_removed: FVal | None = None,
                post_spend_basis_remaining: FVal | None = None,
                is_taxable: bool = False,
                *,
                acb_source_event_ids: Sequence[int] | None = None,
                counts_cost_basis: bool | None = None,
                counts_entire_amount_spend: bool | None = None,
                uncovered_taxable: bool | None = None,
                eth2_principal: Eth2TransferSlice | None = None,
                eth2_cleanup: Eth2TransferSlice | None = None,
                eth2_receive_breakdown: Eth2ReceiveBreakdown | None = None,
        ) -> None: ...

        def move_lots(
                self,
                event: HistoryBaseEntry,
                source: Bucket,
                destination: Bucket,
                move_amount: FVal,
                dest_amount: FVal,
                received: HistoryBaseEntry,
                is_stale: bool = False,
                issue_bucket: Bucket | None = None,
        ) -> tuple[list[ConsumedLot], list[str], FVal]: ...

        def transfer(
                self,
                event: HistoryBaseEntry,
                source: Bucket,
                destination: Bucket,
                is_stale: bool,
                in_event: HistoryBaseEntry | None = None,
                transfer_amount: FVal | None = None,
                row_source: Bucket | None = None,
                row_destination: Bucket | None = None,
        ) -> None: ...

        def receive(
                self,
                event: HistoryBaseEntry,
                bucket: Bucket,
                timestamp: Timestamp,
                is_stale: bool,
                rule: BaseEventSettings | None,
                *,
                is_taxable: bool | None = None,
        ) -> None: ...

        def resolve_receive_basis(
                self,
                event: HistoryBaseEntry,
                timestamp: Timestamp,
                is_stale: bool,
                swap_basis: tuple[FVal, BasisSource] | None = None,
        ) -> tuple[FVal, BasisSource]: ...

        @staticmethod
        def compute_receive_pnl(
                amount: FVal,
                basis: FVal,
                basis_source: BasisSource,
                is_taxable: bool,
        ) -> tuple[FVal | None, FVal | None]: ...

        @staticmethod
        def compute_spend_pnl(
                amount: FVal,
                rate: FVal | None,
                counts_cost_basis: bool,
                count_entire_amount_spend: bool,
                result: SpendResult | None = None,
        ) -> tuple[FVal | None, FVal | None, FVal | None]: ...


def validator_eth2_bucket(validator_index: int) -> Bucket:
    """Internal lot bucket holding staked ETH principal for a specific validator."""
    return Bucket(
        location=LOCATION_ETHEREUM,
        location_label=f'validator:{validator_index}',
        protocol=CPT_ETH2,
        asset=A_ETH.identifier,
    )


class ValidatorPrincipal:
    """Track ETH2 principal separately from its price and lot provenance."""

    def __init__(self, validator_types: dict[int, ValidatorType] | None) -> None:
        self.validator_types = validator_types
        self._validator_principal: dict[int, FVal] = {}
        self._consolidated_sources: set[int] = set()
        self._withdrawal_requests: dict[int, list[tuple[TimestampMS, FVal]]] = {}
        self._prebuffered_request_ids: set[int] = set()

    def serialize_state(self) -> dict[str, Any]:
        """Serialize ETH2 validator tracking state into top-level checkpoint JSON fields."""
        return {
            'validator_principal': {str(k): str(v) for k, v in self._validator_principal.items()},
            'consolidated_sources': sorted(self._consolidated_sources),
            'validator_withdrawal_requests': {
                str(k): [[ts, str(amount)] for ts, amount in requests]
                for k, requests in self._withdrawal_requests.items()
                if requests
            },
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restore ETH2 validator tracking state from checkpoint JSON fields."""
        self._validator_principal = {
            int(k): FVal(v) for k, v in state.get('validator_principal', {}).items()
        }
        self._consolidated_sources = set(state.get('consolidated_sources', ()))
        self._withdrawal_requests = {
            int(k): [(TimestampMS(int(ts)), FVal(amount)) for ts, amount in requests]
            for k, requests in state.get('validator_withdrawal_requests', {}).items()
            if requests
        }
        self._prebuffered_request_ids.clear()

    def prebuffer_requests(self, events: Sequence[HistoryBaseEntry], idx: int) -> None:
        """A withdrawal may sort just before its own request at the same timestamp."""
        timestamp = events[idx].timestamp
        lookahead = idx + 1
        while lookahead < len(events) and events[lookahead].timestamp == timestamp:
            self.buffer_withdrawal_request(events[lookahead], prebuffered=True)
            lookahead += 1

    def buffer_withdrawal_request(
            self,
            event: HistoryBaseEntry,
            *,
            prebuffered: bool = False,
    ) -> bool:
        """Buffer an EIP-7002 partial withdrawal request for inline matching against 0x02 exits.

        `prebuffered=True` is used for same-timestamp lookahead when a partial withdrawal sorts
        before its request event at the exact same timestamp; the event's later normal visit
        consumes the prebuffered marker instead of buffering a duplicate.
        """
        if not (
            isinstance(event, OnchainEvent) and
            event.counterparty == CPT_ETH2 and
            event.event_type == HistoryEventType.INFORMATIONAL and
            event.event_subtype == HistoryEventSubType.REMOVE_ASSET and
            event.extra_data is not None and
            isinstance(v_index := event.extra_data.get('validator_index'), int)
        ):
            return False

        if event.identifier is not None and event.identifier in self._prebuffered_request_ids:
            if not prebuffered:
                self._prebuffered_request_ids.remove(event.identifier)
            return True

        if event.amount > ZERO:
            self._withdrawal_requests.setdefault(v_index, []).append(
                (event.timestamp, event.amount),
            )
            if prebuffered and event.identifier is not None:
                self._prebuffered_request_ids.add(event.identifier)
        return True

    def handle_informational_event(self, event: HistoryBaseEntry, *, is_stale: bool) -> bool:
        """Handle ETH2 informational events (consolidations and EIP-7002 withdrawal requests)."""
        if not (
            isinstance(event, OnchainEvent) and
            event.counterparty == CPT_ETH2 and
            event.event_type == HistoryEventType.INFORMATIONAL and
            event.extra_data is not None
        ):
            return False

        if (
            event.event_subtype == HistoryEventSubType.CONSOLIDATE and
            isinstance(source_validator := event.extra_data.get('source_validator_index'), int) and
            isinstance(target_validator := event.extra_data.get('target_validator_index'), int) and
            source_validator != target_validator
        ):
            self._consolidate_validator(
                event=event,
                source_validator=source_validator,
                target_validator=target_validator,
                is_stale=is_stale,
            )
            return True

        if event.event_subtype == HistoryEventSubType.REMOVE_ASSET:
            return self.buffer_withdrawal_request(event)

        return False

    def _consume_withdrawal_request(
            self,
            validator_index: int,
            timestamp: TimestampMS,
            amount: FVal,
    ) -> bool:
        """Pop the latest buffered EIP-7002 request matching `(req_ts <= timestamp, amount)`."""
        requests = self._withdrawal_requests.get(validator_index)
        if not requests:
            return False

        for idx in range(len(requests) - 1, -1, -1):
            req_ts, req_amount = requests[idx]
            if req_ts <= timestamp and req_amount == amount:
                requests.pop(idx)
                if not requests:
                    self._withdrawal_requests.pop(validator_index, None)
                return True

        return False

    def _consolidate_validator(
            self,
            event: HistoryBaseEntry,
            source_validator: int,
            target_validator: int,
            *,
            is_stale: bool,
    ) -> None:
        """Transfer staked principal and lots from a consolidated source validator to target."""
        self._consolidated_sources.add(source_validator)
        if source_validator in self._validator_principal:
            source_principal = self._validator_principal.pop(source_validator)
            has_source_principal = True
        elif (
            self.validator_types is not None and
            (source_type := self.validator_types.get(source_validator)) is not None and
            source_type != ValidatorType.ACCUMULATING
        ):
            source_principal = MIN_EFFECTIVE_BALANCE
            has_source_principal = True
        else:
            source_principal = ZERO
            has_source_principal = False

        if has_source_principal:
            self._validator_principal[target_validator] = (
                self._validator_principal.get(target_validator, ZERO) + source_principal
            )

    def tracked_principal(self, validator_index: int) -> FVal:
        """Only principal already seen in the history contributes to opening holdings."""
        return self._validator_principal.get(validator_index, ZERO)

    def record_deposit(self, event: EthDepositEvent) -> None:
        self._validator_principal[event.validator_index] = (
            self.tracked_principal(event.validator_index) + event.amount
        )

    def withdrawal_principal(
            self,
            event: EthWithdrawalEvent,
            validator_type: ValidatorType,
    ) -> tuple[FVal, bool]:
        """Return the effective principal and whether to drain any leftover validator lots."""
        is_exit = event.is_exit_or_blocknumber != 0
        v_index = event.validator_index
        if validator_type != ValidatorType.ACCUMULATING:
            is_consolidated_source = v_index in self._consolidated_sources
            if is_exit:
                self._validator_principal.pop(v_index, None)
                self._consolidated_sources.discard(v_index)
                self._withdrawal_requests.pop(v_index, None)
            if (
                (not is_exit and event.amount < MIN_EFFECTIVE_BALANCE) or
                (is_exit and is_consolidated_source)
            ):
                return ZERO, False

            effective_principal = MIN_EFFECTIVE_BALANCE
            drain_validator = is_exit
        elif not is_exit:
            if not self._consume_withdrawal_request(v_index, event.timestamp, event.amount):
                return ZERO, False

            if v_index in self._validator_principal:
                self._validator_principal[v_index] = max(
                    ZERO,
                    self._validator_principal[v_index] - event.amount,
                )
            effective_principal = event.amount
            drain_validator = False
        else:
            has_principal_history = (
                v_index in self._validator_principal or v_index in self._consolidated_sources
            )
            principal_eth = self._validator_principal.pop(v_index, ZERO)
            self._consolidated_sources.discard(v_index)
            self._withdrawal_requests.pop(v_index, None)
            effective_principal = (
                principal_eth if has_principal_history
                else min(event.amount, MAX_EFFECTIVE_BALANCE)
            )
            drain_validator = True

        return effective_principal, drain_validator


class Eth2StakingCostBasis(ValidatorPrincipal):
    """Price validator rewards, carry principal between accounts and realize exit losses."""

    def __init__(
            self,
            host: Eth2CostBasisHost,
            validator_types: dict[int, ValidatorType] | None = None,
    ) -> None:
        super().__init__(validator_types)
        self._host = host

    def _consolidate_validator(
            self,
            event: HistoryBaseEntry,
            source_validator: int,
            target_validator: int,
            *,
            is_stale: bool,
    ) -> None:
        super()._consolidate_validator(
            event, source_validator, target_validator, is_stale=is_stale,
        )
        source_bucket = validator_eth2_bucket(source_validator)
        target_bucket = validator_eth2_bucket(target_validator)
        if (
            source_bucket not in self._host.blocked_buckets and
            target_bucket not in self._host.blocked_buckets and
            (lot_amount := self._host.lots.amount_remaining(source_bucket)) > ZERO
        ):
            acb_sources = self._host.lots.acb_sources(source_bucket)
            # The rounded quantity can be smaller than the sum of all remaining lots.
            moved = self._host.lots.extract(
                source=source_bucket,
                asset=A_ETH,
                amount=None,
                event=event,
            )
            self._host.lots.deposit_lots(target_bucket, moved)
            self._host.lots.add_acb_sources(target_bucket, acb_sources)
            if not is_stale:
                return
            transferred_basis = sum(
                (entry.amount * entry.basis_per_unit for entry in moved),
                start=ZERO,
            )
            transferred_lot_ids = tuple(dict.fromkeys(entry.lot.lot_id for entry in moved))
            principal_slice = Eth2TransferSlice(
                amount=lot_amount,
                basis=transferred_basis,
                lot_ids=transferred_lot_ids,
            )
            self._host.add_row(
                event=event,
                bucket=source_bucket,
                direction=CostBasisDirection.SPEND,
                lots_consumed=[entry.serialize() for entry in moved],
                realized_pnl=ZERO,
                basis_removed=transferred_basis,
                post_spend_basis_remaining=self._host.lots.basis_remaining(source_bucket),
                is_taxable=False,
                acb_source_event_ids=acb_sources,
                eth2_principal=principal_slice,
            )
            self._host.add_row(
                event=event,
                bucket=target_bucket,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=','.join(transferred_lot_ids),
                basis_per_unit=transferred_basis / lot_amount,
                basis_source=BasisSource.TRANSFER_IN,
                is_taxable=False,
                acb_source_event_ids=acb_sources,
                eth2_principal=Eth2TransferSlice(amount=lot_amount, basis=transferred_basis),
            )

    def apply_deposit(
            self,
            event: EthDepositEvent,
            source: Bucket,
            destination: Bucket,
            is_stale: bool,
    ) -> None:
        """Move deposited ETH lots into the validator bucket and record staked principal."""
        validator_bucket = validator_eth2_bucket(event.validator_index)
        if (
            source in self._host.blocked_buckets or
            validator_bucket in self._host.blocked_buckets
        ):
            return

        self.record_deposit(event)
        self._host.transfer(
            event=event,
            source=source,
            destination=validator_bucket,
            is_stale=is_stale,
            row_destination=destination,
        )
        assert event.identifier is not None
        self._host.lots.add_acb_sources(validator_bucket, (event.identifier,))

    def _apply_principal_withdrawal(
            self,
            event: EthWithdrawalEvent,
            validator_bucket: Bucket,
            wallet_bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            principal_eth: FVal,
            loss_eth: FVal,
            excess_eth: FVal,
            drain_validator: bool,
    ) -> None:
        """Transfer validator principal lots to the wallet and realize any exit loss or reward."""
        assert event.identifier is not None
        eth2_row_bucket = Bucket(
            location=LOCATION_ETHEREUM,
            location_label=event.location_label,
            protocol=CPT_ETH2,
            asset=A_ETH.identifier,
        )
        acb_sources = self._host.lots.acb_sources(validator_bucket)
        loss_result = (
            self._host.lots.spend(
                bucket=validator_bucket,
                asset=event.asset,
                amount=loss_eth,
                timestamp=timestamp,
                event=event,
            )
            if loss_eth > ZERO else None
        )
        move_amount = event.amount if loss_eth > ZERO else principal_eth
        if move_amount > ZERO:
            moved, lot_ids, transferred_basis = self._host.move_lots(
                event=event,
                source=validator_bucket,
                destination=wallet_bucket,
                move_amount=move_amount,
                dest_amount=move_amount,
                received=event,
                is_stale=is_stale and loss_result is None,
                issue_bucket=eth2_row_bucket,
            )
        else:
            moved, lot_ids, transferred_basis = [], [], ZERO

        drained = (
            self._host.lots.spend(
                bucket=validator_bucket,
                asset=event.asset,
                amount=leftover,
                timestamp=timestamp,
                event=event,
            )
            if (
                drain_validator and
                (leftover := self._host.lots.amount_remaining(validator_bucket)) > ZERO
            )
            else None
        )

        principal_lot_ids = list(lot_ids)
        excess_basis = ZERO
        excess_basis_source = BasisSource.TRANSFER_IN
        if excess_eth > ZERO:
            excess_basis, excess_basis_source = self._host.resolve_receive_basis(
                event=event,
                timestamp=timestamp,
                is_stale=is_stale,
            )
            lot_id = str(event.identifier)
            self._host.obtain_acquisition(
                event, wallet_bucket, excess_eth, excess_basis, timestamp, excess_basis_source,
            )
            if lot_id not in lot_ids:
                lot_ids.append(lot_id)

        if not is_stale:
            return

        if loss_result is not None or move_amount > ZERO or drained is not None:
            basis_removed = (
                (loss_result.basis_removed if loss_result is not None else ZERO) +
                transferred_basis +
                (drained.basis_removed if drained is not None else ZERO)
            )
            if loss_result is not None:
                total_requested = loss_eth + move_amount
                total_covered = (
                    (loss_eth - loss_result.uncovered_amount) +
                    sum_lot_amounts(moved)
                )
                if total_requested > total_covered:
                    self._host.record_missing_cost_basis(
                        event=event,
                        bucket=eth2_row_bucket,
                        requested_amount=total_requested,
                        covered_amount=total_covered,
                    )
                taxable_loss = self._host.settings.eth_staking_taxable_after_withdrawal_enabled
                rate = (
                    self._host.get_price(asset=event.asset, timestamp=timestamp)
                    if taxable_loss else None
                )
                if taxable_loss and rate is None:
                    self._host.record_missing_price(
                        event=event,
                        bucket=eth2_row_bucket,
                        direction='spend',
                        amount=loss_eth,
                    )
                proceeds, spend_realized_pnl, spend_taxfree_pnl = self._host.compute_spend_pnl(
                    amount=loss_eth,
                    rate=rate,
                    counts_cost_basis=taxable_loss,
                    count_entire_amount_spend=taxable_loss,
                    result=loss_result,
                )
            else:
                taxable_loss = False
                proceeds, spend_realized_pnl, spend_taxfree_pnl = None, ZERO, None

            moved_and_drained = (*moved, *(drained.consumed if drained is not None else ()))
            if loss_result is not None:
                serialized_lots = [
                    *({**entry.serialize(), 'moved': False} for entry in loss_result.consumed),
                    *(
                        ({'uncovered_amount': str(loss_result.uncovered_amount), 'moved': False},)
                        if loss_result.uncovered_amount > ZERO else ()
                    ),
                    *({**entry.serialize(), 'moved': True} for entry in moved_and_drained),
                ]
            else:
                serialized_lots = [entry.serialize() for entry in moved_and_drained]

            transferred_lot_ids = tuple(dict.fromkeys(entry.lot.lot_id for entry in moved))
            drained_amount = (
                sum_lot_amounts(drained.consumed)
                if drained is not None else ZERO
            )
            eth2_cleanup = (
                Eth2TransferSlice(
                    amount=drained_amount,
                    basis=drained.basis_removed,
                    lot_ids=tuple(dict.fromkeys(entry.lot.lot_id for entry in drained.consumed)),
                )
                if drained is not None and drained_amount > ZERO
                else None
            )
            self._host.add_row(
                event=event,
                bucket=eth2_row_bucket,
                direction=CostBasisDirection.SPEND,
                lots_consumed=serialized_lots,
                proceeds=proceeds,
                realized_pnl=spend_realized_pnl,
                taxfree_pnl=spend_taxfree_pnl,
                basis_removed=basis_removed,
                post_spend_basis_remaining=self._host.lots.basis_remaining(validator_bucket),
                is_taxable=taxable_loss,
                acb_source_event_ids=acb_sources,
                counts_cost_basis=True if taxable_loss else None,
                counts_entire_amount_spend=True if taxable_loss else None,
                uncovered_taxable=(
                    False
                    if taxable_loss and loss_result is not None and loss_result.is_uncovered_taxfree_dust  # noqa: E501
                    else None
                ),
                eth2_principal=(
                    Eth2TransferSlice(
                        amount=move_amount,
                        basis=transferred_basis,
                        lot_ids=transferred_lot_ids,
                    )
                    if move_amount > ZERO else None
                ),
                eth2_cleanup=eth2_cleanup,
            )

        if event.amount > ZERO:
            eth2_receive_breakdown: Eth2ReceiveBreakdown | None = None
            if excess_eth > ZERO:
                is_taxable = self._host.settings.eth_staking_taxable_after_withdrawal_enabled
                if excess_basis_source == BasisSource.ZERO_COST:
                    self._host.record_missing_price(
                        event=event,
                        bucket=wallet_bucket,
                        direction='receive',
                        amount=excess_eth,
                    )
                recv_realized_pnl, recv_taxfree_pnl = self._host.compute_receive_pnl(
                    amount=excess_eth,
                    basis=excess_basis,
                    basis_source=excess_basis_source,
                    is_taxable=is_taxable,
                )
                recv_basis_per_unit = (
                    excess_basis if move_amount == ZERO
                    else (transferred_basis + excess_eth * excess_basis) / event.amount
                )
                recv_basis_source = excess_basis_source
                if move_amount > ZERO:
                    eth2_receive_breakdown = Eth2ReceiveBreakdown(
                        principal_amount=move_amount,
                        principal_basis=transferred_basis,
                        principal_lot_ids=tuple(principal_lot_ids),
                        reward_amount=excess_eth,
                        reward_basis_per_unit=excess_basis,
                    )
            else:
                is_taxable = False
                recv_realized_pnl = recv_taxfree_pnl = None
                recv_basis_per_unit = transferred_basis / event.amount
                recv_basis_source = BasisSource.TRANSFER_IN

            self._host.add_row(
                event=event,
                bucket=wallet_bucket,
                direction=CostBasisDirection.RECEIVE,
                lot_created_id=','.join(lot_ids),
                basis_per_unit=recv_basis_per_unit,
                basis_source=recv_basis_source,
                realized_pnl=recv_realized_pnl,
                taxfree_pnl=recv_taxfree_pnl,
                is_taxable=is_taxable,
                acb_source_event_ids=acb_sources if moved else (),
                eth2_receive_breakdown=eth2_receive_breakdown,
            )

    def apply_withdrawal(
            self,
            event: EthWithdrawalEvent,
            wallet_bucket: Bucket,
            timestamp: Timestamp,
            is_stale: bool,
            rule: BaseEventSettings | None,
    ) -> None:
        """Apply an ETH2 withdrawal or exit according to validator type and principal history."""
        validator_type: ValidatorType | None = (
            ValidatorType.DISTRIBUTING if self.validator_types is None
            else self.validator_types.get(event.validator_index)
        )
        if validator_type is None:
            self._host.receive(event, wallet_bucket, timestamp, is_stale, rule, is_taxable=False)
            return

        validator_bucket = validator_eth2_bucket(event.validator_index)
        if validator_bucket in self._host.blocked_buckets:
            return

        effective_principal, drain_validator = self.withdrawal_principal(event, validator_type)
        if effective_principal == ZERO and not drain_validator:
            self._host.receive(
                event, wallet_bucket, timestamp, is_stale, rule,
                is_taxable=self._host.settings.eth_staking_taxable_after_withdrawal_enabled,
            )
            return

        net_pnl_eth = event.amount - effective_principal
        self._apply_principal_withdrawal(
            event=event,
            validator_bucket=validator_bucket,
            wallet_bucket=wallet_bucket,
            timestamp=timestamp,
            is_stale=is_stale,
            principal_eth=effective_principal,
            loss_eth=max(ZERO, -net_pnl_eth),
            excess_eth=max(ZERO, net_pnl_eth),
            drain_validator=drain_validator,
        )

    @staticmethod
    def extra_touched_buckets(event: HistoryBaseEntry) -> tuple[Bucket, ...]:
        """Validator buckets touched by `event` beyond `Bucket.from_event`."""
        if (
            isinstance(event, EthDepositEvent | EthWithdrawalEvent) and
            event.validator_index != UNKNOWN_VALIDATOR_INDEX
        ):
            return (validator_eth2_bucket(event.validator_index),)
        if (
            isinstance(event, OnchainEvent) and
            event.counterparty == CPT_ETH2 and
            event.event_type == HistoryEventType.INFORMATIONAL and
            event.event_subtype == HistoryEventSubType.CONSOLIDATE and
            event.extra_data is not None and
            isinstance(source_validator := event.extra_data.get('source_validator_index'), int) and
            isinstance(target_validator := event.extra_data.get('target_validator_index'), int) and
            source_validator != target_validator
        ):
            return (
                validator_eth2_bucket(source_validator),
                validator_eth2_bucket(target_validator),
            )
        return ()

    @staticmethod
    def lot_order_slots(event: HistoryBaseEntry) -> int:
        """Number of monotonic lot-order slots to reserve when deferring `event`.

        An `EthWithdrawalEvent` can create both an uncovered-principal lot and an `excess_eth`
        lot in LIFO/FIFO order during replay, so it reserves two consecutive slots.
        """
        return 2 if isinstance(event, EthWithdrawalEvent) else 1
