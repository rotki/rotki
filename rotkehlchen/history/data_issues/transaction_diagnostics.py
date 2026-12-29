"""Read-only diagnosis of one transaction and of one bridge leg's matching.

inspect_transaction compares what the decoders made of a transaction (its saved events and
their bucket effects) with what its saved receipt shows moved (ERC20 transfer logs, the
native value and internal transactions). explain_bridge_match runs the bridge matcher's own
candidate classification and reports why each candidate was accepted or rejected.

inspect_transaction only reads local evidence. compare_onchain_balance_changes independently
checks the recorded wallet effects against historical archive node balances.
"""
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.accounting.eigenlayer import get_accounting_events, get_eigenpod_group_effects
from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.arbitrum_one.constants import ARB_RETRYABLE_TX, TICKET_CREATED
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.constants import HistoryEventLinkType, HistoryMappingState, InternalTxSource
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import (
    EvmTransactionsFilterQuery,
    HistoryEventFilterQuery,
)
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.diagnostics import (
    asset_signals,
    get_group_events,
    get_mapping_states,
    get_processing_state,
    serialize_bucket,
    serialize_effects,
    serialize_event_summary,
)
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.onchain_event import OnchainEvent
from rotkehlchen.history.events.structures.types import (
    EventDirection,
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION, EVM_LOCATIONS, location_to_chain
from rotkehlchen.tasks.bridges import (
    can_match_crosscurve_cross_asset,
    classify_bridge_candidate,
    find_bridge_transaction_exact_matches,
    get_bridge_leg_timestamp_range_ms,
    get_bridge_match_assets_in_collection,
    get_bridge_match_window,
    get_event_bridge_data,
    is_zksync_lite_exit,
    query_bridge_candidates,
)
from rotkehlchen.tasks.events import (
    MovementCandidateRejection,
    _get_assets_in_collection,
    _get_expected_amounts,
    _get_movement_match_window,
    _get_movement_timestamp_range_ms,
    _query_asset_movement_candidates,
    _should_auto_ignore_movement,
    classify_movement_candidate,
    find_asset_movement_matches,
    get_already_matched_event_ids,
)
from rotkehlchen.tasks.historical_balances import Bucket, get_single_exchange_labels
from rotkehlchen.types import ChainID
from rotkehlchen.utils.misc import bytes_to_address, ts_sec_to_ms

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rotkehlchen.accounting.eigenlayer import EigenpodMove
    from rotkehlchen.chain.evm.manager import EvmManager
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.db.settings import DBSettings
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction, TimestampMS

MAX_LISTED_CANDIDATES: Final = 50
# Candidates up to this many match windows away are listed as outside the window, so a leg
# that settled late is told apart from one that never arrived.
NEAR_MISS_WINDOW_FACTOR: Final = 3
BRIDGE_METADATA_KEYS: Final = ('transfer_id', 'from_chain', 'to_chain', 'to_address', 'to_asset')

type AccountAsset = tuple[str, str]


def _token_amount(chain_id: ChainID, token_address: ChecksumEvmAddress, raw: int) -> tuple[str, FVal | None]:  # noqa: E501
    """The asset identifier and decimal amount of a token transfer, amount None if unknown."""
    if (token := GlobalDBHandler.get_evm_token(address=token_address, chain_id=chain_id)) is None:
        return f'eip155:{chain_id.serialize()}/erc20:{token_address}', None
    if token.decimals is None:
        return token.identifier, None
    return token.identifier, FVal(raw) / FVal(10 ** token.decimals)


def _receipt_transfers(
        database: DBHandler,
        transaction: EvmTransaction,
        tracked: set[ChecksumEvmAddress],
        native_pods: set[str],
) -> tuple[dict[AccountAsset, FVal], list[dict[str, Any]], list[str], dict[str, Any]]:
    """Net movement per (tracked account, asset) that the saved receipt shows, the token
    transfers that could not be valued, and caveats about what the receipt can't show."""
    caveats: list[str] = []
    net: dict[AccountAsset, FVal] = defaultdict(lambda: ZERO)
    unvalued: list[dict[str, Any]] = []
    chain_id = transaction.chain_id
    dbevmtx = DBEvmTx(database)
    with database.conn.read_ctx() as cursor:
        receipt = dbevmtx.get_receipt(
            cursor=cursor,
            tx_hash=transaction.tx_hash,
            chain_id=chain_id,
        )
    internal_txs = dbevmtx.get_evm_internal_transactions(
        parent_tx_hash=transaction.tx_hash,
        blockchain=chain_id.to_blockchain(),
        parent_tx_id=transaction.db_id,
    )
    metadata = {
        'source': 'local_unverified',
        'block_number': transaction.block_number,
        'from_address': transaction.from_address,
        'to_address': transaction.to_address,
        'native_value_wei': str(transaction.value),
        'method_selector': (
            '0x' + transaction.input_data[:4].hex()
            if transaction.to_address is not None and len(transaction.input_data) >= 4 else None
        ),
        'transaction_type': receipt.tx_type if receipt else None,
        'receipt_status': receipt.status if receipt else None,
        'logs': [{
            'log_index': log.log_index,
            'address': log.address,
            'topic0': '0x' + log.topics[0].hex() if log.topics else None,
            'system_contract': 'ArbRetryableTx' if (
                chain_id == ChainID.ARBITRUM_ONE and log.address == ARB_RETRYABLE_TX
            ) else None,
            'event_signature': {
                ERC20_OR_ERC721_TRANSFER: 'Transfer',
                TICKET_CREATED: 'TicketCreated',
            }.get(log.topics[0]) if log.topics else None,
        } for log in receipt.logs] if receipt else [],
        'internal_transfers': [{
            'trace_id': None if tx.source == InternalTxSource.CSV else tx.trace_id,
            'source': tx.source.serialize(),
            'from_address': tx.from_address,
            'to_address': tx.to_address,
            'native_value_wei': str(tx.value),
        } for tx in internal_txs if tx.value != 0],
    }
    native = chain_id.to_blockchain().get_native_token_id()
    if receipt is None:
        caveats.append('receipt_missing')
        return net, unvalued, caveats, metadata

    if receipt.status is False:
        caveats.append('transaction_reverted')
    else:
        transfers = [(transaction.from_address, transaction.to_address, transaction.value)]
        transfers.extend((tx.from_address, tx.to_address, tx.value) for tx in internal_txs)
        for from_address, to_address, value in transfers:
            if value == 0:
                continue
            amount = FVal(value) / FVal(10 ** 18)
            if from_address in tracked or from_address in native_pods:
                net[from_address, native] -= amount
            if to_address is not None and (to_address in tracked or to_address in native_pods):
                net[to_address, native] += amount

        for log in receipt.without_system_logs().logs:
            if len(log.topics) != 3 or log.topics[0] != ERC20_OR_ERC721_TRANSFER:
                continue  # four topics is an ERC721 transfer, not a fungible amount
            from_address = bytes_to_address(log.topics[1])
            to_address = bytes_to_address(log.topics[2])
            if from_address not in tracked and to_address not in tracked:
                continue
            asset_identifier, token_amount = _token_amount(
                chain_id=chain_id,
                token_address=log.address,
                raw=int.from_bytes(log.data[:32]) if len(log.data) >= 32 else 0,
            )
            if token_amount is None:
                unvalued.append({'asset': asset_identifier, 'log_index': log.log_index})
                continue
            if from_address in tracked:
                net[from_address, asset_identifier] -= token_amount
            if to_address in tracked:
                net[to_address, asset_identifier] += token_amount

    if transaction.from_address in tracked:
        caveats.append('gas_fee_excluded_from_comparison')
    if len(internal_txs) == 0 and transaction.to_address is not None:
        caveats.append('internal_transactions_may_be_missing')
    return net, unvalued, caveats, metadata


def _bucket_asset(identifier: str, treat_eth2_as_eth: bool) -> str:
    """The asset a wallet bucket files the identifier under, itself if it is unknown."""
    try:
        asset = Asset(identifier).resolve_swapped_for()
    except (UnknownAsset, WrongAssetType):
        return identifier
    if treat_eth2_as_eth and asset.identifier == 'ETH2':
        return 'ETH'
    return asset.identifier


def _decoded_wallet_effects(
        events: list[HistoryBaseEntry],
        treat_eth2_as_eth: bool,
        eigenpod_moves: Mapping[int, EigenpodMove],
) -> dict[AccountAsset, FVal]:
    """Net wallet effect per (account, asset) of the decoded events, gas fees excluded.

    Only gas is left out, since the receipt's transfers don't carry it. Other fees, such as a
    bridge's bonder fee, are token transfers the receipt shows.
    """
    net: dict[AccountAsset, FVal] = defaultdict(lambda: ZERO)
    for event in events:
        if getattr(event, 'counterparty', None) == CPT_GAS:
            continue
        for bucket, direction in Bucket.from_event(
            event, treat_eth2_as_eth=treat_eth2_as_eth, eigenpod_moves=eigenpod_moves,
        ):
            if bucket.protocol is not None or bucket.location_label is None:
                continue
            net[bucket.location_label, bucket.asset] += (
                event.amount if direction == EventDirection.IN else -event.amount
            )
    return net


def compare_onchain_balance_changes(
        database: DBHandler,
        evm_manager: EvmManager,
        address: ChecksumEvmAddress,
        asset: Asset,
        block_number: int,
) -> dict[str, Any]:
    """Compare whole-block wallet effects, including gas, even when processing stopped.

    Archive state establishes the balance change. Local transaction coverage and block
    assignments can be incomplete, so even one recorded transaction cannot prove attribution.
    May raise RemoteError if the balances or block timestamp cannot be read.
    """
    node = evm_manager.node_inquirer
    location = EVM_CHAIN_ID_TO_LOCATION[node.chain_id]
    token = None if asset == node.native_token else asset.resolve_to_evm_token()

    before = node.query_archive_balance(
        address=address, block_number=block_number - 1, token=token,
    )
    after = node.query_archive_balance(address=address, block_number=block_number, token=token)
    try:
        timestamp = node.get_block_timestamp(block_number=block_number, full_transactions=False)
    except (DeserializationError, KeyError) as e:
        raise RemoteError(
            f'Invalid timestamp for {node.chain_id} block {block_number}: {e}',
            cause=FailureCause.BAD_DATA,
        ) from e

    # Validator withdrawals and block rewards have no transaction reference. Keep events
    # with a transaction reference tied to its block even if their timestamps coincide.
    with database.conn.read_snapshot_ctx() as cursor:
        identifiers = [row[0] for row in cursor.execute(
            """SELECT he.identifier FROM evm_transactions et
            JOIN chain_events_info cei ON cei.tx_ref = et.tx_hash
            JOIN history_events he ON he.identifier = cei.identifier
            WHERE et.chain_id = ? AND et.block_number = ? AND he.location = ?
            UNION ALL
            SELECT he.identifier FROM history_events he
            WHERE he.location = ? AND he.location_label = ? AND he.timestamp = ?
            AND NOT EXISTS (SELECT 1 FROM chain_events_info WHERE identifier = he.identifier)""",
            (
                node.chain_id.serialize_for_db(), block_number, location,
                location, address, ts_sec_to_ms(timestamp),
            ),
        )]
        events, eigenpods = get_accounting_events(
            cursor, DBHistoryEvents(database),
            HistoryEventFilterQuery.make(
                identifiers=identifiers, exclude_ignored_assets=True,
                assets=(asset,) if token is not None else None,
            ),
            include_eigenpods=node.chain_id == ChainID.ETHEREUM and asset == A_ETH,
        ) if identifiers else ([], None)

    amounts: dict[str, FVal] = defaultdict(lambda: ZERO)
    treat_eth2_as_eth = CachedSettings().get_entry('treat_eth2_as_eth') is True
    # balanceOf reads a single contract. Keep its events under the original token on upgrade.
    swapped_asset_ids = {asset.identifier: asset.identifier} if token is not None else None
    for event in events:
        for bucket, direction in Bucket.from_event(
            event, treat_eth2_as_eth=treat_eth2_as_eth,
            swapped_asset_ids=swapped_asset_ids,
            eigenpod_moves=eigenpods.moves if eigenpods else None,
        ):
            if (
                bucket.protocol is None and bucket.location_label == address and
                bucket.asset == asset.identifier
            ):
                amounts[event.group_identifier] += (
                    event.amount if direction == EventDirection.IN else -event.amount
                )
    decoded = sum(amounts.values(), ZERO)
    change = after - before
    return {
        'block_number': block_number,
        'asset': asset.identifier,
        'address': address,
        'balance_before': str(before),
        'balance_after': str(after),
        'onchain_change': str(change),
        'decoded_change': str(decoded),
        'difference': str(change - decoded),
        'direction_mismatch': change < ZERO < decoded or decoded < ZERO < change,
        'status': 'match' if change == decoded else 'discrepancy',
        'attribution': 'block_only',
        'local_coverage': 'unverified',
        'transactions': [
            {'group_identifier': group, 'net_amount': str(amount)}
            for group, amount in sorted(amounts.items())
        ],
    }


def inspect_transaction(database: DBHandler, group_identifier: str) -> dict[str, Any] | None:
    """The full event group with customization state, bucket effects and receipt evidence.

    Returns None when there is no such group. The receipt comparison is only made for EVM
    transactions; for other locations the decoded effects are all the evidence there is.
    """
    if len(events := get_group_events(database, group_identifier)) == 0:
        return None

    treat_eth2_as_eth = CachedSettings().get_entry('treat_eth2_as_eth') is True
    with database.conn.read_ctx() as cursor:
        single_exchange_labels = get_single_exchange_labels(cursor=cursor, database=database)
        mapping_states = get_mapping_states(cursor=cursor, events=events)
        processing_state = get_processing_state(cursor=cursor, database=database)
        moves, native_pods = get_eigenpod_group_effects(cursor, DBHistoryEvents(database), events)

    serialized_events = []
    net_by_bucket: dict[Bucket, FVal] = defaultdict(lambda: ZERO)
    for event in events:
        effects = serialize_effects(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
            eigenpod_moves=moves,
        )
        serialized_events.append(serialize_event_summary(
            event=event,
            mapping_states=mapping_states.get(event.identifier or -1, ()),
        ) | effects | ({
            'bridge_metadata_present': sorted(bridge_data.keys()),
        } if len(bridge_data := get_event_bridge_data(event)) != 0 else {}))
        for bucket, direction in Bucket.from_event(
            event=event,
            treat_eth2_as_eth=treat_eth2_as_eth,
            single_exchange_labels=single_exchange_labels,
            eigenpod_moves=moves,
        ):
            net_by_bucket[bucket] += event.amount if direction == EventDirection.IN else -event.amount  # noqa: E501

    customized = any(HistoryMappingState.CUSTOMIZED in x for x in mapping_states.values())
    result: dict[str, Any] = {
        'group_identifier': group_identifier,
        'location': events[0].location,
        'processing': processing_state,
        'customized': customized,
        'events': serialized_events,
        'net_effects': [
            {'bucket': serialize_bucket(bucket), 'net_amount': str(amount)}
            for bucket, amount in net_by_bucket.items()
        ],
        'receipt_comparison': None,
        'asset_signals': asset_signals(event.asset.identifier for event in events),
    }
    if not isinstance(first := events[0], EvmEvent) or first.location not in EVM_LOCATIONS:
        return result

    chain_id = location_to_chain(first.location).to_chain_id()
    dbevmtx = DBEvmTx(database)
    with database.conn.read_ctx() as cursor:
        transactions = dbevmtx.get_transactions(
            cursor=cursor,
            filter_=EvmTransactionsFilterQuery.make(tx_hash=first.tx_ref, chain_id=chain_id),
        )
        tracked = {  # evm accounts are saved checksummed
            string_to_evm_address(address)
            for address in database.get_blockchain_accounts(cursor).get(
                location_to_chain(first.location),
            )
        }
    if len(transactions) != 1:
        result['receipt_comparison'] = {'available': False, 'caveats': ['transaction_missing']}
        return result

    observed_raw, unvalued, caveats, result['transaction_metadata'] = _receipt_transfers(
        database=database,
        transaction=transactions[0],
        tracked=tracked,
        native_pods=native_pods,
    )
    observed: dict[AccountAsset, FVal] = defaultdict(lambda: ZERO)
    for (account, asset), amount in observed_raw.items():  # match the bucket asset identity
        observed[account, _bucket_asset(asset, treat_eth2_as_eth)] += amount
    decoded = _decoded_wallet_effects(
        events=events, treat_eth2_as_eth=treat_eth2_as_eth, eigenpod_moves=moves,
    )
    discrepancies = []
    for key in sorted({*observed, *decoded}):
        account, asset = key
        if (observed_amount := observed.get(key, ZERO)) != (decoded_amount := decoded.get(key, ZERO)):  # noqa: E501
            discrepancies.append({
                'account': account,
                'asset': asset,
                'observed_net': str(observed_amount),
                'decoded_net': str(decoded_amount),
                'difference': str(observed_amount - decoded_amount),
            })

    result['receipt_comparison'] = {
        'available': 'receipt_missing' not in caveats,
        'observed_net_by_account_asset': [
            {'account': account, 'asset': asset, 'net_amount': str(amount)}
            for (account, asset), amount in sorted(observed.items())
        ],
        'unvalued_token_transfers': unvalued,
        'discrepancies': discrepancies,
        'caveats': caveats,
        'interpretation': 'Discrepancies are evidence, not conclusions: wrapping, rebasing, '
                          'fee-on-transfer and spam tokens legitimately differ from the raw '
                          'transfers',
    }
    result['asset_signals'] = asset_signals([
        *(event.asset.identifier for event in events),
        *(asset for _, asset in observed),
        *(entry['asset'] for entry in unvalued),
    ])
    return result


def _link_state(database: DBHandler, event_identifier: int) -> dict[str, Any]:
    link_type = HistoryEventLinkType.BRIDGE_MATCH.serialize_for_db()
    with database.conn.read_ctx() as cursor:
        linked = cursor.execute(
            'SELECT left_event_id, right_event_id FROM history_event_links '
            'WHERE link_type = ? AND (left_event_id = ? OR right_event_id = ?)',
            (link_type, event_identifier, event_identifier),
        ).fetchone()
        ignored = cursor.execute(
            'SELECT 1 FROM history_event_link_ignores WHERE event_id = ? AND link_type = ?',
            (event_identifier, link_type),
        ).fetchone() is not None
    return {
        'linked_to_event_identifier': None if linked is None else (
            linked[1] if linked[0] == event_identifier else linked[0]
        ),
        'ignored': ignored,
    }


def is_bridge_match_anchor(event: HistoryBaseEntry) -> bool:
    """Whether the event is a bridge leg the matcher searches counterparts for."""
    return (event.event_type, event.event_subtype) in (
        (HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE),
        (HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE),
    ) or is_zksync_lite_exit(event)


class BridgeMatchScope(NamedTuple):
    """Where the matcher looks for counterparts of one bridge leg.

    The window and the assets are enforced by the matcher's candidate query, not by
    classify_bridge_candidate, so anything judging a candidate must check them itself.
    """
    window: int  # seconds
    assets_in_collection: tuple[Asset, ...]
    from_ts: TimestampMS
    to_ts: TimestampMS
    bridge_event: HistoryBaseEntry

    def excludes(self, candidate: HistoryBaseEntry) -> str | None:
        """Why the candidate is out of the matcher's search, None if it is in it."""
        deposit_side, withdrawal_side = (
            (candidate, self.bridge_event)
            if self.bridge_event.event_type == HistoryEventType.WITHDRAWAL
            else (self.bridge_event, candidate)
        )
        if (
            candidate.asset not in self.assets_in_collection and
            not can_match_crosscurve_cross_asset(deposit=deposit_side, withdrawal=withdrawal_side)
        ):
            return 'asset_not_in_collection'
        if not self.from_ts <= candidate.timestamp <= self.to_ts:
            return 'outside_time_window'
        return None


def get_bridge_match_scope(
        bridge_event: HistoryBaseEntry,
        settings: DBSettings,
) -> BridgeMatchScope:
    """The matcher's search for the leg. Only deposits get a protocol specific window."""
    window = (
        settings.bridge_match_time_range
        if bridge_event.event_type == HistoryEventType.WITHDRAWAL
        else get_bridge_match_window(
            event=bridge_event,
            default_window=settings.bridge_match_time_range,
        )
    )
    from_ts, to_ts = get_bridge_leg_timestamp_range_ms(
        bridge_event=bridge_event,
        match_window=window,
    )
    return BridgeMatchScope(
        window=window,
        assets_in_collection=get_bridge_match_assets_in_collection(deposit=bridge_event),
        from_ts=from_ts,
        to_ts=to_ts,
        bridge_event=bridge_event,
    )


def _serialize_candidate(
        bridge_event: HistoryBaseEntry,
        candidate: HistoryBaseEntry,
        tier: str | None,
        rejection: str | None,
) -> dict[str, Any]:
    return {
        'event_identifier': candidate.identifier,
        'group_identifier': candidate.group_identifier,
        'location': candidate.location,
        'location_label': candidate.location_label,
        'event_type': candidate.event_type.serialize(),
        'event_subtype': candidate.event_subtype.serialize(),
        'asset': candidate.asset.identifier,
        'amount': str(candidate.amount),
        'amount_difference': str(candidate.amount - bridge_event.amount),
        'counterparty': getattr(candidate, 'counterparty', None),
        'timestamp_ms': candidate.timestamp,
        'seconds_from_anchor': (candidate.timestamp - bridge_event.timestamp) // 1000,
        'tier': tier,
        'rejection': rejection,
    }


def explain_bridge_match(database: DBHandler, event_identifier: int) -> dict[str, Any] | None:
    """Every candidate counterpart of a bridge leg, and why each was or wasn't eligible.

    ``conclusion`` distinguishes a leg that is already linked or ignored, one with a unique
    eligible candidate (which the automatic matcher would link), an ambiguous one and one with
    zero eligible candidates. Zero eligible candidates is not evidence that no counterpart
    exists: the counterpart may be on an untracked account, undecoded, or outside the window.

    Returns None when the event does not exist or is not a bridge leg.
    """
    events_db = DBHistoryEvents(database)
    with database.conn.read_ctx() as cursor:
        found = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[event_identifier]),
        )
    if len(found) != 1 or not is_bridge_match_anchor(found[0]):
        return None

    bridge_event = found[0]
    settings = CachedSettings().get_settings()
    is_withdrawal = bridge_event.event_type == HistoryEventType.WITHDRAWAL
    scope = get_bridge_match_scope(bridge_event=bridge_event, settings=settings)
    window, assets_in_collection = scope.window, scope.assets_in_collection
    in_from, in_to = scope.from_ts, scope.to_ts
    link_state = _link_state(database, event_identifier)
    with database.conn.read_ctx() as cursor:
        excluded_ids = get_already_matched_event_ids(
            cursor=cursor,
            link_type=HistoryEventLinkType.BRIDGE_MATCH,
        )
        excluded_ids.discard(event_identifier)
        exact = find_bridge_transaction_exact_matches(
            events_db=events_db,
            bridge_event=bridge_event,
            cursor=cursor,
            excluded_ids=excluded_ids,
        )
        near_from, near_to = get_bridge_leg_timestamp_range_ms(
            bridge_event=bridge_event,
            match_window=window * NEAR_MISS_WINDOW_FACTOR,
        )
        pool = query_bridge_candidates(
            events_db=events_db,
            bridge_event=bridge_event,
            cursor=cursor,
            assets_in_collection=assets_in_collection,
            from_ts_ms=near_from,
            to_ts_ms=near_to,
        )

    candidates: list[dict[str, Any]] = []
    rejection_counts: defaultdict[str, int] = defaultdict(int)
    eligible: list[HistoryBaseEntry] = []
    for candidate in pool:
        if candidate.identifier == event_identifier:
            continue
        tier, rejection = classify_bridge_candidate(
            bridge_event=bridge_event,
            candidate=candidate,
            assets_in_collection=assets_in_collection,
            tolerance=settings.bridge_match_amount_tolerance,
            excluded_ids=excluded_ids,
        )
        in_window = in_from <= candidate.timestamp <= in_to
        reason = rejection.value if rejection is not None else (
            None if in_window else 'outside_time_window'
        )
        if reason is not None:
            rejection_counts[reason] += 1
        elif tier is not None:
            eligible.append(candidate)
        candidates.append(_serialize_candidate(
            bridge_event=bridge_event,
            candidate=candidate,
            tier=tier if reason is None else None,
            rejection=reason,
        ) | {'within_window': in_window})

    close = [x for x in eligible if classify_bridge_candidate(
        bridge_event, x, assets_in_collection, settings.bridge_match_amount_tolerance, excluded_ids,  # noqa: E501
    )[0] == 'close']
    if link_state['linked_to_event_identifier'] is not None:
        conclusion = 'already_linked'
    elif link_state['ignored']:
        conclusion = 'ignored'
    elif len(exact) == 1 or len(close or eligible) == 1:
        conclusion = 'unique_eligible_candidate'
    elif len(eligible) > 1:
        conclusion = 'ambiguous'
    else:
        conclusion = 'zero_eligible_candidates'

    bridge_data = get_event_bridge_data(bridge_event)
    candidates.sort(key=lambda x: (x['rejection'] is not None, abs(x['seconds_from_anchor'])))
    with database.conn.read_ctx() as cursor:
        processing_state = get_processing_state(cursor=cursor, database=database)
    return {
        'bridge_event': serialize_event_summary(bridge_event),
        'direction': 'withdrawal' if is_withdrawal else 'deposit',
        'processing': processing_state,
        'link_state': link_state,
        'conclusion': conclusion,
        'search': {
            'window_s': window,
            'searched_from_ts_ms': near_from,
            'searched_to_ts_ms': near_to,
            'window_from_ts_ms': in_from,
            'window_to_ts_ms': in_to,
            'amount_tolerance': str(settings.bridge_match_amount_tolerance),
            'assets_considered': [asset.identifier for asset in assets_in_collection],
        },
        'missing_metadata': [key for key in BRIDGE_METADATA_KEYS if key not in bridge_data] + (
            ['counterparty'] if getattr(bridge_event, 'counterparty', None) is None else []
        ),
        'exact_transfer_id_matches': [x.identifier for x in exact],
        'eligible_count': len(eligible),
        'rejection_counts': dict(sorted(rejection_counts.items())),
        'candidates': candidates[:MAX_LISTED_CANDIDATES],
        'asset_signals': asset_signals([
            bridge_event.asset.identifier,
            *(x['asset'] for x in candidates[:MAX_LISTED_CANDIDATES]),
        ]),
        'candidates_truncated': len(candidates) > MAX_LISTED_CANDIDATES,
        'interpretation': (
            'Zero eligible candidates means none of the saved events qualifies, not that no '
            'counterpart exists: it may be on an untracked account, not yet pulled or '
            'decoded, or settled outside the searched range'
        ) if conclusion == 'zero_eligible_candidates' else None,
    }


def _movement_link_state_and_excluded_ids(
        cursor: DBCursor,
        event_identifier: int,
) -> tuple[dict[str, Any], set[int]]:
    """Read link/ignore state for ``event_identifier`` and all already-matched IDs in one scan."""
    link_type = HistoryEventLinkType.ASSET_MOVEMENT_MATCH.serialize_for_db()
    linked_ids: set[int] = set()
    excluded_ids: set[int] = set()
    for left_id, right_id in cursor.execute(
        'SELECT left_event_id, right_event_id FROM history_event_links WHERE link_type = ?',
        (link_type,),
    ):
        left, right = int(left_id), int(right_id)
        excluded_ids.add(left)
        excluded_ids.add(right)
        if left == event_identifier:
            linked_ids.add(right)
        elif right == event_identifier:
            linked_ids.add(left)
    excluded_ids.discard(event_identifier)
    ignored = cursor.execute(
        'SELECT 1 FROM history_event_link_ignores WHERE event_id = ? AND link_type = ?',
        (event_identifier, link_type),
    ).fetchone() is not None
    return (
        {
            'linked_event_identifiers': sorted(linked_ids),
            'ignored': ignored,
        },
        excluded_ids,
    )


def is_exchange_transfer_anchor(event: HistoryBaseEntry) -> bool:
    """Whether the event is an exchange deposit/withdrawal movement the matcher pairs."""
    return isinstance(event, AssetMovement) and event.event_subtype in (
        HistoryEventSubType.RECEIVE,
        HistoryEventSubType.SPEND,
    )


def _serialize_movement_candidate(
        movement: AssetMovement,
        candidate: HistoryBaseEntry,
        expected_amounts: list[FVal],
        eligible_for_auto_match: bool,
        within_window: bool,
        rejection: str | None,
) -> dict[str, Any]:
    closest_expected = min(expected_amounts, key=lambda expected: abs(candidate.amount - expected))
    return {
        'event_identifier': candidate.identifier,
        'group_identifier': candidate.group_identifier,
        'location': candidate.location,
        'location_label': candidate.location_label,
        'candidate_kind': 'exchange' if isinstance(candidate, AssetMovement) else 'onchain',
        'event_type': candidate.event_type.serialize(),
        'event_subtype': candidate.event_subtype.serialize(),
        'asset': candidate.asset.identifier,
        'amount': str(candidate.amount),
        'amount_difference': str(candidate.amount - closest_expected),
        'counterparty': getattr(candidate, 'counterparty', None),
        'tx_ref': str(candidate.tx_ref) if isinstance(candidate, OnchainEvent) else None,
        'timestamp_ms': candidate.timestamp,
        'seconds_from_anchor': (candidate.timestamp - movement.timestamp) // 1000,
        'within_window': within_window,
        'eligible_for_auto_match': eligible_for_auto_match,
        'rejection': rejection,
    }


def explain_exchange_transfer_match(
        database: DBHandler,
        event_identifier: int,
) -> dict[str, Any] | None:
    """Every candidate counterpart of an exchange transfer, and why each was or wasn't eligible.

    Runs the asset-movement matcher's own classification rules and reports eligible and
    near-miss candidates (up to ``NEAR_MISS_WINDOW_FACTOR`` match windows away). Gas fee
    events are counted in ``rejection_counts`` but omitted from ``candidates`` to avoid noise.

    Returns None when the event does not exist or is not an exchange deposit/withdrawal movement.
    """
    settings = CachedSettings().get_settings()
    events_db = DBHistoryEvents(database)
    with database.conn.read_snapshot_ctx() as cursor:
        found = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(identifiers=[event_identifier]),
        )
        if len(found) != 1 or not is_exchange_transfer_anchor(found[0]):
            return None

        movement = found[0]
        assert isinstance(movement, AssetMovement)
        is_deposit = movement.event_subtype == HistoryEventSubType.RECEIVE
        group_events = events_db.get_history_events_internal(
            cursor=cursor,
            filter_query=HistoryEventFilterQuery.make(
                group_identifiers=[movement.group_identifier],
                order_by_rules=[('sequence_index', True)],
            ),
        )
        group_fee_events = [
            event for event in group_events
            if isinstance(event, AssetMovement) and event.event_subtype == HistoryEventSubType.FEE
        ]
        fee_event = group_fee_events[0] if len(group_fee_events) != 0 else None
        self_event_ids = {
            event_identifier,
            *(event.identifier for event in group_fee_events if event.identifier is not None),
        }
        window = _get_movement_match_window(
            asset_movement=movement,
            default_match_window=settings.asset_movement_time_range,
        )
        in_from, in_to = _get_movement_timestamp_range_ms(
            asset_movement=movement,
            time_range_seconds=window,
        )
        near_from, near_to = _get_movement_timestamp_range_ms(
            asset_movement=movement,
            time_range_seconds=window * NEAR_MISS_WINDOW_FACTOR,
        )
        assets_in_collection = _get_assets_in_collection(
            asset_movement=movement,
            assets_in_collection_cache={},
        )
        expected_amounts = _get_expected_amounts(
            asset_movement=movement,
            is_deposit=is_deposit,
            fee_event=fee_event,
        )
        link_state, excluded_ids = _movement_link_state_and_excluded_ids(
            cursor=cursor,
            event_identifier=event_identifier,
        )
        blockchain_accounts = database.get_blockchain_accounts(cursor)
        pool = _query_asset_movement_candidates(
            events_db=events_db,
            cursor=cursor,
            asset_timestamp_ranges=[(assets_in_collection, near_from, near_to)],
        )
        is_auto_ignored = _should_auto_ignore_movement(asset_movement=movement)
        if (
            len(link_state['linked_event_identifiers']) != 0 or
            link_state['ignored'] or
            is_auto_ignored
        ):
            matched: list[HistoryBaseEntry] = []
        else:
            in_window_pool = [
                candidate for candidate in pool
                if (
                    candidate.identifier not in self_event_ids and
                    in_from <= candidate.timestamp <= in_to
                )
            ]
            matched = find_asset_movement_matches(
                events_db=events_db,
                asset_movement=movement,
                is_deposit=is_deposit,
                fee_event=fee_event,
                match_window=window,
                cursor=cursor,
                assets_in_collection=assets_in_collection,
                blockchain_accounts=blockchain_accounts,
                already_matched_event_ids=excluded_ids,
                tolerance=settings.asset_movement_amount_tolerance,
                preloaded_possible_matches=in_window_pool,
            )
        processing_state = get_processing_state(cursor=cursor, database=database)

    matched_ids = {event.identifier for event in matched if event.identifier is not None}
    candidates: list[dict[str, Any]] = []
    rejection_counts: defaultdict[str, int] = defaultdict(int)
    eligible_count = 0
    for candidate in pool:
        if candidate.identifier in self_event_ids:
            continue
        rejection = classify_movement_candidate(
            asset_movement=movement,
            candidate=candidate,
            expected_amounts=expected_amounts,
            tolerance=settings.asset_movement_amount_tolerance,
            blockchain_accounts=blockchain_accounts,
            already_matched_event_ids=excluded_ids,
        )
        in_window = in_from <= candidate.timestamp <= in_to
        reason = rejection.value if rejection is not None else (
            None if in_window else 'outside_time_window'
        )
        if reason is not None:
            rejection_counts[reason] += 1
            if rejection == MovementCandidateRejection.GAS_FEE:
                continue
        else:
            eligible_count += 1
        candidates.append(_serialize_movement_candidate(
            movement=movement,
            candidate=candidate,
            expected_amounts=expected_amounts,
            eligible_for_auto_match=reason is None and candidate.identifier in matched_ids,
            within_window=in_window,
            rejection=reason,
        ))

    if len(link_state['linked_event_identifiers']) != 0:
        conclusion = 'already_linked'
    elif link_state['ignored']:
        conclusion = 'ignored'
    elif is_auto_ignored:
        conclusion = 'auto_ignored'
    elif len(matched) == 1:
        conclusion = 'unique_eligible_candidate'
    elif len(matched) > 1:
        conclusion = 'ambiguous'
    else:
        conclusion = 'zero_eligible_candidates'

    candidates.sort(key=lambda x: (
        x['rejection'] is not None,
        not x['eligible_for_auto_match'],
        not x['within_window'],
        abs(x['seconds_from_anchor']),
    ))
    extra_data = movement.extra_data or {}
    tx_ref = extra_data.get('transaction_id') or extra_data.get('reference')
    address = extra_data.get('address')
    return {
        'movement_event': serialize_event_summary(movement),
        'direction': 'deposit' if is_deposit else 'withdrawal',
        'fee': None if fee_event is None else {
            'asset': fee_event.asset.identifier,
            'amount': str(fee_event.amount),
        },
        'metadata': {
            'tx_ref': tx_ref if isinstance(tx_ref, str) and tx_ref != '' else None,
            'address': address if isinstance(address, str) and address != '' else None,
        },
        'processing': processing_state,
        'link_state': link_state,
        'conclusion': conclusion,
        'search': {
            'window_s': window,
            'searched_from_ts_ms': near_from,
            'searched_to_ts_ms': near_to,
            'window_from_ts_ms': in_from,
            'window_to_ts_ms': in_to,
            'amount_tolerance': str(settings.asset_movement_amount_tolerance),
            'expected_amounts': [str(amount) for amount in expected_amounts],
            'assets_considered': [asset.identifier for asset in assets_in_collection],
        },
        'eligible_count': eligible_count,
        'auto_match_candidate_ids': [x.identifier for x in matched if x.identifier is not None],
        'rejection_counts': dict(sorted(rejection_counts.items())),
        'candidates': candidates[:MAX_LISTED_CANDIDATES],
        'asset_signals': asset_signals([
            movement.asset.identifier,
            *(x['asset'] for x in candidates[:MAX_LISTED_CANDIDATES]),
        ]),
        'candidates_truncated': len(candidates) > MAX_LISTED_CANDIDATES,
        'interpretation': (
            'Zero eligible candidates means none of the saved events qualifies, not that no '
            'counterpart exists: the on-chain leg may be on an untracked account, not yet '
            'pulled or decoded, settled outside the searched range, or belong to an external '
            'party'
        ) if conclusion == 'zero_eligible_candidates' else None,
    }
