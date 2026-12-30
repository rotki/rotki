"""Backend launcher for benchmark runs: no shipped code is modified.

Mirrors ``python -m rotkehlchen`` (gevent monkey-patching first) but applies
one surgical patch before starting: every HTTP request leaving this process
for a non-localhost destination is transparently redirected to the local mock
server (ROTKI_BENCH_MOCK_URL), with the original host preserved in a header
so the mock can answer per service. This guarantees zero network egress
during benchmarks and turns any unmocked dependency into a fast, visible
refusal instead of silent nondeterministic network traffic.

The same pattern as the premium monkeypatch idea (design §5.3): the patch
lives in the harness, never in shipped backend code.
"""

import os
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests.adapters

MOCK_URL = os.environ['ROTKI_BENCH_MOCK_URL']
ORIGINAL_HOST_HEADER = 'X-Bench-Original-Host'

_mock_parts = urlsplit(MOCK_URL)
_local_hosts = {'127.0.0.1', 'localhost', '::1'}
_original_send = requests.adapters.HTTPAdapter.send


def _redirecting_send(self: Any, request: Any, **kwargs: Any) -> Any:
    parts = urlsplit(request.url)
    if (parts.hostname or '') not in _local_hosts:
        request.headers[ORIGINAL_HOST_HEADER] = parts.hostname or ''
        request.url = urlunsplit(
            (_mock_parts.scheme, _mock_parts.netloc, parts.path, parts.query, ''),
        )
        kwargs['verify'] = False  # the mock is plain http; nothing real is contacted
    return _original_send(self, request, **kwargs)


requests.adapters.HTTPAdapter.send = _redirecting_send

# Protocol on-chain caches (curve pools, gearbox lists, ...) refresh from chain whenever a
# decode (or balances) runs and a cache looks stale -- which it always does on a fresh
# profile. The mock serves no real protocol data, so those refreshes are meaningless and, for
# calls returning complex tuples, the generic zero-word answer even breaks abi decoding. Force
# every protocol cache "fresh" so decode/balances run entirely on the seeded data. Patched
# before importing the app so the 14 modules that `from ... import` it bind the no-op version.
import rotkehlchen.chain.ethereum.utils as _eth_utils


def _never_update_protocol_cache(*_args: Any, **_kwargs: Any) -> bool:
    return False


_eth_utils.should_update_protocol_cache = _never_update_protocol_cache

if (bench_now := os.environ.get('ROTKI_BENCH_NOW')) is not None:
    # Pin the clock the REST API sees to the seeded snapshot date so date-windowed
    # endpoints (e.g. GET /statistics/netvalue) return the seeded data no matter
    # when the benchmark runs. Production keeps using the real clock.
    import datetime
    from types import SimpleNamespace

    import rotkehlchen.api.rest as rest_api

    _frozen_now = datetime.datetime.fromtimestamp(int(bench_now), tz=datetime.UTC)

    class _FrozenDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> _FrozenDatetime:
            return _frozen_now if tz is None else _frozen_now.astimezone(tz)

    rest_api.datetime = SimpleNamespace(
        datetime=_FrozenDatetime,
        UTC=datetime.UTC,
        timedelta=datetime.timedelta,
    )

from rotkehlchen.__main__ import main

main()
