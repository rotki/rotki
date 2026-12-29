import re
from itertools import count
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_BITFINEX,
    LOCATION_BITSTAMP,
    LOCATION_COINBASE,
    LOCATION_GEMINI,
    LOCATION_KRAKEN,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.utils.database import DEFAULT_TEST_DB_PASSWORD

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.locations.types import LocationIdentifier


@pytest.fixture(scope='session', name='port_generator')
def fixture_port_generator(request, worker_id):
    """Generate deterministic non-overlapping ports across xdist workers."""
    worker_idx = 0
    if worker_id != 'master' and (match := re.match(r'gw(\d+)$', worker_id)) is not None:
        worker_idx = int(match.group(1))

    if hasattr(request.config, 'workerinput'):
        worker_count = int(request.config.workerinput['workercount'])
    else:
        worker_count = int(request.config.option.numprocesses or 1)

    step = max(1, worker_count)
    start_port = int(request.config.option.initial_port) + worker_idx
    return count(start_port, step)


@pytest.fixture
def db_password():
    return DEFAULT_TEST_DB_PASSWORD


@pytest.fixture
def rest_api_port(port_generator):
    return next(port_generator)


@pytest.fixture
def added_exchanges() -> Sequence[LocationIdentifier]:
    """A fixture determining which exchanges to add to a test rotkehlchen api server"""
    return (
        LOCATION_KRAKEN,
        LOCATION_POLONIEX,
        LOCATION_BINANCE,
        LOCATION_COINBASE,
        LOCATION_GEMINI,
        LOCATION_BITSTAMP,
        LOCATION_BITFINEX,
    )


@pytest.fixture
def network_mocking(request):
    """Uses the --no-network-mocking argument. By default when not passed, the network
    is mocked in all tests that are aware of it (by using this fixture).
    Once the --no-network-mocking argument is passed all tests that use this fixture
    switch to using the network instead.
    """
    return not request.config.getoption('--no-network-mocking', default=False)
