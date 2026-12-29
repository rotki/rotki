from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.assets.asset import LIABILITY_PROTOCOLS
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_VAULT
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.weth.constants import CHAIN_ID_TO_WETH_MAPPING
from rotkehlchen.constants import DAY_IN_MILLISECONDS, DAY_IN_SECONDS, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.event_metrics import BALANCE_REPLAY_SEQUENCE
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryBaseEntry, is_compound_v3_settlement
from rotkehlchen.history.events.structures.types import HistoryEventSubType
from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.types import EventMetricKey, Timestamp

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.types import TimestampMS

_WETH_BY_LOCATION: Final = {
    EVM_CHAIN_ID_TO_LOCATION[chain]: token.identifier
    for chain, token in CHAIN_ID_TO_WETH_MAPPING.items()
}


def daily_loan_balances(
        cursor: DBCursor,
        opening_day: Timestamp,
        end_ms: TimestampMS,
        excluded: str,
        bindings: tuple[str, ...],
) -> dict[Timestamp, dict[str, FVal]]:
    """Replay observed principal for loans without a separate transferable debt balance.

    Borrowed funds still belong to the wallet. Only follow processed wallet movements,
    except for Compound's collateral settlements which intentionally have no wallet metric.
    A payment above outstanding principal can include interest. It still leaves the wallet
    in full, but cannot create credit or settle another account's loan.
    """
    borrow = HistoryEventSubType.GENERATE_DEBT.serialize()
    # IS FALSE lets SQLite select the sparse subtype index instead of scanning all
    # non-ignored events on each chart refresh.
    rows = cursor.execute(
        f"""SELECT he.timestamp, he.location, he.location_label, c.counterparty,
                   COALESCE(m.asset, he.asset), he.subtype, he.amount, he.extra_data,
                   he.notes, he.identifier, m.id
            FROM history_events he JOIN chain_events_info c USING(identifier)
            LEFT JOIN event_metrics m ON m.event_identifier = he.identifier
                AND m.metric_key = ? AND m.timestamp = he.timestamp AND m.sequence_index >= 0
            WHERE he.subtype IN (?, ?) AND he.timestamp < ? AND he.ignored IS FALSE
                AND c.counterparty NOT IN ({','.join('?' * len(LIABILITY_PROTOCOLS))})
                AND COALESCE(m.asset, he.asset) NOT IN ({excluded})
            ORDER BY he.timestamp, {BALANCE_REPLAY_SEQUENCE}, he.identifier""",
        (
            EventMetricKey.BALANCE.serialize(), borrow,
            HistoryEventSubType.PAYBACK_DEBT.serialize(), end_ms, *LIABILITY_PROTOCOLS, *bindings,
        ),
    )
    principal: dict[tuple[str, str, str, str, str], tuple[str, FVal]] = {}
    totals: dict[str, FVal] = {}
    changes: dict[Timestamp, dict[str, FVal]] = {}
    for ts, location, label, protocol, asset, subtype, raw, extra, notes, event_id, metric in rows:
        metadata: dict[str, Any] | None = HistoryBaseEntry.deserialize_extra_data(
            (event_id,), extra,
        )
        if not isinstance(metadata, dict):
            metadata = {}
        if metric is None and not (
            protocol == CPT_COMPOUND_V3 and subtype != borrow and
            is_compound_v3_settlement(notes, metadata)
        ):
            continue

        account, market = label, str(metadata.get('market_id', ''))
        if protocol == CPT_VAULT and (vault := metadata.get('cdp_id')) is not None:
            market = str(vault).lstrip('0')
            account = ''  # A vault can be repaid through a different wallet.
        # The bulker unwraps Comet's WETH. Match both routes to the same market but
        # keep the opening denomination so the loan can offset the borrowed wallet funds.
        underlying = asset
        if protocol == CPT_COMPOUND_V3:
            if isinstance(borrower := metadata.get('borrower'), str) and borrower:
                account = borrower
            if asset == A_ETH.identifier:
                underlying = _WETH_BY_LOCATION.get(location, asset)
        key = (location, account, protocol, underlying, market)
        denomination, outstanding = principal.get(key, (asset, ZERO))
        amount = FVal(raw)
        if amount <= ZERO:
            continue
        delta = amount if subtype == borrow else -min(amount, outstanding)
        if delta == ZERO:
            continue

        if (remaining := outstanding + delta) == ZERO:
            del principal[key]
        else:
            principal[key] = (denomination, remaining)
        totals[denomination] = totals.get(denomination, ZERO) + delta
        day = max(opening_day, Timestamp(ts // DAY_IN_MILLISECONDS * DAY_IN_SECONDS))
        changes.setdefault(day, {})[denomination] = totals[denomination]

    return changes
