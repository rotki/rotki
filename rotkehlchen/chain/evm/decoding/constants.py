from typing import TYPE_CHECKING, Final

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.chain.optimism.constants import CPT_OPTIMISM
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.types import ChainID

if TYPE_CHECKING:
    from eth_typing import ABI

CPT_GITCOIN: Final = 'gitcoin'
CPT_BASE: Final = 'base'
CPT_ACCOUNT_DELEGATION: Final = 'account delegation'

# Common addresses across EVM chains
RABBY_WALLET_FEE_ADDRESS: Final = string_to_evm_address('0x39041F1B366fE33F9A5a79dE5120F2Aee2577ebc')  # noqa: E501

OUTGOING_EVENT_TYPES: Final = {
    HistoryEventType.SPEND,
    HistoryEventType.TRANSFER,
    HistoryEventType.DEPOSIT,
}

# keccak of Transfer(address,address,uint256)
ERC20_OR_ERC721_TRANSFER: Final = b'\xdd\xf2R\xad\x1b\xe2\xc8\x9bi\xc2\xb0h\xfc7\x8d\xaa\x95+\xa7\xf1c\xc4\xa1\x16(\xf5ZM\xf5#\xb3\xef'  # noqa: E501
# keccak of TransferSingle(address,address,address,uint256,uint256)
ERC1155_TRANSFER_SINGLE: Final = b'\xc3\xd5\x81h\xc5\xaes\x97s\x1d\x06=[\xbf=exTBsC\xf4\xc0\x83$\x0fz\xac\xaa-\x0fb'  # noqa: E501
# keccak of TransferBatch(address,address,address,uint256[],uint256[])
ERC1155_TRANSFER_BATCH: Final = b'J9\xdc\x06\xd4\xc0\xdb\xc6Kp\xaf\x90\xfdi\x8a#:Q\x8a\xa5\xd0~Y]\x98;\x8c\x05&\xc8\xf7\xfb'  # noqa: E501
# Contracts whose ERC1155 tokens are positions in a market. Their amounts are in the decimals of
# the collateral and each outcome is a new token, so they need their own decoder.
ERC1155_POSITION_CONTRACTS: Final = {
    ChainID.ETHEREUM: frozenset((
        string_to_evm_address('0xC59b0e4De5F1248C1140964E0fF287B192407E0C'),  # conditional tokens
    )),
    ChainID.GNOSIS: frozenset((
        string_to_evm_address('0xCeAfDD6bc0bEF976fdCd1112955828E00543c0Ce'),  # conditional tokens
    )),
    ChainID.POLYGON_POS: frozenset((
        string_to_evm_address('0x4D97DCd97eC945f40cF65F87097ACe5EA0476045'),  # conditional tokens, used by Polymarket  # noqa: E501
        string_to_evm_address('0x006F54F7f9A22e0000CC2AB60031000000ae9fEF'),  # Polymarket
    )),
}
# ERC1155 contracts have no standard way to tell their decimals. All others have whole amounts.
ERC1155_DECIMALS: Final = {
    (ChainID.GNOSIS, string_to_evm_address('0xc12C1E50ABB450d6205Ea2C3Fa861b3B834d13e8')): 18,  # Circles  # noqa: E501
}
# keccak of approve(address,uint256)
ERC20_OR_ERC721_APPROVE: Final = b'\x8c[\xe1\xe5\xeb\xec}[\xd1OqB}\x1e\x84\xf3\xdd\x03\x14\xc0\xf7\xb2)\x1e[ \n\xc8\xc7\xc3\xb9%'  # noqa: E501
# keccak of DelegateChanged(address,address,address)
DELEGATE_CHANGED: Final = b'14\xe8\xa2\xe6\xd9~\x92\x9a~T\x01\x1e\xa5H]}\x19m\xd5\xf0\xbaMN\xf9X\x03\xe8\xe3\xfc%\x7f'  # noqa: E501
# keccak of Staked(address,uint256)
STAKED: Final = b'\x9eq\xbc\x8e\xea\x02\xa69i\xf5\t\x81\x8f-\xaf\xb9%E2\x90C\x19\xf9\xdb\xday\xb6{\xd3J_='  # noqa: E501
FUNDS_CLAIMED: Final = b'\xa4\xebP\x10;\x05\x91\xfe\xb0\xbc\x91?G\x9d\x92\xaf^\xb7\xea3\xe8\xc3\x97\xb4\x9b\xabR\xcej\xf2l\xb5'  # noqa: E501
WITHDRAWN: Final = b'p\x84\xf5Gf\x18\xd8\xe6\x0b\x11\xef\r}?\x06\x91FU\xad\xb8y>(\xff\x7f\x01\x8dLv\xd5\x05\xd5'  # noqa: E501
REWARD_CLAIMED: Final = b'\xf7\xa4\x00w\xffz\x04\xc7\xe6\x1fo&\xfb\x13wBY\xdd\xf1\xb6\xbc\xe9\xec\xf2j\x82v\xcd\xd3\x99&\x83'  # noqa: E501
ERC4626_ABI: ABI = [{'inputs': [{'name': '', 'type': 'address'}], 'name': 'balanceOf', 'outputs': [{'name': '', 'type': 'uint256'}], 'stateMutability': 'view', 'type': 'function'}, {'inputs': [], 'name': 'asset', 'outputs': [{'name': '', 'type': 'address'}], 'stateMutability': 'view', 'type': 'function'}, {'inputs': [], 'name': 'pps', 'outputs': [{'name': 'pricePerShare', 'type': 'uint256'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501


# Counterparty details shared between chains
OPTIMISM_CPT_DETAILS: Final = CounterpartyDetails(
    identifier=CPT_OPTIMISM,
    label='Optimism',
    image='optimism.svg',
)
BASE_CPT_DETAILS: Final = CounterpartyDetails(
    identifier=CPT_BASE,
    label='Base',
    image='base.svg',
)
GITCOIN_CPT_DETAILS: Final = CounterpartyDetails(
    identifier=CPT_GITCOIN,
    label='Gitcoin',
    image='gitcoin.svg',
)
