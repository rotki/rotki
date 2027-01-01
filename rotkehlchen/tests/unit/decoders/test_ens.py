from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from eth_abi import encode as abi_encode
from eth_utils import keccak

from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.airdrops import AIRDROP_IDENTIFIER_KEY
from rotkehlchen.chain.ethereum.modules.airdrops.decoder import ENS_ADDRESS
from rotkehlchen.chain.ethereum.modules.ens.constants import (
    CPT_ENS,
    ENS_BASE_REGISTRAR_IMPLEMENTATION,
    ENS_NAME_WRAPPER,
    ENS_PUBLIC_RESOLVER_3_ADDRESS,
    ENS_REGISTRY_WITH_FALLBACK,
    ENS_V2_HCA_FACTORY,
    ENS_V2_UNLOCKED_MIGRATION_CONTROLLER,
    EXPIRY_EXTENDED,
    FUSES_SET,
    NAME_REGISTERED_BASE_COST_AND_PREMIUM,
    NAME_RENEWED,
    NAME_UNWRAPPED,
    NAME_WRAPPED,
)
from rotkehlchen.chain.ethereum.modules.ens.decoder import (
    ENS_GOVERNOR,
    ENS_PUBLIC_RESOLVER_2_ADDRESS,
    ENS_REGISTRAR_CONTROLLER_1,
    ENS_REGISTRAR_CONTROLLER_2,
    EnsDecoder,
    _decode_dns_name,
    _eth_name_node,
    _save_hash_mappings_get_fullname,
    _wrapped_name_identifier,
)
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
from rotkehlchen.chain.evm.decoding.constants import (
    ERC20_OR_ERC721_TRANSFER,
    ERC1155_TRANSFER_BATCH,
)
from rotkehlchen.chain.evm.decoding.ens.constants import NEW_OWNER
from rotkehlchen.chain.evm.decoding.ens.content_hash import decode_content_hash
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ENS, A_ETH
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_unique_cache_value
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ETHEREUM,
)
from rotkehlchen.tests.utils.ethereum import add_evm_nft, get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import (
    CacheType,
    ChainID,
    EvmTransaction,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.types import ChecksumEvmAddress

ADDY = '0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_mint_ens_name(ethereum_inquirer, add_subgraph_api_key):  # pylint: disable=unused-argument
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x74e72600c6cd5a1f0170a3ca38ecbf7d59edeb8ceb48adab2ed9b85d12cc2b99')),  # noqa: E501
    )
    expires_timestamp = 2142055301
    token_id = '88045077199635585930173998576189366882372899073811035545363728149974713265418'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1637144069000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.023654025517055036'),
            location_label=ADDY,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=41,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=ADDY,
            notes=f'Transfer eth node ownership of subnode hania.eth to {ENS_REGISTRAR_CONTROLLER_1}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=43,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=ADDY,
            notes='Set ENS address for hania.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=45,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=ADDY,
            notes=f'Address for hania.eth changed to {ADDY}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=46,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=ADDY,
            notes=f'Transfer eth node ownership of subnode hania.eth to {ADDY}',
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=47,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal(register_fee_str := '0.019345192039577752'),
            location_label=ADDY,
            notes=f'Register ENS name hania.eth for {register_fee_str} ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
            extra_data={'name': 'hania.eth', 'expires': expires_timestamp},
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=48,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset(f'eip155:1/erc721:0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85/{token_id}'),
            amount=ONE,
            location_label=ADDY,
            notes=f'Receive ENS name hania.eth from {ENS_REGISTRAR_CONTROLLER_1} to {ADDY}',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
        ),
    ]
    ens_nft = get_evm_token(
        evm_address=string_to_evm_address('0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id=token_id,
    )
    assert ens_nft.symbol == 'ENS'
    assert ens_nft.name == 'Ethereum Name Service'


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x4bBa290826C253BD854121346c370a9886d1bC26']])
def test_text_changed_old_name(database, ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument  # noqa: E501
    """
    Test that text changed for an address that is no longer
    pointed to by an ENS name does not break
    """
    tx_hash = deserialize_evm_tx_hash('0xaa59cb2029651d2ed2c0d1ee34b9b88f0b90278fc6da5b51446d4abf24d7f598')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1664548859000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00655101156241161'),
        location_label=user_address,
        counterparty=CPT_GAS,
    )]
    for seqindex, attribute in [
            (290, 'url'), (291, 'avatar'), (292, 'description'), (293, 'com.discord'),
            (294, 'com.github'), (295, 'com.reddit'), (296, 'com.twitter'), (297, 'org.telegram'),
    ]:
        expected_events.append(EvmEvent(
            tx_ref=tx_hash,
            sequence_index=seqindex,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Set ENS {attribute} attribute for nebolax.eth',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ))
    assert events == expected_events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x4bBa290826C253BD854121346c370a9886d1bC26']])
def test_set_resolver(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    tx_hash = deserialize_evm_tx_hash('0xae2cd848ce02c425bc50a8f46f8430eec32234475efb6fcff28315d2791329f6')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address, timestamp, gas_str, ens_old_reverse_registrar = ethereum_accounts[0], TimestampMS(1660047719000), '0.001069480808983134', '0x084b1c3C81545d370f3634392De611CaaBFf8148'  # noqa: E501

    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_str),
        location_label=user_address,
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=270,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ZERO,
        location_label=user_address,
        notes=f'Transfer addr.reverse node ownership of subnode with label hash 0xa5809490c7b97cf8ebf6dd2d9667569d617a4fdcccaf3dd7b4e74fbcdeda8fb0 to {ens_old_reverse_registrar}',  # noqa: E501
        counterparty=CPT_ENS,
        address=ENS_REGISTRY_WITH_FALLBACK,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=271,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=ZERO,
        location_label=user_address,
        notes='Set ENS address for nebolax.eth',
        counterparty=CPT_ENS,
        address=ens_old_reverse_registrar,
    )]
    assert events == expected_events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xbc2E9Df6281a8e853121dc52dBc8BCc8bBE3ed0e']])
def test_set_attribute_v2(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that setting ens text attribute using public resolver deployed in March 2023 works"""
    tx_hash = deserialize_evm_tx_hash('0x6b354e4da21cfb06a8eb4cb5b7efd20558ae3be6a7a7c563f318e041fb3bfdd9')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1681296527000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0013186458834505'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=192,
            timestamp=TimestampMS(1681296527000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS url to https://mercury.foundation attribute for alextatarsky.eth',
            counterparty=CPT_ENS,
            address=string_to_evm_address('0x231b0Ee14048e9dCcD1d247744d114a4EB5E8E63'),
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xA3B9E4b2C18eFB1C767542e8eb9419B840881467']])
def test_register_v2(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that registering an ens name using eth registar deployed in March 2023 works"""
    user_address = ethereum_accounts[0]
    ens_token = add_evm_nft(  # the name is also an ERC1155 token since it is wrapped
        database=ethereum_inquirer.database,
        identifier=f'eip155:1/erc1155:0xD4416b13d2b3a9aBae7AcD5D6C2BbDBE25686401/{int('0x90c415bc9855c09ff21fab6f42d3d2d67a45f5dc8dfd1d6c7e991ee9243db6e3', 16)}',  # noqa: E501
        name='NameWrapper',
        holder=ethereum_accounts[0],
    )
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x5150f6e1c76b74fa914e06df9e56577cdeec0faea11f9949ff529daeb16b1c76')),  # noqa: E501
    )
    expires_timestamp = Timestamp(1712756435)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1681220435000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00670203024617044'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=289,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for ens2qr.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=291,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Address for ens2qr.eth changed to {user_address}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_3_ADDRESS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=292,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.002609751671170445'),
            location_label=user_address,
            notes=f'Register ENS name ens2qr.eth for 0.002609751671170445 ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
            extra_data={'name': 'ens2qr.eth', 'expires': expires_timestamp},
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=293,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=ens_token,
            amount=ONE,
            location_label=user_address,
            notes='Receive wrapped ENS name ens2qr.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
def test_register_v2_with_refund(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        add_subgraph_api_key: None,
) -> None:
    """Test that a registration with a refund on the new eth registar is decoded correctly."""
    ens_token = add_evm_nft(  # the name is also an ERC1155 token since it is wrapped
        database=ethereum_inquirer.database,
        identifier=f'eip155:1/erc1155:0xD4416b13d2b3a9aBae7AcD5D6C2BbDBE25686401/{int('0xcab0f008096b10c5b1ee8668d481a092962658e81469dcfb5bc65cd167900a84', 16)}',  # noqa: E501
        name='NameWrapper',
        holder=ethereum_accounts[0],
    )
    tx_hash = deserialize_evm_tx_hash('0x0aa66c2ca8d917c7b18a0ba022abcacdca6e50d10a941e6f57c58e329f448ee6')  # noqa: E501
    events, decoder = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)  # noqa: E501
    user_address, timestamp, expires_timestamp = ethereum_accounts[0], TimestampMS(1723826543000), Timestamp(1786898543)  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001694738163794328'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=293,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for javxq.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=294,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS avatar to https://euc.li/javxq.eth attribute for javxq.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=296,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Address for javxq.eth changed to {user_address}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_3_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=298,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Transfer addr.reverse node ownership of subnode with label hash 0x1e5d04a39c97ae670c4612c7f1265a2839673d4f867820dab534e27d47d29e13 to {user_address}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=299,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for an ENS name',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=300,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.003850422928533558'),
            location_label=user_address,
            notes=f'Register ENS name javxq.eth for 0.003850422928533558 ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # type: ignore[attr-defined]  # decoder will have date mixin  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
            extra_data={'name': 'javxq.eth', 'expires': expires_timestamp},
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=301,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=ens_token,
            amount=ONE,
            location_label=user_address,
            notes='Receive wrapped ENS name javxq.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xe951C14FDEea2B4E776065b36acD7d3a33e85C88']])
def test_register_v2_spend_before_refund(ethereum_inquirer, ethereum_accounts):
    """Test for the flow, where a smart account pays the ENS controller through EntryPoint,
    then receives a refund from the controller in a later internal tx"""
    ens_token = add_evm_nft(  # the name is also an ERC1155 token since it is wrapped
        database=ethereum_inquirer.database,
        identifier=f'eip155:1/erc1155:0xD4416b13d2b3a9aBae7AcD5D6C2BbDBE25686401/{int('0x080c3a9748f1df968ec8399d8f9cd1dbce8d4e94de3a35d1d06ea5b4fdf38eea', 16)}',  # noqa: E501
        name='NameWrapper',
        holder=ethereum_accounts[0],
    )
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xe1a1c33b86b46b37f7581c19500dd55cf6f8d9488d0ecb1cc12ce622ca1d745b')),  # noqa: E501
    )
    timestamp = TimestampMS(1767674711000)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00010353540632584'),
            location_label=(user_address := ethereum_accounts[0]),
            notes='Spend 0.00010353540632584 ETH as ERC-4337 fee via 0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789',  # noqa: E501
            address=string_to_evm_address('0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=291,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Address for kennetoshi.eth changed to {user_address}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_3_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=293,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Transfer node with nodehash 91d1777781884d03a6757a803996e38de2a42967fb37eeaca72729271025a9e2 ownership of subnode with label hash 0x4889f7c88864a9bc7fc14651453f0394872589327557e5ea52a1a8053e6f63f3 to {user_address}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=294,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal('0.001548174343066733'),
            location_label=user_address,
            notes=f'Register ENS name kennetoshi.eth for 0.001548174343066733 ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp := Timestamp(1799210711))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
            extra_data={'name': 'kennetoshi.eth', 'expires': expires_timestamp},
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=295,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=ens_token,
            amount=ONE,
            location_label=user_address,
            notes='Receive wrapped ENS name kennetoshi.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xA01f6D0985389a8E106D3158A9441aC21EAC8D8c']])
def test_renewal_with_refund_old_controller(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument  # noqa: E501
    """
    Check that if there was a refund during a renewal, the refund is subtracted from the
    spent amount. Check a refund using the old ENS registrar controller. That contract
    logs the net cost (after refund) of a renewal.
    """
    user_address = ethereum_accounts[0]
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd4fd01f50c3c86e7e119311d6830d975cf7d78d6906004d30370ffcbaabdff95')),  # noqa: E501
    )
    expires_timestamp = Timestamp(2310615949)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1663628627000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001092736096479008'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1663628627000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.054034186623924151'),
            location_label=user_address,
            notes=f'Renew ENS name dfern.eth for 0.054034186623924151 ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
            extra_data={'name': 'dfern.eth', 'expires': expires_timestamp},
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_renewal_with_refund_new_controller(ethereum_inquirer, ethereum_accounts):
    """
    Check that if there was a refund during a renewal, the refund is subtracted from the
    spent amount. Check a refund using the new ENS registrar controller. That contract
    logs the brutto cost (msg.value including the refund) of a renewal.
    """
    user_address = ethereum_accounts[0]
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x0faef1a1a714d5f2f2e5fb344bd186a745180849bae2c92f9d595d8552ef5c96')),  # noqa: E501
    )
    expires_timestamp = Timestamp(1849443293)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(1688717987000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0022552539'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=TimestampMS(1688717987000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.013465329469696502'),
            location_label=user_address,
            notes=f'Renew ENS name karapetsas.eth for 0.013465329469696502 ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
            extra_data={'name': 'karapetsas.eth', 'expires': expires_timestamp},
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x7277F7849966426d345D8F6B9AFD1d3d89183083']])
def test_content_hash_changed(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that transactions changing the content hash of an ENS are properly decoded"""
    tx_hash = deserialize_evm_tx_hash('0x21fa4ef7a4c20f2548cc010ba00974632cca9e55edea4d50b3fb2c00c7f2080b')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1686304523000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.001864622767849202'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=257,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Change ENS content hash to ipns://12D3KooWFu3TexBDLUusrnFkjh9eh9PL2PY5UuwbQcgesXMRmcyM for kelsos.eth',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize(('action', 'ethereum_accounts'), [
    ('Transfer', ['0x4bBa290826C253BD854121346c370a9886d1bC26', '0x34207C538E39F2600FE672bB84A90efF190ae4C7']),  # noqa: E501
    ('Send', ['0x4bBa290826C253BD854121346c370a9886d1bC26']),
    ('Receive', ['0x34207C538E39F2600FE672bB84A90efF190ae4C7']),
])
def test_transfer_ens_name(database, ethereum_inquirer, action, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument  # noqa: E501
    """Test that transferring an ENS name is decoded properly for all 3 cases.

    Owning both addresses in the transfer, only sender or only receiver
    """
    tx_hash = deserialize_evm_tx_hash('0x03f148c39b347c2d9ab87d31d61a7115156220f8641b7bed838ff62542f3eebe')  # noqa: E501

    sequence_index = 433
    if action == 'Transfer':
        from_address = ethereum_accounts[0]
        to_address = ethereum_accounts[1]
        event_type = HistoryEventType.TRANSFER
        notes = f'Transfer ENS name nebolax.eth to {to_address}'
    elif action == 'Send':
        from_address = ethereum_accounts[0]
        to_address = '0x34207C538E39F2600FE672bB84A90efF190ae4C7'
        event_type = HistoryEventType.SPEND
        notes = f'Send ENS name nebolax.eth to {to_address}'
    else:  # Receive
        sequence_index = 432
        from_address = '0x4bBa290826C253BD854121346c370a9886d1bC26'
        to_address = '0x34207C538E39F2600FE672bB84A90efF190ae4C7'
        event_type = HistoryEventType.RECEIVE
        notes = f'Receive ENS name nebolax.eth from {from_address} to {to_address}'
        # For the event's location_label and address, when receiving swap them
        from_address = '0x34207C538E39F2600FE672bB84A90efF190ae4C7'
        to_address = '0x4bBa290826C253BD854121346c370a9886d1bC26'

    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    token_id = 73552724610198397480670284492690114609730214421511097849210414928326607694469
    gas_event = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1687771811000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000742571017054667'),
        location_label=from_address,
        counterparty=CPT_GAS,
        address=None,
    )
    expected_events = []
    if action != 'Receive':
        expected_events.append(gas_event)
    expected_events.append(EvmEvent(
        tx_ref=tx_hash,
        sequence_index=sequence_index,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=Asset(f'eip155:1/erc721:0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85/{token_id}'),
        amount=ONE,
        location_label=from_address,
        notes=notes,
        counterparty=CPT_ENS,
        address=to_address,
    ))
    assert events == expected_events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x5f0eb172CaA67d45865AAd955FA77654Da33196F']])
def test_for_truncated_labelhash(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test for https://github.com/rotki/rotki/issues/6597 where some labelhashes
    had their leading 0s truncated and lead to graph failures
    """
    user_address = ethereum_accounts[0]
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x8a809c2286342e04ce74494808c1dee5efd7aeb0af57b600780cb04eb3f83441')),  # noqa: E501
    )
    expires_timestamp = Timestamp(1919231659)
    token_id = 520289412805995815014030902380736904960994587318475958708983757899533811755
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1603662139000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.003424155'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=201,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Transfer eth node ownership of subnode cantillon.eth to {ENS_REGISTRAR_CONTROLLER_1}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=203,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for cantillon.eth',
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=205,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Address for cantillon.eth changed to {user_address}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=206,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Transfer eth node ownership of subnode cantillon.eth to {user_address}',
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=207,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal(register_fee_str := '0.122618417748598345'),
            location_label=user_address,
            notes=f'Register ENS name cantillon.eth for {register_fee_str} ETH until {decoder.decoders["Ens"].timestamp_to_date(expires_timestamp)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
            extra_data={'name': 'cantillon.eth', 'expires': expires_timestamp},
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=208,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset(f'eip155:1/erc721:0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85/{token_id}'),
            amount=ONE,
            location_label=user_address,
            notes=f'Receive ENS name cantillon.eth from {ENS_REGISTRAR_CONTROLLER_1} to {user_address}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_1,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x5e4D630C35ef5c23ac57cF6bf8f2267D9E3CB78F']])
def test_extension_via_wrapper(ethereum_inquirer, ethereum_accounts):
    """Test extending an ENS name through the renewal wrapper."""
    tx_hash = deserialize_evm_tx_hash('0x8365058e30784fd8df69d7b7fc9d9f2744f75069b89362e2c8d48cd16ee9105e')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=tx_hash,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1780304555000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000019979395167774'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal(renewal_amount := '0.007576424869459731'),
            location_label=user_address,
            notes=f'Renew ENS name celka.eth for {renewal_amount} ETH until {decoder.decoders["Ens"].timestamp_to_date(Timestamp(1874993627))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=string_to_evm_address('0xf55575Bde5953ee4272d5CE7cdD924c74d8fA81A'),
            extra_data={'name': 'celka.eth', 'expires': Timestamp(1874993627)},
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x5B0f3DBdD49614476e4f5fF5Db6fe13d41fCB516']])
def test_batch_renewal_with_refund_via_wrapper(ethereum_inquirer, ethereum_accounts):
    """Test batch renewing ENS names via a wrapper with a refund does not produce negative
    renewal amounts and preserves the refund event when unapplied."""
    tx_hash = deserialize_evm_tx_hash('0xd25b137f1e5d5cb26fca29cb8612851a42eba00b32074b8871657ab556bb75f7')  # noqa: E501
    user_address = ethereum_accounts[0]
    wrapper_address = string_to_evm_address('0x83827712Df81AF5A85A532a6Bf08c3F74d1fc707')
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=tx_hash,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1793188091000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000842551363220744'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.000000655332241728'),
            location_label=user_address,
            notes=f'Receive 0.000000655332241728 ETH from {wrapper_address}',
            address=wrapper_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.000130629186415792'),
            location_label=user_address,
            notes=f'Send 0.000130629186415792 ETH to {wrapper_address}',
            address=wrapper_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=58,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Renew ENS name claudedev.eth for 0 ETH until {decoder.decoders["Ens"].timestamp_to_date(Timestamp(1802368463))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=wrapper_address,
            extra_data={'name': 'claudedev.eth', 'expires': Timestamp(1802368463)},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=66,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Renew ENS name sickname.eth for 0 ETH until {decoder.decoders["Ens"].timestamp_to_date(Timestamp(1875455183))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=wrapper_address,
            extra_data={'name': 'sickname.eth', 'expires': Timestamp(1875455183)},
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_vote_cast(ethereum_inquirer, ethereum_accounts):
    """Test voting for ENS governance"""
    tx_hash = deserialize_evm_tx_hash('0x4677ffa104b011d591ae0c056ba651a978db982c0dfd131520db74c1b46ff564')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1695935903000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000916189648966683'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=365,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.GOVERNANCE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Vote FOR ens governance proposal https://www.tally.xyz/gov/ens/proposal/10686228418271748393758532071249002330319730525037728746406757788787068261444',
            counterparty=CPT_ENS,
            address=ENS_GOVERNOR,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_vote_cast_abstain(ethereum_inquirer, ethereum_accounts):
    """Test voting for ENS (or any) governance as abstain"""
    tx_hash = deserialize_evm_tx_hash('0xc16e94a93480fd499373283ee973b34d18525c3b67ea81b248530d8158944ff2')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1720220639000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000255411223579504'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=205,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.GOVERNANCE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Vote ABSTAIN in ens governance proposal https://www.tally.xyz/gov/ens/proposal/107992041043258996427224563090014372885335179099580585497266204203463156791290 with reasoning: https://discuss.ens.domains/t/ep-5-12-roles-modifier-v2-migration-updates-to-endowment-permissions/19173/8?u=lefterisjp',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_GOVERNOR,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_set_attribute_for_non_primary_name(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument  # noqa: E501
    """Test that setting ens text attribute for a name that is controlled by but not
    set as the primary name of the address works correctly"""
    tx_hash = deserialize_evm_tx_hash('0x07aa7d1ac61fc03f6416a25c0d6cf96f286e2ce84e9b350dd2a9a1bd6426aef2')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1694558075000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00054662131669239'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=344,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS avatar attribute for hania.eth',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xF5d90Ac6747CB3352F05BF61f48b991ACeaE28eB']])
def test_claim_airdrop(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    tx_hash = deserialize_evm_tx_hash('0xb892797f63943dbf75e9e8a86515e9a4a964dcb6930dad10e93b526a2a648e6d')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    gas_str, claimed_amount = '0.014281582073130576', '88.217476134335168512'
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1637313773000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=161,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.AIRDROP,
            asset=A_ENS,
            amount=FVal(claimed_amount),
            location_label=user_address,
            notes=f'Claim {claimed_amount} ENS from ens airdrop',
            counterparty=CPT_ENS,
            address=ENS_ADDRESS,
            extra_data={AIRDROP_IDENTIFIER_KEY: 'ens'},
        ),
    ]


def test_invalid_ens_name(globaldb: GlobalDBHandler):
    """
    Test that possible exceptions when processing invalid ENS names are handled correctly and
    nothing gets stored in the database cache for invalid names.
    """
    name = 'ʀ'
    full_name = _save_hash_mappings_get_fullname(name=name, tx_hash=make_evm_tx_hash())
    assert full_name == f'{name}.eth'
    with globaldb.conn.read_ctx() as cursor:
        for cache_key in (CacheType.ENS_NAMEHASH, CacheType.ENS_LABELHASH):
            assert cursor.execute(
                f"SELECT COUNT(*) FROM unique_cache WHERE key LIKE '{cache_key.serialize()}%'",
            ).fetchone()[0] == 0


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_new_owner(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test assigning new owner to a subnode"""
    tx_hash = deserialize_evm_tx_hash('0x56bb5b09757fadfbb376b207fe5f340df9931f8169b2e852679d57885f9ae1c1')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1669498319000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0004635496'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=278,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Transfer eth node ownership of subnode karapetsas.eth to {ADDY}',
            counterparty=CPT_ENS,
            address=ENS_REGISTRY_WITH_FALLBACK,
        ),
    ]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_address_changed(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test address changed for a name"""
    tx_hash = deserialize_evm_tx_hash('0x67cbfebb9027a004d341b6f57976ba970fae9af8be7f32161a93224cefbb3e83')  # noqa: E501
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1669498439000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000402353718699768'),
            location_label=user_address,
            counterparty=CPT_GAS,
            address=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=517,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Address for karapetsas.eth changed to {ADDY}',
            counterparty=CPT_ENS,
            address=ENS_PUBLIC_RESOLVER_2_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_ens_v2_create_account(ethereum_inquirer, ethereum_accounts):
    """Test that deploying the ENS v2 account contract is decoded"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x91fe56ad20d90938ec0e97f4484bdc772392ec30732d7ebb475907a27fda4a91')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1793114543000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0000577953366'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1260,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Create ENS v2 account contract 0xcB7A83F6aa09e5c01Ac9901EdF56D7C1E5C0e030',
            counterparty=CPT_ENS,
            address=ENS_V2_HCA_FACTORY,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xc37b40ABdB939635068d3c5f13E7faF686F03B65']])
def test_ens_v2_migrate_name(ethereum_inquirer, ethereum_accounts):
    """Test that migrating an unwrapped ENS v1 name to v2 is decoded as a migrate event,
    that the v2 token is received, and that the v1 registry owner/resolver logs of the
    migration are not decoded on their own.
    """
    user_address = ethereum_accounts[0]
    ens_token = add_evm_nft(  # the name is also an ERC1155 token since it is in ENS v2
        database=ethereum_inquirer.database,
        identifier=f'eip155:1/erc1155:0xf60aba43E1f7F3DAB1186Ff03B561401C9Df85E2/{int(token_id := '0x3ad5e1887ef8024efa6d5070ccfda4868783a5343e1089e47fda9b4f00000000', 16)}',  # noqa: E501
        name='ENS v2 name',
        holder=ethereum_accounts[0],
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x566272cb6ff182335281e4f06e356dbb07be6792ec4a2eebe58f23e747281a39')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1793114603000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000410015403101586'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=726,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.MIGRATE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:1/erc721:0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85/26612040215479394739615825115912800930061094786769410446114278812336794170041'),
            amount=ONE,
            location_label=user_address,
            notes='Migrate ENS name yabir.eth to ENS v2',
            counterparty=CPT_ENS,
            address=ENS_V2_UNLOCKED_MIGRATION_CONTROLLER,
            extra_data={'name': 'yabir.eth', 'expires': 1833929774},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=732,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=ens_token,
            amount=ONE,
            location_label=user_address,
            notes=f'Receive 1 ENS v2 name with id {int(token_id, 16)} from {ZERO_ADDRESS} to {user_address}',  # noqa: E501
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x59D524baA34Dc2410F60C62B0B3720A9Cd2499bd']])
def test_ens_v2_migrate_wrapped_name(ethereum_inquirer, ethereum_accounts):
    """Test that migrating a wrapped name to ENS v2 is decoded as a migrate event of the
    NameWrapper token, the same as for the ERC721 of an unwrapped name"""
    user_address = ethereum_accounts[0]
    v2_token = add_evm_nft(
        database=ethereum_inquirer.database,
        identifier='eip155:1/erc1155:0xf60aba43E1f7F3DAB1186Ff03B561401C9Df85E2/61611513432466880359629225255622718594026622440081462232241844799699110854656',
        name='ENS v2 name',
        holder=user_address,
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x2ffdce8991c71ef80d86a23bf5fbff58658ffed903b977df5b415761dfe98b67')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1797845015000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000333538282820256'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=636,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.MIGRATE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset(f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/54552162347362198798352277692824606282004577678445780782617507222519784274007'),
            amount=ONE,
            location_label=user_address,
            notes='Migrate ENS name hitsword.eth to ENS v2',
            counterparty=CPT_ENS,
            address=ENS_V2_UNLOCKED_MIGRATION_CONTROLLER,
            extra_data={'name': 'hitsword.eth', 'expires': 2005394183},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=643,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=v2_token,
            amount=ONE,
            location_label=user_address,
            notes=f'Receive 1 ENS v2 name with id {tokenid_to_collectible_id(v2_token.identifier)} from {ZERO_ADDRESS} to {user_address}',  # noqa: E501
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x7bB85b553c04cF2dFCBbDac998eA3621e17236c3']])
def test_wrap_name(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that wrapping a .eth name, by sending its ERC721 to the NameWrapper, is decoded as
    depositing the ERC721 for the NameWrapper token. The name comes from the NameWrapped log."""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x0f51fae12df0447a26c87d6516403610d1b65c5a694fadc7c5db91f53bd798fb')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717281779000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00067143064461057'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset(f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/112556662844857041404830554524954315407081244250209473075787012223976236504431'),
            amount=ONE,
            location_label=user_address,
            notes='Wrap ENS name 0xgotchigang.eth',
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=(wrapped_token := Asset(f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/48121652525159649379045136560027608852827848780803005381438960130213543383390')),  # noqa: E501
            amount=ONE,
            location_label=user_address,
            notes='Receive wrapped ENS name 0xgotchigang.eth',
            counterparty=CPT_ENS,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=228,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for 0xgotchigang.eth',
            counterparty=CPT_ENS,
            address=ENS_BASE_REGISTRAR_IMPLEMENTATION,
        ),
    ]
    token = wrapped_token.resolve_to_evm_token()
    assert (token.token_kind, token.symbol, token.name) == (TokenKind.ERC1155, 'ENS', 'ENS NameWrapper')  # noqa: E501
    assert token.protocol is None  # not spam


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x9c8F5F4F9761332B4fE775D1303230B5E5D4fB0b']])
def test_unwrap_name(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that unwrapping a .eth name is decoded as returning the NameWrapper token
    for the ERC721 of the name"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf005b9b9e09c3cbccdf93ed626d7fd56bb2dd2eaa61e30a237b037f594ac2987')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717286351000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000348070822260955'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=385,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset(f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/46666056620493793638415550525296552619044937147871860226496133027711367639378'),
            amount=ONE,
            location_label=user_address,
            notes='Unwrap ENS name music\u2019s.eth',
            counterparty=CPT_ENS,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=388,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset(f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/47472418955835676546251465266858808755000493409515683891423528375382990621005'),
            amount=ONE,
            location_label=user_address,
            notes='Receive ENS name music\u2019s.eth from unwrapping',
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x0222ae682B6955aDa1adcF7F38f0dBE390Ad30B0']])
def test_create_wrapped_subname(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that creating a subname of a wrapped name for oneself is decoded as receiving it,
    without an event for the registry moving the subname to the NameWrapper"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x4d6b69510e9d35deb3e058f5d609efb707be6a0d1fe672cc71f4daf831626f48')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717283327000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.0007405685024997'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=174,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set ENS address for carv.noderbot.eth',
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=175,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=Asset(f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/69345463963476571319447095634746599061107355348421043315735405091541260758971'),
            amount=ONE,
            location_label=user_address,
            notes='Receive ENS subname carv.noderbot.eth',
            counterparty=CPT_ENS,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x93C4b50A6BDCA8D4D23a69aE89721e30cad18e5A']])
def test_transfer_wrapped_name(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that sending a wrapped name is decoded as sending the ENS name"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x0fe8b7b161f891bb757d58a5059a350e683ce11f97d15d77908e3259fde9a0ac')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717281851000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00019525031642178'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=461,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=Asset(f'eip155:1/erc1155:{ENS_NAME_WRAPPER}/30232593069219836079636165081139498602479816880350289058365575561108275851763'),
            amount=ONE,
            location_label=user_address,
            notes=f'Send wrapped ENS name tony0x.eth from {user_address} to {(receiver := string_to_evm_address("0x0AAf72DA643570Da1bF76E8b3063C3f378b3D3D4"))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=receiver,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x88961D145A94c506956839Def9f4F3206708CBca']])
def test_set_fuses(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that burning fuses of a wrapped name is decoded with the fuses it has now"""
    user_address = ethereum_accounts[0]
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xa8a7f0d89e4d81a312ba0dfb4414e87873ce044abf71a4b53561ddf5728aa99a')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1717297703000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000151698029237328'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=266,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set fuses of ENS name libertycat.eth to CANNOT_UNWRAP, CANNOT_TRANSFER, PARENT_CANNOT_CONTROL, IS_DOT_ETH',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x3B7205E05D015D06323B432E9813bCb3fe86adf7']])
def test_set_child_fuses_and_expiry(ethereum_inquirer, ethereum_accounts, add_subgraph_api_key):  # pylint: disable=unused-argument
    """Test that the parent owner setting the fuses and expiry of a wrapped subname is decoded"""
    user_address = ethereum_accounts[0]
    events, decoder = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x038fb20c6c594ce7abd57efd24deed681a81db92627229ebfa82a8ef697fdaeb')),  # noqa: E501
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1719799139000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.00013813834506966'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=532,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes='Set fuses of ENS name the.agent.agi.eth to PARENT_CANNOT_CONTROL, CAN_EXTEND_EXPIRY',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=533,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=ZERO,
            location_label=user_address,
            notes=f'Extend expiry of ENS name the.agent.agi.eth until {decoder.decoders["Ens"].timestamp_to_date(Timestamp(1905073871))}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_NAME_WRAPPER,
        ),
    ]


def test_decode_dns_name():
    assert _decode_dns_name(b'\x04carv\x08noderbot\x03eth\x00') == 'carv.noderbot.eth'
    assert _decode_dns_name(b'\x00') is None
    assert _decode_dns_name(b'\x05abc') is None  # the label is cut
    assert _decode_dns_name(b'\x03abc') is None  # no end of the name


@pytest.mark.parametrize(('content_hash', 'expected'), [
    # ipfs CIDv1 wrapping the sha2-256 multihash of the empty file, and the
    # equivalent CIDv0 form of the same multihash.
    (
        'e30101701220e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
        ('ipfs', 'QmdfTbBqBPQ7VNxZEYEj14VmRuZBkqFbiwReogJgS1zR1n'),
    ), (
        'e3011220e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
        ('ipfs', 'QmdfTbBqBPQ7VNxZEYEj14VmRuZBkqFbiwReogJgS1zR1n'),
    ), (
        'e50101700024080112205a58df354ff51502eacea30725a2a8c2d092195a5d19000f56bae2bab3814910',
        ('ipns', '12D3KooWFu3TexBDLUusrnFkjh9eh9PL2PY5UuwbQcgesXMRmcyM'),
    ), (
        'e40101fa011b20d1de9994b4d039f6548d191eb26786769f58cd229ef491815162450fa1cb5f02',
        ('swarm', 'd1de9994b4d039f6548d191eb26786769f58cd229ef491815162450fa1cb5f02'),
    ),
    # Codecs without a decoding profile get their payload as an utf-8 string.
    ('e20168656c6c6f2069706c64', ('ipld', 'hello ipld')),
    ('7c626974746f7272656e742d64617461', ('torrent-file', 'bittorrent-data')),
    ('0168656c6c6f', ('cidv1', 'hello')),  # codec below 0x10, leading zero nibble
])
def test_decode_content_hash(content_hash, expected):
    """Test decoding of EIP-1577 content hashes for all the supported profiles"""
    assert decode_content_hash(bytes.fromhex(content_hash)) == expected


@pytest.mark.parametrize('content_hash', [
    '818040616263',  # unknown multicodec
    '',  # no multicodec at all
    'e3',  # truncated varint
    'e40101fa011b28' + 'ab' * 40,  # swarm keccak-256 digest longer than 32 bytes
])
def test_decode_content_hash_undecodable(content_hash):
    """Test that content hashes the decoder can't handle raise what it catches"""
    with pytest.raises((TypeError, KeyError, ValueError)):
        decode_content_hash(bytes.fromhex(content_hash))


def _make_ens_decoder(ethereum_inquirer: EthereumInquirer) -> EnsDecoder:
    base_tools = BaseEvmDecoderTools(
        database=ethereum_inquirer.database,
        evm_inquirer=ethereum_inquirer,
        is_non_conformant_erc721_fn=lambda _: False,
        address_is_exchange_fn=lambda _: None,
    )
    return EnsDecoder(
        ethereum_inquirer=ethereum_inquirer,
        base_tools=base_tools,
        msg_aggregator=MessagesAggregator(),
    )


def _make_name_renewed_log(
        controller: ChecksumEvmAddress,
        name: str,
        cost_wei: int,
        expires: Timestamp,
        log_index: int = 10,
) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(
        log_index=log_index,
        address=controller,
        topics=[NAME_RENEWED, keccak(text=name)],
        data=abi_encode(['string', 'uint256', 'uint256'], [name, cost_wei, int(expires)]),
    )


def _make_renewal_tx(
        user_address: ChecksumEvmAddress,
        to_address: ChecksumEvmAddress,
        value: int,
        timestamp: Timestamp,
) -> EvmTransaction:
    return EvmTransaction(
        tx_hash=make_evm_tx_hash(),
        chain_id=ChainID.ETHEREUM,
        timestamp=timestamp,
        block_number=20_000_000,
        from_address=user_address,
        to_address=to_address,
        value=value,
        gas=100_000,
        gas_price=10_000_000_000,
        gas_used=50_000,
        input_data=b'',
        nonce=1,
    )


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
@pytest.mark.parametrize(
    ('controller', 'logged_cost_wei', 'spend_amount', 'refund_amount', 'expected_net'),
    [
        # New controller logs msg.value (brutto)
        (
            ENS_REGISTRAR_CONTROLLER_2,
            20_000_000_000_000_000,
            FVal('0.02'),
            FVal('0.005'),
            FVal('0.015'),
        ),
        # Old controller logs actual net cost (after refund)
        (
            ENS_REGISTRAR_CONTROLLER_1,
            54_000_000_000_000_000,
            FVal('0.06'),
            FVal('0.006'),
            FVal('0.054'),
        ),
    ],
)
def test_renewal_spend_before_refund(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        controller: ChecksumEvmAddress,
        logged_cost_wei: int,
        spend_amount: FVal,
        refund_amount: FVal,
        expected_net: FVal,
) -> None:
    """When SPEND appears before the refund RECEIVE event in decoded_events,
    the refund must still be subtracted from the SPEND and consumed for both controllers."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    user_address = ethereum_accounts[0]
    timestamp = Timestamp(1700000000)
    timestamp_ms = TimestampMS(timestamp * 1000)
    expires = Timestamp(1800000000)
    tx = _make_renewal_tx(
        user_address=user_address,
        to_address=controller,
        value=(spend_amount * 10**18).to_int(exact=True),
        timestamp=timestamp,
    )
    tx_log = _make_name_renewed_log(
        controller=controller,
        name='example',
        cost_wei=logged_cost_wei,
        expires=expires,
    )
    decoded_events = [
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=1,
            timestamp=timestamp_ms,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=spend_amount,
            location_label=user_address,
            address=controller,
        ),
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=2,
            timestamp=timestamp_ms,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=refund_amount,
            location_label=user_address,
            address=controller,
        ),
    ]
    context = DecoderContext(
        tx_log=tx_log,
        transaction=tx,
        action_items=[],
        all_logs=[tx_log],
        decoded_events=decoded_events,
    )

    decoder._decode_name_renewed(context=context)

    assert decoded_events == [
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=1,
            timestamp=timestamp_ms,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=expected_net,
            location_label=user_address,
            notes=f'Renew ENS name example.eth for {expected_net} ETH until {decoder.timestamp_to_date(expires)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=controller,
            extra_data={'name': 'example.eth', 'expires': expires},
        ),
    ]


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
@pytest.mark.parametrize('controller', [ENS_REGISTRAR_CONTROLLER_2, ENS_REGISTRAR_CONTROLLER_1])
def test_renewal_spend_before_larger_refund_preserves_refund(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        controller: ChecksumEvmAddress,
) -> None:
    """When SPEND appears before an unrelated RECEIVE refund larger than the SPEND/logged cost,
    the SPEND is converted to RENEW in place without double-counting, no negative RENEW amount is
    created, the unapplied refund RECEIVE is preserved, and net ETH movement is unchanged."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    user_address = ethereum_accounts[0]
    timestamp = Timestamp(1700000000)
    timestamp_ms = TimestampMS(timestamp * 1000)
    expires = Timestamp(1800000000)
    tx = _make_renewal_tx(
        user_address=user_address,
        to_address=controller,
        value=1_000_000_000_000_000,
        timestamp=timestamp,
    )
    tx_log = _make_name_renewed_log(
        controller=controller,
        name='example',
        cost_wei=1_000_000_000_000_000,
        expires=expires,
        log_index=25,
    )
    spend_event = EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=1,
        timestamp=timestamp_ms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.001'),
        location_label=user_address,
        address=controller,
    )
    refund_event = EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=2,
        timestamp=timestamp_ms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.005'),
        location_label=user_address,
        address=controller,
    )
    decoded_events = [spend_event, refund_event]

    def _net_eth(events: list[EvmEvent]) -> FVal:
        return sum(
            (
                ev.amount if ev.event_type == HistoryEventType.RECEIVE else -ev.amount
                for ev in events
            ),
            start=ZERO,
        )

    net_eth_before = _net_eth(decoded_events)
    assert net_eth_before == FVal('0.004')

    context = DecoderContext(
        tx_log=tx_log,
        transaction=tx,
        action_items=[],
        all_logs=[tx_log],
        decoded_events=decoded_events,
    )

    decoder._decode_name_renewed(context=context)

    assert decoded_events == [
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=1,
            timestamp=timestamp_ms,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.001'),
            location_label=user_address,
            notes=f'Renew ENS name example.eth for 0.001 ETH until {decoder.timestamp_to_date(expires)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=controller,
            extra_data={'name': 'example.eth', 'expires': expires},
        ),
        refund_event,
    ]
    assert _net_eth(decoded_events) == net_eth_before == FVal('0.004')


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_batch_renewal_two_identical_spends(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """In a batch renewal with two identical SPEND events, each NameRenewed log must
    rewrite only one SPEND event."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    user_address = ethereum_accounts[0]
    timestamp = Timestamp(1700000000)
    timestamp_ms = TimestampMS(timestamp * 1000)
    expires_alpha = Timestamp(1800000000)
    expires_beta = Timestamp(1850000000)
    cost_wei = 10_000_000_000_000_000
    tx = _make_renewal_tx(
        user_address=user_address,
        to_address=ENS_REGISTRAR_CONTROLLER_2,
        value=2 * cost_wei,
        timestamp=timestamp,
    )
    log_alpha = _make_name_renewed_log(
        controller=ENS_REGISTRAR_CONTROLLER_2,
        name='alpha',
        cost_wei=cost_wei,
        expires=expires_alpha,
        log_index=10,
    )
    log_beta = _make_name_renewed_log(
        controller=ENS_REGISTRAR_CONTROLLER_2,
        name='beta',
        cost_wei=cost_wei,
        expires=expires_beta,
        log_index=20,
    )
    spend_1 = EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=1,
        timestamp=timestamp_ms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.01'),
        location_label=user_address,
        address=ENS_REGISTRAR_CONTROLLER_2,
    )
    spend_2 = EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=2,
        timestamp=timestamp_ms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.01'),
        location_label=user_address,
        address=ENS_REGISTRAR_CONTROLLER_2,
    )
    decoded_events = [spend_1, spend_2]

    decoder._decode_name_renewed(
        context=DecoderContext(
            tx_log=log_alpha,
            transaction=tx,
            action_items=[],
            all_logs=[log_alpha, log_beta],
            decoded_events=decoded_events,
        ),
    )

    expected_alpha = EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=1,
        timestamp=timestamp_ms,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RENEW,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal('0.01'),
        location_label=user_address,
        notes=f'Renew ENS name alpha.eth for 0.01 ETH until {decoder.timestamp_to_date(expires_alpha)}',  # noqa: E501
        counterparty=CPT_ENS,
        address=ENS_REGISTRAR_CONTROLLER_2,
        extra_data={'name': 'alpha.eth', 'expires': expires_alpha},
    )
    assert decoded_events == [expected_alpha, spend_2]
    assert spend_2.event_type == HistoryEventType.SPEND

    decoder._decode_name_renewed(
        context=DecoderContext(
            tx_log=log_beta,
            transaction=tx,
            action_items=[],
            all_logs=[log_alpha, log_beta],
            decoded_events=decoded_events,
        ),
    )

    assert decoded_events == [
        expected_alpha,
        EvmEvent(
            tx_ref=tx.tx_hash,
            sequence_index=2,
            timestamp=timestamp_ms,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RENEW,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('0.01'),
            location_label=user_address,
            notes=f'Renew ENS name beta.eth for 0.01 ETH until {decoder.timestamp_to_date(expires_beta)}',  # noqa: E501
            counterparty=CPT_ENS,
            address=ENS_REGISTRAR_CONTROLLER_2,
            extra_data={'name': 'beta.eth', 'expires': expires_beta},
        ),
    ]


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_extend_expiry_to_max_uint64(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """A subname of a wrapped DNS name can get the max uint64 expiry, which no date can show"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    node = keccak(text='a subname of a wrapped DNS name')
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_NAMEHASH, '0x' + node.hex()),
            value='sub.example.com',
        )
    tx = _make_renewal_tx(
        user_address=ethereum_accounts[0],
        to_address=ENS_NAME_WRAPPER,
        value=0,
        timestamp=Timestamp(1700000000),
    )
    tx_log = EvmTxReceiptLog(
        log_index=3,
        address=ENS_NAME_WRAPPER,
        topics=[EXPIRY_EXTENDED, node],
        data=abi_encode(['uint64'], [2**64 - 1]),
    )
    output = decoder._decode_name_wrapper_event(DecoderContext(
        tx_log=tx_log,
        transaction=tx,
        action_items=[],
        all_logs=[tx_log],
        decoded_events=[],
    ))

    assert output.events is not None
    assert [(event.event_type, event.notes) for event in output.events] == [(
        HistoryEventType.INFORMATIONAL,
        'Extend expiry of ENS name sub.example.com so that it never expires',
    )]


ALICE_LABELHASH = keccak(text='alice')
ALICE_NODE = _eth_name_node(ALICE_LABELHASH)
ALICE_DNS_NAME = b'\x05alice\x03eth\x00'
OTHER_ADDRESS = string_to_evm_address('0x9531C059098e3d194fF87FebB587aB07B30B1306')
THIRD_ADDRESS = string_to_evm_address('0x4bbeEB066eD09B7AEd07bF39EEe0460DFa261520')


def _address_topic(address: ChecksumEvmAddress) -> bytes:
    return bytes(12) + bytes.fromhex(address[2:])


def _name_wrapper_log(
        log_index: int,
        topic: bytes,
        node: bytes,
        data: bytes,
        address: ChecksumEvmAddress = ENS_NAME_WRAPPER,
) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(log_index=log_index, address=address, topics=[topic, node], data=data)


def _name_wrapped_log(
        log_index: int,
        node: bytes = ALICE_NODE,
        dns_name: bytes = ALICE_DNS_NAME,
        owner: ChecksumEvmAddress = OTHER_ADDRESS,
) -> EvmTxReceiptLog:
    return _name_wrapper_log(
        log_index=log_index,
        topic=NAME_WRAPPED,
        node=node,
        data=abi_encode(
            ['bytes', 'address', 'uint32', 'uint64'], [dns_name, owner, 0, 1900000000],
        ),
    )


def _event(
        tx: EvmTransaction,
        sequence_index: int,
        event_type: HistoryEventType,
        asset_identifier: str,
        location_label: ChecksumEvmAddress,
        address: ChecksumEvmAddress,
        notes: str | None = None,
) -> EvmEvent:
    return EvmEvent(
        tx_ref=tx.tx_hash,
        sequence_index=sequence_index,
        timestamp=TimestampMS(1700000000000),
        location=LOCATION_ETHEREUM,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=Asset(asset_identifier),
        amount=ONE,
        location_label=location_label,
        notes=notes,
        address=address,
    )


def _decode_with(
        method: Callable[[DecoderContext], Any],
        tx: EvmTransaction,
        tx_log: EvmTxReceiptLog,
        all_logs: list[EvmTxReceiptLog],
        decoded_events: list[EvmEvent],
) -> Any:
    return method(DecoderContext(
        tx_log=tx_log,
        transaction=tx,
        action_items=[],
        all_logs=all_logs,
        decoded_events=decoded_events,
    ))


@pytest.fixture(name='offline_nft_info')
def fixture_offline_nft_info(ethereum_inquirer: EthereumInquirer) -> Generator[None]:
    """Creating the NFT of a name queries its contract for a name and symbol"""
    with patch.object(
        ethereum_inquirer,
        'get_erc721_contract_info',
        return_value={'name': 'ENS', 'symbol': 'ENS'},
    ):
        yield


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
@pytest.mark.parametrize(('registered_again', 'expected_notes'), [
    (True, 'Burn wrapped ENS name alice.eth, replaced by a new registration'),
    (False, 'Remove wrapped ENS name alice.eth'),
])
def test_burn_without_unwrap(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
        registered_again: bool,
        expected_notes: str,
) -> None:
    """Registering an expired wrapped name again burns the token of the old holder, and a parent
    owner can remove a subname. Both log NameUnwrapped with a zero owner and return no ERC721."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_NAMEHASH, '0x' + ALICE_NODE.hex()),
            value='alice.eth',
        )
    tx = _make_renewal_tx(user_address=OTHER_ADDRESS, to_address=ENS_REGISTRAR_CONTROLLER_2, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    unwrapped_log = _name_wrapper_log(log_index=2, topic=NAME_UNWRAPPED, node=ALICE_NODE, data=abi_encode(['address'], [ZERO_ADDRESS]))  # noqa: E501
    burn = _event(tx, 1, HistoryEventType.SPEND, _wrapped_name_identifier(ALICE_NODE), ethereum_accounts[0], ZERO_ADDRESS)  # noqa: E501
    _decode_with(
        method=decoder._decode_name_wrapper_event,
        tx=tx,
        tx_log=unwrapped_log,
        all_logs=[unwrapped_log, _name_wrapped_log(log_index=4)] if registered_again else [unwrapped_log],  # noqa: E501
        decoded_events=[burn],
    )

    assert (burn.event_type, burn.event_subtype, burn.notes) == (
        HistoryEventType.SPEND, HistoryEventSubType.NONE, expected_notes,
    )


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_unwrap_eth_name_to_other_registrant(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """unwrapETH2LD sends the ERC721 to the registrant and logs the registry controller"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_NAMEHASH, '0x' + ALICE_NODE.hex()),
            value='alice.eth',
        )
    tx = _make_renewal_tx(user_address=ethereum_accounts[0], to_address=ENS_NAME_WRAPPER, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    unwrapped_log = _name_wrapper_log(log_index=2, topic=NAME_UNWRAPPED, node=ALICE_NODE, data=abi_encode(['address'], [THIRD_ADDRESS]))  # noqa: E501
    erc721_log = EvmTxReceiptLog(
        log_index=3,
        address=ENS_BASE_REGISTRAR_IMPLEMENTATION,
        topics=[
            ERC20_OR_ERC721_TRANSFER,
            _address_topic(ENS_NAME_WRAPPER),
            _address_topic(OTHER_ADDRESS),
            ALICE_LABELHASH,
        ],
        data=b'',
    )
    burn = _event(tx, 1, HistoryEventType.SPEND, _wrapped_name_identifier(ALICE_NODE), ethereum_accounts[0], ZERO_ADDRESS)  # noqa: E501
    _decode_with(
        method=decoder._decode_name_wrapper_event,
        tx=tx,
        tx_log=unwrapped_log,
        all_logs=[unwrapped_log, erc721_log],
        decoded_events=[burn],
    )

    assert (burn.event_subtype, burn.notes) == (
        HistoryEventSubType.RETURN_WRAPPED,
        f'Unwrap ENS name alice.eth to {OTHER_ADDRESS} with {THIRD_ADDRESS} as controller',
    )


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_name_sent_to_intermediary_that_wraps_it(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The ERC721 that a tracked holder sends to another contract which wraps the name later in
    the transaction is a transfer, not a wrap by the holder"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    tx = _make_renewal_tx(user_address=ethereum_accounts[0], to_address=OTHER_ADDRESS, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    wrapped_log = _name_wrapped_log(log_index=4)
    spend = _event(
        tx, 1, HistoryEventType.SPEND,
        f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/{int.from_bytes(ALICE_LABELHASH)}',
        ethereum_accounts[0], OTHER_ADDRESS, notes='Transfer ENS name alice.eth',
    )
    _decode_with(decoder._decode_name_wrapper_event, tx, wrapped_log, [wrapped_log], [spend])

    assert (spend.event_type, spend.event_subtype, spend.notes) == (
        HistoryEventType.SPEND, HistoryEventSubType.NONE, 'Transfer ENS name alice.eth',
    )


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_register_with_unrelated_ens_receive(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Only the receive of the registered name is the other leg of the registration swap"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    user = ethereum_accounts[0]
    tx = _make_renewal_tx(user_address=user, to_address=ENS_REGISTRAR_CONTROLLER_2, value=10**16, timestamp=Timestamp(1700000000))  # noqa: E501
    registered_log = EvmTxReceiptLog(
        log_index=9,
        address=ENS_REGISTRAR_CONTROLLER_2,
        topics=[NAME_REGISTERED_BASE_COST_AND_PREMIUM, ALICE_LABELHASH, _address_topic(user)],
        data=abi_encode(['string', 'uint256', 'uint256', 'uint256'], ['alice', 10**16, 0, 1900000000]),  # noqa: E501
    )
    spend = _event(tx, 0, HistoryEventType.SPEND, A_ETH.identifier, user, ENS_REGISTRAR_CONTROLLER_2)  # noqa: E501
    spend.amount = FVal('0.01')
    unrelated = _event(
        tx, 1, HistoryEventType.RECEIVE,
        f'eip155:1/erc721:{ENS_BASE_REGISTRAR_IMPLEMENTATION}/{int.from_bytes(keccak(text="bob"))}',
        user, OTHER_ADDRESS,
    )
    wrapped = _event(tx, 2, HistoryEventType.RECEIVE, _wrapped_name_identifier(ALICE_NODE), user, ZERO_ADDRESS)  # noqa: E501
    _decode_with(decoder._decode_ens_registrar_event, tx, registered_log, [registered_log], [spend, unrelated, wrapped])  # noqa: E501

    assert (unrelated.event_type, unrelated.event_subtype) == (HistoryEventType.RECEIVE, HistoryEventSubType.NONE)  # noqa: E501
    assert (wrapped.event_type, wrapped.event_subtype) == (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE)  # noqa: E501
    assert (spend.event_type, spend.event_subtype) == (HistoryEventType.TRADE, HistoryEventSubType.SPEND)  # noqa: E501


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_wrap_and_set_fuses_in_one_transaction(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Wrapping logs the initial fuses in NameWrapped, so a FusesSet in the same transaction is
    a later change, e.g. from a multicall"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    tx = _make_renewal_tx(user_address=ethereum_accounts[0], to_address=ENS_NAME_WRAPPER, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    fuses_log = _name_wrapper_log(log_index=6, topic=FUSES_SET, node=ALICE_NODE, data=abi_encode(['uint32'], [1 | 1 << 16 | 1 << 17]))  # noqa: E501
    output = _decode_with(decoder._decode_name_wrapper_event, tx, fuses_log, [_name_wrapped_log(log_index=4), fuses_log], [])  # noqa: E501

    assert [event.notes for event in output.events] == [
        'Set fuses of ENS name alice.eth to CANNOT_UNWRAP, PARENT_CANNOT_CONTROL, IS_DOT_ETH',
    ]


@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_create_subname_for_untracked_owner(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """The tracked parent owner that creates a wrapped subname for another address sees it"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    tx = _make_renewal_tx(user_address=ethereum_accounts[0], to_address=ENS_NAME_WRAPPER, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    sub_node = keccak(ALICE_NODE + (sub_labelhash := keccak(text='sub')))
    new_owner_log = EvmTxReceiptLog(
        log_index=1,
        address=ENS_REGISTRY_WITH_FALLBACK,
        topics=[NEW_OWNER, ALICE_NODE, sub_labelhash],
        data=abi_encode(['address'], [ENS_NAME_WRAPPER]),
    )
    wrapped_log = _name_wrapped_log(log_index=3, node=sub_node, dns_name=b'\x03sub' + ALICE_DNS_NAME)  # noqa: E501
    output = _decode_with(decoder._decode_name_wrapper_event, tx, wrapped_log, [new_owner_log, wrapped_log], [])  # noqa: E501

    assert [(event.event_type, event.notes) for event in output.events] == [(
        HistoryEventType.INFORMATIONAL, f'Create ENS subname sub.alice.eth for {OTHER_ADDRESS}',
    )]


@pytest.fixture(name='nft_cutoff')
def fixture_nft_cutoff(ethereum_inquirer: EthereumInquirer) -> None:
    with ethereum_inquirer.database.user_write() as cursor:
        cursor.execute(
            "INSERT INTO evm_accounts_details VALUES (?, 1, 'nft_notification_cutoff', ?)",
            (ADDY, '1700000001'),
        )


@pytest.mark.usefixtures('offline_nft_info', 'nft_cutoff')
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
@pytest.mark.parametrize(('timestamp', 'should_notify'), [(1700000000, False), (1700000001, True)])
def test_ens_registration_via_controller(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        timestamp: Timestamp,
        should_notify: bool,
) -> None:
    """Only the transfer from the controller to the registrant can trigger a notification."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    tx = _make_renewal_tx(
        user_address=(user := ethereum_accounts[0]), to_address=ENS_REGISTRAR_CONTROLLER_1,
        value=0, timestamp=timestamp,
    )
    logs = [EvmTxReceiptLog(
        log_index=idx,
        address=ENS_BASE_REGISTRAR_IMPLEMENTATION,
        topics=[
            ERC20_OR_ERC721_TRANSFER, _address_topic(sender), _address_topic(recipient),
            ALICE_LABELHASH,
        ],
        data=b'',
    ) for idx, (sender, recipient) in enumerate((
        (ZERO_ADDRESS, ENS_REGISTRAR_CONTROLLER_1),
        (ENS_REGISTRAR_CONTROLLER_1, user),
    ))]
    with patch.object(decoder, '_maybe_get_labelhash_name', return_value='alice'):
        assert not _decode_with(decoder._decode_name_transfer, tx, logs[0], logs, []).events
        assert ethereum_inquirer.database.msg_aggregator.consume_held()[0] == []
        event, = _decode_with(decoder._decode_name_transfer, tx, logs[1], logs, []).events

    assert (event.event_type, event.location_label) == (HistoryEventType.RECEIVE, user)
    messages = ethereum_inquirer.database.msg_aggregator.consume_held()[0]
    assert [message['type'] for message in messages] == (
        [WSMessageType.NEW_TOKEN_DETECTED] if should_notify else []
    )


@pytest.mark.usefixtures('offline_nft_info', 'nft_cutoff')
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_batch_transfer_of_wrapped_names(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """Each name of a TransferBatch is its own event, and a zero amount is skipped"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    bob_node = _eth_name_node(keccak(text='bob'))
    with globaldb.conn.write_ctx() as write_cursor:
        for node, name in ((ALICE_NODE, 'alice.eth'), (bob_node, 'bob.eth')):
            globaldb_set_unique_cache_value(
                write_cursor=write_cursor,
                key_parts=(CacheType.ENS_NAMEHASH, '0x' + node.hex()),
                value=name,
            )
    user = ethereum_accounts[0]
    tx = _make_renewal_tx(user_address=user, to_address=ENS_NAME_WRAPPER, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    batch_log = EvmTxReceiptLog(
        log_index=5,
        address=ENS_NAME_WRAPPER,
        topics=[
            ERC1155_TRANSFER_BATCH,
            _address_topic(user),
            _address_topic(user),
            _address_topic(OTHER_ADDRESS),
        ],
        data=abi_encode(
            ['uint256[]', 'uint256[]'],
            [[int.from_bytes(ALICE_NODE), 1, int.from_bytes(bob_node)], [1, 0, 1]],
        ),
    )
    output = _decode_with(decoder._decode_name_wrapper_event, tx, batch_log, [batch_log], [])
    assert ethereum_inquirer.database.msg_aggregator.consume_held()[0] == []

    assert [(event.event_type, event.asset.identifier, event.notes) for event in output.events] == [  # noqa: E501
        (HistoryEventType.SPEND, _wrapped_name_identifier(ALICE_NODE), f'Send wrapped ENS name alice.eth from {user} to {OTHER_ADDRESS}'),  # noqa: E501
        (HistoryEventType.SPEND, _wrapped_name_identifier(bob_node), f'Send wrapped ENS name bob.eth from {user} to {OTHER_ADDRESS}'),  # noqa: E501
    ]


@pytest.mark.usefixtures('offline_nft_info', 'nft_cutoff')
@pytest.mark.parametrize('ethereum_accounts', [[ADDY]])
def test_unwrap_eth_name_without_controller(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """unwrapETH2LD(labelhash, holder, address(0)) logs a zero owner like a burn, but the holder
    still gets the ERC721 back, so it is an unwrap"""
    decoder = _make_ens_decoder(ethereum_inquirer)
    user = ethereum_accounts[0]
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_NAMEHASH, '0x' + ALICE_NODE.hex()),
            value='alice.eth',
        )
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_LABELHASH, '0x' + ALICE_LABELHASH.hex()),
            value='alice',
        )
    tx = _make_renewal_tx(user_address=user, to_address=ENS_NAME_WRAPPER, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    unwrapped_log = _name_wrapper_log(log_index=2, topic=NAME_UNWRAPPED, node=ALICE_NODE, data=abi_encode(['address'], [ZERO_ADDRESS]))  # noqa: E501
    erc721_log = EvmTxReceiptLog(
        log_index=3,
        address=ENS_BASE_REGISTRAR_IMPLEMENTATION,
        topics=[ERC20_OR_ERC721_TRANSFER, _address_topic(ENS_NAME_WRAPPER), _address_topic(user), ALICE_LABELHASH],  # noqa: E501
        data=b'',
    )
    burn = _event(tx, 1, HistoryEventType.SPEND, _wrapped_name_identifier(ALICE_NODE), user, ZERO_ADDRESS)  # noqa: E501
    decoded_events = [burn]
    all_logs = [unwrapped_log, erc721_log]
    _decode_with(decoder._decode_name_wrapper_event, tx, unwrapped_log, all_logs, decoded_events)
    output = _decode_with(decoder._decode_name_transfer, tx, erc721_log, all_logs, decoded_events)
    assert ethereum_inquirer.database.msg_aggregator.consume_held()[0] == []

    assert (burn.event_subtype, burn.notes) == (
        HistoryEventSubType.RETURN_WRAPPED, 'Unwrap ENS name alice.eth with no controller',
    )
    assert [(event.event_type, event.event_subtype, event.notes) for event in output.events] == [(
        HistoryEventType.WITHDRAWAL,
        HistoryEventSubType.REDEEM_WRAPPED,
        'Receive ENS name alice.eth from unwrapping',
    )]


@pytest.mark.parametrize('ethereum_accounts', [[ADDY, OTHER_ADDRESS]])
def test_register_again_and_unwrap_in_one_transaction(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """Registering an expired wrapped name again burns the token of the old holder and mints a
    new one. When the new holder unwraps it in the same transaction, only that second burn is an
    unwrap, and the ERC721 sent after the new mint is not returned to the old holder."""
    decoder = _make_ens_decoder(ethereum_inquirer)
    old_holder, new_holder = ethereum_accounts
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_unique_cache_value(
            write_cursor=write_cursor,
            key_parts=(CacheType.ENS_NAMEHASH, '0x' + ALICE_NODE.hex()),
            value='alice.eth',
        )
    tx = _make_renewal_tx(user_address=new_holder, to_address=OTHER_ADDRESS, value=0, timestamp=Timestamp(1700000000))  # noqa: E501
    wrapped_identifier = _wrapped_name_identifier(ALICE_NODE)
    old_unwrapped_log = _name_wrapper_log(log_index=2, topic=NAME_UNWRAPPED, node=ALICE_NODE, data=abi_encode(['address'], [ZERO_ADDRESS]))  # noqa: E501
    new_unwrapped_log = _name_wrapper_log(log_index=6, topic=NAME_UNWRAPPED, node=ALICE_NODE, data=abi_encode(['address'], [new_holder]))  # noqa: E501
    all_logs = [
        old_unwrapped_log,
        _name_wrapped_log(log_index=4, owner=new_holder),
        new_unwrapped_log,
        EvmTxReceiptLog(
            log_index=7,
            address=ENS_BASE_REGISTRAR_IMPLEMENTATION,
            topics=[ERC20_OR_ERC721_TRANSFER, _address_topic(ENS_NAME_WRAPPER), _address_topic(new_holder), ALICE_LABELHASH],  # noqa: E501
            data=b'',
        ),
    ]
    old_burn = _event(tx, 1, HistoryEventType.SPEND, wrapped_identifier, old_holder, ZERO_ADDRESS)
    decoded_events = [old_burn]
    _decode_with(decoder._decode_name_wrapper_event, tx, old_unwrapped_log, all_logs, decoded_events)  # noqa: E501
    new_burn = _event(tx, 5, HistoryEventType.SPEND, wrapped_identifier, new_holder, ZERO_ADDRESS)
    decoded_events += [
        _event(tx, 3, HistoryEventType.RECEIVE, wrapped_identifier, new_holder, ZERO_ADDRESS),
        new_burn,
    ]
    _decode_with(decoder._decode_name_wrapper_event, tx, new_unwrapped_log, all_logs, decoded_events)  # noqa: E501

    assert (old_burn.event_subtype, old_burn.notes) == (
        HistoryEventSubType.NONE,
        'Burn wrapped ENS name alice.eth, replaced by a new registration',
    )
    assert (new_burn.event_subtype, new_burn.notes) == (
        HistoryEventSubType.RETURN_WRAPPED, 'Unwrap ENS name alice.eth',
    )
