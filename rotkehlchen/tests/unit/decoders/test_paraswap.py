import copy
import logging
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.base.modules.paraswap.v5.constants import (
    PARASWAP_AUGUSTUS_ROUTER as PARASWAP_AUGUSTUS_ROUTER_BASE,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.ethereum.modules.paraswap.v5.constants import (
    PARASWAP_AUGUSTUS_ROUTER,
    PARASWAP_FEE_CLAIMER,
)
from rotkehlchen.chain.ethereum.modules.paraswap.v5.decoder import Paraswapv5Decoder
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.paraswap.constants import CPT_PARASWAP
from rotkehlchen.chain.evm.decoding.paraswap.v5.constants import SWAP_V1_SIGNATURE
from rotkehlchen.chain.evm.decoding.structures import (
    DEFAULT_EVM_DECODING_OUTPUT,
    DecoderContext,
)
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import (
    A_BSC_BNB,
    A_ENS,
    A_ETH,
    A_KP3R,
    A_LINK,
    A_PAX,
    A_POL,
    A_SUSHI,
    A_USDC,
    A_USDT,
    A_WBTC,
    A_WETH_POLYGON,
    A_WPOL,
)
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.db.constants import TX_INTERNALS_QUERIED
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.evm_swap import EvmSwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.unit.test_types import LEGACY_TESTS_INDEXER_ORDER
from rotkehlchen.tests.utils.constants import A_OPTIMISM_USDT
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import make_ethereum_transaction, make_evm_address
from rotkehlchen.types import Location, TimestampMS, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.chain.binance_sc.node_inquirer import BinanceSCInquirer
    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.types import ChecksumEvmAddress, EvmTransaction

A_PSP = Asset('eip155:1/erc20:0xcAfE001067cDEF266AfB7Eb5A286dCFD277f3dE5')
A_ROUTE = Asset('eip155:1/erc20:0x16ECCfDbb4eE1A85A33f3A9B21175Cd7Ae753dB4')
A_stETH = Asset('eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84')
A_MPL = Asset('eip155:1/erc20:0x33349B282065b0284d756F0577FB39c158F935e6')
A_TKST = Asset('eip155:1/erc20:0x7CdBfC86A0BFa20F133748B0CF5cEa5b787b182c')
A_PRISMA = Asset('eip155:1/erc20:0xdA47862a83dac0c112BA89c6abC2159b95afd71C')
A_UDOODLE = Asset('eip155:1/erc20:0xa07dCC1aBFe20D29D87a32E2bA89876145DAfB0a')
A_AUCTION = Asset('eip155:1/erc20:0xA9B1Eb5908CfC3cdf91F9B8B3a74108598009096')
A_FXS = Asset('eip155:1/erc20:0x3432B6A60D23Ca0dFCa7761B7ab56459D9C964D0')
A_cvxFXS = Asset('eip155:1/erc20:0xFEEf77d3f69374f66429C91d732A244f074bdf74')
A_BRIDGED_USDC = Asset('eip155:42161/erc20:0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8')
A_cbETH = Asset('eip155:8453/erc20:0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22')
A_sUSD = Asset('eip155:10/erc20:0x8c6f28f2F1A3C87F0f938b96d27520d9751ec8d9')
A_POLYGON_POS_USDC = Asset('eip155:137/erc20:0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359')
A_POLYGON_POS_DAI = Asset('eip155:137/erc20:0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063')
A_POLYGON_POS_USDC_E = Asset('eip155:137/erc20:0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174')

PARASWAP_TOKEN_TRANSFER_PROXY: Final = string_to_evm_address('0x216B4B4Ba9F3e719726886d34a177484278Bfcae')  # noqa: E501


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xf8fa0bB0798489445577fA7387dcB2125C361c28']])
def test_simple_swap_no_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xeab04bca5abb6a794fd83e3c336b128824a2d3a72abf565d82a6ecd39d5929ef')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, approval_amount, gas_fees = '3860.977240111926214656', '3997.851328', '115792089237316195423570985008687907853269984665640564034996.606767801203425279', '0.003865522700588692'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704814775000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=296,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_SUSHI,
        amount=FVal(approval_amount),
        location_label=user_address,
        notes=f'Set SUSHI spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {approval_amount}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=297,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_SUSHI,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} SUSHI in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=298,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDT,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDT as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x711ee578860F6f621401A6148b09F69c1F8508B2']])
def test_simple_swap_eth_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xeeea20b39f157fe59fa4904fd4b62f8971188b53d05c6831e0ed67ee157e40c2')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees, paraswap_fee = '3.020129914302378395', '3.019113864780728103', '0.00680806307180382', '0.028681581715416916'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704806231000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_stETH,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} stETH in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} ETH as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events
    with ethereum_inquirer.database.conn.read_ctx() as cursor:
        assert (
            cursor.execute(
                'SELECT COUNT(*) FROM evm_tx_mappings WHERE tx_id IN ('
                'SELECT identifier FROM evm_transactions WHERE tx_hash=? AND chain_id=?) '
                'AND value=?',
                (tx_hash, ethereum_inquirer.chain_id.serialize_for_db(), TX_INTERNALS_QUERIED),
            ).fetchone()[0] == 1
        ), 'Expected TX_INTERNALS_QUERIED mapping to be persisted for this transaction'


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xd3669637F3C520d73eE922EA62D2C33F547F9Cd6']])
def test_simple_swap_token_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xf4d28d1c46dde983fac73db8e651514fe7299edaf40870766462362b1b1a1d83')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees, paraswap_fee = '138.2851', '1190.359719', '0.0034595', '11.308417'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704797495000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_ROUTE,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke ROUTE spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ROUTE,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} ROUTE in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDC,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USDC,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} USDC as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xf84C3222D213e53a053A97E426738Cb12c50CBA5']])
def test_simple_buy(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x695739b3eab8dc7e6ef7f9b362983cfd4d9b81592b0840bd0ca69b0b2e8e51f9')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '223.031074350165285613', '200.000000000000000001', '0.00727228725913224'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704888587000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_LINK,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} LINK in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ENS,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ENS as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x33e543cB6Be7b33fF95FAF61eA8106b384E74912']])
def test_multi_swap_no_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x6f7313845874cb26cda5d63adcbf9899edf257f2e196a7ace641bdbb179947e7')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '400', '30.498415074803766847', '0.007613212553923857'
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704815411000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDT in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_MPL,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} MPL as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xBc067f00652Ba0B3278a3d373431769F2805Bc27']])
def test_multi_swap_token_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x0c55b3df325d145b82fbe4e135e88eeae9820b035842b2ec5e17ccb1357375c6')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees, paraswap_fee = '24996', '48398.029944956021622964', '0.010829082710902124', '91.956256895416441083'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704883367000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDT in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_TKST,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} TKST as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_TKST,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} TKST as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x4e9B2f2B72F6A5B3735cD18357F0F0EF950D1Ba7']])
def test_mega_swap_no_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x5c36bcfa67d3306a3fe21203b7279e589d26c9925d055b3174ac259b262345f3')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '219410.681102', '4.68800235', '0.019375015240876558'
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704802211000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=12,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_USDC,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Set USDC spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {swap_amount}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=13,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDC in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=14,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_WBTC,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} WBTC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x752921eAead738CFd1aEB8571a58480dB51e42C1']])
def test_mega_swap_token_fee(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x9c529e46976ce23d1caf3dc1c062ee3c9ec9c327014f5447761409788e842294')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees, paraswap_fee = '42226.901446319896728285', '40567.774843', '0.028635611789064984', '0.858994'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704881183000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_PRISMA,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} PRISMA in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDC,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_USDC,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} USDC as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xe952e50D1F82bBfb5054311Ca689807e343a1ab8']])
def test_swap_on_uniswap_v2_fork(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x6fa4a6a9c0d9c5aad831cc1ff149fb7683c0573db93571bc43acb5b4848314ae')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '0.35', '835.81811', '0.00296189763180853'
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704889739000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} ETH in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDC,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x4AE269b8e9116f8E44797D7424E8351286FCDfab']])
def test_swap_on_uniswap_v2_fork_with_permit(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0xaab04d564e1f065b350e6aa6fda9d0ff51082e8810520e691866fdade91ba9c4')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, approval_amount, gas_fees = '150', '150.152117', '115792089237316195423570985008687907853269984665640564039457584007913129.639935', '0.004565275677196416'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704889595000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=102,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_USDC,
        amount=FVal(approval_amount),
        location_label=user_address,
        notes=f'Set USDC spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {approval_amount}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=103,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDC,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDC in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=104,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_USDT,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDT as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xA80F8ac7Fe79558854E26A49867D11f8cF9cC36B']])
def test_buy_uniswap_v2_fork(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x15df127374a04772df72b94685f60f71200da679e4bc2c334a12889fe2ab046c')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '0.396919294295211225', '40', '0.004393070468277507'
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705575743000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} ETH in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_AUCTION,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} AUCTION as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xB855c4eBb5b6eB3F2033aecC4E543e27BC39465D']])
def test_direct_uniswap_v3_swap(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x2b6e830d4b32c22b3c4c2a26dbdb9a17c3cc2962fc35d5b4cd5d56c58cbec68a')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '2010000', '3.265498018938813939', '0.005934293486927232'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1704888899000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_UDOODLE,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} μDOODLE in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0xE93EB339C3d826F8A4d14Cc14CA008375915000F']])
def test_direct_curve_v1_swap(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x5a601f524592627eaf3562e4cb1340880260a1bf627a984392308cdf79a828dc')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '1175.108', '1343.06000017590196878', '0.008673416651691594'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705577795000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=96,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_FXS,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke FXS spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY}',
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=97,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_FXS,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} FXS in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=98,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_cvxFXS,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} cvxFXS as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x6133de401FB609aACB767D8b379157731a09b66b']])
def test_direct_curve_v2_swap(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x2ea92952050e9f5cbf9b46619355a3b34822286443e10a6f5405573330def118')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '5.48189', '184.099593744496046878', '0.01392159540206184'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705502243000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} ETH in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_KP3R,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} KP3R as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x23a49A9930f5b562c6B1096C3e6b5BEc133E8B2E']])
def test_direct_balancer_v2_given_swap(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x606413e4074e79e68ee0f79eee96c94cf091e7c061a551d2dd2a27044fb007e7')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '17438.484493735105063894', '0.253269184972671572', '0.006247513881593877'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705575743000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=242,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_PSP,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Set PSP spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {swap_amount}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=243,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_PSP,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke PSP spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY}',
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=244,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_PSP,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} PSP in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=245,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('arbitrum_one_accounts', [['0xFee285cf79719FC3552c5F7c540554f09DAdAD21']])
def test_simple_buy_fee_arbitrum_one(arbitrum_one_inquirer, arbitrum_one_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=arbitrum_one_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x92a422b746cc1ce14b795e5fc2239cdf3146482a5bc3c5278dccb1c3ccccdc17')),  # noqa: E501
    )
    user_address = arbitrum_one_accounts[0]
    swap_amount, received_amount, approval_amount, gas_fees, paraswap_fee = '0.145421', '0.000057531692024488', '15.547876', '0.0002783844', '0.000002'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705593327000)),
        location=Location.ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=25,
        timestamp=timestamp,
        location=Location.ARBITRUM_ONE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_BRIDGED_USDC,
        amount=FVal(approval_amount),
        location_label=user_address,
        notes=f'Set USDC.e spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {approval_amount}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=26,
        timestamp=timestamp,
        location=Location.ARBITRUM_ONE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_BRIDGED_USDC,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDC.e in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=27,
        timestamp=timestamp,
        location=Location.ARBITRUM_ONE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=28,
        timestamp=timestamp,
        location=Location.ARBITRUM_ONE,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BRIDGED_USDC,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} USDC.e as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('base_accounts', [['0x66CF237A0D3505E80eF083E0F8D4Cad09Fd0BFe4']])
def test_simple_swap_no_fee_base(base_inquirer, base_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=base_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf93a7211656753e841899b40edf3a9ccfded6b40b6d7b3538a4215362f9bd34f')),  # noqa: E501
    )
    user_address = base_accounts[0]
    swap_amount, received_amount, gas_fees = '0.051094010416535325', '0.048393744103758202', '0.000257848719493097'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705604855000)),
        location=Location.BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.BASE,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_ETH,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} ETH in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER_BASE,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.BASE,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_cbETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} cbETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER_BASE,
    )]
    assert expected_events == events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('db_settings', LEGACY_TESTS_INDEXER_ORDER)
@pytest.mark.parametrize('optimism_accounts', [['0xDa2181fB19f2Fe365BeF6Ccb84209d6FDb0d1828']])
def test_direct_curve_v1_swap_optimism(optimism_inquirer, optimism_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=optimism_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x83ac5abc6819fca458f614e4fdbca6fe324bbea8b7ce5fb072bf99407cd8c031')),  # noqa: E501
    )
    user_address = optimism_accounts[0]
    swap_amount, received_amount, paraswap_fee, gas_fees = '16000.007289', '16026.407272974863067802', '0.262301326491870034', '0.000098575498010565'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705666455000)),
        location=Location.OPTIMISM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=13,
        timestamp=timestamp,
        location=Location.OPTIMISM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_OPTIMISM_USDT,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke USDT spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY}',  # noqa: E501
        counterparty=None,
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=14,
        timestamp=timestamp,
        location=Location.OPTIMISM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_OPTIMISM_USDT,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDT in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=15,
        timestamp=timestamp,
        location=Location.OPTIMISM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_sUSD,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} sUSD as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=16,
        timestamp=timestamp,
        location=Location.OPTIMISM,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_sUSD,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} sUSD as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('polygon_pos_accounts', [['0xe03679B59AC0026036ba4518bc0d5e5F800Bd9c1']])
def test_direct_uniswap_v3_swap_polygon(polygon_pos_inquirer, polygon_pos_accounts):
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x4f72cff63802c8eed51662e3d1e20bc7e86ac06cdc1aa490c26cfeee075b6018')),  # noqa: E501
    )
    user_address = polygon_pos_accounts[0]
    swap_amount, received_amount, paraswap_fee, gas_fees = '4', '3.999618836617901732', '0.000000000000000002', '0.010937453116939734'  # noqa: E501
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1705665114000)),
        location=Location.POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} POL for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_POLYGON_POS_USDC,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDC in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_POLYGON_POS_DAI,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} DAI as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POLYGON_POS_DAI,
        amount=FVal(paraswap_fee),
        location_label=user_address,
        notes=f'Spend {paraswap_fee} DAI as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]
    assert expected_events == events


@pytest.mark.vcr
@pytest.mark.parametrize('polygon_pos_accounts', [['0x9B9F0dEa92929bB38b4172ccE146827EF86BFb75']])
def test_simple_swap_old_swapped_event_polygon(polygon_pos_inquirer, polygon_pos_accounts):
    """Swap from 2021, when Augustus V5 still emitted the original Swapped event"""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xb8fbfd394423f51051fda0be1ca315b13cd3dcee84ab291d1c82bda2de33158c')),  # noqa: E501
    )
    user_address = polygon_pos_accounts[0]
    swap_amount, received_amount, approval_amount, gas_fees = '6.632065', '4.914067117443914919', '115792089237316195423570985008687907853269984665640564039457584007913116.368624', '0.00112032'  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1631386761000)),
        location=Location.POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} POL for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_POLYGON_POS_USDC_E,
        amount=FVal(approval_amount),
        location_label=user_address,
        notes=f'Set USDC spending approval of {user_address} by {PARASWAP_TOKEN_TRANSFER_PROXY} to {approval_amount}',  # noqa: E501
        address=PARASWAP_TOKEN_TRANSFER_PROXY,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_POLYGON_POS_USDC_E,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDC in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=4,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_POL,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} POL as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('polygon_pos_accounts', [['0xe249E411Fd5fe8f25e78359933c3443DD52a0942']])
def test_multi_swap_old_swapped_event_polygon(polygon_pos_inquirer, polygon_pos_accounts):
    """Swap from 2021, when Augustus V5 still emitted the original Swapped event"""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0x4882d83044a58a616d5e3bf9bef5632e0ad8b63e908fed753d8c09888a3b8bc3')),  # noqa: E501
    )
    user_address = polygon_pos_accounts[0]
    swap_amount, received_amount, gas_fees = '10.203520260363206892', '0.00429335233171688', '0.006758885'  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1630789699000)),
        location=Location.POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} POL for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_WPOL,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} WMATIC in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_WETH_POLYGON,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} WETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('polygon_pos_accounts', [['0x05182E579FDfCf69E4390c3411D8FeA1fb6467cf']])
def test_simple_buy_old_bought_event_polygon(polygon_pos_inquirer, polygon_pos_accounts):
    """Buy from 2021, when Augustus V5 still emitted the original Bought event.
    The unused POL is refunded and taken off the spend."""
    events, _ = get_decoded_events_of_transaction(
        evm_inquirer=polygon_pos_inquirer,
        tx_hash=(tx_hash := deserialize_evm_tx_hash('0xf29646f166c17eb6600bd764819a4d9048e1cdb8b78646aa0727127f5e05ad77')),  # noqa: E501
    )
    user_address = polygon_pos_accounts[0]
    swap_amount, received_amount, gas_fees = '0.656892486638013094', '1', '0.000852095'
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1631016342000)),
        location=Location.POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_POL,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} POL for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_POL,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} POL in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.POLYGON_POS,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_POLYGON_POS_USDC_E,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [[
    '0x24322B6C7e22d6929E90Bbd3d36817Fe7cCd7055',
    '0x41af67F7798e08D58eB103E75813EA636A537471',
]])
def test_mega_swap_old_swapped_event_other_beneficiary(ethereum_inquirer, ethereum_accounts):
    """Swap with the old Swapped event that sends the bought token to another tracked address"""
    tx_hash = deserialize_evm_tx_hash('0x58679fd12b47ba4c0d9248482874d8ce1e79d0df232ad95a211a00d89b45eaaf')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    (user_address, beneficiary), timestamp = ethereum_accounts, TimestampMS(1631259505000)
    swap_amount, received_amount, gas_fees = '199929.08', '199614.177244254384944175', '0.046117032'  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_USDT,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} USDT in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_PAX,
        amount=FVal(received_amount),
        location_label=beneficiary,
        notes=f'Receive {received_amount} PAX as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]


@pytest.mark.vcr
@pytest.mark.parametrize('ethereum_accounts', [['0x60A543647a1ecAccAADFc2DF27a2D1D74e60A39f']])
def test_paraswap_fork_with_factory(ethereum_inquirer, ethereum_accounts):
    tx_hash = deserialize_evm_tx_hash('0x90d9e615e808d5d9b62f6f072c783e9a9f8417c46fcc6665a4aadd927dc74fce')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)

    user_address = ethereum_accounts[0]
    swap_amount, received_amount, gas_fees = '7800', '0.338822187329295101', '0.010252494'
    expected_events = [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1646086826000)),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal(gas_fees),
        location_label=user_address,
        notes=f'Burn {gas_fees} ETH for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=201,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=A_PSP,
        amount=ZERO,
        location_label=user_address,
        notes=f'Revoke PSP spending approval of {user_address} by 0x216B4B4Ba9F3e719726886d34a177484278Bfcae',  # noqa: E501
        address='0x216B4B4Ba9F3e719726886d34a177484278Bfcae',
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=202,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.SPEND,
        asset=A_PSP,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} PSP in paraswap',
        counterparty=CPT_PARASWAP,
        address='0xDEF171Fe48CF0115B1d80b88dc8eAB59176FEe57',
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=203,
        timestamp=timestamp,
        location=Location.ETHEREUM,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=A_ETH,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} ETH as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address='0xDEF171Fe48CF0115B1d80b88dc8eAB59176FEe57',
    )]
    assert expected_events == events


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('binance_sc_accounts', [['0x92dD70347F1f7F9Feb3385131e0C875D96c5269e']])
def test_multi_swap_token_fee_binance_sc(
        binance_sc_inquirer: BinanceSCInquirer,
        binance_sc_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0xdbad52c68bd2d736ad38560cab087785086c3e86ab4b685251cba9898639a592')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=binance_sc_inquirer, tx_hash=tx_hash)  # noqa: E501
    user_address, timestamp = binance_sc_accounts[0], TimestampMS(1736461652000)
    gas_amount, swap_amount, received_amount, fee_amount, approve_amount = '0.000686569', '25', '898.294085817726117778', '8.533793815268398118', '115792089237316195423570985008687907853269984665640564039432.584007913129639935'  # noqa: E501
    a_bsc_avax, a_bsc_usdc = Asset('eip155:56/erc20:0x1CE0c2827e2eF14D5C4f29a091d735A204794041'), Asset('eip155:56/erc20:0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d')  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=timestamp,
        location=Location.BINANCE_SC,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_BSC_BNB,
        amount=FVal(gas_amount),
        location_label=user_address,
        notes=f'Burn {gas_amount} BNB for gas',
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=273,
        timestamp=timestamp,
        location=Location.BINANCE_SC,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=a_bsc_avax,
        amount=FVal(approve_amount),
        location_label=user_address,
        notes=f'Set AVAX spending approval of {user_address} by 0x216B4B4Ba9F3e719726886d34a177484278Bfcae to {approve_amount}',  # noqa: E501
        address=string_to_evm_address('0x216B4B4Ba9F3e719726886d34a177484278Bfcae'),
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=274,
        timestamp=timestamp,
        location=Location.BINANCE_SC,
        event_subtype=HistoryEventSubType.SPEND,
        asset=a_bsc_avax,
        amount=FVal(swap_amount),
        location_label=user_address,
        notes=f'Swap {swap_amount} AVAX in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=275,
        timestamp=timestamp,
        location=Location.BINANCE_SC,
        event_subtype=HistoryEventSubType.RECEIVE,
        asset=a_bsc_usdc,
        amount=FVal(received_amount),
        location_label=user_address,
        notes=f'Receive {received_amount} USDC as the result of a swap in paraswap',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    ), EvmSwapEvent(
        tx_ref=tx_hash,
        sequence_index=276,
        timestamp=timestamp,
        location=Location.BINANCE_SC,
        event_subtype=HistoryEventSubType.FEE,
        asset=a_bsc_usdc,
        amount=FVal(fee_amount),
        location_label=user_address,
        notes=f'Spend {fee_amount} USDC as a paraswap fee',
        counterparty=CPT_PARASWAP,
        address=PARASWAP_AUGUSTUS_ROUTER,
    )]


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
@pytest.mark.parametrize(('received', 'expected_spent', 'unrelated_receive'), [
    # a refund of the spent asset, received before the bought asset, reduces the spend
    ([(A_USDC, '10'), (A_LINK, '7')], '90', None),
    # multiple refunds of the spent asset are all folded into the spend
    ([(A_USDC, '10'), (A_LINK, '7'), (A_USDC, '5')], '85', None),
    # a second receive of an asset other than the spent one stays untouched and is not a trade
    ([(A_LINK, '7'), (A_USDT, '5')], '100', (A_USDT, '5', 2)),
])
def test_swap_refund_matched_by_asset(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        received: list[tuple[Asset, str]],
        expected_spent: str,
        unrelated_receive: tuple[Asset, str, int] | None,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a receive of the spent asset is a partial refund that reduces the spent amount.
    A receive of any other asset must stay untouched (not turned into an orphan trade)."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    user_address = ethereum_accounts[0]
    decoded_events = [EvmEvent(
        tx_ref=transaction.tx_hash,
        sequence_index=index,
        timestamp=TimestampMS(0),
        location=Location.ETHEREUM,
        event_type=HistoryEventType.SPEND if index == 0 else HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=asset,
        amount=FVal(amount),
        location_label=user_address,
        notes=f'Original {asset.resolve_to_asset_with_symbol().symbol} event {index}',
    ) for index, (asset, amount) in enumerate([(A_USDC, '100'), *received])]
    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            decoder.evm_txns,
            'get_and_ensure_internal_txns_of_parent_in_db',
            return_value=[],
        ),
    ):
        output = decoder._decode_swap(
            context=DecoderContext(
                tx_log=EvmTxReceiptLog(log_index=0, address=make_evm_address(), topics=[], data=b''),  # noqa: E501
                transaction=transaction,
                action_items=[],
                all_logs=[],
                decoded_events=decoded_events,
            ),
            sender=user_address,
        )

    assert output.process_swaps is True
    sorted_events = sorted(decoded_events, key=lambda x: x.sequence_index)
    processed_events = ethereum_transaction_decoder._process_swaps(
        transaction=transaction,
        decoded_events=sorted_events,
    )
    assert caplog.records == []

    expected_events: list[EvmEvent] = []
    if unrelated_receive is not None:
        unrelated_asset, unrelated_amount, unrelated_idx = unrelated_receive
        expected_events.append(EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=unrelated_idx,
            timestamp=TimestampMS(0),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=unrelated_asset,
            amount=FVal(unrelated_amount),
            location_label=user_address,
            notes=f'Original {unrelated_asset.resolve_to_asset_with_symbol().symbol} event {unrelated_idx}',  # noqa: E501
        ))
        first_swap_seq = unrelated_idx + 1
    else:
        first_swap_seq = 0

    expected_events.extend([
        EvmSwapEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=first_swap_seq,
            timestamp=TimestampMS(0),
            location=Location.ETHEREUM,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_USDC,
            amount=FVal(expected_spent),
            location_label=user_address,
            notes=f'Swap {expected_spent} USDC in paraswap',
            counterparty=CPT_PARASWAP,
            address=PARASWAP_AUGUSTUS_ROUTER,
        ),
        EvmSwapEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=first_swap_seq + 1,
            timestamp=TimestampMS(0),
            location=Location.ETHEREUM,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_LINK,
            amount=FVal('7'),
            location_label=user_address,
            notes='Receive 7 LINK as the result of a swap in paraswap',
            counterparty=CPT_PARASWAP,
            address=PARASWAP_AUGUSTUS_ROUTER,
        ),
    ])
    assert processed_events == expected_events


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_swap_only_spent_asset_receive_untouched(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        caplog: pytest.LogCaptureFixture,
) -> None:
    """When every receive is of the spent asset, _decode_swap returns the default output
    without converting either the spend or the receive into TRADE events."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    user_address = ethereum_accounts[0]
    original_events = [
        EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=0,
            timestamp=TimestampMS(0),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDC,
            amount=FVal('100'),
            location_label=user_address,
            notes='Original USDC spend',
        ),
        EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=1,
            timestamp=TimestampMS(0),
            location=Location.ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_USDC,
            amount=FVal('10'),
            location_label=user_address,
            notes='Original USDC receive',
        ),
    ]
    decoded_events = copy.deepcopy(original_events)
    with caplog.at_level(logging.ERROR):
        output = decoder._decode_swap(
            context=DecoderContext(
                tx_log=EvmTxReceiptLog(log_index=0, address=make_evm_address(), topics=[], data=b''),  # noqa: E501
                transaction=transaction,
                action_items=[],
                all_logs=[],
                decoded_events=decoded_events,
            ),
            sender=user_address,
        )

    assert output == DEFAULT_EVM_DECODING_OUTPUT
    assert decoded_events == original_events
    assert len(caplog.records) == 1


def _address_word(address: ChecksumEvmAddress) -> bytes:
    return bytes.fromhex(address[2:]).rjust(32, b'\x00')


def _make_old_swapped_log(
        initiator: ChecksumEvmAddress,
        beneficiary: ChecksumEvmAddress,
        src_token: Asset,
        dest_token: Asset,
        received_amount: int,
) -> EvmTxReceiptLog:
    """An old V5 Swapped log with the initiator, token addresses and raw payout amount."""
    return EvmTxReceiptLog(
        log_index=5,
        address=PARASWAP_AUGUSTUS_ROUTER,
        topics=[
            SWAP_V1_SIGNATURE,
            _address_word(beneficiary),
            _address_word(src_token.resolve_to_evm_token().evm_address),
            _address_word(dest_token.resolve_to_evm_token().evm_address),
        ],
        data=bytes(32) + _address_word(initiator) + bytes(32) + received_amount.to_bytes(32, 'big') + bytes(32),  # noqa: E501
    )


def _make_transfer_events(
        transaction: EvmTransaction,
        transfers: list[tuple[HistoryEventType, Asset, str, ChecksumEvmAddress]],
) -> list[EvmEvent]:
    return [EvmEvent(
        tx_ref=transaction.tx_hash,
        sequence_index=index,
        timestamp=TimestampMS(0),
        location=Location.ETHEREUM,
        event_type=event_type,
        event_subtype=HistoryEventSubType.NONE,
        asset=asset,
        amount=FVal(amount),
        location_label=owner,
        notes=f'Original {asset.resolve_to_asset_with_symbol().symbol} {event_type.name.lower()}',
        address=PARASWAP_AUGUSTUS_ROUTER,
    ) for index, (event_type, asset, amount, owner) in enumerate(transfers)]


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address(), make_evm_address()]])
@pytest.mark.parametrize(('other_asset', 'other_amount', 'other_sender'), [
    pytest.param(A_LINK, '3', PARASWAP_AUGUSTUS_ROUTER, id='different-token'),
    pytest.param(A_PAX, '99', None, id='different-sender'),
    pytest.param(A_PAX, '3', PARASWAP_AUGUSTUS_ROUTER, id='different-amount'),
])
def test_v5_payout_matched_to_swap(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        caplog: pytest.LogCaptureFixture,
        other_asset: Asset,
        other_amount: str,
        other_sender: ChecksumEvmAddress | None,
) -> None:
    """The swap log names the bought token and the beneficiary. An unrelated receive by the
    beneficiary before the payout must stay untouched instead of being taken as the payout."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    initiator, beneficiary = ethereum_accounts
    decoded_events = _make_transfer_events(transaction=transaction, transfers=[
        (HistoryEventType.SPEND, A_USDT, '100', initiator),
        (HistoryEventType.RECEIVE, other_asset, other_amount, beneficiary),
        (HistoryEventType.RECEIVE, A_PAX, '99', beneficiary),
    ])
    spend, unrelated_receive, payout = decoded_events
    unrelated_receive.address = make_evm_address() if other_sender is None else other_sender
    original_receive = copy.deepcopy(unrelated_receive)
    swap_log = _make_old_swapped_log(
        initiator=initiator,
        beneficiary=beneficiary,
        src_token=A_USDT,
        dest_token=A_PAX,
        received_amount=99 * 10**18,
    )
    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            decoder.evm_txns,
            'get_and_ensure_internal_txns_of_parent_in_db',
            return_value=[],
        ),
    ):
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[swap_log],
            decoded_events=decoded_events,
        ))

    assert output.process_swaps is True
    assert caplog.records == []
    assert (spend.event_type, spend.event_subtype, spend.location_label) == (HistoryEventType.TRADE, HistoryEventSubType.SPEND, initiator)  # noqa: E501
    assert (payout.event_type, payout.event_subtype, payout.location_label) == (HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, beneficiary)  # noqa: E501
    assert original_receive in decoded_events


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address(), make_evm_address()]])
def test_v5_output_fee_paid_by_beneficiary(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        caplog: pytest.LogCaptureFixture,
) -> None:
    """A fee taken from the bought token is added back to the beneficiary's receive,
    so the beneficiary, not the initiator, is the one that pays it."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    initiator, beneficiary = ethereum_accounts
    decoded_events = _make_transfer_events(transaction=transaction, transfers=[
        (HistoryEventType.SPEND, A_USDT, '100', initiator),
        (HistoryEventType.RECEIVE, A_PAX, '98', beneficiary),
    ])
    swap_log = _make_old_swapped_log(
        initiator=initiator,
        beneficiary=beneficiary,
        src_token=A_USDT,
        dest_token=A_PAX,
        received_amount=99 * 10**18,
    )
    fee_log = EvmTxReceiptLog(  # 1 PAX from the router to the fee claimer
        log_index=4,
        address=A_PAX.resolve_to_evm_token().evm_address,
        topics=[
            ERC20_OR_ERC721_TRANSFER,
            _address_word(PARASWAP_AUGUSTUS_ROUTER),
            _address_word(PARASWAP_FEE_CLAIMER),
        ],
        data=(10**18).to_bytes(32, 'big'),
    )
    with caplog.at_level(logging.ERROR):
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[fee_log, swap_log],
            decoded_events=decoded_events,
        ))

    assert output.process_swaps is True
    assert caplog.records == []
    receive = next(x for x in decoded_events if x.event_subtype == HistoryEventSubType.RECEIVE)
    fee = next(x for x in decoded_events if x.event_subtype == HistoryEventSubType.FEE)
    assert (receive.asset, receive.amount, receive.location_label) == (A_PAX, FVal('99'), beneficiary)  # noqa: E501
    assert (fee.asset, fee.amount, fee.location_label) == (A_PAX, FVal('1'), beneficiary)


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_v5_unrelated_spend_of_destination_token(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        caplog: pytest.LogCaptureFixture,
) -> None:
    """The spend is matched against the srcToken of the swap log. An unrelated spend of the
    destToken by the initiator later in the transaction must not replace the real spend,
    and the payout must never be consumed as a refund."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    user_address = ethereum_accounts[0]
    decoded_events = _make_transfer_events(transaction=transaction, transfers=[
        (HistoryEventType.SPEND, A_USDT, '100', user_address),
        (HistoryEventType.SPEND, A_PAX, '5', user_address),
        (HistoryEventType.RECEIVE, A_PAX, '99', user_address),
    ])
    swap_log = _make_old_swapped_log(
        initiator=user_address,
        beneficiary=user_address,
        src_token=A_USDT,
        dest_token=A_PAX,
        received_amount=99 * 10**18,
    )
    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            decoder.evm_txns,
            'get_and_ensure_internal_txns_of_parent_in_db',
            return_value=[],
        ),
    ):
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[swap_log],
            decoded_events=decoded_events,
        ))

    assert output.process_swaps is True
    assert caplog.records == []
    assert sorted(f'{x.asset.identifier} {x.event_type.name} {x.event_subtype.name} {x.amount}' for x in decoded_events) == sorted([  # noqa: E501
        f'{A_USDT.identifier} TRADE SPEND 100',
        f'{A_PAX.identifier} SPEND NONE 5',
        f'{A_PAX.identifier} TRADE RECEIVE 99',
    ])


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_v5_refund_loop_keeps_payout(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
        caplog: pytest.LogCaptureFixture,
) -> None:
    """When the bought token is also the sold one, the payout is a receive of the spent
    asset but must not be treated as a refund of it."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    user_address = ethereum_accounts[0]
    decoded_events = _make_transfer_events(transaction=transaction, transfers=[
        (HistoryEventType.SPEND, A_PAX, '100', user_address),
        (HistoryEventType.RECEIVE, A_PAX, '99', user_address),
    ])
    swap_log = _make_old_swapped_log(
        initiator=user_address,
        beneficiary=user_address,
        src_token=A_PAX,
        dest_token=A_PAX,
        received_amount=99 * 10**18,
    )
    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            decoder.evm_txns,
            'get_and_ensure_internal_txns_of_parent_in_db',
            return_value=[],
        ),
    ):
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[swap_log],
            decoded_events=decoded_events,
        ))

    assert output.process_swaps is True
    assert caplog.records == []
    assert sorted(f'{x.event_type.name} {x.event_subtype.name} {x.amount}' for x in decoded_events) == [  # noqa: E501
        'TRADE RECEIVE 99',
        'TRADE SPEND 100',
    ]


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_v5_refund_matched_to_swap(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """Only the router's refund for the selected spend reduces its amount."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    user_address = ethereum_accounts[0]
    decoded_events = _make_transfer_events(transaction=transaction, transfers=[
        (HistoryEventType.RECEIVE, A_USDT, '2', user_address),  # before the swap's spend
        (HistoryEventType.SPEND, A_USDT, '100', user_address),
        (HistoryEventType.RECEIVE, A_USDT, '3', user_address),  # from a different address
        (HistoryEventType.RECEIVE, A_USDT, '200', user_address),  # exceeds the spend
        (HistoryEventType.RECEIVE, A_USDT, '10', user_address),  # actual refund
        (HistoryEventType.RECEIVE, A_PAX, '89', user_address),
    ])
    early_receive, spend, external_receive, excess_receive, refund, _ = decoded_events
    external_receive.address = make_evm_address()
    unrelated_receives = copy.deepcopy([early_receive, external_receive, excess_receive])
    swap_log = _make_old_swapped_log(
        initiator=user_address,
        beneficiary=user_address,
        src_token=A_USDT,
        dest_token=A_PAX,
        received_amount=89 * 10**18,
    )
    with patch.object(decoder.evm_txns, 'get_and_ensure_internal_txns_of_parent_in_db', return_value=[]):  # noqa: E501
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[swap_log],
            decoded_events=decoded_events,
        ))

    assert output.process_swaps is True
    assert spend.amount == FVal('90')
    assert refund not in decoded_events
    assert all(receive in decoded_events for receive in unrelated_receives)


@pytest.mark.parametrize('ethereum_accounts', [[make_evm_address()]])
def test_v5_untracked_swap_does_not_look_up_tokens(
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    """A swap between untracked addresses must be skipped before any token in its log is
    queried or created, even when those tokens are unknown to rotki."""
    assert isinstance(decoder := ethereum_transaction_decoder.decoders['Paraswapv5'], Paraswapv5Decoder)  # noqa: E501
    transaction = make_ethereum_transaction()
    initiator, beneficiary = make_evm_address(), make_evm_address()
    assert not {initiator, beneficiary} & set(ethereum_accounts)
    swap_log = EvmTxReceiptLog(
        log_index=5,
        address=PARASWAP_AUGUSTUS_ROUTER,
        topics=[
            SWAP_V1_SIGNATURE,
            _address_word(beneficiary),
            _address_word(make_evm_address()),  # srcToken unknown to rotki
            _address_word(make_evm_address()),  # destToken unknown to rotki
        ],
        data=bytes(32) + _address_word(initiator) + bytes(96),
    )
    with (
        patch.object(decoder.base, 'get_or_create_evm_token') as create_token,
        patch.object(decoder.base, 'get_token_or_native') as token_or_native,
        patch.object(decoder.base, 'get_evm_token') as get_token,
    ):
        output = decoder._decode_paraswap_swap(context=DecoderContext(
            tx_log=swap_log,
            transaction=transaction,
            action_items=[],
            all_logs=[swap_log],
            decoded_events=[],
        ))

    assert output == DEFAULT_EVM_DECODING_OUTPUT
    assert create_token.call_count == token_or_native.call_count == get_token.call_count == 0
