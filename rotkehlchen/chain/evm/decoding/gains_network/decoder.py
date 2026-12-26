from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.decoding.erc4626 import DirectErc4626Decoder

from .constants import CPT_GAINS_NETWORK, GAINS_VAULTS

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress


class GainsNetworkCommonDecoder(DirectErc4626Decoder):

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            vault: (self._decode_vault, underlying_id)
            for vault, underlying_id in GAINS_VAULTS[self.node_inquirer.chain_id].items()
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_GAINS_NETWORK,
            label='Gains Network',
            icon='lu-vault',
        ),)
