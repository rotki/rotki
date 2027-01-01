"""Backend launcher for benchmark runs: no shipped code is modified.

Mirrors ``python -m rotkehlchen`` with benchmark-only patches for external
services, protocol caches and the REST clock. Every HTTP request leaving this process
for a non-localhost destination is transparently redirected to the local mock
server (ROTKI_BENCH_MOCK_URL), with the original host preserved in a header
so the mock can answer per service. This guarantees zero network egress
during benchmarks and turns any unmocked dependency into a fast, visible
refusal instead of silent nondeterministic network traffic.

The same pattern as the premium monkeypatch idea (design §5.3): the patch
lives in the harness, never in shipped backend code.
"""

import datetime
import os
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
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


def _never_update_protocol_cache(*_args: Any, **_kwargs: Any) -> bool:
    return False


with ExitStack() as patches:
    patches.enter_context(patch.object(requests.adapters.HTTPAdapter, 'send', _redirecting_send))

    # Keep seeded caches fresh. The mock cannot serve protocol refreshes, and decoders
    # bind this function at import time, so patch it before loading the app.
    import rotkehlchen.chain.ethereum.utils as _eth_utils

    patches.enter_context(patch.object(
        _eth_utils, 'should_update_protocol_cache', _never_update_protocol_cache,
    ))

    if (bench_now := os.environ.get('ROTKI_BENCH_NOW')) is not None:
        import rotkehlchen.api.rest as rest_api

        _bench_ts = int(bench_now)

        class _FrozenDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz: datetime.tzinfo | None = None) -> _FrozenDatetime:
                instant = cls.fromtimestamp(_bench_ts, tz=datetime.UTC)
                return instant if tz is None else instant.astimezone(tz)

        # Only the REST date window should follow the seeded snapshot clock.
        patches.enter_context(patch.object(rest_api, 'datetime', SimpleNamespace(
            datetime=_FrozenDatetime,
            UTC=datetime.UTC,
            timedelta=datetime.timedelta,
        )))

    from rotkehlchen.__main__ import main

    main()
