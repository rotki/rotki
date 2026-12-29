"""Account for verified EigenPods without tracking them as general-purpose wallets."""

from collections import defaultdict
from itertools import groupby
from operator import attrgetter, itemgetter
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.chain.ethereum.modules.eigenlayer.constants import (
    CPT_EIGENLAYER,
    EIGENPOD_DELAYED_WITHDRAWAL_ROUTER,
    EIGENPOD_MANAGER,
    POD_DEPLOYED,
)
from rotkehlchen.chain.ethereum.modules.eigenlayer.utils import is_valid_eigenpod_address_topic
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.filtering import (
    DBMultiStringFilter,
    DBNestedFilter,
    DBUntrackedWithdrawalsFilter,
    EvmEventFilterQuery,
)
from rotkehlchen.errors.misc import InputError
from rotkehlchen.history.events.structures.base import HistoryBaseEntryType
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.types import ChainID, SupportedBlockchain
from rotkehlchen.utils.misc import bytes_to_address

if TYPE_CHECKING:
    from collections.abc import Container, Iterator, Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.filtering import HistoryEventFilterQuery
    from rotkehlchen.db.history_events import DBHistoryEvents
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import TimestampMS


class _Pod(NamedTuple):
    owner: str
    deployed: TimestampMS


class EigenpodMove(NamedTuple):
    pod: str
    owner: str
    is_claim: bool
    positions: range
    pending: range


class EigenpodInventory(NamedTuple):
    withdrawals: set[int]
    moves: dict[int, EigenpodMove]


def _queue_recipient(event: HistoryBaseEntry) -> str | None:
    if event.event_type != HistoryEventType.INFORMATIONAL:
        return event.location_label

    data = event.extra_data if isinstance(event.extra_data, dict) else {}
    return owner if isinstance(owner := data.get('recipient'), str) else None


def _annual_queue_order(
        router: Sequence[HistoryBaseEntry],
        protected: Container[int],
) -> Iterator[HistoryBaseEntry]:
    """Resolve simultaneous requests per recipient for the pooled annual ledger.

    Database IDs reflect import order. Never reorder across claims or use unverified
    data to sort a batch. Lot-based passes need the same order during lot reservation
    and must keep their own replay order.
    """
    queues: defaultdict[str, list[HistoryBaseEntry]] = defaultdict(list)
    for event in router:
        if (owner := _queue_recipient(event)) is not None:
            queues[owner].append(event)

    for owner, queue in queues.items():
        for (_, kind), group in groupby(queue, key=attrgetter('timestamp', 'event_type')):
            batch = list(group)
            if kind != HistoryEventType.INFORMATIONAL or len(batch) == 1:
                yield from batch
                continue

            requests: list[tuple[int, HistoryBaseEntry]] = []
            for event in batch:
                if (
                    event.identifier is None or event.identifier in protected or
                    event.event_subtype != HistoryEventSubType.NONE or event.amount <= ZERO or
                    event.location_label != owner or not isinstance(event.extra_data, dict) or
                    type(index := event.extra_data.get('delayed_withdrawal_index')) is not int
                ):
                    yield from batch
                    break

                requests.append((index, event))
            else:
                yield from (event for _, event in sorted(requests, key=itemgetter(0)))


def _queue_moves(
        cursor: DBCursor,
        events_db: DBHistoryEvents,
        pods: dict[str, _Pod],
        *,
        annual_close: bool = False,
) -> dict[int, EigenpodMove]:
    """Resolve the recipient's queue across checkpoints. A claim's count is cumulative.

    Only the same-owner prefix with consecutive indices and exact totals can carry
    inventory. A different beneficiary or a gap leaves further payouts unresolved.
    """
    router = events_db.get_history_events_internal(
        cursor=cursor,
        filter_query=EvmEventFilterQuery.make(
            addresses=[EIGENPOD_DELAYED_WITHDRAWAL_ROUTER],
            counterparties=[CPT_EIGENLAYER],
            location=LOCATION_ETHEREUM,
            assets=(A_ETH,),
            exclude_ignored_actions=True,
            exclude_ignored_assets=True,
            order_by_rules=[
                ('timestamp', True), ('sequence_index', True), ('history_events_identifier', True),
            ],
        ),
    )
    if len(router) == 0:
        return {}

    protected = events_db.get_event_mapping_states(
        cursor=cursor, location=None,
        entry_identifiers=[e.identifier for e in router if e.identifier is not None],
    )
    by_owner = {info.owner: address for address, info in pods.items()}
    amounts: defaultdict[str, list[FVal]] = defaultdict(list)
    completed: defaultdict[str, int] = defaultdict(int)
    moves: dict[int, EigenpodMove] = {}
    for event in _annual_queue_order(router, protected) if annual_close else router:
        if (owner := _queue_recipient(event)) is None or (pod := by_owner.get(owner)) is None:
            continue

        pending = amounts[owner]
        if (
            event.identifier is None or event.identifier in protected or
            event.timestamp <= pods[pod].deployed or event.location_label != owner or
            event.event_subtype != HistoryEventSubType.NONE or event.amount <= ZERO
        ):
            del by_owner[owner]
            continue

        data = event.extra_data if isinstance(event.extra_data, dict) else {}
        if (request := event.event_type == HistoryEventType.INFORMATIONAL):
            index = data.get('delayed_withdrawal_index')
            if type(index) is not int or index != len(pending):
                del by_owner[owner]
                continue

            pending.append(event.amount)
            positions = range(index, index + 1)
        else:
            count = data.get('delayed_withdrawals_completed')
            if (
                event.event_type != HistoryEventType.TRANSFER or
                type(count) is not int or not completed[owner] < count <= len(pending) or
                sum(pending[completed[owner]:count], ZERO) != event.amount
            ):
                del by_owner[owner]
                continue
            positions = range(completed[owner], count)
            completed[owner] = count

        moves[event.identifier] = EigenpodMove(
            pod=pod, owner=owner, is_claim=not request, positions=positions,
            pending=range(completed[owner], len(pending)),
        )

    return moves


def get_verified_eigenpods(cursor: DBCursor) -> dict[str, _Pod]:
    """Require the deployment log from the manager and its original, visible history event."""
    pods: dict[str, _Pod] = {}
    for owner, timestamp, pod_topic, owner_topic in cursor.execute(
        'SELECT h.location_label, h.timestamp, p.topic, o.topic FROM chain_events_info c '
        'JOIN history_events h ON h.identifier=c.identifier '
        'JOIN blockchain_accounts a ON a.blockchain=? AND a.account=h.location_label '
        'JOIN evm_transactions t ON t.chain_id=? AND t.tx_hash=c.tx_ref '
        'AND t.timestamp*1000=h.timestamp AND t.block_number>0 '
        'JOIN evmtx_receipts r ON r.tx_id=t.identifier AND r.status=1 '
        'JOIN evmtx_receipt_logs l ON l.tx_id=r.tx_id AND l.address=c.address '
        'AND length(l.data)=0 AND NOT EXISTS (SELECT 1 FROM evmtx_receipt_log_topics '
        'WHERE log=l.identifier AND topic_index>2) '
        'JOIN evmtx_receipt_log_topics s ON s.log=l.identifier AND s.topic_index=0 AND s.topic=? '
        'JOIN evmtx_receipt_log_topics p ON p.log=l.identifier AND p.topic_index=1 '
        'JOIN evmtx_receipt_log_topics o ON o.log=l.identifier AND o.topic_index=2 '
        'WHERE c.counterparty=? AND c.address=? AND h.location=? AND h.entry_type=? '
        'AND h.type=? AND h.subtype=? AND h.ignored=0 '
        'AND NOT EXISTS (SELECT 1 FROM ignored_actions WHERE identifier=h.group_identifier) '
        'AND NOT EXISTS (SELECT 1 FROM history_events_mappings '
        'WHERE parent_identifier=h.identifier AND name=? AND value=?)',
        (
            SupportedBlockchain.ETHEREUM.value, ChainID.ETHEREUM.serialize_for_db(), POD_DEPLOYED,
            CPT_EIGENLAYER, EIGENPOD_MANAGER, LOCATION_ETHEREUM,
            HistoryBaseEntryType.EVM_EVENT.serialize_for_db(),
            HistoryEventType.INFORMATIONAL.serialize(), HistoryEventSubType.CREATE.serialize(),
            HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
        ),
    ):
        if (
            is_valid_eigenpod_address_topic(pod_topic) and
            is_valid_eigenpod_address_topic(owner_topic) and
            bytes_to_address(owner_topic) == owner
        ):
            pods[bytes_to_address(pod_topic)] = _Pod(owner=owner, deployed=timestamp)

    return pods


def get_eigenpod_group_effects(
        cursor: DBCursor,
        events_db: DBHistoryEvents,
        events: Sequence[HistoryBaseEntry],
) -> tuple[dict[int, EigenpodMove], set[str]]:
    """Return verified queue moves and pods with native transfers in this group only."""
    relevant = [
        event for event in events if isinstance(event, EvmEvent) and
        event.location == LOCATION_ETHEREUM and event.asset == A_ETH and
        event.counterparty == CPT_EIGENLAYER
    ]
    if not relevant or not (pods := get_verified_eigenpods(cursor)):
        return {}, set()

    native_pods: set[str] = {
        event.address for event in relevant
        if event.address is not None and (pod := pods.get(event.address)) is not None and
        event.location_label == pod.owner and event.timestamp > pod.deployed and
        event.event_type == HistoryEventType.TRANSFER and
        event.event_subtype == HistoryEventSubType.NONE
    }
    ids = {
        event.identifier for event in relevant
        if event.identifier is not None and event.address == EIGENPOD_DELAYED_WITHDRAWAL_ROUTER
    }
    if not ids:
        return {}, native_pods

    moves = _queue_moves(cursor, events_db, pods)
    group = {key: moves[key] for key in ids if key in moves}
    native_pods.update(move.pod for move in group.values() if not move.is_claim)
    return group, native_pods


def get_accounting_events(
        cursor: DBCursor,
        events_db: DBHistoryEvents,
        event_filter: HistoryEventFilterQuery,
        include_eigenpods: bool = True,
        *,
        annual_close: bool = False,
) -> tuple[list[HistoryBaseEntry], EigenpodInventory]:
    """Include verified validator withdrawals in both accounting passes.

    A pod can be explicitly tracked. Its existing withdrawals then follow the ordinary
    account filter once, regardless of whether a deployment was decoded.
    For annual close, check for deserialization failures before excluding unverified
    withdrawals and use queue indices to resolve simultaneous requests.
    """
    pods = get_verified_eigenpods(cursor) if include_eigenpods else {}
    untracked = pods.keys() - {
        row[0] for row in cursor.execute(
            'SELECT account FROM blockchain_accounts WHERE blockchain=?',
            (SupportedBlockchain.ETHEREUM.value,),
        )
    } if pods else set()
    tracked = DBUntrackedWithdrawalsFilter(and_op=True)
    event_filter.filters.append(DBNestedFilter(and_op=False, filters=[
        tracked,
        DBMultiStringFilter(and_op=True, column='location_label', values=list(untracked)),
    ]) if untracked else tracked)
    events = events_db.get_history_events_internal(cursor=cursor, filter_query=event_filter)
    if annual_close and len(events) != events_db.get_history_events_count(
            cursor=cursor, query_filter=event_filter,
    )[0]:
        raise InputError('Could not read every history event in the accounting period.')

    moves = _queue_moves(cursor, events_db, pods, annual_close=annual_close) if pods else {}
    if len(untracked) == 0:
        return events, EigenpodInventory(set(), moves)

    validators = dict(cursor.execute(
        "SELECT validator_index, withdrawal_address FROM eth2_validators "
        "WHERE ownership_proportion='1' AND withdrawal_address IS NOT NULL",
    ))
    accepted: set[int] = set()
    result: list[HistoryBaseEntry] = []
    for event in events:
        if isinstance(event, EthWithdrawalEvent) and event.location_label in untracked:
            if (
                event.identifier is None or
                event.timestamp <= pods[event.location_label].deployed or
                validators.get(event.validator_index) != event.location_label
            ):
                continue
            accepted.add(event.identifier)

        result.append(event)

    return result, EigenpodInventory(accepted, moves)
