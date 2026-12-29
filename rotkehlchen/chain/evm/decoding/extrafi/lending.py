from typing import TYPE_CHECKING, Final, NamedTuple, TypeGuard

from rotkehlchen.balances.dust import clamp_dust_negative_balance
from rotkehlchen.chain.evm.decoding.extrafi.constants import CPT_EXTRAFI, EXTRAFI_POOL_CONTRACT
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH, A_WETH_BASE, A_WETH_OPT
from rotkehlchen.db.filtering import HistoryEventWithCounterpartyFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BASE, LOCATION_OPTIMISM
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import TimestampMS

_WRAPPED: Final = {LOCATION_BASE: A_WETH_BASE, LOCATION_OPTIMISM: A_WETH_OPT}


class ExtrafiReserve(NamedTuple):
    """Native and wrapped payments are interchangeable within one WETH lending reserve."""

    location: LocationIdentifier
    account: str
    reserve_index: int
    wrapped_asset: str

    @classmethod
    def from_event(cls, event: HistoryBaseEntry) -> ExtrafiReserve | None:
        if (
            not isinstance(event, EvmEvent) or event.counterparty != CPT_EXTRAFI or
            event.location_label in (None, '') or
            (wrapped := _WRAPPED.get(event.location)) is None or
            event.asset not in (A_ETH, wrapped) or
            event.address is None or
            (event.asset == A_ETH) != (event.address == EXTRAFI_POOL_CONTRACT) or
            (data := event.extra_data) is None or 'vault_id' in data or
            type(index := data.get('reserve_index')) is not int or index <= 0
        ):
            return None

        if (
            event.event_type == HistoryEventType.DEPOSIT and
            event.event_subtype == HistoryEventSubType.DEPOSIT_TO_PROTOCOL and
            data.get('reserve_owner') == event.location_label
        ) or (
            event.event_type == HistoryEventType.WITHDRAWAL and
            event.event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL
        ):
            return cls(event.location, event.location_label, index, wrapped.identifier)

        return None


class ExtrafiPrincipal:
    """Track lending principal separately from the account's combined protocol balance."""

    def __init__(
            self,
            database: DBHandler,
            from_ts: TimestampMS | None,
            dust_threshold: FVal,
    ) -> None:
        self.dust_threshold = dust_threshold
        self.balances: dict[ExtrafiReserve, FVal | None] = {}
        self.unknown: set[tuple[str, str | None]] = set()
        if from_ts is None or from_ts == 0:
            return

        # A partial pass needs only preceding lending legs. Previously split rewards are
        # already separate receives, so the recorded withdrawal contains just principal.
        query = HistoryEventWithCounterpartyFilterQuery.make(
            counterparties=[CPT_EXTRAFI],
            order_by_rules=[
                ('timestamp', True),
                ('sequence_index', True),
                ('history_events_identifier', True),
            ],
            assets=(A_ETH, A_WETH_BASE, A_WETH_OPT),
            event_subtypes=[
                HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            ],
            exclude_ignored_assets=True,
            exclude_untracked_withdrawals=True,
        )
        query.timestamp_filter.to_ts = Timestamp(from_ts - 1)
        query.timestamp_filter.scaling_factor = None
        with database.conn.read_ctx() as cursor:
            for event in DBHistoryEvents(database).get_history_events_internal(
                cursor=cursor, filter_query=query,
            ):
                if is_native_lending_event(event):
                    self.record(event)

    def record(self, event: EvmEvent) -> None:
        if (reserve := ExtrafiReserve.from_event(event)) is None:
            # An old leg without an index could belong to any reserve of this account.
            self.unknown.add((event.location, event.location_label))
            return

        if (principal := self.balances.get(reserve, ZERO)) is None:
            return

        # Do not let an uncovered earlier withdrawal reduce the principal of a later
        # deposit. The aggregate protocol balance may hide the gap between reserves.
        if event.event_type == HistoryEventType.WITHDRAWAL:
            principal -= event.amount
            if reserve in self.balances:  # Dust cannot establish a missing opening deposit.
                principal, _ = clamp_dust_negative_balance(principal, self.dust_threshold)
        else:
            principal += event.amount
        self.balances[reserve] = principal if principal >= ZERO and event.amount > ZERO else None

    def available(self, event: EvmEvent) -> FVal | None:
        if (
            (event.location, event.location_label) in self.unknown or
            (reserve := ExtrafiReserve.from_event(event)) is None
        ):
            return None

        return self.balances.get(reserve)


def is_native_lending_event(event: HistoryBaseEntry) -> TypeGuard[EvmEvent]:
    """Include older lending records lacking reserve metadata, but exclude known farm legs."""
    return (
        isinstance(event, EvmEvent) and event.counterparty == CPT_EXTRAFI and
        event.event_subtype in (
            HistoryEventSubType.DEPOSIT_TO_PROTOCOL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
        ) and event.asset in (A_ETH, _WRAPPED.get(event.location)) and
        'vault_id' not in (event.extra_data or {})
    )
