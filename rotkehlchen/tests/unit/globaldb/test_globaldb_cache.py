import datetime
import json
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, _Call, call, patch

import pytest
import requests
from freezegun import freeze_time

from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.ethereum.modules.convex.convex_cache import (
    query_convex_data,
    read_convex_data_from_cache,
)
from rotkehlchen.chain.ethereum.utils import should_update_protocol_cache
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import (
    query_balancer_data,
    read_balancer_pools_and_gauges_from_cache,
)
from rotkehlchen.chain.evm.decoding.balancer.snapshot import ensure_balancer_snapshot
from rotkehlchen.chain.evm.decoding.beefy_finance.constants import CPT_BEEFY_FINANCE
from rotkehlchen.chain.evm.decoding.beefy_finance.utils import query_beefy_vaults
from rotkehlchen.chain.evm.decoding.curve.constants import (
    CPT_CURVE,
    CURVE_ADDRESS_PROVIDER,
    CURVE_API_URL,
    CURVE_CHAIN_ID,
)
from rotkehlchen.chain.evm.decoding.curve.curve_cache import (
    _query_curve_data_from_chain,
    read_curve_pools_and_gauges,
)
from rotkehlchen.chain.evm.decoding.gearbox.constants import (
    CHAIN_ID_TO_DATA_COMPRESSOR,
    CPT_GEARBOX,
)
from rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache import (
    GearboxPoolData,
    get_gearbox_pool_tokens,
    query_gearbox_data,
    read_gearbox_data_from_cache,
    read_gearbox_farming_token_to_pool_addresses,
)
from rotkehlchen.chain.evm.decoding.morpho.constants import CPT_MORPHO
from rotkehlchen.chain.evm.decoding.morpho.utils import query_morpho_vaults
from rotkehlchen.chain.evm.decoding.superfluid.utils import (
    _get_token_list as get_superfluid_token_list,
    query_superfluid_tokens,
)
from rotkehlchen.chain.evm.decoding.velodrome.constants import (
    CPT_AERODROME,
    CPT_VELODROME,
    VOTER_ABI,
    VOTER_ADDRESSES,
)
from rotkehlchen.chain.evm.decoding.velodrome.velodrome_cache import (
    POOL_DATA_CHUNK_SIZE,
    VelodromePoolData,
    query_velodrome_data_from_chain,
    query_velodrome_like_data,
    read_aerodrome_pools_and_gauges_from_cache,
    read_velodrome_pools_and_gauges_from_cache,
    save_velodrome_pool_to_cache,
)
from rotkehlchen.chain.evm.types import RemoteDataQueryStatus, string_to_evm_address
from rotkehlchen.chain.optimism.modules.velodrome.constants import A_VELO
from rotkehlchen.chain.optimism.modules.velodrome.decoder import VelodromeDecoder
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.constants.timing import WEEK_IN_SECONDS
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.filtering import AddressbookFilterQuery
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.globaldb.cache import (
    globaldb_get_general_cache_values,
    globaldb_set_general_cache_values,
)
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.tests.conftest import TestEnvironment, requires_env
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.tests.utils.mock import MockResponse
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    AddressbookEntry,
    CacheType,
    ChainID,
    SupportedBlockchain,
    TokenKind,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.chain.evm.decoding.interfaces import ReloadableDecoderMixin
    from rotkehlchen.chain.optimism.decoding.decoder import OptimismTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

CURVE_EXPECTED_LP_TOKENS_TO_POOLS = {
    # first 2 are registry pools
    '0x6c3F90f043a72FA612cbac8115EE7e52BDe6E490': '0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7',
    '0xFd2a8fA60Abd58Efe3EeE34dd494cD491dC14900': '0xDeBF20617708857ebe4F679508E7b7863a8A8EeE',
}

CURVE_EXPECTED_POOL_COINS = {
    # first 2 are registry pools
    '0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7': [
        '0x6B175474E89094C44Da98b954EedeAC495271d0F',
        '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48',
        '0xdAC17F958D2ee523a2206206994597C13D831ec7',
    ],
    '0xDeBF20617708857ebe4F679508E7b7863a8A8EeE': [
        '0x028171bCA77440897B824Ca71D1c56caC55b68A3',
        '0xBcca60bB61934080951369a648Fb03DF4F96263C',
        '0x3Ed3B47Dd13EC9a98b44e6204A523E766B225811',
    ],
}

CURVE_EXPECTED_GAUGES = {
    '0xbFcF63294aD7105dEa65aA58F8AE5BE2D9d0952A',
    '0xd662908ADA2Ea1916B3318327A97eB18aD588b5d',
}

CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_API = [
    AddressbookEntry(
        address=string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7'),
        name='Curve.fi DAI/USDC/USDT',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xbFcF63294aD7105dEa65aA58F8AE5BE2D9d0952A'),
        name='Curve gauge for Curve.fi DAI/USDC/USDT',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
        name='Curve.fi aDAI/aUSDC/aUSDT',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xd662908ADA2Ea1916B3318327A97eB18aD588b5d'),
        name='Curve gauge for Curve.fi aDAI/aUSDC/aUSDT',
        blockchain=SupportedBlockchain.ETHEREUM,
    ),
]

CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_CHAIN = [
    AddressbookEntry(
        address=string_to_evm_address('0xbEbc44782C7dB0a1A60Cb6fe97d0b483032FF1C7'),
        name='3pool',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xbFcF63294aD7105dEa65aA58F8AE5BE2D9d0952A'),
        name='Curve gauge for 3pool',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xDeBF20617708857ebe4F679508E7b7863a8A8EeE'),
        name='aave',
        blockchain=SupportedBlockchain.ETHEREUM,
    ), AddressbookEntry(
        address=string_to_evm_address('0xd662908ADA2Ea1916B3318327A97eB18aD588b5d'),
        name='Curve gauge for aave',
        blockchain=SupportedBlockchain.ETHEREUM,
    ),
]

VELODROME_SOME_EXPECTED_POOLS = {
    string_to_evm_address('0x904f14F9ED81d0b0a40D8169B28592aac5687158'),
    string_to_evm_address('0x7A7f1187c4710010DB17d0a9ad3fcE85e6ecD90a'),
    string_to_evm_address('0x8134A2fDC127549480865fB8E5A9E8A8a95a54c5'),
    string_to_evm_address('0x6e6046E9b5E3D90eac2ABbA610bcA725834Ca5b3'),
    string_to_evm_address('0x58e6433A6903886E440Ddf519eCC573c4046a6b2'),
}

VELODROME_SOME_EXPECTED_GAUGES = {
    string_to_evm_address('0x91f2e5c009D3742188FA77619582402681d73f98'),
    string_to_evm_address('0xeC9df85F362D3EBc4b9CA0eD7d7fDecF8Cfbdeb8'),
    string_to_evm_address('0x84195De69B8B131ddAa4Be4F75633fCD7F430b7c'),
    string_to_evm_address('0xbcD875fADEd3D2b9458EA6b86Bd5283075D78a06'),
    string_to_evm_address('0x8329c9c93B63dB8a56a3b9a0c44c2edAbD6572A8'),
}

VELODROME_SOME_EXPECTED_ASSETS = [
    'eip155:10/erc20:0x7A7f1187c4710010DB17d0a9ad3fcE85e6ecD90a',  # RED/VELO pool token
    'eip155:10/erc20:0x7F5c764cBc14f9669B88837ca1490cCa17c31607',  # USDC
    A_VELO.identifier,
]

GEARBOX_SOME_EXPECTED_POOLS = {
    string_to_evm_address('0xda00000035fef4082F78dEF6A8903bee419FbF8E'),
    string_to_evm_address('0xda00010eDA646913F273E10E7A5d1F659242757d'),
    string_to_evm_address('0xda0002859B2d05F66a753d8241fCDE8623f26F4f'),
    string_to_evm_address('0x1DC0F3359a254f876B37906cFC1000A35Ce2d717'),
    string_to_evm_address('0x31426271449F60d37Cc5C9AEf7bD12aF3BdC7A94'),
}

GEARBOX_SOME_EXPECTED_ASSETS = [
    'eip155:1/erc20:0xda00000035fef4082F78dEF6A8903bee419FbF8E',
    'eip155:1/erc20:0xc411dB5f5Eb3f7d552F9B8454B2D74097ccdE6E3',
    'eip155:1/erc20:0xe753260F1955e8678DCeA8887759e07aa57E8c54',
    'eip155:1/erc20:0xda00010eDA646913F273E10E7A5d1F659242757d',
    'eip155:1/erc20:0x31426271449F60d37Cc5C9AEf7bD12aF3BdC7A94',
    'eip155:1/erc20:0x865377367054516e17014CcdED1e7d814EDC9ce4',
]

VELODROME_SOME_EXPECTED_ADDRESBOOK_ENTRIES = [
    AddressbookEntry(
        address=string_to_evm_address('0x904f14F9ED81d0b0a40D8169B28592aac5687158'),
        name='Velodrome pool sAMMV2-opxveVELO/VELO',
        blockchain=SupportedBlockchain.OPTIMISM,
    ), AddressbookEntry(
        address=string_to_evm_address('0x7A7f1187c4710010DB17d0a9ad3fcE85e6ecD90a'),
        name='Velodrome pool vAMMV2-RED/VELO',
        blockchain=SupportedBlockchain.OPTIMISM,
    ), AddressbookEntry(
        address=string_to_evm_address('0x8134A2fDC127549480865fB8E5A9E8A8a95a54c5'),
        name='Velodrome pool vAMMV2-USDC/VELO',
        blockchain=SupportedBlockchain.OPTIMISM,
    ), AddressbookEntry(
        address=string_to_evm_address('0x6e6046E9b5E3D90eac2ABbA610bcA725834Ca5b3'),
        name='Velodrome pool vAMMV2-UNLOCK/VELO',
        blockchain=SupportedBlockchain.OPTIMISM,
    ), AddressbookEntry(
        address=string_to_evm_address('0x58e6433A6903886E440Ddf519eCC573c4046a6b2'),
        name='Velodrome pool vAMMV2-WETH/VELO',
        blockchain=SupportedBlockchain.OPTIMISM,
    ),
]

BALANCER_SOME_EXPECTED_POOLS = {string_to_evm_address('0xf01b0684C98CD7aDA480BFDF6e43876422fa1Fc1')}  # noqa: E501

BALANCER_SOME_EXPECTED_GAUGES = {string_to_evm_address('0xdf54d2Dd06F8Be3B0c4FfC157bE54EC9cca91F3C')}  # noqa: E501


def get_velodrome_addressbook_entries(optimism_inquirer):
    with GlobalDBHandler().conn.read_ctx() as cursor:
        return DBAddressbook(optimism_inquirer.database).get_addressbook_entries(
            cursor=cursor,
            filter_query=AddressbookFilterQuery.make(),
        )[0]


def address_in_addressbook(address, cursor):
    return cursor.execute('SELECT address FROM address_book WHERE address=?', (address,)).fetchone() is not None  # noqa: E501


def make_call_object(protocol: str, chain: ChainID, processed: int, total: int) -> _Call:
    """Create a call object for the given protocol, chain, processed and total."""
    return call(
        message_type=WSMessageType.PROGRESS_UPDATES,
        data={
            'protocol': protocol,
            'chain': chain,
            'subtype': str(ProgressUpdateSubType.PROTOCOL_CACHE_UPDATES),
            'processed': processed,
            'total': total,
        },
    )


@pytest.mark.parametrize('chain_id', [ChainID.OPTIMISM, ChainID.BASE])
@pytest.mark.parametrize('pool_case', ['cached', 'empty', 'new_with_skipped_tail'])
@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_velodrome_cache_progress(database, chain_id, pool_case):
    """Only start progress for uncached pools, and finish despite a skipped tail."""
    existing_pools = {make_evm_address() for _ in range(67)}
    raw_pools = [[address, 'cached pool', 18, 0, -1, *([ZERO_ADDRESS] * 13)] for address in existing_pools]  # noqa: E501
    new_address = make_evm_address()
    if pool_case == 'empty':
        raw_pools = []
    elif pool_case == 'new_with_skipped_tail':
        raw_pools.insert(0, [new_address, 'new pool', 18, 0, -1, *([ZERO_ADDRESS] * 13)])
        raw_pools.append(['invalid address'])

    inquirer = MagicMock(database=database, chain_id=chain_id)
    with (
        patch('rotkehlchen.chain.evm.contracts.EvmContract.call', return_value=raw_pools) as query,
        patch.object(database.msg_aggregator, 'add_message') as messages,
    ):
        pools = query_velodrome_data_from_chain(
            inquirer=inquirer,
            existing_pools=existing_pools,
            msg_aggregator=database.msg_aggregator,
            reload_all=False,
        )

    query.assert_called_once_with(
        node_inquirer=inquirer,
        method_name='all',
        arguments=[POOL_DATA_CHUNK_SIZE, 67, 0],
    )
    if pool_case != 'new_with_skipped_tail':
        assert pools == []
        messages.assert_not_called()
        return

    assert [pool.pool_address for pool in pools] == [new_address]
    protocol = CPT_VELODROME if chain_id == ChainID.OPTIMISM else CPT_AERODROME
    assert messages.call_args_list == [
        make_call_object(protocol, chain_id, processed=0, total=1),
        make_call_object(protocol, chain_id, processed=1, total=1),
    ]
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert new_address in globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.VELODROME_POOL_ADDRESS if chain_id == ChainID.OPTIMISM else CacheType.AERODROME_POOL_ADDRESS,),  # noqa: E501
        )


@pytest.mark.parametrize('chain_id', [ChainID.OPTIMISM, ChainID.BASE])
def test_velodrome_cache_chunk_halving(database: DBHandler, chain_id: ChainID) -> None:
    """A chunk that exceeds the gas limit is retried with half the size instead of ending the
    query, so the concentrated liquidity pools listed after the v2 pools are still found.
    The failure happens after a full page of v2 pools, as it does on chain."""
    v2_pools = [make_evm_address() for _ in range(POOL_DATA_CHUNK_SIZE)]
    cl_pool = make_evm_address()
    raw_v2 = [[address, 'vAMM-A/B', 18, 0, -1, *([ZERO_ADDRESS] * 13)] for address in v2_pools]
    raw_cl = [cl_pool, '', 0, 0, 200, *([ZERO_ADDRESS] * 13)]
    calls: list[list[int]] = []

    def mock_call(contract: Any, node_inquirer: Any, method_name: str, arguments: list[int], **kwargs: Any) -> list[Any]:  # pylint: disable=unused-argument  # noqa: E501
        calls.append(arguments)
        limit, offset = arguments[0], arguments[1]
        if offset == 0:
            return raw_v2  # a full first page of v2 pools
        if limit >= 100:
            raise RemoteError(
                'gas limit error',
                cause=FailureCause.NETWORK,
            )  # the CL region needs smaller chunks
        return [raw_cl] if offset == POOL_DATA_CHUNK_SIZE else []

    inquirer = MagicMock(database=database, chain_id=chain_id)
    with (
        patch('rotkehlchen.chain.evm.contracts.EvmContract.call', new=mock_call),
        patch.object(database.msg_aggregator, 'add_message'),
    ):
        pools = query_velodrome_data_from_chain(
            inquirer=inquirer,
            existing_pools=set(),
            msg_aggregator=database.msg_aggregator,
            reload_all=True,
        )

    # the chunk of 62 returns fewer than 62 pools, so it is the last one
    assert calls == [[500, 0, 0], [500, 500, 0], [250, 500, 0], [125, 500, 0], [62, 500, 0]]
    assert [pool.pool_address for pool in pools] == [*v2_pools, cl_pool]
    assert pools[0].tick_spacing == 0
    assert pools[-1].tick_spacing == 200
    assert pools[-1].pool_name == 'CL200'
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert cl_pool in globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.VELODROME_POOL_ADDRESS if chain_id == ChainID.OPTIMISM else CacheType.AERODROME_POOL_ADDRESS,),  # noqa: E501
        )
        assert cursor.execute(
            'SELECT name FROM address_book WHERE address=?', (cl_pool,),
        ).fetchone()[0] == f"{'Velodrome' if chain_id == ChainID.OPTIMISM else 'Aerodrome'} pool CL200"  # noqa: E501


def test_velodrome_cache_backfills_gauges_of_cached_pools(database: DBHandler) -> None:
    """A pool cached before its gauge existed must get the gauge on the next refresh, even
    though the pool itself is skipped as already cached. Otherwise the gauge's reward claims
    decode as plain receives. Uses the Aerodrome CL pool from the 1.44.1 report, whose claim
    tx 0x085c26cf4bccee36eaaf4bb550c23c6a825dfe1cd7b537ed99ff9459a1bdc26d stayed a receive."""
    voter_pools = {  # pool -> gauge, in the order the voter lists them, taken from chain
        (known_pool := string_to_evm_address('0x723AEf6543aecE026a15662Be4D3fb3424D502A9')): (known_gauge := string_to_evm_address('0x50f0249B824033Cf0AF0C8b9fe1c67c2842A34d5')),  # noqa: E501
        (pool := string_to_evm_address('0xCCd9cC53b63662088c738B8BC06E9078Fb8D9ad4')): (gauge := string_to_evm_address('0x491300eC768Cf28B13A8d3BbFd87713dD728b0AD')),  # noqa: E501
    }
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.executemany(
            'DELETE FROM general_cache WHERE value=?',
            [(address,) for address in (*voter_pools, *voter_pools.values())],
        )
    for pool_address, gauge_address in ((known_pool, known_gauge), (pool, None)):
        save_velodrome_pool_to_cache(database=database, pool=VelodromePoolData(
            pool_address=pool_address,
            pool_name='CL100',
            fee_address=None,
            bribe_address=None,
            gauge_address=gauge_address,
            chain_id=ChainID.BASE,
        ))

    voter = EvmContract(address=VOTER_ADDRESSES[ChainID.BASE], abi=VOTER_ABI)
    voter_answers: dict[str, Callable[..., str]] = {
        'pools': list(voter_pools).__getitem__,
        'gauges': voter_pools.__getitem__,
        'gaugeToFees': {gauge: (fee := string_to_evm_address('0xa3dd24A326bfC34940AFA330AAa414B126B3d7bf'))}.__getitem__,  # noqa: E501
        'gaugeToBribe': {gauge: (bribe := string_to_evm_address('0x7bbf352902a5e4913DB87F31dDa66A7A76039Cd1'))}.__getitem__,  # noqa: E501
    }
    queried_methods: list[str] = []

    def mock_multicall(calls: list[tuple[str, str]], calls_chunk_size: int) -> list[bytes]:  # pylint: disable=unused-argument
        results: list[bytes] = []
        for address, data in calls:
            assert address == voter.address
            function, arguments = voter.decode_input_data(bytes.fromhex(data.removeprefix('0x')))
            queried_methods.append(function.fn_name)
            results.append(bytes.fromhex(voter_answers[function.fn_name](*arguments.values())[2:]).rjust(32, b'\0'))  # noqa: E501
        return results

    def mock_call(contract: Any, node_inquirer: Any, method_name: str, arguments: Any = None, **kwargs: Any) -> Any:  # pylint: disable=unused-argument  # noqa: E501
        if method_name == 'length':
            return len(voter_pools)
        # sugar lists the cached pool with its gauge, which the pool pass skips
        return [[pool, '', 0, 0, 100, *([ZERO_ADDRESS] * 8), gauge, *([ZERO_ADDRESS] * 4)]] if arguments[1] == 0 else []  # noqa: E501

    inquirer = MagicMock(database=database, chain_id=ChainID.BASE, multicall=mock_multicall)
    with patch('rotkehlchen.chain.evm.contracts.EvmContract.call', new=mock_call):
        for reload_all in (True, False):
            queried_methods.clear()
            query_velodrome_like_data(
                inquirer=inquirer,
                cache_type=CacheType.AERODROME_POOL_ADDRESS,
                msg_aggregator=database.msg_aggregator,
                reload_all=reload_all,
            )
            if reload_all:  # only the gauge missing from the cache has its fee/bribe queried
                assert queried_methods == ['pools', 'pools', 'gauges', 'gauges', 'gaugeToFees', 'gaugeToBribe']  # noqa: E501
            else:  # nothing is missing any more
                assert queried_methods == ['pools', 'pools', 'gauges', 'gauges']

    assert read_aerodrome_pools_and_gauges_from_cache()[1] >= {known_gauge, gauge}
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert fee in globaldb_get_general_cache_values(cursor=cursor, key_parts=(CacheType.AERODROME_GAUGE_FEE_ADDRESS,))  # noqa: E501
        assert bribe in globaldb_get_general_cache_values(cursor=cursor, key_parts=(CacheType.AERODROME_GAUGE_BRIBE_ADDRESS,))  # noqa: E501
        assert cursor.execute(
            'SELECT name FROM address_book WHERE address=?', (gauge,),
        ).fetchone()[0] == 'Gauge for Aerodrome pool CL100'


@pytest.mark.parametrize('reload_all', [True, False])
def test_velodrome_cache_gauge_backfill_failure(database, reload_all):
    """A failed voter backfill fails a forced refresh, since that is how users recover a
    missing gauge, while an automatic refresh only logs it and keeps the new pools."""
    with (
        patch('rotkehlchen.chain.evm.decoding.velodrome.velodrome_cache.query_velodrome_data_from_chain', return_value=[]),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.velodrome.velodrome_cache.backfill_velodrome_gauges_from_voter', side_effect=RemoteError('voter unavailable', cause=FailureCause.NETWORK)),  # noqa: E501
    ):
        inquirer = MagicMock(database=database, chain_id=ChainID.BASE, chain_name='base')
        if reload_all:
            with pytest.raises(RemoteError, match='Failed to backfill base gauges from the voter: voter unavailable'):  # noqa: E501
                query_velodrome_like_data(
                    inquirer=inquirer,
                    cache_type=CacheType.AERODROME_POOL_ADDRESS,
                    msg_aggregator=database.msg_aggregator,
                    reload_all=reload_all,
                )
        else:
            assert query_velodrome_like_data(
                inquirer=inquirer,
                cache_type=CacheType.AERODROME_POOL_ADDRESS,
                msg_aggregator=database.msg_aggregator,
                reload_all=reload_all,
            ) is None


def test_curve_cache_progress():
    """Notify after each attempted pool, including cached and unavailable pools."""
    inquirer = MagicMock(chain_id=ChainID.OPTIMISM)
    messages = MagicMock()
    address = make_evm_address()
    query = MagicMock(
        side_effect=[3, address, RemoteError('pool unavailable', cause=FailureCause.NETWORK)],
    )
    call_order = MagicMock()
    call_order.attach_mock(query, 'query')
    call_order.attach_mock(messages.add_message, 'notify')
    with patch('rotkehlchen.chain.evm.contracts.EvmContract.call', new=query):
        assert _query_curve_data_from_chain(
            evm_inquirer=inquirer,
            existing_pools={address},
            msg_aggregator=messages,
            reload_all=False,
        ) == []

    assert [call[0] for call in call_order.mock_calls] == [
        'query', 'query', 'notify', 'query', 'notify',
    ]
    assert messages.add_message.call_args_list == [
        make_call_object(CPT_CURVE, ChainID.OPTIMISM, processed=1, total=2),
        make_call_object(CPT_CURVE, ChainID.OPTIMISM, processed=2, total=2),
    ]


@pytest.mark.parametrize('pool_count', [0, 1])
def test_curve_cache_progress_no_remaining_pools(pool_count):
    """Do not publish progress when cached pools meet or exceed the registry count."""
    inquirer = MagicMock(chain_id=ChainID.OPTIMISM)
    messages = MagicMock()
    with patch(
        'rotkehlchen.chain.evm.contracts.EvmContract.call', return_value=pool_count,
    ) as query:
        assert _query_curve_data_from_chain(
            evm_inquirer=inquirer,
            existing_pools={make_evm_address()},
            msg_aggregator=messages,
            reload_all=False,
        ) == []

    query.assert_called_once_with(node_inquirer=inquirer, method_name='pool_count')
    messages.add_message.assert_not_called()


def test_curve_cache_progress_finishes_after_saving():
    """The completion notification must only be sent after new pools are persisted."""
    inquirer = MagicMock(chain_id=ChainID.OPTIMISM)
    inquirer.contracts.contract_by_address.return_value.call.return_value = make_evm_address()
    messages = MagicMock()
    pool = MagicMock()
    query_pool = MagicMock(return_value=pool)
    save = MagicMock()
    call_order = MagicMock()
    call_order.attach_mock(query_pool, 'query_pool')
    call_order.attach_mock(save, 'save')
    call_order.attach_mock(messages.add_message, 'notify')
    with (
        patch('rotkehlchen.chain.evm.contracts.EvmContract.call', return_value=1),
        patch(
            'rotkehlchen.chain.evm.decoding.curve.curve_cache._query_curve_pool',
            new=query_pool,
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.curve.curve_cache._save_curve_data_to_cache',
            new=save,
        ),
    ):
        assert _query_curve_data_from_chain(
            evm_inquirer=inquirer,
            existing_pools=set(),
            msg_aggregator=messages,
            reload_all=False,
        ) == [pool]

    assert [call[0] for call in call_order.mock_calls] == ['query_pool', 'save', 'notify']


@pytest.mark.parametrize('query_result', ['empty', 'failed', 'success'])
def test_morpho_cache_progress(globaldb, query_result):
    """Discovery must succeed before publishing progress; processing still finishes."""
    address, underlying = make_evm_address(), make_evm_address()
    vaults = [] if query_result == 'empty' else [{'address': address, 'asset': {'address': underlying}}]  # noqa: E501
    responses = [MockResponse(text=json.dumps({'data': {'vaults': {'items': vaults}}}), status_code=200)]  # noqa: E501
    if query_result == 'failed':
        responses.append(requests.RequestException('second query failed'))
    else:
        responses.append(MockResponse(text=json.dumps({'data': {'vaultV2s': {'items': []}}}), status_code=200))  # noqa: E501

    messages = MagicMock()
    with patch('requests.post', side_effect=responses) as query:
        query_morpho_vaults(chain_id=ChainID.BASE, msg_aggregator=messages)

    assert query.call_count == 2
    with globaldb.conn.read_ctx() as cursor:
        cached = globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.MORPHO_VAULTS, str(ChainID.BASE.serialize())),
        )
    if query_result == 'success':
        assert f'{address},{underlying}' in cached
        assert messages.add_message.call_args_list[-1] == make_call_object(
            CPT_MORPHO, ChainID.BASE, processed=1, total=1,
        )
    else:
        assert f'{address},{underlying}' not in cached
        messages.add_message.assert_not_called()


def test_morpho_cache_progress_finishes_after_saving(globaldb):  # pylint: disable=unused-argument
    """The completion notification must only be sent after vaults are persisted."""
    address, underlying = make_evm_address(), make_evm_address()
    messages = MagicMock()
    save = MagicMock()
    call_order = MagicMock()
    call_order.attach_mock(save, 'save')
    call_order.attach_mock(messages.add_message, 'notify')
    with (
        patch(
            'rotkehlchen.chain.evm.decoding.morpho.utils._query_morpho_vaults_api',
            return_value=[{'address': address, 'asset': {'address': underlying}}],
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.morpho.utils.globaldb_set_general_cache_values',
            new=save,
        ),
    ):
        query_morpho_vaults(chain_id=ChainID.BASE, msg_aggregator=messages)

    assert [call[0] for call in call_order.mock_calls] == ['save', 'notify']


@pytest.mark.parametrize('query_result', ['cached', 'failed'])
def test_gearbox_cache_progress(globaldb, query_result):  # pylint: disable=unused-argument
    """Cached-only discovery and a later RPC failure must not leave a pending update."""
    address, underlying, token = make_evm_address(), make_evm_address(), make_evm_address()
    pools = [[address, underlying, 0, 0, 'pool', *([0] * 18), []]]
    if query_result == 'failed':
        pools.append([make_evm_address(), underlying, 0, 0, 'pool', *([0] * 18), [[ZERO_ADDRESS, token]]])  # noqa: E501
    messages = MagicMock()
    inquirer = MagicMock(chain_id=ChainID.ETHEREUM)
    inquirer.contracts.contract.return_value.call.return_value = pools
    inquirer.multicall_2.side_effect = RemoteError(
        'second pool failed',
        cause=FailureCause.NETWORK,
    )
    with (
        patch('rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache.get_existing_pools', return_value={address} if query_result == 'cached' else set()),  # noqa: E501
        patch('rotkehlchen.chain.evm.contracts.EvmContract.encode', return_value='0x'),
    ):
        result = query_gearbox_data(
            inquirer=inquirer,
            cache_type=CacheType.GEARBOX_POOL_ADDRESS,
            msg_aggregator=messages,
            reload_all=False,
        )

    inquirer.contracts.contract.return_value.call.assert_called_once_with(
        node_inquirer=inquirer, method_name='getPoolsV3List',
    )
    if query_result == 'failed':
        assert result is None
        inquirer.multicall_2.assert_called_once()
    else:
        assert result == []
        inquirer.multicall_2.assert_not_called()
    messages.add_message.assert_not_called()


def test_gearbox_cache_progress_finishes_after_saving(globaldb):  # pylint: disable=unused-argument
    """Progress precedes each pool's registration; completion follows the last
    registration and the cache save."""
    inquirer = MagicMock(chain_id=ChainID.ETHEREUM)
    messages = MagicMock()
    pools = [GearboxPoolData(
        pool_address=make_evm_address(),
        pool_name='pool',
        farming_pool_token=None,
        lp_tokens=set(),
    ) for _ in range(2)]
    register, save, call_order = MagicMock(), MagicMock(), MagicMock()
    call_order.attach_mock(register, 'register')
    call_order.attach_mock(save, 'save')
    call_order.attach_mock(messages.add_message, 'notify')
    with (
        patch(
            'rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache.query_gearbox_data_from_chain',
            return_value=pools,
        ),
        patch('rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache.register_token', new=register),
        patch(
            'rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache.save_gearbox_data_to_cache',
            new=save,
        ),
    ):
        assert query_gearbox_data(
            inquirer=inquirer,
            cache_type=CacheType.GEARBOX_POOL_ADDRESS,
            msg_aggregator=messages,
            reload_all=False,
        ) == pools

    assert [call[0] for call in call_order.mock_calls] == ['notify', 'register', 'register', 'save', 'notify']  # noqa: E501
    assert messages.add_message.call_args_list == [
        make_call_object(CPT_GEARBOX, ChainID.ETHEREUM, processed=1, total=2),
        make_call_object(CPT_GEARBOX, ChainID.ETHEREUM, processed=2, total=2),
    ]


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_velodrome_cache(optimism_inquirer):
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        # make sure that velodrome cache is clear of expected pools and gauges
        for pool in VELODROME_SOME_EXPECTED_POOLS | VELODROME_SOME_EXPECTED_GAUGES:
            write_cursor.execute(f"DELETE FROM general_cache WHERE value LIKE '%{pool}%'")
            write_cursor.execute('DELETE FROM address_book WHERE address=?', (pool,))

        for asset in VELODROME_SOME_EXPECTED_ASSETS:
            write_cursor.execute('DELETE FROM assets WHERE identifier=?', (asset,))

    pools, gauges = read_velodrome_pools_and_gauges_from_cache()
    assert not pools & VELODROME_SOME_EXPECTED_POOLS
    assert not gauges & VELODROME_SOME_EXPECTED_GAUGES
    addressbook_entries = get_velodrome_addressbook_entries(optimism_inquirer)
    assert not any(entry in addressbook_entries for entry in VELODROME_SOME_EXPECTED_ADDRESBOOK_ENTRIES)  # noqa: E501
    call_count = 0

    def make_mock_call_contract(force_refresh: bool) -> Callable:
        def mock_call_contract(contract, node_inquirer, method_name, **kwargs):
            """Limit pool query to only the first five pools"""
            nonlocal call_count
            if method_name == 'all':
                if force_refresh is True:
                    assert kwargs['arguments'] == [POOL_DATA_CHUNK_SIZE, 0, 0]  # starts from the beginning  # noqa: E501
                    return []  # don't return any pools. Will test the rest of the pool processing when force_refresh is False  # noqa: E501

                if call_count > 0:
                    return []  # only do a single chunk

                assert kwargs['arguments'] == [POOL_DATA_CHUNK_SIZE, 1402, 0]  # only tries to query new pools  # noqa: E501
                kwargs['arguments'] = [5, 0, 0]  # Only query the first 5 pools for simpler testing
                call_count += 1

            return node_inquirer.call_contract(
                contract_address=contract.address,
                abi=contract.abi,
                method_name=method_name,
                **kwargs,
            )

        return mock_call_contract

    for force_refresh in (True, False):
        with (
            patch(target='rotkehlchen.chain.evm.contracts.EvmContract.call', new=make_mock_call_contract(force_refresh)),  # noqa: E501
            patch.object(optimism_inquirer.database.msg_aggregator, 'add_message'),
            patch('rotkehlchen.chain.evm.node_inquirer.should_update_protocol_cache', return_value=True),  # noqa: E501
            patch('rotkehlchen.chain.evm.decoding.velodrome.velodrome_cache.backfill_velodrome_gauges_from_voter'),  # the sugar pool pass is tested here  # noqa: E501
        ):
            optimism_inquirer.ensure_cache_data_is_updated(
                cache_type=CacheType.VELODROME_POOL_ADDRESS,
                query_method=query_velodrome_like_data,
                force_refresh=force_refresh,
            )  # populates cache, addressbook and assets tables

    pools, gauges = read_velodrome_pools_and_gauges_from_cache()
    assert pools >= VELODROME_SOME_EXPECTED_POOLS
    assert gauges >= VELODROME_SOME_EXPECTED_GAUGES
    addressbook_entries = get_velodrome_addressbook_entries(optimism_inquirer)
    assert all(entry in addressbook_entries for entry in VELODROME_SOME_EXPECTED_ADDRESBOOK_ENTRIES)  # noqa: E501


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_velodrome_cache_with_no_symbol(
        optimism_transaction_decoder: OptimismTransactionDecoder,
) -> None:
    """Test a concentrated liquidity pool, which is not an ERC20 token. No pool token should
    be created for it, but its underlying tokens should be created and remembered."""
    assert GlobalDBHandler.get_evm_token(
        address=(pool_address := string_to_evm_address('0xf05cEd0a8dd4e51ecC87B82efF1D6D4Eb38aa277')),  # noqa: E501
        chain_id=ChainID.OPTIMISM,
    ) is None

    assert (velodrome_decoder := optimism_transaction_decoder.decoders.get('Velodrome')) is not None  # noqa: E501
    assert isinstance(velodrome_decoder, VelodromeDecoder)
    velodrome_decoder._ensure_pool_tokens_exist(pool_address=pool_address)

    assert GlobalDBHandler.get_evm_token(address=pool_address, chain_id=ChainID.OPTIMISM) is None
    assert (tokens := velodrome_decoder.cl_pool_tokens.get(pool_address)) is not None
    assert [
        GlobalDBHandler.get_evm_token(address=address, chain_id=ChainID.OPTIMISM).symbol  # type: ignore[union-attr]  # tokens were just created
        for address in tokens
    ] == ['WETH', 'superETH']


@pytest.mark.vcr
def test_convex_cache(ethereum_inquirer):
    """Test convex pools querying and caching mechanism"""
    convex_expected_pools = {  # some expected pools
        string_to_evm_address('0x49Dd6BCf56ABBE00DbB816EF6664c4cf5bdd81A1'): 'dYFIETH-f',
        string_to_evm_address('0xDe91Bf29ADF79FbfbbF0d646EAf024c0CB9fac25'): 'crvstUSDT-f',
        string_to_evm_address('0x62f3C96017F2Ba9D83BD70500B738FEEebc5FFc6'): 'crvSTBT-f',
        string_to_evm_address('0xFe4aC9cd3892BACbeA12C9185a577164f56831fD'): 'ETHxfrxETH-f',
    }.items()
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        # make sure that convex cache is clear of expected pools
        for pool, _ in convex_expected_pools:
            write_cursor.execute('DELETE FROM general_cache WHERE value=?', (pool,))
            write_cursor.execute(f"DELETE FROM unique_cache WHERE key LIKE '%{pool}%'")

    assert not read_convex_data_from_cache()[0].items() & convex_expected_pools

    ethereum_inquirer.ensure_cache_data_is_updated(
        cache_type=CacheType.CONVEX_POOL_ADDRESS,
        query_method=query_convex_data,
        force_refresh=True,
    )  # populates convex caches
    assert len(read_convex_data_from_cache()[0].items() & convex_expected_pools) == 4


@pytest.mark.vcr(filter_query_parameters=['apikey'])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('use_curve_api', [True, False])
def test_curve_cache(rotkehlchen_instance, use_curve_api, globaldb):
    global_cursor = globaldb.conn.cursor()
    """Test curve pools fetching mechanism"""
    # Set initial cache data to check that it is gone after the cache update
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        # Make sure that curve cache is clear of ethereum pools, gauges, coins and
        # expected addressbook entries. Gauges/coins must also be cleared because the
        # reader now queries them independently of pool addresses.
        write_cursor.execute("DELETE FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS10x%'")
        write_cursor.execute("DELETE FROM unique_cache WHERE key LIKE 'CURVE_GAUGE_ADDRESS10x%'")
        write_cursor.execute("DELETE FROM general_cache WHERE key LIKE 'CURVE_POOL_TOKENS10x%'")
        for entry in CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_CHAIN:
            write_cursor.execute('DELETE FROM address_book WHERE address=?', (entry.address,))

        # Ensure addresses for optimism (chain id 10 + 0x of address) are present. Regression test
        # for a problem where the 0x wasn't included and chain id 1 would also match chain id 10.
        assert write_cursor.execute(
            "SELECT COUNT(*) FROM unique_cache WHERE key LIKE 'CURVE_POOL_ADDRESS100x%'",
        ).fetchone()[0] > 0

    # delete one of the tokens to check that it is created during the update
    token_id = evm_address_to_identifier(
        address='0x3Ed3B47Dd13EC9a98b44e6204A523E766B225811',  # aUSDT
        chain_id=ChainID.ETHEREUM,
    )
    with suppress(InputError):  # token may not exist but we don't care
        GlobalDBHandler().delete_asset_by_identifier(token_id)
    AssetResolver().clean_memory_cache(token_id)

    # Check the pools, coins and addresses from addressbook have been properly cleared
    pools, gauges = read_curve_pools_and_gauges(chain_id=ChainID.ETHEREUM)
    for pool in CURVE_EXPECTED_LP_TOKENS_TO_POOLS.values():
        assert pool not in pools
    for pool in CURVE_EXPECTED_POOL_COINS:
        assert pool not in pools
    assert len(gauges & CURVE_EXPECTED_GAUGES) == 0
    assert GlobalDBHandler().get_evm_token(
        address='0x3Ed3B47Dd13EC9a98b44e6204A523E766B225811',
        chain_id=ChainID.ETHEREUM,
    ) is None

    for entry in CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_CHAIN:
        assert not address_in_addressbook(entry.address, global_cursor)

    ethereum_inquirer = rotkehlchen_instance.chains_aggregator.ethereum.node_inquirer
    curve_address_provider = ethereum_inquirer.contracts.contract(CURVE_ADDRESS_PROVIDER)

    def mock_call_contract(contract, node_inquirer, method_name, **kwargs):
        if use_curve_api is True:
            assert contract != curve_address_provider, 'There should be no calls to curve on-chain contracts if api is used'  # noqa: E501
        if method_name == 'pool_count':
            return 2  # if we don't limit pools count, the test will run for too long
        return node_inquirer.call_contract(
            contract_address=contract.address,
            abi=contract.abi,
            method_name=method_name,
            **kwargs,
        )

    call_contract_patch = patch(
        target='rotkehlchen.chain.evm.contracts.EvmContract.call',
        new=mock_call_contract,
    )

    requests_get = requests.get

    def mock_requests_get(url, timeout):  # pylint: disable=unused-argument
        """Mock requests.get.
        requests.get in this test should be used only for curve api queries.
        If use_curve_api is False, return success: False so that curve cache query fallbacks to
        chain query.
        If use_curve_api is True, then to minimize number of pools check in this test, return
        empty pools list for 3 out of the 4 curve api endpoints and for the remaining one perform
        a real request and take from the response only 2 first pools.
        """
        curve_api_url = CURVE_API_URL.format(curve_blockchain_id=CURVE_CHAIN_ID[ChainID.ETHEREUM])
        assert url == curve_api_url, f'Unexpected url {url} was called'
        if use_curve_api is False:
            return MockResponse(status_code=200, text=json.dumps({'success': False, 'data': {'poolData': []}}))  # noqa: E501

        response_json = requests_get(url).json()
        response_json['data']['poolData'] = response_json['data']['poolData'][:2]
        return MockResponse(status_code=200, text=json.dumps(response_json))

    requests_patch = patch('requests.get', side_effect=mock_requests_get)
    notify_patch = patch.object(ethereum_inquirer.database.msg_aggregator, 'add_message')

    future_timestamp = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=WEEK_IN_SECONDS)  # noqa: E501
    with freeze_time(future_timestamp), requests_patch, call_contract_patch, notify_patch as mock_notify:  # noqa: E501
        rotkehlchen_instance.chains_aggregator.ethereum.assure_curve_cache_is_queried_and_decoder_updated(
            node_inquirer=ethereum_inquirer,
            transactions_decoder=rotkehlchen_instance.chains_aggregator.ethereum.transactions_decoder,
        )

    pools, gauges = read_curve_pools_and_gauges(chain_id=ChainID.ETHEREUM)
    for pool in CURVE_EXPECTED_LP_TOKENS_TO_POOLS.values():
        assert pool in pools
    for pool, pool_coins in CURVE_EXPECTED_POOL_COINS.items():
        assert pools.get(pool) == pool_coins
    assert len(gauges & CURVE_EXPECTED_GAUGES) == 2

    # Token should not be created during cache refresh
    token = GlobalDBHandler().get_evm_token(
        address='0x3Ed3B47Dd13EC9a98b44e6204A523E766B225811',
        chain_id=ChainID.ETHEREUM,
    )
    assert token is None

    expected_addresses = CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_API if use_curve_api else CURVE_EXPECTED_ADDRESBOOK_ENTRIES_FROM_CHAIN  # noqa: E501
    for entry in expected_addresses:
        assert address_in_addressbook(entry.address, global_cursor)

    if use_curve_api:
        assert mock_notify.call_args_list == []
    else:
        assert any(
            call == make_call_object(CPT_CURVE, ChainID.ETHEREUM, processed=2, total=2)
            for call in mock_notify.call_args_list
        )


@pytest.mark.vcr(filter_query_parameters=['apikey'])
def test_gearbox_cache(ethereum_inquirer: EthereumInquirer):
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        # make sure that gearbox cache is clear of expected pools and gauges
        for pool in GEARBOX_SOME_EXPECTED_POOLS:
            write_cursor.execute(f"DELETE FROM general_cache WHERE value LIKE '%{pool}%'")
            write_cursor.execute(f"DELETE FROM unique_cache WHERE key LIKE '%{pool}%'")

        for asset in GEARBOX_SOME_EXPECTED_ASSETS:
            write_cursor.execute(f"DELETE FROM assets WHERE identifier LIKE '%{asset}%'")

    pools, = read_gearbox_data_from_cache(ChainID.ETHEREUM)
    assert not pools.keys() & GEARBOX_SOME_EXPECTED_POOLS

    def mock_gearbox_pool_tokens(*args, **kwargs):
        if (tokens := get_gearbox_pool_tokens(*args, **kwargs)) is None:
            return None
        return sorted(tokens)  # sorted for determinism in VCR

    notify_patch = patch.object(ethereum_inquirer.database.msg_aggregator, 'add_message')
    get_gearbox_pool_tokens_patch = patch(
        target='rotkehlchen.chain.evm.decoding.gearbox.gearbox_cache.get_gearbox_pool_tokens',
        new=mock_gearbox_pool_tokens,
    )
    with get_gearbox_pool_tokens_patch, notify_patch as mock_notify:
        ethereum_inquirer.ensure_cache_data_is_updated(
            cache_type=CacheType.GEARBOX_POOL_ADDRESS,
            query_method=query_gearbox_data,
            chain_id=ChainID.ETHEREUM,
        )  # populates cache and assets tables
    pools, = read_gearbox_data_from_cache(ChainID.ETHEREUM)
    assert pools.keys() >= GEARBOX_SOME_EXPECTED_POOLS

    # Check that the count of pools in the DB matches the total count of raw pool data from onchain
    assert len(pools) == len(ethereum_inquirer.contracts.contract(
        CHAIN_ID_TO_DATA_COMPRESSOR[ethereum_inquirer.chain_id],
    ).call(node_inquirer=ethereum_inquirer, method_name='getPoolsV3List'))

    # Check tokens and pool data for both a pool with farming/lp tokens and one without.
    assert (usdc_pool := GlobalDBHandler.get_evm_token(
        address=string_to_evm_address('0xda00000035fef4082F78dEF6A8903bee419FbF8E'),
        chain_id=ChainID.ETHEREUM,
    )) is not None
    underlying_tokens = usdc_pool.underlying_tokens
    assert len(underlying_tokens) == 1
    assert underlying_tokens[0].address == string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48')  # noqa: E501
    assert pools[usdc_pool.evm_address] == GearboxPoolData(
        pool_address=usdc_pool.evm_address,
        pool_name='Trade USDC v3',
        farming_pool_token='eip155:1/erc20:0x9ef444a6d7F4A5adcd68FD5329aA5240C90E14d2',
        lp_tokens={
            'eip155:1/erc20:0xc411dB5f5Eb3f7d552F9B8454B2D74097ccdE6E3',
            'eip155:1/erc20:0xda00000035fef4082F78dEF6A8903bee419FbF8E',
        },
    )
    assert (dola_pool := GlobalDBHandler.get_evm_token(
        address=string_to_evm_address('0x31426271449F60d37Cc5C9AEf7bD12aF3BdC7A94'),
        chain_id=ChainID.ETHEREUM,
    )) is not None
    underlying_tokens = dola_pool.underlying_tokens
    assert len(underlying_tokens) == 1
    assert underlying_tokens[0].address == string_to_evm_address('0x865377367054516e17014CcdED1e7d814EDC9ce4')  # noqa: E501
    assert pools[dola_pool.evm_address] == GearboxPoolData(
        pool_address=dola_pool.evm_address,
        pool_name='Trade DOLA v3',
        farming_pool_token=None,
        lp_tokens=set(),
    )

    farming_token_to_pool = read_gearbox_farming_token_to_pool_addresses(ChainID.ETHEREUM)
    assert farming_token_to_pool['eip155:1/erc20:0x9ef444a6d7F4A5adcd68FD5329aA5240C90E14d2'] == usdc_pool.evm_address  # noqa: E501

    assert mock_notify.call_args_list == [
        make_call_object(CPT_GEARBOX, ChainID.ETHEREUM, processed=1, total=8),
        make_call_object(CPT_GEARBOX, ChainID.ETHEREUM, processed=8, total=8),
    ]


@pytest.mark.parametrize('optimism_accounts', [[make_evm_address()]])
@pytest.mark.parametrize('number_of_eth_accounts', [1])
def test_reload_cache_timestamps(blockchain: ChainsAggregator, freezer):
    """Ensure that if we don't have new data the cache for curve updates the last queried ts"""
    freezer.move_to(
        datetime.datetime(year=2024, month=9, day=25, hour=15, minute=30, tzinfo=datetime.UTC),
    )
    assert should_update_protocol_cache(
        userdb=blockchain.database,
        cache_key=CacheType.CURVE_LP_TOKENS,
        args=(str(ChainID.ETHEREUM.serialize_for_db()),),
    ) is True

    curve = cast(
        'ReloadableDecoderMixin',
        blockchain.ethereum.transactions_decoder.decoders['Curve'],
    )
    with patch(
        'rotkehlchen.chain.evm.decoding.curve.curve_cache._query_curve_data_from_api',
        new=MagicMock(return_value=[]),
    ):
        curve.reload_data()

    freezer.move_to(
        datetime.datetime(year=2024, month=9, day=26, hour=15, minute=30, tzinfo=datetime.UTC),
    )
    assert should_update_protocol_cache(
        userdb=blockchain.database,
        cache_key=CacheType.CURVE_LP_TOKENS,
        args=(str(ChainID.ETHEREUM.serialize_for_db()),),
    ) is False


@pytest.mark.parametrize(('existing_cache', 'spam_pool'), [
    (False, False),
    (True, False),
    (True, True),
])
def test_balancer_cache(ethereum_inquirer, existing_cache, spam_pool):
    """The snapshot fills new caches, preserves old data and imports only once."""
    chain_id = str(ethereum_inquirer.chain_id.value)
    pool = make_evm_address()
    gauge = make_evm_address()
    underlying = make_evm_address()
    if existing_cache:
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            for cache_type, values in (
                (CacheType.BALANCER_V2_POOLS, BALANCER_SOME_EXPECTED_POOLS),
                (CacheType.BALANCER_V2_GAUGES, BALANCER_SOME_EXPECTED_GAUGES),
            ):
                globaldb_set_general_cache_values(write_cursor, (cache_type, chain_id), values)

    if spam_pool:
        get_or_create_evm_token(
            userdb=ethereum_inquirer.database,
            evm_address=pool,
            chain_id=ChainID.ETHEREUM,
            protocol=SPAM_PROTOCOL,
            name='Spam pool',
            symbol='SPAM',
            decimals=18,
        )

    snapshot = {
        'chain_id': ethereum_inquirer.chain_id.value,
        'version': 2,
        'block': 23_000_000,
        'pools': [{
            'address': pool,
            'name': 'Balancer snapshot LP',
            'symbol': 'BPT',
            'decimals': 18,
            'tokens': [underlying],
            'gauges': [gauge],
        }],
    }
    with (
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses',
            return_value={pool, gauge},
        ),
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value=snapshot,
        ) as request,
    ):
        assert ethereum_inquirer.ensure_cache_data_is_updated(
            cache_type=CacheType.BALANCER_V2_POOLS,
            query_method=query_balancer_data,
            cache_key_parts=(chain_id,),
            force_refresh=True,
        ) == RemoteDataQueryStatus.NEW_DATA
        assert ensure_balancer_snapshot(ethereum_inquirer, version=2) is False
        request.assert_called_once()

    assert (asset := GlobalDBHandler.get_evm_token(pool, ChainID.ETHEREUM)) is not None
    if spam_pool:
        assert asset.protocol == SPAM_PROTOCOL
        assert asset.name == 'Spam pool'
        assert asset.underlying_tokens == ()
    else:
        assert asset.protocol == 'balancer-v2'
        assert [token.address for token in asset.underlying_tokens] == [underlying]
        with ethereum_inquirer.database.conn.read_ctx() as cursor:
            for address in (pool, underlying):
                assert cursor.execute('SELECT 1 FROM assets WHERE identifier=?', (
                    evm_address_to_identifier(address, ChainID.ETHEREUM, TokenKind.ERC20),
                )).fetchone() == (1,)
    expected_pools, expected_gauges = {pool}, {gauge}
    if existing_cache:
        expected_pools |= BALANCER_SOME_EXPECTED_POOLS
        expected_gauges |= BALANCER_SOME_EXPECTED_GAUGES

    assert read_balancer_pools_and_gauges_from_cache(
        version=2,
        chain_id=ethereum_inquirer.chain_id,
        cache_type=CacheType.BALANCER_V2_POOLS,
    ) == (expected_pools, expected_gauges)
    assert should_update_protocol_cache(
        userdb=ethereum_inquirer.database,
        cache_key=CacheType.BALANCER_V2_POOLS,
        args=(chain_id,),
    ) is False


def test_balancer_invalid_snapshot_leaves_cache_untouched(ethereum_inquirer):
    with (
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value={'chain_id': ChainID.SONIC.value, 'version': 2, 'pools': []},
        ),
        pytest.raises(RemoteError, match='Invalid Balancer v2 snapshot') as exc_info,
    ):
        query_balancer_data(
            inquirer=ethereum_inquirer,
            cache_type=CacheType.BALANCER_V2_POOLS,
            msg_aggregator=ethereum_inquirer.database.msg_aggregator,
            reload_all=True,
        )
    assert exc_info.value.cause == FailureCause.BAD_DATA
    assert read_balancer_pools_and_gauges_from_cache(
        version=2,
        chain_id=ethereum_inquirer.chain_id,
        cache_type=CacheType.BALANCER_V2_POOLS,
    ) == (set(), set())


@pytest.mark.vcr
def test_query_beefy_legacy_boosts(ethereum_inquirer: EthereumInquirer) -> None:
    """Test that query_beefy_vaults correctly caches legacy boost vaults."""
    with GlobalDBHandler().conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'DELETE FROM general_cache WHERE key LIKE ?',
            (f'{CacheType.BEEFY_VAULTS.serialize()}%',),
        )
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM evm_tokens WHERE protocol=?', (CPT_BEEFY_FINANCE,)).fetchone()[0] == 0  # noqa: E501

    def mock_request_get(url: str, *args, **kwargs):
        if 'vaults/all/1' in url:
            return []
        elif 'boosts/ethereum' in url:
            return [{'version': 1, 'poolId': 'curve-shezeth-eth', 'earnContractAddress': '0xbd313b13ed794B86Bd161885F8e170769E0e68b2', 'tokenAddress': '0x46EA5993fdDC27E4f770eFfB6921F401101Cbd59'}, {'version': 1, 'poolId': 'silo-weeth-eth', 'earnContractAddress': '0xC0dD9F05511Eec7f3C9C755816E4A25caECde47a', 'tokenAddress': '0x0E5F3a47122901D3eE047d2C7e1B36b419Ede5FE'}]  # noqa: E501
        raise ValueError(f'Unexpected URL: {url}')

    with patch('rotkehlchen.chain.evm.decoding.beefy_finance.utils.request_get', side_effect=mock_request_get):  # noqa: E501
        query_beefy_vaults(evm_inquirer=ethereum_inquirer)

    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert set(globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.BEEFY_VAULTS, str(ChainID.ETHEREUM.value)),
        )) == {
            ','.join((
                string_to_evm_address('0xbd313b13ed794B86Bd161885F8e170769E0e68b2'),
                string_to_evm_address('0x46EA5993fdDC27E4f770eFfB6921F401101Cbd59'),
                '1',
            )),
            ','.join((
                string_to_evm_address('0xC0dD9F05511Eec7f3C9C755816E4A25caECde47a'),
                string_to_evm_address('0x0E5F3a47122901D3eE047d2C7e1B36b419Ede5FE'),
                '1',
            )),
        }
        assert cursor.execute(
            'SELECT COUNT(*) FROM evm_tokens WHERE protocol=?',
            (CPT_BEEFY_FINANCE,),
        ).fetchone()[0] == 0


def test_superfluid_cache(ethereum_inquirer: EthereumInquirer):
    """Test that the superfluid super tokens are created correctly"""
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.SUPERFLUID_SUPER_TOKENS, str(ChainID.ETHEREUM.serialize_for_db())),  # noqa: E501
        ) == []

    def mock_request_get(url: str, *args, **kwargs):
        if 'superfluid-org/tokenlist' in url:
            return json.loads('{"name":"Superfluid Token List","timestamp":"2025-11-04T19:21:20.148Z","version":{"major":5,"minor":35,"patch":0},"tokens":[{"chainId":1,"address":"0x1ba8603da702602a8657980e825a6daa03dee93a","name":"Super USD Coin","symbol":"USDCx","decimals":18,"logoURI":"https://tokenlist.superfluid.org/icons/usdc.svg","tags":["supertoken"],"extensions":{"orderingScore":380,"superTokenInfo":{"type":"Wrapper","underlyingTokenAddress":"0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"}}},{"chainId":1,"address":"0xc22bea0be9872d8b7b3933cec70ece4d53a900da","name":"Super ETH","symbol":"ETHx","decimals":18,"logoURI":"https://tokenlist.superfluid.org/icons/eth.svg","tags":["supertoken"],"extensions":{"orderingScore":319,"superTokenInfo":{"type":"Native Asset"}}},{"chainId":56,"address":"0x529a4116f160c833c61311569d6b33dff41fd657","name":"Super BNB","symbol":"BNBx","decimals":18,"logoURI":"https://tokenlist.superfluid.org/icons/bnb.svg","tags":["supertoken"],"extensions":{"orderingScore":429,"superTokenInfo":{"type":"Native Asset"}}},{"chainId":1,"address":"0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48","name":"USD Coin","symbol":"USDC","decimals":6,"logoURI":"https://tokenlist.superfluid.org/icons/usdc.svg","tags":["underlying"]}]}')  # noqa: E501

        raise ValueError(f'Unexpected request: {url}')

    with patch('rotkehlchen.chain.evm.decoding.superfluid.utils.request_get_dict', side_effect=mock_request_get):  # noqa: E501
        query_superfluid_tokens(chain_id=ChainID.ETHEREUM)

    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert globaldb_get_general_cache_values(
            cursor=cursor,
            key_parts=(CacheType.SUPERFLUID_SUPER_TOKENS, str(ChainID.ETHEREUM.serialize_for_db())),  # noqa: E501
        ) == [
            '0x1BA8603DA702602A8657980e825A6DAa03Dee93a,0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48',
            '0xC22BeA0Be9872d8B7B3933CEc70Ece4D53A900da,native',
        ]

    # Check that querying again doesn't try to process tokens since the cached version is the same.
    with (
        patch('rotkehlchen.chain.evm.decoding.superfluid.utils.request_get_dict', side_effect=mock_request_get),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.superfluid.utils.globaldb_set_general_cache_values') as set_cache_mock,  # noqa: E501
    ):
        query_superfluid_tokens(chain_id=ChainID.ETHEREUM)

    assert set_cache_mock.call_count == 0


@requires_env([TestEnvironment.NIGHTLY])
def test_superfluid_remote_data_is_as_expected():
    """Nightly test to check that the Superfluid token list contains the expected data."""
    _, token_data_list = get_superfluid_token_list()
    for token_data in token_data_list:
        tags = token_data.get('tags', [])
        assert (
            (is_super := 'supertoken' in tags) or
            'underlying' in tags
        ), f'Expected either "supertoken" or "underlying" tag. Got: {tags}'
        if not is_super:
            continue

        token_type = token_data.get('extensions', {}).get('superTokenInfo', {}).get('type')
        assert token_type in ('Pure', 'Native Asset', 'Wrapper'), (
            f'Expected token type of "Pure", "Native Asset" or "Wrapper", '
            f'but got "{token_type}". Full token data: {token_data}'
        )

        for key in ('chainId', 'address'):
            assert key in token_data, f'Expected key "{key}" in token data. Full token data: {token_data}'  # noqa: E501
