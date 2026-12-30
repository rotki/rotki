"""Accounting-only transfer inference for the French portfolio."""
from collections import defaultdict
from typing import TYPE_CHECKING

from eth_utils import is_address, to_normalized_address

from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import EVM_LOCATIONS
from rotkehlchen.tasks.bridges import (
    _chain_matches_location,
    bridge_protocol_compatible,
    get_event_bridge_data,
)
from rotkehlchen.tasks.events import TIMESTAMP_TOLERANCE_MS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


def bridge_route_matches_events(deposit: HistoryBaseEntry, withdrawal: HistoryBaseEntry) -> bool:
    """Compare both recorded routes with the current wallets, allowing EVM checksum casing."""
    source, destination = get_event_bridge_data(deposit), get_event_bridge_data(withdrawal)
    for event, side in ((deposit, 'from'), (withdrawal, 'to')):
        evm = event.location in EVM_LOCATIONS
        # A non-EVM destination can be a token account distinct from its owner.
        expected = event.location_label if evm else None
        for data in (source, destination):
            if (chain := data.get(f'{side}_chain')) is not None and not _chain_matches_location(
                chain, event.location,
            ):
                return False
            if (address := data.get(f'{side}_address')) is None:
                continue
            if not isinstance(address, str):
                return False
            if expected is not None and address != expected and not (
                evm and is_address(address) and is_address(expected) and
                to_normalized_address(address) == to_normalized_address(expected)
            ):
                return False
            expected = address

    return True


def bridge_id(event: HistoryBaseEntry) -> str | None:
    if (
        event.event_subtype == HistoryEventSubType.BRIDGE and
        isinstance(transfer_id := get_event_bridge_data(event).get('transfer_id'), str) and
        transfer_id
    ):
        return transfer_id

    return None


class FrenchTransferIndex:
    """Track only IDs for unlinked transfers between passes on the same connection.

    Appends extend the index by history event ID, regardless of timestamp. The enclosing
    match cache discards it on edits, deletes, link changes or changes to eligibility.
    Bridge IDs and exchange asset/amount pairs use separate keys. Only keys seen on
    both sides need full events loaded for validation.
    """

    def __init__(self) -> None:
        self._groups: dict[str | tuple[str, str], tuple[list[int], list[int]]] = {}

    def read_updates(
            self,
            cursor: DBCursor,
            after_id: int,
            through_id: int,
    ) -> FrenchTransferIndex:
        """Stage only changed transfer IDs until their validation has succeeded."""
        updates = FrenchTransferIndex()
        if after_id >= through_id:
            return updates

        def stage(key: str | tuple[str, str], event_id: int, outgoing: bool) -> None:
            if (group := updates._groups.get(key)) is None:
                # A concurrent reader may have published a later batch on this connection.
                deposits, receipts = self._groups.get(key, ([], []))
                updates._groups[key] = group = (
                    [i for i in deposits if i <= after_id],
                    [i for i in receipts if i <= after_id],
                )
            group[0 if outgoing else 1].append(event_id)

        deposit_type = HistoryEventType.DEPOSIT.serialize()
        for event_id, kind, transfer_id in cursor.execute(
            "SELECT h.identifier, h.type, json_extract(h.extra_data, '$.bridge.transfer_id') "
            'FROM history_events h INDEXED BY idx_history_events_subtype '
            'WHERE h.identifier>? AND h.identifier<=? AND h.subtype=? '
            'AND h.type IN (?, ?) AND h.ignored=0 AND json_valid(h.extra_data) '
            'AND NOT EXISTS (SELECT 1 FROM history_event_link_ignores '
            'WHERE event_id=h.identifier AND link_type=?) '
            'AND NOT EXISTS (SELECT 1 FROM history_event_links '
            'WHERE left_event_id=h.identifier OR right_event_id=h.identifier)',
            (
                after_id, through_id, HistoryEventSubType.BRIDGE.serialize(),
                deposit_type, HistoryEventType.WITHDRAWAL.serialize(),
                HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db(),
            ),
        ):
            if isinstance(transfer_id, str) and transfer_id:
                stage(transfer_id, event_id, kind == deposit_type)

        spend = HistoryEventSubType.SPEND.serialize()
        for event_id, subtype, asset, amount in cursor.execute(
            'SELECT h.identifier, h.subtype, h.asset, h.amount '
            'FROM history_events h INDEXED BY idx_history_events_type '
            'WHERE h.identifier>? AND h.identifier<=? AND h.type=? AND h.subtype IN (?, ?) '
            'AND h.ignored=0 AND NOT EXISTS (SELECT 1 FROM history_event_link_ignores '
            'WHERE event_id=h.identifier AND link_type=?) '
            'AND NOT EXISTS (SELECT 1 FROM history_event_links '
            'WHERE left_event_id=h.identifier OR right_event_id=h.identifier)',
            (
                after_id, through_id, HistoryEventType.EXCHANGE_TRANSFER.serialize(),
                spend, HistoryEventSubType.RECEIVE.serialize(),
                HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db(),
            ),
        ):
            stage((asset, amount), event_id, subtype == spend)

        return updates

    def candidates(self) -> tuple[int, ...]:
        """Recheck both sides of changed IDs, including collisions with earlier matches."""
        return tuple(
            event_id for deposits, receipts in self._groups.values() if deposits and receipts
            for side in (deposits, receipts) for event_id in side
        )

    def publish(self, updates: FrenchTransferIndex) -> None:
        """Publish together with validated matches under the connection cache lock."""
        self._groups.update(updates._groups)


def _early_exchange_pairs(
        ids: list[int],
        endpoints: Mapping[int, HistoryBaseEntry],
) -> Iterator[tuple[int, int]]:
    """Only infer an isolated receipt/debit across accounts within the exchange clock skew.

    A preceding debit already accounts for the next receipt through normal transit.
    Do not use the same receipt to cancel another outgoing transfer.
    """
    ids.sort(key=lambda i: endpoints[i].timestamp)
    pending_debits = 0
    i = 0
    while i + 1 < len(ids):
        receipt_id = ids[i]
        receipt = endpoints[receipt_id]
        i += 1
        if receipt.event_subtype == HistoryEventSubType.SPEND:
            pending_debits += 1
            continue
        if pending_debits:
            pending_debits -= 1
            continue

        debit = endpoints[ids[i]]
        if (
            debit.event_subtype != HistoryEventSubType.SPEND or
            debit.timestamp - receipt.timestamp > TIMESTAMP_TOLERANCE_MS or
            (debit.location, debit.location_label) == (receipt.location, receipt.location_label) or
            getattr(debit, 'counterparty', None) != getattr(receipt, 'counterparty', None) or
            (debit.extra_data or {}).get('transaction_id') !=
            (receipt.extra_data or {}).get('transaction_id')
        ):
            continue

        # A second receipt or debit inside the same window makes the pairing ambiguous.
        if (
            i >= 2 and debit.timestamp - endpoints[ids[i - 2]].timestamp <= TIMESTAMP_TOLERANCE_MS
        ) or (
            i + 1 < len(ids) and
            endpoints[ids[i + 1]].timestamp - receipt.timestamp <= TIMESTAMP_TOLERANCE_MS
        ):
            continue

        yield ids[i], receipt_id
        i += 1


def french_transfer_pairs(
        candidates: Sequence[int],
        endpoints: Mapping[int, HistoryBaseEntry],
) -> Iterator[tuple[int, int]]:
    """Infer transfers for accounting only, without modifying history links."""
    receipts: defaultdict[str, list[int]] = defaultdict(list)
    exchanges: defaultdict[tuple[str, FVal], list[int]] = defaultdict(list)
    deposits = []
    for event_id in candidates:
        if (event := endpoints.get(event_id)) is None:
            continue
        if event.event_type == HistoryEventType.EXCHANGE_TRANSFER:
            exchanges[event.asset.identifier, event.amount].append(event_id)
            continue
        if (transfer_id := bridge_id(event)) is None:
            continue
        if event.event_type == HistoryEventType.DEPOSIT:
            deposits.append((event_id, transfer_id, event))
        else:
            receipts[transfer_id].append(event_id)

    for ids in exchanges.values():
        yield from _early_exchange_pairs(ids, endpoints)

    sources: defaultdict[int, list[int]] = defaultdict(list)
    for event_id, transfer_id, source in deposits:
        matches = [
            candidate for candidate in receipts[transfer_id]
            if bridge_protocol_compatible(source, endpoints[candidate]) and
            bridge_route_matches_events(source, endpoints[candidate])
        ]
        if len(matches) == 1:
            sources[matches[0]].append(event_id)

    for receipt_id, source_ids in sources.items():
        # A duplicate claim can be retired once. Never choose between different
        # principals, routes or times based on the order in which they were imported.
        first = endpoints[source_ids[0]]
        if all(
            (other := endpoints[source_id]).asset == first.asset and
            other.amount == first.amount and other.timestamp == first.timestamp and
            other.location_label == first.location_label and
            other.location == first.location and
            getattr(other, 'counterparty', None) == getattr(first, 'counterparty', None) and
            get_event_bridge_data(other) == get_event_bridge_data(first)
            for source_id in source_ids[1:]
        ):
            yield source_ids[0], receipt_id
