from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
from rotkehlchen.constants import ZERO
from rotkehlchen.exchanges.data_structures import hash_id
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_BITGET, LOCATION_BITMEX
from rotkehlchen.utils.misc import ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.exchanges.data_structures import MarginPosition


MARGIN_GROUP_PREFIX: Final = 'margin_position_'


def margin_group_identifier(position: MarginPosition) -> str:
    # Old database versions used different identities. Only the two live sources
    # need to regenerate the same key on a subsequent import.
    if position.stored_id is not None and position.location not in (LOCATION_BITGET, LOCATION_BITMEX):  # noqa: E501
        return MARGIN_GROUP_PREFIX + position.stored_id

    identity = position.identifier
    if position.location == LOCATION_BITMEX:
        # The old CSV link was constant, even for different contracts closing together.
        identity = hash_id(f'{identity}|{position.notes}|{position.profit_loss}|{position.fee}')
    return MARGIN_GROUP_PREFIX + identity


def margin_events(
        position: MarginPosition,
        location_label: str | None = None,
        group_identifier: str | None = None,
) -> list[HistoryEvent]:
    """Book a closed position and its separate fee in settlement order."""
    group_identifier = group_identifier or margin_group_identifier(position)
    pnl_type = (
        HistoryEventSubType.PROFIT if position.profit_loss > ZERO else HistoryEventSubType.LOSS
    )
    events: list[HistoryEvent] = []
    for index, (amount, asset, subtype) in enumerate((
        (position.profit_loss, position.pl_currency, pnl_type),
        (position.fee, position.fee_currency, HistoryEventSubType.FEE),
    )):
        if amount != ZERO:
            events.append(HistoryEvent(
                group_identifier=group_identifier,
                sequence_index=index,
                timestamp=position.close_time_ms or ts_sec_to_ms(position.close_time),
                location=position.location,
                location_label=location_label,
                event_type=HistoryEventType.MARGIN,
                event_subtype=subtype,
                asset=asset,
                amount=abs(amount),
                notes=position.notes,
                extra_data={'open_time': position.open_time, 'link': position.link},
            ))
    return events


def margin_position_rule(
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType,
        group_identifier: str,
) -> BaseEventSettings | None:
    # Standalone positions were taxable even without a user rule. Native margin
    # ledgers have their own treatment and must not inherit this fallback.
    if (
        event_type == HistoryEventType.MARGIN and
        group_identifier.startswith(MARGIN_GROUP_PREFIX)
    ):
        return BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=event_subtype != HistoryEventSubType.PROFIT,
            count_cost_basis_pnl=True,
        )
    return None
