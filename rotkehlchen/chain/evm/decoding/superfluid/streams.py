"""Join decoded rates to the independent CFA log index. Never bridge a missing change."""
import json
import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from rotkehlchen.api.websockets.typedefs import UserMessageEntry
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import token_normalized_value
from rotkehlchen.constants import ZERO
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.streams import WalletStream
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.user_messages import LocalDbProblem

from .constants import COVERAGE_PREFIX, CPT_SUPERFLUID
from .discovery import FlowLog

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.fval import FVal
    from rotkehlchen.user_messages import MessagesAggregator

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))


def verified_streams(
        cursor: DBCursor,
        messages: MessagesAggregator,
) -> list[WalletStream]:
    """A missing event ends the preceding interval but cannot start another one.

    Match every change of a pair within a transaction, in log order. A CFA update sets
    an absolute rate so the next verified change is sufficient to resume after a gap.
    """
    accounts = defaultdict(set)
    for blockchain, address in cursor.execute(
        'SELECT blockchain, account FROM blockchain_accounts',
    ):
        accounts[blockchain].add(address)

    incomplete = False
    decoded = defaultdict(list)
    observed = defaultdict(set)
    for location, asset, tx, timestamp, label, extra, eligible in cursor.execute(
        'SELECT h.location,h.asset,c.tx_ref,h.timestamp,h.location_label,h.extra_data,'
        'NOT EXISTS (SELECT 1 FROM ignored_actions WHERE identifier=h.group_identifier) '
        'AND NOT EXISTS (SELECT 1 FROM history_events_mappings '
        'WHERE parent_identifier=h.identifier AND name=? AND value=?) '
        'FROM chain_events_info c JOIN history_events h ON h.identifier=c.identifier '
        'WHERE c.counterparty=? AND h.type=? AND h.subtype=? AND h.amount=? AND h.ignored=0 '
        'ORDER BY h.sequence_index',
        (HISTORY_MAPPING_KEY_STATE, HistoryMappingState.CUSTOMIZED.serialize_for_db(),
         CPT_SUPERFLUID, HistoryEventType.INFORMATIONAL.serialize(),
         HistoryEventSubType.NONE.serialize(), '0'),
    ):
        try:
            data = json.loads(extra)
            sender, receiver = data['sender'], data['receiver']
            # An ineligible rate can still disprove continuity of the indexed history.
            observed[location, asset, sender, receiver].add((timestamp, bytes(tx).hex()))
            if not eligible:
                continue
            if (
                label not in (sender, receiver) or
                not isinstance(rate := data['flow_rate_per_second'], str)
            ):
                incomplete = True
                continue
            decoded[location, asset, bytes(tx).hex(), timestamp, sender, receiver].append(rate)
        except (ValueError, KeyError, TypeError) as e:
            incomplete = True
            log.warning('Invalid decoded Superfluid change in %s: %s', bytes(tx).hex(), e)

    coverage = dict(cursor.execute(
        'SELECT name,value FROM key_value_cache WHERE name GLOB ?', (COVERAGE_PREFIX + '*',),
    ))
    streams = []
    for chain, location in EVM_CHAIN_ID_TO_LOCATION.items():
        tracked = accounts[chain.to_blockchain().value]
        pairs: defaultdict[tuple[str, str, str], dict[FlowLog, int]] = defaultdict(dict)
        limits: dict[tuple[str, str, str], int] = {}
        for address in tracked:
            if (value := coverage.get(f'{COVERAGE_PREFIX}{chain.value}:{address}')) is None:
                continue
            _, end, records = json.loads(value)
            for raw, timestamp in records:
                item = FlowLog(*raw)
                pair = item.asset, item.sender, item.receiver
                pairs[pair][item] = timestamp * 1000
                limits[pair] = max(limits.get(pair, 0), end * 1000)

        for (asset, sender, receiver), changes in pairs.items():
            try:
                token = Asset(asset).resolve_to_evm_token()
            except (UnknownAsset, WrongAssetType) as e:
                incomplete = True
                log.warning('Cannot verify Superfluid rates for %s: %s', asset, e)
                continue

            underlying = (
                token.underlying_tokens[0].get_identifier(chain)
                if len(token.underlying_tokens) == 1 else None
            )
            transactions: defaultdict[tuple[int, str], list[FVal]] = defaultdict(list)
            for change, timestamp in sorted(changes.items()):
                transactions[timestamp, change.tx].append(token_normalized_value(
                    token_amount=change.raw_rate, token=token,
                ))

            # Even a successful RPC query is suspect if a local decoded update within
            # its range is absent. Never carry the previous rate through that conflict.
            limit = limits[asset, sender, receiver]
            conflicts = observed[location, asset, sender, receiver] - transactions.keys()
            if any(ts <= limit for ts, _ in conflicts):
                incomplete = True
                limit = min(ts for ts, _ in conflicts)

            start, rate_at_start = 0, ZERO
            for (timestamp, tx), rates in transactions.items():
                if timestamp > limit:
                    break
                if rate_at_start > ZERO and timestamp > start:
                    streams.append(WalletStream(
                        location, asset, sender, receiver, rate_at_start, start, timestamp,
                        sender in tracked, receiver in tracked, False, underlying,
                    ))
                key = location, asset, tx, timestamp, sender, receiver
                if decoded.pop(key, None) != [str(r) for r in rates]:
                    log.warning(
                        'Incomplete Superfluid history for %s from %s to %s at %s. '
                        'Suspending accrual until the next verified update.',
                        asset, sender, receiver, tx,
                    )
                    incomplete = True
                    rate_at_start = ZERO
                else:
                    rate_at_start = rates[-1]
                start = timestamp
            if rate_at_start > ZERO and limit > start:
                streams.append(WalletStream(
                    location, asset, sender, receiver, rate_at_start, start, limit,
                    sender in tracked, receiver in tracked, True, underlying,
                ))

    for location, asset, tx, *_ in decoded:
        log.warning('No verified Superfluid coverage for %s on %s at %s', asset, location, tx)
    if incomplete or decoded:
        messages.add_warning(
            'Superfluid stream history is incomplete. Only verified intervals are included '
            'in balances and cost basis. Sync transactions and check edited or ignored flows.',
            classification=LocalDbProblem(entry=UserMessageEntry.HISTORY_EVENT),
        )
    return streams
