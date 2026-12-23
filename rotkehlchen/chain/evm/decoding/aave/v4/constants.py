from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from eth_typing import ABI

# Aave v4 spokes emit the lending events. The events do not carry the underlying asset, only
# the id of the reserve it belongs to, which has to be resolved with `getReserve(reserveId)`.
SUPPLY: Final = b'\xd9\x86\xdb"\x8c\xb1\xfe\x83\x92\xc5\xf4_\xf5\xf2\xc69\xb7\xdbl\xbd\x9c\xa7\xd1\xfep\xb2\xde\x90\xc2\xc8\xc9a'  # noqa: E501
WITHDRAW: Final = b'\xfex\x13\xe2\x86`S\xd5\xc3\x93\x85T\xe5\x17\xb5T\xfc\xe6fjea\xbe\xd9\xea\xa7A\x9b)\xfa\x9bh'  # noqa: E501
BORROW: Final = b'\xef\x18\x17G\x96\xa5\xd2\xf9\x1dQ\xdc^\x90zMxg\xbb\xd6\xe8\x00\xf6"Qh\xe0E=X\x1d\r\xcd'  # noqa: E501
REPAY: Final = b'\xd7e\xa0&>\x8a6\r\xa8\xddO\xdb\x8c\r\xc5U:\xde\xc1*\x96\xf2\x9aF,\xdbE\xe5\xbe\xa4\x07\xdd'  # noqa: E501
LIQUIDATION_CALL: Final = b'*\x1f\x12\xd9\x96\xf50\xf8\x9d\x808\xaa)?\x9f\xde\x81\xca\xc4Km\xfdb%\xe35\x8d\t\xb7\x8aJ7'  # noqa: E501
SET_USING_AS_COLLATERAL: Final = b"Gc\xdfC\x0b\xc5'H\x07\xf8\xabL\xe0sNx\x98Q68A\x8dn\xec\x0cR\x85\xef\x85\xf7\xf5\x1f"  # noqa: E501
SPOKE_EVENTS: Final = (SUPPLY, WITHDRAW, BORROW, REPAY, LIQUIDATION_CALL, SET_USING_AS_COLLATERAL)
# The reserve id the decoded event refers to, stored in the event's extra data so that the
# balances query knows which reserve to ask the spoke about.
RESERVE_ID_KEY: Final = 'reserve_id'

AAVE_V4_SPOKE_ABI: Final[ABI] = [
    {
        'inputs': [{'name': 'reserveId', 'type': 'uint256'}],
        'name': 'getReserve',
        'outputs': [{
            'components': [
                {'name': 'underlying', 'type': 'address'},
                {'name': 'hub', 'type': 'address'},
                {'name': 'assetId', 'type': 'uint16'},
                {'name': 'decimals', 'type': 'uint8'},
                {'name': 'collateralRisk', 'type': 'uint24'},
                {'name': 'flags', 'type': 'uint8'},
                {'name': 'dynamicConfigKey', 'type': 'uint32'},
            ],
            'name': '',
            'type': 'tuple',
        }],
        'stateMutability': 'view',
        'type': 'function',
    },
    {
        'inputs': [],
        'name': 'getReserveCount',
        'outputs': [{'name': '', 'type': 'uint256'}],
        'stateMutability': 'view',
        'type': 'function',
    },
    {
        'inputs': [{'name': 'reserveId', 'type': 'uint256'}, {'name': 'user', 'type': 'address'}],
        'name': 'getUserSuppliedAssets',
        'outputs': [{'name': '', 'type': 'uint256'}],
        'stateMutability': 'view',
        'type': 'function',
    },
    {
        'inputs': [{'name': 'reserveId', 'type': 'uint256'}, {'name': 'user', 'type': 'address'}],
        'name': 'getUserTotalDebt',
        'outputs': [{'name': '', 'type': 'uint256'}],
        'stateMutability': 'view',
        'type': 'function',
    },
]
