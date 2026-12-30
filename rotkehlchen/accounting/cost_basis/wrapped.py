"""Pair wrapped assets by transaction, wallet and reserve before moving principal."""
from collections import defaultdict
from typing import TYPE_CHECKING, Final

from rotkehlchen.assets.receipt_tokens import BALANCE_ACCRUING_PROTOCOLS
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.pendle.constants import CPT_PENDLE
from rotkehlchen.chain.evm.decoding.spark.constants import CPT_SPARK
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.chains import location_to_chain

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.accounting.cost_basis.receipt_matching import ReceiptTokenMatcher
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


# Balance-accruing tokens require separate reserve and beneficiary matching.
SHARE_PROTOCOLS: Final = frozenset({
    CPT_AAVE_V3, CPT_SPARK, CPT_COMPOUND, CPT_COMPOUND_V3, CPT_MORPHO, CPT_WETH,
})


def is_one_to_one_wrapper(protocol: str | None) -> bool:
    """Only these conversions require the same number of units on both legs."""
    return protocol == CPT_WETH or protocol in BALANCE_ACCRUING_PROTOCOLS


def allows_share_transfer(rules: CostBasisRules, event: EvmEvent) -> bool:
    """Missing rules leave verified principal intact. Explicit tax and swap rules win."""
    info = rules.resolve_info(
        event.identifier, event.event_type, event.event_subtype, event.counterparty,
    )
    return info is None or (
        not info.links and not info.rule.taxable and not info.rule.count_entire_amount_spend and
        not info.rule.count_cost_basis_pnl and
        info.rule.accounting_treatment in (None, TxAccountingTreatment.BASIS_TRANSFER)
    )


def is_share_pair(
        cash: HistoryBaseEntry,
        share: HistoryBaseEntry,
        require_reserve: bool = False,
) -> bool:
    """Check both directions without assuming a one-to-one lending share price."""
    if (
        not isinstance(cash, EvmEvent) or not isinstance(share, EvmEvent) or
        cash.counterparty != share.counterparty or cash.location != share.location or
        cash.tx_ref != share.tx_ref or cash.timestamp != share.timestamp or
        cash.group_identifier != share.group_identifier or
        not cash.location_label or cash.location_label != share.location_label or
        cash.amount <= ZERO or share.amount <= ZERO or cash.asset == share.asset
    ):
        return False

    chain = location_to_chain(cash.location)
    if cash.counterparty == CPT_WETH:
        return (
            cash.amount == share.amount and cash.asset == A_ETH and
            share.asset == CHAIN_TO_WRAPPED_TOKEN.get(chain)
        )

    try:
        token = share.asset.resolve_to_evm_token()
    except (UnknownAsset, WrongAssetType):
        return False

    if (
        cash.counterparty == CPT_MORPHO and isinstance(cash.extra_data, dict) and
        (vault := cash.extra_data.get('vault')) is not None and vault != token.evm_address
    ):
        return False

    if not token.underlying_tokens:
        return not require_reserve  # Some decoded cTokens have no reserve metadata.
    reserve = (
        CHAIN_TO_WRAPPED_TOKEN.get(chain)
        if cash.asset.identifier == chain.get_native_token_id() else cash.asset
    )
    return (
        reserve is not None and len(token.underlying_tokens) == 1 and
        token.underlying_tokens[0].get_identifier(token.chain_id) == reserve.identifier
    )


def is_redemption_pair(
        burn: HistoryBaseEntry,
        receipt: HistoryBaseEntry,
        tokens: ReceiptTokenMatcher,
) -> bool:
    """Identify both legs independently of how the user taxes the return."""
    return (
        isinstance(burn, EvmEvent) and isinstance(receipt, EvmEvent) and
        burn.event_type == HistoryEventType.SPEND and
        burn.event_subtype == HistoryEventSubType.RETURN_WRAPPED and
        receipt.event_type == HistoryEventType.WITHDRAWAL and
        receipt.event_subtype == HistoryEventSubType.REDEEM_WRAPPED and
        bool(burn.counterparty) and burn.counterparty == receipt.counterparty and
        bool(burn.location_label) and bool(receipt.location_label) and (
            tokens.matches_redemption(burn, receipt)
            if burn.counterparty in BALANCE_ACCRUING_PROTOCOLS else
            burn.location_label == receipt.location_label
        ) and
        burn.location == receipt.location and burn.tx_ref == receipt.tx_ref and
        burn.group_identifier == receipt.group_identifier and
        burn.timestamp == receipt.timestamp and burn.asset != receipt.asset and
        burn.amount > ZERO and receipt.amount > ZERO
    )


def _is_single_pendle_pt_return(
        burn: EvmEvent,
        receipt: EvmEvent,
        group_events: Sequence[HistoryBaseEntry],
) -> bool:
    """PT, YT, SY and LP exits share event types. Only a lone PT payout carries principal."""
    try:
        token = burn.asset.resolve_to_evm_token()
    except (UnknownAsset, WrongAssetType):
        return False

    return token.protocol == CPT_PENDLE and token.symbol.startswith('PT-') and all(
        event is burn or event is receipt or
        event.event_type == HistoryEventType.INFORMATIONAL or (
            event.event_type == HistoryEventType.SPEND and
            event.event_subtype == HistoryEventSubType.FEE and
            getattr(event, 'counterparty', None) == CPT_GAS
        )
        for event in group_events
    )


def is_legacy_withdrawal(rules: CostBasisRules, event: HistoryBaseEntry) -> bool:
    """The pre-v10 generic withdrawal valued the receipt independently of its burn."""
    info = rules.resolve_info(
        event.identifier, event.event_type, event.event_subtype,
        getattr(event, 'counterparty', None),
    )
    return (
        info is not None and not info.is_event_specific and info.event_key[2] is None and
        not info.links and not info.rule.taxable and not info.rule.count_entire_amount_spend and
        info.rule.count_cost_basis_pnl and info.rule.accounting_treatment is None
    )


def allows_wrapped_receipt(rules: CostBasisRules, event: EvmEvent) -> bool:
    """A transfer on the burn can also cover a withdrawal under the old generic rule."""
    return allows_share_transfer(rules, event) or (
        event.event_type == HistoryEventType.WITHDRAWAL and is_legacy_withdrawal(rules, event)
    )


def carries_basis(
        rules: CostBasisRules,
        outgoing: EvmEvent,
        incoming: EvmEvent,
) -> bool:
    """Published transfers are on the cash leg. A burn can also explicitly carry basis."""
    if not allows_share_transfer(rules, outgoing):
        return False

    outgoing_rule = rules.get(outgoing)
    if (
        outgoing_rule is not None and
        outgoing_rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER
    ):
        return allows_wrapped_receipt(rules, incoming)

    return (
        outgoing_rule is not None and incoming.event_type == HistoryEventType.WITHDRAWAL and
        (rule := rules.get(incoming)) is not None and
        rule.accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER and
        allows_share_transfer(rules, incoming)
    )


def _conversion_indices(
        events: list[HistoryBaseEntry],
        indices: list[int],
        tokens: ReceiptTokenMatcher,
        group_events: Sequence[HistoryBaseEntry],
) -> tuple[list[list[int]], list[HistoryBaseEntry]]:
    """Recognize independent conversions before consulting any accounting rules."""
    def compatible(i: int, j: int, require_reserve: bool = False) -> bool:
        burn, receipt = events[i], events[j]
        if i + 1 == j and burn.event_subtype in (
            HistoryEventSubType.REDEEM_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED,
        ):
            burn, receipt = receipt, burn

        if not isinstance(burn, EvmEvent) or not isinstance(receipt, EvmEvent):
            return False
        if burn.event_type == HistoryEventType.DEPOSIT:
            return (
                burn.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED and
                receipt.event_type == HistoryEventType.RECEIVE and
                receipt.event_subtype == HistoryEventSubType.RECEIVE_WRAPPED and
                is_share_pair(burn, receipt, require_reserve)
            )
        if not is_redemption_pair(burn, receipt, tokens):
            return False
        if burn.counterparty in SHARE_PROTOCOLS:
            return is_share_pair(receipt, burn, require_reserve)
        if burn.counterparty == CPT_PENDLE:
            return _is_single_pendle_pt_return(burn, receipt, group_events)
        return True

    if len(indices) == 2:
        if compatible(indices[0], indices[1]):
            return [indices], []
        return [], [events[i] for i in indices]

    gateways: defaultdict[tuple[str, FVal], list[int]] = defaultdict(list)
    for idx in indices:
        if (gateway := tokens.native_gateway(leg := events[idx])) is not None:
            gateways[gateway, leg.amount].append(idx)

    pairs: list[list[int]] = []
    unmatched: list[HistoryBaseEntry] = []
    handled: set[int] = set()
    for group in gateways.values():
        wallets = {events[i].location_label for i in group}
        if len(wallets) == 1 or (len(group) == 2 * len(wallets) and all(
            first + 1 == last and events[first].location_label == events[last].location_label
            for first, last in zip(group[::2], group[1::2], strict=True)
        )):
            continue  # Validate independent adjacent pairs in the wallet pass below.
        handled.update(group)
        if len(group) == 2 and compatible(group[0], group[1], require_reserve=True):
            pairs.append(group)
        else:
            unmatched.extend(events[i] for i in group)

    groups: defaultdict[tuple[str | None, FVal | None], list[int]] = defaultdict(list)
    for idx in indices:
        if idx not in handled:
            leg = events[idx]
            # A lending share can redeem for a different quantity of the underlying.
            protocol = getattr(leg, 'counterparty', None)
            amount = leg.amount if is_one_to_one_wrapper(protocol) else None
            groups[leg.location_label, amount].append(idx)

    for group in groups.values():
        candidates = [group[i:i + 2] for i in range(0, len(group), 2)]
        # Distinct pairs in the same group need independent reserve evidence. Two
        # burns followed by two payouts are still ambiguous, even if quantities agree.
        distinct = len({(events[i].event_type, events[i].asset) for i in group}) > 2
        if len(group) % 2 == 0 and all(
            (len(group) == 2 or i + 1 == j) and compatible(i, j, distinct)
            for i, j in candidates
        ):
            pairs.extend(candidates)
        else:
            unmatched.extend(events[i] for i in group)
    return pairs, unmatched


def split_conversions(
        events: list[HistoryBaseEntry],
        indices: list[int],
        tokens: ReceiptTokenMatcher,
        group_events: Sequence[HistoryBaseEntry],
) -> tuple[list[tuple[EvmEvent, EvmEvent]], list[HistoryBaseEntry]]:
    """Put verified adjacent receipt-first pairs in debit order for every replay pass."""
    matched, unresolved = _conversion_indices(events, indices, tokens, group_events)
    pairs = []
    for first, last in matched:
        outgoing, incoming = events[first], events[last]
        assert isinstance(outgoing, EvmEvent) and isinstance(incoming, EvmEvent)
        if outgoing.event_subtype in (
            HistoryEventSubType.REDEEM_WRAPPED, HistoryEventSubType.RECEIVE_WRAPPED,
        ):
            outgoing, incoming = incoming, outgoing
            events[first], events[last] = outgoing, incoming
        pairs.append((outgoing, incoming))
    return pairs, unresolved
