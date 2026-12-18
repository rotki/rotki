from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from rotkehlchen.chain.sonic.node_inquirer import SonicInquirer


def test_beets_cache_and_version_mappings() -> None:
    """Beets counterparties must resolve to the Balancer v2/v3 pools cache and versions."""
    from rotkehlchen.chain.evm.decoding.balancer.constants import (
        BALANCER_CACHE_TYPE_MAPPING,
        BALANCER_VERSION_MAPPING,
        CPT_BEETS_V2,
        CPT_BEETS_V3,
    )
    from rotkehlchen.types import CacheType

    assert BALANCER_CACHE_TYPE_MAPPING[CPT_BEETS_V2] == CacheType.BALANCER_V2_POOLS
    assert BALANCER_CACHE_TYPE_MAPPING[CPT_BEETS_V3] == CacheType.BALANCER_V3_POOLS
    assert BALANCER_VERSION_MAPPING[CPT_BEETS_V2] == 2
    assert BALANCER_VERSION_MAPPING[CPT_BEETS_V3] == 3


def test_beets_counterparties() -> None:
    """The Sonic Beets decoders must surface the Beets label and icon."""
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BEETS_V2, CPT_BEETS_V3
    from rotkehlchen.chain.sonic.modules.beets.v2.decoder import Beetsv2Decoder
    from rotkehlchen.chain.sonic.modules.beets.v3.decoder import Beetsv3Decoder

    assert Beetsv2Decoder.counterparties() == (CounterpartyDetails(
        identifier=CPT_BEETS_V2,
        label='Beets',
        image='beets.svg',
    ),)
    assert Beetsv3Decoder.counterparties() == (CounterpartyDetails(
        identifier=CPT_BEETS_V3,
        label='Beets',
        image='beets.svg',
    ),)


def test_beets_discovery_checkpoints_confirmed_blocks(sonic_inquirer) -> None:
    from unittest.mock import patch

    import pytest
    from eth_abi import encode

    from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import (
        read_balancer_pools_and_gauges_from_cache,
    )
    from rotkehlchen.chain.sonic.modules.beets.discovery import query_beets_pools_and_gauges
    from rotkehlchen.constants.resolver import evm_address_to_identifier
    from rotkehlchen.errors.cause import FailureCause
    from rotkehlchen.errors.misc import RemoteError
    from rotkehlchen.globaldb.cache import globaldb_get_unique_cache_value
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.tests.utils.factories import make_evm_address
    from rotkehlchen.types import CacheType, ChainID

    pool, underlying, gauge, other_gauge, other_pool = (make_evm_address() for _ in range(5))

    def topic(address: str) -> str:
        return '0x' + address[2:].zfill(64)

    def get_logs(*, event_name: str, from_block: int, to_block: int, **_kwargs):
        if to_block == 500_000:
            assert from_block == 390_000
            if event_name == 'PoolRegistered':
                return [{'topics': ['event signature', topic(pool)]}]
            return [{'topics': ['event signature', topic(address)]} for address in (gauge, other_gauge)]  # noqa: E501
        assert (from_block, to_block) == (500_001, 500_001)
        raise RemoteError('RPC timed out', cause=FailureCause.NETWORK)

    with (
        patch.object(
            sonic_inquirer,
            'get_latest_block_number',
            side_effect=[500_064, 500_064, 500_065],
        ),
        patch.object(sonic_inquirer, 'get_logs', side_effect=get_logs),
        patch.object(sonic_inquirer, 'multicall_specific', return_value=[([underlying],)]),
        patch.object(
            sonic_inquirer,
            'multicall',
            return_value=[encode(('address',), (address,)) for address in (pool, other_pool)],
        ),
        patch.object(
            sonic_inquirer,
            'get_multiple_erc20_contracts_info',
            side_effect=[
                {pool: {'symbol': 'BPT', 'decimals': 18}},
                {pool: {'name': 'Beets LP', 'symbol': 'BPT', 'decimals': 18}},
            ],
        ),
    ):
        with pytest.raises(RemoteError, match='Incomplete token metadata'):
            query_beets_pools_and_gauges(sonic_inquirer, version=3)
        with GlobalDBHandler().conn.read_ctx() as cursor:
            assert globaldb_get_unique_cache_value(
                cursor=cursor,
                key_parts=(CacheType.BEETS_DISCOVERY_BLOCK, '3'),
            ) is None
        query_beets_pools_and_gauges(sonic_inquirer, version=3)
        with pytest.raises(RemoteError, match='RPC timed out'):
            query_beets_pools_and_gauges(sonic_inquirer, version=3)

    assert read_balancer_pools_and_gauges_from_cache(
        chain_id=ChainID.SONIC,
        version=3,
        cache_type=CacheType.BALANCER_V3_POOLS,
    ) == ({pool}, {gauge})
    assert (asset := GlobalDBHandler.get_evm_token(pool, ChainID.SONIC)) is not None
    assert asset.protocol == 'beets-v3'
    assert [token.address for token in asset.underlying_tokens] == [underlying]
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert globaldb_get_unique_cache_value(
            cursor=cursor,
            key_parts=(CacheType.BEETS_DISCOVERY_BLOCK, '3'),
        ) == '500000'
    with sonic_inquirer.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT 1 FROM assets WHERE identifier=?', (
            evm_address_to_identifier(underlying, ChainID.SONIC),
        )).fetchone() == (1,)


def test_beets_partial_discovery_keeps_automatic_retry_due(sonic_inquirer: SonicInquirer) -> None:
    from unittest.mock import patch

    from rotkehlchen.chain.evm.decoding.balancer.balancer_cache import (
        query_balancer_data,
        read_balancer_pools_and_gauges_from_cache,
    )
    from rotkehlchen.chain.evm.types import RemoteDataQueryStatus
    from rotkehlchen.globaldb.cache import (
        globaldb_get_general_cache_last_queried_ts_by_key,
        globaldb_get_unique_cache_value,
        globaldb_set_general_cache_values_at_ts,
    )
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.tests.utils.factories import make_evm_address
    from rotkehlchen.types import CacheType, ChainID, Timestamp

    pool, incomplete, underlying, gauge, old_pool = (make_evm_address() for _ in range(5))
    cache_key: tuple[Literal[CacheType.BALANCER_V3_POOLS], str] = (
        CacheType.BALANCER_V3_POOLS, str(ChainID.SONIC.value),
    )
    with GlobalDBHandler().conn.write_ctx() as cursor:
        globaldb_set_general_cache_values_at_ts(cursor, cache_key, [old_pool], Timestamp(1))

    def refresh() -> RemoteDataQueryStatus:
        return sonic_inquirer.ensure_cache_data_is_updated(
            cache_type=CacheType.BALANCER_V3_POOLS,
            query_method=query_balancer_data,
            cache_key_parts=(str(ChainID.SONIC.value),),
        )

    with (
        patch.object(sonic_inquirer, 'get_latest_block_number', return_value=500_064),
        patch('rotkehlchen.chain.sonic.modules.beets.discovery._discover_pools', return_value={
            pool: (underlying,),
            incomplete: (underlying,),
        }),
        patch('rotkehlchen.chain.sonic.modules.beets.discovery._discover_gauges', return_value={gauge}),  # noqa: E501
        patch.object(sonic_inquirer, 'get_multiple_erc20_contracts_info', side_effect=[
            {
                pool: {'name': 'LP', 'symbol': 'BPT', 'decimals': 18},
                incomplete: {'symbol': 'BPT', 'decimals': 18},
            }, {
                address: {'name': 'LP', 'symbol': 'BPT', 'decimals': 18}
                for address in (pool, incomplete)
            },
        ]) as metadata,
    ):
        assert refresh() == RemoteDataQueryStatus.FAILED
        assert read_balancer_pools_and_gauges_from_cache(
            chain_id=ChainID.SONIC,
            version=3,
            cache_type=CacheType.BALANCER_V3_POOLS,
        ) == ({old_pool, pool}, {gauge})
        with GlobalDBHandler().conn.read_ctx() as cursor:
            assert globaldb_get_general_cache_last_queried_ts_by_key(cursor, cache_key) == 1
            assert globaldb_get_unique_cache_value(cursor, (CacheType.BEETS_DISCOVERY_BLOCK, '3')) is None  # noqa: E501
        assert refresh() == RemoteDataQueryStatus.NEW_DATA
        assert refresh() == RemoteDataQueryStatus.NO_UPDATE
        assert metadata.call_count == 2

    assert read_balancer_pools_and_gauges_from_cache(
        chain_id=ChainID.SONIC,
        version=3,
        cache_type=CacheType.BALANCER_V3_POOLS,
    ) == ({old_pool, pool, incomplete}, {gauge})
    with GlobalDBHandler().conn.read_ctx() as cursor:
        assert globaldb_get_unique_cache_value(cursor, (CacheType.BEETS_DISCOVERY_BLOCK, '3')) == '500000'  # noqa: E501
