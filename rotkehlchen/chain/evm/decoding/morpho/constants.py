from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from eth_typing import ABI

    from rotkehlchen.types import ChecksumEvmAddress

CPT_MORPHO: Final = 'morpho'
MORPHO_VAULT_ABI: ABI = [{'inputs': [{'name': 'shares', 'type': 'uint256'}], 'name': 'convertToAssets', 'outputs': [{'name': '', 'type': 'uint256'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501

# Topic for AccrueInterest(uint256,uint256)
ACCRUE_INTEREST_V1: Final = b'\xf6o(\xb4\tu\xdb\xb93\x915B\xc7\xe6\xa0\xf5\n\x1d\x0f \xaat\xean\x0e\xfee\xabac#\xec'  # noqa: E501
# Topic for AccrueInterest(uint256,uint256,uint256,uint256)
ACCRUE_INTEREST_V2: Final = b'M\xec\x04\xe7P\xca\x11S|\xab\xcd\x8a\x9e\xab\x06IM\xe0\x8d\xa3s[\xc8\x87\x1c\xd4\x12P\xe1\x90\xbc\x04'  # noqa: E501

# https://docs.morpho.org/developers/contracts/addresses/
# Ethereum and Base have both the original MetaMorpho factory and V1.1.
VAULT_V1_FACTORIES: Final[dict[ChainID, tuple[ChecksumEvmAddress, ...]]] = {
    ChainID.ARBITRUM_ONE: (
        string_to_evm_address('0x878988f5f561081deEa117717052164ea1Ef0c82'),
    ),
    ChainID.BASE: (
        string_to_evm_address('0xFf62A7c278C62eD665133147129245053Bbf5918'),
        string_to_evm_address('0xA9c3D3a366466Fa809d1Ae982Fb2c46E5fC41101'),
    ),
    ChainID.BINANCE_SC: (
        string_to_evm_address('0x92983687e672cA6d96530f9Dbe11a196cE905d72'),
    ),
    ChainID.ETHEREUM: (
        string_to_evm_address('0x1897A8997241C1cD4bD0698647e4EB7213535c24'),
        string_to_evm_address('0xA9c3D3a366466Fa809d1Ae982Fb2c46E5fC41101'),
    ),
    ChainID.HYPERLIQUID: (
        string_to_evm_address('0xec051b19d654C48c357dC974376DeB6272f24e53'),
    ),
    ChainID.MONAD: (
        string_to_evm_address('0x33f20973275B2F574488b18929cd7DCBf1AbF275'),
    ),
    ChainID.OPTIMISM: (
        string_to_evm_address('0x3Bb6A6A0Bc85b367EFE0A5bAc81c5E52C892839a'),
    ),
    ChainID.POLYGON_POS: (
        string_to_evm_address('0xa9c87daB340631C34BB738625C70499e29ddDC98'),
    ),
    # Historical Scroll deployment from @morpho-org/blue-sdk 5.20.0.
    ChainID.SCROLL: (
        string_to_evm_address('0x56b65742ade55015e6480959808229Ad6dbc9295'),
    ),
}
VAULT_V2_FACTORIES: Final[dict[ChainID, ChecksumEvmAddress]] = {
    ChainID.ARBITRUM_ONE: string_to_evm_address('0x6b46fa3cc9EBF8aB230aBAc664E37F2966Bf7971'),
    ChainID.BASE: string_to_evm_address('0x4501125508079A99ebBebCE205DeC9593C2b5857'),
    ChainID.BINANCE_SC: string_to_evm_address('0x29955201601630f686beAF47b0B03be7b86d160F'),
    ChainID.ETHEREUM: string_to_evm_address('0xA1D94F746dEfa1928926b84fB2596c06926C0405'),
    ChainID.HYPERLIQUID: string_to_evm_address('0xD7217E5687FF1071356C780b5fe4803D9D967da7'),
    ChainID.MONAD: string_to_evm_address('0x8B2F922162FBb60A6a072cC784A2E4168fB0bb0c'),
    ChainID.OPTIMISM: string_to_evm_address('0x6128b680b277Bf4Df80DFE9D8c55A498660870ef'),
    ChainID.POLYGON_POS: string_to_evm_address('0xC11a53eE9B1eCc7a068D8e40F8F17926584F97Cf'),
}
