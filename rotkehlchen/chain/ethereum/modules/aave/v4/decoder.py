from typing import TYPE_CHECKING

from rotkehlchen.chain.evm.decoding.aave.v4.decoder import AaveV4CommonDecoder
from rotkehlchen.chain.evm.types import string_to_evm_address

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
    from rotkehlchen.user_messages import MessagesAggregator

SPOKE_ADDRESSES = (
    string_to_evm_address('0x94e7A5dCbE816e498b89aB752661904E2F56c485'),  # main
    string_to_evm_address('0x973a023A77420ba610f06b3858aD991Df6d85A08'),  # bluechip
    string_to_evm_address('0x58131E79531caB1d52301228d1f7b842F26B9649'),  # ethena correlated
    string_to_evm_address('0xba1B3D55D249692b669A164024A838309B7508AF'),  # ethena ecosystem
    string_to_evm_address('0xD8B93635b8C6d0fF98CbE90b5988E3F2d1Cd9da1'),  # forex
    string_to_evm_address('0x65407b940966954b23dfA3caA5C0702bB42984DC'),  # gold
    string_to_evm_address('0x7EC68b5695e803e98a21a9A05d744F28b0a7753D'),  # lombard
    string_to_evm_address('0xAD75cE6354f87F3135cE10621d385d8D1e2562C2'),  # paxg gold
    string_to_evm_address('0x956d8e0A89cfa3744428C4641b5a53B56167a7f9'),  # usdg pendle
    string_to_evm_address('0xbF10BDfE177dE0336aFD7fcCF80A904E15386219'),  # ethena espoke
    string_to_evm_address('0x3131FE68C4722e726fe6B2819ED68e514395B9a4'),  # kelp espoke
    string_to_evm_address('0xe1900480ac69f0B296841Cd01cC37546d92F35Cd'),  # lido espoke
    string_to_evm_address('0x115aF1C2db26cD8ECa3f29055E4E424AF4edF616'),  # paxg paxos espoke
    string_to_evm_address('0x774b9655413c34809c1f1b16b654465A89EBE989'),  # usdg maple espoke
)
HUB_ADDRESSES = (
    string_to_evm_address('0xCca852Bc40e560adC3b1Cc58CA5b55638ce826c9'),  # core
    string_to_evm_address('0x06002e9c4412CB7814a791eA3666D905871E536A'),  # plus
    string_to_evm_address('0x943827DCA022D0F354a8a8c332dA1e5Eb9f9F931'),  # prime
    string_to_evm_address('0x62d63197660c080236193CA60b70E49A08E90368'),  # global dollar
)
NATIVE_GATEWAYS = (
    string_to_evm_address('0xe68ab4F90Fe026B9873F5F276eD2d7efBbbE42Be'),
)
POSITION_MANAGERS = (
    string_to_evm_address('0x17A54b8d6D9C68e7fa1C7112AC998EA1BA51d11e'),  # giver
    string_to_evm_address('0x6c044c0D3801499bCAbfAd458B70880bc518e9F7'),  # taker
    string_to_evm_address('0x51305839CE822a7b4b12AA7D86eA7005052d575c'),  # config
    string_to_evm_address('0xfbC184337Dc6595D8bf62968Bda46e7De7AF9c3d'),  # signature gateway
)


class Aavev4Decoder(AaveV4CommonDecoder):

    def __init__(
            self,
            evm_inquirer: EthereumInquirer,
            base_tools: BaseEvmDecoderTools,
            msg_aggregator: MessagesAggregator,
    ) -> None:
        super().__init__(
            evm_inquirer=evm_inquirer,
            base_tools=base_tools,
            msg_aggregator=msg_aggregator,
            spoke_addresses=SPOKE_ADDRESSES,
            hub_addresses=HUB_ADDRESSES,
            native_gateways=NATIVE_GATEWAYS,
            position_managers=POSITION_MANAGERS,
        )
