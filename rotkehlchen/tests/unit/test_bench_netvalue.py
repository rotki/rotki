"""Regression tests for the benchmark netvalue statistics warmup check"""

import shutil
from pathlib import Path
from typing import Final

import pytest

from tools.bench.harness import ensure_profile_cached, load_expected, warmup_operations
from tools.bench.operations import _verify_netvalue_stats
from tools.bench.runner import BackendRunner, BenchError
from tools.scenarios.base import USER_PASSWORD
from tools.scenarios.cache import materialize
from tools.scenarios.deterministic import SCENARIO_NOW
from tools.scenarios.profiles.common import netvalue_stats_for_window

DAY: Final = 24 * 3600
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
# Wall clock pinned far past seeded snapshots: netvalue window is empty without SCENARIO_NOW.
FAR_FUTURE_BENCH_NOW: Final = str(SCENARIO_NOW + 400 * DAY)


def _location_rows() -> list[tuple]:
    return [
        (SCENARIO_NOW - 21 * DAY, 'total', '10'),
        (SCENARIO_NOW - 14 * DAY, 'total', '20'),
        (SCENARIO_NOW - 14 * DAY, 'blockchain', '20'),
        (SCENARIO_NOW - 7 * DAY, 'total', '30'),
        (SCENARIO_NOW, 'total', '40'),
    ]


def test_expected_netvalue_stats_use_seeded_window():
    expected = netvalue_stats_for_window(_location_rows())
    assert expected == {
        'times': [SCENARIO_NOW - 14 * DAY, SCENARIO_NOW - 7 * DAY, SCENARIO_NOW],
        'data': ['20', '30', '40'],
    }
    assert expected['times']  # non-empty regardless of the real current date


def test_verify_netvalue_stats_accepts_expected_and_rejects_empty():
    expected = {'netvalue_stats': netvalue_stats_for_window(_location_rows())}
    _verify_netvalue_stats(expected['netvalue_stats'], expected)

    with pytest.raises(BenchError, match='missing or malformed'):
        _verify_netvalue_stats(None, expected)

    with pytest.raises(BenchError, match='returned 0 points'):
        _verify_netvalue_stats({'times': [], 'data': []}, expected)

    with pytest.raises(BenchError, match='mismatch at index 0'):
        _verify_netvalue_stats(
            {'times': expected['netvalue_stats']['times'], 'data': ['1', '2', '3']},
            expected,
        )

    with pytest.raises(BenchError):
        _verify_netvalue_stats(
            expected['netvalue_stats'],
            {'netvalue_stats': {'times': [], 'data': []}},
        )


def _unlock_user(backend: BackendRunner, profile: str) -> None:
    backend.request(
        'POST',
        f'/users/{profile}',
        {
            'password': USER_PASSWORD,
            'sync_approval': 'no',
            'resume_from_backup': False,
        },
    )
    backend.use_mock_rpc_nodes()


@pytest.fixture(scope='module', name='small_cached_profile')
def fixture_small_cached_profile():
    return ensure_profile_cached(REPO_ROOT, 'small')


@pytest.fixture(scope='module', name='whale_cached_profile')
def fixture_whale_cached_profile():
    return ensure_profile_cached(REPO_ROOT, 'whale')


@pytest.mark.parametrize(
    ('profile', 'cached_fixture'),
    [('small', 'small_cached_profile'), ('whale', 'whale_cached_profile')],
)
def test_harness_warmup_netvalue_with_pinned_clock(
    tmp_path,
    profile,
    cached_fixture,
    request,
):
    cached_profile = request.getfixturevalue(cached_fixture)
    expected = load_expected(cached_profile, profile)
    work_dir = tmp_path / profile
    data_dir = work_dir / 'data'
    materialize(cached_profile, data_dir)
    with BackendRunner(
        repo_root=REPO_ROOT,
        data_dir=data_dir,
        log_dir=work_dir / 'logs',
        bench_now=str(SCENARIO_NOW),
    ) as backend:
        backend.start()
        _unlock_user(backend, profile)
        warmup_operations(backend, profile, expected)
    shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.parametrize(
    ('profile', 'cached_fixture'),
    [('small', 'small_cached_profile'), ('whale', 'whale_cached_profile')],
)
def test_harness_warmup_netvalue_rejects_empty_graph_without_scenario_clock(
    tmp_path,
    profile,
    cached_fixture,
    request,
):
    cached_profile = request.getfixturevalue(cached_fixture)
    expected = load_expected(cached_profile, profile)
    work_dir = tmp_path / f'{profile}-far'
    data_dir = work_dir / 'data'
    materialize(cached_profile, data_dir)
    with BackendRunner(
        repo_root=REPO_ROOT,
        data_dir=data_dir,
        log_dir=work_dir / 'logs',
        bench_now=FAR_FUTURE_BENCH_NOW,
    ) as backend:
        backend.start()
        _unlock_user(backend, profile)
        with pytest.raises(BenchError, match='returned 0 points'):
            warmup_operations(backend, profile, expected)
    shutil.rmtree(data_dir, ignore_errors=True)
