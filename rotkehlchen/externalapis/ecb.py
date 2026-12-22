"""Daily euro reference rates. Source: ECB statistics.

Keep the original archive intact and calculate cross-rates locally.
https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html
"""
import csv
import logging
import re
import zlib
from datetime import date
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Final
from zipfile import BadZipFile, ZipFile

import requests

from rotkehlchen.constants import APPDIR_NAME, DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.fval import FVal
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import Price
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.types import Timestamp

log = RotkehlchenLogsAdapter(logging.getLogger(__name__))
URL: Final = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip'
EPOCH: Final = date(1970, 1, 1).toordinal()
FIRST_DAY: Final = date(1999, 1, 4).toordinal() - EPOCH
MAX_LOOKBACK: Final = 5
MAX_SIZE: Final = 8 * 1024 * 1024
RATE: Final = re.compile(r'[0-9]+(?:\.[0-9]+)?')
ARCHIVE_ERRORS: Final = (BadZipFile, OSError, ValueError, csv.Error, EOFError, zlib.error, RuntimeError)  # noqa: E501
type Rates = dict[int, dict[str, str]]


def _parse_archive(data: bytes) -> Rates:
    """Index by UTC day. Keep decimal strings to avoid constructing 220k unused FVals."""
    rates: Rates = {}
    with ZipFile(BytesIO(data)) as archive:
        if (
            len(archive.infolist()) != 1 or
            (info := archive.infolist()[0]).filename != 'eurofxref-hist.csv' or
            info.file_size > MAX_SIZE
        ):
            raise ValueError('Unexpected ECB archive contents')
        with archive.open(info) as raw:
            csv_bytes = raw.read(MAX_SIZE + 1)
        if len(csv_bytes) > MAX_SIZE:
            raise ValueError('Oversized ECB archive contents')
        with TextIOWrapper(BytesIO(csv_bytes), encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream, strict=True)
            header = next(reader, [])
            if header[-1:] == ['']:  # ECB ends each line with a comma
                header.pop()
            if (
                header[:1] != ['Date'] or 'USD' not in header or 'EUR' in header or
                len(set(header)) != len(header) or
                any(re.fullmatch(r'[A-Z]{3}', code) is None for code in header[1:])
            ):
                raise ValueError('Invalid ECB currency header')

            for row in reader:
                if row[-1:] == ['']:
                    row.pop()
                if len(row) != len(header):
                    raise ValueError(f'Invalid ECB row {reader.line_num}')
                day = date.fromisoformat(row[0]).toordinal() - EPOCH
                if day in rates:
                    raise ValueError(f'Duplicate ECB date {row[0]}')
                values = rates[day] = {'EUR': '1'}
                for code, value in zip(header[1:], row[1:], strict=True):
                    if value == 'N/A':
                        continue
                    if RATE.fullmatch(value) is None or value.strip('0.') == '':
                        raise ValueError(f'Invalid ECB rate for {code} on {row[0]}')
                    values[code] = value
                if 'USD' not in values:
                    raise ValueError(f'Missing ECB USD rate on {row[0]}')

    if FIRST_DAY not in rates:
        raise ValueError('Incomplete ECB history')
    return rates


def _download() -> bytes:
    with requests.get(
        url=URL, timeout=CachedSettings().get_timeout_tuple(), stream=True,
    ) as response:
        response.raise_for_status()
        data = bytearray()
        for block in response.iter_content(chunk_size=65536):
            data.extend(block)
            if len(data) > MAX_SIZE:
                raise ValueError('Oversized ECB response')
        return bytes(data)


class ECBRates:
    """Share one lazy archive download across all historical fiat pairs."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / APPDIR_NAME / 'eurofxref-hist.zip'
        self._rates: Rates = {}
        self._latest_day = 0
        self._refresh_at = 0
        self._lock = Lock()

    def _refresh(self, now: Timestamp) -> None:
        self._refresh_at = now + HOUR_IN_SECONDS
        if len(self._rates) == 0 and self.path.is_file():
            try:
                if (stat := self.path.stat()).st_size > MAX_SIZE:
                    raise ValueError('Oversized cached ECB archive')
                self._rates = _parse_archive(self.path.read_bytes())
                mtime = int(stat.st_mtime)
                if mtime <= now < (expires := mtime + DAY_IN_SECONDS):
                    self._refresh_at = expires
                    return
            except ARCHIVE_ERRORS as e:
                log.warning('Failed to read cached ECB rates', error=repr(e))

        try:
            rates = _parse_archive(data := _download())
            if len(self._rates) > 0 and (
                len(rates) < len(self._rates) or
                max(rates) < max(self._rates)
            ):
                raise ValueError('ECB update is older or shorter than cached archive')

            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as tmp:
                tmp.write(data)
                tmp.close()
                Path(tmp.name).replace(self.path)
            self._rates = rates
            self._refresh_at = now + DAY_IN_SECONDS
        except ARCHIVE_ERRORS as e:
            log.warning('Failed to refresh ECB rates', error=repr(e))

    def query(self, base: str, quote: str, timestamp: Timestamp) -> Price | None:
        """Only bridge gaps between publications, using both legs from the same day."""
        day = timestamp // DAY_IN_SECONDS
        if day < FIRST_DAY or timestamp > (now := ts_now()):
            return None

        with self._lock:
            if now >= self._refresh_at:
                self._refresh(now)
                self._latest_day = max(self._rates, default=0)
            if day > self._latest_day:
                return None
            rates = self._rates

        for offset in range(MAX_LOOKBACK + 1):
            if (values := rates.get(day - offset)) is not None:
                if base not in values or quote not in values:
                    return None
                return Price(FVal(values[quote]) / FVal(values[base]))
        return None
