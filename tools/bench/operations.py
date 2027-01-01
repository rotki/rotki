"""Registry of measured operations (design §4.1).

An operation is a single timed API interaction against an unlocked backend.
Criteria for inclusion: user-visible, deterministic on a seeded profile, no
network egress. ``boot_to_ping`` and ``user_unlock`` are measured by the block
driver in harness.py, not here, since their timing brackets differ.

PnL/accounting operations are deliberately absent until the accounting rework
lands (design §4.1).
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Callable

    from tools.bench.runner import BackendRunner

EVENTS_PAGE_SIZE: Final = 50


@dataclass(frozen=True)
class Operation:
    name: str
    profiles: tuple[str, ...]  # profiles this operation runs on
    run: Callable[[BackendRunner, dict[str, Any]], Any]  # (backend, expected.json)
    verify: Callable[[Any, dict[str, Any]], None] | None = None  # warmup response check


def _history_events_p1(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    backend.request(
        'POST',
        '/history/events',
        {
            'limit': EVENTS_PAGE_SIZE,
            'offset': 0,
        },
    )


def _history_events_deep(backend: BackendRunner, expected: dict[str, Any]) -> None:
    backend.request(
        'POST',
        '/history/events',
        {
            'limit': EVENTS_PAGE_SIZE,
            'offset': int(expected['total_events'] * 2 / 3),
        },
    )


def _history_events_filtered(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    backend.request(
        'POST',
        '/history/events',
        {
            'limit': EVENTS_PAGE_SIZE,
            'offset': 0,
            'counterparties': ['uniswap-v3'],
            'asset': 'ETH',
        },
    )


def _history_events_by_location(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    backend.request(
        'POST',
        '/history/events',
        {
            'limit': EVENTS_PAGE_SIZE,
            'offset': 0,
            'location': 'kraken',
        },
    )


def _manual_balances(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    # valuation resolves via the manual latest prices seeded by the profiles
    backend.request('GET', '/balances/manual')


def _netvalue_stats(backend: BackendRunner, _expected: dict[str, Any]) -> Any:
    # reads the seeded timed_location_data snapshots
    return backend.request('GET', '/statistics/netvalue')


def _verify_netvalue_stats(result: Any, expected: dict[str, Any]) -> None:
    from tools.bench.runner import BenchError

    if result is None or not isinstance(result, dict):
        raise BenchError(
            f'GET /statistics/netvalue warmup returned missing or malformed result: {result!r}',
        )

    expected_stats = expected['netvalue_stats']
    actual_times = result.get('times')
    actual_data = result.get('data')
    if not expected_stats['times']:
        raise BenchError('expected.json netvalue_stats.times is empty')

    if not actual_times or not actual_data:
        raise BenchError(
            f"GET /statistics/netvalue warmup returned {len(actual_times or [])} "
            f"points, expected {len(expected_stats['times'])} seeded points from the "
            "last 14 days",
        )

    if actual_times == expected_stats['times'] and actual_data == expected_stats['data']:
        return

    for index, (exp_time, exp_data) in enumerate(
        zip(expected_stats['times'], expected_stats['data'], strict=True),
    ):
        act_time = actual_times[index] if index < len(actual_times) else None
        act_data = actual_data[index] if index < len(actual_data) else None
        if act_time != exp_time or act_data != exp_data:
            raise BenchError(
                'GET /statistics/netvalue warmup mismatch at index '
                f'{index}: expected time={exp_time} data={exp_data}, '
                f'got time={act_time} data={act_data}',
            )

    raise BenchError(
        f"GET /statistics/netvalue warmup returned {len(actual_times)} points, "
        f"expected {len(expected_stats['times'])} seeded points from the last 14 days",
    )


def _blockchain_balances_eth(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    # POST = forced refresh: every pass measures the full chain query path
    # (served by the harness mock rpc node), not the in-memory cache
    backend.request('POST', '/balances/blockchains/eth')


def _redecode_transactions(backend: BackendRunner, _expected: dict[str, Any]) -> None:
    # ignore_cache forces a full redecode of the profile's seeded ethereum transactions
    # (the only ones with backing evm_transactions rows and receipts). Decoding runs from
    # the stored receipts so the whole decode pipeline is measured without any network.
    backend.request(
        'POST',
        '/blockchains/transactions/decode',
        {
            'async_query': False,
            'ignore_cache': True,
            'chain': 'eth',
        },
    )


OPERATIONS: Final = (
    Operation(
        name='history_events_p1',
        profiles=('small', 'whale'),
        run=_history_events_p1,
    ),
    Operation(
        name='history_events_deep',
        profiles=('whale',),
        run=_history_events_deep,
    ),
    Operation(
        name='history_events_filtered',
        profiles=('whale',),
        run=_history_events_filtered,
    ),
    Operation(
        name='history_events_by_location',
        profiles=('whale',),
        run=_history_events_by_location,
    ),
    Operation(
        name='manual_balances',
        profiles=('small', 'whale'),
        run=_manual_balances,
    ),
    Operation(
        name='netvalue_stats_populated',
        profiles=('small', 'whale'),
        run=_netvalue_stats,
        verify=_verify_netvalue_stats,
    ),
    Operation(
        name='blockchain_balances_eth',
        profiles=('small', 'whale'),
        run=_blockchain_balances_eth,
    ),
    Operation(
        name='redecode_transactions',
        profiles=('small', 'whale'),
        run=_redecode_transactions,
    ),
)
