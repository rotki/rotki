"""Read the year's native history without running balance, matching or pricing tasks."""
import json
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.annual.history_pairs import (
    boundary_events,
    get_transfer_links,
    pair_movements,
)
from rotkehlchen.accounting.annual.history_staking import consolidation, validator_movements
from rotkehlchen.accounting.annual.types import UNPAIRED_CONVERSION, Movement
from rotkehlchen.accounting.cost_basis.bitcoin_fork import exclude_shared_bitcoin_history
from rotkehlchen.accounting.cost_basis.ordering import order_evm_blocks
from rotkehlchen.accounting.eigenlayer import get_accounting_events
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.timing import BTC_BCH_FORK_TS
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.misc import InputError
from rotkehlchen.history.events.structures.bank_transaction import BankTransactionEvent
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.streams import is_stream
from rotkehlchen.tasks.historical_balances import Bucket, get_single_exchange_labels
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.accounting.cost_basis.bitcoin_fork import SharedBitcoinTransfer
    from rotkehlchen.accounting.eigenlayer import EigenpodMove
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


_INCOME: Final = {
    HistoryEventSubType.GRANT: 'grant',
    HistoryEventSubType.DONATE: 'donation',
    HistoryEventSubType.PAYMENT: 'payment received',
    HistoryEventSubType.REWARD: 'reward',
    HistoryEventSubType.AIRDROP: 'airdrop',
    HistoryEventSubType.INTEREST: 'interest',
    HistoryEventSubType.CASHBACK: 'cashback',
    HistoryEventSubType.PROFIT: 'profit',
    HistoryEventSubType.MEV_REWARD: 'mev reward',
    HistoryEventSubType.BLOCK_PRODUCTION: 'block production',
    HistoryEventSubType.LIQUIDATE: 'liquidation reward',
}


def _classify(event: HistoryBaseEntry, incoming: bool) -> tuple[str, str, str]:
    """Return category, treatment and blocking problem for a single bucket effect."""
    kind, subtype = event.event_type, event.event_subtype
    if is_stream(event) and (event.extra_data or {}).get('provisional'):
        return 'provisional stream', 'review', ''
    if subtype == HistoryEventSubType.FEE:
        return 'fee', 'expense', ''
    if kind in (HistoryEventType.TRADE, HistoryEventType.MULTI_TRADE):
        return 'swap', 'review', 'Expected a swap spend and receipt at the same timestamp.'
    if subtype == HistoryEventSubType.BRIDGE:
        if kind in (HistoryEventType.RECEIVE, HistoryEventType.SPEND):
            # The user explicitly resolved the other end as external.
            return 'bridge', 'income' if incoming else 'payment', ''
        return 'bridge', 'review', 'Bridge has no matching leg in this period.'
    if kind == HistoryEventType.EXCHANGE_TRANSFER:
        return 'exchange deposit' if incoming else 'exchange withdrawal', 'review', ''
    if kind == HistoryEventType.TRANSFER:
        return 'transfer', 'review', 'Transfer has only one known endpoint.'
    if kind == HistoryEventType.MIGRATE or subtype in (
        HistoryEventSubType.RECEIVE_WRAPPED, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        HistoryEventSubType.RETURN_WRAPPED, HistoryEventSubType.REDEEM_WRAPPED,
    ):
        return 'conversion', 'review', UNPAIRED_CONVERSION
    if subtype in (HistoryEventSubType.GENERATE_DEBT, HistoryEventSubType.PAYBACK_DEBT):
        return 'debt', 'review', 'Loan principal and interest cannot be separated from this event.'
    if incoming:
        if (category := _INCOME.get(subtype)) is not None:
            return category, 'income', ''
        if subtype == HistoryEventSubType.SPAM:
            return 'spam', 'exclude', ''
        if subtype == HistoryEventSubType.REFUND:
            return 'refund', 'review', ''
    else:
        if subtype == HistoryEventSubType.PAYMENT:
            return 'payment', 'payment', ''
        if subtype == HistoryEventSubType.DONATE:
            return 'donation', 'expense', ''
        if kind in (HistoryEventType.LOSS, HistoryEventType.BURN) or subtype in (
            HistoryEventSubType.LOSS, HistoryEventSubType.BURN, HistoryEventSubType.CLAWBACK,
        ):
            return 'loss', 'expense', ''
        if kind in (HistoryEventType.RENEW, HistoryEventType.DEPLOY):
            return kind.serialize(), 'expense', ''

    return kind.serialize(), 'review', ''


def _movement(
        event: HistoryBaseEntry,
        labels: dict[str, str],
        native_assets: dict[str, str],
        eigenpod_moves: dict[int, EigenpodMove],
        principal_protocols: frozenset[str],
) -> Movement | None:
    if not event.amount.num.is_finite():
        raise InputError(f'History event {event.identifier} has a non-finite amount.')
    # Sequence distinguishes independent postings in the same transaction. The database
    # ID survives edits, while the chain reference survives deletion and reimport.
    origin = (
        f'tx:{event.tx_ref}' if isinstance(event, OnchainEvent) else
        f'group:{event.group_identifier}'
    )
    key = f'{event.location}:{event.sequence_index}:{origin}'
    if event.amount == ZERO:
        return consolidation(event, key)

    details: tuple[tuple[str, str], ...] = ()
    bank_account = None
    if isinstance(event, BankTransactionEvent):
        data = event.extra_data or {}
        if not all(
                isinstance(data.get(field), str) and data[field]
                for field in ('connection_identifier', 'bank_account_id')
        ):
            raise InputError(f'Missing bank account identity for event {event.identifier}.')
        # Account IDs may be IBANs. Keep stable custody and payer evidence out of cleartext.
        identity = json.dumps([data['connection_identifier'], data['bank_account_id']])
        bank_account = f'bank-{sha256(identity.encode()).hexdigest()[:32]}'
        details = (('bank', sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()),)
    elif isinstance(event, OnchainEvent) and (event.address or event.counterparty):
        details = ((str(event.address or ''), event.counterparty or ''),)

    source = destination = None
    for native, direction in Bucket.from_event(
        event=event,
        single_exchange_labels=labels,
        swapped_asset_ids=native_assets,
        eigenpod_moves=eigenpod_moves,
    ):
        bucket = native if bank_account is None else native._replace(location_label=bank_account)
        if direction == EventDirection.OUT:
            source = bucket
        else:
            destination = bucket

    if source == destination:  # no balance effect, including self-transfers
        return None

    if event.amount < ZERO:
        category, treatment, problem = 'invalid', 'review', 'History event has a negative amount.'
    elif source is not None and destination is not None:
        category, treatment, problem = 'transfer', 'transfer', ''
        if (
            event.event_subtype == HistoryEventSubType.DEPOSIT_TO_PROTOCOL and
            destination.protocol in principal_protocols
        ):
            category, treatment = 'principal deposit', 'principal_in'
        elif (
            event.event_subtype == HistoryEventSubType.WITHDRAW_FROM_PROTOCOL and
            source.protocol in principal_protocols
        ):
            category, treatment = 'principal redemption', 'principal_out'
    else:
        category, treatment, problem = _classify(event, incoming=destination is not None)

    assert event.identifier is not None
    return Movement(
        source_ids=(event.identifier,),
        source_keys=(key,),
        source_details=details,
        ref=f'{event.group_identifier}:{event.sequence_index}:{event.identifier}',
        timestamp=event.get_timestamp_in_sec(),
        amount=abs(event.amount),
        source=source,
        destination=destination,
        category=category,
        treatment=treatment,
        notes=event.notes_or_auto() or '',
        problem=problem,
        group=event.group_identifier,
        payment_tx=str(event.tx_ref) if (
            isinstance(event, OnchainEvent) and
            event.event_type == HistoryEventType.RECEIVE and
            event.event_subtype in (HistoryEventSubType.NONE, HistoryEventSubType.PAYMENT) and
            source is None and destination is not None and not problem
        ) else '',
    )


def iter_movements(
        database: DBHandler,
        start: int,
        end: int,
        *,
        principal_protocols: frozenset[str] = frozenset(),
        ignored_assets: set[str] | None = None,
) -> Iterator[Movement]:
    """Yield movements in millisecond, block, group and sequence order for UTC [start, end).

    Like the experimental PnL report, calculate over the complete interval. A paginated
    history view or a silently skipped malformed row would invalidate the closing inventory.
    Release the read snapshot before the caller starts valuing the movements.

    For selected lending counterparties, keep principal in the underlying asset and
    attach the wrapped claim to the corresponding deposit or redemption.
    """
    if start >= end:
        return

    query = HistoryEventFilterQuery.make(
        from_ts=Timestamp(start),
        to_ts=Timestamp(end - 1),
        exclude_ignored_actions=True,
        exclude_fully_ignored_groups=True,
    )
    query.timestamp_filter.inclusive_end_second = True
    with database.conn.read_snapshot_ctx() as cursor:
        events, eigenpods = get_accounting_events(
            cursor=cursor,
            events_db=(events_db := DBHistoryEvents(database)),
            event_filter=query,
            annual_close=True,
        )
        # A pooled snapshot may predate the shared ignored-assets cache. Reading or
        # populating that cache here could mix revisions in this or the next close.
        ignored = {row[0] for row in cursor.execute(
            "SELECT value FROM multisettings WHERE name='ignored_asset'",
        )}
        if ignored_assets is not None:
            ignored_assets.update(ignored)
        if len(events) == 0:
            return

        order_evm_blocks(cursor, events)
        mirrored: set[int] = set()
        ambiguous: set[int] = set()
        if start < BTC_BCH_FORK_TS and ignored.isdisjoint({'BTC', 'BCH'}):
            transfers: dict[int, SharedBitcoinTransfer] = {}
            residuals: dict[int, FVal] = {}
            filtered = exclude_shared_bitcoin_history(cursor, events, transfers, residuals)
            # A partial match can split a payment across several wallets. A one-sided
            # annual posting cannot express this, so retain every leg for reconciliation.
            ambiguous = set(residuals)
            for transfer in transfers.values():
                ambiguous.update(transfer.event_ids())
            if filtered is not events:
                kept = {event.identifier for event in filtered}
                mirrored = {
                    event.identifier for event in events if event.identifier is not None and
                    event.identifier not in kept and event.identifier not in ambiguous
                }
        labels = get_single_exchange_labels(cursor=cursor, database=database)
        generated = set(DBHistoryEvents.get_event_mapping_states(
            cursor, location=None, mapping_state=HistoryMappingState.PROFIT_ADJUSTMENT,
        ))
        links = get_transfer_links(cursor, start, end)
        counterparts = boundary_events(events_db, cursor, links, events, start, end)
        # Bitcoin's counterparties are stored separately from chain_events_info.address.
        addresses: defaultdict[int, list[str]] = defaultdict(list)
        for ids, placeholders in get_query_chunks([
            event.identifier for event in events if isinstance(event, BitcoinEvent)
        ]):
            for identifier, address in cursor.execute(
                'SELECT event_identifier, address FROM bitcoin_events_addresses '
                f'WHERE event_identifier IN ({placeholders}) ORDER BY event_identifier, address',
                ids,
            ):
                addresses[identifier].append(address)
        validators = {
            entry.validator_index: entry
            for entry in DBEth2(database).get_validators(cursor)
        } if any(isinstance(event, EthWithdrawalEvent) for event in events) else {}

    period = events
    if counterparts:
        events = [
            *(ev for ev in counterparts if ev.get_timestamp_in_sec() < start),
            *period,
            *(ev for ev in counterparts if ev.get_timestamp_in_sec() >= end),
        ]
    # Keep native units even for upgraded assets. Pool mappings belong to this revision.
    native_assets = {event.asset.identifier: event.asset.identifier for event in events}
    legs: dict[int, Movement] = {}
    for event in events:
        checkpoint()
        assert event.identifier is not None
        if event.asset.identifier not in ignored and (
            leg := _movement(
                event=event,
                labels=labels,
                native_assets=native_assets,
                eigenpod_moves=eigenpods.moves,
                principal_protocols=principal_protocols,
            )
        ) is not None:
            if event.identifier in addresses:
                leg = replace(leg, source_details=leg.source_details + tuple(
                    (address, '') for address in addresses[event.identifier]
                ))
            if event.identifier in generated:
                # The historical balance pass had no knowledge of the company's opening.
                leg = replace(
                    leg, category='generated profit', treatment='exclude', generated_profit=True,
                    problem='Review generated profit against opening principal. Confirm actual '
                    'income or exclude it and record a principal transfer separately.',
                )
            legs[event.identifier] = leg

    fees = pair_movements(
        events=events, legs=legs, links=links, principal_protocols=principal_protocols,
    )
    boundary_refs = {
        legs[ev.identifier].ref for ev in counterparts if ev.identifier in legs
    }
    for event in period:
        assert event.identifier is not None
        if (leg := legs.get(event.identifier)) is None:
            continue
        if event.identifier in mirrored:
            leg = replace(
                leg, category='shared Bitcoin history', treatment='exclude', payment_tx='',
                problem='Shared Bitcoin history is already included on the parent chain.',
            )
        elif event.identifier in ambiguous:
            leg = replace(leg, problem='Reconcile the shared Bitcoin transfer across addresses.')
        if leg.matched_ref in boundary_refs and leg.treatment == 'transfer':
            leg = replace(leg, boundary_transfer=True)
        if isinstance(event, EthDepositEvent | EthWithdrawalEvent) and not leg.problem:
            yield from validator_movements(event, leg, validators.get(event.validator_index))
        else:
            yield leg
            if (fee := fees.get(event.identifier)) is not None:
                yield fee
