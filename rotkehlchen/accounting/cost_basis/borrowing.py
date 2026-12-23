from collections import Counter
from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import CHAIN_TO_WRAPPED_TOKEN
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_VAULT
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DAI
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.types import CHAINID_TO_SUPPORTED_BLOCKCHAIN

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.accounting.cost_basis.rules import CostBasisRules
    from rotkehlchen.assets.asset import EvmToken
    from rotkehlchen.fval import FVal
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


def is_debt_underlying(debt: EvmToken, asset: Asset) -> bool:
    """Prefer the reserve identifier. Newly discovered debt tokens may only have a symbol."""
    if (chain := CHAINID_TO_SUPPORTED_BLOCKCHAIN.get(debt.chain_id)) is None:
        return False
    if asset.identifier == chain.get_native_token_id():
        asset = CHAIN_TO_WRAPPED_TOKEN.get(chain, asset)

    if debt.underlying_tokens:
        return (
            len(debt.underlying_tokens) == 1 and
            debt.underlying_tokens[0].get_identifier(debt.chain_id) == asset.identifier
        )

    try:
        token = asset.resolve_to_evm_token()
    except (UnknownAsset, WrongAssetType):
        return False
    return (
        token.chain_id == debt.chain_id and
        bool(token.symbol) and
        debt.symbol.endswith(token.symbol)
    )


class Loan(NamedTuple):
    location: str
    account: str
    asset: str
    protocol: str
    vault: str


def _loan(event: EvmEvent) -> Loan | None:
    if not event.location_label:
        return None

    vault = ''
    if event.counterparty == CPT_VAULT:
        vault = str((event.extra_data or {}).get('cdp_id')).lstrip('0')
        if event.asset != A_DAI or not vault.isascii() or not vault.isdecimal():
            return None
    elif event.counterparty == CPT_AAVE_V2:
        # The decoder labels delegated transfers with the recipient or payer, not the
        # debt owner. These notes are the only indication in previously decoded history.
        if event.notes and (' on behalf of 0x' in event.notes or ' for 0x' in event.notes):
            return None
    else:
        return None

    return Loan(
        event.location, event.location_label, event.asset.identifier, event.counterparty, vault,
    )


class Borrowing:
    """Track principal independently of transferable wallet lots across incremental passes."""

    def __init__(self) -> None:
        self.principal: dict[Loan, FVal] = {}
        self.explicit_interest: Counter[tuple[str, Loan, FVal]] = Counter()

    def index_interest(self, group: Sequence[HistoryBaseEntry], rules: CostBasisRules) -> None:
        for event in group:
            if (
                event.event_type == HistoryEventType.SPEND and
                event.event_subtype in (
                    HistoryEventSubType.INTEREST, HistoryEventSubType.INTEREST_PAYMENT,
                    HistoryEventSubType.FEE,
                ) and event.amount > ZERO and isinstance(event, EvmEvent) and
                (loan := _loan(event)) is not None and
                (rule := rules.get(event)) is not None and rule.taxable and
                rule.count_entire_amount_spend
            ):
                self.explicit_interest[event.group_identifier, loan, event.amount] += 1

    def apply(self, event: HistoryBaseEntry) -> FVal:
        """Return only the excess paid beyond observed principal. An unmatched payment
        may be principal from missing history, so never infer an expense from it alone.
        """
        if (
            event.event_subtype not in (
                HistoryEventSubType.GENERATE_DEBT, HistoryEventSubType.PAYBACK_DEBT,
            ) or event.amount <= ZERO or not isinstance(event, EvmEvent) or
            (loan := _loan(event)) is None
        ):
            return ZERO

        if event.event_subtype == HistoryEventSubType.GENERATE_DEBT:
            if (
                (loan.protocol == CPT_AAVE_V2 and event.event_type == HistoryEventType.RECEIVE) or
                (loan.protocol == CPT_VAULT and event.event_type == HistoryEventType.WITHDRAWAL)
            ):
                self.principal[loan] = self.principal.get(loan, ZERO) + event.amount
            return ZERO

        if event.event_type != HistoryEventType.SPEND:
            return ZERO

        liquidated = (event.extra_data or {}).get('is_liquidation') is True
        # Aave burns debt tokens rather than spending the reserve from the wallet.
        if liquidated and loan not in self.principal:
            try:
                debt = event.asset.resolve_to_evm_token()
            except (UnknownAsset, WrongAssetType):
                return ZERO
            matches = [
                key for key in self.principal
                if self.principal[key] > ZERO and key == loan._replace(asset=key.asset) and
                is_debt_underlying(debt, Asset(key.asset))
            ]
            if len(matches) != 1:
                return ZERO
            loan = matches[0]
        if (principal := self.principal.get(loan)) is None:
            return ZERO
        if principal > event.amount:
            self.principal[loan] = principal - event.amount
            return ZERO

        if liquidated:
            del self.principal[loan]
            return ZERO

        # Zero distinguishes interest-only installments from repayments with no observed draw.
        self.principal[loan] = ZERO
        interest = event.amount - principal
        if self.explicit_interest[key := (event.group_identifier, loan, interest)] > 0:
            self.explicit_interest[key] -= 1
            return ZERO
        return interest
