"""Pair wrapped assets by transaction, wallet and reserve before moving principal."""
from collections import defaultdict
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.aave import is_aave_gateway_return
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.ethereum.modules.lockedgno.constants import CPT_LOCKEDGNO
from rotkehlchen.chain.ethereum.modules.yearn.constants import CPT_YEARN_V1, CPT_YEARN_V2
from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2, CPT_AAVE_V3
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.decoding.curve.constants import CPT_CURVE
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

    from rotkehlchen.accounting.cost_basis.aave import AaveV2Claims
    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


# Aave V2 needs reserve and beneficiary matching in AaveV2Claims.
SHARE_PROTOCOLS: Final = frozenset({
    CPT_AAVE_V3, CPT_SPARK, CPT_COMPOUND, CPT_COMPOUND_V3, CPT_MORPHO, CPT_WETH,
})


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
        *,
        allow_gateway: bool = False,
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
            burn.location_label == receipt.location_label or
            (allow_gateway and is_aave_gateway_return(burn, receipt))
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


def can_transfer_redemption(
        rules: CostBasisRules,
        burn: HistoryBaseEntry,
        receipt: HistoryBaseEntry,
        group_events: Sequence[HistoryBaseEntry],
        *,
        french: bool = False,
) -> bool:
    """Apply the incoming basis-transfer default to its unique non-taxable share return.

    Enabling it for all burns would also transfer cost to unrelated credits. Both rules must
    retain the defaults' effective settings.
    """
    if (
        not isinstance(burn, EvmEvent) or not isinstance(receipt, EvmEvent) or
        not is_redemption_pair(burn, receipt, allow_gateway=french)
    ):
        return False

    if burn.counterparty == CPT_PENDLE and not _is_single_pendle_pt_return(
        burn, receipt, group_events,
    ):
        return False

    if french and burn.counterparty in SHARE_PROTOCOLS:
        return allows_share_transfer(rules, burn) and allows_share_transfer(rules, receipt)

    equivalent_rule = french and burn.counterparty == CPT_CURVE
    burn_defaults: tuple[str | None, ...] = (None,)
    if burn.counterparty == CPT_CURVE:
        burn_defaults = (CPT_CURVE,)
    elif french and burn.counterparty == CPT_AAVE_V2:
        burn_defaults = (None, burn.counterparty)

    for event, counterparties, treatment in (
        (burn, burn_defaults, None),
        (
            receipt, (None, CPT_YEARN_V1, CPT_YEARN_V2, CPT_LOCKEDGNO),
            TxAccountingTreatment.BASIS_TRANSFER,
        ),
    ):
        if (
            (info := rules.resolve_info(
                event_identifier=event.identifier, event_type=event.event_type,
                event_subtype=event.event_subtype, counterparty=event.counterparty,
            )) is None or info.links or
            (
                not equivalent_rule and
                not (french and burn.counterparty == CPT_AAVE_V2 and event is receipt) and
                (info.is_event_specific or info.event_key[2] not in counterparties)
            ) or
            info.rule.taxable or info.rule.count_entire_amount_spend or
            info.rule.count_cost_basis_pnl or
            (
                info.rule.accounting_treatment != treatment and not (
                    equivalent_rule and event is receipt and
                    info.rule.accounting_treatment is None
                )
            )
        ):
            return False

    return True


def split_redemptions(
        events: list[HistoryBaseEntry],
        indices: list[int],
        claims: AaveV2Claims,
) -> tuple[list[list[int]], list[HistoryBaseEntry]]:
    """Pair returns by wallet, using quantities only for one-to-one wrappers."""
    def compatible(i: int, j: int, require_reserve: bool = False) -> bool:
        burn, receipt = events[i], events[j]
        if i + 1 == j and burn.event_subtype == HistoryEventSubType.REDEEM_WRAPPED:
            burn, receipt = receipt, burn

        if not is_redemption_pair(burn, receipt, allow_gateway=True):
            return False

        if isinstance(burn, EvmEvent) and burn.counterparty in SHARE_PROTOCOLS:
            return is_share_pair(receipt, burn, require_reserve)

        return claims.compatible_return(burn, receipt, require_reserve)

    if len(indices) == 2:
        if compatible(indices[0], indices[1]):
            return [indices], []
        return [], [events[i] for i in indices]

    gateways: defaultdict[tuple[str, FVal], list[int]] = defaultdict(list)
    for idx in indices:
        if (gateway := claims.gateway(leg := events[idx])) is not None:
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
            amount = leg.amount if getattr(leg, 'counterparty', None) in (
                CPT_AAVE_V2, CPT_WETH,
            ) else None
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
