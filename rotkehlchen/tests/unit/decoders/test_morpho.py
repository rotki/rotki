from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_evm_token
from rotkehlchen.chain.base.modules.morpho.decoder import MorphoDecoder
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.weth.constants import CPT_WETH
from rotkehlchen.chain.evm.decoding.weth.decoder import WETH_WITHDRAW_TOPIC
from rotkehlchen.chain.evm.structures import EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.assets import A_ETH, A_USDC, A_USDT, A_WETH_BASE
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.cache import globaldb_set_general_cache_values
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BASE,
    LOCATION_ETHEREUM,
    LOCATION_POLYGON_POS,
)
from rotkehlchen.tests.unit.decoders.test_zerox import A_BASE_USDC
from rotkehlchen.tests.utils.ethereum import get_decoded_events_of_transaction
from rotkehlchen.tests.utils.factories import make_ethereum_transaction, make_evm_address
from rotkehlchen.types import (
    CacheType,
    ChainID,
    TimestampMS,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32

if TYPE_CHECKING:
    from rotkehlchen.chain.base.decoding.decoder import BaseTransactionDecoder
    from rotkehlchen.chain.base.node_inquirer import BaseInquirer
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.types import ChecksumEvmAddress


def _add_morpho_reward_distributor(chain_id: ChainID, address: str):
    """Add Morpho reward distributor address to cache for proper decoding."""
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(
                CacheType.MORPHO_REWARD_DISTRIBUTORS,
                str(chain_id),
            ),
            values=[address],
        )


def _add_morpho_vault(
        chain_id: ChainID,
        vault: ChecksumEvmAddress,
        underlying: ChecksumEvmAddress,
):
    """Add Morpho vault address and underlying token address to the cache for proper decoding."""
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        globaldb_set_general_cache_values(
            write_cursor=write_cursor,
            key_parts=(CacheType.MORPHO_VAULTS, str(chain_id.serialize())),
            values=[f'{vault},{underlying}'],
        )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_deposit_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0xf1bfb66819293de78d82ccf1d076ef4987114d01716ddc1d846f4c806df200c0')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(vault_addr := string_to_evm_address('0xc1256Ae5FF1cf2719D4937adb3bbCCab2E00A2Ca')),
        underlying=(underlying_addr := string_to_evm_address('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913')),  # noqa: E501
    )
    assert get_evm_token(evm_address=vault_addr, chain_id=ChainID.BASE) is None
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert (vault_token := get_evm_token(evm_address=vault_addr, chain_id=ChainID.BASE)) is not None  # noqa: E501
    assert vault_token.symbol == 'mwUSDC'
    assert vault_token.name == 'Moonwell Flagship USDC'
    assert vault_token.protocol == CPT_MORPHO
    assert len(vault_token.underlying_tokens) == 1
    assert vault_token.underlying_tokens[0].address == underlying_addr
    user_address = base_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731100821000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000007106536379632'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=496,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=A_BASE_USDC,
            amount=FVal(deposit_amount := '51.573591'),
            location_label=user_address,
            address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=497,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_BASE_USDC,
            amount=FVal(deposit_amount),
            location_label=user_address,
            notes=f'Deposit {deposit_amount} USDC in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
            extra_data={'vault': vault_token.evm_address},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=498,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=vault_token,
            amount=FVal(receive_amount := '51.333358693113784641'),
            location_label=user_address,
            notes=f'Receive {receive_amount} mwUSDC after deposit in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0xCa17262d6b9B1F5e1995dAdB35d63f9f53896387']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_deposit_base_bundler(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    """Test that using the bundler to move funds between vaults is decoded correctly."""
    tx_hash = deserialize_evm_tx_hash('0x7da62153ad02205b019c8af287a9e3232e672dcb5a9ec7217f8f17de3011b168')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(re7_addr := string_to_evm_address('0xA2Cac0023a4797b4729Db94783405189a4203AFc')),
        underlying=string_to_evm_address('0x4200000000000000000000000000000000000006'),
    )
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(pyth_addr := string_to_evm_address('0x80D9964fEb4A507dD697b4437Fc5b25b618CE446')),
        underlying=string_to_evm_address('0x4200000000000000000000000000000000000006'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    user_address = base_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731679657000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000033559670856685'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=334,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset(f'eip155:8453/erc20:{re7_addr}'),
            amount=FVal('0.080036912194887522'),
            location_label=user_address,
            address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=335,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset(f'eip155:8453/erc20:{re7_addr}'),
            amount=FVal('0.080036912194887522'),
            location_label=user_address,
            notes='Return 0.080036912194887522 Re7WETH to a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=336,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_WETH_BASE,
            amount=FVal('0.081308576708772071'),
            location_label=user_address,
            notes='Withdraw 0.081308576708772071 WETH from a Morpho vault',
            counterparty=CPT_MORPHO,
            address=re7_addr,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=337,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_ETH,
            amount=FVal('0.000000064185529703'),
            location_label=user_address,
            notes='Deposit 0.000000064185529703 ETH in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
            extra_data={'vault': '0x80D9964fEb4A507dD697b4437Fc5b25b618CE446'},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=338,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_WETH_BASE,
            amount=FVal('0.08130851016150618'),
            location_label=user_address,
            notes='Deposit 0.08130851016150618 WETH in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=pyth_addr,
            extra_data={'vault': '0x80D9964fEb4A507dD697b4437Fc5b25b618CE446'},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=339,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:8453/erc20:{pyth_addr}'),
            amount=FVal('0.080458744637341029'),
            location_label=user_address,
            notes='Receive 0.080458744637341029 pythETH after deposit in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x315178907fE88C7B8CC09D51F03ffb60A55e11e5']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_withdraw_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x72782434a36d0bd5c26751b344dcf301b1510b63cac7d67596b34642bf068a51')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(vault_addr := string_to_evm_address('0xc1256Ae5FF1cf2719D4937adb3bbCCab2E00A2Ca')),
        underlying=string_to_evm_address('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    user_address = base_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731408939000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000009372834639654'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=1,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset(f'eip155:8453/erc20:{vault_addr}'),
            amount=FVal(return_amount := '9951.725252259523570499'),
            location_label=user_address,
            notes=f'Return {return_amount} mwUSDC to a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=2,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_BASE_USDC,
            amount=FVal(withdraw_amount := '10000'),
            location_label=user_address,
            notes=f'Withdraw {withdraw_amount} USDC from a Morpho vault',
            counterparty=CPT_MORPHO,
            address=vault_addr,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x7f2A099EEdE569438584790d2126202B39036831']])
def test_morpho_claim_reward_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0xf1c08fcee3717217b30cbd5e120a4079837e319064d8c01a28d9fb7f44fcb88b')  # noqa: E501
    _add_morpho_reward_distributor(chain_id=ChainID.BASE, address='0x5400dBb270c956E8985184335A1C62AcA6Ce1333')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    user_address = base_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731272621000)),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.000024248426432951'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=591,
            timestamp=timestamp,
            location=LOCATION_BASE,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_BASE_USDC,
            amount=FVal(reward_amount := '0.033158'),
            location_label=user_address,
            notes=f'Claim {reward_amount} USDC from Morpho',
            counterparty=CPT_MORPHO,
            address=string_to_evm_address('0x5400dBb270c956E8985184335A1C62AcA6Ce1333'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xECdb72619533A9dC55D6E170F0D905744DcdDa6E']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_deposit_ethereum(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x3dabc0f6b3b795249b9b1d2b5398e09487f1321aacfc80242e9d6171051a99a8')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.ETHEREUM,
        vault=(vault_addr := string_to_evm_address('0xd63070114470f685b75B74D60EEc7c1113d33a3D')),
        underlying=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731354683000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.019537376734385857'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=406,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=A_USDC,
            amount=FVal(deposit_amount := '200'),
            location_label=user_address,
            address=string_to_evm_address('0x4095F064B8d3c3548A3bebfd0Bbfd04750E30077'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=407,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_USDC,
            amount=FVal(deposit_amount),
            location_label=user_address,
            notes=f'Deposit {deposit_amount} USDC in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=string_to_evm_address('0x4095F064B8d3c3548A3bebfd0Bbfd04750E30077'),
            extra_data={'vault': vault_addr},
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=408,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
            asset=Asset(f'eip155:1/erc20:{vault_addr}'),
            amount=FVal(receive_amount := '194.826292786685129719'),
            location_label=user_address,
            notes=f'Receive {receive_amount} USUALUSDC+ after deposit in a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0x7E4E766d0aE5ea9cDED0c694669194Db92800107']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_withdraw_ethereum(
        ethereum_inquirer: EthereumInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x8d3a5be47ff121846a85c84e9f1f487c43f66eadd5a3607f6c767ffc6704b50f')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.ETHEREUM,
        vault=(vault_addr := string_to_evm_address('0xd63070114470f685b75B74D60EEc7c1113d33a3D')),
        underlying=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=0,
            timestamp=(timestamp := TimestampMS(1731405887000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_ETH,
            amount=FVal('0.035931819008110328'),
            location_label=user_address,
            counterparty=CPT_GAS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=572,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.APPROVE,
            asset=Asset(f'eip155:1/erc20:{vault_addr}'),
            amount=FVal('1141398.660779466856241893'),
            location_label=user_address,
            address=string_to_evm_address('0x4095F064B8d3c3548A3bebfd0Bbfd04750E30077'),
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=573,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=Asset(f'eip155:1/erc20:{vault_addr}'),
            amount=FVal(return_amount := '1141393.264141539859656044'),
            location_label=user_address,
            notes=f'Return {return_amount} USUALUSDC+ to a Morpho vault',
            counterparty=CPT_MORPHO,
            address=ZERO_ADDRESS,
        ), EvmEvent(
            tx_ref=tx_hash,
            sequence_index=574,
            timestamp=timestamp,
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_USDC,
            amount=FVal(withdraw_amount := '1172000'),
            location_label=user_address,
            notes=f'Withdraw {withdraw_amount} USDC from a Morpho vault',
            counterparty=CPT_MORPHO,
            address=vault_addr,
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('ethereum_accounts', [['0xFa3542E4047cA13E66f650740a587736d06d1100']])
def test_morpho_claim_reward_ethereum(
        ethereum_inquirer: BaseInquirer,
        ethereum_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x1a6775590dfffdc2da036ec280627a65c57140b921d5afd11cabe913c78edcba')  # noqa: E501
    _add_morpho_reward_distributor(chain_id=ChainID.ETHEREUM, address='0x330eefa8a787552DC5cAd3C3cA644844B1E61Ddb')  # noqa: E501
    events, _ = get_decoded_events_of_transaction(evm_inquirer=ethereum_inquirer, tx_hash=tx_hash)
    user_address = ethereum_accounts[0]
    assert events == [
        EvmEvent(
            tx_ref=tx_hash,
            sequence_index=285,
            timestamp=TimestampMS(1730476199000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
            asset=A_USDT,
            amount=FVal(reward_amount := '13.56253'),
            location_label=user_address,
            notes=f'Claim {reward_amount} USDT from Morpho',
            counterparty=CPT_MORPHO,
            address=string_to_evm_address('0x330eefa8a787552DC5cAd3C3cA644844B1E61Ddb'),
        ),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x706A70067BE19BdadBea3600Db0626859Ff25D74']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_deposit_eth_and_weth_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x70df73acae65e1bb2568799d4d2cae0a0a56158383598475317832fb9066d930')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(vault_addr := string_to_evm_address('0x5A32099837D89E3a794a44fb131CBbAD41f87a8C')),
        underlying=string_to_evm_address('0x4200000000000000000000000000000000000006'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    user_address = base_accounts[0]
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1737414513000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.000014687937701214'),
        location_label=user_address,
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_ETH,
        amount=FVal(deposit1_amount := '0.030990676336768753'),
        location_label=user_address,
        notes=f'Deposit {deposit1_amount} ETH in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
        extra_data={'vault': vault_addr},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_WETH_BASE,
        amount=FVal(deposit2_amount := '0.000009323663231247'),
        location_label=user_address,
        notes=f'Deposit {deposit2_amount} WETH in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
        extra_data={'vault': vault_addr},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset(f'eip155:8453/erc20:{vault_addr}'),
        amount=FVal(receive_amount := '0.030971714651894301'),
        location_label=user_address,
        notes=f'Receive {receive_amount} exmWETH after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x38e1BE3F203eCbB3F811AF1845F9F6e46a12dd0C']])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_morpho_bundle_deposit_split_across_vaults_base(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
) -> None:

    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=string_to_evm_address('0x80D9964fEb4A507dD697b4437Fc5b25b618CE446'),
        underlying=string_to_evm_address('0x4200000000000000000000000000000000000006'),
    )
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=string_to_evm_address('0xa0E430870c4604CcfC7B38Ca7845B1FF653D0ff1'),
        underlying=string_to_evm_address('0x4200000000000000000000000000000000000006'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=(tx_hash := deserialize_evm_tx_hash('0x4b842c88b89d20ad4c4b836e35c073a79f9922705d7fdccd668a88016f6655c2')))  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1732570177000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000006784491541182')),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=A_ETH,
        amount=(deposit_amount := FVal('0.0000006171021869')),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} ETH in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=string_to_evm_address('0x23055618898e202386e6c13955a58D3C68200BFB'),
        extra_data={'vault': '0x80D9964fEb4A507dD697b4437Fc5b25b618CE446'},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset('eip155:8453/erc20:0x80D9964fEb4A507dD697b4437Fc5b25b618CE446'),
        amount=(pyth_amount := FVal('0.000000609252631973')),
        location_label=user_address,
        notes=f'Receive {pyth_amount} pythETH after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=507,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset('eip155:8453/erc20:0xa0E430870c4604CcfC7B38Ca7845B1FF653D0ff1'),
        amount=(mweth_amount := FVal('0.000000000410313744')),
        location_label=user_address,
        notes=f'Receive {mweth_amount} mwETH after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('base_accounts', [['0x21f2a9b5F420245d86E8Faa753022dA01946B13F']])
def test_vault_withdrawal_deposit_with_wallet_tokens(
        base_inquirer: BaseInquirer,
        base_accounts: list[ChecksumEvmAddress],
        allow_base_routescan: None,
) -> None:
    """Regression test for morpho transaction where a user withdraws from one vault and
    deposits into another vault, combining it with additional tokens from their wallet.
    """
    tx_hash = deserialize_evm_tx_hash('0x0dabb5eea94b244ff0b30bdfedb4b77580638b6177dd430b5699a1dd418ddd19')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(sm_usdc_addr := string_to_evm_address('0x616a4E1db48e22028f6bbf20444Cd3b8e3273738')),  # noqa: E501
        underlying=string_to_evm_address('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
    )
    _add_morpho_vault(
        chain_id=ChainID.BASE,
        vault=(mw_usdc_addr := string_to_evm_address('0xc1256Ae5FF1cf2719D4937adb3bbCCab2E00A2Ca')),  # noqa: E501
        underlying=string_to_evm_address('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=base_inquirer, tx_hash=tx_hash)
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1756363401000)),
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=(FVal('0.000002356763597462')),
        location_label=(user_address := base_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=103,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset(f'eip155:8453/erc20:{mw_usdc_addr}'),
        amount=FVal('2404.324028784031837625'),
        location_label=user_address,
        address=string_to_evm_address('0xb98c948CFA24072e58935BC004a8A7b376AE746A'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=104,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
        amount=(FVal('4.3323')),
        location_label=user_address,
        address=string_to_evm_address('0xb98c948CFA24072e58935BC004a8A7b376AE746A'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=106,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.RETURN_WRAPPED,
        asset=Asset(f'eip155:8453/erc20:{mw_usdc_addr}'),
        amount=(return_amount := FVal('2404.324028784031837625')),
        location_label=user_address,
        notes=f'Return {return_amount} mwUSDC to a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=107,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.WITHDRAWAL,
        event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
        asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
        amount=(receive_amount := FVal('2505.597173')),
        location_label=user_address,
        notes=f'Withdraw {receive_amount} USDC from a Morpho vault',
        counterparty=CPT_MORPHO,
        address=mw_usdc_addr,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=108,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=Asset('eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913'),
        amount=(deposit_amount := FVal('2509.924601')),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} USDC in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=sm_usdc_addr,
        extra_data={'vault': sm_usdc_addr},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=109,
        timestamp=timestamp,
        location=LOCATION_BASE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset(f'eip155:8453/erc20:{sm_usdc_addr}'),
        amount=(receive_amount := FVal('2439.62243914536842244')),
        location_label=user_address,
        notes=f'Receive {receive_amount} smUSDC after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('arbitrum_one_accounts', [['0x77DFFc4dd4C9fADccD5FcC1C44a7C641c9aC652a']])
def test_morpho_deposit_arbitrum(
        arbitrum_one_inquirer: EthereumInquirer,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x5233ed02fc0693a83c54d973201475a183b262e8d5a4498e45f5e3cd015b4d13')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.ARBITRUM_ONE,
        vault=(vault_addr := string_to_evm_address('0xa60643c90A542A95026C0F1dbdB0615fF42019Cf')),
        underlying=string_to_evm_address('0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=arbitrum_one_inquirer, tx_hash=tx_hash)  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1761944866000)),
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_ETH,
        amount=FVal('0.00000958025'),
        location_label=(user_address := arbitrum_one_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.INFORMATIONAL,
        event_subtype=HistoryEventSubType.APPROVE,
        asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
        amount=FVal(deposit_amount := '2000'),
        location_label=user_address,
        address=string_to_evm_address('0x9954aFB60BB5A222714c478ac86990F221788B88'),
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831'),
        amount=FVal(deposit_amount),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} USDC in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=string_to_evm_address('0x9954aFB60BB5A222714c478ac86990F221788B88'),
        extra_data={'vault': vault_addr},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=3,
        timestamp=timestamp,
        location=LOCATION_ARBITRUM_ONE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset(f'eip155:42161/erc20:{vault_addr}'),
        amount=FVal(receive_amount := '1965.512936852456890188'),
        location_label=user_address,
        notes=f'Receive {receive_amount} MCUSDC after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('polygon_pos_accounts', [['0xc1bA166cC2C249816Db1E9D543368d80095ea33F']])
def test_morpho_deposit_native_polygon(
        polygon_pos_inquirer: EthereumInquirer,
        polygon_pos_accounts: list[ChecksumEvmAddress],
) -> None:
    tx_hash = deserialize_evm_tx_hash('0x6fd0d431c6c1b3dcbd3da59055720a975a45a4099339e2187032d04b66c2cf9f')  # noqa: E501
    _add_morpho_vault(
        chain_id=ChainID.POLYGON_POS,
        vault=(vault_addr := string_to_evm_address('0x3F33F9f7e2D7cfBCBDf8ea8b870a6E3d449664c2')),
        underlying=string_to_evm_address('0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270'),
    )
    events, _ = get_decoded_events_of_transaction(evm_inquirer=polygon_pos_inquirer, tx_hash=tx_hash)  # noqa: E501
    assert events == [EvmEvent(
        tx_ref=tx_hash,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1762089389000)),
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=Asset('eip155:137/erc20:0x0000000000000000000000000000000000001010'),
        amount=FVal('0.0164379715283458'),
        location_label=(user_address := polygon_pos_accounts[0]),
        counterparty=CPT_GAS,
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=1,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.DEPOSIT,
        event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
        asset=Asset('eip155:137/erc20:0x0000000000000000000000000000000000001010'),
        amount=FVal(deposit_amount := '82'),
        location_label=user_address,
        notes=f'Deposit {deposit_amount} POL in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=string_to_evm_address('0x2d9C3A9E67c966C711208cc78b34fB9E9f8db589'),
        extra_data={'vault': vault_addr},
    ), EvmEvent(
        tx_ref=tx_hash,
        sequence_index=2,
        timestamp=timestamp,
        location=LOCATION_POLYGON_POS,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
        asset=Asset(f'eip155:137/erc20:{vault_addr}'),
        amount=FVal(receive_amount := '81.496831311534355622'),
        location_label=user_address,
        notes=f'Receive {receive_amount} compPOL after deposit in a Morpho vault',
        counterparty=CPT_MORPHO,
        address=ZERO_ADDRESS,
    )]


@pytest.mark.parametrize('base_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('case', [
    'unwrap', 'missing_log', 'wrong_wrapper', 'wrong_withdrawer', 'wrong_amount',
    'different_owner', 'partial_match', 'duplicate_receipt', 'duplicate_log', 'short_data',
    'native_input', 'previous_unwrap', 'wrong_target',
])
def test_morpho_bundler_unwrap(
        base_transaction_decoder: BaseTransactionDecoder,
        base_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    """Only a verified unwrap of the remaining vault proceeds should debit WETH and credit ETH."""
    assert isinstance(decoder := base_transaction_decoder.decoders['Morpho'], MorphoDecoder)
    transaction = replace(
        make_ethereum_transaction(),
        chain_id=ChainID.BASE,
        from_address=(user := base_accounts[0]),
        to_address=(bundler := next(iter(decoder.bundlers))),
        value=int(case == 'native_input'),
    )
    weth = A_WETH_BASE.resolve_to_evm_token()
    receipt = EvmEvent(
        tx_ref=transaction.tx_hash,
        sequence_index=1,
        timestamp=TimestampMS(0),
        location=LOCATION_BASE,
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        asset=A_ETH,
        amount=FVal(4),
        location_label=make_evm_address() if case == 'different_owner' else user,
        address=bundler,
    )
    vault_events = [
        EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=idx,
            timestamp=TimestampMS(0),
            location=LOCATION_BASE,
            event_type=event_type,
            event_subtype=event_subtype,
            asset=weth,
            amount=FVal(amount),
            location_label=user,
            counterparty=CPT_MORPHO,
            address=make_evm_address(),
        ) for idx, (event_type, event_subtype, amount) in enumerate((
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, 2),
            (HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, 5),
            (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, 2 if case == 'partial_match' else 3),  # noqa: E501
        ), start=2)
    ]
    withdraw = EvmTxReceiptLog(
        log_index=10,
        address=make_evm_address() if case == 'wrong_wrapper' else weth.evm_address,
        topics=[
            WETH_WITHDRAW_TOPIC,
            address_to_bytes32(make_evm_address() if case == 'wrong_withdrawer' else bundler),
        ],
        data=(4 * 10**18 + int(case == 'wrong_amount')).to_bytes(32, 'big'),
    )
    if case == 'previous_unwrap':
        vault_events.append(EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=5,
            timestamp=TimestampMS(0),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=weth,
            amount=FVal(4),
            location_label=user,
            counterparty=CPT_WETH,
            address=weth.evm_address,
        ))
    elif case == 'wrong_target':
        transaction = replace(transaction, to_address=(target := make_evm_address()))
        receipt.address = target
        withdraw.topics[1] = address_to_bytes32(target)
    elif case == 'short_data':
        withdraw = replace(withdraw, data=withdraw.data[1:])

    events = [receipt, *vault_events]
    logs = [withdraw] if case != 'missing_log' else []
    if case == 'duplicate_receipt':
        events.append(copy(receipt))
        events[-1].sequence_index = 5
    elif case == 'duplicate_log':
        logs.append(replace(withdraw, log_index=11))

    result = decoder._remove_unneeded_bundler_events(transaction, events, logs)
    if case != 'unwrap':
        assert result == (events if case == 'wrong_target' else vault_events)
        assert receipt.event_type == HistoryEventType.RECEIVE
        return

    assert sorted(result, key=lambda event: event.sequence_index) == [
        *vault_events, EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=5,
            timestamp=TimestampMS(0),
            location=LOCATION_BASE,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.RETURN_WRAPPED,
            asset=weth,
            amount=FVal(4),
            location_label=user,
            address=weth.evm_address,
            counterparty=CPT_WETH,
            notes='Unwrap 4 WETH',
        ), EvmEvent(
            tx_ref=transaction.tx_hash,
            sequence_index=6,
            timestamp=TimestampMS(0),
            location=LOCATION_BASE,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.REDEEM_WRAPPED,
            asset=A_ETH,
            amount=FVal(4),
            location_label=user,
            address=bundler,
            counterparty=CPT_WETH,
            notes='Receive 4 ETH',
        ),
    ]
    assert decoder._remove_unneeded_bundler_events(transaction, result, logs) == result
