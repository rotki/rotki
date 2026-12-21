import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Final
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import requests

from rotkehlchen.constants import DAY_IN_SECONDS
from rotkehlchen.constants.assets import A_EUR, A_USD
from rotkehlchen.externalapis.ecb import ECBRates
from rotkehlchen.fval import FVal
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.types import Timestamp

FRIDAY: Final = Timestamp(915753600)  # 1999-01-08 UTC
DOWNLOAD: Final = 'rotkehlchen.externalapis.ecb._download'
HEADER: Final = 'Date,USD,GBP,JPY,\n'
FIRST: Final = '1999-01-04,1.1,0.9,129,\n'
LAST: Final = '1999-01-08,1.2,0.8,N/A,\n'


def archive(rows: str = LAST + FIRST) -> bytes:
    with ZipFile(buffer := BytesIO(), 'w') as source:
        source.writestr('eurofxref-hist.csv', HEADER + rows)
    return buffer.getvalue()


def test_daily_cross_rates(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    with patch(DOWNLOAD, return_value=archive()) as download:
        assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
        assert ecb.query('USD', 'EUR', FRIDAY) == 1 / FVal('1.2')
        assert ecb.query('GBP', 'USD', Timestamp(FRIDAY + 2 * DAY_IN_SECONDS)) == FVal('1.5')
        assert ecb.query('EUR', 'USD', Timestamp(FRIDAY - 1)) == FVal('1.1')
        assert ecb.query('EUR', 'USD', Timestamp(FRIDAY + 5 * DAY_IN_SECONDS)) == FVal('1.2')
        assert ecb.query('EUR', 'USD', Timestamp(FRIDAY + 6 * DAY_IN_SECONDS)) is None
        assert ecb.query('EUR', 'JPY', FRIDAY) is None
        assert ecb.query('EUR', 'XYZ', FRIDAY) is None
        assert ECBRates(tmp_path).query('EUR', 'USD', FRIDAY) == FVal('1.2')
        download.assert_called_once()


@pytest.mark.parametrize('bad_data', [
    b'broken zip', archive(FIRST), archive(LAST), archive(FIRST + FIRST),
    archive(LAST.replace('1.2', 'NaN') + FIRST), archive(LAST.replace('1.2', '0') + FIRST),
    archive(LAST.replace('0.8', 'N/A') + FIRST), archive('1999-01-09,3,\n' + FIRST),
])
def test_keep_valid_archive(tmp_path: Path, bad_data: bytes) -> None:
    ecb = ECBRates(tmp_path)
    ecb.path.write_bytes(previous := archive())
    os.utime(ecb.path, (0, 0))
    with patch(DOWNLOAD, return_value=bad_data) as download:
        for _ in range(2):
            assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
        download.assert_called_once()
    assert ecb.path.read_bytes() == previous


def test_atomic_refresh(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    ecb.path.write_bytes(previous := archive())
    os.utime(ecb.path, (0, 0))
    updated = archive(LAST.replace('1.2', '1.3') + FIRST)
    with patch(DOWNLOAD, return_value=updated):
        with patch.object(Path, 'replace', side_effect=OSError('disk error')) as replace:
            assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
            replace.assert_called_once_with(ecb.path)
        assert ecb.path.read_bytes() == previous
        assert list(tmp_path.iterdir()) == [ecb.path]
        assert ECBRates(tmp_path).query('EUR', 'USD', FRIDAY) == FVal('1.3')
        assert ecb.path.read_bytes() == updated


def test_concurrent_queries(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    with patch(DOWNLOAD, return_value=archive()) as download, ThreadPoolExecutor(4) as pool:
        results = [pool.submit(ecb.query, 'EUR', 'USD', FRIDAY) for _ in range(10)]
        assert all(result.result(timeout=5) == FVal('1.2') for result in results)
        download.assert_called_once()


def test_historical_fiat_lookup(inquirer: Inquirer, tmp_path: Path) -> None:
    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    with (
        patch.object(inquirer, '_ecb', ECBRates(tmp_path)),
        patch(DOWNLOAD, return_value=archive()) as download,
        patch.object(Inquirer, '_query_fiat_rates_sources', return_value=FVal(2)) as fallback,
        patch('rotkehlchen.inquirer.GlobalDBHandler.get_historical_price') as cached,
    ):
        cached.return_value.price = FVal(3)
        assert inquirer.query_historical_fiat_exchange_rates(eur, usd, FRIDAY) == FVal(3)
        download.assert_not_called()
        cached.return_value = None
        assert inquirer.query_historical_fiat_exchange_rates(eur, usd, FRIDAY) == FVal('1.2')
        fallback.assert_not_called()
        with (
            patch.object(inquirer, '_ecb', ECBRates(tmp_path / 'offline')),
            patch(DOWNLOAD, side_effect=requests.Timeout()),
        ):
            assert inquirer.query_historical_fiat_exchange_rates(eur, usd, FRIDAY) == FVal(2)
        fallback.assert_called_once()
