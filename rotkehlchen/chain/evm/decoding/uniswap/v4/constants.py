from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.ethereum.modules.uniswap.positions import UNISWAP_V4_POSITION_MANAGER
from rotkehlchen.chain.evm.decoding.uniswap.constants import CPT_UNISWAP_V4
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from eth_typing.abi import ABI

V4_SWAP_TOPIC: Final = b'@\xe9\xce\xcb\x9f_\x1f\x1c[\x9c\x97\xde\xc2\x91{~\xe9.W\xbaUcp\x8d\xac\xa9M\xd8J\xd7\x11/'  # noqa: E501
V4_HOOK_SWAP_TOPIC: Final = b'aP\xbbS\xcdv\xc5p-`t#\x9f\xc7\xb6\xc2\xa5I]3\x9e\xb1"\xfd\xc0bR\xf3\xef\xdb\xbc\x1b'  # 0x6150bb53cd76c5702d6074239fc7b6c2a5495d339eb122fdc06252f3efdbbc1b  # noqa: E501
MODIFY_LIQUIDITY: Final = b"\xf2\x08\xf4\x91'\x82\xfd%\xc7\xf1\x14\xca7#\xa2\xd5\xddo;\xcc:\xc8\xdbZ\xf6;\xaa\x85\xf7\x11\xd5\xec"  # noqa: E501

POSITION_MANAGER_ABI: Final[ABI] = [{'inputs': [{'name': 'poolId', 'type': 'bytes25'}], 'name': 'poolKeys', 'outputs': [{'name': 'currency0', 'type': 'address'}, {'name': 'currency1', 'type': 'address'}, {'name': 'fee', 'type': 'uint24'}, {'name': 'tickSpacing', 'type': 'int24'}, {'name': 'hooks', 'type': 'address'}], 'stateMutability': 'view', 'type': 'function'}, {'inputs': [{'name': 'tokenId', 'type': 'uint256'}], 'name': 'getPoolAndPositionInfo', 'outputs': [{'components': [{'name': 'currency0', 'type': 'address'}, {'name': 'currency1', 'type': 'address'}, {'name': 'fee', 'type': 'uint24'}, {'name': 'tickSpacing', 'type': 'int24'}, {'name': 'hooks', 'type': 'address'}], 'name': 'poolKey', 'type': 'tuple'}, {'name': 'info', 'type': 'uint256'}], 'stateMutability': 'view', 'type': 'function'}, {'inputs': [{'name': 'tokenId', 'type': 'uint256'}], 'name': 'getPositionLiquidity', 'outputs': [{'name': 'liquidity', 'type': 'uint128'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501
STATE_VIEW_ABI: Final[ABI] = [{'inputs': [{'name': 'poolId', 'type': 'bytes32'}], 'name': 'getSlot0', 'outputs': [{'name': 'sqrtPriceX96', 'type': 'uint160'}, {'name': 'tick', 'type': 'int24'}, {'name': 'protocolFee', 'type': 'uint24'}, {'name': 'lpFee', 'type': 'uint24'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501

# Counterparty used exclusively for triggering a separate post decoding rule
# for LP deposit/withdrawals versus for swaps.
CPT_UNISWAP_V4_LP: Final = f'{CPT_UNISWAP_V4}-LP'

UNISWAP_V4_POSITION_MANAGERS: Final = {
    ChainID.ETHEREUM: UNISWAP_V4_POSITION_MANAGER,
    ChainID.OPTIMISM: string_to_evm_address('0x3C3Ea4B57a46241e54610e5f022E5c45859A1017'),
    ChainID.BASE: string_to_evm_address('0x7C5f5A4bBd8fD63184577525326123B519429bDc'),
    ChainID.ARBITRUM_ONE: string_to_evm_address('0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869'),
    ChainID.POLYGON_POS: string_to_evm_address('0x1Ec2eBf4F37E7363FDfe3551602425af0B3ceef9'),
    ChainID.BINANCE_SC: string_to_evm_address('0x7A4a5c919aE2541AeD11041A1AEeE68f1287f95b'),
}

UNISWAP_V4_STATE_VIEW_CONTRACTS: Final = {
    ChainID.ETHEREUM: string_to_evm_address('0x7fFE42C4a5DEeA5b0feC41C94C136Cf115597227'),
    ChainID.OPTIMISM: string_to_evm_address('0xc18a3169788F4F75A170290584ECA6395C75Ecdb'),
    ChainID.BASE: string_to_evm_address('0xA3c0c9b65baD0b08107Aa264b0f3dB444b867A71'),
    ChainID.ARBITRUM_ONE: string_to_evm_address('0x76Fd297e2D437cd7f76d50F01AfE6160f86e9990'),
    ChainID.POLYGON_POS: string_to_evm_address('0x5eA1bD7974c8A611cBAB0bDCAFcB1D9CC9b3BA5a'),
    ChainID.BINANCE_SC: string_to_evm_address('0xd13Dd3D6E93f276FAfc9Db9E6BB47C1180aeE0c4'),
}  # See https://docs.uniswap.org/contracts/v4/deployments
