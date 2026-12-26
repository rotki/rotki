from typing import TYPE_CHECKING, NamedTuple

from rotkehlchen.assets.asset import Asset, EvmToken

from .constants import CPT_COMPOUND, CTOKEN_IDENTIFIERS

if TYPE_CHECKING:
    from rotkehlchen.accounting.structures.balance import Balance, BalanceType
    from rotkehlchen.fval import FVal


class CompoundBalance(NamedTuple):
    balance_type: BalanceType
    balance: Balance
    apy: FVal | None

    def serialize(self) -> dict[str, str | dict[str, str] | None]:
        return {
            'balance': self.balance.serialize(),
            'apy': self.apy.to_percentage(precision=2) if self.apy else None,
        }


def is_compound_v2_share(asset: Asset) -> bool:
    """Identify cTokens even when removing a spam flag cleared the protocol tag."""
    return asset.identifier in CTOKEN_IDENTIFIERS or (
        isinstance(asset, EvmToken) and
        asset.protocol == CPT_COMPOUND and
        len(asset.underlying_tokens) != 0
    )
