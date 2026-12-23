from typing import TYPE_CHECKING

from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.locations.constants import LOCATION_KRAKEN
from rotkehlchen.premium.premium import UserLimitType, get_user_limit

if TYPE_CHECKING:
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryEventFilterQuery
    from rotkehlchen.exchanges.manager import ExchangeManager
    from rotkehlchen.history.events.structures.base import HistoryEvent
    from rotkehlchen.locations.types import LocationIdentifier


class HistoryQueryingManager:
    def __init__(
            self,
            db: DBHandler,
            exchange_manager: ExchangeManager,
            chains_aggregator: ChainsAggregator,
    ) -> None:
        self.db = db
        self.exchange_manager = exchange_manager
        self.chains_aggregator = chains_aggregator

    def query_history_events(
            self,
            cursor: DBCursor,
            location: LocationIdentifier,
            filter_query: HistoryEventFilterQuery,
            only_cache: bool,
    ) -> tuple[list[HistoryEvent], int]:
        """
        May raise:
        - sqlcipher.OperationalError if a db error occurred while updating missing prices
        """
        if only_cache is False:
            exchanges_list = self.exchange_manager.connected_exchanges.get(location, [])
            for exchange_instance in exchanges_list:
                if location == LOCATION_KRAKEN:
                    exchange_instance.query_history_events()
                else:  # a failure is reported, already classified, by the exchange itself
                    exchange_instance.query_lending_interests_history(  # type: ignore
                        cursor=cursor,
                        start_ts=filter_query.from_ts,
                        end_ts=filter_query.to_ts,
                    )

        db = DBHistoryEvents(self.db)
        history_events_limit, _ = get_user_limit(
            premium=self.chains_aggregator.premium,
            limit_type=UserLimitType.HISTORY_EVENTS,
        )
        events_result = db.get_history_events_and_limit_info(
            cursor=cursor,
            filter_query=filter_query,
            entries_limit=history_events_limit,
        )
        return events_result.events, events_result.entries_found  # type: ignore  # event is guaranteed HistoryEvent
