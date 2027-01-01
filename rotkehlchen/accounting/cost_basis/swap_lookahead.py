"""Swap and basis-transfer pairing rules and ignored-asset lookahead for cost basis."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import TYPE_CHECKING, Final, NamedTuple, Protocol

from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.digixdao.constants import A_DGD, CPT_DIGIXDAO
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.tasks.historical_balances import Bucket

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


type EventBucketsCache = dict[int, Sequence[tuple[Bucket, EventDirection]]]


def is_fiat_asset(
        asset: Asset,
        fiat_asset_ids: Mapping[str, bool] | None = None,
) -> bool:
    """Return whether `asset` is fiat, using a pre-resolved map when provided."""
    if (
        fiat_asset_ids is not None and
        (cached := fiat_asset_ids.get(asset.identifier)) is not None
    ):
        return cached
    return asset.is_fiat()


class EventRuleLookup(Protocol):
    """Lookup interface for resolving accounting rules on history events."""

    def get(self, event: HistoryBaseEntry) -> BaseEventSettings | None: ...


class PairLookahead(NamedTuple):
    """Resolved pair candidate and trailing swap fee events for an event in a pass."""
    pair_idx: int
    pair_event: HistoryBaseEntry | None
    swap_fee_events: Sequence[HistoryBaseEntry]


NON_PAIR_RECEIVE_SUBTYPES: Final = frozenset((
    HistoryEventSubType.AIRDROP,
    HistoryEventSubType.APPROVE,
    HistoryEventSubType.FEE,
    HistoryEventSubType.REWARD,
))
RELEVANT_IGNORED_FEE_SUBTYPES: Final = frozenset((
    HistoryEventSubType.FEE,
    HistoryEventSubType.NONE,
    HistoryEventSubType.SPEND,
    HistoryEventSubType.RECEIVE,
))


def event_buckets(
        event: HistoryBaseEntry,
        treat_eth2_as_eth: bool,
        *,
        swapped_asset_ids: Mapping[str, str] | None = None,
        fiat_asset_ids: Mapping[str, bool] | None = None,
        bucket_cache: EventBucketsCache | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> Sequence[tuple[Bucket, EventDirection]]:
    if (
        bucket_cache is not None and
        event.identifier is not None and
        (cached := bucket_cache.get(event.identifier)) is not None
    ):
        return cached

    result: Sequence[tuple[Bucket, EventDirection]] = (
        () if is_fiat_asset(event.asset, fiat_asset_ids) else
        Bucket.from_event(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            single_exchange_labels=single_exchange_labels,
        )
    )
    if bucket_cache is not None and event.identifier is not None:
        bucket_cache[event.identifier] = result
    return result


def swap_leg_direction(
        event: HistoryBaseEntry,
        bucket_directions: Sequence[tuple[Bucket, EventDirection]],
        *,
        fiat_asset_ids: Mapping[str, bool] | None = None,
) -> EventDirection | None:
    if is_fiat_asset(event.asset, fiat_asset_ids):
        return event.maybe_get_direction()

    return bucket_directions[0][1] if len(bucket_directions) == 1 else None


def _out_leg_treatment(
        event: HistoryBaseEntry,
        treatment: TxAccountingTreatment | None,
        bucket_directions: Sequence[tuple[Bucket, EventDirection]],
        *,
        fiat_asset_ids: Mapping[str, bool] | None = None,
) -> TxAccountingTreatment | None:
    """Return the pairing treatment if `event` is a valid OUT leg under `treatment`, else None."""
    if event.amount <= ZERO or treatment is None:
        return None

    if treatment == TxAccountingTreatment.LIQUIDITY_POOL:
        return None  # Only the operation grouper can establish the pool identity.
    if treatment == TxAccountingTreatment.BASIS_TRANSFER:
        if len(bucket_directions) == 1 and bucket_directions[0][1] == EventDirection.OUT:
            return treatment
        return None

    if swap_leg_direction(event, bucket_directions, fiat_asset_ids=fiat_asset_ids) == EventDirection.OUT:  # noqa: E501
        return treatment
    return None


def is_digixdao_burn(event: HistoryBaseEntry) -> bool:
    return (
        event.event_subtype == HistoryEventSubType.BURN and
        getattr(event, 'counterparty', None) == CPT_DIGIXDAO
    )


def is_digixdao_refund(event: HistoryBaseEntry) -> bool:
    return (
        event.event_subtype == HistoryEventSubType.REFUND and
        event.event_type == HistoryEventType.RECEIVE and
        getattr(event, 'counterparty', None) == CPT_DIGIXDAO
    )


def is_pair_receive_leg(
        out_event: HistoryBaseEntry,
        candidate: HistoryBaseEntry,
        treatment: TxAccountingTreatment,
        candidate_buckets: Sequence[tuple[Bucket, EventDirection]],
        *,
        fiat_asset_ids: Mapping[str, bool] | None = None,
) -> bool:
    """Whether `candidate` can serve as the receiving leg for `out_event` under `treatment`.

    Shared by both ignored-asset lookahead and pair application so lookahead never skips or
    selects a receiving leg differently from the cost-basis pass.
    """
    if (
        candidate.identifier is None or
        candidate.group_identifier != out_event.group_identifier or
        candidate.amount <= ZERO or
        candidate.event_subtype in NON_PAIR_RECEIVE_SUBTYPES
    ):
        return False

    if is_digixdao_burn(out_event) and not (
        out_event.asset == A_DGD and candidate.asset == A_ETH and
        is_digixdao_refund(candidate) and candidate.location_label == out_event.location_label
    ):
        return False

    if treatment == TxAccountingTreatment.BASIS_TRANSFER:
        return (
            not is_fiat_asset(candidate.asset, fiat_asset_ids) and
            len(candidate_buckets) == 1 and
            candidate_buckets[0][1] == EventDirection.IN
        )

    return swap_leg_direction(
        candidate,
        candidate_buckets,
        fiat_asset_ids=fiat_asset_ids,
    ) == EventDirection.IN


def pair_treatment(
        event: HistoryBaseEntry,
        next_event: HistoryBaseEntry | None,
        rule: BaseEventSettings | None,
        bucket_directions: Sequence[tuple[Bucket, EventDirection]],
        next_buckets: Sequence[tuple[Bucket, EventDirection]],
        *,
        fiat_asset_ids: Mapping[str, bool] | None = None,
) -> TxAccountingTreatment | None:
    """Return the pairing treatment if cost basis will pair `event` with `next_event`, else None."""  # noqa: E501
    if next_event is None:
        return None

    if (treatment := _out_leg_treatment(
        event,
        rule.accounting_treatment if rule is not None else None,
        bucket_directions,
        fiat_asset_ids=fiat_asset_ids,
    )) is None:
        return None

    if is_pair_receive_leg(
        out_event=event,
        candidate=next_event,
        treatment=treatment,
        candidate_buckets=next_buckets,
        fiat_asset_ids=fiat_asset_ids,
    ):
        return treatment

    return None


def can_start_pair(
        event: HistoryBaseEntry,
        rules: EventRuleLookup,
        treat_eth2_as_eth: bool,
        *,
        swapped_asset_ids: Mapping[str, str] | None = None,
        fiat_asset_ids: Mapping[str, bool] | None = None,
        bucket_cache: EventBucketsCache | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> TxAccountingTreatment | None:
    """Return the pairing treatment if `event` can start a paired swap or basis transfer."""
    if event.identifier is None or event.amount <= ZERO:
        return None
    if (rule := rules.get(event)) is None or rule.accounting_treatment is None:
        return None
    return _out_leg_treatment(
        event=event,
        treatment=rule.accounting_treatment,
        bucket_directions=event_buckets(
            event,
            treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            fiat_asset_ids=fiat_asset_ids,
            bucket_cache=bucket_cache,
            single_exchange_labels=single_exchange_labels,
        ),
        fiat_asset_ids=fiat_asset_ids,
    )


def _is_informational_approval(event: HistoryBaseEntry) -> bool:
    """Whether `event` is an informational approval that remains transparent to swap lookahead."""
    return (
        event.event_type == HistoryEventType.INFORMATIONAL and
        event.event_subtype == HistoryEventSubType.APPROVE
    )


def _is_matching_swap_fee(
        candidate: HistoryBaseEntry,
        group_identifier: str,
        out_type: HistoryEventType,
) -> bool:
    return (
        candidate.group_identifier == group_identifier and
        candidate.event_type == out_type and
        candidate.event_subtype == HistoryEventSubType.FEE and
        getattr(candidate, 'counterparty', None) != CPT_GAS
    )


def _append_valid_fee(
        fee_events: list[HistoryBaseEntry],
        candidate: HistoryBaseEntry,
) -> None:
    if candidate.identifier is not None and candidate.amount > ZERO:
        fee_events.append(candidate)


class IgnoredAwarePairLookup:
    """Linear-time pair and swap-fee lookahead scoped per `group_identifier`.

    Unrelated groups (whether ignored or non-ignored) are transparent so inserting or deleting
    an unrelated event cannot alter whether an earlier swap or basis transfer pairs. Within a
    group, informational approvals (regardless of ignore status) and ignored non-pair legs
    (such as airdrops) are skipped while same-group ignored swap/fee legs remain visible so
    ignored-group suppression can skip the whole group.
    """

    def __init__(
            self,
            events: Sequence[HistoryBaseEntry],
            ignored_asset_ids: set[str],
            treat_eth2_as_eth: bool,
            *,
            swapped_asset_ids: Mapping[str, str] | None = None,
            fiat_asset_ids: Mapping[str, bool] | None = None,
            bucket_cache: EventBucketsCache | None = None,
            single_exchange_labels: Mapping[str, str] | None = None,
            paired_receipts: Mapping[int, int] | None = None,
    ) -> None:
        self._events = events
        self._paired_indices: dict[int, int] = {}
        self._treat_eth2_as_eth = treat_eth2_as_eth
        self._swapped_asset_ids = swapped_asset_ids
        self._fiat_asset_ids = fiat_asset_ids
        self._bucket_cache = bucket_cache
        self._single_exchange_labels = single_exchange_labels
        non_ignored_by_group: defaultdict[str, list[int]] = defaultdict(list)
        ignored_pair_by_group: defaultdict[str, list[int]] = defaultdict(list)
        ignored_fee_by_group: defaultdict[str, list[int]] = defaultdict(list)

        for idx, ev in enumerate(events):
            if (
                paired_receipts and ev.identifier is not None and
                (payment := paired_receipts.get(ev.identifier)) is not None
            ):
                # A verified receipt belongs only to its payment, even across other legs.
                self._paired_indices[payment] = idx
                continue
            if _is_informational_approval(ev):
                continue
            if ev.asset.identifier in ignored_asset_ids:
                if ev.event_subtype not in NON_PAIR_RECEIVE_SUBTYPES:
                    ignored_pair_by_group[ev.group_identifier].append(idx)
                if ev.event_subtype in RELEVANT_IGNORED_FEE_SUBTYPES:
                    ignored_fee_by_group[ev.group_identifier].append(idx)
            else:
                non_ignored_by_group[ev.group_identifier].append(idx)

        self._non_ignored_by_group: dict[str, list[int]] = dict(non_ignored_by_group)
        self._ignored_pair_by_group: dict[str, list[int]] = dict(ignored_pair_by_group)
        self._ignored_fee_by_group: dict[str, list[int]] = dict(ignored_fee_by_group)
        self._pair_scan_cache: dict[
            tuple[str, HistoryEventType, HistoryEventSubType, TxAccountingTreatment],
            int,
        ] = {}

    def _buckets(self, event: HistoryBaseEntry) -> Sequence[tuple[Bucket, EventDirection]]:
        return event_buckets(
            event,
            self._treat_eth2_as_eth,
            swapped_asset_ids=self._swapped_asset_ids,
            fiat_asset_ids=self._fiat_asset_ids,
            bucket_cache=self._bucket_cache,
            single_exchange_labels=self._single_exchange_labels,
        )

    def paired_events(
            self,
            idx: int,
            treatment: TxAccountingTreatment,
    ) -> Sequence[HistoryBaseEntry]:
        """Resolve the legs covered by a pairing rule for the history accounting status."""
        event = self._events[idx]
        if getattr(event, 'counterparty', None) == CPT_GAS or _out_leg_treatment(
            event, treatment, self._buckets(event), fiat_asset_ids=self._fiat_asset_ids,
        ) is None:
            return ()

        pair_idx = self.pair_candidate_idx(idx, treatment)
        if pair_idx >= len(self._events) or not is_pair_receive_leg(
            out_event=event,
            candidate=self._events[pair_idx],
            treatment=treatment,
            candidate_buckets=self._buckets(self._events[pair_idx]),
            fiat_asset_ids=self._fiat_asset_ids,
        ):
            return ()

        if treatment == TxAccountingTreatment.BASIS_TRANSFER:
            return (self._events[pair_idx],)

        return (self._events[pair_idx], *self.collect_swap_fee_events(idx, pair_idx + 1))

    def pair_candidate_idx(self, idx: int, treatment: TxAccountingTreatment) -> int:
        """Index of the event that `events[idx]` may pair with under `treatment`."""
        out_event = self._events[idx]
        if out_event.identifier is not None and (
            receipt := self._paired_indices.get(out_event.identifier)
        ) is not None:
            return receipt
        group_identifier = out_event.group_identifier
        total = len(self._events)
        if (non_ignored := self._non_ignored_by_group.get(group_identifier)) is None:
            stop = total
        else:
            next_pos = bisect_right(non_ignored, idx)
            stop = non_ignored[next_pos] if next_pos < len(non_ignored) else total
        if (group_indices := self._ignored_pair_by_group.get(group_identifier)) is None:
            return stop

        cache_key = (group_identifier, out_event.event_type, out_event.event_subtype, treatment)
        if (cached := self._pair_scan_cache.get(cache_key)) is not None and idx < cached <= stop:
            return cached

        result = stop
        pos = bisect_right(group_indices, idx)
        while pos < len(group_indices) and (cand_idx := group_indices[pos]) < stop:
            candidate = self._events[cand_idx]
            candidate_buckets = self._buckets(candidate)
            if (
                candidate.event_type == out_event.event_type and
                candidate.event_subtype == out_event.event_subtype and
                swap_leg_direction(
                    candidate,
                    candidate_buckets,
                    fiat_asset_ids=self._fiat_asset_ids,
                ) == EventDirection.OUT
            ):
                result = cand_idx
                break
            if (
                is_pair_receive_leg(
                    out_event=out_event,
                    candidate=candidate,
                    treatment=treatment,
                    candidate_buckets=candidate_buckets,
                    fiat_asset_ids=self._fiat_asset_ids,
                )
                if self._fiat_asset_ids is not None else
                is_pair_receive_leg(
                    out_event=out_event,
                    candidate=candidate,
                    treatment=treatment,
                    candidate_buckets=candidate_buckets,
                )
            ):
                result = cand_idx
                break
            pos += 1

        self._pair_scan_cache[cache_key] = result
        return result

    def collect_swap_fee_events(self, out_idx: int, fee_idx: int) -> list[HistoryBaseEntry]:
        """Collect fee events from `fee_idx` on, right after the (out, in) pair of a swap group.

        Events from other groups, informational approvals (regardless of ignore status), and
        unrelated ignored events in the same group are skipped, while ignored fee legs of the
        swap remain visible so ignored-group suppression can skip the whole swap group.
        """
        out_event = self._events[out_idx]
        group_identifier = out_event.group_identifier
        out_type = out_event.event_type
        total = len(self._events)
        non_ignored: Sequence[int] = self._non_ignored_by_group.get(group_identifier, ())
        group_fee_indices = self._ignored_fee_by_group.get(group_identifier)
        fee_events: list[HistoryBaseEntry] = []
        cursor = fee_idx
        ni_pos = bisect_left(non_ignored, cursor)
        while cursor < total:
            stop = non_ignored[ni_pos] if ni_pos < len(non_ignored) else total
            if group_fee_indices is not None and cursor < stop:
                pos = bisect_left(group_fee_indices, cursor)
                while pos < len(group_fee_indices) and (cand_idx := group_fee_indices[pos]) < stop:
                    candidate = self._events[cand_idx]
                    if candidate.event_type == out_type:
                        if (
                            candidate.event_subtype == HistoryEventSubType.FEE and
                            getattr(candidate, 'counterparty', None) != CPT_GAS
                        ):
                            _append_valid_fee(fee_events, candidate)
                        else:
                            return fee_events
                    pos += 1

            if stop >= total:
                break

            candidate = self._events[stop]
            if _is_matching_swap_fee(candidate, group_identifier, out_type):
                _append_valid_fee(fee_events, candidate)
                cursor = stop + 1
                ni_pos += 1
                continue
            break

        return fee_events


def collect_swap_fee_events(
        events: Sequence[HistoryBaseEntry],
        out_idx: int,
        fee_idx: int,
) -> Sequence[HistoryBaseEntry]:
    """Collect fee events from `fee_idx` on, right after the (out, in) pair of a swap group."""
    out_event = events[out_idx]
    group_identifier = out_event.group_identifier
    out_type = out_event.event_type
    fee_events: list[HistoryBaseEntry] = []
    while fee_idx < len(events):
        candidate = events[fee_idx]
        if _is_informational_approval(candidate):
            fee_idx += 1
            continue
        if not _is_matching_swap_fee(candidate, group_identifier, out_type):
            break
        _append_valid_fee(fee_events, candidate)
        fee_idx += 1
    return fee_events


def resolve_pair_lookahead(
        events: Sequence[HistoryBaseEntry],
        idx: int,
        rules: EventRuleLookup,
        treat_eth2_as_eth: bool,
        pair_lookup: IgnoredAwarePairLookup | None,
        *,
        reserved_ids: set[int] | None = None,
        swapped_asset_ids: Mapping[str, str] | None = None,
        fiat_asset_ids: Mapping[str, bool] | None = None,
        bucket_cache: EventBucketsCache | None = None,
        single_exchange_labels: Mapping[str, str] | None = None,
) -> PairLookahead:
    """Resolve the candidate pair index, paired event, and trailing swap fee events for `idx`."""
    total_events = len(events)
    event = events[idx]
    pair_idx = idx + 1
    if reserved_ids and event.identifier in reserved_ids:
        return PairLookahead(pair_idx, None, ())
    pair_event: HistoryBaseEntry | None = None
    swap_fee_events: Sequence[HistoryBaseEntry] = ()
    if (
        start_treatment := can_start_pair(
            event=event,
            rules=rules,
            treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            fiat_asset_ids=fiat_asset_ids,
            bucket_cache=bucket_cache,
            single_exchange_labels=single_exchange_labels,
        )
    ) is not None:
        if pair_lookup is not None:
            pair_idx = pair_lookup.pair_candidate_idx(idx, treatment=start_treatment)
        else:
            while pair_idx < total_events and _is_informational_approval(events[pair_idx]):
                pair_idx += 1
        pair_event = events[pair_idx] if pair_idx < total_events else None
        if reserved_ids and pair_event is not None and pair_event.identifier in reserved_ids:
            return PairLookahead(pair_idx, None, ())
        if (
            start_treatment != TxAccountingTreatment.BASIS_TRANSFER and
            pair_event is not None and
            pair_idx + 1 < total_events and
            is_pair_receive_leg(
                out_event=event,
                candidate=pair_event,
                treatment=start_treatment,
                candidate_buckets=event_buckets(
                    pair_event,
                    treat_eth2_as_eth,
                    swapped_asset_ids=swapped_asset_ids,
                    fiat_asset_ids=fiat_asset_ids,
                    bucket_cache=bucket_cache,
                    single_exchange_labels=single_exchange_labels,
                ),
                fiat_asset_ids=fiat_asset_ids,
            )
        ):
            if pair_lookup is not None:
                swap_fee_events = pair_lookup.collect_swap_fee_events(
                    out_idx=idx,
                    fee_idx=pair_idx + 1,
                )
            else:
                swap_fee_events = collect_swap_fee_events(
                    events=events,
                    out_idx=idx,
                    fee_idx=pair_idx + 1,
                )

    if reserved_ids and swap_fee_events:
        swap_fee_events = [fee for fee in swap_fee_events if fee.identifier not in reserved_ids]
    return PairLookahead(
        pair_idx=pair_idx,
        pair_event=pair_event,
        swap_fee_events=swap_fee_events,
    )
