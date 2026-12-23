import json
from typing import TYPE_CHECKING
from unittest.mock import patch

from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_ETH2, A_USDC, A_USDT
from rotkehlchen.constants.resolver import strethaddress_to_identifier
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import (
    LOCATION_BINANCE,
    LOCATION_POLONIEX,
)
from rotkehlchen.tests.utils.exchanges import POLONIEX_MOCK_DEPOSIT_WITHDRAWALS_RESPONSE
from rotkehlchen.tests.utils.mock import MockResponse

if TYPE_CHECKING:

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.rotkehlchen import Rotkehlchen
    from rotkehlchen.types import Timestamp

TEST_END_TS = 1559427707


# Prices queried by cryptocompare
prices = {
    'USD': {
        'EUR': {
            1446979735: FVal('0.9318'),
            1459024920: FVal('0.8982'),
            1463508234: FVal('0.8878'),
            1467279735: FVal('0.9004'),
            1485895742: FVal('0.9327'),
            1500705839: FVal('0.8547'),
            1519001640: FVal('0.8071'),
            1539713238: FVal('0.8612'),
            1609537953: FVal('0.82411'),
            1609877514: FVal('0.812'),
            1611426233: FVal('0.8218'),
        },
    },
    'EUR': {
        'USD': {
            1467279735: FVal('1.1001'),
            1599221029: FVal('1.1001'),
            1599492244: FVal('1.1001'),
            1600380544: FVal('1.1001'),
            1600395691: FVal('1.1001'),
            1600473301: FVal('1.1001'),
        },
    },
    'BTC': {
        'EUR': {
            1428994442: FVal(210.865),
            1437279735: FVal('250'),
            1446979735: FVal(355.9),
            1448994442: FVal(338.805),
            1449809536: FVal(386.175),
            1458994442: FVal(373.295),
            1464393600: FVal(422.9),
            1467279735: FVal(420),
            1473505138: FVal(556.435),
            1473897600: FVal(542.87),
            1475042230: FVal(537.805),
            1476536704: FVal(585.96),
            1476979735: FVal(578.505),
            1479200704: FVal(667.185),
            1480683904: FVal(723.505),
            1483314171: FVal(947.175),
            1484629704: FVal(810.49),
            1486299904: FVal(942.78),
            1487289600: FVal(979.39),
            1488373504: FVal('1156.18'),
            1491177600: FVal(1039.935),
            1491231601: FVal(1062.67),
            1491593374: FVal('1123.86'),
            1493650800: FVal(1259.295),
            1493737201: FVal(1310.735),
            1495551601: FVal(2030.01),
            1495969504: FVal(1964.685),
            1498694400: FVal(2244.465),
            1500595200: FVal('2295.68'),
            1500705839: FVal('2424.4'),
            1512561941: FVal(10929.925),
            1512693374: FVal(14415.365),
            1514937600: FVal('12786.04'),
            1539713117: FVal(5626.17),
            1539713237: FVal(5626.17),
            1566572401: FVal(9367.55),
        },
    },
    'BCH': {
        'EUR': {
            1512693374: FVal('1175.06'),
            1524937600: FVal('1146.98'),
            1525937600: FVal('1272.05'),
            1552304352: FVal('114.27'),
        },
    },
    'ETH': {
        'EUR': {
            1435979735: FVal('0.1'),
            1438994442: FVal(2.549),
            1439048640: FVal(1.13),
            1439048643: FVal(1.13),
            1439048645: FVal(1.13),
            1439994442: FVal(1.134),
            1446979735: FVal(0.8583),
            1448994442: FVal(0.83195),
            1457279735: ONE,
            1459024920: FVal('9.875'),
            1461021812: FVal('7.875'),
            1463184190: FVal(9.187),
            1463508234: FVal(10.785),
            1468994442: FVal(10.80),
            1473505138: FVal(10.36),
            1475042230: FVal(11.925),
            1476536704: FVal(10.775),
            1479510304: FVal(8.9145),
            1482138141: FVal('7.345'),
            1483313925: FVal(7.764),
            1491062063: FVal(47.865),
            1493291104: FVal(53.175),
            1493737200: FVal(69.505),
            1496979735: FVal(251.36),
            1501062063: FVal(175.44),
            1506979735: FVal('253.39'),
            1508924574: FVal('252.74'),
            1511626623: FVal(396.56),
            1512561941: FVal(380.34),
            1512561942: FVal(380.34),
            1539388574: FVal('168.7'),
            1539713117: FVal(178.615),
            1539713237: FVal(178.615),
            1539713238: FVal(178.615),
            1566687695: FVal(178.615),
            1566726126: FVal('167.58'),
            1569366095: FVal('161.59'),
            1569924574: FVal('161.59'),
            1607727600: FVal('449.68'),
            1607814000: FVal('469.82'),
            1607900400: FVal('486.57'),
            1609537953: FVal(598.26),
            1609950165: FVal('978.54'),
            1624395186: FVal(1862.06),
            1624791600: FVal(1659.59),
            1628994441: FVal(3258.55),
            1625001464: FVal(1837.31),
            1636638550: FVal(4641.49),
            1636740198: FVal(4042.84),
            1640493374: FVal(4072.51),
            1681343455: FVal('1746.99'),
            1685198279: FVal('1701.45'),
            1691693607: FVal('1698.56'),
        },
        'USD': {
            1624798800: FVal(1983.33),
            1628994441: FVal(3258.55),
            1636638550: FVal(4641.49),
            1636738550: FVal(4042.84),
            1636740198: FVal(4042.84),
            1640493374: FVal(4072.51),
            1651258550: FVal(3903.45),
            1651259834: FVal(2904.42),
        },
    },
    'ETC': {
        'EUR': {
            1481979135: FVal('0.9514'),
        },
    },
    A_USDC.identifier: {
        'EUR': {
            1612051199: FVal(0.8241),
        },
    },
    strethaddress_to_identifier('0x255Aa6DF07540Cb5d3d297f0D0D4D84cb52bc8e6'): {  # RDN
        'EUR': {
            1512561942: ZERO,
        },
    },
    strethaddress_to_identifier('0xc00e94Cb662C3520282E6f5717214004A7f26888'): {  # COMP
        'EUR': {
            1635314397: ZERO,
        },
    },
    strethaddress_to_identifier('0x1776e1F26f98b1A5dF9cD347953a26dd3Cb46671'): {  # NMR
        'EUR': {
            1609877514: FVal('23.15'),
        },
    },
    'ALGO': {
        'EUR': {
            1611426233: FVal('0.4573'),
        },
    },
    'CHF': {
        'EUR': {
            1496979735: FVal(1.001),
        },
    },
    'LTC': {
        'EUR': {
            1493650800: FVal(14.07),
            1493737200: FVal(14.56),
            1612051199: FVal(109.99),
        },
    },
    'XMR': {
        'EUR': {
            1447279735: FVal('0.4'),
            1449809536: FVal(0.39665),
            1458070370: FVal('1.0443027675'),
            1539713238: FVal(91.86),
        },
    },
    'DASH': {
        'EUR': {
            1479200704: FVal(9.0015),
            1480683904: FVal(8.154),
            1483351504: FVal(11.115),
            1484629704: FVal(12.88),
            1485252304: FVal(13.48),
            1486299904: FVal(15.29),
            1487027104: FVal(16.08),
            1502715904: FVal(173.035),
        },
    },
    'KFEE': {
        'EUR': {
            1609950165: FVal(0.1),
        },
    },
    A_USDT.identifier: {
        'EUR': {
            1609537953: FVal(0.89),
        },
    },
    'XTZ': {
        'USD': {
            1640493376: FVal(4.63),
        },
        'EUR': {
            1640493376: FVal(6.99),
        },
    },
    A_DAI.identifier: {
        'EUR': {
            1628994441: FVal(0.9),
        },
    },
    'XYZ': {  # custom asset used in test 'test_history_export_download_csv'
        'EUR': {
            1601040360: ONE,
        },
    },
}


def mock_exchange_responses(rotki: Rotkehlchen, remote_errors: bool):
    invalid_payload = '[{'

    def mock_binance_api_queries(url, params, *args, **kwargs):  # pylint: disable=unused-argument
        if remote_errors:
            payload = invalid_payload
        elif 'myTrades' in url:
            # Can't mock unknown assets in binance trade query since
            # only all known pairs are queried
            payload = '[]'
            # Ensure that if the endpoint gets queried twice we don't return new trades.
            # Test exchanges use the legacy history boundary and first query from trade ID 0.
            if params.get('fromId') == 0:
                if params.get('symbol') == 'ETHBTC':
                    payload = """[{
                    "symbol": "ETHBTC",
                    "id": 1,
                    "orderId": 1,
                    "price": "0.0063213",
                    "qty": "5.0",
                    "commission": "0.005",
                    "commissionAsset": "ETH",
                    "time": 1512561941000,
                    "isBuyer": true,
                    "isMaker": false,
                    "isBestMatch": true
                    }]"""
                elif params.get('symbol') == 'RDNETH':
                    payload = """[{
                    "symbol": "RDNETH",
                    "id": 2,
                    "orderId": 2,
                    "price": "0.0063213",
                    "qty": "5.0",
                    "commission": "0.005",
                    "commissionAsset": "RDN",
                    "time": 1512561942000,
                    "isBuyer": false,
                    "isMaker": false,
                    "isBestMatch": true
                    }]"""
        elif (
                'capital/deposit' in url or
                'capital/withdraw' in url or
                'fiat/orders' in url or
                'fiat/payments' in url or
                'asset/get-funding-asset' in url or
                'convert/tradeFlow' in url
        ):
            payload = '[]'
        else:
            raise RuntimeError(f'Binance test mock got unexpected/unmocked url {url}')

        return MockResponse(200, payload)

    def mock_poloniex_api_queries(url, **kwargs):  # pylint: disable=unused-argument
        payload = ''
        if remote_errors:
            payload = invalid_payload
        elif '/trades?' in url:
            payload = """[{
                    "symbol": "ETH_BTC",
                    "id": 394131412,
                    "createTime": 1539713117000,
                    "price": "0.06935244",
                    "quantity": "1.40308443",
                    "feeAmount": "0.0000973073287465092",
                    "feeCurrency": "BTC",
                    "side": "SELL",
                    "type": "LIMIT",
                    "accountType": "SPOT"
                }, {
                    "symbol": "ETH_BTC",
                    "id": 394131413,
                    "createTime": 1539713237000,
                    "price": "0.06935244",
                    "quantity": "1.40308443",
                    "feeAmount": "0.00140308443",
                    "feeCurrency": "ETH",
                    "side": "BUY",
                    "type": "LIMIT",
                    "accountType": "SPOT"
                }, {
                    "symbol": "XMR_ETH",
                    "id": 394131415,
                    "createTime": 1539713238000,
                    "price": "0.06935244",
                    "quantity": "1.40308443",
                    "feeAmount": "0.00140308443",
                    "feeCurrency": "XMR",
                    "side": "BUY",
                    "type": "LIMIT",
                    "accountType": "SPOT"
                }, {
                    "symbol": "ETH_NOEXISTINGASSET",
                    "id": 394131418,
                    "createTime": 1539713237000,
                    "price": "0.06935244",
                    "quantity": "1.40308443",
                    "feeAmount": "9.730732e-5",
                    "feeCurrency": "ETH",
                    "side": "BUY",
                    "type": "LIMIT",
                    "accountType": "SPOT"
                }, {
                    "symbol": "ETH_NOTAREALASSET",
                    "id": 394131419,
                    "createTime": 1539713237000,
                    "price": "0.06935244",
                    "quantity": "1.40308443",
                    "feeAmount": "9.730732e-5",
                    "feeCurrency": "ETH",
                    "side": "BUY",
                    "type": "LIMIT",
                    "accountType": "SPOT"
                }]"""
        elif '/wallets/activity' in url:
            split1 = url.split('start=')[1]
            start_ts = int(split1.split('&')[0])
            end_ts = int(split1.split('end=')[1])
            data = json.loads(POLONIEX_MOCK_DEPOSIT_WITHDRAWALS_RESPONSE)
            new_data = {}
            for x in ('deposits', 'withdrawals'):
                new_data[x] = []
                for entry in data[x]:
                    if entry['timestamp'] < start_ts or entry['timestamp'] > end_ts:
                        continue
                    new_data[x].append(entry)

            payload = json.dumps(new_data)
        else:
            raise RuntimeError(
                f'Poloniex test mock got unexpected/unmocked url {url}',
            )
        return MockResponse(200, payload)

    # TODO: Turn this into a loop of all exchanges and return a list of patches
    poloniex_objects = rotki.exchange_manager.connected_exchanges.get(LOCATION_POLONIEX, None)
    poloniex = None if poloniex_objects is None else poloniex_objects[0]
    polo_patch = None
    if poloniex:
        polo_patch = patch.object(
            poloniex.session,
            'get',
            side_effect=mock_poloniex_api_queries,
        )

    binance_objects = rotki.exchange_manager.connected_exchanges.get(LOCATION_BINANCE, None)
    binance = None if binance_objects is None else binance_objects[0]
    binance_patch = None
    if binance:
        binance_patch = patch.object(
            target=binance.session,
            attribute='request',
            side_effect=mock_binance_api_queries,
        )

    return polo_patch, binance_patch


def maybe_mock_historical_price_queries(
        historian,
        should_mock_price_queries: bool,
        mocked_price_queries,
        default_mock_value: FVal | None = None,
        dont_mock_price_for: list[Asset] | None = None,
        force_no_price_found_for: list[tuple[Asset, Timestamp]] | None = None,
) -> None:
    """If needed will make sure the historian's price queries are mocked"""
    if not should_mock_price_queries:
        # ensure that no previous overwrite of the price historian affects the instance
        historian.__dict__.pop('query_historical_price', None)
        return

    if dont_mock_price_for is None:
        dont_mock_price_for = []

    if force_no_price_found_for is None:
        force_no_price_found_for = []

    # save the original function in this variable to be used when
    # the list of assets to not mock is non empty.
    original_function = historian.query_historical_price

    def mock_historical_price_query(from_asset, to_asset, timestamp):
        if from_asset == to_asset:
            return ONE

        if from_asset == A_ETH2:
            from_asset = A_ETH

        if from_asset in dont_mock_price_for:
            return original_function(from_asset, to_asset, timestamp)

        if (from_asset, timestamp) in force_no_price_found_for:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
            )

        try:
            price = mocked_price_queries[from_asset.identifier][to_asset.identifier][timestamp]
        except KeyError:
            if default_mock_value is None:
                raise AssertionError(
                    f'No mocked price found from {from_asset.identifier} to '
                    f'{to_asset.identifier} at {timestamp}',
                ) from None
            # else just use the default
            return default_mock_value

        return price

    historian.query_historical_price = mock_historical_price_query
