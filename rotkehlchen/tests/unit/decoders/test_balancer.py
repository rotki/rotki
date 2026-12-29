from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.assets.asset import Asset, UnderlyingToken
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC_V2, WITHDRAW_TOPIC_V2, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V1, CPT_BALANCER_V2
from rotkehlchen.chain.evm.decoding.balancer.v2.constants import VAULT_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.v2.decoder import (
    POOL_BALANCE_CHANGED_TOPIC,
    Balancerv2CommonDecoder,
)
from rotkehlchen.chain.evm.decoding.base import BaseEvmDecoderTools
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import ActionItem, DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_BAL, A_DAI, A_ETH, A_USDC, A_WETH, A_XDAI
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_ETHEREUM,
    LOCATION_GNOSIS,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import (
    make_ethereum_event,
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import (
    CacheType,
    ChainID,
    EvmTransaction,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.user_messages import MessagesAggregator
from rotkehlchen.utils.misc import address_to_bytes32, from_wei

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.types import ChecksumEvmAddress

A_BPT = Asset('eip155:1/erc20:0x59A19D8c652FA0284f44113D0ff9aBa70bd46fB4')


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('ethereum_accounts', [['0x20A1CF262Cd3A42a50D226fD728104119e6fD0a1']])
def test_balancer_v2_swap(ethereum_inquirer, ethereum_accounts, load_global_caches):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x35dd639ba80940cb14d79c965002a11ea2aef17bbf1f1b85cc03c336da1ddebe')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str = ethereum_accounts[0], TimestampMS(1669622603000), '0.001085530186197622'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_str),
            location_label='0x20A1CF262Cd3A42a50D226fD728104119e6fD0a1',
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_ETH,
            amount=FVal(0.001),
            location_label=user_address,
            notes='Swap 0.001 ETH in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_DAI,
            amount=FVal('1.207092929058998715'),
            location_label=user_address,
            notes='Receive 1.207092929058998715 DAI as the result of a swap in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('ethereum_accounts', [['0x7716a99194d758c8537F056825b75Dd0C8FDD89f']])
def test_balancer_v1_join(ethereum_inquirer, ethereum_accounts, load_global_caches):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb9dff9df4e3838c75d354d62c4596d94e5eb8904e07cee07a3b7ffa611c05544')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str = ethereum_accounts[0], TimestampMS(1597144247000), '0.0141724'  # noqa: E501
    assert events == [
        EvmEvent(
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
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_WETH,
            amount=FVal(0.05),
            location_label=user_address,
            notes='Deposit 0.05 WETH to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x13830EB6444768cCea2C9d41308195Ceb18eF772'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=A_BPT,
            amount=FVal('0.042569019597126949'),
            location_label=user_address,
            notes='Receive 0.042569019597126949 BPT from a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x13830EB6444768cCea2C9d41308195Ceb18eF772'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('ethereum_accounts', [['0x7716a99194d758c8537F056825b75Dd0C8FDD89f']])
def test_balancer_v1_exit(ethereum_inquirer, ethereum_accounts, load_global_caches):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xfa1dfeb83480e51a15137a93cb0eba9ac92c1b6b0ee0bd8551a422c1ed83695b')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str = ethereum_accounts[0], TimestampMS(1597243001000), '0.03071222'  # noqa: E501
    assert events == [
        EvmEvent(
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
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=A_BPT,
            amount=FVal('0.042569019597126949'),
            location_label=user_address,
            notes='Return 0.042569019597126949 BPT to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x59A19D8c652FA0284f44113D0ff9aBa70bd46fB4'),
            identifier=None,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_BAL,
            amount=FVal('0.744372160905819159'),
            location_label=user_address,
            notes='Receive 0.744372160905819159 BAL after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x59A19D8c652FA0284f44113D0ff9aBa70bd46fB4'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_WETH,
            amount=FVal('0.010687148200906598'),
            location_label=user_address,
            notes='Receive 0.010687148200906598 WETH after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x59A19D8c652FA0284f44113D0ff9aBa70bd46fB4'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('ethereum_accounts', [['0x549C0421c69Be943A2A60e76B19b4A801682cBD3']])
def test_deposit_with_excess_tokens(ethereum_inquirer, ethereum_accounts, load_global_caches):
    """Verify that when a refund is made for a deposit in balancer v1 this is properly decoded"""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x22162f5c71261421db82a03ba4ad13725ef4fe9639c62bf6702538f980fbe7ba')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp = ethereum_accounts[0], TimestampMS(1593186380000)
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.01452447'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=132,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:1/erc20:0xe2f2a5C287993345a840Db3B0845fbC70f5935a5'),
            amount=FVal('115792089237316195423570985008687907853269984665640563907878.636639492077148372'),
            location_label=user_address,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=133,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:1/erc20:0xe2f2a5C287993345a840Db3B0845fbC70f5935a5'),
            amount=FVal('131578.947368421052491563'),
            location_label=user_address,
            notes='Deposit 131578.947368421052491563 mUSD to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=134,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_USDC,
            amount=FVal('131421.703252'),
            location_label=user_address,
            notes='Deposit 131421.703252 USDC to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=135,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REFUND,
            asset=Asset('eip155:1/erc20:0xe2f2a5C287993345a840Db3B0845fbC70f5935a5'),
            amount=FVal('6578.947368421052624578'),
            location_label=user_address,
            notes='Refunded 6578.947368421052624578 mUSD after depositing in Balancer V1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=136,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REFUND,
            asset=A_USDC,
            amount=FVal('6571.085163'),
            location_label=user_address,
            notes='Refunded 6571.085163 USDC after depositing in Balancer V1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=137,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset('eip155:1/erc20:0x72Cd8f4504941Bf8c5a21d1Fd83A96499FD71d2C'),
            amount=FVal('1675.495956074927519908'),
            location_label=user_address,
            notes='Receive 1675.495956074927519908 BPT from a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=string_to_evm_address('0x9ED47950144e51925166192Bf0aE95553939030a'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('ethereum_accounts', [['0xAB12253171A0d73df64B115cD43Fe0A32Feb9dAA']])
def test_balancer_trade(ethereum_inquirer, ethereum_accounts, load_global_caches):
    """Test a balancer trade of token to token"""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xc9e8094d4435c3786bbb28b64546ecdf8a1f384057319e715eab7f28cfb01e4f')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str = ethereum_accounts[0], TimestampMS(1643362575000), '0.01196446449981698'  # noqa: E501
    assert events == [
        EvmEvent(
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
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDC,
            amount=FVal(1000),
            location_label=user_address,
            notes='Swap 1000 USDC in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:1/erc20:0x3E828ac5C480069D4765654Fb4b8733b910b13b2'),
            amount=FVal('1881.157063057509114271'),
            location_label=user_address,
            notes='Receive 1881.157063057509114271 CLNY as the result of a swap in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('ethereum_accounts', [['0xF01adF04216C35448456fdaA6BBFff4055527Dd1']])
def test_balancer_v1_non_proxy_join(
        ethereum_inquirer,
        ethereum_accounts,
        load_global_caches,
        globaldb,
):
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V1_POOLS, str(ethereum_inquirer.chain_id.value)),
            values=['0x0ce69A796aBe0c0451585aA88F6F45ebaC9E12dc'],
        )

    balancer_qqq_weth_pool_token = get_or_create_evm_token(
        userdb=ethereum_inquirer.database,
        evm_address=string_to_evm_address('0x0ce69A796aBe0c0451585aA88F6F45ebaC9E12dc'),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        symbol='BCoW-80QQQ-20WETH',
        name='Balancer CoW AMM 80 QQQ 20 WETH',
        decimals=18,
        protocol=CPT_BALANCER_V1,
        underlying_tokens=[
            UnderlyingToken(  # including just one of two underlying token.
                address=string_to_evm_address('0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'),
                token_kind=TokenKind.ERC20,
                weight=FVal('0.2'),
            ),
        ],
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbba2e9e46c773b91b1528e48af1ed479132353473726d75e7a0f74bfb687613e')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str, approve_amt, receive_amt, deposit_qqq_amt, deposit_weth_amt = ethereum_accounts[0], TimestampMS(1730837051000), '0.002106711205202376', '0.000000001', '4152.559258169060848717', '3545739.463723403', '0.726672467956343618'  # noqa: E501
    assert events == [
        EvmEvent(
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
            sequence_index=164,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:1/erc20:0x690031313d70c2545357F4487C6a3F134C434507'),
            amount=FVal(approve_amt),
            location_label=user_address,
            address=balancer_qqq_weth_pool_token.evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=165,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:1/erc20:0x690031313d70c2545357F4487C6a3F134C434507'),
            amount=FVal(deposit_qqq_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_qqq_amt} QQQ to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=balancer_qqq_weth_pool_token.evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=166,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_WETH,
            amount=FVal(deposit_weth_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_weth_amt} WETH to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=balancer_qqq_weth_pool_token.evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=167,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=balancer_qqq_weth_pool_token,
            amount=FVal(receive_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V1,
            notes=f'Receive {receive_amt} BCoW-80QQQ-20WETH from a Balancer v1 pool',
            address=balancer_qqq_weth_pool_token.evm_address,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('ethereum_accounts', [['0x6D3B90747dbf5883bF88fF7Eb5fCC86f408b5409']])
def test_balancer_v1_non_proxy_exit(ethereum_inquirer, ethereum_accounts, load_global_caches):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x2a1b671429d1a2c797ba0b46735f029e69a85ba514a4d1132eab6b22c7052540')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, pool_address, timestamp, gas_str, return_amt, withdrawn_sfrx_eth_amt, withdrawn_fxs_amt = ethereum_accounts[0], string_to_evm_address('0x11F2A400de0a2FC93a32F88D8779d8199152c6a4'), TimestampMS(1730953079000), '0.001983415737154446', '224630.905650719593790621', '11.361467105948316099', '18310.050732769125107569'  # noqa: E501
    assert events == [
        EvmEvent(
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
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:1/erc20:0x11F2A400de0a2FC93a32F88D8779d8199152c6a4'),
            amount=FVal(return_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V1,
            notes=f'Return {return_amt} BCoW-50sfrxETH-50FXS to a Balancer v1 pool',
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:1/erc20:0xac3E018457B222d93114458476f3E3416Abbe38F'),
            amount=FVal(withdrawn_sfrx_eth_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_sfrx_eth_amt} sfrxETH after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:1/erc20:0x3432B6A60D23Ca0dFCa7761B7ab56459D9C964D0'),
            amount=FVal(withdrawn_fxs_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_fxs_amt} FXS after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=pool_address,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xE3B73F6f37F782128Ebe11e058B23BA0bA6c03C3']])
def test_balancer_v1_exit_arbitrum(arbitrum_one_inquirer, arbitrum_one_accounts, load_global_caches):  # noqa: E501
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf674623c5877257dbb9e8d328ff56e5dfda4f5a650ea51be3100261a1f8aae65')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, pool_address, timestamp, gas_str, return_amt, withdrawn_usdc_amt, withdrawn_wsteth_amt = arbitrum_one_accounts[0], string_to_evm_address('0xFEa755D5523F3A78c0945141AD396d4E970D2fab'), TimestampMS(1728651192000), '0.00000317535', '1.822676898893300983', '11.664549', '0.004234826018688223'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset('eip155:42161/erc20:0xFEa755D5523F3A78c0945141AD396d4E970D2fab'),
            amount=FVal(return_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V1,
            notes=f'Return {return_amt} BCoW-50USDC-50wstETH to a Balancer v1 pool',
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
            amount=FVal(withdrawn_usdc_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_usdc_amt} USDC after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=pool_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=Asset('eip155:42161/erc20:0x5979D7b546E38E414F7E9822514be443A4800529'),
            amount=FVal(withdrawn_wsteth_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_wsteth_amt} wstETH after removing liquidity from a Balancer v1 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V1,
            address=pool_address,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V1]])
@pytest.mark.parametrize('gnosis_accounts', [['0x87A04752E516548B0d5d4DF97384C0b22B649179']])
def test_balancer_v1_join_gnosis(
        gnosis_inquirer,
        gnosis_accounts,
        load_global_caches,
        globaldb,
        allow_gnosis_etherscan,
):
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V1_POOLS, str(gnosis_inquirer.chain_id.value)),
            values=['0x71663f74490673706D7b8860B7D02b7c76160bAe'],
        )

    tx_hash = deserialize_evm_tx_hash('0xa6ac19c551667fe71ea66de2c1d28b6b048673b28baf6d4dd1ed7cd8bae96406')  # noqa: E501
    balancer_gno_cow_pool_token = get_or_create_evm_token(
        userdb=gnosis_inquirer.database,
        evm_address=string_to_evm_address('0x71663f74490673706D7b8860B7D02b7c76160bAe'),
        chain_id=ChainID.GNOSIS,
        token_kind=TokenKind.ERC20,
        symbol='BCoW-50GNO-50COW',
        name='BCoW AMM 50GNO-50COW',
        decimals=18,
        protocol=CPT_BALANCER_V1,
        underlying_tokens=[
            UnderlyingToken(
                address=string_to_evm_address('0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb'),
                token_kind=TokenKind.ERC20,
                weight=FVal('0.5'),
            ),
            UnderlyingToken(
                address=string_to_evm_address('0x177127622c4A00F3d409B75571e12cB3c8973d3c'),
                token_kind=TokenKind.ERC20,
                weight=FVal('0.5'),
            ),
        ],
    )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=tx_hash,
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_str, receive_amt, deposit_gno_amt, deposit_cow_amt = gnosis_accounts[0], TimestampMS(1731355510000), '0.0002310674', '68.63749617341156454', '0.048302073768085864', '30.933559190570998685'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb'),
            amount=FVal(deposit_gno_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_gno_amt} GNO to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=balancer_gno_cow_pool_token.evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=Asset('eip155:100/erc20:0x177127622c4A00F3d409B75571e12cB3c8973d3c'),
            amount=FVal(deposit_cow_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_cow_amt} COW to a Balancer v1 pool',
            counterparty=CPT_BALANCER_V1,
            address=balancer_gno_cow_pool_token.evm_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=3,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset('eip155:100/erc20:0x71663f74490673706D7b8860B7D02b7c76160bAe'),
            amount=FVal(receive_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V1,
            notes=f'Receive {receive_amt} BCoW-50GNO-50COW from a Balancer v1 pool',
            address=balancer_gno_cow_pool_token.evm_address,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x2E1336f7710B89153aFE979cD14644AfcFb32212']])
def test_balancer_v2_exit_ethereum(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xcc1636487bd419892133c0e1245e2f427819193fbaef68270111580291c0b285')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address, timestamp, gas_str, return_amt, withdrawn_rsweth_amt = ethereum_accounts[0], TimestampMS(1731642119000), '0.003934656379000305', '14.957821596922618203', '14.953427656474271108'  # noqa: E501
    assert events == [
        EvmEvent(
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
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_id': '0x848a5564158d84b8a8fb68ab5d004fae11619a5400000000000000000000066a',
                'pool_address': '0x848a5564158d84b8A8fb68ab5D004Fae11619A54',
                'lp_token': 'eip155:1/erc20:0x848a5564158d84b8A8fb68ab5D004Fae11619A54',
                'operation_id': 'log:134',
                'operation_type': 'exit',
            }}),
            asset=Asset('eip155:1/erc20:0x848a5564158d84b8A8fb68ab5D004Fae11619A54'),
            amount=FVal(return_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Return {return_amt} weETH/ezETH/rswETH to a Balancer v2 pool',
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:1/erc20:0xFAe103DC9cf190eD75350761e95403b7b8aFa6c0'),
            amount=FVal(withdrawn_rsweth_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_rsweth_amt} rswETH after removing liquidity from a Balancer v2 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x63A49B0cA8B5B907dd083ada6D9F6853522Bb975']])
def test_balancer_v2_exit_gnosis(gnosis_inquirer, gnosis_accounts, allow_gnosis_etherscan):
    tx_hash = deserialize_evm_tx_hash('0x1a9e201fcec608a49dd6b106c46818f2f898401f6439dc5e619869ad48167a3a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=gnosis_inquirer, tx_hash=tx_hash)
    user_address, timestamp, gas_str, return_amt, withdrawn_sdai_amt = gnosis_accounts[0], TimestampMS(1731923340000), '0.0003807456', '2403.555042425564723735', '2215.645258238073851336'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_id': '0xc9f00c3a713008ddf69b768d90d4978549bfdf9400000000000000000000006d',
                'pool_address': '0xc9F00C3a713008DDf69b768d90d4978549bFDF94',
                'lp_token': 'eip155:100/erc20:0xc9F00C3a713008DDf69b768d90d4978549bFDF94',
                'operation_id': 'log:19',
                'operation_type': 'exit',
            }}),
            asset=Asset('eip155:100/erc20:0xc9F00C3a713008DDf69b768d90d4978549bFDF94'),
            amount=FVal(return_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Return {return_amt} crvUSD/sDAI to a Balancer v2 pool',
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0xaf204776c7245bF4147c2612BF6e5972Ee483701'),
            amount=FVal(withdrawn_sdai_amt),
            location_label=user_address,
            notes=f'Receive {withdrawn_sdai_amt} sDAI after removing liquidity from a Balancer v2 pool',  # noqa: E501
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x63A49B0cA8B5B907dd083ada6D9F6853522Bb975']])
def test_balancer_v2_join_gnosis(gnosis_inquirer, gnosis_accounts, allow_gnosis_etherscan):
    tx_hash = deserialize_evm_tx_hash('0x1915189b0ad23d6c8e6f23df298e92504ec7537dfa8d52571c60193bc598a8b8')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=gnosis_inquirer, tx_hash=tx_hash)
    user_address, timestamp, gas_str, receive_amt, deposit_sdai_amt = gnosis_accounts[0], TimestampMS(1729441770000), '0.0003671558', '2403.555042425564723735', '2229.291979360811376949'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_id': '0xc9f00c3a713008ddf69b768d90d4978549bfdf9400000000000000000000006d',
                'pool_address': '0xc9F00C3a713008DDf69b768d90d4978549bFDF94',
                'lp_token': 'eip155:100/erc20:0xc9F00C3a713008DDf69b768d90d4978549bFDF94',
                'operation_id': 'log:46',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:100/erc20:0xaf204776c7245bF4147c2612BF6e5972Ee483701'),
            amount=FVal(deposit_sdai_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_sdai_amt} sDAI to a Balancer v2 pool',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:100/erc20:0xc9F00C3a713008DDf69b768d90d4978549bFDF94'),
            amount=FVal(receive_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Receive {receive_amt} crvUSD/sDAI from a Balancer v2 pool',
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x5dCFE1fb21Fb50fA793de3bA8519e6F9Be6C0617']])
def test_reth_arb(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
):
    """Test the case of rETH on arb where the order of events is not the usual one"""
    tx_hash = deserialize_evm_tx_hash('0x6b380e483cb301cb060434e31bf053c0b55cd357e8c18f01d3573d850273954e')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=arbitrum_one_inquirer, tx_hash=tx_hash)  # noqa: E501
    user_address, timestamp, gas_str, receive_amt, deposit_reth_amt = arbitrum_one_accounts[0], TimestampMS(1733867520000), '0.00000838391546', '0.027783312185816836', '0.025'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_str),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=5,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:42161/erc20:0xEC70Dcb4A1EFa46b8F2D97C310C9c4790ba5ffA8'),
            amount=ZERO,
            location_label=user_address,
            address=string_to_evm_address('0xBA12222222228d8Ba445958a75a0704d566BF2C8'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=6,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_id': '0xd0ec47c54ca5e20aaae4616c25c825c7f48d40690000000000000000000004ef',
                'pool_address': '0xd0EC47c54cA5e20aaAe4616c25C825c7f48D4069',
                'lp_token': 'eip155:42161/erc20:0xd0EC47c54cA5e20aaAe4616c25C825c7f48D4069',
                'operation_id': 'log:5',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:42161/erc20:0xEC70Dcb4A1EFa46b8F2D97C310C9c4790ba5ffA8'),
            amount=FVal(deposit_reth_amt),
            location_label=user_address,
            notes=f'Deposit {deposit_reth_amt} rETH to a Balancer v2 pool',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=7,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:42161/erc20:0xd0EC47c54cA5e20aaAe4616c25C825c7f48D4069'),
            amount=FVal(receive_amt),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Receive {receive_amt} rETH/wETH BPT from a Balancer v2 pool',
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('optimism_accounts', [['0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF']])
def test_balancer_v2_join_with_gauge_deposit(
        optimism_inquirer,
        optimism_accounts,
        load_global_caches,
        globaldb,
):
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_POOLS, str(optimism_inquirer.chain_id.value)),
            values=['0x9Da11Ff60bfc5aF527f58fd61679c3AC98d040d9'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_GAUGES, str(optimism_inquirer.chain_id.value)),
            values=['0xCc2E1CB5d8DeA77F08D19f875F381f34f997d96c'],
        )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x1e8d94f4d4bb05b8d868bc558293782f4e7ce2eaa87f3f1f6d1377a15ab1a6f0')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_amount, approval_amount, receive_amount, deposit_usdce_amount, deposit_usdt_amount = optimism_accounts[0], TimestampMS(1706002351000), '0.000273096837250597', '115792089237316195423570985008687907853269984665640564039457584007912319.640092', '1753.970737231540926176', '809.999843', '957.891739'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_amount),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=57,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
            amount=FVal(approval_amount),
            location_label=user_address,
            address=string_to_evm_address('0xBA12222222228d8Ba445958a75a0704d566BF2C8'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=58,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(lp_data := {'lp_operation': {
                'pool_id': '0x9da11ff60bfc5af527f58fd61679c3ac98d040d9000000000000000000000100',
                'pool_address': '0x9Da11Ff60bfc5aF527f58fd61679c3AC98d040d9',
                'lp_token': 'eip155:10/erc20:0x9Da11Ff60bfc5aF527f58fd61679c3AC98d040d9',
                'operation_id': 'log:58',
                'operation_type': 'join',
            }}),
            asset=Asset('eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607'),
            amount=FVal(deposit_usdce_amount),
            location_label=user_address,
            notes=f'Deposit {deposit_usdce_amount} USDC.e to a Balancer v2 pool',
            counterparty=CPT_BALANCER_V2,
            address=string_to_evm_address('0xBA12222222228d8Ba445958a75a0704d566BF2C8'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=59,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:10/erc20:0x94b008aA00579c1307B0EF2c499aD98a8ce58e58'),
            amount=FVal(deposit_usdt_amount),
            location_label=user_address,
            notes=f'Deposit {deposit_usdt_amount} USDT to a Balancer v2 pool',
            counterparty=CPT_BALANCER_V2,
            address=string_to_evm_address('0xBA12222222228d8Ba445958a75a0704d566BF2C8'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=60,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=lp_data,
            asset=Asset('eip155:10/erc20:0x9Da11Ff60bfc5aF527f58fd61679c3AC98d040d9'),
            amount=FVal(receive_amount),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Receive {receive_amount} bpt-stablebeets from a Balancer v2 pool',
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=61,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            extra_data=(gauge_data := {'lp_operation': {
                'operation_id': 'log:65',
                'operation_type': 'join',
                'lp_token': 'eip155:10/erc20:0xCc2E1CB5d8DeA77F08D19f875F381f34f997d96c',
            }}),
            asset=Asset('eip155:10/erc20:0x9Da11Ff60bfc5aF527f58fd61679c3AC98d040d9'),
            amount=FVal(receive_amount),
            location_label=user_address,
            notes=f'Deposit {receive_amount} bpt-stablebeets into balancer-v2 gauge',
            counterparty=CPT_BALANCER_V2,
            address=string_to_evm_address('0x03F1ab8b19bcE21EB06C364aEc9e40322572a1e9'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=62,
            timestamp=timestamp,
            location=LOCATION_OPTIMISM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            extra_data=gauge_data,
            asset=Asset('eip155:10/erc20:0xCc2E1CB5d8DeA77F08D19f875F381f34f997d96c'),
            amount=FVal(receive_amount),
            location_label=user_address,
            counterparty=CPT_BALANCER_V2,
            notes=f'Receive {receive_amount} bpt-stablebeets-gauge after depositing in balancer-v2 gauge',  # noqa: E501
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('ethereum_accounts', [['0xBC34CB7C23Cf90508464D37eAC241613e4487eDF']])
def test_balancer_gauge_withdrawal(
        ethereum_inquirer,
        ethereum_accounts,
        load_global_caches,
        globaldb,
):
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_POOLS, str(ethereum_inquirer.chain_id.value)),
            values=['0xf01b0684C98CD7aDA480BFDF6e43876422fa1Fc1'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_GAUGES, str(ethereum_inquirer.chain_id.value)),
            values=['0xdf54d2Dd06F8Be3B0c4FfC157bE54EC9cca91F3C'],
        )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xcbb4179ac94618cd419d4185b5137ce02f5ffaef810a1c209dedab79e837b3af')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_amount, withdrawn_amount = ethereum_accounts[0], TimestampMS(1719060983000), '0.001454091177763647', '0.426822578640463022'  # noqa: E501
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_amount),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(gauge_data := {'lp_operation': {
                'operation_id': 'log:235',
                'operation_type': 'exit',
                'lp_token': 'eip155:1/erc20:0xdf54d2Dd06F8Be3B0c4FfC157bE54EC9cca91F3C',
            }}),
            asset=Asset('eip155:1/erc20:0xdf54d2Dd06F8Be3B0c4FfC157bE54EC9cca91F3C'),
            amount=FVal(withdrawn_amount),
            location_label=user_address,
            notes=f'Return {withdrawn_amount} ECLP-wstETH-wETH-gauge to withdraw from balancer-v2 gauge',  # noqa: E501
            counterparty=CPT_BALANCER_V2,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=gauge_data,
            asset=Asset('eip155:1/erc20:0xf01b0684C98CD7aDA480BFDF6e43876422fa1Fc1'),
            amount=FVal(withdrawn_amount),
            location_label=user_address,
            notes=f'Withdraw {withdrawn_amount} ECLP-wstETH-wETH from balancer-v2 gauge',
            counterparty=CPT_BALANCER_V2,
            address=string_to_evm_address('0xdf54d2Dd06F8Be3B0c4FfC157bE54EC9cca91F3C'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xBFF0D8cD18d413A0062Fe84Dc901e3aa13917f12']])
def test_balancer_gauge_withdrawal_via_relayer(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
        globaldb: GlobalDBHandler,
) -> None:
    """The relayer sends the pool token to the user after the gauge logs the withdrawal."""
    pool_address = string_to_evm_address('0xFB5e6d0c1DfeD2BA000fBC040Ab8DF3615AC329c')
    gauge_address = string_to_evm_address('0x5b6776cD9c51768Fc915caD7a7e8F5c4a6331131')
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_POOLS, str(arbitrum_one_inquirer.chain_id.value)),
            values=[pool_address],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_GAUGES, str(arbitrum_one_inquirer.chain_id.value)),
            values=[gauge_address],
        )

    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x0ddab09ea0f55d1baf81d676560db3793513b44f25bc50f9837984ab12cab464')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    user_address, timestamp, gas_amount, withdrawn_amount = arbitrum_one_accounts[0], TimestampMS(1736283874000), '0.00000432721', '0.001045799101336564'  # noqa: E501
    relayer_address = string_to_evm_address('0x9B892E515D2Ab8869F17488d64B3b918731cc70d')
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal(gas_amount),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            extra_data=(gauge_data := {'lp_operation': {
                'operation_id': 'log:3',
                'operation_type': 'exit',
                'lp_token': f'eip155:42161/erc20:{gauge_address}',
            }}),
            asset=Asset(f'eip155:42161/erc20:{gauge_address}'),
            amount=FVal(withdrawn_amount),
            location_label=user_address,
            notes=f'Return {withdrawn_amount} B-stETH-Stable-gauge to withdraw from balancer-v2 gauge',  # noqa: E501
            counterparty=CPT_BALANCER_V2,
            address=relayer_address,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_ARBITRUM_ONE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            extra_data=gauge_data,
            asset=Asset(f'eip155:42161/erc20:{pool_address}'),
            amount=FVal(withdrawn_amount),
            location_label=user_address,
            notes=f'Withdraw {withdrawn_amount} B-stETH-Stable from balancer-v2 gauge',
            counterparty=CPT_BALANCER_V2,
            address=relayer_address,
        ),
    ]


@pytest.mark.parametrize('version', [2, 3])
@pytest.mark.parametrize('route', ['deposit', 'withdraw', 'relayed', 'deferred'])
def test_batched_gauge_operations(
        database,
        ethereum_transaction_decoder,
        ethereum_accounts,
        version: int,
        route: str,
) -> None:
    """Equal payments in a multicall must form two independent gauge operations."""
    decoder = ethereum_transaction_decoder.decoders[f'Balancerv{version}']
    owner = ethereum_accounts[0]
    unrelated = make_evm_address()
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(cursor, [tx], relevant_address=owner)
    logs: list[EvmTxReceiptLog] = []

    def emit(address: ChecksumEvmAddress, topic: bytes, *accounts: ChecksumEvmAddress) -> None:
        logs.append(EvmTxReceiptLog(
            log_index=len(logs), address=address, data=(10**18).to_bytes(32),
            topics=[topic, *(address_to_bytes32(account) for account in accounts)],
        ))

    pairs = []
    for i in range(1 if route == 'deferred' else 2):
        pool, gauge = [get_or_create_evm_token(
            userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
            symbol=symbol, name=symbol, decimals=18,
        ) for symbol in (f'BPT{i}', f'Gauge{i}')]
        pairs.append((pool, gauge))

    if route == 'deferred':
        pairs *= 2  # Two withdrawals from the same gauge before either payout.
    for pool, gauge in pairs:
        if route in ('deposit', 'withdraw'):
            emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, unrelated, owner)
        if route == 'deposit':
            emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, owner, gauge.evm_address)
            emit(gauge.evm_address, DEPOSIT_TOPIC_V2, owner)
            emit(gauge.evm_address, ERC20_OR_ERC721_TRANSFER, ZERO_ADDRESS, owner)
        else:
            provider = owner
            if route in ('relayed', 'deferred'):
                assert (provider := tx.to_address) is not None
                emit(gauge.evm_address, ERC20_OR_ERC721_TRANSFER, owner, provider)
            emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, gauge.evm_address, provider)
            emit(gauge.evm_address, WITHDRAW_TOPIC_V2, provider)
            emit(gauge.evm_address, ERC20_OR_ERC721_TRANSFER, provider, ZERO_ADDRESS)
            if route == 'relayed':
                emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, unrelated, owner)
                emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, provider, owner)

    if route == 'deferred':
        assert tx.to_address is not None
        for pool, _ in pairs:
            emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, unrelated, owner)
            emit(pool.evm_address, ERC20_OR_ERC721_TRANSFER, tx.to_address, owner)
    with (
        patch.object(type(decoder), 'pools', {pool.evm_address for pool, _ in pairs}),
        patch.dict(ethereum_transaction_decoder.rules.address_mappings, {
            gauge.evm_address: (decoder._decode_gauge_events,) for _, gauge in pairs
        }),
    ):
        events = ethereum_transaction_decoder.decode_transaction_without_persistence(
            transaction=tx, tx_receipt=EvmTxReceipt(
                tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
                status=True, tx_type=2, logs=logs,
            ),
        )

    grouped = group_liquidity_pool_operations(events, set())
    assert len(events) == 6
    assert len(grouped) == 4
    assert [event.sequence_index for event in events if event.address == unrelated] == [
        log.log_index for log in logs if log.topics[1] == address_to_bytes32(unrelated)
    ]
    assert [
        (event.asset, event.event_type, event.event_subtype, event.counterparty)
        for event in events if event.address == unrelated
    ] == [
        (pool, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, None) for pool, _ in pairs
    ]
    operations = [grouped[i] for i in range(len(events)) if i in grouped]
    for i, (pool, gauge) in enumerate(pairs):
        operation = operations[2 * i]
        assert operation.is_complete
        assert operation is operations[2 * i + 1]
        assert [leg.asset for leg in operation.out_events] == [
            pool if route == 'deposit' else gauge,
        ]
        assert [leg.asset for leg in operation.in_events] == [
            gauge if route == 'deposit' else pool,
        ]


@pytest.mark.parametrize('arbitrum_one_accounts', [[
    '0x1111111111111111111111111111111111111111',
    '0x2222222222222222222222222222222222222222',
]])
def test_balancer_relayed_gauge_withdrawal_provider_checks(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        globaldb: GlobalDBHandler,
) -> None:
    """Relayed gauge decoding must match Withdraw's provider and never shadow direct exits."""
    user_a, user_b = arbitrum_one_accounts
    other_address = string_to_evm_address('0x3333333333333333333333333333333333333333')
    other_withdrawer = string_to_evm_address('0x4444444444444444444444444444444444444444')
    relayer_address = string_to_evm_address('0x9B892E515D2Ab8869F17488d64B3b918731cc70d')
    pool_address = string_to_evm_address('0xFB5e6d0c1DfeD2BA000fBC040Ab8DF3615AC329c')
    gauge_address = string_to_evm_address('0x5b6776cD9c51768Fc915caD7a7e8F5c4a6331131')
    pool_token = get_or_create_evm_token(
        userdb=arbitrum_one_inquirer.database,
        evm_address=pool_address,
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        symbol='B-stETH-Stable',
        name='B-stETH-Stable',
        decimals=18,
    )
    gauge_token = get_or_create_evm_token(
        userdb=arbitrum_one_inquirer.database,
        evm_address=gauge_address,
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        symbol='B-stETH-Stable-gauge',
        name='B-stETH-Stable-gauge',
        decimals=18,
    )
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_POOLS, str(arbitrum_one_inquirer.chain_id.value)),
            values=[pool_address],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V2_GAUGES, str(arbitrum_one_inquirer.chain_id.value)),
            values=[gauge_address],
        )

    base_tools = BaseEvmDecoderTools(
        database=arbitrum_one_inquirer.database,
        evm_inquirer=arbitrum_one_inquirer,
        is_non_conformant_erc721_fn=lambda _: False,
        address_is_exchange_fn=lambda _: None,
    )
    decoder = Balancerv2CommonDecoder(
        evm_inquirer=arbitrum_one_inquirer,
        base_tools=base_tools,
        msg_aggregator=MessagesAggregator(),
    )
    decoder.reload_data()

    def _pad(address: ChecksumEvmAddress) -> bytes:
        return b'\x00' * 12 + bytes.fromhex(address[2:])

    raw_amount = 10 * 10**18
    amount = FVal(10)
    tx_hash = deserialize_evm_tx_hash('0x' + 'aa' * 32)
    tx = EvmTransaction(
        tx_hash=tx_hash,
        chain_id=ChainID.ARBITRUM_ONE,
        timestamp=Timestamp(1736283874),
        block_number=1,
        from_address=user_a,
        to_address=relayer_address,
        value=0,
        gas=0,
        gas_price=0,
        gas_used=0,
        input_data=b'',
        nonce=0,
    )
    timestamp = TimestampMS(1736283874000)

    # Case 1: Tracked user_a sends gauge token to tracked user_b, then user_b withdraws directly.
    # The earlier transfer must not shadow the direct withdrawal.
    transfer_a_to_b = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=gauge_token,
        amount=amount,
        location_label=user_a,
        address=user_b,
    )
    direct_pool_receive = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=pool_token,
        amount=amount,
        location_label=user_b,
        address=gauge_address,
    )
    direct_pool_log = EvmTxReceiptLog(
        log_index=2,
        address=pool_address,
        data=raw_amount.to_bytes(32, 'big'),
        topics=[ERC20_OR_ERC721_TRANSFER, _pad(gauge_address), _pad(user_b)],
    )
    direct_withdraw_log = EvmTxReceiptLog(
        log_index=3,
        address=gauge_address,
        data=raw_amount.to_bytes(32, 'big'),
        topics=[WITHDRAW_TOPIC_V2, _pad(user_b)],
    )
    direct_output = decoder._decode_gauge_events(DecoderContext(
        tx_log=direct_withdraw_log,
        transaction=tx,
        action_items=[],
        all_logs=[direct_pool_log, direct_withdraw_log],
        decoded_events=[transfer_a_to_b, direct_pool_receive],
    ))
    assert transfer_a_to_b.event_type == HistoryEventType.SPEND
    assert transfer_a_to_b.event_subtype == HistoryEventSubType.NONE
    assert transfer_a_to_b.counterparty is None
    assert direct_pool_receive.event_type == HistoryEventType.WITHDRAWAL
    assert direct_pool_receive.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
    assert direct_pool_receive.counterparty == CPT_BALANCER_V2
    assert direct_output.action_items == [ActionItem(
        action='transform',
        from_event_type=HistoryEventType.SPEND,
        from_event_subtype=HistoryEventSubType.NONE,
        asset=gauge_token,
        amount=amount,
        location_label=user_b,
        to_counterparty=CPT_BALANCER_V2,
        to_notes=f'Return {amount} {gauge_token.symbol} to withdraw from {CPT_BALANCER_V2} gauge',
        extra_data={'lp_operation': {
            'operation_id': 'log:3',
            'operation_type': 'exit',
            'lp_token': gauge_token.identifier,
        }},
        paired_events_data=([direct_pool_receive], False),
        to_event_type=HistoryEventType.SPEND,
        to_event_subtype=HistoryEventSubType.RETURN_WRAPPED,
    )]

    # Case 2: Batched tx where user_a transfers gauge token to other_address and an unrelated
    # untracked provider withdraws the same amount from the same gauge.
    unrelated_transfer = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=gauge_token,
        amount=amount,
        location_label=user_a,
        address=other_address,
    )
    unrelated_pool_log = EvmTxReceiptLog(
        log_index=2,
        address=pool_address,
        data=raw_amount.to_bytes(32, 'big'),
        topics=[ERC20_OR_ERC721_TRANSFER, _pad(gauge_address), _pad(other_withdrawer)],
    )
    unrelated_withdraw_log = EvmTxReceiptLog(
        log_index=3,
        address=gauge_address,
        data=raw_amount.to_bytes(32, 'big'),
        topics=[WITHDRAW_TOPIC_V2, _pad(other_withdrawer)],
    )
    unrelated_output = decoder._decode_gauge_events(DecoderContext(
        tx_log=unrelated_withdraw_log,
        transaction=tx,
        action_items=[],
        all_logs=[unrelated_pool_log, unrelated_withdraw_log],
        decoded_events=[unrelated_transfer],
    ))
    assert unrelated_transfer.event_type == HistoryEventType.SPEND
    assert unrelated_transfer.event_subtype == HistoryEventSubType.NONE
    assert unrelated_transfer.counterparty is None
    assert unrelated_output.action_items == []

    # Case 3: Pool-token transfer from the gauge goes to a different recipient than provider.
    relayer_transfer = EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.NONE,
        asset=gauge_token,
        amount=amount,
        location_label=user_a,
        address=relayer_address,
    )
    relayer_withdraw_log = EvmTxReceiptLog(
        log_index=3,
        address=gauge_address,
        data=raw_amount.to_bytes(32, 'big'),
        topics=[WITHDRAW_TOPIC_V2, _pad(relayer_address)],
    )
    mismatched_pool_output = decoder._decode_gauge_events(DecoderContext(
        tx_log=relayer_withdraw_log,
        transaction=tx,
        action_items=[],
        all_logs=[unrelated_pool_log, relayer_withdraw_log],
        decoded_events=[relayer_transfer],
    ))
    assert relayer_transfer.event_type == HistoryEventType.SPEND
    assert relayer_transfer.event_subtype == HistoryEventSubType.NONE
    assert relayer_transfer.counterparty is None
    assert mismatched_pool_output.action_items == []


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x9531C059098e3d194fF87FebB587aB07B30B1306']])
def test_balancer_v2_swap_token_to_native(
        gnosis_inquirer,
        gnosis_accounts,
        allow_gnosis_etherscan,
):
    """This tests a swap from a token to the native token where there are also two swap tx_logs.
    So the tokens are swapped/unwrapped as follows (GIV -> GNO -> WXDAI -> xDAI).
    """
    tx_hash = deserialize_evm_tx_hash('0x014d174e4f479e9712f877b0fd7db5011d6669cf7843700384da1997410312cf')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=gnosis_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1717171565000)),
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_XDAI,
        amount=FVal('0.000221913136376337'),
        location_label=(user_address := gnosis_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_subtype=HistoryEventSubType.SPEND,
        asset=Asset('eip155:100/erc20:0x4f4F9b8D5B4d0Dc10506e5551B0513B61fD59e75'),
        amount=FVal(spend_amount := '100'),
        location_label=user_address,
        notes=f'Swap {spend_amount} GIV in Balancer v2',
        counterparty=CPT_BALANCER_V2,
        address=VAULT_ADDRESS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_XDAI,
        amount=FVal(receive_amount := '1.154255223159359515'),
        location_label=user_address,
        notes=f'Receive {receive_amount} XDAI as the result of a swap in Balancer v2',
        counterparty=CPT_BALANCER_V2,
        address=VAULT_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V2]])
@pytest.mark.parametrize('gnosis_accounts', [['0x6d983700980dd4b559ab8e932d1f1D96Bf677248']])
def test_balancer_v2_swap_repeated_pair_netted_transfers(gnosis_inquirer, gnosis_accounts, load_global_caches, allow_gnosis_etherscan):  # noqa: E501
    """Regression for a batch swap with repeated pairs and netted transfer events."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=gnosis_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x47321dcb43441dfb6295a9e34a2591fba26a15e557977e4d92460a3205f71459')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1772032425000)),
            location=LOCATION_GNOSIS,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_XDAI,
            amount=FVal('0.00200243768173547'),
            location_label=(user_address := gnosis_accounts[0]),
            counterparty=CPT_GAS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_subtype=HistoryEventSubType.SPEND,
            asset=Asset('eip155:100/erc20:0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d'),
            amount=FVal(spend_amount := '57.062317629971433046'),
            location_label=user_address,
            notes=f'Swap {spend_amount} WXDAI in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ), EvmSwapEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_GNOSIS,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=Asset('eip155:100/erc20:0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1'),
            amount=FVal(receive_amount := '0.028538349974533588'),
            location_label=user_address,
            notes=f'Receive {receive_amount} WETH as the result of a swap in Balancer v2',
            counterparty=CPT_BALANCER_V2,
            address=VAULT_ADDRESS,
        ),
    ]


def test_balancer_v2_multiple_operations(ethereum_transaction_decoder) -> None:
    """Equal Vault deltas and repeated BPT transfers must each be consumed only once."""
    decoder = ethereum_transaction_decoder.decoders['Balancerv2']
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    owner = tx.from_address
    usdc = A_USDC.resolve_to_evm_token().evm_address
    events = [make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=owner, asset=A_DAI,
        event_type=HistoryEventType.RECEIVE, address=VAULT_ADDRESS,
    ), make_ethereum_event(
        index=1, tx_ref=tx.tx_hash, location_label=owner, asset=A_USDC,
        event_type=HistoryEventType.SPEND, address=VAULT_ADDRESS,
    ), make_ethereum_event(
        index=2, tx_ref=tx.tx_hash, location_label=owner, asset=A_WETH,
        event_type=HistoryEventType.RECEIVE, address=ZERO_ADDRESS,
    )]
    events[1].amount = FVal(2)
    logs: list[EvmTxReceiptLog] = []
    groups = []
    for is_exit in (False, True):
        for lp in (A_BAL, A_DAI, A_BAL):
            pool = lp.resolve_to_evm_token().evm_address
            pool_id = bytes.fromhex(pool[2:]) + bytes(12)
            delta = -10**6 if is_exit else 10**6
            log = EvmTxReceiptLog(
                log_index=len(logs) * 4 + 6,
                address=VAULT_ADDRESS,
                topics=[
                    POOL_BALANCE_CHANGED_TOPIC, pool_id,
                    bytes.fromhex(owner[2:]).rjust(32, b'\x00'),
                ],
                data=encode(
                    ['address[]', 'int256[]', 'uint256[]'],
                    [[usdc, usdc], [delta, delta], [0, 0]],
                ),
            )
            logs.append(log)
            shares = make_ethereum_event(
                index=len(events), tx_ref=tx.tx_hash, location_label=owner, asset=lp,
                event_type=HistoryEventType.SPEND if is_exit else HistoryEventType.RECEIVE,
                address=ZERO_ADDRESS,
            )
            shares.extra_data = {'preserved': True}
            transfers = [make_ethereum_event(
                index=len(events) + idx, tx_ref=tx.tx_hash, location_label=owner, asset=A_USDC,
                event_type=HistoryEventType.RECEIVE if is_exit else HistoryEventType.SPEND,
                address=VAULT_ADDRESS,
            ) for idx in (1, 2)]
            events.extend([*transfers, shares] if is_exit else [shares, *transfers])
            groups.append((shares, transfers, {
                'pool_address': pool,
                'pool_id': f'0x{pool_id.hex()}',
                'lp_token': lp.identifier,
                'operation_type': 'exit' if is_exit else 'join',
                'operation_id': f'log:{log.log_index}',
            }))

    for log in logs:
        previous = [
            (event, event.sequence_index) for event in events
            if 'lp_operation' in (event.extra_data or {})
        ]
        decoder.decode_vault_events(DecoderContext(
            tx_log=log, transaction=tx, action_items=[], all_logs=logs, decoded_events=events,
        ))
        assert all(event.sequence_index == index for event, index in previous)

    assert all(event.extra_data is None for event in events[:3])
    for shares, transfers, operation in groups:
        assert shares.extra_data == {'preserved': True, 'lp_operation': operation}
        assert all(event.extra_data == {'lp_operation': operation} for event in transfers)
        is_exit = operation['operation_type'] == 'exit'
        ordered = [shares, *transfers] if is_exit else [*transfers, shares]
        assert [event.sequence_index for event in ordered] == list(range(
            ordered[0].sequence_index, ordered[0].sequence_index + 3,
        ))
        assert [event.event_subtype for event in ordered] == ([
            HistoryEventSubType.RETURN_WRAPPED,
            HistoryEventSubType.REDEEM_WRAPPED,
            HistoryEventSubType.REDEEM_WRAPPED,
        ] if is_exit else [
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            HistoryEventSubType.RECEIVE_WRAPPED,
        ])


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_balancer_v2_multi_asset_exit_optimism(
        database,
        optimism_inquirer,
        optimism_transactions,
) -> None:
    """The owner of the exit also spends wstETH in a transaction sent by somebody else."""
    from rotkehlchen.chain.evm.accounting.structures import TxAccountingTreatment
    from rotkehlchen.constants.assets import A_EUR
    from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, run_cost_basis
    from rotkehlchen.types import CostBasisMethod

    tx_hash = deserialize_evm_tx_hash('0x08001487081e882e98f5f01b5fc9276bd21a6a1ee89e9ced0c1d750366852a9d')  # noqa: E501
    with database.conn.read_ctx() as cursor:
        tx, receipt = optimism_transactions.get_or_create_transaction(
            cursor=cursor, tx_hash=tx_hash, relevant_address=None,
        )
    with database.user_write() as cursor:
        database.add_blockchain_accounts(cursor, [
            BlockchainAccountData(SupportedBlockchain.OPTIMISM, owner := tx.from_address),
        ])

    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer, tx_hash=tx_hash, transactions=optimism_transactions,
    )
    pool = '0x5F8893506Ddc4C271837187d14A9C87964a074Dc'
    lp_token = f'eip155:10/erc20:{pool}'
    pool_log, = [
        log for log in receipt.logs if log.address == VAULT_ADDRESS and
        log.topics[0] == POOL_BALANCE_CHANGED_TOPIC and
        log.topics[1][:20] == bytes.fromhex(pool[2:])
    ]
    lp_data = {'lp_operation': {
        'pool_address': pool,
        'pool_id': f'0x{pool_log.topics[1].hex()}',
        'lp_token': lp_token,
        'operation_type': 'exit',
        'operation_id': f'log:{pool_log.log_index}',
    }}
    gas, burn, *payouts = events
    assert tx.l1_fee is not None
    assert gas == EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(tx.timestamp * 1000)),
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=from_wei(FVal(tx.gas_price * tx.gas_used + tx.l1_fee)),
        location_label=owner,
        counterparty=CPT_GAS,
    )
    assert burn == EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=Asset(lp_token),
        amount=FVal('0.202344056915967066'),
        location_label=owner,
        counterparty=CPT_BALANCER_V2,
        notes='Return 0.202344056915967066 bpt-ethtri to a Balancer v2 pool',
        address=ZERO_ADDRESS,
        extra_data=lp_data,
    )
    assert payouts == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=index,
        timestamp=timestamp,
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset(f'eip155:10/erc20:{address}'),
        amount=FVal(amount),
        location_label=owner,
        counterparty=CPT_BALANCER_V2,
        notes=f'Receive {amount} {symbol} after removing liquidity from a Balancer v2 pool',
        address=VAULT_ADDRESS,
        extra_data=lp_data,
    ) for index, (address, amount, symbol) in enumerate((
        ('0x1F32b1c2345538c0c6f582fCB022739c4A194Ebb', '0.01661801596818251', 'wstETH'),
        ('0x484c2D6e3cDd945a8B2DF735e079178C1036578c', '0.028407083337401437', 'sfrxETH'),
        ('0x9Bcef72be871e61ED4fBbc7630889beE758eb81D', '0.138851419135030181', 'rETH'),
    ), start=2)]

    later_events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=deserialize_evm_tx_hash('0x7bd2413e98b74e5a1e528d8e01e36f546ba87041f0b4e6ecf614adaaa54f9bee'),
        transactions=optimism_transactions,
        relevant_address=owner,
    )
    spend, = [event for event in later_events if event.asset == payouts[0].asset and
              event.event_subtype != HistoryEventSubType.APPROVE]
    assert spend.location_label == owner
    assert spend.event_type == HistoryEventType.SPEND
    assert spend.amount == FVal('0.016674855626718974')
    assert spend.amount == FVal('0.000056839658536464') + payouts[0].amount

    # Pass decoded legs (already persisted by get_decoded_events_of_transaction) through cost
    # basis with controlled prices (FIFO, EUR, include_crypto2crypto=False, gas excluded).
    with database.user_write() as cursor:
        cursor.execute(
            'DELETE FROM history_events WHERE identifier IN ('
            'SELECT identifier FROM chain_events_info WHERE counterparty=?)',
            (CPT_GAS,),
        )
    add_accounting_rule(
        database=database,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        accounting_treatment=TxAccountingTreatment.SWAP,
    )
    add_accounting_rule(
        database=database,
        event_type=spend.event_type,
        event_subtype=spend.event_subtype,
        counterparty=spend.counterparty,
        taxable=True,
        count_cost_basis_pnl=True,
        count_entire_amount_spend=True,
    )
    seed_ts = Timestamp(tx.timestamp - 3600)
    seed_bpt = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS(seed_ts * 1000),
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=burn.asset,
        amount=burn.amount,
        location_label=owner,
    )
    seed_dust = EvmEvent(
        tx_ref=make_evm_tx_hash(),
        sequence_index=0,
        timestamp=TimestampMS((seed_ts - 60) * 1000),
        location=LOCATION_OPTIMISM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=payouts[0].asset,
        amount=FVal('0.000056839658536464'),
        location_label=owner,
    )
    spend_ts = Timestamp(spend.timestamp // 1000)
    run_cost_basis(
        database=database,
        events=[seed_dust, seed_bpt],
        method=CostBasisMethod.FIFO,
        main_currency=A_EUR,
        include_crypto2crypto=False,
        include_gas_costs=False,
        taxfree_after_period=-1,
        price_map={
            (seed_dust.asset, Timestamp(seed_ts - 60)): FVal(1) / seed_dust.amount,
            (burn.asset, seed_ts): FVal(450) / burn.amount,
            (burn.asset, Timestamp(tx.timestamp)): FVal(600) / burn.amount,
            (payouts[0].asset, Timestamp(tx.timestamp)): FVal(100) / payouts[0].amount,
            (payouts[1].asset, Timestamp(tx.timestamp)): FVal(200) / payouts[1].amount,
            (payouts[2].asset, Timestamp(tx.timestamp)): FVal(300) / payouts[2].amount,
            (spend.asset, spend_ts): FVal(5000),
        },
    )
    with database.conn.read_ctx() as cursor:
        rows = {
            (row[0], row[1]): (row[2], row[3])
            for row in cursor.execute(
                'SELECT asset, direction, basis_per_unit, realized_pnl FROM event_cost_basis '
                'WHERE timestamp >= ?',
                (timestamp,),
            )
        }
    for payout, expected_total in zip(payouts, (100, 200, 300), strict=True):
        basis_per_unit = FVal(rows[payout.asset.identifier, 'receive'][0])
        assert basis_per_unit * payout.amount == FVal(expected_total)
    assert FVal(rows[spend.asset.identifier, 'spend'][1]) == FVal(-101)


def test_balancer_v2_missing_payout(ethereum_transaction_decoder) -> None:
    decoder = ethereum_transaction_decoder.decoders['Balancerv2']
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    pool = A_BAL.resolve_to_evm_token().evm_address
    log = EvmTxReceiptLog(
        log_index=3, address=VAULT_ADDRESS,
        topics=[
            POOL_BALANCE_CHANGED_TOPIC, bytes.fromhex(pool[2:]) + bytes(12),
            bytes.fromhex(tx.from_address[2:]).rjust(32, bytes(1)),
        ],
        data=encode(
            ['address[]', 'int256[]', 'uint256[]'],
            [[asset.resolve_to_evm_token().evm_address for asset in (A_DAI, A_USDC)],
             [-10**18, -10**6], [0, 0]],
        ),
    )
    events = [make_ethereum_event(
        index=0, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_BAL,
        event_type=HistoryEventType.SPEND, address=ZERO_ADDRESS,
    ), make_ethereum_event(
        index=1, tx_ref=tx.tx_hash, location_label=tx.from_address, asset=A_DAI,
        event_type=HistoryEventType.RECEIVE, address=VAULT_ADDRESS,
    )]
    decoder.decode_vault_events(DecoderContext(
        tx_log=log, transaction=tx, action_items=[], all_logs=[log], decoded_events=events,
    ))
    for event in events:
        assert event.extra_data is not None
        assert event.extra_data['lp_operation']['incomplete'] is True
