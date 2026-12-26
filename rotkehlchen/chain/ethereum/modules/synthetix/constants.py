from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_SUSD

CPT_SYNTHETIX: Final = 'synthetix'
SYNTHETIX_PROXY: Final = string_to_evm_address('0xC011a73ee8576Fb46F5E1c5751cA3B9Fe0af2a6F')
SYNTH_EXCHANGE: Final = b'e\xb6\x97,\x94 M\x84\xcf\xfd:\x95aWC\xe3\x12p\xf0O\xdf%\x1f=\xcc\xc7\x05\xcf\xba\xd4Gv'  # noqa: E501

# Mainnet synth proxies in synthetix 2.102.1, publish/deployed/mainnet/deployment.json
SYNTH_IDENTIFIERS: Final = {
    b'sAAVE': 'eip155:1/erc20:0xd2dF355C19471c8bd7D8A3aa27Ff4e26A21b4076',
    b'sADA': 'eip155:1/erc20:0xe36E2D3c7c34281FA3bC737950a68571736880A1',
    b'sAUD': 'eip155:1/erc20:0xF48e200EAF9906362BB1442fca31e0835773b8B4',
    b'sBTC': 'eip155:1/erc20:0xfE18be6b3Bd88A2D2A7f928d00292E7a9963CfC6',
    b'sCHF': 'eip155:1/erc20:0x0F83287FF768D1c1e17a42F44d644D7F22e8ee1d',
    b'sDOT': 'eip155:1/erc20:0x1715AC0743102BF5Cd58EfBB6Cf2dC2685d967b6',
    b'sETH': 'eip155:1/erc20:0x5e74C9036fb86BD7eCdcb084a0673EFc32eA31cb',
    b'sETHBTC': 'eip155:1/erc20:0x104eDF1da359506548BFc7c25bA1E28C16a70235',
    b'sEUR': 'eip155:1/erc20:0xD71eCFF9342A5Ced620049e616c5035F1dB98620',
    b'sGBP': 'eip155:1/erc20:0x97fe22E7341a0Cd8Db6F6C021A24Dc8f4DAD855F',
    b'sJPY': 'eip155:1/erc20:0xF6b1C627e95BFc3c1b4c9B825a032Ff0fBf3e07d',
    b'sKRW': 'eip155:1/erc20:0x269895a3dF4D73b077Fc823dD6dA1B95f72Aaf9B',
    b'sLINK': 'eip155:1/erc20:0xbBC455cb4F1B9e4bFC4B73970d360c8f032EfEE6',
    b'sUSD': A_SUSD.identifier,
}
