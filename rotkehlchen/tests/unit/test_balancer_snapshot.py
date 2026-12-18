from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, RLock, get_ident
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import EvmToken
from rotkehlchen.chain.evm.decoding.balancer.snapshot import (
    ensure_balancer_snapshot,
    import_balancer_snapshot_for_activity,
)
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants.resolver import evm_address_to_identifier
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.globaldb.cache import globaldb_get_unique_cache_value
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import CacheType, ChainID, TokenKind


@pytest.mark.parametrize('reset', ['soft', 'hard'])
def test_balancer_snapshot_reimports_after_asset_reset(ethereum_inquirer, reset):
    pool = string_to_evm_address('0x7B50775383d3D6f0215A8F290f2C9e2eEBBEceb2')  # packaged asset
    snapshot = {
        'chain_id': ChainID.ETHEREUM.value,
        'version': 3,
        'block': 23_000_000,
        'pools': [{
            'address': pool,
            'name': 'Balancer snapshot LP',
            'symbol': 'BPT',
            'decimals': 18,
            'tokens': [underlying := make_evm_address()],
            'gauges': [],
        }],
    }
    db = GlobalDBHandler()
    userdb = ethereum_inquirer.database
    with (
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses', return_value={pool}),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get', return_value=snapshot) as request,  # noqa: E501
    ):
        assert ensure_balancer_snapshot(ethereum_inquirer, version=3) is True
        if reset == 'soft':
            success, message = db.soft_reset_assets_list()
        else:
            success, message = db.hard_reset_assets_list(userdb, force=True)
        assert success, message
        with db.conn.read_ctx() as cursor:
            assert globaldb_get_unique_cache_value(cursor, (CacheType.BALANCER_SNAPSHOT, '1', '3')) is None  # noqa: E501
        assert ensure_balancer_snapshot(ethereum_inquirer, version=3) is True
        assert request.call_count == 2

    assert (token := db.get_evm_token(pool, ChainID.ETHEREUM)) is not None
    assert token.protocol == 'balancer-v3'
    assert [component.address for component in token.underlying_tokens] == [underlying]
    with userdb.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT 1 FROM assets WHERE identifier=?', (
            evm_address_to_identifier(underlying, ChainID.ETHEREUM),
        )).fetchone() == (1,)


def test_balancer_snapshot_rejects_missing_index_entries(ethereum_inquirer):
    pool, nested_pool, underlying = (make_evm_address() for _ in range(3))
    snapshot = {
        'chain_id': ChainID.ETHEREUM.value,
        'version': 2,
        'block': 23_000_000,
        'pools': [{
            'address': pool,
            'name': 'Outer LP',
            'symbol': 'OUTER',
            'decimals': 18,
            'tokens': [nested_pool],
            'gauges': [],
        }],
    }
    with (
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses', return_value={pool, nested_pool}),  # noqa: E501
        patch(
            'rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get',
            return_value=snapshot,
        ),
    ):
        with pytest.raises(RemoteError, match='does not cover the bundled index'):
            ensure_balancer_snapshot(ethereum_inquirer, version=2)
        with GlobalDBHandler().conn.read_ctx() as cursor:
            assert globaldb_get_unique_cache_value(cursor, (CacheType.BALANCER_SNAPSHOT, '1', '2')) is None  # noqa: E501
        snapshot['pools'].append({
            'address': nested_pool,
            'name': 'Nested LP',
            'symbol': 'INNER',
            'decimals': 18,
            'tokens': [underlying],
            'gauges': [],
        })
        assert ensure_balancer_snapshot(ethereum_inquirer, version=2) is True
        with GlobalDBHandler().conn.write_ctx() as cursor:
            cursor.execute('DELETE FROM underlying_tokens_list WHERE parent_token_entry=?', (
                evm_address_to_identifier(nested_pool, ChainID.ETHEREUM),
            ))
        assert ensure_balancer_snapshot(ethereum_inquirer, version=2, force_refresh=True) is True

    assert (token := GlobalDBHandler.get_evm_token(nested_pool, ChainID.ETHEREUM)) is not None
    assert token.name == 'Nested LP'
    assert token.protocol == 'balancer-v2'
    assert [component.address for component in token.underlying_tokens] == [underlying]
    with ethereum_inquirer.database.conn.read_ctx() as cursor:
        for address in (pool, nested_pool, underlying):
            assert cursor.execute('SELECT 1 FROM assets WHERE identifier=?', (
                evm_address_to_identifier(address, ChainID.ETHEREUM),
            )).fetchone() == (1,)


def test_balancer_snapshot_preserves_collectible_at_pool_address(ethereum_inquirer):
    pool = make_evm_address()
    collectible = EvmToken.initialize(
        address=pool,
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721,
        collectible_id='123',
        name='Collectible',
        symbol='NFT',
        decimals=0,
    )
    GlobalDBHandler.add_asset(collectible)
    with (
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses', return_value={pool}),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get', return_value={
            'chain_id': ChainID.ETHEREUM.value,
            'version': 3,
            'block': 23_000_000,
            'pools': [{
                'address': pool,
                'name': 'Balancer pool',
                'symbol': 'BPT',
                'decimals': 18,
                'tokens': [underlying := make_evm_address()],
                'gauges': [],
            }],
        }),
    ):
        assert import_balancer_snapshot_for_activity(ethereum_inquirer, version=3) is True

    assert (lp := GlobalDBHandler.get_evm_token_by_identifier(
        evm_address_to_identifier(pool, ChainID.ETHEREUM, TokenKind.ERC20),
    )) is not None
    assert lp.protocol == 'balancer-v3'
    assert [component.address for component in lp.underlying_tokens] == [underlying]
    assert (nft := GlobalDBHandler.get_evm_token_by_identifier(collectible.identifier)) is not None
    assert nft.to_dict() == collectible.to_dict()
    with ethereum_inquirer.database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT 1 FROM assets WHERE identifier=?', (lp.identifier,)).fetchone() == (1,)  # noqa: E501


def test_balancer_concurrent_import_failure_and_manual_recovery(ethereum_inquirer):
    pool = make_evm_address()
    snapshot = {
        'chain_id': ChainID.ETHEREUM.value,
        'version': 2,
        'block': 23_000_000,
        'pools': [{
            'address': pool,
            'name': 'LP',
            'symbol': 'BPT',
            'decimals': 18,
            'tokens': [make_evm_address()],
            'gauges': [],
        }],
    }
    barrier = Barrier(4)
    started, release, all_callers_started = Event(), Event(), Event()
    callers: set[int] = set()
    callers_lock = RLock()

    def record_lock():
        with callers_lock:
            callers.add(get_ident())
            if len(callers) == 4:
                all_callers_started.set()
        return RLock()

    def fail_request(**_kwargs):
        started.set()
        assert release.wait(timeout=10)
        raise RemoteError('offline', cause=FailureCause.NETWORK)

    def import_snapshot():
        barrier.wait(timeout=10)
        return import_balancer_snapshot_for_activity(ethereum_inquirer, version=2)

    with (
        patch.dict('rotkehlchen.chain.evm.decoding.balancer.snapshot._failed_imports', clear=True),
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.RLock', side_effect=record_lock),
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses', return_value={pool}),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get', side_effect=fail_request) as request,  # noqa: E501
        patch.object(ethereum_inquirer.database.msg_aggregator, 'add_error') as report_error,
        ThreadPoolExecutor(max_workers=4) as executor,
    ):
        calls = [executor.submit(import_snapshot) for _ in range(4)]
        assert started.wait(timeout=10)
        assert all_callers_started.wait(timeout=10)
        release.set()
        assert [call.result(timeout=10) for call in calls] == [False] * 4
        request.assert_called_once()
        report_error.assert_called_once()
        assert import_balancer_snapshot_for_activity(ethereum_inquirer, version=2) is False
        request.side_effect = None
        request.return_value = snapshot
        assert ensure_balancer_snapshot(ethereum_inquirer, version=2, force_refresh=True) is True
        assert import_balancer_snapshot_for_activity(ethereum_inquirer, version=2) is True
        assert request.call_count == 2


def test_balancer_snapshot_downloads_independent_versions_concurrently(ethereum_inquirer):
    pools = {version: make_evm_address() for version in (2, 3)}
    barrier = Barrier(2)

    def fetch_snapshot(url, **_kwargs):
        version = int(url[-6])
        barrier.wait(timeout=10)
        return {
            'chain_id': ChainID.ETHEREUM.value,
            'version': version,
            'block': 23_000_000,
            'pools': [{
                'address': pools[version],
                'name': 'LP',
                'symbol': 'BPT',
                'decimals': 18,
                'tokens': [make_evm_address()],
                'gauges': [],
            }],
        }

    with (
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.snapshot_version_addresses', side_effect=lambda _, version: {pools[version]}),  # noqa: E501
        patch('rotkehlchen.chain.evm.decoding.balancer.snapshot.request_get', side_effect=fetch_snapshot),  # noqa: E501
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        calls = [executor.submit(ensure_balancer_snapshot, ethereum_inquirer, version) for version in (2, 3)]  # noqa: E501
        assert [call.result(timeout=10) for call in calls] == [True, True]
