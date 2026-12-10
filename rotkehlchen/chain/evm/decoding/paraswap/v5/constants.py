from typing import Final

SWAP_SIGNATURE: Final = b'\xe0\x03a\xd2\x07\xb2R\xa4d2>\xb2=E\xd4%\x83\xe3\x91\xf2\x03\x1a\xcd\xd2\xe9\xfa6\xef\xdd\xd4<\xb0'  # noqa: E501
# Swapped(bytes16 uuid, address initiator, address indexed beneficiary,
#         address indexed srcToken, address indexed destToken,
#         uint256 srcAmount, uint256 receivedAmount, uint256 expectedAmount)
# emitted by the first Augustus V5 routers (2021), before SwappedV3 added partner and feePercent
SWAP_V1_SIGNATURE: Final = b'h\n\xd1/\xcf\xab\xaf\xe9\xb1\xf0\x82\x14\xca\xef\x96\x8e\xb6Q\xcf\x01\x0b\xeeJ($\xad\xfa\xec\x96Y\x03\xe8'  # noqa: E501
# Bought(bytes16 uuid, address initiator, address indexed beneficiary,
#        address indexed srcToken, address indexed destToken,
#        uint256 srcAmount, uint256 receivedAmount)
# the matching buy event of the same routers, before BoughtV3
BUY_V1_SIGNATURE: Final = b'\xb0\xc1A\x00<\xf5\x12\x97+\xad\xcf\x99\x1e\tt9\xf8\xf5\xc4A9P\x02U\xb0b\x8e\xd72\xe6\xfe\xb9'  # noqa: E501
BUY_SIGNATURE: Final = b'L\xc7\xe9^H\xafbi\x03\x13\xa0s>\x930\x8a\xc9\xa73&\xbc<)\xf1x\x8b\x11\x91\xc3v\xd5\xb6'  # noqa: E501

SWAP_ON_UNISWAP_V2_FORK: Final = b'\x0b\x86\xa4\xc1'
SWAP_ON_UNISWAP_V2_FACTORY: Final = b'\xf5f\x104'
SWAP_ON_UNISWAP_V2_FORK_WITH_PERMIT: Final = b'n\x91S\x8b'
BUY_ON_UNISWAP_V2_FORK: Final = b'\xb2\xf1\xe6\xdb'
