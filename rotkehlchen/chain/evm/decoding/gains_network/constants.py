from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.types import ChainID

CPT_GAINS_NETWORK: Final = 'gains-network'

# gToken vaults and their assets from the Gains trading-variables/collaterals endpoints.
GAINS_VAULTS: Final = {
    ChainID.ARBITRUM_ONE: {
        string_to_evm_address('0xd85E038593d7A098614721EaE955EC2022B9B91B'):  # DAI
            'eip155:42161/erc20:0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1',
        string_to_evm_address('0x5977A9682D7AF81D347CFc338c61692163a2784C'):  # WETH
            'eip155:42161/erc20:0x82aF49447D8a07e3bd95BD0d56f35241523fBab1',
        string_to_evm_address('0xd3443ee1e91aF28e5FB858Fbd0D72A63bA8046E0'):  # USDC
            'eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831',
        string_to_evm_address('0x4BeeF1113F968326905224D2Ca272f3032A9a9F4'):  # GNS
            'eip155:42161/erc20:0x18c11FD286C5EC11c3b683Caa813B77f5163A122',
    },
    ChainID.POLYGON_POS: {
        string_to_evm_address('0x91993f2101cc758D0dEB7279d41e880F7dEFe827'):  # DAI
            'eip155:137/erc20:0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063',
        string_to_evm_address('0x1544E1fF1a6f6Bdbfb901622C12bb352a43464Fb'):  # WETH
            'eip155:137/erc20:0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619',
        string_to_evm_address('0x29019Fe2e72E8d4D2118E8D0318BeF389ffe2C81'):  # USDC
            'eip155:137/erc20:0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359',
    },
    ChainID.BASE: {
        string_to_evm_address('0xad20523A7dC37bAbc1CC74897E4977232b3D02e5'):  # USDC
            'eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913',
        string_to_evm_address('0xB7Cb7cB7C3cD96e251c9bF8800B9631134BbAdc6'):  # BtcUSD
            'eip155:8453/erc20:0xe4b20925D9E9a62F1E492e15a81dC0de62804dd4',
    },
}
