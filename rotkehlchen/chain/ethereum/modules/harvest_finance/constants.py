from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address

CPT_HARVEST_FINANCE: Final = 'harvest finance'
HARVEST_GRAIN_CLAIM: Final = string_to_evm_address('0xeE24de972295c20177e82BDe34F64cA5C11958EB')
GRAIN_TOKEN_ID: Final = 'eip155:1/erc20:0x6589fe1271A0F29346796C6bAf0cdF619e25e58e'
FARM_TOKEN_ID: Final = 'eip155:1/erc20:0xa0246c9032bC3A600820415aE600c6388619A14D'
HARVEST_AUTO_STAKE: Final = string_to_evm_address('0x25550Cccbd68533Fa04bFD3e3AC4D09f9e00Fc50')
# The AutoStake pool emits Staked(address,uint256,uint256,uint256,uint256,uint256).
FARM_STAKED: Final = b'c\x81\xea\x17\xa52M)\xcc\x01SRdFr\xea\xd5\x18\\\x1ca\xa0\xd3\xa5!\xed\xa9~5\xce\xc9~'  # noqa: E501
HARVEST_MIGRATED: Final = b'\xd0\x83g\x88$\x03\x81`\xbe\xf3\x97SY\xab)\xf1\x9c?\x0e\x9b\xcf\x9d~\xadT\nI-Mg\x8bc'  # Migrated(address,uint256,uint256)  # noqa: E501
# Ethereum single-asset vaults and their reward pools in harvest-finance/harvest.
HARVEST_REWARD_POOLS: Final = {
    string_to_evm_address('0x3DA9D911301f8144bdF5c3c67886e5373DCdff8e'):  # fWETH
        'eip155:1/erc20:0xFE09e53A81Fe2808bc493ea64319109B5bAa573e',
    string_to_evm_address('0x4F7c28cCb0F1Dbd1388209C67eEc234273C878Bd'):  # fUSDC
        'eip155:1/erc20:0xf0358e8c3CD5Fa238a29301d0bEa3D63A17bEdBE',
    string_to_evm_address('0x6ac4a7AB91E6fD098E13B7d347c6d4d1494994a2'):  # fUSDT
        'eip155:1/erc20:0x053c80eA73Dc6941F518a68E2FC52Ac45BDE7c9C',
    string_to_evm_address('0xeC56a21CF0D7FeB93C25587C12bFfe094aa0eCdA'):  # fTUSD
        'eip155:1/erc20:0x7674622c63Bee7F46E86a4A5A18976693D54441b',
    string_to_evm_address('0x15d3A64B2d5ab9E152F16593Cdebc4bB165B5B4A'):  # fDAI
        'eip155:1/erc20:0xab7FA2B2985BCcfC13c6D86b1D5A17486ab1e04C',
    string_to_evm_address('0x917d6480Ec60cBddd6CbD0C8EA317Bcc709EA77B'):  # fWBTC
        'eip155:1/erc20:0x5d9d25c7C457dD82fc8668FFC6B9746b674d4EcB',
    string_to_evm_address('0x7b8Ff8884590f44e10Ea8105730fe637Ce0cb4F6'):  # frenBTC
        'eip155:1/erc20:0xC391d1b08c1403313B0c28D47202DFDA015633C4',
}
