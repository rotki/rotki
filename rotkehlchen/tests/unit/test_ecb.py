import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import pytest
import requests

from rotkehlchen.api.result import OkResult
from rotkehlchen.api.services.assets import AssetsService
from rotkehlchen.constants import APPDIR_NAME, DAY_IN_SECONDS, HOUR_IN_SECONDS
from rotkehlchen.constants.assets import A_ETH, A_ETH_EURE, A_EUR, A_KFEE, A_USD
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.externalapis.ecb import ECBRates, _download
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tests.utils.constants import A_GBP, A_JPY
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.types import Price, Timestamp
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler

FRIDAY: Final = Timestamp(915753600)  # 1999-01-08 UTC
DOWNLOAD: Final = 'rotkehlchen.externalapis.ecb._download'
HEADER: Final = 'Date,USD,GBP,JPY,\n'
FIRST: Final = '1999-01-04,1.1,0.9,129,\n'
LAST: Final = '1999-01-08,1.2,0.8,N/A,\n'


@pytest.fixture(autouse=True)
def _disable_ecb_rates() -> None:
    """Override the conftest-level ECB bypass so these tests exercise real ECBRates."""
    return


def archive(rows: str = LAST + FIRST) -> bytes:
    with ZipFile(buffer := BytesIO(), 'w') as source:
        source.writestr('eurofxref-hist.csv', HEADER + rows)
    return buffer.getvalue()


def _write_cached_archive(ecb: ECBRates, data: bytes) -> None:
    ecb.path.parent.mkdir(parents=True, exist_ok=True)
    ecb.path.write_bytes(data)


def test_daily_cross_rates(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    assert ecb.path == tmp_path / APPDIR_NAME / 'eurofxref-hist.zip'
    data = archive('1999-01-15,1.3,0.7,130,\n' + LAST + FIRST)
    with patch(DOWNLOAD, return_value=data) as download:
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
    archive('1999-01-07,1.2,0.8,129,\n' + FIRST),
    archive(LAST.replace('1.2', 'NaN') + FIRST), archive(LAST.replace('1.2', '0') + FIRST),
    archive('1999-01-09,3,\n' + FIRST),
    archive('1999-01-11,1.3,0.7,130,\n' + FIRST),
], ids=[
    'broken-zip', 'shorter', 'missing-first', 'duplicate-date', 'older',
    'nan', 'zero', 'short-row', 'missing-publication',
])
def test_keep_valid_archive(tmp_path: Path, bad_data: bytes) -> None:
    ecb = ECBRates(tmp_path)
    _write_cached_archive(ecb, previous := archive())
    os.utime(ecb.path, (0, 0))
    with patch(DOWNLOAD, return_value=bad_data) as download:
        for _ in range(2):
            assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
        download.assert_called_once()
    assert ecb.path.read_bytes() == previous


def test_refresh_allows_currency_revision_and_future_mtime(tmp_path: Path) -> None:
    """A newer archive that drops a currency cell or replaces a future-dated file refreshes."""
    ecb = ECBRates(tmp_path)
    _write_cached_archive(ecb, archive())
    future_mtime = ts_now() + 10 * DAY_IN_SECONDS
    os.utime(ecb.path, (future_mtime, future_mtime))
    revised = archive('1999-01-11,1.3,0.7,130,\n' + LAST.replace('0.8', 'N/A') + FIRST)
    with patch(DOWNLOAD, return_value=revised) as download:
        assert ecb.query('EUR', 'USD', Timestamp(FRIDAY + 3 * DAY_IN_SECONDS)) == FVal('1.3')
        assert ecb.query('EUR', 'GBP', FRIDAY) is None
        download.assert_called_once()
    assert ecb.path.read_bytes() == revised


def test_download_streams_and_enforces_limits() -> None:
    payload = archive()
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [payload[:16], payload[16:]]
    with patch('rotkehlchen.externalapis.ecb.requests.get', return_value=response):
        assert _download() == payload
    response.raise_for_status.assert_called_once()

    response.iter_content.return_value = [b'x' * 32]
    with (
        patch('rotkehlchen.externalapis.ecb.MAX_SIZE', 16),
        patch('rotkehlchen.externalapis.ecb.requests.get', return_value=response),
        pytest.raises(ValueError, match='Oversized ECB response'),
    ):
        _download()

    response.raise_for_status.side_effect = requests.HTTPError('503')
    with (
        patch('rotkehlchen.externalapis.ecb.requests.get', return_value=response),
        pytest.raises(requests.HTTPError),
    ):
        _download()


def test_atomic_refresh(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    _write_cached_archive(ecb, previous := archive())
    os.utime(ecb.path, (0, 0))
    updated = archive(LAST.replace('1.2', '1.3') + FIRST)
    with patch(DOWNLOAD, return_value=updated):
        with patch.object(Path, 'replace', side_effect=OSError('disk error')) as replace:
            assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
            replace.assert_called_once_with(ecb.path)
        assert ecb.path.read_bytes() == previous
        assert list(ecb.path.parent.iterdir()) == [ecb.path]
        assert ECBRates(tmp_path).query('EUR', 'USD', FRIDAY) == FVal('1.3')
        assert ecb.path.read_bytes() == updated


def test_concurrent_queries(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    with patch(DOWNLOAD, return_value=archive()) as download, ThreadPoolExecutor(4) as pool:
        results = [pool.submit(ecb.query, 'EUR', 'USD', FRIDAY) for _ in range(10)]
        assert all(result.result(timeout=5) == FVal('1.2') for result in results)
        download.assert_called_once()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_historical_fiat_lookup(inquirer: Inquirer, tmp_path: Path) -> None:
    """Cache Friday's rate under the requested Sunday, keeping Monday's rate separate."""
    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    sunday = Timestamp(FRIDAY + 2 * DAY_IN_SECONDS)
    with (
        patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)),
        patch(DOWNLOAD, return_value=archive('1999-01-11,1.3,0.7,130,\n' + LAST + FIRST)),
        patch.object(Inquirer, '_query_fiat_rates_sources') as fallback,
    ):
        assert inquirer.query_historical_fiat_exchange_rates(
            eur, usd, Timestamp(sunday + 3600),
        ) == (rate := Price(FVal('1.2')))
        assert GlobalDBHandler.get_historical_price(eur, usd, sunday, 0) == HistoricalPrice(
            from_asset=eur,
            to_asset=usd,
            source=HistoricalPriceOracle.ECB,
            timestamp=sunday,
            price=rate,
        )
        assert GlobalDBHandler.get_historical_price(usd, eur, sunday, 0) is None
        assert GlobalDBHandler.get_historical_price(eur, usd, FRIDAY, 0) is None
        assert inquirer.query_historical_fiat_exchange_rates(
            eur, usd, Timestamp(sunday + DAY_IN_SECONDS),
        ) == FVal('1.3')
        with patch.object(inquirer._ecb, 'query') as query:
            assert inquirer.query_historical_fiat_exchange_rates(
                eur, usd, Timestamp(sunday + DAY_IN_SECONDS - 1),
            ) == rate
            query.assert_not_called()
        fallback.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_intraday_fiat_price_precedes_ecb(inquirer: Inquirer) -> None:
    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        from_asset=eur,
        to_asset=usd,
        source=HistoricalPriceOracle.MANUAL,
        timestamp=Timestamp(FRIDAY + 3600),
        price=(rate := Price(FVal('1.23'))),
    ))
    with patch.object(inquirer._ecb, 'query') as query:
        assert inquirer.query_historical_fiat_exchange_rates(eur, usd, FRIDAY) == rate
        query.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('offline', [False, True])
def test_unavailable_ecb_rate_falls_back_to_xrates(
        inquirer: Inquirer,
        tmp_path: Path,
        offline: bool,
) -> None:
    """A fresh archive ending on Friday cannot supply Monday's rate."""
    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    monday = Timestamp(FRIDAY + 3 * DAY_IN_SECONDS)
    ecb = ECBRates(tmp_path)
    if not offline:
        _write_cached_archive(ecb, archive())

    with (
        patch.object(inquirer, '_ecb', ecb),
        patch(DOWNLOAD, side_effect=requests.Timeout()) as download,
        patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', return_value={
            usd: Price(FVal('1.4')),
        }) as xrates,
    ):
        assert inquirer.query_historical_fiat_exchange_rates(eur, usd, monday) == FVal('1.4')
        xrates.assert_called_once_with(eur, monday)
        assert download.call_count == int(offline)


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('fallback_first', [True, False])
def test_fallback_does_not_mask_ecb(
        inquirer: Inquirer,
        tmp_path: Path,
        fallback_first: bool,
) -> None:
    usd, eur = A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset()
    jpy = A_JPY.resolve_to_fiat_asset()
    with (
        patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)),
        patch(DOWNLOAD, return_value=archive()),
        patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', return_value={
            eur: Price(FVal('0.81')), jpy: Price(FVal(120)),
        }) as fallback,
    ):
        for quote in ((jpy, eur) if fallback_first else (eur, jpy)):
            assert inquirer.query_historical_fiat_exchange_rates(usd, quote, FRIDAY) == (
                120 if quote == jpy else 1 / FVal('1.2')
            )
        assert inquirer.query_historical_fiat_exchange_rates(usd, eur, FRIDAY) == 1 / FVal('1.2')
        fallback.assert_called_once()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_ecb_revisions_invalidate_cached_cross_rates(inquirer: Inquirer, tmp_path: Path) -> None:
    eur, gbp = A_EUR.resolve_to_fiat_asset(), A_GBP.resolve_to_fiat_asset()
    sunday = Timestamp(FRIDAY + 2 * DAY_IN_SECONDS)
    monday = '1999-01-11,1.3,0.7,130,\n'
    query = inquirer.query_historical_fiat_exchange_rates
    ecb = ECBRates(tmp_path, persist=True)
    with (
        patch.object(inquirer, '_ecb', ecb),
        patch(DOWNLOAD, side_effect=[
            archive(monday + LAST.replace('0.8', value) + FIRST)
            for value in ('0.8', '0.7', 'N/A')
        ]),
        patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', return_value={}),
        patch('rotkehlchen.inquirer.get_historical_frankfurter_exchange_rates', return_value={}),
    ):
        assert query(eur, gbp, FRIDAY) == query(eur, gbp, sunday) == FVal('0.8')
        next_day = Timestamp(sunday + DAY_IN_SECONDS)
        assert query(eur, gbp, next_day) == FVal('0.7')
        for source in (HistoricalPriceOracle.MANUAL, HistoricalPriceOracle.XRATESCOM):
            GlobalDBHandler.add_single_historical_price(HistoricalPrice(
                A_USD, eur, source, FRIDAY, Price(FVal('0.99')),
            ))

        ecb._refresh_at = 0
        assert query(gbp, eur, FRIDAY) == 1 / FVal('0.7')
        assert query(eur, gbp, FRIDAY) == query(eur, gbp, sunday) == FVal('0.7')
        GlobalDBHandler.add_single_historical_price(HistoricalPrice(
            eur, gbp, HistoricalPriceOracle.XRATESCOM, sunday, Price(FVal('0.6')),
        ))
        ecb._refresh_at = 0
        for _ in range(2):
            assert query(eur, gbp, Timestamp(sunday + 50000)) == FVal('0.6')
        assert query(gbp, eur, FRIDAY) is None
        assert query(eur, gbp, FRIDAY) is None
        assert GlobalDBHandler.get_historical_price(eur, gbp, next_day, 0) == HistoricalPrice(
            eur, gbp, HistoricalPriceOracle.ECB, next_day, Price(FVal('0.7')),
        )
        for source in (HistoricalPriceOracle.MANUAL, HistoricalPriceOracle.XRATESCOM):
            assert GlobalDBHandler.get_historical_price(A_USD, eur, FRIDAY, 0, (source,)) == (
                HistoricalPrice(A_USD, eur, source, FRIDAY, Price(FVal('0.99')))
            )


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('first_download', [False, True])
def test_ecb_supersedes_weekend_fallback(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        first_download: bool,
) -> None:
    """Monday's publication covers Saturday. Friday's fallbacks still agree or lack a rate."""
    ecb = ECBRates(tmp_path, persist=True)
    if not first_download:
        _write_cached_archive(ecb, archive())
        os.utime(ecb.path, (0, 0))

    saturday = Timestamp(FRIDAY + DAY_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(A_EUR, quote, HistoricalPriceOracle.XRATESCOM, day, Price(FVal(price)))
        for quote, day, price in (
            (A_GBP, FRIDAY, '0.8'),
            (A_JPY, FRIDAY, '129'),
            (A_GBP, saturday, '0.7'),
        )
    ])
    with patch(DOWNLOAD, return_value=archive('1999-01-11,1.3,0.7,130,\n' + LAST + FIRST)):
        monday = Timestamp(FRIDAY + 3 * DAY_IN_SECONDS)
        assert ecb.query('EUR', 'USD', monday) == FVal('1.3')
        changes, _ = globaldb.get_manual_price_changes(-1)
        assert len(changes) == 1
        assert changes[0][1:] == ('EUR', 'GBP', saturday)
        ecb._refresh_at = 0
        assert ecb.query('EUR', 'USD', monday) == FVal('1.3')
        assert globaldb.get_manual_price_changes(changes[0][0])[0] == []


def test_stale_archive_remains_usable_during_outage(tmp_path: Path) -> None:
    ecb = ECBRates(tmp_path)
    _write_cached_archive(ecb, archive())
    os.utime(ecb.path, (0, 0))
    with patch(DOWNLOAD, side_effect=requests.Timeout()) as download:
        assert ecb.query('EUR', 'USD', FRIDAY) == FVal('1.2')
        assert ecb.query('EUR', 'GBP', FRIDAY) == FVal('0.8')
        download.assert_called_once()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_current_price_queries', [False])
@pytest.mark.parametrize('current_first', [True, False])
def test_current_quotes_do_not_mask_ecb(
        inquirer: Inquirer,
        tmp_path: Path,
        current_first: bool,
) -> None:
    usd, eur = A_USD.resolve_to_fiat_asset(), A_EUR.resolve_to_fiat_asset()
    jpy = A_JPY.resolve_to_fiat_asset()
    query = inquirer.query_historical_fiat_exchange_rates
    rate = 1 / FVal('1.2')
    with (
        patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)),
        patch(DOWNLOAD, return_value=archive()),
        patch('rotkehlchen.inquirer.ts_now', return_value=FRIDAY) as now,
        patch('rotkehlchen.externalapis.ecb.ts_now', now),
        patch('rotkehlchen.inquirer.get_current_xratescom_exchange_rates', return_value={
            eur: Price(FVal('0.81')), jpy: Price(FVal(120)),
        }) as current,
    ):
        if not current_first:
            assert query(usd, eur, FRIDAY) == rate
        assert inquirer._query_fiat_pair(usd, jpy) is not None
        if current_first:
            assert GlobalDBHandler.get_historical_prices(
                [(usd, eur, Timestamp(FRIDAY + 1800))], HOUR_IN_SECONDS,
            ) == [None]
        assert inquirer.get_fiat_usd_exchange_rates([eur])[eur] == FVal('0.81')
        assert query(usd, eur, FRIDAY) == rate
        assert inquirer.get_fiat_usd_exchange_rates([eur])[eur] == FVal('0.81')
        current.assert_called_once_with(usd)
        now.return_value = Timestamp(FRIDAY + DAY_IN_SECONDS)
        assert query(usd, eur, FRIDAY) == rate
        for offset in (0, 3600):
            entry = GlobalDBHandler.get_historical_prices(
                [(usd, eur, Timestamp(FRIDAY + offset))], DAY_IN_SECONDS,
            )[0]
            assert entry is not None and entry.price == rate
        GlobalDBHandler.add_single_historical_price(HistoricalPrice(
            usd, eur, HistoricalPriceOracle.MANUAL, FRIDAY, Price(FVal('0.9')),
        ))
        assert query(usd, eur, FRIDAY) == FVal('0.9')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('stale_archive', [False, True])
def test_offline_refresh_uses_persisted_rate(
        inquirer: Inquirer,
        tmp_path: Path,
        stale_archive: bool,
) -> None:
    ecb = ECBRates(tmp_path, persist=True)
    if stale_archive:
        _write_cached_archive(ecb, archive(FIRST))  # too old to supply Friday's rate
        os.utime(ecb.path, (0, 0))

    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        eur, usd, HistoricalPriceOracle.ECB, FRIDAY, Price(FVal('1.2')),
    ))
    with (
        patch.object(inquirer, '_ecb', ecb),
        patch(DOWNLOAD, side_effect=requests.Timeout()) as download,
        patch.object(Inquirer, '_query_fiat_rates_sources') as fallback,
    ):
        for _ in range(2):
            assert inquirer.query_historical_fiat_exchange_rates(eur, usd, FRIDAY) == FVal('1.2')
        download.assert_called_once()
        fallback.assert_not_called()


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize(('asset', 'base', 'quote', 'factor'), [
    (A_KFEE, A_USD, A_EUR, FVal('0.01')),
    (A_ETH_EURE, A_EUR, A_USD, FVal(1)),
])
def test_special_asset_cached_fiat_day(
        inquirer: Inquirer,  # pylint: disable=unused-argument
        asset: Asset,
        base: Asset,
        quote: Asset,
        factor: FVal,
) -> None:
    monday = Timestamp(FRIDAY + 3 * DAY_IN_SECONDS)
    sunday = Timestamp(monday - DAY_IN_SECONDS)
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(base, quote, HistoricalPriceOracle.ECB, sunday, Price(FVal('1.2'))),
        HistoricalPrice(base, quote, HistoricalPriceOracle.ECB, monday, Price(FVal('1.3'))),
    ])
    query = PriceHistorian.get_price_for_special_asset
    timestamp = Timestamp(monday - 1800)
    assert query(asset, quote, timestamp, HOUR_IN_SECONDS) is None
    assert query(asset, quote, timestamp, DAY_IN_SECONDS) == factor * FVal('1.2')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('historical_price_oracles_order', [(HistoricalPriceOracle.DEFILLAMA,)])
def test_crypto_conversion_tracks_ecb_revision(
        price_historian: PriceHistorian,
        inquirer: Inquirer,
        tmp_path: Path,
) -> None:
    ecb = ECBRates(tmp_path, persist=True)
    query = price_historian.query_historical_price
    service = AssetsService(MagicMock())

    def cached_price(timestamp: Timestamp, period: int) -> FVal | None:
        result = service.get_historical_assets_price([(A_ETH, timestamp)], A_EUR, period)
        assert isinstance(result, OkResult)
        if (value := result.result['assets'].get('ETH', {}).get(timestamp)) is None:
            return None
        return FVal(value)

    direct = HistoricalPrice(
        A_ETH, A_GBP, HistoricalPriceOracle.COINGECKO, FRIDAY, Price(FVal(99)),
    )
    GlobalDBHandler.add_single_historical_price(direct)
    with (
        patch.object(inquirer, '_ecb', ecb),
        patch(DOWNLOAD, side_effect=[archive(), archive(LAST.replace('1.2', '1.4') + FIRST)]),
        patch.object(price_historian._defillama, '_query', return_value={
            'coins': {'coingecko:ethereum': {'price': '120'}},
        }) as oracle,
    ):
        assert query(A_ETH, A_EUR, FRIDAY) == 120 * (1 / FVal('1.2'))
        assert cached_price(FRIDAY, DAY_IN_SECONDS) == 120 * (1 / FVal('1.2'))
        assert cached_price(Timestamp(FRIDAY - 1), DAY_IN_SECONDS) is None
        later = Timestamp(FRIDAY + HOUR_IN_SECONDS + 1)
        GlobalDBHandler.add_historical_prices([HistoricalPrice(
            A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, later, Price(FVal(144)),
        )])
        assert cached_price(later, HOUR_IN_SECONDS) is None
        assert cached_price(later, DAY_IN_SECONDS) == 144 * (1 / FVal('1.2'))
        ecb._refresh_at = 0
        assert query(A_USD, A_EUR, FRIDAY) == 1 / FVal('1.4')
        assert cached_price(FRIDAY, DAY_IN_SECONDS) == 120 * (1 / FVal('1.4'))
        assert query(A_ETH, A_EUR, FRIDAY) == 120 * (1 / FVal('1.4'))
        assert query(A_ETH, A_USD, FRIDAY) == 120
        oracle.assert_called_once()
        assert GlobalDBHandler.get_historical_price(A_ETH, A_GBP, FRIDAY, 0) == direct


@pytest.mark.parametrize('use_clean_caching_directory', [True])
def test_refresh_preserves_edited_ecb_rate(inquirer: Inquirer, tmp_path: Path) -> None:
    eur, usd = A_EUR.resolve_to_fiat_asset(), A_USD.resolve_to_fiat_asset()
    query = inquirer.query_historical_fiat_exchange_rates
    with patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)), patch(
        DOWNLOAD, return_value=archive(),
    ):
        assert query(eur, usd, FRIDAY) == FVal('1.2')
    assert GlobalDBHandler.edit_manual_price(HistoricalPrice(
        eur, usd, HistoricalPriceOracle.ECB, FRIDAY, Price(FVal('1.6')),
    ))
    with patch.object(inquirer, '_ecb', ECBRates(tmp_path, persist=True)):
        for _ in range(2):
            assert query(eur, usd, FRIDAY) == FVal('1.6')


@pytest.mark.parametrize('use_clean_caching_directory', [True])
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('historical_price_oracles_order', [(HistoricalPriceOracle.DEFILLAMA,)])
@pytest.mark.parametrize('relogin', [False, True])
@pytest.mark.parametrize('fallback_first', [False, True])
def test_ecb_revision_reprices_stored_cost_basis(
        database: DBHandler,
        price_historian: PriceHistorian,
        inquirer: Inquirer,
        tmp_path: Path,
        relogin: bool,
        fallback_first: bool,
) -> None:
    def stored_basis() -> FVal:
        with database.conn.read_ctx() as cursor:
            return FVal(cursor.execute(
                'SELECT basis_per_unit FROM event_cost_basis',
            ).fetchone()[0])

    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_EUR.resolve_to_asset_with_oracles(),
        ))
        DBHistoryEvents(database).add_history_events(cursor, [
            make_evm_event(timestamp=FRIDAY, event_type=HistoryEventType.RECEIVE),
        ])

    with (
        patch.object(inquirer, '_ecb', ecb := ECBRates(tmp_path, persist=True)),
        patch(DOWNLOAD, side_effect=[
            archive(FIRST) if fallback_first else archive(),
            archive(LAST.replace('1.2', '1.5') + FIRST),
        ]),
        patch('rotkehlchen.inquirer.get_historical_xratescom_exchange_rates', return_value={
            A_EUR: Price(FVal('0.75')),
        }) as fallback,
        patch.object(price_historian._defillama, '_query', return_value={
            'coins': {'coingecko:ethereum': {'price': '120'}},
        }) as oracle,
    ):
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert stored_basis() == (90 if fallback_first else 100)
        assert fallback.call_count == int(fallback_first)
        ecb._refresh_at = 0
        assert ecb.query('EUR', 'GBP', FRIDAY) == FVal('0.8')
        if relogin:
            DBHistoryEvents(database).apply_manual_price_changes()
            with database.conn.read_ctx() as cursor:
                assert database.get_static_cache(
                    cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS,
                ) == str(FRIDAY * 1000)
        assert process_cost_basis(database, database.msg_aggregator) is True
        assert stored_basis() == 80
        assert price_historian.query_historical_price(A_ETH, A_EUR, FRIDAY) == 80
        oracle.assert_called_once()
