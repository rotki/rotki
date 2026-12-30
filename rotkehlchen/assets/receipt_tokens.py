"""Asset metadata for receipt tokens that accrue through their balance."""
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.assets.asset import Asset, is_liability_token
from rotkehlchen.chain.ethereum.modules.aave.v2.constants import ETH_GATEWAYS
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress

# One receipt unit represents one underlying unit. Only the listed native gateways
# can pay a different wallet. Exchange-rate shares require a different valuation.
BALANCE_ACCRUING_PROTOCOLS: Final[dict[str, dict[str, tuple[ChecksumEvmAddress, ...]]]] = {
    CPT_AAVE_V2: {LOCATION_ETHEREUM: ETH_GATEWAYS},
}


class ReceiptToken(NamedTuple):
    protocol: str
    address: ChecksumEvmAddress
    underlying: str | None

    @classmethod
    def resolve(cls, identifier: str) -> ReceiptToken | None:
        if '/erc20:' not in identifier:
            return None

        try:
            token = Asset(identifier).resolve_to_evm_token()
        except (UnknownAsset, WrongAssetType):
            return None  # An unidentified asset cannot establish a reserve relationship.

        if (
            token.protocol is None or token.protocol not in BALANCE_ACCRUING_PROTOCOLS or
            is_liability_token(token.protocol, token.symbol) or
            len(token.underlying_tokens) > 1
        ):
            return None

        return cls(
            token.protocol, token.evm_address,
            token.underlying_tokens[0].get_identifier(token.chain_id)
            if token.underlying_tokens else None,
        )
