"""Regression tests for the benchmark netvalue statistics warmup check"""
from typing import Final

import pytest

from tools.bench.operations import _verify_netvalue_stats
from tools.bench.runner import BenchError
from tools.scenarios.deterministic import SCENARIO_NOW
from tools.scenarios.profiles.common import netvalue_stats_for_window

DAY: Final = 24 * 3600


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

    with pytest.raises(BenchError, match='returned 0 points'):
        _verify_netvalue_stats({'times': [], 'data': []}, expected)

    with pytest.raises(BenchError):
        _verify_netvalue_stats(
            {'times': expected['netvalue_stats']['times'], 'data': ['1', '2', '3']},
            expected,
        )

    with pytest.raises(BenchError):
        _verify_netvalue_stats(
            expected['netvalue_stats'],
            {'netvalue_stats': {'times': [], 'data': []}},
        )
