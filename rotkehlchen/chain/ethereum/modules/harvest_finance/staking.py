from typing import TYPE_CHECKING

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants import ZERO
from rotkehlchen.db.filtering import EvmEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM

from .constants import CPT_HARVEST_FINANCE, FARM_TOKEN_ID, HARVEST_AUTO_STAKE

if TYPE_CHECKING:
    from collections.abc import Container

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal


def harvest_exit_principals(database: DBHandler, asset_ids: Container[str]) -> dict[int, FVal]:
    """Principal for AutoStake exits whose recorded deposits reconcile with the pool.

    Each deposit reports the wallet's new share balance. A gap before a deposit
    makes the position unknown until the next full exit. Check just this pool's
    history, including deposits preceding an incremental pass or checkpoint.
    """
    if FARM_TOKEN_ID not in asset_ids:
        return {}

    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=EvmEventFilterQuery.make(
                order_by_rules=[
                    ('timestamp', True), ('sequence_index', True),
                    ('history_events_identifier', True),
                ],
                location=LOCATION_ETHEREUM,
                addresses=[HARVEST_AUTO_STAKE],
                assets=(Asset(FARM_TOKEN_ID),),
                type_and_subtype_combinations=(
                    (HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET),
                    (HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET),
                    (HistoryEventType.SPEND, HistoryEventSubType.NONE),
                    (HistoryEventType.RECEIVE, HistoryEventSubType.NONE),
                ),
                exclude_ignored_assets=True,
            ),
        )

    positions: dict[str, tuple[int, FVal] | None] = {}
    principals = {}
    for event in events:
        if (account := event.location_label) is None:
            continue

        # During a partial re-decode, the last stake or exit can still be a plain transfer.
        if (
            event.event_type != HistoryEventType.STAKING or
            event.counterparty != CPT_HARVEST_FINANCE
        ):
            positions[account] = None
            continue

        if event.event_subtype == HistoryEventSubType.REMOVE_ASSET:
            if (
                (position := positions.pop(account, None)) is not None and
                event.identifier is not None
            ):
                principals[event.identifier] = position[1]
            continue

        if (position := positions.get(account, (0, ZERO))) is None:
            continue

        if (
            event.amount <= ZERO or not isinstance(data := event.extra_data, dict) or
            data.get('harvest_shares_before') != str(position[0]) or
            not isinstance(after := data.get('harvest_shares_after'), str) or
            len(after) > 78 or not after.isascii() or not after.isdecimal() or
            (shares := int(after)) <= position[0]
        ):
            positions[account] = None
        else:
            positions[account] = (shares, position[1] + event.amount)

    return principals
