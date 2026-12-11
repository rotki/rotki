import threading
import time
from http import HTTPStatus
from unittest.mock import MagicMock, call, patch

import requests

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import spawn, wait
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.hyperliquid import EntryContext, HyperliquidAPI, ParsedFillEntry
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.hyperliquid import query_history_events
from rotkehlchen.types import AssetAmount, Timestamp, TimestampMS


def test_dex_discovery_parses_and_caches_perp_dexs() -> None:
    api = HyperliquidAPI()

    with patch.object(
        api,
        '_post_info',
        return_value=[None, {'name': 'xyz'}, {'name': 'abc'}, {'name': 'xyz'}, {}],
    ) as mock_post_info:
        assert api._discover_available_dex_names() == ['abc', 'xyz']
        assert api._discover_available_dex_names() == ['abc', 'xyz']

    mock_post_info.assert_called_once_with({'type': 'perpDexs'}, wait_for_rate_limit=False)


def test_dex_discovery_handles_malformed_response() -> None:
    api = HyperliquidAPI()

    with patch.object(api, '_post_info', return_value={'name': 'xyz'}):
        assert api._discover_available_dex_names() == []


def test_query_balances_merges_all_discovered_dexs() -> None:
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')

    def mock_query(address: str, account_type: str, dex_name: str | None = None) -> dict:
        if account_type == 'spotClearinghouseState' and dex_name is None:
            return {'balances': [{'coin': 'USDC', 'total': '10'}]}
        if account_type == 'spotClearinghouseState' and dex_name == 'xyz':
            return {'balances': [{'coin': 'USDC', 'total': '20'}]}
        if account_type == 'clearinghouseState' and dex_name is None:
            return {'crossMarginSummary': {'accountValue': '1'}}
        if account_type == 'clearinghouseState' and dex_name == 'xyz':
            return {'crossMarginSummary': {'accountValue': '2'}}

        raise AssertionError('unexpected query parameters')

    with (
        patch.object(api, '_discover_available_dex_names', return_value=['xyz']),
        patch.object(api, '_query', side_effect=mock_query) as mock_query_call,
    ):
        balances = api.query_balances(address=address, include_discovered_dexs=True)

    assert balances[
        Asset('eip155:42161/erc20:0xaf88d065e77c8cC2239327C5EDb3A432268e5831')
    ] == FVal('13')
    assert mock_query_call.call_args_list == [
        call(address=address, account_type='spotClearinghouseState', dex_name=None),
        call(address=address, account_type='clearinghouseState', dex_name=None),
        call(address=address, account_type='clearinghouseState', dex_name='xyz'),
    ]


def test_query_history_events_makes_single_call_per_endpoint() -> None:
    """History endpoints (`userFillsByTime`, `userFunding`,
    `userNonFundingLedgerUpdates`) do not take a `dex` parameter and return a
    mixed response covering the first perp dex, all HIP-3 dexs, and spot. We
    must therefore query each of them exactly once — not per discovered dex.
    """
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    start_ts = Timestamp(1)
    end_ts = Timestamp(2)

    with (
        patch.object(api, '_discover_available_dex_names') as discover,
        patch.object(api, '_populate_spot_market_cache'),
        patch.object(api, '_iter_entry_pages', return_value=iter([])) as entry_pages,
    ):
        history = query_history_events(
            api=api,
            address=address,
            start_ts=start_ts,
            end_ts=end_ts,
        )

    assert history == []
    # Dex discovery must not be invoked for the history path — this is what
    # previously caused Nx3 redundant calls.
    discover.assert_not_called()
    assert entry_pages.call_args_list == [
        call(query_type=query_type, address=address, start_ts=start_ts, end_ts=end_ts)
        for query_type in ('userNonFundingLedgerUpdates', 'userFunding', 'userFillsByTime')
    ]


def test_create_fill_events_maps_negative_perp_fee_to_cashback() -> None:
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    context = EntryContext(
        entry={},
        timestamp=TimestampMS(1700000000000),
        unique_id='u1',
        group_identifier='g1',
    )
    parsed = ParsedFillEntry(
        context=context,
        raw_coin='BTC',
        is_spot_fill=False,
        closed_pnl=ZERO,
        settlement_asset=api.arb_usdc,
        fee_amount=FVal('-0.25'),
        fee_asset=api.arb_usdc,
        direction='Open Long',
        extra_data={},
    )

    with patch.object(api, '_parse_fill_entry', return_value=parsed):
        events = api._create_fill_events(address=address, contexts=[context])

    assert len(events) == 1
    assert events[0].sequence_index == 0
    assert events[0].event_type == HistoryEventType.RECEIVE
    assert events[0].event_subtype == HistoryEventSubType.CASHBACK
    assert events[0].amount == FVal('0.25')


def test_create_fill_events_perp_open_and_close_short() -> None:
    """Perp fills emit collateral-settled MARGIN events from closedPnl/fee and never invent
    synthetic spot TRADE legs for the underlying contract asset (even for unlisted HIP-3 tickers).
    """
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    contexts = [
        EntryContext(
            entry={
                'coin': 'xyz:NVDA',
                'px': '166.16',
                'sz': '0.0920',
                'side': 'A',
                'dir': 'Open Short',
                'closedPnl': '0',
                'fee': '0.005',
                'feeToken': 'USDC',
                'time': 1700000000000,
            },
            timestamp=TimestampMS(1700000000000),
            unique_id='u-open-fee',
            group_identifier='g-open-fee',
        ),
        EntryContext(
            entry={
                'coin': 'xyz:NVDA',
                'px': '166.16',
                'sz': '0.0920',
                'side': 'A',
                'dir': 'Open Short',
                'closedPnl': '0',
                'fee': '0',
                'feeToken': 'USDC',
                'time': 1700000001000,
            },
            timestamp=TimestampMS(1700000001000),
            unique_id='u-open-zero',
            group_identifier='g-open-zero',
        ),
        EntryContext(
            entry={
                'coin': 'xyz:NVDA',
                'px': '166.27',
                'sz': '0.0920',
                'side': 'B',
                'dir': 'Close Short',
                'closedPnl': '-0.01',
                'fee': '0.005',
                'feeToken': 'USDC',
                'time': 1700000002000,
            },
            timestamp=TimestampMS(1700000002000),
            unique_id='u-close-loss',
            group_identifier='g-close-loss',
        ),
        EntryContext(
            entry={
                'coin': 'xyz:NVDA',
                'px': '160.00',
                'sz': '0.0920',
                'side': 'B',
                'dir': 'Close Short',
                'closedPnl': '2.5',
                'fee': '-0.1',
                'feeToken': 'USDC',
                'time': 1700000003000,
            },
            timestamp=TimestampMS(1700000003000),
            unique_id='u-close-profit',
            group_identifier='g-close-profit',
        ),
    ]

    with patch(
        'rotkehlchen.externalapis.hyperliquid.asset_from_hyperliquid',
        side_effect=AssertionError('perp fills must not resolve contract tickers as spot assets'),
    ):
        events = api._create_fill_events(address=address, contexts=contexts)

    assert [
        (e.group_identifier, e.sequence_index, e.event_type, e.event_subtype, e.asset, e.amount)
        for e in events
    ] == [
        (
            'g-open-fee',
            0,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.005'),
        ),
        (
            'g-close-loss',
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.LOSS,
            api.arb_usdc,
            FVal('0.01'),
        ),
        (
            'g-close-loss',
            1,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.005'),
        ),
        (
            'g-close-profit',
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.PROFIT,
            api.arb_usdc,
            FVal('2.5'),
        ),
        (
            'g-close-profit',
            1,
            HistoryEventType.RECEIVE,
            HistoryEventSubType.CASHBACK,
            api.arb_usdc,
            FVal('0.1'),
        ),
    ]


def test_query_history_events_real_perp_fills_no_remote_calls() -> None:
    """End-to-end offline regression test using real Hyperliquid perp fills (ETH Open/Close Long
    and HIP-3 xyz:NVDA Open/Close Short) through `query_history_events` without remote calls.
    """
    api = HyperliquidAPI()
    address = string_to_evm_address('0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF')
    real_perp_fills = [
        {
            'coin': 'ETH',
            'px': '2285.4',
            'sz': '0.0048',
            'side': 'B',
            'time': 1741258961046,
            'startPosition': '0.0',
            'dir': 'Open Long',
            'closedPnl': '0.0',
            'hash': '0xe4f746be228b6e4ab1fd041f03c68602018c007b21061331f5e2cf27a3dd00a8',
            'oid': 77626911659,
            'crossed': True,
            'fee': '0.003839',
            'tid': 446910572146,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'ETH',
            'px': '2182.9',
            'sz': '0.0048',
            'side': 'A',
            'time': 1741283210806,
            'startPosition': '0.0048',
            'dir': 'Close Long',
            'closedPnl': '-0.492',
            'hash': '0x959e067d1ac58cbc4d97041f0865ef019800370b0f0a6392412d7bd308ebadb6',
            'oid': 77717927503,
            'crossed': True,
            'fee': '0.003667',
            'tid': 365659553804116,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'xyz:NVDA',
            'px': '166.16',
            'sz': '0.092',
            'side': 'A',
            'time': 1795450963455,
            'startPosition': '0.0',
            'dir': 'Open Short',
            'closedPnl': '0.0',
            'hash': '0xe3ea953bf1a53b34e56404496f47560202d400218ca85a0687b3408eb0a9151f',
            'oid': 614203989402,
            'crossed': True,
            'fee': '0.001375',
            'tid': 813816139882594,
            'feeToken': 'USDC',
            'twapId': None,
        },
        {
            'coin': 'xyz:NVDA',
            'px': '166.27',
            'sz': '0.092',
            'side': 'B',
            'time': 1795450985001,
            'startPosition': '-0.092',
            'dir': 'Close Short',
            'closedPnl': '-0.01012',
            'hash': '0x995440dbd82765bc9acd04496f488a02047800c1732a848e3d1cec2e972b3fa7',
            'oid': 614204375686,
            'crossed': True,
            'fee': '0.001376',
            'tid': 616544737123083,
            'feeToken': 'USDC',
            'twapId': None,
        },
    ]

    def fake_post_info(payload: dict[str, object], wait_for_rate_limit: bool = True) -> object:
        if payload.get('type') == 'userFillsByTime':
            return real_perp_fills
        return []

    with (
        patch.object(api, '_populate_spot_market_cache'),
        patch.object(api, '_post_info', side_effect=fake_post_info),
        patch(
            'rotkehlchen.externalapis.hyperliquid.asset_from_hyperliquid',
            side_effect=AssertionError('perp fills must not resolve contract tickers as assets'),
        ),
    ):
        events = query_history_events(
            api=api,
            address=address,
            start_ts=Timestamp(1741250000),
            end_ts=Timestamp(1795460000),
        )

    assert [
        (e.timestamp, e.sequence_index, e.event_type, e.event_subtype, e.asset, e.amount, e.notes)
        for e in events
    ] == [
        (
            TimestampMS(1741258961046),
            0,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.003839'),
            'Hyperliquid perp fee for ETH (Open Long)',
        ),
        (
            TimestampMS(1741283210806),
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.LOSS,
            api.arb_usdc,
            FVal('0.492'),
            'Hyperliquid perp realized PnL for ETH (Close Long)',
        ),
        (
            TimestampMS(1741283210806),
            1,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.003667'),
            'Hyperliquid perp fee for ETH (Close Long)',
        ),
        (
            TimestampMS(1795450963455),
            0,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.001375'),
            'Hyperliquid perp fee for xyz:NVDA (Open Short)',
        ),
        (
            TimestampMS(1795450985001),
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.LOSS,
            api.arb_usdc,
            FVal('0.01012'),
            'Hyperliquid perp realized PnL for xyz:NVDA (Close Short)',
        ),
        (
            TimestampMS(1795450985001),
            1,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            api.arb_usdc,
            FVal('0.001376'),
            'Hyperliquid perp fee for xyz:NVDA (Close Short)',
        ),
    ]
    assert events[3].extra_data == {
        'market': 'xyz:NVDA',
        'side': 'A',
        'direction': 'Open Short',
        'price': '166.16',
        'size': '0.092',
        'notional': '15.28672',
        'dex': 'xyz',
        'closed_pnl': '0.0',
    }
    assert events[4].extra_data == {
        'market': 'xyz:NVDA',
        'side': 'B',
        'direction': 'Close Short',
        'price': '166.27',
        'size': '0.092',
        'notional': '15.29684',
        'dex': 'xyz',
        'closed_pnl': '-0.01012',
    }


def test_create_fill_events_maps_negative_spot_fee_to_cashback() -> None:
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    context = EntryContext(
        entry={},
        timestamp=TimestampMS(1700000000000),
        unique_id='u2',
        group_identifier='g2',
    )
    parsed = ParsedFillEntry(
        context=context,
        raw_coin='@1',
        is_spot_fill=True,
        spend=AssetAmount(api.arb_usdc, FVal('50')),
        receive=AssetAmount(api.arb_usdc, FVal('49.9')),
        fee_amount=FVal('-0.1'),
        fee_asset=api.arb_usdc,
        direction='Buy',
        extra_data={},
    )

    with patch.object(api, '_parse_fill_entry', return_value=parsed):
        events = api._create_fill_events(address=address, contexts=[context])

    assert len(events) == 3
    assert events[2].event_type == HistoryEventType.RECEIVE
    assert events[2].event_subtype == HistoryEventSubType.CASHBACK
    assert events[2].amount == FVal('0.1')


def test_parse_fill_entry_extracts_hip3_dex_prefix() -> None:
    """HIP-3 fills use `{dex}:{coin}` in the `coin` field. The parser must
    strip the prefix to resolve the asset and surface the dex in extra_data.
    """
    api = HyperliquidAPI()
    context = EntryContext(
        entry={
            'coin': 'xyz:BTC',
            'px': '25000',
            'sz': '0.01',
            'side': 'B',
            'time': 1700000000000,
            'tid': 42,
            'hash': '0xtx',
            'fee': '0.01',
            'feeToken': 'USDC',
        },
        timestamp=TimestampMS(1700000000000),
        unique_id='42',
        group_identifier='g1',
    )

    parsed = api._parse_fill_entry(context)

    assert parsed is not None
    assert parsed.raw_coin == 'xyz:BTC'
    assert parsed.is_spot_fill is False
    assert parsed.spend is None
    assert parsed.receive is None
    assert parsed.settlement_asset == api.arb_usdc
    assert parsed.extra_data['dex'] == 'xyz'
    assert parsed.extra_data['market'] == 'xyz:BTC'
    assert parsed.extra_data['price'] == '25000'
    assert parsed.extra_data['size'] == '0.01'
    assert parsed.extra_data['notional'] == '250'


def test_parse_fill_entry_omits_dex_for_non_hip3_fills() -> None:
    """Non-HIP-3 fills (main perp dex or spot) must not have a `dex` key in
    extra_data, otherwise downstream consumers can't distinguish them from
    HIP-3 fills.
    """
    api = HyperliquidAPI()
    context = EntryContext(
        entry={
            'coin': 'BTC',
            'px': '25000',
            'sz': '0.01',
            'side': 'B',
            'time': 1700000000000,
            'tid': 43,
            'hash': '0xtx',
            'fee': '0.01',
            'feeToken': 'USDC',
        },
        timestamp=TimestampMS(1700000000000),
        unique_id='43',
        group_identifier='g2',
    )

    parsed = api._parse_fill_entry(context)

    assert parsed is not None
    assert 'dex' not in parsed.extra_data


def test_create_fill_events_parses_slash_spot_pair_as_swap() -> None:
    """Spot fills using `{base}/{quote}` notation (such as `PURR/USDC`, spot market 0) must be
    parsed as spot swaps rather than misclassified as perpetual margin events.
    """
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    purr_asset = Asset('ETH')
    context = EntryContext(
        entry={
            'coin': 'PURR/USDC',
            'px': '0.15',
            'sz': '100',
            'side': 'B',
            'dir': 'Buy',
            'closedPnl': '0.0',
            'fee': '0.05',
            'feeToken': 'USDC',
            'time': 1700000000000,
        },
        timestamp=TimestampMS(1700000000000),
        unique_id='u-purr-buy',
        group_identifier='g-purr-buy',
    )

    with patch(
        'rotkehlchen.externalapis.hyperliquid.asset_from_hyperliquid',
        return_value=purr_asset,
    ) as mock_resolve:
        events = api._create_fill_events(address=address, contexts=[context])

    mock_resolve.assert_called_once_with('PURR')
    assert [
        (e.sequence_index, e.event_type, e.event_subtype, e.asset, e.amount)
        for e in events
    ] == [
        (0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, api.arb_usdc, FVal('15')),
        (1, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, purr_asset, FVal('100')),
        (2, HistoryEventType.TRADE, HistoryEventSubType.FEE, api.arb_usdc, FVal('0.05')),
    ]


def test_create_fill_events_hip3_perp_uses_non_usdc_collateral_for_pnl_and_fee() -> None:
    """HIP-3 perp DEX fills settled in a non-USDC collateral token (`feeToken`) must book both
    realized PnL (`MARGIN`) and fees (`SPEND / FEE`) in that collateral asset, including when
    the fee is zero.
    """
    api = HyperliquidAPI()
    address = string_to_evm_address('0x7fC1b7863251Ac7F83c7a4E83ccd00d129Ee844c')
    usdh_asset = Asset('USD')
    contexts = [
        EntryContext(
            entry={
                'coin': 'flx:BTC',
                'px': '90000',
                'sz': '0.1',
                'side': 'A',
                'dir': 'Close Long',
                'closedPnl': '12.5',
                'fee': '0.45',
                'feeToken': 'USDH',
                'time': 1700000000000,
            },
            timestamp=TimestampMS(1700000000000),
            unique_id='u-hip3-fee',
            group_identifier='g-hip3-fee',
        ),
        EntryContext(
            entry={
                'coin': 'flx:BTC',
                'px': '89000',
                'sz': '0.1',
                'side': 'A',
                'dir': 'Close Long',
                'closedPnl': '-3.25',
                'fee': '0',
                'feeToken': 'USDH',
                'time': 1700000001000,
            },
            timestamp=TimestampMS(1700000001000),
            unique_id='u-hip3-zero-fee',
            group_identifier='g-hip3-zero-fee',
        ),
    ]

    with patch(
        'rotkehlchen.externalapis.hyperliquid.asset_from_hyperliquid',
        return_value=usdh_asset,
    ) as mock_resolve:
        events = api._create_fill_events(address=address, contexts=contexts)

    assert mock_resolve.call_args_list == [call('USDH'), call('USDH')]
    assert [
        (e.group_identifier, e.sequence_index, e.event_type, e.event_subtype, e.asset, e.amount)
        for e in events
    ] == [
        (
            'g-hip3-fee',
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.PROFIT,
            usdh_asset,
            FVal('12.5'),
        ),
        (
            'g-hip3-fee',
            1,
            HistoryEventType.SPEND,
            HistoryEventSubType.FEE,
            usdh_asset,
            FVal('0.45'),
        ),
        (
            'g-hip3-zero-fee',
            0,
            HistoryEventType.MARGIN,
            HistoryEventSubType.LOSS,
            usdh_asset,
            FVal('3.25'),
        ),
    ]


def test_dex_discovery_failure_is_not_cached() -> None:
    """A temporary failure must not disable HIP-3 discovery for the lifetime of the client"""
    api = HyperliquidAPI()
    with patch.object(api, '_post_info', side_effect=[RemoteError(
        'timeout',
        cause=FailureCause.NETWORK,
    ), [{'name': 'xyz'}]]):
        assert api._discover_available_dex_names() == []
        assert api._discover_available_dex_names() == ['xyz']


def test_requests_are_charged_their_weight() -> None:
    """All `/info` requests go through the shared weight limiter, with extra weight for each
    20 items returned by list queries"""
    limiter = MagicMock()
    api = HyperliquidAPI(rate_limiter=limiter)
    response = MagicMock(status_code=HTTPStatus.OK)
    with patch.object(api.session, 'post', return_value=response):
        response.json.return_value = {}
        api._post_info({'type': 'userRole'})
        api._post_info({'type': 'clearinghouseState'})
        api._post_info({'type': 'perpDexs'})
        response.json.return_value = [{}] * 45
        api._post_info({'type': 'userFills'})

    assert [c.args[0] for c in limiter.acquire.call_args_list] == [60, 2, 20, 20]
    assert [c.args[0] for c in limiter.charge.call_args_list] == [2]  # per 20 items returned


def test_shared_session_and_limiter_but_separate_metadata() -> None:
    session, limiter = requests.Session(), MagicMock()
    first = HyperliquidAPI(session=session, rate_limiter=limiter)
    second = HyperliquidAPI(session=session, rate_limiter=limiter)
    assert first.session is second.session is session
    assert first.rate_limiter is second.rate_limiter is limiter
    first._discovered_dex_names = ['xyz']
    assert second._discovered_dex_names is None


def test_rate_limited_retries_are_charged_again() -> None:
    limiter = MagicMock()
    api = HyperliquidAPI(rate_limiter=limiter)
    limited = MagicMock(status_code=HTTPStatus.TOO_MANY_REQUESTS, headers={'retry-after': '1'})
    ok = MagicMock(status_code=HTTPStatus.OK, json=MagicMock(return_value={}))
    with (
        patch.object(api.session, 'post', side_effect=[limited, limited, ok]),
        patch('rotkehlchen.externalapis.hyperliquid.cancellable_sleep'),
    ):
        api._post_info({'type': 'userRole'})

    assert [c.args[0] for c in limiter.acquire.call_args_list] == [60, 60, 60]


def test_list_queries_are_charged_for_their_actual_size() -> None:
    """A list query only acquires its base weight, and the extra for the items it returned
    is charged afterwards, so an empty page costs 20 and not the worst case page weight"""
    limiter = MagicMock()
    api = HyperliquidAPI(rate_limiter=limiter)
    response = MagicMock(status_code=HTTPStatus.OK)
    with patch.object(api.session, 'post', return_value=response):
        response.json.return_value = []
        api._post_info({'type': 'userFillsByTime'})
        response.json.return_value = [{}] * 45
        api._post_info({'type': 'userFillsByTime'})

    assert [c.args[0] for c in limiter.acquire.call_args_list] == [20, 20]
    assert [c.args[0] for c in limiter.charge.call_args_list] == [0, 2]


def test_empty_paged_queries_do_not_wait_on_a_fresh_limiter() -> None:
    """The three requests of a history sync of an address without history don't wait"""
    api = HyperliquidAPI()
    response = MagicMock(status_code=HTTPStatus.OK, json=MagicMock(return_value=[]))
    with patch.object(api.session, 'post', return_value=response), patch(
        'rotkehlchen.utils.rate_limiter.cancellable_sleep',
    ) as sleep_mock:
        for query in ('userFunding', 'userNonFundingLedgerUpdates', 'userFillsByTime'):
            api._post_info({'type': query})

    sleep_mock.assert_not_called()


def test_list_queries_do_not_overlap() -> None:
    """Their weight is charged after the response, so only one may be in flight at a time, while
    other queries are not held up by it"""
    api = HyperliquidAPI()
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    barrier: threading.Barrier | None = None

    def post(**kwargs: object) -> MagicMock:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if barrier is not None:
                barrier.wait()
            else:
                time.sleep(0.05)
        finally:
            with lock:
                in_flight -= 1
        return MagicMock(status_code=HTTPStatus.OK, json=MagicMock(return_value=[]))

    with patch.object(api.session, 'post', side_effect=post):
        wait([spawn(api._post_info, {'type': 'userFillsByTime'}) for _ in range(3)])
        assert max_in_flight == 1
        max_in_flight = 0
        barrier = threading.Barrier(3, timeout=5)
        wait([spawn(api._post_info, {'type': 'spotMeta'}) for _ in range(3)])
        assert max_in_flight == 3
