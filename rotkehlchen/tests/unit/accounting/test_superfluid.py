"""Production wallet and lot replay against independent Arbitrum contract observations."""
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import Mock, patch

import pytest
from eth_abi import encode

from rotkehlchen.accounting.cost_basis.lots import BucketLots
from rotkehlchen.accounting.cost_basis.pnl import query_realized_pnl
from rotkehlchen.assets.asset import Asset, UnderlyingToken
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.accounts import BlockchainAccountData
from rotkehlchen.chain.arbitrum_one.modules.cctp.constants import USDC_IDENTIFIER_ARB
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.decoding.superfluid.constants import (
    CFA_V1_ADDRESSES,
    CPT_SUPERFLUID,
    FLOW_UPDATED_TOPIC,
)
from rotkehlchen.chain.evm.decoding.superfluid.discovery import discover_flows
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_USD
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import DataIssueFilters
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.streams import STREAM_PREFIX
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import LOCATION_ARBITRUM_ONE
from rotkehlchen.tasks.cost_basis import process_cost_basis
from rotkehlchen.tasks.historical_balances import Bucket, process_historical_balances
from rotkehlchen.tests.unit.accounting.parity.harness import _pnl_filter
from rotkehlchen.tests.unit.decoders.test_superfluid_archive import (
    CASES,
    UNWRAPS,
    USDC,
    USDCX,
    _check_unwrap,
    _inventory,
    _receipt_log,
)
from rotkehlchen.tests.unit.test_cost_basis_materialization import _rows
from rotkehlchen.tests.unit.test_wrapped_redemptions import _default_rules
from rotkehlchen.tests.utils.cost_basis_report import add_accounting_rule, make_evm_event
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_ethereum_transaction, make_evm_tx_hash
from rotkehlchen.types import (
    ChainID,
    CostBasisMethod,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import address_to_bytes32, bytes_to_address

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.decoding.decoder import ArbitrumOneTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress


def _setup(
        database: DBHandler,
        synthetic: bool = False,
        underlying: bool = False,
        taxable: bool = True,
) -> Asset:
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            wallet_based_cost_tracking=True, taxfree_after_period=-1,
        ))
    _default_rules(database, CPT_SUPERFLUID)
    add_accounting_rule(
        database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, taxable=taxable,
    )
    return get_or_create_evm_token(
        userdb=database, evm_address=TEST_ADDR1 if synthetic else USDCX,
        chain_id=ChainID.ARBITRUM_ONE,
        name='Super USD Coin', symbol='TESTx' if synthetic else 'USDCx', decimals=18,
        protocol=CPT_SUPERFLUID,
        underlying_tokens=[
            UnderlyingToken(address=USDC, token_kind=TokenKind.ERC20, weight=ONE),
        ] if underlying else None,
    )


def _index(
        database: DBHandler,
        account: ChecksumEvmAddress,
        points: list[dict[str, Any]],
) -> Mock:
    """Supply raw indexed logs, never simulated accounting output, to production discovery."""
    transactions = Mock(database=database)
    inquirer = transactions.evm_inquirer
    inquirer.chain_id = ChainID.ARBITRUM_ONE
    block_times = {point['block']: point['timestamp'] for point in points}
    inquirer.get_block_timestamp.side_effect = lambda block, **kwargs: block_times[block]
    logs = [
        dict(raw, blockNumber=p['block'], logIndex=raw['index'], transactionHash=raw['tx'])
        for p in points for raw in p['logs'] if raw['topics'][0] == '0x' + FLOW_UPDATED_TOPIC.hex()
    ]
    inquirer.get_logs.side_effect = [
        [raw for raw in logs if bytes_to_address(_receipt_log(raw).topics[i]) == account]
        for i in (2, 3)
    ]
    transactions._batch_ensure_evm_txns_in_db.return_value = ({
        deserialize_evm_tx_hash(raw['tx']): p['timestamp'] for p in points for raw in p['logs']
    }, [])
    assert discover_flows(transactions, account, points[-1]['block'])
    assert [call.kwargs['argument_filters'] for call in inquirer.get_logs.call_args_list] == [
        {'sender': account}, {'receiver': account},
    ]
    return transactions


def _balance(database: DBHandler, token: Asset, account: str, at: Timestamp) -> FVal:
    stale, balances = HistoricalBalancesManager(database).get_balances(
        HistoricalBalancesFilterQuery.make(timestamp=at, asset=token, location_label=account),
    )
    assert not stale
    assert balances is None or isinstance(balances, dict)
    return (balances or {}).get(token, ZERO)


def _lots(database: DBHandler) -> dict[tuple[str | None, str], tuple[FVal, FVal]]:
    with database.conn.read_ctx() as cursor:
        state = json.loads(cursor.execute(
            'SELECT state FROM cost_basis_checkpoints ORDER BY timestamp DESC LIMIT 1',
        ).fetchone()[0])
        lots: BucketLots[Bucket] = BucketLots(database.get_settings(cursor))
    lots.restore_state(state['next_order'], [(Bucket(*b), s) for b, s in state['buckets']])
    return {(b.location_label, b.asset): (lots.amount_remaining(b), lots.basis_remaining(b))
            for b in lots.buckets() if lots.amount_remaining(b) != ZERO}


def _replay(
        database: DBHandler,
        start: TimestampMS | None = None,
        prices: dict[int, int] | None = None,
) -> list[TimestampMS]:
    restored: list[TimestampMS] = []
    with (
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
        patch.object(PriceHistorian, '__new__') as historian,
    ):
        def price(from_asset: Asset, to_asset: Asset, timestamp: Timestamp) -> Price:
            assert to_asset == A_USD
            if prices is not None:
                return Price(FVal(prices[timestamp]))
            return Price(ONE)

        historian.return_value.query_historical_price.side_effect = price
        assert process_historical_balances(database, database.msg_aggregator, from_ts=start)
        assert process_cost_basis(
            database, database.msg_aggregator, on_checkpoint_restored=restored.append,
        )
    return restored


@pytest.mark.parametrize(('case', 'arbitrum_one_accounts'), [
    (name, list(data['points'][0]['balances'])) for name, data in CASES.items()
])
def test_stream_accounting_archive(
        database: DBHandler,
        arbitrum_one_transaction_decoder: ArbitrumOneTransactionDecoder,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        case: str,
) -> None:
    token = _setup(database)
    decoder = arbitrum_one_transaction_decoder
    with database.conn.read_ctx() as cursor, patch(
        'rotkehlchen.chain.evm.decoding.superfluid.decoder.globaldb_get_general_cache_values',
        return_value=[f'{USDCX},{USDC}'],
    ):
        decoder.reload_specific_decoders(cursor, {'Superfluid'})

    opening, *points = CASES[case]['points']
    events: list[EvmEvent] = [
        make_evm_event(
            timestamp=Timestamp(opening['timestamp'] - 1), event_type=HistoryEventType.RECEIVE,
            location=LOCATION_ARBITRUM_ONE, location_label=account, asset=token,
            amount=str(FVal(_inventory(opening['balances'][account])) / 10**18),
        ) for account in arbitrum_one_accounts if _inventory(opening['balances'][account]) > 0
    ]
    unwraps = []
    for point in points:
        if (amount := UNWRAPS.get(point['block'])) is not None:
            pair = _check_unwrap(decoder, point, arbitrum_one_accounts[0], amount)
            events.extend(pair)
            unwraps.append(pair)
            continue

        for raw in point['logs']:
            log = _receipt_log(raw)
            tx = deserialize_evm_tx_hash(raw['tx'])
            if log.topics[0] == ERC20_OR_ERC721_TRANSFER:
                sender, receiver = map(bytes_to_address, log.topics[1:])
                if sender not in arbitrum_one_accounts:
                    kind = HistoryEventType.RECEIVE
                elif receiver in arbitrum_one_accounts:
                    kind = HistoryEventType.TRANSFER
                else:
                    kind = HistoryEventType.SPEND
                events.append(make_evm_event(
                    timestamp=point['timestamp'], event_type=kind, tx_ref=tx,
                    asset=token, location=LOCATION_ARBITRUM_ONE,
                    sequence_index=raw['index'] + 1000,
                    location_label=receiver if kind == HistoryEventType.RECEIVE else sender,
                    address=sender if kind == HistoryEventType.RECEIVE else receiver,
                    amount=str(FVal(int.from_bytes(log.data)) / 10**18),
                ))
            else:
                result = decoder.decode_by_address_rules(DecoderContext(
                    tx_log=log, transaction=replace(
                        make_ethereum_transaction(tx_hash=tx, timestamp=point['timestamp']),
                        chain_id=ChainID.ARBITRUM_ONE, block_number=point['block'],
                    ), action_items=[], all_logs=[log], decoded_events=[],
                ), strict=True)
                assert result.events
                events.extend(result.events)

    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(token, A_USD, HistoricalPriceOracle.DEFILLAMA, p['timestamp'], Price(ONE))
        for p in points
    ])
    history = DBHistoryEvents(database)
    resumed = []
    for point in points:
        with database.user_write() as cursor:
            while events and events[0].timestamp <= point['timestamp'] * 1000:
                event = events.pop(0)
                event.identifier = history.add_history_event(cursor, event)
                assert event.identifier is not None
        _index(database, arbitrum_one_accounts[0], [point])
        resumed.extend(_replay(database, TimestampMS(point['timestamp'] * 1000)))
        live_lots = _lots(database)
        for account, state in point['balances'].items():
            expected = FVal(_inventory(state)) / 10**18
            assert live_lots.get((account, token.identifier), (ZERO, ZERO)) == (
                expected, expected,
            ), point['block']

    assert not events and resumed
    incremental = _rows(database)
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
    assert not _replay(database)
    assert _rows(database) == incremental
    for point in points:
        for account, state in point['balances'].items():
            assert _balance(database, token, account, point['timestamp']) * 10**18 == (
                _inventory(state)
            ), point['block']

    lots = _lots(database)
    for account, state in points[-1]['balances'].items():
        expected = FVal(_inventory(state)) / 10**18
        assert lots[account, token.identifier] == (expected, expected)

    rows = _rows(database)
    for burn, receipt in unwraps:
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT basis_removed,realized_pnl FROM event_cost_basis WHERE event_identifier=?',
                (burn.identifier,),
            ).fetchone() == (str(burn.amount), '0')
            assert cursor.execute(
                'SELECT basis_per_unit,basis_source,is_taxable FROM event_cost_basis '
                'WHERE event_identifier=?', (receipt.identifier,),
            ).fetchone() == ('1', 'transfer_in', 0)
    if unwraps:
        total = sum((burn.amount for burn, _ in unwraps), ZERO)
        assert lots[arbitrum_one_accounts[0], USDC_IDENTIFIER_ARB] == (total, total)

    pnl = _pnl(database, opening['timestamp'], points[-1]['timestamp'])
    if case == 'stream_to_unwrap':
        assert 1755590377000 in resumed  # Block 370000000, before the final unwrap.
        assert pnl['total_realized_pnl'] == '65355.783557363000823807'
    elif len(arbitrum_one_accounts) == 2:
        assert pnl['total_realized_pnl'] == '0'

    mid = next((p for p in points if not p['logs']), points[0])
    cutoff = TimestampMS(mid['timestamp'] * 1000)
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM cost_basis_checkpoints WHERE timestamp>?', (cutoff,))
        mark_stale_from_ts(cursor, cutoff)
    assert _replay(database, cutoff)
    assert _rows(database) == rows
    assert _lots(database) == lots


def _flow(
        token: Asset,
        timestamp: int,
        rate: str,
        sender: ChecksumEvmAddress = USDC,
        receiver: ChecksumEvmAddress = TEST_ADDR2,
) -> tuple[EvmEvent, dict[str, Any]]:
    """Construct the decoded input and independent log evidence before editing history."""
    event = make_evm_event(
        timestamp=Timestamp(timestamp), event_type=HistoryEventType.INFORMATIONAL, amount='0',
        location=LOCATION_ARBITRUM_ONE, location_label=receiver, asset=token,
        counterparty=CPT_SUPERFLUID,
    )
    event.extra_data = {'sender': sender, 'receiver': receiver, 'flow_rate_per_second': rate}
    raw_rate = (FVal(rate) * 10**18).to_int(exact=True)
    return event, {
        'timestamp': timestamp, 'block': timestamp, 'logs': [{
            'index': 0, 'address': CFA_V1_ADDRESSES[ChainID.ARBITRUM_ONE],
            'tx': '0x' + bytes(event.tx_ref).hex(),
            'topics': ['0x' + FLOW_UPDATED_TOPIC.hex(), *[
                '0x' + address_to_bytes32(a).hex() for a in (TEST_ADDR1, sender, receiver)
            ]],
            'data': '0x' + encode(
                ['int96', 'int256', 'int256', 'bytes'], [raw_rate, -raw_rate, raw_rate, b''],
            ).hex(),
        }],
    }


def _pnl(database: DBHandler, start: int, end: int) -> dict[str, Any]:
    result = query_realized_pnl(database, _pnl_filter(Timestamp(start), Timestamp(end)), None)
    assert not result['stale']
    return result


def _sale_events(token: Asset, initial_units: str = '2') -> list[EvmEvent]:
    underlying = Asset(USDC_IDENTIFIER_ARB)
    unwrap = make_evm_tx_hash()
    return [
        make_evm_event(
            timestamp=Timestamp(at), event_type=kind, event_subtype=subtype,
            amount=amount, asset=asset, location=LOCATION_ARBITRUM_ONE,
            location_label=TEST_ADDR2, tx_ref=unwrap if at == 1700000501 else None,
            sequence_index=int(kind == HistoryEventType.WITHDRAWAL),
            counterparty=CPT_SUPERFLUID if at == 1700000501 else None,
        ) for at, kind, subtype, amount, asset in (
            (1700000000, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, initial_units, token),
            (1700000501, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, '10', token),
            (1700000501, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
             '10', underlying),
            (1700000502, HistoryEventType.SPEND, HistoryEventSubType.NONE, '10', underlying),
        )
    ]


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('quote', [3, 0, None])
def test_stream_to_sale(database: DBHandler, quote: int | None) -> None:
    """#14034: two ordinary units and eight streamed units pass through a ten-unit unwrap."""
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000100, '0.02')
    stop, closing = _flow(token, 1700000500, '0')
    underlying = Asset(USDC_IDENTIFIER_ARB)
    ordinary, burn, redeem, sale = _sale_events(token)
    with database.user_write() as cursor:
        for event in (ordinary, start, stop, burn, redeem, sale):
            event.identifier = DBHistoryEvents(database).add_history_event(cursor, event)
            assert event.identifier is not None

    missing = DataIssueFilters(kind=IssueKind.MISSING_COST_BASIS, state=IssueState.OPEN)
    if quote == 3:
        # Without independent coverage the two informational events alone are insufficient.
        _replay(database, prices={1700000000: 1, 1700000502: 5})
        issue, = DataIssuesManager(database).list_issues(missing)
        assert issue.event_identifier == burn.identifier
        assert issue.payload['uncovered_amount'] == '8'

    _index(database, TEST_ADDR2, [opening, closing])
    if quote is not None:
        GlobalDBHandler.add_historical_prices([HistoricalPrice(
            token, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(1700000500),
            Price(FVal(quote)),
        )])
    _replay(database, prices={1700000000: 1, 1700000502: 5})
    assert DataIssuesManager(database).list_issues(missing) == []
    for at, expected in ((1700000100, 2), (1700000300, 6), (1700000500, 10), (1700000501, 0)):
        assert _balance(database, token, TEST_ADDR2, Timestamp(at)) == expected
    assert _balance(database, underlying, TEST_ADDR2, Timestamp(1700000501)) == 10
    assert _lots(database) == {}
    assert _pnl(database, 1700000100, 1700000300)['total_realized_pnl'] == '0'
    assert _pnl(database, 1700000501, 1700000501)['total_realized_pnl'] == '0'
    settlement = _pnl(database, 1700000301, 1700000500)
    disposal = _pnl(database, 1700000502, 1700000502)
    assert settlement['num_unpriced_events'] == int(quote is None)
    if quote is None:
        assert disposal['report_readiness']['open_issues_by_kind'] == {'missing_price': 1}
        filtered = query_realized_pnl(database, HistoryEventFilterQuery.make(
            from_ts=Timestamp(1700000502), assets=(underlying,),
        ), None)
        assert not filtered['report_readiness']['ready']
        assert filtered['total_realized_pnl'] == '0'
        assert filtered['num_unpriced_events'] == 1
    else:
        assert settlement['total_realized_pnl'] == str(8 * quote)
        assert disposal['total_realized_pnl'] == str(50 - 2 - 8 * quote)
        assert disposal['report_readiness']['ready']
        assert _pnl(database, 1700000000, 1700000502)['total_realized_pnl'] == '48'
    with database.conn.read_ctx() as cursor:
        consumed, = cursor.execute(
            'SELECT lots_consumed_json FROM event_cost_basis WHERE event_identifier=?',
            (sale.identifier,),
        ).fetchone()
        assert [(lot['acquired_at'], lot['amount_consumed']) for lot in json.loads(consumed)] == [
            (1700000000, '2'), (1700000500, '8'),
        ]


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('gap', ['deleted', 'ignored', 'customized', 'malformed'])
def test_stream_gap(database: DBHandler, gap: str) -> None:
    """No carry across an unverified interval. A later restart has independent evidence."""
    token = _setup(database, synthetic=True)
    events, points = zip(*[
        _flow(token, 1700000000 + offset, rate)
        for offset, rate in ((0, '1'), (10, '2'), (20, '0'), (30, '3'), (40, '0'))
    ], strict=True)
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for event in events:
            event.identifier = db.add_history_event(cursor, event)
    _index(database, TEST_ADDR2, list(points))
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000040)) == 60
    change = events[1]
    with database.user_write() as cursor:
        if gap == 'ignored':
            database.add_to_ignored_action_ids(cursor, [change.group_identifier])
        elif gap == 'customized':
            change.notes = 'My edited stream'
            db.edit_history_event(cursor, change, HistoryMappingState.CUSTOMIZED)
        elif gap == 'malformed':
            db.edit_event_extra_data(cursor, change, {})
        else:
            db.delete_events_and_track(cursor, 'WHERE identifier=?', (change.identifier,))
        for name in (DBCacheStatic.STALE_BALANCES_FROM_TS, DBCacheStatic.STALE_COST_BASIS_FROM_TS):
            assert database.get_static_cache(cursor, name) == str(change.timestamp)
    _replay(database, change.timestamp)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000015)) == 10
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000040)) == 40
    assert _lots(database)[TEST_ADDR2, token.identifier][0] == 40
    if gap in ('ignored', 'deleted'):
        with database.user_write() as cursor:
            if gap == 'ignored':
                database.remove_from_ignored_action_ids(cursor, [change.group_identifier])
            else:
                assert db.add_history_event(cursor, change) is not None
        _replay(database, change.timestamp)
        assert _balance(database, token, TEST_ADDR2, Timestamp(1700000040)) == 60


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('taxable', [True, False])
def test_stream_sync_boundaries(database: DBHandler, taxable: bool) -> None:
    """A moving verification limit updates inventory without crystallizing income."""
    token = _setup(database, synthetic=True, taxable=taxable)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000400, '0')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, start)

    GlobalDBHandler.add_historical_prices([HistoricalPrice(
        token, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(1700000100), Price(ONE),
    )])
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000050)) == 0
    for offset in (100, 200):
        limit = 1700000000 + offset
        boundary = {'block': limit, 'timestamp': limit, 'logs': []}
        transactions = _index(database, TEST_ADDR2, (
            [opening, boundary] if offset == 100 else [boundary]
        ))
        if offset == 100:
            transactions._batch_ensure_evm_txns_in_db.assert_called_once_with(
                tx_hashes=[start.tx_ref], relevant_address=TEST_ADDR2,
            )
        _replay(database, TimestampMS(limit * 1000))
        assert _balance(database, token, TEST_ADDR2, Timestamp(1700000300)) == offset
        assert _lots(database)[TEST_ADDR2, token.identifier] == (offset, offset)
        assert _pnl(database, 1700000000, limit)['total_realized_pnl'] == '0'

    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, stop)
    _index(database, TEST_ADDR2, [closing])
    _replay(database, stop.timestamp)
    assert _pnl(database, 1700000000, 1700000399)['total_realized_pnl'] == '0'
    assert _lots(database)[TEST_ADDR2, token.identifier] == (400, 400)
    assert _pnl(database, 1700000400, 1700000400)['total_realized_pnl'] == (
        '400' if taxable else '0'
    )
    manager = HistoricalBalancesManager(database)
    lower, upper = Timestamp(1700000100), Timestamp(1700000300)
    query = HistoricalBalancesFilterQuery.make(
        from_timestamp=lower, timestamp=upper, asset=token, location_label=TEST_ADDR2,
    )
    stale, series = manager.get_balance_series(query)
    assert not stale and series is not None
    line, = series
    assert line.times == [lower, upper]
    assert line.values == [100, 300]
    assert manager.get_held_assets(query) == (False, [token.identifier])
    daily = manager.get_historical_netvalue(lower, upper)
    assert not daily.processing_required and not daily.stale
    assert list(daily.balances.values()) == [{token.identifier: 300}]
    assert manager.get_assets_amounts((token,), lower, upper) == ({upper: 200}, None)
    assert manager.get_assets_amounts_event_metrics((token,), lower, upper) == (
        False, {upper: 200},
    )


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_unindexed_rate_change(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    change, _ = _flow(token, 1700000010, '2')
    stop, closing = _flow(token, 1700000020, '0')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, [start, change, stop])
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000020)) == 10
    assert _pnl(database, 1700000000, 1700000020)['total_realized_pnl'] == '0'


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_stream_ownership_and_purge(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000010, '0')
    source = make_evm_event(
        timestamp=Timestamp(1699999999), event_type=HistoryEventType.RECEIVE, amount='10',
        asset=token, location_label=USDC, location=LOCATION_ARBITRUM_ONE,
    )
    db = DBHistoryEvents(database)
    with database.user_write() as cursor:
        db.add_history_events(cursor, [source, start, stop])
    _index(database, TEST_ADDR2, [opening, closing])
    GlobalDBHandler.add_historical_prices([HistoricalPrice(
        token, A_USD, HistoricalPriceOracle.DEFILLAMA, Timestamp(1700000010), Price(FVal(3)),
    )])
    _replay(database)
    assert _pnl(database, 1700000000, 1700000010)['total_realized_pnl'] == '30'

    chain: Final = SupportedBlockchain.ARBITRUM_ONE
    with database.user_write() as cursor:
        database.add_blockchain_accounts(cursor, [BlockchainAccountData(chain, USDC)])
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS)
    _replay(database, stop.timestamp)
    assert _lots(database) == {(TEST_ADDR2, token.identifier): (10, 10)}
    assert _pnl(database, 1700000000, 1700000010)['total_realized_pnl'] == '0'

    with database.user_write() as cursor:
        database.remove_single_blockchain_accounts(cursor, chain, [USDC])
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS)
    _replay(database, stop.timestamp)
    assert _lots(database)[TEST_ADDR2, token.identifier] == (10, 30)
    for scope in ('account', 'chain', 'all'):
        with database.user_write() as cursor:
            if scope == 'account':
                database.delete_data_for_evm_address(cursor, TEST_ADDR2, chain)
            else:
                DBEvmTx(database).delete_evm_transaction_data(
                    cursor, chain if scope == 'chain' else None,
                )
        transactions = _index(database, TEST_ADDR2, [opening, closing])
        assert transactions.evm_inquirer.get_logs.call_args.kwargs['from_block'] == 0


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2, USDCX]])
def test_pooled_stream_lots(database: DBHandler) -> None:
    """LIFO in another wallet uses the accrued units first, even before closure."""
    token = _setup(database, synthetic=True, underlying=True)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000010, '0')
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            wallet_based_cost_tracking=False, cost_basis_method=CostBasisMethod.LIFO,
        ))
        for at, kind in (
            (1699999999, HistoryEventType.RECEIVE), (1700000005, HistoryEventType.SPEND),
        ):
            movement = make_evm_event(
                timestamp=Timestamp(at), event_type=kind, amount='5',
                location=LOCATION_ARBITRUM_ONE, location_label=USDCX, asset=token,
            )
            movement.identifier = DBHistoryEvents(database).add_history_event(cursor, movement)
        DBHistoryEvents(database).add_history_events(cursor, [start, stop])
    _index(database, TEST_ADDR2, [opening, closing])
    _replay(database)
    assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        Asset(USDC_IDENTIFIER_ARB), A_USD, HistoricalPriceOracle.MANUAL, Timestamp(1700000005),
        Price(FVal(3)),
    ))
    DBHistoryEvents(database).apply_manual_price_changes()
    with database.conn.read_ctx() as cursor:
        assert database.get_static_cache(cursor, DBCacheStatic.STALE_COST_BASIS_FROM_TS)
    _replay(database)
    with database.conn.read_ctx() as cursor:
        assert cursor.execute(
            'SELECT basis_removed FROM event_cost_basis WHERE event_identifier=?',
            (movement.identifier,),
        ).fetchone() == ('15',)
    assert _lots(database) == {(None, token.identifier): (10, 20)}


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
def test_stream_discovery_failure(database: DBHandler) -> None:
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, start)
    boundary = {'block': 1700000010, 'timestamp': 1700000010, 'logs': []}
    transactions = _index(database, TEST_ADDR2, [opening, boundary])
    _replay(database)
    inquirer = transactions.evm_inquirer
    inquirer.get_block_timestamp.side_effect = [1700000020]
    inquirer.get_logs.side_effect = [[], RemoteError('scan failed', cause=FailureCause.NETWORK)]
    assert not discover_flows(transactions, TEST_ADDR2, 1700000020)
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000020)) == 10
    with database.user_write() as cursor:
        row = cursor.execute(
            'SELECT identifier,group_identifier,sequence_index,timestamp,location,'
            'location_label,asset,amount,notes,type,subtype,extra_data FROM history_events '
            'WHERE group_identifier GLOB ?', (STREAM_PREFIX + '*',),
        ).fetchone()
        accrual = HistoryEvent.deserialize_from_db(row)
        with pytest.raises(InputError, match='source flow'):
            DBHistoryEvents(database).edit_history_event(
                cursor, accrual, HistoryMappingState.CUSTOMIZED,
            )
    transactions = _index(database, TEST_ADDR2, [
        {'block': 1700000020, 'timestamp': 1700000020, 'logs': []},
    ])
    assert transactions.evm_inquirer.get_logs.call_args.kwargs['from_block'] == 1700000011
    _replay(database)
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700000020)) == 20


@pytest.mark.parametrize('arbitrum_one_accounts', [[USDC, TEST_ADDR2, USDCX]])
def test_chained_streams(database: DBHandler) -> None:
    """The middle wallet forwards its entire incoming stream without any starting inventory."""
    token = _setup(database, synthetic=True)
    seed = make_evm_event(
        timestamp=Timestamp(1699999999), event_type=HistoryEventType.RECEIVE, amount='10',
        location=LOCATION_ARBITRUM_ONE, location_label=USDC, asset=token,
    )
    events = [seed]
    points = []
    for at, rate in ((1700000000, '1'), (1700000010, '0')):
        for sender, receiver in ((TEST_ADDR2, USDCX), (USDC, TEST_ADDR2)):
            event, point = _flow(token, at, rate, sender, receiver)
            events.append(event)
            points.append(point)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, events)
    _index(database, TEST_ADDR2, points)
    _replay(database, prices={1699999999: 7})
    for address, expected in ((USDC, 5), (TEST_ADDR2, 0), (USDCX, 5)):
        assert _balance(database, token, address, Timestamp(1700000005)) == expected
    assert _lots(database) == {(USDCX, token.identifier): (10, 70)}
    pnl = _pnl(database, 1700000000, 1700000010)
    assert pnl['report_readiness']['ready']
    assert pnl['total_realized_pnl'] == '0'


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize(('method', 'sold', 'sale'), [
    (CostBasisMethod.ACB, 5, 1700000011),
    (CostBasisMethod.CANADA, 5, 1700000011),
    (CostBasisMethod.CANADA, 15, 1700000011),
    (CostBasisMethod.UK, 5, 1699999999),  # Sold before the stream enters the daily average.
    (CostBasisMethod.UK, 5, 1700000011),
    (CostBasisMethod.UK, 15, 1700000011),
])
def test_unpriced_stream_average(
        database: DBHandler,
        method: CostBasisMethod,
        sold: int,
        sale: int,
) -> None:
    """A missing quote affects even the oldest priced units sharing the same average."""
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000000, '1')
    stop, closing = _flow(token, 1700000010, '0')
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(cost_basis_method=method))
        DBHistoryEvents(database).add_history_events(cursor, [start, stop])
        for at, kind, amount in (
            (1699999998, HistoryEventType.RECEIVE, 5), (sale, HistoryEventType.SPEND, sold),
        ):
            DBHistoryEvents(database).add_history_event(cursor, make_evm_event(
                timestamp=Timestamp(at), event_type=kind, amount=str(amount),
                location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2, asset=token,
            ))
    _index(database, TEST_ADDR2, [opening, closing])
    prices = {1699999998: 15, sale: 1}
    _replay(database, prices=prices)
    remaining = list(_lots(database).values())
    assert remaining == ([(10, 50)] if sold == 5 else [])
    pnl = _pnl(database, sale, sale)
    assert pnl['num_unpriced_events'] == 1
    assert pnl['total_realized_pnl'] == '0'
    assert not pnl['report_readiness']['ready']
    with database.conn.read_ctx() as cursor:
        realized, lots = cursor.execute(
            'SELECT realized_pnl, lots_consumed_json FROM event_cost_basis WHERE timestamp=?',
            (sale * 1000,),
        ).fetchone()
    assert realized is None
    assert 'superficial_loss' not in lots and 'loss_price_link' not in lots
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, TimestampMS(sale * 1000))
    # UK matching rewinds the whole day, including the opening acquisition.
    assert bool(_replay(database, prices=prices)) is (method != CostBasisMethod.UK)
    assert _pnl(database, sale, sale) == pnl


@pytest.mark.parametrize('arbitrum_one_accounts', [[TEST_ADDR2]])
@pytest.mark.parametrize('method', [CostBasisMethod.HIFO, CostBasisMethod.FIFO])
def test_unpriced_stream_lot_selection(database: DBHandler, method: CostBasisMethod) -> None:
    """Only HIFO needs the missing price to decide which ten units fund the unwrap."""
    token = _setup(database, synthetic=True)
    start, opening = _flow(token, 1700000100, '0.025')
    stop, closing = _flow(token, 1700000500, '0')
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(cost_basis_method=method))
        DBHistoryEvents(database).add_history_events(cursor, [
            *_sale_events(token, initial_units='10'), start, stop,
        ])
    _index(database, TEST_ADDR2, [opening, closing])
    prices = {1700000000: 1, 1700000502: 5}
    _replay(database, prices=prices)
    query = HistoryEventFilterQuery.make(
        from_ts=Timestamp(1700000502), assets=(Asset(USDC_IDENTIFIER_ARB),),
    )
    filtered = query_realized_pnl(database, query, None)
    hifo = method == CostBasisMethod.HIFO
    assert filtered['report_readiness']['ready'] is not hifo
    assert filtered['num_unpriced_events'] == int(hifo)
    assert filtered['total_realized_pnl'] == ('0' if hifo else '40')
    with database.user_write() as cursor:
        mark_stale_from_ts(cursor, 1700000502000)
    assert _replay(database, prices=prices)
    assert query_realized_pnl(database, query, None) == filtered
    assert GlobalDBHandler.add_single_historical_price(HistoricalPrice(
        token, A_USD, HistoricalPriceOracle.MANUAL, Timestamp(1700000500), Price(FVal(3)),
    ))
    _replay(database, prices=prices)
    priced = query_realized_pnl(database, query, None)
    assert priced['report_readiness']['ready']
    assert priced['total_realized_pnl'] == ('20' if hifo else '40')


@pytest.mark.parametrize('arbitrum_one_accounts', [[USDC, TEST_ADDR2, USDCX]])
@pytest.mark.parametrize('cycle', ['equal', 'unequal', 'triangle'])
def test_cyclic_streams(database: DBHandler, cycle: str) -> None:
    """The circulating quantity can exceed every wallet's starting balance."""
    token = _setup(database, synthetic=True)
    wallets = [USDC, TEST_ADDR2, USDCX] if cycle == 'triangle' else [USDC, TEST_ADDR2]
    events = [
        make_evm_event(
            timestamp=Timestamp(1699999997 + i), event_type=HistoryEventType.RECEIVE,
            location=LOCATION_ARBITRUM_ONE, location_label=account, asset=token, amount='4',
        ) for i, account in enumerate(wallets)
    ]
    points = []
    for at in (1700000000, 1700100000):
        for index, sender in enumerate(wallets):
            rate = '0.00012' if cycle == 'unequal' and index == 0 else '0.0001'
            event, point = _flow(
                token, at, rate if at == 1700000000 else '0',
                sender, wallets[(index + 1) % len(wallets)],
            )
            event.location_label = sender
            point['logs'][0]['index'] = index
            events.append(event)
            points.append(point)
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(cursor, events)
    for account in wallets:
        _index(database, account, points)
    _replay(database, prices={1699999997: 2, 1699999998: 3, 1699999999: 4})
    delta = 2 if cycle == 'unequal' else 0
    expected = {(USDC, token.identifier): (4 - delta, 8 - 2 * delta),
                (TEST_ADDR2, token.identifier): (4 + delta, 12 + 2 * delta)}
    if cycle == 'triangle':
        expected[USDCX, token.identifier] = (4, 16)
    assert _lots(database) == expected
    assert _balance(database, token, TEST_ADDR2, Timestamp(1700050000)) == 4 + delta // 2
    assert _balance(database, token, USDC, Timestamp(1700100000)) == 4 - delta
    assert _pnl(database, 1700000000, 1700100000)['report_readiness']['ready']
