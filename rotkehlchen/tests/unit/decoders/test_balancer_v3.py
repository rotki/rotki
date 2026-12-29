from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from eth_abi import encode as encode_abi

from rotkehlchen.accounting.cost_basis.liquidity_pools import group_liquidity_pool_operations
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import DEPOSIT_TOPIC, WITHDRAW_TOPIC_V3, ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BALANCER_V3
from rotkehlchen.chain.evm.decoding.balancer.snapshot import ensure_balancer_snapshot
from rotkehlchen.chain.evm.decoding.balancer.v3.constants import (
    BUFFER_UNWRAP_TOPIC,
    BUFFER_WRAP_TOPIC,
    LIQUIDITY_ADDED_TOPIC,
    LIQUIDITY_REMOVED_TOPIC,
    VAULT_ADDRESS,
)
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_USDC, A_XDAI
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BASE,
    LOCATION_ETHEREUM,
    LOCATION_GNOSIS,
)
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.decoders import patch_decoder_should_update_protocol_caches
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
    ChecksumEvmAddress,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.node_inquirer import ArbitrumOneInquirer
    from rotkehlchen.chain.base.node_inquirer import BaseInquirer
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.gnosis.node_inquirer import GnosisInquirer
    from rotkehlchen.globaldb.handler import GlobalDBHandler


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x18B5602e067e8D21A077B81914a48f84Fe82Be82']])
def test_add_liquidity_imbalanced(ethereum_inquirer: EthereumInquirer, ethereum_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0xbc89bf067bc7ca7cff308538c90401fce967bbfeb11c588454011ff5e1aa21a9')  # noqa: E501
    with (
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses',
            return_value={pool := string_to_evm_address('0xF2d8ad2984aA8050dD1CA1e74b862b165f7a622A')},  # noqa: E501
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value={
                'chain_id': ethereum_inquirer.chain_id.value,
                'version': 3,
                'block': 23_000_000,
                'pools': [{
                    'address': pool,
                    'name': 'Rezerve Lido Blackhole',
                    'symbol': 'wstETHR',
                    'decimals': 18,
                    'tokens': [
                        '0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0',
                        '0xb4444468e444f89e1c2CAc2F1D3ee7e336cBD1f5',
                    ],
                    'gauges': [],
                }],
            },
        ),
    ):
        assert ensure_balancer_snapshot(ethereum_inquirer, version=3) is True
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=ethereum_inquirer,
        tx_hash=tx_hash,
        load_global_caches=[CPT_BALANCER_V3],
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755582935000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.00004983752005185')),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=Asset('eip155:1/erc20:0xb4444468e444f89e1c2CAc2F1D3ee7e336cBD1f5'),
        amount=(rzr_amount := FVal('5.202232006059568136')),
        location_label=user_address,
        notes=f'Deposit {rzr_amount} RZR to a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset('eip155:1/erc20:0xF2d8ad2984aA8050dD1CA1e74b862b165f7a622A'),
        amount=(pool_amount := FVal('0.984172588667883394')),
        location_label=user_address,
        notes=f'Receive {pool_amount} wstETHR from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V3]])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x8F747d43b6bFE7A1AC2aCf63B4d6B255Eb3c7383']])
def test_gauge_claim_rewards_arbitrum(
        arbitrum_one_inquirer: ArbitrumOneInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
        globaldb: GlobalDBHandler,
) -> None:
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V3_GAUGES, str(arbitrum_one_inquirer.chain_id.value)),
            values=['0xEF2A09B9C4679Ca642C9211d54E9E361E77B2C09'],
        )

    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xbcdb4f97d661e746f478ccc3ca6c8ef7f174cff820f6d0c47e2a40d0d9be8365')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1753518245000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.00000148867')),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        asset=Asset('eip155:42161/erc20:0x0c06cCF38114ddfc35e07427B9424adcca9F44F8'),
        amount=(reward_amount := FVal('24.828703036032904366')),
        location_label=user_address,
        notes=f'Claim {reward_amount} EURe from a balancer-v3 gauge',
        counterparty=CPT_BALANCER_V3,
        address=string_to_evm_address('0xEF2A09B9C4679Ca642C9211d54E9E361E77B2C09'),
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xF8E85fD6A2a73A5d2CC9df4209Ac0C1dc16E15a4']])
def test_add_liquidity_proportionally(arbitrum_one_inquirer: ArbitrumOneInquirer, arbitrum_one_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0x0ea5100f442d6a998af7c91226d9d5685acbc628e7c838703d30c5b3002cec6c')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=arbitrum_one_inquirer, tx_hash=tx_hash)  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1754617078000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000003302741162')),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=20,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:42161/erc20:0xba5DdD1f9d7F570dc94a51479a000E3BCE967196'),
        amount=(FVal('115792089237316195423570985008687907853269984665640564039457.528612700754425203')),
        location_label=user_address,
        address=string_to_evm_address('0x000000000022D473030F116dDEE9F6B43aC78BA3'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=21,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_ETH,
        amount=(eth_amount := FVal('0.004580101204116616')),
        location_label=user_address,
        notes=f'Deposit {eth_amount} ETH to a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=string_to_evm_address('0xEAedc32a51c510d35ebC11088fD5fF2b47aACF2E'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=22,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=Asset('eip155:42161/erc20:0xba5DdD1f9d7F570dc94a51479a000E3BCE967196'),
        amount=(aave_amount := FVal('0.055395212375214732')),
        location_label=user_address,
        notes=f'Deposit {aave_amount} AAVE to a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=23,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset('eip155:42161/erc20:0x5Ea58d57952b028c40Bd200E5AFF20FC4b590f51'),
        amount=(pool_amount := FVal('0.012845932155320774')),
        location_label=user_address,
        notes=f'Receive {pool_amount} reCLAMM-AAVE-WETH from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0xDDA0E94955C637E30052CB28e73ce04C265f328b']])
def test_remove_liquidity_imbalanced(base_inquirer: BaseInquirer, base_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0x8c6721fe24583cc69a64aa656e2c2235c3a8631ae6d4573807e24cb7ed7ec342')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755641555000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000001874470426444')),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=9,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:8453/erc20:0x88C044Fb203b58B12252Be7242926b1eEB113b4A'),
        amount=(pool_amount := FVal('1904.78294817015615997')),
        location_label=user_address,
        address=string_to_evm_address('0x3f170631ed9821Ca51A59D996aB095162438DC10'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=11,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:8453/erc20:0x88C044Fb203b58B12252Be7242926b1eEB113b4A'),
        amount=ZERO,
        location_label=user_address,
        address=string_to_evm_address('0x3f170631ed9821Ca51A59D996aB095162438DC10'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=12,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=Asset('eip155:8453/erc20:0x88C044Fb203b58B12252Be7242926b1eEB113b4A'),
        amount=pool_amount,
        location_label=user_address,
        notes=f'Return {pool_amount} WETH-USDC to a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=13,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
        amount=(usdc_amount := FVal('1894.120179')),
        location_label=user_address,
        notes=f'Withdraw {usdc_amount} USDC from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('gnosis_accounts', [['0x4B5Bed4b42a629Fd6bFF77e6e4444A071f404862']])
def test_remove_liquidity_proportionally(gnosis_inquirer: GnosisInquirer, gnosis_accounts: list[ChecksumEvmAddress], allow_gnosis_etherscan: None) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0x6dc9174eb7a4cf8c39bc65b5166359c1de6da8e19c160d896bf4db588496e82a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=gnosis_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1754669850000)),
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_XDAI,
        amount=(FVal('0.00000003232853047')),
        location_label=(user_address := gnosis_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=7,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:100/erc20:0xca13F615035965Ca6E9103a620B4Ce0157324F71'),
        amount=(approval_amount := FVal('0.153384732332713085')),
        location_label=user_address,
        address=string_to_evm_address('0x4eff2d77D9fFbAeFB4b141A3e494c085b3FF4Cb5'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=9,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:100/erc20:0xca13F615035965Ca6E9103a620B4Ce0157324F71'),
        amount=ZERO,
        location_label=user_address,
        address=string_to_evm_address('0x4eff2d77D9fFbAeFB4b141A3e494c085b3FF4Cb5'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=10,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=Asset('eip155:100/erc20:0xca13F615035965Ca6E9103a620B4Ce0157324F71'),
        amount=approval_amount,
        location_label=user_address,
        notes=f'Return {approval_amount} 40WBTC-10WETH-50USDT to a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=11,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset('eip155:100/erc20:0x4ECaBa5870353805a9F068101A40E0f32ed605C6'),
        amount=(usdt_amount := FVal('48.15311')),
        location_label=user_address,
        notes=f'Withdraw {usdt_amount} USDT from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=12,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset('eip155:100/erc20:0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1'),
        amount=(weth_amount := FVal('0.002428675787440334')),
        location_label=user_address,
        notes=f'Withdraw {weth_amount} WETH from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=13,
        timestamp=timestamp,
        location=LOCATION_GNOSIS,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset('eip155:100/erc20:0x8e5bBbb09Ed1ebdE8674Cda39A0c169401db4252'),
        amount=(wbtc_amount := FVal('0.000328')),
        location_label=user_address,
        notes=f'Withdraw {wbtc_amount} WBTC from a Balancer v3 pool',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x5aA57B34DaaDB76ea486157B3D4472C4DF536C82']])
def test_swap_via_batch_router(base_inquirer: BaseInquirer, base_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0xbffb6bd2994f90676be45db667203317f0f70afb4eaa3832271e02e8dffb8101')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755679029000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000007558210030013')),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        location=LOCATION_BASE,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=timestamp,
        asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
        amount=(out_amount := FVal('6.53544')),
        location_label=user_address,
        notes=f'Swap {out_amount} USDC in Balancer v3',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        location=LOCATION_BASE,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=timestamp,
        asset=A_ETH,
        amount=(in_amount := FVal('0.001549083846430882')),
        location_label=user_address,
        notes=f'Receive {in_amount} ETH as the result of a swap in Balancer v3',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xD17AE94E595c3987c277114AEcb377e89450Bc07']])
def test_swap(ethereum_inquirer: EthereumInquirer, ethereum_accounts: list[ChecksumEvmAddress]) -> None:  # noqa: E501
    tx_hash = deserialize_evm_tx_hash('0x3dabc20af2bc5bf72c42fd1e915578f789189c2f09ec8049c4a6e3a2921b1baf')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755614699000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.0013000257121251')),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        location=LOCATION_ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        timestamp=timestamp,
        asset=Asset('eip155:1/erc20:0x7Bc3485026Ac48b6cf9BaF0A377477Fff5703Af8'),
        amount=(out_amount := FVal('217')),
        location_label=user_address,
        notes=f'Swap {out_amount} waEthUSDT in Balancer v3',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        location=LOCATION_ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        timestamp=timestamp,
        asset=Asset('eip155:1/erc20:0xD4fa2D31b7968E448877f69A96DE69f5de8cD23E'),
        amount=(in_amount := FVal('215.913782')),
        location_label=user_address,
        notes=f'Receive {in_amount} waEthUSDC as the result of a swap in Balancer v3',
        counterparty=CPT_BALANCER_V3,
        address=VAULT_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V3]])
@pytest.mark.parametrize('ethereum_accounts', [['0x719a143654a0C4621F49FA77077800ef3F5C3b40']])
def test_gauge_deposit(ethereum_manager, ethereum_accounts: list[ChecksumEvmAddress]) -> None:
    pool = string_to_evm_address('0x57c23c58B1D8C3292c15BEcF07c62C5c52457A42')
    gauge = string_to_evm_address('0x70A1c01902DAb7a45dcA1098Ca76A8314dd8aDbA')
    tx_hash = deserialize_evm_tx_hash('0x50ce5d69c6856fe4501b537b81cddea6327d3082a908e587775a6356a31ab6c8')  # noqa: E501
    ethereum_manager.transactions.get_or_query_transaction_receipt(tx_hash=tx_hash)
    with (
        ExitStack() as stack,
        patch(
            'rotkehlchen.chain.evm.decoding.decoder.balancer_snapshot_addresses',
            return_value={pool: 3, gauge: 3},
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses',
            return_value={pool, gauge},
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value={
                'chain_id': ethereum_manager.node_inquirer.chain_id.value,
                'version': 3,
                'block': 23_000_000,
                'pools': [{
                    'address': pool,
                    'name': 'Balancer osETH-waWETH',
                    'symbol': 'osETH-waWETH',
                    'decimals': 18,
                    'tokens': [
                        '0x0bfc9d54Fc184518A81162F8fB99c2eACa081202',
                        '0xf1C9acDc66974dFB6dEcB12aA385b9cD01190E38',
                    ],
                    'gauges': [gauge],
                }],
            },
        ) as request,
    ):
        patch_decoder_should_update_protocol_caches(stack)
        events = ethereum_manager.transactions_decoder.decode_and_get_transaction_hashes(
            tx_hashes=[tx_hash],
            ignore_cache=True,
        )
        request.assert_called_once()

    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1755709055000)),
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000616747733174853'),
        location_label=(user_address := ethereum_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        extra_data=(gauge_data := {'lp_operation': {
            'operation_id': 'log:760',
            'operation_type': 'join',
            'lp_token': 'eip155:1/erc20:0x70A1c01902DAb7a45dcA1098Ca76A8314dd8aDbA',
        }}),
        asset=Asset('eip155:1/erc20:0x57c23c58B1D8C3292c15BEcF07c62C5c52457A42'),
        amount=FVal(deposit_amount := '0.016912211753057734'),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} osETH-waWETH into balancer-v3 gauge',
        counterparty=CPT_BALANCER_V3,
        address=string_to_evm_address('0x70A1c01902DAb7a45dcA1098Ca76A8314dd8aDbA'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ETHEREUM,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        extra_data=gauge_data,
        asset=Asset('eip155:1/erc20:0x70A1c01902DAb7a45dcA1098Ca76A8314dd8aDbA'),
        amount=FVal(receive_amount := '0.016912211753057734'),
        location_label=user_address,
        notes=f'Receive {receive_amount} osETH-waWETH-gauge after depositing in balancer-v3 gauge',
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('load_global_caches', [[CPT_BALANCER_V3]])
@pytest.mark.parametrize('base_accounts', [['0x9EE4d24dB1104bDF818391efCB8CCBa8Ff206159']])
def test_gauge_withdrawal(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
        load_global_caches: list[str],
        globaldb: GlobalDBHandler,
):
    with globaldb.conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V3_POOLS, str(base_inquirer.chain_id.value)),
            values=['0x7AB124EC4029316c2A42F713828ddf2a192B36db'],
        )
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.BALANCER_V3_GAUGES, str(base_inquirer.chain_id.value)),
            values=['0x70DB188E5953f67a4B16979a2ceA26248b315401'],
        )
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=base_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xd00e99e4e26704e5207b7b322424fb7ee625b850726f599ddd4100a86844ecfb')),  # noqa: E501
        load_global_caches=load_global_caches,
    )
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1756113395000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000000713702598843'),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        extra_data=(gauge_data := {'lp_operation': {
            'operation_id': 'log:787',
            'operation_type': 'exit',
            'lp_token': 'eip155:8453/erc20:0x70DB188E5953f67a4B16979a2ceA26248b315401',
        }}),
        asset=Asset('eip155:8453/erc20:0x70DB188E5953f67a4B16979a2ceA26248b315401'),
        amount=FVal(return_amount := '7.452356019321253694'),
        location_label=user_address,
        notes=f'Return {return_amount} Aave USDC-Aave GHO-gauge to withdraw from balancer-v3 gauge',  # noqa: E501
        counterparty=CPT_BALANCER_V3,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        extra_data=gauge_data,
        asset=Asset('eip155:8453/erc20:0x7AB124EC4029316c2A42F713828ddf2a192B36db'),
        amount=FVal(receive_amount := '7.452356019321253694'),
        location_label=user_address,
        notes=f'Withdraw {receive_amount} Aave USDC-Aave GHO from balancer-v3 gauge',
        counterparty=CPT_BALANCER_V3,
        address=string_to_evm_address('0x70DB188E5953f67a4B16979a2ceA26248b315401'),
    )]


@pytest.mark.parametrize('join', [True, False])
@pytest.mark.parametrize('mismatch', [
    None, 'vault', 'shares', 'owner', 'recipient', 'token', 'direction', 'short',
    'amount', 'duplicate', 'missing', 'ambiguous', 'crossed', 'internal', 'unconfirmed',
    'late_wrapper', 'unrelated_transfer', 'other_buffer', 'other_liquidity', 'empty_wrapper',
])
def test_buffered_liquidity(
        database,
        ethereum_transaction_decoder,
        ethereum_accounts,
        join: bool,
        mismatch: str | None,
) -> None:
    """The pool sees wrapper shares while the wallet pays or receives the underlying."""
    decoder = ethereum_transaction_decoder.decoders['Balancerv3']
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    owner = ethereum_accounts[0]
    user_word = address_to_bytes32(owner)
    vault_word = address_to_bytes32(VAULT_ADDRESS)
    other = address_to_bytes32(make_evm_address())
    pool, wrapper = [get_or_create_evm_token(
        userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
        symbol=symbol, name=symbol, decimals=18,
    ) for symbol in ('TestPool', 'TestVault')]
    token = A_USDC.resolve_to_evm_token()
    liquidity = EvmTxReceiptLog(
        log_index=5, address=VAULT_ADDRESS,
        topics=[
            LIQUIDITY_ADDED_TOPIC if join else LIQUIDITY_REMOVED_TOPIC,
            address_to_bytes32(pool.evm_address),
            other if mismatch == 'owner' else user_word, bytes(32),
        ],
        data=encode_abi(
            ['uint256', 'uint256[]', 'uint256[]'],
            [10**20, [shares := 4 * 10**18, 10**18], [0, 0]],
        ),
    )
    underlying = 5_250_000
    amounts = [underlying + int(mismatch == 'amount'), shares + int(mismatch == 'shares')]
    buffer = EvmTxReceiptLog(
        log_index=4 if join else 9,
        address=make_evm_address() if mismatch == 'vault' else VAULT_ADDRESS,
        topics=[
            BUFFER_WRAP_TOPIC if join != (mismatch == 'direction') else BUFFER_UNWRAP_TOPIC,
            address_to_bytes32(wrapper.evm_address),
        ],
        data=b'' if mismatch == 'short' else encode_abi(
            ['uint256', 'uint256', 'bytes32'],
            [*(amounts if join else reversed(amounts)), bytes(32)],
        ),
    )
    transfer = EvmTxReceiptLog(
        log_index=1 if join else 10,
        address=make_evm_address() if mismatch == 'token' else token.evm_address,
        topics=[ERC20_OR_ERC721_TRANSFER, *(
            (user_word, vault_word) if join else (vault_word, user_word)
        )], data=underlying.to_bytes(32),
    )
    if mismatch == 'recipient':
        transfer.topics[1 if join else 2] = other
    # The vault rebalances the wrapper for a different amount than the user's transfer.
    internal = EvmTxReceiptLog(
        log_index=2 if join else 7,
        address=token.evm_address,
        topics=[ERC20_OR_ERC721_TRANSFER, *(
            (vault_word, address_to_bytes32(wrapper.evm_address)) if join else (other, vault_word)
        )],
        data=(underlying - 10 + int(mismatch == 'internal')).to_bytes(32),
    )
    movement = EvmTxReceiptLog(
        log_index=3 if join else 8,
        address=wrapper.evm_address,
        topics=[DEPOSIT_TOPIC, vault_word, vault_word] if join else [
            WITHDRAW_TOPIC_V3, vault_word, vault_word, vault_word,
        ],
        data=encode_abi(['uint256', 'uint256'], [underlying - 10, shares - 10**12]),
    )
    logs = (
        [transfer, internal, movement, buffer, liquidity] if join else
        [liquidity, internal, movement, buffer, transfer]
    )
    if mismatch == 'duplicate':
        logs.insert(1, buffer)
    elif mismatch == 'crossed':
        logs.insert(4 if join else 1, EvmTxReceiptLog(
            log_index=4 if join else 6, address=VAULT_ADDRESS,
            topics=liquidity.topics, data=liquidity.data,
        ))
    elif mismatch == 'ambiguous':
        logs.append(EvmTxReceiptLog(
            log_index=8, address=token.evm_address, data=transfer.data,
            topics=[ERC20_OR_ERC721_TRANSFER, *(
                (user_word, other) if join else (other, user_word)
            )],
        ))
    elif mismatch == 'empty_wrapper':
        internal.data = bytes(32)
        movement.data = bytes(64)
    elif mismatch == 'late_wrapper':
        movement.log_index = 12
        logs.remove(movement)
        logs.append(movement)
    elif mismatch == 'unrelated_transfer':
        internal.log_index = 12
        logs.remove(internal)
        logs.append(internal)
    elif mismatch == 'other_buffer':
        if join:
            transfer.log_index = 0
        internal.log_index -= 1
        movement.log_index -= 1
        logs.insert(3, EvmTxReceiptLog(
            log_index=buffer.log_index - 1, address=VAULT_ADDRESS,
            topics=[buffer.topics[0], other], data=buffer.data,
        ))
    elif mismatch == 'other_liquidity':
        transfer.log_index = 0 if join else 12
        logs.insert(1 if join else 4, EvmTxReceiptLog(
            log_index=1 if join else 11, address=VAULT_ADDRESS,
            topics=liquidity.topics, data=liquidity.data,
        ))
    elif mismatch == 'missing':
        logs.remove(transfer)
    elif mismatch == 'unconfirmed':
        logs.remove(movement)

    events = [make_ethereum_event(
        index=3, tx_ref=tx.tx_hash, location_label=owner, asset=pool, address=ZERO_ADDRESS,
        event_type=HistoryEventType.RECEIVE if join else HistoryEventType.SPEND,
    )]
    if join:
        events.insert(0, spend := make_ethereum_event(
            index=1, tx_ref=tx.tx_hash, location_label=owner, asset=token, address=VAULT_ADDRESS,
            event_type=HistoryEventType.SPEND,
        ))
        spend.amount = FVal('5.25')
    dai = A_DAI.resolve_to_evm_token()
    with patch.object(decoder.node_inquirer, 'call_contract', side_effect=[
        [wrapper.evm_address, dai.evm_address],
    ]) as query:
        result = decoder._decode_liquidity_event(DecoderContext(
            tx_log=liquidity, all_logs=logs, decoded_events=events,
            transaction=tx, action_items=[],
        ))

    assert result.matched_counterparty == CPT_BALANCER_V3
    assert any(item.asset == dai for item in result.action_items)
    if mismatch is not None:
        assert all(item.asset != token for item in result.action_items)
        if join:
            assert spend.event_type == HistoryEventType.SPEND
            assert spend.event_subtype == HistoryEventSubType.NONE
        return

    assert all(item.asset != wrapper for item in result.action_items)
    if join:
        assert spend.event_type == HistoryEventType.DEPOSIT
        assert spend.event_subtype == HistoryEventSubType.DEPOSIT_FOR_WRAPPED
        assert spend.counterparty == CPT_BALANCER_V3
        assert spend.notes == 'Deposit 5.25 USDC to a Balancer v3 pool'
    else:
        action, = [item for item in result.action_items if item.asset == token]
        assert action.amount == FVal('5.25')
        assert action.location_label == owner
        assert action.to_event_type == HistoryEventType.WITHDRAWAL
        assert action.to_event_subtype == HistoryEventSubType.REDEEM_WRAPPED
        assert action.to_counterparty == CPT_BALANCER_V3
        assert action.to_notes == 'Withdraw 5.25 USDC from a Balancer v3 pool'
    query.assert_called_once()


@pytest.mark.parametrize('join', [True, False])
@pytest.mark.parametrize('mismatch', [None, 'asset', 'balance', 'recipient', 'unavailable'])
def test_liquidity_settled_from_buffer(
        database,
        ethereum_transaction_decoder,
        ethereum_accounts,
        join: bool,
        mismatch: str | None,
) -> None:
    """A funded buffer can exchange USDC for pool shares without calling deposit or redeem."""
    decoder = ethereum_transaction_decoder.decoders['Balancerv3']
    tx = make_ethereum_transaction(tx_hash=make_evm_tx_hash())
    owner = ethereum_accounts[0]
    user = address_to_bytes32(owner)
    pool, wrapper = [get_or_create_evm_token(
        userdb=database, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
        symbol=symbol, name=symbol, decimals=18,
    ) for symbol in ('TestPool', 'TestVault')]
    usdc, dai = A_USDC.resolve_to_evm_token(), A_DAI.resolve_to_evm_token()
    liquidity = EvmTxReceiptLog(
        log_index=4, address=VAULT_ADDRESS,
        topics=[
            LIQUIDITY_ADDED_TOPIC if join else LIQUIDITY_REMOVED_TOPIC,
            address_to_bytes32(pool.evm_address), user, bytes(32),
        ],
        data=encode_abi(
            ['uint256', 'uint256[]', 'uint256[]'],
            [10**20, [10**18, shares := 4 * 10**18], [0, 0]],
        ),
    )
    underlying = 5_250_000
    amounts = (underlying, shares) if join else (shares, underlying)
    remaining = amounts[0] - int(mismatch == 'balance')
    balances = (10**20, remaining) if join else (remaining, 10**7)
    buffer = EvmTxReceiptLog(
        log_index=3 if join else 5, address=VAULT_ADDRESS,
        topics=[
            BUFFER_WRAP_TOPIC if join else BUFFER_UNWRAP_TOPIC,
            address_to_bytes32(wrapper.evm_address),
        ],
        data=encode_abi(['uint256', 'uint256', 'bytes32'], [
            *amounts, b''.join(value.to_bytes(16) for value in balances),
        ]),
    )
    counterparty = make_evm_address() if mismatch == 'recipient' else VAULT_ADDRESS
    target = address_to_bytes32(counterparty)
    transfer = EvmTxReceiptLog(
        log_index=2 if join else 6, address=usdc.evm_address, data=underlying.to_bytes(32),
        topics=[ERC20_OR_ERC721_TRANSFER, *((user, target) if join else (target, user))],
    )
    events = [make_ethereum_event(
        index=index, tx_ref=tx.tx_hash, location_label=wallet, asset=pool, address=ZERO_ADDRESS,
        event_type=HistoryEventType.RECEIVE if join else HistoryEventType.SPEND,
    ) for index, wallet in enumerate((make_evm_address(), owner), start=2)]
    if join:
        events[:0] = [make_ethereum_event(
            index=idx, tx_ref=tx.tx_hash, location_label=owner, asset=asset,
            address=VAULT_ADDRESS, event_type=HistoryEventType.SPEND,
        ) for idx, asset in enumerate((dai, usdc))]
        events[1].amount = FVal('5.25')
        events[1].address = counterparty
    context = DecoderContext(
        tx_log=liquidity, decoded_events=events, transaction=tx, action_items=[],
        all_logs=[transfer, buffer, liquidity] if join else [liquidity, buffer, transfer],
    )
    with patch.object(decoder.node_inquirer, 'call_contract', side_effect=[
        [dai.evm_address, wrapper.evm_address],
        RemoteError('offline', cause=FailureCause.NETWORK) if mismatch == 'unavailable' else (
            dai.evm_address if mismatch == 'asset' else usdc.evm_address
        ),
    ]) as query:
        if mismatch == 'unavailable':
            with pytest.raises(RemoteError, match='offline'):
                decoder._decode_liquidity_event(context)
            assert all(event.event_subtype == HistoryEventSubType.NONE for event in events)
            return

        result = decoder._decode_liquidity_event(context)

    if mismatch is not None:
        assert all(item.asset != usdc for item in result.action_items)
        if join:
            assert events[1].event_subtype == HistoryEventSubType.NONE
            assert group_liquidity_pool_operations(events, set())[0].is_complete is False
        return

    assert events[-2].event_subtype == HistoryEventSubType.NONE  # earlier unrelated receipt
    if join:
        assert group_liquidity_pool_operations(events, set())[0].is_complete is True
        assert [event.event_subtype for event in events] == [
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            HistoryEventSubType.NONE,
            HistoryEventSubType.RECEIVE_WRAPPED,
        ]
    else:
        payment, = [item for item in result.action_items if item.asset == usdc]
        assert payment.amount == FVal('5.25')
        assert payment.location_label == owner
    assert query.call_count == 2
    assert query.call_args.kwargs['contract_address'] == wrapper.evm_address
    assert query.call_args.kwargs['method_name'] == 'asset'
