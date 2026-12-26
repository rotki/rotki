"""Only the initial capture imports the legacy engine."""
from collections import defaultdict
from typing import TYPE_CHECKING
from unittest.mock import Mock

from rotkehlchen.accounting.accountant import Accountant
from rotkehlchen.chain.evm.accounting.aggregator import EVMAccountingAggregator
from rotkehlchen.constants import ZERO
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import AccountingError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.history.events.structures.base import HistoryBaseEntry
from rotkehlchen.history.events.structures.types import EventDirection
from rotkehlchen.types import Timestamp
from tools.pnl_diff.result import Entry, Pnl, Result

if TYPE_CHECKING:
    from more_itertools import peekable

    from rotkehlchen.accounting.mixins.event import AccountingEventMixin, AccountingEventType
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.types import ChainID
    from tools.pnl_diff.prices import FrozenPrices


class _RecordingAccountant(Accountant):
    """Attach the source group before the report loses its identity.

    One call may consume multiple legs or emit additional income through a protocol
    callback. Only individual inputs have an unambiguous source history event ID.
    """
    result: Result
    prices: FrozenPrices
    by_type: defaultdict[AccountingEventType, Pnl]
    exhausted = False

    def _process_event(
            self,
            events_iterator: peekable[AccountingEventMixin],
            start_ts: Timestamp,
            end_ts: Timestamp,
            prev_time: Timestamp,
            db_settings: DBSettings,
            ignored_ids: set[str],
    ) -> tuple[int, Timestamp]:
        source = events_iterator.peek(None)
        self.exhausted = source is None
        processed = self.pots[0].processed_events
        before = len(processed)
        consumed = 0
        try:
            consumed, timestamp = super()._process_event(
                events_iterator, start_ts, end_ts, prev_time, db_settings, ignored_ids,
            )
        except NoPriceForGivenTimestamp as e:
            # The outer loop deduplicates quotes. A single miss can skip several groups
            # without leaving a row in the report, including before the reporting period.
            if isinstance(source, HistoryBaseEntry):
                self.result.details['price_failures'].append({
                    'group': source.group_identifier,
                    'location': source.location,
                    'event_id': source.identifier,
                    'timestamp_ms': source.timestamp,
                    'asset': source.asset.identifier,
                    'from_asset': e.from_asset.identifier,
                    'to_asset': e.to_asset.identifier,
                    'time': e.time,
                    'processed': len(processed) - before,
                    'before_period': source.get_timestamp() < start_ts,
                })
            raise
        finally:
            if isinstance(source, HistoryBaseEntry) and source.get_timestamp() >= start_ts:
                for event in processed[before:]:
                    if (
                        event.taxable_amount == event.pnl.taxable == event.pnl.free == ZERO and
                        (event.extra_data or {}).get('direction') == EventDirection.IN.serialize()
                    ):
                        continue  # The acquisition adds inventory without realizing PnL.
                    # The legacy pot uses a zero price for acquisitions when the lookup
                    # fails. Keep those distinct from a genuinely priced zero.
                    missing = (
                        event.price == event.pnl.taxable == event.pnl.free == ZERO and
                        (event.asset.identifier, db_settings.main_currency.identifier,
                         event.timestamp) in self.prices.misses
                    )
                    pnl = Pnl(event.pnl.taxable, event.pnl.free)
                    self.by_type[event.event_type] += pnl
                    self.result.entries.append(Entry(
                        asset=event.asset.identifier,
                        location=event.location,
                        group=source.group_identifier,
                        timestamp_ms=source.timestamp,
                        event_id=source.identifier if consumed == 1 else None,
                        kind=f'{source.event_type.serialize()}/{source.event_subtype.serialize()}',
                        counterparty=getattr(source, 'counterparty', None),
                        amount=str(event.taxable_amount + event.free_amount),
                        unit_price=None if missing else str(event.price),
                        pnl=None if missing else pnl,
                    ))
        return consumed, timestamp


def run_legacy(
        database: DBHandler,
        start: Timestamp,
        end: Timestamp,
        result: Result,
        prices: FrozenPrices,
) -> None:
    def offline_manager(chain_id: ChainID) -> Mock:
        return Mock(accounting_aggregator=EVMAccountingAggregator(
            node_inquirer=Mock(spec_set=[]),
            msg_aggregator=database.msg_aggregator,
            modules_path=f'rotkehlchen.chain.{chain_id.to_name()}.modules',
        ))

    # Like the synthetic parity tests, exercise full history without contacting premium
    # or starting chain managers. The accounting aggregators discover the real callbacks.
    accountant = _RecordingAccountant(
        db=database,
        msg_aggregator=database.msg_aggregator,
        chains_aggregator=Mock(get_evm_manager=Mock(side_effect=offline_manager)),
        premium=Mock(is_active=Mock(return_value=True)),
    )
    result.details['price_failures'] = []
    accountant.result = result
    accountant.prices = prices
    accountant.by_type = defaultdict(Pnl)
    filters = HistoryEventFilterQuery.make(
        from_ts=Timestamp(0),
        to_ts=end,
        exclude_untracked_withdrawals=True,
    )
    filters.timestamp_filter.inclusive_end_second = True
    with database.conn.read_ctx() as cursor:
        events = DBHistoryEvents(database).get_history_events_internal(
            cursor=cursor,
            filter_query=filters,
            aggregate_by_group_ids=False,
        )

    events.sort(key=lambda e: (e.timestamp, e.group_identifier, e.sequence_index))
    try:
        accountant.process_history(start_ts=start, end_ts=end, events=events)
    except AccountingError as e:
        result.failures.append(f'Legacy accounting stopped. {e}')
    if not accountant.exhausted:
        result.failures.append('Legacy processing did not reach the end of the input.')

    pot = accountant.pots[0]
    result.total = Pnl(pot.pnls.taxable, pot.pnls.free)
    result.assets = result.by_asset()
    # The pot accumulates by accounting type. Reordering the same decimal additions
    # by asset can round the last digit differently.
    reported = {key: Pnl(p.taxable, p.free) for key, p in pot.pnls.items()}
    if any(
        accountant.by_type[key] != reported.get(key, Pnl())
        for key in accountant.by_type.keys() | reported.keys()
    ):
        result.failures.append('Event contributions do not reconcile with legacy PnL by type.')
    result.gap('missing_prices', len(pot.cost_basis.missing_prices))
    result.gap('unpriced_events', sum(e.pnl is None for e in result.entries))
    result.gap('missing_acquisitions', len(pot.cost_basis.missing_acquisitions))
    result.gap('skipped_no_rule', pot.events_skipped_no_rule)
    result.details.update({
        'input_events': len(events),
        'missing_prices': [p.serialize() for p in sorted(pot.cost_basis.missing_prices, key=str)],
        'missing_acquisitions': [a.serialize() for a in pot.cost_basis.missing_acquisitions],
    })
