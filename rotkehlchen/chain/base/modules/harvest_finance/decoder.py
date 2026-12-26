from typing import TYPE_CHECKING, Any

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.ethereum.modules.harvest_finance.constants import CPT_HARVEST_FINANCE
from rotkehlchen.chain.evm.decoding.erc4626 import DirectErc4626Decoder

from .constants import HARVEST_MOONWELL_VAULTS

if TYPE_CHECKING:
    from rotkehlchen.types import ChecksumEvmAddress


class HarvestFinanceDecoder(DirectErc4626Decoder):

    def addresses_to_decoders(self) -> dict[ChecksumEvmAddress, tuple[Any, ...]]:
        return {
            vault: (self._decode_vault, underlying_id)
            for vault, underlying_id in HARVEST_MOONWELL_VAULTS.items()
        }

    @staticmethod
    def counterparties() -> tuple[CounterpartyDetails, ...]:
        return (CounterpartyDetails(
            identifier=CPT_HARVEST_FINANCE,
            label='Harvest Finance',
            image='harvest.svg',
        ),)
