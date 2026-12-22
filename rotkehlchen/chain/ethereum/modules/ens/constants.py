from typing import Final

from rotkehlchen.chain.decoding.types import CounterpartyDetails
from rotkehlchen.chain.evm.types import string_to_evm_address

CPT_ENS: Final = 'ens'
ENS_CPT_DETAILS: Final = CounterpartyDetails(identifier=CPT_ENS, label='ens', image='ens.svg')

ENS_REGISTRAR_CONTROLLER_1: Final = string_to_evm_address('0x283Af0B28c62C092C9727F1Ee09c02CA627EB7F5')  # noqa: E501
ENS_REGISTRAR_CONTROLLER_2: Final = string_to_evm_address('0x253553366Da8546fC250F225fe3d25d0C782303b')  # noqa: E501
ENS_BASE_REGISTRAR_IMPLEMENTATION: Final = string_to_evm_address('0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85')  # noqa: E501
ENS_REGISTRY_WITH_FALLBACK: Final = string_to_evm_address('0x00000000000C2E074eC69A0dFb2997BA6C7d2e1e')  # noqa: E501
ENS_PUBLIC_RESOLVER_2_ADDRESS: Final = string_to_evm_address('0x4976fb03C32e5B8cfe2b6cCB31c09Ba78EBaBa41')  # noqa: E501
ENS_PUBLIC_RESOLVER_3_ADDRESS: Final = string_to_evm_address('0x231b0Ee14048e9dCcD1d247744d114a4EB5E8E63')  # noqa: E501
ENS_REVERSE_RESOLVER: Final = string_to_evm_address('0xA2C122BE93b0074270ebeE7f6b7292C7deB45047')
ENS_GOVERNOR: Final = string_to_evm_address('0x323A76393544d5ecca80cd6ef2A560C6a395b7E3')

NAME_RENEWED: Final = b'=\xa2L\x02E\x82\x93\x1c\xfa\xf8&}\x8e\xd2M\x13\xa8*\x80h\xd5\xbd3}0\xecE\xce\xa4\xe5\x06\xae'  # noqa: E501
NAME_RENEWED_ABI: Final = '{"anonymous":false,"inputs":[{"indexed":false,"internalType":"string","name":"name","type":"string"},{"indexed":true,"internalType":"bytes32","name":"label","type":"bytes32"},{"indexed":false,"internalType":"uint256","name":"cost","type":"uint256"},{"indexed":false,"internalType":"uint256","name":"expires","type":"uint256"}],"name":"NameRenewed","type":"event"}'  # noqa: E501
NAME_REGISTERED_SINGLE_COST: Final = b'\xcaj\xbb\xe9\xd7\xf1\x14"\xcbl\xa7b\x9f\xbfo\xe9\xef\xb1\xc6!\xf7\x1c\xe8\xf0+\x9f*#\x00\x97@O'  # noqa: E501
NAME_REGISTERED_SINGLE_COST_ABI: Final = '{"anonymous":false,"inputs":[{"indexed":false,"internalType":"string","name":"name","type":"string"},{"indexed":true,"internalType":"bytes32","name":"label","type":"bytes32"},{"indexed":true,"internalType":"address","name":"owner","type":"address"},{"indexed":false,"internalType":"uint256","name":"cost","type":"uint256"},{"indexed":false,"internalType":"uint256","name":"expires","type":"uint256"}],"name":"NameRegistered","type":"event"}'  # noqa: E501
NAME_REGISTERED_BASE_COST_AND_PREMIUM: Final = b"i\xe3\x7f\x15\x1e\xb9\x8a\ta\x8d\xda\xa8\x0c\x8c\xfa\xf1\xceY\x96\x86|H\x9fE\xb5U\xb4\x12'\x1e\xbf'"  # noqa: E501
NAME_REGISTERED_BASE_COST_AND_PREMIUM_ABI: Final = '{"anonymous":false,"inputs":[{"indexed":false,"internalType":"string","name":"name","type":"string"},{"indexed":true,"internalType":"bytes32","name":"label","type":"bytes32"},{"indexed":true,"internalType":"address","name":"owner","type":"address"},{"indexed":false,"internalType":"uint256","name":"baseCost","type":"uint256"},{"indexed":false,"internalType":"uint256","name":"premium","type":"uint256"},{"indexed":false,"internalType":"uint256","name":"expires","type":"uint256"}],"name":"NameRegistered","type":"event"}'  # noqa: E501

# The NameWrapper holds wrapped names and gives their owners an ERC1155 token whose id is the
# namehash of the name. See https://docs.ens.domains/wrapper/overview
ENS_NAME_WRAPPER: Final = string_to_evm_address('0xD4416b13d2b3a9aBae7AcD5D6C2BbDBE25686401')
# NameWrapped(bytes32 indexed node, bytes name, address owner, uint32 fuses, uint64 expiry)
NAME_WRAPPED: Final = b'\x8c\xe7\x01>\x8a\xbe\xbcU\xc3\x89\nh\xf5\xa2|g\xc3\xf7\xef\xa6NXM\xe5\xfb"6<`o\xd3@'  # noqa: E501
# NameUnwrapped(bytes32 indexed node, address owner)
NAME_UNWRAPPED: Final = b'\xee+\xa1\x19\\e\xbc\xf2\x18\xa8=\x87C5\xc6\xbf\x9d\x90g\xb4\xc6r\xf3\xc3\xbf\x16\xcf@\xdeu\x86\xc4'  # noqa: E501
# FusesSet(bytes32 indexed node, uint32 fuses)
FUSES_SET: Final = b'9\x87?\x00\xc8\x0fO\x94\xb7\xbd\x15\x94\xae\xbc\xf6P\xf0\x03T[t\x82MW\xdd\xf4\x93\x9e?\xf3\xa3K'  # noqa: E501
# ExpiryExtended(bytes32 indexed node, uint64 expiry)
EXPIRY_EXTENDED: Final = b'\xf6u\x81Z\x08\x173\x8f\x93\xa7\xdaC?k\xd5\xf5T/\x10)\xb1\x1bEQ\x91\xac\x96\xc7\xf6\xa9\xb12'  # noqa: E501
# The fuses that can be burned on a wrapped name, from the NameWrapper contract
NAME_WRAPPER_FUSES: Final = (
    (1, 'CANNOT_UNWRAP'),
    (2, 'CANNOT_BURN_FUSES'),
    (4, 'CANNOT_TRANSFER'),
    (8, 'CANNOT_SET_RESOLVER'),
    (16, 'CANNOT_SET_TTL'),
    (32, 'CANNOT_CREATE_SUBDOMAIN'),
    (64, 'CANNOT_APPROVE'),
    (1 << 16, 'PARENT_CANNOT_CONTROL'),
    (1 << 17, 'IS_DOT_ETH'),
    (1 << 18, 'CAN_EXTEND_EXPIRY'),
)
# Names under a wrapped DNS name can expire at max uint64, which no date can show. An expiry from
# year 3000 on is shown as no expiry, since later dates fail on some platforms.
MAX_DATE_TIMESTAMP: Final = 32503680000

# ENS v2 (https://docs.ens.domains/learn/deployments)
ENS_V2_ETH_REGISTRY: Final = string_to_evm_address('0xf60aba43E1f7F3DAB1186Ff03B561401C9Df85E2')
ENS_V2_UNLOCKED_MIGRATION_CONTROLLER: Final = string_to_evm_address('0xaB821Ca676CF2e0790Fa273526a165CFa86aEB64')  # noqa: E501
ENS_V2_LOCKED_MIGRATION_CONTROLLER: Final = string_to_evm_address('0x3ceA18620883a69ED349B23328A3B6302598e51A')  # noqa: E501
ENS_V2_HCA_FACTORY: Final = string_to_evm_address('0x742bf21897a78e2C98cC5f5C5473A370a081e561')
# namehash of "eth". The v1 registry NewResolver log is keyed by the namehash of the 2LD, which
# is keccak256(ETH_NODE ++ labelhash)
ETH_NODE: Final = b'\x93\xcd\xebp\x8buE\xdcf\x8e\xb9(\x01v\x16\x9d\x1c3\xcf\xd8\xedo\x04i\n\x0b\xcc\x88\xa9?\xc4\xae'  # noqa: E501

# LabelRegistered(uint256 indexed tokenId, bytes32 indexed labelHash, string label, address owner, uint64 expiry, address indexed sender)  # noqa: E501
LABEL_REGISTERED: Final = b'/\xe0\x93\x91\x85r7>\x9f\x1f\x03h\xf4\x14\xdf\xfd\x00C\xa7J\xe8\xc9\xfd{\x0e9\x0b&\xa0\xd2\x0bn'  # noqa: E501
LABEL_REGISTERED_ABI: Final = '{"anonymous":false,"inputs":[{"indexed":true,"internalType":"uint256","name":"tokenId","type":"uint256"},{"indexed":true,"internalType":"bytes32","name":"labelHash","type":"bytes32"},{"indexed":false,"internalType":"string","name":"label","type":"string"},{"indexed":false,"internalType":"address","name":"owner","type":"address"},{"indexed":false,"internalType":"uint64","name":"expiry","type":"uint64"},{"indexed":true,"internalType":"address","name":"sender","type":"address"}],"name":"LabelRegistered","type":"event"}'  # noqa: E501
# HCADeployed(address indexed hca, address indexed owner, address indexed implementation, uint256 userSalt)  # noqa: E501
HCA_DEPLOYED: Final = b'/o(\xfd\x05\xc3 P\xef\x90uw\x0fbr\x93\n,\x8f\x00\x01\x00{\xcb\xacT\xbb\xf1\x08Jsk'  # noqa: E501
