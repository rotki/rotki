from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.fval import FVal
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from eth_typing import ABI

# this is only used to match swaps in balancer in the post-decoding step.
CPT_BALANCER_SWAP_V3: Final = 'balancer-swap-v3'
VAULT_ADDRESS: Final = string_to_evm_address('0xbA1333333333a1BA1108E8412f11850A5C319bA9')
LIQUIDITY_ADDED_TOPIC: Final = b'\xa2jR\xd8\xd57\x02\xbb\xa7\xf17\x90{\x8e\x1f\x99\xff\x87\xf6\xd4P\x14Bp\xca%\xe7$\x81\xcc\xa8q'  # noqa: E501
LIQUIDITY_REMOVED_TOPIC: Final = b'\xfb\xe5\xb0\xd7\x9f\xb9O\x1e\x81\xc0\xa9+\xf8j\xe9\xd3\xa1\x9e\x9d\x1b\xf6 ,\r>u\x12\x0fe\xd5\xd8\xa5'  # noqa: E501
BUFFER_WRAP_TOPIC: Final = b'7q\xd1<g\x01\x1e1\xe1 1\xc5K\xb5\x9b\x0b\xf5D\xa8\x0b\x81\xd2\x80\xa3q\x1e\x17*\xa8\xb7\xf4{'  # noqa: E501
BUFFER_UNWRAP_TOPIC: Final = b"\xee\xb7@\xc9\x0b\xf2\xb1\x8c\x952\xeb}G17vp6\xd8\x93\xdf\xf3\xe0\t\xf3'\x18\xf8!\xb2\xa4\xc0"  # noqa: E501
SWAP_TOPIC: Final = b"\x08t\xb2\xd5E\xcb'\x1c\xdb\xdaN\t0 \xc4R2\x8b$\xaf\x128.\xd6,M\x00\xf5\xc2g\t\xdb"  # noqa: E501
# tolerance for matching transfers to liquidity events, since pool exit
# fees may leave the received transfer a few wei short
LIQUIDITY_AMOUNT_TOLERANCE: Final = FVal('1e-15')
BALANCER_V3_POOL_ABI: ABI = [{
    'inputs': [],
    'name': 'getTokens',
    'outputs': [{
      'name': 'tokens',
      'type': 'address[]',
    }],
    'stateMutability': 'view',
    'type': 'function',
}]
BALANCER_V3_SUPPORTED_CHAINS: Final = (
    ChainID.ARBITRUM_ONE,
    ChainID.BASE,
    ChainID.ETHEREUM,
    ChainID.GNOSIS,
    ChainID.HYPERLIQUID,
    ChainID.MONAD,
    ChainID.OPTIMISM,
)

BALANCER_V3_POOL_REGISTERED_ABI: Final[ABI] = [{
    'anonymous': False,
    'inputs': [
        {'indexed': True, 'name': 'pool', 'type': 'address'},
        {'indexed': True, 'name': 'factory', 'type': 'address'},
        {
            'components': [
                {'name': 'token', 'type': 'address'},
                {'name': 'tokenType', 'type': 'uint8'},
                {'name': 'rateProvider', 'type': 'address'},
                {'name': 'paysYieldFees', 'type': 'bool'},
            ],
            'indexed': False,
            'name': 'tokenConfig',
            'type': 'tuple[]',
        },
        {'indexed': False, 'name': 'swapFeePercentage', 'type': 'uint256'},
        {'indexed': False, 'name': 'pauseWindowEndTime', 'type': 'uint32'},
        {
            'components': [
                {'name': 'pauseManager', 'type': 'address'},
                {'name': 'swapFeeManager', 'type': 'address'},
                {'name': 'poolCreator', 'type': 'address'},
            ],
            'indexed': False,
            'name': 'roleAccounts',
            'type': 'tuple',
        },
        {
            'components': [
                {'name': 'enableHookAdjustedAmounts', 'type': 'bool'},
                {'name': 'shouldCallBeforeInitialize', 'type': 'bool'},
                {'name': 'shouldCallAfterInitialize', 'type': 'bool'},
                {'name': 'shouldCallComputeDynamicSwapFee', 'type': 'bool'},
                {'name': 'shouldCallBeforeSwap', 'type': 'bool'},
                {'name': 'shouldCallAfterSwap', 'type': 'bool'},
                {'name': 'shouldCallBeforeAddLiquidity', 'type': 'bool'},
                {'name': 'shouldCallAfterAddLiquidity', 'type': 'bool'},
                {'name': 'shouldCallBeforeRemoveLiquidity', 'type': 'bool'},
                {'name': 'shouldCallAfterRemoveLiquidity', 'type': 'bool'},
                {'name': 'hooksContract', 'type': 'address'},
            ],
            'indexed': False,
            'name': 'hooksConfig',
            'type': 'tuple',
        },
        {
            'components': [
                {'name': 'disableUnbalancedLiquidity', 'type': 'bool'},
                {'name': 'enableAddLiquidityCustom', 'type': 'bool'},
                {'name': 'enableRemoveLiquidityCustom', 'type': 'bool'},
                {'name': 'enableDonation', 'type': 'bool'},
            ],
            'indexed': False,
            'name': 'liquidityManagement',
            'type': 'tuple',
        },
    ],
    'name': 'PoolRegistered',
    'type': 'event',
}]
